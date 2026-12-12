"""Deterministic policy engine for PauseGuard V2 payments.

Enforces:
1. Hard denial / restriction (Priority 1): Confirmed fraud registry hits and active Safe-Lock.
2. Contextual and behavioral risk (Priority 2): Account profile baseline deviation,
   beneficiary familiarity, rolling velocity structuring, mule-graph proximity,
   cold-start conservative handling, and coercion indicators in payment purpose/transcript.
3. User preference (Priority 3): User notification preference threshold influences
   warnings/UX (Tier 1), but NEVER removes hard security checks.
4. Security Invariants:
   - Advisory AI signals can NEVER authorize payments or override policy.
   - User threshold cannot override independent risk policy or confirmed fraud indicators.
   - Personal profile vs. commercial/business profile evaluated with appropriate baselines.
"""

from dataclasses import dataclass
from enum import IntEnum
from typing import Optional
from uuid import UUID

from app.auth.schemas import PaymentEvaluation
from intelligence.schemas.risk_signals import (
    AccountProfileType,
    RiskSignals,
)
from safety.purpose_challenge.purpose_challenge import assess_purpose


class RiskTier(IntEnum):
    TIER_0 = 0  # Normal payment authorization -> READY_TO_EXECUTE
    TIER_1 = 1  # Warning requiring payer acknowledgment -> AWAITING_WARNING
    TIER_2 = 2  # Independent step-up verification -> AWAITING_STEP_UP
    TIER_3 = 3  # High-risk intervention -> AWAITING_GUARDIAN (or AWAITING_FALLBACK_REVIEW)


# Baseline medians in paise
PERSONAL_BASELINE_MEDIAN_PAISE = 500000      # ₹5,000
COMMERCIAL_BASELINE_MEDIAN_PAISE = 50000000  # ₹500,000

# High-risk deviation thresholds
PERSONAL_HIGH_RISK_THRESHOLD_PAISE = 5000000       # ₹50,000
COMMERCIAL_HIGH_RISK_THRESHOLD_PAISE = 200000000   # ₹2,000,000 (₹20L)
COLD_START_CAUTION_THRESHOLD_PAISE = 3500000       # ₹35,000 conservative uninitialized band

# Historical deviation multiples
PERSONAL_NEW_BENEFICIARY_DEVIATION_MULTIPLE = 5.0
PERSONAL_EXTREME_DEVIATION_MULTIPLE = 20.0
COMMERCIAL_NEW_BENEFICIARY_DEVIATION_MULTIPLE = 10.0

_SEVERE_PURPOSE_CATEGORIES = frozenset(
    {
        "authority_impersonation",
        "secrecy",
        "threat",
        "credential_request",
        "remote_control",
    }
)

# Known mock high-risk beneficiaries for prototype testing
MOCK_FLAGGED_BENEFICIARIES = frozenset({
    "flagged_mule_01",
    "scam_beneficiary_01",
    "confirmed_mule_account",
    "blacklisted_payee_01",
    "recipient_flagged",
})


def _dedupe(items: list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return tuple(ordered)


@dataclass(frozen=True)
class PolicyEvaluationResult:
    """Deterministic policy evaluation outcome."""
    tier: int
    target_status: str
    risk_score: int
    reason_codes: tuple[str, ...]
    is_hard_blocked: bool = False
    coercion_detected: bool = False
    requires_guardian: bool = False
    requires_warning_ack: bool = False


def evaluate_payment_policy(
    *,
    payer_id: UUID,
    amount_paise: int,
    beneficiary_id: str,
    purpose: str,
    profile_type: AccountProfileType = AccountProfileType.PERSONAL,
    notification_preference_paise: Optional[int] = None,
    is_safe_locked: bool = False,
    is_new_beneficiary: bool = True,
    advisory_signals: Optional[RiskSignals] = None,
) -> PolicyEvaluationResult:
    """Evaluate payment request deterministically against V2 policy matrix rules.

    Rules ordered by strict priority:
    1. Hard denial / restriction
    2. Behavioral, contextual, velocity, graph, and coercion risk
    3. User notification preference
    """
    reasons: list[str] = []

    # -------------------------------------------------------------------------
    # Priority 1: Hard denial / restrictions
    # -------------------------------------------------------------------------
    if is_safe_locked:
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_3,
            target_status="REJECTED",
            risk_score=100,
            reason_codes=("RC_SAFE_LOCK_ENGAGED",),
            is_hard_blocked=True,
        )

    # Check mock fraud registry
    is_flagged = (
        beneficiary_id in MOCK_FLAGGED_BENEFICIARIES
        or beneficiary_id.startswith("flagged_")
        or beneficiary_id.startswith("scam_")
        or (advisory_signals is not None and advisory_signals.registry.is_listed_high_risk is True)
    )
    if is_flagged:
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_3,
            target_status="REJECTED",
            risk_score=100,
            reason_codes=("RC_CONFIRMED_FRAUD_REGISTRY",),
            is_hard_blocked=True,
        )

    # -------------------------------------------------------------------------
    # Priority 2: Purpose coercion, advisory signals, velocity, graph & baseline
    # -------------------------------------------------------------------------
    purpose_assessment = assess_purpose(purpose)
    coercion_detected = purpose_assessment.suspicious
    severe_coercion = False
    if coercion_detected:
        for r in purpose_assessment.reasons:
            reasons.append(f"RC_COERCION_{r.upper()}")
        if any(cat in _SEVERE_PURPOSE_CATEGORIES for cat in purpose_assessment.reasons) and (
            len(purpose_assessment.reasons) >= 2
            or "authority_impersonation" in purpose_assessment.reasons
            or "secrecy" in purpose_assessment.reasons
            or "threat" in purpose_assessment.reasons
        ):
            severe_coercion = True

    has_critical_advisory = False
    has_moderate_advisory = False
    behavioral_status = "unavailable"
    deviation_multiple: Optional[float] = None
    effective_is_new_beneficiary = is_new_beneficiary
    is_cold_start = False

    if advisory_signals is not None:
        if advisory_signals.transcript.status == "evaluated" and advisory_signals.transcript.coercion_detected:
            coercion_detected = True
            severe_coercion = True
            reasons.append("RC_ADVISORY_TRANSCRIPT_COERCION")
            for ind in advisory_signals.transcript.coercion_indicators:
                reasons.append(f"RC_COERCION_{ind.upper()}")

        if advisory_signals.mule_graph.status == "evaluated":
            hop = advisory_signals.mule_graph.hop_distance_to_flagged_mule
            c_score = advisory_signals.mule_graph.cluster_risk_score
            if hop == 1:
                reasons.append("RC_ADVISORY_MULE_GRAPH_PROXIMITY")
                has_critical_advisory = True
            if c_score is not None and c_score >= 80:
                reasons.append("RC_ADVISORY_MULE_CLUSTER_HIGH_RISK")
                has_critical_advisory = True
            elif hop == 2 or (c_score is not None and c_score >= 40):
                reasons.append("RC_ADVISORY_MULE_GRAPH_ADJACENT")
                has_moderate_advisory = True

        if (
            advisory_signals.velocity.status == "evaluated"
            and advisory_signals.velocity.structuring_suspected is True
        ):
            reasons.append("RC_ADVISORY_VELOCITY_STRUCTURING")
            has_critical_advisory = True

        if (
            advisory_signals.advisory_score is not None
            and advisory_signals.advisory_score >= 80
        ):
            reasons.append("RC_ADVISORY_SCORE_CRITICAL")
            has_critical_advisory = True

        behavioral_status = advisory_signals.behavioral.status
        if behavioral_status == "evaluated":
            deviation_multiple = advisory_signals.behavioral.deviation_multiple
            effective_is_new_beneficiary = bool(advisory_signals.behavioral.is_new_beneficiary)
        elif behavioral_status == "uninitialized":
            is_cold_start = True
            effective_is_new_beneficiary = True

    # Profile-aware risk tiering: Commercial / Business
    if profile_type in (AccountProfileType.SMALL_BUSINESS, AccountProfileType.ENTERPRISE):
        if amount_paise >= COMMERCIAL_HIGH_RISK_THRESHOLD_PAISE or has_critical_advisory:
            if amount_paise >= COMMERCIAL_HIGH_RISK_THRESHOLD_PAISE:
                reasons.append("RC_COMMERCIAL_EXTREME_DEVIATION")
            return PolicyEvaluationResult(
                tier=RiskTier.TIER_3,
                target_status="AWAITING_GUARDIAN",
                risk_score=85,
                reason_codes=_dedupe(reasons),
                requires_guardian=True,
                coercion_detected=coercion_detected,
            )
        if coercion_detected:
            reasons.append("RC_COERCION_ON_COMMERCIAL_ACCOUNT")
            return PolicyEvaluationResult(
                tier=RiskTier.TIER_3,
                target_status="AWAITING_GUARDIAN",
                risk_score=80,
                reason_codes=_dedupe(reasons),
                requires_guardian=True,
                coercion_detected=True,
            )
        if (
            deviation_multiple is not None
            and deviation_multiple >= COMMERCIAL_NEW_BENEFICIARY_DEVIATION_MULTIPLE
            and effective_is_new_beneficiary
        ):
            reasons.extend(["RC_COMMERCIAL_BASELINE_DEVIATION", "RC_NEW_BENEFICIARY"])
            return PolicyEvaluationResult(
                tier=RiskTier.TIER_1,
                target_status="AWAITING_WARNING",
                risk_score=45,
                reason_codes=_dedupe(reasons),
                requires_warning_ack=True,
            )
        if has_moderate_advisory:
            return PolicyEvaluationResult(
                tier=RiskTier.TIER_1,
                target_status="AWAITING_WARNING",
                risk_score=45,
                reason_codes=_dedupe(reasons),
                requires_warning_ack=True,
            )
        if notification_preference_paise is not None and amount_paise > notification_preference_paise:
            reasons.append("RC_USER_NOTIFICATION_PREFERENCE_EXCEEDED")
            return PolicyEvaluationResult(
                tier=RiskTier.TIER_1,
                target_status="AWAITING_WARNING",
                risk_score=30,
                reason_codes=_dedupe(reasons),
                requires_warning_ack=True,
            )
        default_biz_reasons = (
            ("RC_FAMILIAR_BENEFICIARY_WITHIN_BASELINE", "RC_NORMAL_COMMERCIAL_FLOW")
            if (behavioral_status == "evaluated" and not effective_is_new_beneficiary)
            else ("RC_NORMAL_COMMERCIAL_FLOW",)
        )
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_0,
            target_status="READY_TO_EXECUTE",
            risk_score=10,
            reason_codes=_dedupe(reasons) if reasons else default_biz_reasons,
        )

    # Personal / Professional profile evaluation
    corroborated_coercion_spike = (
        coercion_detected
        and deviation_multiple is not None
        and deviation_multiple >= PERSONAL_NEW_BENEFICIARY_DEVIATION_MULTIPLE
        and effective_is_new_beneficiary
    )
    if (
        amount_paise > PERSONAL_HIGH_RISK_THRESHOLD_PAISE
        or has_critical_advisory
        or severe_coercion
        or corroborated_coercion_spike
    ):
        if amount_paise > PERSONAL_HIGH_RISK_THRESHOLD_PAISE:
            reasons.append("RC_LARGE_AMOUNT_DEVIATION")
        if deviation_multiple is not None and deviation_multiple >= PERSONAL_NEW_BENEFICIARY_DEVIATION_MULTIPLE:
            reasons.append("RC_BEHAVIORAL_BASELINE_DEVIATION")
        if is_cold_start:
            reasons.append("RC_COLD_START_UNVERIFIED_HISTORY")
        if effective_is_new_beneficiary and (
            coercion_detected
            or is_cold_start
            or (deviation_multiple is not None and deviation_multiple >= PERSONAL_NEW_BENEFICIARY_DEVIATION_MULTIPLE)
        ):
            reasons.append("RC_NEW_BENEFICIARY")
        risk_score = 90 if (coercion_detected or has_critical_advisory or severe_coercion) else 75
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_3,
            target_status="AWAITING_GUARDIAN",
            risk_score=risk_score,
            reason_codes=_dedupe(reasons),
            requires_guardian=True,
            coercion_detected=coercion_detected,
        )

    if coercion_detected:
        reasons.append("RC_SUSPICIOUS_PURPOSE_COERCION_WARNING")
        if is_cold_start:
            reasons.append("RC_COLD_START_UNVERIFIED_HISTORY")
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_1,
            target_status="AWAITING_WARNING",
            risk_score=50,
            reason_codes=_dedupe(reasons),
            requires_warning_ack=True,
            coercion_detected=True,
        )

    if (
        deviation_multiple is not None
        and deviation_multiple >= PERSONAL_NEW_BENEFICIARY_DEVIATION_MULTIPLE
        and effective_is_new_beneficiary
    ):
        reasons.extend(["RC_BEHAVIORAL_BASELINE_DEVIATION", "RC_NEW_BENEFICIARY"])
        if notification_preference_paise is not None and amount_paise > notification_preference_paise:
            reasons.append("RC_USER_NOTIFICATION_PREFERENCE_EXCEEDED")
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_1,
            target_status="AWAITING_WARNING",
            risk_score=45,
            reason_codes=_dedupe(reasons),
            requires_warning_ack=True,
        )

    if deviation_multiple is not None and deviation_multiple >= PERSONAL_EXTREME_DEVIATION_MULTIPLE:
        reasons.append("RC_EXTREME_BASELINE_DEVIATION")
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_1,
            target_status="AWAITING_WARNING",
            risk_score=45,
            reason_codes=_dedupe(reasons),
            requires_warning_ack=True,
        )

    if is_cold_start and amount_paise >= COLD_START_CAUTION_THRESHOLD_PAISE:
        reasons.extend(["RC_COLD_START_UNVERIFIED_HISTORY", "RC_NEW_BENEFICIARY"])
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_1,
            target_status="AWAITING_WARNING",
            risk_score=40,
            reason_codes=_dedupe(reasons),
            requires_warning_ack=True,
        )

    if has_moderate_advisory:
        if effective_is_new_beneficiary:
            reasons.append("RC_NEW_BENEFICIARY")
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_1,
            target_status="AWAITING_WARNING",
            risk_score=45,
            reason_codes=_dedupe(reasons),
            requires_warning_ack=True,
        )

    # -------------------------------------------------------------------------
    # Priority 3: User notification preference
    # -------------------------------------------------------------------------
    if notification_preference_paise is not None and amount_paise > notification_preference_paise:
        reasons.append("RC_USER_NOTIFICATION_PREFERENCE_EXCEEDED")
        return PolicyEvaluationResult(
            tier=RiskTier.TIER_1,
            target_status="AWAITING_WARNING",
            risk_score=30,
            reason_codes=_dedupe(reasons),
            requires_warning_ack=True,
        )

    # Default: Tier 0 normal execution
    if behavioral_status == "evaluated" and not effective_is_new_beneficiary:
        default_reasons: tuple[str, ...] = ("RC_FAMILIAR_BENEFICIARY_WITHIN_BASELINE", "RC_NORMAL_PAYMENT_PATTERN")
    elif is_cold_start:
        default_reasons = ("RC_COLD_START_LOW_VALUE_ALLOWED", "RC_NORMAL_PAYMENT_PATTERN")
    else:
        default_reasons = ("RC_NORMAL_PAYMENT_PATTERN",)

    return PolicyEvaluationResult(
        tier=RiskTier.TIER_0,
        target_status="READY_TO_EXECUTE",
        risk_score=5,
        reason_codes=_dedupe(reasons) if reasons else default_reasons,
    )


def capture_evaluation(signals: RiskSignals | None, purpose: str, blocked: bool) -> dict:
    """Persist only the evidence available at decision time, never raw transcripts."""
    details = {}
    if not blocked:
        details["purpose_cues"] = list(assess_purpose(purpose).reasons)
    if isinstance(signals, RiskSignals):
        details["advisory_score"] = signals.advisory_score
        graph = signals.mule_graph
        if graph.status == "evaluated":
            details["graph_checked"] = True
            details["graph_hop_count"] = graph.hop_distance_to_flagged_mule
        behavior = signals.behavioral
        if behavior.status == "evaluated":
            details["baseline_median_paise"] = behavior.baseline_median_paise
            details["deviation_multiple"] = behavior.deviation_multiple
        velocity = signals.velocity
        if velocity.status == "evaluated":
            details["attempts_in_window"] = velocity.attempts_in_window
            details["rolling_window_minutes"] = velocity.rolling_window_minutes
            details["structuring_suspected"] = velocity.structuring_suspected
        if signals.transcript.status == "evaluated":
            details["transcript_coercion"] = signals.transcript.coercion_detected
    return PaymentEvaluation(**details).model_dump(exclude_none=True)
