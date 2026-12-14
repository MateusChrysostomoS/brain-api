"""TASK-124 independent tester - the REAL client of "switch this doctor's agenda record off/on".

Every other tester file uses the spy of `tests/agenda_spy.py` for this call. Here the real
`secretaria_provisioning.set_professional_active` talks to a mocked HTTP transport, so what
brain-api does with every kind of answer of secretarIA (and with silence) is proven: the SPEC says
a revoke or a removal must FAIL CLOSED (nothing may change while the doctor could still be shown
to patients) and that only a plan refusal is a business answer.

No network: `httpx.MockTransport` answers; the mesh settings are set to invented values.
"""

import json
from uuid import uuid4

import httpx
import pytest

from brain_api.config import get_settings
from brain_api.services import secretaria_provisioning as provisioning

pytest_plugins = ["tests.test_tester_world"]

# The autouse `agenda_visibility` fixture replaces the function on the module for every test;
# the real one is captured here, at import time, before any fixture runs.
REAL = provisioning.set_professional_active
REAL_CLIENT = httpx.AsyncClient

TENANT = uuid4()
PROFESSIONAL = uuid4()
OK_BODY = {
    "professional_id": str(PROFESSIONAL),
    "is_active": False,
    "was_active": True,
    "changed": True,
}


@pytest.fixture
def mesh(monkeypatch):
    """A configured mesh whose upstream answers what the test says; records what was asked."""
    settings = get_settings()
    monkeypatch.setattr(settings, "SECRETARIA_BASE_URL", "http://secretaria.invalid")
    monkeypatch.setattr(settings, "SECRETARIA_API_KEY", "client-test-key")

    class Mesh:
        requests: list[httpx.Request] = []
        answer = None  # httpx.Response | Exception | callable

        def __init__(self):
            self.requests = []

        def respond(self, answer):
            self.answer = answer

    state = Mesh()

    def handler(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        answer = state.answer
        if isinstance(answer, Exception):
            raise answer
        return answer

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return REAL_CLIENT(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", factory)
    return state


def reply(status: int, body=None, *, text: str | None = None) -> httpx.Response:
    if text is not None:
        return httpx.Response(status, content=text.encode())
    return httpx.Response(status, json=body)


async def ask(*, active=False, only_if=False):
    return await REAL(TENANT, PROFESSIONAL, active=active, only_if_unconfigured_invitee=only_if)


async def test_an_unconfigured_mesh_is_unavailable_never_a_silent_ok(monkeypatch):
    settings = get_settings()
    for base, key in (("", "k"), ("http://secretaria.invalid", ""), ("", "")):
        monkeypatch.setattr(settings, "SECRETARIA_BASE_URL", base)
        monkeypatch.setattr(settings, "SECRETARIA_API_KEY", key)
        result = await ask()
        assert result.outcome == provisioning.ACTIVE_UNAVAILABLE, (base, key)


async def test_the_request_names_the_clinic_the_record_and_both_flags(mesh):
    mesh.respond(reply(200, OK_BODY))
    result = await ask(active=False, only_if=True)
    assert result.outcome == provisioning.ACTIVE_OK
    assert (result.was_active, result.is_active, result.changed) == (True, False, True)
    (request,) = mesh.requests
    assert request.method == "PUT"
    assert request.url.path == f"/internal/tenants/{TENANT}/professionals/{PROFESSIONAL}/active"
    assert json.loads(request.content) == {"active": False, "only_if_unconfigured_invitee": True}
    assert request.headers["X-Internal-Api-Key"] == "client-test-key"
    # and for the switch-ON call the flags are carried the same way
    mesh.respond(reply(200, {**OK_BODY, "is_active": True, "was_active": False}))
    again = await ask(active=True)
    assert again.outcome == provisioning.ACTIVE_OK and again.is_active is True
    assert json.loads(mesh.requests[-1].content) == {
        "active": True,
        "only_if_unconfigured_invitee": False,
    }


@pytest.mark.parametrize(
    "answer",
    [
        reply(404, {"detail": "Not Found"}),  # a secretarIA older than this brain-api: no route
        reply(404, text="<html>nope</html>"),
        reply(404, {}),
        reply(401, {"detail": "Invalid internal API key."}),
        reply(403, {"detail": "Internal API not configured."}),
        reply(403, {"detail": "something_else"}),
        reply(409, {"detail": "something_else"}),
        reply(422, {"detail": []}),
        reply(500, {"detail": "boom"}),
        reply(502, text="bad gateway"),
        reply(503, {"detail": "capacity_gate_unavailable"}),
    ],
    ids=lambda r: f"HTTP {r.status_code}",
)
async def test_every_failure_that_is_not_a_clean_answer_is_unavailable(mesh, answer):
    mesh.respond(answer)
    result = await ask()
    assert result.outcome == provisioning.ACTIVE_UNAVAILABLE


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.ConnectTimeout("slower"),
        httpx.RemoteProtocolError("garbage"),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_a_network_failure_is_unavailable(mesh, error):
    mesh.respond(error)
    assert (await ask()).outcome == provisioning.ACTIVE_UNAVAILABLE


@pytest.mark.parametrize(
    "body",
    [
        None,
        [],
        "ok",
        {},
        {"was_active": True, "is_active": False},  # one flag missing
        {"was_active": "yes", "is_active": False, "changed": True},  # not a boolean
        {"was_active": 1, "is_active": 0, "changed": 1},  # integers are not booleans
        {"was_active": None, "is_active": False, "changed": True},
    ],
    ids=repr,
)
async def test_a_200_whose_body_cannot_be_read_is_unavailable(mesh, body):
    mesh.respond(reply(200, body))
    assert (await ask()).outcome == provisioning.ACTIVE_UNAVAILABLE


async def test_a_200_that_is_not_json_is_unavailable(mesh):
    mesh.respond(reply(200, text="all good"))
    assert (await ask()).outcome == provisioning.ACTIVE_UNAVAILABLE


async def test_unknown_professional_is_the_only_not_found(mesh):
    mesh.respond(reply(404, {"detail": "Unknown professional"}))
    result = await ask()
    assert result.outcome == provisioning.ACTIVE_NOT_FOUND


@pytest.mark.parametrize("status", [403, 409])
@pytest.mark.parametrize("code", ["multi_professional_not_entitled", "professional_limit_reached"])
async def test_only_the_two_plan_refusals_are_a_refusal(mesh, status, code):
    mesh.respond(reply(status, {"detail": code}))
    result = await ask(active=True)
    assert result.outcome == provisioning.ACTIVE_REFUSED
    assert result.refusal == code


@pytest.mark.parametrize(
    "active, only_if, body",
    [
        # asked to hide the doctor, the answer says he is still shown
        (False, False, {"was_active": True, "is_active": True, "changed": False}),
        (False, False, {"was_active": True, "is_active": True, "changed": True}),
        # asked to show him again, the answer says he is still hidden
        (True, False, {"was_active": False, "is_active": False, "changed": False}),
        (True, True, {"was_active": True, "is_active": False, "changed": True}),
    ],
    ids=[
        "off asked, still on",
        "off asked, flags lie",
        "on asked, still off",
        "on asked, went off",
    ],
)
async def test_a_well_formed_200_that_says_the_opposite_of_what_was_asked_is_unavailable(
    mesh, active, only_if, body
):
    """Revoking or removing on the word of an answer that says the doctor is STILL shown would leave
    him offered to patients: the very thing failing closed exists to prevent."""
    mesh.respond(reply(200, {"professional_id": str(PROFESSIONAL), **body}))
    assert (await ask(active=active, only_if=only_if)).outcome == provisioning.ACTIVE_UNAVAILABLE


async def test_the_guarded_off_may_honestly_say_the_record_stays_on(mesh):
    """With `only_if_unconfigured_invitee` secretarIA leaves a configured record alone and says so:
    that is an answer, not a contradiction (the removal then unlinks the record instead)."""
    mesh.respond(
        reply(
            200,
            {
                "professional_id": str(PROFESSIONAL),
                "was_active": True,
                "is_active": True,
                "changed": False,
            },
        )
    )
    result = await ask(active=False, only_if=True)
    assert result.outcome == provisioning.ACTIVE_OK
    assert (result.was_active, result.is_active, result.changed) == (True, True, False)


async def test_through_the_whole_stack_a_contradicting_answer_stops_a_revoke_and_a_removal(
    world, mesh, monkeypatch
):
    """The real client, the real routes: secretarIA answers 200 "he is still shown" to the
    request to hide him. Nothing may change and the manager sees the 502; a truthful answer goes
    through."""
    monkeypatch.setattr(provisioning, "set_professional_active", REAL)
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Mentira Teste", "mentira.teste@example.com")
    before = await world.snapshot(doctor.user_id)
    still_on = {
        "professional_id": str(doctor.professional_id),
        "was_active": True,
        "is_active": True,
        "changed": False,
    }
    mesh.respond(reply(200, still_on))

    for response in (
        await world.revoke(clinic.headers, doctor.user_id),
        await world.remove(clinic.headers, doctor.user_id),
    ):
        assert response.status_code == 502, response.text
        assert response.json()["detail"] == "secretaria_unavailable"
    assert await world.snapshot(doctor.user_id) == before
    assert [json.loads(r.content)["active"] for r in mesh.requests] == [False, False]

    mesh.respond(reply(200, {**still_on, "is_active": False, "changed": True}))
    revoked = await world.revoke(clinic.headers, doctor.user_id)
    assert revoked.status_code == 200 and revoked.json()["access_status"] == "revoked"
    assert (await world.user(doctor.user_id)).professional_hidden_at is not None


async def test_the_response_body_and_the_key_never_reach_the_logs(mesh, capsys):
    mesh.respond(reply(500, {"detail": "secret-internal-detail-xyz"}))
    await ask()
    out = capsys.readouterr()
    assert "secret-internal-detail-xyz" not in out.out + out.err
    assert "client-test-key" not in out.out + out.err
