"""Inbound signup leads: the stage machine and every lead write (TASK-115).

Allowed writer call sites, and only these four:

1. `api/public_signup.py`: `register_signup` (`record_verified`, after the e-mail code was
   consumed) and `redeem_courtesy_coupon` (`mark_subscribed`);
2. `services/signup.py::create_checkout_session_for_intent` (`mark_checkout_started`);
3. the Stripe webhook in `services/billing.py` (`mark_subscribed`, `on_stripe_event`);
4. `POST /billing/privacy-acceptance` (`record_privacy_acceptance`).

The admin actions at the end of this module (`set_contact_status`, `delete_lead`) are not
fail-soft, and `services/admin.py::delete_tenant` detaches a deleted clinic's lead
(`tenant_id` -> NULL), so every writer ignores `tenant_id=None`.

Fail-soft rule: a lead write must never break a signup or a webhook. Each writer runs in a
savepoint, commits, and swallows any `Exception`, logging only the step and the error type.

For callers: a writer COMMITS the session, so call it after your own commit. If that commit
fails the writer rolls back, which expires every object loaded in the session; read what you
still need into locals before the call.
"""

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, and_, case, func, not_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.core.logging import get_logger
from brain_api.models.inbound_lead import (
    STAGE_CHECKOUT_STARTED,
    STAGE_LOST,
    STAGE_PAID,
    STAGE_SUBSCRIBED,
    STAGE_VERIFIED,
    STAGES,
    InboundLead,
)
from brain_api.schemas.admin import AdminInboundLeadOut

logger = get_logger(__name__)

ABANDON_AFTER = timedelta(hours=24)

# Stages where the person still has something left to do in the signup.
_UNFINISHED = (STAGE_VERIFIED, STAGE_CHECKOUT_STARTED)


def normalize_email(email: str) -> str:
    return email.strip().lower()


def can_advance(current: str, target: str) -> bool:
    """The only stage rule: forward only, with `lost` as the one way out and back."""
    if target == STAGE_LOST:
        return current in (STAGE_VERIFIED, STAGE_CHECKOUT_STARTED, STAGE_SUBSCRIBED)
    if current == STAGE_LOST:
        return target in (STAGE_SUBSCRIBED, STAGE_PAID)  # a resubscription
    return STAGES.index(target) > STAGES.index(current)


def _as_utc(value: datetime) -> datetime:
    """SQLite hands datetimes back naive; every stored value is UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def is_abandoned(lead: InboundLead, *, now: datetime) -> bool:
    return lead.stage in _UNFINISHED and _as_utc(lead.last_activity_at) <= (
        _as_utc(now) - ABANDON_AFTER
    )


def abandoned_clause(now: datetime) -> ColumnElement[bool]:
    """SQL equivalent of `is_abandoned`."""
    return and_(
        InboundLead.stage.in_(_UNFINISHED),
        InboundLead.last_activity_at <= _as_utc(now) - ABANDON_AFTER,
    )


def _log_failure(step: str, exc: Exception) -> None:
    # Type only: a database error message carries the lead's contact data.
    logger.warning("inbound_lead_write_failed", step=step, error_type=type(exc).__name__)


async def _fail_soft(
    session: AsyncSession, step: str, write: Callable[[], Awaitable[None]]
) -> None:
    try:
        if not session.is_active:
            # A caller swallowed a failed flush/commit without rolling back; its work is
            # already lost, and without this the lead write would be lost with it.
            await session.rollback()
        async with session.begin_nested():
            await write()
    except Exception as exc:
        _log_failure(step, exc)
    # Also after a failed write: the savepoint is already undone, and this ends the transaction.
    try:
        await session.commit()
    except Exception as exc:
        _log_failure(step, exc)
        try:
            await session.rollback()
        except Exception as rollback_exc:
            _log_failure(step, rollback_exc)


async def _upsert_verified(session: AsyncSession, **values) -> None:
    values["last_activity_at"] = datetime.now(UTC)
    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    # Consent, contact status and the payment timestamps survive a second verification.
    on_conflict = {key: value for key, value in values.items() if key != "email"}
    on_conflict["stage"] = case(
        (InboundLead.stage == STAGE_LOST, STAGE_VERIFIED), else_=InboundLead.stage
    )
    await session.execute(
        insert(InboundLead)
        .values(stage=STAGE_VERIFIED, **values)
        .on_conflict_do_update(index_elements=[InboundLead.email], set_=on_conflict)
    )


async def _advance(
    session: AsyncSession,
    tenant_id: UUID | None,
    target: str,
    *,
    catalog_ids: list[str] | None = None,
) -> None:
    if tenant_id is None:  # `== None` would match every lead detached from a deleted clinic
        return
    lead = await session.scalar(
        select(InboundLead)
        .where(InboundLead.tenant_id == tenant_id)
        .with_for_update()
        # The upsert bypasses the identity map, so a row already loaded may be stale.
        .execution_options(populate_existing=True)
    )
    if lead is None:  # a purchase by an existing account is not a lead
        return
    now = datetime.now(UTC)
    lead.last_activity_at = now
    if catalog_ids is not None:
        lead.catalog_ids = list(catalog_ids)
    if not can_advance(lead.stage, target):
        return
    if target == STAGE_LOST and lead.first_paid_at is not None:
        return
    lead.stage = target
    if target in (STAGE_SUBSCRIBED, STAGE_PAID) and lead.subscribed_at is None:
        lead.subscribed_at = now
    if target == STAGE_PAID and lead.first_paid_at is None:
        lead.first_paid_at = now


async def record_verified(
    session: AsyncSession,
    *,
    email: str,
    name: str,
    clinic_name: str,
    phone: str,
    catalog_ids: list[str],
    tenant_id: UUID,
) -> None:
    """Create or refresh the lead of a person who just proved their e-mail."""
    await _fail_soft(
        session,
        "record_verified",
        lambda: _upsert_verified(
            session,
            email=normalize_email(email),
            name=name,
            clinic_name=clinic_name,
            phone=phone,
            catalog_ids=list(catalog_ids),
            tenant_id=tenant_id,
        ),
    )


async def record_privacy_acceptance(
    session: AsyncSession, *, tenant_id: UUID | None, version: str
) -> None:
    """Keep the first acceptance; a tenant without a lead is a no-op."""

    async def write() -> None:
        if tenant_id is None:  # would match every lead detached from a deleted clinic
            return
        await session.execute(
            update(InboundLead)
            .where(InboundLead.tenant_id == tenant_id, InboundLead.consent_at.is_(None))
            .values(consent_version=version, consent_at=datetime.now(UTC))
        )

    await _fail_soft(session, "record_privacy_acceptance", write)


async def mark_checkout_started(
    session: AsyncSession, *, tenant_id: UUID | None, catalog_ids: list[str]
) -> None:
    await _fail_soft(
        session,
        "mark_checkout_started",
        lambda: _advance(session, tenant_id, STAGE_CHECKOUT_STARTED, catalog_ids=catalog_ids),
    )


async def mark_subscribed(session: AsyncSession, *, tenant_id: UUID | None) -> None:
    await _fail_soft(
        session, "mark_subscribed", lambda: _advance(session, tenant_id, STAGE_SUBSCRIBED)
    )


async def mark_paid(session: AsyncSession, *, tenant_id: UUID | None) -> None:
    await _fail_soft(session, "mark_paid", lambda: _advance(session, tenant_id, STAGE_PAID))


async def mark_lost(session: AsyncSession, *, tenant_id: UUID | None) -> None:
    """Only a lead that never paid can be lost."""
    await _fail_soft(session, "mark_lost", lambda: _advance(session, tenant_id, STAGE_LOST))


async def on_stripe_event(
    session: AsyncSession,
    *,
    tenant_id: UUID,
    event_type: str,
    obj: dict,
    entitlement_status: str,
) -> None:
    """Translate an already-applied Stripe event into a lead stage."""
    if event_type == "invoice.paid":
        try:
            charged = int(obj.get("amount_paid") or 0) > 0  # a trial invoice is zero
        except Exception as exc:
            _log_failure("on_stripe_event", exc)
            return
        if charged:
            await mark_paid(session, tenant_id=tenant_id)
    elif event_type == "customer.subscription.deleted" and entitlement_status == "canceled":
        await mark_lost(session, tenant_id=tenant_id)


# --- Admin reads and actions (not fail-soft: an admin wants to see the error) ----------


def _lead_out(lead: InboundLead, *, now: datetime) -> AdminInboundLeadOut:
    # `AdminInboundLeadOut` is the whitelist (`extra="ignore"`); `abandoned` is derived.
    columns = {column.key: getattr(lead, column.key) for column in InboundLead.__table__.columns}
    return AdminInboundLeadOut(**columns, abandoned=is_abandoned(lead, now=now))


async def _get_lead(session: AsyncSession, lead_id: UUID) -> InboundLead:
    lead = await session.get(InboundLead, lead_id)
    if lead is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "inbound_lead_not_found")
    return lead


async def list_leads(
    session: AsyncSession,
    *,
    stage: str | None,
    abandoned: bool | None,
    skip: int,
    limit: int,
    now: datetime | None = None,
) -> tuple[list[AdminInboundLeadOut], int]:
    """One page of leads, most recent activity first, plus the total matching the filters."""
    now = now or datetime.now(UTC)
    filters: list[ColumnElement[bool]] = []
    if stage is not None:
        filters.append(InboundLead.stage == stage)
    if abandoned is not None:
        clause = abandoned_clause(now)
        filters.append(clause if abandoned else not_(clause))
    total = await session.scalar(select(func.count()).select_from(InboundLead).where(*filters)) or 0
    rows = await session.scalars(
        select(InboundLead)
        .where(*filters)
        .order_by(InboundLead.last_activity_at.desc(), InboundLead.id)
        .offset(skip)
        .limit(limit)
    )
    return [_lead_out(lead, now=now) for lead in rows], total


async def set_contact_status(
    session: AsyncSession, lead_id: UUID, contact_status: str
) -> AdminInboundLeadOut:
    lead = await _get_lead(session, lead_id)
    lead.contact_status = contact_status
    await session.commit()
    return _lead_out(lead, now=datetime.now(UTC))


async def delete_lead(session: AsyncSession, lead_id: UUID) -> None:
    lead = await _get_lead(session, lead_id)
    await session.delete(lead)
    await session.commit()
