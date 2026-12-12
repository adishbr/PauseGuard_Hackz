"""Thread-safe in-memory V2 payment lifecycle prototype for hackathon demonstration.

ARCHITECTURAL LIMITATIONS & PHASE SCOPE:
- NON-DURABLE PROTOTYPE: All payment records and state machine transitions are
  maintained in-memory within the active application process. State is NOT persisted
  to durable storage and will not survive process restarts.
- NO REAL SETTLEMENT: Payment execution (status=EXECUTED) represents an in-memory
  mock simulation only. No actual banking network, UPI rails, or persistent ledger
  debits/credits are executed. Durable ledger persistence is deferred to Phase 4.
- CONCURRENCY MODEL: Concurrency protection is provided by threading.Lock for
  synchronous FastAPI endpoints running in worker threads. It guarantees that
  concurrent requests within the single application process transition payment
  state safely and idempotently.

SECURITY INVARIANTS:
1. Payer-only creation & confirmation: Only authenticated owning payers can create
   or confirm execution of payments.
2. Guardian approval NEVER executes payments: A guardian decision can at most
   transition a payment to READY_TO_EXECUTE or REJECTED.
3. Fail-closed 30-second deadline: Guardian decisions after deadline expiry are
   strictly rejected (>= 30s).
4. Fallback review activation: Can ONLY be activated after deadline expiry; fallback
   transition NEVER authorizes payment execution.
5. Anti-replay and idempotency: Duplicate decisions or replayed transitions are rejected.
6. Privacy redaction: Guardians receive only sanitized notifications without sensitive
   financial details (amounts, recipient accounts, or raw purpose).
7. Safe-Lock binary enforcement: Final execution fails closed if Safe-Lock is engaged or missing.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
import threading
from typing import Any, Dict, Optional, Union
from uuid import UUID, uuid4

from fastapi import HTTPException, status

from app.auth.authorization import (
    assert_guardian_cannot_execute,
    authorize_payment_view_level,
    verify_guardian_to_payer_relationship,
)
from app.auth.exceptions import (
    AuthorizationError,
    GuardianAssignmentError,
)
from app.auth.identities import (
    SYNTHETIC_OTHER_PAYER_ID,
    SYNTHETIC_PAYER_ID,
    get_authoritative_guardian_for_payer,
)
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
from app.models.roles import UserRole
from app.services.payment_guards import (
    PaymentGuardError,
    PaymentStatus,
    TrustedActorContext,
    compute_approval_snapshot_hash,
    guardian_approval_target,
    guardian_timeout_target,
    require_payer_confirmation_preconditions,
)
from app.services.policy_engine import capture_evaluation, evaluate_payment_policy


def _build_alert(case_id: str) -> dict:
    """Generate localized, privacy-safe notification alert for a guardian."""
    from safety.guardian_alerts.guardian_alert import build_guardian_alert
    return build_guardian_alert(case_id=case_id)


@dataclass
class PaymentRecord:
    id: str
    payer_id: UUID
    beneficiary_id: str
    amount_paise: int
    purpose: str
    idempotency_key: str
    status: PaymentStatus
    tier: int
    guardian_deadline: Optional[datetime]
    assigned_guardian_id: Optional[UUID]
    created_at: str
    version: int = 1
    decision_recorded_at: Optional[str] = None
    decision_notes: Optional[str] = None
    fallback_activated_at: Optional[str] = None
    confirmed_at: Optional[str] = None
    approved_beneficiary_id: Optional[str] = None
    approved_amount_paise: Optional[int] = None
    approval_snapshot_hash: Optional[str] = None
    parent_payment_id: Optional[str] = None
    step_up_verified_at: Optional[str] = None
    warning_acknowledged_at: Optional[str] = None
    cancelled_at: Optional[str] = None
    updated_at: Optional[str] = None
    reason_codes: Optional[list[str]] = None
    risk_score: int = 0
    evaluation: Optional[dict] = None
    is_synthetic: bool = True
    provenance: str = "live_mock_session"


DEFAULT_MOCK_BALANCE_PAISE = 100000000  # ₹1,000,000 default mock balance


class PaymentService:
    """Thread-safe in-memory repository and state transition orchestrator for V2 payments."""

    def __init__(self) -> None:
        from synthetic_data.demo_histories import DEMO_PROFILE_USER_IDS

        self._lock = threading.RLock()
        self._payments: Dict[str, PaymentRecord] = {}
        self._idempotency_index: Dict[tuple[UUID, str], str] = {}
        self._safe_lock_states: Dict[UUID, bool] = {
            SYNTHETIC_PAYER_ID: False,
            SYNTHETIC_OTHER_PAYER_ID: False,
            **{uid: False for uid in DEMO_PROFILE_USER_IDS},
        }
        self._accounts: Dict[UUID, int] = {}
        self._ledger_entries: list[dict] = []
        self._confirm_idempotency_map: Dict[tuple[str, str], PaymentConfirmResponse] = {}
        self._appeals: Dict[UUID, dict[str, Any]] = {}
        self._payer_metadata: Dict[UUID, Any] = {}
        self._network_edges: tuple[Any, ...] = ()

    def reset_for_testing(self) -> None:
        """Reset repository state for isolated test execution."""
        from synthetic_data.demo_histories import DEMO_PROFILE_USER_IDS

        with self._lock:
            self._payments.clear()
            self._idempotency_index.clear()
            self._safe_lock_states.clear()
            self._safe_lock_states[SYNTHETIC_PAYER_ID] = False
            self._safe_lock_states[SYNTHETIC_OTHER_PAYER_ID] = False
            for uid in DEMO_PROFILE_USER_IDS:
                self._safe_lock_states[uid] = False
            self._accounts.clear()
            self._ledger_entries.clear()
            self._confirm_idempotency_map.clear()
            self._appeals.clear()
            self._payer_metadata.clear()
            self._network_edges = ()
            if hasattr(self, "_audit_chain"):
                delattr(self, "_audit_chain")

    def set_payer_policy_metadata(self, payer_id: UUID, metadata: Any) -> None:
        """Store server-authoritative payer policy metadata."""
        with self._lock:
            self._payer_metadata[payer_id] = metadata

    def get_payer_policy_metadata(self, payer_id: UUID) -> Any:
        """Retrieve server-authoritative payer policy metadata if registered."""
        with self._lock:
            return self._payer_metadata.get(payer_id)

    def set_network_edges(self, edges: tuple[Any, ...]) -> None:
        """Store synthetic payment-network edges for graph-proximity evaluation."""
        with self._lock:
            self._network_edges = tuple(edges)

    def get_network_edges(self) -> tuple[Any, ...]:
        """Return stored synthetic payment-network edges."""
        with self._lock:
            return self._network_edges

    def get_guardian_review_details(self, actor: TrustedActorContext, payment_id: str) -> dict:
        """Expanded review details only for the currently assigned Guardian."""
        if UserRole.GUARDIAN not in actor.roles:
            raise HTTPException(status_code=403, detail="Assigned Guardian access required")
        with self._lock:
            record = self._payments.get(payment_id)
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
        with self._lock:
            record = self._payments.get(payment_id)
            if record and record.payer_id == actor.user_id:
                return record.evaluation
            return None

    def get_payment_reason_codes(self, actor: TrustedActorContext, payment_id: str) -> list[str]:
        """Return policy reason codes for a payment strictly when caller holds full view access."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
            codes = list(record.reason_codes or [])
        view_level = authorize_payment_view_level(
            actor,
            payer_id=record.payer_id,
            assigned_guardian_id=record.assigned_guardian_id,
        )
        if view_level == "full":
            return codes
        return []

    def ensure_user_initialized(
        self,
        user_id: UUID,
        *,
        balance_paise: int = DEFAULT_MOCK_BALANCE_PAISE,
    ) -> None:
        """Initialize mock account balance and Safe-Lock state for a newly signed-up V5 user."""
        with self._lock:
            if user_id not in self._accounts:
                self._accounts[user_id] = balance_paise
            if user_id not in self._safe_lock_states:
                self._safe_lock_states[user_id] = False

    def get_account_balance(self, user_id: UUID) -> int:
        """Retrieve current mock account balance in paise."""
        with self._lock:
            if user_id not in self._accounts:
                self._accounts[user_id] = DEFAULT_MOCK_BALANCE_PAISE
            return self._accounts[user_id]

    def set_account_balance(self, user_id: UUID, balance_paise: int) -> None:
        """Set mock account balance in paise for testing."""
        with self._lock:
            if balance_paise < 0:
                raise ValueError("Account balance cannot be negative")
            self._accounts[user_id] = balance_paise

    def get_ledger_entries(self, payment_id: Optional[str] = None) -> list[dict]:
        """Retrieve immutable mock ledger entries."""
        with self._lock:
            if payment_id:
                return [e for e in self._ledger_entries if e["payment_id"] == payment_id]
            return list(self._ledger_entries)

    def set_safe_lock(self, payer_id: UUID, is_locked: bool) -> None:
        """Set Safe-Lock state for a payer."""
        with self._lock:
            self._safe_lock_states[payer_id] = is_locked

    def get_safe_lock(self, payer_id: UUID) -> Optional[bool]:
        """Get Safe-Lock state for a payer. None if not registered."""
        with self._lock:
            return self._safe_lock_states.get(payer_id)

    def seed_payment(self, record: PaymentRecord) -> None:
        """Seed a specific payment record for testing."""
        with self._lock:
            self._payments[record.id] = record
            self._idempotency_index[(record.payer_id, record.idempotency_key)] = record.id

    def create_payment(
        self,
        actor: TrustedActorContext,
        request: PaymentCreateRequest,
        server_now: Optional[datetime] = None,
        tier: Optional[int] = None,
        advisory_signals: Optional[Any] = None,
    ) -> FullPaymentView:
        """Create a new risk-evaluated mock payment."""
        if not isinstance(actor, TrustedActorContext) or UserRole.PAYER not in actor.roles:
            raise AuthorizationError("Only authenticated payers can create payments")

        now = server_now or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        with self._lock:
            # Check idempotency
            key = (actor.user_id, request.idempotency_key)
            if key in self._idempotency_index:
                existing_id = self._idempotency_index[key]
                existing = self._payments[existing_id]
                return self._build_full_view_from_record(existing)

            # Evaluate risk policy deterministically; fail closed if Safe-Lock state is unavailable
            safe_lock_state = self._safe_lock_states.get(actor.user_id)
            if safe_lock_state is None:
                raise HTTPException(
                    status_code=status.HTTP_423_LOCKED,
                    detail="Authoritative Safe-Lock state is unavailable for payer; payment rejected (fail-closed)",
                )
            if safe_lock_state is True:
                raise HTTPException(
                    status_code=status.HTTP_423_LOCKED,
                    detail="Payment rejected: Safe-Lock is currently engaged",
                )
            safe_lock_locked = False
            from app.services.history_context import (
                evaluate_advisory_with_history,
                extract_payer_history_context,
            )

            hist_ctx = extract_payer_history_context(
                self,
                actor.user_id,
                beneficiary_id=request.beneficiary_id,
                current_amount_paise=request.amount_paise,
                evaluation_time=now,
            )
            effective_advisory = advisory_signals
            if effective_advisory is None and tier is None:
                effective_advisory = evaluate_advisory_with_history(
                    self,
                    payment_id=f"pre_{request.idempotency_key[:32]}",
                    payer_id=actor.user_id,
                    beneficiary_id=request.beneficiary_id,
                    amount_paise=request.amount_paise,
                    evaluation_time=now,
                )

            policy_res = evaluate_payment_policy(
                payer_id=actor.user_id,
                amount_paise=request.amount_paise,
                beneficiary_id=request.beneficiary_id,
                purpose=request.purpose,
                profile_type=hist_ctx.payer_metadata.profile_type,
                notification_preference_paise=hist_ctx.payer_metadata.notification_preference_paise,
                is_safe_locked=safe_lock_locked,
                is_new_beneficiary=hist_ctx.is_new_beneficiary,
                advisory_signals=effective_advisory,
            )

            if tier is not None:
                effective_tier = tier
                requires_guardian = (effective_tier == 3)
                requires_warning_ack = (effective_tier == 1)
            else:
                effective_tier = policy_res.tier
                requires_guardian = policy_res.requires_guardian
                requires_warning_ack = policy_res.requires_warning_ack

            assigned_guardian: Optional[UUID] = None
            deadline: Optional[datetime] = None

            if policy_res.is_hard_blocked:
                init_status = PaymentStatus.REJECTED
            elif requires_guardian:
                # High risk / Tier 3 requires enrolled guardian review
                authoritative_guardian = get_authoritative_guardian_for_payer(actor.user_id)
                if authoritative_guardian is None:
                    # Fail-closed: Payer has no enrolled guardian
                    raise GuardianAssignmentError(
                        "Payment requires guardian review, but payer has no enrolled guardian on record"
                    )
                assigned_guardian = authoritative_guardian
                deadline = now + timedelta(seconds=30)
                init_status = PaymentStatus.AWAITING_GUARDIAN
            elif requires_warning_ack:
                init_status = PaymentStatus.AWAITING_WARNING
            else:
                init_status = PaymentStatus.READY_TO_EXECUTE

            payment_id = f"pg_{uuid4().hex[:16]}"
            record = PaymentRecord(
                id=payment_id,
                payer_id=actor.user_id,
                beneficiary_id=request.beneficiary_id,
                amount_paise=request.amount_paise,
                purpose=request.purpose,
                idempotency_key=request.idempotency_key,
                status=init_status,
                tier=effective_tier,
                guardian_deadline=deadline,
                assigned_guardian_id=assigned_guardian,
                created_at=now.isoformat(),
                version=1,
                reason_codes=list(policy_res.reason_codes),
                evaluation=capture_evaluation(effective_advisory, request.purpose, policy_res.is_hard_blocked),
                risk_score=policy_res.risk_score,
                is_synthetic=True,
                provenance="live_mock_session",
            )

            self._payments[payment_id] = record
            self._idempotency_index[key] = payment_id
            self.get_audit_chain().append(
                "PAYMENT_CREATED",
                {
                    "payment_id": record.id,
                    "payer_id": str(record.payer_id),
                    "amount_paise": record.amount_paise,
                    "tier": record.tier,
                    "status": record.status.value,
                    "is_synthetic": True,
                },
            )

            return self._build_full_view_from_record(record)

    def get_payment_view(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> Union[FullPaymentView, RedactedPaymentView]:
        """Retrieve a payment view based on the caller's server-authorized access level."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

        view_level = authorize_payment_view_level(
            actor,
            payer_id=record.payer_id,
            assigned_guardian_id=record.assigned_guardian_id,
        )

        if view_level == "full":
            with self._lock:
                return self._build_full_view_from_record(record)

        if view_level == "redacted":
            alert_info = _build_alert(case_id=record.id)
            return RedactedPaymentView(
                id=record.id,
                status=record.status.value,
                tier=record.tier,
                guardian_deadline=record.guardian_deadline.isoformat() if record.guardian_deadline else None,
                message=alert_info["message"],
            )

        raise AuthorizationError("Unauthorized to view payment")

    def submit_guardian_decision(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: GuardianDecisionRequest,
        server_now: Optional[datetime] = None,
    ) -> PaymentDecisionResponse:
        """Submit an authenticated guardian decision for a payment awaiting review."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

            # Verify guardian relationship
            verify_guardian_to_payer_relationship(
                actor,
                assigned_guardian_id=record.assigned_guardian_id,
                payer_id=record.payer_id,
            )
            from app.services.guardian_service import get_guardian_service
            if get_guardian_service().is_link_suspended(record.payer_id, actor.user_id):
                raise AuthorizationError(
                    "Forbidden: Guardian link is suspended due to security review and cannot approve or inspect payments."
                )

            # Reject duplicate/replayed decisions
            if record.status != PaymentStatus.AWAITING_GUARDIAN:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Conflict: Payment is in status {record.status.value}, not AWAITING_GUARDIAN. Decision cannot be recorded.",
                )

            now = server_now or datetime.now(timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)

            # Check 30s deadline expiry
            if record.guardian_deadline is not None and now >= record.guardian_deadline:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Guardian decision window has expired (>= 30 seconds)",
                )

            if request.approved:
                try:
                    target_status = guardian_approval_target(
                        status=record.status,
                        actor=actor,
                        assigned_guardian_id=record.assigned_guardian_id,
                        guardian_deadline=record.guardian_deadline,  # type: ignore[arg-type]
                        server_now=now,
                        hard_policy_allows=True,
                    )
                except PaymentGuardError as e:
                    raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(e))

                assert_guardian_cannot_execute(target_state=target_status.value)
                record.status = target_status
                record.approved_beneficiary_id = record.beneficiary_id
                record.approved_amount_paise = record.amount_paise
                record.approval_snapshot_hash = compute_approval_snapshot_hash(
                    record.id, record.beneficiary_id, record.amount_paise
                )
                decision_label = "APPROVED"
            else:
                record.status = PaymentStatus.REJECTED
                decision_label = "REJECTED"

            record.version += 1
            record.decision_recorded_at = now.isoformat()
            record.updated_at = now.isoformat()
            record.decision_notes = request.notes

            return PaymentDecisionResponse(
                payment_id=record.id,
                status=record.status.value,
                decision=decision_label,
                target_status=record.status.value,
                recorded_at=now.isoformat(),
                can_execute_payment=False,
            )

    def activate_fallback(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        server_now: Optional[datetime] = None,
    ) -> PaymentFallbackResponse:
        """Activate fallback review after guardian deadline expiry."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

            # Only owning payer can activate fallback
            if actor.user_id != record.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Only the owning payer can activate fallback review")

            if record.status != PaymentStatus.AWAITING_GUARDIAN:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Conflict: Payment is in status {record.status.value}, cannot activate fallback",
                )

            now = server_now or datetime.now(timezone.utc)
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)

            try:
                target_status = guardian_timeout_target(
                    status=record.status,
                    guardian_deadline=record.guardian_deadline,  # type: ignore[arg-type]
                    server_now=now,
                )
            except PaymentGuardError as e:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Guardian deadline has not expired yet: {e}",
                )

            record.status = target_status
            record.version += 1
            record.fallback_activated_at = now.isoformat()
            record.updated_at = now.isoformat()

            return PaymentFallbackResponse(
                payment_id=record.id,
                status=record.status.value,
                deadline_exceeded_at=now.isoformat(),
                can_authorize_payment=False,
            )

    def confirm_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentConfirmRequest,
    ) -> PaymentConfirmResponse:
        """Confirm final payment execution by the authenticated owning payer."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

            # Check owning payer before idempotency replay so non-payers cannot probe/replay receipts
            if actor.user_id != record.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Forbidden: Only the authenticated owning payer can execute payment")

            # Check confirmation idempotency
            cached_confirm = self._confirm_idempotency_map.get((payment_id, request.idempotency_key))
            if cached_confirm is not None:
                return cached_confirm

            # Reject if already terminal
            if record.status == PaymentStatus.EXECUTED:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Payment has already been executed",
                )

            # Check Safe-Lock; fail closed if state is unavailable or locked
            safe_lock_state = self._safe_lock_states.get(record.payer_id)
            if safe_lock_state is None:
                raise HTTPException(
                    status_code=status.HTTP_423_LOCKED,
                    detail="Authoritative Safe-Lock state is unavailable for payer; payment confirmation rejected (fail-closed)",
                )
            if safe_lock_state is True:
                raise HTTPException(
                    status_code=status.HTTP_423_LOCKED,
                    detail="Payment rejected: Safe-Lock is currently engaged",
                )
            safe_lock_locked = False

            try:
                require_payer_confirmation_preconditions(
                    status=record.status,
                    actor=actor,
                    payer_id=record.payer_id,
                    safe_lock_is_locked=safe_lock_locked,
                    hard_policy_allows=True,
                )
            except PaymentGuardError as e:
                raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))

            if record.tier == 3 and record.approval_snapshot_hash is not None:
                expected_hash = compute_approval_snapshot_hash(
                    record.id, record.beneficiary_id, record.amount_paise
                )
                if (
                    record.approved_beneficiary_id != record.beneficiary_id
                    or record.approved_amount_paise != record.amount_paise
                    or record.approval_snapshot_hash != expected_hash
                ):
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Guardian approval snapshot invalidated by payment modification; re-verification required",
                    )

            # Mock account balance check
            balance = self._accounts.get(record.payer_id, DEFAULT_MOCK_BALANCE_PAISE)
            if balance < record.amount_paise:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Insufficient mock account balance for payment execution",
                )

            # Atomic mock balance debit
            self._accounts[record.payer_id] = balance - record.amount_paise

            now_str = datetime.now(timezone.utc).isoformat()

            # Record immutable mock ledger entry
            ledger_entry = {
                "id": str(uuid4()),
                "payment_id": record.id,
                "account_id": str(record.payer_id),
                "amount_paise": record.amount_paise,
                "entry_type": "DEBIT",
                "idempotency_key": f"debit_{record.id}_{request.idempotency_key}",
                "created_at": now_str,
            }
            self._ledger_entries.append(ledger_entry)

            # In double-entry P2P flows: if beneficiary is a registered user with an account, credit them
            beneficiary_uuid = None
            try:
                beneficiary_uuid = UUID(record.beneficiary_id)
            except (ValueError, TypeError, AttributeError):
                pass

            if beneficiary_uuid is not None:
                ben_balance = self._accounts.get(beneficiary_uuid, DEFAULT_MOCK_BALANCE_PAISE)
                self._accounts[beneficiary_uuid] = ben_balance + record.amount_paise
                credit_entry = {
                    "id": str(uuid4()),
                    "payment_id": record.id,
                    "account_id": str(beneficiary_uuid),
                    "amount_paise": record.amount_paise,
                    "entry_type": "CREDIT",
                    "idempotency_key": f"credit_{record.id}_{request.idempotency_key}",
                    "created_at": now_str,
                }
                self._ledger_entries.append(credit_entry)

            record.status = PaymentStatus.EXECUTED
            record.version += 1
            record.confirmed_at = now_str
            record.updated_at = now_str
            self.get_audit_chain().append(
                "PAYMENT_EXECUTED",
                {
                    "payment_id": record.id,
                    "payer_id": str(record.payer_id),
                    "amount_paise": record.amount_paise,
                    "new_balance_paise": self._accounts[record.payer_id],
                    "is_synthetic": True,
                },
            )

            response = PaymentConfirmResponse(
                payment_id=record.id,
                status=record.status.value,
                amount_paise=record.amount_paise,
                confirmed_at=now_str,
            )
            self._confirm_idempotency_map[(payment_id, request.idempotency_key)] = response
            return response

    def cancel_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> PaymentConfirmResponse:
        """Cancel an eligible non-terminal payment by the authenticated owning payer."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

            if actor.user_id != record.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Forbidden: Only the authenticated owning payer can cancel a payment")

            if record.status in (
                PaymentStatus.EXECUTED,
                PaymentStatus.REJECTED,
                PaymentStatus.CANCELLED,
                PaymentStatus.EXPIRED,
                PaymentStatus.FAILED,
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Cannot cancel terminal payment in state {record.status.value}",
                )

            now_str = datetime.now(timezone.utc).isoformat()
            record.status = PaymentStatus.CANCELLED
            record.version += 1
            record.cancelled_at = now_str
            record.updated_at = now_str
            self.get_audit_chain().append(
                "PAYMENT_CANCELLED",
                {
                    "payment_id": record.id,
                    "payer_id": str(record.payer_id),
                    "amount_paise": record.amount_paise,
                    "status": record.status.value,
                    "is_synthetic": True,
                },
            )

            return PaymentConfirmResponse(
                payment_id=record.id,
                status=record.status.value,
                amount_paise=record.amount_paise,
                confirmed_at=now_str,
            )

    def acknowledge_warning(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> PaymentWarningAckResponse:
        """Acknowledge high-risk or threshold warning by the owning payer."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

            if actor.user_id != record.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Only the owning payer can acknowledge a payment warning")

            if record.status != PaymentStatus.AWAITING_WARNING:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Payment is in status {record.status.value}, cannot acknowledge warning",
                )

            now_str = datetime.now(timezone.utc).isoformat()
            record.status = PaymentStatus.READY_TO_EXECUTE
            record.version += 1
            record.warning_acknowledged_at = now_str
            record.updated_at = now_str

            return PaymentWarningAckResponse(
                payment_id=record.id,
                status=record.status.value,
                acknowledged_at=now_str,
                can_execute_payment=False,
            )

    def _build_redacted_view(self, record: PaymentRecord) -> RedactedPaymentView:
        alert_info = _build_alert(case_id=record.id)
        return RedactedPaymentView(
            id=record.id,
            status=record.status.value,
            tier=record.tier,
            guardian_deadline=record.guardian_deadline.isoformat() if record.guardian_deadline else None,
            message=alert_info["message"],
        )

    def list_payments_with_total(
        self,
        actor: TrustedActorContext,
        limit: int = 20,
        offset: int = 0,
        *,
        filters: Optional[Any] = None,
    ) -> tuple[list[Union[FullPaymentView, RedactedPaymentView]], int]:
        """List payments accessible to the actor with server-side filtering, deterministic ordering, and total count."""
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

        with self._lock:
            if UserRole.PAYER in actor.roles:
                owned = [r for r in self._payments.values() if r.payer_id == actor.user_id]
                page, total = filter_and_paginate_items(
                    owned,
                    get_id=lambda r: r.id,
                    get_status=lambda r: r.status.value,
                    get_beneficiary_id=lambda r: r.beneficiary_id,
                    get_purpose=lambda r: r.purpose,
                    get_created_at=lambda r: r.created_at,
                    filters=eff_filters,
                )
                return [self._build_full_view_from_record(r) for r in page], total

            if UserRole.GUARDIAN in actor.roles:
                if eff_filters.has_payer_only_filters:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Forbidden: Guardians cannot apply payer history search or filter parameters",
                    )
                assigned_records = [
                    r for r in self._payments.values() if r.assigned_guardian_id == actor.user_id
                ]
                assigned_records.sort(
                    key=lambda r: sort_key_newest_first(r.created_at, r.id),
                    reverse=True,
                )
                total = len(assigned_records)
                page = assigned_records[eff_filters.offset : eff_filters.offset + eff_filters.limit]
                return [self._build_redacted_view(r) for r in page], total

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
        filters: Optional[Any] = None,
    ) -> list[Union[FullPaymentView, RedactedPaymentView]]:
        """List payments accessible to the actor with strict role-based privacy redaction."""
        items, _ = self.list_payments_with_total(actor, limit=limit, offset=offset, filters=filters)
        return items

    def get_account_balance_info(self, user_id: UUID) -> tuple[int, int]:
        """Retrieve balance in paise and number of ledger entries for a user."""
        with self._lock:
            if user_id not in self._accounts:
                self._accounts[user_id] = DEFAULT_MOCK_BALANCE_PAISE
            balance = self._accounts[user_id]
            ledger_count = len([e for e in self._ledger_entries if e["account_id"] == str(user_id)])
            return balance, ledger_count

    def get_payment_events(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> list[dict]:
        """Retrieve audit/lifecycle events for a payment."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")

        view_level = authorize_payment_view_level(
            actor,
            payer_id=record.payer_id,
            assigned_guardian_id=record.assigned_guardian_id,
        )

        with self._lock:
            is_seeded_history = record.provenance == "synthetic_90d_history_seed"
            init_event_type = (
                "SYNTHETIC_HISTORY_IMPORTED" if is_seeded_history else "PAYMENT_CREATED"
            )
            created_ts = record.created_at if record.created_at else None
            events: list[dict] = [
                {
                    "event_type": init_event_type,
                    "payment_id": record.id,
                    "status": record.status.value if is_seeded_history else "CREATED",
                    "timestamp": created_ts,
                    "created_at": created_ts,
                    "is_synthetic": record.is_synthetic,
                    "provenance": record.provenance,
                }
            ]
            if is_seeded_history:
                if record.status == PaymentStatus.EXECUTED and record.confirmed_at:
                    events.append(
                        {
                            "event_type": "SYNTHETIC_SETTLEMENT_RECORDED",
                            "payment_id": record.id,
                            "status": record.status.value,
                            "timestamp": record.confirmed_at,
                            "created_at": record.confirmed_at,
                            "is_synthetic": True,
                            "provenance": record.provenance,
                        }
                    )
            else:
                if record.warning_acknowledged_at:
                    events.append(
                        {
                            "event_type": "WARNING_ACKNOWLEDGED",
                            "payment_id": record.id,
                            "status": "READY_TO_EXECUTE",
                            "timestamp": record.warning_acknowledged_at,
                            "created_at": record.warning_acknowledged_at,
                        }
                    )
                if record.step_up_verified_at:
                    events.append(
                        {
                            "event_type": "STEP_UP_VERIFIED",
                            "payment_id": record.id,
                            "status": "READY_TO_EXECUTE",
                            "timestamp": record.step_up_verified_at,
                            "created_at": record.step_up_verified_at,
                        }
                    )
                if record.decision_recorded_at:
                    events.append(
                        {
                            "event_type": "GUARDIAN_DECISION",
                            "payment_id": record.id,
                            "status": record.status.value,
                            "timestamp": record.decision_recorded_at,
                            "created_at": record.decision_recorded_at,
                        }
                    )
                if record.fallback_activated_at:
                    events.append(
                        {
                            "event_type": "FALLBACK_ACTIVATED",
                            "payment_id": record.id,
                            "status": "AWAITING_FALLBACK_REVIEW",
                            "timestamp": record.fallback_activated_at,
                            "created_at": record.fallback_activated_at,
                        }
                    )
                if record.cancelled_at:
                    events.append(
                        {
                            "event_type": "PAYMENT_CANCELLED",
                            "payment_id": record.id,
                            "status": "CANCELLED",
                            "timestamp": record.cancelled_at,
                            "created_at": record.cancelled_at,
                        }
                    )
                if record.confirmed_at:
                    events.append(
                        {
                            "event_type": "PAYMENT_CONFIRMED",
                            "payment_id": record.id,
                            "status": record.status.value,
                            "timestamp": record.confirmed_at,
                            "created_at": record.confirmed_at,
                        }
                    )

            if view_level == "redacted":
                for ev in events:
                    ev.pop("amount_paise", None)
                    ev.pop("purpose", None)
                    ev.pop("provenance", None)
                    ev["redacted"] = True
            return events

    def get_guardian_pending_reviews(
        self,
        guardian_id: UUID,
    ) -> list[RedactedPaymentView]:
        """Retrieve active pending reviews assigned to a guardian."""
        with self._lock:
            pending: list[RedactedPaymentView] = []
            for record in self._payments.values():
                if (
                    record.assigned_guardian_id == guardian_id
                    and record.status == PaymentStatus.AWAITING_GUARDIAN
                ):
                    pending.append(self._build_redacted_view(record))
            return pending

    def toggle_safe_lock(
        self,
        payer_id: UUID,
        is_locked: bool,
    ) -> tuple[bool, int, str]:
        """Toggle Safe-Lock state for a payer."""
        with self._lock:
            self._safe_lock_states[payer_id] = is_locked
            now_str = datetime.now(timezone.utc).isoformat()
            return is_locked, 1, now_str

    def get_safe_lock_status(
        self,
        payer_id: UUID,
    ) -> tuple[bool, int, Optional[str]]:
        """Retrieve Safe-Lock status for a payer."""
        with self._lock:
            locked = self._safe_lock_states.get(payer_id)
            if locked is None:
                raise HTTPException(
                    status_code=status.HTTP_423_LOCKED,
                    detail="Authoritative Safe-Lock state is unavailable for payer (fail-closed)",
                )
            return locked, 1, datetime.now(timezone.utc).isoformat()

    def verify_audit_chain(self) -> tuple[bool, int, str]:
        """Verify mock audit hash chain."""
        with self._lock:
            if not hasattr(self, "_audit_chain") or not self._audit_chain.records:
                from safety.audit.audit_chain import AuditChain
                self._audit_chain = AuditChain()
                self._audit_chain.append("SYSTEM_START", {"status": "initialized"})
            valid = self._audit_chain.verify()
            return valid, len(self._audit_chain.records), self._audit_chain.records[-1].record_hash

    def get_payment_payer_id(self, payment_id: str) -> Optional[UUID]:
        """Resolve the owning payer UUID for internal event routing."""
        with self._lock:
            record = self._payments.get(payment_id)
            return record.payer_id if record is not None else None

    def get_audit_chain(self):
        """Retrieve mock audit chain for anchoring."""
        with self._lock:
            if not hasattr(self, "_audit_chain") or not self._audit_chain.records:
                from safety.audit.audit_chain import AuditChain
                self._audit_chain = AuditChain()
                self._audit_chain.append("SYSTEM_START", {"status": "initialized"})
            return self._audit_chain

    def _compute_debited_paise_unlocked(self, record: PaymentRecord) -> Optional[int]:
        debit_entries = [
            e
            for e in self._ledger_entries
            if e.get("payment_id") == record.id and e.get("entry_type") == "DEBIT"
        ]
        if debit_entries:
            return int(sum(int(e["amount_paise"]) for e in debit_entries))
        if record.status != PaymentStatus.EXECUTED:
            return 0
        return None

    def _build_full_view_from_record(self, record: PaymentRecord) -> FullPaymentView:
        from synthetic_data.demo_histories import resolve_recipient_display_name

        created_ts = record.created_at if record.created_at else None
        updated_ts = (
            record.updated_at
            or record.confirmed_at
            or record.cancelled_at
            or record.decision_recorded_at
            or record.fallback_activated_at
            or record.warning_acknowledged_at
            or record.step_up_verified_at
            or created_ts
        )
        return FullPaymentView(
            id=record.id,
            status=record.status.value,
            tier=record.tier,
            amount_paise=record.amount_paise,
            beneficiary_id=record.beneficiary_id,
            beneficiary_display_name=resolve_recipient_display_name(record.beneficiary_id),
            purpose=record.purpose,
            direction="SENT",
            guardian_deadline=record.guardian_deadline.isoformat() if record.guardian_deadline else None,
            assigned_guardian_id=str(record.assigned_guardian_id) if record.assigned_guardian_id else None,
            version=record.version,
            parent_payment_id=record.parent_payment_id,
            step_up_verified=record.step_up_verified_at is not None,
            created_at=created_ts,
            updated_at=updated_ts,
            confirmed_at=record.confirmed_at,
            decision_recorded_at=record.decision_recorded_at,
            fallback_activated_at=record.fallback_activated_at,
            debited_amount_paise=self._compute_debited_paise_unlocked(record),
            risk_score=record.risk_score,
            reason_codes=list(record.reason_codes or []),
            is_synthetic=record.is_synthetic,
            provenance=record.provenance,
        )

    def update_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentUpdateRequest,
    ) -> FullPaymentView:
        """Modify non-terminal payment fields; invalidates any prior guardian approval on payee/amount edit."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
            if actor.user_id != record.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Only the owning payer can modify a pending payment")
            if record.status in (
                PaymentStatus.EXECUTED,
                PaymentStatus.REJECTED,
                PaymentStatus.CANCELLED,
                PaymentStatus.EXPIRED,
                PaymentStatus.FAILED,
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Cannot modify terminal payment in state {record.status.value}",
                )

            new_ben = request.beneficiary_id.strip() if request.beneficiary_id else record.beneficiary_id
            new_amt = request.amount_paise if request.amount_paise is not None else record.amount_paise
            new_purpose = request.purpose.strip() if request.purpose else record.purpose
            material_changed = (new_ben != record.beneficiary_id) or (new_amt != record.amount_paise)

            if material_changed or new_purpose != record.purpose:
                record.evaluation = None
            record.beneficiary_id = new_ben
            record.amount_paise = new_amt
            record.purpose = new_purpose

            policy_res = evaluate_payment_policy(
                payer_id=actor.user_id,
                amount_paise=record.amount_paise,
                beneficiary_id=record.beneficiary_id,
                purpose=record.purpose,
                is_safe_locked=False,
            )
            now = datetime.now(timezone.utc)
            if policy_res.is_hard_blocked:
                record.status = PaymentStatus.REJECTED
                record.approved_beneficiary_id = None
                record.approved_amount_paise = None
                record.approval_snapshot_hash = None
            elif material_changed and (
                record.approval_snapshot_hash is not None
                or record.tier == 3
                or policy_res.requires_guardian
            ):
                authoritative_guardian = get_authoritative_guardian_for_payer(actor.user_id)
                if authoritative_guardian is None:
                    raise GuardianAssignmentError(
                        "Payment modification invalidates prior approval and requires an active guardian"
                    )
                record.assigned_guardian_id = authoritative_guardian
                record.approved_beneficiary_id = None
                record.approved_amount_paise = None
                record.approval_snapshot_hash = None
                record.decision_recorded_at = None
                record.decision_notes = None
                record.status = PaymentStatus.AWAITING_GUARDIAN
                record.tier = max(record.tier, policy_res.tier, 3)
                record.guardian_deadline = now + timedelta(seconds=30)

            record.version += 1
            return self._build_full_view_from_record(record)

    def verify_step_up(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentStepUpRequest,
    ) -> PaymentStepUpResponse:
        """Complete step-up authentication challenge (WebAuthn stub / OTP step-up)."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
            if actor.user_id != record.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Only the owning payer can verify step-up challenge")
            if record.status != PaymentStatus.AWAITING_STEP_UP:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Payment is in state {record.status.value}, not AWAITING_STEP_UP",
                )
            if not request.assertion_token.strip():
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Valid assertion token required")

            now = datetime.now(timezone.utc)
            record.step_up_verified_at = now.isoformat()
            record.status = PaymentStatus.READY_TO_EXECUTE
            record.version += 1
            return PaymentStepUpResponse(
                payment_id=record.id,
                status=record.status.value,
                step_up_verified=True,
                verified_at=now,
                is_mock_step_up=True,
            )

    def activate_backup_guardian(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> BackupGuardianActivateResponse:
        """Re-route payment review to an active verified backup guardian when primary fails over."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
            if actor.user_id != record.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Only the owning payer can activate a backup guardian")
            if record.status not in (PaymentStatus.AWAITING_GUARDIAN, PaymentStatus.AWAITING_FALLBACK_REVIEW):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Backup guardian failover unavailable in state {record.status.value}",
                )

            from app.services.guardian_service import get_guardian_service
            backup_id = get_guardian_service().get_backup_guardian_for_payer(actor.user_id)
            if backup_id is None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="No active backup guardian enrolled for payer",
                )
            if record.assigned_guardian_id == backup_id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Backup guardian is already assigned to this payment",
                )
            now = datetime.now(timezone.utc)
            new_deadline = now + timedelta(seconds=30)
            record.assigned_guardian_id = backup_id
            record.status = PaymentStatus.AWAITING_GUARDIAN
            record.guardian_deadline = new_deadline
            record.updated_at = now.isoformat()
            record.version += 1
            return BackupGuardianActivateResponse(
                payment_id=record.id,
                status=record.status.value,
                assigned_guardian_id=backup_id,
                guardian_deadline=new_deadline,
            )

    def create_appeal(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentAppealCreateRequest,
    ) -> PaymentAppealView:
        """Allow owning payer to appeal a rejected, expired, failed, or fallback payment."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
            if actor.user_id != record.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Only the owning payer can appeal this payment")
            if record.status not in (
                PaymentStatus.REJECTED,
                PaymentStatus.EXPIRED,
                PaymentStatus.FAILED,
                PaymentStatus.AWAITING_FALLBACK_REVIEW,
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Cannot appeal payment in status {record.status.value}",
                )
            now = datetime.now(timezone.utc)
            appeal_id = uuid4()
            entry = {
                "appeal_id": appeal_id,
                "payment_id": payment_id,
                "payer_id": actor.user_id,
                "status": "OPEN",
                "reason": request.reason.strip(),
                "evidence_note": request.evidence_note.strip() if request.evidence_note else None,
                "resolved_by_id": None,
                "resolution_note": None,
                "resolved_at": None,
                "created_at": now,
            }
            self._appeals[appeal_id] = entry
            return PaymentAppealView(**entry)

    def list_appeals(
        self,
        actor: TrustedActorContext,
        payment_id: str,
    ) -> list[PaymentAppealView]:
        """List appeals for a payment (owning payer, analyst, or admin)."""
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
            is_privileged = UserRole.ANALYST in actor.roles or UserRole.ADMIN in actor.roles
            if not is_privileged and record.payer_id != actor.user_id:
                raise AuthorizationError("Forbidden: Not authorized to view appeals for this payment")
            return [
                PaymentAppealView(**a)
                for a in self._appeals.values()
                if a["payment_id"] == payment_id
            ]

    def resolve_appeal(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        appeal_id: UUID,
        request: PaymentAppealResolveRequest,
    ) -> PaymentAppealView:
        """Resolve an open appeal; strictly restricted to Analyst or Admin (no payer self-approval)."""
        if UserRole.ANALYST not in actor.roles and UserRole.ADMIN not in actor.roles:
            raise AuthorizationError("Forbidden: Only an independent analyst or admin can resolve appeals")
        with self._lock:
            record = self._payments.get(payment_id)
            if record is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Payment not found")
            if record.payer_id == actor.user_id:
                raise AuthorizationError("Forbidden: Self-approval of an appeal by the transaction payer is prohibited")
            appeal = self._appeals.get(appeal_id)
            if appeal is None or appeal["payment_id"] != payment_id:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Appeal not found")
            if appeal["status"] != "OPEN":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Appeal is already resolved in status {appeal['status']}",
                )
            now = datetime.now(timezone.utc)
            appeal["status"] = "APPROVED_RETRY_ELIGIBLE" if request.approved else "REJECTED"
            appeal["resolved_by_id"] = actor.user_id
            appeal["resolution_note"] = request.resolution_note.strip()
            appeal["resolved_at"] = now
            return PaymentAppealView(**appeal)

    def retry_payment(
        self,
        actor: TrustedActorContext,
        payment_id: str,
        request: PaymentRetryRequest,
        *,
        advisory_signals: Any = None,
    ) -> FullPaymentView:
        """Create a safe child payment preserving parent fraud lineage after eligible failure/appeal."""
        with self._lock:
            parent = self._payments.get(payment_id)
            if parent is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Parent payment not found")
            if actor.user_id != parent.payer_id or UserRole.PAYER not in actor.roles:
                raise AuthorizationError("Only the owning payer can retry this payment")

            if parent.status == PaymentStatus.REJECTED:
                has_approved_appeal = any(
                    a["payment_id"] == payment_id and a["status"] == "APPROVED_RETRY_ELIGIBLE"
                    for a in self._appeals.values()
                )
                if not has_approved_appeal:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Rejected payments cannot be retried without an analyst-approved appeal",
                    )
            elif parent.status not in (
                PaymentStatus.FAILED,
                PaymentStatus.EXPIRED,
                PaymentStatus.CANCELLED,
                PaymentStatus.AWAITING_FALLBACK_REVIEW,
            ):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Cannot retry payment in status {parent.status.value}",
                )

        child_req = PaymentCreateRequest(
            beneficiary_id=parent.beneficiary_id,
            amount_paise=parent.amount_paise,
            purpose=request.purpose.strip() if request.purpose else parent.purpose,
            idempotency_key=request.idempotency_key,
        )
        view = self.create_payment(actor, child_req, advisory_signals=advisory_signals)
        with self._lock:
            child = self._payments[view.id]
            if child.parent_payment_id is not None and child.parent_payment_id != parent.id:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Retry idempotency key already belongs to another parent payment",
                )
            if child.parent_payment_id == parent.id:
                return self._build_full_view_from_record(child)
            child.parent_payment_id = parent.id
            child.reason_codes = list(
                dict.fromkeys([*(child.reason_codes or []), "RETRY_OF_PARENT"])
            )
            self.get_audit_chain().append(
                "PAYMENT_SAFE_RETRY_CREATED",
                {
                    "payment_id": child.id,
                    "parent_payment_id": parent.id,
                    "payer_id": str(actor.user_id),
                    "amount_paise": child.amount_paise,
                    "status": child.status.value,
                    "is_synthetic": True,
                },
            )
            return self._build_full_view_from_record(child)




_default_payment_service: Optional[PaymentService] = None


def get_payment_service() -> PaymentService:
    """Retrieve or initialize the global PaymentService singleton."""
    global _default_payment_service
    if _default_payment_service is None:
        _default_payment_service = PaymentService()
    return _default_payment_service
