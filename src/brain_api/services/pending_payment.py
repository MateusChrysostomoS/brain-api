"""The first charge of a new subscription was declined or needs bank confirmation (TASK-115).

A subscription we create server-side (card captured first, charged off-session) then stays
`incomplete`: Stripe keeps its first invoice payable on a hosted page for 23 h and afterwards
expires the subscription and voids the invoice. Nothing is stored here — every answer is read
from Stripe, so it can never go stale. Logs never carry the payment page or an address.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.core.logging import get_logger
from brain_api.models import Entitlement, Tenant
from brain_api.services import billing, mailer
from brain_api.services.entitlements import ACTIVE_STATUSES
from brain_api.services.team import active_managers

logger = get_logger(__name__)

#: How long Stripe keeps an unpaid new subscription before expiring it.
INCOMPLETE_WINDOW = timedelta(hours=23)

TEMPLATE = "first_charge_pending"


@dataclass(frozen=True)
class PendingPayment:
    url: str
    expires_at: datetime


async def _incomplete_subscription(ent: Entitlement | None) -> dict[str, Any] | None:
    """The clinic's subscription while its first invoice can still be paid, else None.
    Raises the HTTPException of `billing._stripe_get` when Stripe cannot answer."""
    if ent is None or not ent.stripe_subscription_id or ent.status == "canceled":
        return None
    # An active row with nothing granted by hand is paid for: no need to ask Stripe.
    if ent.status in ACTIVE_STATUSES and not ent.manual_products:
        return None
    # An id Stripe does not know (left over from other keys) has nothing to pay.
    sub = await billing._stripe_get(
        f"/v1/subscriptions/{quote(ent.stripe_subscription_id, safe='')}?expand[]=latest_invoice",
        missing_ok=True,
    )
    return sub if sub.get("status") == "incomplete" else None


async def is_pending(ent: Entitlement | None) -> bool:
    """True while a second purchase could charge the clinic twice. Fails closed: a Stripe
    error propagates to the caller."""
    return await _incomplete_subscription(ent) is not None


async def read_pending_payment(ent: Entitlement | None) -> PendingPayment | None:
    """Where the clinic finishes paying, and until when. None when there is nothing to pay,
    and also when Stripe cannot answer — a notice must never break a screen or a webhook."""
    try:
        sub = await _incomplete_subscription(ent)
    except HTTPException as exc:
        logger.warning(
            "pending_payment_read_failed",
            tenant_id=str(ent.tenant_id) if ent is not None else None,
            reason=str(exc.detail),
        )
        return None
    if sub is None:
        return None
    invoice = sub.get("latest_invoice")
    created = sub.get("created")
    if not isinstance(invoice, dict) or invoice.get("status") != "open" or not created:
        return None
    url = str(invoice.get("hosted_invoice_url") or "")
    expires_at = datetime.fromtimestamp(int(created), UTC) + INCOMPLETE_WINDOW
    if not url.startswith("https://") or expires_at <= datetime.now(UTC):
        return None
    return PendingPayment(url=url, expires_at=expires_at)


async def notify_managers(session: AsyncSession, tenant_id: UUID) -> None:
    """Mail every active gestor the payment page, if there is one. Called post-commit by the
    Stripe webhook; never raises (the purchase is already recorded)."""
    try:
        tenant = await session.get(Tenant, tenant_id)
        if tenant is None or tenant.is_test:
            return
        payment = await read_pending_payment(await session.get(Entitlement, tenant_id))
        if payment is None:
            return
        variables = {"clinic_name": tenant.clinic_name, "link": payment.url}
        sent = 0
        for manager in await active_managers(session, tenant_id):
            address = (manager.email or "").strip()
            if address and await mailer.send_email(address, TEMPLATE, variables):
                sent += 1
        logger.info("pending_payment_mailed", tenant_id=str(tenant_id), sent=sent)
    except Exception as exc:  # noqa: BLE001 — never fail the webhook on a notice
        logger.warning(
            "pending_payment_notice_failed",
            tenant_id=str(tenant_id),
            error_type=type(exc).__name__,
        )
