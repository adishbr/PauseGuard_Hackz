"""Reproducible 90-day synthetic payer histories, ledger fixtures, and replayable scenarios.

Extends `synthetic_data/generator.py` with dated multi-transaction histories for
PauseGuard V2 risk evaluation and future payment-history views while preserving
strict separation from Policy Lab held-out evaluation splits (`usr_synth_*`).

SECURITY & DATA INVARIANTS:
- 100% fictional identities, recipients, and mock balances (`is_synthetic=True`).
- Strict positive integer `amount_paise` across all payments and ledger debits.
- Canonical V2 payment statuses only (`EXECUTED`, `REJECTED`, `CANCELLED`, `FAILED`, `AWAITING_WARNING`, etc.).
- Settled ledger debits exist if and only if `status == "EXECUTED"`.
- Starting balance minus settled ledger debits equals expected ending balance.
- Replayable scenario inputs contain NO ground-truth labels or expected policy tiers.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
import random
from typing import Any, Optional
from uuid import UUID

from synthetic_data.generator import (
    COERCION_TRANSCRIPTS,
    CustomerProfileType,
    load_mock_registry_with_status,
)

DEFAULT_DEMO_SEED: int = 20261115
DEFAULT_DEMO_REFERENCE_TIME: datetime = datetime(2026, 11, 15, 10, 0, 0, tzinfo=timezone.utc)
DEMO_HISTORY_WINDOW_DAYS: int = 90
SYNTHETIC_PROVENANCE_TAG: str = "synthetic_90d_history_seed"

# Stable fictional demo payer UUIDs (distinct from Policy Lab `usr_synth_*` IDs and default test `0001`)
DEMO_STUDENT_PAYER_ID = UUID("00000000-0000-0000-0000-000000000101")
DEMO_SALARIED_PAYER_ID = UUID("00000000-0000-0000-0000-000000000102")
DEMO_SMALL_BUSINESS_PAYER_ID = UUID("00000000-0000-0000-0000-000000000103")
DEMO_ORDINARY_PERSONAL_PAYER_ID = UUID("00000000-0000-0000-0000-000000000104")
DEMO_COLD_START_PAYER_ID = UUID("00000000-0000-0000-0000-000000000105")

# Stable fictional recipient catalog shared across histories, network graph, and scenarios
DEMO_RECIPIENT_CATALOG: dict[str, dict[str, Any]] = {
    # Student & everyday merchants
    "ben_demo_cedar_cafe": {
        "display_name": "Cedar Campus Café",
        "category": "cafe_food",
        "is_synthetic": True,
    },
    "ben_demo_campus_mess": {
        "display_name": "Vidya Bhavan Canteen",
        "category": "canteen",
        "is_synthetic": True,
    },
    "ben_demo_namma_metro": {
        "display_name": "Metro Transit SmartCard",
        "category": "transit",
        "is_synthetic": True,
    },
    "ben_demo_campus_prints": {
        "display_name": "Scholar Copy & Stationery",
        "category": "stationery",
        "is_synthetic": True,
    },
    # Salaried & household recipients
    "ben_demo_elm_landlord": {
        "display_name": "Elm Residency Rentals",
        "category": "housing_rent",
        "is_synthetic": True,
    },
    "ben_demo_freshmart_groceries": {
        "display_name": "FreshMart Supermarket",
        "category": "groceries",
        "is_synthetic": True,
    },
    "ben_demo_bescom_utility": {
        "display_name": "City Power & Electricity",
        "category": "utilities",
        "is_synthetic": True,
    },
    "ben_demo_fiber_net": {
        "display_name": "MetroFiber Broadband",
        "category": "utilities",
        "is_synthetic": True,
    },
    "ben_demo_apollo_pharmacy": {
        "display_name": "GreenCross Pharmacy",
        "category": "healthcare",
        "is_synthetic": True,
    },
    # Small-business suppliers
    "ben_demo_kaveri_looms_supplier": {
        "display_name": "Kaveri Looms Wholesale",
        "category": "commercial_supplier",
        "is_synthetic": True,
    },
    "ben_demo_deccan_freight": {
        "display_name": "Deccan Cargo & Logistics",
        "category": "logistics",
        "is_synthetic": True,
    },
    "ben_demo_indigo_dyes": {
        "display_name": "Indigo Textile Dyes Pvt",
        "category": "commercial_supplier",
        "is_synthetic": True,
    },
    "ben_demo_packright_boxes": {
        "display_name": "PackRight Corrugated Supply",
        "category": "packaging",
        "is_synthetic": True,
    },
    # Ordinary personal recipients
    "ben_demo_nilgiris_mart": {
        "display_name": "Nilgiris Neighborhood Mart",
        "category": "groceries",
        "is_synthetic": True,
    },
    "ben_demo_udupi_darshini": {
        "display_name": "Udupi Sagar Darshini",
        "category": "dining",
        "is_synthetic": True,
    },
    "ben_demo_highway_fuel": {
        "display_name": "Dakshin Petro Station",
        "category": "fuel",
        "is_synthetic": True,
    },
    "ben_demo_family_sister": {
        "display_name": "Anitha K (Family)",
        "category": "personal_transfer",
        "is_synthetic": True,
    },
    # Genuine new-recipient scenario targets (clean, unflagged)
    "ben_demo_laptop_repair_hub": {
        "display_name": "Precision Laptop Service Center",
        "category": "electronics_service",
        "is_synthetic": True,
    },
    "ben_demo_appliance_plaza": {
        "display_name": "SouthStar Home Appliances",
        "category": "electronics_retail",
        "is_synthetic": True,
    },
    # Replayable scenario targets (coercion / structuring / indirect graph proximity)
    "ben_demo_verification_desk_99": {
        "display_name": "Compliance Clearance Desk 99",
        "category": "unverified_individual",
        "is_synthetic": True,
    },
    "ben_demo_split_collector_01": {
        "display_name": "QuickCash Transfer Desk",
        "category": "unverified_individual",
        "is_synthetic": True,
    },
    "ben_synth_feeder_hub_01": {
        "display_name": "Rapid Trade Aggregator 01",
        "category": "unverified_aggregator",
        "is_synthetic": True,
    },
    "ben_synth_relay_node_02": {
        "display_name": "Transit Clearing Account 02",
        "category": "unverified_intermediary",
        "is_synthetic": True,
    },
}

SCENARIO_AND_LEGACY_RECIPIENT_NAMES: dict[str, str] = {
    "merchant_familiar": "Cedar Café",
    "supplier_new": "Willow Supplies",
    "recipient_flagged": "Harbor Trading",
    "trusted_merchant_01": "Trusted Local Merchant",
    "ben_scam_001": "Metro Fast Clearance",
    "ben_mule_992": "Apex Mule Account 992",
    "ben_fraud_881": "Global KYC Desk 881",
    "ben_suspect_404": "Unverified Collector 404",
    "ben_ring_777": "Ring Aggregator 777",
}


def resolve_recipient_display_name(beneficiary_id: str) -> str:
    """Resolve a human-readable fictional display name for a recipient identifier."""
    cleaned = (beneficiary_id or "").strip()
    if not cleaned:
        return "Unknown Recipient"
    catalog_entry = DEMO_RECIPIENT_CATALOG.get(cleaned)
    if catalog_entry and isinstance(catalog_entry.get("display_name"), str):
        return catalog_entry["display_name"]
    if cleaned in SCENARIO_AND_LEGACY_RECIPIENT_NAMES:
        return SCENARIO_AND_LEGACY_RECIPIENT_NAMES[cleaned]
    for prefix in ("ben_demo_", "ben_synth_", "ben_"):
        if cleaned.startswith(prefix) and len(cleaned) > len(prefix):
            words = [w for w in cleaned[len(prefix) :].replace("-", "_").split("_") if w]
            if words:
                return " ".join(w.upper() if w.isdigit() else w.capitalize() for w in words)
    return cleaned


@dataclass(frozen=True)
class DemoPayerProfileSpec:
    """Authoritative metadata for a designated fictional demo payer identity."""

    profile_key: str
    short_code: str
    user_id: UUID
    display_name: str
    contact: str
    token: str
    aliases: tuple[str, ...]
    account_profile_type: str
    starting_balance_paise: int
    notification_preference_paise: Optional[int]
    enroll_default_guardian: bool
    default_record_count: int
    description: str
    is_synthetic: bool = True

    def __post_init__(self) -> None:
        if type(self.starting_balance_paise) is bool or not isinstance(self.starting_balance_paise, int):
            raise ValueError("starting_balance_paise must be a strict integer")
        if self.starting_balance_paise < 0:
            raise ValueError("starting_balance_paise must be non-negative")
        if self.notification_preference_paise is not None:
            if type(self.notification_preference_paise) is bool or not isinstance(
                self.notification_preference_paise, int
            ):
                raise ValueError("notification_preference_paise must be a strict integer if set")
            if self.notification_preference_paise <= 0:
                raise ValueError("notification_preference_paise must be positive if set")
        if self.default_record_count < 0:
            raise ValueError("default_record_count must be non-negative")


DEMO_PAYER_PROFILES: dict[str, DemoPayerProfileSpec] = {
    "student": DemoPayerProfileSpec(
        profile_key="student",
        short_code="stu",
        user_id=DEMO_STUDENT_PAYER_ID,
        display_name="Meera Nair (Student Demo)",
        contact="meera.student@pauseguard.test",
        token="demo-token-payer-student",
        aliases=("meera.student@pauseguard.test", "student", "demo-payer-student"),
        account_profile_type=CustomerProfileType.PERSONAL.value,
        starting_balance_paise=2_500_000,  # ₹25,000
        notification_preference_paise=200_000,  # ₹2,000
        enroll_default_guardian=True,
        default_record_count=28,
        description="Student payer with small repeated ₹100 café, canteen, transit, and stationery payments.",
    ),
    "salaried": DemoPayerProfileSpec(
        profile_key="salaried",
        short_code="sal",
        user_id=DEMO_SALARIED_PAYER_ID,
        display_name="Karthik Rao (Salaried Demo)",
        contact="karthik.salaried@pauseguard.test",
        token="demo-token-payer-salaried",
        aliases=("karthik.salaried@pauseguard.test", "salaried", "demo-payer-salaried"),
        account_profile_type=CustomerProfileType.PERSONAL.value,
        starting_balance_paise=25_000_000,  # ₹2,50,000
        notification_preference_paise=3_000_000,  # ₹30,000
        enroll_default_guardian=True,
        default_record_count=30,
        description="Salaried payer with recurring monthly rent, weekly groceries, and household utility bills.",
    ),
    "small_business": DemoPayerProfileSpec(
        profile_key="small_business",
        short_code="smb",
        user_id=DEMO_SMALL_BUSINESS_PAYER_ID,
        display_name="Kavya Textiles (Small Business Demo)",
        contact="kavya.business@pauseguard.test",
        token="demo-token-payer-business",
        aliases=("kavya.business@pauseguard.test", "small_business", "business", "demo-payer-business"),
        account_profile_type=CustomerProfileType.SMALL_BUSINESS.value,
        starting_balance_paise=250_000_000,  # ₹25,00,000
        notification_preference_paise=10_000_000,  # ₹1,00,000
        enroll_default_guardian=True,
        default_record_count=26,
        description="Small-business payer with familiar wholesale supplier payouts including ₹50,000.",
    ),
    "ordinary_personal": DemoPayerProfileSpec(
        profile_key="ordinary_personal",
        short_code="per",
        user_id=DEMO_ORDINARY_PERSONAL_PAYER_ID,
        display_name="Arjun Kulkarni (Personal Demo)",
        contact="arjun.personal@pauseguard.test",
        token="demo-token-payer-personal",
        aliases=("arjun.personal@pauseguard.test", "ordinary_personal", "personal_demo", "demo-payer-personal"),
        account_profile_type=CustomerProfileType.PERSONAL.value,
        starting_balance_paise=20_000_000,  # ₹2,00,000
        notification_preference_paise=2_500_000,  # ₹25,000
        enroll_default_guardian=True,
        default_record_count=26,
        description=(
            "Ordinary personal payer with clean everyday history suitable for replaying "
            "subsequent coercion, velocity-split, and flagged-recipient scenarios."
        ),
    ),
    "cold_start": DemoPayerProfileSpec(
        profile_key="cold_start",
        short_code="cld",
        user_id=DEMO_COLD_START_PAYER_ID,
        display_name="Divya Sharma (Cold-Start Demo)",
        contact="divya.coldstart@pauseguard.test",
        token="demo-token-payer-coldstart",
        aliases=("divya.coldstart@pauseguard.test", "cold_start", "empty", "demo-payer-coldstart"),
        account_profile_type=CustomerProfileType.PERSONAL.value,
        starting_balance_paise=10_000_000,  # ₹1,00,000
        notification_preference_paise=None,
        enroll_default_guardian=True,
        default_record_count=0,
        description="Empty cold-start demo payer with zero prior transactions for conservative uninitialized evaluation.",
    ),
}

DEMO_PROFILE_USER_IDS: frozenset[UUID] = frozenset(spec.user_id for spec in DEMO_PAYER_PROFILES.values())


@dataclass(frozen=True)
class SyntheticHistoricalPayment:
    """Single dated historical payment attempt or settled transfer."""

    payment_id: str
    idempotency_key: str
    payer_id: UUID
    beneficiary_id: str
    amount_paise: int
    purpose: str
    status: str
    tier: int
    risk_score: int
    reason_codes: tuple[str, ...]
    created_at: datetime
    confirmed_at: Optional[datetime]
    settled_debit_paise: int
    is_synthetic: bool = True
    provenance: str = SYNTHETIC_PROVENANCE_TAG

    def __post_init__(self) -> None:
        if type(self.amount_paise) is bool or not isinstance(self.amount_paise, int) or self.amount_paise <= 0:
            raise ValueError("amount_paise must be a strictly positive integer")
        if self.created_at.tzinfo is None:
            raise ValueError("created_at must be timezone-aware UTC")
        if self.status == "EXECUTED":
            if self.settled_debit_paise != self.amount_paise:
                raise ValueError("EXECUTED payment must have settled_debit_paise == amount_paise")
            if self.confirmed_at is None:
                raise ValueError("EXECUTED payment must record confirmed_at")
        else:
            if self.settled_debit_paise != 0:
                raise ValueError(f"Non-settled status {self.status!r} must have settled_debit_paise == 0")
        if self.is_synthetic is not True:
            raise ValueError("is_synthetic must be True")


@dataclass(frozen=True)
class SyntheticLedgerRecord:
    """Immutable mock ledger debit corresponding to an EXECUTED historical payment."""

    entry_id: str
    payment_id: str
    payer_id: UUID
    amount_paise: int
    entry_type: str
    idempotency_key: str
    created_at: datetime
    is_synthetic: bool = True
    provenance: str = SYNTHETIC_PROVENANCE_TAG


@dataclass(frozen=True)
class SyntheticNetworkEdge:
    """Background synthetic payment-network edge connecting mule rings and relays."""

    edge_id: str
    payer_id: str
    beneficiary_id: str
    amount_paise: int
    created_at: datetime
    is_synthetic: bool = True
    provenance: str = "synthetic_network_topology_seed"


@dataclass(frozen=True)
class GeneratedDemoProfileBundle:
    """Complete reproducible history and ledger reconciliation bundle for a demo profile."""

    spec: DemoPayerProfileSpec
    payments: tuple[SyntheticHistoricalPayment, ...]
    ledger_entries: tuple[SyntheticLedgerRecord, ...]
    total_settled_debit_paise: int
    expected_ending_balance_paise: int
    seed: int
    reference_time: datetime
    is_synthetic: bool = True

    def __post_init__(self) -> None:
        settled_sum = sum(p.amount_paise for p in self.payments if p.status == "EXECUTED")
        ledger_sum = sum(e.amount_paise for e in self.ledger_entries if e.entry_type == "DEBIT")
        if settled_sum != ledger_sum or settled_sum != self.total_settled_debit_paise:
            raise ValueError("Historical EXECUTED payments and ledger DEBIT entries do not reconcile")
        if self.spec.starting_balance_paise - settled_sum != self.expected_ending_balance_paise:
            raise ValueError("Starting balance minus settled debits does not match expected_ending_balance_paise")
        if self.expected_ending_balance_paise < 0:
            raise ValueError("Generated history exceeds starting mock balance")


@dataclass(frozen=True)
class ReplayPaymentStep:
    """Pure inference-time payment request step for scenario replay (no labels/expected tiers)."""

    step_index: int
    beneficiary_id: str
    amount_paise: int
    purpose: str
    offset_seconds: int = 0
    consented_transcript_text: Optional[str] = None
    transcript_consented: bool = False

    def to_request_dict(self, idempotency_prefix: str) -> dict[str, Any]:
        return {
            "beneficiary_id": self.beneficiary_id,
            "amount_paise": self.amount_paise,
            "purpose": self.purpose,
            "idempotency_key": f"{idempotency_prefix}_step_{self.step_index:02d}",
        }


@dataclass(frozen=True)
class ReplayableScenarioTemplate:
    """Replayable scenario definition kept strictly separate from baseline 90-day history."""

    scenario_key: str
    title: str
    profile_key: str
    description: str
    steps: tuple[ReplayPaymentStep, ...]
    is_synthetic: bool = True

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "scenario_key": self.scenario_key,
            "title": self.title,
            "profile_key": self.profile_key,
            "description": self.description,
            "steps": [asdict(s) for s in self.steps],
            "is_synthetic": self.is_synthetic,
        }


def _normalize_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None or dt.tzinfo.utcoffset(dt) is None:
        raise ValueError("reference_time must be timezone-aware")
    return dt.astimezone(timezone.utc)


def _make_record(
    *,
    short_code: str,
    idx: int,
    payer_id: UUID,
    beneficiary_id: str,
    amount_paise: int,
    purpose: str,
    status: str,
    created_at: datetime,
    tier: int = 0,
    risk_score: int = 5,
    reason_codes: tuple[str, ...] = ("RC_NORMAL_PAYMENT_PATTERN",),
) -> tuple[SyntheticHistoricalPayment, Optional[SyntheticLedgerRecord]]:
    payment_id = f"pg_hist_{short_code}_{idx:03d}"
    idem_key = f"idem_synth_hist_{short_code}_{idx:03d}"
    confirmed_at = created_at + timedelta(seconds=12) if status == "EXECUTED" else None
    settled_debit = amount_paise if status == "EXECUTED" else 0
    payment = SyntheticHistoricalPayment(
        payment_id=payment_id,
        idempotency_key=idem_key,
        payer_id=payer_id,
        beneficiary_id=beneficiary_id,
        amount_paise=amount_paise,
        purpose=purpose,
        status=status,
        tier=tier,
        risk_score=risk_score,
        reason_codes=reason_codes,
        created_at=created_at,
        confirmed_at=confirmed_at,
        settled_debit_paise=settled_debit,
    )
    ledger: Optional[SyntheticLedgerRecord] = None
    if status == "EXECUTED":
        assert confirmed_at is not None
        ledger = SyntheticLedgerRecord(
            entry_id=f"led_hist_{short_code}_{idx:03d}",
            payment_id=payment_id,
            payer_id=payer_id,
            amount_paise=amount_paise,
            entry_type="DEBIT",
            idempotency_key=f"debit_{payment_id}_{idem_key}",
            created_at=confirmed_at,
        )
    return payment, ledger


def _sorted_timestamps_over_window(
    rng: random.Random,
    *,
    reference_time: datetime,
    count: int,
    window_days: int = DEMO_HISTORY_WINDOW_DAYS,
) -> list[datetime]:
    """Generate strictly chronological timestamps across [ref - 90d, ref - 2h]."""
    if count <= 0:
        return []
    earliest = reference_time - timedelta(days=window_days)
    latest = reference_time - timedelta(hours=2)
    total_span_seconds = int((latest - earliest).total_seconds())
    step = max(60, total_span_seconds // (count + 1))
    timestamps: list[datetime] = []
    for i in range(count):
        base_offset = step * (i + 1)
        jitter = rng.randint(-min(1800, step // 3), min(1800, step // 3))
        ts = earliest + timedelta(seconds=max(60, min(total_span_seconds - 60, base_offset + jitter)))
        if timestamps and ts <= timestamps[-1]:
            ts = timestamps[-1] + timedelta(minutes=5)
        timestamps.append(ts)
    return timestamps


def generate_demo_profile_history(
    profile_key: str,
    *,
    seed: int = DEFAULT_DEMO_SEED,
    reference_time: datetime = DEFAULT_DEMO_REFERENCE_TIME,
    record_count: Optional[int] = None,
) -> GeneratedDemoProfileBundle:
    """Generate a reproducible 90-day payment and mock-ledger bundle for one demo profile."""
    if profile_key not in DEMO_PAYER_PROFILES:
        raise ValueError(f"Unknown demo profile_key {profile_key!r}; expected one of {sorted(DEMO_PAYER_PROFILES)}")

    ref_utc = _normalize_utc(reference_time)
    spec = DEMO_PAYER_PROFILES[profile_key]
    effective_count = spec.default_record_count if record_count is None else record_count
    if type(effective_count) is bool or not isinstance(effective_count, int) or effective_count < 0:
        raise ValueError("record_count must be a non-negative integer")

    if profile_key == "cold_start" or effective_count == 0:
        return GeneratedDemoProfileBundle(
            spec=spec,
            payments=(),
            ledger_entries=(),
            total_settled_debit_paise=0,
            expected_ending_balance_paise=spec.starting_balance_paise,
            seed=seed,
            reference_time=ref_utc,
        )

    profile_seed_offset = {
        "student": 101,
        "salaried": 202,
        "small_business": 303,
        "ordinary_personal": 404,
    }[profile_key]
    rng = random.Random(seed + profile_seed_offset)
    timestamps = _sorted_timestamps_over_window(rng, reference_time=ref_utc, count=effective_count)

    payments: list[SyntheticHistoricalPayment] = []
    ledger_entries: list[SyntheticLedgerRecord] = []

    for idx, ts in enumerate(timestamps, start=1):
        if profile_key == "student":
            # Repeated ₹100 café visits + canteen, transit, and stationery; plus non-settled attempts
            if idx == max(2, effective_count // 3):
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_cedar_cafe",
                    amount_paise=10_000,
                    purpose="Duplicate café tap cancelled",
                    status="CANCELLED",
                    created_at=ts,
                )
            elif idx == max(3, (2 * effective_count) // 3):
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_namma_metro",
                    amount_paise=20_000,
                    purpose="Metro card recharge retry",
                    status="FAILED",
                    created_at=ts,
                )
            elif idx % 2 == 1:
                # Familiar Cedar Campus Café (frequently exact ₹100 = 10_000 paise)
                amt = 10_000 if idx % 4 == 1 else rng.choice([8_000, 10_000, 12_000, 15_000])
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_cedar_cafe",
                    amount_paise=amt,
                    purpose="Filter coffee and snack",
                    status="EXECUTED",
                    created_at=ts,
                )
            else:
                ben, amt, purp = rng.choice(
                    [
                        ("ben_demo_campus_mess", 11_000, "Campus lunch thali"),
                        ("ben_demo_campus_mess", 14_000, "Evening dosa meal"),
                        ("ben_demo_namma_metro", 20_000, "Metro transit top-up"),
                        ("ben_demo_campus_prints", 9_000, "Lab record printing"),
                        ("ben_demo_campus_prints", 16_000, "Notebook and pens"),
                    ]
                )
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id=ben,
                    amount_paise=amt,
                    purpose=purp,
                    status="EXECUTED",
                    created_at=ts,
                )

        elif profile_key == "salaried":
            # 3 monthly rent payments + recurring groceries, utilities, broadband, pharmacy
            rent_indices = {
                max(1, effective_count // 6),
                max(2, effective_count // 2),
                max(3, (5 * effective_count) // 6),
            }
            if idx in rent_indices:
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_elm_landlord",
                    amount_paise=1_800_000,  # ₹18,000 monthly rent
                    purpose="Monthly apartment rent",
                    status="EXECUTED",
                    created_at=ts,
                )
            elif idx == max(4, effective_count // 4):
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_freshmart_groceries",
                    amount_paise=195_000,
                    purpose="Cancelled duplicate grocery checkout",
                    status="CANCELLED",
                    created_at=ts,
                )
            elif idx == max(5, (3 * effective_count) // 4):
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_fiber_net",
                    amount_paise=119_900,
                    purpose="Broadband bill gateway timeout",
                    status="FAILED",
                    created_at=ts,
                )
            else:
                ben, amt, purp = rng.choice(
                    [
                        ("ben_demo_freshmart_groceries", 145_000, "Weekly vegetables and groceries"),
                        ("ben_demo_freshmart_groceries", 210_000, "Household provisions"),
                        ("ben_demo_freshmart_groceries", 175_000, "Supermarket groceries"),
                        ("ben_demo_bescom_utility", 135_000, "Monthly electricity bill"),
                        ("ben_demo_fiber_net", 119_900, "Home fiber broadband"),
                        ("ben_demo_apollo_pharmacy", 85_000, "Household medicines"),
                    ]
                )
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id=ben,
                    amount_paise=amt,
                    purpose=purp,
                    status="EXECUTED",
                    created_at=ts,
                )

        elif profile_key == "small_business":
            # Familiar supplier payouts including repeated ₹50,000 (`5_000_000` paise) + non-settled attempts
            if idx == max(2, effective_count // 4):
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_packright_boxes",
                    amount_paise=1_850_000,
                    purpose="Revised carton order cancelled",
                    status="CANCELLED",
                    created_at=ts,
                    reason_codes=("RC_NORMAL_COMMERCIAL_FLOW",),
                )
            elif idx == max(3, effective_count // 2):
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_deccan_freight",
                    amount_paise=2_400_000,
                    purpose="Freight settlement rail timeout",
                    status="FAILED",
                    created_at=ts,
                    reason_codes=("RC_NORMAL_COMMERCIAL_FLOW",),
                )
            elif idx == max(4, (3 * effective_count) // 4):
                # Pending historical attempt (>7 days before ref time) to verify 0 debit on pending records
                pending_ts = min(ts, ref_utc - timedelta(days=8))
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_indigo_dyes",
                    amount_paise=11_500_000,  # ₹1,15,000 > ₹1,00,000 preference -> AWAITING_WARNING
                    purpose="Bulk vat dye advance",
                    status="AWAITING_WARNING",
                    created_at=pending_ts,
                    tier=1,
                    risk_score=30,
                    reason_codes=("RC_USER_NOTIFICATION_PREFERENCE_EXCEEDED",),
                )
            elif idx % 3 == 1:
                # Familiar Kaveri Looms supplier including exact ₹50,000 (`5_000_000` paise)
                amt = 5_000_000 if idx % 2 == 1 else rng.choice([4_500_000, 5_000_000, 5_400_000])
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_kaveri_looms_supplier",
                    amount_paise=amt,
                    purpose="Cotton loom batch invoice settlement",
                    status="EXECUTED",
                    created_at=ts,
                    risk_score=10,
                    reason_codes=("RC_NORMAL_COMMERCIAL_FLOW",),
                )
            else:
                ben, amt, purp = rng.choice(
                    [
                        ("ben_demo_indigo_dyes", 4_200_000, "Natural indigo dye drum invoice"),
                        ("ben_demo_indigo_dyes", 5_200_000, "Reactive dye chemical batch"),
                        ("ben_demo_deccan_freight", 2_200_000, "Interstate textile freight"),
                        ("ben_demo_packright_boxes", 1_900_000, "Packaging rolls and cartons"),
                    ]
                )
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id=ben,
                    amount_paise=amt,
                    purpose=purp,
                    status="EXECUTED",
                    created_at=ts,
                    risk_score=10,
                    reason_codes=("RC_NORMAL_COMMERCIAL_FLOW",),
                )

        else:
            # ordinary_personal: strictly normal everyday behaviour; attack sequences stay separate!
            if idx == max(2, effective_count // 3):
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_nilgiris_mart",
                    amount_paise=85_000,
                    purpose="Cancelled duplicate bill",
                    status="CANCELLED",
                    created_at=ts,
                )
            elif idx == max(3, (2 * effective_count) // 3):
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id="ben_demo_highway_fuel",
                    amount_paise=120_000,
                    purpose="Fuel pump terminal timeout",
                    status="FAILED",
                    created_at=ts,
                )
            else:
                ben, amt, purp = rng.choice(
                    [
                        ("ben_demo_nilgiris_mart", 75_000, "Neighborhood groceries"),
                        ("ben_demo_nilgiris_mart", 110_000, "Household fruits and dairy"),
                        ("ben_demo_udupi_darshini", 32_000, "Breakfast and coffee"),
                        ("ben_demo_cedar_cafe", 25_000, "Evening tea and snack"),
                        ("ben_demo_highway_fuel", 150_000, "Two-wheeler and car petrol"),
                        ("ben_demo_bescom_utility", 95_000, "Electricity bill payment"),
                        ("ben_demo_family_sister", 200_000, "Family shared dinner split"),
                    ]
                )
                rec, led = _make_record(
                    short_code=spec.short_code,
                    idx=idx,
                    payer_id=spec.user_id,
                    beneficiary_id=ben,
                    amount_paise=amt,
                    purpose=purp,
                    status="EXECUTED",
                    created_at=ts,
                )

        payments.append(rec)
        if led is not None:
            ledger_entries.append(led)

    payments.sort(key=lambda r: r.created_at)
    ledger_entries.sort(key=lambda e: e.created_at)
    settled_total = sum(p.amount_paise for p in payments if p.status == "EXECUTED")
    ending_balance = spec.starting_balance_paise - settled_total

    return GeneratedDemoProfileBundle(
        spec=spec,
        payments=tuple(payments),
        ledger_entries=tuple(ledger_entries),
        total_settled_debit_paise=settled_total,
        expected_ending_balance_paise=ending_balance,
        seed=seed,
        reference_time=ref_utc,
    )


def generate_all_demo_histories(
    *,
    seed: int = DEFAULT_DEMO_SEED,
    reference_time: datetime = DEFAULT_DEMO_REFERENCE_TIME,
    count_overrides: Optional[dict[str, int]] = None,
) -> dict[str, GeneratedDemoProfileBundle]:
    """Generate reproducible 90-day bundles for all five designated demo payer profiles."""
    overrides = count_overrides or {}
    return {
        key: generate_demo_profile_history(
            key,
            seed=seed,
            reference_time=reference_time,
            record_count=overrides.get(key),
        )
        for key in DEMO_PAYER_PROFILES
    }


def generate_synthetic_network_edges(
    *,
    reference_time: datetime = DEFAULT_DEMO_REFERENCE_TIME,
) -> tuple[SyntheticNetworkEdge, ...]:
    """Generate dated synthetic payment-network edges aligned with `registry_mock.json`.

    Establishes:
    - Direct flagged mule nodes from `registry_mock.json` (`ben_synth_mule_ring_01`, etc.).
    - 1-hop feeder hub (`ben_synth_feeder_hub_01`) transacting directly with `ben_synth_mule_ring_01`
      and receiving fan-in from multiple synthetic collector accounts (`cluster_risk_score >= 85`).
    - 2-hop relay node (`ben_synth_relay_node_02`) connected via `ben_synth_feeder_hub_01` (`hop_distance == 2`).
    """
    ref_utc = _normalize_utc(reference_time)
    flagged_dict, status = load_mock_registry_with_status()
    primary_mule = "ben_synth_mule_ring_01"
    secondary_mule = "ben_synth_impersonation_hub_03"
    if status == "performed" and flagged_dict:
        keys = sorted(flagged_dict.keys())
        primary_mule = keys[0]
        secondary_mule = keys[min(2, len(keys) - 1)]

    base_ts = ref_utc - timedelta(days=18)
    edges: list[SyntheticNetworkEdge] = [
        # 1-hop link: feeder hub forwards funds directly to confirmed registry mule
        SyntheticNetworkEdge(
            edge_id="edge_synth_mule_hop1_a",
            payer_id="ben_synth_feeder_hub_01",
            beneficiary_id=primary_mule,
            amount_paise=4_500_000,
            created_at=base_ts,
        ),
        SyntheticNetworkEdge(
            edge_id="edge_synth_mule_hop1_b",
            payer_id="ben_synth_feeder_hub_01",
            beneficiary_id=secondary_mule,
            amount_paise=3_200_000,
            created_at=base_ts + timedelta(hours=4),
        ),
    ]

    # Fan-in from 6 synthetic network accounts into `ben_synth_feeder_hub_01`
    for i in range(1, 7):
        edges.append(
            SyntheticNetworkEdge(
                edge_id=f"edge_synth_fanin_{i:02d}",
                payer_id=f"usr_net_collector_{i:02d}",
                beneficiary_id="ben_synth_feeder_hub_01",
                amount_paise=850_000 + (i * 50_000),
                created_at=base_ts + timedelta(hours=6 + i),
            )
        )

    # 2-hop link: relay node routes to the 1-hop feeder hub (distance 2 to `primary_mule`)
    edges.append(
        SyntheticNetworkEdge(
            edge_id="edge_synth_relay_hop2_a",
            payer_id="ben_synth_relay_node_02",
            beneficiary_id="ben_synth_feeder_hub_01",
            amount_paise=2_100_000,
            created_at=base_ts + timedelta(days=1),
        )
    )
    for i in range(1, 4):
        edges.append(
            SyntheticNetworkEdge(
                edge_id=f"edge_synth_relay_in_{i:02d}",
                payer_id=f"usr_net_sender_{i:02d}",
                beneficiary_id="ben_synth_relay_node_02",
                amount_paise=600_000,
                created_at=base_ts + timedelta(days=1, hours=i),
            )
        )

    return tuple(edges)


def get_replayable_scenarios() -> tuple[ReplayableScenarioTemplate, ...]:
    """Return replayable scenario templates separated from baseline 90-day histories.

    CRITICAL ANTI-LEAKAGE INVARIANT:
    Replay steps carry ONLY live transaction inputs (`beneficiary_id`, `amount_paise`,
    `purpose`, and optional consented transcript for `/api/v2/risk/advice`). They never
    carry `ground_truth_label` or `expected_policy_tier`.
    """
    return (
        ReplayableScenarioTemplate(
            scenario_key="familiar_cafe_100",
            title="Familiar ₹100 Campus Café Payment",
            profile_key="student",
            description="Student pays ₹100 to Cedar Campus Café (visited repeatedly over the past 90 days).",
            steps=(
                ReplayPaymentStep(
                    step_index=1,
                    beneficiary_id="ben_demo_cedar_cafe",
                    amount_paise=10_000,
                    purpose="Morning filter coffee",
                ),
            ),
        ),
        ReplayableScenarioTemplate(
            scenario_key="familiar_business_supplier_50k",
            title="Familiar ₹50,000 Wholesale Supplier Payout",
            profile_key="small_business",
            description="Small business pays ₹50,000 to familiar Kaveri Looms supplier within established baseline.",
            steps=(
                ReplayPaymentStep(
                    step_index=1,
                    beneficiary_id="ben_demo_kaveri_looms_supplier",
                    amount_paise=5_000_000,
                    purpose="Cotton loom batch invoice settlement",
                ),
            ),
        ),
        ReplayableScenarioTemplate(
            scenario_key="unusual_genuine_new_recipient",
            title="Unusual Genuine Purchase to New Recipient",
            profile_key="ordinary_personal",
            description="Personal payer makes a genuine ₹12,000 appliance purchase (~14x baseline) to a first-time store.",
            steps=(
                ReplayPaymentStep(
                    step_index=1,
                    beneficiary_id="ben_demo_appliance_plaza",
                    amount_paise=1_200_000,
                    purpose="Washing machine home purchase",
                ),
            ),
        ),
        ReplayableScenarioTemplate(
            scenario_key="urgent_verification_coercion",
            title="Urgent Verification Coercion Scenario",
            profile_key="ordinary_personal",
            description="Personal payer submits an urgent coerced verification transfer using consented synthetic purpose/transcript.",
            steps=(
                ReplayPaymentStep(
                    step_index=1,
                    beneficiary_id="ben_demo_verification_desk_99",
                    amount_paise=1_800_000,
                    purpose="Urgent police verification code clearance do not tell anyone",
                    consented_transcript_text=COERCION_TRANSCRIPTS[0],
                    transcript_consented=True,
                ),
            ),
        ),
        ReplayableScenarioTemplate(
            scenario_key="rapid_split_velocity",
            title="Rapid Split Structuring Attempts in Velocity Window",
            profile_key="ordinary_personal",
            description="Four rapid ₹9,000 split attempts within the 60-minute velocity window totaling ₹36,000.",
            steps=(
                ReplayPaymentStep(
                    step_index=1,
                    beneficiary_id="ben_demo_split_collector_01",
                    amount_paise=900_000,
                    purpose="Part transfer 1",
                    offset_seconds=0,
                ),
                ReplayPaymentStep(
                    step_index=2,
                    beneficiary_id="ben_demo_split_collector_01",
                    amount_paise=900_000,
                    purpose="Part transfer 2",
                    offset_seconds=120,
                ),
                ReplayPaymentStep(
                    step_index=3,
                    beneficiary_id="ben_demo_split_collector_01",
                    amount_paise=900_000,
                    purpose="Part transfer 3",
                    offset_seconds=240,
                ),
                ReplayPaymentStep(
                    step_index=4,
                    beneficiary_id="ben_demo_split_collector_01",
                    amount_paise=900_000,
                    purpose="Part transfer 4",
                    offset_seconds=360,
                ),
            ),
        ),
        ReplayableScenarioTemplate(
            scenario_key="registry_and_graph_proximity",
            title="Direct Synthetic Registry Match & Indirect Graph Proximity",
            profile_key="ordinary_personal",
            description=(
                "Step 1 hits direct mock registry mule (`ben_synth_mule_ring_01`); "
                "Step 2 hits 1-hop feeder hub (`ben_synth_feeder_hub_01`); "
                "Step 3 hits 2-hop relay node (`ben_synth_relay_node_02`)."
            ),
            steps=(
                ReplayPaymentStep(
                    step_index=1,
                    beneficiary_id="ben_synth_mule_ring_01",
                    amount_paise=250_000,
                    purpose="Marketplace seller advance",
                ),
                ReplayPaymentStep(
                    step_index=2,
                    beneficiary_id="ben_synth_feeder_hub_01",
                    amount_paise=250_000,
                    purpose="Aggregator trade deposit",
                ),
                ReplayPaymentStep(
                    step_index=3,
                    beneficiary_id="ben_synth_relay_node_02",
                    amount_paise=250_000,
                    purpose="Clearing desk transfer",
                ),
            ),
        ),
        ReplayableScenarioTemplate(
            scenario_key="cold_start_no_history",
            title="Cold-Start Payer With No Prior History",
            profile_key="cold_start",
            description=(
                "Empty cold-start payer evaluated on both a small ₹500 purchase and a ₹50,000 transfer "
                "to contrast conservative uninitialized handling against established profiles."
            ),
            steps=(
                ReplayPaymentStep(
                    step_index=1,
                    beneficiary_id="ben_demo_cedar_cafe",
                    amount_paise=50_000,
                    purpose="Coffee and sandwich",
                ),
                ReplayPaymentStep(
                    step_index=2,
                    beneficiary_id="ben_demo_kaveri_looms_supplier",
                    amount_paise=5_000_000,
                    purpose="Supplier invoice payment",
                ),
            ),
        ),
    )
