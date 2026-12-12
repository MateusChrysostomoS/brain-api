"""PreCheck billing: quota window resolution + usage/spend summary (precheck-billing
round).

PreCheck bills FLAT-PRICE-plus-quota, never metered — the three stripe-billing-
entitlements concerns stay separated the same way as everywhere else in this codebase:
our `usage_events` ledger is the metering source of truth, `entitlements.limits` /
`entitlements.period_*` are the entitlement authority, and Stripe is the payment engine
(it bills a flat plan price plus, optionally, one-off per-unit top-ups — never a meter).

This module answers the two questions both the internal PreCheck-facing quota endpoint
(api/internal_precheck.py) and the tenant-facing usage endpoint (GET /billing/precheck/
usage, upgrade confirmation — api/billing.py) need:

- `quota_window`: which `[start, end)` window does "this period's" usage count against,
  for a given entitlement, right now?
- `usage_summary`: given that window, how many consultations has the tenant used, how
  many are left (what remains of the plan's monthly quota + the purchased credits it still
  holds), and are they still allowed to have another one?

Purchased credits are PERMANENT (TASK-119): the monthly quota is spent first and renews
every window; a consultation beyond it takes one credit (`consume_topup_credits`, called
by `services/usage.py::record_usage` in the same transaction as the ledger row), and the
credits left carry over until used.

Recording a `precheck_consultations` usage event rides the SAME `services/usage.py::
record_usage` ledger every other feature uses. It deliberately does NOT fire a Stripe
meter event: `_METER_EVENT_SETTINGS` in that module has no entry for
`catalog.LIMIT_PRECHECK_CONSULTATIONS`, so `record_usage`'s meter-forward branch is
skipped entirely for this feature — there is no Stripe Meter for it, because PreCheck is
never billed by usage.
"""

from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.models import Entitlement, PrecheckTopupCredit, UsageEvent
from brain_api.services import catalog


def _as_utc(dt: datetime) -> datetime:
    """Normalize a DB datetime for comparison (SQLite returns naive; Postgres aware) —
    mirrors `services/signup.py::_as_utc`."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _calendar_month_window(now: datetime) -> tuple[datetime, datetime]:
    """The `[start, end)` of `now`'s UTC calendar month."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        end = start.replace(year=start.year + 1, month=1)
    else:
        end = start.replace(month=start.month + 1)
    return start, end


def quota_window(ent: Entitlement, now: datetime) -> tuple[datetime, datetime]:
    """The `[start, end)` window `precheck_consultations` usage counts against, right now.

    Prefers the tenant's real Stripe billing cycle (`ent.period_start`/`period_end`, kept
    current by the `customer.subscription.*` webhook recompute) whenever BOTH are set AND
    the period has not already ended — an ended-but-not-yet-recomputed period would
    otherwise wrongly window usage into the past. Falls back to the current UTC calendar
    month for a tenant with no Stripe period on record yet (mid-signup, an
    admin-materialized row, or a plan with no Stripe subscription at all) — a predictable,
    always-available window rather than an error.
    """
    if ent.period_start is not None and ent.period_end is not None:
        period_end = _as_utc(ent.period_end)
        if period_end > now:
            return _as_utc(ent.period_start), period_end
    return _calendar_month_window(now)


def _plan_and_quota(ent: Entitlement) -> tuple[catalog.PlanDef | None, int]:
    """The row's PreCheck plan (None when it has none) and its monthly consultation quota.

    The plan is wherever it lives (`precheck_plan` on a dual row, else `plan` — `ent.plan`
    alone is the secretarIA plan once a clinic has both products). The quota is the SAME
    plan-base + addon-grants + admin-override merge `services.entitlements.
    resolve_entitlement` performs, so an admin's manual `limits` override wins here too; a
    dual row's quota is the TIER's, not the anchor's.
    """
    plan = catalog.precheck_plan_of(ent)
    addons = {**catalog.default_addons(ent.plan), **(ent.addons or {})}
    base_limits = catalog.compute_limits(ent.plan, addons)
    if ent.precheck_plan and plan is not None:
        base_limits[catalog.LIMIT_PRECHECK_CONSULTATIONS] = plan.base_limits.get(
            catalog.LIMIT_PRECHECK_CONSULTATIONS, 0
        )
    limits = {**base_limits, **(ent.limits or {})}
    return plan, limits.get(catalog.LIMIT_PRECHECK_CONSULTATIONS, 0)


async def _used_in_window(
    session: AsyncSession, ent: Entitlement, start: datetime, end: datetime
) -> int:
    return (
        await session.scalar(
            select(func.coalesce(func.sum(UsageEvent.amount), 0)).where(
                UsageEvent.tenant_id == ent.tenant_id,
                UsageEvent.feature == catalog.LIMIT_PRECHECK_CONSULTATIONS,
                UsageEvent.created_at >= start,
                UsageEvent.created_at < end,
            )
        )
        or 0
    )


def _credit_is_valid(now: datetime):
    """A purchase still counts: no end date (every purchase since TASK-119), or an old
    end date that has not passed."""
    return or_(PrecheckTopupCredit.expires_at.is_(None), PrecheckTopupCredit.expires_at > now)


async def consume_topup_credits(
    session: AsyncSession, ent: Entitlement, amount: int, now: datetime
) -> int:
    """Spend purchased credits for the part of `amount` NEW consultations that goes beyond
    the monthly quota; returns how many credits were spent.

    Call it BEFORE the consultation's own `usage_events` row is added to the session (it
    reads the window's usage so far) and commit both together: the ledger row and the
    credits it spent can then never drift apart, and a replayed event (rolled back by the
    caller) spends nothing. The quota is spent first; credits oldest purchase first. A
    consultation beyond quota AND credits still records (the caller's ledger is
    unconditional) and simply spends nothing here.

    The entitlement row is locked first, so two consultations of one clinic arriving
    together are counted one after the other (Postgres; SQLite ignores the lock).
    """
    plan, quota = _plan_and_quota(ent)
    if plan is None or quota <= 0 or amount <= 0:
        return 0
    await session.execute(
        select(Entitlement.tenant_id)
        .where(Entitlement.tenant_id == ent.tenant_id)
        .with_for_update()
    )
    start, end = quota_window(ent, now)
    used_before = await _used_in_window(session, ent, start, end)
    beyond_quota = max(0, used_before + amount - quota) - max(0, used_before - quota)
    if beyond_quota <= 0:
        return 0
    credits = (
        await session.scalars(
            select(PrecheckTopupCredit)
            .where(
                PrecheckTopupCredit.tenant_id == ent.tenant_id,
                PrecheckTopupCredit.consumed < PrecheckTopupCredit.amount,
                _credit_is_valid(now),
            )
            .order_by(PrecheckTopupCredit.granted_at, PrecheckTopupCredit.id)
            .with_for_update()
        )
    ).all()
    spent = 0
    for credit in credits:
        if spent >= beyond_quota:
            break
        take = min(credit.amount - credit.consumed, beyond_quota - spent)
        credit.consumed += take
        spent += take
    return spent


@dataclass(frozen=True)
class PrecheckUsageSummary:
    """Everything both the internal quota endpoint and the tenant-facing usage route
    need, resolved in one pass."""

    plan: str
    plan_name: str
    precheck_enabled: bool
    enforced: bool
    quota: int
    used: int
    # What is left of the plan's monthly quota in this window (never negative).
    plan_remaining: int
    # Purchased credits the clinic still holds (they never expire).
    topup_credits: int
    # plan_remaining + topup_credits.
    remaining: int
    allowed: bool
    window_start: datetime
    window_end: datetime
    spend_topup_cents: int
    spend_topup_count: int
    spend_currency: str | None


async def usage_summary(
    session: AsyncSession, ent: Entitlement | None, now: datetime
) -> PrecheckUsageSummary:
    """Resolve the full PreCheck usage/quota/spend picture for one entitlement.

    `ent=None` (no entitlement row at all) resolves to a coherent all-zero, not-enforced
    summary rather than raising: callers that need a 404 for "unknown tenant" (the two
    `/internal/precheck/*` routes) check for that BEFORE calling this; the tenant-facing
    `GET /billing/precheck/usage` wants exactly this default instead (200 always, the
    frontend hides the PreCheck section when `precheck_enabled` is false).
    """
    if ent is None:
        start, end = _calendar_month_window(now)
        free_plan = catalog.get_plan(catalog.PLAN_FREE)
        return PrecheckUsageSummary(
            plan=free_plan.id if free_plan is not None else catalog.PLAN_FREE,
            plan_name=free_plan.name if free_plan is not None else catalog.PLAN_FREE,
            precheck_enabled=False,
            enforced=False,
            quota=0,
            used=0,
            plan_remaining=0,
            topup_credits=0,
            remaining=0,
            allowed=True,
            window_start=start,
            window_end=end,
            spend_topup_cents=0,
            spend_topup_count=0,
            spend_currency=None,
        )

    plan, quota = _plan_and_quota(ent)
    canonical_plan_id = plan.id if plan is not None else ent.plan
    plan_name = plan.name if plan is not None else ent.plan
    precheck_enabled = plan is not None
    enforced = precheck_enabled and quota > 0

    start, end = quota_window(ent, now)

    used = await _used_in_window(session, ent, start, end)

    topup_credits = (
        await session.scalar(
            select(
                func.coalesce(
                    func.sum(PrecheckTopupCredit.amount - PrecheckTopupCredit.consumed), 0
                )
            ).where(PrecheckTopupCredit.tenant_id == ent.tenant_id, _credit_is_valid(now))
        )
        or 0
    )

    spend_cents, spend_count, spend_currency = (
        await session.execute(
            select(
                func.coalesce(func.sum(PrecheckTopupCredit.amount_total_cents), 0),
                func.count(PrecheckTopupCredit.id),
                func.max(PrecheckTopupCredit.currency),
            ).where(
                PrecheckTopupCredit.tenant_id == ent.tenant_id,
                PrecheckTopupCredit.granted_at >= start,
                PrecheckTopupCredit.granted_at < end,
            )
        )
    ).one()

    plan_remaining = max(0, quota - used)
    remaining = plan_remaining + topup_credits
    allowed = (not enforced) or remaining > 0

    return PrecheckUsageSummary(
        plan=canonical_plan_id,
        plan_name=plan_name,
        precheck_enabled=precheck_enabled,
        enforced=enforced,
        quota=quota,
        used=used,
        plan_remaining=plan_remaining,
        topup_credits=topup_credits,
        remaining=remaining,
        allowed=allowed,
        window_start=start,
        window_end=end,
        spend_topup_cents=spend_cents,
        spend_topup_count=spend_count,
        spend_currency=spend_currency,
    )
