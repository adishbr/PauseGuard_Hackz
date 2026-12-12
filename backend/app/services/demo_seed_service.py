"""Idempotent demo payer history provisioning and explicit demo-only reset service.

Supports BOTH storage architectures in PauseGuard:
1. `PaymentService` (in-memory mock mode when `session_factory is None`).
2. `DurablePaymentEngine` (SQLAlchemy ORM mode for SQLite / PostgreSQL).

INVARIANTS:
- Ordinary V5 user signups (`/api/v2/auth/signup`) never invoke this seeder and remain empty.
- Re-running `seed_demo_histories` is strictly idempotent: avoids duplicate payments/ledger entries,
  does not double-debit balances, and preserves any subsequent live payments created by demo users.
- `reset_demo_histories` is explicit and strictly scoped to `DEMO_PROFILE_USER_IDS`, preserving all
  non-demo accounts, balances, payments, ledger entries, and audit chain integrity.
- Settled ledger debits exist only for `EXECUTED` payments; `starting_balance - settled_debits == balance`.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from typing import Any, Iterable, Optional
from uuid import UUID, uuid5, NAMESPACE_DNS

from app.auth.identities import SYNTHETIC_GUARDIAN_ID
from app.models.roles import UserRole
from app.services.guardian_service import GuardianIdentityEvidence, get_guardian_service
from app.services.history_context import PayerPolicyMetadata
from app.services.payment_guards import PaymentStatus, TrustedActorContext
from intelligence.schemas.risk_signals import AccountProfileType
from synthetic_data.demo_histories import (
    DEFAULT_DEMO_REFERENCE_TIME,
    DEFAULT_DEMO_SEED,
    DEMO_PAYER_PROFILES,
    DEMO_PROFILE_USER_IDS,
    SYNTHETIC_PROVENANCE_TAG,
    DemoPayerProfileSpec,
    GeneratedDemoProfileBundle,
    generate_demo_profile_history,
    generate_synthetic_network_edges,
)


def _resolve_profile_keys(profile_keys: Optional[Iterable[str]]) -> list[str]:
    if profile_keys is None:
        return list(DEMO_PAYER_PROFILES.keys())
    resolved: list[str] = []
    for key in profile_keys:
        if key not in DEMO_PAYER_PROFILES:
            raise ValueError(f"Unknown demo profile {key!r}; allowed: {sorted(DEMO_PAYER_PROFILES)}")
        if key not in resolved:
            resolved.append(key)
    return resolved


def _ensure_guardian_enrollment_runtime(spec: DemoPayerProfileSpec) -> None:
    if not spec.enroll_default_guardian:
        return
    g_svc = get_guardian_service()
    g_svc.register_verified_guardian(
        GuardianIdentityEvidence(
            guardian_id=SYNTHETIC_GUARDIAN_ID,
            is_verified=True,
            method="trusted_backend_verification",
        )
    )
    g_svc.activate_verified_invitation_link(
        enrollment_id=uuid5(NAMESPACE_DNS, f"demo-enrollment:{spec.user_id}"),
        payer_id=spec.user_id,
        guardian_id=SYNTHETIC_GUARDIAN_ID,
        relationship="family",
        notification_channel="in_app",
        role_slot="primary",
    )


def seed_demo_histories(
    engine: Any,
    *,
    seed: int = DEFAULT_DEMO_SEED,
    reference_time: datetime = DEFAULT_DEMO_REFERENCE_TIME,
    profile_keys: Optional[Iterable[str]] = None,
    count_overrides: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """Idempotently provision designated fictional demo profiles and 90-day histories."""
    keys = _resolve_profile_keys(profile_keys)
    overrides = count_overrides or {}
    network_edges = generate_synthetic_network_edges(reference_time=reference_time)

    if hasattr(engine, "set_network_edges"):
        engine.set_network_edges(network_edges)

    bundles: dict[str, GeneratedDemoProfileBundle] = {
        k: generate_demo_profile_history(
            k,
            seed=seed,
            reference_time=reference_time,
            record_count=overrides.get(k),
        )
        for k in keys
    }

    session = getattr(engine, "session", None)
    if session is not None:
        return _seed_durable_engine(engine, bundles, seed=seed, reference_time=reference_time)
    return _seed_in_memory_service(engine, bundles, seed=seed, reference_time=reference_time)


def _seed_in_memory_service(
    service: Any,
    bundles: dict[str, GeneratedDemoProfileBundle],
    *,
    seed: int,
    reference_time: datetime,
) -> dict[str, Any]:
    from app.services.payment_service import PaymentRecord

    summaries: dict[str, Any] = {}
    with service._lock:
        audit_chain = service.get_audit_chain()

        for key, bundle in bundles.items():
            spec = bundle.spec
            _ensure_guardian_enrollment_runtime(spec)
            prof_enum = AccountProfileType(spec.account_profile_type)
            meta = PayerPolicyMetadata(
                profile_type=prof_enum,
                notification_preference_paise=spec.notification_preference_paise,
                starting_balance_paise=spec.starting_balance_paise,
                profile_key=spec.profile_key,
                is_synthetic=True,
            )
            service.set_payer_policy_metadata(spec.user_id, meta)

            if spec.user_id not in service._safe_lock_states:
                service._safe_lock_states[spec.user_id] = False

            if spec.user_id not in service._accounts:
                service._accounts[spec.user_id] = spec.starting_balance_paise
                audit_chain.append(
                    "DEMO_PROFILE_PROVISIONED",
                    {
                        "payer_id": str(spec.user_id),
                        "profile_key": spec.profile_key,
                        "account_profile_type": spec.account_profile_type,
                        "starting_balance_paise": spec.starting_balance_paise,
                        "notification_preference_paise": spec.notification_preference_paise,
                        "is_synthetic": True,
                        "provenance": SYNTHETIC_PROVENANCE_TAG,
                    },
                )

            inserted_payments = 0
            skipped_existing = 0
            inserted_ledger = 0
            existing_ledger_keys = {e["idempotency_key"] for e in service._ledger_entries}

            for hist in bundle.payments:
                if hist.payment_id in service._payments:
                    skipped_existing += 1
                    continue

                rec = PaymentRecord(
                    id=hist.payment_id,
                    payer_id=hist.payer_id,
                    beneficiary_id=hist.beneficiary_id,
                    amount_paise=hist.amount_paise,
                    purpose=hist.purpose,
                    idempotency_key=hist.idempotency_key,
                    status=PaymentStatus(hist.status),
                    tier=hist.tier,
                    guardian_deadline=None,
                    assigned_guardian_id=None,
                    created_at=hist.created_at.isoformat(),
                    version=2 if hist.status == "EXECUTED" else 1,
                    confirmed_at=hist.confirmed_at.isoformat() if hist.confirmed_at else None,
                    reason_codes=list(hist.reason_codes),
                    risk_score=hist.risk_score,
                    is_synthetic=True,
                    provenance=hist.provenance,
                )
                service._payments[rec.id] = rec
                service._idempotency_index[(rec.payer_id, rec.idempotency_key)] = rec.id
                inserted_payments += 1

                if hist.status == "EXECUTED":
                    debit_key = f"debit_{hist.payment_id}_{hist.idempotency_key}"
                    if debit_key not in existing_ledger_keys:
                        if service._accounts[spec.user_id] < hist.amount_paise:
                            raise ValueError(f"Insufficient starting balance while seeding {spec.profile_key}")
                        service._accounts[spec.user_id] -= hist.amount_paise
                        service._ledger_entries.append(
                            {
                                "id": str(uuid5(NAMESPACE_DNS, debit_key)),
                                "payment_id": hist.payment_id,
                                "account_id": str(spec.user_id),
                                "amount_paise": hist.amount_paise,
                                "entry_type": "DEBIT",
                                "idempotency_key": debit_key,
                                "created_at": (hist.confirmed_at or hist.created_at).isoformat(),
                                "is_synthetic": True,
                                "provenance": hist.provenance,
                            }
                        )
                        existing_ledger_keys.add(debit_key)
                        inserted_ledger += 1

                audit_chain.append(
                    "SYNTHETIC_HISTORY_IMPORTED",
                    {
                        "payment_id": hist.payment_id,
                        "payer_id": str(hist.payer_id),
                        "profile_key": spec.profile_key,
                        "beneficiary_id": hist.beneficiary_id,
                        "amount_paise": hist.amount_paise,
                        "status": hist.status,
                        "settled_debit_paise": hist.settled_debit_paise,
                        "historical_created_at": hist.created_at.isoformat(),
                        "seed": seed,
                        "is_synthetic": True,
                        "provenance": hist.provenance,
                    },
                )

            current_balance, ledger_count = service.get_account_balance_info(spec.user_id)
            total_payer_payments = sum(1 for r in service._payments.values() if r.payer_id == spec.user_id)
            summaries[key] = {
                "profile_key": spec.profile_key,
                "user_id": str(spec.user_id),
                "display_name": spec.display_name,
                "contact": spec.contact,
                "account_profile_type": spec.account_profile_type,
                "starting_balance_paise": spec.starting_balance_paise,
                "current_balance_paise": current_balance,
                "inserted_payments": inserted_payments,
                "skipped_existing_payments": skipped_existing,
                "inserted_ledger_entries": inserted_ledger,
                "total_payments_for_payer": total_payer_payments,
                "total_ledger_entries_for_payer": ledger_count,
                "is_synthetic": True,
            }

    return {
        "seeded": True,
        "mode": "in_memory_mock",
        "seed": seed,
        "reference_time": reference_time.isoformat(),
        "profiles": summaries,
    }


def _seed_durable_engine(
    engine: Any,
    bundles: dict[str, GeneratedDemoProfileBundle],
    *,
    seed: int,
    reference_time: datetime,
) -> dict[str, Any]:
    from app.models.account import MockAccount
    from app.models.audit import AuditEvent
    from app.models.ledger import LedgerEntry
    from app.models.payment import Payment
    from app.models.safe_lock import SafeLockState
    from app.models.user import RoleBinding, SyntheticUser

    session = engine.session
    summaries: dict[str, Any] = {}

    # Ensure synthetic guardian user row exists for FK constraints
    guardian_user = session.query(SyntheticUser).filter(SyntheticUser.id == SYNTHETIC_GUARDIAN_ID).one_or_none()
    if guardian_user is None:
        session.add(SyntheticUser(id=SYNTHETIC_GUARDIAN_ID, created_at=reference_time))
        session.flush()
        session.add(RoleBinding(user_id=SYNTHETIC_GUARDIAN_ID, role=UserRole.GUARDIAN, created_at=reference_time))
        session.flush()

    for key, bundle in bundles.items():
        spec = bundle.spec
        _ensure_guardian_enrollment_runtime(spec)
        actor = TrustedActorContext(user_id=spec.user_id, roles=frozenset({UserRole.PAYER}))

        user_row = session.query(SyntheticUser).filter(SyntheticUser.id == spec.user_id).one_or_none()
        if user_row is None:
            session.add(SyntheticUser(id=spec.user_id, created_at=reference_time))
            session.flush()
            session.add(RoleBinding(user_id=spec.user_id, role=UserRole.PAYER, created_at=reference_time))
            session.flush()

        safe_lock = session.query(SafeLockState).filter(SafeLockState.payer_id == spec.user_id).one_or_none()
        if safe_lock is None:
            session.add(
                SafeLockState(
                    payer_id=spec.user_id,
                    is_locked=False,
                    version=1,
                    created_at=reference_time,
                    updated_at=reference_time,
                )
            )
            session.flush()

        account = session.query(MockAccount).filter(MockAccount.owner_id == spec.user_id).one_or_none()
        if account is None:
            account = MockAccount(
                id=uuid5(NAMESPACE_DNS, f"demo-account:{spec.user_id}"),
                owner_id=spec.user_id,
                balance_paise=spec.starting_balance_paise,
                version=1,
                created_at=reference_time,
                updated_at=reference_time,
            )
            session.add(account)
            session.flush()

        provision_ev = (
            session.query(AuditEvent)
            .filter(
                AuditEvent.actor_id == spec.user_id,
                AuditEvent.event_type == "DEMO_PROFILE_PROVISIONED",
            )
            .first()
        )
        if provision_ev is None:
            engine._append_audit_event(
                event_type="DEMO_PROFILE_PROVISIONED",
                actor=actor,
                payment_id=None,
                payload={
                    "profile_key": spec.profile_key,
                    "account_profile_type": spec.account_profile_type,
                    "starting_balance_paise": spec.starting_balance_paise,
                    "notification_preference_paise": spec.notification_preference_paise,
                    "is_synthetic": True,
                    "provenance": SYNTHETIC_PROVENANCE_TAG,
                },
            )

        inserted_payments = 0
        skipped_existing = 0
        inserted_ledger = 0

        for hist in bundle.payments:
            existing = session.query(Payment).filter(Payment.id == hist.payment_id).one_or_none()
            if existing is not None:
                skipped_existing += 1
                continue

            pay_row = Payment(
                id=hist.payment_id,
                payer_id=hist.payer_id,
                beneficiary_id=hist.beneficiary_id,
                amount_paise=hist.amount_paise,
                purpose=hist.purpose,
                status=hist.status,
                tier=hist.tier,
                risk_score=hist.risk_score,
                reason_codes=list(hist.reason_codes),
                idempotency_key=hist.idempotency_key,
                assigned_guardian_id=None,
                guardian_deadline=None,
                version=2 if hist.status == "EXECUTED" else 1,
                created_at=hist.created_at,
                updated_at=hist.confirmed_at or hist.created_at,
            )
            session.add(pay_row)
            session.flush()
            inserted_payments += 1

            if hist.status == "EXECUTED":
                debit_key = f"debit_{hist.payment_id}_{hist.idempotency_key}"
                existing_led = (
                    session.query(LedgerEntry).filter(LedgerEntry.idempotency_key == debit_key).one_or_none()
                )
                if existing_led is None:
                    if account.balance_paise < hist.amount_paise:
                        raise ValueError(f"Insufficient starting balance while seeding {spec.profile_key}")
                    account.balance_paise -= hist.amount_paise
                    account.version += 1
                    session.add(
                        LedgerEntry(
                            id=uuid5(NAMESPACE_DNS, debit_key),
                            payment_id=hist.payment_id,
                            account_id=account.id,
                            amount_paise=hist.amount_paise,
                            entry_type="DEBIT",
                            idempotency_key=debit_key,
                            created_at=hist.confirmed_at or hist.created_at,
                        )
                    )
                    session.flush()
                    inserted_ledger += 1

            engine._append_audit_event(
                event_type="SYNTHETIC_HISTORY_IMPORTED",
                actor=actor,
                payment_id=hist.payment_id,
                payload={
                    "profile_key": spec.profile_key,
                    "beneficiary_id": hist.beneficiary_id,
                    "amount_paise": hist.amount_paise,
                    "status": hist.status,
                    "settled_debit_paise": hist.settled_debit_paise,
                    "historical_created_at": hist.created_at.isoformat(),
                    "seed": seed,
                    "is_synthetic": True,
                    "provenance": hist.provenance,
                },
            )

        current_balance, ledger_count = engine.get_account_balance_info(spec.user_id)
        total_payer_payments = session.query(Payment).filter(Payment.payer_id == spec.user_id).count()
        summaries[key] = {
            "profile_key": spec.profile_key,
            "user_id": str(spec.user_id),
            "display_name": spec.display_name,
            "contact": spec.contact,
            "account_profile_type": spec.account_profile_type,
            "starting_balance_paise": spec.starting_balance_paise,
            "current_balance_paise": current_balance,
            "inserted_payments": inserted_payments,
            "skipped_existing_payments": skipped_existing,
            "inserted_ledger_entries": inserted_ledger,
            "total_payments_for_payer": total_payer_payments,
            "total_ledger_entries_for_payer": ledger_count,
            "is_synthetic": True,
        }

    return {
        "seeded": True,
        "mode": "durable_sqlalchemy",
        "seed": seed,
        "reference_time": reference_time.isoformat(),
        "profiles": summaries,
    }


def reset_demo_histories(
    engine: Any,
    *,
    seed: int = DEFAULT_DEMO_SEED,
    reference_time: datetime = DEFAULT_DEMO_REFERENCE_TIME,
    profile_keys: Optional[Iterable[str]] = None,
    count_overrides: Optional[dict[str, int]] = None,
) -> dict[str, Any]:
    """Explicitly purge ONLY designated demo-profile records and re-seed reproducibly.

    Strictly preserves non-demo accounts, balances, payments, ledger entries, and audit chain validity.
    """
    keys = _resolve_profile_keys(profile_keys)
    target_user_ids = frozenset(DEMO_PAYER_PROFILES[k].user_id for k in keys)
    if not target_user_ids.issubset(DEMO_PROFILE_USER_IDS):
        raise ValueError("Demo reset strictly refuses non-demo user IDs")

    session = getattr(engine, "session", None)
    if session is not None:
        _purge_durable_demo_records(engine, target_user_ids)
    else:
        _purge_in_memory_demo_records(engine, target_user_ids)

    seeded = seed_demo_histories(
        engine,
        seed=seed,
        reference_time=reference_time,
        profile_keys=keys,
        count_overrides=count_overrides,
    )
    seeded["reset_performed"] = True
    return seeded


def _purge_in_memory_demo_records(service: Any, target_user_ids: frozenset[UUID]) -> None:
    from safety.audit.audit_chain import AuditChain

    target_str_ids = {str(uid) for uid in target_user_ids}
    with service._lock:
        demo_payment_ids = {
            pid for pid, rec in service._payments.items() if rec.payer_id in target_user_ids
        }
        for pid in demo_payment_ids:
            service._payments.pop(pid, None)

        service._idempotency_index = {
            k: v for k, v in service._idempotency_index.items() if k[0] not in target_user_ids and v not in demo_payment_ids
        }
        service._confirm_idempotency_map = {
            k: v for k, v in service._confirm_idempotency_map.items() if k[0] not in demo_payment_ids
        }
        service._ledger_entries = [
            e
            for e in service._ledger_entries
            if e.get("account_id") not in target_str_ids and e.get("payment_id") not in demo_payment_ids
        ]
        service._appeals = {
            aid: ap
            for aid, ap in service._appeals.items()
            if ap.get("payer_id") not in target_user_ids and ap.get("payment_id") not in demo_payment_ids
        }
        for uid in target_user_ids:
            service._accounts.pop(uid, None)
            service._safe_lock_states[uid] = False
            if hasattr(service, "_payer_metadata"):
                service._payer_metadata.pop(uid, None)

        # Rebuild in-memory hash chain over preserved non-demo records + append explicit reset marker
        old_chain = service.get_audit_chain()
        rebuilt = AuditChain()
        for rec in old_chain.records:
            payer_ref = rec.data.get("payer_id")
            pay_ref = rec.data.get("payment_id")
            if payer_ref in target_str_ids or pay_ref in demo_payment_ids:
                continue
            rebuilt.append(rec.event_type, dict(rec.data))
        if not rebuilt.records:
            rebuilt.append("SYSTEM_START", {"status": "initialized"})
        rebuilt.append(
            "DEMO_HISTORY_RESET",
            {
                "reset_user_ids": sorted(target_str_ids),
                "is_synthetic": True,
            },
        )
        service._audit_chain = rebuilt


def _purge_durable_demo_records(engine: Any, target_user_ids: frozenset[UUID]) -> None:
    from app.models.account import MockAccount
    from app.models.audit import AuditEvent
    from app.models.idempotency import IdempotencyRecord
    from app.models.ledger import LedgerEntry
    from app.models.payment import GuardianDecision, Payment, PaymentAppeal
    from app.models.safe_lock import SafeLockState
    from app.services.durable_payment_engine import GENESIS_HASH, _compute_hash

    session = engine.session
    demo_payments = session.query(Payment).filter(Payment.payer_id.in_(target_user_ids)).all()
    demo_payment_ids = {p.id for p in demo_payments}
    demo_accounts = session.query(MockAccount).filter(MockAccount.owner_id.in_(target_user_ids)).all()
    demo_account_ids = {a.id for a in demo_accounts}

    # Remove child rows referencing demo payments/accounts ONLY
    if demo_payment_ids:
        session.query(GuardianDecision).filter(GuardianDecision.payment_id.in_(demo_payment_ids)).delete(
            synchronize_session=False
        )
        session.query(PaymentAppeal).filter(PaymentAppeal.payment_id.in_(demo_payment_ids)).delete(
            synchronize_session=False
        )
        session.query(LedgerEntry).filter(LedgerEntry.payment_id.in_(demo_payment_ids)).delete(
            synchronize_session=False
        )
    if demo_account_ids:
        session.query(LedgerEntry).filter(LedgerEntry.account_id.in_(demo_account_ids)).delete(
            synchronize_session=False
        )

    session.query(IdempotencyRecord).filter(IdempotencyRecord.caller_id.in_(target_user_ids)).delete(
        synchronize_session=False
    )

    # Purge demo-only audit events and re-link surviving non-demo audit events cleanly
    all_events = session.query(AuditEvent).order_by(AuditEvent.append_seq.asc()).all()
    for ev in all_events:
        if ev.actor_id in target_user_ids or (ev.payment_id and ev.payment_id in demo_payment_ids):
            session.delete(ev)
    session.flush()

    if demo_payment_ids:
        session.query(Payment).filter(Payment.id.in_(demo_payment_ids)).delete(synchronize_session=False)
    for acc in demo_accounts:
        session.delete(acc)
    for uid in target_user_ids:
        sl = session.query(SafeLockState).filter(SafeLockState.payer_id == uid).one_or_none()
        if sl is not None:
            sl.is_locked = False
    session.flush()

    surviving = session.query(AuditEvent).order_by(AuditEvent.append_seq.asc()).all()
    prev_hash = GENESIS_HASH
    for idx, ev in enumerate(surviving, start=1):
        ev.append_seq = idx
        ev.prev_hash = prev_hash
        ev.event_hash = _compute_hash(
            prev_hash,
            ev.event_type,
            ev.payment_id,
            ev.actor_id,
            ev.payload_json if ev.payload_json is not None else {},
        )
        prev_hash = ev.event_hash
    session.flush()

    reset_actor_id = sorted(target_user_ids, key=str)[0]
    engine._append_audit_event(
        event_type="DEMO_HISTORY_RESET",
        actor=TrustedActorContext(user_id=reset_actor_id, roles=frozenset({UserRole.PAYER})),
        payment_id=None,
        payload={
            "reset_user_ids": [str(u) for u in sorted(target_user_ids, key=str)],
            "is_synthetic": True,
        },
    )


def _cli_main() -> None:
    parser = argparse.ArgumentParser(description="Provision or reset PauseGuard synthetic 90-day demo histories.")
    parser.add_argument("--reset", action="store_true", help="Purge demo-only records before re-seeding.")
    parser.add_argument("--seed", type=int, default=DEFAULT_DEMO_SEED, help="Deterministic RNG seed.")
    args = parser.parse_args()

    from app.services.payment_service import get_payment_service

    svc = get_payment_service()
    if args.reset:
        result = reset_demo_histories(svc, seed=args.seed)
    else:
        result = seed_demo_histories(svc, seed=args.seed)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    _cli_main()
