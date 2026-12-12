"""Durable SQLite integration tests for Phase 2 Payment History & Details."""

from datetime import datetime, timezone
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.main import create_app
from app.models.database import Base
from app.models.payment import Payment
from app.services.durable_payment_engine import DurablePaymentEngine
from app.services.guardian_service import get_guardian_service
from app.services.history_context import extract_payer_history_context
from synthetic_data.demo_histories import DEMO_SALARIED_PAYER_ID, DEMO_STUDENT_PAYER_ID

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


def test_durable_sqlite_history_filters_tie_breaking_debit_outcomes_and_isolation():
    get_guardian_service().reset_for_testing()
    session_factory = _build_sqlite_session_factory()
    settings = Settings(
        environment="local",
        mode="mock",
        allow_demo_auth=True,
        allow_demo_admin=True,
    )
    client = TestClient(create_app(settings=settings, session_factory=session_factory))

    salaried_token = client.post(
        "/api/v2/demo/session",
        json={"role": "payer", "identity_tag": "salaried"},
    ).json()["token"]
    student_token = client.post(
        "/api/v2/demo/session",
        json={"role": "payer", "identity_tag": "student"},
    ).json()["token"]
    cold_token = client.post(
        "/api/v2/demo/session",
        json={"role": "payer", "identity_tag": "cold_start"},
    ).json()["token"]
    guardian_token = client.post(
        "/api/v2/demo/session",
        json={"role": "guardian", "sample": True},
    ).json()["token"]

    s_headers = {"Authorization": f"Bearer {salaried_token}"}
    st_headers = {"Authorization": f"Bearer {student_token}"}
    c_headers = {"Authorization": f"Bearer {cold_token}"}
    g_headers = {"Authorization": f"Bearer {guardian_token}"}

    # 1. Cold-start has 0 records; salaried has 90-day seeded history
    cold_list = client.get("/api/v2/payments", headers=c_headers)
    assert cold_list.status_code == 200
    assert cold_list.json() == []
    assert cold_list.headers["X-Total-Count"] == "0"

    sal_list = client.get("/api/v2/payments?limit=10", headers=s_headers)
    assert sal_list.status_code == 200
    assert int(sal_list.headers["X-Total-Count"]) >= 30
    exec_seed = next(r for r in sal_list.json() if r["status"] == "EXECUTED")
    assert exec_seed["debited_amount_paise"] == exec_seed["amount_paise"]
    assert exec_seed["provenance"] == "synthetic_90d_history_seed"

    # Seeded audit timeline uses historical timestamp and does not fabricate guardian decisions
    ev_res = client.get(f"/api/v2/payments/{exec_seed['id']}/events", headers=s_headers)
    assert ev_res.status_code == 200
    evs = ev_res.json()
    assert any(e["event_type"] == "SYNTHETIC_HISTORY_IMPORTED" for e in evs)
    assert all("GUARDIAN" not in e["event_type"] for e in evs)

    # 2. Live payment creation + confirmation updates durable ledger & debited_amount_paise
    created = client.post(
        "/api/v2/payments",
        headers=s_headers,
        json={
            "beneficiary_id": "ben_demo_freshmart_groceries",
            "amount_paise": 99000,
            "purpose": "groceries",
            "idempotency_key": "durable-phase2-live-1",
        },
    ).json()
    assert created["status"] == "READY_TO_EXECUTE"
    assert created["debited_amount_paise"] == 0

    confirmed = client.post(
        f"/api/v2/payments/{created['id']}/confirm",
        headers=s_headers,
        json={"idempotency_key": "durable-phase2-confirm-1"},
    )
    assert confirmed.status_code == 200
    after_detail = client.get(f"/api/v2/payments/{created['id']}", headers=s_headers).json()
    assert after_detail["status"] == "EXECUTED"
    assert after_detail["debited_amount_paise"] == 99000
    assert after_detail["confirmed_at"] is not None

    # 3. Equal-timestamp tie-breaking + legacy EXECUTED without ledger entry
    tied_dt = datetime(2026, 11, 28, 15, 0, 0, tzinfo=timezone.utc)
    with session_factory() as db:
        for idx in range(1, 5):
            db.add(
                Payment(
                    id=f"pg_sql_tie_{idx:02d}",
                    payer_id=DEMO_SALARIED_PAYER_ID,
                    beneficiary_id="ben_demo_elm_landlord",
                    amount_paise=40000,
                    purpose="sql_tie_test",
                    status="CANCELLED",
                    tier=0,
                    risk_score=0,
                    reason_codes=[],
                    idempotency_key=f"idem_sql_tie_{idx:02d}",
                    version=1,
                    created_at=tied_dt,
                    updated_at=tied_dt,
                )
            )
        db.add(
            Payment(
                id="pg_sql_legacy_exec",
                payer_id=DEMO_STUDENT_PAYER_ID,
                beneficiary_id="merchant_familiar",
                amount_paise=25000,
                purpose="legacy_test",
                status="EXECUTED",
                tier=0,
                risk_score=0,
                reason_codes=[],
                idempotency_key="idem_sql_legacy_exec",
                version=2,
                created_at=tied_dt,
                updated_at=tied_dt,
            )
        )
        db.commit()

    p1 = client.get("/api/v2/payments?q=sql_tie_test&limit=2&offset=0", headers=s_headers).json()
    p2 = client.get("/api/v2/payments?q=sql_tie_test&limit=2&offset=2", headers=s_headers).json()
    assert [r["id"] for r in (*p1, *p2)] == [
        "pg_sql_tie_04",
        "pg_sql_tie_03",
        "pg_sql_tie_02",
        "pg_sql_tie_01",
    ]

    legacy_detail = client.get("/api/v2/payments/pg_sql_legacy_exec", headers=st_headers).json()
    assert legacy_detail["debited_amount_paise"] is None

    # 4. Recipient familiarity agreement with DurablePaymentEngine
    eval_cutoff = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)
    with session_factory() as db:
        ctx = extract_payer_history_context(
            DurablePaymentEngine(db),
            DEMO_SALARIED_PAYER_ID,
            beneficiary_id="ben_demo_freshmart_groceries",
            current_amount_paise=100000,
            evaluation_time=eval_cutoff,
        )
    fam_res = client.get(
        f"/api/v2/payments?beneficiary_id=ben_demo_freshmart_groceries&settled_only=true&before={eval_cutoff.isoformat()}&limit=5",
        headers=s_headers,
    )
    assert int(fam_res.headers["X-Total-Count"]) == ctx.prior_transfers_to_beneficiary

    # 5. Cross-payer 403 & Guardian filter restriction
    assert client.get(f"/api/v2/payments/{created['id']}", headers=st_headers).status_code == 403
    assert client.get("/api/v2/payments?q=FreshMart", headers=g_headers).status_code == 403
