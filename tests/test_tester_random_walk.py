"""TASK-124 independent tester - a random walk over every team action.

Two clinics, three people, and a long, shuffled sequence of: invite, enter (first access or accept
the invitation), revoke, restore, remove (= cancel an invitation), resend, with secretarIA failing
every now and then. After EVERY step the promises of the SPEC are checked, whatever happened before:

  * no step ever ends in a server error (the only 5xx allowed is the clean 502
    `secretaria_unavailable`);
  * a removed person is in no list or count, holds no login, session or invitation, and has a
    tombstone address nobody can use;
  * two live rows never share an address inside a clinic;
  * somebody who is active and entered keeps entering their clinic, whatever the OTHER clinic or
    the other people did to them.

The seeds are fixed, so a failure is a reproducible bug, not a flake.
"""

import random
from collections import Counter
from uuid import UUID

import pytest
from sqlalchemy import func, select

from brain_api.config import get_settings
from brain_api.models import RefreshToken, StaffAccount, StaffMembershipInvite, User
from tests.test_tester_world import PERSON_PASSWORD, REFUSED, UNAVAILABLE

pytest_plugins = ["tests.test_tester_world"]

PEOPLE = {
    "ana": "ana.passeio@example.com",
    "bia": "bia.passeio@example.com",
    "caio": "caio.passeio@example.com",
}
STEPS = 50
SEEDS = range(8)
TOTAL: Counter = Counter()  # what all the walks did, for the last test
KEY = {"X-Internal-Api-Key": "pair-key"}


@pytest.fixture(autouse=True)
def pair_key(monkeypatch):
    monkeypatch.setattr(get_settings(), "SECRETARIA_API_KEY", "pair-key")


def clean(response) -> None:
    """Nothing but a clean answer: never a server error, except secretarIA being out of reach."""
    if response.status_code >= 500:
        assert response.status_code == 502, (response.status_code, response.text)
        assert response.json()["detail"] == "secretaria_unavailable", response.text


class Walk:
    def __init__(self, world, rng: random.Random):
        self.world = world
        self.rng = rng
        self.clinics = []
        self.rows: list[tuple[int, str]] = []  # (clinic index, user id) of every invitation made
        self.log: list[str] = []
        self.stats: Counter = Counter()

    # --- the manager's actions -----------------------------------------------------------------
    def pick(self):
        clinic = self.rng.randrange(len(self.clinics))
        mine = [user_id for index, user_id in self.rows if index == clinic]
        return clinic, (self.rng.choice(mine) if mine else str(UUID(int=self.rng.getrandbits(128))))

    async def step(self) -> None:
        w, rng = self.world, self.rng
        action = rng.choices(
            ["invite", "enter", "revoke", "restore", "remove", "resend", "flaky", "prefer"],
            weights=[5, 8, 3, 3, 4, 2, 2, 2],
        )[0]
        if action == "flaky":
            w.spy.queue = [rng.choice([UNAVAILABLE, REFUSED])]
            action = rng.choice(["revoke", "remove", "restore"])
        if action == "invite":
            index = rng.randrange(len(self.clinics))
            person = rng.choice(sorted(PEOPLE))
            role = rng.choice(["doctor", "doctor", "secretary"])
            self.log.append(f"invite {person} as {role} in clinic {index}")
            response = await w.invite(
                self.clinics[index].headers, f"{person.title()} Passeio", PEOPLE[person], role
            )
            clean(response)
            self.stats[f"invite {response.status_code}"] += 1
            assert response.status_code in (201, 409), response.text
            if response.status_code == 201:
                self.rows.append((index, response.json()["member"]["user_id"]))
        elif action == "prefer":
            person = rng.choice(sorted(PEOPLE))
            self.log.append(f"{person} remembers a clinic")
            login = await w.account_login(PEOPLE[person])
            if login.status_code == 200 and login.json().get("memberships"):
                chosen = rng.choice(login.json()["memberships"])["user_id"]
                done = await w.c.put(
                    "/auth/account/preference",
                    headers={"Authorization": f"Bearer {login.json()['account_token']}"},
                    json={"user_id": chosen},
                )
                clean(done)
                self.stats[f"prefer {done.status_code}"] += 1
        elif action == "enter":
            person = rng.choice(sorted(PEOPLE))
            self.log.append(f"{person} tries to enter")
            await self.person_enters(PEOPLE[person])
        else:
            index, user_id = self.pick()
            headers = self.clinics[index].headers
            self.log.append(f"{action} {user_id[:8]} in clinic {index}")
            if action == "revoke":
                response = await w.revoke(headers, user_id)
                clean(response)
                self.stats[f"revoke {response.status_code}"] += 1
                assert response.status_code in (200, 404, 409, 502), response.text
            elif action == "restore":
                version = 0
                listed = await w.team(headers)
                if user_id in listed:
                    version = listed[user_id]["access_version"]
                response = await w.restore(headers, user_id, version)
                clean(response)
                self.stats[f"restore {response.status_code}"] += 1
                assert response.status_code in (200, 404, 409), response.text
            elif action == "remove":
                response = await w.remove(headers, user_id)
                clean(response)
                self.stats[f"remove {response.status_code}"] += 1
                assert response.status_code in (204, 404, 409, 502), response.text
            else:
                response = await w.c.post(
                    f"/doctor/team/{user_id}/first-access/resend", headers=headers
                )
                clean(response)
                self.stats[f"resend {response.status_code}"] += 1
                assert response.status_code in (200, 404, 409, 429), response.text
        w.spy.queue = []

    async def person_enters(self, email: str) -> None:
        """The person does what the e-mails say, if they can: first access, then the invitations."""
        w = self.world
        login = await w.c.post(
            "/auth/account/login", json={"email": email, "password": PERSON_PASSWORD}
        )
        if login.status_code != 200:
            sent = [m for m in w.mail.of("staff_temporary_password") if m[0] == email]
            if not sent:
                return
            login = await w.c.post(
                "/auth/account/login",
                json={"email": email, "password": sent[-1][2]["temporary_password"]},
            )
            if login.status_code == 200 and login.json().get("requires_password_change"):
                done = await w.c.post(
                    "/auth/account/first-access/complete",
                    headers={"Authorization": f"Bearer {login.json()['access_token']}"},
                    json={"new_password": PERSON_PASSWORD},
                )
                clean(done)
                if done.status_code == 200:
                    self.stats["first access done"] += 1
            return
        if not login.json().get("account_token"):
            return
        proof = {"Authorization": f"Bearer {login.json()['account_token']}"}
        for mail in w.mail.of("staff_membership_invite"):
            if mail[0] != email:
                continue
            answer = await w.c.post(
                "/auth/account/invites/accept",
                headers=proof,
                json={"token": mail[2]["link"].split("invite=")[1]},
            )
            clean(answer)
            if answer.status_code == 200:
                self.stats["invitation accepted"] += 1

    async def account_invariants(self, rows) -> None:
        """The personal accounts: nothing about a clinic's removal may leave them inconsistent."""
        w = self.world
        accounts = list(
            await w.db.scalars(select(StaffAccount).execution_options(populate_existing=True))
        )
        linked: dict[UUID, list[User]] = {}
        for row in rows:
            if row.account_id is not None:
                linked.setdefault(row.account_id, []).append(row)
        for account in accounts:
            mine = linked.get(account.id, [])
            for row in mine:
                assert row.removed_at is None, "a removed row is linked to an account"
                assert row.email == account.email, "a membership lost the account's address"
            if account.preferred_user_id is not None:
                assert account.preferred_user_id in {row.id for row in mine}, (
                    "the remembered clinic is not a membership of the account any more"
                )
            if account.requires_password_change and not mine:
                # nobody is waiting for this first access any more: no temporary password works
                for mail in w.mail.of("staff_temporary_password"):
                    if mail[0] != account.email:
                        continue
                    dead = await w.c.post(
                        "/auth/account/login",
                        json={"email": account.email, "password": mail[2]["temporary_password"]},
                    )
                    assert dead.status_code == 401, "a temporary password outlived its invitations"
        # what the person sees is exactly what they belong to
        for email in PEOPLE.values():
            account = next((a for a in accounts if a.email == email), None)
            if account is None or account.requires_password_change:
                continue
            login = await w.account_login(email)
            if login.status_code != 200 or "account_token" not in login.json():
                continue
            shown = {m["user_id"] for m in login.json()["memberships"]}
            assert shown == {str(row.id) for row in linked.get(account.id, [])}, (
                "the clinics a person sees are not the clinics they belong to"
            )

    # --- what must always be true -----------------------------------------------------------------
    async def invariants(self) -> None:
        w = self.world
        tenant_ids = [clinic.id for clinic in self.clinics]
        rows = list(
            await w.db.scalars(
                select(User)
                .where(User.tenant_id.in_(tenant_ids))
                .execution_options(populate_existing=True)
            )
        )
        removed = {row.id for row in rows if row.removed_at is not None}
        for row in rows:
            if row.removed_at is None:
                continue
            assert row.account_id is None, "a removed row still hangs on a personal account"
            assert row.email == f"removed-{row.id}@example.com"
            assert row.access_revoked_at is not None
            assert row.password_hash == "!removed"
            live = await w.db.scalar(
                select(func.count(RefreshToken.id)).where(
                    RefreshToken.user_id == row.id, RefreshToken.revoked_at.is_(None)
                )
            )
            assert live == 0, "a removed row still has a live session"
            invites = await w.db.scalar(
                select(func.count(StaffMembershipInvite.id)).where(
                    StaffMembershipInvite.user_id == row.id
                )
            )
            assert invites == 0, "a removed row still has an invitation"
        seen: dict[tuple, UUID] = {}
        for row in rows:
            if row.removed_at is None:
                key = (row.tenant_id, row.email)
                assert key not in seen, "two live rows share an address in one clinic"
                seen[key] = row.id

        await self.account_invariants(rows)

        for index, clinic in enumerate(self.clinics):
            listed = await w.c.get("/doctor/team", headers=clinic.headers)
            assert listed.status_code == 200, listed.text
            ids = {UUID(member["user_id"]) for member in listed.json()}
            assert not ids & removed, "a removed person is on the team screen"
            assert "removed-" not in listed.text
            emails = await w.c.get(
                f"/internal/tenants/{clinic.id}/professional-emails", headers=KEY
            )
            assert emails.status_code == 200, emails.text
            assert "removed-" not in emails.text
            gone_professionals = {
                str(row.professional_id)
                for row in rows
                if row.removed_at is not None and row.tenant_id == clinic.id and row.professional_id
            }
            live_professionals = {
                str(row.professional_id)
                for row in rows
                if row.removed_at is None and row.tenant_id == clinic.id and row.professional_id
            }
            offered = {item["professional_id"] for item in emails.json()["items"]}
            assert not (offered & gone_professionals) - live_professionals
            accounts = await w.c.get(
                f"/internal/tenants/{clinic.id}/professional-accounts", headers=KEY
            )
            assert accounts.status_code == 200, accounts.text
            assert not {i["professional_id"] for i in accounts.json()} & (
                gone_professionals - live_professionals
            )
            # whoever is active and entered keeps getting in
            for member in listed.json():
                if (
                    member["access_status"] == "active"
                    and member["has_entered"]
                    and member["email"] in PEOPLE.values()
                ):
                    login = await w.account_login(member["email"])
                    assert login.status_code == 200, (member["email"], login.text)
                    chosen = await w.c.post(
                        "/auth/account/select",
                        headers={"Authorization": f"Bearer {login.json()['account_token']}"},
                        json={"user_id": member["user_id"]},
                    )
                    assert chosen.status_code == 200, (index, member["email"], chosen.text)


@pytest.mark.parametrize("seed", SEEDS)
async def test_random_walk_keeps_every_promise_after_every_step(world, seed):
    rng = random.Random(seed)
    walk = Walk(world, rng)
    walk.clinics = [await world.clinic("Clinica Alfa"), await world.clinic("Clinica Beta")]
    for number in range(STEPS):
        try:
            await walk.step()
            await walk.invariants()
        except AssertionError as error:
            story = "\n".join(f"  {n}. {line}" for n, line in enumerate(walk.log, 1))
            raise AssertionError(f"seed {seed}, step {number + 1}: {error}\n{story}") from error
    TOTAL.update(walk.stats)


def test_the_walks_really_walked():
    """Guard against a vacuous pass: across the seeds, the walks did every kind of thing."""
    if TOTAL["invite 201"] == 0:
        pytest.skip("the walks did not run in this session (single test selected)")
    assert TOTAL["invite 201"] >= 25, TOTAL
    assert TOTAL["first access done"] >= 6, TOTAL
    assert TOTAL["remove 204"] >= 12, TOTAL
    assert TOTAL["revoke 200"] >= 6, TOTAL
    assert TOTAL["restore 200"] >= 6, TOTAL
    assert TOTAL["invitation accepted"] >= 1, TOTAL
    assert TOTAL["prefer 204"] >= 2, TOTAL
    # secretarIA failing at the worst moment was part of it
    assert TOTAL["remove 502"] + TOTAL["revoke 502"] >= 2, TOTAL
