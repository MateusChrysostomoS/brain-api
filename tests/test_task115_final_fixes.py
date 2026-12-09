"""TASK-115 Plan 2 — final review fix wave (REVIEW_PLAN_2.md H1, security m1/m2).

- H1: a subscription carrying a non-monthly item (the yearly secretarIA plan) refuses the
  PreCheck tier upgrade and add-product (preview AND confirm) with 409
  `subscription_shape_unsupported`, before any Stripe write.
- m1: Stripe's raw error message is redacted (customer/price/... ids, e-mails) in logs only.
- m2: a `*_metered_appointments` price id may not be reused by any other price-map key.

No real Stripe call: fakes only, `sk_test_fake` placeholder key.
"""

import json
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from structlog.testing import capture_logs

from brain_api.services import billing as billing_service, onboarding_sync
from brain_api.services.billing import AddProductRequest, add_product_to_subscription
from tests.billing_fakes import (
    PRICE_MAP,
    SEC_NEW_PRICES,
    FakeStripe,
    install_fake_settings,
    make_clinic,
    make_sub,
)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    install_fake_settings(monkeypatch)

    async def fake_bridges(session, tenant_id):
        return None

    monkeypatch.setattr(onboarding_sync, "ensure_products_provisioned", fake_bridges)


def _with_intervals(sub: dict, intervals: dict[str, str]) -> dict:
    """Give the named price ids a `recurring.interval` (Stripe's price object shape)."""
    for item in sub["items"]["data"]:
        interval = intervals.get(item["price"]["id"])
        if interval is not None:
            item["price"]["recurring"] = {"interval": interval}
    return sub


# Two independent sources of "this subscription is not monthly-only":
#  - "catalog": the price id reverse-maps to a catalog plan whose interval is "year"
#    (no `recurring` on the price object);
#  - "recurring": Stripe's `price.recurring.interval` says "year" (price id NOT in the map).
YEARLY_SHAPES = {
    "catalog": lambda *extra: make_sub("price_sec_y", "price_sec_y_appt", *extra),
    "recurring": lambda *extra: _with_intervals(
        make_sub("price_unmapped_yearly", "price_sec_y_appt", *extra),
        {"price_unmapped_yearly": "year", "price_sec_y_appt": "month"},
    ),
}


# --- H1: upgrade_precheck_plan ------------------------------------------------------------


def _wire_upgrade(monkeypatch, live: dict) -> dict:
    calls: dict = {"get": [], "post": []}

    async def fake_get(path):
        calls["get"].append(path)
        return {**live, "collection_method": "charge_automatically"}

    async def fake_post(path, data, *, idempotency_key=None):
        calls["post"].append((path, data))
        items = [
            data["items[0][price]"] if item["id"] == data["items[0][id]"] else item["price"]["id"]
            for item in live["items"]["data"]
        ]
        return make_sub(*items, latest_invoice={"status": "paid"})

    async def no_plain_post(path, data, *, idempotency_key=None):
        calls["post"].append((path, data))
        raise AssertionError("no Stripe write expected")

    monkeypatch.setattr(billing_service, "_stripe_get", fake_get)
    monkeypatch.setattr(billing_service, "_stripe_post_or_raise", fake_post)
    monkeypatch.setattr(billing_service, "_stripe_post", no_plain_post)
    return calls


@pytest.mark.parametrize("source", sorted(YEARLY_SHAPES))
async def test_upgrade_refused_on_yearly_subscription(db_session, monkeypatch, source):
    calls = _wire_upgrade(monkeypatch, YEARLY_SHAPES[source]("price_pc_basic"))
    ent = await make_clinic(db_session, "secretaria_anual", "precheck_basic")

    with pytest.raises(HTTPException) as exc:
        await billing_service.upgrade_precheck_plan(db_session, ent.tenant_id, "precheck_advanced")

    assert (exc.value.status_code, exc.value.detail) == (409, "subscription_shape_unsupported")
    assert calls["post"] == []  # nothing written to Stripe
    await db_session.refresh(ent)
    assert ent.precheck_plan == "precheck_basic"


async def test_upgrade_still_works_on_monthly_subscription(db_session, monkeypatch):
    live = _with_intervals(
        make_sub(*SEC_NEW_PRICES, "price_pc_basic"),
        {"price_sec_m": "month", "price_sec_m_appt": "month", "price_pc_basic": "month"},
    )
    calls = _wire_upgrade(monkeypatch, live)
    ent = await make_clinic(db_session, "secretaria_basico", "precheck_basic")

    summary = await billing_service.upgrade_precheck_plan(
        db_session, ent.tenant_id, "precheck_advanced"
    )

    ((path, data),) = calls["post"]
    assert path == "/v1/subscriptions/sub_1"
    assert data["items[0][price]"] == "price_pc_adv"
    assert summary.plan == "precheck_advanced"


# --- H1: add-product (preview and confirm) -----------------------------------------------


def _req(*, confirm: bool) -> AddProductRequest:
    return AddProductRequest(
        product="precheck",
        plan="precheck_basic",
        addons=(),
        confirm=confirm,
        idempotency_key=str(uuid4()) if confirm else None,
    )


@pytest.mark.parametrize("confirm", [False, True], ids=["preflight", "confirm"])
@pytest.mark.parametrize("source", sorted(YEARLY_SHAPES))
async def test_add_product_refused_on_yearly_subscription(db_session, monkeypatch, source, confirm):
    stripe = FakeStripe(live=YEARLY_SHAPES[source]()).install(monkeypatch)
    ent = await make_clinic(db_session, "secretaria_anual", None)

    with capture_logs() as logs:
        with pytest.raises(HTTPException) as exc:
            await add_product_to_subscription(db_session, ent.tenant_id, _req(confirm=confirm))

    assert (exc.value.status_code, exc.value.detail) == (409, "subscription_shape_unsupported")
    assert stripe.kinds() == ["GET"]  # no preview, no update
    refused = next(e for e in logs if e["event"] == "billing_add_product_refused")
    assert refused["reason"] == "subscription_shape_unsupported"
    await db_session.refresh(ent)
    assert ent.precheck_enabled is False


# --- security m1: redacted Stripe error message in logs -----------------------------------

_LEAKY_MESSAGE = (
    "No such customer: 'cus_Abc123'; price price_1XyZ on sub_9Q and si_77, "
    "pm_card_x seti_1 cs_test_a1 in_1A pi_3B for jane.doe+x@example.com"
)


def _stripe_http(monkeypatch, response: httpx.Response) -> None:
    transport = httpx.MockTransport(lambda request: response)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        billing_service.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=transport, **kw),
    )


def _error_response() -> httpx.Response:
    return httpx.Response(
        400,
        json={
            "error": {
                "type": "invalid_request_error",
                "code": "resource_missing",
                "message": _LEAKY_MESSAGE,
            }
        },
    )


def _assert_redacted(entry: dict) -> None:
    rendered = repr(entry)
    for token in (
        "cus_Abc123",
        "price_1XyZ",
        "sub_9Q",
        "si_77",
        "pm_card_x",
        "seti_1",
        "cs_test_a1",
        "in_1A",
        "pi_3B",
        "jane.doe",
        "example.com",
    ):
        assert token not in rendered, token
    assert entry["error_code"] == "resource_missing"
    assert "No such customer" in entry["error_message"]


async def test_stripe_post_logs_redacted_message(monkeypatch):
    _stripe_http(monkeypatch, _error_response())

    with capture_logs() as logs:
        with pytest.raises(HTTPException) as exc:
            await billing_service._stripe_post("/v1/subscriptions", {"a": "b"})

    assert (exc.value.status_code, exc.value.detail) == (502, "stripe_error")
    _assert_redacted(next(e for e in logs if e["event"] == "stripe_api_error"))


async def test_stripe_post_or_raise_logs_redacted_but_keeps_raw_message(monkeypatch):
    _stripe_http(monkeypatch, _error_response())

    with capture_logs() as logs:
        with pytest.raises(billing_service.StripeApiError) as exc:
            await billing_service._stripe_post_or_raise("/v1/billing/meter_events", {"a": "b"})

    _assert_redacted(next(e for e in logs if e["event"] == "stripe_api_error"))
    # The exception keeps Stripe's raw message: callers match on it (duplicate identifier,
    # "no attached payment source"); it is never logged as such.
    assert exc.value.message == _LEAKY_MESSAGE


async def test_stripe_get_logs_redacted_message(monkeypatch):
    _stripe_http(monkeypatch, _error_response())

    with capture_logs() as logs:
        with pytest.raises(HTTPException):
            await billing_service._stripe_get("/v1/subscriptions/sub_x")

    _assert_redacted(next(e for e in logs if e["event"] == "stripe_api_error"))


async def test_duplicate_identifier_detection_still_sees_raw_message(monkeypatch):
    from brain_api.services import meter_delivery

    message = "An event with identifier appt:1 already exists for customer cus_Abc123."
    _stripe_http(
        monkeypatch,
        httpx.Response(400, json={"error": {"type": "invalid_request_error", "message": message}}),
    )
    with pytest.raises(billing_service.StripeApiError) as exc:
        await billing_service._stripe_post_or_raise("/v1/billing/meter_events", {"a": "b"})
    assert meter_delivery._is_duplicate_identifier(exc.value) is True


# --- security m2: a metered appointments price id is unique in the map ---------------------


def test_metered_appointments_price_reused_by_flat_key_rejected():
    mapping = {
        "secretaria_basico": "price_shared_secret",
        "secretaria_basico_metered_appointments": "price_shared_secret",
    }
    with pytest.raises(ValueError) as exc:
        billing_service._parse_price_map(json.dumps(mapping))
    message = str(exc.value)
    assert "secretaria_basico_metered_appointments" in message
    assert "secretaria_basico" in message
    assert "price_shared_secret" not in message  # names the KEYS, never the price id


def test_two_metered_appointments_keys_sharing_a_price_rejected():
    mapping = {
        "secretaria_basico": "p_flat_m",
        "secretaria_anual": "p_flat_y",
        "secretaria_basico_metered_appointments": "p_appt",
        "secretaria_anual_metered_appointments": "p_appt",
    }
    with pytest.raises(ValueError) as exc:
        billing_service._parse_price_map(json.dumps(mapping))
    assert "p_appt" not in str(exc.value)


def test_legacy_duplicate_prices_still_parse():
    """Only the new keys are checked: an existing production map with duplicates among the
    old keys must not start failing."""
    mapping = {
        "secretaria_basico": "p_dup",
        "secretaria_basico_metered": "p_dup",
        "secretaria_basico_metered_patients": "p_dup",
        "precheck_basic": "p_pc",
        "precheck": "p_pc",
    }
    assert billing_service._parse_price_map(json.dumps(mapping))["secretaria_basico"] == "p_dup"


def test_shared_fake_price_map_has_unique_metered_prices():
    assert billing_service._parse_price_map(json.dumps(PRICE_MAP))
