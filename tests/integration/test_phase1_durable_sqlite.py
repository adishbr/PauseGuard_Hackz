"""SQLAlchemy durable-engine integration verification for Phase 1 synthetic histories.

When invoked standalone (`python -m pytest -o addopts="" tests/integration/test_phase1_durable_sqlite.py`),
runs full SQLite in-memory ORM tables through `DurablePaymentEngine` for:
1. Idempotent 90-day history seeding, ledger reconciliation, and SHA-256 audit hash-chain integrity.
2. Ordinary V5 signup emptiness and demo-only reset isolation.
3. All 7 required demonstration cases end-to-end against SQLAlchemy ORM tables.

When collected alongside `backend/tests/conftest.py` (which enforces `OfflineViolation` on any
SQLAlchemy `Engine.connect` in foundation runs), skips cleanly without tampering with offline guards.
"""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import Settings
from app.main import create_app
from app.models.metadata import metadata
from app.services.guardian_service import get_guardian_service
from app.services.payment_service import get_payment_service
from backend.tests.test_phase1_synthetic_histories import (
    test_all_seven_demonstration_cases_end_to_end as _verify_seven_cases,
    test_seeding_idempotency_balance_reconciliation_audit_and_demo_reset as _verify_seed_and_reset,
)


@pytest.fixture
def durable_sqlite_client():
    get_guardian_service().reset_for_testing()
    get_payment_service().reset_for_testing()
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    try:
        metadata.create_all(engine)
    except AssertionError as exc:
        if exc.__class__.__name__ == "OfflineViolation":
            engine.dispose()
            pytest.skip(
                "SQLAlchemy Engine.connect disabled by backend/tests/conftest.py offline foundation guard; "
                "run `pytest -c NUL tests/integration/test_phase1_durable_sqlite.py` standalone for SQLite ORM verification."
            )
        raise
    factory = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)
    app = create_app(
        Settings(environment="local", mode="mock", allow_demo_auth=True, allow_demo_admin=True),
        session_factory=factory,
    )
    with TestClient(app) as client:
        yield client
    engine.dispose()
    get_guardian_service().reset_for_testing()
    get_payment_service().reset_for_testing()


def test_durable_sqlalchemy_seeding_idempotency_reconciliation_and_reset(durable_sqlite_client: TestClient):
    _verify_seed_and_reset(durable_sqlite_client)


def test_durable_sqlalchemy_all_seven_demonstration_cases(durable_sqlite_client: TestClient):
    _verify_seven_cases(durable_sqlite_client)
