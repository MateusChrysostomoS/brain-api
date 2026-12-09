"""TASK-115 Plan 2 Task 4: every Stripe request pins API version `2025-07-30.basil`, every
new subscription is created in `flexible` billing mode, and the parsers read the basil
subscription shape (`current_period_*` on the ITEMS, not on the subscription).

No real Stripe call: `httpx.MockTransport` / monkeypatched request helpers only.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from brain_api.models import Entitlement
from brain_api.services import billing, precheck_billing
from tests.billing_fakes import SEC_PRICES, install_fake_settings, make_sub

T0 = 1_700_000_000  # 2023-11-14T22:13:20Z — deliberately NOT a calendar-month boundary
DAY = 86_400
MONTH = 30 * DAY
YEAR = 365 * DAY


def _dt(ts: int) -> datetime:
    return datetime.fromtimestamp(ts, UTC)


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


# --- Stripe-Version on every request ---------------------------------------------------


async def test_every_stripe_request_pins_version(monkeypatch):
    install_fake_settings(monkeypatch)
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "obj_1"})

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        billing.httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)
    )

    await billing._stripe_post("/v1/customers", {"a": "b"})
    await billing._stripe_post("/v1/subscriptions", {"a": "b"}, idempotency_key="k-post")
    await billing._stripe_get("/v1/subscriptions/sub_1")
    await billing._stripe_post_or_raise("/v1/subscriptions/sub_1", {"a": "b"})
    await billing._stripe_post_or_raise(
        "/v1/subscriptions/sub_1", {"a": "b"}, idempotency_key="k-raise"
    )

    assert len(seen) == 5
    for request in seen:
        assert request.headers["Stripe-Version"] == "2025-07-30.basil"
    keys = [request.headers.get("Idempotency-Key") for request in seen]
    assert keys == [None, "k-post", None, None, "k-raise"]


def test_stripe_headers_helper(monkeypatch):
    install_fake_settings(monkeypatch)
    assert billing._stripe_headers(None) == {"Stripe-Version": "2025-07-30.basil"}
    assert billing._stripe_headers("k") == {
        "Stripe-Version": "2025-07-30.basil",
        "Idempotency-Key": "k",
    }
    # A settings fake without the field still pins the version.
    monkeypatch.setattr(billing, "get_settings", lambda: SimpleNamespace())
    assert billing._stripe_headers(None) == {"Stripe-Version": "2025-07-30.basil"}


def test_config_pins_basil():
    from brain_api.config import Settings

    assert Settings.model_fields["STRIPE_API_VERSION"].default == "2025-07-30.basil"


# --- basil-shaped periods ---------------------------------------------------------------


def test_period_from_items_when_top_level_missing():
    sub = make_sub(
        "price_sec_y",
        "price_sec_y_appt",
        top_level_period=False,
        item_periods={"price_sec_y": (T0, T0 + YEAR), "price_sec_y_appt": (T0, T0 + MONTH)},
    )
    assert billing.subscription_period(sub) == (T0, T0 + MONTH)
    assert billing.period_end_of(sub) == T0 + MONTH


def test_period_prefers_top_level_when_present():
    sub = make_sub("price_sec_m", period_start=T0, period_end=T0 + MONTH, item_period=(1, 2))
    assert billing.subscription_period(sub) == (T0, T0 + MONTH)


def test_period_none_when_nothing_carries_one():
    assert billing.subscription_period({"items": {"data": [{"price": {"id": "p"}}]}}) == (
        None,
        None,
    )


def test_apply_state_writes_period_trial_and_metered_prices(monkeypatch):
    install_fake_settings(monkeypatch)
    ent = Entitlement(tenant_id=uuid4())
    billing.apply_subscription_state(
        ent,
        make_sub(
            "price_sec_m",
            "price_sec_m_appt",
            status="trialing",
            top_level_period=False,
            period_start=T0,
            period_end=T0 + MONTH,
            trial=(T0, T0 + 14 * DAY),
        ),
    )
    assert ent.period_start == _dt(T0)
    assert ent.period_end is not None and ent.period_end == _dt(T0 + MONTH)
    assert ent.trial_start == _dt(T0)
    assert ent.trial_end == datetime.fromtimestamp(T0 + 14 * DAY, UTC)
    assert ent.stripe_metered_prices == ["booked_appointments"]


def test_legacy_companion_sub_has_no_appointments_meter(monkeypatch):
    install_fake_settings(monkeypatch)
    ent = Entitlement(tenant_id=uuid4())
    billing.apply_subscription_state(ent, make_sub(*SEC_PRICES))
    assert ent.stripe_metered_prices == []
    assert ent.trial_start is None and ent.trial_end is None


def test_deleted_clears_metered_prices(monkeypatch):
    install_fake_settings(monkeypatch)
    ent = Entitlement(tenant_id=uuid4(), stripe_metered_prices=["booked_appointments"])
    billing.apply_subscription_state(
        ent, make_sub("price_sec_m", "price_sec_m_appt", status="canceled"), deleted=True
    )
    assert ent.stripe_metered_prices == []


def test_unrecognized_plan_still_reads_item_period(monkeypatch):
    install_fake_settings(monkeypatch)
    ent = Entitlement(tenant_id=uuid4())
    billing.apply_subscription_state(
        ent, make_sub("price_unknown", top_level_period=False, period_start=T0, period_end=T0 + DAY)
    )
    assert ent.period_start == _dt(T0) and ent.period_end == _dt(T0 + DAY)


def test_quota_window_uses_item_period(monkeypatch):
    install_fake_settings(monkeypatch)
    ent = Entitlement(tenant_id=uuid4())
    billing.apply_subscription_state(
        ent,
        make_sub(
            "price_combo",
            "price_combo_appt",
            top_level_period=False,
            period_start=T0,
            period_end=T0 + MONTH,
        ),
    )
    window = precheck_billing.quota_window(ent, _dt(T0 + DAY))
    assert window == (_dt(T0), _dt(T0 + MONTH))  # the item period, not the calendar month


# --- flexible billing mode --------------------------------------------------------------


def test_flexible_constant():
    assert billing.FLEXIBLE_BILLING_MODE == {"billing_mode[type]": "flexible"}


async def test_signup_subscription_create_is_flexible(monkeypatch):
    install_fake_settings(monkeypatch)
    calls: list[tuple[str, dict]] = []

    async def fake_get(path):
        return {"payment_method": "pm_1"}

    async def fake_post(path, data, *, idempotency_key=None):
        calls.append((path, data))
        return {"id": "sub_new", "status": "active"}

    monkeypatch.setattr(billing, "_stripe_get", fake_get)
    monkeypatch.setattr(billing, "_stripe_post", fake_post)

    await billing._create_subscription_for_signup(
        None,
        intent_id=uuid4(),
        tenant_id=uuid4(),
        selection=billing.CheckoutSelection("secretaria_basico", ()),
        stripe_customer_id="cus_1",
        setup_intent_id="seti_1",
        email="buyer@example.test",
        whatsapp_phone="+5500000000000",
    )
    [(path, data)] = calls
    assert path == "/v1/subscriptions"
    assert data["billing_mode[type]"] == "flexible"


async def test_restart_subscription_create_is_flexible(client, monkeypatch):
    import brain_api.api.onboarding as onboarding_api
    from tests.test_billing import _event, _post_webhook
    from tests.test_onboarding_endpoints import _set_pair_key
    from tests.test_rbac import (
        ADMIN_EMAIL,
        ADMIN_PASSWORD,
        CLINIC_B,
        OWNER_B_EMAIL,
        OWNER_B_PASSWORD,
        _bearer,
        _token,
    )
    from tests.test_test_window import _link_and_set_plan, _tenant_ids

    monkeypatch.setattr(
        onboarding_api, "get_settings", lambda: SimpleNamespace(STRIPE_TRIAL_PERIOD_DAYS=30)
    )
    _set_pair_key(monkeypatch)
    admin_token = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    tenant_b_id = (await _tenant_ids(client, admin_token))[CLINIC_B]
    await _link_and_set_plan(
        client, tenant_b_id, customer_id="cus_flex_restart", subscription_id="sub_flex_OLD"
    )
    deleted = await _post_webhook(
        client,
        _event(
            "evt_flex_restart_deleted",
            "customer.subscription.deleted",
            {"customer": "cus_flex_restart"},
        ),
    )
    assert deleted.status_code == 200
    await client.post(
        f"/internal/onboarding/tenants/{tenant_b_id}/events",
        headers={"X-Internal-Api-Key": "pair-key"},
        json={"event": "test_window_email_sent", "at": datetime.now(UTC).isoformat()},
    )

    async def fake_stripe_get(path):
        if path.startswith("/v1/payment_methods"):
            return {"data": []}
        if path == "/v1/subscriptions/sub_flex_OLD":
            return {"status": "canceled", "id": "sub_flex_OLD"}
        raise AssertionError(f"unexpected _stripe_get path: {path}")

    captured: dict = {}

    async def fake_stripe_post(path, data, *, idempotency_key=None):
        captured["path"] = path
        captured["data"] = data
        return {"id": "sub_flex_NEW"}

    monkeypatch.setattr(billing, "_stripe_get", fake_stripe_get)
    monkeypatch.setattr(billing, "_stripe_post", fake_stripe_post)

    owner_b_token = await _token(client, OWNER_B_EMAIL, OWNER_B_PASSWORD)
    resp = await client.post(
        "/doctor/onboarding/test-window/restart", headers=_bearer(owner_b_token)
    )
    assert resp.status_code == 200, resp.text
    assert captured["path"] == "/v1/subscriptions"
    assert captured["data"]["billing_mode[type]"] == "flexible"


async def test_monthly_checkout_session_is_flexible(client, monkeypatch):
    from tests.test_billing import _install_fake_stripe_httpx
    from tests.test_rbac import OWNER_A_EMAIL, OWNER_A_PASSWORD, _bearer, _token

    captured: dict = {}
    _install_fake_stripe_httpx(monkeypatch, captured, {"url": "https://checkout.stripe.test/f"})
    token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    resp = await client.post(
        "/billing/checkout", headers=_bearer(token), json={"plan": "secretaria_basico"}
    )
    assert resp.status_code == 200, resp.text
    data = captured["data"]
    assert data["mode"] == "subscription"
    assert data["subscription_data[billing_mode][type]"] == "flexible"
    assert "billing_mode[type]" not in data  # top-level key is for POST /v1/subscriptions only
    assert captured["headers"]["Stripe-Version"] == "2025-07-30.basil"


@pytest.mark.parametrize("value", [None, 0, "x", True])
def test_period_ignores_non_timestamps(value):
    sub = {"current_period_start": value, "current_period_end": value, "items": {"data": []}}
    assert billing.subscription_period(sub) == (None, None)
