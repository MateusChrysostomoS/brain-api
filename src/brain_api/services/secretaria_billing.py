"""secretarIA billing: how many booked appointments count for the next invoice (TASK-118
plan, phase 1 — built in TASK-119).

Metering stays where it always was (stripe-billing-entitlements): the secretarIA reports
an appointment only after its time has passed and it was not cancelled, `services/usage.py`
writes it to OUR ledger (`usage_events`, feature `booked_appointments`) and
`services/meter_delivery.py` forwards it to the Stripe meter. This module only READS that
ledger for the clinic's billing page: no Stripe call, no write.

The window is the one `precheck_billing.quota_window` resolves: the subscription's current
period as the webhook keeps it — for a yearly plan that is the MONTHLY cycle of the
appointments item (`billing.subscription_period` picks the item that renews first) — and
the calendar month when there is none.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.billing_exclusion import is_billing_excluded
from brain_api.models import Entitlement, UsageEvent
from brain_api.services import catalog, precheck_billing

#: `usage_events.stripe_status` of a row that will never be charged.
_STATUS_SKIPPED = "skipped"
_STATUS_PENDING = "pending"


@dataclass(frozen=True)
class SecretariaUsageSummary:
    secretaria_enabled: bool
    billed: bool
    period_start: datetime
    period_end: datetime
    unit_amount_cents: int
    counted: int
    waiting_delivery: int
    not_billed: int

    @property
    def estimated_amount_cents(self) -> int:
        return self.counted * self.unit_amount_cents if self.billed else 0


async def usage_summary(
    session: AsyncSession, ent: Entitlement | None, now: datetime
) -> SecretariaUsageSummary:
    """Booked appointments of the current period, by what happens to them.

    An appointment belongs to the period it HAPPENED in (`occurred_at`, its start time);
    a legacy row without it falls back to when it was recorded.
    """
    unit = get_settings().SECRETARIA_APPOINTMENT_FEE_CENTS
    if ent is None:
        start, end = precheck_billing._calendar_month_window(now)
        return SecretariaUsageSummary(False, False, start, end, unit, 0, 0, 0)

    start, end = precheck_billing.quota_window(ent, now)
    happened_at = func.coalesce(UsageEvent.occurred_at, UsageEvent.created_at)
    rows = (
        await session.execute(
            select(UsageEvent.stripe_status, func.coalesce(func.sum(UsageEvent.amount), 0))
            .where(
                UsageEvent.tenant_id == ent.tenant_id,
                UsageEvent.feature == catalog.LIMIT_BOOKED_APPOINTMENTS,
                happened_at >= start,
                happened_at < end,
            )
            .group_by(UsageEvent.stripe_status)
        )
    ).all()
    by_status = {status: int(total) for status, total in rows}
    not_billed = by_status.get(_STATUS_SKIPPED, 0)
    waiting = by_status.get(_STATUS_PENDING, 0)
    return SecretariaUsageSummary(
        secretaria_enabled=bool(ent.secretaria_enabled),
        billed=not is_billing_excluded(ent.tenant_id),
        period_start=start,
        period_end=end,
        unit_amount_cents=unit,
        counted=sum(by_status.values()) - not_billed,
        waiting_delivery=waiting,
        not_billed=not_billed,
    )
