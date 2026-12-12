"""Authoritative server-side guardian enrollment and lifecycle management.

SECURITY INVARIANTS:
1. Payer-only: Only authenticated payers can enroll or revoke guardians.
2. Self-guardianship rejected: A payer cannot act as their own guardian.
3. Opt-in required: Explicit opt_in_confirmed flag is mandatory (defaults to False).
4. Genuine identity verification: Client-supplied UUID is NEVER accepted as verified
   identity evidence. The server requires trusted server-side identity records
   evaluated via safety.guardian_verification.identity_policy.evaluate_guardian_identity.
5. Invariant preservation: Guardian status/enrollment never executes payments.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import threading
from typing import Dict, Optional
from uuid import UUID, uuid4

from fastapi import HTTPException, status

from app.auth.exceptions import (
    AuthorizationError,
    GuardianAssignmentError,
)
from app.auth.identities import (
    SYNTHETIC_GUARDIAN_ID,
    SYNTHETIC_PAYER_ID,
)
from app.auth.schemas import (
    GuardianEnrollRequest,
    GuardianEnrollResponse,
    GuardianRevokeResponse,
    GuardianStatusResponse,
)
from app.models.roles import UserRole
from app.services.payment_guards import TrustedActorContext


def _evaluate_identity(
    expected_guardian_id: str,
    verified_guardian_id: Optional[str],
    identity_verified: bool,
    verification_method: str,
):
    """Evaluate guardian identity evidence via safety verification policy."""
    from safety.guardian_verification.identity_policy import evaluate_guardian_identity
    return evaluate_guardian_identity(
        expected_guardian_id=expected_guardian_id,
        verified_guardian_id=verified_guardian_id,
        identity_verified=identity_verified,
        verification_method=verification_method,
    )


@dataclass(frozen=True)
class GuardianIdentityEvidence:
    """Trusted server-managed identity evidence for a registered guardian."""
    guardian_id: UUID
    is_verified: bool
    method: str = "trusted_backend_verification"


@dataclass
class EnrollmentRecord:
    enrollment_id: UUID
    payer_id: UUID
    guardian_id: UUID
    relationship: str
    notification_channel: str
    status: str
    enrolled_at: str
    revoked_at: Optional[str] = None


class GuardianService:
    """Thread-safe authoritative guardian enrollment and identity verification repository."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._enrollments: Dict[UUID, EnrollmentRecord] = {}
        self._backup_enrollments: Dict[UUID, EnrollmentRecord] = {}
        self._suspended_links: set[tuple[UUID, UUID]] = set()
        self._verified_identities: Dict[UUID, GuardianIdentityEvidence] = {}
        self._seed_default_state()

    def _seed_default_state(self) -> None:
        """Seed default canonical synthetic identities and enrollment for offline tests and local demo.
        
        SECURITY CAVEAT:
        These synthetic identities (SYNTHETIC_GUARDIAN_ID and SYNTHETIC_PAYER_ID) are strictly
        intended for isolated unit tests, offline test harnesses, and local development demonstration.
        In production or staging environments, synthetic identities MUST NEVER be trusted or seeded;
        genuine server-side cryptographic KYC/identity verification is mandatory.
        """
        now_str = datetime.now(timezone.utc).isoformat()
        
        # Canonical server-verified synthetic guardian (local/test only)
        self._verified_identities[SYNTHETIC_GUARDIAN_ID] = GuardianIdentityEvidence(
            guardian_id=SYNTHETIC_GUARDIAN_ID,
            is_verified=True,
            method="trusted_backend_verification",
        )

        # Default pre-enrolled synthetic relationship (local/test only)
        self._enrollments[SYNTHETIC_PAYER_ID] = EnrollmentRecord(
            enrollment_id=uuid4(),
            payer_id=SYNTHETIC_PAYER_ID,
            guardian_id=SYNTHETIC_GUARDIAN_ID,
            relationship="family",
            notification_channel="in_app",
            status="active",
            enrolled_at=now_str,
        )
        from synthetic_data.demo_histories import DEMO_PAYER_PROFILES
        for spec in DEMO_PAYER_PROFILES.values():
            if spec.enroll_default_guardian:
                self._enrollments[spec.user_id] = EnrollmentRecord(
                    enrollment_id=uuid4(),
                    payer_id=spec.user_id,
                    guardian_id=SYNTHETIC_GUARDIAN_ID,
                    relationship="family",
                    notification_channel="in_app",
                    status="active",
                    enrolled_at=now_str,
                )

    def reset_for_testing(self) -> None:
        """Reset repository to default seeded state for isolated test execution."""
        with self._lock:
            self._enrollments.clear()
            self._backup_enrollments.clear()
            self._suspended_links.clear()
            self._verified_identities.clear()
            self._seed_default_state()

    def register_verified_guardian(self, evidence: GuardianIdentityEvidence) -> None:
        """Register trusted server-side identity evidence for a guardian (e.g. for testing)."""
        with self._lock:
            self._verified_identities[evidence.guardian_id] = evidence

    def get_guardian_for_payer(self, payer_id: UUID) -> Optional[UUID]:
        """Return the authoritative active guardian ID for a payer, or None."""
        if not isinstance(payer_id, UUID):
            return None
        with self._lock:
            rec = self._enrollments.get(payer_id)
            if rec and rec.status == "active" and (payer_id, rec.guardian_id) not in self._suspended_links:
                return rec.guardian_id
            backup = self._backup_enrollments.get(payer_id)
            if backup and backup.status == "active" and (payer_id, backup.guardian_id) not in self._suspended_links:
                return backup.guardian_id
        return None

    def get_backup_guardian_for_payer(self, payer_id: UUID) -> Optional[UUID]:
        """Return the authoritative active backup guardian ID for a payer, or None."""
        if not isinstance(payer_id, UUID):
            return None
        with self._lock:
            backup = self._backup_enrollments.get(payer_id)
            if backup and backup.status == "active" and (payer_id, backup.guardian_id) not in self._suspended_links:
                return backup.guardian_id
        return None

    def is_link_suspended(self, payer_id: UUID, guardian_id: UUID) -> bool:
        with self._lock:
            return (payer_id, guardian_id) in self._suspended_links

    def is_guardian_verified(self, guardian_id: UUID) -> bool:
        """Check whether a guardian holds valid server-side identity verification.

        Client-supplied claims or unverified IDs fail closed (return False).
        """
        if not isinstance(guardian_id, UUID):
            return False
        with self._lock:
            evidence = self._verified_identities.get(guardian_id)
            if not evidence:
                return False
            eval_result = _evaluate_identity(
                expected_guardian_id=str(guardian_id),
                verified_guardian_id=str(evidence.guardian_id),
                identity_verified=evidence.is_verified,
                verification_method=evidence.method,
            )
            return bool(eval_result.verified)

    def enroll_guardian(
        self,
        actor: TrustedActorContext,
        request: GuardianEnrollRequest,
    ) -> GuardianEnrollResponse:
        """Enroll a guardian for the authenticated payer.

        Fails closed on self-enrollment, non-payer callers, missing opt-in,
        or unverified guardian identity evidence.
        """
        if not isinstance(actor, TrustedActorContext) or UserRole.PAYER not in actor.roles:
            raise AuthorizationError("Only authenticated payers can enroll a guardian")

        if actor.user_id == request.guardian_id:
            raise GuardianAssignmentError("Payer cannot enroll themselves as guardian")

        if not request.opt_in_confirmed:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Explicit guardian opt-in confirmation is required",
            )

        with self._lock:
            # Retrieve trusted server-side identity evidence; NEVER trust client claims
            evidence = self._verified_identities.get(request.guardian_id)

            eval_result = _evaluate_identity(
                expected_guardian_id=str(request.guardian_id),
                verified_guardian_id=str(evidence.guardian_id) if evidence else None,
                identity_verified=evidence.is_verified if evidence else False,
                verification_method=evidence.method if evidence else "unverified",
            )
            if not eval_result.verified:
                raise GuardianAssignmentError(
                    f"Guardian identity verification failed: {eval_result.reason}"
                )

            now_str = datetime.now(timezone.utc).isoformat()
            enrollment_id = uuid4()
            record = EnrollmentRecord(
                enrollment_id=enrollment_id,
                payer_id=actor.user_id,
                guardian_id=request.guardian_id,
                relationship=request.relationship,
                notification_channel=request.notification_channel,
                status="active",
                enrolled_at=now_str,
            )
            self._enrollments[actor.user_id] = record

        return GuardianEnrollResponse(
            enrollment_id=str(enrollment_id),
            payer_id=actor.user_id,
            guardian_id=request.guardian_id,
            relationship=request.relationship,
            notification_channel=request.notification_channel,
            status="active",
            enrolled_at=now_str,
        )

    def revoke_guardian(
        self,
        actor: TrustedActorContext,
        guardian_id: Optional[UUID] = None,
    ) -> GuardianRevokeResponse:
        """Revoke active guardian enrollment for the authenticated payer.

        Fails closed if the payer has no active guardian or mismatched ID.
        """
        if not isinstance(actor, TrustedActorContext) or UserRole.PAYER not in actor.roles:
            raise AuthorizationError("Only authenticated payers can revoke a guardian")

        with self._lock:
            rec = self._enrollments.get(actor.user_id)
            if rec is None or rec.status != "active":
                raise GuardianAssignmentError("No active guardian enrollment found for payer")

            if guardian_id is not None and rec.guardian_id != guardian_id:
                raise GuardianAssignmentError("Supplied guardian does not match enrolled guardian")

            now_str = datetime.now(timezone.utc).isoformat()
            revoked_enrollment_id = str(rec.enrollment_id)
            revoked_guardian_id = rec.guardian_id
            rec.status = "revoked"
            rec.revoked_at = now_str
            del self._enrollments[actor.user_id]

        return GuardianRevokeResponse(
            enrollment_id=revoked_enrollment_id,
            payer_id=actor.user_id,
            guardian_id=revoked_guardian_id,
            status="revoked",
            revoked_at=now_str,
        )

    def get_status(self, actor: TrustedActorContext) -> GuardianStatusResponse:
        """Return guardian enrollment summary for the authenticated actor."""
        if not isinstance(actor, TrustedActorContext):
            raise AuthorizationError("Valid server actor context required")

        with self._lock:
            if UserRole.PAYER in actor.roles:
                rec = self._enrollments.get(actor.user_id)
                primary_active = (
                    rec is not None
                    and rec.status == "active"
                    and (actor.user_id, rec.guardian_id) not in self._suspended_links
                )
                backup_rec = self._backup_enrollments.get(actor.user_id)
                backup_active = (
                    backup_rec is not None
                    and backup_rec.status == "active"
                    and (actor.user_id, backup_rec.guardian_id) not in self._suspended_links
                    and (not primary_active or backup_rec.guardian_id != rec.guardian_id)
                )
                enrollment_resp = (
                    GuardianEnrollResponse(
                        enrollment_id=str(rec.enrollment_id),
                        payer_id=rec.payer_id,
                        guardian_id=rec.guardian_id,
                        relationship=rec.relationship,
                        notification_channel=rec.notification_channel,
                        status="active",
                        enrolled_at=rec.enrolled_at,
                    )
                    if primary_active and rec is not None
                    else None
                )
                backup_resp = (
                    GuardianEnrollResponse(
                        enrollment_id=str(backup_rec.enrollment_id),
                        payer_id=backup_rec.payer_id,
                        guardian_id=backup_rec.guardian_id,
                        relationship=backup_rec.relationship,
                        notification_channel=backup_rec.notification_channel,
                        status="active",
                        enrolled_at=backup_rec.enrolled_at,
                    )
                    if backup_active and backup_rec is not None
                    else None
                )
                return GuardianStatusResponse(
                    has_guardian=bool(primary_active or backup_active),
                    enrollment=enrollment_resp or backup_resp,
                    has_backup_guardian=bool(backup_active),
                    backup_enrollment=backup_resp,
                    guarded_payers=[],
                )

            if UserRole.GUARDIAN in actor.roles:
                guarded_payers = [
                    r.payer_id for r in self._enrollments.values()
                    if r.guardian_id == actor.user_id and r.status == "active"
                ]
                return GuardianStatusResponse(
                    has_guardian=bool(guarded_payers),
                    enrollment=None,
                    guarded_payers=guarded_payers,
                )

        return GuardianStatusResponse(
            has_guardian=False,
            enrollment=None,
            guarded_payers=[],
        )

    def count_active_guardianships(self, guardian_id: UUID) -> int:
        """Count active payer guardianships for a given guardian."""
        with self._lock:
            return sum(
                1 for r in self._enrollments.values()
                if (r.guardian_id == guardian_id or str(r.guardian_id) == str(guardian_id)) and r.status == "active"
            )

    def activate_verified_invitation_link(
        self,
        *,
        enrollment_id: UUID,
        payer_id: UUID,
        guardian_id: UUID,
        relationship: str,
        notification_channel: str,
        role_slot: str = "primary",
    ) -> None:
        """Sync a verified V5 GuardianInvitation promotion into active runtime guardian state."""
        now_str = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self._suspended_links.discard((payer_id, guardian_id))
            self._verified_identities[guardian_id] = GuardianIdentityEvidence(
                guardian_id=guardian_id,
                is_verified=True,
                method="trusted_backend_verification",
            )
            record = EnrollmentRecord(
                enrollment_id=enrollment_id,
                payer_id=payer_id,
                guardian_id=guardian_id,
                relationship=relationship,
                notification_channel=notification_channel,
                status="active",
                enrolled_at=now_str,
            )
            if role_slot == "backup":
                self._backup_enrollments[payer_id] = record
            else:
                self._enrollments[payer_id] = record

    def clear_invitation_link(
        self,
        *,
        payer_id: UUID,
        guardian_id: Optional[UUID] = None,
    ) -> None:
        """Clear runtime active guardian link upon V5 invitation revocation."""
        with self._lock:
            rec = self._enrollments.get(payer_id)
            if rec is not None and (guardian_id is None or rec.guardian_id == guardian_id):
                del self._enrollments[payer_id]
            backup = self._backup_enrollments.get(payer_id)
            if backup is not None and (guardian_id is None or backup.guardian_id == guardian_id):
                del self._backup_enrollments[payer_id]

    def suspend_guardian_link(
        self,
        *,
        payer_id: UUID,
        guardian_id: Optional[UUID] = None,
    ) -> None:
        """Suspend an active guardian link immediately so compromised guardians cannot act."""
        with self._lock:
            if guardian_id is not None:
                self._suspended_links.add((payer_id, guardian_id))
            rec = self._enrollments.get(payer_id)
            if rec is not None and (guardian_id is None or rec.guardian_id == guardian_id):
                self._suspended_links.add((payer_id, rec.guardian_id))
                rec.status = "suspended"
            backup = self._backup_enrollments.get(payer_id)
            if backup is not None and (guardian_id is None or backup.guardian_id == guardian_id):
                self._suspended_links.add((payer_id, backup.guardian_id))
                backup.status = "suspended"



_default_guardian_service: Optional[GuardianService] = None


def get_guardian_service() -> GuardianService:
    """Retrieve or initialize the global GuardianService singleton."""
    global _default_guardian_service
    if _default_guardian_service is None:
        _default_guardian_service = GuardianService()
    return _default_guardian_service
