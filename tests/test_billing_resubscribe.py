"""A clinic that canceled and pays again must come back.

Stripe does not order events: `checkout.session.completed` can link the NEW subscription id to a row
still `canceled` by the previous one, before any `customer.subscription.*` event of the new one.
"""

import pytest

from brain_api.models import Entitlement
from brain_api.services import billing, onboarding_sync
from tests.billing_fakes import install_fake_settings, make_clinic, make_sub
from tests.test_billing_double_charge import _StripeHTTP


@pytest.fixture(autouse=True)
def _no_bridges(monkeypatch):
    async def no_bridges(session, tenant_id):
        return None

    monkeypatch.setattr(onboarding_sync, "ensure_products_provisioned", no_bridges)


async def _event(db_session, event_type: str, obj: dict, created: int) -> None:
    await billing.apply_stripe_event(
        db_session, f"evt_{created}_{event_type}", event_type, obj, event_created=created
    )


def _sub(tenant_id, sub_id: str, status: str = "active") -> dict:
    return make_sub(
        "price_sec_m",
        "price_sec_m_appt",
        sub_id=sub_id,
        status=status,
        customer="cus_1",
        tenant_id=tenant_id,
    )


async def _clinic(db_session, **extra):
    ent = await make_clinic(db_session, "secretaria_basico", subscription="sub_old", **extra)
    return ent.tenant_id


async def _row(db_session, tenant_id) -> tuple[str | None, str | None, bool]:
    ent = await db_session.get(Entitlement, tenant_id, populate_existing=True)
    return ent.stripe_subscription_id, ent.status, ent.secretaria_enabled


async def _canceled_then_paid_again(db_session):
    tenant_id = await _clinic(db_session)
    await _event(
        db_session, "customer.subscription.deleted", _sub(tenant_id, "sub_old", "canceled"), 10
    )
    await _event(
        db_session,
        "checkout.session.completed",
        {
            "id": "cs_again",
            "customer": "cus_1",
            "subscription": "sub_new",
            "client_reference_id": str(tenant_id),
            "metadata": {"kind": "existing_tenant", "tenant_id": str(tenant_id)},
        },
        20,
    )
    return tenant_id


@pytest.mark.parametrize(
    "event_type", ["customer.subscription.created", "customer.subscription.updated"]
)
async def test_checkout_first_then_subscription_event_reactivates(
    db_session, monkeypatch, event_type
):
    install_fake_settings(monkeypatch)
    _StripeHTTP({"sub_old": "canceled", "sub_new": "active"}).install(monkeypatch)
    tenant_id = await _canceled_then_paid_again(db_session)

    await _event(db_session, event_type, _sub(tenant_id, "sub_new"), 21)

    assert await _row(db_session, tenant_id) == ("sub_new", "active", True)


async def test_first_payment_still_pending_reactivates_when_it_clears(db_session, monkeypatch):
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP({"sub_old": "canceled", "sub_new": "incomplete"}).install(monkeypatch)
    tenant_id = await _canceled_then_paid_again(db_session)

    pending = _sub(tenant_id, "sub_new", "incomplete")
    await _event(db_session, "customer.subscription.created", pending, 21)
    assert await _row(db_session, tenant_id) == ("sub_new", "canceled", False)

    stripe.subs["sub_new"] = "active"
    await _event(db_session, "customer.subscription.updated", _sub(tenant_id, "sub_new"), 22)

    assert await _row(db_session, tenant_id) == ("sub_new", "active", True)


@pytest.mark.parametrize("stripe_subs", [{"sub_old": "canceled"}, {}], ids=["canceled", "unknown"])
async def test_late_event_of_a_dead_subscription_with_no_deletion_record_is_ignored(
    db_session, monkeypatch, stripe_subs
):
    """A row canceled with no deletion record (older than that table): Stripe decides."""
    install_fake_settings(monkeypatch)
    _StripeHTTP(stripe_subs).install(monkeypatch)
    tenant_id = await _clinic(db_session, status="canceled")

    await _event(db_session, "customer.subscription.updated", _sub(tenant_id, "sub_old"), 30)

    assert (await _row(db_session, tenant_id))[1] == "canceled"


async def test_late_event_after_a_recorded_deletion_is_ignored_without_asking_stripe(
    db_session, monkeypatch
):
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP().install(monkeypatch)
    tenant_id = await _clinic(db_session)
    await _event(
        db_session, "customer.subscription.deleted", _sub(tenant_id, "sub_old", "canceled"), 10
    )

    await _event(db_session, "customer.subscription.updated", _sub(tenant_id, "sub_old"), 30)

    assert (await _row(db_session, tenant_id))[1] == "canceled"
    assert stripe.requests == []


async def test_row_canceled_by_hand_stays_canceled_for_a_subscription_already_applied(
    db_session, monkeypatch
):
    """An admin can set `canceled` while Stripe still bills; the next event must not undo it."""
    install_fake_settings(monkeypatch)
    _StripeHTTP({"sub_old": "active"}).install(monkeypatch)
    tenant_id = await _clinic(db_session)
    await _event(db_session, "customer.subscription.updated", _sub(tenant_id, "sub_old"), 10)
    ent = await db_session.get(Entitlement, tenant_id, populate_existing=True)
    ent.status = "canceled"
    await db_session.commit()

    await _event(db_session, "customer.subscription.updated", _sub(tenant_id, "sub_old"), 30)

    assert (await _row(db_session, tenant_id))[1] == "canceled"
