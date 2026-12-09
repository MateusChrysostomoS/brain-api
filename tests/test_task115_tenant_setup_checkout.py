"""TASK-115 Plan 2 Task 5: the yearly plan bought from an EXISTING account.

A yearly plan (`PlanDef.interval != "month"`) cannot ride a subscription-mode Checkout
Session together with its monthly metered price, so `POST /billing/checkout` opens a
SETUP-mode session for it (card capture only, `metadata[kind]=existing_tenant_setup`) and
the `checkout.session.completed` webhook creates the subscription server-side, in flexible
billing mode, from the allow-listed `metadata.catalog_ids`.

Also here: the cold-signup flow sells the yearly plan unchanged (mixed-interval items), and
`provision_tenant_from_intent` fills trial + metered prices through the single writer.

No real Stripe call: `_stripe_get` / `_stripe_post` are replaced by recording fakes.
"""

import json
from uuid import UUID

import pytest
from structlog.testing import capture_logs

from brain_api.models import Entitlement, ProcessedStripeEvent, Tenant
from brain_api.services import billing, onboarding_sync
from tests.billing_fakes import install_fake_settings, make_sub, set_entitlement
from tests.signup_helpers import verified_signup
from tests.test_billing import _event, _post_webhook, _tenant_ids
from tests.test_courtesy_coupon import _sessao
from tests.test_rbac import (
    CLINIC_A,
    CLINIC_B,
    OWNER_A_EMAIL,
    OWNER_A_PASSWORD,
    _bearer,
    _token,
)

T0 = 1_700_000_000
DAY = 86_400
MONTH = 30 * DAY
YEAR = 365 * DAY

SIGNUP_SUCCESS = "http://localhost:3000/checkout/sucesso/?session_id={CHECKOUT_SESSION_ID}"


def _settings(monkeypatch):
    return install_fake_settings(
        monkeypatch,
        STRIPE_SETUP_CURRENCY="brl",
        STRIPE_SIGNUP_CHECKOUT_SUCCESS_URL=SIGNUP_SUCCESS,
    )


class _Stripe:
    """Recording fake for `billing._stripe_get` / `billing._stripe_post`."""

    def __init__(self, *, listed=None, payment_method="pm_saved", created=None):
        self.listed = listed or []
        self.payment_method = payment_method
        self.created = created
        self.gets: list[str] = []
        self.posts: list[tuple[str, dict, str | None]] = []

    async def get(self, path):
        self.gets.append(path)
        if path.startswith("/v1/subscriptions?"):
            return {"object": "list", "data": self.listed, "has_more": False}
        if path.startswith("/v1/setup_intents/"):
            return {"id": path.rsplit("/", 1)[-1], "payment_method": self.payment_method}
        raise AssertionError(f"unexpected GET {path}")

    async def post(self, path, data, *, idempotency_key=None):
        self.posts.append((path, data, idempotency_key))
        if path == "/v1/checkout/sessions":
            return {"id": "cs_new", "url": "https://checkout.stripe.test/cs_new"}
        if path == "/v1/subscriptions":
            return self.created
        raise AssertionError(f"unexpected POST {path}")

    def install(self, monkeypatch) -> "_Stripe":
        monkeypatch.setattr(billing, "_stripe_get", self.get)
        monkeypatch.setattr(billing, "_stripe_post", self.post)
        return self


def _record_bridges(monkeypatch) -> list[UUID]:
    seen: list[UUID] = []

    async def fake(session, tenant_id):
        seen.append(tenant_id)

    monkeypatch.setattr(onboarding_sync, "ensure_products_provisioned", fake)
    return seen


def _yearly_sub(tenant_id: str, *, sub_id="sub_y1", customer="cus_y1", session_id="cs_y1"):
    return make_sub(
        "price_sec_y",
        "price_sec_y_appt",
        sub_id=sub_id,
        customer=customer,
        top_level_period=False,
        item_periods={"price_sec_y": (T0, T0 + YEAR), "price_sec_y_appt": (T0, T0 + MONTH)},
        metadata={"tenant_id": tenant_id, "checkout_session_id": session_id},
    )


def _setup_obj(tenant_id: str, catalog_ids: str, *, session_id="cs_y1", customer="cus_y1"):
    return {
        "id": session_id,
        "object": "checkout.session",
        "mode": "setup",
        "customer": customer,
        "setup_intent": "seti_y1",
        "client_reference_id": tenant_id,
        "metadata": {
            "kind": "existing_tenant_setup",
            "tenant_id": tenant_id,
            "catalog_ids": catalog_ids,
        },
    }


async def _entitlement(tenant_id: str) -> Entitlement:
    async with _sessao() as session:
        ent = await session.get(Entitlement, UUID(tenant_id))
        assert ent is not None
        return ent


async def _checkout(client, body: dict):
    token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    return await client.post("/billing/checkout", headers=_bearer(token), json=body)


# --- needs_server_side_subscription ----------------------------------------------------


def test_needs_server_side_subscription(monkeypatch):
    install_fake_settings(monkeypatch)
    yearly = billing.CheckoutSelection("secretaria_anual", ())
    monthly = billing.CheckoutSelection("secretaria_basico", ())
    combo = billing.CheckoutSelection("complete_clinic_combo", ())
    assert billing.needs_server_side_subscription(yearly) is True
    assert billing.needs_server_side_subscription(monthly) is False
    assert billing.needs_server_side_subscription(combo) is False


# --- POST /billing/checkout --------------------------------------------------------------


async def test_yearly_checkout_uses_setup_mode(client, monkeypatch):
    _settings(monkeypatch)
    stripe = _Stripe().install(monkeypatch)
    tenant_a = (await _tenant_ids(client))[CLINIC_A]

    resp = await _checkout(client, {"plan": "secretaria_anual", "addons": ["multi_professional"]})

    assert resp.status_code == 200, resp.text
    assert resp.json()["url"] == "https://checkout.stripe.test/cs_new"
    [(path, data, key)] = stripe.posts
    assert path == "/v1/checkout/sessions"
    assert data["mode"] == "setup"
    assert data["currency"] == "brl"
    assert data["metadata[kind]"] == "existing_tenant_setup"
    assert data["metadata[tenant_id]"] == tenant_a
    assert data["metadata[catalog_ids]"] == "secretaria_anual,multi_professional"
    assert data["client_reference_id"] == tenant_a
    assert data["customer_creation"] == "always"
    assert "customer" not in data
    assert not [k for k in data if k.startswith(("line_items[", "subscription_data["))]
    assert data["success_url"] == "http://localhost:3000/app?checkout=success"
    assert data["cancel_url"] == "http://localhost:3000/app?checkout=cancelled"
    assert key is not None and key.startswith(f"checkout-{tenant_a}-")


async def test_yearly_checkout_reuses_existing_customer(client, monkeypatch):
    _settings(monkeypatch)
    stripe = _Stripe().install(monkeypatch)
    tenant_a = (await _tenant_ids(client))[CLINIC_A]
    await set_entitlement(tenant_a, stripe_customer_id="cus_known", status="canceled")

    resp = await _checkout(client, {"plan": "secretaria_anual"})

    assert resp.status_code == 200, resp.text
    [(_, data, _)] = stripe.posts
    assert data["customer"] == "cus_known"
    assert "customer_creation" not in data
    assert data["metadata[catalog_ids]"] == "secretaria_anual"


async def test_monthly_checkout_unchanged_subscription_mode(client, monkeypatch):
    _settings(monkeypatch)
    stripe = _Stripe().install(monkeypatch)

    resp = await _checkout(client, {"plan": "secretaria_basico"})

    assert resp.status_code == 200, resp.text
    [(_, data, _)] = stripe.posts
    assert data["mode"] == "subscription"
    assert data["metadata[kind]"] == "existing_tenant"
    assert data["line_items[0][price]"] == "price_sec_m"
    assert data["line_items[1][price]"] == "price_sec_m_appt"
    assert data["subscription_data[billing_mode][type]"] == "flexible"
    assert "metadata[catalog_ids]" not in data
    assert "currency" not in data


async def test_yearly_checkout_still_guarded_409(client, monkeypatch):
    _settings(monkeypatch)
    stripe = _Stripe().install(monkeypatch)
    tenant_a = (await _tenant_ids(client))[CLINIC_A]
    await set_entitlement(
        tenant_a, stripe_customer_id="cus_live", stripe_subscription_id="sub_live", status="active"
    )

    resp = await _checkout(client, {"plan": "secretaria_anual"})

    assert resp.status_code == 409
    assert resp.json() == {"detail": "has_active_subscription"}
    assert stripe.posts == [] and stripe.gets == []


# --- webhook: checkout.session.completed, kind=existing_tenant_setup ----------------------


async def test_setup_webhook_creates_flexible_yearly_subscription(client, monkeypatch):
    _settings(monkeypatch)
    bridges = _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    stripe = _Stripe(created=_yearly_sub(tenant_b)).install(monkeypatch)

    resp = await _post_webhook(
        client,
        _event(
            "evt_ts_create", "checkout.session.completed", _setup_obj(tenant_b, "secretaria_anual")
        ),
    )

    assert resp.status_code == 200, resp.text
    assert stripe.gets == [
        "/v1/subscriptions?customer=cus_y1&status=all&limit=20",
        "/v1/setup_intents/seti_y1",
    ]
    [(path, data, key)] = stripe.posts
    assert path == "/v1/subscriptions"
    assert key == "tenant-sub-cs_y1"
    items = []
    index = 0
    while f"items[{index}][price]" in data:
        items.append((data[f"items[{index}][price]"], data.get(f"items[{index}][quantity]")))
        index += 1
    assert items == [("price_sec_y", "1"), ("price_sec_y_appt", None)]
    assert data["billing_mode[type]"] == "flexible"
    assert data["customer"] == "cus_y1"
    assert data["default_payment_method"] == "pm_saved"
    assert data["proration_behavior"] == "none"
    assert data["metadata[tenant_id]"] == tenant_b
    assert data["metadata[checkout_session_id]"] == "cs_y1"
    assert "trial_period_days" not in data

    ent = await _entitlement(tenant_b)
    assert ent.plan == "secretaria_anual"
    assert ent.secretaria_enabled is True
    assert ent.status == "active"
    assert ent.stripe_customer_id == "cus_y1"
    assert ent.stripe_subscription_id == "sub_y1"
    assert ent.stripe_metered_prices == ["booked_appointments"]
    assert bridges == [UUID(tenant_b)]


async def test_setup_webhook_redelivery_reuses_subscription(client, monkeypatch):
    _settings(monkeypatch)
    bridges = _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    existing = _yearly_sub(tenant_b, sub_id="sub_y2", customer="cus_y2", session_id="cs_y2")
    other = _yearly_sub(tenant_b, sub_id="sub_other", customer="cus_y2", session_id="cs_other")
    stripe = _Stripe(listed=[other, existing]).install(monkeypatch)

    resp = await _post_webhook(
        client,
        _event(
            "evt_ts_redeliver",
            "checkout.session.completed",
            _setup_obj(tenant_b, "secretaria_anual", session_id="cs_y2", customer="cus_y2"),
        ),
    )

    assert resp.status_code == 200, resp.text
    assert stripe.posts == []
    assert stripe.gets == ["/v1/subscriptions?customer=cus_y2&status=all&limit=20"]
    ent = await _entitlement(tenant_b)
    assert ent.stripe_subscription_id == "sub_y2"
    assert ent.plan == "secretaria_anual"
    assert ent.secretaria_enabled is True
    assert bridges == [UUID(tenant_b)]


async def test_setup_webhook_tampered_catalog_ids_acks_without_charge(client, monkeypatch):
    _settings(monkeypatch)
    bridges = _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    stripe = _Stripe(created=_yearly_sub(tenant_b)).install(monkeypatch)

    with capture_logs() as logs:
        resp = await _post_webhook(
            client,
            _event(
                "evt_ts_tampered",
                "checkout.session.completed",
                _setup_obj(tenant_b, "secretaria_anual,unknown"),
            ),
        )

    assert resp.status_code == 200, resp.text
    assert stripe.posts == [] and stripe.gets == []
    failures = [e for e in logs if e["event"] == "tenant_setup_checkout_failed"]
    assert len(failures) == 1
    assert failures[0]["log_level"] == "error"
    assert failures[0]["reason"] == "unknown_addon:unknown"
    async with _sessao() as session:  # acked: the dedup row is committed
        assert await session.get(ProcessedStripeEvent, "evt_ts_tampered") is not None
    ent = await _entitlement(tenant_b)
    assert ent.stripe_subscription_id != "sub_y1"
    assert ent.stripe_customer_id != "cus_y1"
    assert bridges == []


async def test_setup_webhook_blocked_when_other_live_subscription(client, monkeypatch):
    _settings(monkeypatch)
    bridges = _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    await set_entitlement(
        tenant_b,
        plan="secretaria_basico",
        status="active",
        secretaria_enabled=True,
        stripe_customer_id="cus_y1",
        stripe_subscription_id="sub_live_other",
    )
    stripe = _Stripe(created=_yearly_sub(tenant_b)).install(monkeypatch)

    with capture_logs() as logs:
        resp = await _post_webhook(
            client,
            _event(
                "evt_ts_blocked",
                "checkout.session.completed",
                _setup_obj(tenant_b, "secretaria_anual"),
            ),
        )

    assert resp.status_code == 200, resp.text
    assert stripe.posts == []
    assert stripe.gets == ["/v1/subscriptions?customer=cus_y1&status=all&limit=20"]
    blocked = [e for e in logs if e["event"] == "tenant_setup_checkout_blocked"]
    assert len(blocked) == 1 and blocked[0]["log_level"] == "error"
    ent = await _entitlement(tenant_b)
    assert ent.stripe_subscription_id == "sub_live_other"
    assert ent.plan == "secretaria_basico"
    assert bridges == []


async def test_setup_webhook_missing_payment_method_propagates(client, monkeypatch):
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    stripe = _Stripe(payment_method=None, created=_yearly_sub(tenant_b)).install(monkeypatch)

    resp = await _post_webhook(
        client,
        _event(
            "evt_ts_nopm", "checkout.session.completed", _setup_obj(tenant_b, "secretaria_anual")
        ),
    )

    # Not acked: Stripe redelivers once the SetupIntent settles. Nothing was written.
    assert resp.status_code >= 500
    assert stripe.posts == []
    await _assert_nothing_committed(tenant_b, "evt_ts_nopm")

    # The SetupIntent settled: the SAME event redelivered now creates the subscription once.
    stripe.payment_method = "pm_saved"
    again = await _post_webhook(
        client,
        _event(
            "evt_ts_nopm", "checkout.session.completed", _setup_obj(tenant_b, "secretaria_anual")
        ),
    )
    assert again.status_code == 200, again.text
    assert again.json() == {"received": True, "duplicate": False}
    assert [path for path, _, _ in stripe.posts] == ["/v1/subscriptions"]
    ent = await _entitlement(tenant_b)
    assert ent.stripe_subscription_id == "sub_y1"
    assert ent.stripe_customer_id == "cus_y1"


async def test_setup_webhook_reused_but_other_live_subscription_logs_error(client, monkeypatch):
    _settings(monkeypatch)
    bridges = _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    await set_entitlement(
        tenant_b,
        plan="secretaria_basico",
        status="active",
        secretaria_enabled=True,
        stripe_customer_id="cus_y1",
        stripe_subscription_id="sub_live_other",
    )
    stripe = _Stripe(listed=[_yearly_sub(tenant_b)]).install(monkeypatch)

    with capture_logs() as logs:
        resp = await _post_webhook(
            client,
            _event(
                "evt_ts_reuse_stale",
                "checkout.session.completed",
                _setup_obj(tenant_b, "secretaria_anual"),
            ),
        )

    assert resp.status_code == 200, resp.text
    assert stripe.posts == []
    errors = [e for e in logs if e["event"] == "tenant_setup_checkout_failed"]
    assert len(errors) == 1 and errors[0]["log_level"] == "error"
    assert errors[0]["reason"] == "other_live_subscription"
    ent = await _entitlement(tenant_b)
    assert ent.stripe_subscription_id == "sub_live_other"
    assert bridges == []


@pytest.mark.parametrize("reused", [False, True], ids=["created", "reused"])
async def test_setup_webhook_incomplete_subscription_logs_error(client, monkeypatch, reused):
    """Review M3: the first yearly invoice needs 3DS / is declined -> subscription
    `incomplete`, nothing granted (fail closed) — and an ERROR so someone follows up."""
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    incomplete = {**_yearly_sub(tenant_b), "status": "incomplete"}
    stripe = (_Stripe(listed=[incomplete]) if reused else _Stripe(created=incomplete)).install(
        monkeypatch
    )

    with capture_logs() as logs:
        resp = await _post_webhook(
            client,
            _event(
                f"evt_ts_incomplete_{reused}",
                "checkout.session.completed",
                _setup_obj(tenant_b, "secretaria_anual"),
            ),
        )

    assert resp.status_code == 200, resp.text
    assert len(stripe.posts) == (0 if reused else 1)
    [entry] = [e for e in logs if e["event"] == "tenant_setup_subscription_incomplete"]
    assert entry["log_level"] == "error"
    assert set(entry) == {
        "event",
        "log_level",
        "tenant_id",
        "session_id",
        "subscription_id",
        "subscription_status",
    }
    assert entry["subscription_id"] == "sub_y1"
    assert entry["subscription_status"] == "incomplete"
    ent = await _entitlement(tenant_b)
    assert ent.secretaria_enabled is False  # nothing granted on an unpaid subscription


async def test_setup_webhook_active_subscription_logs_no_incomplete_error(client, monkeypatch):
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    _Stripe(created=_yearly_sub(tenant_b)).install(monkeypatch)

    with capture_logs() as logs:
        resp = await _post_webhook(
            client,
            _event(
                "evt_ts_active_no_err",
                "checkout.session.completed",
                _setup_obj(tenant_b, "secretaria_anual"),
            ),
        )

    assert resp.status_code == 200, resp.text
    assert not [e for e in logs if e["event"] == "tenant_setup_subscription_incomplete"]


async def _assert_nothing_committed(tenant_id: str, event_id: str) -> None:
    """No dedup row (Stripe's redelivery must re-run the handler) and no customer link."""
    async with _sessao() as session:
        assert await session.get(ProcessedStripeEvent, event_id) is None
        ent = await session.get(Entitlement, UUID(tenant_id))
        assert ent is None or ent.stripe_customer_id != "cus_y1"


async def test_setup_webhook_price_not_configured_is_not_acked(client, monkeypatch):
    """Fail closed (spec §7.2): a 503 `price_not_configured` at webhook time is a config gap,
    not a bad purchase — the card is saved, so acking would lose the purchase forever."""
    from tests.billing_fakes import PRICE_MAP

    _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    without_yearly = {k: v for k, v in PRICE_MAP.items() if not k.startswith("secretaria_anual")}
    install_fake_settings(
        monkeypatch,
        STRIPE_SETUP_CURRENCY="brl",
        STRIPE_SIGNUP_CHECKOUT_SUCCESS_URL=SIGNUP_SUCCESS,
        STRIPE_PRICE_MAP=json.dumps(without_yearly),
    )
    stripe = _Stripe(created=_yearly_sub(tenant_b)).install(monkeypatch)
    event = _event(
        "evt_ts_unpriced", "checkout.session.completed", _setup_obj(tenant_b, "secretaria_anual")
    )

    with capture_logs() as logs:
        resp = await _post_webhook(client, event)

    assert resp.status_code >= 500
    assert stripe.posts == [] and stripe.gets == []
    failures = [e for e in logs if e["event"] == "tenant_setup_checkout_failed"]
    assert len(failures) == 1 and failures[0]["log_level"] == "error"
    assert failures[0]["reason"] == "price_not_configured:secretaria_anual"
    await _assert_nothing_committed(tenant_b, "evt_ts_unpriced")

    # The map is fixed: the SAME event redelivered creates the subscription exactly once.
    _settings(monkeypatch)
    again = await _post_webhook(client, event)
    assert again.status_code == 200, again.text
    assert again.json() == {"received": True, "duplicate": False}
    assert [path for path, _, _ in stripe.posts] == ["/v1/subscriptions"]
    ent = await _entitlement(tenant_b)
    assert ent.stripe_subscription_id == "sub_y1"
    assert ent.plan == "secretaria_anual"
    # A further redelivery is a dedup no-op: no second subscription.
    third = await _post_webhook(client, event)
    assert third.json() == {"received": True, "duplicate": True}
    assert len(stripe.posts) == 1


async def test_setup_webhook_test_tenant_ignored(client, monkeypatch):
    _settings(monkeypatch)
    bridges = _record_bridges(monkeypatch)
    tenant_b = (await _tenant_ids(client))[CLINIC_B]
    async with _sessao() as session:
        tenant = await session.get(Tenant, UUID(tenant_b))
        tenant.is_test = True
        await session.commit()
    stripe = _Stripe(created=_yearly_sub(tenant_b)).install(monkeypatch)

    resp = await _post_webhook(
        client,
        _event(
            "evt_ts_test", "checkout.session.completed", _setup_obj(tenant_b, "secretaria_anual")
        ),
    )

    assert resp.status_code == 200, resp.text
    assert stripe.posts == [] and stripe.gets == []
    assert bridges == []


# --- cold signup sells the yearly plan unchanged -----------------------------------------


def _signup_body(email: str, catalog_ids: list[str]) -> dict:
    return {
        "name": "Dr. Anual",
        "clinic_name": "Clinica Anual",
        "email": email,
        "whatsapp_phone": "+5511999990001",
        "password": "signup123",
        "catalog_ids": catalog_ids,
    }


def _signup_obj(intent_id: str) -> dict:
    return {
        "id": "cs_signup_y",
        "customer": "cus_signup_y",
        "setup_intent": "seti_signup_y",
        "client_reference_id": intent_id,
        "metadata": {"kind": "signup_intent", "signup_intent_id": intent_id},
    }


async def _register(client, email: str, catalog_ids: list[str]) -> tuple[str, str]:
    resp = await verified_signup(client, _signup_body(email, catalog_ids))
    assert resp.status_code == 201, resp.text
    intent_id = resp.json()["intent_id"]
    from brain_api.models import SignupIntent

    async with _sessao() as session:
        intent = await session.get(SignupIntent, UUID(intent_id))
        return intent_id, str(intent.tenant_id)


async def test_cold_signup_yearly_creates_mixed_interval_subscription(client, monkeypatch):
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    intent_id, tenant_id = await _register(client, "anual.signup@example.com", ["secretaria_anual"])
    stripe = _Stripe(
        created=_yearly_sub(tenant_id, sub_id="sub_signup_y", customer="cus_signup_y")
    ).install(monkeypatch)

    resp = await _post_webhook(
        client, _event("evt_signup_yearly", "checkout.session.completed", _signup_obj(intent_id))
    )

    assert resp.status_code == 200, resp.text
    [(path, data, _)] = stripe.posts
    assert path == "/v1/subscriptions"
    assert data["items[0][price]"] == "price_sec_y"
    assert data["items[0][quantity]"] == "1"
    assert data["items[1][price]"] == "price_sec_y_appt"
    assert "items[1][quantity]" not in data
    assert "items[2][price]" not in data
    assert data["billing_mode[type]"] == "flexible"
    ent = await _entitlement(tenant_id)
    assert ent.plan == "secretaria_anual"
    assert ent.stripe_subscription_id == "sub_signup_y"


async def test_signup_provisioning_fills_trial_and_metered_prices(client, monkeypatch):
    """The subscription-create response is the only state a fresh signup has until the
    `customer.subscription.*` webhook lands: provisioning writes period, trial AND metered
    prices from it through the same writer `apply_subscription_state` uses."""
    _settings(monkeypatch)
    _record_bridges(monkeypatch)
    intent_id, tenant_id = await _register(
        client, "trial.meters@example.com", ["secretaria_basico"]
    )
    created = make_sub(
        "price_sec_m",
        "price_sec_m_appt",
        sub_id="sub_signup_t",
        customer="cus_signup_y",
        status="trialing",
        top_level_period=False,
        period_start=T0,
        period_end=T0 + MONTH,
        trial=(T0, T0 + 14 * DAY),
    )
    _Stripe(created=created).install(monkeypatch)

    resp = await _post_webhook(
        client, _event("evt_signup_trial", "checkout.session.completed", _signup_obj(intent_id))
    )

    assert resp.status_code == 200, resp.text
    ent = await _entitlement(tenant_id)
    assert ent.status == "trialing"
    assert ent.trial_end is not None
    assert ent.trial_start is not None
    assert ent.period_end is not None
    assert ent.stripe_metered_prices == ["booked_appointments"]
