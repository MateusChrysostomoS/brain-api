"""TASK-119: purchased PreCheck credits never expire and are spent only beyond the monthly
quota; the secretarIA's booked-appointments counter; notices for every screen.

Ground truth: services/precheck_billing.py (consume_topup_credits, usage_summary),
services/usage.py (the hook), services/secretaria_billing.py, services/portal_notices.py,
api/billing.py (GET /billing/secretaria/usage, GET /notices).
"""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select

from brain_api.config import Settings, get_settings
from brain_api.models import Entitlement, PrecheckTopupCredit, Tenant, UsageEvent
from brain_api.schemas.internal import UsageEventIn
from brain_api.services import catalog, portal_notices, precheck_billing, secretaria_billing
from brain_api.services.usage import record_usage
from tests.test_rbac import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    OWNER_A_EMAIL,
    OWNER_A_PASSWORD,
    OWNER_B_EMAIL,
    OWNER_B_PASSWORD,
    _bearer,
    _token,
)

QUOTA = get_settings().PRECHECK_BASIC_CONSULTATIONS_PER_MONTH
PRECHECK = catalog.LIMIT_PRECHECK_CONSULTATIONS
BOOKED = catalog.LIMIT_BOOKED_APPOINTMENTS


async def _clinic(db_session, plan=catalog.PLAN_PRECHECK_BASIC, **ent_fields) -> Entitlement:
    tenant = Tenant(clinic_name=f"Clinic {uuid4().hex[:6]}")
    db_session.add(tenant)
    await db_session.flush()
    state = catalog.compute_entitlement_state(plan)
    ent = Entitlement(
        tenant_id=tenant.id,
        plan=plan,
        status="active",
        precheck_enabled=state["precheck_enabled"],
        secretaria_enabled=state["secretaria_enabled"],
        **ent_fields,
    )
    db_session.add(ent)
    await db_session.commit()
    return ent


async def _credit(db_session, ent, amount, *, granted_at, session_id=None, expires_at=None):
    credit = PrecheckTopupCredit(
        tenant_id=ent.tenant_id,
        amount=amount,
        amount_total_cents=amount * 300,
        currency="brl",
        stripe_checkout_session_id=session_id or f"cs_{uuid4().hex}",
        granted_at=granted_at,
        expires_at=expires_at,
    )
    db_session.add(credit)
    await db_session.commit()
    return credit


async def _use(db_session, ent, amount, event_id=None) -> bool:
    return await record_usage(
        db_session,
        UsageEventIn(
            tenant_id=ent.tenant_id,
            feature=PRECHECK,
            amount=amount,
            event_id=event_id or f"precheck:summary:{uuid4().hex}",
        ),
    )


async def _fill_quota(db_session, ent, upto: int) -> None:
    left = upto
    while left > 0:
        step = min(left, 100)
        await _use(db_session, ent, step)
        left -= step


# --- the price and the smallest purchase -------------------------------------------------


def test_topup_costs_three_reais_and_one_is_enough():
    assert Settings.model_fields["PRECHECK_TOPUP_UNIT_AMOUNT_CENTS"].default == 300
    assert Settings.model_fields["PRECHECK_TOPUP_MIN_QUANTITY"].default == 1


# --- credits are spent only beyond the monthly quota --------------------------------------


async def test_quota_is_spent_first_and_credits_only_beyond_it(db_session):
    ent = await _clinic(db_session)
    now = datetime.now(UTC)
    credit = await _credit(db_session, ent, 3, granted_at=now - timedelta(days=200))
    await _fill_quota(db_session, ent, QUOTA - 1)

    await _use(db_session, ent, 1)  # the last consultation of the plan
    await db_session.refresh(credit)
    assert credit.consumed == 0

    await _use(db_session, ent, 1, event_id="precheck:summary:beyond")
    await db_session.refresh(credit)
    assert credit.consumed == 1

    # A redelivery of the same consultation spends nothing more.
    assert await _use(db_session, ent, 1, event_id="precheck:summary:beyond") is False
    await db_session.refresh(credit)
    assert credit.consumed == 1

    summary = await precheck_billing.usage_summary(db_session, ent, datetime.now(UTC))
    assert summary.plan_remaining == 0
    assert summary.topup_credits == 2
    assert summary.remaining == 2
    assert summary.allowed is True


async def test_one_event_straddling_the_quota_spends_only_the_part_beyond(db_session):
    ent = await _clinic(db_session)
    credit = await _credit(db_session, ent, 10, granted_at=datetime.now(UTC))
    await _fill_quota(db_session, ent, QUOTA - 2)
    await _use(db_session, ent, 5)  # 2 from the plan, 3 from the credits
    await db_session.refresh(credit)
    assert credit.consumed == 3


async def test_a_credit_bought_months_ago_is_still_there(db_session):
    """The old rule ended a credit with the cycle it was bought in. Now it stays."""
    ent = await _clinic(db_session)
    now = datetime.now(UTC)
    await _credit(db_session, ent, 7, granted_at=now - timedelta(days=400))
    summary = await precheck_billing.usage_summary(db_session, ent, now)
    assert summary.topup_credits == 7
    assert summary.plan_remaining == QUOTA
    assert summary.remaining == QUOTA + 7


async def test_oldest_purchase_is_spent_first_and_never_more_than_was_bought(db_session):
    ent = await _clinic(db_session)
    now = datetime.now(UTC)
    old = await _credit(db_session, ent, 2, granted_at=now - timedelta(days=60))
    new = await _credit(db_session, ent, 2, granted_at=now - timedelta(days=1))
    await _fill_quota(db_session, ent, QUOTA)

    await _use(db_session, ent, 3)
    await db_session.refresh(old)
    await db_session.refresh(new)
    assert (old.consumed, new.consumed) == (2, 1)

    await _use(db_session, ent, 5)  # only 1 credit left: the rest is recorded, not owed
    await db_session.refresh(new)
    assert new.consumed == 2

    summary = await precheck_billing.usage_summary(db_session, ent, datetime.now(UTC))
    assert summary.used == QUOTA + 8
    assert summary.remaining == 0
    assert summary.allowed is False


async def test_a_credit_that_ended_under_the_old_rule_is_neither_counted_nor_spent(db_session):
    ent = await _clinic(db_session)
    now = datetime.now(UTC)
    ended = await _credit(
        db_session,
        ent,
        50,
        granted_at=now - timedelta(days=90),
        expires_at=now - timedelta(days=60),
    )
    await _fill_quota(db_session, ent, QUOTA)
    await _use(db_session, ent, 1)
    await db_session.refresh(ended)
    assert ended.consumed == 0
    summary = await precheck_billing.usage_summary(db_session, ent, datetime.now(UTC))
    assert summary.topup_credits == 0


async def test_another_clinics_credits_are_never_touched(db_session):
    ent = await _clinic(db_session)
    other = await _clinic(db_session)
    theirs = await _credit(db_session, other, 5, granted_at=datetime.now(UTC))
    await _fill_quota(db_session, ent, QUOTA)
    await _use(db_session, ent, 2)
    await db_session.refresh(theirs)
    assert theirs.consumed == 0


async def test_next_month_the_plan_quota_is_back_and_credits_carry_over(db_session):
    ent = await _clinic(db_session)
    now = datetime.now(UTC)
    credit = await _credit(db_session, ent, 4, granted_at=now - timedelta(days=45))
    # Last cycle: the whole quota and one credit were used.
    db_session.add(
        UsageEvent(
            id="precheck:summary:last-cycle",
            tenant_id=ent.tenant_id,
            feature=PRECHECK,
            amount=QUOTA + 1,
            created_at=now - timedelta(days=40),
        )
    )
    credit.consumed = 1
    await db_session.commit()

    summary = await precheck_billing.usage_summary(db_session, ent, now)
    assert summary.used == 0
    assert summary.plan_remaining == QUOTA
    assert summary.topup_credits == 3
    assert summary.remaining == QUOTA + 3


async def test_precheck_usage_endpoint_says_the_price_and_the_bounds(client):
    token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    body = (await client.get("/billing/precheck/usage", headers=_bearer(token))).json()
    assert body["plan_remaining"] == body["quota"]
    assert body["topup_unit_amount_cents"] == get_settings().PRECHECK_TOPUP_UNIT_AMOUNT_CENTS
    assert body["topup_currency"] == "brl"
    assert body["topup_min_quantity"] == get_settings().PRECHECK_TOPUP_MIN_QUANTITY
    assert body["topup_expires_at"] is None


# --- booked appointments of the period -----------------------------------------------------


def _booked(ent, event_id, *, status, occurred_at, amount=1) -> UsageEvent:
    return UsageEvent(
        id=event_id,
        tenant_id=ent.tenant_id,
        feature=BOOKED,
        amount=amount,
        occurred_at=occurred_at,
        stripe_status=status,
    )


async def test_secretaria_usage_counts_this_periods_appointments(db_session):
    now = datetime.now(UTC)
    start, end = now - timedelta(days=10), now + timedelta(days=20)
    ent = await _clinic(
        db_session, plan=catalog.PLAN_SECRETARIA_BASICO, period_start=start, period_end=end
    )
    other = await _clinic(db_session, plan=catalog.PLAN_SECRETARIA_BASICO)
    inside = now - timedelta(days=2)
    db_session.add_all(
        [
            _booked(ent, "appt:1", status="sent", occurred_at=inside),
            _booked(ent, "appt:2", status="sent", occurred_at=inside),
            _booked(ent, "appt:3", status="pending", occurred_at=inside),
            _booked(ent, "appt:4", status="skipped", occurred_at=inside),
            # happened before this period began, recorded now: belongs to the last one
            _booked(ent, "appt:5", status="sent", occurred_at=start - timedelta(days=1)),
            _booked(other, "appt:6", status="sent", occurred_at=inside),
            # another feature of the same clinic
            UsageEvent(id="reminder:1", tenant_id=ent.tenant_id, feature="reminders", amount=9),
        ]
    )
    await db_session.commit()

    summary = await secretaria_billing.usage_summary(db_session, ent, now)
    assert summary.secretaria_enabled is True
    assert summary.billed is True
    assert (summary.counted, summary.waiting_delivery, summary.not_billed) == (3, 1, 1)
    assert summary.unit_amount_cents == 500
    assert summary.estimated_amount_cents == 1500
    assert (summary.period_start, summary.period_end) == (start, end)


async def test_secretaria_usage_of_a_clinic_that_never_pays_estimates_nothing(
    db_session, monkeypatch
):
    ent = await _clinic(db_session, plan=catalog.PLAN_SECRETARIA_BASICO)
    now = datetime.now(UTC)
    db_session.add(_booked(ent, "appt:x", status="skipped", occurred_at=now))
    await db_session.commit()
    monkeypatch.setattr(secretaria_billing, "is_billing_excluded", lambda tenant_id: True)
    summary = await secretaria_billing.usage_summary(db_session, ent, now)
    assert summary.billed is False
    assert summary.counted == 0
    assert summary.not_billed == 1
    assert summary.estimated_amount_cents == 0


async def test_secretaria_usage_endpoint(client):
    token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    resp = await client.get("/billing/secretaria/usage", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["secretaria_enabled"] is False  # Clinic A is PreCheck only
    assert body["counted"] == 0
    assert body["unit_amount_cents"] == 500
    assert body["estimated_amount_cents"] == 0

    # No entitlement row at all: still 200, zeros.
    token_b = await _token(client, OWNER_B_EMAIL, OWNER_B_PASSWORD)
    resp_b = await client.get("/billing/secretaria/usage", headers=_bearer(token_b))
    assert resp_b.status_code == 200
    assert resp_b.json()["secretaria_enabled"] is False

    admin = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert (
        await client.get("/billing/secretaria/usage", headers=_bearer(admin))
    ).status_code == 409
    assert (await client.get("/billing/secretaria/usage")).status_code == 401


# --- notices for every screen --------------------------------------------------------------


async def test_no_notice_while_there_is_something_left(db_session):
    ent = await _clinic(db_session)
    assert await portal_notices.notices_for(db_session, ent, datetime.now(UTC)) == []
    assert await portal_notices.notices_for(db_session, None, datetime.now(UTC)) == []


async def test_exhausted_notice_appears_and_a_purchase_clears_it(db_session):
    ent = await _clinic(db_session)
    await _fill_quota(db_session, ent, QUOTA)
    now = datetime.now(UTC)
    notices = await portal_notices.notices_for(db_session, ent, now)
    assert [n.code for n in notices] == [portal_notices.CODE_PRECHECK_CREDITS_EXHAUSTED]
    assert notices[0].level == "urgent"
    assert notices[0].params["quota"] == QUOTA
    assert notices[0].params["renews_at"]

    await _credit(db_session, ent, 1, granted_at=now)
    assert await portal_notices.notices_for(db_session, ent, datetime.now(UTC)) == []


async def test_a_clinic_without_precheck_never_gets_the_exhausted_notice(db_session):
    ent = await _clinic(db_session, plan=catalog.PLAN_SECRETARIA_BASICO)
    assert await portal_notices.notices_for(db_session, ent, datetime.now(UTC)) == []


async def test_operator_message_goes_first_and_carries_its_words(db_session, monkeypatch):
    ent = await _clinic(db_session)
    await _fill_quota(db_session, ent, QUOTA)
    monkeypatch.setattr(
        portal_notices,
        "get_settings",
        lambda: SimpleNamespace(
            PORTAL_EMERGENCY_NOTICE_TITLE="Instabilidade",
            PORTAL_EMERGENCY_NOTICE_BODY=" Voltamos já. ",
        ),
    )
    notices = await portal_notices.notices_for(db_session, ent, datetime.now(UTC))
    assert [n.code for n in notices] == [
        portal_notices.CODE_OPERATOR_MESSAGE,
        portal_notices.CODE_PRECHECK_CREDITS_EXHAUSTED,
    ]
    assert (notices[0].title, notices[0].body) == ("Instabilidade", "Voltamos já.")


async def test_a_failing_provider_is_skipped(db_session, monkeypatch):
    ent = await _clinic(db_session)

    async def boom(session, ent, now):
        raise RuntimeError("nope")

    monkeypatch.setattr(portal_notices, "PROVIDERS", (boom, *portal_notices.PROVIDERS))
    assert await portal_notices.notices_for(db_session, ent, datetime.now(UTC)) == []


async def test_notices_endpoint(client):
    token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    resp = await client.get("/notices", headers=_bearer(token))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"notices": []}

    admin = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    assert (await client.get("/notices", headers=_bearer(admin))).status_code == 409
    assert (await client.get("/notices")).status_code == 401


async def test_credit_rows_table_has_the_new_columns(db_session):
    ent = await _clinic(db_session)
    await _credit(db_session, ent, 1, granted_at=datetime.now(UTC))
    row = (await db_session.scalars(select(PrecheckTopupCredit))).one()
    assert row.consumed == 0
    assert row.expires_at is None


# --- buying with a customer id Stripe no longer knows ----------------------------------------


async def test_topup_goes_through_when_stripe_no_longer_knows_the_customer(db_session, monkeypatch):
    """Production, 2026-12-13: a clinic whose stored customer id belongs to another Stripe
    account got 502 on every purchase. The purchase is retried without the customer."""
    import httpx

    from brain_api.services import billing

    ent = await _clinic(db_session, stripe_customer_id="cus_gone")
    real = get_settings().model_copy(update={"STRIPE_SECRET_KEY": "sk_test_x"})
    monkeypatch.setattr(billing, "get_settings", lambda: real)
    bodies: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        bodies.append(body)
        if "customer=cus_gone" in body:
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": "resource_missing",
                        "type": "invalid_request_error",
                        "param": "customer",
                        "message": "No such customer: 'cus_gone'",
                    }
                },
            )
        return httpx.Response(200, json={"url": "https://checkout.stripe.test/ok"})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        billing.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    url = await billing.create_precheck_topup_checkout_session(db_session, ent.tenant_id, 2)

    assert url == "https://checkout.stripe.test/ok"
    assert len(bodies) == 2
    assert "customer=" not in bodies[1].replace("customer_", "")
    assert f"metadata%5Btenant_id%5D={ent.tenant_id}" in bodies[1]
    await db_session.refresh(ent)
    assert ent.stripe_customer_id == "cus_gone"  # left for the subscription flows


async def test_topup_other_stripe_refusals_stay_a_502(db_session, monkeypatch):
    import httpx
    import pytest
    from fastapi import HTTPException

    from brain_api.services import billing

    ent = await _clinic(db_session, stripe_customer_id="cus_ok")
    real = get_settings().model_copy(update={"STRIPE_SECRET_KEY": "sk_test_x"})
    monkeypatch.setattr(billing, "get_settings", lambda: real)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.content.decode())
        error = {"code": "parameter_unknown", "message": "Received unknown parameter"}
        return httpx.Response(400, json={"error": error})

    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        billing.httpx,
        "AsyncClient",
        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw),
    )

    with pytest.raises(HTTPException) as caught:
        await billing.create_precheck_topup_checkout_session(db_session, ent.tenant_id, 1)
    assert caught.value.status_code == 502
    assert len(calls) == 1
