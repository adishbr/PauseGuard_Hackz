"""Historical feature extraction connecting stored payment/ledger history to policy & advisory evaluation.

SECURITY & ANTI-LEAKAGE INVARIANTS:
1. Chronological Strictness: Only records strictly earlier than the evaluation timestamp
   (`created_at < evaluation_time`) are eligible. Future and concurrent/self records are excluded.
2. Settled-Only Baselines: Spending baselines and beneficiary familiarity (`PayerHistoryProfile`)
   are computed strictly from earlier `EXECUTED` payments. Rejected, cancelled, failed, expired,
   and pending attempts never establish familiarity or distort median spending.
3. Velocity Window Accuracy: Rolling velocity counts earlier attempts inside
   `[evaluation_time - window, evaluation_time)` plus the incoming attempt.
4. Server-Authoritative Profile Metadata: Payer `AccountProfileType` and `notification_preference_paise`
   come exclusively from server-provisioned account state, never from untrusted client request claims.
5. Zero Ground-Truth Leakage: No `ground_truth_label`, `expected_policy_tier`, or scenario category
   is ever stored on or passed into inference inputs.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional
from uuid import UUID

from app.services.policy_engine import MOCK_FLAGGED_BENEFICIARIES
from intelligence.advisory.adapter import DIAGNOSTIC_TIMEOUT, DIAGNOSTIC_UNHANDLED_EXCEPTION, evaluate_advisory
from intelligence.advisory.types import AdvisoryRequest, VelocityContext, get_default_scoring_config
from intelligence.behavioral.baseline_evaluator import PayerHistoryProfile
from intelligence.mule_graph.graph_proximity import SyntheticTransactionGraph
from intelligence.policy_lab.policy_evaluator import get_default_synthetic_velocity_thresholds
from intelligence.schemas.risk_signals import AccountProfileType, RiskSignals, make_degraded_advisory
from synthetic_data.demo_histories import SyntheticNetworkEdge, generate_synthetic_network_edges
from synthetic_data.generator import load_mock_registry_with_status


def _parse_utc(value: datetime | str | None) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        parsed = datetime.fromisoformat(raw)
        return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    return None


@dataclass(frozen=True)
class PayerPolicyMetadata:
    """Server-authoritative account profile and preference metadata for policy evaluation."""

    profile_type: AccountProfileType = AccountProfileType.PERSONAL
    notification_preference_paise: Optional[int] = None
    starting_balance_paise: Optional[int] = None
    profile_key: Optional[str] = None
    is_synthetic: bool = True


@dataclass(frozen=True)
class _HistoricalPaymentSnapshot:
    payment_id: str
    payer_id: UUID
    beneficiary_id: str
    amount_paise: int
    status: str
    created_at: datetime


@dataclass(frozen=True)
class HistoricalEvaluationContext:
    """Extracted pre-payment historical inputs for advisory and deterministic policy engines."""

    payer_metadata: PayerPolicyMetadata
    history_profile: PayerHistoryProfile
    velocity_context: VelocityContext
    transaction_graph: SyntheticTransactionGraph
    prior_settled_count: int
    prior_transfers_to_beneficiary: int
    is_new_beneficiary: bool


def resolve_authoritative_payer_metadata(engine: Any, payer_id: UUID) -> PayerPolicyMetadata:
    """Resolve server-authoritative payer metadata from the active storage engine.

    Never reads client-supplied profile_type claims or hardcodes payer IDs.
    """
    if hasattr(engine, "get_payer_policy_metadata"):
        meta = engine.get_payer_policy_metadata(payer_id)
        if isinstance(meta, PayerPolicyMetadata):
            return meta

    session = getattr(engine, "session", None)
    if session is not None:
        try:
            from app.models.audit import AuditEvent

            rows = (
                session.query(AuditEvent)
                .filter(
                    AuditEvent.actor_id == payer_id,
                    AuditEvent.event_type == "DEMO_PROFILE_PROVISIONED",
                )
                .order_by(AuditEvent.append_seq.desc())
                .all()
            )
            if isinstance(rows, list) and rows:
                payload = rows[0].payload_json or {}
                raw_prof = payload.get("account_profile_type", AccountProfileType.PERSONAL.value)
                prof_enum = (
                    AccountProfileType(raw_prof)
                    if raw_prof in AccountProfileType._value2member_map_
                    else AccountProfileType.PERSONAL
                )
                pref = payload.get("notification_preference_paise")
                start_bal = payload.get("starting_balance_paise")
                return PayerPolicyMetadata(
                    profile_type=prof_enum,
                    notification_preference_paise=pref if isinstance(pref, int) else None,
                    starting_balance_paise=start_bal if isinstance(start_bal, int) else None,
                    profile_key=payload.get("profile_key"),
                    is_synthetic=bool(payload.get("is_synthetic", True)),
                )
        except Exception:
            pass

    return PayerPolicyMetadata()


def _load_all_payment_snapshots(engine: Any) -> list[_HistoricalPaymentSnapshot]:
    """Read stored payment snapshots safely from PaymentService or DurablePaymentEngine."""
    # 1. In-memory PaymentService
    payments_dict = getattr(engine, "_payments", None)
    lock = getattr(engine, "_lock", None)
    if isinstance(payments_dict, dict):
        records = list(payments_dict.values()) if lock is None else _copy_under_lock(lock, payments_dict)
        snapshots: list[_HistoricalPaymentSnapshot] = []
        for r in records:
            ts = _parse_utc(getattr(r, "created_at", None))
            if ts is None:
                continue
            status_val = r.status.value if hasattr(r.status, "value") else str(r.status)
            snapshots.append(
                _HistoricalPaymentSnapshot(
                    payment_id=str(r.id),
                    payer_id=r.payer_id,
                    beneficiary_id=str(r.beneficiary_id),
                    amount_paise=int(r.amount_paise),
                    status=status_val,
                    created_at=ts,
                )
            )
        return snapshots

    # 2. SQLAlchemy DurablePaymentEngine (defensive against Mock(spec=Session) in unit tests)
    session = getattr(engine, "session", None)
    if session is not None:
        try:
            from app.models.payment import Payment

            rows = session.query(Payment).all()
            if not isinstance(rows, (list, tuple)):
                return []
            snapshots = []
            for r in rows:
                if not isinstance(getattr(r, "amount_paise", None), int):
                    continue
                ts = _parse_utc(getattr(r, "created_at", None))
                if ts is None:
                    continue
                status_val = r.status.value if hasattr(r.status, "value") else str(r.status)
                snapshots.append(
                    _HistoricalPaymentSnapshot(
                        payment_id=str(r.id),
                        payer_id=r.payer_id,
                        beneficiary_id=str(r.beneficiary_id),
                        amount_paise=int(r.amount_paise),
                        status=status_val,
                        created_at=ts,
                    )
                )
            return snapshots
        except Exception:
            return []

    return []


def _copy_under_lock(lock: Any, mapping: dict[str, Any]) -> list[Any]:
    with lock:
        return list(mapping.values())


def _load_network_edges(engine: Any) -> tuple[SyntheticNetworkEdge, ...]:
    if hasattr(engine, "get_network_edges"):
        edges = engine.get_network_edges()
        if isinstance(edges, tuple) and edges:
            return edges
    return generate_synthetic_network_edges()


def extract_payer_history_context(
    engine: Any,
    payer_id: UUID,
    *,
    beneficiary_id: str,
    current_amount_paise: int,
    evaluation_time: Optional[datetime] = None,
    rolling_window_minutes: Optional[int] = None,
    exclude_payment_id: Optional[str] = None,
) -> HistoricalEvaluationContext:
    """Compute baseline, familiarity, velocity, and graph inputs strictly before `evaluation_time`."""
    eval_utc = _parse_utc(evaluation_time) or datetime.now(timezone.utc)
    vel_thresholds = get_default_synthetic_velocity_thresholds()
    window_mins = rolling_window_minutes or vel_thresholds.rolling_window_minutes

    payer_meta = resolve_authoritative_payer_metadata(engine, payer_id)
    all_snapshots = _load_all_payment_snapshots(engine)

    # Anti-leakage: strictly earlier than evaluation_time (`created_at < eval_utc`)
    eligible_all = [
        s
        for s in all_snapshots
        if s.created_at < eval_utc and (exclude_payment_id is None or s.payment_id != exclude_payment_id)
    ]
    eligible_payer = [s for s in eligible_all if s.payer_id == payer_id]
    eligible_payer.sort(key=lambda s: s.created_at)

    # 1. Spending baseline & recipient familiarity: strictly from earlier EXECUTED payments
    settled_payer = [s for s in eligible_payer if s.status == "EXECUTED"]
    settled_amounts = tuple(s.amount_paise for s in settled_payer)
    ben_counts: dict[str, int] = dict(Counter(s.beneficiary_id for s in settled_payer))
    prior_to_target = ben_counts.get(beneficiary_id, 0)

    history_profile = PayerHistoryProfile(
        payer_id=str(payer_id),
        profile_type=payer_meta.profile_type,
        settled_amounts_paise=settled_amounts,
        beneficiary_history=ben_counts,
    )

    # 2. Velocity window: earlier payment attempts in `[eval_utc - window, eval_utc)` + incoming attempt
    window_cutoff = eval_utc - timedelta(minutes=window_mins)
    window_attempts = [s for s in eligible_payer if window_cutoff <= s.created_at < eval_utc]
    velocity_context = VelocityContext(
        rolling_window_minutes=window_mins,
        attempts_in_window=len(window_attempts) + 1,
        total_amount_paise_in_window=sum(s.amount_paise for s in window_attempts) + current_amount_paise,
        structuring_threshold_attempts=vel_thresholds.structuring_threshold_attempts,
        structuring_threshold_amount_paise=vel_thresholds.structuring_threshold_amount_paise,
    )

    # 3. Transaction graph: chronologically earlier synthetic network edges + earlier EXECUTED payments
    graph = SyntheticTransactionGraph()
    flagged_dict, reg_status = load_mock_registry_with_status()
    graph.flagged_mule_nodes.update(MOCK_FLAGGED_BENEFICIARIES)
    if reg_status == "performed" and flagged_dict:
        graph.flagged_mule_nodes.update(flagged_dict.keys())

    for edge in _load_network_edges(engine):
        if edge.created_at < eval_utc:
            graph.add_transaction(edge.payer_id, edge.beneficiary_id)

    for snap in eligible_all:
        if snap.status == "EXECUTED":
            graph.add_transaction(str(snap.payer_id), snap.beneficiary_id)

    return HistoricalEvaluationContext(
        payer_metadata=payer_meta,
        history_profile=history_profile,
        velocity_context=velocity_context,
        transaction_graph=graph,
        prior_settled_count=len(settled_payer),
        prior_transfers_to_beneficiary=prior_to_target,
        is_new_beneficiary=(prior_to_target == 0),
    )


def build_advisory_request_from_history(
    engine: Any,
    *,
    payment_id: str,
    payer_id: UUID,
    beneficiary_id: str,
    amount_paise: int,
    evaluation_time: Optional[datetime] = None,
    transcript_text: Optional[str] = None,
    transcript_consented: bool = False,
    exclude_payment_id: Optional[str] = None,
) -> tuple[AdvisoryRequest, HistoricalEvaluationContext]:
    """Construct a complete AdvisoryRequest backed by chronologically filtered history."""
    hist_ctx = extract_payer_history_context(
        engine,
        payer_id,
        beneficiary_id=beneficiary_id,
        current_amount_paise=amount_paise,
        evaluation_time=evaluation_time,
        exclude_payment_id=exclude_payment_id,
    )
    adv_req = AdvisoryRequest(
        payment_id=payment_id,
        payer_id=str(payer_id),
        beneficiary_id=beneficiary_id,
        amount_paise=amount_paise,
        profile=hist_ctx.history_profile,
        transaction_graph=hist_ctx.transaction_graph,
        velocity_context=hist_ctx.velocity_context,
        transcript_text=transcript_text,
        transcript_consented=transcript_consented,
        scoring_config=get_default_scoring_config(),
    )
    return adv_req, hist_ctx


def evaluate_advisory_with_history(
    engine: Any,
    *,
    payment_id: str,
    payer_id: UUID,
    beneficiary_id: str,
    amount_paise: int,
    evaluation_time: Optional[datetime] = None,
    transcript_text: Optional[str] = None,
    transcript_consented: bool = False,
    evaluator_fn: Callable[[AdvisoryRequest], Any] = evaluate_advisory,
) -> RiskSignals:
    """Synchronously evaluate advisory signals from stored history with fail-closed isolation."""
    try:
        adv_req, _ = build_advisory_request_from_history(
            engine,
            payment_id=payment_id,
            payer_id=payer_id,
            beneficiary_id=beneficiary_id,
            amount_paise=amount_paise,
            evaluation_time=evaluation_time,
            transcript_text=transcript_text,
            transcript_consented=transcript_consented,
        )
        return evaluator_fn(adv_req).risk_signals
    except TimeoutError:
        return make_degraded_advisory(
            payment_id=payment_id,
            payer_id=str(payer_id),
            beneficiary_id=beneficiary_id,
            amount_paise=amount_paise,
            degraded_reasons=(DIAGNOSTIC_TIMEOUT,),
            reason_codes=("RC_ADVISORY_SCORE_UNAVAILABLE", "RC_ADVISORY_EVALUATION_TIMEOUT"),
        )
    except Exception:
        return make_degraded_advisory(
            payment_id=payment_id,
            payer_id=str(payer_id),
            beneficiary_id=beneficiary_id,
            amount_paise=amount_paise,
            degraded_reasons=(DIAGNOSTIC_UNHANDLED_EXCEPTION,),
            reason_codes=("RC_ADVISORY_SCORE_UNAVAILABLE", "RC_ADVISORY_EVALUATION_ERROR"),
        )
