"""FastAPI router for authentication and profile endpoints.

Provides:
- GET /profile: Server-resolved profile of authenticated caller.
- POST /demo/session: Local demo authentication bridge issuing synthetic demo bearer tokens
  (and idempotently provisioning 90-day histories for designated demo payer profiles).
- GET /demo/session: Inspect active local demo session.
- DELETE /demo/session: Terminate active local demo session.
"""

from collections.abc import Callable
import ipaddress
import time
from typing import Annotated, Any
from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.auth.dependencies import get_current_actor
from app.auth.identities import (
    DEMO_SESSION_STORE,
    get_authorized_synthetic_identity,
    get_synthetic_identity_by_actor,
    is_demo_mode_allowed,
)
from app.auth.schemas import (
    ActorProfileResponse,
    DemoSessionLogoutResponse,
    DemoSessionProfile,
    DemoSessionRequest,
    DemoSessionResponse,
)
from app.config import Settings, load_settings
from app.models.roles import UserRole
from app.services.payment_guards import TrustedActorContext
from synthetic_data.demo_histories import DEMO_PAYER_PROFILES

router = APIRouter(prefix="/api/v2", tags=["auth"])


def is_loopback_client(request: Request) -> bool:
    """Determine whether the incoming request originated from a loopback address."""
    if not request.client:
        return False

    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        for part in forwarded.split(","):
            ip_str = part.strip()
            if ip_str in ("testclient", "localhost"):
                continue
            try:
                if not ipaddress.ip_address(ip_str).is_loopback:
                    return False
            except ValueError:
                return False

    host = request.client.host
    if host in ("testclient", "localhost"):
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback
    except ValueError:
        return False


def assert_demo_session_allowed(request: Request) -> Settings:
    """Enforce security invariants for local demo session endpoint."""
    settings = getattr(request.app.state, "settings", None)
    if settings is None:
        try:
            settings = load_settings()
        except Exception:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Demo authentication is disabled in this environment",
            )

    if not is_demo_mode_allowed(settings):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Demo authentication is disabled in this environment",
        )

    if not is_loopback_client(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Demo session endpoint is restricted to loopback requests only",
        )

    return settings


def _run_with_engine(request: Request, fn: Callable[[Any], Any]) -> Any:
    """Execute `fn(engine)` against DurablePaymentEngine if `session_factory` exists, else PaymentService."""
    session_factory = getattr(request.app.state, "session_factory", None)
    if session_factory is not None:
        from app.services.durable_payment_engine import DurablePaymentEngine

        session = session_factory()
        try:
            res = fn(DurablePaymentEngine(session))
            session.commit()
            return res
        except BaseException:
            session.rollback()
            raise
        finally:
            session.close()

    from app.services.payment_service import get_payment_service

    return fn(get_payment_service())


@router.get("/profile", response_model=ActorProfileResponse)
def get_actor_profile(
    request: Request,
    actor: Annotated[TrustedActorContext, Depends(get_current_actor)],
) -> ActorProfileResponse:
    """Return the authenticated actor's server-resolved profile."""
    from app.services.history_context import resolve_authoritative_payer_metadata

    pref_paise = _run_with_engine(
        request,
        lambda eng: resolve_authoritative_payer_metadata(eng, actor.user_id).notification_preference_paise,
    )
    return ActorProfileResponse(
        user_id=actor.user_id,
        roles=sorted(list(actor.roles), key=lambda r: r.value),
        notification_preference_paise=pref_paise,
    )


@router.post("/demo/session", response_model=DemoSessionResponse)
def create_demo_session(
    request: Request,
    payload: DemoSessionRequest,
) -> DemoSessionResponse:
    """Establish a local synthetic demo session for authorized prototype actors."""
    settings = assert_demo_session_allowed(request)

    if payload.role == UserRole.ADMIN and not getattr(settings, "allow_demo_admin", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Admin demo session issuance is disabled. Set PAUSEGUARD_ALLOW_DEMO_ADMIN=true for isolated local admin testing.",
        )

    identity = get_authorized_synthetic_identity(
        role=payload.role,
        contact=payload.contact,
        identity_tag=payload.identity_tag,
    )
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No authorized synthetic demo identity matches the requested contact",
        )

    # Idempotently provision 90-day history only for explicitly designated demo payer profiles
    if identity.profile_key and identity.profile_key in DEMO_PAYER_PROFILES:
        from app.services.demo_seed_service import seed_demo_histories

        _run_with_engine(
            request,
            lambda eng: seed_demo_histories(eng, profile_keys=[identity.profile_key]),
        )

    lifespan = payload.expires_in_seconds if payload.expires_in_seconds is not None else 1800

    session_record = DEMO_SESSION_STORE.create_session(
        identity=identity,
        role=payload.role,
        expires_in_seconds=lifespan,
    )

    profile_data = DemoSessionProfile(
        id=str(identity.actor.user_id),
        role=payload.role.value,
        name=identity.name,
        contact=identity.contact,
        sample=True,
        category=identity.category,
        language="en",
        large_text=False,
        organization="Kavya Textiles" if identity.profile_key == "small_business" else "",
        recurring_supplier="ben_demo_kaveri_looms_supplier" if identity.profile_key == "small_business" else "",
        threshold_paise=identity.threshold_paise,
        notifications=True,
        quiet_start="",
        quiet_end="",
        call_consent=False,
        safe_lock=False,
    )

    return DemoSessionResponse(
        token=session_record.token,
        token_type="Bearer",
        expires_in_seconds=lifespan,
        expires_at=session_record.expires_at_ms,
        user_id=identity.actor.user_id,
        role=payload.role,
        roles=sorted(list(identity.actor.roles), key=lambda r: r.value),
        profile=profile_data,
    )


@router.get("/demo/session", response_model=DemoSessionResponse)
def get_current_demo_session(
    request: Request,
    actor: Annotated[TrustedActorContext, Depends(get_current_actor)],
) -> DemoSessionResponse:
    """Return the active local demo session for the authenticated synthetic caller."""
    settings = assert_demo_session_allowed(request)

    auth_header = request.headers.get("authorization", "")
    token = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""

    session_record = DEMO_SESSION_STORE.get_session(token)
    identity = session_record.identity if session_record else get_synthetic_identity_by_actor(actor)
    if identity is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No active synthetic demo session for this actor",
        )

    if UserRole.ADMIN in actor.roles and not getattr(settings, "allow_demo_admin", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Admin demo session issuance is disabled. Set PAUSEGUARD_ALLOW_DEMO_ADMIN=true for isolated local admin testing.",
        )

    now_ms = int(time.time() * 1000)
    if session_record:
        expires_at_ms = session_record.expires_at_ms
        expires_in_seconds = max(0, int((expires_at_ms - now_ms) / 1000))
    else:
        expires_at_ms = now_ms + 1800 * 1000
        expires_in_seconds = 1800

    primary_role = next(iter(sorted(list(actor.roles), key=lambda r: r.value)))

    profile_data = DemoSessionProfile(
        id=str(actor.user_id),
        role=primary_role.value,
        name=identity.name,
        contact=identity.contact,
        sample=True,
        category=identity.category,
        language="en",
        large_text=False,
        organization="Kavya Textiles" if identity.profile_key == "small_business" else "",
        recurring_supplier="ben_demo_kaveri_looms_supplier" if identity.profile_key == "small_business" else "",
        threshold_paise=identity.threshold_paise,
        notifications=True,
        quiet_start="",
        quiet_end="",
        call_consent=False,
        safe_lock=False,
    )

    return DemoSessionResponse(
        token=token or identity.token,
        token_type="Bearer",
        expires_in_seconds=expires_in_seconds,
        expires_at=expires_at_ms,
        user_id=actor.user_id,
        role=primary_role,
        roles=sorted(list(actor.roles), key=lambda r: r.value),
        profile=profile_data,
    )


@router.delete("/demo/session", response_model=DemoSessionLogoutResponse)
def terminate_demo_session(
    request: Request,
    actor: Annotated[TrustedActorContext, Depends(get_current_actor)],
) -> DemoSessionLogoutResponse:
    """Terminate and revoke the active local demo session."""
    assert_demo_session_allowed(request)

    auth_header = request.headers.get("authorization", "")
    token = auth_header.removeprefix("Bearer ").strip() if auth_header.startswith("Bearer ") else ""

    if token:
        DEMO_SESSION_STORE.revoke_session(token)

    return DemoSessionLogoutResponse(signed_out=True)
