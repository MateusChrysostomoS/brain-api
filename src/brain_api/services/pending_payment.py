"""The first charge of a new subscription was declined or needs bank confirmation (TASK-115).

A subscription we create server-side (card captured first, charged off-session) then stays
`incomplete`: Stripe keeps its first invoice payable on a hosted page for 23 h and afterwards
expires the subscription and voids the invoice. Nothing is stored here — every answer is read
from Stripe, so it can never go stale. Logs never carry the payment page or an address.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from urllib.parse import quote
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.core.billing_exclusion import is_billing_excluded
from brain_api.core.logging import get_logger
from brain_api.models import Entitlement, Tenant
from brain_api.services import billing, mailer
from brain_api.services.entitlements import ACTIVE_STATUSES
from brain_api.services.team import active_managers

logger = get_logger(__name__)

#: How long Stripe keeps an unpaid new subscription before expiring it.
INCOMPLETE_WINDOW = timedelta(hours=23)

TEMPLATE = "first_charge_pending"


#: Why a payment did not go through, as the clinic is told it (owner, 2026-12-11). Only this
#: code leaves brain-api — never Stripe's own text, decline code or anything about the card.
PaymentProblem = Literal["card_declined", "authentication_required", "processing", "expired"]
CARD_DECLINED: PaymentProblem = "card_declined"
AUTHENTICATION_REQUIRED: PaymentProblem = "authentication_required"
PROCESSING: PaymentProblem = "processing"
EXPIRED: PaymentProblem = "expired"

#: The sentence the first-charge e-mail uses for each reason (no reason: a generic one).
MAIL_REASONS: dict[str | None, str] = {
    CARD_DECLINED: "o banco recusou o cartão. Pague com outro cartão",
    AUTHENTICATION_REQUIRED: "o banco pediu uma confirmação. Confirme o pagamento",
    PROCESSING: "o banco ainda está processando o pagamento. Se ele não for aprovado, pague",
    None: "o banco recusou o cartão ou pediu uma confirmação. Conclua o pagamento",
}

#: Entitlement statuses of a subscription that WAS paying and whose renewal was not paid.
RENEWAL_UNPAID = ("past_due", "unpaid")


@dataclass(frozen=True)
class PendingPayment:
    url: str
    expires_at: datetime
    reason: PaymentProblem | None = None


def _subscription_path(ent: Entitlement) -> str:
    sub_id = quote(str(ent.stripe_subscription_id), safe="")
    return f"/v1/subscriptions/{sub_id}?expand[]=latest_invoice.payments"


async def _incomplete_subscription(ent: Entitlement | None) -> dict[str, Any] | None:
    """The clinic's subscription while its first invoice can still be paid, else None.
    Raises the HTTPException of `billing._stripe_get` when Stripe cannot answer."""
    if ent is None or not ent.stripe_subscription_id or ent.status == "canceled":
        return None
    # An active row with nothing granted by hand is paid for: no need to ask Stripe.
    if ent.status in ACTIVE_STATUSES and not ent.manual_products:
        return None
    # An id Stripe does not know (left over from other keys) has nothing to pay.
    sub = await billing._stripe_get(_subscription_path(ent), missing_ok=True)
    return sub if sub.get("status") == "incomplete" else None


def reason_from_intent(intent: dict[str, Any]) -> PaymentProblem | None:
    """The clinic-facing reason for a PaymentIntent that did not succeed, from its `status`
    and its last error's `code` only."""
    status = intent.get("status")
    if status in ("requires_action", "requires_confirmation"):
        return AUTHENTICATION_REQUIRED
    if status == "processing":
        return PROCESSING
    if status == "requires_payment_method":
        code = (intent.get("last_payment_error") or {}).get("code")
        # An off-session charge the bank wants the holder to confirm fails with this code.
        return AUTHENTICATION_REQUIRED if code == "authentication_required" else CARD_DECLINED
    return None


async def _invoice_reason(invoice: Any) -> PaymentProblem | None:
    """Why `invoice` (expanded with its `payments`) is unpaid. None when it cannot be told —
    never raises: a reason must never break a screen, a webhook or an e-mail."""
    if not isinstance(invoice, dict):
        return None
    payments = (invoice.get("payments") or {}).get("data") or []
    intents = [
        str(p["payment"]["payment_intent"])
        for p in payments
        if (p.get("payment") or {}).get("type") == "payment_intent"
        and (p.get("payment") or {}).get("payment_intent")
    ]
    if not intents:
        return None
    try:
        intent = await billing._stripe_get(f"/v1/payment_intents/{quote(intents[0], safe='')}")
    except Exception as exc:  # noqa: BLE001 — the reason is a nicety, the notice is not
        logger.warning("payment_reason_read_failed", error_type=type(exc).__name__)
        return None
    return reason_from_intent(intent)


async def read_payment_problem(ent: Entitlement | None) -> PaymentProblem | None:
    """Why the clinic's last payment did not go through, when there is no first charge left
    to pay (that one is `read_pending_payment`): a renewal that was not paid (`past_due` /
    `unpaid`), or a first purchase whose 23 h ran out (`expired`). None otherwise, and also
    when Stripe cannot answer."""
    if ent is None or not ent.stripe_subscription_id or ent.status == "canceled":
        return None
    if ent.status in ACTIVE_STATUSES and not ent.manual_products:
        return None
    try:
        sub = await billing._stripe_get(_subscription_path(ent), missing_ok=True)
    except HTTPException as exc:
        logger.warning(
            "payment_problem_read_failed", tenant_id=str(ent.tenant_id), reason=str(exc.detail)
        )
        return None
    if sub.get("status") == "incomplete_expired":
        return EXPIRED
    if ent.status in RENEWAL_UNPAID and sub.get("status") in ("past_due", "unpaid"):
        invoice = sub.get("latest_invoice")
        if isinstance(invoice, dict) and invoice.get("status") == "open":
            return await _invoice_reason(invoice)
    return None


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
    return PendingPayment(url=url, expires_at=expires_at, reason=await _invoice_reason(invoice))


async def notify_managers(session: AsyncSession, tenant_id: UUID) -> None:
    """Mail every active gestor the payment page, if there is one. Called post-commit by the
    Stripe webhook; never raises (the purchase is already recorded)."""
    try:
        tenant = await session.get(Tenant, tenant_id)
        if tenant is None or is_billing_excluded(tenant.id):
            return
        payment = await read_pending_payment(await session.get(Entitlement, tenant_id))
        if payment is None:
            return
        variables = {
            "clinic_name": tenant.clinic_name,
            "link": payment.url,
            "reason": MAIL_REASONS.get(payment.reason, MAIL_REASONS[None]),
        }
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
