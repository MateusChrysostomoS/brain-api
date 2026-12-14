"""TASK-124 independent tester - J7: where a removed (or revoked) person must NOT show up.

A removed row is kept as a tombstone, but every list, count and lookup of the clinic must act as if
the person was never there; a revoked person is still part of the team screen but is not reachable
by e-mail, not a "professional account" and cannot act any more. Written from the SPEC (sections
8.1, 8.3, 9 items 5, 12), then checked against every place of brain-api that lists or counts users.

Each test says which place it proves. The places that count users and were audited (with the
verdict) are listed in the report `tasks/TASK-124/results/tester-brain-api.md`.
"""

import time

import pytest
from sqlalchemy import func, select

from brain_api.config import get_settings
from brain_api.models import RefreshToken, User
from brain_api.services import onboarding_sync, team as team_service
from tests.test_tester_world import PERSON_PASSWORD, UNAVAILABLE, bearer

pytest_plugins = ["tests.test_tester_world"]

KEY = {"X-Internal-Api-Key": "pair-key"}


@pytest.fixture(autouse=True)
def pair_key(monkeypatch):
    """The brain<->secretarIA shared key, so the `/internal/*` reads can be called."""
    monkeypatch.setattr(get_settings(), "SECRETARIA_API_KEY", "pair-key")


def record(professional_id, name, *, active: bool) -> dict:
    return {
        "id": str(professional_id),
        "name": name,
        "is_active": active,
        "has_calendar": True,
        "has_hours": True,
        "has_services": True,
        "complete": True,
    }


class Audit:
    """A clinic with every kind of person, and what was done to each."""


async def audit_clinic(world) -> Audit:
    a = Audit()
    a.clinic = clinic = await world.clinic("Clinica Auditada")
    a.removed = await world.enroll(clinic, "Dr. Removido", "removido.teste@example.com")
    a.revoked = await world.enroll(clinic, "Dr. Revogado", "revogado.teste@example.com")
    a.stays = await world.enroll(clinic, "Dr. Fica", "fica.teste@example.com")
    a.rehabilitated = await world.enroll(clinic, "Dr. Religado", "religado.teste@example.com")
    a.sec_removed = await world.enroll(
        clinic, "Sec. Removida", "sec.removida@example.com", "secretary"
    )
    a.sec_stays = await world.enroll(clinic, "Sec. Fica", "sec.fica@example.com", "secretary")
    a.invitee_cancelled = (
        await world.invited(clinic.headers, "Dr. Cancelado", "cancelado.teste@example.com")
    )["member"]
    a.invitee_stays = (
        await world.invited(clinic.headers, "Dr. Aguardando", "aguardando.teste@example.com")
    )["member"]
    return a


async def act(world, a: Audit) -> None:
    c = a.clinic.headers
    assert (await world.remove(c, a.removed.user_id)).status_code == 204
    assert (await world.remove(c, a.rehabilitated.user_id)).status_code == 204
    assert (await world.revoke(c, a.revoked.user_id)).status_code == 200
    assert (await world.remove(c, a.sec_removed.user_id)).status_code == 204
    assert (await world.remove(c, a.invitee_cancelled["user_id"])).status_code == 204


async def test_j7_the_team_screen_lists_revoked_people_but_never_the_removed(world):
    a = await audit_clinic(world)
    before = set(await world.team(a.clinic.headers))
    await act(world, a)
    after = await world.team(a.clinic.headers)

    gone = {
        str(a.removed.user_id),
        str(a.rehabilitated.user_id),
        str(a.sec_removed.user_id),
        a.invitee_cancelled["user_id"],
    }
    assert set(after) == before - gone
    assert after[str(a.revoked.user_id)]["access_status"] == "revoked"
    assert after[a.invitee_stays["user_id"]]["has_entered"] is False
    assert after[str(a.stays.user_id)]["access_status"] == "active"
    # the secretary reads the same team (without e-mails) and does not see them either
    reader = await world.clinic_headers(a.sec_stays.email, a.sec_stays.user_id)
    seen = await world.team(reader)
    assert set(seen) == set(after)
    assert all(member["email"] is None for member in seen.values())
    # a tombstone address never leaks into the answer
    text = (await world.c.get("/doctor/team", headers=a.clinic.headers)).text
    assert "removed-" not in text


async def test_j7_the_professionals_roster_hides_inactive_records_of_the_removed(world):
    a = await audit_clinic(world)
    await act(world, a)
    clinic = a.clinic
    world.roster[clinic.id] = [
        # the records the removal / the cancellation switched off: not listed any more
        record(a.removed.professional_id, "Dr. Removido", active=False),
        record(a.invitee_cancelled["professional_id"], "Dr. Cancelado", active=False),
        # revoked but still part of the team: listed (inactive), with the e-mail of the login
        record(a.revoked.professional_id, "Dr. Revogado", active=False),
        record(a.stays.professional_id, "Dr. Fica", active=True),
        record(a.invitee_stays["professional_id"], "Dr. Aguardando", active=True),
        # somebody switched a removed doctor's record back on (Hub API): bookable, so listed -
        # but with no login behind it
        record(a.rehabilitated.professional_id, "Dr. Religado", active=True),
    ]
    response = await world.c.get(
        "/doctor/professionals?include_inactive=true", headers=clinic.headers
    )
    assert response.status_code == 200, response.text
    items = {item["id"]: item for item in response.json()["items"]}
    assert set(items) == {
        str(a.revoked.professional_id),
        str(a.stays.professional_id),
        a.invitee_stays["professional_id"],
        str(a.rehabilitated.professional_id),
    }
    assert items[str(a.stays.professional_id)]["linked_user_email"] == a.stays.email
    assert items[str(a.revoked.professional_id)]["linked_user_email"] == a.revoked.email
    ghost = items[str(a.rehabilitated.professional_id)]
    assert ghost["linked_user_email"] is None and ghost["invite_pending"] is False
    # no tombstone address anywhere in the answer
    assert "removed-" not in response.text
    # the secretary sees the same roster, never an address
    reader = await world.clinic_headers(a.sec_stays.email, a.sec_stays.user_id)
    seen = await world.c.get("/doctor/professionals?include_inactive=true", headers=reader)
    assert {i["id"] for i in seen.json()["items"]} == set(items)
    assert all(i["linked_user_email"] is None for i in seen.json()["items"])


async def test_j7_the_secretaries_list_never_shows_a_removed_secretary(world):
    a = await audit_clinic(world)
    before = await world.c.get("/doctor/secretaries", headers=a.clinic.headers)
    assert {s["user_id"] for s in before.json()["items"]} == {
        str(a.sec_removed.user_id),
        str(a.sec_stays.user_id),
    }
    await act(world, a)
    after = await world.c.get("/doctor/secretaries", headers=a.clinic.headers)
    assert [s["user_id"] for s in after.json()["items"]] == [str(a.sec_stays.user_id)]
    assert "removed-" not in after.text


async def test_j7_the_three_internal_reads_of_secretaria(world):
    a = await audit_clinic(world)
    clinic = a.clinic
    emails = f"/internal/tenants/{clinic.id}/professional-emails"
    accounts = f"/internal/tenants/{clinic.id}/professional-accounts"
    roles = f"/internal/tenants/{clinic.id}/staff-roles"

    def by_professional(body) -> dict:
        return {item["professional_id"]: item["email"] for item in body["items"]}

    # before: everyone with an agenda record is reachable
    before = by_professional((await world.c.get(emails, headers=KEY)).json())
    for who in (a.removed, a.revoked, a.stays, a.rehabilitated):
        assert str(who.professional_id) in before
    assert a.invitee_cancelled["professional_id"] in before
    assert "secretary" in (await world.c.get(roles, headers=KEY)).json()["roles"]

    await act(world, a)

    after = by_professional((await world.c.get(emails, headers=KEY)).json())
    # removed and revoked people are no longer told about bookings ...
    for who in (a.removed, a.revoked, a.rehabilitated):
        assert str(who.professional_id) not in after
    assert a.invitee_cancelled["professional_id"] not in after
    # ... while the one who stays, and an invitation still waiting, are (as before)
    assert after[str(a.stays.professional_id)] == a.stays.email
    assert a.invitee_stays["professional_id"] in after
    assert not any(email.startswith("removed-") for email in after.values())

    linked = {
        item["professional_id"]: item["account_id"]
        for item in (await world.c.get(accounts, headers=KEY)).json()
    }
    for who in (a.removed, a.revoked, a.rehabilitated):
        assert str(who.professional_id) not in linked
    assert a.invitee_cancelled["professional_id"] not in linked
    stays_account = (await world.user(a.stays.user_id)).account_id
    assert linked[str(a.stays.professional_id)] == str(stays_account)

    # the clinic still has a working secretary (the one that stays) ...
    assert "secretary" in (await world.c.get(roles, headers=KEY)).json()["roles"]
    # ... and loses the role the moment the last one is removed
    assert (await world.remove(clinic.headers, a.sec_stays.user_id)).status_code == 204
    assert "secretary" not in (await world.c.get(roles, headers=KEY)).json()["roles"]


async def test_j7_a_hub_session_dies_with_the_removal_or_the_revocation(world):
    a = await audit_clinic(world)
    tokens = {}
    for who in (a.removed, a.revoked, a.stays):
        session = await world.clinic_headers(who.email, who.user_id)
        minted = await world.c.post("/doctor/secretaria/hub-token", headers=session)
        assert minted.status_code == 200, minted.text
        tokens[who.user_id] = minted.json()["hub_token"]

    async def active(user_id) -> bool:
        verdict = await world.c.post(
            "/internal/secretaria/hub-token/verify", headers=KEY, json={"token": tokens[user_id]}
        )
        assert verdict.status_code == 200, verdict.text
        return verdict.json()["active"]

    assert [await active(w.user_id) for w in (a.removed, a.revoked, a.stays)] == [True] * 3
    assert (await world.remove(a.clinic.headers, a.removed.user_id)).status_code == 204
    assert (await world.revoke(a.clinic.headers, a.revoked.user_id)).status_code == 200
    assert await active(a.removed.user_id) is False
    assert await active(a.revoked.user_id) is False
    assert await active(a.stays.user_id) is True


async def test_j7_admin_counts_and_lists_ignore_removed_rows(world):
    a = await audit_clinic(world)
    admin = await world.admin_headers()

    async def numbers():
        tenants = (await world.c.get("/admin/tenants?limit=100", headers=admin)).json()
        detail = (await world.c.get(f"/admin/tenants/{a.clinic.id}", headers=admin)).json()
        users = (await world.c.get("/admin/users?limit=100", headers=admin)).json()
        row = next(t for t in tenants["items"] if t["id"] == str(a.clinic.id))
        return row["users_count"], detail["users_count"], users["total"], users["items"]

    list_before, detail_before, total_before, _ = await numbers()
    assert list_before == detail_before
    await act(world, a)
    list_after, detail_after, total_after, items = await numbers()

    removed = 4  # removed, rehabilitated, sec_removed, invitee_cancelled (revoked still counts)
    assert list_after == list_before - removed
    assert detail_after == detail_before - removed
    assert total_after == total_before - removed
    assert len(items) == total_after
    assert not any(item["email"].startswith("removed-") for item in items)
    # the clinic's real members are all there
    emails = {item["email"] for item in items}
    assert a.stays.email in emails and a.revoked.email in emails


async def test_j7_a_cancelled_invitation_frees_its_place_in_the_pending_invitation_cap(
    world, monkeypatch
):
    monkeypatch.setattr(team_service, "MAX_PENDING_INVITES", 2)
    clinic = await world.clinic()
    one = (await world.invited(clinic.headers, "Dr. Um", "um.teste@example.com"))["member"]
    two = (await world.invited(clinic.headers, "Dr. Dois", "dois.teste@example.com"))["member"]

    full = await world.invite(clinic.headers, "Dr. Tres", "tres.teste@example.com")
    assert full.status_code == 409 and full.json()["detail"] == "team_pending_invite_limit"

    assert (await world.remove(clinic.headers, one["user_id"])).status_code == 204
    freed = await world.invite(clinic.headers, "Dr. Tres", "tres.teste@example.com")
    assert freed.status_code == 201, freed.text
    # the cap is back at two: the removed row (still marked "pending" in the history) is not counted
    again = await world.invite(clinic.headers, "Dr. Quatro", "quatro.teste@example.com")
    assert again.status_code == 409 and again.json()["detail"] == "team_pending_invite_limit"
    # a pending person who is merely revoked does not hold a place either (rule that already was)
    assert (await world.revoke(clinic.headers, two["user_id"])).status_code == 200
    room = await world.invite(clinic.headers, "Dr. Quatro", "quatro.teste@example.com")
    assert room.status_code == 201, room.text


async def test_j7_removed_and_revoked_managers_do_not_receive_the_clinic_payment_notices(world):
    """`active_managers` is who gets the clinic's payment e-mail (TASK-093)."""
    clinic = await world.clinic()
    keep = await world.enroll(clinic, "Gestora Fica", "gestora.fica@example.com", "manager")
    gone = await world.enroll(clinic, "Gestora Sai", "gestora.sai@example.com", "manager")
    paused = await world.enroll(clinic, "Gestora Pausa", "gestora.pausa@example.com", "manager")
    before = {u.id for u in await team_service.active_managers(world.db, clinic.id)}
    assert {keep.user_id, gone.user_id, paused.user_id, clinic.owner.id} <= before

    assert (await world.remove(clinic.headers, gone.user_id)).status_code == 204
    assert (await world.revoke(clinic.headers, paused.user_id)).status_code == 200
    after = {u.id for u in await team_service.active_managers(world.db, clinic.id)}
    assert after == {keep.user_id, clinic.owner.id}


async def test_j7_a_removed_person_cannot_use_any_credential_they_held(world):
    clinic = await world.clinic()
    email = "credenciais.teste@example.com"
    doctor = await world.enroll(clinic, "Dr. Credenciais", email)
    tokens = await world.login_with_refresh(email, PERSON_PASSWORD)
    session = bearer(tokens["access_token"])
    proof = await world.account_headers(email)
    hub = (
        await world.c.post(
            "/doctor/secretaria/hub-token",
            headers=await world.clinic_headers(email, doctor.user_id),
        )
    ).json()["hub_token"]

    assert (await world.remove(clinic.headers, doctor.user_id)).status_code == 204

    # the clinical access token, the refresh token, the hub token, selecting the clinic again
    assert (await world.c.get("/doctor/onboarding", headers=session)).status_code == 401
    world.c.cookies.clear()
    refreshed = await world.c.post("/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
    assert refreshed.status_code == 401
    verdict = await world.c.post(
        "/internal/secretaria/hub-token/verify", headers=KEY, json={"token": hub}
    )
    assert verdict.json()["active"] is False
    chosen = await world.c.post(
        "/auth/account/select", headers=proof, json={"user_id": str(doctor.user_id)}
    )
    assert chosen.status_code == 404


async def test_j7_deleting_a_clinic_takes_its_tombstones_and_their_tokens_with_it(world):
    """The one place that must keep seeing removed rows: the clinic's own deletion (a tombstone left
    behind would break the foreign key of a real database)."""
    a = await audit_clinic(world)
    await act(world, a)
    admin = await world.admin_headers()
    users = select(func.count()).select_from(User).where(User.tenant_id == a.clinic.id)
    total = await world.db.scalar(users)
    ids = list(await world.db.scalars(select(User.id).where(User.tenant_id == a.clinic.id)))
    assert a.removed.user_id in ids  # the tombstones are still rows

    response = await world.c.delete(f"/admin/tenants/{a.clinic.id}", headers=admin)

    assert response.status_code == 200, response.text
    assert response.json()["deleted"]["users"] == total
    assert await world.db.scalar(users) == 0
    tokens = select(func.count()).select_from(RefreshToken).where(RefreshToken.user_id.in_(ids))
    assert await world.db.scalar(tokens) == 0


async def test_j7_the_cached_roster_is_dropped_by_every_action_that_changes_who_patients_see(
    world, monkeypatch
):
    """SPEC 11: "nao ha cache do roster no meio". `GET /doctor/professionals` and the onboarding
    screen read a per-process copy of secretarIA's roster; each action that switches an agenda
    record off or on must drop it, or the manager would see the old roster for a while."""
    monkeypatch.setattr(onboarding_sync, "_config_status_cache", {})
    clinic = await world.clinic()
    revoked = await world.enroll(clinic, "Dr. Cache Um", "cache1.teste@example.com")
    removed = await world.enroll(clinic, "Dr. Cache Dois", "cache2.teste@example.com")
    waiting = (await world.invited(clinic.headers, "Dr. Cache Tres", "cache3.teste@example.com"))[
        "member"
    ]

    def prime() -> None:
        onboarding_sync._config_status_cache[clinic.id] = onboarding_sync._ConfigStatusCacheEntry(
            pulled_at=time.monotonic(), payload={"connected": True}
        )

    def cached() -> bool:
        return onboarding_sync.get_cached_config_status(clinic.id) is not None

    prime()
    version = (await world.revoke(clinic.headers, revoked.user_id)).json()["access_version"]
    assert not cached(), "revoking a doctor left the old roster in the cache"
    prime()
    assert (await world.restore(clinic.headers, revoked.user_id, version)).status_code == 200
    assert not cached(), "giving the access back left the old roster in the cache"
    prime()
    assert (await world.remove(clinic.headers, removed.user_id)).status_code == 204
    assert not cached(), "removing a doctor left the old roster in the cache"
    prime()
    assert (await world.remove(clinic.headers, waiting["user_id"])).status_code == 204
    assert not cached(), "cancelling an invitation left the old roster in the cache"
    prime()
    world.spy.queue = [UNAVAILABLE]  # a refused change must not pretend anything moved
    assert (await world.revoke(clinic.headers, revoked.user_id)).status_code == 502
    assert world.spy.calls, "the failing call did reach the spy"
