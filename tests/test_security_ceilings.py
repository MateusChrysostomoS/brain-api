"""TASK-098 — the persisted per-address code ceilings, the trusted client IP, and the Portal
text-message budget (findings S2-01/S1-01, S2-02/S1-02, S2-03 of TASK-095).

Each test names the attack it closes:

- re-issuing a code used to reset the 5 guesses, so guesses were unbounded across codes;
- the internal leg counted per VISIT, so two visits for one address doubled the budget;
- `client_ip` read the first `X-Forwarded-For` item, which the client writes;
- the staff login was bounded only per IP;
- a Portal text message (an AI turn upstream) had no budget at all.
"""

import uuid
from types import SimpleNamespace

import pytest

import brain_api.api.auth as auth_api
from brain_api.api.portal import internal as internal_mod, patient_access as router_mod
from brain_api.config import get_settings
from brain_api.core import idempotency
from brain_api.core.ratelimit import client_ip
from tests.test_patient_access import (
    PATIENT_EMAIL,
    _bearer,
    _configure_mesh,
    _peek_code,
    _spy_transport,
)
from tests.test_patient_pending_session import _claim, _identity_call, _open
from tests.test_rbac import OWNER_A_EMAIL, OWNER_A_PASSWORD

_INVALID_CODE = "Código inválido ou expirado"


@pytest.fixture(autouse=True)
def _roomy_in_memory_limiters(monkeypatch):
    """Lift the per-minute in-memory buckets so each test exercises the ceiling it names, and
    empty them again afterwards: they are module-level, so hits left here would spend the
    budget of whichever test runs next."""
    limiters = (
        router_mod._ip_limiter,
        router_mod._email_limiter,
        router_mod._verify_limiter,
        router_mod._pending_limiter,
        router_mod._message_limiter,
        router_mod._pending_message_limiter,
        internal_mod._pending_otp_request_limiter,
        internal_mod._pending_otp_verify_limiter,
        auth_api._limiter,
    )
    for limiter in limiters:
        limiter._hits.clear()
        monkeypatch.setattr(limiter, "_limit_getter", lambda: 999)
    settings = get_settings()
    monkeypatch.setattr(settings, "PATIENT_OTP_ISSUE_MAX_PER_HOUR", 999)
    monkeypatch.setattr(settings, "PATIENT_OTP_ISSUE_MAX_PER_DAY", 999)
    monkeypatch.setattr(settings, "PATIENT_OTP_FAIL_MAX_PER_HOUR", 999)
    monkeypatch.setattr(settings, "PATIENT_OTP_FAIL_MAX_PER_DAY", 999)
    yield
    for limiter in limiters:
        limiter._hits.clear()


def _wrong(code: str) -> str:
    return "000000" if code != "000000" else "111111"


async def _request(client, email=PATIENT_EMAIL):
    return await client.post("/patient-access/request-otp", json={"email": email})


def _verify(client, code, email=PATIENT_EMAIL):
    return client.post("/patient-access/verify-otp", json={"email": email, "code": code})


# --- S2-01: the address budget does not reset with a new code ------------------------------


async def test_reissuing_the_code_buys_no_new_guesses(pclient, monkeypatch):
    """Two codes x 5 wrong guesses fill the 10/h address budget; the third code's RIGHT guess
    is refused, with the same 400 as a wrong one."""
    client, sessionmaker, _ = pclient
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_FAIL_MAX_PER_HOUR", 10)
    per_code = get_settings().PATIENT_OTP_MAX_ATTEMPTS
    assert per_code == 5

    for _ in range(2):
        assert (await _request(client)).status_code == 200
        code = await _peek_code(sessionmaker, None)
        for _ in range(per_code):
            assert (await _verify(client, _wrong(code))).status_code == 400

    assert (await _request(client)).status_code == 200
    code = await _peek_code(sessionmaker, None)
    refused = await _verify(client, code)
    assert refused.status_code == 400
    assert refused.json()["detail"] == _INVALID_CODE


async def test_a_right_guess_clears_only_the_wrong_guesses(pclient, monkeypatch):
    client, sessionmaker, _ = pclient
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_FAIL_MAX_PER_HOUR", 3)
    assert (await _request(client)).status_code == 200
    code = await _peek_code(sessionmaker, None)
    for _ in range(2):
        assert (await _verify(client, _wrong(code))).status_code == 400
    assert (await _verify(client, code)).status_code == 200
    # The budget is whole again: three more wrong guesses on a new code are compared.
    assert (await _request(client)).status_code == 200
    code = await _peek_code(sessionmaker, None)
    for _ in range(3):
        assert (await _verify(client, _wrong(code))).status_code == 400
    assert (await _verify(client, code)).status_code == 400  # now full


async def test_the_issue_ceiling_sends_no_email_and_answers_the_same(
    pclient, monkeypatch, mail_spy
):
    client, _, _ = pclient
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_ISSUE_MAX_PER_HOUR", 2)
    normal = [await _request(client) for _ in range(2)]
    assert len(mail_spy.of("patient_access_otp")) == 2
    throttled = await _request(client)
    assert throttled.status_code == normal[0].status_code == 200
    assert throttled.json() == normal[0].json()
    assert len(mail_spy.of("patient_access_otp")) == 2  # nothing mailed
    # Another address keeps its own budget.
    assert (await _request(client, "outra@exemplo.com")).status_code == 200
    assert len(mail_spy.of("patient_access_otp")) == 3


async def test_the_issue_ceiling_survives_the_in_memory_buckets(pclient, monkeypatch, mail_spy):
    """A restart (simulated: every in-memory bucket emptied) does not hand out new codes."""
    client, _, _ = pclient
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_ISSUE_MAX_PER_HOUR", 1)
    await _request(client)
    router_mod._ip_limiter._hits.clear()
    router_mod._email_limiter._hits.clear()
    await _request(client)
    assert len(mail_spy.of("patient_access_otp")) == 1


async def test_two_visits_for_one_address_share_the_internal_issue_budget(
    pclient, monkeypatch, mail_spy
):
    """The internal leg used to count per VISIT: a fresh visit was a fresh budget."""
    client, sessionmaker, seed = pclient
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_ISSUE_MAX_PER_HOUR", 2)
    results = []
    for _ in range(3):
        handle = (await _open(client, sessionmaker, seed.both)).json()["patient_ref"]
        assert (await _claim(client, monkeypatch, seed.both, handle)).status_code == 200
        results.append(
            await _identity_call(client, monkeypatch, "pending-otp/request", seed.both, handle)
        )
    assert [r.status_code for r in results] == [200, 200, 429]
    assert len(mail_spy.of("patient_access_otp")) == 2


async def test_two_visits_for_one_address_share_the_internal_guess_budget(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_FAIL_MAX_PER_HOUR", 3)
    handles = []
    for _ in range(2):
        handle = (await _open(client, sessionmaker, seed.both)).json()["patient_ref"]
        assert (await _claim(client, monkeypatch, seed.both, handle)).status_code == 200
        handles.append(handle)
    sent = await _identity_call(client, monkeypatch, "pending-otp/request", seed.both, handles[0])
    assert sent.status_code == 200
    code = await _peek_code(sessionmaker, None)

    def guess(handle, value):
        return _identity_call(
            client, monkeypatch, "pending-otp/verify", seed.both, handle, code=value
        )

    assert (await guess(handles[0], _wrong(code))).status_code == 400
    assert (await guess(handles[0], _wrong(code))).status_code == 400
    assert (await guess(handles[1], _wrong(code))).status_code == 400
    # Budget full for the ADDRESS — the other visit, even with the right code, is refused.
    assert (await guess(handles[1], code)).status_code == 429


async def test_public_pending_request_hides_the_ceiling(pclient, monkeypatch, mail_spy):
    """Clinic A spends the address budget; clinic B's public route answers exactly as usual."""
    client, sessionmaker, seed = pclient
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_ISSUE_MAX_PER_HOUR", 1)
    bodies = []
    for tenant in (seed.both, seed.only_secretaria):
        opened = (await _open(client, sessionmaker, tenant)).json()
        claim = await _claim(client, monkeypatch, tenant, opened["patient_ref"])
        assert claim.status_code == 200
        bodies.append(
            await client.post(
                "/patient-access/pending/request-otp", headers=_bearer(opened["pending_token"])
            )
        )
    assert [b.status_code for b in bodies] == [200, 200]
    assert bodies[0].json() == bodies[1].json()
    assert len(mail_spy.of("patient_access_otp")) == 1


# --- S2-02: a client cannot choose its own IP -------------------------------------------


def _req(peer: str, forwarded: str | None = None):
    headers = {"x-forwarded-for": forwarded} if forwarded is not None else {}
    return SimpleNamespace(client=SimpleNamespace(host=peer), headers=headers)


def test_client_ip_ignores_forwarded_for_from_an_untrusted_peer():
    assert client_ip(_req("203.0.113.7", "1.2.3.4")) == "203.0.113.7"


def test_client_ip_reads_from_the_right_behind_trusted_proxies():
    # Traefik appended the real client; nginx (10.0.0.3) appended Traefik (10.0.0.2).
    chain = "6.6.6.6, 198.51.100.20, 10.0.0.2"
    assert client_ip(_req("10.0.0.3", chain)) == "198.51.100.20"
    # Whatever the client wrote at the left end changes nothing.
    assert client_ip(_req("10.0.0.3", "9.9.9.9, 198.51.100.20, 10.0.0.2")) == "198.51.100.20"
    # Traefik -> brain-api directly (one hop): same answer.
    assert client_ip(_req("10.0.0.2", "6.6.6.6, 198.51.100.20")) == "198.51.100.20"


def test_client_ip_without_trusted_networks_is_the_tcp_peer(monkeypatch):
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXY_CIDRS", "")
    assert client_ip(_req("10.0.0.3", "198.51.100.20")) == "10.0.0.3"


@pytest.mark.parametrize("trusted", ["", "127.0.0.0/8"])
async def test_a_forged_forwarded_for_buys_no_new_ip_budget(pclient, monkeypatch, trusted):
    """Without a trusted proxy the header is ignored; with one (the test client connects from
    loopback, playing the proxy) only the hop the proxy appended counts, so a client rotating
    the left end of the header stays in one bucket."""
    client, _, _ = pclient
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXY_CIDRS", trusted)
    monkeypatch.setattr(router_mod._ip_limiter, "_limit_getter", lambda: 2)
    statuses = [
        (
            await client.post(
                "/patient-access/request-otp",
                json={"email": f"p{i}@exemplo.com"},
                headers={"X-Forwarded-For": f"203.0.113.{i}, 198.51.100.20"},
            )
        ).status_code
        for i in range(3)
    ]
    assert statuses == [200, 200, 429]


# --- S1-02: the staff login is bounded per address, not only per IP ---------------------


async def test_staff_login_failures_lock_the_address_across_ips(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "STAFF_LOGIN_FAIL_MAX_PER_HOUR", 3)
    ips = iter(f"198.51.100.{i}" for i in range(100))
    monkeypatch.setattr(auth_api, "client_ip", lambda request: next(ips))
    bad = {"email": OWNER_A_EMAIL, "password": "definitely-wrong"}
    statuses = [(await client.post("/auth/token", json=bad)).status_code for _ in range(3)]
    assert statuses == [401, 401, 401]
    good = {"email": OWNER_A_EMAIL, "password": OWNER_A_PASSWORD}
    assert (await client.post("/auth/token", json=good)).status_code == 429
    # Another address is untouched.
    other = {"email": "someone-else@a.com", "password": "x" * 10}
    assert (await client.post("/auth/token", json=other)).status_code == 401


async def test_staff_login_success_clears_the_failures(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "STAFF_LOGIN_FAIL_MAX_PER_HOUR", 3)
    bad = {"email": OWNER_A_EMAIL, "password": "definitely-wrong"}
    good = {"email": OWNER_A_EMAIL, "password": OWNER_A_PASSWORD}
    for _ in range(2):
        assert (await client.post("/auth/token", json=bad)).status_code == 401
    assert (await client.post("/auth/token", json=good)).status_code == 200
    for _ in range(2):
        assert (await client.post("/auth/token", json=bad)).status_code == 401
    assert (await client.post("/auth/token", json=good)).status_code == 200


# --- S2-03: Portal text messages have a budget -------------------------------------------


def _send(client, token, text="oi", key=None):
    headers = _bearer(token)
    if key is not None:
        headers[idempotency.HEADER] = key
    return client.post(
        "/patient-access/threads/secretaria/messages", headers=headers, json={"text": text}
    )


async def test_text_messages_have_a_per_identity_budget_and_replays_are_free(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch)
    monkeypatch.setattr(router_mod._message_limiter, "_limit_getter", lambda: 2)
    token = (await _open(client, sessionmaker, seed.both)).json()["pending_token"]
    before = len(calls)

    first_key = str(uuid.uuid4())
    assert (await _send(client, token, key=first_key)).status_code == 200
    assert (await _send(client, token, key=str(uuid.uuid4()))).status_code == 200
    replay = await _send(client, token, key=first_key)
    assert replay.status_code == 200
    assert replay.headers.get(idempotency.REPLAYED_HEADER) == "true"
    assert (await _send(client, token, key=str(uuid.uuid4()))).status_code == 429
    assert len(calls) - before == 2  # the replay and the refused one never reached it


async def test_unverified_visitors_share_a_clinic_budget_that_does_not_cross_clinics(
    pclient, monkeypatch
):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    _spy_transport(monkeypatch)
    monkeypatch.setattr(router_mod._pending_message_limiter, "_limit_getter", lambda: 2)

    statuses = []
    for _ in range(3):  # three fresh visits = three fresh per-handle budgets
        token = (await _open(client, sessionmaker, seed.both)).json()["pending_token"]
        statuses.append((await _send(client, token)).status_code)
    assert statuses == [200, 200, 429]

    other = (await _open(client, sessionmaker, seed.only_secretaria)).json()["pending_token"]
    assert (await _send(client, other)).status_code == 200
