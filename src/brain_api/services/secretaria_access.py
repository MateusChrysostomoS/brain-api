"""Is this a secretarIA clinic? (TASK-093 Plano 1 Task 2.) And its PreCheck twin.

The ONE rule behind the secretarIA hub token (mint and live verification): a clinic that has
secretarIA — that PAID for it at least once — may enter and configure the secretarIA screens
WHATEVER the state of its payment now (owner decision, DESIGN.md 1). Whether the secretary
answers patients is a different gate, read by secretarIA's workers from
`GET /internal/tenants/{id}/entitlements` (active/trialing AND secretaria on), and this
module does not touch it.

A clinic that only CHOSE secretarIA at signup and never paid does NOT have it (review H2,
owner 2026-11-25): it was never provisioned in secretarIA (the hub would answer 404), and a
clinic that never paid does not even enter the Portal — it reads `payment_state=never_paid`
and the Portal shows "no Brain product yet" with a link to the plans.

A clinic WITHOUT secretarIA (PreCheck only, or nothing) never gets the hub — in the Portal it
only sees anamneses (owner answer, 2026-11-24).

How each case is recognized (characterized in tests/test_payment_state.py):
- status active/trialing: exactly the pre-TASK-093 rule — the `secretaria` product flag
  (a PreCheck-only clinic, or an explicit admin switch-off, stays out);
- otherwise (past_due, unpaid, canceled, inactive, no row): the product flag, or the plan
  anchor (`catalog.secretaria_plan_of` — billing writes `plan` only from a LIVE subscription
  or a manual product, and keeps it when it turns the flags off). A fresh signup is
  plan `free`: no anchor, no product.

`precheck_access` asks the same question about PreCheck (`catalog.precheck_plan_of` as the
anchor). It only picks the right payment notice for a clinic without secretarIA (TASK-093
follow-up, owner 2026-11-24: "make it work for PreCheck too"); it opens no gate — PreCheck
itself stays gated by its own flag.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.schemas.entitlement import EntitlementOut
from brain_api.services import catalog
from brain_api.services.entitlements import ACTIVE_STATUSES


async def secretaria_access(session: AsyncSession, tenant_id: UUID, ent: EntitlementOut) -> bool:
    """True when the clinic has secretarIA (paid for it at least once), whatever its payment.

    `session`/`tenant_id` are kept for the callers' signature; the answer needs only `ent`."""
    if ent.status in ACTIVE_STATUSES:
        return ent.products.secretaria
    return ent.products.secretaria or catalog.secretaria_plan_of(ent) is not None


async def precheck_access(session: AsyncSession, tenant_id: UUID, ent: EntitlementOut) -> bool:
    """True when the clinic has PreCheck (paid for it at least once), whatever its payment."""
    if ent.status in ACTIVE_STATUSES:
        return ent.products.precheck
    return ent.products.precheck or catalog.precheck_plan_of(ent) is not None
