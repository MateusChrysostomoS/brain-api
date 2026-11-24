"""Is this a secretarIA clinic? (TASK-093 Plano 1 Task 2.)

The ONE rule behind the secretarIA hub token (mint and live verification): a clinic that has
secretarIA — bought it, or chose it at signup — may enter and configure the secretarIA
screens WHATEVER the state of its payment (owner decision, DESIGN.md 1). Whether the
secretary answers patients is a different gate, read by secretarIA's workers from
`GET /internal/tenants/{id}/entitlements` (active/trialing AND secretaria on), and this
module does not touch it.

A clinic WITHOUT secretarIA (PreCheck only, bought or merely chosen; or nothing at all)
never gets the hub — in the Portal it only sees anamneses (owner answer, 2026-11-24).

How each case is recognized (characterized in tests/test_payment_state.py):
- status active/trialing: exactly the pre-TASK-093 rule — the `secretaria` product flag
  (a PreCheck-only clinic, or an explicit admin switch-off, stays out);
- otherwise (past_due, canceled, inactive, no row): the product flag, or the plan anchor
  (`catalog.secretaria_plan_of` — billing keeps `plan` when it turns the flags off), or,
  for a clinic that never paid (plan `free`), the catalog ids of its latest signup intent.
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.models import SignupIntent
from brain_api.schemas.entitlement import EntitlementOut
from brain_api.services import catalog
from brain_api.services.entitlements import ACTIVE_STATUSES


async def secretaria_access(session: AsyncSession, tenant_id: UUID, ent: EntitlementOut) -> bool:
    """True when the clinic has secretarIA (bought or chosen), whatever its payment."""
    if ent.status in ACTIVE_STATUSES:
        return ent.products.secretaria
    if ent.products.secretaria or catalog.secretaria_plan_of(ent) is not None:
        return True
    return await _signup_chose_secretaria(session, tenant_id)


async def _signup_chose_secretaria(session: AsyncSession, tenant_id: UUID) -> bool:
    """Did the clinic's latest signup intent pick a plan that includes secretarIA?"""
    catalog_ids = await session.scalar(
        select(SignupIntent.catalog_ids)
        .where(SignupIntent.tenant_id == tenant_id)
        .order_by(SignupIntent.created_at.desc())
        .limit(1)
    )
    if not isinstance(catalog_ids, list):
        return False
    for catalog_id in catalog_ids:
        plan = catalog.get_plan(catalog_id) if isinstance(catalog_id, str) else None
        if plan is not None and plan.secretaria:
            return True
    return False
