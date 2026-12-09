"""Product catalog — the single source of truth for plans, tiers, add-ons and limits.

Everything commercial is declared HERE and only here: plan/add-on ids, display names,
which products each plan enables (precheck/secretaria), which `entitlements.addons` /
`entitlements.limits` keys it sets, and the (placeholder) Stripe price ids. No price or
plan flag is hardcoded anywhere else — admin PATCH materializes entitlement rows FROM
this catalog today, and the Stripe webhook recompute (billing round) will reuse the same
`compute_*` helpers so both write paths stay consistent.

Per stripe-billing-entitlements: the catalog feeds the LOCAL `entitlements` row; runtime
gates read that row via `services.entitlements.is_entitled` — never Stripe, never this
module's prices.
"""

from dataclasses import dataclass, field
from typing import Literal

from brain_api.config import get_settings

# --- secretarIA tier (single value since the 2026-07-22 tier-ladder retirement) -------
#
# ferro/bronze_1/bronze_2 used to be separate sellable plans; only ferro's fully-metered
# pricing model survived (as PLAN_SECRETARIA_BASICO below) and there is now exactly ONE
# secretarIA plan. `TIER_BASICO` / `SECRETARIA_TIERS` stay as a single-element sequence
# (rather than deleting the concept outright) purely so `is_entitled`'s generic
# "is this tenant on an active secretarIA subscription" tier check keeps working
# unchanged — nothing gates on more than one tier value anymore.

TIER_BASICO = "basico"

#: Ascending order; `is_entitled(ent, tier)` passes when the plan's tier ranks >= asked.
SECRETARIA_TIERS: tuple[str, ...] = (TIER_BASICO,)

# --- add-on ids (the formal `entitlements.addons` keys — always booleans) -------------

ADDON_REACTIVATION_PACK = "reactivation_pack"
ADDON_VERIFIED_IDENTITY = "verified_identity"
ADDON_MULTI_PROFESSIONAL = "multi_professional"
ADDON_MULTI_UNIT = "multi_unit"
ADDON_EHR = "ehr"
ADDON_PIX_DEPOSIT = "pix_deposit"
ADDON_ANALYTICS_BI = "analytics_bi"
#: Advanced BI dashboard — a SEPARATE, fixed-price add-on layered on top of the basic
#: `analytics_bi` summary. A DISTINCT entitlement key: owning one does not imply the other.
#: No `limit_grants` — value and cost are fixed per clinic, so it bills as ONE flat Stripe
#: line item (Camada 2) with no meter and no per-professional scaling.
ADDON_ANALYTICS_BI_ADVANCED = "analytics_bi_advanced"
ADDON_HUMAN_BACKUP_24_7 = "human_backup_24_7"

# --- limit keys (the formal `entitlements.limits` keys — always non-negative ints) ----

LIMIT_PROFESSIONALS = "professionals"  # professionals bookable on the calendar
LIMIT_UNITS = "units"  # clinic branches
LIMIT_MESSAGES = "messages"  # inbound conversations handled / month
#: Monthly METERED count of 24h/1h reminder sends that fall OUTSIDE the WhatsApp 24h
#: customer-service window (billable HSM template sends; free-form sends inside the
#: window don't count). Metering-only, same pattern as LIMIT_BILLABLE_PATIENTS /
#: LIMIT_ACTIVE_PROFESSIONALS below: no plan grants a base limit for it (stays 0 =
#: unlimited-by-quota) — it exists purely so POST /internal/usage-events validates
#: feature="reminders" (secretarIA's reminders plugin — a CORE capability, gated on
#: subscription activity, not this limit — is the caller) and services/usage.py's
#: Stripe meter-event forward (STRIPE_METER_EVENT_REMINDERS) has a validated key. The
#: third leg of the fully-metered secretaria_basico model, alongside billable_patients
#: and active_professionals (added 2026-07-22, retiring the old bronze_1 flat-fee
#: 200/month reminders quota, which was already unenforced in code).
LIMIT_REMINDERS = "reminders"
LIMIT_HSM_PROACTIVE = "hsm_proactive"  # proactive/reactivation HSM sends / month
#: Distinct (professional, patient) pairs billed this month (CONTRACT_onboarding_v1.md
#: §9, billing Phase 1). No plan grants a base limit for it (stays 0 = unlimited-by-quota
#: on every plan) — it exists purely so POST /internal/usage-events validates the
#: feature id and the ledger/Stripe-meter-forward path (services/usage.py) has a home.
LIMIT_BILLABLE_PATIENTS = "billable_patients"
#: Monthly METERED headcount Stripe bills under the fully-metered secretaria_basico model
#: (R$80/active professional/month). Metering-only, same pattern as LIMIT_BILLABLE_PATIENTS
#: above: no plan grants a base limit for it (stays 0 = unlimited-by-quota) — it exists
#: purely so POST /internal/usage-events validates feature="active_professionals" (fed by
#: secretarIA's own cron, a sibling change in that repo) and services/usage.py's Stripe
#: meter-event forward has a validated key. NOT the same concern as LIMIT_PROFESSIONALS
#: above: that one is the QUOTA ("professionals" = how many may be configured on the
#: calendar, a plan/add-on grant); this one is the BILLED COUNT ("active_professionals" =
#: how many were active this month, what Stripe actually charges for).
LIMIT_ACTIVE_PROFESSIONALS = "active_professionals"
#: Monthly QUOTA of PreCheck consultations (patient pre-consultation flows completed).
#: Unlike the secretarIA metering limits above (which stay 0 = unenforced-by-quota on
#: every plan today), this one carries a REAL per-plan base_limit — see the three PreCheck
#: PlanDefs and PRECHECK_START_CONSULTATIONS_PER_MONTH / PRECHECK_BASIC_CONSULTATIONS_PER_
#: MONTH / PRECHECK_ADVANCED_CONSULTATIONS_PER_MONTH below. PreCheck billing is
#: flat-price-plus-quota, not metered, so this LIMIT
#: is the enforcement mechanism itself (services/precheck_billing.py), not just a display
#: number. Recorded through the SAME POST /internal/usage-events -> services/usage.py::
#: record_usage ledger every other feature uses; deliberately absent from that module's
#: `_METER_EVENT_SETTINGS` because there is no Stripe Meter for it — PreCheck never bills
#: by usage, only a flat plan price plus one-off top-up packs.
LIMIT_PRECHECK_CONSULTATIONS = "precheck_consultations"
#: Monthly METERED count of appointments booked by the secretarIA (TASK-115: per-appointment
#: billing). Metering-only, base 0 on every plan, same pattern as LIMIT_REMINDERS above: it
#: exists purely so POST /internal/usage-events validates feature="booked_appointments" and
#: services/usage.py's Stripe meter-event forward has a validated key.
LIMIT_BOOKED_APPOINTMENTS = "booked_appointments"

LIMIT_KEYS: frozenset[str] = frozenset(
    (
        LIMIT_PROFESSIONALS,
        LIMIT_UNITS,
        LIMIT_MESSAGES,
        LIMIT_REMINDERS,
        LIMIT_HSM_PROACTIVE,
        LIMIT_BILLABLE_PATIENTS,
        LIMIT_ACTIVE_PROFESSIONALS,
        LIMIT_PRECHECK_CONSULTATIONS,
        LIMIT_BOOKED_APPOINTMENTS,
    )
)

# --- plan ids --------------------------------------------------------------------------

PLAN_FREE = "free"
#: Legacy id (pre-2026-08-01 PreCheck-billing split). No longer a `PLANS` member — see
#: LEGACY_PLAN_ALIASES below, which resolves it to PLAN_PRECHECK_BASIC — but kept as a
#: constant because already-seeded/demo rows and not-yet-migrated STRIPE_PRICE_MAP
#: entries may still spell the plan this way.
PLAN_PRECHECK = "precheck"
#: Entry PreCheck tier (2026-09-03 three-tier round: 50 / 100 / 300 consultations a
#: month). Added BELOW Basic instead of renaming the existing two — every entitlement
#: row, Stripe price-map key and provisioned tenant already spells the other two ids,
#: and a rename would need a data migration to buy nothing.
PLAN_PRECHECK_START = "precheck_start"
PLAN_PRECHECK_BASIC = "precheck_basic"
PLAN_PRECHECK_ADVANCED = "precheck_advanced"
PLAN_SECRETARIA_BASICO = "secretaria_basico"
#: Yearly secretarIA offer (TASK-115): same capabilities/limits as PLAN_SECRETARIA_BASICO,
#: billed once a year (`PlanDef.interval == "year"`).
PLAN_SECRETARIA_ANUAL = "secretaria_anual"
PLAN_COMPLETE_CLINIC_COMBO = "complete_clinic_combo"

#: The plans that enable secretarIA (the secretarIA slot of `compose_entitlement_state`),
#: in display order: monthly, yearly, bundle with PreCheck.
SECRETARIA_PLAN_IDS: tuple[str, ...] = (
    PLAN_SECRETARIA_BASICO,
    PLAN_SECRETARIA_ANUAL,
    PLAN_COMPLETE_CLINIC_COMBO,
)

#: The PreCheck tier ladder, cheapest first. The ONE place that answers "which plans are
#: PreCheck tiers a tenant may swap between" — `services/billing.py::
#: upgrade_precheck_plan` validates its target against this, so adding a tier here is
#: what makes it swappable, and the frontend's own ladder mirrors it
#: (brain-frontend `_lib/pricing.ts`).
#: Deliberately EXCLUDES PLAN_COMPLETE_CLINIC_COMBO: the combo is PreCheck-ENABLED
#: (precheck=True, carrying the Basic quota) but is not a PreCheck TIER — letting a
#: combo tenant "swap" into a PreCheck-only plan would silently drop their secretarIA.
PRECHECK_TIER_PLAN_IDS: tuple[str, ...] = (
    PLAN_PRECHECK_START,
    PLAN_PRECHECK_BASIC,
    PLAN_PRECHECK_ADVANCED,
)

#: STRIPE_PRICE_MAP key for the avulso PreCheck consultation's one-off Stripe Price —
#: PER UNIT (standard pricing, one consultation), charged as `quantity x unit price` on a
#: `mode=payment` Checkout Session (services/billing.py::
#: create_precheck_topup_checkout_session). NOT a plan or add-on id: it never appears in
#: `PLAN_IDS`/`ADDON_IDS`/`ASSIGNABLE_PLAN_IDS`, exactly like billing.py's
#: `{plan_id}_metered_*` companion-price keys — `_parse_price_map` there is taught to
#: accept it explicitly.
PRECHECK_TOPUP_PRICE_KEY = "precheck_topup"

#: Plan strings written before a catalog change, resolved to their current catalog plan
#: so already-provisioned rows (e.g. the seeded demo clinic's "brain-completo") keep
#: their add-on semantics without a data migration. "secretaria_ferro" covers the
#: 2026-07-22 tier-ladder retirement (ferro/bronze_1/bronze_2 -> one fully-metered
#: PLAN_SECRETARIA_BASICO) — ferro's pricing model (no flat/anchor price, metered
#: companions) carries forward unchanged under the new id, so the alias is safe.
#: bronze_1's flat-fee shape does NOT carry forward (retired outright — confirmed no
#: live subscribers to preserve) and is deliberately NOT aliased. "precheck" covers the
#: 2026-08-01 PreCheck-billing split (one PLAN_PRECHECK -> PLAN_PRECHECK_BASIC/ADVANCED):
#: every already-seeded/demo "precheck" row keeps working, resolving to the Basic tier.
LEGACY_PLAN_ALIASES: dict[str, str] = {
    "brain-completo": PLAN_COMPLETE_CLINIC_COMBO,
    "secretaria_ferro": PLAN_SECRETARIA_BASICO,
    "precheck": PLAN_PRECHECK_BASIC,
}


@dataclass(frozen=True)
class AddonDef:
    """One purchasable add-on: an `entitlements.addons` flag + the limits it grants.

    `limit_grants` are ADDITIVE deltas applied on top of the plan's base limits when the
    add-on is active (per unit; Stripe item quantities scale them in the billing round).
    `stripe_price_id` is a placeholder until the billing round wires real prices.
    """

    id: str
    name: str
    description: str
    limit_grants: dict[str, int] = field(default_factory=dict)
    stripe_price_id: str | None = None  # TODO(billing round): real Stripe price id
    #: False = retired from sale: the id stays in the `entitlements.addons` keyset (row
    #: shape and consumers stay stable, and a Stripe price already on a live subscription
    #: still reverse-maps), but no checkout, signup or add-on update may sell it again.
    sellable: bool = True


@dataclass(frozen=True)
class PlanDef:
    """One sellable plan: products it enables, its secretarIA tier, implied add-ons.

    `included_addons` are add-ons the plan turns ON by itself (the combo models its
    bundled add-ons here — a combo is a plan that implies add-ons, not loose items).
    `available=False` marks a reserved slot that cannot be assigned yet.
    `discount_pct` is commercial metadata (the real discounted price lives in Stripe).
    """

    id: str
    name: str
    precheck: bool
    secretaria: bool
    secretaria_tier: str | None
    included_addons: tuple[str, ...] = ()
    base_limits: dict[str, int] = field(default_factory=dict)
    available: bool = True
    discount_pct: int = 0
    stripe_price_id: str | None = None  # TODO(billing round): real Stripe price id
    #: Billing cadence of the plan's subscription (TASK-115: monthly vs yearly offers).
    interval: Literal["month", "year"] = "month"


ADDONS: dict[str, AddonDef] = {
    a.id: a
    for a in (
        AddonDef(
            id=ADDON_REACTIVATION_PACK,
            name="Reactivation Pack",
            description=(
                "Proactive reactivation of inactive patients via HSM templates outside "
                "the 24h window. (24h/1h appointment reminders are a core capability on "
                "every plan, billed per-send via the reminders Stripe meter — not part "
                "of this add-on.)"
            ),
            limit_grants={LIMIT_HSM_PROACTIVE: 200},
        ),
        AddonDef(
            id=ADDON_VERIFIED_IDENTITY,
            name="Verified Identity",
            description="Meta Verified for Business on the clinic's WhatsApp number.",
        ),
        AddonDef(
            id=ADDON_MULTI_PROFESSIONAL,
            name="Multi-professional",
            description=(
                "More than one doctor/dentist on the same calendar; grants one extra "
                "professional per unit purchased."
            ),
            limit_grants={LIMIT_PROFESSIONALS: 1},
        ),
        AddonDef(
            id=ADDON_MULTI_UNIT,
            name="Multi-unit",
            description="Clinics with branches; grants one extra unit per unit purchased.",
            limit_grants={LIMIT_UNITS: 1},
        ),
        AddonDef(
            id=ADDON_EHR,
            name="EHR integration",
            description=(
                "Electronic health record integration (iClinic, Doctoralia, Memed, Conexa)."
            ),
        ),
        AddonDef(
            id=ADDON_PIX_DEPOSIT,
            name="Pix deposit",
            description=(
                "RETIRED from sale (2026-10-28): the appointment deposit (sinal) is a "
                "core secretarIA capability, gated only by the clinic's own payment "
                "settings — not by this flag."
            ),
            # Retired 2026-10-28 (owner's decision): secretarIA stopped reading this flag
            # (secretarIA docs/CHECKPOINT_sinal_padrao.md). Kept in ADDON_IDS so rows and
            # the secretarIA entitlements client keep the same keyset, and so a Stripe
            # price already on a subscription still reverse-maps in the webhook.
            sellable=False,
        ),
        AddonDef(
            id=ADDON_ANALYTICS_BI,
            name="Analytics / BI",
            description="BI dashboard of the secretary's operation.",
        ),
        AddonDef(
            id=ADDON_ANALYTICS_BI_ADVANCED,
            name="Advanced Dashboard",
            description=(
                "Advanced BI dashboard: per-professional and per-source booking "
                "breakdowns plus longer-range trends, layered on top of the basic "
                "Analytics/BI summary. Fixed price per clinic (no per-professional "
                "scaling)."
            ),
            # Intentionally NO limit_grants: a fixed-value, fixed-cost add-on that bills
            # as one flat Stripe line item — nothing to scale per unit.
        ),
        AddonDef(
            id=ADDON_HUMAN_BACKUP_24_7,
            name="Human backup 24/7",
            description="Human fallback support outside business hours.",
        ),
    )
}

#: The formal `entitlements.addons` keyset. Every materialized row carries ALL of these.
ADDON_IDS: frozenset[str] = frozenset(ADDONS)

#: Add-ons that may still be SOLD (checkout, signup, add-on update, checkout-config).
SELLABLE_ADDON_IDS: frozenset[str] = frozenset(a.id for a in ADDONS.values() if a.sellable)

# PreCheck billing round (2026-08-01): these two quotas are read from Settings ONCE, at
# catalog import time, rather than hardcoded like every other base_limit in this module.
# Deliberate, spec-mandated deviation from "the catalog is all hardcoded": the PreCheck
# consultation quota is a commercial knob operators may need to retune (a promo, a
# temporary bump for one plan) WITHOUT a code deploy — an env var change + process
# restart is enough (get_settings() is lru_cached, so this module only ever reads them
# once per process). Every OTHER plan/add-on limit in this file stays a literal
# precisely because it should NOT be tunable without a reviewed code change.
_PRECHECK_START_QUOTA = get_settings().PRECHECK_START_CONSULTATIONS_PER_MONTH
_PRECHECK_BASIC_QUOTA = get_settings().PRECHECK_BASIC_CONSULTATIONS_PER_MONTH
_PRECHECK_ADVANCED_QUOTA = get_settings().PRECHECK_ADVANCED_CONSULTATIONS_PER_MONTH

PLANS: dict[str, PlanDef] = {
    p.id: p
    for p in (
        PlanDef(
            id=PLAN_FREE,
            name="Free",
            precheck=False,
            secretaria=False,
            secretaria_tier=None,
        ),
        PlanDef(
            id=PLAN_PRECHECK_START,
            name="PreCheck Start",
            precheck=True,
            secretaria=False,
            secretaria_tier=None,
            base_limits={LIMIT_PRECHECK_CONSULTATIONS: _PRECHECK_START_QUOTA},
        ),
        PlanDef(
            id=PLAN_PRECHECK_BASIC,
            name="PreCheck Basic",
            precheck=True,
            secretaria=False,
            secretaria_tier=None,
            base_limits={LIMIT_PRECHECK_CONSULTATIONS: _PRECHECK_BASIC_QUOTA},
        ),
        PlanDef(
            id=PLAN_PRECHECK_ADVANCED,
            name="PreCheck Advanced",
            precheck=True,
            secretaria=False,
            secretaria_tier=None,
            base_limits={LIMIT_PRECHECK_CONSULTATIONS: _PRECHECK_ADVANCED_QUOTA},
        ),
        PlanDef(
            id=PLAN_SECRETARIA_BASICO,
            name="secretarIA Mensal",
            precheck=False,
            secretaria=True,
            secretaria_tier=TIER_BASICO,
            # Monthly offer. Historically fully metered with NO flat/anchor price (three
            # companion Stripe Meters: active professionals, billable patients, reminders
            # outside the 24h window); TASK-115 moves the commercial model to
            # per-appointment metering (LIMIT_BOOKED_APPOINTMENTS) — see the Plan 2 spec.
            # Replaces the old ferro/bronze_1/bronze_2 tier ladder (2026-07-22);
            # analytics_bi_advanced is an optional
            # flat add-on layered on top, not a separate tier (the sinal/Pix
            # deposit is core since 2026-10-28, no longer sold).
            base_limits={LIMIT_PROFESSIONALS: 1, LIMIT_UNITS: 1, LIMIT_MESSAGES: 400},
        ),
        PlanDef(
            id=PLAN_SECRETARIA_ANUAL,
            name="secretarIA Anual",
            precheck=False,
            secretaria=True,
            secretaria_tier=TIER_BASICO,
            # Same capabilities and limits as the monthly plan; only the billing cadence
            # (yearly) and the Stripe prices differ (TASK-115).
            base_limits={LIMIT_PROFESSIONALS: 1, LIMIT_UNITS: 1, LIMIT_MESSAGES: 400},
            interval="year",
        ),
        PlanDef(
            id=PLAN_COMPLETE_CLINIC_COMBO,
            name="PreCheck + secretarIA",
            precheck=True,
            secretaria=True,
            secretaria_tier=TIER_BASICO,
            included_addons=(ADDON_REACTIVATION_PACK, ADDON_VERIFIED_IDENTITY),
            # The bundle carries PreCheck's BASIC quota (TASK-115 decision D6; it used to
            # be Advanced). Leaving this at the implicit 0 would mean an unenforced
            # (unlimited) PreCheck side. LIMIT_PRECHECK_CONSULTATIONS is 0 (unenforced) on
            # every OTHER plan that doesn't grant it explicitly.
            base_limits={
                LIMIT_PROFESSIONALS: 1,
                LIMIT_UNITS: 1,
                LIMIT_MESSAGES: 400,
                LIMIT_PRECHECK_CONSULTATIONS: _PRECHECK_BASIC_QUOTA,
            },
            # ~15% off the sum of the parts; the actual discounted amount lives on the
            # Stripe price (billing round), this is display/derivation metadata only.
            discount_pct=15,
        ),
    )
}

PLAN_IDS: frozenset[str] = frozenset(PLANS)

#: Plan ids an admin (or, later, a checkout) may assign — excludes reserved slots.
ASSIGNABLE_PLAN_IDS: frozenset[str] = frozenset(p.id for p in PLANS.values() if p.available)


def get_plan(plan_id: str | None) -> PlanDef | None:
    """Resolve a plan id (or legacy alias) to its definition; None when unknown.

    Unknown plans resolve to None so runtime gates fail CLOSED (no tier, no implied
    add-ons) instead of crashing on a stale row.
    """
    if plan_id is None:
        return None
    return PLANS.get(LEGACY_PLAN_ALIASES.get(plan_id, plan_id))


def get_addon(addon_id: str) -> AddonDef | None:
    """Resolve an add-on id to its definition; None when unknown."""
    return ADDONS.get(addon_id)


def tier_rank(tier: str | None) -> int:
    """Position of a tier in the cumulative order; -1 for None/unknown (ranks below all)."""
    try:
        return SECRETARIA_TIERS.index(tier) if tier is not None else -1
    except ValueError:
        return -1


def plan_tier(plan_id: str | None) -> str | None:
    """The secretarIA tier a plan grants (None for unknown plans / plans without one)."""
    plan = get_plan(plan_id)
    return plan.secretaria_tier if plan is not None else None


def default_addons(plan_id: str | None) -> dict[str, bool]:
    """The full, formalized `addons` object for a plan: every add-on id, plan-implied ON.

    Materialized rows always carry the complete keyset so consumers never need
    `.get(key, False)` guesswork about missing keys.
    """
    plan = get_plan(plan_id)
    included = set(plan.included_addons) if plan is not None else set()
    return {addon_id: addon_id in included for addon_id in ADDONS}


def compute_limits(plan_id: str | None, addons: dict[str, bool] | None = None) -> dict[str, int]:
    """The effective `limits` object: plan base limits + additive grants of active add-ons.

    Always emits the complete `LIMIT_KEYS` set (absent = 0) so the row shape is stable.
    Add-on grants are additive per unit; Stripe item quantities will scale them in the
    billing round.
    """
    plan = get_plan(plan_id)
    limits = {key: 0 for key in sorted(LIMIT_KEYS)}
    if plan is not None:
        limits.update(plan.base_limits)
    for addon_id, active in (addons or {}).items():
        addon = ADDONS.get(addon_id)
        if active and addon is not None:
            for key, grant in addon.limit_grants.items():
                limits[key] = limits.get(key, 0) + grant
    return limits


def compute_entitlement_state(
    plan_id: str,
    addon_overrides: dict[str, bool] | None = None,
) -> dict:
    """Materialize the full entitlement state a plan (+ optional add-on choices) implies.

    The one derivation both write paths share: admin PATCH uses it today, the Stripe
    webhook recompute will use it in the billing round. Returns the column values to
    write: `precheck_enabled`, `secretaria_enabled`, `addons` (full keyset, plan-implied
    add-ons ON, overrides applied on top) and `limits` (recomputed from the result).
    Raises `ValueError` for a plan id that is not in the catalog.
    """
    plan = get_plan(plan_id)
    if plan is None:
        raise ValueError(f"unknown_plan:{plan_id}")
    addons = default_addons(plan.id)
    for addon_id, active in (addon_overrides or {}).items():
        if addon_id in addons:
            addons[addon_id] = bool(active)
    return {
        "precheck_enabled": plan.precheck,
        "secretaria_enabled": plan.secretaria,
        "addons": addons,
        "limits": compute_limits(plan.id, addons),
    }


# --- Per-family composition (TASK C, docs/CHECKPOINT_billing_add_product.md) ----------------

#: The two product families an entitlement row can carry. `manual_products` and the
#: subscription derivation both speak these ids.
FAMILY_PRECHECK = "precheck"
FAMILY_SECRETARIA = "secretaria"


def compose_entitlement_state(
    secretaria_plan: str | None,
    precheck_plan: str | None,
    addon_overrides: dict[str, bool] | None = None,
) -> dict:
    """The full entitlement state for a clinic described PER PRODUCT FAMILY.

    `secretaria_plan` is a plan with `secretaria=True` (`secretaria_basico`, `secretaria_anual` or
    the combo) or None; `precheck_plan` is a PreCheck TIER (`PRECHECK_TIER_PLAN_IDS`) or None.
    A plan in the wrong slot raises `ValueError` (the combo is never a tier — see
    PRECHECK_TIER_PLAN_IDS).

    Returned keys are the entitlement columns to write:
    - `plan`: the ANCHOR — the secretarIA plan when there is one, else the PreCheck tier, else
      `free` (the rule documented on `Entitlement.plan`);
    - `precheck_plan`: the tier, only when the anchor is a secretarIA plan WITHOUT PreCheck
      (otherwise PreCheck comes from `plan` itself: PreCheck-only or the combo — and a tier
      handed together with the combo is ignored, the combo wins);
    - `precheck_enabled` / `secretaria_enabled`, `addons` (anchor-implied + overrides on top),
      `limits` (anchor's, plus the tier's consultation quota for a dual row).

    A pure function of its arguments: idempotent, one derivation for every writer.
    """
    sec_def = get_plan(secretaria_plan) if secretaria_plan else None
    pre_def = get_plan(precheck_plan) if precheck_plan else None
    if secretaria_plan and (sec_def is None or not sec_def.secretaria):
        raise ValueError(f"not_a_secretaria_plan:{secretaria_plan}")
    if precheck_plan and (pre_def is None or pre_def.id not in PRECHECK_TIER_PLAN_IDS):
        raise ValueError(f"not_a_precheck_tier:{precheck_plan}")

    anchor = sec_def.id if sec_def else (pre_def.id if pre_def else PLAN_FREE)
    precheck_enabled = pre_def is not None or bool(sec_def and sec_def.precheck)
    tier_column = (
        pre_def.id
        if (sec_def is not None and not sec_def.precheck and pre_def is not None)
        else None
    )

    addons = default_addons(anchor)
    for addon_id, active in (addon_overrides or {}).items():
        if addon_id in addons:
            addons[addon_id] = bool(active)
    limits = compute_limits(anchor, addons)
    if tier_column is not None and pre_def is not None:
        limits[LIMIT_PRECHECK_CONSULTATIONS] = pre_def.base_limits.get(
            LIMIT_PRECHECK_CONSULTATIONS, 0
        )
    return {
        "plan": anchor,
        "precheck_plan": tier_column,
        "precheck_enabled": precheck_enabled,
        "secretaria_enabled": sec_def is not None,
        "addons": addons,
        "limits": limits,
    }


def secretaria_plan_of(ent) -> PlanDef | None:
    """The secretarIA plan a row is anchored on, or None (the anchor IS the secretarIA plan
    whenever the clinic has secretarIA). `ent` is duck-typed (`.plan`)."""
    plan = get_plan(getattr(ent, "plan", None))
    return plan if plan is not None and plan.secretaria else None


def precheck_plan_of(ent) -> PlanDef | None:
    """The PreCheck plan of a row, wherever it lives: the tier in `precheck_plan` (dual row),
    else `plan` itself when it carries PreCheck (PreCheck-only tier, or the combo), else None.

    The ONE reader for PreCheck quota / top-up / upgrade: `Entitlement.plan` alone answers
    "which secretarIA plan", not "which PreCheck plan", once a clinic has both. `ent` is
    duck-typed (`.plan`, `.precheck_plan`); None -> None.
    """
    if ent is None:
        return None
    tier = get_plan(getattr(ent, "precheck_plan", None))
    if tier is not None and tier.id in PRECHECK_TIER_PLAN_IDS:
        return tier
    plan = get_plan(getattr(ent, "plan", None))
    return plan if plan is not None and plan.precheck else None


def families_enabled(ent) -> list[str]:
    """The product families a row has switched ON (by its own flags), PreCheck first."""
    families: list[str] = []
    if getattr(ent, "precheck_enabled", False):
        families.append(FAMILY_PRECHECK)
    if getattr(ent, "secretaria_enabled", False):
        families.append(FAMILY_SECRETARIA)
    return families
