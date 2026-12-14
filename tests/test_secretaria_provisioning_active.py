"""`secretaria_provisioning.set_professional_active` — the call that hides a doctor's agenda record
from patients (or shows it again) when access is revoked, given back or removed (TASK-124).

The point of the function is the DISTINCTION it makes: "secretarIA could not be reached" (the
caller fails closed: nothing changes) is not "the plan refused" (a business outcome). Fake httpx,
no network.
"""

from uuid import uuid4

import httpx
import pytest
from structlog.testing import capture_logs

from brain_api.services import secretaria_provisioning

# Imported at module load, BEFORE the autouse `agenda_visibility` fixture swaps the module's
# attribute for a spy: this is the real function.
from brain_api.services.secretaria_provisioning import (
    ACTIVE_NOT_FOUND,
    ACTIVE_OK,
    ACTIVE_REFUSED,
    ACTIVE_UNAVAILABLE,
    set_professional_active as real_set_professional_active,
)
from tests.test_onboarding_endpoints import _FakeResponse, _install_fake_provisioning_httpx


async def _call(**kwargs):
    return await real_set_professional_active(uuid4(), uuid4(), **{"active": False, **kwargs})


async def test_the_unconfigured_mesh_is_unavailable_and_never_touches_the_network(monkeypatch):
    from types import SimpleNamespace

    unconfigured = SimpleNamespace(
        SECRETARIA_BASE_URL="", SECRETARIA_API_KEY="", SECRETARIA_TIMEOUT_SECONDS=10.0
    )
    monkeypatch.setattr(secretaria_provisioning, "get_settings", lambda: unconfigured)

    def _boom(*args, **kwargs):  # pragma: no cover - proves no network call is attempted
        raise AssertionError("must not attempt a network call when unconfigured")

    monkeypatch.setattr(secretaria_provisioning.httpx, "AsyncClient", _boom)

    result = await _call()

    assert result.outcome == ACTIVE_UNAVAILABLE


async def test_an_unreachable_secretaria_is_unavailable(monkeypatch):
    _install_fake_provisioning_httpx(monkeypatch, exc=httpx.ConnectError("boom"))

    assert (await _call()).outcome == ACTIVE_UNAVAILABLE


@pytest.mark.parametrize(
    ("active", "body"),
    [
        (False, {"was_active": True, "is_active": False, "changed": True}),
        (False, {"was_active": False, "is_active": False, "changed": False}),
        (True, {"was_active": False, "is_active": True, "changed": True}),
        (True, {"was_active": True, "is_active": True, "changed": False}),
    ],
)
async def test_ok_carries_the_flags_of_the_answer(monkeypatch, active, body):
    professional_id = uuid4()
    _install_fake_provisioning_httpx(
        monkeypatch, response=_FakeResponse(200, {"professional_id": str(professional_id), **body})
    )

    result = await real_set_professional_active(uuid4(), professional_id, active=active)

    assert result.outcome == ACTIVE_OK
    assert (result.was_active, result.is_active, result.changed) == (
        body["was_active"],
        body["is_active"],
        body["changed"],
    )
    assert result.refusal is None


async def test_the_body_and_the_route_are_the_contract(monkeypatch):
    captured = _install_fake_provisioning_httpx(
        monkeypatch,
        response=_FakeResponse(
            200, {"professional_id": "p", "is_active": False, "was_active": True, "changed": True}
        ),
    )
    tenant_id, professional_id = uuid4(), uuid4()

    await real_set_professional_active(
        tenant_id, professional_id, active=False, only_if_unconfigured_invitee=True
    )

    assert captured["method"] == "PUT"
    assert (
        captured["path"] == f"/internal/tenants/{tenant_id}/professionals/{professional_id}/active"
    )
    assert captured["headers"]["X-Internal-Api-Key"] == "match-key"
    assert captured["json"] == {"active": False, "only_if_unconfigured_invitee": True}

    await real_set_professional_active(tenant_id, professional_id, active=True)

    assert captured["json"] == {"active": True, "only_if_unconfigured_invitee": False}


async def test_an_unknown_professional_is_not_found(monkeypatch):
    _install_fake_provisioning_httpx(
        monkeypatch, response=_FakeResponse(404, {"detail": "Unknown professional"})
    )

    assert (await _call()).outcome == ACTIVE_NOT_FOUND


@pytest.mark.parametrize("body", [{"detail": "Not Found"}, {"detail": "Unknown tenant"}, {}, None])
async def test_a_404_that_is_not_the_unknown_professional_answer_is_an_outage(monkeypatch, body):
    """A secretarIA that does not have the route yet (brain-api deployed first, or secretarIA rolled
    back) answers FastAPI's `Not Found`. That is NOT "this record is not the clinic's": reading it
    so would let a revoke or a removal through while the doctor can still be booked."""
    _install_fake_provisioning_httpx(monkeypatch, response=_FakeResponse(404, body))

    assert (await _call()).outcome == ACTIVE_UNAVAILABLE


@pytest.mark.parametrize(
    ("status", "code"),
    [(403, "multi_professional_not_entitled"), (409, "professional_limit_reached")],
)
async def test_a_plan_refusal_is_a_business_outcome_not_an_outage(monkeypatch, status, code):
    _install_fake_provisioning_httpx(monkeypatch, response=_FakeResponse(status, {"detail": code}))

    result = await _call(active=True)

    assert result.outcome == ACTIVE_REFUSED
    assert result.refusal == code


@pytest.mark.parametrize(
    "response",
    [
        _FakeResponse(503, {"detail": "entitlements_unavailable"}),
        _FakeResponse(500, {"detail": "boom"}),
        _FakeResponse(401, {"detail": "key mismatch"}),
        _FakeResponse(403, {"detail": "internal key not configured"}),
        _FakeResponse(409, {"detail": "something else entirely"}),
        _FakeResponse(409, None),
        _FakeResponse(422, {"detail": []}),
    ],
)
async def test_everything_else_is_unavailable_so_the_caller_fails_closed(monkeypatch, response):
    _install_fake_provisioning_httpx(monkeypatch, response=response)

    result = await _call(active=True)

    assert result.outcome == ACTIVE_UNAVAILABLE
    assert result.refusal is None


@pytest.mark.parametrize(
    "body",
    [None, [], {}, {"is_active": "yes", "was_active": True, "changed": True}, {"is_active": True}],
)
async def test_a_200_the_caller_cannot_read_is_unavailable(monkeypatch, body):
    _install_fake_provisioning_httpx(monkeypatch, response=_FakeResponse(200, body))

    assert (await _call()).outcome == ACTIVE_UNAVAILABLE


@pytest.mark.parametrize(
    ("active", "only_if_unconfigured_invitee", "body"),
    [
        # Asked to hide him, the answer says he is still shown: he would stay offered to patients.
        (False, False, {"was_active": True, "is_active": True, "changed": False}),
        (False, False, {"was_active": True, "is_active": True, "changed": True}),
        # Asked to show him, the answer says he is still hidden.
        (True, False, {"was_active": False, "is_active": False, "changed": False}),
        (True, True, {"was_active": False, "is_active": False, "changed": False}),
    ],
)
async def test_a_200_that_contradicts_the_request_is_unavailable(
    monkeypatch, active, only_if_unconfigured_invitee, body
):
    """Review R2: a well-formed 200 that says the record is in the OPPOSITE state of the one asked
    for must not be read as a success. The caller fails closed (502, nothing recorded) instead of
    confirming a revoke or a removal while the doctor is still offered to patients."""
    _install_fake_provisioning_httpx(
        monkeypatch, response=_FakeResponse(200, {"professional_id": "p", **body})
    )

    result = await real_set_professional_active(
        uuid4(),
        uuid4(),
        active=active,
        only_if_unconfigured_invitee=only_if_unconfigured_invitee,
    )

    assert result.outcome == ACTIVE_UNAVAILABLE


async def test_the_guarded_off_may_answer_that_the_record_stays_active(monkeypatch):
    """`only_if_unconfigured_invitee` leaves a configured doctor untouched and says so
    (`is_active` true, `changed` false). That is a real answer, not a contradiction: the caller
    reads "still active" and decides (a removal then detaches the link instead)."""
    _install_fake_provisioning_httpx(
        monkeypatch,
        response=_FakeResponse(
            200, {"professional_id": "p", "was_active": True, "is_active": True, "changed": False}
        ),
    )

    result = await real_set_professional_active(
        uuid4(), uuid4(), active=False, only_if_unconfigured_invitee=True
    )

    assert result.outcome == ACTIVE_OK
    assert (result.was_active, result.is_active, result.changed) == (True, True, False)


async def test_a_refusal_with_an_html_body_is_unavailable(monkeypatch):
    response = _FakeResponse(409, {})

    def invalid_json():
        raise ValueError("HTML response")

    monkeypatch.setattr(response, "json", invalid_json)
    _install_fake_provisioning_httpx(monkeypatch, response=response)

    assert (await _call(active=True)).outcome == ACTIVE_UNAVAILABLE


async def test_no_log_carries_what_the_upstream_said_nor_a_name(monkeypatch):
    leaked = "Dra. Nome Sintetico <nome@clinica.example>"
    _install_fake_provisioning_httpx(monkeypatch, response=_FakeResponse(500, {"detail": leaked}))
    tenant_id, professional_id = uuid4(), uuid4()

    with capture_logs() as logs:
        await real_set_professional_active(tenant_id, professional_id, active=False)

    assert logs, "a failed call must leave a trace"
    assert "Nome Sintetico" not in repr(logs)
    assert "nome@clinica.example" not in repr(logs)
    assert all(
        set(entry)
        <= {"event", "log_level", "tenant_id", "professional_id", "upstream_status", "path"}
        for entry in logs
    )
