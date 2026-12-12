"""Durable SQLite integration tests for Tier 3 Guardian Timeout Guidance & Idempotent Retry."""

from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.main import create_app
from app.models.database import Base
from app.models.payment import Payment
from app.services.guardian_service import get_guardian_service

import app.models.account  # noqa: F401
import app.models.audit  # noqa: F401
import app.models.idempotency  # noqa: F401
import app.models.identity  # noqa: F401
import app.models.ledger  # noqa: F401
import app.models.payment  # noqa: F401
import app.models.safe_lock  # noqa: F401
import app.models.user  # noqa: F401


def _build_sqlite_session_factory():
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        Base.metadata.create_all(engine)
    except Exception as exc:
        if exc.__class__.__name__ == "OfflineViolation":
            pytest.skip("Offline SQLAlchemy guard active in combined suite; run with `pytest -c NUL`")
        raise
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


def test_durable_sqlite_timeout_zero_debit_late_approval_and_idempotent_retry():
    get_guardian_service().reset_for_testing()
    session_factory = _build_sqlite_session_factory()
    settings = Settings(
        environment="local",
        mode="mock",
        allow_demo_auth=True,
        allow_demo_admin=True,
    )
    client = TestClient(create_app(settings=settings, session_factory=session_factory))

    payer_token = client.post(
        "/api/v2/demo/session",
        json={"role": "payer", "identity_tag": "student"},
    ).json()["token"]
    guardian_token = client.post(
        "/api/v2/demo/session",
        json={"role": "guardian", "sample": True},
    ).json()["token"]

    p_headers = {"Authorization": f"Bearer {payer_token}"}
    g_headers = {"Authorization": f"Bearer {guardian_token}"}

    initial_balance = client.get("/api/v2/account/balance", headers=p_headers).json()["balance_paise"]

    created = client.post(
        "/api/v2/payments",
        headers=p_headers,
        json={
            "beneficiary_id": "supplier_new",
            "amount_paise": 5_500_000,
            "purpose": "kyc_verification",
            "idempotency_key": "durable-timeout-1",
        },
    ).json()
    assert created["status"] == "AWAITING_GUARDIAN"
    assert created["debited_amount_paise"] == 0
    path = f"/api/v2/payments/{created['id']}/risk"
    risk = client.get(path, headers=p_headers).json()
    assert risk["risk_score"] == created["risk_score"]
    assert risk["evaluation"]["purpose_cues"] == []
    assert "attempts_in_window" in risk["evaluation"]
    guardian = client.get(path, headers=g_headers)
    assert guardian.status_code == 200
    assert "evaluation" not in guardian.json()
    assert "risk_score" not in guardian.json()
    review_path = f"/api/v2/payments/{created['id']}/guardian-review"
    review = client.get(review_path, headers=g_headers)
    assert review.status_code == 200, review.text
    assert review.json()["amount_paise"] == created["amount_paise"]
    assert review.json()["purpose"] == created["purpose"]
    assert review.json()["evaluation"] == risk["evaluation"]
    assert "beneficiary_id" not in review.json()
    assert client.get(review_path, headers=p_headers).status_code == 403
    assert client.get(review_path).status_code == 401



    # Backdate guardian_deadline in SQLite so server_now >= guardian_deadline
    with session_factory() as db:
        row = db.query(Payment).filter(Payment.id == created["id"]).one()
        row.guardian_deadline = datetime.now(timezone.utc) - timedelta(seconds=2)
        db.commit()

    # Late guardian approval transitions atomically to AWAITING_FALLBACK_REVIEW with HTTP 409
    late_res = client.post(
        f"/api/v2/payments/{created['id']}/guardian/decision",
        headers=g_headers,
        json={"approved": True},
    )
    assert late_res.status_code == 409
    assert late_res.json()["status"] == "AWAITING_FALLBACK_REVIEW"

    # Refresh confirms AWAITING_FALLBACK_REVIEW and zero moved funds
    after = client.get(f"/api/v2/payments/{created['id']}", headers=p_headers).json()
    assert after["status"] == "AWAITING_FALLBACK_REVIEW"
    assert after["debited_amount_paise"] == 0
    assert client.get("/api/v2/account/balance", headers=p_headers).json()["balance_paise"] == initial_balance

    # Repeated retry taps reusing the same idempotency key return the exact same child payment without version drift
    retry_key = "retry:durable-timeout-1:tap-1"
    r1 = client.post(
        f"/api/v2/payments/{created['id']}/retry",
        headers=p_headers,
        json={"idempotency_key": retry_key},
    )
    r2 = client.post(
        f"/api/v2/payments/{created['id']}/retry",
        headers=p_headers,
        json={"idempotency_key": retry_key},
    )
    assert r1.status_code == 201, r1.text
    assert r2.status_code == 201, r2.text
    c1, c2 = r1.json(), r2.json()
    assert c1["id"] == c2["id"]
    assert c1["version"] == c2["version"]
    assert c1["parent_payment_id"] == created["id"]
    assert "RETRY_OF_PARENT" in c1["reason_codes"]

    # Original request remains unpaid and balance unchanged
    orig = client.get(f"/api/v2/payments/{created['id']}", headers=p_headers).json()
    assert orig["status"] == "AWAITING_FALLBACK_REVIEW"
    assert orig["debited_amount_paise"] == 0
    assert client.get("/api/v2/account/balance", headers=p_headers).json()["balance_paise"] == initial_balance
