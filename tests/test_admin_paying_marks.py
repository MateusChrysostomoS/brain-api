"""TASK-120: the admin tenants list marks clinics that pay for real (`paying`) and the
coupons on their Stripe subscription (`discounts`).

Service layer over the bare `db_session`; Stripe is never called — `_stripe_get` (the one
network seam of `subscription_discounts`) is monkeypatched per test.
"""

from typing import Any

import pytest
from fastapi import HTTPException

from brain_api.models import Entitlement, Tenant
from brain_api.services import admin as admin_service, billing, subscription_discounts as sd
from tests._billing_exclusion import exclude_from_billing


@pytest.fixture(autouse=True)
def _fresh_cache():
    sd.clear_cache()
    yield
    sd.clear_cache()


async def _clinic(db_session, name: str, **ent: Any) -> Tenant:
    tenant = Tenant(clinic_name=name)
    db_session.add(tenant)
    await db_session.flush()
    if ent:
        db_session.add(Entitlement(tenant_id=tenant.id, **ent))
    await db_session.flush()
    return tenant


def _stripe(responses: dict[str, dict[str, Any]], calls: list[str]):
    async def fake_get(path: str, *, missing_ok: bool = False) -> dict[str, Any]:
        calls.append(path)
        for prefix, body in responses.items():
            if path.startswith(prefix):
                return body
        return {}

    return fake_get


def _by_name(items):
    return {i.clinic_name: i for i in items}


async def test_only_live_subscriptions_outside_the_never_pays_list_are_paying(
    db_session, monkeypatch
):
    calls: list[str] = []
    monkeypatch.setattr(billing, "_stripe_get", _stripe({}, calls))
    await _clinic(db_session, "Paga", status="active", stripe_subscription_id="sub_paga")
    await _clinic(db_session, "Atrasada", status="past_due", stripe_subscription_id="sub_atr")
    await _clinic(db_session, "Cancelada", status="canceled", stripe_subscription_id="sub_can")
    # Switched on by hand (admin/courtesy): active but no subscription.
    await _clinic(db_session, "Manual", status="active", manual_products=["secretaria"])
    excluded = await _clinic(
        db_session, "Teste", status="active", stripe_subscription_id="sub_teste"
    )
    exclude_from_billing(excluded.id)
    await _clinic(db_session, "Sem linha")

    items, _ = await admin_service.list_tenants(db_session, 0, 50)
    marks = {name: item.paying for name, item in _by_name(items).items()}

    assert marks == {
        "Paga": True,
        "Atrasada": False,
        "Cancelada": False,
        "Manual": False,
        "Teste": False,
        "Sem linha": False,
    }
    # Stripe is asked only about the paying clinic.
    assert len(calls) == 1 and calls[0].startswith("/v1/subscriptions/sub_paga")


async def test_amount_and_percent_coupons_are_listed(db_session, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        billing,
        "_stripe_get",
        _stripe(
            {
                "/v1/subscriptions/sub_valor": {
                    "discounts": [
                        {
                            "id": "di_1",
                            "coupon": {
                                "amount_off": 4999,
                                "percent_off": None,
                                "currency": "brl",
                                "duration": "forever",
                            },
                        }
                    ]
                },
                "/v1/subscriptions/sub_pct": {
                    # Newer API shape: the coupon under `source`.
                    "discounts": [
                        {
                            "id": "di_2",
                            "source": {"coupon": {"percent_off": 20, "duration": "once"}},
                        }
                    ]
                },
                "/v1/subscriptions/sub_cheia": {"discounts": []},
            },
            calls,
        ),
    )
    await _clinic(db_session, "Valor", status="active", stripe_subscription_id="sub_valor")
    await _clinic(db_session, "Pct", status="trialing", stripe_subscription_id="sub_pct")
    await _clinic(db_session, "Cheia", status="active", stripe_subscription_id="sub_cheia")

    rows = _by_name((await admin_service.list_tenants(db_session, 0, 50))[0])

    [valor] = rows["Valor"].discounts
    assert (valor.amount_off, valor.currency, valor.duration) == (4999, "brl", "forever")
    assert valor.percent_off is None
    [pct] = rows["Pct"].discounts
    assert (pct.percent_off, pct.amount_off, pct.duration) == (20.0, None, "once")
    assert rows["Cheia"].paying and rows["Cheia"].discounts == []


async def test_coupon_given_only_by_id_is_read(db_session, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(
        billing,
        "_stripe_get",
        _stripe(
            {
                "/v1/subscriptions/sub_x": {"discounts": [{"id": "di_3", "coupon": "cupom100"}]},
                "/v1/coupons/cupom100": {"amount_off": 4999, "currency": "brl"},
            },
            calls,
        ),
    )
    await _clinic(db_session, "X", status="active", stripe_subscription_id="sub_x")

    [item] = (await admin_service.list_tenants(db_session, 0, 50))[0]

    assert [d.amount_off for d in item.discounts] == [4999]
    assert calls[-1] == "/v1/coupons/cupom100"


async def test_stripe_failure_keeps_the_list_working(db_session, monkeypatch):
    async def broken(path: str, *, missing_ok: bool = False) -> dict[str, Any]:
        raise HTTPException(502, "stripe_unavailable")

    monkeypatch.setattr(billing, "_stripe_get", broken)
    await _clinic(db_session, "Paga", status="active", stripe_subscription_id="sub_paga")

    [item] = (await admin_service.list_tenants(db_session, 0, 50))[0]

    assert item.paying is True
    assert item.discounts == []


async def test_answers_are_cached_between_pages(db_session, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(billing, "_stripe_get", _stripe({}, calls))
    await _clinic(db_session, "Paga", status="active", stripe_subscription_id="sub_paga")

    await admin_service.list_tenants(db_session, 0, 50)
    await admin_service.list_tenants(db_session, 0, 50)

    assert len(calls) == 1


async def test_failures_are_not_cached(db_session, monkeypatch):
    calls: list[str] = []

    async def flaky(path: str, *, missing_ok: bool = False) -> dict[str, Any]:
        calls.append(path)
        if len(calls) == 1:
            raise HTTPException(502, "stripe_unavailable")
        return {"discounts": [{"id": "di", "coupon": {"amount_off": 100, "currency": "brl"}}]}

    monkeypatch.setattr(billing, "_stripe_get", flaky)
    await _clinic(db_session, "Paga", status="active", stripe_subscription_id="sub_paga")

    first = (await admin_service.list_tenants(db_session, 0, 50))[0][0]
    second = (await admin_service.list_tenants(db_session, 0, 50))[0][0]

    assert first.discounts == []
    assert [d.amount_off for d in second.discounts] == [100]
