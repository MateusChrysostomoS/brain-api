import uuid
from collections import OrderedDict

import pytest
from sqlalchemy.exc import DBAPIError
from structlog.testing import capture_logs

from brain_api.api.portal import patient_access as router_mod
from brain_api.config import get_settings
from brain_api.core.email_mask import MASKED_PLACEHOLDER
from brain_api.core.idempotency import HEADER, REPLAYED_HEADER
from brain_api.models import Entitlement
from brain_api.models.patient_access import MessagePatientAccount
from brain_api.services.portal import patient_access
from tests.test_patient_access import (
    PATIENT_EMAIL,
    _bearer,
    _configure_mesh,
    _peek_code,
    _spy_transport,
)
from tests.test_patient_pending_session import _claim, _identity_call, _open

_PROBE = "/internal/brain-message/otp-silence"
_ASK = "/patient-access/pending/request-otp"
_VERIFY = "/patient-access/pending/verify-otp"


@pytest.mark.parametrize("has_account", (False, True))
async def test_legacy_requests_cannot_send_or_verify_an_existing_code_during_a_pause(
    pclient, mail_spy, monkeypatch, has_account
):
    client, sessionmaker, seed = pclient
    if has_account:
        async with sessionmaker() as session:
            session.add(MessagePatientAccount(email=PATIENT_EMAIL))
            await session.commit()
    opened = (await _open(client, sessionmaker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, opened["patient_ref"])
    headers = _bearer(opened["pending_token"])
    normal = await client.post(_ASK, headers=headers)
    assert normal.status_code == 200
    code = await _peek_code(sessionmaker, None)
    _configure_mesh(monkeypatch)
    paused = {"paused": True}
    calls = _spy_transport(monkeypatch, payload=paused)

    refused = await client.post(_ASK, headers=headers)
    assert refused.status_code == 200
    assert refused.json() == normal.json()
    mail_count = len(mail_spy.of("patient_access_otp"))
    assert mail_count == 1
    verify = await client.post(_VERIFY, headers=headers, json={"code": code})
    assert verify.status_code == 400
    assert verify.json() == {"detail": "Código inválido ou expirado"}
    for call in calls:
        assert call["url"] == _PROBE
        assert call["method"] == "GET"
        assert call["params"] == {"tenant_id": str(seed.both), "external_id": opened["patient_ref"]}
        assert set(call["headers"]) == {"X-Internal-Api-Key"}
        assert call["json"] is None
    assert len(calls) == 2

    # A refusal did not burn the code, so another proof after the pause can still use it.
    paused["paused"] = False
    assert (await client.post(_VERIFY, headers=headers, json={"code": code})).status_code == 200


@pytest.mark.parametrize("response_status,payload", ((404, {}), (503, {}), (200, {"paused": 0})))
async def test_a_configured_but_unavailable_pause_check_fails_closed(
    pclient, mail_spy, monkeypatch, response_status, payload
):
    client, sessionmaker, seed = pclient
    opened = (await _open(client, sessionmaker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, opened["patient_ref"])
    headers = _bearer(opened["pending_token"])
    assert (await client.post(_ASK, headers=headers)).status_code == 200
    code = await _peek_code(sessionmaker, None)
    _configure_mesh(monkeypatch)
    _spy_transport(monkeypatch, status_code=response_status, payload=payload)

    refused = await client.post(_ASK, headers=headers)
    verify = await client.post(_VERIFY, headers=headers, json={"code": code})
    assert refused.status_code == verify.status_code == 503
    assert refused.json() == verify.json() == {"detail": "product_temporarily_unavailable"}
    mail_count = len(mail_spy.of("patient_access_otp"))
    assert mail_count == 1


async def test_precheck_only_visit_does_not_query_secretaria_for_a_pause(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    async with sessionmaker() as session:
        ent = await session.get(Entitlement, seed.both)
        ent.secretaria_enabled = False
        await session.commit()
    opened = (await _open(client, sessionmaker, seed.both, product="precheck")).json()
    await _claim(client, monkeypatch, seed.both, opened["patient_ref"])
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, payload={"paused": True})
    headers = _bearer(opened["pending_token"])

    assert (await client.post(_ASK, headers=headers)).status_code == 200
    code = await _peek_code(sessionmaker, None)
    assert (await client.post(_VERIFY, headers=headers, json={"code": code})).status_code == 200
    assert calls == []


async def test_configured_internal_key_does_not_bypass_pause_check_with_url_missing(
    pclient, monkeypatch, mail_spy
):
    client, sessionmaker, seed = pclient
    opened = (await _open(client, sessionmaker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, opened["patient_ref"])
    _configure_mesh(monkeypatch)
    monkeypatch.setattr(get_settings(), "SECRETARIA_BASE_URL", "")

    refused = await client.post(_ASK, headers=_bearer(opened["pending_token"]))
    assert refused.status_code == 503
    assert not mail_spy.of("patient_access_otp")


async def test_switchboard_preserves_the_pause_in_send_and_thread_poll(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    opened = (await _open(client, sessionmaker, seed.both)).json()
    headers = _bearer(opened["pending_token"])
    _configure_mesh(monkeypatch)
    path = "/patient-access/threads/secretaria/messages"
    payload = {"data": [], "paused": True}
    _spy_transport(monkeypatch, payload=payload)
    poll = await client.get(path, headers=headers)
    assert poll.status_code == 200
    assert poll.json()["payload"] == payload
    assert poll.headers.get("cache-control") == "private, no-store"

    _spy_transport(monkeypatch, status_code=202, payload={"status": "paused"})
    send = await client.post(path, headers=headers, json={"text": "Posso voltar?"})
    assert send.status_code == 200
    assert send.json()["payload"] == {"status": "paused"}


async def test_one_trusted_origin_cannot_reset_its_budget_by_swapping_visits_or_forwarded_for(
    pclient, monkeypatch
):
    client, sessionmaker, seed = pclient
    first = (await _open(client, sessionmaker, seed.both)).json()
    second = (await _open(client, sessionmaker, seed.only_secretaria)).json()
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch)
    monkeypatch.setattr(get_settings(), "TRUSTED_PROXY_CIDRS", "127.0.0.0/8")
    monkeypatch.setattr(get_settings(), "PATIENT_PENDING_SECRETARIA_ORIGIN_RATE_LIMIT_PER_MIN", 1)
    monkeypatch.setattr(router_mod._pending_secretaria_origin_limiter, "_hits", OrderedDict())

    async def send(visit, forwarded, key, product="secretaria"):
        return await client.post(
            f"/patient-access/threads/{product}/messages",
            headers={**_bearer(visit["pending_token"]), "X-Forwarded-For": forwarded, HEADER: key},
            json={"text": "Reenviar código", "interactive_reply_id": "identity_resend"},
        )

    same_origin = "203.0.113.8, 198.51.100.24"
    key = str(uuid.uuid4())
    assert (await send(first, same_origin, key)).status_code == 200
    replay = await send(first, same_origin, key)
    assert replay.status_code == 200 and replay.headers[REPLAYED_HEADER] == "true"
    assert (await send(second, "203.0.113.9, 198.51.100.24", str(uuid.uuid4()))).status_code == 429
    precheck = await send(first, same_origin, str(uuid.uuid4()), product="precheck")
    assert precheck.status_code == 200
    assert (await send(second, "203.0.113.9, 198.51.100.25", str(uuid.uuid4()))).status_code == 200
    assert ["precheck" in call["base_url"] for call in calls] == [False, True, False]

    # The legacy request cannot bypass the same origin limit.
    await _claim(client, monkeypatch, seed.both, first["patient_ref"])
    refused_ask = await client.post(
        _ASK, headers={**_bearer(first["pending_token"]), "X-Forwarded-For": same_origin}
    )
    assert refused_ask.status_code == 429
    assert len(calls) == 3


async def test_public_and_internal_email_requests_share_the_visit_budget(
    pclient, mail_spy, monkeypatch
):
    client, sessionmaker, seed = pclient
    opened = (await _open(client, sessionmaker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, opened["patient_ref"])
    _configure_mesh(monkeypatch)
    _spy_transport(monkeypatch, payload={"paused": False})
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_EMAIL_RATE_LIMIT_PER_MIN", 1)
    # Spend the only slot on the public route, then use the service route with the same visit.
    assert (await client.post(_ASK, headers=_bearer(opened["pending_token"]))).status_code == 200
    # Change the address to ensure the durable inbox budget would allow the second send.
    await _claim(client, monkeypatch, seed.both, opened["patient_ref"], email="outra@example.com")
    internal = await _identity_call(
        client, monkeypatch, "pending-otp/request", seed.both, opened["patient_ref"]
    )
    assert internal.status_code == 429
    mail_count = len(mail_spy.of("patient_access_otp"))
    assert mail_count == 1


async def test_pending_otp_wire_does_not_echo_a_literal_mask_address(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    address = "m***a@example.com"
    async with sessionmaker() as session:
        session.add(MessagePatientAccount(email=address))
        await session.commit()
    opened = (await _open(client, sessionmaker, seed.both)).json()
    claim = await _claim(client, monkeypatch, seed.both, opened["patient_ref"], email=address)
    assert claim.status_code == 200
    assert claim.json()["email_masked"] == MASKED_PLACEHOLDER
    email = await _identity_call(
        client, monkeypatch, "pending-otp/request", seed.both, opened["patient_ref"]
    )
    assert email.status_code == 200
    assert email.json()["email_masked"] == MASKED_PLACEHOLDER


@pytest.mark.parametrize("internal", (False, True))
@pytest.mark.parametrize(
    "operation,service_method",
    (("request", "issue_pending_otp"), ("verify", "verify_pending_identity")),
)
async def test_bound_email_in_otp_query_failure_is_not_exposed(
    pclient, monkeypatch, mail_spy, internal, operation, service_method
):
    client, sessionmaker, seed = pclient
    opened = (await _open(client, sessionmaker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, opened["patient_ref"])
    leaky = DBAPIError(
        "SELECT id FROM message_patient_accounts WHERE email = $1",
        (PATIENT_EMAIL,),
        Exception("database unavailable"),
    )
    assert PATIENT_EMAIL in str(leaky)

    async def fail_query(*args, **kwargs):
        raise leaky

    monkeypatch.setattr(patient_access, service_method, fail_query)
    body = {"code": "123456"} if operation == "verify" else {}
    with capture_logs() as logged:
        try:
            if internal:
                response = await _identity_call(
                    client, monkeypatch, f"pending-otp/{operation}",
                    seed.both, opened["patient_ref"], **body,
                )
            else:
                response = await client.post(
                    _VERIFY if operation == "verify" else _ASK,
                    headers=_bearer(opened["pending_token"]),
                    json=body,
                )
        except DBAPIError:
            pytest.fail("A private database error escaped the OTP endpoint", pytrace=False)

    assert response.status_code == 503
    assert response.json() == {"detail": "otp_unavailable"}
    assert not mail_spy.of("patient_access_otp")
    incident = next(e for e in logged if e["event"] == "patient_pending_otp_storage_unavailable")
    assert incident["error_type"] == "DBAPIError"
    assert incident["operation"] == operation
    assert "exc_info" not in incident
    assert PATIENT_EMAIL not in repr(logged)
