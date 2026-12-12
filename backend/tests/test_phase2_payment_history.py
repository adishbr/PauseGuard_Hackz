"""Phase 2 regression tests for Payer Payment History, Details, Familiarity & Ownership."""

from datetime import datetime, timezone
from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.services.guardian_service import get_guardian_service
from app.services.history_context import extract_payer_history_context
from app.services.payment_guards import PaymentStatus
from app.services.payment_service import PaymentRecord, get_payment_service
from synthetic_data.demo_histories import DEMO_SALARIED_PAYER_ID, DEMO_STUDENT_PAYER_ID


@pytest.fixture(autouse=True)
def reset_services():
    svc = get_payment_service()
    svc.reset_for_testing()
    get_guardian_service().reset_for_testing()
    yield
    svc.reset_for_testing()
    get_guardian_service().reset_for_testing()


def _make_client() -> TestClient:
    settings = Settings(
        environment="local",
        mode="mock",
        allow_demo_auth=True,
        allow_demo_admin=True,
    )
    return TestClient(create_app(settings=settings))


def _issue_demo_token(client: TestClient, *, role: str = "payer", identity_tag: str | None = None) -> str:
    body: dict[str, object] = {"role": role}
    if identity_tag:
        body["identity_tag"] = identity_tag
    else:
        body["sample"] = True
    res = client.post("/api/v2/demo/session", json=body)
    assert res.status_code == 200, res.text
    return res.json()["token"]


def test_populated_demo_history_vs_cold_start_empty_state():
    client = _make_client()
    salaried_token = _issue_demo_token(client, role="payer", identity_tag="salaried")
    cold_token = _issue_demo_token(client, role="payer", identity_tag="cold_start")

    salaried_res = client.get(
        "/api/v2/payments?limit=10&offset=0",
        headers={"Authorization": f"Bearer {salaried_token}"},
    )
    assert salaried_res.status_code == 200
    items = salaried_res.json()
    total = int(salaried_res.headers["X-Total-Count"])
    assert total >= 30
    assert len(items) == 10
    assert salaried_res.headers["X-Has-More"] == "true"

    first = items[0]
    assert first["direction"] == "SENT"
    assert isinstance(first["beneficiary_display_name"], str) and first["beneficiary_display_name"]
    assert isinstance(first["amount_paise"], int) and first["amount_paise"] > 0
    assert first["provenance"] == "synthetic_90d_history_seed"
    assert first["created_at"] is not None

    cold_res = client.get(
        "/api/v2/payments?limit=20&offset=0",
        headers={"Authorization": f"Bearer {cold_token}"},
    )
    assert cold_res.status_code == 200
    assert cold_res.json() == []
    assert cold_res.headers["X-Total-Count"] == "0"
    assert cold_res.headers["X-Has-More"] == "false"


def test_live_payment_execution_debit_outcomes_and_refresh_idempotency():
    client = _make_client()
    token = _issue_demo_token(client, role="payer", identity_tag="salaried")
    headers = {"Authorization": f"Bearer {token}"}

    before_balance = client.get("/api/v2/account/balance", headers=headers).json()["balance_paise"]
    before_total = int(client.get("/api/v2/payments?limit=5", headers=headers).headers["X-Total-Count"])

    # 1. Create a familiar-recipient payment -> READY_TO_EXECUTE (0 debited before confirmation)
    created_res = client.post(
        "/api/v2/payments",
        headers=headers,
        json={
            "beneficiary_id": "ben_demo_freshmart_groceries",
            "amount_paise": 125000,
            "purpose": "groceries",
            "idempotency_key": "phase2-live-exec-1",
        },
    )
    assert created_res.status_code == 201
    created = created_res.json()
    payment_id = created["id"]
    assert created["status"] == "READY_TO_EXECUTE"
    assert created["debited_amount_paise"] == 0
    assert created["confirmed_at"] is None
    assert created["beneficiary_display_name"] == "FreshMart Supermarket"

    # 2. Confirm execution -> debited_amount_paise == amount_paise, appears once at top of Recent & History
    confirm_res = client.post(
        f"/api/v2/payments/{payment_id}/confirm",
        headers=headers,
        json={"idempotency_key": "phase2-confirm-1"},
    )
    assert confirm_res.status_code == 200
    assert confirm_res.json()["status"] == "EXECUTED"

    detail_res = client.get(f"/api/v2/payments/{payment_id}", headers=headers)
    assert detail_res.status_code == 200
    detail = detail_res.json()
    assert detail["status"] == "EXECUTED"
    assert detail["debited_amount_paise"] == 125000
    assert detail["confirmed_at"] is not None

    # Simulated page refresh: repeated GETs never re-submit or double-debit
    detail_refresh = client.get(f"/api/v2/payments/{payment_id}", headers=headers).json()
    assert detail_refresh == detail
    after_balance = client.get("/api/v2/account/balance", headers=headers).json()["balance_paise"]
    assert after_balance == before_balance - 125000

    recent_res = client.get("/api/v2/payments?limit=5&offset=0", headers=headers)
    recent_ids = [row["id"] for row in recent_res.json()]
    assert recent_ids[0] == payment_id
    assert recent_ids.count(payment_id) == 1
    assert int(recent_res.headers["X-Total-Count"]) == before_total + 1

    # 3. Hard-blocked / rejected & cancelled requests report authoritative 0 paise debited
    rejected_res = client.post(
        "/api/v2/payments",
        headers=headers,
        json={
            "beneficiary_id": "recipient_flagged",
            "amount_paise": 200000,
            "purpose": "purchase",
            "idempotency_key": "phase2-live-reject-1",
        },
    )
    assert rejected_res.status_code == 201
    rejected = rejected_res.json()
    assert rejected["status"] == "REJECTED"
    assert rejected["debited_amount_paise"] == 0
    assert rejected["confirmed_at"] is None

    warn_res = client.post(
        "/api/v2/payments",
        headers=headers,
        json={
            "beneficiary_id": "ben_demo_laptop_repair_hub",
            "amount_paise": 150000,
            "purpose": "repair",
            "idempotency_key": "phase2-live-cancel-1",
        },
    )
    assert warn_res.status_code == 201
    warn_id = warn_res.json()["id"]
    assert warn_res.json()["debited_amount_paise"] == 0
    cancel_res = client.post(f"/api/v2/payments/{warn_id}/cancel", headers=headers)
    assert cancel_res.status_code == 200
    cancelled_detail = client.get(f"/api/v2/payments/{warn_id}", headers=headers).json()
    assert cancelled_detail["status"] == "CANCELLED"
    assert cancelled_detail["debited_amount_paise"] == 0
    assert client.get("/api/v2/account/balance", headers=headers).json()["balance_paise"] == after_balance


def test_server_side_filtering_across_full_history_and_equal_timestamp_tie_breaker():
    client = _make_client()
    token = _issue_demo_token(client, role="payer", identity_tag="salaried")
    headers = {"Authorization": f"Bearer {token}"}

    # Fetch all records via pagination to find an oldest record past page 1
    page1 = client.get("/api/v2/payments?limit=15&offset=0", headers=headers).json()
    page2 = client.get("/api/v2/payments?limit=15&offset=15", headers=headers).json()
    page3 = client.get("/api/v2/payments?limit=15&offset=30", headers=headers).json()
    full_ids = [r["id"] for r in (*page1, *page2, *page3)]
    assert len(full_ids) == len(set(full_ids))
    oldest_id = full_ids[-1]
    assert oldest_id not in [r["id"] for r in page1]

    # Searching by reference finds the record on page 3 even with offset=0 & limit=5
    search_res = client.get(f"/api/v2/payments?q={oldest_id}&limit=5&offset=0", headers=headers)
    assert search_res.status_code == 200
    assert [r["id"] for r in search_res.json()] == [oldest_id]
    assert search_res.headers["X-Total-Count"] == "1"

    # Searching by human-readable catalog display name works server-side
    name_search = client.get("/api/v2/payments?q=Elm%20Residency&limit=50", headers=headers)
    assert name_search.status_code == 200
    assert len(name_search.json()) >= 2
    assert all(r["beneficiary_id"] == "ben_demo_elm_landlord" for r in name_search.json())

    # Status group filter
    stopped_res = client.get("/api/v2/payments?status=STOPPED&limit=50", headers=headers)
    assert stopped_res.status_code == 200
    assert all(r["status"] in {"REJECTED", "CANCELLED", "EXPIRED", "FAILED"} for r in stopped_res.json())

    # Date range filter
    oct_res = client.get(
        "/api/v2/payments?date_from=2026-10-01&date_to=2026-10-31&limit=50",
        headers=headers,
    )
    assert oct_res.status_code == 200
    for row in oct_res.json():
        assert "2026-10-01" <= row["created_at"][:10] <= "2026-10-31"

    # Equal-timestamp tie-breaking pagination (created_at DESC, id DESC)
    svc = get_payment_service()
    tied_ts = "2026-11-28T12:00:00+00:00"
    tied_ids = [f"pg_tie_test_{idx:02d}" for idx in range(1, 6)]
    for tid in tied_ids:
        svc.seed_payment(
            PaymentRecord(
                id=tid,
                payer_id=DEMO_SALARIED_PAYER_ID,
                beneficiary_id="ben_demo_freshmart_groceries",
                amount_paise=50000,
                purpose="tie_break_test",
                idempotency_key=f"idem_{tid}",
                status=PaymentStatus.CANCELLED,
                tier=0,
                guardian_deadline=None,
                assigned_guardian_id=None,
                created_at=tied_ts,
            )
        )

    p_a = client.get("/api/v2/payments?q=tie_break_test&limit=2&offset=0", headers=headers).json()
    p_b = client.get("/api/v2/payments?q=tie_break_test&limit=2&offset=2", headers=headers).json()
    p_c = client.get("/api/v2/payments?q=tie_break_test&limit=2&offset=4", headers=headers).json()
    combined = [r["id"] for r in (*p_a, *p_b, *p_c)]
    assert combined == sorted(tied_ids, reverse=True)


def test_recipient_familiarity_endpoint_agrees_with_risk_history_context():
    client = _make_client()
    token = _issue_demo_token(client, role="payer", identity_tag="salaried")
    headers = {"Authorization": f"Bearer {token}"}

    eval_time = datetime(2026, 11, 16, 10, 0, 0, tzinfo=timezone.utc)
    svc = get_payment_service()
    ctx = extract_payer_history_context(
        svc,
        DEMO_SALARIED_PAYER_ID,
        beneficiary_id="ben_demo_elm_landlord",
        current_amount_paise=2200000,
        evaluation_time=eval_time,
    )
    assert ctx.is_new_beneficiary is False
    assert ctx.prior_transfers_to_beneficiary >= 2

    res = client.get(
        f"/api/v2/payments?beneficiary_id=ben_demo_elm_landlord&settled_only=true&before={eval_time.isoformat()}&limit=5",
        headers=headers,
    )
    assert res.status_code == 200
    assert int(res.headers["X-Total-Count"]) == ctx.prior_transfers_to_beneficiary
    assert all(r["status"] == "EXECUTED" for r in res.json())


def test_legacy_record_missing_timestamps_and_seeded_provenance_honesty():
    client = _make_client()
    token = _issue_demo_token(client, role="payer", identity_tag="student")
    headers = {"Authorization": f"Bearer {token}"}

    # Seeded historical payment events must NOT invent guardian approvals
    seeded_list = client.get("/api/v2/payments?limit=5", headers=headers).json()
    seeded_exec = next(r for r in seeded_list if r["status"] == "EXECUTED")
    events_res = client.get(f"/api/v2/payments/{seeded_exec['id']}/events", headers=headers)
    assert events_res.status_code == 200
    event_types = [e["event_type"] for e in events_res.json()]
    assert "SYNTHETIC_HISTORY_IMPORTED" in event_types
    assert "GUARDIAN_DECISION" not in event_types
    assert "GUARDIAN_DECISION_RECORDED" not in event_types

    # Legacy EXECUTED payment seeded directly without a ledger entry or timestamp
    svc = get_payment_service()
    svc.seed_payment(
        PaymentRecord(
            id="pg_legacy_no_ledger_01",
            payer_id=DEMO_STUDENT_PAYER_ID,
            beneficiary_id="merchant_familiar",
            amount_paise=33000,
            purpose="purchase",
            idempotency_key="idem_legacy_01",
            status=PaymentStatus.EXECUTED,
            tier=0,
            guardian_deadline=None,
            assigned_guardian_id=None,
            created_at="",
        )
    )
    legacy_view = client.get("/api/v2/payments/pg_legacy_no_ledger_01", headers=headers)
    assert legacy_view.status_code == 200
    body = legacy_view.json()
    assert body["created_at"] is None
    assert body["confirmed_at"] is None
    # Must be None (unknown legacy outcome), NOT 0 and NOT unverified debit
    assert body["debited_amount_paise"] is None


def test_cross_payer_isolation_and_guardian_redaction_enforcement():
    client = _make_client()
    salaried_token = _issue_demo_token(client, role="payer", identity_tag="salaried")
    student_token = _issue_demo_token(client, role="payer", identity_tag="student")
    guardian_token = _issue_demo_token(client, role="guardian")

    salaried_headers = {"Authorization": f"Bearer {salaried_token}"}
    student_headers = {"Authorization": f"Bearer {student_token}"}
    guardian_headers = {"Authorization": f"Bearer {guardian_token}"}

    salaried_payment = client.get("/api/v2/payments?limit=1", headers=salaried_headers).json()[0]
    salaried_id = salaried_payment["id"]

    # Cross-payer read & events must be denied with 403
    assert client.get(f"/api/v2/payments/{salaried_id}", headers=student_headers).status_code == 403
    assert client.get(f"/api/v2/payments/{salaried_id}/events", headers=student_headers).status_code == 403
    student_ids = {r["id"] for r in client.get("/api/v2/payments?limit=100", headers=student_headers).json()}
    assert salaried_id not in student_ids

    # Guardian cannot probe payer history via search, status, or beneficiary filters
    assert client.get("/api/v2/payments?q=FreshMart", headers=guardian_headers).status_code == 403
    assert client.get("/api/v2/payments?beneficiary_id=ben_demo_elm_landlord", headers=guardian_headers).status_code == 403
    assert client.get("/api/v2/payments?settled_only=true", headers=guardian_headers).status_code == 403

    # Trigger a Tier 3 guardian review and verify guardian list & detail remain strictly RedactedPaymentView
    coerced = client.post(
        "/api/v2/payments",
        headers=salaried_headers,
        json={
            "beneficiary_id": "ben_demo_verification_desk_99",
            "amount_paise": 3500000,
            "purpose": "urgent kyc verification penalty",
            "idempotency_key": "phase2-guardian-redaction-1",
        },
    )
    assert coerced.status_code == 201
    review_id = coerced.json()["id"]
    assert coerced.json()["status"] == "AWAITING_GUARDIAN"

    g_list = client.get("/api/v2/payments", headers=guardian_headers)
    assert g_list.status_code == 200
    for row in g_list.json():
        assert set(row.keys()) == {"id", "status", "tier", "guardian_deadline", "message"}

    g_detail = client.get(f"/api/v2/payments/{review_id}", headers=guardian_headers)
    assert g_detail.status_code == 200
    assert set(g_detail.json().keys()) == {"id", "status", "tier", "guardian_deadline", "message"}
