"""TASK-115: the first charge of a subscription was declined or needs bank confirmation.

Stripe leaves the subscription `incomplete` for 23 h with an open invoice that can still be
paid on its hosted page. Until then the clinic gets one e-mail and a notice on the billing
screen, both pointing at that page, and no second purchase can be opened.

No real Stripe call: `_stripe_get` / `_stripe_post` are replaced by recording fakes.
"""

from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from brain_api.services import billing, mailer
from tests.billing_fakes import set_entitlement
from tests.test_billing import _event, _post_webhook, _tenant_ids
from tests.test_billing_role_gate import PASSWORD, _add_user
from tests.test_rbac import (
    CLINIC_A,
    CLINIC_B,
    OWNER_A_EMAIL,
    OWNER_A_PASSWORD,
    _bearer,
    _token,
)
from tests.test_task115_tenant_setup_checkout import (
    _checkout,
    _entitlement,
    _record_bridges,
    _register,
    _settings,
    _setup_obj,
    _signup_obj,
    _yearly_sub,
)

MISSING = object()  # an id Stripe answers 404 for
PAY_URL = "https://invoice.stripe.test/i/first"
TEMPLATE = "first_charge_pending"
SAVE_CARD = "payment_settings[save_default_payment_method]"
HOUR = 3600


def _now() -> int:
    return int(datetime.now(UTC).timestamp())


def _incomplete(tenant_id, *, created=None, **kwargs) -> dict:
    sub = _yearly_sub(tenant_id, **kwargs)
    sub["status"] = "incomplete"
    sub["created"] = _now() if created is None else created
    sub["latest_invoice"] = {"id": "in_1", "status": "open", "hosted_invoice_url": PAY_URL}
    return sub


class _Stripe:
    """`current` is what `GET /v1/subscriptions/{id}` answers (an exception is raised)."""

    def __init__(self, *, current=None, created=None):
        self.current = current
        self.created = created
        self.gets: list[str] = []
        self.posts: list[str] = []
        self.sent: dict[str, dict] = {}

    async def get(self, path, *, missing_ok=False):
        self.gets.append(path)
        if path.startswith("/v1/subscriptions?"):
            return {"object": "list", "data": [], "has_more": False}
        if path.startswith("/v1/setup_intents/"):
            return {"id": "seti_y1", "payment_method": "pm_saved"}
        if path.startswith("/v1/subscriptions/"):
            if self.current is MISSING:
                if missing_ok:
                    return {}
                raise HTTPException(502, "stripe_error")
            if isinstance(self.current, Exception):
                raise self.current
            if self.current is not None:
                return self.current
        raise AssertionError(f"unexpected GET {path}")

    async def post(self, path, data, *, idempotency_key=None):
        self.posts.append(path)
        self.sent[path] = data
        if path == "/v1/subscriptions":
            self.current = self.created
            return self.created
        if path == "/v1/checkout/sessions":
            return {"id": "cs_new", "url": "https://checkout.stripe.test/cs_new"}
        raise AssertionError(f"unexpected POST {path}")

    def install(self, monkeypatch) -> "_Stripe":
        monkeypatch.setattr(billing, "_stripe_get", self.get)
        monkeypatch.setattr(billing, "_stripe_post", self.post)
        return self


async def _pending_route(client):
    token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    return await client.get("/billing/pending-payment", headers=_bearer(token))


async def _unpaid_tenant_a(client, **fields) -> str:
    tenant_a = (await _tenant_ids(client))[CLINIC_A]
    await set_entitlement(
        tenant_a,
        **{
            "stripe_customer_id": "cus_y1",
            "stripe_subscription_id": "sub_y1",
            "status": "inactive",
            "secretaria_enabled": False,
            "precheck_enabled": False,
            **fields,
        },
    )
    return tenant_a


# --- GET /billing/pending-payment --------------------------------------------------------


async def test_pending_payment_gives_the_stripe_page_and_the_deadline(client, monkeypatch):
    _settings(monkeypatch)
    tenant_a = await _unpaid_tenant_a(client)
    created = _now() - HOUR
    stripe = _Stripe(current=_incomplete(tenant_a, created=created)).install(monkeypatch)

    resp = await _pending_route(client)

    assert resp.status_code == 200, resp.text
    pending = resp.json()["pending"]
    assert pending["url"] == PAY_URL
    assert datetime.fromisoformat(pending["expires_at"]).timestamp() == created + 23 * HOUR
    assert stripe.gets == ["/v1/subscriptions/sub_y1?expand[]=latest_invoice"]


async def test_courtesy_clinic_with_an_unpaid_subscription_also_sees_it(client, monkeypatch):
    _settings(monkeypatch)
    tenant_a = await _unpaid_tenant_a(
        client, status="active", precheck_enabled=True, manual_products=["precheck"]
    )
    _Stripe(current=_incomplete(tenant_a)).install(monkeypatch)

    resp = await _pending_route(client)

    assert resp.json()["pending"]["url"] == PAY_URL


async def test_paid_clinic_is_answered_without_asking_stripe(client, monkeypatch):
    _settings(monkeypatch)
    await _unpaid_tenant_a(client, status="active", secretaria_enabled=True)
    stripe = _Stripe().install(monkeypatch)

    resp = await _pending_route(client)

    assert resp.json() == {"pending": None}
    assert stripe.gets == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "incomplete_expired"},
        {"status": "active"},
        {"created": 1_700_000_000},
        {"latest_invoice": {"id": "in_1", "status": "void", "hosted_invoice_url": PAY_URL}},
        {"latest_invoice": {"id": "in_1", "status": "open"}},
        {"latest_invoice": "in_1"},
    ],
    ids=["expired", "paid", "past_deadline", "void_invoice", "no_url", "not_expanded"],
)
async def test_nothing_to_pay(client, monkeypatch, overrides):
    _settings(monkeypatch)
    tenant_a = await _unpaid_tenant_a(client)
    _Stripe(current={**_incomplete(tenant_a), **overrides}).install(monkeypatch)

    resp = await _pending_route(client)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"pending": None}


async def test_a_stripe_failure_never_breaks_the_billing_screen(client, monkeypatch):
    _settings(monkeypatch)
    await _unpaid_tenant_a(client)
    _Stripe(current=HTTPException(502, "stripe_unavailable")).install(monkeypatch)

    resp = await _pending_route(client)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"pending": None}


async def test_the_payment_page_is_only_for_who_manages_billing(client, monkeypatch):
    _settings(monkeypatch)
    tenant_a = await _unpaid_tenant_a(client)
    _Stripe(current=_incomplete(tenant_a)).install(monkeypatch)
    await _add_user(tenant_a, "doctor@example.com", "doctor")
    doctor = _bearer(await _token(client, "doctor@example.com", PASSWORD))

    resp = await client.get("/billing/pending-payment", headers=doctor)

    assert resp.status_code == 403
    assert PAY_URL not in resp.text


# --- No second purchase while the first one can still be paid ------------------------------


@pytest.mark.parametrize("plan", ["secretaria_anual", "secretaria_basico"])
async def test_checkout_is_refused_while_a_payment_is_pending(client, monkeypatch, plan):
    _settings(monkeypatch)
    tenant_a = await _unpaid_tenant_a(client)
    stripe = _Stripe(current=_incomplete(tenant_a)).install(monkeypatch)

    resp = await _checkout(client, {"plan": plan})

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "payment_pending"
    assert stripe.posts == []


async def test_checkout_reopens_once_the_first_purchase_expired(client, monkeypatch):
    _settings(monkeypatch)
    tenant_a = await _unpaid_tenant_a(client)
    expired = {**_incomplete(tenant_a), "status": "incomplete_expired"}
    stripe = _Stripe(current=expired).install(monkeypatch)

    resp = await _checkout(client, {"plan": "secretaria_anual"})

    assert resp.status_code == 200, resp.text
    assert stripe.posts == ["/v1/checkout/sessions"]


async def test_a_subscription_stripe_does_not_know_never_blocks_the_checkout(client, monkeypatch):
    """Left over from other keys (test mode to live)."""
    _settings(monkeypatch)
    await _unpaid_tenant_a(client)
    stripe = _Stripe(current=MISSING).install(monkeypatch)

    resp = await _checkout(client, {"plan": "secretaria_anual"})

    assert resp.status_code == 200, resp.text
    assert stripe.posts == ["/v1/checkout/sessions"]


async def test_checkout_fails_closed_when_stripe_cannot_answer(client, monkeypatch):
    _settings(monkeypatch)
    await _unpaid_tenant_a(client)
    stripe = _Stripe(current=HTTPException(502, "stripe_unavailable")).install(monkeypatch)

    resp = await _checkout(client, {"plan": "secretaria_anual"})

    assert resp.status_code == 502
    assert stripe.posts == []


async def test_a_second_paid_setup_session_charges_nothing_while_one_is_pending(
    client, monkeypatch
):
    """Two card pages opened before either one finished."""
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    tenant_a = await _unpaid_tenant_a(client)
    stripe = _Stripe(current=_incomplete(tenant_a)).install(monkeypatch)

    resp = await _post_webhook(
        client,
        _event(
            "evt_second",
            "checkout.session.completed",
            _setup_obj(tenant_a, "secretaria_anual", session_id="cs_second"),
        ),
    )

    assert resp.status_code == 200, resp.text
    assert stripe.posts == []
    assert (await _entitlement(tenant_a)).stripe_subscription_id == "sub_y1"


# --- The declined invoice itself ----------------------------------------------------------


async def test_a_failed_first_invoice_does_not_mark_the_clinic_overdue(client, monkeypatch):
    _settings(monkeypatch)
    tenant_a = await _unpaid_tenant_a(client)

    resp = await _post_webhook(
        client,
        _event(
            "evt_first_failed",
            "invoice.payment_failed",
            {"customer": "cus_y1", "billing_reason": "subscription_create"},
        ),
    )

    assert resp.status_code == 200, resp.text
    assert (await _entitlement(tenant_a)).status == "inactive"


async def test_a_failed_renewal_still_marks_the_clinic_overdue(client, monkeypatch):
    _settings(monkeypatch)
    tenant_a = await _unpaid_tenant_a(client, status="active", secretaria_enabled=True)

    await _post_webhook(
        client,
        _event(
            "evt_renewal_failed",
            "invoice.payment_failed",
            {"customer": "cus_y1", "billing_reason": "subscription_cycle"},
        ),
    )

    assert (await _entitlement(tenant_a)).status == "past_due"


# --- The e-mail ----------------------------------------------------------------------------


async def _buy_yearly(client, monkeypatch, *, status: str):
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    created = {**_incomplete(tenant_b), "status": status}
    stripe = _Stripe(created=created).install(monkeypatch)
    event = _event(
        "evt_buy", "checkout.session.completed", _setup_obj(tenant_b, "secretaria_anual")
    )
    resp = await _post_webhook(client, event)
    assert resp.status_code == 200, resp.text
    return tenant_b, stripe, event


async def test_incomplete_purchase_mails_the_gestores_once(client, monkeypatch, mail_spy):
    _settings(monkeypatch)
    _record_bridges(monkeypatch)

    _, _, event = await _buy_yearly(client, monkeypatch, status="incomplete")
    await _post_webhook(client, event)  # Stripe redelivery

    sent = mail_spy.of(TEMPLATE)
    assert sent, "the gestores are told"
    assert len({to for to, _, _ in sent}) == len(sent)
    assert {variables["link"] for _, _, variables in sent} == {PAY_URL}
    assert all(set(variables) == {"clinic_name", "link"} for _, _, variables in sent)


async def test_a_broken_notice_never_fails_the_webhook(client, monkeypatch):
    _settings(monkeypatch)
    _record_bridges(monkeypatch)

    async def broken(*args, **kwargs):
        raise RuntimeError("smtp exploded")

    monkeypatch.setattr(mailer, "send_email", broken)

    await _buy_yearly(client, monkeypatch, status="incomplete")  # asserts the 200


async def test_paid_purchase_mails_nothing(client, monkeypatch, mail_spy):
    _settings(monkeypatch)
    _record_bridges(monkeypatch)

    await _buy_yearly(client, monkeypatch, status="active")

    assert mail_spy.of(TEMPLATE) == []


async def test_paying_on_the_stripe_page_switches_the_plan_on(client, monkeypatch):
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    tenant_b, _, _ = await _buy_yearly(client, monkeypatch, status="incomplete")
    assert (await _entitlement(tenant_b)).secretaria_enabled is False

    await _post_webhook(
        client,
        _event("evt_paid", "customer.subscription.updated", _yearly_sub(tenant_b)),
    )

    ent = await _entitlement(tenant_b)
    assert ent.status == "active"
    assert ent.secretaria_enabled is True
    assert ent.plan == "secretaria_anual"


async def test_the_card_used_on_the_stripe_page_replaces_the_declined_one(client, monkeypatch):
    """Without it Stripe keeps the declined card for every later invoice."""
    _settings(monkeypatch)
    _record_bridges(monkeypatch)

    _, stripe, _ = await _buy_yearly(client, monkeypatch, status="incomplete")

    assert stripe.sent["/v1/subscriptions"][SAVE_CARD] == "on_subscription"


async def test_an_expired_first_purchase_does_not_lock_a_courtesy_clinic(client, monkeypatch):
    """The grant keeps the row `active`, so a dead subscription id would block forever."""
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    tenant_a = await _unpaid_tenant_a(
        client, status="active", precheck_enabled=True, manual_products=["precheck"]
    )
    expired = {**_yearly_sub(tenant_a), "status": "incomplete_expired"}
    _Stripe(current=expired).install(monkeypatch)

    await _post_webhook(client, _event("evt_expired", "customer.subscription.updated", expired))

    ent = await _entitlement(tenant_a)
    assert ent.stripe_subscription_id is None
    assert ent.precheck_enabled is True
    resp = await _checkout(client, {"plan": "secretaria_anual"})
    assert resp.status_code == 200, resp.text


async def test_new_signup_with_an_unconfirmed_charge_is_mailed_too(client, monkeypatch, mail_spy):
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    intent_id, tenant_id = await _register(client, "pendente@example.com", ["secretaria_anual"])
    mail_spy.calls.clear()
    created = _incomplete(tenant_id, sub_id="sub_signup_p", customer="cus_signup_y")
    stripe = _Stripe(created=created).install(monkeypatch)

    resp = await _post_webhook(
        client, _event("evt_signup_pending", "checkout.session.completed", _signup_obj(intent_id))
    )

    assert resp.status_code == 200, resp.text
    assert [to for to, _, _ in mail_spy.of(TEMPLATE)] == ["pendente@example.com"]
    assert stripe.sent["/v1/subscriptions"][SAVE_CARD] == "on_subscription"


def test_the_mail_carries_the_deadline_and_the_link():
    subject, body = mailer.render(TEMPLATE, {"clinic_name": "Clínica Sol", "link": PAY_URL})

    assert "Clínica Sol" in subject
    assert PAY_URL in body
    assert "23 horas" in body
