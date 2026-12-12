"""Shared server-side filtering, date-bound parsing, and deterministic pagination helpers.

Used by both `PaymentService` (in-memory mock mode) and `DurablePaymentEngine`
(SQLAlchemy durable mode) so `GET /api/v2/payments` evaluates identical predicates,
status groups, recipient familiarity cutoffs (`before`), and deterministic
`(created_at DESC, id DESC)` tie-breaking across the complete accessible history.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from typing import Iterable, Optional

from fastapi import HTTPException, status

from app.models.payment import CANONICAL_PAYMENT_STATUSES
from synthetic_data.demo_histories import resolve_recipient_display_name

NON_TERMINAL_STATUSES: frozenset[str] = frozenset(
    {
        "CREATED",
        "AWAITING_WARNING",
        "AWAITING_STEP_UP",
        "AWAITING_GUARDIAN",
        "AWAITING_FALLBACK_REVIEW",
        "READY_TO_EXECUTE",
    }
)

STATUS_FILTER_GROUPS: dict[str, frozenset[str]] = {
    "PENDING": NON_TERMINAL_STATUSES,
    "IN_PROGRESS": NON_TERMINAL_STATUSES,
    "ON_HOLD": frozenset(
        {
            "AWAITING_WARNING",
            "AWAITING_STEP_UP",
            "AWAITING_GUARDIAN",
            "AWAITING_FALLBACK_REVIEW",
        }
    ),
    "STOPPED": frozenset({"REJECTED", "CANCELLED", "EXPIRED", "FAILED"}),
}

EPOCH_MIN_UTC = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class PaymentHistoryFilters:
    """Validated server-side query parameters for payer history listing."""

    limit: int = 20
    offset: int = 0
    q: Optional[str] = None
    statuses: Optional[frozenset[str]] = None
    beneficiary_id: Optional[str] = None
    settled_only: bool = False
    before_dt: Optional[datetime] = None
    date_from_dt: Optional[datetime] = None
    date_to_dt: Optional[datetime] = None

    @property
    def has_payer_only_filters(self) -> bool:
        return any(
            (
                self.q,
                self.statuses is not None,
                self.beneficiary_id,
                self.settled_only,
                self.before_dt is not None,
                self.date_from_dt is not None,
                self.date_to_dt is not None,
            )
        )


def parse_utc_timestamp(raw: Optional[str | datetime]) -> Optional[datetime]:
    """Parse an ISO-8601 string or datetime into a timezone-aware UTC datetime."""
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=timezone.utc) if raw.tzinfo is None else raw.astimezone(timezone.utc)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    elif len(text) > 6 and text[-6] == " " and text[-3] == ":" and text[-5:-3].isdigit() and text[-2:].isdigit():
        # Unencoded '+' in URL query strings (e.g. ?before=...T10:00:00+00:00) arrives as a space
        text = text[:-6] + "+" + text[-5:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def _parse_date_bound(raw: Optional[str], *, end_of_day: bool, param_name: str) -> Optional[datetime]:
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if len(text) == 10 and text[4:5] == "-" and text[7:8] == "-":
        try:
            d = date.fromisoformat(text)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Invalid {param_name} date format; expected YYYY-MM-DD or ISO-8601 timestamp.",
            ) from exc
        bound_time = time(23, 59, 59, 999999) if end_of_day else time(0, 0, 0, 0)
        return datetime.combine(d, bound_time, tzinfo=timezone.utc)

    dt = parse_utc_timestamp(text)
    if dt is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Invalid {param_name} timestamp; expected YYYY-MM-DD or ISO-8601 timestamp.",
        )
    return dt


def _parse_status_filter(raw: Optional[str]) -> Optional[frozenset[str]]:
    if raw is None:
        return None
    tokens = [part.strip().upper() for part in raw.split(",") if part.strip()]
    if not tokens:
        return None
    allowed = set(CANONICAL_PAYMENT_STATUSES)
    resolved: set[str] = set()
    for token in tokens:
        if token in STATUS_FILTER_GROUPS:
            resolved.update(STATUS_FILTER_GROUPS[token])
        elif token in allowed:
            resolved.add(token)
        else:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=f"Unsupported payment status filter: {token}",
            )
    return frozenset(resolved)


def build_history_filters(
    *,
    limit: int = 20,
    offset: int = 0,
    q: Optional[str] = None,
    status_param: Optional[str] = None,
    beneficiary_id: Optional[str] = None,
    settled_only: bool = False,
    before: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> PaymentHistoryFilters:
    """Validate and normalize query parameters for `GET /api/v2/payments`."""
    clamped_limit = min(max(1, limit), 100)
    clamped_offset = max(0, offset)
    clean_q = q.strip().lower() if isinstance(q, str) and q.strip() else None
    clean_beneficiary = (
        beneficiary_id.strip() if isinstance(beneficiary_id, str) and beneficiary_id.strip() else None
    )
    statuses = _parse_status_filter(status_param)

    before_dt: Optional[datetime] = None
    if before is not None and before.strip():
        before_dt = parse_utc_timestamp(before)
        if before_dt is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Invalid 'before' timestamp; expected ISO-8601 timestamp.",
            )

    date_from_dt = _parse_date_bound(date_from, end_of_day=False, param_name="date_from")
    date_to_dt = _parse_date_bound(date_to, end_of_day=True, param_name="date_to")
    if date_from_dt and date_to_dt and date_from_dt > date_to_dt:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="date_from cannot be after date_to.",
        )

    return PaymentHistoryFilters(
        limit=clamped_limit,
        offset=clamped_offset,
        q=clean_q,
        statuses=statuses,
        beneficiary_id=clean_beneficiary,
        settled_only=bool(settled_only),
        before_dt=before_dt,
        date_from_dt=date_from_dt,
        date_to_dt=date_to_dt,
    )


def matches_payment_filters(
    *,
    payment_id: str,
    status_value: str,
    beneficiary_id: str,
    purpose: str,
    created_at: Optional[str | datetime],
    filters: PaymentHistoryFilters,
) -> bool:
    """Evaluate all history filters against a single payment record."""
    if filters.settled_only and status_value != "EXECUTED":
        return False
    if filters.statuses is not None and status_value not in filters.statuses:
        return False
    if filters.beneficiary_id is not None and beneficiary_id != filters.beneficiary_id:
        return False

    created_dt = parse_utc_timestamp(created_at)
    if filters.before_dt is not None:
        if created_dt is None or not (created_dt < filters.before_dt):
            return False
    if filters.date_from_dt is not None:
        if created_dt is None or created_dt < filters.date_from_dt:
            return False
    if filters.date_to_dt is not None:
        if created_dt is None or created_dt > filters.date_to_dt:
            return False

    if filters.q is not None:
        display_name = resolve_recipient_display_name(beneficiary_id)
        haystack = f"{payment_id} {beneficiary_id} {display_name} {purpose}".lower()
        if filters.q not in haystack:
            return False

    return True


def sort_key_newest_first(created_at: Optional[str | datetime], payment_id: str) -> tuple[datetime, str]:
    """Deterministic sort key `(created_at, id)` for descending pagination with stable tie-breaking."""
    dt = parse_utc_timestamp(created_at) or EPOCH_MIN_UTC
    return (dt, payment_id or "")


def filter_and_paginate_items(
    items: Iterable[object],
    *,
    get_id,
    get_status,
    get_beneficiary_id,
    get_purpose,
    get_created_at,
    filters: PaymentHistoryFilters,
) -> tuple[list[object], int]:
    """Filter across the complete accessible collection, sort deterministically, and slice page."""
    matched = [
        item
        for item in items
        if matches_payment_filters(
            payment_id=get_id(item),
            status_value=get_status(item),
            beneficiary_id=get_beneficiary_id(item),
            purpose=get_purpose(item),
            created_at=get_created_at(item),
            filters=filters,
        )
    ]
    matched.sort(
        key=lambda item: sort_key_newest_first(get_created_at(item), get_id(item)),
        reverse=True,
    )
    total = len(matched)
    page = matched[filters.offset : filters.offset + filters.limit]
    return page, total
