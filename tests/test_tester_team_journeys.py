"""TASK-124 independent tester - the journeys of removing, revoking and re-inviting a person.

Written from the SPEC (sections 2, 8.2, 8.3, 9, 11-13), not from the implementation. Every test is a
walk over HTTP of what a clinic manager and the person themselves would do; the secretarIA call
that switches an agenda record off/on is the spy of `tests/agenda_spy.py`.

Plain language of what is protected here:
  * a manager can take someone's access away (and give it back) or remove them with the trash;
  * an invitation nobody answered is cancelled with the same removal;
  * all of it is about THAT clinic only: a doctor with a personal account in two clinics keeps
    entering the other one;
  * a removed row stays as a tombstone, but vanishes from every list and frees the e-mail;
  * a revoked or removed doctor is never offered to patients - and if secretarIA cannot be asked,
    NOTHING changes (502 `secretaria_unavailable`).
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from brain_api.api.deps import Principal
from brain_api.core.security import hash_password
from brain_api.models import User
from brain_api.services import team as team_service
from tests.test_tester_world import (
    ALREADY_OFF,
    NOT_FOUND,
    PERSON_PASSWORD,
    REFUSED,
    STILL_ON,
    SWITCHED_OFF,
    UNAVAILABLE,
    Enrolled,
    bearer,
)

pytest_plugins = ["tests.test_tester_world"]


def removed_email(user_id) -> str:
    return f"removed-{user_id}@example.com"


# ---------------------------------------------------------------------------------------------
# J1 - an invited doctor who never entered
# ---------------------------------------------------------------------------------------------
async def test_j1_cancel_an_invitation_that_created_the_agenda_record_then_invite_again(world):
    clinic = await world.clinic()
    email = "marina.teste@example.com"
    body = await world.invited(clinic.headers, "Dra. Marina Teste", email)
    first = body["member"]
    assert first["has_entered"] is False
    assert first["access_status"] == "pending_first_access"
    old_temp = world.temp_password(email)
    professional_id = first["professional_id"]
    assert professional_id, "a doctor invitation creates the agenda record"

    # she is listed, as a pending invitation (not a team member)
    team = await world.team(clinic.headers)
    assert team[first["user_id"]]["has_entered"] is False

    # the manager cancels the invitation with the trash
    response = await world.remove(clinic.headers, first["user_id"])
    assert response.status_code == 204, response.text
    assert response.content == b""

    # the record this invitation created is switched off (once, for this clinic and this record)
    assert world.agenda_calls() == [world.call(clinic.id, professional_id, False)]
    # gone from the list; the owner is the only one left
    assert first["user_id"] not in await world.team(clinic.headers)
    # the row stays as a tombstone: same person, same agenda link, identity freed
    row = await world.user(first["user_id"])
    assert row.removed_at is not None
    assert row.access_revoked_at is not None
    assert row.email == removed_email(first["user_id"])
    assert row.account_id is None
    assert str(row.professional_id) == professional_id
    assert row.professional_hidden_at is None
    # the e-mailed temporary password is dead, on both ways in
    for path in ("/auth/account/login", "/auth/token"):
        dead = await world.c.post(path, json={"email": email, "password": old_temp})
        assert dead.status_code == 401, (path, dead.text)

    # invited again: a NEW row, a NEW temporary password
    again = await world.invited(clinic.headers, "Dra. Marina Teste", email)
    second = again["member"]
    assert second["user_id"] != first["user_id"]
    assert second["has_entered"] is False
    new_temp = world.temp_password(email)
    assert new_temp != old_temp
    assert len(world.mail.of("staff_temporary_password")) == 2
    # the old one still does not work, the new one opens the first-access path
    old_try = await world.c.post("/auth/account/login", json={"email": email, "password": old_temp})
    assert old_try.status_code == 401
    legacy = await world.c.post("/auth/token", json={"email": email, "password": new_temp})
    assert legacy.status_code == 200 and legacy.json()["requires_password_change"] is True

    done = await world.first_access(email)
    assert [m["status"] for m in done["memberships"]] == ["active"]
    assert done["memberships"][0]["user_id"] == second["user_id"]
    # and now she is a real team member, listed and entered
    team = await world.team(clinic.headers)
    assert team[second["user_id"]]["has_entered"] is True
    assert team[second["user_id"]]["access_status"] == "active"
    assert first["user_id"] not in team
    # she can enter the clinic with the password she created
    headers = await world.clinic_headers(email, second["user_id"])
    assert (await world.c.get("/doctor/team", headers=headers)).status_code == 403
    # (a plain doctor may not read the team - but the token is accepted, i.e. not a 401)


async def test_j1_cancel_when_the_agenda_record_already_existed_leaves_it_alone(world):
    clinic = await world.clinic()
    email = "caio.teste@example.com"
    existing = "6b0f3f0e-0000-4000-8000-00000000a001"
    world.create_queue = [{"professional_id": existing, "created": False}]
    body = await world.invited(clinic.headers, "Dr. Caio Teste", email)
    member = body["member"]
    assert member["professional_id"] == existing

    response = await world.remove(clinic.headers, member["user_id"])
    assert response.status_code == 204
    # the record was somebody's before the invitation: not switched off ...
    assert world.agenda_calls() == []
    # ... and the tombstone no longer points at it
    row = await world.user(member["user_id"])
    assert row.removed_at is not None
    assert row.professional_id is None
    assert row.professional_created_by_invite is False
    assert member["user_id"] not in await world.team(clinic.headers)

    # inviting the same address again links the SAME record again (it is not "already linked")
    world.create_queue = [{"professional_id": existing, "created": False}]
    again = await world.invited(clinic.headers, "Dr. Caio Teste", email)
    assert again["member"]["professional_id"] == existing
    assert again["member"]["user_id"] != member["user_id"]
    await world.first_access(email)
    team = await world.team(clinic.headers)
    assert team[again["member"]["user_id"]]["access_status"] == "active"


@pytest.mark.parametrize(
    "answer, record_kept_on_tombstone",
    [(SWITCHED_OFF, True), (STILL_ON, False)],
    ids=["unconfigured shell is switched off", "someone's record is left on and unlinked"],
)
async def test_j1_cancel_an_old_invitation_with_no_memory_only_touches_an_unconfigured_shell(
    world, answer, record_kept_on_tombstone
):
    clinic = await world.clinic()
    email = "lara.teste@example.com"
    member = (await world.invited(clinic.headers, "Dra. Lara Teste", email))["member"]
    # a row written before the column existed: nobody remembers who created the record
    row = await world.user(member["user_id"])
    row.professional_created_by_invite = None
    await world.db.commit()
    world.spy.result = answer

    response = await world.remove(clinic.headers, member["user_id"])
    assert response.status_code == 204, response.text
    # asked to switch it off ONLY IF it is an unconfigured invitee shell
    assert world.agenda_calls() == [world.call(clinic.id, member["professional_id"], False, True)]
    row = await world.user(member["user_id"])
    assert row.removed_at is not None
    assert (row.professional_id is not None) is record_kept_on_tombstone


async def test_j1_control_two_pending_invitations_are_usable_through_the_one_first_access(world):
    """Control of the next test, nothing cancelled: a person invited to two clinics who has entered
    neither logs in with the ONE temporary password (clinic A's e-mail), creates her password and
    then accepts clinic B's invitation (the e-mailed link)."""
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    email = "duda.teste@example.com"
    in_a = (await world.invited(a.headers, "Dra. Duda Teste", email))["member"]
    in_b = (await world.invited(b.headers, "Dra. Duda Teste", email))["member"]
    assert len(world.mail.of("staff_temporary_password")) == 1  # B only got the invitation link
    assert len(world.mail.of("staff_membership_invite")) == 1

    await world.first_access(email)
    memberships = await world.accept(email)
    assert {m["tenant_id"]: m["status"] for m in memberships} == {
        str(a.id): "active",
        str(b.id): "active",
    }
    assert (await world.team(a.headers))[in_a["user_id"]]["has_entered"] is True
    assert (await world.team(b.headers))[in_b["user_id"]]["has_entered"] is True


# DEFECT: SPEC 8.2 "Efeitos de qualquer revogacao/remocao: ... nunca toca a conta pessoal nem as
# outras clinicas" - cancelling clinic A's invitation strands clinic B's invitation. B's pending
# membership can only be accepted by a personal account that already created its password, and the
# only way to create it is the first access that lives on A's (now removed) row. After the
# cancellation the account still carries the temporary password (B's row keeps it alive), but
# `/auth/account/login` finds no row waiting for first access and answers 401 "Credenciais
# invalidas" to the CORRECT password; `/invites/accept` refuses an account that never got a
# password. Before the cancellation the same person got in (see the control test above).
#
# Integrator ruling (TASK-124): NOT fixed in this task. The same hole already existed when the
# clinic REVOKES that invitation, and a fix changes how the identity core recognises a first
# access (login, setup token, password change) - a separate, reviewed change. Kept as a STRICT
# expected failure: it stays visible and turns the suite red the day somebody fixes it, so the
# marker gets removed then. Recovery for the person: "forgot my password" (test below).
@pytest.mark.xfail(
    strict=True,
    reason="D1 known limit (tester-brain-api.md): cancelling one of two pending invitations of a "
    "new person strands the other; recovery = forgot password",
)
async def test_j1_cancelling_one_of_two_pending_invitations_does_not_strand_the_other(world):
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    email = "duda2.teste@example.com"
    in_a = (await world.invited(a.headers, "Dra. Duda Teste", email))["member"]
    in_b = (await world.invited(b.headers, "Dra. Duda Teste", email))["member"]
    temp = world.temp_password(email)

    assert (await world.remove(a.headers, in_a["user_id"])).status_code == 204

    login = await world.c.post("/auth/account/login", json={"email": email, "password": temp})
    assert login.status_code == 200, (
        "B's invitation is still pending and needs this temporary password, but the person cannot "
        f"use it any more: {login.status_code} {login.text}"
    )
    await world.first_access(email)
    memberships = await world.accept(email)
    assert {m["tenant_id"]: m["status"] for m in memberships} == {str(b.id): "active"}
    assert (await world.team(b.headers))[in_b["user_id"]]["has_entered"] is True


async def test_j1_the_stranded_person_gets_out_through_forgot_password_the_only_way_left(world):
    """Not a defect by itself - it records the ONLY recovery of the situation of the DEFECT test
    above (clinic A cancelled, clinic B still waiting): re-inviting from A does not help (it is a
    membership invitation, which a never-activated account cannot accept), but the account's own
    "forgot my password" flow gives the person a password, after which B's link works."""
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    email = "duda4.teste@example.com"
    in_a = (await world.invited(a.headers, "Dra. Duda Teste", email))["member"]
    in_b = (await world.invited(b.headers, "Dra. Duda Teste", email))["member"]
    link = world.invite_token(email)
    assert (await world.remove(a.headers, in_a["user_id"])).status_code == 204

    asked = await world.c.post("/auth/password-reset/request", json={"email": email})
    assert asked.status_code == 200
    code = world.mail.of("password_reset_code")[-1][2]["code"]
    verified = await world.c.post(
        "/auth/password-reset/verify-code", json={"email": email, "code": code}
    )
    assert verified.status_code == 200
    done = await world.c.post(
        "/auth/password-reset/confirm",
        json={"token": verified.json()["reset_token"], "new_password": PERSON_PASSWORD},
    )
    assert done.status_code == 200

    login = await world.account_login(email)
    assert login.status_code == 200, login.text
    proof = bearer(login.json()["account_token"])
    accepted = await world.c.post(
        "/auth/account/invites/accept", headers=proof, json={"token": link}
    )
    assert accepted.status_code == 200, accepted.text
    assert {m["tenant_id"]: m["status"] for m in accepted.json()}[str(b.id)] == "active"
    assert (await world.team(b.headers))[in_b["user_id"]]["has_entered"] is True


async def test_j1_cancelling_the_last_pending_invitation_kills_the_temporary_password(world):
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    email = "duda3.teste@example.com"
    in_a = (await world.invited(a.headers, "Dra. Duda Teste", email))["member"]
    in_b = (await world.invited(b.headers, "Dra. Duda Teste", email))["member"]
    temp = world.temp_password(email)
    account_id = (await world.user(in_a["user_id"])).account_id

    assert (await world.remove(a.headers, in_a["user_id"])).status_code == 204
    assert (await world.account(account_id)).temporary_password_expires_at is not None
    assert (await world.remove(b.headers, in_b["user_id"])).status_code == 204

    dead = await world.c.post("/auth/account/login", json={"email": email, "password": temp})
    assert dead.status_code == 401
    account = await world.account(account_id)
    assert account is not None, "the account itself is never deleted"
    assert account.requires_password_change is True
    # nobody holds a row on it any more: it is an empty shell, ready for a new first access
    again = (await world.invited(a.headers, "Dra. Duda Teste", email))["member"]
    assert (await world.user(again["user_id"])).account_id == account_id
    await world.first_access(email)


async def test_j1_the_old_single_clinic_login_also_lets_a_reinvited_person_in(world):
    """The first access of a person invited again after a cancellation also works through the
    legacy login form (`/auth/token`, used by clients that know one clinic only)."""
    clinic = await world.clinic()
    email = "legado2.teste@example.com"
    first = (await world.invited(clinic.headers, "Dr. Legado Dois", email))["member"]
    assert (await world.remove(clinic.headers, first["user_id"])).status_code == 204
    again = (await world.invited(clinic.headers, "Dr. Legado Dois", email))["member"]

    login = await world.c.post(
        "/auth/token", json={"email": email, "password": world.temp_password(email)}
    )
    assert login.status_code == 200, login.text
    assert login.json()["requires_password_change"] is True
    setup = bearer(login.json()["access_token"])
    done = await world.c.post(
        "/auth/first-access/complete", headers=setup, json={"new_password": PERSON_PASSWORD}
    )
    assert done.status_code == 200, done.text
    team = await world.team(clinic.headers)
    assert team[again["user_id"]]["has_entered"] is True and first["user_id"] not in team


async def test_j1_a_setup_session_opened_before_the_cancellation_cannot_finish_first_access(world):
    clinic = await world.clinic()
    email = "nina.teste@example.com"
    member = (await world.invited(clinic.headers, "Dra. Nina Teste", email))["member"]
    login = await world.c.post(
        "/auth/account/login", json={"email": email, "password": world.temp_password(email)}
    )
    assert login.status_code == 200 and login.json()["requires_password_change"] is True
    setup = bearer(login.json()["access_token"])

    assert (await world.remove(clinic.headers, member["user_id"])).status_code == 204

    for path in ("/auth/account/first-access/complete", "/auth/first-access/complete"):
        late = await world.c.post(path, headers=setup, json={"new_password": PERSON_PASSWORD})
        assert late.status_code == 401, (path, late.text)
    # nothing was created: she cannot log in with the password she tried to set
    nope = await world.c.post(
        "/auth/account/login", json={"email": email, "password": PERSON_PASSWORD}
    )
    assert nope.status_code == 401


async def test_j1_cancel_a_membership_invitation_of_a_person_who_has_an_account(world):
    """The invitee already has a personal account (entered in clinic A): the invitation of clinic B
    is a pending membership with its own e-mailed link. Cancelling it removes that link, leaves the
    account (password, clinic A) alone, and the same person can be invited again and accept."""
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    email = "otavio.teste@example.com"
    in_a = await world.enroll(a, "Dr. Otavio Teste", email)
    before = await world.account_snapshot((await world.user(in_a.user_id)).account_id)

    pending = (await world.invited(b.headers, "Dr. Otavio Teste", email))["member"]
    assert pending["has_entered"] is False and pending["access_status"] == "pending_first_access"
    old_link = world.invite_token(email)
    assert (await world.remove(b.headers, pending["user_id"])).status_code == 204

    row = await world.user(pending["user_id"])
    assert row.removed_at is not None and row.membership_pending is True
    assert row.email == removed_email(pending["user_id"])
    # the e-mailed link is dead
    proof = await world.account_headers(email)
    stale = await world.c.post(
        "/auth/account/invites/accept", headers=proof, json={"token": old_link}
    )
    assert stale.status_code == 404, stale.text
    # his account is untouched and still has clinic A only
    after = await world.account_snapshot((await world.user(in_a.user_id)).account_id)
    assert after == before
    login = await world.account_login(email)
    assert [m["tenant_id"] for m in login.json()["memberships"]] == [str(a.id)]

    # invited again: the new link works, and he is in B
    again = (await world.invited(b.headers, "Dr. Otavio Teste", email))["member"]
    assert again["user_id"] != pending["user_id"]
    memberships = await world.accept(email)
    assert {m["tenant_id"]: m["status"] for m in memberships} == {
        str(a.id): "active",
        str(b.id): "active",
    }
    assert (await world.team(b.headers))[again["user_id"]]["has_entered"] is True


# ---------------------------------------------------------------------------------------------
# J2 - a doctor who entered: revoke and restore
# ---------------------------------------------------------------------------------------------
async def test_j2_revoke_hides_the_agenda_record_and_restore_shows_it_again(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Paulo Teste", "paulo.teste@example.com")
    headers = await world.clinic_headers(doctor.email, doctor.user_id)
    assert (await world.c.get("/doctor/onboarding", headers=headers)).status_code != 401

    revoked = await world.revoke(clinic.headers, doctor.user_id)
    assert revoked.status_code == 200, revoked.text
    member = revoked.json()
    assert member["access_status"] == "revoked" and member["has_entered"] is True
    assert world.agenda_calls() == [world.call(clinic.id, doctor.professional_id, False)]
    row = await world.user(doctor.user_id)
    assert row.access_revoked_at is not None and row.removed_at is None
    assert row.professional_hidden_at is not None  # this revocation is what hid the record
    # still listed (a revoked person is part of the team), with his e-mail and record
    team = await world.team(clinic.headers)
    assert team[str(doctor.user_id)]["access_status"] == "revoked"
    # he cannot act any more with the session he had, nor select the clinic again
    assert (await world.c.get("/doctor/onboarding", headers=headers)).status_code == 401
    proof = await world.account_headers(doctor.email)
    refused = await world.c.post(
        "/auth/account/select", headers=proof, json={"user_id": str(doctor.user_id)}
    )
    assert refused.status_code == 403 and refused.json()["detail"] == "membership_revoked"

    restored = await world.restore(clinic.headers, doctor.user_id, member["access_version"])
    assert restored.status_code == 200, restored.text
    assert restored.json()["access_status"] == "active"
    assert restored.json()["professional_reactivation"] is None
    assert world.agenda_calls()[1:] == [world.call(clinic.id, doctor.professional_id, True)]
    row = await world.user(doctor.user_id)
    assert row.access_revoked_at is None and row.professional_hidden_at is None
    again = await world.clinic_headers(doctor.email, doctor.user_id)
    assert (await world.c.get("/doctor/onboarding", headers=again)).status_code != 401


@pytest.mark.parametrize(
    "answer, expected",
    [(REFUSED, "refused"), (UNAVAILABLE, "unavailable")],
    ids=["plan has no seat", "secretarIA unreachable"],
)
async def test_j2_restore_gives_the_access_back_even_when_the_agenda_record_stays_off(
    world, answer, expected
):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dra. Rita Teste", "rita.teste@example.com")
    member = (await world.revoke(clinic.headers, doctor.user_id)).json()
    world.spy.queue = [answer]  # the answer to the switch-ON call that restore makes

    restored = await world.restore(clinic.headers, doctor.user_id, member["access_version"])
    assert restored.status_code == 200, restored.text
    body = restored.json()
    assert body["access_status"] == "active"
    assert body["professional_reactivation"] == expected
    # the access is back in every case: the person gets in
    headers = await world.clinic_headers(doctor.email, doctor.user_id)
    assert (await world.c.get("/doctor/onboarding", headers=headers)).status_code != 401
    row = await world.user(doctor.user_id)
    assert row.access_revoked_at is None
    # "unavailable" keeps the mark so a later attempt knows what to switch on; "refused" clears it
    assert (row.professional_hidden_at is not None) is (expected == "unavailable")
    # the plain team list never carries the one-off answer
    assert (await world.team(clinic.headers))[str(doctor.user_id)][
        "professional_reactivation"
    ] is None


async def test_j2_restore_does_not_switch_on_a_record_the_clinic_had_already_turned_off(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Sergio Teste", "sergio.teste@example.com")
    world.spy.queue = [ALREADY_OFF]  # the clinic had hidden him by choice before the revoke
    member = (await world.revoke(clinic.headers, doctor.user_id)).json()
    assert (await world.user(doctor.user_id)).professional_hidden_at is None

    restored = await world.restore(clinic.headers, doctor.user_id, member["access_version"])
    assert restored.status_code == 200
    assert restored.json()["professional_reactivation"] is None
    assert len(world.agenda_calls()) == 1, (
        "restore must not call secretarIA for a record it never hid"
    )


async def test_j2_restore_when_the_clinic_switched_the_record_on_meanwhile_is_not_an_error(world):
    """The revocation hid the record; before the access came back the clinic switched the record on
    again through the Hub API (a choice SPEC 13 accepts). Giving the access back then finds the
    record already on: nothing to report, and the mark is spent."""
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Religado Teste", "religado.teste@example.com")
    revoked = await world.revoke(clinic.headers, doctor.user_id)
    assert (await world.user(doctor.user_id)).professional_hidden_at is not None
    world.spy.result = STILL_ON

    restored = await world.restore(clinic.headers, doctor.user_id, revoked.json()["access_version"])
    assert restored.status_code == 200, restored.text
    assert restored.json()["access_status"] == "active"
    assert restored.json()["professional_reactivation"] is None
    assert (await world.user(doctor.user_id)).professional_hidden_at is None


async def test_j2_a_restore_that_could_not_switch_the_record_on_can_be_asked_again(world):
    """secretarIA was out of reach when the access came back: the access is back, the record is
    still off and the mark is kept - repeating the very same request switches it on."""
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Repete Teste", "repete.teste@example.com")
    revoked = await world.revoke(clinic.headers, doctor.user_id)
    version = revoked.json()["access_version"]
    world.spy.queue = [UNAVAILABLE]

    first = await world.restore(clinic.headers, doctor.user_id, version)
    assert first.status_code == 200 and first.json()["professional_reactivation"] == "unavailable"
    assert (await world.user(doctor.user_id)).professional_hidden_at is not None

    second = await world.restore(clinic.headers, doctor.user_id, version)
    assert second.status_code == 200, second.text
    assert second.json()["professional_reactivation"] is None
    assert second.json()["access_status"] == "active"
    assert (await world.user(doctor.user_id)).professional_hidden_at is None
    assert [c[2] for c in world.agenda_calls()] == [False, True, True]


async def test_j2_revoking_twice_and_restoring_twice_is_harmless(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dra. Tania Teste", "tania.teste@example.com")
    first = (await world.revoke(clinic.headers, doctor.user_id)).json()
    second = await world.revoke(clinic.headers, doctor.user_id)
    assert second.status_code == 200
    assert second.json()["access_version"] == first["access_version"]
    assert len(world.agenda_calls()) == 1  # not asked again

    one = await world.restore(clinic.headers, doctor.user_id, first["access_version"])
    two = await world.restore(clinic.headers, doctor.user_id, first["access_version"])
    assert one.status_code == 200 and two.status_code == 200
    assert two.json()["access_status"] == "active"
    assert two.json()["access_version"] == one.json()["access_version"]
    assert [call[2] for call in world.agenda_calls()] == [False, True]  # off once, on once


async def test_j2_restore_with_a_stale_version_is_refused_and_changes_nothing(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Ulisses Teste", "ulisses.teste@example.com")
    member = (await world.revoke(clinic.headers, doctor.user_id)).json()
    before = await world.snapshot(doctor.user_id)

    stale = await world.restore(clinic.headers, doctor.user_id, member["access_version"] - 1)
    assert stale.status_code == 409 and stale.json()["detail"] == "team_member_changed"
    assert await world.snapshot(doctor.user_id) == before
    assert len(world.agenda_calls()) == 1


async def test_j2_a_removed_person_cannot_be_revoked_restored_or_changed(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Vitor Teste", "vitor.teste@example.com")
    assert (await world.remove(clinic.headers, doctor.user_id)).status_code == 204
    calls = len(world.agenda_calls())
    for method, path, body in (
        ("POST", f"/doctor/team/{doctor.user_id}/revoke", None),
        ("POST", f"/doctor/team/{doctor.user_id}/restore", {"expected_version": 0}),
        ("PATCH", f"/doctor/team/{doctor.user_id}/management", {"is_manager": True}),
        ("POST", f"/doctor/team/{doctor.user_id}/first-access/resend", None),
    ):
        response = await world.c.request(method, path, headers=clinic.headers, json=body)
        assert response.status_code == 404, (path, response.text)
    assert len(world.agenda_calls()) == calls


# ---------------------------------------------------------------------------------------------
# J3 - one personal account, two clinics
# ---------------------------------------------------------------------------------------------
DOUBLE_EMAIL = "caio.duplo@example.com"


async def doctor_in_two_clinics(world):
    """Clinic A and clinic B, and ONE person (one personal account, one password) who is a doctor
    in both, each with its own agenda record. He entered A first and accepted B's invitation."""
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    in_a = await world.enroll(a, "Dr. Caio Duplo", DOUBLE_EMAIL)
    pending = (await world.invited(b.headers, "Dr. Caio Duplo", DOUBLE_EMAIL))["member"]
    await world.accept(DOUBLE_EMAIL)
    in_b = Enrolled(
        UUID(pending["user_id"]), UUID(pending["professional_id"]), DOUBLE_EMAIL, PERSON_PASSWORD
    )
    assert in_a.professional_id != in_b.professional_id
    assert (await world.user(in_a.user_id)).account_id == (
        await world.user(in_b.user_id)
    ).account_id
    return a, b, in_a, in_b


async def test_j3_revoking_in_clinic_a_leaves_clinic_b_and_the_account_untouched(world):
    a, b, in_a, in_b = await doctor_in_two_clinics(world)
    account_id = (await world.user(in_a.user_id)).account_id
    session_a = await world.clinic_headers(DOUBLE_EMAIL, in_a.user_id)
    session_b = await world.clinic_headers(DOUBLE_EMAIL, in_b.user_id)
    b_before = await world.snapshot(in_b.user_id)
    account_before = await world.account_snapshot(account_id)

    revoked = await world.revoke(a.headers, in_a.user_id)
    assert revoked.status_code == 200, revoked.text

    # secretarIA heard about clinic A and A's record only
    assert world.agenda_calls() == [world.call(a.id, in_a.professional_id, False)]
    # nothing of B or of the personal account moved
    assert await world.snapshot(in_b.user_id) == b_before
    assert await world.account_snapshot(account_id) == account_before
    # the session of A is dead, the one of B is alive
    assert (await world.c.get("/doctor/onboarding", headers=session_a)).status_code == 401
    assert (await world.c.get("/doctor/onboarding", headers=session_b)).status_code != 401
    # at the next login he still gets in, sees both clinics, A as revoked
    login = await world.account_login(DOUBLE_EMAIL)
    assert login.status_code == 200, login.text
    assert {m["tenant_id"]: m["status"] for m in login.json()["memberships"]} == {
        str(a.id): "revoked",
        str(b.id): "active",
    }
    proof = bearer(login.json()["account_token"])
    ok = await world.c.post(
        "/auth/account/select", headers=proof, json={"user_id": str(in_b.user_id)}
    )
    assert ok.status_code == 200 and ok.json()["tenant_id"] == str(b.id)
    no = await world.c.post(
        "/auth/account/select", headers=proof, json={"user_id": str(in_a.user_id)}
    )
    assert no.status_code == 403 and no.json()["detail"] == "membership_revoked"
    # each clinic's own team screen
    assert (await world.team(b.headers))[str(in_b.user_id)]["access_status"] == "active"
    assert (await world.team(a.headers))[str(in_a.user_id)]["access_status"] == "revoked"


async def test_j3_removing_in_clinic_a_leaves_clinic_b_and_the_account_untouched(world):
    a, b, in_a, in_b = await doctor_in_two_clinics(world)
    account_id = (await world.user(in_a.user_id)).account_id
    b_before = await world.snapshot(in_b.user_id)
    account_before = await world.account_snapshot(account_id)
    session_b = await world.clinic_headers(DOUBLE_EMAIL, in_b.user_id)

    removed = await world.remove(a.headers, in_a.user_id)
    assert removed.status_code == 204, removed.text

    assert world.agenda_calls() == [world.call(a.id, in_a.professional_id, False)]
    assert await world.snapshot(in_b.user_id) == b_before
    # the personal account is exactly as it was: same password hash, same generation, same flags
    assert await world.account_snapshot(account_id) == account_before
    assert (await world.c.get("/doctor/onboarding", headers=session_b)).status_code != 401
    # the tombstone is no longer his clinic: only B is listed, A cannot be selected
    login = await world.account_login(DOUBLE_EMAIL)
    assert login.status_code == 200
    assert [m["tenant_id"] for m in login.json()["memberships"]] == [str(b.id)]
    proof = bearer(login.json()["account_token"])
    gone = await world.c.post(
        "/auth/account/select", headers=proof, json={"user_id": str(in_a.user_id)}
    )
    assert gone.status_code == 404 and gone.json()["detail"] == "membership_not_found"
    assert str(in_a.user_id) not in await world.team(a.headers)
    assert (await world.team(b.headers))[str(in_b.user_id)]["access_status"] == "active"


async def test_j3_invited_again_to_clinic_a_he_accepts_and_is_back_in_a(world):
    a, b, in_a, in_b = await doctor_in_two_clinics(world)
    assert (await world.remove(a.headers, in_a.user_id)).status_code == 204
    mails_before = len(world.mail.of("staff_membership_invite"))

    again = (await world.invited(a.headers, "Dr. Caio Duplo", DOUBLE_EMAIL))["member"]
    # an account that already has a password gets the usual membership invitation, not a password
    assert again["user_id"] != str(in_a.user_id)
    assert again["has_entered"] is False
    assert len(world.mail.of("staff_membership_invite")) == mails_before + 1
    # only his very first invitation (clinic A, a brand-new address) ever carried a password
    assert len(world.mail.of("staff_temporary_password")) == 1

    memberships = await world.accept(DOUBLE_EMAIL)
    assert {m["tenant_id"]: m["status"] for m in memberships} == {
        str(a.id): "active",
        str(b.id): "active",
    }
    headers = await world.clinic_headers(DOUBLE_EMAIL, again["user_id"])
    assert (await world.c.get("/doctor/onboarding", headers=headers)).status_code != 401
    team = await world.team(a.headers)
    assert team[again["user_id"]]["has_entered"] is True
    assert str(in_a.user_id) not in team  # the old row stays a tombstone


async def test_j3_the_remembered_clinic_is_forgotten_when_that_clinic_removes_him(world):
    a, b, in_a, in_b = await doctor_in_two_clinics(world)
    proof = await world.account_headers(DOUBLE_EMAIL)
    prefer = await world.c.put(
        "/auth/account/preference", headers=proof, json={"user_id": str(in_a.user_id)}
    )
    assert prefer.status_code == 204
    assert (await world.account_login(DOUBLE_EMAIL)).json()["preferred_user_id"] == str(
        in_a.user_id
    )

    assert (await world.remove(a.headers, in_a.user_id)).status_code == 204

    login = await world.account_login(DOUBLE_EMAIL)
    assert login.status_code == 200
    body = login.json()
    assert body["preferred_user_id"] is None
    assert body["selection_state"] == "selection_required"
    assert body["clinical_session"] is None
    assert [m["tenant_id"] for m in body["memberships"]] == [str(b.id)]


async def test_j3_removed_from_the_only_clinic_he_logs_in_to_an_empty_list(world):
    clinic = await world.clinic()
    email = "solo.teste@example.com"
    doctor = await world.enroll(clinic, "Dr. Solo Teste", email)
    refresh = (await world.login_with_refresh(email, PERSON_PASSWORD))["refresh_token"]
    assert await world.live_tokens(doctor.user_id) == 1

    assert (await world.remove(clinic.headers, doctor.user_id)).status_code == 204
    assert await world.live_tokens(doctor.user_id) == 0

    login = await world.account_login(email)
    assert login.status_code == 200, login.text
    body = login.json()
    assert body["memberships"] == []
    assert body["selection_state"] == "selection_required"
    assert body["clinical_session"] is None
    # nothing in the answer reveals that a row ever existed
    for secret in (str(doctor.user_id), clinic.name, "removed-", "example.com/removed"):
        assert secret not in login.text
    proof = bearer(body["account_token"])
    listed = await world.c.get("/auth/account/memberships", headers=proof)
    assert listed.status_code == 200 and listed.json() == []
    nope = await world.c.post(
        "/auth/account/select", headers=proof, json={"user_id": str(doctor.user_id)}
    )
    assert nope.status_code == 404

    # the old way in (one clinic, e-mail + password) simply says "invalid credentials"
    legacy = await world.c.post("/auth/token", json={"email": email, "password": PERSON_PASSWORD})
    assert legacy.status_code == 401 and legacy.json()["detail"] == "Credenciais inválidas"
    # the spent refresh token does not work any more
    world.c.cookies.clear()
    spent = await world.c.post("/auth/refresh", json={"refresh_token": refresh})
    assert spent.status_code == 401


async def test_j3_the_tombstone_address_is_not_a_login_and_never_a_server_error(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dra. Fantasma Teste", "fantasma.teste@example.com")
    assert (await world.remove(clinic.headers, doctor.user_id)).status_code == 204
    ghost = removed_email(doctor.user_id)
    for password in (PERSON_PASSWORD, "!removed", "removed", ""):
        for path in ("/auth/token", "/auth/account/login"):
            response = await world.c.post(path, json={"email": ghost, "password": password})
            assert response.status_code in (401, 422), (path, password, response.text)
    # nor can the tombstone be asked for a password reset code that reaches anybody
    asked = await world.c.post("/auth/password-reset/request", json={"email": ghost})
    assert asked.status_code < 500
    assert [m for m in world.mail.calls if m[0] == ghost] == []


# ---------------------------------------------------------------------------------------------
# J4 - protections
# ---------------------------------------------------------------------------------------------
async def test_j4_the_owner_cannot_be_removed_or_revoked_not_even_by_another_manager(world):
    clinic = await world.clinic()
    manager = await world.enroll(clinic, "Gestora Teste", "gestora.teste@example.com", "manager")
    headers = await world.clinic_headers(manager.email, manager.user_id)
    before = await world.snapshot(clinic.owner.id)

    for response in (
        await world.remove(headers, clinic.owner.id),
        await world.revoke(headers, clinic.owner.id),
    ):
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == "clinic_owner_protected"
    assert await world.snapshot(clinic.owner.id) == before
    assert world.agenda_calls() == []


async def test_j4_nobody_removes_themselves(world):
    clinic = await world.clinic()
    manager = await world.enroll(clinic, "Gestora Teste", "gestora2.teste@example.com", "manager")
    headers = await world.clinic_headers(manager.email, manager.user_id)
    before = await world.snapshot(manager.user_id)

    response = await world.remove(headers, manager.user_id)
    assert response.status_code == 409 and response.json()["detail"] == "cannot_remove_self"
    assert await world.snapshot(manager.user_id) == before

    # the owner is protected twice over; either refusal is correct (SPEC names both codes)
    owner = await world.remove(clinic.headers, clinic.owner.id)
    assert owner.status_code == 409
    assert owner.json()["detail"] in ("clinic_owner_protected", "cannot_remove_self")
    assert (await world.user(clinic.owner.id)).removed_at is None


async def test_j4_the_last_working_manager_cannot_step_down_by_revoking_themselves(world):
    """Reachable over HTTP only for REVOKE (removing yourself is `cannot_remove_self` first)."""
    clinic = await world.clinic()
    manager = await world.enroll(clinic, "Gestora Teste", "gestora3.teste@example.com", "manager")
    headers = await world.clinic_headers(manager.email, manager.user_id)
    # the owner is the clinic's other manager - unless he never finished his own first access
    owner = await world.user(clinic.owner.id)
    owner.requires_password_change = True
    owner.temporary_password_expires_at = datetime.now(UTC) + timedelta(hours=1)
    await world.db.commit()
    before = await world.snapshot(manager.user_id)

    refused = await world.revoke(headers, manager.user_id)
    assert refused.status_code == 409 and refused.json()["detail"] == "last_manager_protected"
    assert await world.snapshot(manager.user_id) == before

    owner.requires_password_change = False
    owner.temporary_password_expires_at = None
    await world.db.commit()
    allowed = await world.revoke(headers, manager.user_id)
    assert allowed.status_code == 200 and allowed.json()["access_status"] == "revoked"


async def test_j4_remove_refuses_the_last_working_manager_at_the_service_level(world):
    """HTTP cannot reach it: whoever calls is a working manager and counts as "another one"; a
    caller that does NOT count (account disabled after the token was minted) shows the guard."""
    clinic = await world.clinic()
    actor = await world.enroll(clinic, "Gestora Um Teste", "gestora.um@example.com", "manager")
    target = await world.enroll(clinic, "Gestora Dois Teste", "gestora.dois@example.com", "manager")
    owner = await world.user(clinic.owner.id)
    owner.requires_password_change = True  # not set up: not a working manager
    actor_row = await world.user(actor.user_id)
    account = await world.account(actor_row.account_id)
    account.disabled_at = datetime.now(UTC)  # not a working manager either
    await world.db.commit()
    principal = Principal(
        user_id=str(actor.user_id),
        tenant_id=clinic.id,
        role="manager",
        is_owner=False,
        is_manager=True,
        credential_version=actor_row.credential_version,
    )
    before = await world.snapshot(target.user_id)

    with pytest.raises(HTTPException) as refused:
        await team_service.remove_member(world.db, principal, target.user_id)
    assert refused.value.status_code == 409 and refused.value.detail == "last_manager_protected"
    assert await world.snapshot(target.user_id) == before
    assert world.agenda_calls() == []

    # control: the same call goes through once the caller counts as another working manager
    account.disabled_at = None
    await world.db.commit()
    await team_service.remove_member(world.db, principal, target.user_id)
    assert (await world.user(target.user_id)).removed_at is not None


async def test_j4_removing_someone_already_removed_is_a_quiet_204_and_asks_secretaria_nothing(
    world,
):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Duplo Teste", "duplo.teste@example.com")
    assert (await world.remove(clinic.headers, doctor.user_id)).status_code == 204
    assert len(world.agenda_calls()) == 1
    after_first = await world.snapshot(doctor.user_id)

    again = await world.remove(clinic.headers, doctor.user_id)
    assert again.status_code == 204 and again.content == b""
    assert len(world.agenda_calls()) == 1
    assert await world.snapshot(doctor.user_id) == after_first


async def test_j4_unknown_and_foreign_ids_are_404_and_change_nothing(world):
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    stranger = await world.enroll(b, "Dr. Forasteiro Teste", "forasteiro.teste@example.com")
    before = await world.snapshot(stranger.user_id)

    for target in (uuid4(), stranger.user_id):
        response = await world.remove(a.headers, target)
        assert response.status_code == 404, (target, response.text)
        assert (await world.revoke(a.headers, target)).status_code == 404
    assert await world.snapshot(stranger.user_id) == before
    assert world.agenda_calls() == []
    assert str(stranger.user_id) in await world.team(b.headers)


async def test_j4_a_secretary_is_removed_without_asking_secretaria_anything(world):
    clinic = await world.clinic()
    email = "secretaria.teste@example.com"
    secretary = await world.enroll(clinic, "Secretaria Teste", email, "secretary")
    session = await world.clinic_headers(email, secretary.user_id)
    assert (await world.c.get("/doctor/team", headers=session)).status_code == 200  # she may read
    listed = await world.c.get("/doctor/secretaries", headers=clinic.headers)
    assert [s["user_id"] for s in listed.json()["items"]] == [str(secretary.user_id)]

    assert (await world.remove(clinic.headers, secretary.user_id)).status_code == 204
    assert world.agenda_calls() == []  # nobody books a receptionist
    assert (await world.c.get("/doctor/team", headers=session)).status_code == 401
    assert str(secretary.user_id) not in await world.team(clinic.headers)
    listed = await world.c.get("/doctor/secretaries", headers=clinic.headers)
    assert listed.json()["items"] == []
    proof = await world.account_login(email)
    assert proof.status_code == 200 and proof.json()["memberships"] == []


async def test_j4_a_legacy_person_without_a_personal_account_is_removed_and_can_be_invited_again(
    world,
):
    clinic = await world.clinic()
    email = "legado.teste@example.com"
    professional_id = uuid4()
    legacy = User(
        tenant_id=clinic.id,
        email=email,
        name="Dr. Legado Teste",
        password_hash=hash_password("LegacyPass9x"),
        role="doctor",
        professional_id=professional_id,
    )
    world.db.add(legacy)
    await world.db.commit()
    assert legacy.account_id is None
    session = await world.legacy_headers(email, "LegacyPass9x")
    assert (await world.c.get("/doctor/onboarding", headers=session)).status_code != 401

    assert (await world.remove(clinic.headers, legacy.id)).status_code == 204
    assert world.agenda_calls() == [world.call(clinic.id, professional_id, False)]
    row = await world.user(legacy.id)
    assert row.removed_at is not None and row.account_id is None
    assert row.email == removed_email(legacy.id) and row.password_hash == "!removed"
    assert await world.live_tokens(legacy.id) == 0
    assert (await world.c.get("/doctor/onboarding", headers=session)).status_code == 401
    dead = await world.c.post("/auth/token", json={"email": email, "password": "LegacyPass9x"})
    assert dead.status_code == 401

    # the address is free: inviting it again is a plain new invitation and he can enter
    again = await world.invited(clinic.headers, "Dr. Legado Teste", email)
    assert again["member"]["user_id"] != str(legacy.id)
    await world.first_access(email)
    assert (await world.team(clinic.headers))[again["member"]["user_id"]]["has_entered"] is True


async def test_j4_removing_a_revoked_person_keeps_the_original_revocation_date(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Revogado Teste", "revogado.teste@example.com")
    assert (await world.revoke(clinic.headers, doctor.user_id)).status_code == 200
    revoked_at = (await world.user(doctor.user_id)).access_revoked_at
    assert revoked_at is not None

    assert (await world.remove(clinic.headers, doctor.user_id)).status_code == 204
    row = await world.user(doctor.user_id)
    assert row.removed_at is not None
    assert row.access_revoked_at == revoked_at
    assert row.professional_hidden_at is None  # nothing left to switch back on
    # the revoked-and-hidden record is switched off again, harmlessly (the call is idempotent)
    assert [c[2] for c in world.agenda_calls()] == [False, False]


async def test_j4_a_removed_manager_loses_every_session_at_once(world):
    clinic = await world.clinic()
    email = "gestora4.teste@example.com"
    manager = await world.enroll(clinic, "Gestora Teste", email, "manager")
    tokens = await world.login_with_refresh(email, PERSON_PASSWORD)
    session = bearer(tokens["access_token"])
    assert (await world.c.get("/doctor/team", headers=session)).status_code == 200

    assert (await world.remove(clinic.headers, manager.user_id)).status_code == 204
    assert (await world.c.get("/doctor/team", headers=session)).status_code == 401
    world.c.cookies.clear()
    refreshed = await world.c.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 401
    assert (await world.c.post("/doctor/team/invites", headers=session, json={})).status_code == 401


# ---------------------------------------------------------------------------------------------
# J5 - fail closed: nothing changes when secretarIA cannot be asked
# ---------------------------------------------------------------------------------------------
async def run(world, operation, headers, user_id):
    if operation == "revoke":
        return await world.revoke(headers, user_id)
    return await world.remove(headers, user_id)


@pytest.mark.parametrize("operation", ["revoke", "remove"])
@pytest.mark.parametrize("answer", [UNAVAILABLE, REFUSED], ids=["unavailable", "refused"])
async def test_j5_when_secretaria_cannot_switch_the_record_off_nothing_changes(
    world, operation, answer
):
    clinic = await world.clinic()
    email = "falha.teste@example.com"
    doctor = await world.enroll(clinic, "Dr. Falha Teste", email)
    await world.login_with_refresh(email, PERSON_PASSWORD)  # a live refresh token to protect
    session = await world.clinic_headers(email, doctor.user_id)
    before = await world.snapshot(doctor.user_id)
    assert before["live_refresh_tokens"] == 1
    world.spy.queue = [answer]

    response = await run(world, operation, clinic.headers, doctor.user_id)
    assert response.status_code == 502, response.text
    assert response.json()["detail"] == "secretaria_unavailable"
    assert world.agenda_calls() == [world.call(clinic.id, doctor.professional_id, False)]
    assert await world.snapshot(doctor.user_id) == before
    team = await world.team(clinic.headers)
    assert team[str(doctor.user_id)]["access_status"] == "active"
    assert (await world.c.get("/doctor/onboarding", headers=session)).status_code != 401

    # secretarIA is back: the very same request now works (it can simply be repeated)
    retry = await run(world, operation, clinic.headers, doctor.user_id)
    assert retry.status_code == (200 if operation == "revoke" else 204), retry.text
    assert len(world.agenda_calls()) == 2


@pytest.mark.parametrize("operation", ["revoke", "remove"])
@pytest.mark.parametrize("answer", [UNAVAILABLE, REFUSED], ids=["unavailable", "refused"])
async def test_j5_same_for_an_invitation_nobody_answered(world, operation, answer):
    clinic = await world.clinic()
    email = "falha2.teste@example.com"
    member = (await world.invited(clinic.headers, "Dr. Falha Dois", email))["member"]
    before = await world.snapshot(member["user_id"])
    world.spy.queue = [answer]

    response = await run(world, operation, clinic.headers, member["user_id"])
    assert response.status_code == 502 and response.json()["detail"] == "secretaria_unavailable"
    assert await world.snapshot(member["user_id"]) == before
    # the e-mailed first access still works: the invitation is exactly as it was
    await world.first_access(email)
    assert (await world.team(clinic.headers))[member["user_id"]]["has_entered"] is True


@pytest.mark.parametrize("answer", [UNAVAILABLE, REFUSED], ids=["unavailable", "refused"])
async def test_j5_cancelling_a_membership_invitation_fails_closed_too(world, answer):
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    email = "falha3.teste@example.com"
    await world.enroll(a, "Dr. Falha Tres", email)
    pending = (await world.invited(b.headers, "Dr. Falha Tres", email))["member"]
    before = await world.snapshot(pending["user_id"])
    assert len(before["invites"]) == 1
    world.spy.queue = [answer]

    response = await world.remove(b.headers, pending["user_id"])
    assert response.status_code == 502
    assert await world.snapshot(pending["user_id"]) == before
    # the invitation link still works
    memberships = await world.accept(email)
    assert {m["tenant_id"]: m["status"] for m in memberships} == {
        str(a.id): "active",
        str(b.id): "active",
    }


async def test_j5_a_record_secretaria_does_not_know_does_not_block_revoking_or_removing(world):
    clinic = await world.clinic()
    first = await world.enroll(clinic, "Dr. Orfao Um", "orfao1.teste@example.com")
    second = await world.enroll(clinic, "Dr. Orfao Dois", "orfao2.teste@example.com")
    world.spy.queue = [NOT_FOUND, NOT_FOUND]

    revoked = await world.revoke(clinic.headers, first.user_id)
    assert revoked.status_code == 200 and revoked.json()["access_status"] == "revoked"
    # this call switched nothing off, so there is nothing for "give the access back" to switch on
    assert (await world.user(first.user_id)).professional_hidden_at is None
    restored = await world.restore(clinic.headers, first.user_id, revoked.json()["access_version"])
    assert restored.status_code == 200 and restored.json()["professional_reactivation"] is None
    assert len(world.agenda_calls()) == 1

    assert (await world.remove(clinic.headers, second.user_id)).status_code == 204
    assert (await world.user(second.user_id)).removed_at is not None


# ---------------------------------------------------------------------------------------------
# J6 - who may do it
# ---------------------------------------------------------------------------------------------
async def test_j6_secretaries_and_plain_doctors_cannot_remove_revoke_restore_or_invite(world):
    clinic = await world.clinic()
    target = await world.enroll(clinic, "Dr. Alvo Teste", "alvo.teste@example.com")
    secretary = await world.enroll(
        clinic, "Secretaria Teste", "secretaria2.teste@example.com", "secretary"
    )
    plain = await world.enroll(clinic, "Dr. Comum Teste", "comum.teste@example.com")
    before = await world.snapshot(target.user_id)
    attempts = (
        ("DELETE", f"/doctor/team/{target.user_id}", None),
        ("POST", f"/doctor/team/{target.user_id}/revoke", None),
        ("POST", f"/doctor/team/{target.user_id}/restore", {"expected_version": 0}),
        ("PATCH", f"/doctor/team/{target.user_id}/management", {"is_manager": True}),
        ("POST", f"/doctor/team/{target.user_id}/first-access/resend", None),
        (
            "POST",
            "/doctor/team/invites",
            {"name": "Nova Pessoa", "email": "nova.pessoa@example.com", "role": "secretary"},
        ),
    )
    for who in (secretary, plain):
        headers = await world.clinic_headers(who.email, who.user_id)
        for method, path, body in attempts:
            response = await world.c.request(method, path, headers=headers, json=body)
            assert response.status_code == 403, (who.email, method, path, response.text)
            assert response.json()["detail"] == "team_manager_required"
    assert await world.snapshot(target.user_id) == before
    assert world.agenda_calls() == []
    assert world.mail.of("staff_temporary_password")[-1][0] != "nova.pessoa@example.com"


async def test_j6_without_a_valid_token_nothing_works(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Alvo Dois", "alvo2.teste@example.com")
    before = await world.snapshot(doctor.user_id)
    for headers in ({}, bearer("not-a-token"), {"Authorization": "Basic abc"}):
        for method, path in (
            ("DELETE", f"/doctor/team/{doctor.user_id}"),
            ("POST", f"/doctor/team/{doctor.user_id}/revoke"),
            ("GET", "/doctor/team"),
        ):
            response = await world.c.request(method, path, headers=headers)
            assert response.status_code == 401, (headers, method, path, response.text)
    assert await world.snapshot(doctor.user_id) == before
    assert world.agenda_calls() == []


async def test_j6_a_manager_of_another_clinic_finds_nothing_to_act_on(world):
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    resident = await world.enroll(b, "Dr. Morador Teste", "morador.teste@example.com")
    invitee = (
        await world.invited(b.headers, "Dr. Convidado Teste", "convidado.teste@example.com")
    )["member"]
    revoked = await world.revoke(b.headers, resident.user_id)
    assert revoked.status_code == 200
    calls = len(world.agenda_calls())
    snapshots = {
        key: await world.snapshot(key) for key in (str(resident.user_id), invitee["user_id"])
    }

    for user_id in snapshots:
        for method, path, body in (
            ("DELETE", f"/doctor/team/{user_id}", None),
            ("POST", f"/doctor/team/{user_id}/revoke", None),
            ("POST", f"/doctor/team/{user_id}/restore", {"expected_version": 1}),
            ("PATCH", f"/doctor/team/{user_id}/management", {"is_manager": True}),
            ("POST", f"/doctor/team/{user_id}/first-access/resend", None),
        ):
            response = await world.c.request(method, path, headers=a.headers, json=body)
            assert response.status_code == 404, (method, path, response.text)
    for user_id, before in snapshots.items():
        assert await world.snapshot(user_id) == before
    assert len(world.agenda_calls()) == calls


# ---------------------------------------------------------------------------------------------
# Extra cases found while reading SPEC 8.1 / 8.2 once more
# ---------------------------------------------------------------------------------------------
async def test_j4_an_old_revoked_invitation_nobody_answered_can_still_be_removed(world):
    """SPEC 8.1 row "Revogada sem nunca ter entrado (dado antigo)": it shows as "Convite cancelado"
    with only "Remover". Removing it frees the e-mail, and a new invitation works."""
    clinic = await world.clinic()
    email = "antigo.teste@example.com"
    member = (await world.invited(clinic.headers, "Dr. Antigo Teste", email))["member"]
    revoked = await world.revoke(clinic.headers, member["user_id"])
    assert revoked.status_code == 200 and revoked.json()["access_status"] == "revoked"
    assert revoked.json()["has_entered"] is False

    gone = await world.remove(clinic.headers, member["user_id"])
    assert gone.status_code == 204, gone.text
    row = await world.user(member["user_id"])
    assert row.removed_at is not None and row.access_revoked_at is not None
    assert member["user_id"] not in await world.team(clinic.headers)

    again = await world.invited(clinic.headers, "Dr. Antigo Teste", email)
    assert again["member"]["user_id"] != member["user_id"]
    await world.first_access(email)
    assert (await world.team(clinic.headers))[again["member"]["user_id"]]["has_entered"] is True


async def test_j4_someone_who_entered_is_always_switched_off_whatever_created_the_record(world):
    """SPEC 8.2: "quem ja entrou -> sempre (a pessoa deixou a clinica)". The invitation was "by
    name" to a record that already existed (so `created` was false); once the person has entered,
    removing them switches that record off, and the tombstone keeps the link (history)."""
    clinic = await world.clinic()
    email = "veterano.teste@example.com"
    existing = "6b0f3f0e-0000-4000-8000-00000000a002"
    world.create_queue = [{"professional_id": existing, "created": False}]
    member = (await world.invited(clinic.headers, "Dr. Veterano Teste", email))["member"]
    await world.first_access(email)
    row = await world.user(member["user_id"])
    assert row.professional_created_by_invite is False

    assert (await world.remove(clinic.headers, member["user_id"])).status_code == 204
    assert world.agenda_calls() == [world.call(clinic.id, existing, False)]
    row = await world.user(member["user_id"])
    assert row.removed_at is not None
    assert str(row.professional_id) == existing  # kept: it is what hides the record from the team


async def test_j2_nobody_is_ever_e_mailed_by_a_revocation_a_removal_or_a_cancelled_invitation(
    world,
):
    """SPEC 8.2: "Nenhum e-mail e enviado a pessoa" (the manager's action is silent)."""
    a = await world.clinic("Clinica Alfa")
    b = await world.clinic("Clinica Beta")
    entered = await world.enroll(a, "Dr. Silencio Um", "silencio1.teste@example.com")
    desk = await world.enroll(a, "Sec. Silencio", "silencio2.teste@example.com", "secretary")
    waiting = (await world.invited(a.headers, "Dr. Silencio Tres", "silencio3.teste@example.com"))[
        "member"
    ]
    await world.enroll(b, "Dra. Silencio Quatro", "silencio4.teste@example.com")
    joining = (
        await world.invited(a.headers, "Dra. Silencio Quatro", "silencio4.teste@example.com")
    )["member"]
    sent = len(world.mail.calls)

    assert (await world.revoke(a.headers, entered.user_id)).status_code == 200
    assert (await world.remove(a.headers, entered.user_id)).status_code == 204
    assert (await world.remove(a.headers, desk.user_id)).status_code == 204
    assert (await world.remove(a.headers, waiting["user_id"])).status_code == 204
    assert (await world.remove(a.headers, joining["user_id"])).status_code == 204

    assert world.mail.calls[sent:] == []


async def test_j3_removing_the_same_person_from_both_clinics_is_two_independent_acts(world):
    a, b, in_a, _ = await doctor_in_two_clinics(world)
    calls_before = world.agenda_calls()

    assert (await world.remove(a.headers, in_a.user_id)).status_code == 204
    login = await world.account_login(DOUBLE_EMAIL)
    assert [m["tenant_id"] for m in login.json()["memberships"]] == [str(b.id)]
    in_b = login.json()["memberships"][0]["user_id"]
    assert (await world.remove(b.headers, in_b)).status_code == 204

    login = await world.account_login(DOUBLE_EMAIL)
    assert login.status_code == 200 and login.json()["memberships"] == []
    # one switch-off per clinic, each for the record of THAT clinic
    new_calls = world.agenda_calls()[len(calls_before) :]
    assert sorted(c[0] for c in new_calls) == sorted([str(a.id), str(b.id)])
    assert all(c[2] is False for c in new_calls)
    # both rows are history now and both clinics can invite the address again
    for clinic in (a, b):
        again = await world.invite(clinic.headers, "Dr. Duplo Teste", DOUBLE_EMAIL)
        assert again.status_code == 201, again.text


async def test_j3_an_account_session_opened_before_the_removal_stops_listing_that_clinic(world):
    a, b, in_a, _ = await doctor_in_two_clinics(world)
    proof = await world.account_headers(DOUBLE_EMAIL)
    before = await world.c.get("/auth/account/memberships", headers=proof)
    assert {m["tenant_id"] for m in before.json()} == {str(a.id), str(b.id)}

    assert (await world.remove(a.headers, in_a.user_id)).status_code == 204
    after = await world.c.get("/auth/account/memberships", headers=proof)
    assert after.status_code == 200, after.text
    assert [m["tenant_id"] for m in after.json()] == [str(b.id)]
    # and the removed clinic cannot be entered with the old proof either
    refused = await world.c.post(
        "/auth/account/select", headers=proof, json={"user_id": str(in_a.user_id)}
    )
    assert refused.status_code == 404


async def test_j1_inviting_and_cancelling_the_same_address_again_and_again_never_collides(world):
    clinic = await world.clinic()
    email = "ciclo.teste@example.com"
    seen = []
    passwords = []
    for _ in range(4):
        member = (await world.invited(clinic.headers, "Dr. Ciclo Teste", email))["member"]
        seen.append(member["user_id"])
        passwords.append(world.temp_password(email))
        assert member["user_id"] in await world.team(clinic.headers)
        assert (await world.remove(clinic.headers, member["user_id"])).status_code == 204
        assert member["user_id"] not in await world.team(clinic.headers)

    last = (await world.invited(clinic.headers, "Dr. Ciclo Teste", email))["member"]
    # only the newest temporary password opens the account, the four earlier ones are dead
    for old in passwords:
        dead = await world.c.post("/auth/account/login", json={"email": email, "password": old})
        assert dead.status_code == 401
    await world.first_access(email)
    team = await world.team(clinic.headers)
    assert team[last["user_id"]]["has_entered"] is True
    assert not set(seen) & set(team)
    # four tombstones, each with its own unusable address, and one live row
    rows = [await world.user(user_id) for user_id in seen]
    assert len({row.email for row in rows}) == 4
    assert all(row.removed_at is not None and row.account_id is None for row in rows)


async def test_j4_a_removed_doctor_invited_again_as_a_secretary_asks_secretaria_nothing(world):
    clinic = await world.clinic()
    email = "troca.teste@example.com"
    doctor = await world.enroll(clinic, "Dr. Troca Teste", email)
    assert (await world.remove(clinic.headers, doctor.user_id)).status_code == 204
    asked = len(world.agenda_calls())

    again = (await world.invited(clinic.headers, "Troca Teste", email, "secretary"))["member"]
    assert again["role"] == "secretary" and again["professional_id"] is None
    assert len(world.agenda_calls()) == asked  # no agenda record for a secretary
    # the account was activated when he was a doctor: the invitation is a membership invitation
    assert world.mail.of("staff_membership_invite")[-1][0] == email
    memberships = await world.accept(email)
    assert [m["status"] for m in memberships if m["tenant_id"] == str(clinic.id)] == ["active"]
    team = await world.team(clinic.headers)
    assert team[again["user_id"]]["role"] == "secretary" and str(doctor.user_id) not in team


async def test_meta_the_snapshot_used_by_the_fail_closed_cases_does_notice_a_change(world):
    """The "nothing changed" assertions of J5 compare snapshots; this proves a snapshot would NOT
    be equal after a real revocation or removal, so those comparisons can fail."""
    clinic = await world.clinic()
    email = "sensivel.teste@example.com"
    doctor = await world.enroll(clinic, "Dr. Sensivel Teste", email)
    await world.login_with_refresh(email, PERSON_PASSWORD)
    first = await world.snapshot(doctor.user_id)
    assert first["live_refresh_tokens"] == 1

    assert (await world.revoke(clinic.headers, doctor.user_id)).status_code == 200
    second = await world.snapshot(doctor.user_id)
    assert second != first
    assert second["live_refresh_tokens"] == 0
    assert second["user"]["access_revoked_at"] != first["user"]["access_revoked_at"]
    assert second["user"]["credential_version"] == first["user"]["credential_version"] + 1

    assert (await world.remove(clinic.headers, doctor.user_id)).status_code == 204
    third = await world.snapshot(doctor.user_id)
    assert third != second
    assert third["user"]["removed_at"] is not None and third["user"]["email"] != email


async def test_j4_the_removal_answers_204_with_no_body_and_a_bad_id_is_a_clean_422(world):
    clinic = await world.clinic()
    doctor = await world.enroll(clinic, "Dr. Sem Corpo", "semcorpo.teste@example.com")
    first = await world.remove(clinic.headers, doctor.user_id)
    again = await world.remove(clinic.headers, doctor.user_id)
    assert (first.status_code, first.content) == (204, b"")
    assert (again.status_code, again.content) == (204, b"")
    junk = await world.c.delete("/doctor/team/not-a-uuid", headers=clinic.headers)
    assert junk.status_code == 422
    assert world.agenda_calls() == [world.call(clinic.id, doctor.professional_id, False)]


async def test_j3_the_photo_goes_with_the_removal_but_only_the_one_of_that_clinic(world):
    """SPEC 8.2 "descarta senha e foto": the photo belongs to the clinic's row of the person."""
    a, b, in_a, in_b = await doctor_in_two_clinics(world)
    photo = b"\x89PNG\r\n\x1a\n" + b"0" * 64

    async def stored(user_id):
        row = await world.db.execute(
            select(User.avatar_image, User.avatar_mime)
            .where(User.id == user_id)
            .execution_options(populate_existing=True)
        )
        return tuple(row.one())

    for who in (in_a, in_b):
        session = await world.clinic_headers(DOUBLE_EMAIL, who.user_id)
        sent = await world.c.put("/auth/me/avatar", headers=session, content=photo)
        assert sent.status_code == 200, sent.text
    assert (await stored(in_a.user_id))[0] == photo

    assert (await world.remove(a.headers, in_a.user_id)).status_code == 204

    assert await stored(in_a.user_id) == (None, None)
    assert (await stored(in_b.user_id))[0] == photo
