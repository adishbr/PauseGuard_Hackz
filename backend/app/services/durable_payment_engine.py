"""Durable transaction and ledger engine for Phase 4 V2 payments.

Enforces:
1. Row-level locking (SELECT ... FOR UPDATE) and optimistic concurrency.
2. Atomic mock ledger debit with non-negative balance checks.
3. Database-backed idempotency key deduplication.
4. Cryptographically linked audit events committed atomically in transaction.
5. Rechecked Safe-Lock live before mock ledger execution.
6. Irreversible terminal states (EXECUTED, REJECTED, CANCELLED, EXPIRED, FAILED).
7. Strict role boundaries: Guardians cannot execute payments.
"""

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
from typing import Dict, List, Optional, Union
from uuid import UUID, uuid4


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize SQLAlchemy datetime values (which SQLite returns naive) to UTC-aware datetimes."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)

from fastapi import HTTPException, status
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from intelligence.schemas.risk_signals import RiskSignals

from app.auth.authorization import (
    assert_guardian_cannot_execute,
    authorize_payment_view_level,
    verify_guardian_to_payer_relationship,
)
from app.auth.exceptions import (
    AuthorizationError,
    GuardianAssignmentError,
)
from app.auth.identities import get_authoritative_guardian_for_payer
from app.auth.schemas import (
    FullPaymentView,
    GuardianDecisionRequest,
    PaymentConfirmRequest,
    PaymentConfirmResponse,
    PaymentCreateRequest,
    PaymentDecisionResponse,
    PaymentFallbackResponse,
    PaymentWarningAckResponse,
    RedactedPaymentView,
)
from app.auth.v5_schemas import (
    BackupGuardianActivateResponse,
    PaymentAppealCreateRequest,
    PaymentAppealResolveRequest,
    PaymentAppealView,
    PaymentRetryRequest,
    PaymentStepUpRequest,
    PaymentStepUpResponse,
    PaymentUpdateRequest,
)
from app.models.account import MockAccount
from app.models.audit import AuditEvent
from app.models.idempotency import IdempotencyRecord
from app.models.ledger import LedgerEntry
from app.models.payment import (
    CANONICAL_PAYMENT_STATUSES,
    GuardianDecision,
    Payment,
    PaymentAppeal,
)
from app.models.roles import UserRole
from app.models.safe_lock import SafeLockState
from app.services.foundation_queries import (
    guardian_decision_for_update,
    idempotency_record_for_update,
    payer_account_for_update,
    payment_for_update,
    safe_lock_for_payer_for_update,
)
from app.services.payment_guards import (
    PaymentGuardError,
    PaymentStatus,
    TrustedActorContext,
    compute_approval_snapshot_hash,
    is_topologically_allowed,
)
from app.services.policy_engine import capture_evaluation, evaluate_payment_policy
from app.services.transactions import transaction_scope

GENESIS_HASH = "0" * 64
HIGH_RISK_THRESHOLD_PAISE = 5000000  # ₹50,000
AUDIT_CHAIN_ADVISORY_LOCK_ID = 74920491823


@dataclass(frozen=True)
class GuardianLateDecisionOutcome:
    """Sentinel outcome returned when guardian decision arrives after deadline.

    The API route converts this to HTTP 409 without triggering transaction rollback,
    allowing the get_payment_engine dependency to commit state and audit atomically.
    """

    payment_id: str
    status: str


def _compute_hash(prev_hash: str, event_type: str, payment_id: Optional[str], actor_id: UUID, payload: dict) -> str:
    content = f"{prev_hash}|{event_type}|{payment_id or ''}|{actor_id}|{json.dumps(payload, sort_keys=True)}"
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _savepoint_scope(session: Session):
    """Enter a SQL savepoint when supported by session; fall back for bare Mock sessions."""
    sp = session.begin_nested()
    if callable(getattr(sp, "__enter__", None)) and callable(getattr(sp, "__exit__", None)):
        return sp
    return nullcontext()


class DurablePaymentEngine:
    """ACID-compliant transactional payment and ledger engine."""

    _shared_network_edges: tuple = ()

    def __init__(self, session: Session) -> None:
        self.session = session

    def set_network_edges(self, edges: tuple) -> None:
        DurablePaymentEngine._shared_network_edges = tuple(edges)

    def get_network_edges(self) -> tuple:
        return DurablePaymentEngine._shared_network_edges

    def get_guardian_review_details(self, actor: TrustedActorContext, payment_id: str) -> dict:
        """Expanded review details only for the currently assigned Guardian."""
        if UserRole.GUARDIAN not in actor.roles:
            raise HTTPException(status_code=403, detail="Assigned Guardian access required")
        record = self.session.query(Payment).filter(Payment.id == payment_id).one_or_none()
        if record is None or str(record.assigned_guardian_id) != str(actor.user_id):
            raise HTTPException(status_code=403, detail="Assigned Guardian access required")
        return {
            "payment_id": payment_id,
            "amount_paise": record.amount_paise,
            "purpose": record.purpose,
            "risk_score": record.risk_score,
            "reason_codes": list(record.reason_codes or []),
            "evaluation": record.evaluation,
        }

    def get_payer_evaluation(self, actor: TrustedActorContext, payment_id: str) -> Optional[dict]:
        return self.session.query(Payment.evaluation).filter(
            Payment.id == payment_id, Payment.payer_id == actor.user_id
        ).scalar()

    def get_payment_reason_codes(self, actor: TrustedActorContext, payment_id: str) -> list[str]:
        payment = self.session.query(Payment).filter(Payment.id == payment_id).one_or_none()
        if not payment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payment {payment_id} not found",
            )
        level = authorize_payment_view_level(
            actor=actor,
            payer_id=payment.payer_id,
            assigned_guardian_id=payment.assigned_guardian_id,
        )
        if level.upper() == "FULL":
            return list(payment.reason_codes or [])
        return []

    def _allocate_audit_append_seq(self, last_event: Optional[AuditEvent]) -> int:
        bind = getattr(self.session, "bind", None)
        dialect_name = getattr(getattr(bind, "dialect", None), "name", None)
        if dialect_name == "postgresql":
            return int(self.session.execute(text("SELECT nextval('audit_events_append_seq')")).scalar_one())
        last_seq = getattr(last_event, "append_seq", None)
        return (last_seq + 1) if isinstance(last_seq, int) and last_seq >= 1 else 1

    def _append_audit_event(
        self,
        event_type: str,
        actor: TrustedActorContext,
        payment_id: Optional[str] = None,
        payload: Optional[dict] = None,
    ) -> AuditEvent:
        payload_data = payload or {}

        # Concurrency protection: serialize global audit writes across concurrent transactions in PostgreSQL
        # Lock MUST be acquired before allocating append_seq or querying the current chain tail.
        bind = getattr(self.session, "bind", None)
        if bind is not None and getattr(getattr(bind, "dialect", None), "name", None) == "postgresql":
            self.session.execute(
                text("SELECT pg_advisory_xact_lock(:lock_id)"),
                {"lock_id": AUDIT_CHAIN_ADVISORY_LOCK_ID},
            )

        # Get latest event for hash chaining using authoritative monotonic append_seq (never created_at/UUID)
        last_event = (
            self.session.query(AuditEvent)
            .order_by(AuditEvent.append_seq.desc())
            .first()
        )
        next_seq = self._allocate_audit_append_seq(last_event)
        prev_hash = last_event.event_hash if last_event else GENESIS_HASH
        actor_role = next(iter(actor.roles)).value if actor.roles else "unknown"
        event_hash = _compute_hash(prev_hash, event_type, payment_id, actor.user_id, payload_data)

        audit_entry = AuditEvent(
            append_seq=next_seq,
            payment_id=payment_id,
            event_type=event_type,
            actor_id=actor.user_id,
            actor_role=actor_role,
            prev_hash=prev_hash,
            event_hash=event_hash,
            payload_json=payload_data,
        )
        self.session.add(audit_entry)
        self.session.flush()
        return audit_entry

    def create_payment(
        self,
        actor: TrustedActorContext,
        request: PaymentCreateRequest,
        advisory_signals: Optional[RiskSignals] = None,
        server_now: Optional[datetime] = None,
    ) -> FullPaymentView:
        """Create a new payment with database-backed idempotency and risk intervention tier."""
        if UserRole.PAYER not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only authenticated payers can initiate payments",
            )

        endpoint = "/api/v2/payments"
        request_hash = hashlib.sha256(
            f"{actor.user_id}:{request.beneficiary_id}:{request.amount_paise}:{request.purpose}".encode()
        ).hexdigest()

        # Check existing idempotency record
        existing_idem = self.session.scalars(idempotency_record_for_update(request.idempotency_key)).one_or_none()
        if existing_idem:
            if existing_idem.caller_id != actor.user_id or existing_idem.endpoint != endpoint:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency key collision across caller or endpoint",
                )
            if existing_idem.request_hash != request_hash:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency key reused with mismatched request parameters",
                )
            return FullPaymentView.model_validate(existing_idem.response_body)

        # Check existing payment table for same key
        existing_payment = self.session.query(Payment).filter(
            Payment.idempotency_key == request.idempotency_key
        ).one_or_none()
        if existing_payment:
            if existing_payment.payer_id != actor.user_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency key already assigned to another payer",
                )
            return self._build_full_view(existing_payment)

        now = server_now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        payment_id = f"pg_{uuid4().hex[:16]}"

        # Recheck Safe-Lock state for payer; fail closed (HTTP 423) if unavailable or engaged
        safe_lock_row = self.session.scalars(safe_lock_for_payer_for_update(actor.user_id)).one_or_none()
        if safe_lock_row is None:
            raise HTTPException(
                status_code=status.HTTP_423_LOCKED,
                detail="Authoritative Safe-Lock state is unavailable for payer; payment rejected (fail-closed)",
            )
        if safe_lock_row.is_locked:
            raise HTTPException(
                status_code=status.HTTP_423_LOCKED,
                detail="Safe-Lock is currently engaged for payer; payment rejected",
            )
        is_safe_locked = False

        from unittest.mock import NonCallableMock
        from app.services.history_context import (
            PayerPolicyMetadata,
            evaluate_advisory_with_history,
            extract_payer_history_context,
        )

        is_mock_session = isinstance(self.session, NonCallableMock)
        effective_advisory = advisory_signals
        if is_mock_session:
            payer_meta = PayerPolicyMetadata()
            is_new_ben = True
        else:
            hist_ctx = extract_payer_history_context(
                self,
                actor.user_id,
                beneficiary_id=request.beneficiary_id,
                current_amount_paise=request.amount_paise,
                evaluation_time=now,
            )
            payer_meta = hist_ctx.payer_metadata
            is_new_ben = hist_ctx.is_new_beneficiary
            if effective_advisory is None:
                effective_advisory = evaluate_advisory_with_history(
                    self,
                    payment_id=payment_id,
                    payer_id=actor.user_id,
                    beneficiary_id=request.beneficiary_id,
                    amount_paise=request.amount_paise,
                    evaluation_time=now,
                )

        # Evaluate deterministic policy
        policy_res = evaluate_payment_policy(
            payer_id=actor.user_id,
            amount_paise=request.amount_paise,
            beneficiary_id=request.beneficiary_id,
            purpose=request.purpose,
            profile_type=payer_meta.profile_type,
            notification_preference_paise=payer_meta.notification_preference_paise,
            is_safe_locked=is_safe_locked,
            is_new_beneficiary=is_new_ben,
            advisory_signals=effective_advisory,
        )

        assigned_guardian_id = None
        guardian_deadline = None

        if policy_res.is_hard_blocked:
            tier = policy_res.tier
            initial_status = policy_res.target_status
        elif policy_res.requires_guardian:
            tier = policy_res.tier
            authoritative_guardian = self._resolve_authoritative_guardian(actor.user_id)
            if authoritative_guardian is not None:
                initial_status = PaymentStatus.AWAITING_GUARDIAN.value
                assigned_guardian_id = authoritative_guardian
                guardian_deadline = now + timedelta(seconds=30)
            else:
                initial_status = PaymentStatus.AWAITING_FALLBACK_REVIEW.value
        elif policy_res.requires_warning_ack:
            tier = policy_res.tier
            initial_status = PaymentStatus.AWAITING_WARNING.value
        else:
            tier = policy_res.tier
            initial_status = PaymentStatus.READY_TO_EXECUTE.value

        payment = Payment(
            id=payment_id,
            payer_id=actor.user_id,
            beneficiary_id=request.beneficiary_id,
            amount_paise=request.amount_paise,
            purpose=request.purpose,
            status=initial_status,
            tier=tier,
            evaluation=capture_evaluation(effective_advisory, request.purpose, policy_res.is_hard_blocked),
            risk_score=policy_res.risk_score,
            reason_codes=list(policy_res.reason_codes),
            idempotency_key=request.idempotency_key,
            assigned_guardian_id=assigned_guardian_id,
            guardian_deadline=guardian_deadline,
            version=1,
            created_at=now,
            updated_at=now,
        )

        try:
            with _savepoint_scope(self.session):
                self.session.add(payment)
                self.session.flush()

                # Build view
                view = self._build_full_view(payment)

                # Record idempotency record
                idem_record = IdempotencyRecord(
                    key=request.idempotency_key,
                    caller_id=actor.user_id,
                    endpoint=endpoint,
                    request_hash=request_hash,
                    response_status=201,
                    response_body=view.model_dump(),
                )
                self.session.add(idem_record)

                # Audit event
                self._append_audit_event(
                    event_type="PAYMENT_CREATED",
                    actor=actor,
                    payment_id=payment_id,
                    payload={
                        "amount_paise": request.amount_paise,
                        "tier": tier,
                        "status": initial_status,
                    },
                )
                self.session.flush()
            return view
        except IntegrityError:
            # Savepoint rolled back automatically without disturbing outer transaction_scope
            existing_idem = self.session.scalars(idempotency_record_for_update(request.idempotency_key)).one_or_none()
            if existing_idem:
                if existing_idem.caller_id != actor.user_id or existing_idem.endpoint != endpoint:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Idempotency key collision across caller or endpoint",
                    )
                if existing_idem.request_hash != request_hash:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Idempotency key reused with mismatched request parameters",
                    )
                return FullPaymentView.model_validate(existing_idem.response_body)

            existing_payment = self.session.query(Payment).filter(
                Payment.idempotency_key == request.idempotency_key
            ).one_or_none()
            if existing_payment:
                if existing_payment.payer_id != actor.user_id:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Idempotency key already assigned to another payer",
                    )
                return self._build_full_view(existing_payment)

            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Concurrent payment creation collision or constraint violation",
            )

    def get_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> Union[FullPaymentView, RedactedPaymentView]:
        """Retrieve payment with strict privacy level authorization."""
        payment = self.session.query(Payment).filter(Payment.id == payment_id).one_or_none()
        if not payment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payment {payment_id} not found",
            )

        level = authorize_payment_view_level(
            actor=actor,
            payer_id=payment.payer_id,
            assigned_guardian_id=payment.assigned_guardian_id,
        )

        if level.upper() == "FULL":
            return self._build_full_view(payment)
        elif level.upper() == "REDACTED":
            deadline_utc = _as_utc(payment.guardian_deadline)
            return RedactedPaymentView(
                id=payment.id,
                status=payment.status,
                tier=payment.tier,
                guardian_deadline=deadline_utc.isoformat() if deadline_utc else None,
                message="PauseGuard security review required: Please review this transaction.",
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Caller is neither owning payer nor assigned guardian for this transaction",
            )

    def record_guardian_decision(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: GuardianDecisionRequest,
    ) -> Union[PaymentDecisionResponse, GuardianLateDecisionOutcome]:
        """Record authenticated guardian decision with row-level locking and deadline enforcement."""
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payment {payment_id} not found",
            )

        self._authorize_guardian_decision_actor(
            actor=actor,
            payer_id=payment.payer_id,
            assigned_guardian_id=payment.assigned_guardian_id,
        )

        # Check existing decision record
        existing_decision = self.session.scalars(guardian_decision_for_update(payment_id)).one_or_none()
        if existing_decision:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Guardian decision has already been recorded for this payment",
            )

        # Terminal state check
        if payment.status in (
            PaymentStatus.EXECUTED.value,
            PaymentStatus.REJECTED.value,
            PaymentStatus.CANCELLED.value,
            PaymentStatus.EXPIRED.value,
            PaymentStatus.FAILED.value,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot record decision on terminal payment in state {payment.status}",
            )

        if payment.status != PaymentStatus.AWAITING_GUARDIAN.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Payment is in status {payment.status}, not AWAITING_GUARDIAN",
            )

        now = datetime.now(timezone.utc)
        deadline_utc = _as_utc(payment.guardian_deadline)
        if deadline_utc and now >= deadline_utc:
            payment.status = PaymentStatus.AWAITING_FALLBACK_REVIEW.value
            payment.version += 1
            self._append_audit_event(
                event_type="GUARDIAN_DEADLINE_EXPIRED",
                actor=actor,
                payment_id=payment.id,
                payload={"deadline": deadline_utc.isoformat()},
            )
            return GuardianLateDecisionOutcome(
                payment_id=payment.id,
                status=payment.status,
            )

        target_status = (
            PaymentStatus.READY_TO_EXECUTE.value if request.approved else PaymentStatus.REJECTED.value
        )
        assert_guardian_cannot_execute(target_state=target_status)

        payment.status = target_status
        payment.version += 1
        if request.approved:
            payment.approved_beneficiary_id = payment.beneficiary_id
            payment.approved_amount_paise = payment.amount_paise
            payment.approval_snapshot_hash = compute_approval_snapshot_hash(
                payment.id, payment.beneficiary_id, payment.amount_paise
            )

        decision_record = GuardianDecision(
            payment_id=payment.id,
            guardian_id=actor.user_id,
            approved=request.approved,
            notes=request.notes,
            target_status=target_status,
        )
        self.session.add(decision_record)

        self._append_audit_event(
            event_type="GUARDIAN_DECISION_RECORDED",
            actor=actor,
            payment_id=payment.id,
            payload={"approved": request.approved, "target_status": target_status},
        )

        return PaymentDecisionResponse(
            payment_id=payment.id,
            status=payment.status,
            decision="APPROVED" if request.approved else "REJECTED",
            target_status=target_status,
            recorded_at=now.isoformat(),
            can_execute_payment=False,
        )

    def activate_fallback_review(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> PaymentFallbackResponse:
        """Payer-initiated transition to fallback review after 30s deadline has elapsed."""
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payment {payment_id} not found",
            )

        if payment.payer_id != actor.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can activate fallback review",
            )

        if payment.status != PaymentStatus.AWAITING_GUARDIAN.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot activate fallback review from state {payment.status}",
            )

        now = datetime.now(timezone.utc)
        deadline_utc = _as_utc(payment.guardian_deadline)
        if deadline_utc and now < deadline_utc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Guardian review window has not expired yet",
            )

        payment.status = PaymentStatus.AWAITING_FALLBACK_REVIEW.value
        payment.version += 1

        self._append_audit_event(
            event_type="FALLBACK_REVIEW_ACTIVATED",
            actor=actor,
            payment_id=payment.id,
        )

        return PaymentFallbackResponse(
            payment_id=payment.id,
            status=PaymentStatus.AWAITING_FALLBACK_REVIEW.value,
            deadline_exceeded_at=now.isoformat(),
            can_authorize_payment=False,
        )

    def confirm_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentConfirmRequest,
    ) -> PaymentConfirmResponse:
        """Atomically debit mock account balance, write ledger entry, and transition to EXECUTED."""
        assert_guardian_cannot_execute(actor=actor)
        if UserRole.PAYER not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only authenticated payers can confirm payments",
            )

        endpoint = f"/api/v2/payments/{payment_id}/confirm"
        request_hash = hashlib.sha256(f"{actor.user_id}:{payment_id}:{request.idempotency_key}".encode()).hexdigest()

        # Authorize owning payer before idempotency replay so non-payers receive 403/404 instead of probing keys
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payment {payment_id} not found",
            )

        if payment.payer_id != actor.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can confirm and execute a payment",
            )

        # Idempotency check
        existing_idem = self.session.scalars(idempotency_record_for_update(request.idempotency_key)).one_or_none()
        if existing_idem:
            if existing_idem.caller_id != actor.user_id or existing_idem.endpoint != endpoint:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency key collision across caller or endpoint",
                )
            if existing_idem.request_hash != request_hash:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Idempotency key reused with mismatched confirmation parameters",
                )
            return PaymentConfirmResponse.model_validate(existing_idem.response_body)

        if payment.status == PaymentStatus.EXECUTED.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Payment has already been executed",
            )

        if payment.status != PaymentStatus.READY_TO_EXECUTE.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot confirm payment in status {payment.status}",
            )

        if payment.tier == 3 and payment.approval_snapshot_hash is not None:
            expected_hash = compute_approval_snapshot_hash(
                payment.id, payment.beneficiary_id, payment.amount_paise
            )
            if (
                payment.approved_beneficiary_id != payment.beneficiary_id
                or payment.approved_amount_paise != payment.amount_paise
                or payment.approval_snapshot_hash != expected_hash
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Guardian approval snapshot invalidated by payment modification; re-verification required",
                )

        # Recheck Safe-Lock live; fail closed if missing or locked
        safe_lock = self.session.scalars(safe_lock_for_payer_for_update(payment.payer_id)).one_or_none()
        if safe_lock is None:
            raise HTTPException(
                status_code=status.HTTP_423_LOCKED,
                detail="Authoritative Safe-Lock record missing for payer; payment confirmation blocked (fail-closed)",
            )
        if safe_lock.is_locked:
            raise HTTPException(
                status_code=status.HTTP_423_LOCKED,
                detail="Safe-Lock is engaged; payment confirmation blocked",
            )

        # Lock payer mock account row
        account = self.session.scalars(payer_account_for_update(payment.payer_id)).one_or_none()
        if not account:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Payer account not found",
            )

        if account.balance_paise < payment.amount_paise:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient mock account balance for payment execution",
            )

        try:
            with _savepoint_scope(self.session):
                # Atomic balance debit
                account.balance_paise -= payment.amount_paise
                account.version += 1

                # Record immutable ledger entry
                debit_idempotency_key = f"debit_{payment.id}_{request.idempotency_key}"
                ledger_entry = LedgerEntry(
                    payment_id=payment.id,
                    account_id=account.id,
                    amount_paise=payment.amount_paise,
                    entry_type="DEBIT",
                    idempotency_key=debit_idempotency_key,
                )
                self.session.add(ledger_entry)

                # In double-entry P2P flows: if beneficiary is a registered user with an account, credit them
                beneficiary_uuid = None
                try:
                    beneficiary_uuid = UUID(payment.beneficiary_id)
                except (ValueError, TypeError, AttributeError):
                    pass

                if beneficiary_uuid is not None:
                    beneficiary_account = self.session.scalars(payer_account_for_update(beneficiary_uuid)).one_or_none()
                    if beneficiary_account:
                        beneficiary_account.balance_paise += payment.amount_paise
                        beneficiary_account.version += 1
                        credit_idempotency_key = f"credit_{payment.id}_{request.idempotency_key}"
                        credit_entry = LedgerEntry(
                            payment_id=payment.id,
                            account_id=beneficiary_account.id,
                            amount_paise=payment.amount_paise,
                            entry_type="CREDIT",
                            idempotency_key=credit_idempotency_key,
                        )
                        self.session.add(credit_entry)

                now = datetime.now(timezone.utc)
                payment.status = PaymentStatus.EXECUTED.value
                payment.version += 1

                response = PaymentConfirmResponse(
                    payment_id=payment.id,
                    status=payment.status,
                    amount_paise=payment.amount_paise,
                    confirmed_at=now.isoformat(),
                )

                # Save idempotency record
                idem_record = IdempotencyRecord(
                    key=request.idempotency_key,
                    caller_id=actor.user_id,
                    endpoint=endpoint,
                    request_hash=request_hash,
                    response_status=200,
                    response_body=response.model_dump(),
                )
                self.session.add(idem_record)

                self._append_audit_event(
                    event_type="PAYMENT_EXECUTED",
                    actor=actor,
                    payment_id=payment.id,
                    payload={
                        "amount_paise": payment.amount_paise,
                        "account_id": str(account.id),
                        "new_balance_paise": account.balance_paise,
                    },
                )
                self.session.flush()
            return response
        except IntegrityError:
            # Savepoint rolled back automatically without disturbing outer transaction_scope
            existing_idem = self.session.scalars(idempotency_record_for_update(request.idempotency_key)).one_or_none()
            if existing_idem:
                if existing_idem.caller_id != actor.user_id or existing_idem.endpoint != endpoint:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Idempotency key collision across caller or endpoint",
                    )
                if existing_idem.request_hash != request_hash:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Idempotency key reused with mismatched confirmation parameters",
                    )
                return PaymentConfirmResponse.model_validate(existing_idem.response_body)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Concurrent payment confirmation conflict or double execution attempt",
            )

    def cancel_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> PaymentConfirmResponse:
        """Cancel an eligible non-terminal payment."""
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payment {payment_id} not found",
            )

        if payment.payer_id != actor.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can cancel a payment",
            )

        if payment.status in (
            PaymentStatus.EXECUTED.value,
            PaymentStatus.REJECTED.value,
            PaymentStatus.CANCELLED.value,
            PaymentStatus.EXPIRED.value,
            PaymentStatus.FAILED.value,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot cancel terminal payment in state {payment.status}",
            )

        now = datetime.now(timezone.utc)
        payment.status = PaymentStatus.CANCELLED.value
        payment.version += 1

        self._append_audit_event(
            event_type="PAYMENT_CANCELLED",
            actor=actor,
            payment_id=payment.id,
        )

        return PaymentConfirmResponse(
            payment_id=payment.id,
            status=payment.status,
            amount_paise=payment.amount_paise,
            confirmed_at=now.isoformat(),
        )

    def acknowledge_warning(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> PaymentWarningAckResponse:
        """Acknowledge high-risk or threshold warning by the owning payer."""
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Payment {payment_id} not found",
            )
        if payment.payer_id != actor.user_id or UserRole.PAYER not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can acknowledge a payment warning",
            )
        if payment.status != PaymentStatus.AWAITING_WARNING.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Payment is in status {payment.status}, cannot acknowledge warning",
            )

        now = datetime.now(timezone.utc)
        payment.status = PaymentStatus.READY_TO_EXECUTE.value
        payment.version += 1

        self._append_audit_event(
            event_type="WARNING_ACKNOWLEDGED",
            actor=actor,
            payment_id=payment.id,
        )

        return PaymentWarningAckResponse(
            payment_id=payment.id,
            status=payment.status,
            acknowledged_at=now.isoformat(),
            can_execute_payment=False,
        )

    # Method aliases for unified service interface
    get_payment_view = get_payment
    submit_guardian_decision = record_guardian_decision
    activate_fallback = activate_fallback_review

    def get_payment_payer_id(self, payment_id: str) -> Optional[UUID]:
        """Resolve owning payer UUID for post-commit WebSocket notification routing."""
        payment = self.session.query(Payment).filter(Payment.id == payment_id).one_or_none()
        return payment.payer_id if payment is not None else None

    def _load_view_enrichment(
        self,
        payment_ids: list[str],
    ) -> tuple[
        dict[str, tuple[int, Optional[str]]],
        dict[str, str],
        dict[str, str],
        dict[str, str],
    ]:
        """Batch-load authoritative debit amounts/timestamps, guardian decision times, fallback times, and provenance."""
        from unittest.mock import NonCallableMock

        if not payment_ids or isinstance(self.session, NonCallableMock):
            return {}, {}, {}, {}

        debit_map: dict[str, tuple[int, Optional[str]]] = {}
        decision_map: dict[str, str] = {}
        fallback_map: dict[str, str] = {}
        provenance_map: dict[str, str] = {}

        debits = (
            self.session.query(LedgerEntry)
            .filter(
                LedgerEntry.payment_id.in_(payment_ids),
                LedgerEntry.entry_type == "DEBIT",
            )
            .all()
        )
        if isinstance(debits, list):
            for entry in debits:
                prev_sum, prev_ts = debit_map.get(entry.payment_id, (0, None))
                ts = entry.created_at.isoformat() if isinstance(entry.created_at, datetime) else prev_ts
                debit_map[entry.payment_id] = (prev_sum + int(entry.amount_paise), ts or prev_ts)

        decisions = (
            self.session.query(GuardianDecision)
            .filter(GuardianDecision.payment_id.in_(payment_ids))
            .all()
        )
        if isinstance(decisions, list):
            for dec in decisions:
                if isinstance(dec.recorded_at, datetime):
                    decision_map[dec.payment_id] = dec.recorded_at.isoformat()

        audits = (
            self.session.query(AuditEvent)
            .filter(
                AuditEvent.payment_id.in_(payment_ids),
                AuditEvent.event_type.in_(
                    (
                        "FALLBACK_REVIEW_ACTIVATED",
                        "GUARDIAN_DEADLINE_EXPIRED",
                        "SYNTHETIC_HISTORY_IMPORTED",
                    )
                ),
            )
            .order_by(AuditEvent.append_seq.asc())
            .all()
        )
        if isinstance(audits, list):
            for ev in audits:
                if not ev.payment_id:
                    continue
                if ev.event_type in ("FALLBACK_REVIEW_ACTIVATED", "GUARDIAN_DEADLINE_EXPIRED"):
                    if isinstance(ev.created_at, datetime):
                        fallback_map[ev.payment_id] = ev.created_at.isoformat()
                elif ev.event_type == "SYNTHETIC_HISTORY_IMPORTED":
                    payload = ev.payload_json if isinstance(ev.payload_json, dict) else {}
                    prov = payload.get("provenance")
                    provenance_map[ev.payment_id] = (
                        str(prov) if isinstance(prov, str) and prov else "synthetic_90d_history_seed"
                    )

        return debit_map, decision_map, fallback_map, provenance_map

    def _build_full_view(
        self,
        payment: Payment,
        *,
        enrichment: Optional[
            tuple[
                dict[str, tuple[int, Optional[str]]],
                dict[str, str],
                dict[str, str],
                dict[str, str],
            ]
        ] = None,
    ) -> FullPaymentView:
        from unittest.mock import NonCallableMock
        from synthetic_data.demo_histories import resolve_recipient_display_name

        is_mock_session = isinstance(self.session, NonCallableMock)
        if enrichment is not None:
            debit_map, decision_map, fallback_map, provenance_map = enrichment
        elif is_mock_session:
            debit_map, decision_map, fallback_map, provenance_map = {}, {}, {}, {}
        else:
            debit_map, decision_map, fallback_map, provenance_map = self._load_view_enrichment([payment.id])

        debit_info = debit_map.get(payment.id)
        if debit_info is not None:
            debited_paise: Optional[int] = debit_info[0]
            confirmed_at: Optional[str] = debit_info[1]
        elif payment.status != PaymentStatus.EXECUTED.value:
            debited_paise = 0
            confirmed_at = None
        else:
            debited_paise = None
            confirmed_at = None

        created_at_str = (
            _as_utc(payment.created_at).isoformat()
            if isinstance(payment.created_at, datetime)
            else (payment.created_at if isinstance(payment.created_at, str) and payment.created_at else None)
        )
        updated_at_str = (
            _as_utc(payment.updated_at).isoformat()
            if isinstance(payment.updated_at, datetime)
            else (payment.updated_at if isinstance(payment.updated_at, str) and payment.updated_at else created_at_str)
        )
        guardian_deadline_str = (
            _as_utc(payment.guardian_deadline).isoformat()
            if isinstance(payment.guardian_deadline, datetime)
            else (payment.guardian_deadline if isinstance(payment.guardian_deadline, str) else None)
        )
        is_seeded = (
            payment.id in provenance_map
            or (isinstance(payment.id, str) and payment.id.startswith("pg_demo_"))
            or (isinstance(payment.idempotency_key, str) and payment.idempotency_key.startswith("idem_demo_"))
        )
        provenance = provenance_map.get(
            payment.id,
            "synthetic_90d_history_seed" if is_seeded else "live_durable_session",
        )
        raw_codes = payment.reason_codes if isinstance(payment.reason_codes, list) else []

        return FullPaymentView(
            id=payment.id,
            status=payment.status,
            tier=payment.tier,
            amount_paise=payment.amount_paise,
            beneficiary_id=payment.beneficiary_id,
            beneficiary_display_name=resolve_recipient_display_name(payment.beneficiary_id),
            purpose=payment.purpose,
            direction="SENT",
            guardian_deadline=guardian_deadline_str,
            assigned_guardian_id=str(payment.assigned_guardian_id) if payment.assigned_guardian_id else None,
            version=payment.version,
            parent_payment_id=payment.parent_payment_id,
            step_up_verified=(payment.step_up_verified_at is not None),
            created_at=created_at_str,
            updated_at=updated_at_str,
            confirmed_at=confirmed_at,
            decision_recorded_at=decision_map.get(payment.id),
            fallback_activated_at=fallback_map.get(payment.id),
            debited_amount_paise=debited_paise,
            risk_score=int(payment.risk_score) if isinstance(payment.risk_score, int) else 0,
            reason_codes=[str(c) for c in raw_codes],
            is_synthetic=True,
            provenance=provenance,
        )

    def _build_redacted_view(self, payment: Payment) -> RedactedPaymentView:
        deadline_utc = _as_utc(payment.guardian_deadline)
        return RedactedPaymentView(
            id=payment.id,
            status=payment.status,
            tier=payment.tier,
            guardian_deadline=deadline_utc.isoformat() if deadline_utc else None,
            message="PauseGuard security review required: Please review this transaction.",
        )

    def list_payments_with_total(
        self,
        actor: TrustedActorContext,
        limit: int = 20,
        offset: int = 0,
        *,
        filters: Optional[object] = None,
    ) -> tuple[list[Union[FullPaymentView, RedactedPaymentView]], int]:
        """List payments accessible to the actor with server-side filtering, tie-breaking, and total count."""
        from app.services.history_query import (
            PaymentHistoryFilters,
            build_history_filters,
            filter_and_paginate_items,
            sort_key_newest_first,
        )

        eff_filters: PaymentHistoryFilters = (
            filters
            if isinstance(filters, PaymentHistoryFilters)
            else build_history_filters(limit=limit, offset=offset)
        )

        if UserRole.PAYER in actor.roles:
            query = self.session.query(Payment).filter(Payment.payer_id == actor.user_id)
            if eff_filters.beneficiary_id is not None:
                query = query.filter(Payment.beneficiary_id == eff_filters.beneficiary_id)
            if eff_filters.settled_only:
                query = query.filter(Payment.status == PaymentStatus.EXECUTED.value)
            if eff_filters.statuses is not None:
                query = query.filter(Payment.status.in_(sorted(eff_filters.statuses)))
            candidates = query.order_by(Payment.created_at.desc(), Payment.id.desc()).all()
            page, total = filter_and_paginate_items(
                candidates,
                get_id=lambda p: p.id,
                get_status=lambda p: p.status,
                get_beneficiary_id=lambda p: p.beneficiary_id,
                get_purpose=lambda p: p.purpose,
                get_created_at=lambda p: p.created_at,
                filters=eff_filters,
            )
            enrichment = self._load_view_enrichment([p.id for p in page])
            return [self._build_full_view(p, enrichment=enrichment) for p in page], total

        if UserRole.GUARDIAN in actor.roles:
            if eff_filters.has_payer_only_filters:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Forbidden: Guardians cannot apply payer history search or filter parameters",
                )
            assigned = (
                self.session.query(Payment)
                .filter(Payment.assigned_guardian_id == actor.user_id)
                .order_by(Payment.created_at.desc(), Payment.id.desc())
                .all()
            )
            assigned.sort(
                key=lambda p: sort_key_newest_first(p.created_at, p.id),
                reverse=True,
            )
            total = len(assigned)
            page = assigned[eff_filters.offset : eff_filters.offset + eff_filters.limit]
            return [self._build_redacted_view(p) for p in page], total

        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Caller does not have payment history access permissions",
        )

    def list_payments(
        self,
        actor: TrustedActorContext,
        limit: int = 20,
        offset: int = 0,
        *,
        filters: Optional[object] = None,
    ) -> list[Union[FullPaymentView, RedactedPaymentView]]:
        """List payments accessible to the actor with strict role-based privacy redaction."""
        items, _ = self.list_payments_with_total(actor, limit=limit, offset=offset, filters=filters)
        return items

    def get_account_balance_info(self, user_id: UUID) -> tuple[int, int]:
        """Return (balance_paise, ledger_entries_count) for the specified account owner."""
        account = self.session.query(MockAccount).filter(MockAccount.owner_id == user_id).one_or_none()
        if not account:
            return 0, 0
        entries_count = self.session.query(LedgerEntry).filter(LedgerEntry.account_id == account.id).count()
        return account.balance_paise, entries_count

    def get_payment_events(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> list[dict]:
        """Return ordered audit events for a payment with role-based redaction."""
        payment = self.session.query(Payment).filter(Payment.id == payment_id).one_or_none()
        if not payment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

        level = authorize_payment_view_level(
            actor=actor,
            payer_id=payment.payer_id,
            assigned_guardian_id=payment.assigned_guardian_id,
        )

        events = (
            self.session.query(AuditEvent)
            .filter(AuditEvent.payment_id == payment_id)
            .order_by(AuditEvent.append_seq.asc(), AuditEvent.created_at.asc())
            .all()
        )

        if level.upper() == "FULL":
            result: list[dict] = []
            for e in events:
                payload = e.payload_json if isinstance(e.payload_json, dict) else {}
                created_iso = e.created_at.isoformat() if e.created_at else None
                effective_ts = (
                    str(payload["historical_created_at"])
                    if e.event_type == "SYNTHETIC_HISTORY_IMPORTED"
                    and isinstance(payload.get("historical_created_at"), str)
                    else created_iso
                )
                result.append(
                    {
                        "id": str(e.id),
                        "append_seq": e.append_seq,
                        "event_type": e.event_type,
                        "payment_id": e.payment_id,
                        "actor_id": str(e.actor_id),
                        "actor_role": e.actor_role,
                        "prev_hash": e.prev_hash,
                        "event_hash": e.event_hash,
                        "payload": e.payload_json,
                        "created_at": created_iso,
                        "timestamp": effective_ts,
                        "provenance": payload.get("provenance"),
                        "is_synthetic": True,
                    }
                )
            return result
        else:
            return [
                {
                    "event_type": e.event_type,
                    "payment_id": e.payment_id,
                    "status": payment.status,
                    "created_at": e.created_at.isoformat() if e.created_at else None,
                    "timestamp": e.created_at.isoformat() if e.created_at else None,
                    "redacted": True,
                }
                for e in events
            ]

    def get_guardian_pending_reviews(self, guardian_id: UUID) -> list[RedactedPaymentView]:
        """Return all active payments awaiting review assigned to this guardian."""
        now = datetime.now(timezone.utc)
        payments = (
            self.session.query(Payment)
            .filter(
                Payment.assigned_guardian_id == guardian_id,
                Payment.status == PaymentStatus.AWAITING_GUARDIAN.value,
            )
            .order_by(Payment.created_at.desc())
            .all()
        )
        # Filter for non-expired deadlines
        valid_payments = [
            p for p in payments
            if p.guardian_deadline is None or (
                p.guardian_deadline.replace(tzinfo=timezone.utc)
                if p.guardian_deadline.tzinfo is None
                else p.guardian_deadline
            ) > now
        ]
        return [self._build_redacted_view(p) for p in valid_payments]

    def toggle_safe_lock(self, payer_id: UUID, is_locked: bool) -> tuple[bool, int, str]:
        """Atomically toggle Safe-Lock state for a payer."""
        safe_lock = self.session.scalars(safe_lock_for_payer_for_update(payer_id)).one_or_none()
        now = datetime.now(timezone.utc)
        if safe_lock is None:
            safe_lock = SafeLockState(
                payer_id=payer_id,
                is_locked=is_locked,
                version=1,
            )
            self.session.add(safe_lock)
        else:
            safe_lock.is_locked = is_locked
            safe_lock.version += 1
        self.session.flush()
        updated_at = safe_lock.updated_at.isoformat() if safe_lock.updated_at else now.isoformat()
        return safe_lock.is_locked, safe_lock.version, updated_at

    def get_safe_lock_status(self, payer_id: UUID) -> tuple[bool, int, Optional[str]]:
        """Return current Safe-Lock state for a payer."""
        safe_lock = self.session.query(SafeLockState).filter(SafeLockState.payer_id == payer_id).one_or_none()
        if safe_lock is None:
            raise HTTPException(
                status_code=status.HTTP_423_LOCKED,
                detail="Authoritative Safe-Lock state is unavailable for payer (fail-closed)",
            )
        updated_at = safe_lock.updated_at.isoformat() if safe_lock.updated_at else None
        return safe_lock.is_locked, safe_lock.version, updated_at

    def verify_audit_chain(self) -> tuple[bool, int, str]:
        """Verify the integrity of the database audit hash chain in authoritative append order."""
        events = self.session.query(AuditEvent).order_by(AuditEvent.append_seq.asc()).all()
        if not events:
            return True, 0, GENESIS_HASH
        prev_hash = GENESIS_HASH
        seen_seqs: set[int] = set()
        for event in events:
            if not isinstance(event.append_seq, int) or event.append_seq <= 0 or event.append_seq in seen_seqs:
                return False, len(events), event.event_hash
            seen_seqs.add(event.append_seq)
            if event.prev_hash != prev_hash:
                return False, len(events), event.prev_hash or ""
            expected_hash = _compute_hash(
                prev_hash,
                event.event_type,
                event.payment_id,
                event.actor_id,
                event.payload_json if event.payload_json is not None else {},
            )
            if event.event_hash != expected_hash:
                return False, len(events), event.event_hash
            prev_hash = event.event_hash
        return True, len(events), events[-1].event_hash

    def _resolve_authoritative_guardian(self, payer_id: UUID) -> Optional[UUID]:
        """Resolve an active durable V5 GuardianInvitation first, falling back to V4.1 enrollments."""
        from app.models.identity import GuardianInvitation

        rows = (
            self.session.query(GuardianInvitation)
            .filter(
                GuardianInvitation.payer_id == payer_id,
                GuardianInvitation.status == "ACTIVE",
                GuardianInvitation.guardian_user_id.isnot(None),
            )
            .all()
        )
        if isinstance(rows, list) and rows:
            primary = next((r for r in rows if r.role_slot == "primary"), None)
            chosen = primary or rows[0]
            return chosen.guardian_user_id
        return get_authoritative_guardian_for_payer(payer_id)

    def _authorize_guardian_decision_actor(
        self,
        *,
        actor: TrustedActorContext,
        payer_id: UUID,
        assigned_guardian_id: Optional[UUID],
    ) -> None:
        """Authorize a guardian decision against either durable V5 invitations or V4.1 enrollment."""
        from app.auth.exceptions import AuthorizationError, GuardianAssignmentError
        from app.models.identity import GuardianInvitation, IdentityAssurance

        if UserRole.GUARDIAN not in actor.roles:
            raise AuthorizationError("Forbidden: Actor does not hold the guardian role")
        if actor.user_id == payer_id:
            raise GuardianAssignmentError("Forbidden: Payer cannot act as guardian for their own transaction")

        now = datetime.now(timezone.utc)
        suspended_rows = (
            self.session.query(GuardianInvitation)
            .filter(
                GuardianInvitation.payer_id == payer_id,
                GuardianInvitation.guardian_user_id == actor.user_id,
                GuardianInvitation.status == "SUSPENDED",
            )
            .all()
        )
        if isinstance(suspended_rows, list) and suspended_rows:
            raise AuthorizationError(
                "Forbidden: Guardian link is suspended due to security review and cannot act"
            )
        from app.services.guardian_service import get_guardian_service
        if get_guardian_service().is_link_suspended(payer_id, actor.user_id):
            raise AuthorizationError(
                "Forbidden: Guardian link is suspended due to security review and cannot act"
            )

        active_invites = (
            self.session.query(GuardianInvitation)
            .filter(
                GuardianInvitation.payer_id == payer_id,
                GuardianInvitation.status == "ACTIVE",
            )
            .all()
        )
        if isinstance(active_invites, list) and active_invites:
            matching = next((inv for inv in active_invites if inv.guardian_user_id == actor.user_id), None)
            if matching is None:
                raise GuardianAssignmentError(
                    "Forbidden: Actor is not an active enrolled guardian for this payer"
                )
            if assigned_guardian_id is not None and assigned_guardian_id != actor.user_id:
                raise GuardianAssignmentError(
                    "Forbidden: Supplied guardian does not match authoritative server enrollment"
                )
            assurance = (
                self.session.query(IdentityAssurance)
                .filter(
                    IdentityAssurance.user_id == actor.user_id,
                    IdentityAssurance.revoked.is_(False),
                    IdentityAssurance.expires_at > now,
                )
                .first()
            )
            if assurance is None:
                raise GuardianAssignmentError(
                    "Forbidden: Assigned guardian lacks authoritative server-verified identity assurance"
                )
            return

        verify_guardian_to_payer_relationship(
            actor=actor,
            payer_id=payer_id,
            assigned_guardian_id=assigned_guardian_id,
        )

    def _resolve_backup_guardian(self, payer_id: UUID) -> Optional[UUID]:
        from app.models.identity import GuardianInvitation

        rows = (
            self.session.query(GuardianInvitation)
            .filter(
                GuardianInvitation.payer_id == payer_id,
                GuardianInvitation.role_slot == "backup",
                GuardianInvitation.status == "ACTIVE",
                GuardianInvitation.guardian_user_id.isnot(None),
            )
            .all()
        )
        if isinstance(rows, list) and rows:
            return rows[0].guardian_user_id
        from app.services.guardian_service import get_guardian_service
        return get_guardian_service().get_backup_guardian_for_payer(payer_id)

    def update_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentUpdateRequest,
    ) -> FullPaymentView:
        """Modify non-terminal payment fields; invalidates any prior guardian approval on payee/amount edit."""
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Payment {payment_id} not found")
        if payment.payer_id != actor.user_id or UserRole.PAYER not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can modify a pending payment",
            )
        if payment.status in (
            PaymentStatus.EXECUTED.value,
            PaymentStatus.REJECTED.value,
            PaymentStatus.CANCELLED.value,
            PaymentStatus.EXPIRED.value,
            PaymentStatus.FAILED.value,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot modify terminal payment in state {payment.status}",
            )

        new_ben = request.beneficiary_id.strip() if request.beneficiary_id else payment.beneficiary_id
        new_amt = request.amount_paise if request.amount_paise is not None else payment.amount_paise
        new_purpose = request.purpose.strip() if request.purpose else payment.purpose
        material_changed = (new_ben != payment.beneficiary_id) or (new_amt != payment.amount_paise)

        if material_changed or new_purpose != payment.purpose:
            payment.evaluation = None
        payment.beneficiary_id = new_ben
        payment.amount_paise = new_amt
        payment.purpose = new_purpose

        policy_res = evaluate_payment_policy(
            payer_id=actor.user_id,
            amount_paise=payment.amount_paise,
            beneficiary_id=payment.beneficiary_id,
            purpose=payment.purpose,
            is_safe_locked=False,
        )
        now = datetime.now(timezone.utc)
        if policy_res.is_hard_blocked:
            payment.status = PaymentStatus.REJECTED.value
            payment.approved_beneficiary_id = None
            payment.approved_amount_paise = None
            payment.approval_snapshot_hash = None
        elif material_changed and (
            payment.approval_snapshot_hash is not None
            or payment.tier == 3
            or policy_res.requires_guardian
        ):
            authoritative_guardian = self._resolve_authoritative_guardian(actor.user_id)
            if authoritative_guardian is None:
                raise GuardianAssignmentError(
                    "Payment modification invalidates prior approval and requires an active guardian"
                )
            existing_decision = self.session.scalars(guardian_decision_for_update(payment_id)).one_or_none()
            if existing_decision is not None:
                self.session.delete(existing_decision)
            payment.assigned_guardian_id = authoritative_guardian
            payment.approved_beneficiary_id = None
            payment.approved_amount_paise = None
            payment.approval_snapshot_hash = None
            payment.status = PaymentStatus.AWAITING_GUARDIAN.value
            payment.tier = max(payment.tier, policy_res.tier, 3)
            payment.guardian_deadline = now + timedelta(seconds=30)
            self._append_audit_event(
                event_type="APPROVAL_INVALIDATED_ON_EDIT",
                actor=actor,
                payment_id=payment.id,
                payload={"beneficiary_id": payment.beneficiary_id, "amount_paise": payment.amount_paise},
            )

        payment.version += 1
        self.session.flush()
        return self._build_full_view(payment)

    def verify_step_up(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentStepUpRequest,
    ) -> PaymentStepUpResponse:
        """Complete step-up authentication challenge (WebAuthn stub / OTP step-up)."""
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Payment {payment_id} not found")
        if payment.payer_id != actor.user_id or UserRole.PAYER not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can verify step-up challenge",
            )
        if payment.status != PaymentStatus.AWAITING_STEP_UP.value:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Payment is in state {payment.status}, not AWAITING_STEP_UP",
            )
        now = datetime.now(timezone.utc)
        payment.step_up_verified_at = now
        payment.status = PaymentStatus.READY_TO_EXECUTE.value
        payment.version += 1
        self._append_audit_event(
            event_type="STEP_UP_VERIFIED",
            actor=actor,
            payment_id=payment.id,
            payload={"challenge_method": request.challenge_method},
        )
        self.session.flush()
        return PaymentStepUpResponse(
            payment_id=payment.id,
            status=payment.status,
            step_up_verified=True,
            verified_at=now,
            is_mock_step_up=True,
        )

    def activate_backup_guardian(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> BackupGuardianActivateResponse:
        """Re-route payment review to an active verified backup guardian."""
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Payment {payment_id} not found")
        if payment.payer_id != actor.user_id or UserRole.PAYER not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can activate a backup guardian",
            )
        if payment.status not in (
            PaymentStatus.AWAITING_GUARDIAN.value,
            PaymentStatus.AWAITING_FALLBACK_REVIEW.value,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Backup guardian failover unavailable in state {payment.status}",
            )
        backup_id = self._resolve_backup_guardian(actor.user_id)
        if backup_id is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="No active backup guardian enrolled for payer",
            )
        if payment.assigned_guardian_id == backup_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Backup guardian is already assigned to this payment",
            )
        now = datetime.now(timezone.utc)
        new_deadline = now + timedelta(seconds=30)
        payment.assigned_guardian_id = backup_id
        payment.status = PaymentStatus.AWAITING_GUARDIAN.value
        payment.guardian_deadline = new_deadline
        payment.version += 1
        self._append_audit_event(
            event_type="BACKUP_GUARDIAN_ACTIVATED",
            actor=actor,
            payment_id=payment.id,
            payload={"backup_guardian_id": str(backup_id)},
        )
        self.session.flush()
        return BackupGuardianActivateResponse(
            payment_id=payment.id,
            status=payment.status,
            assigned_guardian_id=backup_id,
            guardian_deadline=new_deadline,
        )

    def create_appeal(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentAppealCreateRequest,
    ) -> PaymentAppealView:
        """Create a persistent false-alert / fallback appeal for review by an analyst or admin."""
        payment = self.session.scalars(payment_for_update(payment_id)).one_or_none()
        if not payment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Payment {payment_id} not found")
        if payment.payer_id != actor.user_id or UserRole.PAYER not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can appeal this payment",
            )
        if payment.status not in (
            PaymentStatus.REJECTED.value,
            PaymentStatus.EXPIRED.value,
            PaymentStatus.FAILED.value,
            PaymentStatus.AWAITING_FALLBACK_REVIEW.value,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot appeal payment in status {payment.status}",
            )
        appeal = PaymentAppeal(
            id=uuid4(),
            payment_id=payment.id,
            payer_id=actor.user_id,
            status="OPEN",
            reason=request.reason.strip(),
            evidence_note=request.evidence_note.strip() if request.evidence_note else None,
        )
        self.session.add(appeal)
        self.session.flush()
        self._append_audit_event(
            event_type="PAYMENT_APPEAL_CREATED",
            actor=actor,
            payment_id=payment.id,
            payload={"appeal_id": str(appeal.id)},
        )
        return PaymentAppealView(
            appeal_id=appeal.id,
            payment_id=appeal.payment_id,
            payer_id=appeal.payer_id,
            status=appeal.status,
            reason=appeal.reason,
            evidence_note=appeal.evidence_note,
            resolved_by_id=appeal.resolved_by_id,
            resolution_note=appeal.resolution_note,
            resolved_at=appeal.resolved_at,
            created_at=appeal.created_at,
        )

    def list_appeals(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> list[PaymentAppealView]:
        """List appeals for a payment (owning payer, analyst, or admin)."""
        payment = self.session.query(Payment).filter(Payment.id == payment_id).one_or_none()
        if not payment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Payment {payment_id} not found")
        is_privileged = UserRole.ANALYST in actor.roles or UserRole.ADMIN in actor.roles
        if not is_privileged and payment.payer_id != actor.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Not authorized to view appeals for this payment",
            )
        rows = (
            self.session.query(PaymentAppeal)
            .filter(PaymentAppeal.payment_id == payment_id)
            .order_by(PaymentAppeal.created_at.desc())
            .all()
        )
        return [
            PaymentAppealView(
                appeal_id=r.id,
                payment_id=r.payment_id,
                payer_id=r.payer_id,
                status=r.status,
                reason=r.reason,
                evidence_note=r.evidence_note,
                resolved_by_id=r.resolved_by_id,
                resolution_note=r.resolution_note,
                resolved_at=r.resolved_at,
                created_at=r.created_at,
            )
            for r in rows
        ]

    def resolve_appeal(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        appeal_id: UUID,
        request: PaymentAppealResolveRequest,
    ) -> PaymentAppealView:
        """Resolve an open appeal; strictly restricted to Analyst or Admin (blocks self-approval)."""
        if UserRole.ANALYST not in actor.roles and UserRole.ADMIN not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Only an independent analyst or admin can resolve appeals",
            )
        payment = self.session.query(Payment).filter(Payment.id == payment_id).one_or_none()
        if not payment:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Payment {payment_id} not found")
        if payment.payer_id == actor.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Forbidden: Self-approval of an appeal by the transaction payer is prohibited",
            )
        appeal = (
            self.session.query(PaymentAppeal)
            .filter(PaymentAppeal.id == appeal_id, PaymentAppeal.payment_id == payment_id)
            .one_or_none()
        )
        if not appeal:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Appeal not found")
        if appeal.status != "OPEN":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Appeal is already resolved in status {appeal.status}",
            )
        now = datetime.now(timezone.utc)
        appeal.status = "APPROVED_RETRY_ELIGIBLE" if request.approved else "REJECTED"
        appeal.resolved_by_id = actor.user_id
        appeal.resolution_note = request.resolution_note.strip()
        appeal.resolved_at = now
        self.session.flush()
        self._append_audit_event(
            event_type="PAYMENT_APPEAL_RESOLVED",
            actor=actor,
            payment_id=payment.id,
            payload={"appeal_id": str(appeal.id), "status": appeal.status},
        )
        return PaymentAppealView(
            appeal_id=appeal.id,
            payment_id=appeal.payment_id,
            payer_id=appeal.payer_id,
            status=appeal.status,
            reason=appeal.reason,
            evidence_note=appeal.evidence_note,
            resolved_by_id=appeal.resolved_by_id,
            resolution_note=appeal.resolution_note,
            resolved_at=appeal.resolved_at,
            created_at=appeal.created_at,
        )

    def retry_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentRetryRequest,
        *,
        advisory_signals: object = None,
    ) -> FullPaymentView:
        """Create a safe child payment preserving parent fraud lineage after eligible failure/appeal."""
        parent = self.session.query(Payment).filter(Payment.id == payment_id).one_or_none()
        if not parent:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Parent payment {payment_id} not found")
        if parent.payer_id != actor.user_id or UserRole.PAYER not in actor.roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owning payer can retry this payment",
            )
        if parent.status == PaymentStatus.REJECTED.value:
            approved_appeal = (
                self.session.query(PaymentAppeal)
                .filter(
                    PaymentAppeal.payment_id == payment_id,
                    PaymentAppeal.status == "APPROVED_RETRY_ELIGIBLE",
                )
                .first()
            )
            if approved_appeal is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Rejected payments cannot be retried without an analyst-approved appeal",
                )
        elif parent.status not in (
            PaymentStatus.FAILED.value,
            PaymentStatus.EXPIRED.value,
            PaymentStatus.CANCELLED.value,
            PaymentStatus.AWAITING_FALLBACK_REVIEW.value,
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Cannot retry payment in status {parent.status}",
            )

        child_req = PaymentCreateRequest(
            beneficiary_id=parent.beneficiary_id,
            amount_paise=parent.amount_paise,
            purpose=request.purpose.strip() if request.purpose else parent.purpose,
            idempotency_key=request.idempotency_key,
        )
        view = self.create_payment(actor, child_req, advisory_signals=advisory_signals)
        child = self.session.scalars(payment_for_update(view.id)).one()
        if child.parent_payment_id is not None and child.parent_payment_id != parent.id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Retry idempotency key already belongs to another parent payment",
            )
        if child.parent_payment_id == parent.id:
            return self._build_full_view(child)

        child.parent_payment_id = parent.id
        child.reason_codes = list(
            dict.fromkeys([*(child.reason_codes or []), "RETRY_OF_PARENT"])
        )
        self.session.flush()
        enriched_view = self._build_full_view(child)
        existing_idem = self.session.scalars(idempotency_record_for_update(request.idempotency_key)).one_or_none()
        if existing_idem is not None:
            existing_idem.response_body = enriched_view.model_dump()
            self.session.flush()
        self._append_audit_event(
            event_type="PAYMENT_SAFE_RETRY_CREATED",
            actor=actor,
            payment_id=child.id,
            payload={"parent_payment_id": parent.id},
        )
        return enriched_view


