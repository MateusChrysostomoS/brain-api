"""Billing endpoints (stripe-billing-entitlements skill).

Authenticated tenant actions (create Checkout, open the Billing Portal, PreCheck top-up
+ tier upgrade + usage read + add-product) and the Stripe webhook.
The webhook and successful add-product response are billing-path
writers of `entitlements.plan/status/addons/limits/period_*` — nothing here trusts the
client to say what was paid; entitlement state always derives from a signature-verified
Stripe event recomputed through the catalog (the PreCheck upgrade route is the one
deliberate exception: it also writes optimistically, see `services.billing.
upgrade_precheck_plan`'s docstring).

The tenant for every route below is resolved SERVER-SIDE from the JWT (`require_tenant`),
never from client input. The webhook verifies `Stripe-Signature` on the RAW body (pure
HMAC via the stripe SDK — no I/O) and dedupes on `event.id` before mutating.
"""

from datetime import UTC, datetime

import stripe
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.api.deps import Principal, is_billing_manager, require_tenant
from brain_api.config import get_settings
from brain_api.core.billing_exclusion import is_billing_excluded
from brain_api.core.database import get_session
from brain_api.core.logging import get_logger
from brain_api.models import Entitlement
from brain_api.schemas.billing import (
    AddProductChargeOut,
    AddProductIn,
    AddProductOut,
    CheckoutRequest,
    CheckoutSessionOut,
    PendingPaymentInfo,
    PendingPaymentOut,
    PortalNoticesOut,
    PortalSessionOut,
    PrecheckSpendOut,
    PrecheckTopupIn,
    PrecheckUpgradeIn,
    PrecheckUsageOut,
    PrivacyAcceptanceIn,
    SecretariaUsageOut,
)
from brain_api.services import (
    billing,
    inbound_leads,
    pending_payment,
    portal_notices,
    precheck_billing,
    secretaria_billing,
)
from brain_api.services.entitlements import resolve_entitlement

logger = get_logger(__name__)

# `main.py` imports `billing.router`; this module-level name MUST be `router`.
router = APIRouter()


async def require_billable_tenant(
    principal: Principal = Depends(require_tenant),
    session: AsyncSession = Depends(get_session),
) -> Principal:
    """`require_tenant`, plus: a clinic in `APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS`
    (`core/billing_exclusion.py`) may not start ANY Stripe action —
    403 `test_tenant_billing_disabled`.

    Without this, the test clinic's owner could open a checkout and the webhook would link
    the clinic to Stripe (it resolves `metadata.tenant_id` first). The webhook refuses test
    tenants too; this is the door, that is the lock. Read-only routes don't need it.
    """
    if is_billing_excluded(principal.tenant_id):
        logger.warning("billing_refused_test_tenant", tenant_id=str(principal.tenant_id))
        raise HTTPException(status.HTTP_403_FORBIDDEN, "test_tenant_billing_disabled")
    return principal


BILLING_ROLE_REQUIRED = "billing_role_required"


async def require_billing_manager(
    principal: Principal = Depends(require_billable_tenant),
) -> Principal:
    """`require_billable_tenant` (tenant in context + not a test clinic — that 403 comes FIRST),
    plus: only the people who run the clinic may change its subscription (decision D4,
    `api/deps.is_billing_manager`) — 403 `billing_role_required` otherwise.

    Before TASK C any role with a tenant could open a checkout or the Billing Portal. The
    read-only `GET /billing/precheck/usage` keeps `require_tenant`.
    """
    if not is_billing_manager(principal):
        logger.warning(
            "billing_refused_role", tenant_id=str(principal.tenant_id), role=principal.role
        )
        raise HTTPException(status.HTTP_403_FORBIDDEN, BILLING_ROLE_REQUIRED)
    return principal


def _precheck_usage_out(summary: precheck_billing.PrecheckUsageSummary) -> PrecheckUsageOut:
    """Project a `PrecheckUsageSummary` to the wire shape shared by `GET /billing/
    precheck/usage` and `POST /billing/precheck/upgrade`'s confirmation payload.

    `topup_expires_at` is the current window's end whenever the tenant holds any
    unexpired top-up credit (every credit is granted expiring at ITS window's end — see
    `services.billing._apply_precheck_topup_checkout` — so the current window's end is
    the correct "use them or lose them" date to surface); `None` when there is nothing
    to expire.

    TASK-119: purchased credits never expire, so `topup_expires_at` is always `None` (the
    paragraph above is the rule it replaced); the unit price and purchase bounds are the
    ones `POST /billing/precheck/topup` enforces.
    """
    settings = get_settings()
    return PrecheckUsageOut(
        plan=summary.plan,
        plan_name=summary.plan_name,
        precheck_enabled=summary.precheck_enabled,
        enforced=summary.enforced,
        quota=summary.quota,
        used=summary.used,
        plan_remaining=summary.plan_remaining,
        remaining=summary.remaining,
        topup_credits=summary.topup_credits,
        topup_expires_at=None,
        topup_unit_amount_cents=settings.PRECHECK_TOPUP_UNIT_AMOUNT_CENTS,
        topup_currency=billing.PRECHECK_TOPUP_CURRENCY,
        topup_min_quantity=settings.PRECHECK_TOPUP_MIN_QUANTITY,
        topup_max_quantity=settings.PRECHECK_TOPUP_MAX_QUANTITY,
        window_start=summary.window_start,
        window_end=summary.window_end,
        spend=PrecheckSpendOut(
            topup_cents=summary.spend_topup_cents,
            topup_count=summary.spend_topup_count,
            currency=summary.spend_currency,
        ),
    )


@router.post(
    "/billing/checkout",
    response_model=CheckoutSessionOut,
    summary="Start a subscription checkout",
    responses={
        401: {"description": "Missing/invalid token."},
        409: {
            "description": (
                "Token has no tenant; or `has_active_subscription` — the tenant already "
                "has a live Stripe subscription (active/trialing/past_due). Refused before "
                "any Stripe call; add the other product with POST /billing/add-product."
            )
        },
        403: {"description": "`test_tenant_billing_disabled` — test clinic."},
        422: {"description": "Unknown/unassignable plan, unknown add-on, or `unknown_return_to`."},
        429: {"description": "Too many checkout attempts for this clinic."},
        502: {"description": "Stripe unreachable / API error."},
        503: {"description": "Billing not configured (no Stripe key / price)."},
    },
)
async def checkout(
    payload: CheckoutRequest,
    principal: Principal = Depends(require_billing_manager),
    session: AsyncSession = Depends(get_session),
) -> CheckoutSessionOut:
    """Create a Stripe Checkout Session for the authenticated tenant's selection."""
    selection = billing.validate_selection(payload.plan, payload.addons)
    url = await billing.create_checkout_session(
        session, principal.tenant_id, selection, return_to=payload.return_to
    )
    return CheckoutSessionOut(url=url)


@router.post(
    "/billing/privacy-acceptance",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Record the privacy acceptance given after subscribing",
    responses={
        401: {"description": "Missing/invalid token."},
        403: {"description": "`billing_role_required` or `test_tenant_billing_disabled`."},
        409: {"description": "Token has no tenant."},
        422: {"description": "`version` is not a date, or the body names anything else."},
    },
)
async def privacy_acceptance(
    payload: PrivacyAcceptanceIn,
    principal: Principal = Depends(require_billing_manager),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Stamp the clinic's inbound lead; the first acceptance is kept. A clinic with no lead,
    or a failed write, still answers 204 — this must never block the buyer."""
    await inbound_leads.record_privacy_acceptance(
        session, tenant_id=principal.tenant_id, version=payload.version
    )


@router.get(
    "/billing/pending-payment",
    response_model=PendingPaymentOut,
    summary="Payment page of a first charge that was not completed",
    responses={
        401: {"description": "Missing/invalid token."},
        403: {"description": "`billing_role_required` or `test_tenant_billing_disabled`."},
        409: {"description": "Token has no tenant."},
    },
)
async def pending_payment_status(
    principal: Principal = Depends(require_billing_manager),
    session: AsyncSession = Depends(get_session),
) -> PendingPaymentOut:
    """The Stripe page where the clinic finishes a declined / unconfirmed first charge, and
    why the clinic's last payment did not go through (a small code, never Stripe's text)."""
    ent = await session.get(Entitlement, principal.tenant_id)
    payment = await pending_payment.read_pending_payment(ent)
    if payment is None:
        return PendingPaymentOut(
            pending=None, problem=await pending_payment.read_payment_problem(ent)
        )
    return PendingPaymentOut(
        pending=PendingPaymentInfo(
            url=payment.url, expires_at=payment.expires_at, reason=payment.reason
        ),
        problem=payment.reason,
    )


@router.post(
    "/billing/portal",
    response_model=PortalSessionOut,
    summary="Open the Stripe Billing Portal",
    responses={
        401: {"description": "Missing/invalid token."},
        409: {"description": "Token has no tenant, or tenant has no billing account yet."},
        502: {"description": "Stripe unreachable / API error."},
        503: {"description": "Billing not configured."},
    },
)
async def portal(
    principal: Principal = Depends(require_billing_manager),
    session: AsyncSession = Depends(get_session),
) -> PortalSessionOut:
    """Let the tenant manage card/plan on Stripe's hosted portal."""
    url = await billing.create_portal_session(session, principal.tenant_id)
    return PortalSessionOut(url=url)


@router.post(
    "/billing/precheck/topup",
    response_model=CheckoutSessionOut,
    summary="Buy avulso PreCheck consultations (per-unit price, client picks the quantity)",
    responses={
        401: {"description": "Missing/invalid token."},
        409: {"description": "Token has no tenant, or the tenant's plan is not PreCheck-enabled."},
        422: {
            "description": (
                "`quantity` outside the allowed purchase bounds "
                "(`quantity_below_minimum` / `quantity_above_maximum`)."
            )
        },
        502: {"description": "Stripe unreachable / API error."},
        503: {"description": "Billing not configured, or the top-up price is not configured."},
    },
)
async def precheck_topup(
    payload: PrecheckTopupIn,
    principal: Principal = Depends(require_billing_manager),
    session: AsyncSession = Depends(get_session),
) -> CheckoutSessionOut:
    """One-off `mode=payment` Checkout Session for `payload.quantity` avulso PreCheck
    consultations, billed at the per-unit top-up price.

    The quantity is the ONE thing the client gets to name here, and it is bounds-checked
    server-side (see `services.billing.create_precheck_topup_checkout_session`) — the
    frontend's own minimum is convenience, not enforcement.
    """
    url = await billing.create_precheck_topup_checkout_session(
        session, principal.tenant_id, payload.quantity
    )
    return CheckoutSessionOut(url=url)


@router.post(
    "/billing/precheck/upgrade",
    response_model=PrecheckUsageOut,
    summary="Purchase a higher PreCheck tier and start a new billing cycle",
    responses={
        401: {"description": "Missing/invalid token."},
        402: {"description": "Payment failed. The higher quota was not activated."},
        409: {
            "description": (
                "Token has no tenant; tenant's plan is not PreCheck-enabled; already on "
                "the target plan; no active subscription to swap; or the live "
                "subscription carries no item at the current plan's price."
            )
        },
        422: {"description": "Unknown/invalid target PreCheck plan."},
        502: {"description": "Stripe unreachable / API error."},
        503: {"description": "Billing not configured, or a plan price is not configured."},
    },
)
async def precheck_upgrade(
    payload: PrecheckUpgradeIn,
    principal: Principal = Depends(require_billing_manager),
    session: AsyncSession = Depends(get_session),
) -> PrecheckUsageOut:
    """Charge for a higher PreCheck tier and return the confirmed usage summary."""
    summary = await billing.upgrade_precheck_plan(session, principal.tenant_id, payload.plan)
    return _precheck_usage_out(summary)


@router.get(
    "/billing/precheck/usage",
    response_model=PrecheckUsageOut,
    summary="PreCheck consultation usage/quota/spend for the current window",
    responses={
        401: {"description": "Missing/invalid token."},
        409: {"description": "Token has no tenant."},
    },
)
async def precheck_usage(
    principal: Principal = Depends(require_tenant),
    session: AsyncSession = Depends(get_session),
) -> PrecheckUsageOut:
    """Always 200 — zeros/false when the tenant's plan isn't PreCheck-enabled (the
    frontend hides the section then)."""
    ent = await session.get(Entitlement, principal.tenant_id)
    summary = await precheck_billing.usage_summary(session, ent, datetime.now(UTC))
    return _precheck_usage_out(summary)


@router.get(
    "/billing/secretaria/usage",
    response_model=SecretariaUsageOut,
    summary="Appointments booked by the secretarIA that count for the next invoice",
    responses={
        401: {"description": "Missing/invalid token."},
        409: {"description": "Token has no tenant."},
    },
)
async def secretaria_usage(
    principal: Principal = Depends(require_tenant),
    session: AsyncSession = Depends(get_session),
) -> SecretariaUsageOut:
    """Always 200 — zeros/false for a clinic without the secretarIA. Local ledger only."""
    ent = await session.get(Entitlement, principal.tenant_id)
    summary = await secretaria_billing.usage_summary(session, ent, datetime.now(UTC))
    return SecretariaUsageOut(
        secretaria_enabled=summary.secretaria_enabled,
        billed=summary.billed,
        period_start=summary.period_start,
        period_end=summary.period_end,
        unit_amount_cents=summary.unit_amount_cents,
        counted=summary.counted,
        waiting_delivery=summary.waiting_delivery,
        not_billed=summary.not_billed,
        estimated_amount_cents=summary.estimated_amount_cents,
    )


@router.get(
    "/notices",
    response_model=PortalNoticesOut,
    summary="Notices for every screen of the clinic's portals",
    responses={
        401: {"description": "Missing/invalid token."},
        409: {"description": "Token has no tenant."},
    },
)
async def portal_notices_route(
    principal: Principal = Depends(require_tenant),
    session: AsyncSession = Depends(get_session),
) -> PortalNoticesOut:
    """What every screen should warn this clinic about right now (`services/
    portal_notices.py`). Always 200; an empty list is the normal answer."""
    ent = await session.get(Entitlement, principal.tenant_id)
    return PortalNoticesOut(
        notices=await portal_notices.notices_for(session, ent, datetime.now(UTC))
    )


@router.post(
    "/webhooks/stripe",
    summary="Stripe webhook (signature-verified)",
    responses={
        200: {"description": "Received (applied or deduplicated)."},
        400: {"description": "Missing/invalid signature or unconfigured webhook secret."},
    },
)
async def stripe_webhook(request: Request, session: AsyncSession = Depends(get_session)):
    """Verify, dedupe and apply one Stripe event to the local entitlement row.

    Fail CLOSED on auth: an unset STRIPE_WEBHOOK_SECRET rejects every delivery (400)
    rather than accepting unsigned payloads. The raw body is used for the HMAC check
    BEFORE any parsing. Apply errors surface as 500 so Stripe redelivers (the
    idempotency marker commits atomically with the mutation, so a retry reprocesses).
    """
    secret = get_settings().STRIPE_WEBHOOK_SECRET
    sig = request.headers.get("Stripe-Signature")
    payload = await request.body()
    if not secret or not sig:
        logger.warning("stripe_webhook_rejected", reason="secret" if not secret else "signature")
        return JSONResponse({"error": "invalid signature"}, status_code=status.HTTP_400_BAD_REQUEST)
    try:
        event = stripe.Webhook.construct_event(payload, sig, secret)
    except (ValueError, stripe.SignatureVerificationError):
        logger.warning("stripe_webhook_rejected", reason="verification_failed")
        return JSONResponse({"error": "invalid signature"}, status_code=status.HTTP_400_BAD_REQUEST)

    event_data = event.to_dict()
    applied = await billing.apply_stripe_event(
        session,
        event_data["id"],
        event_data["type"],
        event_data["data"]["object"],
        event_created=event_data.get("created"),
    )
    return JSONResponse({"received": True, "duplicate": not applied})


@router.post(
    "/billing/add-product",
    response_model=AddProductOut,
    summary="Add the other product (PreCheck or secretarIA) to the existing subscription",
    responses={
        401: {"description": "Missing/invalid token."},
        402: {"description": "`payment_failed` — the card was declined; nothing was added."},
        403: {
            "description": (
                "`billing_role_required` (only manager/owner), `test_tenant_billing_disabled`, "
                "or `product_not_launched` (secretarIA, server-side launch gate)."
            )
        },
        409: {
            "description": (
                "No tenant / `no_active_subscription` / `subscription_past_due` / "
                "`subscription_trialing` / `product_already_active` / `payment_action_required` / "
                "`payment_method_required` / `subscription_shape_unsupported` / "
                "`add_product_in_progress` / `preview_changed` / `subscription_changed` / "
                "`addon_already_on_subscription:*`."
            )
        },
        422: {
            "description": (
                "`invalid_plan_for_product`, `unknown_addon:*`, `idempotency_key_required` / "
                "`invalid_idempotency_key` (confirm=true), or a body naming anything else."
            )
        },
        502: {
            "description": (
                "`stripe_error` / `stripe_unavailable` / "
                "`preview_unavailable` / `add_product_unconfirmed`."
            )
        },
        503: {"description": "`billing_not_configured` / `price_not_configured:*`."},
    },
)
async def add_product(
    payload: AddProductIn,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: Principal = Depends(require_billing_manager),
    session: AsyncSession = Depends(get_session),
) -> AddProductOut:
    """Add the product the clinic lacks to the subscription it already pays for — one
    subscription, one invoice, one card. `confirm=false` previews the exact charge (read-only);
    `confirm=true` executes it (needs `Idempotency-Key: <uuid>`) and returns the updated
    entitlement. The local row is written only from Stripe's successful answer, through the same
    function the webhook uses (`services.billing.apply_subscription_state`)."""
    # Allowlist first: a hostile `return_to` is a 422 before any Stripe call or local write.
    return_to = billing.validate_return_to(payload.return_to)

    result = await billing.add_product_to_subscription(
        session,
        principal.tenant_id,
        billing.AddProductRequest(
            product=payload.product,
            plan=payload.plan,
            addons=tuple(payload.addons),
            confirm=payload.confirm,
            idempotency_key=idempotency_key,
            quote_token=payload.quote_token,
            expected_charge=(
                billing.AddProductCharge(**payload.expected_charge.model_dump())
                if payload.expected_charge is not None
                else None
            ),
        ),
    )
    charge = (
        AddProductChargeOut(
            currency=result.charge.currency,
            amount_due_now_cents=result.charge.amount_due_now_cents,
            next_invoice_cents=result.charge.next_invoice_cents,
            next_invoice_date=result.charge.next_invoice_date,
        )
        if result.charge is not None
        else None
    )
    entitlement = (
        await resolve_entitlement(session, principal.tenant_id)
        if result.status != "preview"
        else None
    )
    return_query = (
        billing.return_query_for(return_to, carries_precheck=payload.product == "precheck")
        if result.status != "preview"
        else None
    )
    return AddProductOut(
        status=result.status,
        product=result.product,
        charge=charge,
        entitlement=entitlement,
        return_query=return_query,
        quote_token=result.quote_token,
    )
