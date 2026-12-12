"""Delivery of `booked_appointments` usage events to the Stripe meter (TASK-115 Plan 2).

`usage_events` is the source of truth; Stripe is a write-only sink fed from it. A
`booked_appointments` row is written `pending` (services/usage.py) and leaves that state
exactly once, to `sent` (Stripe accepted it) or `skipped` (it must never be billed: test
clinic, no customer, no metered price on the subscription, dead subscription, or the
appointment fell inside the free test period = the subscription trial).

Two ways out of `pending`, sharing `deliver_one`:
- `deliver_now` — one inline attempt right after the row is committed (own session, never
  raises, never changes the endpoint's answer);
- `sweep_once` / `meter_delivery_loop` — retries every due `pending` row with backoff.

Exactly once: the Stripe `identifier` is the row id (`appt:<uuid>`) and the request carries
`Idempotency-Key: meter-<id>`, so a re-send after a crash between Stripe's acceptance and our
commit is deduplicated by Stripe. Before the network call the row is LEASED (attempts + 1,
`stripe_next_attempt_at` pushed by the backoff, committed), so a second worker skips it.

Everything is off unless `USAGE_METER_DELIVERY_ENABLED` (SPEC §9). Logs carry only tenant id,
event id, attempts, reason and Stripe's error code — never the customer id nor the payload.
"""

import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from brain_api.config import get_settings
from brain_api.core import database
from brain_api.core.billing_exclusion import is_billing_excluded
from brain_api.core.logging import get_logger
from brain_api.models import Entitlement, Tenant, UsageEvent
from brain_api.services import billing, catalog

logger = get_logger(__name__)

METER_EVENTS_PATH = "/v1/billing/meter_events"

#: Stripe accepts meter events up to 35 days in the past (and <= 5 min in the future). The
#: timestamp is clamped to `[created_at - 34 days, created_at]` — STORED values only, so every
#: retry sends a byte-identical form under the same Idempotency-Key.
_MAX_PAST = timedelta(days=34)
#: A clamped timestamp older than this (relative to now) is always refused: terminal skip.
_STRIPE_MAX_PAST = timedelta(days=35)

#: Stripe dedups an `identifier` for (at least) 24 h. A send whose outcome is unknown and
#: started longer ago than this must never be repeated: it needs a human reconciliation.
_UNKNOWN_OUTCOME_MAX_AGE = timedelta(hours=23)

#: Backoff after attempt N (1-based): 1, 5, 15, 60 minutes, then a 6 h cap.
_BACKOFF = (
    timedelta(minutes=1),
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(minutes=60),
)
_BACKOFF_CAP = timedelta(hours=6)

#: From this attempt on, a failed send logs at ERROR (someone should look).
_ERROR_AFTER_ATTEMPTS = 10

#: Controller rulings (2026-12-09) on the entitlement status of a metered subscription:
#: - `canceled` is over: terminal `Skip("subscription_dead")`.
#: - `inactive` is Stripe's `incomplete`/`incomplete_expired`/`paused` (billing._STATUS_MAP)
#:   and NOT terminal: `Wait("subscription_inactive")` keeps the row pending with backoff, so
#:   a subscription that becomes active right after is still charged; if it dies instead, the
#:   deletion clears `stripe_metered_prices` and the row then skips (`no_metered_price`).
#: `past_due`/`unpaid`/`trialing`/`active` meter (the trial is a later rule of `decide`).
_DEAD_SUBSCRIPTION_STATUS = "canceled"
_WAITING_SUBSCRIPTION_STATUS = "inactive"

#: Stripe error codes meaning "this identifier was already recorded" (the exact code is to be
#: confirmed in the Plan 5 sandbox run; the message check below is the fallback).
_DUPLICATE_IDENTIFIER_CODES = frozenset({"resource_already_exists", "duplicate_meter_event"})

#: Session factory of the inline attempt; None = the app's `async_session_factory`. Tests
#: point it at their own engine.
INLINE_SESSION_FACTORY: async_sessionmaker[AsyncSession] | None = None


@dataclass(frozen=True)
class Send:
    timestamp: int


@dataclass(frozen=True)
class Skip:
    reason: str


@dataclass(frozen=True)
class Wait:
    reason: str


def inline_session_factory() -> async_sessionmaker[AsyncSession]:
    return INLINE_SESSION_FACTORY or database.async_session_factory


def backoff(attempts: int) -> timedelta:
    """Delay before the next try after `attempts` tries (1-based)."""
    if attempts < 1:
        return _BACKOFF[0]
    return _BACKOFF[attempts - 1] if attempts <= len(_BACKOFF) else _BACKOFF_CAP


def _aware(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; every stored instant is UTC."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def decide(
    ev: UsageEvent, ent: Entitlement | None, tenant: Tenant | None, now: datetime
) -> Send | Skip | Wait:
    """What to do with one pending row (pure; first matching rule wins)."""
    if tenant is None or is_billing_excluded(tenant.id):
        return Skip("test_tenant")
    if ent is None or not ent.stripe_customer_id:
        return Skip("no_customer")
    if catalog.LIMIT_BOOKED_APPOINTMENTS not in (ent.stripe_metered_prices or []):
        return Skip("no_metered_price")
    if ent.status == _DEAD_SUBSCRIPTION_STATUS:
        return Skip("subscription_dead")
    now = _aware(now)
    anchor = _aware(ev.created_at) or now  # (unsaved rows only: a stored row has created_at)
    occurred = _aware(ev.occurred_at) or anchor
    stamp = min(max(occurred, anchor - _MAX_PAST), anchor)
    if stamp < now - _STRIPE_MAX_PAST:
        return Skip("too_old")
    if ent.status == _WAITING_SUBSCRIPTION_STATUS:
        return Wait("subscription_inactive")
    trial_start, trial_end = _aware(ent.trial_start), _aware(ent.trial_end)
    if trial_start and trial_end and trial_start <= occurred < trial_end:
        return Skip("in_trial")
    if not get_settings().STRIPE_METER_EVENT_BOOKED_APPOINTMENTS:
        return Wait("meter_not_configured")
    return Send(timestamp=int(stamp.timestamp()))


def _is_duplicate_identifier(err: billing.StripeApiError) -> bool:
    if err.status_code not in (400, 409):
        return False
    if err.code in _DUPLICATE_IDENTIFIER_CODES:
        return True
    message = (err.message or "").lower()
    return "identifier" in message and ("already" in message or "duplicate" in message)


def _is_postgres(session: AsyncSession) -> bool:
    bind = session.bind
    return bind is not None and bind.dialect.name == "postgresql"


async def _mark_sent(session: AsyncSession, event_id: str, now: datetime) -> None:
    ev = await session.get(UsageEvent, event_id)
    if ev is None:  # deleted meanwhile (tenant cascade): nothing to record
        return
    ev.stripe_status = "sent"
    ev.stripe_sent_at = now
    ev.stripe_next_attempt_at = None
    await session.commit()


async def _clear_send_started(session: AsyncSession, event_id: str) -> None:
    """Stripe definitely did not record THIS attempt: forget its unknown-outcome mark."""
    ev = await session.get(UsageEvent, event_id)
    if ev is None:
        return
    ev.stripe_send_started_at = None
    await session.commit()


def _log_send_failed(tenant_id: str, event_id: str, attempts: int, error_code: str) -> None:
    log = logger.error if attempts >= _ERROR_AFTER_ATTEMPTS else logger.warning
    log(
        "meter_event_send_failed",
        tenant_id=tenant_id,
        event_id=event_id,
        attempts=attempts,
        error_code=error_code,
    )


async def deliver_one(session: AsyncSession, event_id: str, now: datetime | None = None) -> str:
    """Try to move one row out of `pending`; returns the row's resulting status.

    A row that is not `pending`, or not due yet (leased by another attempt), is left alone.
    Never sends a `sent` or `skipped` row.
    """
    now = _aware(now) or datetime.now(UTC)
    stmt = select(UsageEvent).where(UsageEvent.id == event_id)
    stmt = (
        stmt.with_for_update(skip_locked=True) if _is_postgres(session) else stmt.with_for_update()
    )
    ev = (await session.execute(stmt)).scalar_one_or_none()
    if ev is None:  # unknown id, or locked by another worker right now
        await session.rollback()
        return "missing"
    current = ev.stripe_status
    if current != "pending":
        await session.rollback()  # (a rollback expires `ev`: read before it)
        return current or "untracked"
    due = _aware(ev.stripe_next_attempt_at)
    if due is not None and due > now:
        await session.rollback()
        return "pending"

    ent = await session.get(Entitlement, ev.tenant_id)
    tenant = await session.get(Tenant, ev.tenant_id)
    decision = decide(ev, ent, tenant, now)
    tenant_id = str(ev.tenant_id)

    # A send whose outcome is unknown and is older than Stripe's dedup window must never be
    # repeated (a resend would be counted twice): checked before any Wait/Send outcome.
    # A row with an unknown-outcome send is NEVER labelled `too_old` either (review M1): Stripe
    # may already have counted it, so an operator must not read it as "never billed".
    started = _aware(ev.stripe_send_started_at)
    if started is not None and (
        decision == Skip("too_old")
        or (not isinstance(decision, Skip) and now - started > _UNKNOWN_OUTCOME_MAX_AGE)
    ):
        decision = Skip("needs_reconciliation")

    if isinstance(decision, Skip):
        ev.stripe_status = "skipped"
        ev.stripe_skip_reason = decision.reason
        ev.stripe_next_attempt_at = None
        await session.commit()
        if decision.reason in ("needs_reconciliation", "too_old"):
            logger.error(f"meter_event_{decision.reason}", tenant_id=tenant_id, event_id=event_id)
        elif (
            decision.reason == "no_metered_price"
            and ent is not None
            and ent.secretaria_enabled
            and ent.status == "active"
        ):
            # Review L1: a paying secretarIA clinic SHOULD be metered (price rotated in Stripe
            # but not in STRIPE_PRICE_MAP?): this appointment is permanently unbilled.
            logger.warning("meter_event_no_metered_price", tenant_id=tenant_id, event_id=event_id)
        else:
            logger.info(
                "meter_event_skipped",
                tenant_id=tenant_id,
                event_id=event_id,
                reason=decision.reason,
            )
        return "skipped"

    # Lease: count the attempt and push the next one BEFORE any network call.
    attempts = (ev.stripe_attempts or 0) + 1
    ev.stripe_attempts = attempts
    ev.stripe_next_attempt_at = now + backoff(attempts)

    if isinstance(decision, Wait):
        await session.commit()
        logger.warning(
            "meter_event_waiting",
            tenant_id=tenant_id,
            event_id=event_id,
            attempts=attempts,
            reason=decision.reason,
        )
        return "pending"

    form = {
        "event_name": str(get_settings().STRIPE_METER_EVENT_BOOKED_APPOINTMENTS),
        "identifier": event_id,
        "timestamp": str(decision.timestamp),
        "payload[stripe_customer_id]": str(ent.stripe_customer_id),
        "payload[value]": "1",
    }
    # Mark the start of a send whose outcome may become unknown — only the FIRST one, so the
    # age is measured against Stripe's dedup window. Committed with the lease.
    marked_here = ev.stripe_send_started_at is None
    if marked_here:
        ev.stripe_send_started_at = now
    await session.commit()

    try:
        await billing._stripe_post_or_raise(
            METER_EVENTS_PATH, form, idempotency_key=f"meter-{event_id}"
        )
    except billing.StripeApiError as err:
        if not _is_duplicate_identifier(err):
            if err.status_code < 500 and marked_here:  # a 4xx refusal: not recorded
                await _clear_send_started(session, event_id)
            _log_send_failed(tenant_id, event_id, attempts, err.code or f"http_{err.status_code}")
            return "pending"
        logger.info(
            "meter_event_duplicate_identifier",
            tenant_id=tenant_id,
            event_id=event_id,
            attempts=attempts,
            error_code=err.code,
        )
        await _mark_sent(session, event_id, now)
        return "sent"
    except HTTPException as exc:  # 503 billing_not_configured / 502 stripe_unavailable
        if exc.status_code == 503 and marked_here:  # the request never left
            await _clear_send_started(session, event_id)
        _log_send_failed(tenant_id, event_id, attempts, str(exc.detail))
        return "pending"

    await _mark_sent(session, event_id, now)
    logger.info("meter_event_sent", tenant_id=tenant_id, event_id=event_id, attempts=attempts)
    return "sent"


async def deliver_now(factory: async_sessionmaker[AsyncSession], event_id: str) -> None:
    """Inline attempt right after the row was committed. No-op when delivery is off; never
    raises (the sweep retries whatever this leaves `pending`)."""
    if not get_settings().USAGE_METER_DELIVERY_ENABLED:
        return
    try:
        async with factory() as session:
            await deliver_one(session, event_id)
    except Exception as exc:  # noqa: BLE001 - never break the caller's 200
        logger.warning(
            "meter_event_inline_failed", event_id=event_id, error_code=type(exc).__name__
        )


async def sweep_once(
    factory: async_sessionmaker[AsyncSession], now: datetime | None = None, batch: int = 50
) -> int:
    """Process up to `batch` due `pending` rows, oldest first, ONE AT A TIME (Stripe allows a
    single concurrent meter call per customer). Returns how many rows were attempted."""
    if not get_settings().USAGE_METER_DELIVERY_ENABLED:
        return 0
    selected_at = _aware(now) or datetime.now(UTC)
    async with factory() as session:
        ids = list(
            (
                await session.execute(
                    select(UsageEvent.id)
                    .where(
                        UsageEvent.stripe_status == "pending",
                        UsageEvent.stripe_next_attempt_at <= selected_at,
                    )
                    .order_by(UsageEvent.created_at, UsageEvent.id)
                    .limit(batch)
                )
            ).scalars()
        )
    for event_id in ids:
        try:
            async with factory() as session:
                # None = a fresh clock per row (an injected `now` is kept for tests).
                await deliver_one(session, event_id, now=now)
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the batch
            logger.warning(
                "meter_event_deliver_error", event_id=event_id, error_code=type(exc).__name__
            )
    return len(ids)


async def meter_delivery_loop(factory: async_sessionmaker[AsyncSession]) -> None:
    """`sweep_once` every `USAGE_METER_SWEEP_SECONDS` until cancelled."""
    logger.info("meter_delivery_loop_started")
    while True:
        try:
            await sweep_once(factory)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad round must not end the loop
            logger.error("meter_sweep_failed", error_code=type(exc).__name__)
        await asyncio.sleep(get_settings().USAGE_METER_SWEEP_SECONDS)
