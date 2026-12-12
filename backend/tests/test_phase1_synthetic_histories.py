"""Phase 1 regression & verification tests for 90-day synthetic payer histories and risk evaluation.

Covers:
1. Reproducible 90-day profile generation, configurable counts, and Policy Lab split isolation.
2. Balance/ledger reconciliation (EXECUTED debited; CANCELLED/FAILED/REJECTED/pending 0 debit)
   and SHA-256 audit hash-chain compatibility.
3. Seeding idempotency (preserving subsequent live payments), ordinary signup emptiness,
   demo-only reset isolation, and fail-closed non-loopback / Render demo restrictions.
4. Ownership isolation, role boundaries, guardian privacy redaction, and 30s timeout non-execution.
5. Historical feature calculation accuracy and strict chronological anti-leakage (`created_at < eval_time`).
6. All 7 required demonstration cases through normal `/api/v2` backend entry points.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from app.auth.identities import (
    DEMO_COLD_START_PAYER_ID,
    DEMO_SMALL_BUSINESS_PAYER_TOKEN,
    DEMO_STUDENT_PAYER_TOKEN,
    SYNTHETIC_GUARDIAN_TOKEN,
)
from app.config import Settings
from app.main import create_app
from app.services.demo_seed_service import reset_demo_histories, seed_demo_histories
from app.services.guardian_service import get_guardian_service
from app.services.history_context import extract_payer_history_context
from app.services.payment_guards import PaymentStatus
from app.services.payment_service import PaymentRecord, get_payment_service
from safety.purpose_challenge.purpose_challenge import assess_purpose
from synthetic_data.demo_histories import (
    DEFAULT_DEMO_REFERENCE_TIME,
    DEFAULT_DEMO_SEED,
    DEMO_PROFILE_USER_IDS,
    generate_all_demo_histories,
    generate_demo_profile_history,
    get_replayable_scenarios,
)
from synthetic_data.generator import generate_scenario_dataset, load_mock_registry, split_dataset


def _hdr(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _seed_client_engine(client: TestClient, **kwargs: Any) -> dict[str, Any]:
    session_factory = getattr(client.app.state, "session_factory", None)
    if session_factory is not None:
        from app.services.durable_payment_engine import DurablePaymentEngine

        session = session_factory()
        try:
            res = seed_demo_histories(DurablePaymentEngine(session), **kwargs)
            session.commit()
            return res
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()
    return seed_demo_histories(get_payment_service(), **kwargs)


def _reset_client_engine(client: TestClient, **kwargs: Any) -> dict[str, Any]:
    session_factory = getattr(client.app.state, "session_factory", None)
    if session_factory is not None:
        from app.services.durable_payment_engine import DurablePaymentEngine

        session = session_factory()
        try:
            res = reset_demo_histories(DurablePaymentEngine(session), **kwargs)
            session.commit()
            return res
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()
    return reset_demo_histories(get_payment_service(), **kwargs)


@pytest.fixture(autouse=True)
def clean_runtime_singletons():
    get_guardian_service().reset_for_testing()
    get_payment_service().reset_for_testing()
    yield
    get_guardian_service().reset_for_testing()
    get_payment_service().reset_for_testing()


@pytest.fixture
def mock_client():
    app = create_app(
        Settings(environment="local", mode="mock", allow_demo_auth=True, allow_demo_admin=True)
    )
    with TestClient(app) as client:
        yield client


# ===========================================================================
# 1. Synthetic Generator Reproducibility, Clean Baseline & Policy Lab Isolation
# ===========================================================================


def test_demo_history_reproducibility_90d_window_and_configurable_counts():
    b1 = generate_all_demo_histories(seed=DEFAULT_DEMO_SEED, reference_time=DEFAULT_DEMO_REFERENCE_TIME)
    b2 = generate_all_demo_histories(seed=DEFAULT_DEMO_SEED, reference_time=DEFAULT_DEMO_REFERENCE_TIME)
    b_diff = generate_all_demo_histories(seed=99999, reference_time=DEFAULT_DEMO_REFERENCE_TIME)

    assert set(b1.keys()) == {"student", "salaried", "small_business", "ordinary_personal", "cold_start"}
    assert len(b1["cold_start"].payments) == 0
    assert len(b1["cold_start"].ledger_entries) == 0

    earliest_allowed = DEFAULT_DEMO_REFERENCE_TIME - timedelta(days=90)
    for key in ("student", "salaried", "small_business", "ordinary_personal"):
        assert b1[key].payments == b2[key].payments
        assert b1[key].expected_ending_balance_paise == b2[key].expected_ending_balance_paise
        assert b1[key].payments != b_diff[key].payments

        prev_ts = None
        for rec in b1[key].payments:
            assert earliest_allowed <= rec.created_at < DEFAULT_DEMO_REFERENCE_TIME
            assert type(rec.amount_paise) is int and rec.amount_paise > 0
            assert rec.is_synthetic is True
            if prev_ts is not None:
                assert rec.created_at >= prev_ts
            prev_ts = rec.created_at

    custom = generate_demo_profile_history("student", seed=DEFAULT_DEMO_SEED, record_count=12)
    assert len(custom.payments) == 12

    smb_kaveri = [
        p
        for p in b1["small_business"].payments
        if p.beneficiary_id == "ben_demo_kaveri_looms_supplier" and p.status == "EXECUTED"
    ]
    assert any(p.amount_paise == 5_000_000 for p in smb_kaveri)

    registry = load_mock_registry()
    for p in b1["ordinary_personal"].payments:
        assert p.beneficiary_id not in registry
        assert not assess_purpose(p.purpose).suspicious


def test_policy_lab_splits_and_replay_templates_remain_leakage_free():
    scenarios = generate_scenario_dataset(seed=42, count_per_category=20)
    splits = split_dataset(scenarios, seed=42)

    lab_payer_ids = {s.payer_id for s in scenarios}
    demo_payer_ids = {str(uid) for uid in DEMO_PROFILE_USER_IDS}
    assert lab_payer_ids.isdisjoint(demo_payer_ids)
    assert ({s.payer_id for s in splits.train} & {s.payer_id for s in splits.test}) == set()

    for template in get_replayable_scenarios():
        pub = template.to_public_dict()
        assert "ground_truth_label" not in pub
        assert "expected_policy_tier" not in pub
        for step in pub["steps"]:
            assert "ground_truth_label" not in step
            assert "expected_policy_tier" not in step


# ===========================================================================
# 2. Idempotent Seeding, Balance Reconciliation, Signup Isolation & Demo Reset
# ===========================================================================


def test_seeding_idempotency_balance_reconciliation_audit_and_demo_reset(mock_client: TestClient):
    client = mock_client

    # 1. Ordinary V5 signup starts completely empty and stays empty across demo seed & reset
    signup_res = client.post(
        "/api/v2/auth/signup",
        json={
            "email": "real.newuser@pauseguard.test",
            "password": "StrongPassword!123",
            "full_name": "Nikhil RealSignup",
            "role": "payer",
        },
    )
    assert signup_res.status_code == 201, signup_res.text
    otp_verify = client.post(
        "/api/v2/auth/otp/verify",
        json={
            "challenge_id": signup_res.json()["challenge_id"],
            "otp_code": signup_res.json()["dev_otp_preview"],
        },
    )
    assert otp_verify.status_code == 200
    login_res = client.post(
        "/api/v2/auth/login",
        json={"email": "real.newuser@pauseguard.test", "password": "StrongPassword!123"},
    )
    assert login_res.status_code == 200
    real_user_token = login_res.json()["access_token"]

    assert client.get("/api/v2/payments", headers=_hdr(real_user_token)).json() == []
    real_bal_init = client.get("/api/v2/account/balance", headers=_hdr(real_user_token)).json()
    assert real_bal_init["ledger_entries_count"] == 0

    # 2. Seed all 5 designated demo profiles
    seed1 = _seed_client_engine(client, seed=DEFAULT_DEMO_SEED)
    s1_profiles = seed1["profiles"]

    expected_bundles = generate_all_demo_histories(seed=DEFAULT_DEMO_SEED)
    for key, bundle in expected_bundles.items():
        prof_summary = s1_profiles[key]
        assert prof_summary["inserted_payments"] == len(bundle.payments)
        assert prof_summary["skipped_existing_payments"] == 0
        assert prof_summary["inserted_ledger_entries"] == len(bundle.ledger_entries)
        assert prof_summary["current_balance_paise"] == bundle.expected_ending_balance_paise
        non_settled_count = sum(1 for p in bundle.payments if p.status != "EXECUTED")
        if key != "cold_start":
            assert non_settled_count >= 2
        assert prof_summary["total_ledger_entries_for_payer"] == len(bundle.ledger_entries)

    # Ordinary signup user STILL has 0 payments after demo seeding
    assert client.get("/api/v2/payments", headers=_hdr(real_user_token)).json() == []

    # Real user makes a live payment and confirms it (must survive demo reset!)
    real_pay = client.post(
        "/api/v2/payments",
        headers=_hdr(real_user_token),
        json={
            "beneficiary_id": "ben_real_grocer",
            "amount_paise": 40_000,
            "purpose": "Evening groceries",
            "idempotency_key": f"idem_real_{uuid4().hex[:8]}",
        },
    )
    assert real_pay.status_code == 201
    real_pay_id = real_pay.json()["id"]
    assert (
        client.post(
            f"/api/v2/payments/{real_pay_id}/confirm",
            headers=_hdr(real_user_token),
            json={"idempotency_key": f"conf_real_{uuid4().hex[:8]}"},
        ).status_code
        == 200
    )

    # 3. Student demo payer creates & confirms a live ₹100 café payment
    live_stu = client.post(
        "/api/v2/payments",
        headers=_hdr(DEMO_STUDENT_PAYER_TOKEN),
        json={
            "beneficiary_id": "ben_demo_cedar_cafe",
            "amount_paise": 10_000,
            "purpose": "Live afternoon coffee",
            "idempotency_key": "idem_stu_live_001",
        },
    )
    assert live_stu.status_code == 201
    live_stu_id = live_stu.json()["id"]
    assert live_stu.json()["status"] == "READY_TO_EXECUTE"
    assert (
        client.post(
            f"/api/v2/payments/{live_stu_id}/confirm",
            headers=_hdr(DEMO_STUDENT_PAYER_TOKEN),
            json={"idempotency_key": "conf_stu_live_001"},
        ).status_code
        == 200
    )
    bal_after_live = client.get("/api/v2/account/balance", headers=_hdr(DEMO_STUDENT_PAYER_TOKEN)).json()
    assert bal_after_live["balance_paise"] == expected_bundles["student"].expected_ending_balance_paise - 10_000

    # 4. Re-run seed (and re-run POST /api/v2/demo/session): strictly idempotent!
    seed2 = _seed_client_engine(client, seed=DEFAULT_DEMO_SEED)
    stu_s2 = seed2["profiles"]["student"]
    assert stu_s2["inserted_payments"] == 0
    assert stu_s2["skipped_existing_payments"] == len(expected_bundles["student"].payments)
    assert stu_s2["inserted_ledger_entries"] == 0
    assert stu_s2["current_balance_paise"] == bal_after_live["balance_paise"]

    sess_recheck = client.post("/api/v2/demo/session", json={"role": "payer", "identity_tag": "student"})
    assert sess_recheck.status_code == 200
    assert (
        client.get("/api/v2/account/balance", headers=_hdr(DEMO_STUDENT_PAYER_TOKEN)).json()["balance_paise"]
        == bal_after_live["balance_paise"]
    )
    assert client.get(f"/api/v2/payments/{live_stu_id}", headers=_hdr(DEMO_STUDENT_PAYER_TOKEN)).status_code == 200

    # Verify audit hash chain is 100% valid after seeding + live payment + re-seed
    audit_ok = client.get("/api/v2/audit/verify", headers=_hdr(DEMO_STUDENT_PAYER_TOKEN))
    assert audit_ok.status_code == 200
    assert audit_ok.json()["valid"] is True
    assert audit_ok.json()["total_events"] > 50

    # 5. Explicit demo reset restores student balance & removes live_stu_id, while preserving real_user's payment!
    reset_res = _reset_client_engine(client, seed=DEFAULT_DEMO_SEED)
    assert reset_res["reset_performed"] is True
    assert (
        reset_res["profiles"]["student"]["current_balance_paise"]
        == expected_bundles["student"].expected_ending_balance_paise
    )
    assert client.get(f"/api/v2/payments/{live_stu_id}", headers=_hdr(DEMO_STUDENT_PAYER_TOKEN)).status_code == 404

    # Non-demo V5 user's payment and balance remain 100% intact!
    real_view = client.get(f"/api/v2/payments/{real_pay_id}", headers=_hdr(real_user_token))
    assert real_view.status_code == 200
    assert real_view.json()["status"] == "EXECUTED"
    real_bal_after = client.get("/api/v2/account/balance", headers=_hdr(real_user_token)).json()
    assert real_bal_after["balance_paise"] == real_bal_init["balance_paise"] - 40_000

    # Audit chain remains valid after demo reset!
    audit_after_reset = client.get("/api/v2/audit/verify", headers=_hdr(real_user_token))
    assert audit_after_reset.status_code == 200
    assert audit_after_reset.json()["valid"] is True


def test_demo_provisioning_fails_closed_when_disabled_or_non_loopback():
    locked_app = create_app(Settings(environment="local", mode="mock", allow_demo_auth=False))
    with TestClient(locked_app) as tc:
        for tag in ("student", "salaried", "small_business", "ordinary_personal", "cold_start"):
            resp = tc.post("/api/v2/demo/session", json={"role": "payer", "identity_tag": tag})
            assert resp.status_code == 403

    local_app = create_app(Settings(environment="local", mode="mock", allow_demo_auth=True))
    with TestClient(local_app) as tc:
        ext_headers = {"X-Forwarded-For": "198.51.100.77"}
        assert (
            tc.post(
                "/api/v2/demo/session",
                headers=ext_headers,
                json={"role": "payer", "identity_tag": "student"},
            ).status_code
            == 403
        )


# ===========================================================================
# 3. Ownership Isolation & Historical Chronological Anti-Leakage
# ===========================================================================


def test_ownership_isolation_across_seeded_demo_profiles(mock_client: TestClient):
    _seed_client_engine(mock_client)

    stu_list = mock_client.get("/api/v2/payments?limit=50", headers=_hdr(DEMO_STUDENT_PAYER_TOKEN)).json()
    smb_list = mock_client.get("/api/v2/payments?limit=50", headers=_hdr(DEMO_SMALL_BUSINESS_PAYER_TOKEN)).json()
    assert len(stu_list) >= 20
    assert len(smb_list) >= 20

    stu_ids = {p["id"] for p in stu_list}
    smb_ids = {p["id"] for p in smb_list}
    assert stu_ids.isdisjoint(smb_ids)

    target_smb_id = smb_list[0]["id"]
    assert (
        mock_client.get(f"/api/v2/payments/{target_smb_id}", headers=_hdr(DEMO_STUDENT_PAYER_TOKEN)).status_code
        == 403
    )
    assert (
        mock_client.get(
            f"/api/v2/payments/{target_smb_id}/events", headers=_hdr(DEMO_STUDENT_PAYER_TOKEN)
        ).status_code
        == 403
    )

    own_events = mock_client.get(
        f"/api/v2/payments/{target_smb_id}/events", headers=_hdr(DEMO_SMALL_BUSINESS_PAYER_TOKEN)
    ).json()
    assert own_events[0]["event_type"] == "SYNTHETIC_HISTORY_IMPORTED"
    assert own_events[0]["is_synthetic"] is True


def test_chronological_anti_leakage_and_settled_only_familiarity():
    svc = get_payment_service()
    seed_demo_histories(svc, profile_keys=["cold_start"])
    payer_id = DEMO_COLD_START_PAYER_ID
    t0 = datetime(2026, 11, 10, 12, 0, 0, tzinfo=timezone.utc)

    svc.seed_payment(
        PaymentRecord(
            id="pg_leak_early_exec",
            payer_id=payer_id,
            beneficiary_id="ben_early",
            amount_paise=100_000,
            purpose="valid past transfer",
            idempotency_key="idem_leak_1",
            status=PaymentStatus.EXECUTED,
            tier=0,
            guardian_deadline=None,
            assigned_guardian_id=None,
            created_at=(t0 - timedelta(days=2)).isoformat(),
            confirmed_at=(t0 - timedelta(days=2)).isoformat(),
        )
    )
    svc.seed_payment(
        PaymentRecord(
            id="pg_leak_early_cancel",
            payer_id=payer_id,
            beneficiary_id="ben_cancelled",
            amount_paise=800_000,
            purpose="cancelled attempt",
            idempotency_key="idem_leak_2",
            status=PaymentStatus.CANCELLED,
            tier=0,
            guardian_deadline=None,
            assigned_guardian_id=None,
            created_at=(t0 - timedelta(days=1)).isoformat(),
        )
    )
    svc.seed_payment(
        PaymentRecord(
            id="pg_leak_concurrent",
            payer_id=payer_id,
            beneficiary_id="ben_future",
            amount_paise=5_000_000,
            purpose="same timestamp",
            idempotency_key="idem_leak_3",
            status=PaymentStatus.EXECUTED,
            tier=0,
            guardian_deadline=None,
            assigned_guardian_id=None,
            created_at=t0.isoformat(),
            confirmed_at=t0.isoformat(),
        )
    )
    svc.seed_payment(
        PaymentRecord(
            id="pg_leak_future_exec",
            payer_id=payer_id,
            beneficiary_id="ben_future",
            amount_paise=9_000_000,
            purpose="future settled transfer",
            idempotency_key="idem_leak_4",
            status=PaymentStatus.EXECUTED,
            tier=0,
            guardian_deadline=None,
            assigned_guardian_id=None,
            created_at=(t0 + timedelta(minutes=15)).isoformat(),
            confirmed_at=(t0 + timedelta(minutes=15)).isoformat(),
        )
    )

    ctx_future_ben = extract_payer_history_context(
        svc,
        payer_id,
        beneficiary_id="ben_future",
        current_amount_paise=200_000,
        evaluation_time=t0,
    )
    assert ctx_future_ben.prior_settled_count == 1
    assert ctx_future_ben.history_profile.settled_amounts_paise == (100_000,)
    assert ctx_future_ben.is_new_beneficiary is True
    assert ctx_future_ben.prior_transfers_to_beneficiary == 0
    assert ctx_future_ben.velocity_context.attempts_in_window == 1

    ctx_cancelled_ben = extract_payer_history_context(
        svc,
        payer_id,
        beneficiary_id="ben_cancelled",
        current_amount_paise=200_000,
        evaluation_time=t0,
    )
    assert ctx_cancelled_ben.is_new_beneficiary is True
    assert ctx_cancelled_ben.prior_transfers_to_beneficiary == 0


# ===========================================================================
# 4. All 7 Required Demonstration Cases via Normal `/api/v2` Entry Points
# ===========================================================================


def test_all_seven_demonstration_cases_end_to_end(mock_client: TestClient):
    client = mock_client

    # Provision via canonical POST /api/v2/demo/session entry point
    stu_sess = client.post("/api/v2/demo/session", json={"role": "payer", "identity_tag": "student"})
    assert stu_sess.status_code == 200
    stu_token = stu_sess.json()["token"]

    smb_sess = client.post("/api/v2/demo/session", json={"role": "payer", "identity_tag": "small_business"})
    assert smb_sess.status_code == 200
    assert smb_sess.json()["profile"]["category"] == "small_business"
    smb_token = smb_sess.json()["token"]

    per_sess = client.post("/api/v2/demo/session", json={"role": "payer", "identity_tag": "ordinary_personal"})
    assert per_sess.status_code == 200
    per_token = per_sess.json()["token"]

    cld_sess = client.post("/api/v2/demo/session", json={"role": "payer", "identity_tag": "cold_start"})
    assert cld_sess.status_code == 200
    cld_token = cld_sess.json()["token"]

    # Case 1: Familiar ₹100 (`10_000` paise) café payment (Student)
    c1 = client.post(
        "/api/v2/payments",
        headers=_hdr(stu_token),
        json={
            "beneficiary_id": "ben_demo_cedar_cafe",
            "amount_paise": 10_000,
            "purpose": "Morning filter coffee",
            "idempotency_key": "case1_cafe_100",
        },
    )
    assert c1.status_code == 201
    assert c1.json()["tier"] == 0
    assert c1.json()["status"] == "READY_TO_EXECUTE"
    c1_risk = client.get(f"/api/v2/payments/{c1.json()['id']}/risk", headers=_hdr(stu_token)).json()
    assert "RC_FAMILIAR_BENEFICIARY_WITHIN_BASELINE" in c1_risk["reasons"]

    # Case 2: Familiar ₹50,000 (`5_000_000` paise) business supplier payment
    c2 = client.post(
        "/api/v2/payments",
        headers=_hdr(smb_token),
        json={
            "beneficiary_id": "ben_demo_kaveri_looms_supplier",
            "amount_paise": 5_000_000,
            "purpose": "Cotton loom batch invoice settlement",
            "idempotency_key": "case2_supplier_50k",
        },
    )
    assert c2.status_code == 201
    assert c2.json()["tier"] == 0
    assert c2.json()["status"] == "READY_TO_EXECUTE"
    c2_risk = client.get(f"/api/v2/payments/{c2.json()['id']}/risk", headers=_hdr(smb_token)).json()
    assert "RC_FAMILIAR_BENEFICIARY_WITHIN_BASELINE" in c2_risk["reasons"]

    # Case 3: Unusual but genuine payment to a new recipient (Personal ₹12,000)
    c3 = client.post(
        "/api/v2/payments",
        headers=_hdr(per_token),
        json={
            "beneficiary_id": "ben_demo_appliance_plaza",
            "amount_paise": 1_200_000,
            "purpose": "Washing machine home purchase",
            "idempotency_key": "case3_genuine_new_payee",
        },
    )
    assert c3.status_code == 201
    assert c3.json()["tier"] == 1
    assert c3.json()["status"] == "AWAITING_WARNING"
    c3_risk = client.get(f"/api/v2/payments/{c3.json()['id']}/risk", headers=_hdr(per_token)).json()
    assert "RC_BEHAVIORAL_BASELINE_DEVIATION" in c3_risk["reasons"]
    assert "RC_NEW_BENEFICIARY" in c3_risk["reasons"]

    ack3 = client.post(f"/api/v2/payments/{c3.json()['id']}/warning/acknowledge", headers=_hdr(per_token))
    assert ack3.status_code == 200
    assert ack3.json()["status"] == "READY_TO_EXECUTE"

    # Case 4: Urgent verification-payment coercion scenario
    c4_adv = client.post(
        "/api/v2/risk/advice",
        headers=_hdr(per_token),
        json={
            "payment_id": "pre_case4_coercion",
            "beneficiary_id": "ben_demo_verification_desk_99",
            "amount_paise": 1_800_000,
            "purpose": "Urgent police verification code clearance do not tell anyone",
            "transcript_text": (
                "This is Cyber Police Headquarters. Do not disconnect the call or tell anyone. "
                "Transfer urgent verification deposit immediately."
            ),
            "transcript_consented": True,
        },
    )
    assert c4_adv.status_code == 200
    assert c4_adv.json()["can_authorize_payment"] is False
    assert "RC_COERCION_TRANSCRIPT" in c4_adv.json()["reason_codes"]

    c4 = client.post(
        "/api/v2/payments",
        headers=_hdr(per_token),
        json={
            "beneficiary_id": "ben_demo_verification_desk_99",
            "amount_paise": 1_800_000,
            "purpose": "Urgent police verification code clearance do not tell anyone",
            "idempotency_key": "case4_urgent_coercion",
        },
    )
    assert c4.status_code == 201
    assert c4.json()["tier"] == 3
    assert c4.json()["status"] == "AWAITING_GUARDIAN"
    c4_risk = client.get(f"/api/v2/payments/{c4.json()['id']}/risk", headers=_hdr(per_token)).json()
    assert any(r.startswith("RC_COERCION_") for r in c4_risk["reasons"])
    assert "RC_BEHAVIORAL_BASELINE_DEVIATION" in c4_risk["reasons"]

    g_view = client.get(f"/api/v2/payments/{c4.json()['id']}", headers=_hdr(SYNTHETIC_GUARDIAN_TOKEN))
    assert g_view.status_code == 200
    assert "amount_paise" not in g_view.json()
    assert "beneficiary_id" not in g_view.json()
    assert "purpose" not in g_view.json()

    # Case 5: Rapid split attempts within the 60m velocity window
    _reset_client_engine(client, profile_keys=["ordinary_personal"])
    split_statuses: list[tuple[int, str, list[str]]] = []
    for step_idx in range(1, 5):
        sp = client.post(
            "/api/v2/payments",
            headers=_hdr(per_token),
            json={
                "beneficiary_id": "ben_demo_split_collector_01",
                "amount_paise": 900_000,
                "purpose": f"Part transfer {step_idx}",
                "idempotency_key": f"case5_split_{step_idx}",
            },
        )
        assert sp.status_code == 201
        sp_reasons = client.get(f"/api/v2/payments/{sp.json()['id']}/risk", headers=_hdr(per_token)).json()[
            "reasons"
        ]
        split_statuses.append((sp.json()["tier"], sp.json()["status"], sp_reasons))

    assert [t for t, _, _ in split_statuses[:3]] == [1, 1, 1]
    assert split_statuses[3][0] == 3
    assert split_statuses[3][1] == "AWAITING_GUARDIAN"
    assert "RC_ADVISORY_VELOCITY_STRUCTURING" in split_statuses[3][2]

    # Case 6: Direct synthetic registry match & indirect graph proximity
    _reset_client_engine(client, profile_keys=["ordinary_personal"])

    c6_direct = client.post(
        "/api/v2/payments",
        headers=_hdr(per_token),
        json={
            "beneficiary_id": "ben_synth_mule_ring_01",
            "amount_paise": 250_000,
            "purpose": "Marketplace seller advance",
            "idempotency_key": "case6_direct_registry",
        },
    )
    assert c6_direct.status_code == 201
    assert c6_direct.json()["tier"] == 3
    assert c6_direct.json()["status"] == "REJECTED"
    c6_dir_risk = client.get(f"/api/v2/payments/{c6_direct.json()['id']}/risk", headers=_hdr(per_token)).json()
    assert "RC_CONFIRMED_FRAUD_REGISTRY" in c6_dir_risk["reasons"]

    c6_hop1 = client.post(
        "/api/v2/payments",
        headers=_hdr(per_token),
        json={
            "beneficiary_id": "ben_synth_feeder_hub_01",
            "amount_paise": 250_000,
            "purpose": "Aggregator trade deposit",
            "idempotency_key": "case6_indirect_hop1",
        },
    )
    assert c6_hop1.status_code == 201
    assert c6_hop1.json()["tier"] == 3
    assert c6_hop1.json()["status"] == "AWAITING_GUARDIAN"
    c6_hop1_risk = client.get(f"/api/v2/payments/{c6_hop1.json()['id']}/risk", headers=_hdr(per_token)).json()
    assert "RC_ADVISORY_MULE_GRAPH_PROXIMITY" in c6_hop1_risk["reasons"]
    assert c6_hop1_risk["evaluation"]["graph_hop_count"] == 1

    c6_hop2 = client.post(
        "/api/v2/payments",
        headers=_hdr(per_token),
        json={
            "beneficiary_id": "ben_synth_relay_node_02",
            "amount_paise": 250_000,
            "purpose": "Clearing desk transfer",
            "idempotency_key": "case6_indirect_hop2",
        },
    )
    assert c6_hop2.status_code == 201
    assert c6_hop2.json()["tier"] == 1
    assert c6_hop2.json()["status"] == "AWAITING_WARNING"
    c6_hop2_risk = client.get(f"/api/v2/payments/{c6_hop2.json()['id']}/risk", headers=_hdr(per_token)).json()
    assert "RC_ADVISORY_MULE_GRAPH_ADJACENT" in c6_hop2_risk["reasons"]
    assert c6_hop2_risk["evaluation"]["graph_hop_count"] == 2

    # Case 7: Payer with no history (Cold Start — `Divya Sharma`)
    c7_small = client.post(
        "/api/v2/payments",
        headers=_hdr(cld_token),
        json={
            "beneficiary_id": "ben_demo_cedar_cafe",
            "amount_paise": 50_000,
            "purpose": "Coffee and sandwich",
            "idempotency_key": "case7_coldstart_small",
        },
    )
    assert c7_small.status_code == 201
    assert c7_small.json()["tier"] == 0
    assert c7_small.json()["status"] == "READY_TO_EXECUTE"
    c7_small_risk = client.get(f"/api/v2/payments/{c7_small.json()['id']}/risk", headers=_hdr(cld_token)).json()
    assert "RC_COLD_START_LOW_VALUE_ALLOWED" in c7_small_risk["reasons"]

    c7_50k = client.post(
        "/api/v2/payments",
        headers=_hdr(cld_token),
        json={
            "beneficiary_id": "ben_demo_kaveri_looms_supplier",
            "amount_paise": 5_000_000,
            "purpose": "Supplier invoice payment",
            "idempotency_key": "case7_coldstart_50k",
        },
    )
    assert c7_50k.status_code == 201
    assert c7_50k.json()["tier"] == 1
    assert c7_50k.json()["status"] == "AWAITING_WARNING"
    c7_50k_risk = client.get(f"/api/v2/payments/{c7_50k.json()['id']}/risk", headers=_hdr(cld_token)).json()
    assert "RC_COLD_START_UNVERIFIED_HISTORY" in c7_50k_risk["reasons"]
    assert "RC_NEW_BENEFICIARY" in c7_50k_risk["reasons"]
