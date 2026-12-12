"""E-mail to a clinic's gestores when its payment goes wrong (TASK-093 Plano 1 Task 4).

Called by the Stripe webhook (`services/billing.py::apply_stripe_event`) only when an event
moves the clinic's payment state (`services/payment_state.py`) INTO `overdue` or
`canceled` — so a redelivered event, or another event that leaves the state where it was,
never mails twice. Each active gestor (`services/team.py::active_managers`) with an e-mail
gets one mail carrying only the clinic name, the link to Brain's billing screen and why the
payment failed (`RENEWAL_REASONS`, owner 2026-12-11):
`payment_attention` (talks about the secretary) for a clinic with secretarIA, or
`payment_attention_precheck` (talks about the anamneses) for a clinic without secretarIA but
with PreCheck (TASK-093 follow-up, owner 2026-11-24). Never a test clinic, never a clinic
with neither product. Never raises past the mailer's own contract; the webhook still guards
the call.
"""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.billing_exclusion import is_billing_excluded
from brain_api.core.logging import get_logger
from brain_api.models import Entitlement, Tenant
from brain_api.services import mailer
from brain_api.services.entitlements import resolve_entitlement
from brain_api.services.payment_state import PaymentState
from brain_api.services.secretaria_access import precheck_access, secretaria_access
from brain_api.services.team import active_managers

logger = get_logger(__name__)

#: The payment states that warrant telling the gestores.
PROBLEM_STATES: tuple[PaymentState, ...] = ("overdue", "canceled")

TEMPLATE = "payment_attention"
TEMPLATE_PRECHECK = "payment_attention_precheck"

#: Why the renewal was not paid, said in the mail too (owner, 2026-12-11: "It must be in the
#: email too"). Keyed by `pending_payment.read_payment_problem`; None = Stripe could not tell
#: (or could not be read). Never Stripe's own text, never anything about the card.
RENEWAL_REASONS: dict[str | None, str] = {
    "card_declined": (
        "O banco recusou o cartão na cobrança da renovação. Troque o cartão ou pague a fatura "
        "em aberto."
    ),
    "authentication_required": (
        "O banco pediu que você confirme o pagamento da renovação. Abra a fatura em aberto e "
        "confirme."
    ),
    "processing": (
        "O banco ainda está analisando o pagamento da renovação. Se ele for aprovado, tudo volta "
        "ao normal sozinho."
    ),
    None: ("A cobrança da renovação não foi paga. Troque o cartão ou pague a fatura em aberto."),
}
CANCELED_REASON = "A assinatura foi cancelada."


async def _reason(session: AsyncSession, tenant_id: UUID, state: PaymentState) -> str:
    """The sentence that tells the gestores why. Read once per change of state; a failure to
    read it falls back to the generic sentence and never stops the mail. Local import:
    pending_payment -> billing, and billing imports this module lazily."""
    if state != "overdue":
        return CANCELED_REASON
    from brain_api.services import pending_payment

    try:
        problem = await pending_payment.read_payment_problem(
            await session.get(Entitlement, tenant_id)
        )
    except Exception as exc:  # noqa: BLE001 — the mail goes out with the generic sentence
        logger.warning(
            "payment_attention_reason_failed",
            tenant_id=str(tenant_id),
            error_type=type(exc).__name__,
        )
        problem = None
    return RENEWAL_REASONS.get(problem, RENEWAL_REASONS[None])


def billing_link() -> str:
    """Brain's billing screen (brain-frontend `/app/billing`), where a gestor regularizes."""
    return f"{get_settings().FRONTEND_BASE_URL.strip().rstrip('/')}/app/billing"


async def notify_managers_payment_problem(
    session: AsyncSession, tenant_id: UUID, state: PaymentState
) -> int:
    """Mail every active gestor of the clinic about a payment problem; return how many mails
    the mailer accepted. 0 for a state that is not a problem, a test clinic, or a clinic
    with neither secretarIA nor PreCheck. Logs carry the tenant and the count — never an
    address."""
    if state not in PROBLEM_STATES:
        return 0
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None or is_billing_excluded(tenant.id):
        return 0
    ent = await resolve_entitlement(session, tenant_id)
    if await secretaria_access(session, tenant_id, ent):
        template = TEMPLATE
    elif await precheck_access(session, tenant_id, ent):
        template = TEMPLATE_PRECHECK
    else:
        return 0
    variables = {
        "clinic_name": tenant.clinic_name,
        "link": billing_link(),
        "reason": await _reason(session, tenant_id, state),
    }
    sent = 0
    for manager in await active_managers(session, tenant_id):
        address = (manager.email or "").strip()
        if not address:
            continue
        if await mailer.send_email(address, template, variables):
            sent += 1
    logger.info(
        "payment_attention_mailed",
        tenant_id=str(tenant_id),
        state=state,
        template=template,
        sent=sent,
    )
    return sent
