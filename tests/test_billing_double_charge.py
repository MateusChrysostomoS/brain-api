"""Two ways a clinic could be charged twice (found in the TASK-115 Plan 2 review).

1. The PreCheck top-up Checkout had no idempotency key: two tabs or a client retry opened
   two payable sessions.
2. A clinic could open two subscription checkouts (monthly + yearly, or two monthly ones)
   and pay both: the second completion repointed the row and both kept billing.

Stripe is faked at the HTTP boundary (`httpx.MockTransport`): no real call, and the real
request helpers of `services.billing` run.
"""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qsl

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from structlog.testing import capture_logs

from brain_api.models import Entitlement, PrecheckTopupCredit, ProcessedStripeEvent
from brain_api.services import billing, catalog, onboarding_sync
from tests.billing_fakes import install_fake_settings, make_clinic, make_sub


class _StripeHTTP:
    """Fake Stripe API. `subs` maps subscription id -> status. POSTs honour
    `Idempotency-Key` the way Stripe does: the same key returns the same object."""

    def __init__(
        self,
        subs: dict[str, str] | None = None,
        *,
        delete_status: int = 200,
        invoices: dict[str, dict] | None = None,
        refund_status: int = 200,
    ) -> None:
        self.subs = dict(subs or {})
        self.delete_status = delete_status
        # subscription id -> its latest invoice (returned on the subscription GET)
        self.invoices = dict(invoices or {})
        self.refund_status = refund_status
        self.refunds: list[dict] = []
        self.refund_keys: list[str | None] = []
        self.requests: list[tuple[str, str]] = []
        self.keys: list[str | None] = []
        self._by_key: dict[str, dict] = {}
        self._sessions = 0

    def _refund(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            intent = request.url.params.get("payment_intent")
            return httpx.Response(
                200, json={"data": [r for r in self.refunds if r["payment_intent"] == intent]}
            )
        if self.refund_status >= 400:
            return httpx.Response(self.refund_status, json={"error": {"type": "api_error"}})
        key = request.headers.get("Idempotency-Key")
        self.refund_keys.append(key)
        if key is not None and key in self._by_key:
            return httpx.Response(200, json=self._by_key[key])
        form = dict(parse_qsl(request.content.decode()))
        refund = {
            "id": f"re_{len(self.refunds) + 1}",
            "payment_intent": form["payment_intent"],
            "status": "succeeded",
        }
        self.refunds.append(refund)
        if key is not None:
            self._by_key[key] = refund
        return httpx.Response(200, json=refund)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))
        if path == "/v1/refunds":
            return self._refund(request)
        if request.method == "POST" and path == "/v1/checkout/sessions":
            key = request.headers.get("Idempotency-Key")
            self.keys.append(key)
            if key is not None and key in self._by_key:
                return httpx.Response(200, json=self._by_key[key])
            self._sessions += 1
            body = {"id": f"cs_{self._sessions}", "url": f"https://co.test/cs_{self._sessions}"}
            if key is not None:
                self._by_key[key] = body
            return httpx.Response(200, json=body)
        if request.method == "POST" and path == "/v1/subscriptions":
            tenant_id = dict(parse_qsl(request.content.decode())).get("metadata[tenant_id]")
            return httpx.Response(200, json=make_sub("price_sec_y", tenant_id=tenant_id))
        if path == "/v1/subscriptions":
            return httpx.Response(200, json={"data": []})
        if path.startswith("/v1/setup_intents/"):
            return httpx.Response(200, json={"payment_method": "pm_1"})
        sub_id = path.removeprefix("/v1/subscriptions/")
        if request.method == "GET":
            if sub_id not in self.subs:
                return httpx.Response(404, json={"error": {"code": "resource_missing"}})
            body = {"id": sub_id, "status": self.subs[sub_id]}
            if sub_id in self.invoices:
                body["latest_invoice"] = self.invoices[sub_id]
            return httpx.Response(200, json=body)
        if request.method == "DELETE":
            if self.delete_status >= 400:
                return httpx.Response(self.delete_status, json={"error": {"type": "api_error"}})
            self.subs[sub_id] = "canceled"
            return httpx.Response(200, json={"id": sub_id, "status": "canceled"})
        raise AssertionError(f"unexpected {request.method} {path}")

    def deleted(self) -> list[str]:
        return [path for method, path in self.requests if method == "DELETE"]

    def install(self, monkeypatch) -> "_StripeHTTP":
        real = httpx.AsyncClient
        monkeypatch.setattr(
            billing.httpx,
            "AsyncClient",
            lambda **kwargs: real(transport=httpx.MockTransport(self), **kwargs),
        )
        return self


@pytest.fixture
def clock(monkeypatch):
    """A settable `datetime.now` for services.billing."""

    class _Clock(datetime):
        current = datetime(2026, 12, 10, 10, 5, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(billing, "datetime", _Clock)
    return _Clock


# --- 1. PreCheck top-up ---------------------------------------------------------------------


async def _precheck_clinic(db_session):
    return await make_clinic(
        db_session, precheck_plan=catalog.PLAN_PRECHECK_BASIC, subscription="sub_pc"
    )


async def _buy(db_session, ent, quantity: int = 10) -> str:
    return await billing.create_precheck_topup_checkout_session(db_session, ent.tenant_id, quantity)


async def test_topup_two_tabs_get_the_same_checkout(db_session, monkeypatch, clock):
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP().install(monkeypatch)
    ent = await _precheck_clinic(db_session)

    first = await _buy(db_session, ent)
    clock.current += timedelta(minutes=35)
    second = await _buy(db_session, ent)

    assert first == second
    assert stripe.keys[0] is not None
    assert stripe.keys[0].startswith(f"precheck-topup-{ent.tenant_id}-")


async def test_topup_second_purchase_after_payment_opens_a_new_checkout(
    db_session, monkeypatch, clock
):
    install_fake_settings(monkeypatch)
    _StripeHTTP().install(monkeypatch)
    ent = await _precheck_clinic(db_session)
    first = await _buy(db_session, ent)
    paid = {
        "id": "cs_1",
        "customer": ent.stripe_customer_id,
        "metadata": {"kind": "precheck_topup", "tenant_id": str(ent.tenant_id), "quantity": "10"},
    }
    await billing.apply_stripe_event(db_session, "evt_t1", "checkout.session.completed", paid)
    credits = (await db_session.scalars(select(PrecheckTopupCredit))).all()
    assert len(credits) == 1

    second = await _buy(db_session, ent)

    assert second != first


async def test_topup_another_quantity_opens_its_own_checkout(db_session, monkeypatch, clock):
    install_fake_settings(monkeypatch)
    _StripeHTTP().install(monkeypatch)
    ent = await _precheck_clinic(db_session)

    assert await _buy(db_session, ent, 10) != await _buy(db_session, ent, 20)


# --- 2. Two subscription checkouts paid ------------------------------------------------------


async def _yearly_clinic(db_session, *, status: str = "active"):
    return await make_clinic(
        db_session,
        secretaria_plan=catalog.PLAN_SECRETARIA_ANUAL,
        status=status,
        subscription="sub_first",
        customer="cus_first",
    )


def _paid_monthly(tenant_id, subscription: str = "sub_second") -> dict:
    return {
        "id": "cs_month",
        "customer": "cus_second",
        "subscription": subscription,
        "client_reference_id": str(tenant_id),
        "metadata": {"kind": "existing_tenant", "tenant_id": str(tenant_id)},
    }


async def _complete(db_session, obj: dict, event_id: str = "evt_dup") -> bool:
    return await billing.apply_stripe_event(db_session, event_id, "checkout.session.completed", obj)


async def _row(db_session, tenant_id) -> tuple[str | None, str | None]:
    ent = await db_session.get(Entitlement, tenant_id, populate_existing=True)
    return ent.stripe_subscription_id, ent.stripe_customer_id


@pytest.mark.parametrize(
    "local_status",
    ["active", "inactive"],
    ids=["row_up_to_date", "subscription_events_not_applied_yet"],
)
async def test_second_paid_checkout_is_canceled_not_linked(db_session, monkeypatch, local_status):
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP({"sub_first": "active", "sub_second": "active"}).install(monkeypatch)
    tenant_id = (await _yearly_clinic(db_session, status=local_status)).tenant_id

    with capture_logs() as logs:
        await _complete(db_session, _paid_monthly(tenant_id))

    assert stripe.deleted() == ["/v1/subscriptions/sub_second"]
    assert await _row(db_session, tenant_id) == ("sub_first", "cus_first")
    [entry] = [e for e in logs if e["event"] == "duplicate_subscription_canceled"]
    assert entry["subscription_id"] == "sub_second"


# --- 2b. The duplicate's first payment is refunded (owner decision, 2026-12-11) --------------


def _invoice(*, amount_paid: int = 14999, status: str = "paid", intent: str = "pi_dup") -> dict:
    """The duplicate's first invoice as Stripe API `2025-07-30.basil` returns it with
    `expand[]=latest_invoice.payments`: the payment intent id lives on each invoice payment."""
    return {
        "id": "in_dup",
        "status": status,
        "amount_paid": amount_paid,
        "payments": {
            "data": [
                {
                    "status": "paid" if status == "paid" else "open",
                    "payment": {"type": "payment_intent", "payment_intent": intent},
                }
            ]
        },
    }


def _duplicate_stripe(monkeypatch, invoice: dict, **kwargs) -> _StripeHTTP:
    return _StripeHTTP(
        {"sub_first": "active", "sub_second": "active"},
        invoices={"sub_second": invoice},
        **kwargs,
    ).install(monkeypatch)


async def test_duplicate_first_payment_is_refunded(db_session, monkeypatch):
    install_fake_settings(monkeypatch)
    stripe = _duplicate_stripe(monkeypatch, _invoice())
    tenant_id = (await _yearly_clinic(db_session)).tenant_id

    with capture_logs() as logs:
        await _complete(db_session, _paid_monthly(tenant_id))

    assert stripe.deleted() == ["/v1/subscriptions/sub_second"]
    assert [r["payment_intent"] for r in stripe.refunds] == ["pi_dup"]
    # A fixed key: whatever runs this again, Stripe answers with the same refund.
    assert stripe.refund_keys == ["duplicate-refund-in_dup-pi_dup"]
    [entry] = [e for e in logs if e["event"] == "duplicate_subscription_refunded"]
    assert entry["subscription_id"] == "sub_second"
    assert entry["invoice_id"] == "in_dup"
    assert entry["refund_id"] == "re_1"
    assert entry["tenant_id"] == str(tenant_id)
    assert set(entry) <= {
        "event",
        "log_level",
        "tenant_id",
        "subscription_id",
        "invoice_id",
        "payment_intent_id",
        "refund_id",
        "amount",
    }


@pytest.mark.parametrize(
    "invoice",
    [_invoice(amount_paid=0), _invoice(status="open", amount_paid=0), _invoice(status="void")],
    ids=["zero_amount", "unpaid", "voided"],
)
async def test_nothing_paid_means_no_refund(db_session, monkeypatch, invoice):
    install_fake_settings(monkeypatch)
    stripe = _duplicate_stripe(monkeypatch, invoice)
    tenant_id = (await _yearly_clinic(db_session)).tenant_id

    await _complete(db_session, _paid_monthly(tenant_id))

    assert stripe.deleted() == ["/v1/subscriptions/sub_second"]
    assert ("POST", "/v1/refunds") not in stripe.requests


async def test_redelivery_refunds_only_once(db_session, monkeypatch):
    """The cancel and the refund ran but the commit did not: Stripe delivers the completion
    again, the duplicate is already canceled, and its payment must not be refunded twice."""
    install_fake_settings(monkeypatch)
    stripe = _duplicate_stripe(monkeypatch, _invoice())
    tenant_id = (await _yearly_clinic(db_session)).tenant_id

    await _complete(db_session, _paid_monthly(tenant_id), "evt_dup")
    await _complete(db_session, _paid_monthly(tenant_id), "evt_dup_again")

    assert len(stripe.refunds) == 1
    assert stripe.deleted() == ["/v1/subscriptions/sub_second"]


async def test_refund_failure_keeps_the_cancel_and_tells_a_person(db_session, monkeypatch):
    install_fake_settings(monkeypatch)
    stripe = _duplicate_stripe(monkeypatch, _invoice(), refund_status=500)
    tenant_id = (await _yearly_clinic(db_session)).tenant_id

    with capture_logs() as logs:
        await _complete(db_session, _paid_monthly(tenant_id))

    assert stripe.deleted() == ["/v1/subscriptions/sub_second"]
    assert stripe.refunds == []
    # The event is acked: redelivering it would not cancel anything more.
    assert await db_session.get(ProcessedStripeEvent, "evt_dup") is not None
    assert await _row(db_session, tenant_id) == ("sub_first", "cus_first")
    [entry] = [e for e in logs if e["event"] == "duplicate_subscription_refund_failed"]
    assert entry["log_level"] == "error"
    assert entry["subscription_id"] == "sub_second"


async def test_resubscribe_after_the_old_one_ended_is_linked(db_session, monkeypatch):
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP({"sub_first": "canceled"}).install(monkeypatch)
    tenant_id = (await _yearly_clinic(db_session, status="inactive")).tenant_id

    await _complete(db_session, _paid_monthly(tenant_id))

    assert stripe.deleted() == []
    assert await _row(db_session, tenant_id) == ("sub_second", "cus_second")


async def test_completion_of_the_linked_subscription_touches_nothing_in_stripe(
    db_session, monkeypatch
):
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP().install(monkeypatch)
    tenant_id = (await _yearly_clinic(db_session)).tenant_id

    await _complete(db_session, _paid_monthly(tenant_id, subscription="sub_first"))

    assert stripe.requests == []


@pytest.mark.parametrize("dead", ["canceled", "incomplete_expired"])
async def test_duplicate_already_dead_is_not_canceled_again(db_session, monkeypatch, dead):
    """A redelivery after the cancel succeeded but the commit failed, or a duplicate that
    expired unpaid: Stripe refuses to cancel either."""
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP({"sub_first": "active", "sub_second": dead}).install(monkeypatch)
    tenant_id = (await _yearly_clinic(db_session)).tenant_id

    await _complete(db_session, _paid_monthly(tenant_id))

    assert stripe.deleted() == []
    assert await _row(db_session, tenant_id) == ("sub_first", "cus_first")


async def test_failed_cancel_leaves_the_event_for_redelivery(db_session, monkeypatch):
    install_fake_settings(monkeypatch)
    _StripeHTTP({"sub_first": "active", "sub_second": "active"}, delete_status=500).install(
        monkeypatch
    )
    tenant_id = (await _yearly_clinic(db_session)).tenant_id

    with pytest.raises(HTTPException) as error:
        await _complete(db_session, _paid_monthly(tenant_id))
    await db_session.rollback()

    assert error.value.status_code == 502
    assert await db_session.get(ProcessedStripeEvent, "evt_dup") is None
    assert await _row(db_session, tenant_id) == ("sub_first", "cus_first")


def _paid_yearly(tenant_id) -> dict:
    return {
        "id": "cs_year",
        "customer": "cus_second",
        "setup_intent": "seti_1",
        "metadata": {
            "kind": billing.EXISTING_TENANT_SETUP,
            "tenant_id": str(tenant_id),
            "catalog_ids": "secretaria_anual",
        },
    }


async def test_yearly_blocked_when_monthly_is_linked_but_not_applied_yet(db_session, monkeypatch):
    """Reverse order: the monthly completion linked the id, its subscription events have not
    been applied, so the local status alone does not say it is live."""
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP({"sub_first": "active"}).install(monkeypatch)
    ent = await make_clinic(
        db_session,
        secretaria_plan=catalog.PLAN_SECRETARIA_BASICO,
        status="inactive",
        subscription="sub_first",
        customer="cus_first",
    )
    await _complete(db_session, _paid_yearly(ent.tenant_id), "evt_year")

    assert ("POST", "/v1/subscriptions") not in stripe.requests
    assert (await _row(db_session, ent.tenant_id))[0] == "sub_first"


async def test_yearly_goes_ahead_when_the_linked_id_is_unknown_to_stripe(db_session, monkeypatch):
    """An id left over from other Stripe keys (test -> live) must not block the purchase."""
    install_fake_settings(monkeypatch)
    stripe = _StripeHTTP().install(monkeypatch)
    ent = await make_clinic(
        db_session,
        secretaria_plan=catalog.PLAN_SECRETARIA_BASICO,
        status="canceled",
        subscription="sub_from_test_keys",
    )

    await _complete(db_session, _paid_yearly(ent.tenant_id), "evt_year")

    assert ("POST", "/v1/subscriptions") in stripe.requests


async def test_late_subscription_events_do_not_hide_a_second_payment(db_session, monkeypatch):
    """Two monthly checkouts paid back to back: the second subscription's `created` event
    arrives before the first one's."""
    install_fake_settings(monkeypatch)

    async def no_bridges(session, tenant_id):
        return None

    monkeypatch.setattr(onboarding_sync, "ensure_products_provisioned", no_bridges)
    stripe = _StripeHTTP({"sub_a": "active", "sub_b": "active"}).install(monkeypatch)
    tenant_id = (
        await make_clinic(db_session, status="inactive", subscription=None, customer=None)
    ).tenant_id

    async def created(sub_id: str, customer: str) -> None:
        sub = make_sub(
            "price_sec_m",
            "price_sec_m_appt",
            sub_id=sub_id,
            customer=customer,
            tenant_id=tenant_id,
        )
        await billing.apply_stripe_event(
            db_session,
            f"evt_created_{sub_id}",
            "customer.subscription.created",
            sub,
            event_created=1,
        )

    first = _paid_monthly(tenant_id, "sub_a") | {"customer": "cus_a"}
    second = _paid_monthly(tenant_id, "sub_b") | {"customer": "cus_b"}
    await _complete(db_session, first, "evt_paid_a")
    await created("sub_b", "cus_b")
    await _complete(db_session, second, "evt_paid_b")
    await created("sub_a", "cus_a")

    assert stripe.deleted() == ["/v1/subscriptions/sub_b"]
    assert await _row(db_session, tenant_id) == ("sub_a", "cus_a")
