"""The Stripe webhook advances inbound leads: subscribed, paid, lost (TASK-115)."""

from contextlib import asynccontextmanager

from sqlalchemy import select

from brain_api.models import InboundLead, Tenant
from brain_api.services import billing as billing_service, inbound_leads, onboarding_sync
from tests.test_billing import _event, _post_webhook
from tests.test_rbac import ADMIN_EMAIL, ADMIN_PASSWORD, _bearer, _token
from tests.test_signup import _install_setup_mode_stripe_fakes, _register, _setup_completed_obj


@asynccontextmanager
async def _db():
    """A session over the SAME database the `client` fixture serves."""
    from brain_api.core.database import get_session
    from brain_api.main import app

    gen = app.dependency_overrides[get_session]()
    session = await gen.__anext__()
    try:
        yield session
    finally:
        await gen.aclose()


async def _lead(email: str) -> InboundLead:
    async with _db() as session:
        return await session.scalar(select(InboundLead).where(InboundLead.email == email))


async def _entitlement_status(client, tenant_id: str) -> str:
    admin_token = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    resp = await client.get(
        f"/admin/tenants/{tenant_id}/entitlements", headers=_bearer(admin_token)
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["status"]


def _activation_event(intent_id: str) -> dict:
    return _event(
        "evt_lead_activation",
        "checkout.session.completed",
        _setup_completed_obj(intent_id, customer="cus_lead", setup_intent="seti_lead"),
    )


async def _checkout(client, monkeypatch, email: str) -> str:
    intent_id = await _register(client, email=email, catalog_ids=["secretaria_basico"])
    _install_setup_mode_stripe_fakes(monkeypatch)
    resp = await client.post("/public/checkout-sessions", json={"intent_id": intent_id})
    assert resp.status_code == 200, resp.text
    return intent_id


async def _activated_lead(client, monkeypatch, email: str) -> str:
    """Register, check out and activate; returns the lead's tenant id."""
    intent_id = await _checkout(client, monkeypatch, email)
    resp = await _post_webhook(client, _activation_event(intent_id))
    assert resp.status_code == 200, resp.text
    lead = await _lead(email)
    assert lead.stage == "subscribed"
    assert lead.subscribed_at is not None
    return str(lead.tenant_id)


async def _invoice_paid(client, event_id: str, amount_paid: int) -> None:
    resp = await _post_webhook(
        client,
        _event(event_id, "invoice.paid", {"customer": "cus_lead", "amount_paid": amount_paid}),
    )
    assert resp.status_code == 200, resp.text


async def _subscription_deleted(client, tenant_id: str) -> None:
    resp = await _post_webhook(
        client,
        _event(
            "evt_lead_deleted",
            "customer.subscription.deleted",
            {"id": "sub_setup", "customer": "cus_lead", "metadata": {"tenant_id": tenant_id}},
        ),
    )
    assert resp.status_code == 200, resp.text


async def test_activation_marks_subscribed_once(client, monkeypatch):
    email = "lead.activation@example.com"
    intent_id = await _checkout(client, monkeypatch, email)
    assert (await _lead(email)).stage == "checkout_started"

    resp = await _post_webhook(client, _activation_event(intent_id))
    assert resp.status_code == 200, resp.text
    first = await _lead(email)
    assert first.stage == "subscribed" and first.subscribed_at is not None

    redelivery = await _post_webhook(client, _activation_event(intent_id))
    assert redelivery.status_code == 200, redelivery.text
    assert redelivery.json()["duplicate"] is True
    again = await _lead(email)
    assert again.stage == "subscribed"
    assert again.subscribed_at == first.subscribed_at


async def test_zero_invoice_keeps_subscribed_and_paid_invoice_marks_paid(client, monkeypatch):
    email = "lead.invoice@example.com"
    await _activated_lead(client, monkeypatch, email)

    await _invoice_paid(client, "evt_lead_invoice_zero", 0)
    lead = await _lead(email)
    assert lead.stage == "subscribed" and lead.first_paid_at is None

    await _invoice_paid(client, "evt_lead_invoice_paid", 14999)
    lead = await _lead(email)
    assert lead.stage == "paid" and lead.first_paid_at is not None


async def test_subscription_deleted_without_payment_marks_lost(client, monkeypatch):
    email = "lead.lost@example.com"
    tenant_id = await _activated_lead(client, monkeypatch, email)

    await _subscription_deleted(client, tenant_id)

    assert await _entitlement_status(client, tenant_id) == "canceled"
    assert (await _lead(email)).stage == "lost"


async def test_subscription_deleted_after_payment_stays_paid(client, monkeypatch):
    email = "lead.paid.deleted@example.com"
    tenant_id = await _activated_lead(client, monkeypatch, email)
    await _invoice_paid(client, "evt_lead_paid_first", 14999)

    await _subscription_deleted(client, tenant_id)

    assert await _entitlement_status(client, tenant_id) == "canceled"
    assert (await _lead(email)).stage == "paid"


async def _poison(session) -> None:
    """What a fail-soft helper that swallows a failed commit without rollback leaves behind."""
    session.add(Tenant(clinic_name=None))  # NOT NULL: the flush fails
    try:
        await session.commit()
    except Exception:  # noqa: BLE001 - swallowed on purpose, like the provisioning bridges
        pass
    assert not session.is_active


async def test_provisioning_failure_that_poisons_the_session_still_marks_subscribed(
    client, monkeypatch
):
    email = "lead.poisoned.provisioning@example.com"
    intent_id = await _checkout(client, monkeypatch, email)

    async def poisoning_provisioning(session, tenant_id):
        await _poison(session)

    monkeypatch.setattr(onboarding_sync, "ensure_products_provisioned", poisoning_provisioning)

    resp = await _post_webhook(client, _activation_event(intent_id))
    assert resp.status_code == 200, resp.text
    lead = await _lead(email)
    assert lead.stage == "subscribed" and lead.subscribed_at is not None
    assert await _entitlement_status(client, str(lead.tenant_id)) == "trialing"


async def test_payment_notice_that_poisons_the_session_still_marks_lost(client, monkeypatch):
    email = "lead.poisoned.notice@example.com"
    tenant_id = await _activated_lead(client, monkeypatch, email)

    async def poisoning_notice(session, tenant_id, payment_state):
        await _poison(session)

    monkeypatch.setattr(billing_service, "_notify_payment_problem", poisoning_notice)

    await _subscription_deleted(client, tenant_id)

    assert await _entitlement_status(client, tenant_id) == "canceled"
    assert (await _lead(email)).stage == "lost"


async def test_lead_failure_never_breaks_the_webhook(client, monkeypatch):
    email = "lead.failure@example.com"
    intent_id = await _checkout(client, monkeypatch, email)

    async def broken_advance(*args, **kwargs):
        raise RuntimeError("lead write failed")

    monkeypatch.setattr(inbound_leads, "_advance", broken_advance)

    resp = await _post_webhook(client, _activation_event(intent_id))
    assert resp.status_code == 200, resp.text
    lead = await _lead(email)
    assert lead.stage == "checkout_started"
    assert await _entitlement_status(client, str(lead.tenant_id)) == "trialing"

    await _invoice_paid(client, "evt_lead_failure_paid", 14999)
    assert (await _lead(email)).stage == "checkout_started"
