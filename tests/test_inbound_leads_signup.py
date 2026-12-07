"""Where the signup funnel writes inbound leads, and the privacy acceptance route (TASK-115)."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, update

from brain_api.models import CourtesyCoupon, InboundLead
from brain_api.services import inbound_leads
from tests.signup_helpers import verified_signup
from tests.test_rbac import OWNER_A_EMAIL, OWNER_A_PASSWORD, _bearer, _token
from tests.test_signup import _install_setup_mode_stripe_fakes, _register_body

ACCEPTANCE = "/billing/privacy-acceptance"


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


async def _leads() -> list[InboundLead]:
    async with _db() as session:
        return list(await session.scalars(select(InboundLead)))


async def _lead_by_email(email: str) -> InboundLead:
    (lead,) = [row for row in await _leads() if row.email == email]
    return lead


async def _register(client, email: str, **overrides) -> dict:
    resp = await verified_signup(client, _register_body(email=email, **overrides))
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _add_coupon() -> None:
    async with _db() as session:
        session.add(CourtesyCoupon(code="CORTESIA100", plan_id="precheck_basic", is_active=True))
        await session.commit()


async def test_verified_signup_creates_one_verified_lead_without_consent(client):
    await _register(client, "Lead.One@Example.com")

    assert len(await _leads()) == 1
    lead = await _lead_by_email("lead.one@example.com")
    assert lead.stage == "verified" and lead.contact_status == "new"
    assert lead.consent_version is None and lead.consent_at is None
    assert lead.catalog_ids == ["secretaria_basico"] and lead.tenant_id is not None
    assert lead.phone == "+5511999990000"
    assert lead.name == "Dr. Lead" and lead.clinic_name == "Clinica Signup Test"


async def test_privacy_acceptance_records_on_the_session_tenant_lead(client):
    token = (await _register(client, "accepts@example.com"))["session"]["access_token"]
    await _register(client, "bystander@example.com", clinic_name="Outra Clinica")

    resp = await client.post(ACCEPTANCE, headers=_bearer(token), json={"version": "2026-12-07"})
    assert resp.status_code == 204, resp.text
    first = await _lead_by_email("accepts@example.com")
    assert first.consent_version == "2026-12-07" and first.consent_at is not None
    assert (await _lead_by_email("bystander@example.com")).consent_at is None

    resp = await client.post(ACCEPTANCE, headers=_bearer(token), json={"version": "2027-01-01"})
    assert resp.status_code == 204
    again = await _lead_by_email("accepts@example.com")
    assert again.consent_version == "2026-12-07" and again.consent_at == first.consent_at

    # A clinic that never was a lead: accepted, nothing created.
    owner = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    resp = await client.post(ACCEPTANCE, headers=_bearer(owner), json={"version": "2026-12-07"})
    assert resp.status_code == 204
    assert len(await _leads()) == 2


async def test_privacy_acceptance_rejects_anonymous_and_bad_bodies(client):
    registered = await _register(client, "strict@example.com")
    headers = _bearer(registered["session"]["access_token"])

    assert (await client.post(ACCEPTANCE, json={"version": "2026-12-07"})).status_code == 401
    for body in (
        {"version": "yesterday"},
        {},
        {"version": "2026-12-07", "tenant_id": "00000000-0000-0000-0000-000000000001"},
    ):
        resp = await client.post(ACCEPTANCE, headers=headers, json=body)
        assert resp.status_code == 422, body
    assert (await _lead_by_email("strict@example.com")).consent_at is None


async def test_no_lead_without_a_consumed_code_nor_for_honeypot(client):
    resp = await client.post(
        "/public/signup-intents",
        json={**_register_body(email="nocode@example.com"), "email_code": ""},
    )
    assert resp.status_code == 400
    assert await _leads() == []

    resp = await verified_signup(
        client, _register_body(email="bot@example.com", website="http://bot")
    )
    assert resp.status_code == 201
    assert resp.json()["intent_id"] == "00000000-0000-0000-0000-000000000000"
    assert await _leads() == []


async def test_existing_account_gets_no_lead(client):
    resp = await verified_signup(client, _register_body(email=OWNER_A_EMAIL))
    assert resp.status_code == 409
    assert await _leads() == []


async def test_anonymous_checkout_marks_checkout_started(client, monkeypatch):
    intent_id = (await _register(client, "checkout@example.com"))["intent_id"]
    before = datetime.now(UTC) - timedelta(hours=2)
    async with _db() as session:
        await session.execute(update(InboundLead).values(last_activity_at=before))
        await session.commit()
    _install_setup_mode_stripe_fakes(monkeypatch)

    resp = await client.post("/public/checkout-sessions", json={"intent_id": intent_id})
    assert resp.status_code == 200, resp.text

    lead = await _lead_by_email("checkout@example.com")
    assert lead.stage == "checkout_started"
    # SQLite hands the value back naive.
    assert lead.last_activity_at.replace(tzinfo=None) > before.replace(tzinfo=None)


async def test_courtesy_redemption_marks_subscribed(client):
    await _add_coupon()
    intent_id = (await _register(client, "courtesy@example.com", catalog_ids=["precheck_basic"]))[
        "intent_id"
    ]

    resp = await client.post(
        "/public/courtesy-redemptions", json={"intent_id": intent_id, "code": "CORTESIA100"}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "ready"

    lead = await _lead_by_email("courtesy@example.com")
    assert lead.stage == "subscribed" and lead.subscribed_at is not None


async def test_lead_write_failure_never_breaks_signup(client, monkeypatch):
    async def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(inbound_leads, "_upsert_verified", boom)
    resp = await verified_signup(client, _register_body(email="safe@example.com"))
    assert resp.status_code == 201 and resp.json()["session"]["access_token"]
    assert "set-cookie" in resp.headers
    assert await _leads() == []


@pytest.mark.parametrize("writer", ["record_verified", "mark_checkout_started", "mark_subscribed"])
async def test_routes_read_nothing_from_the_session_after_the_lead_write(
    client, monkeypatch, writer
):
    """A writer whose commit fails rolls back and expires every loaded object, so each call
    site must have what it needs before calling it."""
    calls: list[str] = []

    async def expiring_writer(session, **_):
        calls.append(writer)
        session.expire_all()

    monkeypatch.setattr(inbound_leads, writer, expiring_writer)
    _install_setup_mode_stripe_fakes(monkeypatch)
    await _add_coupon()

    registered = await _register(client, "expired@example.com", catalog_ids=["precheck_basic"])
    intent = {"intent_id": registered["intent_id"]}
    if writer == "mark_checkout_started":
        resp = await client.post("/public/checkout-sessions", json=intent)
        assert resp.status_code == 200, resp.text
    elif writer == "mark_subscribed":
        resp = await client.post(
            "/public/courtesy-redemptions", json={**intent, "code": "CORTESIA100"}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "ready"
    assert calls == [writer]
