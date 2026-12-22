"""The patient's own account card (TASK-113, tasks/TASK-113/CONTRACT.md B1-B5).

B1 `GET /account`, B2 `PATCH /account/name`, B3 `POST /account/email/request-code`,
B4 `PATCH /account/email` (ACCOUNT token) and B5 `GET /consultation-history` (CLINIC token).

What each group exists to catch:

- **Who may call**: no token / a clinic token on an account route / an account token on B5 are
  401, and nothing is written or relayed.
- **The name**: normalized (trim + collapsed whitespace, 1-120), written on EVERY identity of
  the account and only of it, pushed to secretarIA of each clinic that offers it; a failed
  push keeps the change.
- **The e-mail**: two steps; the code goes to the NEW address, is bound to the account, can
  never log in, and a login code can never move the account. A conflict is refused only at
  the second step, and leaves every row exactly as it was. Open sessions survive the move.
- **The history**: the clinic and the patient are the token's; payload passed through.
- **No PII in the logs.**
"""

import logging
import uuid

from sqlalchemy import select
from structlog import wrap_logger
from structlog.testing import LogCapture

from brain_api.api.portal import patient_access as patient_router
from brain_api.models.patient_access import (
    MessagePatient,
    MessagePatientAccount,
    MessagePatientScopedOtp,
)
from brain_api.services import message_switchboard
from brain_api.services.portal import patient_access
from brain_api.services.portal.pending_email import otp_address_key
from tests.test_patient_access import (
    OTHER_EMAIL,
    PATIENT_EMAIL,
    _bearer,
    _configure_mesh,
    _login,
    _peek_code,
    _refresh,
    _seed_identity,
    _spy_transport,
    _threads,
)
from tests.test_patient_account_invites import _add, _email_login

_NEW_EMAIL = "novo.endereco@exemplo.com"
_INVALID_CODE = "Código inválido ou expirado"
_PATCH_PATH = "/internal/brain-message/patient"
_HISTORY_PATH = "/internal/brain-message/consultation-history"
_CHANGE_TEMPLATE = "patient_email_change_code"


async def _account(client, sessionmaker, seed):
    """An account at the two open clinics (`both`, then `only_secretaria` by invite).

    Returns `(account_token, {tenant_id: clinic_token})`.
    """
    login = (await _login(client, sessionmaker, seed.both)).json()
    added = await _add(client, login["account_token"], str(seed.only_secretaria))
    assert added.status_code == 200, added.text
    return login["account_token"], {
        seed.both: login["access_token"],
        seed.only_secretaria: added.json()["access_token"],
    }


async def _identities(sessionmaker, **where):
    async with sessionmaker() as session:
        query = select(MessagePatient).order_by(MessagePatient.tenant_id)
        for column, value in where.items():
            query = query.where(getattr(MessagePatient, column) == value)
        return list((await session.scalars(query)).all())


async def _account_row(sessionmaker) -> MessagePatientAccount:
    async with sessionmaker() as session:
        return await session.scalar(select(MessagePatientAccount))


def _rename(client, token, name):
    return client.patch("/patient-access/account/name", headers=_bearer(token), json={"name": name})


def _request_change(client, token, email=_NEW_EMAIL):
    return client.post(
        "/patient-access/account/email/request-code", headers=_bearer(token), json={"email": email}
    )


def _change(client, token, code, email=_NEW_EMAIL):
    return client.patch(
        "/patient-access/account/email", headers=_bearer(token), json={"email": email, "code": code}
    )


def _change_code(mail_spy, email=_NEW_EMAIL) -> str:
    return next(v["code"] for to, _, v in reversed(mail_spy.of(_CHANGE_TEMPLATE)) if to == email)


def _pushes(calls):
    return [c for c in calls if c["url"] == _PATCH_PATH]


# --- Who may call -------------------------------------------------------------------------


async def test_account_routes_need_the_account_token(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, status_code=204)
    account_token, clinics = await _account(client, sessionmaker, seed)
    calls.clear()
    clinic_token = clinics[seed.both]

    for token in (None, "not-a-token", clinic_token):
        headers = _bearer(token) if token else {}
        assert (await client.get("/patient-access/account", headers=headers)).status_code == 401
        assert (
            await client.patch(
                "/patient-access/account/name", headers=headers, json={"name": "Outro"}
            )
        ).status_code == 401
        assert (
            await client.post(
                "/patient-access/account/email/request-code",
                headers=headers,
                json={"email": _NEW_EMAIL},
            )
        ).status_code == 401
        assert (
            await client.patch(
                "/patient-access/account/email",
                headers=headers,
                json={"email": _NEW_EMAIL, "code": "123456"},
            )
        ).status_code == 401
    assert calls == []
    assert all(p.name is None for p in await _identities(sessionmaker))
    assert (await _account_row(sessionmaker)).email == PATIENT_EMAIL


async def test_a_logged_out_account_token_is_refused(pclient):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    await client.post("/patient-access/logout", headers=_bearer(account_token))
    assert (
        await client.get("/patient-access/account", headers=_bearer(account_token))
    ).status_code == 401


# --- B1 -----------------------------------------------------------------------------------


async def test_get_account_answers_the_address_and_the_latest_name(pclient):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    resp = await client.get("/patient-access/account", headers=_bearer(account_token))
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"email": PATIENT_EMAIL, "name": None}

    both, _ = await _identities(sessionmaker)
    async with sessionmaker() as session:
        await patient_access.set_identity_name(session, both.tenant_id, both.id, "Maria Silva")
    resp = await client.get("/patient-access/account", headers=_bearer(account_token))
    assert resp.json() == {"email": PATIENT_EMAIL, "name": "Maria Silva"}


# --- B2 -----------------------------------------------------------------------------------


async def test_rename_writes_every_identity_and_pushes_to_each_secretaria(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, status_code=204)
    account_token, _ = await _account(client, sessionmaker, seed)
    # Same address at the channel-off clinic but NOT in the account: never renamed.
    stranger = await _seed_identity(sessionmaker, seed.channel_off)
    calls.clear()

    resp = await _rename(client, account_token, "  Maria \t  da   Silva \n")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"email": PATIENT_EMAIL, "name": "Maria da Silva"}

    mine = await _identities(sessionmaker, email=PATIENT_EMAIL)
    by_id = {p.id: p for p in mine}
    assert by_id[stranger].name is None
    renamed = [p for p in mine if p.id != stranger]
    assert len(renamed) == 2
    assert all(p.name == "Maria da Silva" and p.name_updated_at is not None for p in renamed)

    pushes = _pushes(calls)
    assert sorted((c["json"]["tenant_id"], c["json"]["patient_ref"]) for c in pushes) == sorted(
        (str(p.tenant_id), str(p.id)) for p in renamed
    )
    for call in pushes:
        assert call["method"] == "PATCH"
        assert call["headers"]["X-Internal-Api-Key"] == "secretaria-key-AAA"
        assert call["json"]["name"] == "Maria da Silva"
        assert "email" not in call["json"]


async def test_rename_skips_a_clinic_without_secretaria_on_the_channel(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, status_code=204)
    account_token, _ = await _account(client, sessionmaker, seed)
    from brain_api.models import Tenant

    async with sessionmaker() as session, session.begin():
        (await session.get(Tenant, seed.only_secretaria)).brain_message_enabled = False
    calls.clear()

    assert (await _rename(client, account_token, "Ana")).status_code == 200
    assert [c["json"]["tenant_id"] for c in _pushes(calls)] == [str(seed.both)]
    # Still renamed there: the name is the account's, the channel only gates the push.
    assert all(p.name == "Ana" for p in await _identities(sessionmaker))


async def test_rename_survives_a_failing_secretaria(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    account_token, _ = await _account(client, sessionmaker, seed)

    import httpx

    real_request = httpx.AsyncClient.request

    async def _boom(self, method, url, **kwargs):
        if "secretaria:8000" in str(self.base_url):
            raise httpx.ConnectError("secretaria down")
        return await real_request(self, method, url, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "request", _boom)
    resp = await _rename(client, account_token, "Ana Lima")
    assert resp.status_code == 200, resp.text
    assert all(p.name == "Ana Lima" for p in await _identities(sessionmaker))


async def test_update_patient_never_raises_and_reports_refusals(monkeypatch):
    _configure_mesh(monkeypatch)
    for status_code, expected in ((204, True), (404, False), (500, False)):
        calls = _spy_transport(monkeypatch, status_code=status_code)
        ok = await message_switchboard.update_patient(
            tenant_id=uuid.uuid4(), patient_ref="ref", name="Ana"
        )
        assert ok is expected
        assert calls[0]["json"] == {
            "tenant_id": calls[0]["json"]["tenant_id"],
            "patient_ref": "ref",
            "name": "Ana",
        }
    from brain_api.config import get_settings

    monkeypatch.setattr(get_settings(), "SECRETARIA_BASE_URL", "")
    ok = await message_switchboard.update_patient(tenant_id=uuid.uuid4(), patient_ref="r")
    assert ok is False


async def test_rename_validation(pclient):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    for bad in ("", "   \t\n ", "a" * 121, "Ana\x00Lima", "Ana​Lima"):
        resp = await _rename(client, account_token, bad)
        assert resp.status_code == 422, bad
    extra = await client.patch(
        "/patient-access/account/name",
        headers=_bearer(account_token),
        json={"name": "Ana", "email": "x@y.com"},
    )
    assert extra.status_code == 422
    assert all(p.name is None for p in await _identities(sessionmaker))
    # Exactly 120 after collapsing is fine.
    edge = "a" * 60 + "   " + "b" * 59
    resp = await _rename(client, account_token, edge)
    assert resp.status_code == 200 and len(resp.json()["name"]) == 120


async def test_rename_of_an_account_without_clinic_is_a_conflict(pclient):
    client, sessionmaker, _ = pclient
    login = (await _email_login(client, sessionmaker)).json()
    resp = await _rename(client, login["account_token"], "Ana")
    assert resp.status_code == 409 and resp.json()["detail"] == "account_without_clinic"


# --- B3 + B4 ------------------------------------------------------------------------------


async def test_email_change_round_trip_moves_every_identity_and_keeps_sessions(
    pclient, mail_spy, monkeypatch
):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, status_code=204)
    account_token, clinics = await _account(client, sessionmaker, seed)
    calls.clear()

    asked = await _request_change(client, account_token, "  Novo.Endereco@Exemplo.com ")
    assert asked.status_code == 200, asked.text
    assert asked.json() == {
        "detail": "Se esse e-mail puder ser usado, enviamos um código para ele."
    }
    (to, _, variables) = mail_spy.of(_CHANGE_TEMPLATE)[-1]
    assert to == _NEW_EMAIL and len(variables["code"]) == 6
    # Nothing moved yet.
    assert (await _account_row(sessionmaker)).email == PATIENT_EMAIL

    resp = await _change(client, account_token, variables["code"])
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"email": _NEW_EMAIL, "name": None, "switched_account": False}
    assert (await _account_row(sessionmaker)).email == _NEW_EMAIL
    moved = await _identities(sessionmaker)
    assert len(moved) == 2 and all(p.email == _NEW_EMAIL for p in moved)

    pushes = _pushes(calls)
    assert sorted(c["json"]["tenant_id"] for c in pushes) == sorted(
        [str(seed.both), str(seed.only_secretaria)]
    )
    assert all(c["json"]["email"] == _NEW_EMAIL and "name" not in c["json"] for c in pushes)

    # Open sessions survive: the account token, the clinic tokens and the cookie.
    me = await client.get("/patient-access/account", headers=_bearer(account_token))
    assert me.status_code == 200 and me.json()["email"] == _NEW_EMAIL
    assert (await _threads(client, clinics[seed.both])).status_code == 200
    renewed = await _refresh(client)
    assert renewed.status_code == 200, renewed.text
    assert len(renewed.json()["clinics"]) == 2

    # The code is single use.
    again = await _change(client, account_token, variables["code"])
    assert again.status_code in (400, 422)


async def test_the_next_login_uses_the_new_address(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    await _request_change(client, account_token)
    assert (await _change(client, account_token, _change_code(mail_spy))).status_code == 200

    login = await _email_login(client, sessionmaker, email=_NEW_EMAIL)
    assert login.status_code == 200, login.text
    assert len(login.json()["clinics"]) == 2
    async with sessionmaker() as session:
        assert len((await session.scalars(select(MessagePatientAccount))).all()) == 1


async def test_same_address_is_refused_at_both_steps(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    for spelled in (PATIENT_EMAIL, PATIENT_EMAIL.upper()):
        resp = await _request_change(client, account_token, spelled)
        assert resp.status_code == 422 and resp.json()["detail"] == "email_unchanged"
        resp = await _change(client, account_token, "123456", email=spelled)
        assert resp.status_code == 422 and resp.json()["detail"] == "email_unchanged"
    assert mail_spy.of(_CHANGE_TEMPLATE) == []


async def test_malformed_address_is_422(pclient):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    assert (await _request_change(client, account_token, "not-an-address")).status_code == 422
    assert (await _change(client, account_token, "123456", email="nope")).status_code == 422


async def test_wrong_expired_or_unissued_code_is_400_and_changes_nothing(pclient, mail_spy):
    from datetime import UTC, datetime, timedelta

    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)

    never = await _change(client, account_token, "123456")
    assert never.status_code == 400 and never.json()["detail"] == _INVALID_CODE

    await _request_change(client, account_token)
    real = _change_code(mail_spy)
    wrong = "000000" if real != "000000" else "111111"
    resp = await _change(client, account_token, wrong)
    assert resp.status_code == 400 and resp.json()["detail"] == _INVALID_CODE

    # A code for ANOTHER new address does not move the account to this one.
    other = await _change(client, account_token, real, email="terceiro@exemplo.com")
    assert other.status_code == 400

    async with sessionmaker() as session, session.begin():
        row = await session.scalar(
            select(MessagePatientScopedOtp).where(
                MessagePatientScopedOtp.email == otp_address_key(_NEW_EMAIL)
            )
        )
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    expired = await _change(client, account_token, real)
    assert expired.status_code == 400 and expired.json()["detail"] == _INVALID_CODE
    assert (await _account_row(sessionmaker)).email == PATIENT_EMAIL
    assert all(p.email == PATIENT_EMAIL for p in await _identities(sessionmaker))


async def test_the_change_code_cannot_log_in_and_a_login_code_cannot_change(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)

    # The change code, presented at the login, opens nothing.
    await _request_change(client, account_token)
    change_code = _change_code(mail_spy)
    login = await client.post(
        "/patient-access/verify-otp", json={"email": _NEW_EMAIL, "code": change_code}
    )
    assert login.status_code == 400
    async with sessionmaker() as session:
        assert (
            await session.scalar(
                select(MessagePatientAccount).where(MessagePatientAccount.email == _NEW_EMAIL)
            )
        ) is None

    # A login code for the new address, presented at the change, moves nothing.
    assert (
        await client.post("/patient-access/request-otp", json={"email": _NEW_EMAIL})
    ).status_code == 200
    login_code = await _peek_code(sessionmaker, None, _NEW_EMAIL)
    if login_code != change_code:
        resp = await _change(client, account_token, login_code)
        assert resp.status_code == 400
    assert (await _account_row(sessionmaker)).email == PATIENT_EMAIL

    # Another account's change code does not move THIS account either (scope = account).
    other_login = (await _email_login(client, sessionmaker, email=OTHER_EMAIL)).json()
    await _request_change(client, other_login["account_token"], "quarto@exemplo.com")
    foreign = _change_code(mail_spy, "quarto@exemplo.com")
    resp = await _change(client, account_token, foreign, email="quarto@exemplo.com")
    assert resp.status_code == 400


async def test_address_of_another_account_logs_into_it_and_changes_nothing(
    pclient, mail_spy, monkeypatch
):
    """Owner decision (2026-12-06): the code proved that inbox, which is another account's own
    login — this browser enters THAT account; neither account's address changes."""
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, status_code=204)
    other_login = await _email_login(client, sessionmaker, email=OTHER_EMAIL)
    assert other_login.status_code == 200
    account_token, _ = await _account(client, sessionmaker, seed)
    calls.clear()

    # The first step does not reveal that the address is taken.
    asked = await _request_change(client, account_token, OTHER_EMAIL)
    assert asked.status_code == 200
    assert asked.json()["detail"] == "Se esse e-mail puder ser usado, enviamos um código para ele."

    resp = await _change(client, account_token, _change_code(mail_spy, OTHER_EMAIL), OTHER_EMAIL)
    assert resp.status_code == 200, resp.text
    assert resp.json()["email"] == OTHER_EMAIL and resp.json()["switched_account"] is True
    assert "__Host-patient_session" in resp.headers.get("set-cookie", "")

    # Nothing moved: both accounts keep their address, every identity keeps its own.
    async with sessionmaker() as session:
        emails = sorted(a.email for a in (await session.scalars(select(MessagePatientAccount))))
    assert emails == sorted([PATIENT_EMAIL, OTHER_EMAIL])
    assert all(p.email == PATIENT_EMAIL for p in await _identities(sessionmaker))
    assert _pushes(calls) == []

    # The cookie now renews the OTHER account (the page reloads through /refresh).
    renewed = await _refresh(client)
    assert renewed.status_code == 200, renewed.text
    me = await client.get(
        "/patient-access/account", headers=_bearer(renewed.json()["account_token"])
    )
    assert me.status_code == 200 and me.json()["email"] == OTHER_EMAIL

    # A wrong code still switches nothing.
    await _request_change(client, renewed.json()["account_token"], PATIENT_EMAIL)
    wrong = await _change(client, renewed.json()["account_token"], "000000", PATIENT_EMAIL)
    assert wrong.status_code == 400


async def test_a_plain_change_says_it_did_not_switch(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    await _request_change(client, account_token)
    resp = await _change(client, account_token, _change_code(mail_spy))
    assert resp.status_code == 200 and resp.json()["switched_account"] is False


async def test_another_identity_at_a_clinic_of_the_account_is_409(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    # The clinic already knows the new address as somebody with no account.
    await _seed_identity(sessionmaker, seed.only_secretaria, email=_NEW_EMAIL)

    await _request_change(client, account_token)
    resp = await _change(client, account_token, _change_code(mail_spy))
    assert resp.status_code == 409 and resp.json()["detail"] == "email_in_use"
    assert (await _account_row(sessionmaker)).email == PATIENT_EMAIL
    assert len(await _identities(sessionmaker, email=PATIENT_EMAIL)) == 2
    assert len(await _identities(sessionmaker, email=_NEW_EMAIL)) == 1


async def test_a_stranger_at_an_unrelated_clinic_does_not_block(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    login = (await _login(client, sessionmaker, seed.both)).json()
    stranger = await _seed_identity(sessionmaker, seed.channel_off, email=_NEW_EMAIL)
    await _request_change(client, login["account_token"])
    resp = await _change(client, login["account_token"], _change_code(mail_spy))
    assert resp.status_code == 200, resp.text
    async with sessionmaker() as session:
        row = await session.get(MessagePatient, stranger)
    assert row.account_id is None, "an unlinked row sharing the address is never adopted here"


async def test_a_race_caught_by_the_unique_key_is_409_and_rolls_back(
    pclient, mail_spy, monkeypatch
):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    await _request_change(client, account_token)
    code = _change_code(mail_spy)
    # The check sees a free address; the unique key at commit does not.
    async with sessionmaker() as session, session.begin():
        session.add(MessagePatientAccount(email=_NEW_EMAIL))

    async def _free(*args, **kwargs):
        return False

    monkeypatch.setattr(patient_access, "_email_taken", _free)
    monkeypatch.setattr(patient_access, "_other_account_owns", _free)
    resp = await _change(client, account_token, code)
    assert resp.status_code == 409 and resp.json()["detail"] == "email_in_use"
    assert all(p.email == PATIENT_EMAIL for p in await _identities(sessionmaker))


async def test_request_code_spends_the_inbox_budget(pclient, mail_spy, monkeypatch):
    from brain_api.config import get_settings

    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_ISSUE_MAX_PER_HOUR", 1)
    assert (await _request_change(client, account_token)).status_code == 200
    second = await _request_change(client, account_token)
    # Same generic answer, but no second mail.
    assert second.status_code == 200
    assert len(mail_spy.of(_CHANGE_TEMPLATE)) == 1


async def test_rate_limits_are_429(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    account_token, _ = await _account(client, sessionmaker, seed)

    class _Shut:
        def allow(self, key):
            return False

    monkeypatch.setattr(patient_router, "_ip_limiter", _Shut())
    assert (await _request_change(client, account_token)).status_code == 429
    monkeypatch.setattr(patient_router, "_verify_limiter", _Shut())
    assert (await _change(client, account_token, "123456")).status_code == 429


# --- B5 -----------------------------------------------------------------------------------


async def test_history_relays_with_the_tokens_clinic_and_patient(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    payload = {"own": [], "for_others": [], "restricted": False, "truncated": False}
    calls = _spy_transport(monkeypatch, payload=payload)
    _, clinics = await _account(client, sessionmaker, seed)
    calls.clear()

    resp = await client.get(
        f"/patient-access/consultation-history?tenant_id={seed.only_secretaria}"
        f"&patient_ref={uuid.uuid4()}",
        headers=_bearer(clinics[seed.both]),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["product"] == "secretaria" and resp.json()["payload"] == payload
    (call,) = calls
    assert call["method"] == "GET" and call["url"] == _HISTORY_PATH
    handle = next(p.id for p in await _identities(sessionmaker) if p.tenant_id == seed.both)
    assert call["params"] == {"tenant_id": str(seed.both), "patient_ref": str(handle)}
    assert call["headers"]["X-Internal-Api-Key"] == "secretaria-key-AAA"


async def test_history_needs_a_clinic_token(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, payload={})
    account_token, _ = await _account(client, sessionmaker, seed)
    calls.clear()
    for headers in ({}, _bearer("nope"), _bearer(account_token)):
        resp = await client.get("/patient-access/consultation-history", headers=headers)
        assert resp.status_code == 401
    assert calls == []


async def test_history_is_403_without_secretaria_and_502_on_upstream_error(pclient, monkeypatch):
    from brain_api.models import Tenant

    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, status_code=500, payload={"detail": "SECRET internals"})
    _, clinics = await _account(client, sessionmaker, seed)

    resp = await client.get(
        "/patient-access/consultation-history", headers=_bearer(clinics[seed.both])
    )
    assert resp.status_code == 502 and "SECRET" not in resp.text

    calls.clear()
    async with sessionmaker() as session, session.begin():
        (await session.get(Tenant, seed.both)).brain_message_enabled = False
    resp = await client.get(
        "/patient-access/consultation-history", headers=_bearer(clinics[seed.both])
    )
    assert resp.status_code == 403 and resp.json()["detail"] == "product_unavailable"
    assert calls == []


async def test_history_503_when_the_mesh_is_unconfigured(pclient):
    client, sessionmaker, seed = pclient
    _, clinics = await _account(client, sessionmaker, seed)
    resp = await client.get(
        "/patient-access/consultation-history", headers=_bearer(clinics[seed.both])
    )
    assert resp.status_code == 503


# --- No PII in the logs -------------------------------------------------------------------


async def test_no_name_email_or_code_in_the_logs(pclient, mail_spy, monkeypatch, caplog):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    _spy_transport(monkeypatch, status_code=500)
    account_token, _ = await _account(client, sessionmaker, seed)

    capture = LogCapture()
    logger = wrap_logger(None, processors=[capture])
    monkeypatch.setattr(patient_router, "logger", logger)
    monkeypatch.setattr(patient_access, "logger", logger)
    monkeypatch.setattr(message_switchboard, "logger", logger)
    with caplog.at_level(logging.DEBUG):
        await _rename(client, account_token, "Nome Secreto")
        await _request_change(client, account_token)
        code = _change_code(mail_spy)
        await _change(client, account_token, code)

    events = {entry["event"] for entry in capture.entries}
    assert "patient_account_name_changed" in events
    assert "patient_account_email_changed" in events
    assert "patient_update_push_refused" in events
    dump = repr(capture.entries)
    app_lines = [r.getMessage() for r in caplog.records if r.name.startswith("brain_api")]
    for secret in ("Nome Secreto", _NEW_EMAIL, PATIENT_EMAIL, code):
        assert secret not in dump
        assert all(secret not in line for line in app_lines)
