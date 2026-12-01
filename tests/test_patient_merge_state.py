"""TASK-107: the visit stays a visit until secretarIA says the merge is done.

What each group here exists to catch:

- **`merge` on `/pending/status` is additive.** `state` keeps its four values (the published
  Portal reads only `state`, and a fifth value would make it stop completing). `merge` is
  `null` and costs NO upstream call unless the visit is verified AND the clinic already had
  another identity for the address (`superseded_by`).
- **The upstream answer is mapped, never forwarded.** A secretarIA without the route (404/405/
  422) or an unset mesh means "no opinion" (`null`, the Portal completes as it always did); a
  broken hop means "wait" — it must never decide that the merge is over.
- **The merge is requested at VERIFICATION, not only at the browser's `complete`**, so it does
  not depend on the tab staying open; `complete` only adds `browser_completed`.
- **`complete` returns every clinic of the account** (the Portal reads `clinics` since 108).
"""

import httpx
import pytest

from tests.test_patient_access import (
    PATIENT_EMAIL,
    _bearer,
    _configure_mesh,
    _peek_code,
    _seed_identity,
)
from tests.test_patient_pending_session import _claim, _identity_call, _open

_MERGE = "/internal/brain-message/visits/merge"
_MERGE_STATE = "/internal/brain-message/visits/merge-state"
_OPEN = "/internal/brain-message/open"


class _Reply:
    """Just enough of `httpx.Response` for the switchboard."""

    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no body")
        return self._payload


def _mesh(monkeypatch, *, state=None, merge=None, events=None):
    """Spy on the secretarIA hops; `state` answers `merge-state`, `merge` answers `merge`.

    Each is either a `_Reply` or an exception INSTANCE to raise. Every other request (the
    test client's own, the OTP e-mail) goes through untouched. The greeting `open` is answered
    too, but kept out of `calls`.
    """
    _configure_mesh(monkeypatch)
    calls: list[dict] = []
    real_request = httpx.AsyncClient.request
    answers = {
        _MERGE: merge if merge is not None else _Reply(202, {"status": "queued"}),
        _MERGE_STATE: state if state is not None else _Reply(200, {"state": "none"}),
        # The greeting a new visit asks for in the background; answered so it does not time out.
        _OPEN: _Reply(202, {"status": "queued"}),
    }

    async def _fake(self, method, url, *, headers=None, json=None, params=None, **kw):
        if "secretaria:8000" not in str(self.base_url) or str(url) not in answers:
            return await real_request(
                self, method, url, headers=headers, json=json, params=params, **kw
            )
        answer = answers[str(url)]
        if str(url) == _OPEN:
            return answer
        calls.append(
            {
                "url": str(url),
                "method": method,
                "headers": dict(headers or {}),
                "json": json,
                "read_timeout": self.timeout.read,
            }
        )
        if events is not None:
            events.append(str(url))
        if isinstance(answer, BaseException):
            raise answer
        return answer

    monkeypatch.setattr(httpx.AsyncClient, "request", _fake)
    return calls


def _only(calls, url):
    return [c for c in calls if c["url"] == url]


async def _verified_visit(client, sessionmaker, seed, monkeypatch, *, twin):
    """A visit whose code the service leg accepted. Returns `(handle, twin_ref, bearer)`."""
    from brain_api.services import secretaria_provisioning

    async def queued(to, template, variables):
        return True

    monkeypatch.setattr(secretaria_provisioning, "send_notification_email", queued)
    twin_ref = await _seed_identity(sessionmaker, seed.both, PATIENT_EMAIL) if twin else None
    opened = (await _open(client, sessionmaker, seed.both)).json()
    handle = opened["patient_ref"]
    assert (await _claim(client, monkeypatch, seed.both, handle)).status_code == 200
    asked = await _identity_call(client, monkeypatch, "pending-otp/request", seed.both, handle)
    assert asked.status_code == 200
    code = await _peek_code(sessionmaker, None, PATIENT_EMAIL)
    verified = await _identity_call(
        client, monkeypatch, "pending-otp/verify", seed.both, handle, code=code
    )
    assert verified.status_code == 200, verified.text
    return handle, (str(twin_ref) if twin_ref else None), _bearer(opened["pending_token"])


async def _status(client, headers):
    resp = await client.get("/patient-access/pending/status", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


# --- 1) `merge` is null, and silent upstream, unless there is something to wait for --------


async def test_merge_is_null_and_asks_nobody_before_the_visit_is_verified(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, state=_Reply(200, {"state": "merging"}))
    opened = (await _open(client, sessionmaker, seed.both)).json()
    headers = _bearer(opened["pending_token"])
    assert await _status(client, headers) == {"state": "pending_unclaimed", "merge": None}

    handle = opened["patient_ref"]
    assert (await _claim(client, monkeypatch, seed.both, handle)).status_code == 200
    assert await _status(client, headers) == {"state": "pending_claimed", "merge": None}

    from brain_api.services import secretaria_provisioning

    async def queued(to, template, variables):
        return True

    monkeypatch.setattr(secretaria_provisioning, "send_notification_email", queued)
    asked = await _identity_call(client, monkeypatch, "pending-otp/request", seed.both, handle)
    assert asked.status_code == 200
    assert await _status(client, headers) == {"state": "otp_sent", "merge": None}
    assert _only(calls, _MERGE_STATE) == []


async def test_merge_is_null_when_the_visit_became_the_account_in_place(pclient, monkeypatch):
    """No twin => no `superseded_by` => nothing to merge, and secretarIA is not asked."""
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, state=_Reply(200, {"state": "merging"}))
    _, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=False)
    assert await _status(client, headers) == {"state": "verified", "merge": None}
    assert _only(calls, _MERGE_STATE) == []


# --- 2) The upstream answer, mapped ------------------------------------------------------


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_Reply(200, {"state": "none"}), None),
        (_Reply(200, {"state": "waiting"}), "waiting"),
        (_Reply(200, {"state": "merging"}), "merging"),
        (_Reply(200, {"state": "merged"}), "merged"),
        (_Reply(200, {"state": "something-new"}), None),
        (_Reply(200, {"nope": 1}), None),
        (_Reply(200, ["not", "a", "dict"]), None),
        (_Reply(200, None), None),  # 200 with a body that is not JSON
        # A secretarIA that has not got the route yet: the Portal completes as it always did.
        (_Reply(404, {"detail": "Not Found"}), None),
        (_Reply(405, {"detail": "Method Not Allowed"}), None),
        (_Reply(422, {"detail": "bad"}), None),
        # Anything else says nothing about the merge, so keep waiting.
        (_Reply(500, {"detail": "boom"}), "waiting"),
        (_Reply(502, None), "waiting"),
        (_Reply(503, None), "waiting"),
        (_Reply(401, {"detail": "key"}), "waiting"),
        (_Reply(403, {"detail": "key"}), "waiting"),
        (httpx.ReadTimeout("slow"), "waiting"),
        (httpx.ConnectError("down"), "waiting"),
        (httpx.InvalidURL("typo"), "waiting"),
    ],
    ids=lambda v: str(getattr(v, "status_code", None) or type(v).__name__),
)
async def test_each_secretaria_answer_becomes_the_right_merge(
    pclient, monkeypatch, reply, expected
):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch, state=reply)
    _, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    # `state` is untouched by whatever `merge` turned out to be.
    assert await _status(client, headers) == {"state": "verified", "merge": expected}


async def test_an_unset_mesh_means_no_opinion_and_no_call(pclient, monkeypatch):
    from brain_api.config import get_settings

    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, state=_Reply(200, {"state": "merging"}))
    _, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    before = len(_only(calls, _MERGE_STATE))
    monkeypatch.setattr(get_settings(), "SECRETARIA_API_KEY", "")
    assert await _status(client, headers) == {"state": "verified", "merge": None}
    assert len(_only(calls, _MERGE_STATE)) == before


async def test_the_state_question_carries_the_three_ids_the_key_and_a_short_timeout(
    pclient, monkeypatch
):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, state=_Reply(200, {"state": "waiting"}))
    handle, twin_ref, headers = await _verified_visit(
        client, sessionmaker, seed, monkeypatch, twin=True
    )
    await _status(client, headers)

    asked = _only(calls, _MERGE_STATE)
    assert len(asked) == 1
    assert asked[0]["method"] == "POST"
    assert asked[0]["json"] == {
        "tenant_id": str(seed.both),
        "visit_external_id": handle,
        "into_external_id": twin_ref,
    }
    assert asked[0]["headers"] == {"X-Internal-Api-Key": "secretaria-key-AAA"}
    assert asked[0]["read_timeout"] == 3.0


async def test_every_poll_asks_again(pclient, monkeypatch):
    """No caching: the answer changes while the Portal waits."""
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, state=_Reply(200, {"state": "waiting"}))
    _, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    for _ in range(3):
        await _status(client, headers)
    assert len(_only(calls, _MERGE_STATE)) == 3


async def test_the_connection_is_released_before_the_hop_to_secretaria(pclient, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    client, sessionmaker, seed = pclient
    events: list[str] = []
    _mesh(monkeypatch, state=_Reply(200, {"state": "waiting"}), events=events)
    _, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)

    real_close = AsyncSession.close

    async def _close(self):
        events.append("close")
        return await real_close(self)

    monkeypatch.setattr(AsyncSession, "close", _close)
    events.clear()
    await _status(client, headers)
    assert _MERGE_STATE in events
    assert "close" in events[: events.index(_MERGE_STATE)]


@pytest.mark.parametrize(
    "reply",
    [_Reply(500, None), httpx.ReadTimeout("slow"), _Reply(200, {"state": "merging"})],
    ids=["500", "timeout", "merging"],
)
async def test_the_state_question_logs_no_address_and_no_handle(pclient, monkeypatch, reply):
    from brain_api.services import message_switchboard

    client, sessionmaker, seed = pclient
    _mesh(monkeypatch, state=reply)
    handle, twin_ref, headers = await _verified_visit(
        client, sessionmaker, seed, monkeypatch, twin=True
    )
    logged: list[tuple] = []

    def _record(*args: object, **kwargs: object) -> None:
        logged.append((args, kwargs))

    for level in ("debug", "info", "warning", "error"):
        monkeypatch.setattr(message_switchboard.logger, level, _record, raising=False)

    await _status(client, headers)
    assert PATIENT_EMAIL not in repr(logged)
    assert handle not in repr(logged) and twin_ref not in repr(logged)
    if not isinstance(reply, _Reply) or reply.status_code != 200:
        assert any("merge_state" in repr(c) for c in logged), "non-vacuous: it did log"


# --- 3) The merge is requested when the code is verified ---------------------------------


async def test_verifying_a_visit_with_a_twin_asks_secretaria_to_merge(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    handle, twin_ref, _ = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)

    merges = _only(calls, _MERGE)
    assert len(merges) == 1
    # Exactly the body of the old fire-and-forget: no `browser_completed` key at all.
    assert merges[0]["json"] == {
        "tenant_id": str(seed.both),
        "visit_external_id": handle,
        "into_external_id": twin_ref,
    }
    assert merges[0]["headers"] == {"X-Internal-Api-Key": "secretaria-key-AAA"}


async def test_verifying_a_first_time_visit_merges_nothing(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=False)
    assert _only(calls, _MERGE) == []


async def test_retrying_the_verify_of_an_already_verified_visit_does_not_ask_again(
    pclient, monkeypatch
):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    handle, _, _ = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    again = await _identity_call(
        client, monkeypatch, "pending-otp/verify", seed.both, handle, code="000000"
    )
    assert again.status_code == 200
    assert len(_only(calls, _MERGE)) == 1


async def test_a_wrong_code_asks_for_no_merge(pclient, monkeypatch):
    from brain_api.services import secretaria_provisioning

    async def queued(to, template, variables):
        return True

    monkeypatch.setattr(secretaria_provisioning, "send_notification_email", queued)
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    await _seed_identity(sessionmaker, seed.both, PATIENT_EMAIL)
    opened = (await _open(client, sessionmaker, seed.both)).json()
    handle = opened["patient_ref"]
    await _claim(client, monkeypatch, seed.both, handle)
    await _identity_call(client, monkeypatch, "pending-otp/request", seed.both, handle)
    wrong = await _identity_call(
        client, monkeypatch, "pending-otp/verify", seed.both, handle, code="000000"
    )
    assert wrong.status_code == 400
    assert _only(calls, _MERGE) == []


@pytest.mark.parametrize(
    "refusal",
    [_Reply(404, {"detail": "nope"}), _Reply(500, None), httpx.ConnectError("down")],
    ids=["404", "500", "network"],
)
async def test_a_failed_merge_request_never_breaks_the_verification(pclient, monkeypatch, refusal):
    """`_verified_visit` itself asserts the verify answered 200 — that is the whole test."""
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, merge=refusal)
    _, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    assert len(_only(calls, _MERGE)) == 1
    assert (await _status(client, headers))["state"] == "verified"


# --- 4) `complete` tells secretarIA the browser has already switched ------------------------


async def test_complete_asks_again_telling_that_the_browser_switched(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    handle, twin_ref, headers = await _verified_visit(
        client, sessionmaker, seed, monkeypatch, twin=True
    )
    done = await client.post("/patient-access/pending/complete", headers=headers)
    assert done.status_code == 200, done.text

    merges = _only(calls, _MERGE)
    assert len(merges) == 2
    base = {
        "tenant_id": str(seed.both),
        "visit_external_id": handle,
        "into_external_id": twin_ref,
    }
    assert merges[0]["json"] == base  # from the verification
    assert merges[1]["json"] == {**base, "browser_completed": True}  # from the complete


async def test_complete_without_a_twin_still_merges_nothing(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    _, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=False)
    done = await client.post("/patient-access/pending/complete", headers=headers)
    assert done.status_code == 200
    assert _only(calls, _MERGE) == []


async def test_the_complete_body_is_unchanged_by_the_new_flag(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch)
    _, twin_ref, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    body = (await client.post("/patient-access/pending/complete", headers=headers)).json()
    assert "merge" not in body and "browser_completed" not in body
    assert body["patient_ref"] == twin_ref


async def test_merge_visit_body_has_the_flag_only_when_asked(monkeypatch):
    from uuid import uuid4

    from brain_api.services.message_switchboard import merge_visit

    calls = _mesh(monkeypatch)
    tenant = uuid4()
    assert await merge_visit(tenant_id=tenant, visit_ref="v", into_ref="a") == "queued"
    assert (
        await merge_visit(tenant_id=tenant, visit_ref="v", into_ref="a", browser_completed=True)
        == "queued"
    )
    plain, flagged = _only(calls, _MERGE)
    assert plain["json"] == {
        "tenant_id": str(tenant),
        "visit_external_id": "v",
        "into_external_id": "a",
    }
    assert flagged["json"] == {**plain["json"], "browser_completed": True}


# --- 5) The Portal reads `clinics` of the complete (contract for TASK-108) -----------------


async def test_complete_returns_every_clinic_of_the_account_with_its_own_token(
    pclient, monkeypatch
):
    """An account that already has clinic A completes a visit at clinic B."""
    from brain_api.models import Tenant
    from brain_api.services.portal import patient_access

    client, sessionmaker, seed = pclient
    _mesh(monkeypatch)
    async with sessionmaker() as session:
        account = await patient_access._ensure_account(session, PATIENT_EMAIL)
        clinic_a = await session.get(Tenant, seed.only_secretaria)
        ref_a = (await patient_access.add_clinic(session, account, clinic_a)).id

    handle, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=False)
    done = await client.post("/patient-access/pending/complete", headers=headers)
    assert done.status_code == 200, done.text
    body = done.json()

    # The top level is the clinic of the complete (B), as the Portal reads it today.
    assert body["tenant_id"] == str(seed.both)
    assert body["patient_ref"] == handle
    assert body["access_token"]

    by_tenant = {c["tenant_id"]: c for c in body["clinics"]}
    assert set(by_tenant) == {str(seed.only_secretaria), str(seed.both)}
    assert by_tenant[str(seed.only_secretaria)]["patient_ref"] == str(ref_a)
    assert by_tenant[str(seed.both)]["patient_ref"] == handle
    for clinic in body["clinics"]:
        assert clinic["access_token"]
        assert isinstance(clinic["expires_in"], int) and clinic["expires_in"] > 0
        assert clinic["tenant_id"] and clinic["patient_ref"]
