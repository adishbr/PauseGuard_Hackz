"""Regression tests for Tier 3 Guardian Timeout Guidance, backup eligibility, and idempotent retry."""

from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.services.guardian_service import get_guardian_service
from app.services.payment_service import get_payment_service


@pytest.fixture(autouse=True)
def reset_timeout_services():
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


def _demo_token(client: TestClient, *, role: str, identity_tag: str | None = None) -> str:
    body: dict[str, object] = {"role": role}
    if identity_tag:
        body["identity_tag"] = identity_tag
    else:
        body["sample"] = True
    res = client.post("/api/v2/demo/session", json=body)
    assert res.status_code == 200, res.text
    return res.json()["token"]


def _backdate_deadline(payment_id: str, seconds_ago: int = 2) -> None:
    svc = get_payment_service()
    with svc._lock:
        svc._payments[payment_id].guardian_deadline = datetime.now(timezone.utc) - timedelta(
            seconds=seconds_ago
        )


def test_timeout_moves_zero_funds_blocks_late_approval_and_supports_idempotent_retry():
    client = _make_client()

    payer_tok = _demo_token(client, role="payer", identity_tag="student")
    guardian_tok = _demo_token(client, role="guardian")
    p_headers = {"Authorization": f"Bearer {payer_tok}"}
    g_headers = {"Authorization": f"Bearer {guardian_tok}"}

    initial_balance = client.get("/api/v2/account/balance", headers=p_headers).json()["balance_paise"]

    # Default demo student has primary guardian enrolled, no backup guardian
    g_status = client.get("/api/v2/guardian/status", headers=p_headers).json()
    assert g_status["has_guardian"] is True
    assert g_status["has_backup_guardian"] is False
    assert g_status["backup_enrollment"] is None

    # Create Tier 3 payment (₹55,000 to unfamiliar recipient -> Tier 3 AWAITING_GUARDIAN)
    created = client.post(
        "/api/v2/payments",
        headers=p_headers,
        json={
            "beneficiary_id": "supplier_new",
            "amount_paise": 5_500_000,
            "purpose": "kyc_verification",
            "idempotency_key": "timeout-guidance-test-1",
        },
    )
    assert created.status_code == 201, created.text
    payment = created.json()
    assert payment["status"] == "AWAITING_GUARDIAN"
    assert payment["tier"] == 3
    assert payment["debited_amount_paise"] == 0
    path = f"/api/v2/payments/{payment['id']}/risk"
    risk = client.get(path, headers=p_headers).json()
    assert risk["risk_score"] == payment["risk_score"]
    assert risk["evaluation"]["purpose_cues"] == []
    assert "attempts_in_window" in risk["evaluation"]
    guardian = client.get(path, headers=g_headers)
    assert guardian.status_code == 200
    assert "evaluation" not in guardian.json()
    assert "risk_score" not in guardian.json()
    review_path = f"/api/v2/payments/{payment['id']}/guardian-review"
    review = client.get(review_path, headers=g_headers)
    assert review.status_code == 200, review.text
    assert review.json()["amount_paise"] == payment["amount_paise"]
    assert review.json()["purpose"] == payment["purpose"]
    assert review.json()["evaluation"] == risk["evaluation"]
    assert "beneficiary_id" not in review.json()
    assert client.get(review_path, headers=p_headers).status_code == 403
    assert client.get(review_path).status_code == 401


    assert "RC_NEW_BENEFICIARY" in payment["reason_codes"]

    # Expire the 30-second deadline on the server; activate fallback
    _backdate_deadline(payment["id"], seconds_ago=2)
    fb = client.post(f"/api/v2/payments/{payment['id']}/fallback/activate", headers=p_headers, json={})
    assert fb.status_code == 200, fb.text
    assert fb.json()["status"] == "AWAITING_FALLBACK_REVIEW"
    assert fb.json()["can_authorize_payment"] is False

    # Late guardian approval cannot revive an expired review
    late = client.post(
        f"/api/v2/payments/{payment['id']}/guardian/decision",
        headers=g_headers,
        json={"approved": True},
    )
    assert late.status_code in (409, 422)

    # Refresh returns authoritative AWAITING_FALLBACK_REVIEW and zero moved funds
    refreshed = client.get(f"/api/v2/payments/{payment['id']}", headers=p_headers).json()
    assert refreshed["status"] == "AWAITING_FALLBACK_REVIEW"
    assert refreshed["debited_amount_paise"] == 0
    assert refreshed["fallback_activated_at"] is not None
    assert client.get("/api/v2/account/balance", headers=p_headers).json()["balance_paise"] == initial_balance

    # Backup failover is rejected cleanly when no backup guardian is enrolled
    no_backup = client.post(f"/api/v2/payments/{payment['id']}/fallback/backup", headers=p_headers, json={})
    assert no_backup.status_code == 409

    # Repeated taps reusing the same retry idempotency key create exactly ONE child payment
    retry_key = "retry:timeout-guidance-test-1:same-key"
    r1 = client.post(
        f"/api/v2/payments/{payment['id']}/retry",
        headers=p_headers,
        json={"idempotency_key": retry_key},
    )
    r2 = client.post(
        f"/api/v2/payments/{payment['id']}/retry",
        headers=p_headers,
        json={"idempotency_key": retry_key},
    )
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 201, r2.text
    child1 = r1.json()
    child2 = r2.json()
    assert child1["id"] == child2["id"]
    assert child1["id"] != payment["id"]
    assert child1["version"] == child2["version"]
    assert child1["parent_payment_id"] == payment["id"]
    assert child1["status"] == "AWAITING_GUARDIAN"
    assert "RC_NEW_BENEFICIARY" in child1["reason_codes"]
    assert "RETRY_OF_PARENT" in child1["reason_codes"]

    # Original payment remains unpaid in AWAITING_FALLBACK_REVIEW and balance is unchanged
    orig_after = client.get(f"/api/v2/payments/{payment['id']}", headers=p_headers).json()
    assert orig_after["status"] == "AWAITING_FALLBACK_REVIEW"
    assert orig_after["debited_amount_paise"] == 0
    assert client.get("/api/v2/account/balance", headers=p_headers).json()["balance_paise"] == initial_balance


def test_pre_deadline_approval_remains_valid_when_browser_checks_after_30s():
    client = _make_client()

    payer_tok = _demo_token(client, role="payer", identity_tag="student")
    guardian_tok = _demo_token(client, role="guardian")
    p_headers = {"Authorization": f"Bearer {payer_tok}"}
    g_headers = {"Authorization": f"Bearer {guardian_tok}"}

    created = client.post(
        "/api/v2/payments",
        headers=p_headers,
        json={
            "beneficiary_id": "supplier_new",
            "amount_paise": 5_500_000,
            "purpose": "kyc_verification",
            "idempotency_key": "predeadline-valid-approval-1",
        },
    ).json()
    assert created["status"] == "AWAITING_GUARDIAN"

    # Guardian approves BEFORE the 30s server deadline
    dec = client.post(
        f"/api/v2/payments/{created['id']}/guardian/decision",
        headers=g_headers,
        json={"approved": True},
    )
    assert dec.status_code == 200, dec.text
    assert dec.json()["target_status"] == "READY_TO_EXECUTE"

    # Simulate the deadline elapsing before the WebSocket update reaches the browser;
    # browser countdown hits 0 and sends fallback/activate
    _backdate_deadline(created["id"], seconds_ago=3)
    late_fb = client.post(f"/api/v2/payments/{created['id']}/fallback/activate", headers=p_headers, json={})
    assert late_fb.status_code == 409

    # Subsequent authoritative GET returns READY_TO_EXECUTE (approval remains valid; still unexecuted)
    current = client.get(f"/api/v2/payments/{created['id']}", headers=p_headers).json()
    assert current["status"] == "READY_TO_EXECUTE"
    assert current["debited_amount_paise"] == 0


def test_backup_guardian_status_and_failover_prevent_self_reroute():
    client = _make_client()

    def register_verified(email: str, role: str, name: str, doc: str) -> dict:
        s = client.post(
            "/api/v2/auth/signup",
            json={"email": email, "password": "StrongPassword123!", "full_name": name, "role": role},
        ).json()
        client.post(
            "/api/v2/auth/otp/verify",
            json={"challenge_id": s["challenge_id"], "otp_code": s["dev_otp_preview"]},
        )
        tok = client.post(
            "/api/v2/auth/login",
            json={"email": email, "password": "StrongPassword123!"},
        ).json()["access_token"]
        client.post(
            "/api/v2/identity/verify",
            headers={"Authorization": f"Bearer {tok}"},
            json={
                "provider": "synthetic_local_idp",
                "full_name": name,
                "synthetic_document_ref": doc,
                "consent_confirmed": True,
            },
        )
        return {"email": email, "token": tok}

    payer = register_verified("payer.backup@example.com", "payer", "Payer Backup", "DOC-PB-1")
    g_primary = register_verified("g1.backup@example.com", "guardian", "Primary G", "DOC-G1-1")
    g_backup = register_verified("g2.backup@example.com", "guardian", "Backup G", "DOC-G2-1")
    p_headers = {"Authorization": f"Bearer {payer['token']}"}

    for g_user, slot in ((g_primary, "primary"), (g_backup, "backup")):
        inv = client.post(
            "/api/v2/guardian/invitations",
            headers=p_headers,
            json={
                "guardian_email": g_user["email"],
                "relationship": "family",
                "role_slot": slot,
                "notification_channel": "in_app",
            },
        ).json()
        ch = client.post(
            "/api/v2/auth/otp/challenge",
            json={"contact": g_user["email"], "purpose": "guardian_invite", "channel": "email"},
        ).json()
        acc = client.post(
            f"/api/v2/guardian/invitations/{inv['invitation_id']}/accept",
            headers={"Authorization": f"Bearer {g_user['token']}"},
            json={
                "invite_token": inv["dev_invite_token_preview"],
                "otp_challenge_id": ch["challenge_id"],
                "otp_code": ch["dev_otp_preview"],
                "explicit_consent": True,
            },
        )
        assert acc.status_code == 200, acc.text

    gs = client.get("/api/v2/guardian/status", headers=p_headers).json()
    assert gs["has_guardian"] is True
    assert gs["has_backup_guardian"] is True
    assert gs["backup_enrollment"] is not None
    backup_gid = gs["backup_enrollment"]["guardian_id"]

    created = client.post(
        "/api/v2/payments",
        headers=p_headers,
        json={
            "beneficiary_id": "supplier_new",
            "amount_paise": 5_500_000,
            "purpose": "kyc_verification",
            "idempotency_key": "backup-failover-timeout-1",
        },
    ).json()
    assert created["status"] == "AWAITING_GUARDIAN"

    # Expire primary guardian window -> AWAITING_FALLBACK_REVIEW
    _backdate_deadline(created["id"], seconds_ago=2)
    fb1 = client.post(f"/api/v2/payments/{created['id']}/fallback/activate", headers=p_headers, json={})
    assert fb1.status_code == 200

    # Route to opted-in backup guardian -> fresh 30s AWAITING_GUARDIAN window
    routed = client.post(f"/api/v2/payments/{created['id']}/fallback/backup", headers=p_headers, json={})
    assert routed.status_code == 200, routed.text
    assert routed.json()["status"] == "AWAITING_GUARDIAN"
    assert routed.json()["assigned_guardian_id"] == backup_gid
    details_path = f"/api/v2/payments/{created['id']}/guardian-review"
    assert client.get(details_path, headers={"Authorization": f"Bearer {g_primary['token']}"}).status_code == 403
    assert client.get(details_path, headers={"Authorization": f"Bearer {g_backup['token']}"}).status_code == 200


    # If backup guardian also times out, cannot re-route backup to itself
    _backdate_deadline(created["id"], seconds_ago=2)
    fb2 = client.post(f"/api/v2/payments/{created['id']}/fallback/activate", headers=p_headers, json={})
    assert fb2.status_code == 200
    self_reroute = client.post(f"/api/v2/payments/{created['id']}/fallback/backup", headers=p_headers, json={})
    assert self_reroute.status_code == 409
