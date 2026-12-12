"""Usage-event recording (metering leg — stripe-billing-entitlements skill).

METERING = our local ledger (`usage_events`) + the `entitlements.usage` counters it
feeds. This mirrors the skill's `record_usage` shape but stays fully synchronous/
in-request (no arq worker yet — the caller side, e.g. secretarIA's reminder/onboarding
jobs, is expected to fire-and-forget this call). The Stripe touchpoint is a best-effort
meter event forward for THREE metered features — `billable_patients`,
`active_professionals`, and `reminders` (fully-metered secretaria_basico model,
CONTRACT_onboarding_v1.md §9) — never in the critical path: it fires AFTER the
ledger/counter commit already succeeded and can never raise into the caller (our ledger
is the source of truth; Stripe is a write-only sink). All three features share the exact
same forward/fail-soft mechanics; only the configured Stripe Meter `event_name` differs
(`_METER_EVENT_SETTINGS` below).
"""

from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.logging import get_logger
from brain_api.models import Entitlement, Tenant, UsageEvent
from brain_api.schemas.internal import UsageEventIn
from brain_api.services import billing, catalog, meter_delivery, precheck_billing

logger = get_logger(__name__)

#: feature id -> the `Settings` attribute name holding its Stripe Meter `event_name`.
#: All three metered features share the identical fire/never-raise/fail-soft contract
#: (`_forward_meter_event` below) — only the configured event_name differs per feature.
_METER_EVENT_SETTINGS: dict[str, str] = {
    catalog.LIMIT_BILLABLE_PATIENTS: "STRIPE_METER_EVENT_BILLABLE_PATIENTS",
    catalog.LIMIT_ACTIVE_PROFESSIONALS: "STRIPE_METER_EVENT_ACTIVE_PROFESSIONALS",
    catalog.LIMIT_REMINDERS: "STRIPE_METER_EVENT_REMINDERS",
}


def _matches(existing: UsageEvent, payload: UsageEventIn) -> bool:
    """Same idempotency key AND same (tenant, feature, amount) = a genuine replay."""
    return (
        existing.tenant_id == payload.tenant_id
        and existing.feature == payload.feature
        and existing.amount == payload.amount
    )


async def record_usage(session: AsyncSession, payload: UsageEventIn) -> bool:
    """Apply one usage event: idempotent ledger insert + entitlement counter increment.

    Returns `False` (no-op) when `payload.event_id` was already recorded for the SAME
    `(tenant_id, feature, amount)` — events get redelivered by callers and must not
    double-count. The same id with a DIFFERENT triple is a caller bug (or a cross-tenant
    key collision): `409 usage_event_conflict`, nothing touched, and the body never names
    the other tenant. An unknown tenant is `404 tenant_not_found` before any write.
    Otherwise inserts the ledger row AND increments `entitlements.usage[feature]` in the
    SAME transaction (one commit), so the marker and the counter can never drift apart;
    upserts the entitlement row if the tenant doesn't have one yet (mirrors
    `services/admin.py::update_entitlement`).

    `booked_appointments` rows are written `pending` (due now); after the commit ONE inline
    delivery attempt runs in its own session (`meter_delivery.deliver_now`, never raises,
    no-op while `USAGE_METER_DELIVERY_ENABLED` is off); the sweep retries the rest.
    """
    existing = await session.get(UsageEvent, payload.event_id)
    if existing is not None:
        return _replay_or_conflict(existing, payload)

    if await session.get(Tenant, payload.tenant_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant_not_found")

    # Read BEFORE adding anything: a query autoflushes pending rows, which would raise a
    # duplicate-key error here instead of at the guarded commit below.
    ent = await session.get(Entitlement, payload.tenant_id)

    if payload.feature == catalog.LIMIT_PRECHECK_CONSULTATIONS and ent is not None:
        # A consultation beyond the monthly quota spends purchased credits (TASK-119), in
        # this same transaction and BEFORE the ledger row exists in the session.
        await precheck_billing.consume_topup_credits(
            session, ent, payload.amount, datetime.now(UTC)
        )

    event = UsageEvent(
        id=payload.event_id,
        tenant_id=payload.tenant_id,
        feature=payload.feature,
        amount=payload.amount,
        occurred_at=payload.occurred_at,
    )
    if payload.feature == catalog.LIMIT_BOOKED_APPOINTMENTS:
        event.stripe_status = "pending"
        event.stripe_attempts = 0
        event.stripe_next_attempt_at = datetime.now(UTC)
    session.add(event)

    if ent is None:
        ent = Entitlement(tenant_id=payload.tenant_id)
        session.add(ent)

    # Whole-dict reassignment triggers JSON change tracking — an in-place `ent.usage[k] +=
    # amount` would not persist (see the entitlement model's docstring).
    current = (ent.usage or {}).get(payload.feature, 0)
    ent.usage = {**(ent.usage or {}), payload.feature: current + payload.amount}

    try:
        await session.commit()
    except IntegrityError:
        # A concurrent delivery of the same event won the insert: treat it like a replay.
        await session.rollback()
        winner = await session.get(UsageEvent, payload.event_id)
        if winner is None:
            raise
        return _replay_or_conflict(winner, payload)

    logger.info(
        "usage_recorded",
        tenant_id=str(payload.tenant_id),
        feature=payload.feature,
        amount=payload.amount,
    )

    if payload.feature == catalog.LIMIT_BOOKED_APPOINTMENTS:
        # Only a NEW, committed row gets the inline attempt (replays/conflicts returned
        # above). Own session; never raises; a no-op while delivery is switched off.
        await meter_delivery.deliver_now(meter_delivery.inline_session_factory(), payload.event_id)

    meter_setting_name = _METER_EVENT_SETTINGS.get(payload.feature)
    if meter_setting_name is not None:
        event_name = getattr(get_settings(), meter_setting_name)
        await _forward_meter_event(ent, payload.amount, event_name)

    # TODO(billing round): check the 80%/100% quota-alert thresholds against
    # `ent.limits[feature]` here (see stripe-billing-entitlements: quota alerts / upsell
    # trigger). Not implemented yet.
    return True


def _replay_or_conflict(existing: UsageEvent, payload: UsageEventIn) -> bool:
    if _matches(existing, payload):
        return False
    logger.warning(
        "usage_event_conflict",
        event_id=payload.event_id,
        tenant_id=str(payload.tenant_id),
    )
    raise HTTPException(status.HTTP_409_CONFLICT, "usage_event_conflict")


async def _forward_meter_event(ent: Entitlement, amount: int, event_name: str | None) -> None:
    """Best-effort Stripe meter-event forward for a metered feature (`billable_patients`,
    `active_professionals`, or `reminders` — the three legs of the fully-metered
    secretaria_basico model, CONTRACT_onboarding_v1.md §9). Fires ONLY when `event_name`
    (the feature's configured Stripe Meter `event_name` — `STRIPE_METER_EVENT_BILLABLE_PATIENTS`
    / `STRIPE_METER_EVENT_ACTIVE_PROFESSIONALS` / `STRIPE_METER_EVENT_REMINDERS`, resolved
    by the caller via `_METER_EVENT_SETTINGS`) is configured AND the tenant's entitlement
    has a `stripe_customer_id`. NEVER raises and NEVER blocks the caller's `200` — a
    forwarding failure only means this one usage event doesn't show up on the Stripe
    invoice; our own ledger already won (stripe-billing-entitlements: Stripe meter events
    are write-only and never the source of truth for usage).
    """
    if not event_name or not ent.stripe_customer_id:
        return
    try:
        await billing._stripe_post(
            "/v1/billing/meter_events",
            {
                "event_name": event_name,
                "payload[stripe_customer_id]": ent.stripe_customer_id,
                "payload[value]": str(amount),
            },
        )
    except HTTPException:
        # _stripe_post already logged the specific failure (unconfigured/unreachable/
        # error); this is just the "never let it block the caller" boundary.
        logger.warning("usage_meter_forward_failed", tenant_id=str(ent.tenant_id))
    except Exception:  # noqa: BLE001 - best-effort by contract: never raise, never block.
        logger.warning("usage_meter_forward_error", tenant_id=str(ent.tenant_id), exc_info=True)
