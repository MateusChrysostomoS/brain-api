"""Stripe billing service (stripe-billing-entitlements skill).

The three concerns stay separated:
- ENTITLEMENT: the local `entitlements` row — recomputed HERE (webhook apply path) via
  the same `catalog.compute_entitlement_state` the admin PATCH uses. Reads never call
  Stripe.
- BILLING: Stripe owns money. This module talks to it only from explicit user actions
  (create a Checkout Session — subscription, PreCheck top-up `payment`, or signup
  `setup`; open the Billing Portal; swap a PreCheck subscription's price) — async httpx,
  form-encoded, never in a read path.
- METERING: out of scope this round (`usage` stays a scaffold). PreCheck consultations
  are the one exception that is NOT metered even though they ARE counted: see
  services/precheck_billing.py — flat plan price + quota + one-off per-unit top-ups, no
  Stripe Meter involved at all.

Price ids live in `Settings.STRIPE_PRICE_MAP` (per-environment JSON: catalog id ->
Stripe price id) — the catalog declares WHAT is sellable, the environment declares the
Stripe price that charges for it. Nothing is hardcoded here.

The webhook apply functions are ALMOST pure local-DB writes: the event payload
(subscription items, status, period) is the input, and there is NO Stripe API call while
applying — with exactly TWO deliberate exceptions:
- `customer.subscription.trial_will_end` does a LIVE `GET /v1/subscriptions/{id}` verify
  (plus the `cancel_at` POST it may schedule) because the local row can lag Stripe (§13.6);
- `checkout.session.completed` for a COLD SIGNUP now CREATES the subscription itself
  (`_apply_signup_intent_checkout` -> `_create_subscription_for_signup`: a
  `GET /v1/setup_intents/{id}` + a `POST /v1/subscriptions`), because the signup Checkout
  Session is `mode=setup` (card capture only, no Stripe-authored trial banner) and the
  real subscription is therefore ours to create server-side. It is guarded against ever
  minting a SECOND subscription for one signup intent by, in order: the
  `processed_stripe_events` dedup row, an `intent.status == "completed"` check made BEFORE
  any Stripe call (an already-activated intent reuses `intent.stripe_subscription_id`),
  and only then a DETERMINISTIC `Idempotency-Key` (`signup-sub-{intent_id}`) covering the
  residual window where our own crash between the Stripe call and the local commit rolls
  the dedup row back with everything else. The key is LAST on that list on purpose:
  Stripe expires idempotency keys after ~24h but redelivers a failing webhook for ~3 days.
Both exceptions run their network calls BEFORE any local write, so a Stripe failure
raises out of the handler with nothing half-committed and Stripe simply redelivers.
The webhook route verifies the signature (pure HMAC) and dedupes on `event.id`
(`processed_stripe_events`, same transaction as the mutation). brain-api deliberately
has no Redis/arq (CONTRACTS.md §5), so the apply runs in-request — acceptable because
it is a handful of local writes plus (signup only) two Stripe calls, not heavy work; the
skill's "enqueue" guidance targets recomputes that call out.

Cold-signup checkouts (services/signup.py) ride the SAME `checkout.session.completed`
event and carry the SIGNUP INTENT id (never a tenant id) in `metadata`/
`client_reference_id`: `apply_stripe_event` recognizes them by
`metadata.kind == "signup_intent"` and routes to `services.signup.
provision_tenant_from_intent` INSTEAD of the tenant-linking logic below (which would
otherwise misread the intent id riding `client_reference_id` as a tenant id). That path
ACTIVATES the inert entitlement `services.signup.register_signup` already created at the
buyer's first card — it no longer creates the tenant/user. Every other event — including
an "existing_tenant" checkout — is completely unaffected.
"""

import hashlib
import hmac
import json
import re
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from functools import lru_cache
from typing import Any, NoReturn
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import HTTPException, status
from jose import JWTError, jwt
from jose.exceptions import ExpiredSignatureError
from sqlalchemy import case, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.billing_exclusion import is_billing_excluded
from brain_api.core.logging import get_logger
from brain_api.models import (
    Entitlement,
    PrecheckTopupCredit,
    ProcessedStripeEvent,
    SignupIntent,
    SignupTrialClaim,
    StripeSubscriptionEventOrder,
    Tenant,
)
from brain_api.services import catalog, inbound_leads, precheck_billing
from brain_api.services.payment_state import payment_state_for

logger = get_logger(__name__)

# Stripe subscription statuses -> our entitlement statuses. Anything unknown or
# not-yet-paid (incomplete / incomplete_expired / paused) maps to "inactive" so gates fail
# closed. `unpaid` (Stripe gave up retrying a subscription that WAS paying) keeps its own
# value since TASK-093 (owner, 2026-11-24) so the clinic reads `overdue`, not "never paid"
# (services/payment_state.py). It is NOT live: the gates stay closed and the flags go off
# exactly as they did under "inactive".
_STATUS_MAP = {
    "active": "active",
    "trialing": "trialing",
    "past_due": "past_due",
    "canceled": "canceled",
    "unpaid": "unpaid",
}


# --- Price map (catalog id <-> Stripe price id) -----------------------------


#: Suffix of a secretarIA plan's ONE metered companion price (TASK-115): every secretarIA
#: plan (`catalog.PlanDef.secretaria`: monthly, yearly, combo) is sold as ONE flat price
#: (`{plan_id}`) + ONE per-booked-appointment metered price
#: (`{plan_id}_metered_appointments`). Not a catalog id of its own — a synthetic
#: STRIPE_PRICE_MAP key recognized by `_parse_price_map`, `metered_appointments_price_for`
#: and `_families_from_subscription`'s reverse lookup (plan evidence).
METERED_APPOINTMENTS_SUFFIX = "_metered_appointments"

#: LEGACY metered companions of the superseded fully-metered secretaria_basico model
#: (CONTRACT_onboarding_v1.md §9, one per Stripe Meter: patients, professionals, reminders
#: sent outside the 24h window). Still PARSEABLE and reverse-mappable so an OLD subscription
#: carrying them is still recognised as secretaria_basico, but NEVER attached to a new
#: subscription (`_selection_price_items`) and never a substitute for the flat price.
METERED_PATIENTS_SUFFIX = "_metered_patients"
METERED_PROFESSIONALS_SUFFIX = "_metered_professionals"
METERED_REMINDERS_SUFFIX = "_metered_reminders"
LEGACY_METERED_SUFFIXES: tuple[str, ...] = (
    METERED_PATIENTS_SUFFIX,
    METERED_PROFESSIONALS_SUFFIX,
    METERED_REMINDERS_SUFFIX,
)

#: Every companion suffix that is plan evidence on a subscription item: the current one
#: first, then the legacy ones.
_PLAN_EVIDENCE_SUFFIXES: tuple[str, ...] = (METERED_APPOINTMENTS_SUFFIX, *LEGACY_METERED_SUFFIXES)

#: SUPERSEDED single-companion convention (pre-fully-metered model, one companion price
#: per plan). Still ACCEPTED by `_parse_price_map` — recognized-but-unused — so a
#: deployed STRIPE_PRICE_MAP not yet migrated off it cannot blow up every billing call
#: (the parser raises loudly on unknown ids); no code path reads it anymore.
METERED_SUFFIX = "_metered"


@lru_cache(maxsize=8)
def _parse_price_map(raw: str) -> dict[str, str]:
    """Parse STRIPE_PRICE_MAP (keyed by the raw string so a settings monkeypatch in
    tests gets its own cache slot). Keys are normalized through the catalog's
    LEGACY_PLAN_ALIASES (the deployed map may still say "secretaria_ferro" for what the
    catalog now calls secretaria_basico, or bare "precheck" for what it now calls
    precheck_basic), then unknown catalog ids are rejected loudly at parse time — a
    typo'd map must not silently unsell a product. `{plan_id}_metered_appointments` keys
    (e.g. "secretaria_anual_metered_appointments") are ALSO accepted: a secretarIA plan's
    per-appointment metered price (TASK-115), not a catalog id of its own. The LEGACY
    `{plan_id}_metered_patients` / `_metered_professionals` / `_metered_reminders` keys
    (`LEGACY_METERED_SUFFIXES`) stay accepted so old subscriptions remain recognised. The
    SUPERSEDED single-companion `{plan_id}_metered` key is ALSO accepted, purely for
    graceful degradation (recognized-but-unused — see METERED_SUFFIX) so a deployed map
    not yet cleaned up doesn't break every billing call. `catalog.PRECHECK_TOPUP_PRICE_KEY`
    ("precheck_topup") is ALSO accepted: the avulso PreCheck consultation's one-off
    PER-UNIT Price, not a plan/add-on id either (precheck-billing round).
    """
    try:
        mapping = json.loads(raw or "{}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"STRIPE_PRICE_MAP is not valid JSON: {exc}") from exc
    normalized = {
        catalog.LEGACY_PLAN_ALIASES.get(str(k), str(k)): str(v) for k, v in mapping.items()
    }
    known = catalog.PLAN_IDS | catalog.ADDON_IDS | {catalog.PRECHECK_TOPUP_PRICE_KEY}
    metered_known = {
        f"{plan_id}{suffix}"
        for plan_id in catalog.PLAN_IDS
        for suffix in (*_PLAN_EVIDENCE_SUFFIXES, METERED_SUFFIX)
    }
    unknown = set(normalized) - known - metered_known
    if unknown:
        raise ValueError(f"STRIPE_PRICE_MAP has unknown catalog ids: {sorted(unknown)}")
    # TASK-115 security m2: a per-appointment metered price must be unique in the map, or the
    # reverse lookup could read a flat/other item as "metered" (or the reverse). Only the NEW
    # `*_metered_appointments` keys are checked: duplicates among older keys stay accepted so
    # a deployed map does not start failing. The error names the KEYS, never the price id.
    for key, price in normalized.items():
        if not key.endswith(METERED_APPOINTMENTS_SUFFIX):
            continue
        clashing = sorted(k for k, v in normalized.items() if v == price and k != key)
        if clashing:
            raise ValueError(
                f"STRIPE_PRICE_MAP reuses the price of {key} under other keys: {clashing}"
            )
    return normalized


def price_id_for(catalog_id: str) -> str | None:
    """The Stripe price id selling a catalog plan/add-on (or a metered companion key such as
    `{plan_id}_metered_appointments`) in THIS environment."""
    return _parse_price_map(get_settings().STRIPE_PRICE_MAP).get(catalog_id)


def metered_appointments_price_for(plan_id: str) -> str | None:
    """The per-booked-appointment metered Stripe price of a secretarIA plan in THIS
    environment (`{plan_id}_metered_appointments`), or None when not configured."""
    return price_id_for(f"{plan_id}{METERED_APPOINTMENTS_SUFFIX}")


def catalog_id_for_price(price_id: str) -> str | None:
    """Reverse lookup: which catalog id a Stripe price id sells (webhook recompute)."""
    for cid, pid in _parse_price_map(get_settings().STRIPE_PRICE_MAP).items():
        if pid == price_id:
            return cid
    return None


# --- Stripe API calls (checkout + portal only; NEVER in a read path) --------


#: Stripe object ids and e-mail addresses masked out of a LOGGED Stripe error message
#: (TASK-115 security m1): Stripe echoes customer/price/subscription ids and e-mails in its
#: `error.message`. Only the log line is redacted; `StripeApiError.message` keeps the raw text
#: (callers match on it, e.g. the meter's duplicate-identifier check).
_STRIPE_ID_RE = re.compile(r"\b(?:cus|price|sub|pm|seti|cs|si|in|pi)_[A-Za-z0-9_]+")
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")


def redact_stripe_message(message: str | None) -> str | None:
    """`message` with Stripe ids (`cus_…`, `price_…`, `sub_…`, …) and e-mails masked."""
    if message is None:
        return None
    masked = _EMAIL_RE.sub("[email]", message)
    return _STRIPE_ID_RE.sub(lambda m: f"{m.group(0).split('_', 1)[0]}_[redacted]", masked)


def _loggable(fields: dict[str, str | None]) -> dict[str, str | None]:
    """`_stripe_error_fields` output safe for a log line (message redacted)."""
    return {**fields, "error_message": redact_stripe_message(fields.get("error_message"))}


def _stripe_error_fields(resp: httpx.Response) -> dict[str, str | None]:
    """Stripe's own `error.code` / `error.message` off a failed response, for the WARNING
    log in `_stripe_post`/`_stripe_get`.

    Neither field carries a secret (they name the offending PARAMETER and why Stripe
    refused it — e.g. `parameter_unknown` / "Received unknown parameter:
    phone_number_collection"), and they are precisely what turns a blind
    `stripe_api_error upstream_status=400` into an actionable line: the two
    already-fixed setup-mode bugs (missing `currency`, rejected
    `phone_number_collection`) were only found by probing the live API by hand because
    these fields were being thrown away. Parsed DEFENSIVELY — an error body is not
    guaranteed to be JSON (a gateway/HTML 502 is not), and logging must never be the
    thing that raises. The request payload is deliberately NOT logged.
    """
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - any parse failure just means "no fields to log"
        return {"error_code": None, "error_message": None}
    error = body.get("error") if isinstance(body, dict) else None
    if not isinstance(error, dict):
        return {"error_code": None, "error_message": None}
    code = error.get("code") or error.get("type")
    message = error.get("message")
    return {
        "error_code": str(code) if code is not None else None,
        "error_message": str(message) if message is not None else None,
    }


#: Fallback for `_stripe_headers` when a settings stand-in (test `SimpleNamespace`) lacks
#: `STRIPE_API_VERSION`; the real default lives on `config.Settings.STRIPE_API_VERSION`.
_DEFAULT_STRIPE_API_VERSION = "2025-07-30.basil"


def _stripe_headers(idempotency_key: str | None) -> dict[str, str]:
    """Headers of EVERY Stripe request (TASK-115): the pinned `Stripe-Version`, plus
    `Idempotency-Key` when the caller passes one. Pinning the version means the request
    and response shapes never drift with the account's default API version."""
    version = getattr(get_settings(), "STRIPE_API_VERSION", None) or _DEFAULT_STRIPE_API_VERSION
    headers = {"Stripe-Version": str(version)}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


#: Merged into every `POST /v1/subscriptions` form (signup create, onboarding restart, the
#: yearly setup-mode flow): new subscriptions use Stripe's flexible billing mode (TASK-115,
#: API `2025-07-30.basil`), which allows mixed-interval items and item-level periods. On a
#: subscription-mode Checkout Session the same switch is nested under `subscription_data`.
FLEXIBLE_BILLING_MODE: dict[str, str] = {"billing_mode[type]": "flexible"}

# A subscription we create server-side can be left `incomplete` and paid on Stripe's hosted
# invoice page: keep the card that paid, or every later invoice goes to the declined one.
SAVE_PAYING_CARD = {"payment_settings[save_default_payment_method]": "on_subscription"}


async def _stripe_post(
    path: str, data: dict[str, str], *, idempotency_key: str | None = None
) -> dict[str, Any]:
    """Form-encoded POST to the Stripe API. 503 when unconfigured, 502 on failure.

    Stripe's error `code`/`message` are logged at WARNING (`_stripe_error_fields`) without
    the request payload; the secret key is only ever in the auth tuple, never logged.

    `idempotency_key` (optional, off by default for every existing caller) is sent as
    Stripe's `Idempotency-Key` header: replaying a POST with the SAME key returns the
    ORIGINAL object instead of creating a second one. Used by the cold-signup
    subscription create (`_create_subscription_for_signup`), whose webhook handler can
    legitimately run more than once for one signup intent.
    """
    settings = get_settings()
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "billing_not_configured")
    headers = _stripe_headers(idempotency_key)
    try:
        async with httpx.AsyncClient(
            base_url=settings.STRIPE_API_BASE, timeout=settings.STRIPE_TIMEOUT_SECONDS
        ) as client:
            resp = await client.post(
                path, data=data, auth=(settings.STRIPE_SECRET_KEY, ""), headers=headers
            )
    except httpx.RequestError as exc:
        logger.warning("stripe_unreachable", path=path)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stripe_unavailable") from exc
    if resp.status_code >= 400:
        logger.warning(
            "stripe_api_error",
            path=path,
            upstream_status=resp.status_code,
            **_loggable(_stripe_error_fields(resp)),
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stripe_error")
    return resp.json()


async def _stripe_get(path: str, *, missing_ok: bool = False) -> dict[str, Any]:
    """GET counterpart of `_stripe_post` (same 503/502 error mapping). Reads of Stripe's
    own state, deliberately rare — every other Stripe touchpoint in this module is a POST
    (checkout, portal, cancel scheduling, charge hardening). Two callers:
    - the `customer.subscription.trial_will_end` handler's live-subscription verification
      (§13.6), justified because the local `entitlements` row can lag behind what Stripe
      actually did (see the handler's own comments);
    - `_create_subscription_for_signup`, which reads the completed SetupIntent to learn
      which saved card to bill (the cold-signup Checkout Session is `mode=setup`, so the
      card id exists only on Stripe's side).
    `api/onboarding.py`'s test-window restart also calls it directly (payment methods +
    live subscription).

    `missing_ok`: a 404 returns `{}` instead of raising.
    """
    settings = get_settings()
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "billing_not_configured")
    try:
        async with httpx.AsyncClient(
            base_url=settings.STRIPE_API_BASE, timeout=settings.STRIPE_TIMEOUT_SECONDS
        ) as client:
            resp = await client.get(
                path, auth=(settings.STRIPE_SECRET_KEY, ""), headers=_stripe_headers(None)
            )
    except httpx.RequestError as exc:
        logger.warning("stripe_unreachable", path=path)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stripe_unavailable") from exc
    if missing_ok and resp.status_code == 404:
        return {}
    if resp.status_code >= 400:
        logger.warning(
            "stripe_api_error",
            path=path,
            upstream_status=resp.status_code,
            **_loggable(_stripe_error_fields(resp)),
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stripe_error")
    return resp.json()


async def _stripe_delete(path: str) -> dict[str, Any]:
    """DELETE counterpart of `_stripe_get` (same 503/502 error mapping). Only used to cancel
    a duplicate subscription (`_cancel_if_duplicate_checkout`)."""
    settings = get_settings()
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "billing_not_configured")
    try:
        async with httpx.AsyncClient(
            base_url=settings.STRIPE_API_BASE, timeout=settings.STRIPE_TIMEOUT_SECONDS
        ) as client:
            resp = await client.delete(
                path, auth=(settings.STRIPE_SECRET_KEY, ""), headers=_stripe_headers(None)
            )
    except httpx.RequestError as exc:
        logger.warning("stripe_unreachable", path=path)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stripe_unavailable") from exc
    if resp.status_code >= 400:
        logger.warning(
            "stripe_api_error",
            path=path,
            upstream_status=resp.status_code,
            **_loggable(_stripe_error_fields(resp)),
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stripe_error")
    return resp.json()


class StripeApiError(Exception):
    """A Stripe API refusal that KEEPS Stripe's own error fields (HTTP status, `error.code`,
    `error.type`, `error.message`) so the caller can tell a declined card from a config bug.

    `_stripe_post` flattens every failure into `502 stripe_error`; the `add-product` flow needs
    more (402 card declined, 3DS, no payment method, idempotency key in use). Neither the
    request payload nor the secret key ever travels in this exception.
    """

    def __init__(
        self, status_code: int, code: str | None, error_type: str | None, message: str | None
    ) -> None:
        super().__init__(f"stripe_api_error:{status_code}:{code}")
        self.status_code = status_code
        self.code = code
        self.error_type = error_type
        self.message = message


def _stripe_error_type(resp: httpx.Response) -> str | None:
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001 - logging/classification must never be what raises
        return None
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict) and error.get("type") is not None:
        return str(error["type"])
    return None


async def _stripe_post_or_raise(
    path: str, data: dict[str, str], *, idempotency_key: str | None = None
) -> dict[str, Any]:
    """`_stripe_post` that raises `StripeApiError` (with Stripe's error fields) on a >= 400
    answer instead of a bare 502. Same 503 (unconfigured) / 502 (unreachable) mapping otherwise;
    the secret key is only ever in the auth tuple."""
    settings = get_settings()
    if not settings.STRIPE_SECRET_KEY:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "billing_not_configured")
    headers = _stripe_headers(idempotency_key)
    try:
        async with httpx.AsyncClient(
            base_url=settings.STRIPE_API_BASE, timeout=settings.STRIPE_TIMEOUT_SECONDS
        ) as client:
            resp = await client.post(
                path, data=data, auth=(settings.STRIPE_SECRET_KEY, ""), headers=headers
            )
    except httpx.RequestError as exc:
        logger.warning("stripe_unreachable", path=path)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stripe_unavailable") from exc
    if resp.status_code >= 400:
        fields = _stripe_error_fields(resp)
        logger.warning(
            "stripe_api_error", path=path, upstream_status=resp.status_code, **_loggable(fields)
        )
        raise StripeApiError(
            resp.status_code,
            fields["error_code"],
            _stripe_error_type(resp),
            fields["error_message"],
        )
    return resp.json()


#: Stripe error codes meaning "the bank wants the customer to authenticate" (3DS/SCA): the
#: update cannot complete server-side, the customer finishes it in the Billing Portal.
_ACTION_REQUIRED_CODES = frozenset(
    {
        "subscription_payment_intent_requires_action",
        "authentication_required",
        "payment_intent_authentication_failure",
    }
)


def classify_add_product_error(err: StripeApiError) -> tuple[int, str]:
    """Map a Stripe refusal of the subscription update to `(http_status, detail)`.

    The codes/messages below are what the Stripe docs describe and are pinned by tests with
    representative payloads; the REAL error code of each case is still to be observed in test
    mode (docs/CHECKPOINT_billing_add_product.md, proof steps 3-4) — anything unrecognized
    falls to `502 stripe_error`, never to a success.
    """
    if err.code in _ACTION_REQUIRED_CODES:
        return status.HTTP_409_CONFLICT, "payment_action_required"
    if err.status_code == status.HTTP_409_CONFLICT and err.code == "idempotency_key_in_use":
        return status.HTTP_409_CONFLICT, "add_product_in_progress"
    if err.error_type == "card_error" or err.status_code == status.HTTP_402_PAYMENT_REQUIRED:
        return status.HTTP_402_PAYMENT_REQUIRED, "payment_failed"
    message = (err.message or "").lower()
    if "no attached payment source" in message or "default payment method" in message:
        return status.HTTP_409_CONFLICT, "payment_method_required"
    return status.HTTP_502_BAD_GATEWAY, "stripe_error"


@dataclass(frozen=True)
class CheckoutSelection:
    """A validated purchase: one assignable plan + optional extra add-ons."""

    plan_id: str
    addon_ids: tuple[str, ...]


def validate_selection(plan_id: str, addon_ids: list[str] | None) -> CheckoutSelection:
    """Resolve + validate a purchase request against the catalog and the price map.

    422 for an unknown/unassignable plan or unknown add-on; 503 when a selected item
    has no Stripe price in this environment (sellable in the catalog but not wired).
    Add-ons the plan already implies are dropped (the combo already charges for them).

    Every plan needs its own flat price (`price_not_configured:{plan.id}`). A secretarIA plan
    (`plan.secretaria`: monthly, yearly, combo — TASK-115) ALSO needs its per-appointment
    metered price (`price_not_configured:{plan.id}_metered_appointments`): checking out
    without it would accrue booked appointments in our ledger that never get invoiced
    (silent under-billing). The legacy fully-metered waiver is gone — the old
    `_metered_patients|_professionals|_reminders` companions never stand in for the flat
    price. Add-ons each still require their own price.
    """
    plan = catalog.get_plan(plan_id)
    if plan is None or plan.id not in catalog.ASSIGNABLE_PLAN_IDS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"unknown_or_unassignable_plan:{plan_id}"
        )
    addons: list[str] = []
    for addon_id in addon_ids or []:
        if addon_id not in catalog.ADDON_IDS:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, f"unknown_addon:{addon_id}")
        if addon_id not in catalog.SELLABLE_ADDON_IDS:
            # Retired from sale (e.g. pix_deposit, core since 2026-10-28): dropped, not
            # refused, so a signup intent stored before the retirement still checks out.
            continue
        if addon_id not in plan.included_addons and addon_id not in addons:
            addons.append(addon_id)

    if price_id_for(plan.id) is None:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, f"price_not_configured:{plan.id}")
    if plan.secretaria and metered_appointments_price_for(plan.id) is None:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            f"price_not_configured:{plan.id}{METERED_APPOINTMENTS_SUFFIX}",
        )
    for addon_id in addons:
        if price_id_for(addon_id) is None:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE, f"price_not_configured:{addon_id}"
            )
    return CheckoutSelection(plan_id=plan.id, addon_ids=tuple(addons))


# --- Checkout guard: one subscription per tenant (TASK B; TASK C removes it) --------

#: Entitlement statuses (the VALUES of `_STATUS_MAP`) under which the subscription in
#: `Entitlement.stripe_subscription_id` is still alive in Stripe. `past_due` is included
#: on purpose although the TASK B spec names only active/trialing: Stripe keeps a
#: past_due subscription open and keeps retrying its invoice, so a second checkout there
#: is the same double subscription this guard exists to stop. `canceled`/`inactive` are
#: the resubscribe path and stay open.
LIVE_SUBSCRIPTION_STATUSES: frozenset[str] = frozenset({"active", "trialing", "past_due"})

#: The 409 `detail` the guard emits. brain-frontend's PlanCheckoutCta matches on it.
HAS_ACTIVE_SUBSCRIPTION = "has_active_subscription"

#: `metadata[kind]` of the setup-mode Checkout Session an EXISTING tenant opens for a
#: yearly plan (TASK-115); `apply_stripe_event` routes its completion to
#: `_apply_tenant_setup_checkout`.
EXISTING_TENANT_SETUP = "existing_tenant_setup"


def checkout_block_reason(ent: Entitlement | None) -> str | None:
    """Why a NEW subscription checkout must not be opened for this tenant, or None.

    One rule, permanent (spec C §5.14): a live subscription (`LIVE_SUBSCRIPTION_STATUSES`) is
    already linked. A second simultaneous subscription is never right — the clinic ADDS a
    product to the one it has (`add_product_to_subscription`) — and refusing it here, before
    any Stripe call, keeps an orphan second subscription from ever existing. A clinic whose
    only products are manual (courtesy/admin, no subscription) may check out: the webhook
    merges the new subscription's families with `manual_products`
    (`apply_subscription_state`). `canceled`/`inactive` is the resubscribe path.

    Pure: no I/O, so it runs BEFORE any Stripe request and is unit-tested directly.
    """
    if ent is None:
        return None
    if ent.stripe_subscription_id and ent.status in LIVE_SUBSCRIPTION_STATUSES:
        return HAS_ACTIVE_SUBSCRIPTION
    return None


def needs_server_side_subscription(selection: CheckoutSelection) -> bool:
    """True when the plan is not billed monthly (`PlanDef.interval != "month"`, i.e. the
    yearly plan — TASK-115). Its flat price and its monthly metered price have different
    intervals, which a subscription-mode Checkout Session cannot combine, so
    `create_checkout_session` opens a SETUP-mode session and the webhook creates the
    subscription in flexible billing mode (`_apply_tenant_setup_checkout`)."""
    plan = catalog.get_plan(selection.plan_id)
    return plan is not None and plan.interval != "month"


def _selection_catalog_ids(selection: CheckoutSelection) -> str:
    """`metadata[catalog_ids]` of a setup-mode checkout: the plan, then its add-ons."""
    return ",".join((selection.plan_id, *selection.addon_ids))


def _selection_price_items(selection: CheckoutSelection) -> list[tuple[str, str | None]]:
    """The ordered `(price_id, quantity)` list a validated selection implies — the ONE
    price-list builder shared by Checkout Session line items (`_append_checkout_line_items`)
    AND subscription-create items (`_append_subscription_items`, Task 2's test-window
    restart): same price/quantity shape, just a different Stripe form-key prefix
    (`line_items[i]` vs `items[i]`). `quantity` is `None` for a metered price — Stripe
    rejects a quantity field on those.

    Order (TASK-115): the plan's flat item, then each add-on, then — for a secretarIA plan
    only — the `{plan_id}_metered_appointments` companion (no quantity). The LEGACY
    `_metered_patients|_professionals|_reminders` companions are NEVER attached to a new
    subscription, even when still present in the price map. `validate_selection` already
    guaranteed every price here is configured.
    """
    items: list[tuple[str, str | None]] = []
    plan_price_id = price_id_for(selection.plan_id)
    if plan_price_id:
        items.append((plan_price_id, "1"))
    for addon_id in selection.addon_ids:
        items.append((price_id_for(addon_id) or "", "1"))
    plan = catalog.get_plan(selection.plan_id)
    if plan is not None and plan.secretaria:
        appointments_price_id = metered_appointments_price_for(plan.id)
        if appointments_price_id:
            items.append((appointments_price_id, None))
    return items


def _append_checkout_line_items(data: dict[str, str], selection: CheckoutSelection) -> None:
    """Populate `line_items[i][price]`/`[quantity]` for a validated selection, shared by
    BOTH checkout builders (this module's `create_checkout_session` and
    `services.signup.create_checkout_session_for_intent`). See `_selection_price_items`
    for the shape/ordering this projects into Checkout's form-key convention.
    """
    for index, (price_id, quantity) in enumerate(_selection_price_items(selection)):
        data[f"line_items[{index}][price]"] = price_id
        if quantity is not None:
            data[f"line_items[{index}][quantity]"] = quantity


def _append_subscription_selections(
    data: dict[str, str], selections: list[CheckoutSelection]
) -> None:
    """Populate `items[i][price]`/`[quantity]` for one or MORE validated selections (a dual
    clinic re-creates both products in one subscription) — the subscription-create counterpart
    of `_append_checkout_line_items` (Stripe's `POST /v1/subscriptions` uses `items[i]`, not
    `line_items[i]`). Same price/quantity shape as `_selection_price_items`, selections in the
    order given.
    """
    items = [item for selection in selections for item in _selection_price_items(selection)]
    for index, (price_id, quantity) in enumerate(items):
        data[f"items[{index}][price]"] = price_id
        if quantity is not None:
            data[f"items[{index}][quantity]"] = quantity


def _append_subscription_items(data: dict[str, str], selection: CheckoutSelection) -> None:
    """Single-selection form of `_append_subscription_selections` (the cold-signup webhook)."""
    _append_subscription_selections(data, [selection])


def paid_selections_for_entitlement(ent: Entitlement) -> list[CheckoutSelection]:
    """One `CheckoutSelection` per product family the clinic PAYS for, to re-create its
    subscription (`POST /doctor/onboarding/test-window/restart` after the old one was cancelled).

    Read from `plan` / `precheck_plan` (NOT the on/off flags: a cancelled subscription switches
    them off but keeps the plan bought) and skipping families in `manual_products` — a courtesy
    product must never start being billed by a re-creation. The combo is one selection (it
    carries both products). Active add-ons ride on the FIRST selection; `validate_selection`
    drops the ones the plan already implies. Empty list = nothing paid to re-create.
    """
    manual = set(ent.manual_products or [])
    addon_ids = [addon_id for addon_id, active in (ent.addons or {}).items() if active]
    selections: list[CheckoutSelection] = []
    secretaria = catalog.secretaria_plan_of(ent)
    if secretaria is not None and catalog.FAMILY_SECRETARIA not in manual:
        selections.append(validate_selection(secretaria.id, addon_ids))
        if secretaria.precheck:  # the combo already carries PreCheck
            return selections
    precheck = catalog.precheck_plan_of(ent)
    if (
        precheck is not None
        and precheck.id in catalog.PRECHECK_TIER_PLAN_IDS
        and catalog.FAMILY_PRECHECK not in manual
    ):
        selections.append(validate_selection(precheck.id, [] if selections else addon_ids))
    return selections


# --- add-product: proration choice + invoice preview (TASK C) ---------------------------


@dataclass(frozen=True)
class AddProductCharge:
    """What adding a product costs, as `POST /billing/add-product` reports it.

    `amount_due_now_cents`: charged immediately (proration lines of the preview / the paid
    `latest_invoice` of the update). `next_invoice_cents` / `next_invoice_date`: the invoice at
    the next renewal (metered secretarIA usage is NOT in it — it accrues per use)."""

    currency: str
    amount_due_now_cents: int | None
    next_invoice_cents: int | None
    next_invoice_date: str | None


def proration_for_items(items: list[tuple[str, str | None]]) -> str:
    """`proration_behavior` for a subscription update that ADDS these items (decision D1).

    A FLAT item (a PreCheck tier, a flat add-on: `quantity` set) is prorated and invoiced NOW
    (`always_invoice`; with `payment_behavior=error_if_incomplete` a declined card fails the
    whole update, nothing is added). A METERED item has no fixed value to prorate, so an
    update made only of metered items uses `none` (usage is billed at the next renewal).
    Since TASK-115 a secretarIA add-on carries its flat price + the appointments companion,
    so it is prorated and invoiced now (`always_invoice`) like any flat item."""
    return "always_invoice" if any(quantity is not None for _, quantity in items) else "none"


def _is_timestamp(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def subscription_period(sub: dict[str, Any]) -> tuple[int | None, int | None]:
    """`(start, end)` of the subscription's current billing period as unix timestamps.

    Pre-basil API versions carry `current_period_start/end` on the subscription; since
    `2025-07-30.basil` (TASK-115, `config.STRIPE_API_VERSION`) they live only on each item.
    Both shapes are accepted: the top-level pair when BOTH are present, else the item with
    the EARLIEST `current_period_end` (its start and end) — the next renewal, e.g. the
    monthly appointments item of a yearly plan. When neither yields an end, whatever partial
    top-level value exists is returned (never invents one)."""
    start, end = sub.get("current_period_start"), sub.get("current_period_end")
    if _is_timestamp(start) and _is_timestamp(end):
        return int(start), int(end)
    items = [
        item
        for item in (sub.get("items") or {}).get("data") or []
        if isinstance(item, dict) and _is_timestamp(item.get("current_period_end"))
    ]
    if items:
        first = min(items, key=lambda item: int(item["current_period_end"]))
        item_start = first.get("current_period_start")
        return (
            int(item_start) if _is_timestamp(item_start) else None,
            int(first["current_period_end"]),
        )
    return (
        int(start) if _is_timestamp(start) else None,
        int(end) if _is_timestamp(end) else None,
    )


def period_end_of(sub: dict[str, Any]) -> int | None:
    """End of the subscription's current billing period as a unix timestamp, or None
    (`subscription_period`'s end: top-level, else the earliest item end)."""
    return subscription_period(sub)[1]


def _iso_date(timestamp: int | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=UTC).date().isoformat()


def _line_is_proration(line: dict[str, Any]) -> bool:
    if line.get("proration") is True:  # API versions before 2025-03-31.basil
        return True
    details = (line.get("parent") or {}).get("subscription_item_details") or {}
    return details.get("proration") is True


def parse_preview_charge(
    preview: dict[str, Any], live: dict[str, Any], *, proration: str | None = None
) -> AddProductCharge:
    """Price only supported complete invoices; unsupported adjustments fail closed.

    An immediate invoice does not establish the next renewal. Only an explicit recurring
    cycle invoice without proration does; otherwise next-invoice fields remain unknown.
    """

    def unavailable() -> NoReturn:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "preview_unavailable")

    currency = preview.get("currency")
    lines_obj = preview.get("lines")
    if not isinstance(currency, str) or not currency or not isinstance(lines_obj, dict):
        unavailable()
    lines = lines_obj.get("data")
    if lines_obj.get("has_more") is not False or not isinstance(lines, list) or not lines:
        unavailable()
    totals = [preview.get(key) for key in ("amount_due", "subtotal", "total")]
    if any(not isinstance(value, int) or isinstance(value, bool) for value in totals):
        unavailable()
    if any(
        preview.get(key) not in (None, [], 0)
        for key in (
            "total_tax_amounts",
            "total_taxes",
            "total_discount_amounts",
            "discounts",
            "pre_payment_credit_notes_amount",
            "post_payment_credit_notes_amount",
            "amount_overpaid",
            "amount_paid",
            "shipping_cost",
        )
    ) or (preview.get("automatic_tax") or {}).get("enabled"):
        unavailable()
    if preview.get("starting_balance") != 0 or preview.get("ending_balance") != 0:
        unavailable()
    amounts = []
    prorations = []
    for line in lines:
        if not isinstance(line, dict):
            unavailable()
        amount = line.get("amount")
        if not isinstance(amount, int) or isinstance(amount, bool):
            unavailable()
        flag = line.get("proration")
        if not isinstance(flag, bool):
            parent = line.get("parent") or {}
            flag = (parent.get("subscription_item_details") or {}).get("proration")
        if not isinstance(flag, bool):
            unavailable()
        if any(line.get(key) for key in ("discount_amounts", "tax_amounts", "taxes")):
            unavailable()
        amounts.append(amount)
        prorations.append(flag)
    due, subtotal, total = totals
    if due < 0 or not (due == subtotal == total == sum(amounts)):
        unavailable()
    behavior = proration or ("always_invoice" if any(prorations) else "none")
    if behavior == "always_invoice" and not all(prorations):
        unavailable()
    recurring = preview.get("billing_reason") == "subscription_cycle" and not any(prorations)
    return AddProductCharge(
        currency=currency,
        amount_due_now_cents=due if behavior == "always_invoice" else 0,
        next_invoice_cents=total if recurring else None,
        next_invoice_date=_iso_date(period_end_of(live)) if recurring else None,
    )


# --- add-product: request + preflight (TASK C, spec §5.5 steps 1-5) -------------------------

PRODUCT_PRECHECK = catalog.FAMILY_PRECHECK
PRODUCT_SECRETARIA = catalog.FAMILY_SECRETARIA


@dataclass(frozen=True)
class AddProductRequest:
    """`POST /billing/add-product`, after schema validation. `idempotency_key` is the raw
    client header (validated only when `confirm` is true)."""

    product: str
    plan: str | None
    addons: tuple[str, ...]
    confirm: bool
    idempotency_key: str | None
    expected_charge: AddProductCharge | None = None
    quote_token: str | None = None


@dataclass(frozen=True)
class AddProductPreflight:
    """Everything the preview/execute steps need, decided WITHOUT writing anything.
    `items` is empty when `already_present` (the live subscription already carries the family)."""

    ent: Entitlement
    selection: CheckoutSelection
    items: list[tuple[str, str | None]]
    live: dict[str, Any]
    already_present: bool


def _refuse(status_code: int, detail: str, *, tenant_id: UUID, product: str) -> NoReturn:
    logger.warning(
        "billing_add_product_refused", tenant_id=str(tenant_id), product=product, reason=detail
    )
    raise HTTPException(status_code, detail)


def _id_of(value: Any) -> str | None:
    """A Stripe reference as an id: the string itself, or `id` of an expanded object."""
    if isinstance(value, dict):
        value = value.get("id")
    return str(value) if value else None


def has_non_monthly_item(sub: dict[str, Any]) -> bool:
    """True when ANY item of a live subscription is not billed monthly (TASK-115 review H1).

    Two independent sources, so neither a missing `recurring` block nor an unmapped price id
    hides a yearly item: Stripe's own `price.recurring.interval` (when present), and the
    catalog plan the price id reverse-maps to (`PlanDef.interval`). Such a subscription carries
    the yearly secretarIA plan; changing its items with a re-anchor or proration (PreCheck tier
    upgrade, add-product) could invoice a new year or be refused — SPEC §2: "talk to us"."""
    for item in (sub.get("items") or {}).get("data") or []:
        if not isinstance(item, dict):
            continue
        price = item.get("price") or {}
        if not isinstance(price, dict):
            continue
        interval = (price.get("recurring") or {}).get("interval")
        if interval and interval != "month":
            return True
        price_id = price.get("id")
        cid = catalog_id_for_price(str(price_id)) if price_id else None
        plan = catalog.get_plan(cid) if cid else None
        if plan is not None and plan.interval != "month":
            return True
    return False


def _selection_for_product(req: AddProductRequest, tenant_id: UUID) -> CheckoutSelection:
    """The plan to buy for `req.product`, validated against the catalog and the price map.

    secretarIA has exactly one plan (no `plan` allowed); PreCheck needs one of the tiers. The
    combo is never sold through this route (spec §5.7: adding the other product never routes
    to the combo)."""
    if req.product == PRODUCT_SECRETARIA:
        if req.plan is not None:
            _refuse(422, "invalid_plan_for_product", tenant_id=tenant_id, product=req.product)
        plan_id = catalog.PLAN_SECRETARIA_BASICO
    else:
        if req.plan not in catalog.PRECHECK_TIER_PLAN_IDS:
            _refuse(422, "invalid_plan_for_product", tenant_id=tenant_id, product=req.product)
        plan_id = str(req.plan)
    return validate_selection(plan_id, list(req.addons))


async def _add_product_preflight(
    session: AsyncSession, tenant_id: UUID, req: AddProductRequest
) -> AddProductPreflight:
    """Steps 0-5 of the add-product algorithm: refuse everything that can be refused, read the
    live subscription, and decide whether there is anything to do. Writes NOTHING.

    The launch gate (D6) comes FIRST — before any state read or Stripe call — so a product that
    is not on sale reveals nothing and costs nothing."""
    if req.product == PRODUCT_SECRETARIA and not getattr(
        get_settings(), "BILLING_ADD_SECRETARIA_ENABLED", False
    ):
        _refuse(403, "product_not_launched", tenant_id=tenant_id, product=req.product)

    ent = await session.get(Entitlement, tenant_id)
    if ent is None or not ent.stripe_subscription_id:
        _refuse(409, "no_active_subscription", tenant_id=tenant_id, product=req.product)
    if ent.status == "past_due":
        _refuse(409, "subscription_past_due", tenant_id=tenant_id, product=req.product)
    if ent.status == "trialing":  # D2: v1 blocks adding to a trial
        _refuse(409, "subscription_trialing", tenant_id=tenant_id, product=req.product)
    if ent.status != "active":
        _refuse(409, "no_active_subscription", tenant_id=tenant_id, product=req.product)

    family_on = ent.precheck_enabled if req.product == PRODUCT_PRECHECK else ent.secretaria_enabled
    locally_paid = family_on and req.product not in set(ent.manual_products or [])
    if locally_paid and not req.confirm:
        _refuse(409, "product_already_active", tenant_id=tenant_id, product=req.product)

    selection = _selection_for_product(req, tenant_id)

    live = await _stripe_get(f"/v1/subscriptions/{ent.stripe_subscription_id}")
    if (
        not ent.stripe_customer_id
        or _id_of(live.get("customer")) != ent.stripe_customer_id
        or live.get("schedule")
    ):
        _refuse(409, "subscription_shape_unsupported", tenant_id=tenant_id, product=req.product)
    live_status = live.get("status")
    if live_status == "trialing":
        _refuse(409, "subscription_trialing", tenant_id=tenant_id, product=req.product)
    if live_status == "past_due":
        _refuse(409, "subscription_past_due", tenant_id=tenant_id, product=req.product)
    if live_status != "active":
        _refuse(409, "no_active_subscription", tenant_id=tenant_id, product=req.product)
    if has_non_monthly_item(live):
        # Review H1: a yearly item on the subscription (preview AND confirm, before any
        # Stripe write) — "talk to us" until the Plan 5 sandbox proves the behaviour.
        _refuse(409, "subscription_shape_unsupported", tenant_id=tenant_id, product=req.product)

    families = _families_from_subscription(live)
    if families is not None and req.product in families.carried:
        # Idempotent by nature: the subscription already has it (double click, or the webhook
        # got there first). The caller recomposes the local row from the live object.
        return AddProductPreflight(ent, selection, [], live, True)

    if locally_paid:
        _refuse(409, "product_already_active", tenant_id=tenant_id, product=req.product)

    live_prices = {
        (item.get("price") or {}).get("id") for item in (live.get("items") or {}).get("data") or []
    }
    for addon_id in selection.addon_ids:
        if price_id_for(addon_id) in live_prices:
            _refuse(
                409,
                f"addon_already_on_subscription:{addon_id}",
                tenant_id=tenant_id,
                product=req.product,
            )
    return AddProductPreflight(ent, selection, _selection_price_items(selection), live, False)


# --- add-product: preview / execute (TASK C, spec §5.5 steps 6-8) -----------------------------


@dataclass(frozen=True)
class AddProductResult:
    """Outcome of `add_product_to_subscription`; `status` is `preview | added | already_present`.
    `charge` is None for `already_present`."""

    status: str
    product: str
    charge: AddProductCharge | None
    quote_token: str | None = None


def _quote_signing_key() -> str:
    # Domain separation: even an auth decoder ignoring scope cannot accept this signature.
    from brain_api.core.security import get_settings as auth_settings

    secret = auth_settings().SECRET_KEY
    return hmac.new(
        secret.encode(), b"brain.billing_add_product_quote.v1", hashlib.sha256
    ).hexdigest()


def _quote_binding(tenant_id: UUID, pre: AddProductPreflight, req: AddProductRequest) -> dict:
    return {
        "tenant": str(tenant_id),
        "subscription": pre.ent.stripe_subscription_id,
        "customer": pre.ent.stripe_customer_id,
        "product": req.product,
        "plan": pre.selection.plan_id,
        "addons": sorted(pre.selection.addon_ids),
    }


def _issue_quote(
    tenant_id: UUID,
    pre: AddProductPreflight,
    req: AddProductRequest,
    date: int,
    charge: AddProductCharge,
) -> str:
    claims = {
        **_quote_binding(tenant_id, pre, req),
        "scope": "billing_add_product_quote",
        "proration_date": date,
        "charge": asdict(charge),
        "iat": date,
        "exp": date + 600,
    }
    return jwt.encode(claims, _quote_signing_key(), algorithm="HS256")


def _read_quote(tenant_id: UUID, pre: AddProductPreflight, req: AddProductRequest) -> dict:
    try:
        claims = jwt.decode(req.quote_token, _quote_signing_key(), algorithms=["HS256"])
    except ExpiredSignatureError as exc:
        raise HTTPException(422, "preview_quote_expired") from exc
    except JWTError as exc:
        raise HTTPException(422, "preview_quote_invalid") from exc
    date = claims.get("proration_date")
    if (
        claims.get("scope") != "billing_add_product_quote"
        or not _is_timestamp(date)
        or date > int(datetime.now(UTC).timestamp())
        or any(
            claims.get(key) != value for key, value in _quote_binding(tenant_id, pre, req).items()
        )
    ):
        raise HTTPException(409, "preview_changed")
    return claims


def _normalize_idempotency_key(raw: str | None, *, tenant_id: UUID, product: str) -> str:
    """The client's `Idempotency-Key` as a canonical UUID string, or a 422. A UUID (not free
    text) so it cannot smuggle anything into the Stripe header; the server namespaces it with
    the tenant id, so one tenant can never collide with another."""
    if not raw or not raw.strip():
        _refuse(422, "idempotency_key_required", tenant_id=tenant_id, product=product)
    try:
        return str(UUID(raw.strip()))
    except ValueError:
        _refuse(422, "invalid_idempotency_key", tenant_id=tenant_id, product=product)


def _preview_form(
    ent: Entitlement,
    items: list[tuple[str, str | None]],
    proration: str,
    proration_date: int | None,
) -> dict[str, str]:
    data = {
        "customer": str(ent.stripe_customer_id),
        "subscription": str(ent.stripe_subscription_id),
        "subscription_details[proration_behavior]": proration,
    }
    if proration_date is not None:
        data["subscription_details[proration_date]"] = str(proration_date)
    for index, (price_id, quantity) in enumerate(items):
        data[f"subscription_details[items][{index}][price]"] = price_id
        if quantity is not None:
            data[f"subscription_details[items][{index}][quantity]"] = quantity
    return data


def _update_form(
    items: list[tuple[str, str | None]], proration: str, proration_date: int | None
) -> dict[str, str]:
    """Form for `POST /v1/subscriptions/{id}` that ADDS items (no `items[i][id]`). Deliberately
    NO `trial_end` / `trial_period_days` / `billing_cycle_anchor`: an `active` subscription must
    stay active and keep its cycle (spec §5.8)."""
    data = {
        "proration_behavior": proration,
        "payment_behavior": "error_if_incomplete",
        "expand[]": "latest_invoice",
    }
    if proration_date is not None:
        data["proration_date"] = str(proration_date)
    for index, (price_id, quantity) in enumerate(items):
        data[f"items[{index}][price]"] = price_id
        if quantity is not None:
            data[f"items[{index}][quantity]"] = quantity
    return data


def _charge_from_update(updated: dict[str, Any]) -> AddProductCharge:
    invoice = updated.get("latest_invoice")
    paid = invoice.get("amount_paid") if isinstance(invoice, dict) else None
    currency = (invoice.get("currency") if isinstance(invoice, dict) else None) or updated.get(
        "currency"
    )
    return AddProductCharge(
        currency=str(currency or "brl"),
        amount_due_now_cents=paid if isinstance(paid, int) and not isinstance(paid, bool) else None,
        next_invoice_cents=None,
        next_invoice_date=_iso_date(period_end_of(updated)),
    )


async def _finish_add_product(
    session: AsyncSession,
    tenant_id: UUID,
    req: AddProductRequest,
    sub: dict[str, Any],
    *,
    status_label: str,
    charge: AddProductCharge | None,
    expected_subscription_id: str,
    expected_status: str,
) -> AddProductResult:
    """Step 8: write the local row from the (live / just-updated) subscription object, through
    the SAME `apply_subscription_state` the webhook uses. The row is re-read `FOR UPDATE`
    (short lock, NEVER held across a network call) so a webhook that landed meanwhile is
    merged, not overwritten."""
    ent = await session.get(Entitlement, tenant_id, with_for_update=True, populate_existing=True)
    if ent is None:  # pragma: no cover - the preflight just read it
        raise HTTPException(status.HTTP_409_CONFLICT, "no_active_subscription")
    if ent.stripe_subscription_id != expected_subscription_id or ent.status != expected_status:
        raise HTTPException(status.HTTP_409_CONFLICT, "subscription_changed")
    applied = apply_subscription_state(ent, sub)
    if req.product == PRODUCT_SECRETARIA and status_label == "added":
        # Nothing to harden: there is no trial on this subscription. The stamp keeps
        # `harden_charge`/`trial_will_end` (both no-ops outside `trialing`) permanently inert.
        ent.charge_hardened_at = ent.charge_hardened_at or datetime.now(UTC)
        ent.cancel_scheduled_at = None
    if applied.secretaria_newly_paid:
        await _restart_test_window(session, tenant_id)
    await session.commit()
    # Post-commit, fail-soft: every activation path must call the provisioning bridges
    # (docs/CHECKPOINT_provisioning_bridge_coverage.md). Local import: onboarding_sync imports
    # this module.
    from brain_api.services import onboarding_sync

    await onboarding_sync.ensure_products_provisioned(session, tenant_id)
    return AddProductResult(status_label, req.product, charge)


async def add_product_to_subscription(
    session: AsyncSession, tenant_id: UUID, req: AddProductRequest
) -> AddProductResult:
    """Add the OTHER product to the tenant's existing Stripe subscription (TASK C).

    `confirm=false` -> a preview (read-only: the live subscription + `create_preview`), nothing
    written anywhere. `confirm=true` -> `POST /v1/subscriptions/{id}` with NEW items; the local
    row is written ONLY from Stripe's successful answer, so a declined card leaves no trace
    (`payment_behavior=error_if_incomplete`: the update fails as a whole). One subscription, one
    invoice, one card — never a second subscription. Errors and their `detail` codes are the
    ones listed in docs/CHECKPOINT_billing_add_product.md.
    """
    client_key = (
        _normalize_idempotency_key(req.idempotency_key, tenant_id=tenant_id, product=req.product)
        if req.confirm
        else None
    )
    pre = await _add_product_preflight(session, tenant_id, req)
    if pre.already_present:
        return await _finish_add_product(
            session,
            tenant_id,
            req,
            pre.live,
            status_label="already_present",
            charge=None,
            expected_subscription_id=str(pre.ent.stripe_subscription_id),
            expected_status=pre.ent.status,
        )

    proration = proration_for_items(pre.items)
    subscription_id = str(pre.ent.stripe_subscription_id)
    subscription_status = pre.ent.status
    claims = _read_quote(tenant_id, pre, req) if req.confirm and req.quote_token else None
    if req.confirm and req.expected_charge is not None and claims is None:
        _refuse(422, "preview_quote_required", tenant_id=tenant_id, product=req.product)
    proration_date = (
        claims["proration_date"]
        if claims
        else (int(datetime.now(UTC).timestamp()) if not req.confirm else None)
    )
    preview = await _stripe_post(
        "/v1/invoices/create_preview",
        _preview_form(pre.ent, pre.items, proration, proration_date),
    )
    charge = parse_preview_charge(preview, pre.live, proration=proration)
    if not req.confirm:
        logger.info("billing_add_product_previewed", tenant_id=str(tenant_id), product=req.product)
        return AddProductResult(
            "preview",
            req.product,
            charge,
            _issue_quote(tenant_id, pre, req, proration_date, charge),
        )
    if (claims is not None and claims.get("charge") != asdict(charge)) or (
        req.expected_charge is not None and req.expected_charge != charge
    ):
        _refuse(409, "preview_changed", tenant_id=tenant_id, product=req.product)

    logger.info(
        "billing_add_product_requested",
        tenant_id=str(tenant_id),
        product=req.product,
        plan=pre.selection.plan_id,
        proration_behavior=proration,
    )
    try:
        updated = await _stripe_post_or_raise(
            f"/v1/subscriptions/{subscription_id}",
            _update_form(pre.items, proration, proration_date),
            idempotency_key=f"add-product:{tenant_id}:{client_key}",
        )
    except StripeApiError as exc:
        status_code, detail = classify_add_product_error(exc)
        logger.warning(
            "billing_add_product_stripe_failed",
            tenant_id=str(tenant_id),
            product=req.product,
            error_code=exc.code,
            reason=detail,
        )
        raise HTTPException(status_code, detail) from exc

    families = _families_from_subscription(updated)
    if families is None or req.product not in families.carried:
        # Stripe accepted the update but the answer does not carry the product (price map
        # drift?). Money may have moved: LOUD, and the local row is left for the webhook.
        logger.error(
            "billing_add_product_unconfirmed", tenant_id=str(tenant_id), product=req.product
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "add_product_unconfirmed")

    charge = _charge_from_update(updated)
    result = await _finish_add_product(
        session,
        tenant_id,
        req,
        updated,
        status_label="added",
        charge=charge,
        expected_subscription_id=subscription_id,
        expected_status=subscription_status,
    )
    logger.info(
        "billing_add_product_succeeded",
        tenant_id=str(tenant_id),
        product=req.product,
        plan=pre.selection.plan_id,
        subscription_id=str(pre.ent.stripe_subscription_id),
        proration_behavior=proration,
        amount_due_now_cents=charge.amount_due_now_cents,
    )
    return result


def _apply_trial(data: dict[str, str]) -> None:
    """Add `subscription_data[trial_period_days]` when configured (> 0); shared by both
    checkout builders (CONTRACT_onboarding_v1.md §9).

    Also sets `custom_text[submit][message]` — Stripe's OWN hosted Checkout page renders
    a prominent default banner for any trial ("X-day free trial"), which reads as a
    courtesy discount and is exactly the framing Task 2's corrections round removed from
    every screen THIS codebase controls. Stripe's default banner wording can't be turned
    off without removing the trial mechanism itself, so this custom text is the one lever
    available on the page where the charge actually happens: it states outright that
    nothing is charged yet, names the real reason for the delay (WhatsApp Coexistence
    connection approval, not a free-trial courtesy), and gives the hard day cap."""
    days = get_settings().STRIPE_TRIAL_PERIOD_DAYS
    if days <= 0:
        return
    data["subscription_data[trial_period_days]"] = str(days)
    data["custom_text[submit][message]"] = (
        f"Você ainda não será cobrado. Este é um período de teste de conexão do seu "
        f"número com a API do WhatsApp Coexistence — no máximo {days} dias até a primeira "
        f"cobrança, que só acontece se a Meta aprovar a conexão dentro desse prazo. Sem "
        f"aprovação a tempo, a assinatura é cancelada automaticamente e você não paga nada."
    )


def _trial_days_for(selection: CheckoutSelection) -> int:
    """Dias de trial que ESTA seleção merece — 0 quando não há razão para trial.

    `STRIPE_TRIAL_PERIOD_DAYS` nunca foi uma cortesia comercial: é a janela em que
    se espera a Meta aprovar a conexão do número com a API do WhatsApp Coexistence,
    e por isso `harden_charge` (§13.4) encerra o trial no instante em que o tenant
    fica `ativo`, e `trial_will_end` (§13.6) cancela a assinatura se a aprovação
    não vier.

    Um plano SEM secretarIA não tem conexão nenhuma a ser aprovada: não há o que
    esperar, `harden_charge` nunca dispara para ele (só é chamado do onboarding do
    secretarIA) e o trial vira desconto puro — 75 dias de IA e WhatsApp sem
    receita. Pior, a página de pagamento anunciava ao comprador de PreCheck uma
    espera pela Meta que não existe no produto dele.

    Então: trial só para planos com secretarIA. PreCheck cobra na hora e segue
    mensal no mesmo dia, que é o comportamento nativo do Stripe sem trial.
    """
    plan = catalog.get_plan(selection.plan_id)
    if plan is None or not plan.secretaria:
        return 0
    return get_settings().STRIPE_TRIAL_PERIOD_DAYS


def _apply_setup_custom_text(data: dict[str, str], selection: CheckoutSelection) -> None:
    """`custom_text[submit][message]` for a SETUP-mode Checkout Session (the cold-signup
    flow, `services.signup.create_checkout_session_for_intent`) — same settings read and
    same `> 0` day gate as `_apply_trial`, but standalone wording.

    Why a separate helper: a setup-mode session carries no subscription and no trial at
    all, so Stripe renders NOTHING about billing on that page — not even the "X-day free
    trial" banner `_apply_trial`'s text exists to reframe. The trial now lives on the
    subscription OUR webhook creates afterwards (`_create_subscription_for_signup`), which
    the buyer never sees. That makes this the ONLY place the real deal can be stated, and
    it has to start from "you're saving your card" rather than "you won't be charged yet":
    setup mode literally never charges anything, so the honest framing is what the saved
    card is FOR (the Meta/WhatsApp Coexistence connection-test window) and when it can
    first be billed.
    """
    days = _trial_days_for(selection)
    if days <= 0:
        # Sem trial: o Stripe já diz na própria página o que será cobrado e quando.
        # Qualquer texto nosso aqui só teria como acrescentar confusão.
        return
    data["custom_text[submit][message]"] = (
        f"Aqui você apenas salva seu cartão — nada é cobrado agora. Este é o início do "
        f"período de teste de conexão do seu número com a API do WhatsApp Coexistence: no "
        f"máximo {days} dias até a primeira cobrança, que só acontece se a Meta aprovar a "
        f"conexão dentro desse prazo. Sem aprovação a tempo, a assinatura é cancelada "
        f"automaticamente e você não paga nada."
    )


#: Where a buyer may be sent back to after Checkout. A keyword, never a URL: the actual
#: destination lives in the brain-frontend (`/checkout/sucesso`, which reads `origem=`).
RETURN_TO_ALLOWLIST: frozenset[str] = frozenset({"console"})


def validate_return_to(return_to: str | None) -> str | None:
    """`None` or an allowlisted keyword; anything else is 422 `unknown_return_to`."""
    if return_to is None:
        return None
    if return_to not in RETURN_TO_ALLOWLIST:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "unknown_return_to")
    return return_to


def return_query_for(return_to: str | None, *, carries_precheck: bool) -> str | None:
    """The `origem=…[&produto=precheck]` query the brain-frontend reads at `/checkout/sucesso`.

    `None` without `return_to`. Built only from an allowlisted keyword and a catalog/route-derived
    flag — never from client-supplied text — and shared by the Checkout `success_url` and the
    `add-product` response, so both paths return the buyer to the same place.
    """
    origin = validate_return_to(return_to)
    if origin is None:
        return None
    return f"origem={origin}" + ("&produto=precheck" if carries_precheck else "")


def success_url_for(base_url: str, return_to: str | None, *, carries_precheck: bool) -> str:
    """The Checkout `success_url`: the CONFIGURED base + `return_query_for(...)`.

    String surgery on purpose: a URL library would percent-encode the `{CHECKOUT_SESSION_ID}`
    template Stripe substitutes.
    """
    query = return_query_for(return_to, carries_precheck=carries_precheck)
    if query is None:
        return base_url
    head, sep, fragment = base_url.partition("#")
    joiner = "&" if "?" in head else "?"
    return f"{head}{joiner}{query}{sep}{fragment}"


SUPERSEDED_SIGNUP = "superseded_by_plan_checkout"


async def _retire_abandoned_signup(intent: SignupIntent) -> None:
    """Close an abandoned public signup so the clinic can buy from the plans page (TASK-115 F1).

    The visitor proved the e-mail, got an account and left before paying; signed in again,
    every plan checkout used to answer 409 `signup_checkout_required` with no way back to the
    old payment page. Its Stripe page, if one was opened, is EXPIRED first, so it can never be
    paid next to the new purchase; a page Stripe already completed is a payment in flight,
    and the new purchase waits (409 `checkout_payment_processing`). The intent is marked
    `failed` with `SUPERSEDED_SIGNUP`, and `_apply_signup_intent_checkout` ignores a late
    completion of it. The caller's commit persists the row; a failure before that commit
    leaves it `pending_payment` with a closed page, which the next attempt retires again.
    """
    if intent.stripe_session_id:
        path = f"/v1/checkout/sessions/{intent.stripe_session_id}"
        state = (await _stripe_get(path)).get("status")
        if state == "open":
            state = (await _stripe_post(f"{path}/expire", {})).get("status")
        if state != "expired":
            logger.warning(
                "billing_checkout_refused",
                tenant_id=str(intent.tenant_id),
                reason="checkout_payment_processing",
            )
            raise HTTPException(status.HTTP_409_CONFLICT, "checkout_payment_processing")
    intent.status = "failed"
    intent.failure_reason = SUPERSEDED_SIGNUP
    logger.info("signup_intent_superseded", intent_id=str(intent.id))


async def create_checkout_session(
    session: AsyncSession,
    tenant_id: UUID,
    selection: CheckoutSelection,
    return_to: str | None = None,
) -> str:
    """Create a Checkout Session for the tenant; return its URL.

    Monthly plans: `mode=subscription`. A yearly plan (`needs_server_side_subscription`):
    `mode=setup` with `metadata[kind]=existing_tenant_setup` + `metadata[catalog_ids]`; the
    webhook creates the subscription (`_apply_tenant_setup_checkout`). Same guard, rate
    limit and idempotency key on both.

    `tenant_id` rides in `metadata` (and, in subscription mode, `subscription_data.metadata`;
    in setup mode the webhook stamps it on the subscription it creates) so every later
    subscription webhook can resolve the tenant without trusting anything client-side.
    An existing `stripe_customer_id` is reused so upgrades attach to the same customer.

    409 `has_active_subscription` (before any Stripe call) when the tenant already has a
    live subscription or already runs secretarIA — `checkout_block_reason`.
    """
    settings = get_settings()
    ent = await session.get(Entitlement, tenant_id)

    # TASK B guard (TASK C removes it): refuse BEFORE any Stripe request — see
    # `checkout_block_reason`. Nothing is written on this path.
    block = checkout_block_reason(ent)
    if block is not None:
        logger.warning(
            "billing_checkout_refused",
            tenant_id=str(tenant_id),
            plan=selection.plan_id,
            reason=block,
        )
        raise HTTPException(status.HTTP_409_CONFLICT, block)
    # TASK-115: a first charge still waiting to be paid would make this a second purchase.
    from brain_api.services import pending_payment

    if await pending_payment.is_pending(ent):
        logger.warning(
            "billing_checkout_refused", tenant_id=str(tenant_id), reason="payment_pending"
        )
        raise HTTPException(status.HTTP_409_CONFLICT, "payment_pending")

    pending_signup = await session.scalar(
        select(SignupIntent)
        .where(
            SignupIntent.tenant_id == tenant_id,
            or_(
                SignupIntent.status == "pending_payment",
                SignupIntent.owner_account_id.is_not(None) & (SignupIntent.status != "completed"),
            ),
        )
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if pending_signup is not None:
        if pending_signup.owner_account_id is not None:
            # A clinic created from a personal account resumes on its own page.
            raise HTTPException(409, "signup_checkout_required")
        # TASK-115 F1: an abandoned PUBLIC signup must not lock the clinic out of buying.
        await _retire_abandoned_signup(pending_signup)

    plan = catalog.get_plan(selection.plan_id)
    # Ordinary purchases return to the account; console purchases use the public
    # return page's console branch, which skips cold-signup status polling.
    return_url = (
        settings.STRIPE_SIGNUP_CHECKOUT_SUCCESS_URL
        if return_to == "console"
        else settings.STRIPE_CHECKOUT_SUCCESS_URL
    )
    success_url = success_url_for(
        return_url,
        return_to,
        carries_precheck=bool(plan is not None and plan.precheck),
    )

    server_side = needs_server_side_subscription(selection)
    if server_side:
        # Yearly plan (TASK-115): card capture only. No line items / subscription_data
        # (Stripe rejects both in setup mode); the webhook re-derives the purchase from
        # `metadata[catalog_ids]` through `validate_selection` and creates the subscription
        # (`_apply_tenant_setup_checkout`).
        data: dict[str, str] = {
            "mode": "setup",
            # Setup mode has no price to infer a currency from; Stripe requires one.
            "currency": settings.STRIPE_SETUP_CURRENCY,
            "success_url": success_url,
            "cancel_url": settings.STRIPE_CHECKOUT_CANCEL_URL,
            "client_reference_id": str(tenant_id),
            "metadata[kind]": EXISTING_TENANT_SETUP,
            "metadata[tenant_id]": str(tenant_id),
            "metadata[catalog_ids]": _selection_catalog_ids(selection),
        }
        if ent is not None and ent.stripe_customer_id:
            data["customer"] = ent.stripe_customer_id
        else:
            # A setup-mode session does not create a Customer on its own (see
            # services.signup.create_checkout_session_for_intent).
            data["customer_creation"] = "always"
    else:
        data = {
            "mode": "subscription",
            "success_url": success_url,
            "cancel_url": settings.STRIPE_CHECKOUT_CANCEL_URL,
            "client_reference_id": str(tenant_id),
            "metadata[kind]": "existing_tenant",
            "metadata[tenant_id]": str(tenant_id),
            "subscription_data[metadata][tenant_id]": str(tenant_id),
            # Flexible billing mode (TASK-115) — the Checkout-nested form of
            # FLEXIBLE_BILLING_MODE.
            "subscription_data[billing_mode][type]": "flexible",
        }
        _append_checkout_line_items(data, selection)
        if ent is not None and ent.stripe_customer_id:
            data["customer"] = ent.stripe_customer_id
    if ent is None:
        # Older clinics without an entitlement still have access to paid checkout.
        insert = (
            postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
        )
        await session.execute(
            insert(Entitlement)
            .values(tenant_id=tenant_id)
            .on_conflict_do_nothing(index_elements=[Entitlement.tenant_id])
        )

    window = int(datetime.now(UTC).timestamp()) // 60
    accepted = await session.scalar(
        update(Entitlement)
        .where(
            Entitlement.tenant_id == tenant_id,
            or_(
                Entitlement.checkout_window.is_(None),
                Entitlement.checkout_window != window,
                Entitlement.checkout_requests < 4,
            ),
        )
        .values(
            checkout_window=window,
            checkout_requests=case(
                (Entitlement.checkout_window == window, Entitlement.checkout_requests + 1),
                else_=1,
            ),
        )
        .returning(Entitlement.checkout_requests)
    )
    if accepted is None:
        raise HTTPException(429, "checkout_rate_limited", headers={"Retry-After": "60"})
    await session.commit()

    # Identical requests within two minutes reuse the same Checkout Session, including
    # concurrent retries. The database budget bounds writes across all workers/selections.
    selection_hash = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    payload = await _stripe_post(
        "/v1/checkout/sessions",
        data,
        idempotency_key=f"checkout-{tenant_id}-{window // 2}-{selection_hash}",
    )
    logger.info(
        "billing_checkout_created",
        tenant_id=str(tenant_id),
        plan=selection.plan_id,
        addons=list(selection.addon_ids),
        mode=data["mode"],
    )
    return payload["url"]


async def create_portal_session(session: AsyncSession, tenant_id: UUID) -> str:
    """Open the Stripe Billing Portal for the tenant; return its URL.

    409 when the tenant has no Stripe customer yet (nothing to manage — the portal
    manages an existing subscription/card; checkout is the entry point).
    """
    ent = await session.get(Entitlement, tenant_id)
    if ent is None or not ent.stripe_customer_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "no_billing_account")
    payload = await _stripe_post(
        "/v1/billing_portal/sessions",
        {
            "customer": ent.stripe_customer_id,
            "return_url": get_settings().STRIPE_PORTAL_RETURN_URL,
        },
    )
    logger.info("billing_portal_opened", tenant_id=str(tenant_id))
    return payload["url"]


# --- PreCheck billing: one-off top-up + tier upgrade (precheck-billing round) -------


#: Currency and Checkout line name of one avulso PreCheck consultation.
PRECHECK_TOPUP_CURRENCY = "brl"
PRECHECK_TOPUP_PRODUCT_NAME = "Pré-consulta avulsa PreCheck"


async def create_precheck_topup_checkout_session(
    session: AsyncSession, tenant_id: UUID, quantity: int
) -> str:
    """Create a ONE-OFF `mode=payment` Checkout Session for `quantity` avulso PreCheck
    consultations; return its URL.

    The FIRST `mode=payment` Checkout Session in this codebase — every other session here
    is `mode=subscription` (checkout/portal above) or, for cold signup, `mode=setup`
    (services/signup.py). Avulso top-ups are a one-time purchase, never a recurring
    price, so a plain payment session is the correct shape.

    The price is PER UNIT (one consultation) and is declared HERE, inline (`price_data`),
    from `Settings.PRECHECK_TOPUP_UNIT_AMOUNT_CENTS` (R$ 3,00 — owner, TASK-119): no Stripe
    Price has to exist or be kept in step, and `GET /billing/precheck/usage` shows the very
    same number the clinic is charged. The line item's QUANTITY is what the doctor is
    buying and Stripe charges `quantity x unit amount`. The quantity is chosen in the BRAIN
    UI and passed here; Checkout is created WITHOUT `adjustable_quantity`, so Stripe's
    hosted page never re-asks for it. The credits granted never expire.

    Checks, in order: 409 `not_precheck_plan` unless the tenant's CURRENT resolved plan
    is PreCheck-enabled (`catalog.get_plan(ent.plan).precheck`) — a tenant with no
    PreCheck plan has nothing to top up; then 422 `quantity_below_minimum` /
    `quantity_above_maximum` against `Settings.PRECHECK_TOPUP_MIN_QUANTITY` /
    `PRECHECK_TOPUP_MAX_QUANTITY`. Those bounds are re-checked HERE and not merely in the
    schema: the frontend's own minimum is a convenience, never the enforcement point.

    `quantity` is stamped into `metadata` AT PURCHASE TIME so the grant is decided by
    what was actually bought — the webhook grant (`_apply_precheck_topup_checkout`) reads
    it back from the completed event's own metadata, never from live settings, so a later
    bounds change can't retroactively alter a purchase someone already paid for.
    """
    settings = get_settings()
    ent = await session.get(Entitlement, tenant_id)
    plan = catalog.precheck_plan_of(ent)
    if plan is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "not_precheck_plan")

    if quantity < settings.PRECHECK_TOPUP_MIN_QUANTITY:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "quantity_below_minimum")
    if quantity > settings.PRECHECK_TOPUP_MAX_QUANTITY:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "quantity_above_maximum")

    unit_amount = settings.PRECHECK_TOPUP_UNIT_AMOUNT_CENTS
    data: dict[str, str] = {
        "mode": "payment",
        "success_url": settings.PRECHECK_TOPUP_SUCCESS_URL,
        "cancel_url": settings.PRECHECK_TOPUP_CANCEL_URL,
        "client_reference_id": str(tenant_id),
        "metadata[kind]": "precheck_topup",
        "metadata[tenant_id]": str(tenant_id),
        "metadata[quantity]": str(quantity),
        "metadata[unit_amount]": str(unit_amount),
        "line_items[0][price_data][currency]": PRECHECK_TOPUP_CURRENCY,
        "line_items[0][price_data][unit_amount]": str(unit_amount),
        "line_items[0][price_data][product_data][name]": PRECHECK_TOPUP_PRODUCT_NAME,
        "line_items[0][quantity]": str(quantity),
    }
    if ent is not None and ent.stripe_customer_id:
        data["customer"] = ent.stripe_customer_id

    # Two tabs or a client retry get the SAME payable session: the key holds until a purchase
    # is granted, so the next deliberate one gets a new session. The hour bucket bounds how
    # long Stripe can replay a cached failure under one key.
    purchases = await session.scalar(
        select(func.count())
        .select_from(PrecheckTopupCredit)
        .where(PrecheckTopupCredit.tenant_id == tenant_id)
    )
    hour = int(datetime.now(UTC).timestamp()) // 3600

    def _key(form: dict[str, str]) -> str:
        form_hash = hashlib.sha256(json.dumps(form, sort_keys=True).encode()).hexdigest()
        return f"precheck-topup-{tenant_id}-{purchases}-{hour}-{form_hash}"

    try:
        payload = await _stripe_post_or_raise(
            "/v1/checkout/sessions", data, idempotency_key=_key(data)
        )
    except StripeApiError as exc:
        # A customer id Stripe no longer knows (a clinic linked to another Stripe account or
        # to test mode long ago): the purchase does not need it — the webhook finds the
        # clinic by `metadata.tenant_id` — so it goes through without one. The stored id is
        # left alone (the subscription flows own it). Any other refusal stays a 502.
        stale_customer = (
            "customer" in data
            and exc.code == "resource_missing"
            and "no such customer" in (exc.message or "").lower()
        )
        if not stale_customer:
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "stripe_error") from exc
        logger.warning("precheck_topup_stale_customer_dropped", tenant_id=str(tenant_id))
        data.pop("customer")
        payload = await _stripe_post("/v1/checkout/sessions", data, idempotency_key=_key(data))
    logger.info("precheck_topup_checkout_created", tenant_id=str(tenant_id), quantity=quantity)
    return payload["url"]


async def upgrade_precheck_plan(
    session: AsyncSession, tenant_id: UUID, target_plan_id: str
) -> precheck_billing.PrecheckUsageSummary:
    """Start a paid higher tier with a full new billing cycle.

    Stripe charges for the new cycle and credits unused time from the existing plan.
    A quota for the higher tier is usable only after the corresponding invoice is paid.
    """
    target_plan = catalog.get_plan(target_plan_id)
    if target_plan is None or target_plan.id not in catalog.PRECHECK_TIER_PLAN_IDS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, f"invalid_precheck_plan:{target_plan_id}"
        )

    ent = await session.get(Entitlement, tenant_id, with_for_update=True, populate_existing=True)
    # The tier the clinic HAS, wherever it lives (`precheck_plan` on a dual row, else `plan`).
    current_plan = catalog.precheck_plan_of(ent)
    if current_plan is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "not_precheck_plan")
    if current_plan.id == catalog.PLAN_COMPLETE_CLINIC_COMBO:
        # The combo is PreCheck-enabled but not a PreCheck tier: "swapping" its item for a tier
        # would drop the secretarIA (catalog.PRECHECK_TIER_PLAN_IDS excludes it as a target, and
        # the same reasoning applies to the CURRENT plan). Moving off the combo is out of scope.
        raise HTTPException(status.HTTP_409_CONFLICT, "combo_plan_not_swappable")
    if target_plan.id == current_plan.id:
        raise HTTPException(status.HTTP_409_CONFLICT, "already_on_plan")
    if ent.status != "active" or not ent.stripe_subscription_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "no_active_subscription")
    tiers = catalog.PRECHECK_TIER_PLAN_IDS
    if tiers.index(target_plan.id) < tiers.index(current_plan.id):
        raise HTTPException(status.HTTP_409_CONFLICT, "precheck_downgrade_unavailable")

    current_price_id = price_id_for(current_plan.id)
    if not current_price_id:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"price_not_configured:{current_plan.id}"
        )
    target_price_id = price_id_for(target_plan.id)
    if not target_price_id:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, f"price_not_configured:{target_plan.id}"
        )

    subscription = await _stripe_get(f"/v1/subscriptions/{ent.stripe_subscription_id}")
    if (
        subscription.get("status") != "active"
        or subscription.get("collection_method") != "charge_automatically"
        or subscription.get("pause_collection")
    ):
        raise HTTPException(status.HTTP_409_CONFLICT, "no_active_subscription")
    if has_non_monthly_item(subscription):
        # Review H1: `billing_cycle_anchor=now` + `always_invoice` would re-anchor the YEARLY
        # item too (a full new year invoiced, or Stripe refusing). Nothing written to Stripe.
        logger.warning(
            "precheck_upgrade_refused",
            tenant_id=str(tenant_id),
            reason="subscription_shape_unsupported",
        )
        raise HTTPException(status.HTTP_409_CONFLICT, "subscription_shape_unsupported")
    item_id: str | None = None
    for item in (subscription.get("items") or {}).get("data") or []:
        if (item.get("price") or {}).get("id") == current_price_id:
            item_id = item.get("id")
            break
    if item_id is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "subscription_price_mismatch")

    try:
        updated = await _stripe_post_or_raise(
            f"/v1/subscriptions/{ent.stripe_subscription_id}",
            {
                "items[0][id]": str(item_id),
                "items[0][price]": target_price_id,
                "billing_cycle_anchor": "now",
                "proration_behavior": "always_invoice",
                "payment_behavior": "error_if_incomplete",
                "expand[0]": "latest_invoice",
            },
        )
    except StripeApiError as exc:
        status_code, detail = classify_add_product_error(exc)
        raise HTTPException(status_code, detail) from exc
    invoice = updated.get("latest_invoice")
    families = _families_from_subscription(updated)
    if (
        updated.get("id") != ent.stripe_subscription_id
        or updated.get("status") != "active"
        or not isinstance(invoice, dict)
        or invoice.get("status") != "paid"
        or families is None
        or families.precheck_plan != target_plan.id
    ):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "precheck_upgrade_unconfirmed")
    apply_subscription_state(ent, updated)
    await session.commit()
    await session.refresh(ent)

    logger.info("precheck_plan_upgraded", tenant_id=str(tenant_id), plan=target_plan.id)
    return await precheck_billing.usage_summary(session, ent, datetime.now(UTC))


# --- Webhook apply path (pure local DB; the ONLY billing writer of entitlements) ----


async def _entitlement_for_event(session: AsyncSession, obj: dict[str, Any]) -> Entitlement | None:
    """Resolve the entitlement row an event object refers to (fail: None, logged).

    Resolution order: our own `metadata.tenant_id` (stamped at checkout — the trusted
    link), then `client_reference_id`, then a lookup by `customer` id for events that
    carry no metadata (e.g. invoices). Upserts the row for a valid tenant id.
    """
    raw = (obj.get("metadata") or {}).get("tenant_id") or obj.get("client_reference_id")
    if raw:
        try:
            tenant_id = UUID(str(raw))
        except ValueError:
            logger.warning("stripe_event_bad_tenant_metadata")
            return None
        if await _is_test_tenant(session, tenant_id):
            return None
        ent = await session.get(Entitlement, tenant_id)
        if ent is None:
            ent = Entitlement(tenant_id=tenant_id)
            session.add(ent)
        return ent

    customer = obj.get("customer")
    if customer:
        ent = await session.scalar(
            select(Entitlement).where(Entitlement.stripe_customer_id == str(customer))
        )
        if ent is not None and await _is_test_tenant(session, ent.tenant_id):
            return None
        return ent
    return None


async def _is_test_tenant(session: AsyncSession, tenant_id: UUID) -> bool:
    """A clinic in `APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS` must never be
    linked or changed by Stripe, even by an event that names it in its
    metadata — logged, then treated as unresolvable."""
    if is_billing_excluded(tenant_id):
        logger.warning("stripe_event_test_tenant_ignored", tenant_id=str(tenant_id))
        return True
    return False


def _period_dt(ts: Any) -> datetime | None:
    """Stripe unix timestamp -> aware UTC datetime (None passes through)."""
    return datetime.fromtimestamp(ts, tz=UTC) if ts else None


def _plan_id_from_metered_companion(cid: str) -> str | None:
    """If `cid` is a `{plan_id}_metered_appointments` key (TASK-115) or a LEGACY
    `{plan_id}_metered_patients` / `_metered_professionals` / `_metered_reminders` key whose
    stripped plan id is a real catalog plan, return that plan id; otherwise None. A companion
    is plan evidence on its own: a legacy fully-metered subscription has no flat item at all,
    and a new subscription whose flat item was removed must still resolve to the right plan
    (e.g. `secretaria_anual`, never a monthly fallback). The SUPERSEDED single
    `{plan_id}_metered` key is deliberately NOT matched here — "ignored, no plan evidence"
    (harmless: it isn't a catalog id, so it lands in neither branch of the caller).
    """
    for suffix in _PLAN_EVIDENCE_SUFFIXES:
        if cid.endswith(suffix):
            candidate = cid[: -len(suffix)]
            if candidate in catalog.PLAN_IDS:
                return candidate
    return None


@dataclass(frozen=True)
class SubscriptionFamilies:
    """The product families ONE Stripe subscription carries, derived from its items.

    `secretaria_plan`: the secretarIA plan evidenced by the items (its flat price, its
    `_metered_appointments` companion, a legacy secretaria_basico companion, or the combo).
    `precheck_plan`: a PreCheck TIER carried as its OWN item — None when PreCheck arrives
    through the combo or is absent.
    `addon_qty`: add-on id -> item quantity (a companion price is never an add-on).
    """

    secretaria_plan: str | None
    precheck_plan: str | None
    addon_qty: dict[str, int]

    @property
    def carried(self) -> frozenset[str]:
        """Families this subscription pays for (the combo pays for both)."""
        families: set[str] = set()
        if self.secretaria_plan is not None:
            families.add(catalog.FAMILY_SECRETARIA)
            secretaria = catalog.get_plan(self.secretaria_plan)
            if secretaria is not None and secretaria.precheck:
                families.add(catalog.FAMILY_PRECHECK)
        if self.precheck_plan is not None:
            families.add(catalog.FAMILY_PRECHECK)
        return frozenset(families)


#: Which non-combo secretarIA plan wins when one subscription evidences several (a monthly ->
#: yearly switch in flight): the yearly one, explicitly — not an accident of `sorted()`.
_SECRETARIA_PLAN_PREFERENCE: tuple[str, ...] = (
    catalog.PLAN_SECRETARIA_ANUAL,
    catalog.PLAN_SECRETARIA_BASICO,
)


def _preferred_secretaria_plan(plans: set[str]) -> str | None:
    for plan_id in _SECRETARIA_PLAN_PREFERENCE:
        if plan_id in plans:
            return plan_id
    return sorted(plans)[-1] if plans else None  # a future plan not in the preference list


def _families_from_subscription(sub: dict[str, Any]) -> SubscriptionFamilies | None:
    """Map a subscription's items to the families they carry; None when NO plan is recognized
    (only add-ons / unknown prices) — the caller then updates status/period only and never
    guesses a plan.

    Items are classified independently, so their ORDER never decides the product (the old loop
    overwrote a single `plan_id` per item and the last one won). Conflicts are logged
    (`stripe_subscription_conflicting_plans`), never raised: a combo item beats a PreCheck tier
    item (`precheck_plan=None`, PreCheck comes with the combo); two PreCheck tiers (a swap in
    flight) resolve to the higher quota; two non-combo secretarIA plans resolve by
    `_SECRETARIA_PLAN_PREFERENCE` (yearly first, `kind=several_secretaria_plans`); an unknown
    price is ignored with a log, as before. A `_metered_appointments` companion (or a legacy
    secretaria_basico companion) is plan evidence by itself, never an add-on.
    """
    combo = False
    secretaria_plans: set[str] = set()
    precheck_tiers: list[str] = []
    addon_qty: dict[str, int] = {}

    def classify(plan_id: str) -> None:
        nonlocal combo
        plan = catalog.get_plan(plan_id)
        if plan is None:
            return
        if plan.id == catalog.PLAN_COMPLETE_CLINIC_COMBO:
            combo = True
        elif plan.secretaria:
            secretaria_plans.add(plan.id)
        elif plan.id in catalog.PRECHECK_TIER_PLAN_IDS:
            precheck_tiers.append(plan.id)
        # any other plan (free) carries no product

    for item in (sub.get("items") or {}).get("data") or []:
        price_id = (item.get("price") or {}).get("id")
        cid = catalog_id_for_price(price_id) if price_id else None
        if cid is None:
            logger.warning("stripe_unknown_price_ignored", price_id=price_id)
            continue
        metered_plan_id = _plan_id_from_metered_companion(cid)
        if metered_plan_id is not None:
            classify(metered_plan_id)
            continue
        if cid in catalog.PLAN_IDS:
            classify(cid)
        else:
            addon_qty[cid] = int(item.get("quantity") or 1)

    if combo:
        if precheck_tiers or (secretaria_plans - {catalog.PLAN_COMPLETE_CLINIC_COMBO}):
            logger.warning(
                "stripe_subscription_conflicting_plans",
                kind="combo_with_other_plans",
                precheck_tiers=sorted(set(precheck_tiers)),
                secretaria_plans=sorted(secretaria_plans),
            )
        secretaria_plan: str | None = catalog.PLAN_COMPLETE_CLINIC_COMBO
        precheck_plan: str | None = None
    else:
        secretaria_plan = _preferred_secretaria_plan(secretaria_plans)
        if len(secretaria_plans) > 1:
            logger.warning(
                "stripe_subscription_conflicting_plans",
                kind="several_secretaria_plans",
                secretaria_plans=sorted(secretaria_plans),
                resolved=secretaria_plan,
            )
        precheck_plan = None
        if precheck_tiers:
            distinct = set(precheck_tiers)
            if len(distinct) > 1:
                logger.warning(
                    "stripe_subscription_conflicting_plans",
                    kind="several_precheck_tiers",
                    precheck_tiers=sorted(distinct),
                )
            precheck_plan = max(distinct, key=catalog.PRECHECK_TIER_PLAN_IDS.index)

    if secretaria_plan is None and precheck_plan is None:
        return None
    return SubscriptionFamilies(secretaria_plan, precheck_plan, addon_qty)


def _scale_limits(limits: dict[str, int], addon_qty: dict[str, int]) -> dict[str, int]:
    """Quantity scaling: `compose_entitlement_state` grants each active add-on once; add the
    remaining (qty - 1) units of its additive limit grants (`multi_professional` x3 buys 3 extra
    professionals)."""
    scaled = dict(limits)
    for addon_id, qty in addon_qty.items():
        addon = catalog.get_addon(addon_id)
        if addon is None or qty <= 1:
            continue
        for key, grant in addon.limit_grants.items():
            scaled[key] = scaled.get(key, 0) + (qty - 1) * grant
    return scaled


def _compose_with_addons(
    secretaria_plan: str | None, precheck_plan: str | None, addon_qty: dict[str, int]
) -> dict:
    """`catalog.compose_entitlement_state` with the subscription's add-ons applied and scaled."""
    state = catalog.compose_entitlement_state(
        secretaria_plan, precheck_plan, {addon_id: qty > 0 for addon_id, qty in addon_qty.items()}
    )
    state["limits"] = _scale_limits(state["limits"], addon_qty)
    return state


def _state_from_subscription(sub: dict[str, Any]) -> dict[str, Any] | None:
    """Derive the full entitlement state a Stripe subscription implies, PER PRODUCT FAMILY.

    A subscription may carry secretarIA, PreCheck or both (TASK C — one subscription, one
    invoice, both products): `plan` is the ANCHOR (the secretarIA plan when present) and
    `precheck_plan` the PreCheck tier of a dual subscription. Returns None when no plan is
    recognized (`_families_from_subscription`). The webhook goes through
    `apply_subscription_state`, which layers the manual-product merge on top of this.
    """
    families = _families_from_subscription(sub)
    if families is None:
        return None
    return _compose_with_addons(
        families.secretaria_plan, families.precheck_plan, families.addon_qty
    )


@dataclass(frozen=True)
class AppliedSubscription:
    """What `apply_subscription_state` decided, for the caller's follow-up (no I/O in there).

    `secretaria_newly_paid`: the secretarIA family just became covered by a LIVE subscription on
    a clinic that already had some product — a secretarIA add-on to a PreCheck subscription, or
    a courtesy clinic starting to pay. The caller restarts the Meta/WABA test window once.
    """

    recognized: bool
    live: bool
    secretaria_newly_paid: bool


def _resolve_status(*, live: bool, deleted: bool, sub_status: str, has_manual: bool) -> str:
    if live:
        return sub_status
    if has_manual:
        return "active"  # a manual product is still switched on: the row stays usable
    if deleted or sub_status == "canceled":
        return "canceled"
    return sub_status  # "unpaid" / "inactive" (incomplete/paused...): fail closed, as before


def _manual_secretaria_plan(ent: Entitlement) -> str:
    plan = catalog.secretaria_plan_of(ent)
    if plan is not None and (
        not plan.precheck or catalog.FAMILY_PRECHECK in set(ent.manual_products or [])
    ):
        return plan.id
    return catalog.PLAN_SECRETARIA_BASICO


def _manual_precheck_plan(ent: Entitlement) -> str:
    plan = catalog.precheck_plan_of(ent)
    if plan is not None and plan.id in catalog.PRECHECK_TIER_PLAN_IDS:
        return plan.id
    if plan is not None:  # the combo carries PreCheck at the Basic quota (TASK-115 D6)
        return catalog.PLAN_PRECHECK_BASIC
    return catalog.PLAN_PRECHECK_BASIC


def _metered_features_of(sub: dict[str, Any]) -> list[str]:
    """Usage features the subscription bills through a Stripe Meter (TASK-115): today only
    `booked_appointments`, present when any item is a `{plan}_metered_appointments` price.
    The LEGACY companions (`LEGACY_METERED_SUFFIXES`) are deliberately NOT listed — their
    meters belong to the superseded model and receive no new usage."""
    for item in (sub.get("items") or {}).get("data") or []:
        price_id = ((item or {}).get("price") or {}).get("id")
        cid = catalog_id_for_price(price_id) if price_id else None
        if cid is not None and cid.endswith(METERED_APPOINTMENTS_SUFFIX):
            return [catalog.LIMIT_BOOKED_APPOINTMENTS]
    return []


def _apply_period_trial_and_meters(ent: Entitlement, sub: dict[str, Any], *, deleted: bool) -> None:
    """Write the subscription-derived period, trial and meter columns. The period accepts
    both Stripe shapes (`subscription_period`); a `deleted` subscription keeps the last
    period on record and bills no meter anymore."""
    if not deleted:
        start, end = subscription_period(sub)
        ent.period_start = _period_dt(start)
        ent.period_end = _period_dt(end)
    ent.trial_start = _period_dt(sub.get("trial_start"))
    ent.trial_end = _period_dt(sub.get("trial_end"))
    ent.stripe_metered_prices = [] if deleted else _metered_features_of(sub)


def apply_subscription_state(
    ent: Entitlement, sub: dict[str, Any], *, deleted: bool = False
) -> AppliedSubscription:
    """Apply ONE subscription object (webhook event, or the update response of
    `add_product_to_subscription`) to the entitlement row — the single writer of the
    subscription-derived columns, so the endpoint and the webhook always agree.

    Rules (spec 2026-09-29 §5.3):
    - `live` = status in `LIVE_SUBSCRIPTION_STATUSES` and not `deleted`; only a live subscription
      carries families (`sub_fams`). A family the row had switched on outside Stripe
      (`manual_products`) survives every event — except that a LIVE subscription carrying it
      converts it to "paid" (`manual = manual - sub_fams`; deliberately not `- carried`: an
      `incomplete` subscription must not eat a courtesy product).
    - enabled = `sub_fams | manual`, composed per family (`_compose_with_addons`); add-ons come
      from the live subscription only.
    - nothing enabled: both flags go off and the status changes; `plan`/`precheck_plan`/`addons`/
      `limits` STAY (`restart_test_window` re-creates the subscription from them).
    - `deleted` with manual left: the row goes back to "no subscription" (`stripe_subscription_id`
      NULL), status `active`, so the clinic can subscribe again through checkout.
    - a subscription with no recognized plan only updates status/period (never guesses a plan).
    Does NOT write `stripe_subscription_id` otherwise nor touch `stripe_customer_id` — the caller
    owns the id bookkeeping (stale-id guard, marker reset).
    """
    sub_status = _STATUS_MAP.get(str(sub.get("status", "")), "inactive")
    live = (not deleted) and sub_status in LIVE_SUBSCRIPTION_STATUSES
    families = None if deleted else _families_from_subscription(sub)
    manual_prev = set(ent.manual_products or [])

    if families is None and not deleted:
        ent.status = _resolve_status(
            live=live, deleted=False, sub_status=sub_status, has_manual=bool(manual_prev)
        )
        _apply_period_trial_and_meters(ent, sub, deleted=False)
        logger.warning("stripe_subscription_no_known_plan", subscription_status=sub_status)
        return AppliedSubscription(recognized=False, live=live, secretaria_newly_paid=False)

    carried = families.carried if families is not None else frozenset()
    sub_fams = carried if live else frozenset()
    waiting_for_combo_payment = (
        families is not None
        and families.secretaria_plan == catalog.PLAN_COMPLETE_CLINIC_COMBO
        and (
            sub_status == "trialing"
            or (
                sub_status == "past_due"
                and (not ent.precheck_enabled or catalog.FAMILY_PRECHECK in manual_prev)
            )
        )
    )
    if waiting_for_combo_payment:
        sub_fams = sub_fams - {catalog.FAMILY_PRECHECK}
    manual = manual_prev - sub_fams

    prior_access = bool(ent.precheck_enabled or ent.secretaria_enabled)
    was_paid_secretaria = (
        bool(ent.secretaria_enabled)
        and catalog.FAMILY_SECRETARIA not in manual_prev
        and bool(ent.stripe_subscription_id)
        and ent.stripe_subscription_id == str(sub.get("id") or "")
    )
    secretaria_newly_paid = (
        catalog.FAMILY_SECRETARIA in sub_fams and not was_paid_secretaria and prior_access
    )

    if sub_fams or manual:
        secretaria_plan: str | None = None
        if catalog.FAMILY_SECRETARIA in sub_fams and families is not None:
            secretaria_plan = families.secretaria_plan
            if waiting_for_combo_payment and catalog.FAMILY_PRECHECK in manual:
                secretaria_plan = catalog.PLAN_SECRETARIA_BASICO
        elif catalog.FAMILY_SECRETARIA in manual:
            secretaria_plan = _manual_secretaria_plan(ent)
            if (
                catalog.FAMILY_PRECHECK not in manual
                and secretaria_plan == catalog.PLAN_COMPLETE_CLINIC_COMBO
            ):
                secretaria_plan = catalog.PLAN_SECRETARIA_BASICO
        precheck_plan: str | None = None
        if catalog.FAMILY_PRECHECK in sub_fams and families is not None:
            precheck_plan = families.precheck_plan  # None when PreCheck rides on the combo
        elif catalog.FAMILY_PRECHECK in manual:
            precheck_plan = _manual_precheck_plan(ent)
        addon_qty = families.addon_qty if (families is not None and live) else {}
        state = _compose_with_addons(secretaria_plan, precheck_plan, addon_qty)
        if waiting_for_combo_payment and catalog.FAMILY_PRECHECK not in manual:
            state["precheck_enabled"] = False
            state["limits"][catalog.LIMIT_PRECHECK_CONSULTATIONS] = 0
        ent.plan = state["plan"]
        ent.precheck_plan = state["precheck_plan"]
        ent.precheck_enabled = state["precheck_enabled"]
        ent.secretaria_enabled = state["secretaria_enabled"]
        # Whole-dict reassignment triggers JSON change tracking (no flag_modified needed).
        ent.addons = state["addons"]
        ent.limits = state["limits"]
    else:
        ent.precheck_enabled = False
        ent.secretaria_enabled = False

    ent.manual_products = sorted(manual)
    ent.status = _resolve_status(
        live=live, deleted=deleted, sub_status=sub_status, has_manual=bool(manual)
    )
    _apply_period_trial_and_meters(ent, sub, deleted=deleted)
    if deleted and manual:
        ent.stripe_subscription_id = None
    logger.info(
        "stripe_subscription_families_derived",
        tenant_id=str(ent.tenant_id),
        carried=sorted(carried),
        live=live,
        manual=sorted(manual),
    )
    return AppliedSubscription(
        recognized=True, live=live, secretaria_newly_paid=secretaria_newly_paid
    )


async def _create_subscription_for_signup(
    session: AsyncSession,
    *,
    intent_id: UUID,
    tenant_id: UUID | None,
    selection: CheckoutSelection,
    stripe_customer_id: str,
    setup_intent_id: str,
    email: str,
    whatsapp_phone: str,
) -> dict[str, Any]:
    """Create the REAL Stripe subscription behind a completed cold-signup SETUP session.

    The signup Checkout Session is `mode=setup`: it only collects and saves a card (no
    subscription, no trial, and therefore none of Stripe's own hosted "X-day free trial"
    banner, which cannot be suppressed while the trial lives inside the Checkout Session).
    The subscription is created HERE instead, server-side, invisible to the buyer, with the
    SAME `trial_period_days` the embedded trial used to carry — and creating it fires the
    very same `customer.subscription.created` event Stripe would have fired on its own, so
    every downstream state machine (entitlement recompute, `harden_charge`,
    `trial_will_end` auto-cancel) is untouched by this change.

    Shape mirrors `api/onboarding.py`'s test-window restart branch exactly (`items[i]` via
    `_append_subscription_items`, `default_payment_method`, `metadata[tenant_id]`, and
    `trial_period_days` as a TOP-LEVEL key — the `subscription_data[...]` nesting only
    applies to Checkout Sessions). The card comes from the completed SetupIntent's
    `payment_method`; Checkout already attached it to the customer (verified live against
    `GET /v1/payment_methods?customer=…&type=card`), so nothing needs attaching here.

    Returns the FULL subscription object, not just its id: the caller activates the
    entitlement with the `status`/period it reports (it comes back `trialing`, and the
    whole test-window mechanism gates on that — see
    `services.signup.provision_tenant_from_intent`'s `subscription_payload` docstring).
    """
    trial_days = _trial_days_for(selection)
    expand = "?expand[]=payment_method" if trial_days > 0 else ""
    setup_intent = await _stripe_get(f"/v1/setup_intents/{setup_intent_id}{expand}")
    method = setup_intent.get("payment_method")
    payment_method = method.get("id") if isinstance(method, dict) else method
    if not payment_method:
        # HARD failure, deliberately propagated (502 ⇒ the webhook does not ack ⇒ Stripe
        # redelivers). A completed setup session normally has this populated with no
        # `expand` at all (verified live), so the realistic cause is a SetupIntent still
        # `processing` — which settles on its own within Stripe's retry window. Creating
        # the subscription anyway would silently produce one with NO
        # `default_payment_method`: perfectly healthy-looking for the whole trial, then
        # unchargeable at the first invoice with no card on file and nobody watching.
        logger.error(
            "signup_setup_intent_without_payment_method",
            intent_id=str(intent_id),
            setup_intent_id=setup_intent_id,
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "setup_intent_without_payment_method")

    data: dict[str, str] = {
        "customer": stripe_customer_id,
        "proration_behavior": "none",
        # Same metadata the old `subscription_data[metadata][signup_intent_id]` put on the
        # Checkout-created subscription — kept identical so nothing downstream loses the
        # link back to the signup intent.
        "metadata[signup_intent_id]": str(intent_id),
        "default_payment_method": str(payment_method),
        **SAVE_PAYING_CARD,
        **FLEXIBLE_BILLING_MODE,
    }
    if tenant_id is not None:
        # Parity with `api/onboarding.py`'s restart branch: `_entitlement_for_event`
        # resolves `metadata.tenant_id` FIRST, so every later `customer.subscription.*`
        # event for this subscription resolves without depending on the
        # `stripe_customer_id` column — which the signup handler is still in the middle of
        # writing when Stripe fires `customer.subscription.created` for this very POST.
        # (Registration always links a tenant; guarded because the rest of this path is
        # defensive about a null `tenant_id` too.)
        data["metadata[tenant_id]"] = str(tenant_id)
    _append_subscription_items(data, selection)
    if trial_days > 0:
        card = method.get("card") if isinstance(method, dict) else None
        fingerprint = card.get("fingerprint") if isinstance(card, dict) else None
        if not isinstance(fingerprint, str) or not fingerprint:
            raise HTTPException(409, "trial_payment_method_not_supported")
        if not await _claim_signup_trial(session, intent_id, fingerprint, email, whatsapp_phone):
            # The setup screen promises a grace period. Repeated claims must go through
            # explicit paid checkout, so a reused card is never charged unexpectedly.
            raise HTTPException(409, "signup_trial_already_used")
        data["trial_period_days"] = str(trial_days)

    # DETERMINISTIC idempotency key — the SECOND line of defense, not the first. The
    # PRIMARY guard against minting a second subscription is local: `apply_stripe_event`'s
    # `processed_stripe_events` dedup row, plus the `intent.status == "completed"` check
    # the caller now performs BEFORE ever reaching this function. This key covers only the
    # narrow window neither of those can: our process dying after Stripe confirms the
    # subscription but before the commit that would have written both markers, which rolls
    # them back together and lets a redelivered event re-run this code from the top.
    # Stripe then returns the ORIGINAL object instead of creating a second one (verified
    # live: replaying the same key with identical params yields the same subscription, and
    # the customer still has exactly one). Note the key EXPIRES on Stripe's side after
    # ~24h while redeliveries continue for ~3 days — which is precisely why it cannot be
    # the primary guard and the caller's status check has to be.
    payload = await _stripe_post(
        "/v1/subscriptions", data, idempotency_key=f"signup-sub-{intent_id}"
    )
    logger.info(
        "signup_subscription_created",
        intent_id=str(intent_id),
        subscription_id=str(payload.get("id")),
        subscription_status=payload.get("status"),
    )
    return payload


async def _claim_signup_trial(
    session: AsyncSession, intent_id: UUID, fingerprint: str, email: str, phone: str
) -> bool:
    """Claim card and signup identities atomically, with retries for the same intent."""
    from brain_api.config import get_settings as current_settings

    card_key = hashlib.sha256(f"stripe-trial-card:{fingerprint}".encode()).hexdigest()
    secret = current_settings().SECRET_KEY.encode()
    digits = "".join(char for char in phone if char.isascii() and char.isdigit())
    if len(digits) in (10, 11):
        digits = f"55{digits}"
    identities = [f"email:{email.strip().lower()}"]
    if digits:
        identities.append(f"phone:{digits}")
    keys = [card_key]
    keys.extend(
        hmac.new(secret, f"stripe-trial:{identity}".encode(), hashlib.sha256).hexdigest()
        for identity in identities
    )
    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    async with session.begin_nested() as claim:
        for key in sorted(keys):
            await session.execute(
                insert(SignupTrialClaim)
                .values(identity_key=key, intent_id=intent_id)
                .on_conflict_do_nothing(index_elements=[SignupTrialClaim.identity_key])
            )
            owner = await session.get(SignupTrialClaim, key)
            if owner is None or owner.intent_id != intent_id:
                await claim.rollback()
                return False
    return True


def _fail_intent(intent: SignupIntent, reason: str, intent_id: UUID) -> None:
    """Mark a cold-signup intent permanently failed, WITHOUT raising and WITHOUT
    activating anything.

    Mirrors `services.signup.provision_tenant_from_intent`'s `tenant_missing` convention
    exactly (`status="failed"` + `failure_reason`, no exception): the webhook must still
    ack so Stripe stops redelivering an event that can never succeed, and
    `apply_stripe_event`'s own commit — the one that also writes the
    `processed_stripe_events` row — persists this state. Logged at ERROR, not WARNING:
    every reason that lands here is a paying buyer who did NOT get what they bought, which
    is an alert, not a note. `GET /public/onboarding-status` surfaces the row as
    `status: "failed"` (services/signup.py), so the browser stops spinning too.
    """
    intent.status = "failed"
    intent.failure_reason = reason
    logger.error("signup_activation_failed", intent_id=str(intent_id), reason=reason)


async def _apply_signup_intent_checkout(
    session: AsyncSession, obj: dict[str, Any]
) -> Tenant | None:
    """`checkout.session.completed` for a cold signup: CREATE the subscription, then
    ACTIVATE the tenant it implies.

    The session is `mode=setup` (card capture only), so the event carries a `setup_intent`
    and NO `subscription`: this function creates the real subscription itself first
    (`_create_subscription_for_signup` — a Stripe GET + POST, the documented exception to
    this module's "webhook applies are pure local-DB writes" rule), then hands the
    resulting subscription id AND payload to `services.signup.provision_tenant_from_intent`.
    Both Stripe calls happen BEFORE any local write, so a Stripe failure propagates out of
    the webhook with nothing half-committed and Stripe redelivers. An event that DOES carry
    a `subscription` (a subscription-mode session, i.e. anything predating this change or
    replayed from before it) keeps the old behavior verbatim.

    THE ORDER MATTERS: `intent.status == "completed"` is checked BEFORE anything is sent to
    Stripe, and an already-completed intent REUSES `intent.stripe_subscription_id` instead
    of re-creating. The local dedup (`processed_stripe_events` + this status check) is the
    PRIMARY idempotency guard; the deterministic `Idempotency-Key` inside
    `_create_subscription_for_signup` is a backstop for the sub-24h crash window only,
    because Stripe expires idempotency keys after ~24h while it keeps redelivering a
    failing webhook for ~3 days — a day-2 redelivery that re-POSTed would mint a SECOND,
    orphaned, double-billing subscription no local row points at.

    The tenant/user/inert-entitlement already exist (registration built them at the first
    card); provisioning only flips the entitlement to the purchased plan.

    Resolution: our own `metadata.signup_intent_id` (stamped at checkout,
    services/signup.create_checkout_session_for_intent), falling back to
    `client_reference_id`. An unresolvable/unknown id is logged and dropped — the event
    is still marked processed by the caller (a redelivery cannot do better).

    FAILURE HANDLING: a setup completion carrying no `customer`, or a permanent failure of
    the derive+create step (a 422/503 from `validate_selection` — e.g. `STRIPE_PRICE_MAP`
    was edited between checkout and webhook — which will not fix itself inside Stripe's
    retry window), marks the intent `failed` and ACKS. It never activates anything:
    handing out a full entitlement with no subscription behind it is silent, total,
    unmonitored revenue loss, and the buyer sees `status: "failed"` on
    `GET /public/onboarding-status` instead of an eternal spinner. A TRANSIENT Stripe
    failure (502) is re-raised instead, so the webhook 500s, Stripe redelivers, and the
    signup self-heals.

    Returns the freshly-ACTIVATED `Tenant` row so the caller can fire the
    secretaria-provisioning bridge post-commit — `None` when nothing was newly activated
    THIS call (unknown/unresolvable intent, a failed activation, or an already-completed
    intent replayed by a Stripe redelivery — the bridge must fire only once, not on every
    redelivery). The "newly this call" signal is the intent's status transition to
    "completed" (it is keyed on status, NOT `tenant_id`, which registration always sets).
    """
    # Local import: services.signup imports services.billing (validate_selection,
    # price_id_for, _stripe_post), so a module-level import here would cycle.
    from brain_api.services import signup as signup_service

    raw = (obj.get("metadata") or {}).get("signup_intent_id") or obj.get("client_reference_id")
    if not raw:
        logger.warning("stripe_signup_event_missing_intent_id")
        return None
    try:
        intent_id = UUID(str(raw))
    except ValueError:
        logger.warning("stripe_signup_event_bad_intent_id")
        return None

    intent = await session.scalar(
        select(SignupIntent)
        .where(SignupIntent.id == intent_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if intent is None:
        logger.warning("stripe_signup_event_unknown_intent", intent_id=str(intent_id))
        return None

    if intent.owner_account_id is not None and obj.get("id") != intent.stripe_session_id:
        logger.warning("stripe_signup_event_obsolete_session", intent_id=str(intent_id))
        return None
    if intent.status == "failed" and intent.failure_reason == SUPERSEDED_SIGNUP:
        # The clinic bought from the plans page instead (TASK-115 F1); its old signup page
        # was expired, so this is a stale delivery. Subscribing here would charge twice.
        logger.warning("stripe_signup_event_superseded", intent_id=str(intent_id))
        return None

    recovered_subscription = None
    if intent.owner_account_id is not None and intent.status != "completed":
        ent = await session.get(Entitlement, intent.tenant_id)
        if checkout_block_reason(ent):
            # A subscription.created webhook can commit before this handler after
            # a crash. Reconcile only a Stripe-verified subscription of THIS intent;
            # an unrelated active subscription must never be replaced or charged twice.
            candidate = await _stripe_get(f"/v1/subscriptions/{ent.stripe_subscription_id}")
            if (candidate.get("metadata") or {}).get("signup_intent_id") != str(intent_id):
                _fail_intent(intent, "has_active_subscription", intent_id)
                return None
            if candidate.get("id") != ent.stripe_subscription_id:
                raise HTTPException(502, "signup_subscription_mismatch")
            recovered_subscription = candidate

    stripe_customer_id = str(obj["customer"]) if obj.get("customer") else None
    stripe_subscription_id = str(obj["subscription"]) if obj.get("subscription") else None
    setup_intent_id = obj.get("setup_intent")
    subscription_payload: dict[str, Any] | None = recovered_subscription
    if recovered_subscription is not None:
        stripe_subscription_id = str(recovered_subscription["id"])
        stripe_customer_id = str(recovered_subscription["customer"])

    already_completed = intent.status == "completed"
    if already_completed:
        # A redelivery of an intent we already activated. NEVER re-POST to Stripe: the
        # subscription exists, its id is on the intent, and Stripe's idempotency key for it
        # may well have expired by now (see the docstring). Reuse, never re-create.
        stripe_subscription_id = intent.stripe_subscription_id or stripe_subscription_id
        logger.info("stripe_signup_event_replayed", intent_id=str(intent_id))
    elif stripe_subscription_id is None and setup_intent_id and stripe_customer_id:
        # Re-derive the purchase from the intent's own catalog_ids — the same derivation
        # `provision_tenant_from_intent` runs for entitlement state, and the same one
        # `create_checkout_session_for_intent` ran to fail fast at checkout time. The
        # duplication is pre-existing and deliberate: the intent, not the Stripe event, is
        # the source of truth for WHAT was bought.
        #
        # Two checkout sessions for ONE intent are reachable (nothing marks an intent as
        # "checkout started" — `create_checkout_session_for_intent` only refuses once the
        # intent has LEFT `pending_payment`, so an abandoned-and-retried checkout simply
        # overwrites `stripe_session_id`). If a buyer somehow completed BOTH, the two
        # sessions would carry DIFFERENT Customers and collide on this intent's single
        # idempotency key — Stripe answers that with a permanent "Keys for idempotent
        # requests can only be used with the same parameters" error (verified live). The
        # `already_completed` absorbs that: the second event finds the intent completed
        # and never calls Stripe. The intent row lock above serializes concurrent events;
        # personal checkouts also reuse one open session instead of opening parallel ones.
        plan_id = signup_service._plan_id_of(intent.catalog_ids)
        addon_ids = [cid for cid in intent.catalog_ids if cid in catalog.ADDON_IDS]
        try:
            selection = validate_selection(plan_id, addon_ids)
            subscription_payload = await _create_subscription_for_signup(
                session,
                intent_id=intent.id,
                tenant_id=intent.tenant_id,
                selection=selection,
                stripe_customer_id=stripe_customer_id,
                setup_intent_id=str(setup_intent_id),
                email=intent.email,
                whatsapp_phone=intent.whatsapp_phone,
            )
        except HTTPException as exc:
            # Named, greppable ERROR — without this a failure here was an untraceable
            # 500 repeating for three days with nothing in it identifying the signup.
            logger.error(
                "signup_subscription_create_failed",
                intent_id=str(intent_id),
                plan_id=plan_id,
                upstream_status=exc.status_code,
                detail=str(exc.detail),
            )
            if exc.status_code == status.HTTP_502_BAD_GATEWAY:
                # TRANSIENT (Stripe unreachable/erroring, or a SetupIntent still
                # settling): propagate so the webhook does NOT ack and Stripe redelivers.
                # Nothing local has been written yet, so this self-heals cleanly.
                raise
            # PERMANENT (422 unknown plan/add-on, 503 price_not_configured or Stripe not
            # configured at all): redelivering for three days cannot fix a config problem,
            # so fail the intent visibly and ack.
            reason = str(exc.detail) if exc.status_code == 409 else "subscription_create_failed"
            _fail_intent(intent, reason, intent_id)
            return None
        stripe_subscription_id = str(subscription_payload["id"])
    elif stripe_subscription_id is None and setup_intent_id:
        # A setup session with no `customer`. With `customer_creation=always` on the
        # session (services/signup.py) this is now UNREACHABLE — which is exactly why it
        # must be LOUD rather than degrade: it would mean Stripe changed behavior or the
        # session was built without that parameter, and the old degrade path handed the
        # tenant a full entitlement (`status="active"`, products ON) with no subscription
        # and no customer — a working product, permanently free, with a 200 on the webhook
        # and nothing anywhere saying so. Fail the intent instead: nothing is activated,
        # the buyer sees `failed` on the onboarding poll, and the error names the intent.
        _fail_intent(intent, "stripe_customer_missing", intent_id)
        return None

    await signup_service.provision_tenant_from_intent(
        session,
        intent,
        stripe_customer_id=stripe_customer_id,
        stripe_subscription_id=stripe_subscription_id,
        subscription_payload=subscription_payload,
    )
    # Fire the bridge only when THIS call is the one that activated the intent (status went
    # completed just now). Already-completed (redelivery) or failed (tenant_missing) -> None.
    if already_completed or intent.status != "completed":
        return None
    return await session.get(Tenant, intent.tenant_id)


async def _apply_precheck_topup_checkout(
    session: AsyncSession, ent: Entitlement, obj: dict[str, Any], metadata: dict[str, Any]
) -> None:
    """Grant a PreCheck top-up credit for a completed ONE-OFF `mode=payment` Checkout
    Session (`metadata.kind == "precheck_topup"`).

    `amount` comes from `metadata.quantity` — the quantity the doctor actually bought,
    stamped at purchase time by `create_precheck_topup_checkout_session` and NEVER
    re-read from live settings, so a later `PRECHECK_TOPUP_MIN_QUANTITY`/`MAX_QUANTITY`
    change can't retroactively change what an already-paid purchase grants (and the grant
    is always exactly what was charged, since Stripe billed that same line-item
    quantity). The credit NEVER expires (`expires_at=None`, TASK-119): it is spent only by
    consultations beyond the monthly quota (`precheck_billing.consume_topup_credits`) and
    what is left carries over month after month.

    Idempotency: `processed_stripe_events` (this event's own dedup row, inserted by
    `apply_stripe_event` in the SAME transaction) is the PRIMARY guard — a redelivery of
    the SAME `event.id` never reaches this function twice. This is a BELT-AND-BRACES
    second guard against the narrower case of Stripe (or a manual dashboard resend)
    completing the SAME Checkout Session under a genuinely DIFFERENT `event.id`:
    `stripe_checkout_session_id` is UNIQUE, so a duplicate insert is caught via a
    SAVEPOINT (nested transaction) and treated as a no-op replay — the OUTER transaction
    (carrying the `processed_stripe_events` row) is committed either way.
    """
    try:
        quantity = int(metadata.get("quantity") or 0)
    except (TypeError, ValueError):
        quantity = 0
    session_id = obj.get("id")
    if quantity <= 0 or not session_id:
        logger.warning(
            "precheck_topup_grant_skipped",
            tenant_id=str(ent.tenant_id),
            quantity=metadata.get("quantity"),
            has_session_id=bool(session_id),
        )
        return

    credit = PrecheckTopupCredit(
        tenant_id=ent.tenant_id,
        amount=quantity,
        amount_total_cents=obj.get("amount_total"),
        currency=obj.get("currency"),
        stripe_checkout_session_id=str(session_id),
        expires_at=None,
    )
    try:
        async with session.begin_nested():
            session.add(credit)
            await session.flush()
    except IntegrityError:
        logger.info(
            "precheck_topup_replay_ignored",
            tenant_id=str(ent.tenant_id),
            stripe_checkout_session_id=str(session_id),
        )
    else:
        logger.info(
            "precheck_topup_granted",
            tenant_id=str(ent.tenant_id),
            amount=quantity,
            stripe_checkout_session_id=str(session_id),
        )


def _reset_markers_if_subscription_changed(ent: Entitlement, new_subscription_id: str) -> bool:
    """Reset `charge_hardened_at`/`cancel_scheduled_at` to `None` when a NEW (non-null,
    different) subscription id is about to replace an existing one on this entitlement.
    Returns whether it actually reset (a genuine subscription CHANGE, not a redelivery of
    the same id) — Task 2's callers use this to know whether to ALSO restart the tenant's
    Meta/WABA acceptance test window (`_restart_test_window` below): a brand-new
    subscription is a fresh test window, same rationale as the marker reset itself.

    Both markers describe the lifecycle of the SUBSCRIPTION they were applied to, not
    the tenant — a resubscription (cancel -> resubscribe) starts an entirely new trial
    lifecycle. Empirically confirmed bug this guards against: without this reset, a
    tenant's SECOND subscription would inherit the first one's `charge_hardened_at`/
    `cancel_scheduled_at`, permanently disabling both `harden_charge` (idempotency check
    short-circuits on the stale marker) and `trial_will_end` scheduling (same) for that
    tenant — the new trial would run out with NOTHING protecting it, and the tenant
    would simply get charged whether or not they ever activated. A redelivery of the
    SAME subscription id must NOT reset anything (checked via inequality, not presence).
    """
    if ent.stripe_subscription_id is not None and ent.stripe_subscription_id != new_subscription_id:
        ent.charge_hardened_at = None
        ent.cancel_scheduled_at = None
        return True
    return False


async def _restart_test_window(session: AsyncSession, tenant_id: UUID) -> None:
    """Restart a tenant's Meta/WABA acceptance test window (Task 2) alongside a genuine
    subscription-id change (`_reset_markers_if_subscription_changed` returning `True`): a
    brand-new subscription starts a fresh window, the same effect
    `POST /doctor/onboarding/test-window/restart` produces for a manual re-checkout.
    Defensive no-op if the tenant row is somehow missing — must never block the webhook.
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:  # pragma: no cover - defensive; an entitlement always has a tenant row.
        logger.warning("test_window_restart_tenant_missing", tenant_id=str(tenant_id))
        return
    tenant.test_window_started_at = datetime.now(UTC)
    tenant.test_window_notified_at = None


async def _record_subscription_deletion(
    session: AsyncSession, subscription_id: str, event_created: int | None
) -> None:
    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    await session.execute(
        insert(StripeSubscriptionEventOrder)
        .values(subscription_id=subscription_id, event_created=event_created or 0, deleted=True)
        .on_conflict_do_update(
            index_elements=[StripeSubscriptionEventOrder.subscription_id],
            set_={"deleted": True},
        )
    )


def _is_stale_subscription_event(ent: Entitlement, sub_id: str | None, *, deleted: bool) -> bool:
    """True when a subscription event names a subscription that is NOT the tenant's current one.

    Applying it would let an OLD subscription rewrite (or, for `deleted`, cancel) the state of
    the current one — e.g. `restart_test_window` re-creates the subscription, and Stripe later
    delivers the old one's `deleted`. A `deleted` for another id is stale whenever the tenant
    has a current subscription; a `created/updated` for another id is stale only while the
    current one is still LIVE (after it died, a different id is a legitimate re-subscription).
    An event with no `id` is never stale (the minimal legacy shape).
    """
    if not sub_id or not ent.stripe_subscription_id or sub_id == ent.stripe_subscription_id:
        return False
    if deleted:
        return True
    return ent.status in LIVE_SUBSCRIPTION_STATUSES


async def _linked_subscription_is_live(session: AsyncSession, ent: Entitlement) -> bool:
    """Whether Stripe still has `ent.stripe_subscription_id` alive. Asks Stripe instead of
    trusting `ent.status`: a checkout completion links the id before the subscription events
    that set the status are applied. An id Stripe does not know (left over from other keys)
    is not alive."""
    if not ent.stripe_subscription_id:
        return False
    last_event = await session.get(StripeSubscriptionEventOrder, ent.stripe_subscription_id)
    if last_event is not None and last_event.deleted:
        return False
    current = await _stripe_get(
        f"/v1/subscriptions/{quote(ent.stripe_subscription_id, safe='')}", missing_ok=True
    )
    return _STATUS_MAP.get(str(current.get("status"))) in LIVE_SUBSCRIPTION_STATUSES


async def _cancel_if_duplicate_checkout(
    session: AsyncSession, ent: Entitlement, obj: dict[str, Any]
) -> bool:
    """True when a completed `existing_tenant` subscription checkout is the clinic's SECOND
    live subscription (two checkouts opened, both paid): it is canceled at Stripe and the row
    keeps the first one. Runs under the entitlement row lock.

    Canceling stops the renewals; the duplicate's first payment is then refunded
    (`_refund_duplicate_first_payment`, owner decision 2026-12-11). A failed CANCEL
    propagates, so the event is not acked and Stripe redelivers; a failed REFUND never
    undoes the cancel — it logs ERROR `duplicate_subscription_refund_failed` for a person.
    """
    new_id = str(obj.get("subscription") or "")
    if (obj.get("metadata") or {}).get("kind") != "existing_tenant":
        return False
    if not new_id or new_id == ent.stripe_subscription_id:
        return False
    if not await _linked_subscription_is_live(session, ent):
        return False
    path = f"/v1/subscriptions/{quote(new_id, safe='')}"
    if (await _stripe_get(path)).get("status") not in ("canceled", "incomplete_expired"):
        await _stripe_delete(path)
    # Late events of the duplicate must never repoint the row to it.
    await _record_subscription_deletion(session, new_id, None)
    logger.warning(
        "duplicate_subscription_canceled",
        tenant_id=str(ent.tenant_id),
        session_id=str(obj.get("id") or ""),
        subscription_id=new_id,
        kept_subscription_id=ent.stripe_subscription_id,
    )
    await _refund_duplicate_first_payment(str(ent.tenant_id), new_id)
    return True


async def _refund_duplicate_first_payment(tenant_id: str, subscription_id: str) -> None:
    """Refund what a duplicate subscription already charged: its latest invoice, when it is
    `paid` with an amount above zero. Never raises — the cancel already happened and must
    stand; any failure logs ERROR `duplicate_subscription_refund_failed` (ids only) so a
    person refunds by hand.

    Never twice: a payment that already has a refund is skipped, and the refund is created
    with a key fixed by invoice + payment, so a retry gets Stripe's original refund back.
    The live restricted key needs write permission on Refunds.
    """
    invoice_id = ""
    try:
        sub = await _stripe_get(
            f"/v1/subscriptions/{quote(subscription_id, safe='')}?expand[]=latest_invoice.payments"
        )
        invoice = sub.get("latest_invoice")
        if not isinstance(invoice, dict):
            return
        invoice_id = str(invoice.get("id") or "")
        if invoice.get("status") != "paid" or int(invoice.get("amount_paid") or 0) <= 0:
            return
        payments = (invoice.get("payments") or {}).get("data") or []
        intents = [
            str(p["payment"]["payment_intent"])
            for p in payments
            if p.get("status") == "paid"
            and (p.get("payment") or {}).get("type") == "payment_intent"
            and (p.get("payment") or {}).get("payment_intent")
        ]
        if not intents:
            raise ValueError("paid_invoice_without_payment_intent")
        for intent in intents:
            already = await _stripe_get(f"/v1/refunds?payment_intent={quote(intent, safe='')}")
            if already.get("data"):
                continue
            refund = await _stripe_post(
                "/v1/refunds",
                {
                    "payment_intent": intent,
                    "reason": "duplicate",
                    "metadata[tenant_id]": tenant_id,
                    "metadata[subscription_id]": subscription_id,
                },
                idempotency_key=f"duplicate-refund-{invoice_id}-{intent}",
            )
            logger.warning(
                "duplicate_subscription_refunded",
                tenant_id=tenant_id,
                subscription_id=subscription_id,
                invoice_id=invoice_id,
                payment_intent_id=intent,
                refund_id=str(refund.get("id") or ""),
                amount=int(refund.get("amount") or invoice.get("amount_paid") or 0),
            )
    except Exception as exc:  # noqa: BLE001 — the cancel stands; a person refunds by hand
        logger.error(
            "duplicate_subscription_refund_failed",
            tenant_id=tenant_id,
            subscription_id=subscription_id,
            invoice_id=invoice_id,
            error_type=type(exc).__name__,
        )


async def _apply_tenant_setup_checkout(
    session: AsyncSession, ent: Entitlement, obj: dict[str, Any]
) -> bool:
    """`checkout.session.completed` for an EXISTING tenant's setup-mode checkout (yearly plan,
    `metadata.kind == "existing_tenant_setup"`, TASK-115): create — or, on a redelivery,
    reuse — the subscription the saved card pays for, and apply it to `ent`.

    Runs under the entitlement row lock `apply_stripe_event` already holds. Returns True when
    a subscription was created or reused and applied (the caller then fires the provisioning
    bridges post-commit); False when the event is acked with nothing applied.

    - WHAT was bought is re-derived from `metadata.catalog_ids` through `validate_selection`
      (allow-list; no amount or price id is ever read from the event). Both log ERROR
      `tenant_setup_checkout_failed`. A 422 (unknown/tampered ids) is acked, nothing is
      created or charged. A 5xx (503 `price_not_configured:*`) propagates: not acked, so
      Stripe redelivers once the price map is fixed (fail closed, spec §7.2).
    - Reuse first: a subscription of this customer whose `metadata.checkout_session_id` is
      this session was already created by an earlier delivery (crash before commit, or a
      redelivery after the 24 h idempotency window) — never POST a second one.
    - Otherwise the one-subscription guard (`checkout_block_reason`) still applies: a live
      subscription linked meanwhile → ERROR `tenant_setup_checkout_blocked` and ack (the card
      stays saved, nothing is charged).
    - The SetupIntent's `payment_method` is required: missing → 502 propagates so Stripe
      redelivers (same as the cold signup). No trial (parity with the monthly
      subscription-mode checkout, which has none).
    Every Stripe call happens before any local write; an exception rolls everything back.
    """
    tenant_id = str(ent.tenant_id)
    session_id = str(obj.get("id") or "")
    raw_ids = str((obj.get("metadata") or {}).get("catalog_ids") or "")
    catalog_ids = [cid.strip() for cid in raw_ids.split(",")]
    try:
        if not catalog_ids[0] or any(not cid for cid in catalog_ids):
            raise HTTPException(422, "catalog_ids_missing")
        selection = validate_selection(catalog_ids[0], catalog_ids[1:])
    except HTTPException as exc:
        logger.error(
            "tenant_setup_checkout_failed",
            tenant_id=tenant_id,
            session_id=session_id,
            reason=str(exc.detail),
        )
        if exc.status_code >= 500:
            # Fail closed (spec §7.2): a 503 `price_not_configured:*` is a config gap, not a
            # bad purchase. The card is saved but no subscription exists, so an ack would lose
            # the purchase; propagate (no ack, dedup row rolled back) so Stripe redelivers.
            raise
        return False

    customer = str(obj["customer"]) if obj.get("customer") else None
    if not session_id or customer is None:
        logger.error(
            "tenant_setup_checkout_failed",
            tenant_id=tenant_id,
            session_id=session_id,
            reason="session_or_customer_missing",
        )
        return False

    listed = await _stripe_get(
        f"/v1/subscriptions?customer={quote(customer, safe='')}&status=all&limit=20"
    )
    payload = next(
        (
            sub
            for sub in (listed.get("data") or [])
            if isinstance(sub, dict)
            and (sub.get("metadata") or {}).get("checkout_session_id") == session_id
        ),
        None,
    )
    if payload is not None:
        logger.info(
            "tenant_setup_checkout_reused",
            tenant_id=tenant_id,
            session_id=session_id,
            subscription_id=str(payload.get("id")),
        )
    else:
        block = checkout_block_reason(ent)
        if block is None and await _linked_subscription_is_live(session, ent):
            block = HAS_ACTIVE_SUBSCRIPTION
        if block is not None:
            if not ent.stripe_customer_id:
                ent.stripe_customer_id = customer
            logger.error(
                "tenant_setup_checkout_blocked",
                tenant_id=tenant_id,
                session_id=session_id,
                reason=block,
            )
            return False
        from brain_api.services import pending_payment

        if await pending_payment.is_pending(ent):
            # Two card pages opened before either finished: the first invoice is still payable.
            logger.error(
                "tenant_setup_checkout_blocked",
                tenant_id=tenant_id,
                session_id=session_id,
                reason="payment_pending",
            )
            return False
        setup_intent_id = obj.get("setup_intent")
        if not setup_intent_id:
            logger.error(
                "tenant_setup_checkout_failed",
                tenant_id=tenant_id,
                session_id=session_id,
                reason="setup_intent_missing",
            )
            return False
        setup_intent = await _stripe_get(
            f"/v1/setup_intents/{quote(str(setup_intent_id), safe='')}"
        )
        method = setup_intent.get("payment_method")
        payment_method = method.get("id") if isinstance(method, dict) else method
        if not payment_method:
            # Same as the cold signup: most likely a SetupIntent still settling. Propagate
            # (no ack) so Stripe redelivers; never create a subscription with no card.
            logger.error(
                "tenant_setup_checkout_without_payment_method",
                tenant_id=tenant_id,
                session_id=session_id,
            )
            raise HTTPException(status.HTTP_502_BAD_GATEWAY, "setup_intent_without_payment_method")
        data: dict[str, str] = {
            "customer": customer,
            "default_payment_method": str(payment_method),
            "proration_behavior": "none",
            # `_entitlement_for_event` resolves every later subscription event by this.
            "metadata[tenant_id]": tenant_id,
            # The reuse key above: finds this subscription again on any redelivery.
            "metadata[checkout_session_id]": session_id,
            **SAVE_PAYING_CARD,
            **FLEXIBLE_BILLING_MODE,
        }
        _append_subscription_items(data, selection)
        payload = await _stripe_post(
            "/v1/subscriptions", data, idempotency_key=f"tenant-sub-{session_id}"
        )
        logger.info(
            "tenant_setup_subscription_created",
            tenant_id=tenant_id,
            session_id=session_id,
            subscription_id=str(payload.get("id")),
            subscription_status=payload.get("status"),
        )

    sub_id = str(payload.get("id") or "")
    if not sub_id:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "subscription_without_id")
    if payload.get("status") not in ("active", "trialing"):
        # Review M3: the off-session first invoice needed 3DS / was declined. Nothing is
        # granted (the status maps to `inactive`, fail closed) but the buyer already saw the
        # success page: ERROR so someone follows up (UX decided in Plan 5).
        logger.error(
            "tenant_setup_subscription_incomplete",
            tenant_id=tenant_id,
            session_id=session_id,
            subscription_id=sub_id,
            subscription_status=str(payload.get("status")),
        )
    last_event = await session.get(StripeSubscriptionEventOrder, sub_id)
    if last_event is not None and last_event.deleted:
        # Already deleted: its own webhook owns the row; never let this one rewrite it.
        logger.warning(
            "stripe_event_stale_subscription",
            event_type="checkout.session.completed",
            tenant_id=tenant_id,
            subscription_id=sub_id,
        )
        return False
    if _is_stale_subscription_event(ent, sub_id, deleted=False):
        # Another live subscription is the tenant's current one: never let this one rewrite
        # it. ERROR, not WARNING: this subscription may still be live and billing too.
        logger.error(
            "tenant_setup_checkout_failed",
            tenant_id=tenant_id,
            session_id=session_id,
            subscription_id=sub_id,
            reason="other_live_subscription",
        )
        return False

    restart_window = _reset_markers_if_subscription_changed(ent, sub_id)
    # Reads the OLD `stripe_subscription_id`, so it runs before the id is overwritten.
    applied = apply_subscription_state(ent, payload)
    ent.stripe_customer_id = customer
    ent.stripe_subscription_id = sub_id
    if restart_window or applied.secretaria_newly_paid:
        await _restart_test_window(session, ent.tenant_id)
    logger.info(
        "tenant_setup_checkout_applied",
        tenant_id=tenant_id,
        session_id=session_id,
        subscription_id=sub_id,
        plan=selection.plan_id,
    )
    return True


async def apply_stripe_event(
    session: AsyncSession,
    event_id: str,
    event_type: str,
    obj: dict[str, Any],
    *,
    event_created: int | None = None,
) -> bool:
    """Apply one verified Stripe event to the local entitlement. Returns False for a
    duplicate (already-processed `event_id`). Commits marker + mutation TOGETHER.

    Handled types (everything else is marked processed and ignored):
    - checkout.session.completed        -> link stripe_customer_id / subscription_id
      (or, for a cold-signup checkout — `metadata.kind == "signup_intent"` — CREATE the
      subscription the `mode=setup` session's saved card implies and then ACTIVATE the
      already-registered tenant's inert entitlement, via `_apply_signup_intent_checkout`;
      for an existing tenant's yearly checkout — `metadata.kind == "existing_tenant_setup"` —
      create or reuse the subscription under the row lock, via `_apply_tenant_setup_checkout`)
    - customer.subscription.created/updated -> per-family recompute through
      apply_subscription_state,
      merged with manual products; events for another live subscription are ignored
    - customer.subscription.deleted     -> paid products OFF, manual products kept (stale-id guard)
    - customer.subscription.trial_will_end -> after a row-locked re-read + a LIVE Stripe
      GET verify the subscription is still genuinely trialing, schedule a Stripe
      `cancel_at` for a secretarIA-bearing plan that never activated (§13.6); no-op once
      hardened/already scheduled/not still trialing (locally or live)/plan doesn't
      enable secretarIA
    - invoice.payment_failed            -> status=past_due
    - invoice.paid                      -> past_due recovers to active
    """
    if (
        event_type == "checkout.session.completed"
        and (obj.get("metadata") or {}).get("kind") in ("signup_intent", EXISTING_TENANT_SETUP)
        and session.bind.dialect.name == "postgresql"
    ):
        # Serialize the same delivery BEFORE autoflush inserts its dedup marker.
        # Intent locks below also serialize distinct events for one payment.
        key = int.from_bytes(hashlib.sha256(event_id.encode()).digest()[:8], signed=True)
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    if await session.get(ProcessedStripeEvent, event_id) is not None:
        return False
    session.add(ProcessedStripeEvent(id=event_id, event_type=event_type))

    sub_id = (
        str(obj["id"])
        if event_type.startswith("customer.subscription.") and obj.get("id")
        else None
    )

    if (
        event_type == "checkout.session.completed"
        and (obj.get("metadata") or {}).get("kind") == "signup_intent"
    ):
        provisioned_tenant = await _apply_signup_intent_checkout(session, obj)
        await session.commit()
        logger.info("stripe_event_applied", event_type=event_type, kind="signup_intent")
        if provisioned_tenant is not None:
            activated_tenant_id = provisioned_tenant.id
            # The lead goes first: nothing redelivers this branch, and provisioning is slow
            # network I/O that may poison or outlive the session.
            await inbound_leads.mark_subscribed(session, tenant_id=activated_tenant_id)
            from brain_api.services import pending_payment

            await pending_payment.notify_managers(session, activated_tenant_id)
            # Provision only enabled products. The bridges retry independently of Stripe
            # after commit. The import stays local because onboarding_sync also uses billing.
            from brain_api.services import onboarding_sync

            await onboarding_sync.ensure_products_provisioned(session, activated_tenant_id)
        return True

    ent = await _entitlement_for_event(session, obj)
    if ent is None:
        if event_type == "customer.subscription.deleted" and sub_id:
            await _record_subscription_deletion(session, sub_id, event_created)
        # Unresolvable tenant: mark processed (a redelivery cannot do better) + log.
        logger.warning("stripe_event_unresolved_tenant", event_type=event_type)
        await session.commit()
        return True

    if event_type in (
        "checkout.session.completed",
        "customer.subscription.created",
        "customer.subscription.updated",
        "customer.subscription.deleted",
        # TASK-093: the invoice events change `status` too, and Stripe sends
        # `invoice.payment_failed` together with `customer.subscription.updated`; both must
        # read the state under the same row lock or both would see the change as theirs
        # and mail the gestores twice (FOR UPDATE: real lock on Postgres, no-op on SQLite).
        "invoice.payment_failed",
        "invoice.paid",
    ):
        ent = await session.get(
            Entitlement, ent.tenant_id, with_for_update=True, populate_existing=True
        )

    if event_type == "customer.subscription.deleted" and sub_id:
        # Always record terminal status, even when the clinic has since resubscribed.
        await _record_subscription_deletion(session, sub_id, event_created)

    # TASK-093: the payment state BEFORE this event — the gestores are mailed once per
    # CHANGE into overdue/canceled, never per (re)delivery (see the end of this function).
    payment_before = payment_state_for(ent.status, ent.secretaria_enabled)
    provision_after_commit = event_type in (
        "customer.subscription.created",
        "customer.subscription.updated",
    )

    if event_type == "checkout.session.completed":
        metadata = obj.get("metadata") or {}
        if metadata.get("kind") == "precheck_topup":
            # One-off avulso top-up purchase (mode=payment): grant the credit. This session
            # shape carries no `subscription` and reuses the tenant's EXISTING
            # `stripe_customer_id`, so the generic link-ids fallback below does not apply
            # to it at all — handled BEFORE that fallback, not after.
            await _apply_precheck_topup_checkout(session, ent, obj, metadata)
        elif metadata.get("kind") == EXISTING_TENANT_SETUP:
            # Yearly plan from an existing account (TASK-115): a setup-mode session with no
            # `subscription`; the subscription is created here, under this row lock, BEFORE
            # (never through) the generic link-ids fallback below.
            provision_after_commit = await _apply_tenant_setup_checkout(session, ent, obj)
        elif await _cancel_if_duplicate_checkout(session, ent, obj):
            pass  # second live subscription: canceled, nothing on the row changes
        else:
            if obj.get("customer"):
                ent.stripe_customer_id = str(obj["customer"])
            if obj.get("subscription"):
                new_subscription_id = str(obj["subscription"])
                last_event = await session.get(StripeSubscriptionEventOrder, new_subscription_id)
                if last_event is None or not last_event.deleted:
                    if _reset_markers_if_subscription_changed(ent, new_subscription_id):
                        # A genuine subscription-id change restarts the test window too.
                        await _restart_test_window(session, ent.tenant_id)
                    ent.stripe_subscription_id = new_subscription_id
            # Plan/status recompute rides the subscription.* events Stripe sends alongside.

    elif event_type in ("customer.subscription.created", "customer.subscription.updated"):
        last_event = await session.get(StripeSubscriptionEventOrder, sub_id) if sub_id else None
        stale_order = last_event is not None and (
            last_event.deleted
            or (event_created is not None and event_created < last_event.event_created)
        )
        formerly_canceled = sub_id == ent.stripe_subscription_id and ent.status == "canceled"
        # A new subscription linked by `checkout.session.completed` before any of its events:
        # the `canceled` is the previous one's. Never applied here + alive at Stripe = not dead.
        if formerly_canceled and last_event is None:
            formerly_canceled = not await _linked_subscription_is_live(session, ent)
        if (
            stale_order
            or formerly_canceled
            or _is_stale_subscription_event(ent, sub_id, deleted=False)
            # Another id while the local status is not live yet: only Stripe knows whether
            # the linked one is alive. Taking over would hide a second payment from
            # `_cancel_if_duplicate_checkout`.
            or (
                sub_id
                and sub_id != ent.stripe_subscription_id
                and await _linked_subscription_is_live(session, ent)
            )
        ):
            logger.warning(
                "stripe_event_stale_subscription",
                event_type=event_type,
                tenant_id=str(ent.tenant_id),
                subscription_id=sub_id,
            )
        else:
            if sub_id and event_created is not None:
                if last_event is None:
                    session.add(
                        StripeSubscriptionEventOrder(
                            subscription_id=sub_id, event_created=event_created, deleted=False
                        )
                    )
                elif event_created == last_event.event_created:
                    # Stripe's timestamp has only second resolution. Resolve ambiguous
                    # ordering against the live object instead of guessing by event id.
                    obj = await _stripe_get(f"/v1/subscriptions/{sub_id}")
                else:
                    last_event.event_created = event_created
            if obj.get("customer"):
                ent.stripe_customer_id = str(obj["customer"])
            # Task 2: a genuine subscription-id change restarts the test window too.
            restart_window = bool(sub_id) and _reset_markers_if_subscription_changed(ent, sub_id)
            # Reads the OLD `stripe_subscription_id` (was this subscription already paying
            # for secretarIA?), so it runs BEFORE the id below is overwritten.
            applied = apply_subscription_state(ent, obj)
            if sub_id:
                ent.stripe_subscription_id = sub_id
            # TASK-115: a first charge never completed leaves a dead subscription. A manual
            # grant keeps the row `active`, which would read as live and block every purchase.
            if obj.get("status") == "incomplete_expired" and ent.manual_products:
                ent.stripe_subscription_id = None
            # secretarIA newly covered by a subscription on a clinic that already had a
            # product (added to a PreCheck subscription, or a courtesy clinic starting to
            # pay) = a fresh Meta/WABA test window. PreCheck added to secretarIA never is.
            if restart_window or applied.secretaria_newly_paid:
                await _restart_test_window(session, ent.tenant_id)

    elif event_type == "customer.subscription.deleted":
        # Billing-managed access ends with the subscription; an admin can still
        # manually re-enable via PATCH (§11) if commercially warranted. Products the clinic
        # holds outside Stripe (`manual_products`) survive; the paid ones switch off.
        if _is_stale_subscription_event(ent, sub_id, deleted=True):
            logger.warning(
                "stripe_event_stale_subscription",
                event_type=event_type,
                tenant_id=str(ent.tenant_id),
                subscription_id=sub_id,
            )
        else:
            apply_subscription_state(ent, obj, deleted=True)

    elif event_type == "customer.subscription.trial_will_end":
        # Stripe fires this BOTH ~3 days before a subscription's scheduled trial end AND
        # immediately when a trial is ended right now (trial_end="now") — which is
        # exactly what harden_charge does on activation. Cheap short-circuit BEFORE any
        # row lock / Stripe call: an immediate-end firing reports a non-"trialing" status
        # right on the event's own subscription object, so most stale firings are
        # skipped here for free. This is NOT the authoritative check by itself anymore
        # (an unverified assumption about what Stripe embeds in the event payload) — the
        # locked re-read + live refetch below are.
        if obj.get("status") == "trialing":
            # Row-lock + fresh read: harden_charge (below) ALSO locks this same row
            # before writing its own markers. Locking here serializes the two critical
            # sections, so a trial_will_end redelivery racing harden_charge's own
            # trial_end="now" firing of THIS SAME event type can never be evaluated
            # against a pre-harden snapshot — it blocks until harden's commit lands, and
            # then sees charge_hardened_at already set. FOR UPDATE is a no-op on SQLite
            # (tests unaffected) and a real row lock on Postgres. Kept as a SEPARATE
            # name from `ent` (rather than reassigning it) so the outer `ent` used by
            # the function's final logging line stays valid even in the
            # near-impossible case this re-read finds no row.
            locked_ent = await session.get(
                Entitlement, ent.tenant_id, with_for_update=True, populate_existing=True
            )
            # Guard meanings (evaluated on the FRESH, locked state): `status` not
            # "trialing" -> nothing to schedule; `charge_hardened_at` set -> tenant
            # already activated/paying, never touch it; `cancel_scheduled_at` set -> a
            # cancel_at is already scheduled (idempotency) — re-issuing the identical
            # value would be harmless but the redundant Stripe call is skipped.
            if (
                locked_ent is not None
                and locked_ent.status == "trialing"
                and locked_ent.charge_hardened_at is None
                and locked_ent.cancel_scheduled_at is None
                and locked_ent.stripe_subscription_id
            ):
                # Coexistence-conditional billing (FIX 4) applies ONLY to plans that
                # enable the secretarIA product. A PreCheck-only plan has no WhatsApp/
                # Coexistence component and structurally can never reach 'ativo'
                # (harden_charge fires only from secretarIA onboarding) — without this
                # gate, a happily-paying PreCheck customer's trial would get auto-
                # cancelled. An unresolved plan (None) is treated the same way: fail
                # toward charging a possibly-legit subscription, never toward killing
                # one.
                plan = catalog.get_plan(locked_ent.plan)
                if plan is not None and plan.secretaria:
                    # Live-subscription verification: covers the residual hole where
                    # harden_charge's Stripe call SUCCEEDED but its own DB commit then
                    # FAILED (local markers stay None even though the trial already
                    # ended on Stripe's side). The live object is the authority here —
                    # not the locked-but-possibly-stale local row, and NOT anything the
                    # event payload claims. Require the live trial_end to be more than an
                    # hour out so a subscription that is trialing-but-about-to-end isn't
                    # raced the other way either.
                    live = await _stripe_get(
                        f"/v1/subscriptions/{locked_ent.stripe_subscription_id}"
                    )
                    live_trial_end = live.get("trial_end")
                    if (
                        live.get("status") == "trialing"
                        and live_trial_end
                        and live_trial_end > datetime.now(UTC).timestamp() + 3600
                    ):
                        # Deliberately NO try/except anywhere in this branch (unlike
                        # harden_charge's fail-soft): a failure here must PROPAGATE so
                        # the webhook 500s and Stripe redelivers on its own ~3-day retry
                        # schedule (matches this event's lead time before trial end).
                        # harden_charge has another trigger to retry on (the next
                        # config-status refresh); this handler has none — swallowing the
                        # error here would silently lose the cancellation forever.
                        await _stripe_post(
                            f"/v1/subscriptions/{locked_ent.stripe_subscription_id}",
                            {
                                "cancel_at": str(int(live_trial_end)),
                                "proration_behavior": "none",
                            },
                        )
                        locked_ent.cancel_scheduled_at = datetime.now(UTC)

    elif event_type == "invoice.payment_failed":
        # A declined FIRST invoice is not a clinic in arrears: nothing was ever granted and
        # the subscription stays `incomplete` (services/pending_payment.py, TASK-115).
        if obj.get("billing_reason") != "subscription_create":
            ent.status = "past_due"

    elif event_type == "invoice.paid":
        if ent.status == "past_due":
            ent.status = "active"

    payment_after = payment_state_for(ent.status, ent.secretaria_enabled)
    status_after = ent.status
    tenant_id = ent.tenant_id
    await session.commit()
    logger.info("stripe_event_applied", event_type=event_type, tenant_id=str(tenant_id))

    if payment_after != payment_before and payment_after in ("overdue", "canceled"):
        await _notify_payment_problem(session, tenant_id, payment_after)
    if (
        event_type == "checkout.session.completed"
        and (obj.get("metadata") or {}).get("kind") == EXISTING_TENANT_SETUP
        and provision_after_commit
    ):
        from brain_api.services import pending_payment

        await pending_payment.notify_managers(session, tenant_id)

    if provision_after_commit:
        # Uma troca de plano pode LIGAR um produto que o signup não tinha (só-PreCheck ->
        # plano com secretarIA). Mesmas pontes do checkout acima; no-op quando já
        # carimbado ou desligado, nunca levanta — um webhook não pode cair por isso.
        # Também após a assinatura anual criada aqui (`existing_tenant_setup`, TASK-115).
        from brain_api.services import onboarding_sync

        await onboarding_sync.ensure_products_provisioned(session, ent.tenant_id)
    await inbound_leads.on_stripe_event(
        session,
        tenant_id=tenant_id,
        event_type=event_type,
        obj=obj,
        entitlement_status=status_after,
    )
    return True


async def _notify_payment_problem(session: AsyncSession, tenant_id: UUID, state: str) -> None:
    """Mail the clinic's gestores (TASK-093, `services/payment_notices.py`). Post-commit and
    guarded: a mail or DB problem here must never fail the webhook (the state is already
    saved and Stripe would only redeliver an event we now deduplicate). Local import:
    payment_notices -> team -> onboarding_sync -> billing would cycle at module level."""
    from brain_api.services import payment_notices

    try:
        await payment_notices.notify_managers_payment_problem(session, tenant_id, state)
    except Exception as exc:  # noqa: BLE001 — never fail the webhook on a notice
        logger.warning(
            "payment_attention_failed", tenant_id=str(tenant_id), error_type=type(exc).__name__
        )


# --- Charge hardening (CONTRACT_onboarding_v1.md §8/§9; onboarding round) -----------------


async def harden_charge(session: AsyncSession, tenant: Tenant) -> bool:
    """End a still-trialing subscription's trial early once the tenant reaches 'ativo'.

    Rationale: the Stripe trial exists to cover onboarding friction; a tenant that has
    actually connected WhatsApp and finished configuration is no longer "still setting
    up" and should start being billed on its normal cadence rather than keep accruing
    the FULL trial window. Idempotent (`entitlements.charge_hardened_at` already set ->
    no-op, `False`) and fully fail-soft: any Stripe failure is logged and simply retried
    on the NEXT config-status refresh (`services/onboarding_sync.py::refresh_config_status`
    is its only caller today), never raised into that caller.

    The Stripe payload's `cancel_at: ""` unconditionally CLEARS any Stripe-side scheduled
    cancellation (a no-op when none was scheduled) — the counterpart of the
    `customer.subscription.trial_will_end` handler's `cancel_at` scheduling (§13.6): a
    tenant reaching 'ativo' here is precisely the activation that handler's
    `charge_hardened_at` guard exists to protect against a LATER trial_will_end
    redelivery, but if a cancellation was already scheduled with Stripe BEFORE
    activation landed, it must be cleared too. `ent.cancel_scheduled_at` is reset to
    `None` in the SAME commit that stamps `charge_hardened_at`.

    Row-locked read (`with_for_update`, a no-op on SQLite/real on Postgres): serializes
    against a concurrently-applying `trial_will_end` webhook event locking the SAME row
    (§13.6) — whichever of the two gets here first commits its marker before the
    other's locked re-read proceeds, so neither can ever act on a stale pre-commit
    snapshot of the other.
    """
    ent = await session.get(Entitlement, tenant.id, with_for_update=True, populate_existing=True)
    if ent is None or ent.charge_hardened_at is not None:
        return False
    if ent.status != "trialing" or not ent.stripe_subscription_id:
        return False
    try:
        await _stripe_post(
            f"/v1/subscriptions/{ent.stripe_subscription_id}",
            {"trial_end": "now", "proration_behavior": "none", "cancel_at": ""},
        )
    except HTTPException:
        logger.warning("harden_charge_failed", tenant_id=str(tenant.id))
        return False
    ent.charge_hardened_at = datetime.now(UTC)
    ent.cancel_scheduled_at = None
    await session.commit()
    logger.info("harden_charge_applied", tenant_id=str(tenant.id))
    return True
