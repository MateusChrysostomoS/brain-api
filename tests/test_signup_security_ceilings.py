"""TASK-115 (security §7.3): persisted signup-code ceilings and the idempotency key on the
anonymous checkout.

The ceilings live in `security_rate_events` (core/ratelimit.PersistentWindowLimiter), so a
restart or a second worker never hands out a fresh budget. conftest disables the per-IP one
for the rest of the suite; each test here turns on what it exercises.
"""

import hashlib

from sqlalchemy import select

from brain_api.config import get_settings
from brain_api.core.database import get_session
from brain_api.main import app
from brain_api.models import SecurityRateEvent
from brain_api.services import billing as billing_service, signup_verification
from tests.test_signup import _install_setup_mode_stripe_fakes, _register

_TEST_CLIENT_IP = "127.0.0.1"  # what httpx's ASGITransport reports as the peer


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _set_limits(monkeypatch, **limits: int) -> None:
    for name, value in limits.items():
        monkeypatch.setattr(get_settings(), f"SIGNUP_CODE_{name}", value)


async def _request_code(client, email: str, **extra):
    return await client.post("/public/signup-email-code", json={"email": email, **extra})


async def _events(scope: str) -> list[SecurityRateEvent]:
    gen = app.dependency_overrides[get_session]()
    session = await gen.__anext__()
    try:
        query = select(SecurityRateEvent).where(SecurityRateEvent.scope == scope)
        return list((await session.scalars(query)).all())
    finally:
        await gen.aclose()


async def test_ip_ceiling_is_persistent_and_returns_429(client, monkeypatch, mail_spy):
    _set_limits(monkeypatch, IP_MAX_PER_HOUR=2)

    r1 = await _request_code(client, "one@example.com")
    r2 = await _request_code(client, "two@example.com")
    r3 = await _request_code(client, "three@example.com")

    assert [r1.status_code, r2.status_code, r3.status_code] == [202, 202, 429]
    assert r3.headers["Retry-After"] == "3600"
    assert r3.json()["detail"] == "Muitas solicitações. Tente novamente em instantes."
    assert len(mail_spy.of("signup_email_code")) == 2

    # Persisted, and only as a hash: neither the address of the caller nor any mailbox.
    rows = await _events("signup_code_ip")
    assert [row.key_hash for row in rows] == [_sha256(_TEST_CLIENT_IP)] * 2
    stored = {row.key_hash for row in rows + await _events("signup_code_email")}
    assert _TEST_CLIENT_IP not in stored
    assert not stored & {"one@example.com", "two@example.com", "three@example.com"}


async def test_ip_daily_ceiling_applies_on_its_own(client, monkeypatch):
    _set_limits(monkeypatch, IP_MAX_PER_HOUR=0, IP_MAX_PER_DAY=1)

    r1 = await _request_code(client, "one@example.com")
    r2 = await _request_code(client, "two@example.com")

    assert [r1.status_code, r2.status_code] == [202, 429]


async def test_email_ceiling_is_silent_and_identical(client, monkeypatch, mail_spy):
    _set_limits(monkeypatch, EMAIL_MAX_PER_HOUR=1)
    monkeypatch.setattr(signup_verification, "_RESEND_MINUTES", 0)

    r1 = await _request_code(client, "x@y.com")
    r2 = await _request_code(client, "X@y.com ")

    assert r1.status_code == r2.status_code == 202
    assert r1.json() == r2.json()
    assert len(mail_spy.of("signup_email_code")) == 1
    assert [row.key_hash for row in await _events("signup_code_email")] == [_sha256("x@y.com")]


async def test_email_ceiling_counts_only_codes_actually_issued(client, monkeypatch, mail_spy):
    """A repeat inside the resend interval sends nothing, so it must not spend the budget."""
    _set_limits(monkeypatch, EMAIL_MAX_PER_HOUR=2)

    r1 = await _request_code(client, "x@y.com")
    r2 = await _request_code(client, "x@y.com")

    assert r1.status_code == r2.status_code == 202
    assert len(mail_spy.of("signup_email_code")) == 1
    assert len(await _events("signup_code_email")) == 1


async def test_honeypot_spends_ip_budget_and_sends_nothing(client, monkeypatch, mail_spy):
    _set_limits(monkeypatch, IP_MAX_PER_HOUR=1)

    trap = await _request_code(client, "bot@example.com", website="http://spam.example")
    assert trap.status_code == 202
    assert mail_spy.of("signup_email_code") == []
    assert await _events("signup_code_email") == []

    real = await _request_code(client, "person@example.com")
    assert real.status_code == 429


async def test_anonymous_checkout_uses_a_stable_idempotency_key(client, monkeypatch):
    intent_id = await _register(client, email="idem@example.com", catalog_ids=["secretaria_basico"])
    calls = _install_setup_mode_stripe_fakes(monkeypatch)
    # Task 6: an existing session is now looked up first; this fake reports its state.
    session_status = {"value": "open"}

    async def fake_get(path: str) -> dict:
        assert path == "/v1/checkout/sessions/cs_setup", path
        return {"status": session_status["value"], "url": "https://checkout.stripe.test/cs_setup"}

    monkeypatch.setattr(billing_service, "_stripe_get", fake_get)

    first = await client.post("/public/checkout-sessions", json={"intent_id": intent_id})
    second = await client.post("/public/checkout-sessions", json={"intent_id": intent_id})
    assert first.status_code == second.status_code == 200, second.text
    # The repeat reuses the open session: no second POST reaches Stripe.
    assert len([c for c in calls if c["path"] == "/v1/checkout/sessions"]) == 1

    # A changed request on a fresh attempt must not reuse the key: Stripe answers 400 to that.
    monkeypatch.setattr(get_settings(), "FRONTEND_BASE_URL", "https://other.example.test")
    session_status["value"] = "expired"
    third = await client.post("/public/checkout-sessions", json={"intent_id": intent_id})
    assert third.status_code == 200, third.text

    keys = [c["idempotency_key"] for c in calls if c["path"] == "/v1/checkout/sessions"]
    assert len(keys) == 2
    assert keys[0].startswith(f"signup-checkout-{intent_id}-0-")
    assert keys[1].startswith(f"signup-checkout-{intent_id}-1-")
    assert keys[0].rsplit("-", 1)[1] != keys[1].rsplit("-", 1)[1]  # digests differ
