"""TASK-124: taking someone off the clinic's team, hiding a revoked doctor from patients,
and the "has this person already entered the Portal" flag.

Runs on the same fixtures as `test_team.py` (`team_client`: an owner who is logged in, in-memory
SQLite, no network); the secretarIA call that hides/shows an agenda record is the autouse
`agenda_visibility` spy from `tests/conftest.py`.
"""

import pathlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from pydantic import EmailStr, TypeAdapter
from sqlalchemy import func, select

import brain_api.api.internal as internal_api
from brain_api.core.security import hash_password, verify_password
from brain_api.models import StaffAccount, StaffMembershipInvite, Tenant, User
from brain_api.services import secretaria_provisioning
from brain_api.services.secretaria_provisioning import (
    ACTIVE_NOT_FOUND,
    ACTIVE_OK,
    ACTIVE_REFUSED,
    ACTIVE_UNAVAILABLE,
    ProfessionalActiveResult,
)
from brain_api.services.team import removed_email

pytest_plugins = ["tests.test_team"]

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "versions" / "0050_team_member_removal.py"
_NEW_COLUMNS = {"removed_at", "professional_hidden_at", "professional_created_by_invite"}


async def add_member(db, owner, *, password="PersonalTest9", **values):
    """A doctor of the owner's clinic written straight to the database (no mail, no secretarIA)."""
    user = User(
        tenant_id=owner.tenant_id,
        name=values.pop("name", "Added doctor"),
        email=values.pop("email", f"{uuid4()}@example.com"),
        password_hash=hash_password(password) if password else "!not-for-login",
        role=values.pop("role", "doctor"),
        professional_id=values.pop("professional_id", uuid4()),
        **values,
    )
    db.add(user)
    await db.commit()
    return user


async def add_tombstone(db, owner, *, revoked=True, **values):
    """A removed person's row the way `remove_member` leaves it, written straight to the DB.

    `revoked=False` makes the row artificially "live-looking" (removed, but not revoked): the
    lookups that must ignore a removed row on their own, not thanks to the revocation."""
    user_id = uuid4()
    now = datetime.now(UTC)
    user = User(
        id=user_id,
        tenant_id=owner.tenant_id,
        name=values.pop("name", "Removida Sintetica"),
        email=removed_email(user_id),
        password_hash="!removed",
        role=values.pop("role", "doctor"),
        professional_id=values.pop("professional_id", uuid4()),
        removed_at=now,
        access_revoked_at=now if revoked else None,
        credential_version=values.pop("credential_version", 3),
        **values,
    )
    db.add(user)
    await db.commit()
    return user


async def admin_headers(c, db):
    """A logged-in platform admin (no clinic), for the /admin/* listings."""
    admin = User(
        tenant_id=None,
        email="admin-removal@example.com",
        name="Admin Sintetico",
        password_hash=hash_password("AdminPass9"),
        role="admin",
    )
    db.add(admin)
    await db.commit()
    token = await c.post("/auth/token", json={"email": admin.email, "password": "AdminPass9"})
    return {"Authorization": f"Bearer {token.json()['access_token']}"}


# --- B2.1: has_entered, the tombstone address and the migration ------------------------------


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        ({"requires_password_change": True}, False),
        ({"membership_pending": True}, False),
        ({"invite_token_hash": "x" * 64}, False),
        ({}, True),
    ],
)
async def test_member_out_reports_has_entered(team_client, values, expected):
    c, owner, db, headers, _ = team_client
    member = await add_member(db, owner, password=None, **values)

    rows = (await c.get("/doctor/team", headers=headers)).json()

    row = next(r for r in rows if r["user_id"] == str(member.id))
    assert row["has_entered"] is expected
    assert row["professional_reactivation"] is None


async def test_a_fresh_invite_has_not_entered_and_the_owner_has(team_client):
    c, owner, _, headers, _ = team_client

    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Desk", "email": "desk@example.com", "role": "secretary"},
    )

    assert invited.status_code == 201, invited.text
    assert invited.json()["member"]["has_entered"] is False
    rows = {r["user_id"]: r for r in (await c.get("/doctor/team", headers=headers)).json()}
    assert rows[str(owner.id)]["has_entered"] is True


def test_removed_email_is_valid_for_every_response_model():
    first, second = uuid4(), uuid4()

    assert TypeAdapter(EmailStr).validate_python(removed_email(first)) == removed_email(first)
    assert removed_email(first) != removed_email(second)
    assert removed_email(first).endswith("@example.com")


def _script() -> ScriptDirectory:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(config)


def _migration():
    import importlib.util

    spec = importlib.util.spec_from_file_location("mig_0050", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_0050_follows_0049_and_there_is_one_head():
    module = _migration()

    assert module.revision == "0050_team_member_removal"
    assert module.down_revision == "0049_staff_email_change_codes"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)
    assert _script().get_heads() == ["0052_pending_email_fingerprint"]


def test_migration_0050_is_additive_nullable_and_reversible():
    module = _migration()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE users (id VARCHAR(36) PRIMARY KEY, email VARCHAR(320))"))
        conn.execute(sa.text("INSERT INTO users (id, email) VALUES ('u1', 'old@example.com')"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        columns = {c["name"]: c for c in sa.inspect(conn).get_columns("users")}
        assert _NEW_COLUMNS <= set(columns)
        assert all(columns[name]["nullable"] for name in _NEW_COLUMNS)
        # An existing row keeps its data; the new columns read NULL (nothing removed or hidden).
        row = conn.execute(
            sa.text(
                "SELECT email, removed_at, professional_hidden_at, professional_created_by_invite "
                "FROM users"
            )
        ).one()
        assert tuple(row) == ("old@example.com", None, None, None)
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        assert not (_NEW_COLUMNS & {c["name"] for c in sa.inspect(conn).get_columns("users")})
    engine.dispose()


# --- B2.3: lists and mutations ignore the removed ---------------------------------------------


async def test_team_list_hides_removed_members(team_client):
    c, owner, db, headers, _ = team_client
    kept = await add_member(db, owner, password=None, name="Pessoa Que Fica")
    gone = await add_tombstone(db, owner, name="Pessoa Removida Sumida")

    response = await c.get("/doctor/team", headers=headers)

    assert response.status_code == 200, response.text
    ids = {row["user_id"] for row in response.json()}
    assert ids == {str(owner.id), str(kept.id)}
    assert str(gone.id) not in response.text
    assert "Pessoa Removida Sumida" not in response.text
    assert removed_email(gone.id) not in response.text


async def _roster(monkeypatch, *records):
    async def all_rows(tenant_id):
        return list(records)

    monkeypatch.setattr(secretaria_provisioning, "get_professionals", all_rows, raising=False)


async def test_professionals_list_drops_an_inactive_record_of_a_removed_person(
    team_client, monkeypatch
):
    c, owner, db, headers, _ = team_client
    live = await add_member(db, owner, password=None)
    gone = await add_tombstone(db, owner)
    orphan = uuid4()
    await _roster(
        monkeypatch,
        {"id": str(live.professional_id), "name": "Ativa", "is_active": True},
        {"id": str(gone.professional_id), "name": "Removida", "is_active": False},
        {"id": str(orphan), "name": "Sem Login", "is_active": False},
    )

    response = await c.get("/doctor/professionals?include_inactive=true", headers=headers)

    assert response.status_code == 200, response.text
    by_id = {item["id"]: item for item in response.json()["items"]}
    assert set(by_id) == {str(live.professional_id), str(orphan)}
    assert by_id[str(live.professional_id)]["linked_user_email"] == live.email
    assert removed_email(gone.id) not in response.text


async def test_professionals_list_lists_an_active_record_of_a_removed_person_as_without_login(
    team_client, monkeypatch
):
    """Only possible if somebody switched the record back on through the Hub API: it IS offered to
    patients, so the clinic must still see it - but never with the tombstone's address."""
    c, owner, db, headers, _ = team_client
    gone = await add_tombstone(db, owner)
    await _roster(
        monkeypatch, {"id": str(gone.professional_id), "name": "Religada", "is_active": True}
    )

    response = await c.get("/doctor/professionals?include_inactive=true", headers=headers)

    assert response.status_code == 200, response.text
    (item,) = response.json()["items"]
    assert item["id"] == str(gone.professional_id)
    assert item["linked_user_email"] is None
    assert item["invite_pending"] is False
    assert removed_email(gone.id) not in response.text


async def test_a_live_member_wins_over_a_tombstone_of_the_same_record(team_client, monkeypatch):
    c, owner, db, headers, _ = team_client
    shared = uuid4()
    await add_tombstone(db, owner, professional_id=shared)
    live = await add_member(db, owner, password=None, professional_id=shared)
    await _roster(monkeypatch, {"id": str(shared), "name": "Dupla", "is_active": False})

    response = await c.get("/doctor/professionals?include_inactive=true", headers=headers)

    (item,) = response.json()["items"]
    assert item["linked_user_email"] == live.email


async def test_secretaries_list_hides_removed(team_client):
    c, owner, db, headers, _ = team_client
    kept = await add_member(db, owner, password=None, role="secretary", professional_id=None)
    gone = await add_tombstone(db, owner, role="secretary", professional_id=None)

    response = await c.get("/doctor/secretaries", headers=headers)

    assert response.status_code == 200, response.text
    assert [item["user_id"] for item in response.json()["items"]] == [str(kept.id)]
    assert str(gone.id) not in response.text
    assert removed_email(gone.id) not in response.text


async def test_admin_user_counts_and_list_ignore_removed(team_client):
    c, owner, db, headers, _ = team_client
    await add_member(db, owner, password=None)
    gone = await add_tombstone(db, owner)
    admin = await admin_headers(c, db)
    tenant_id = str(owner.tenant_id)

    listed = (await c.get("/admin/tenants", headers=admin)).json()
    detail = (await c.get(f"/admin/tenants/{tenant_id}", headers=admin)).json()
    users = (await c.get("/admin/users?limit=100", headers=admin)).json()

    # owner + one live member + the admin (no clinic): the tombstone is none of them.
    assert next(t for t in listed["items"] if t["id"] == tenant_id)["users_count"] == 2
    assert detail["users_count"] == 2
    assert users["total"] == 3
    assert str(gone.id) not in {row["id"] for row in users["items"]}
    assert removed_email(gone.id) not in str(users)


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("patch", "management", {"is_manager": True}),
        ("post", "first-access/resend", None),
        ("post", "revoke", None),
        ("post", "restore", {"expected_version": 3}),
    ],
)
async def test_every_team_mutation_treats_a_removed_member_as_missing(
    team_client, method, path, body
):
    c, owner, db, headers, emails = team_client
    gone = await add_tombstone(db, owner)

    response = await getattr(c, method)(
        f"/doctor/team/{gone.id}/{path}", headers=headers, **({"json": body} if body else {})
    )

    assert response.status_code == 404, response.text
    assert response.json()["detail"] == "Team member not found"
    assert not emails


async def test_a_removed_persons_agenda_record_does_not_block_a_new_invitation(
    team_client, monkeypatch
):
    """The tombstone keeps its `professional_id` for the history; it must not read as "somebody
    already holds this agenda record" when the clinic invites that doctor again."""
    c, owner, db, headers, _ = team_client
    gone = await add_tombstone(db, owner)

    async def attach_same_record(tenant_id, *, name, specialty, about, **kwargs):
        return {"professional_id": str(gone.professional_id), "created": False}

    monkeypatch.setattr(secretaria_provisioning, "create_professional", attach_same_record)

    response = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Dra. Volta", "email": "volta@example.com", "role": "doctor"},
    )

    assert response.status_code == 201, response.text
    assert response.json()["member"]["professional_id"] == str(gone.professional_id)


# --- B2.4: the invitation remembers whether it created the agenda record ----------------------


async def fresh(db, user_id) -> User:
    """The row as the database has it now (the app and the test share one session)."""
    return await db.scalar(
        select(User).where(User.id == UUID(str(user_id))).execution_options(populate_existing=True)
    )


@pytest.mark.parametrize(
    ("answer", "expected"),
    [({"created": True}, True), ({"created": False}, False), ({}, None)],
)
async def test_invite_stores_whether_it_created_the_agenda_record(
    team_client, monkeypatch, answer, expected
):
    c, _, db, headers, _ = team_client

    async def create(tenant_id, *, name, specialty, about, **kwargs):
        return {"professional_id": str(uuid4()), **answer}

    monkeypatch.setattr(secretaria_provisioning, "create_professional", create)

    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Dra. Nova", "email": "nova@example.com", "role": "doctor"},
    )

    assert invited.status_code == 201, invited.text
    assert (
        await fresh(db, invited.json()["member"]["user_id"])
    ).professional_created_by_invite is (expected)


async def test_a_secretary_invite_has_no_agenda_record_to_remember(team_client):
    c, _, db, headers, _ = team_client

    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Desk", "email": "desk@example.com", "role": "secretary"},
    )

    row = await fresh(db, invited.json()["member"]["user_id"])
    assert row.professional_id is None
    assert row.professional_created_by_invite is None


@pytest.mark.parametrize("created", [True, False])
async def test_invite_of_an_existing_account_remembers_the_agenda_record_too(
    team_client, monkeypatch, created
):
    from brain_api.services.staff_accounts import adopt_user

    c, _, db, headers, _ = team_client
    other = Tenant(clinic_name="Clinic B")
    db.add(other)
    await db.flush()
    person = User(
        tenant_id=other.id,
        name="Person B",
        email="personb@example.com",
        role="doctor",
        password_hash=hash_password("PersonalTest9"),
    )
    db.add(person)
    await db.flush()
    await adopt_user(db, person)
    await db.commit()

    async def create(tenant_id, *, name, specialty, about, **kwargs):
        return {"professional_id": str(uuid4()), "created": created}

    monkeypatch.setattr(secretaria_provisioning, "create_professional", create)

    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Person A", "email": person.email, "role": "doctor"},
    )

    assert invited.status_code == 201, invited.text
    row = await fresh(db, invited.json()["member"]["user_id"])
    assert row.membership_pending is True
    assert row.professional_created_by_invite is created


async def never_activated_account(db, *, email="never@example.com", with_clinic=None):
    """A personal account that never got past its temporary password (what cancelling an
    invitation leaves behind when the person had no other clinic: the account stays, linked to
    nothing). `with_clinic` links it to a pending row of that clinic instead."""
    account = StaffAccount(
        email=email,
        name="Never Activated",
        password_hash=hash_password("OldTemporary1"),
        requires_password_change=True,
        temporary_password_expires_at=datetime.now(UTC) - timedelta(minutes=1),
    )
    db.add(account)
    await db.flush()
    if with_clinic is not None:
        db.add(
            User(
                tenant_id=with_clinic.id,
                account_id=account.id,
                name="Never Activated",
                email=email,
                role="doctor",
                password_hash=hash_password("OldTemporary1"),
                requires_password_change=True,
                temporary_password_expires_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
    await db.commit()
    return account


async def test_invite_reuses_a_never_activated_account_instead_of_a_membership_invite(
    team_client,
):
    c, owner, db, headers, emails = team_client
    await never_activated_account(db)

    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Never", "email": "never@example.com", "role": "secretary"},
    )

    assert invited.status_code == 201, invited.text
    member = invited.json()["member"]
    assert member["access_status"] == "pending_first_access"
    assert member["has_entered"] is False
    assert emails[-1]["template"] == "staff_temporary_password"
    assert emails[-1]["to"] == "never@example.com"
    row = await fresh(db, member["user_id"])
    assert row.requires_password_change is True
    assert row.membership_pending is False
    assert row.account_id is not None
    # The OLD temporary password is dead; the NEW one lets the person in to choose a password.
    credentials = {"email": "never@example.com"}
    old = await c.post("/auth/account/login", json={**credentials, "password": "OldTemporary1"})
    assert old.status_code == 401
    temporary = emails[-1]["variables"]["temporary_password"]
    login = await c.post("/auth/account/login", json={**credentials, "password": temporary})
    assert login.status_code == 200, login.text
    assert login.json()["requires_password_change"] is True
    done = await c.post(
        "/auth/first-access/complete",
        headers={"Authorization": f"Bearer {login.json()['access_token']}"},
        json={"new_password": "PersonalTest9"},
    )
    assert done.status_code == 200, done.text
    final = await c.post("/auth/account/login", json={**credentials, "password": "PersonalTest9"})
    assert final.status_code == 200, final.text
    assert [m["tenant_id"] for m in final.json()["memberships"]] == [str(owner.tenant_id)]


async def test_invite_to_an_activated_account_still_uses_the_membership_invite(team_client):
    from brain_api.services.staff_accounts import adopt_user

    c, _, db, headers, emails = team_client
    other = Tenant(clinic_name="Clinic B")
    db.add(other)
    await db.flush()
    person = User(
        tenant_id=other.id,
        name="Person B",
        email="personb@example.com",
        role="doctor",
        password_hash=hash_password("PersonalTest9"),
    )
    db.add(person)
    await db.flush()
    await adopt_user(db, person)
    await db.commit()

    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Person A", "email": person.email, "role": "secretary"},
    )

    assert invited.status_code == 201, invited.text
    assert emails[-1]["template"] == "staff_membership_invite"
    row = await fresh(db, invited.json()["member"]["user_id"])
    assert row.membership_pending is True
    assert row.requires_password_change is False


async def test_invite_to_a_never_activated_account_with_another_clinic_uses_the_membership_invite(
    team_client,
):
    c, _, db, headers, emails = team_client
    other = Tenant(clinic_name="Clinic B")
    db.add(other)
    await db.flush()
    account = await never_activated_account(db, with_clinic=other)

    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Never", "email": account.email, "role": "secretary"},
    )

    assert invited.status_code == 201, invited.text
    assert emails[-1]["template"] == "staff_membership_invite"
    row = await fresh(db, invited.json()["member"]["user_id"])
    assert row.membership_pending is True


# --- B2.5: revoking hides the doctor from patients, giving access back shows them again -------


def agenda(outcome, **flags):
    return ProfessionalActiveResult(outcome, **flags)


async def two_clinic_person(db, owner, **values):
    """One personal account with a row in the owner's clinic (A) and one in another clinic (B)."""
    from brain_api.services.staff_accounts import adopt_user

    user = await add_member(db, owner, **values)
    account = await adopt_user(db, user)
    other_clinic = Tenant(clinic_name="Fictional B")
    db.add(other_clinic)
    await db.flush()
    other = User(
        tenant_id=other_clinic.id,
        account_id=account.id,
        email=user.email,
        name=user.name,
        password_hash="!account-managed",
        role="doctor",
        professional_id=uuid4(),
    )
    db.add(other)
    await db.commit()
    return user, other, account


async def account_login_and_select(c, email, *rows, password="PersonalTest9"):
    login = await c.post("/auth/account/login", json={"email": email, "password": password})
    assert login.status_code == 200, login.text
    proof = {"Authorization": f"Bearer {login.json()['account_token']}"}
    picks = [
        await c.post("/auth/account/select", headers=proof, json={"user_id": str(row.id)})
        for row in rows
    ]
    return login, picks


async def test_revoke_hides_the_agenda_record_before_revoking_and_records_it(
    team_client, agenda_visibility
):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)

    response = await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["access_status"] == "revoked"
    assert agenda_visibility.calls == [
        {
            "tenant_id": owner.tenant_id,
            "professional_id": doctor.professional_id,
            "active": False,
            "only_if_unconfigured_invitee": False,
        }
    ]
    assert (await fresh(db, doctor.id)).professional_hidden_at is not None


@pytest.mark.parametrize(
    "outcome",
    [agenda(ACTIVE_UNAVAILABLE), agenda(ACTIVE_REFUSED, refusal="professional_limit_reached")],
)
async def test_revoke_fails_closed_when_secretaria_is_unreachable(
    team_client, agenda_visibility, outcome
):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)
    token = (
        await c.post("/auth/token", json={"email": doctor.email, "password": "PersonalTest9"})
    ).json()["access_token"]
    version = doctor.credential_version
    agenda_visibility.result = outcome

    response = await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)

    assert response.status_code == 502, response.text
    assert response.json() == {"detail": "secretaria_unavailable"}
    row = await fresh(db, doctor.id)
    assert row.access_revoked_at is None
    assert row.credential_version == version
    assert row.professional_hidden_at is None
    # Nothing changed: the doctor's own session is still good (and still visible to patients).
    assert (
        await c.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    ).status_code == 200


async def test_revoke_of_an_already_inactive_record_leaves_no_mark(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)
    agenda_visibility.result = agenda(ACTIVE_OK, was_active=False, is_active=False, changed=False)

    response = await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)

    assert response.status_code == 200, response.text
    row = await fresh(db, doctor.id)
    assert row.access_revoked_at is not None
    assert row.professional_hidden_at is None


async def test_revoke_goes_on_when_the_record_is_not_the_clinics_any_more(
    team_client, agenda_visibility
):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)
    agenda_visibility.result = agenda(ACTIVE_NOT_FOUND)

    response = await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)

    assert response.status_code == 200, response.text
    row = await fresh(db, doctor.id)
    assert row.access_revoked_at is not None
    assert row.professional_hidden_at is None


async def test_revoke_without_an_agenda_record_does_not_call_secretaria(
    team_client, agenda_visibility
):
    c, owner, db, headers, _ = team_client
    desk = await add_member(db, owner, password=None, role="secretary", professional_id=None)

    response = await c.post(f"/doctor/team/{desk.id}/revoke", headers=headers)

    assert response.status_code == 200, response.text
    assert response.json()["access_status"] == "revoked"
    assert agenda_visibility.calls == []


async def test_revoking_twice_calls_secretaria_once(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)

    first = await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)
    second = await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)

    assert first.status_code == second.status_code == 200
    assert second.json()["access_status"] == "revoked"
    assert len(agenda_visibility.calls) == 1


@pytest.mark.parametrize(
    ("created", "shell_only_per_call"),
    [(True, [False]), (False, []), (None, [True])],
)
async def test_revoking_an_invitee_follows_what_the_invitation_did_to_the_agenda(
    team_client, agenda_visibility, created, shell_only_per_call
):
    """Never entered: a record the invitation CREATED is hidden; one that already existed is not
    touched; an invitation older than the memory of it hides only an unconfigured shell."""
    c, owner, db, headers, _ = team_client
    invitee = await add_member(
        db,
        owner,
        password=None,
        requires_password_change=True,
        professional_created_by_invite=created,
    )

    response = await c.post(f"/doctor/team/{invitee.id}/revoke", headers=headers)

    assert response.status_code == 200, response.text
    assert [c["only_if_unconfigured_invitee"] for c in agenda_visibility.calls] == (
        shell_only_per_call
    )


async def test_restore_reactivates_only_what_the_revoke_hid(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)
    revoked = (await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)).json()

    restored = await c.post(
        f"/doctor/team/{doctor.id}/restore",
        headers=headers,
        json={"expected_version": revoked["access_version"]},
    )

    assert restored.status_code == 200, restored.text
    assert restored.json()["access_status"] == "active"
    assert restored.json()["professional_reactivation"] is None
    assert [call["active"] for call in agenda_visibility.calls] == [False, True]
    assert agenda_visibility.calls[1]["professional_id"] == doctor.professional_id
    assert (await fresh(db, doctor.id)).professional_hidden_at is None


async def test_restore_leaves_a_record_the_clinic_had_already_turned_off(
    team_client, agenda_visibility
):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)
    agenda_visibility.result = agenda(ACTIVE_OK, was_active=False, is_active=False, changed=False)
    revoked = (await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)).json()

    restored = await c.post(
        f"/doctor/team/{doctor.id}/restore",
        headers=headers,
        json={"expected_version": revoked["access_version"]},
    )

    assert restored.status_code == 200, restored.text
    assert restored.json()["access_status"] == "active"
    assert [call["active"] for call in agenda_visibility.calls] == [False]


async def test_restore_gives_access_back_even_when_the_plan_refuses(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)
    revoked = (await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)).json()
    agenda_visibility.queue = [agenda(ACTIVE_REFUSED, refusal="professional_limit_reached")]

    restored = await c.post(
        f"/doctor/team/{doctor.id}/restore",
        headers=headers,
        json={"expected_version": revoked["access_version"]},
    )

    assert restored.status_code == 200, restored.text
    assert restored.json()["access_status"] == "active"
    assert restored.json()["professional_reactivation"] == "refused"
    assert (await fresh(db, doctor.id)).professional_hidden_at is None
    entered = await c.post("/auth/token", json={"email": doctor.email, "password": "PersonalTest9"})
    assert entered.status_code == 200


async def test_restore_reports_unavailable_and_keeps_the_mark(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    doctor = await add_member(db, owner)
    revoked = (await c.post(f"/doctor/team/{doctor.id}/revoke", headers=headers)).json()
    agenda_visibility.queue = [agenda(ACTIVE_UNAVAILABLE)]
    body = {"expected_version": revoked["access_version"]}

    restored = await c.post(f"/doctor/team/{doctor.id}/restore", headers=headers, json=body)

    assert restored.status_code == 200, restored.text
    assert restored.json()["access_status"] == "active"
    assert restored.json()["professional_reactivation"] == "unavailable"
    assert (await fresh(db, doctor.id)).professional_hidden_at is not None
    # Asking again (the same click, once secretarIA is back) finishes the job.
    again = await c.post(f"/doctor/team/{doctor.id}/restore", headers=headers, json=body)
    assert again.status_code == 200, again.text
    assert again.json()["professional_reactivation"] is None
    assert [call["active"] for call in agenda_visibility.calls] == [False, True, True]
    assert (await fresh(db, doctor.id)).professional_hidden_at is None


async def test_revoke_in_one_clinic_leaves_the_other_untouched(
    team_client, staff_accounts_enabled, agenda_visibility
):
    c, owner, db, headers, _ = team_client
    user, other, account = await two_clinic_person(db, owner)
    _, before = await account_login_and_select(c, user.email, user, other)
    assert [r.status_code for r in before] == [200, 200]
    b_token = before[1].json()["access_token"]
    snapshot = (
        account.password_hash,
        account.credential_version,
        other.credential_version,
        other.professional_id,
    )

    response = await c.post(f"/doctor/team/{user.id}/revoke", headers=headers)

    assert response.status_code == 200, response.text
    assert [call["professional_id"] for call in agenda_visibility.calls] == [user.professional_id]
    other_row, account_row = (
        await fresh(db, other.id),
        await db.get(StaffAccount, account.id, populate_existing=True),
    )
    assert other_row.access_revoked_at is None
    assert other_row.professional_hidden_at is None
    assert (
        account_row.password_hash,
        account_row.credential_version,
        other_row.credential_version,
        other_row.professional_id,
    ) == snapshot
    assert (
        await c.get("/auth/me", headers={"Authorization": f"Bearer {b_token}"})
    ).status_code == 200
    _, after = await account_login_and_select(c, user.email, user, other)
    assert after[0].status_code == 403
    assert after[0].json()["detail"] == "membership_revoked"
    assert after[1].status_code == 200


# --- B2.6: DELETE /doctor/team/{user_id} - remove from the clinic / cancel an invitation ------


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def token_of(c, email, password="PersonalTest9"):
    response = await c.post("/auth/token", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


async def invite_secretary(c, headers, email, name="Desk"):
    response = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": name, "email": email, "role": "secretary"},
    )
    assert response.status_code == 201, response.text
    return response.json()["member"]


async def test_remove_tombstones_the_row_and_frees_the_identity(team_client, agenda_visibility):
    c, owner, db, headers, emails = team_client
    member = await add_member(db, owner, email="gone@example.com", name="Dra. Que Sai")
    member.avatar_image = b"synthetic-avatar-bytes"
    member.avatar_mime = "image/png"
    await db.commit()
    token = await token_of(c, "gone@example.com")
    version, member_id, professional_id = (
        member.credential_version,
        member.id,
        member.professional_id,
    )

    response = await c.delete(f"/doctor/team/{member_id}", headers=headers)

    assert response.status_code == 204, response.text
    assert response.content == b""
    row = await fresh(db, member_id)
    assert row.removed_at is not None
    assert row.access_revoked_at is not None
    assert row.credential_version > version
    assert row.email == removed_email(member_id)
    assert row.account_id is None
    assert row.password_hash == "!removed"
    assert not verify_password("PersonalTest9", row.password_hash)
    assert row.avatar_mime is None
    assert await db.scalar(select(User.avatar_image).where(User.id == member_id)) is None
    # The history stays: who it was, what role, and which agenda record.
    assert (row.name, row.role, row.professional_id) == ("Dra. Que Sai", "doctor", professional_id)
    # The identity is free again: nobody holds the e-mail.
    assert await db.scalar(select(User.id).where(User.email == "gone@example.com")) is None
    assert [
        (call["active"], call["only_if_unconfigured_invitee"]) for call in agenda_visibility.calls
    ] == [(False, False)]
    assert (await c.get("/auth/me", headers=bearer(token))).status_code == 401
    assert str(member_id) not in (await c.get("/doctor/team", headers=headers)).text
    assert not emails


async def test_remove_is_idempotent(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    member = await add_member(db, owner)

    first = await c.delete(f"/doctor/team/{member.id}", headers=headers)
    second = await c.delete(f"/doctor/team/{member.id}", headers=headers)

    assert first.status_code == second.status_code == 204
    assert len(agenda_visibility.calls) == 1


async def test_remove_protections(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    victim = await add_member(db, owner)
    manager = await add_member(db, owner, is_manager=True)
    plain_doctor = await add_member(db, owner)
    desk = await add_member(db, owner, role="secretary", professional_id=None)
    other_clinic = Tenant(clinic_name="Fictional B")
    db.add(other_clinic)
    await db.flush()
    stranger = User(
        tenant_id=other_clinic.id,
        name="Stranger",
        email="stranger@example.com",
        role="doctor",
        password_hash="!x",
    )
    db.add(stranger)
    await db.commit()

    owner_target = await c.delete(f"/doctor/team/{owner.id}", headers=headers)
    manager_headers = bearer(await token_of(c, manager.email))
    self_target = await c.delete(f"/doctor/team/{manager.id}", headers=manager_headers)
    other_clinic_target = await c.delete(f"/doctor/team/{stranger.id}", headers=headers)

    assert (owner_target.status_code, owner_target.json()["detail"]) == (
        409,
        "clinic_owner_protected",
    )
    assert (self_target.status_code, self_target.json()["detail"]) == (409, "cannot_remove_self")
    assert (other_clinic_target.status_code, other_clinic_target.json()["detail"]) == (
        404,
        "Team member not found",
    )
    for caller in (plain_doctor, desk):
        refused = await c.delete(
            f"/doctor/team/{victim.id}", headers=bearer(await token_of(c, caller.email))
        )
        assert (refused.status_code, refused.json()["detail"]) == (403, "team_manager_required")
    assert agenda_visibility.calls == []
    for untouched in (victim, manager, stranger):
        assert (await fresh(db, untouched.id)).removed_at is None


async def test_remove_refuses_the_last_working_manager(team_client):
    """`last_manager_protected` cannot be reached through HTTP (whoever asks is one more working
    manager), so the guard is exercised on the service: the actor's personal account is disabled,
    so it does not count, and the owner is not working."""
    c, owner, db, headers, _ = team_client
    from brain_api.api.deps import Principal
    from brain_api.services import team as team_service
    from brain_api.services.staff_accounts import adopt_user

    actor = await add_member(db, owner, is_manager=True)
    account = await adopt_user(db, actor)
    account.disabled_at = datetime.now(UTC)
    target = await add_member(db, owner, is_manager=True)
    owner.access_revoked_at = datetime.now(UTC)
    await db.commit()
    principal = Principal(
        user_id=str(actor.id),
        tenant_id=owner.tenant_id,
        role="doctor",
        is_manager=True,
        credential_version=actor.credential_version,
    )

    with pytest.raises(HTTPException) as refused:
        await team_service.remove_member(db, principal, target.id)

    assert (refused.value.status_code, refused.value.detail) == (409, "last_manager_protected")
    assert (await fresh(db, target.id)).removed_at is None


async def test_remove_fails_closed_when_secretaria_is_unreachable(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    member = await add_member(db, owner)
    token = await token_of(c, member.email)
    version, email = member.credential_version, member.email
    agenda_visibility.result = agenda(ACTIVE_UNAVAILABLE)

    response = await c.delete(f"/doctor/team/{member.id}", headers=headers)

    assert response.status_code == 502, response.text
    assert response.json() == {"detail": "secretaria_unavailable"}
    row = await fresh(db, member.id)
    assert (row.removed_at, row.access_revoked_at, row.credential_version, row.email) == (
        None,
        None,
        version,
        email,
    )
    assert (await c.get("/auth/me", headers=bearer(token))).status_code == 200


async def test_remove_someone_who_entered_always_deactivates(team_client, agenda_visibility):
    c, owner, db, headers, _ = team_client
    member = await add_member(db, owner, professional_created_by_invite=False)

    response = await c.delete(f"/doctor/team/{member.id}", headers=headers)

    assert response.status_code == 204, response.text
    assert [
        (call["active"], call["only_if_unconfigured_invitee"]) for call in agenda_visibility.calls
    ] == [(False, False)]
    assert (await fresh(db, member.id)).professional_id == member.professional_id


async def test_cancel_invite_of_a_record_the_invite_created_deactivates_it(
    team_client, agenda_visibility
):
    c, owner, db, headers, _ = team_client
    invitee = await add_member(
        db, owner, password=None, requires_password_change=True, professional_created_by_invite=True
    )

    response = await c.delete(f"/doctor/team/{invitee.id}", headers=headers)

    assert response.status_code == 204, response.text
    assert [
        (call["active"], call["only_if_unconfigured_invitee"]) for call in agenda_visibility.calls
    ] == [(False, False)]
    assert (await fresh(db, invitee.id)).professional_id == invitee.professional_id


async def test_cancel_invite_of_a_preexisting_record_leaves_it_and_drops_the_link(
    team_client, agenda_visibility
):
    c, owner, db, headers, _ = team_client
    invitee = await add_member(
        db,
        owner,
        password=None,
        requires_password_change=True,
        professional_created_by_invite=False,
    )

    response = await c.delete(f"/doctor/team/{invitee.id}", headers=headers)

    assert response.status_code == 204, response.text
    assert agenda_visibility.calls == []
    row = await fresh(db, invitee.id)
    assert row.removed_at is not None
    assert row.professional_id is None


@pytest.mark.parametrize(
    ("still_active", "link_kept"),
    [(True, False), (False, True)],
)
async def test_cancel_legacy_invite_uses_the_unconfigured_shell_rule(
    team_client, agenda_visibility, still_active, link_kept
):
    c, owner, db, headers, _ = team_client
    invitee = await add_member(
        db, owner, password=None, requires_password_change=True, professional_created_by_invite=None
    )
    agenda_visibility.result = agenda(
        ACTIVE_OK, was_active=still_active, is_active=still_active, changed=False
    )
    record = invitee.professional_id

    response = await c.delete(f"/doctor/team/{invitee.id}", headers=headers)

    assert response.status_code == 204, response.text
    assert [
        (call["active"], call["only_if_unconfigured_invitee"]) for call in agenda_visibility.calls
    ] == [(False, True)]
    row = await fresh(db, invitee.id)
    assert (row.professional_id == record) is link_kept
    assert (row.professional_id is None) is not link_kept


async def test_cancel_invite_removes_the_pending_membership_invite(team_client):
    from brain_api.services.staff_accounts import adopt_user

    c, owner, db, headers, emails = team_client
    other = Tenant(clinic_name="Clinic B")
    db.add(other)
    await db.flush()
    person = User(
        tenant_id=other.id,
        name="Person B",
        email="personb@example.com",
        role="doctor",
        password_hash=hash_password("PersonalTest9"),
    )
    db.add(person)
    await db.flush()
    await adopt_user(db, person)
    await db.commit()
    member = await invite_secretary(c, headers, person.email, name="Person A")
    member_id = UUID(member["user_id"])
    assert (
        await db.scalar(
            select(func.count())
            .select_from(StaffMembershipInvite)
            .where(StaffMembershipInvite.user_id == member_id)
        )
        == 1
    )

    response = await c.delete(f"/doctor/team/{member_id}", headers=headers)

    assert response.status_code == 204, response.text
    assert (
        await db.scalar(
            select(func.count())
            .select_from(StaffMembershipInvite)
            .where(StaffMembershipInvite.user_id == member_id)
        )
        == 0
    )
    # The link in the e-mail already sent is dead too: the person cannot accept it any more.
    login = await c.post(
        "/auth/account/login", json={"email": person.email, "password": "PersonalTest9"}
    )
    link_token = emails[-1]["variables"]["link"].split("invite=")[1]
    accept = await c.post(
        "/auth/account/invites/accept",
        headers=bearer(login.json()["account_token"]),
        json={"token": link_token},
    )
    assert accept.status_code == 404


async def test_removed_never_activated_account_loses_its_temporary_password(team_client):
    c, owner, db, headers, emails = team_client
    member = await invite_secretary(c, headers, "temp@example.com")
    temporary = emails[-1]["variables"]["temporary_password"]
    assert (
        await c.post(
            "/auth/account/login", json={"email": "temp@example.com", "password": temporary}
        )
    ).status_code == 200

    response = await c.delete(f"/doctor/team/{member['user_id']}", headers=headers)

    assert response.status_code == 204, response.text
    for path in ("/auth/account/login", "/auth/token"):
        refused = await c.post(path, json={"email": "temp@example.com", "password": temporary})
        assert refused.status_code == 401, (path, refused.text)


async def test_removal_never_touches_the_other_clinic(
    team_client, staff_accounts_enabled, agenda_visibility
):
    c, owner, db, headers, _ = team_client
    user, other, account = await two_clinic_person(db, owner)
    email, record = user.email, user.professional_id  # the row's own e-mail changes on removal
    login, picks = await account_login_and_select(c, email, user, other)
    assert [r.status_code for r in picks] == [200, 200]
    snapshot = (
        account.password_hash,
        account.credential_version,
        other.credential_version,
        other.professional_id,
        other.email,
    )

    response = await c.delete(f"/doctor/team/{user.id}", headers=headers)

    assert response.status_code == 204, response.text
    assert [call["professional_id"] for call in agenda_visibility.calls] == [record]
    other_row = await fresh(db, other.id)
    account_row = await db.get(StaffAccount, account.id, populate_existing=True)
    assert other_row.removed_at is None and other_row.access_revoked_at is None
    assert (
        account_row.password_hash,
        account_row.credential_version,
        other_row.credential_version,
        other_row.professional_id,
        other_row.email,
    ) == snapshot
    login, picks = await account_login_and_select(c, email, user, other)
    assert [m["user_id"] for m in login.json()["memberships"]] == [str(other.id)]
    assert [r.status_code for r in picks] == [404, 200]
    assert (
        await c.get("/auth/me", headers=bearer(picks[1].json()["access_token"]))
    ).status_code == 200
    # The clinic B list never knew clinic A's row.
    assert (
        await db.scalar(
            select(func.count()).select_from(User).where(User.tenant_id == other.tenant_id)
        )
        == 1
    )


async def test_removing_forgets_the_remembered_clinic(team_client, staff_accounts_enabled):
    c, owner, db, headers, _ = team_client
    user, other, account = await two_clinic_person(db, owner)
    email = user.email  # the row's own e-mail changes on removal; the account's does not
    first = await c.post("/auth/account/login", json={"email": email, "password": "PersonalTest9"})
    remember = await c.post(
        "/auth/account/select",
        headers=bearer(first.json()["account_token"]),
        json={"user_id": str(user.id), "remember": True},
    )
    assert remember.status_code == 200

    assert (await c.delete(f"/doctor/team/{user.id}", headers=headers)).status_code == 204

    login = await c.post("/auth/account/login", json={"email": email, "password": "PersonalTest9"})
    assert login.status_code == 200, login.text
    assert login.json()["preferred_user_id"] is None
    assert login.json()["selection_state"] == "selection_required"
    assert login.json()["clinical_session"] is None


async def test_reinvite_after_removal_lets_a_never_activated_person_in(team_client):
    c, owner, db, headers, emails = team_client
    first = await invite_secretary(c, headers, "again@example.com")
    first_password = emails[-1]["variables"]["temporary_password"]
    assert (await c.delete(f"/doctor/team/{first['user_id']}", headers=headers)).status_code == 204

    second = await invite_secretary(c, headers, "again@example.com")

    assert second["user_id"] != first["user_id"]
    assert second["access_status"] == "pending_first_access"
    second_password = emails[-1]["variables"]["temporary_password"]
    assert second_password != first_password
    credentials = {"email": "again@example.com"}
    old = await c.post("/auth/account/login", json={**credentials, "password": first_password})
    assert old.status_code == 401
    login = await c.post("/auth/account/login", json={**credentials, "password": second_password})
    assert login.status_code == 200, login.text
    assert login.json()["requires_password_change"] is True
    done = await c.post(
        "/auth/first-access/complete",
        headers=bearer(login.json()["access_token"]),
        json={"new_password": "PersonalTest9"},
    )
    assert done.status_code == 200, done.text
    final = await c.post("/auth/account/login", json={**credentials, "password": "PersonalTest9"})
    assert [m["user_id"] for m in final.json()["memberships"]] == [second["user_id"]]
    assert (await c.get("/doctor/team", headers=headers)).json().__len__() == 2  # owner + new row


async def test_reinvite_after_removal_of_an_activated_person_via_membership_invite(team_client):
    from brain_api.services.staff_accounts import adopt_user

    c, owner, db, headers, emails = team_client
    other = Tenant(clinic_name="Clinic B")
    db.add(other)
    await db.flush()
    person = User(
        tenant_id=other.id,
        name="Person B",
        email="personb@example.com",
        role="doctor",
        password_hash=hash_password("PersonalTest9"),
    )
    db.add(person)
    await db.flush()
    await adopt_user(db, person)
    await db.commit()
    credentials = {"email": person.email, "password": "PersonalTest9"}
    first = await invite_secretary(c, headers, person.email, name="Person A")
    login = await c.post("/auth/account/login", json=credentials)
    accepted = await c.post(
        "/auth/account/invites/accept",
        headers=bearer(login.json()["account_token"]),
        json={"token": emails[-1]["variables"]["link"].split("invite=")[1]},
    )
    assert accepted.status_code == 200, accepted.text
    assert (await c.delete(f"/doctor/team/{first['user_id']}", headers=headers)).status_code == 204

    second = await invite_secretary(c, headers, person.email, name="Person A")

    assert second["user_id"] != first["user_id"]
    assert second["access_status"] == "pending_first_access"
    assert (await fresh(db, second["user_id"])).membership_pending is True
    assert emails[-1]["template"] == "staff_membership_invite"


async def test_removed_person_gets_no_email(team_client, mail_spy):
    c, owner, db, headers, emails = team_client
    member = await add_member(db, owner)
    invitee = await add_member(db, owner, password=None, requires_password_change=True)

    for target in (member, invitee):
        assert (await c.delete(f"/doctor/team/{target.id}", headers=headers)).status_code == 204

    assert not emails
    assert mail_spy.calls == []


async def test_removed_person_with_no_other_clinic_gets_a_clean_refusal(
    team_client, staff_accounts_enabled
):
    """SPEC 9.13: whoever only belonged to this clinic and still has the old e-mail/password.

    Never a 500, and nothing that says the row ever existed. The exact answers are recorded in
    `tasks/TASK-124/results/implementer-b2.md`."""
    from brain_api.services.staff_accounts import adopt_user

    c, owner, db, headers, emails = team_client
    activated = await add_member(db, owner, email="activated@example.com")
    await adopt_user(db, activated)
    legacy = await add_member(db, owner, email="legacy@example.com")  # no personal account
    invited = await invite_secretary(c, headers, "invited@example.com")
    invited_password = emails[-1]["variables"]["temporary_password"]
    logins = {
        "activated@example.com": "PersonalTest9",
        "legacy@example.com": "PersonalTest9",
        "invited@example.com": invited_password,
    }
    for target in (activated.id, legacy.id, UUID(invited["user_id"])):
        assert (await c.delete(f"/doctor/team/{target}", headers=headers)).status_code == 204

    answers = {}
    for email, password in logins.items():
        for path in ("/auth/account/login", "/auth/token"):
            response = await c.post(path, json={"email": email, "password": password})
            answers[(email, path)] = (response.status_code, response.json())

    assert all(status < 500 for status, _ in answers.values()), answers
    # Legacy login (/auth/token): the same refusal as any wrong password, whoever the person was.
    for email in logins:
        assert answers[(email, "/auth/token")] == (401, {"detail": "Credenciais inválidas"})
    # Account login: an activated account that lost its only clinic still proves who it is, but
    # has no clinic to enter; one that never activated, or never had an account, is refused.
    status, body = answers[("activated@example.com", "/auth/account/login")]
    assert status == 200
    assert body["memberships"] == []
    assert body["clinical_session"] is None
    assert body["selection_state"] == "selection_required"
    for email in ("legacy@example.com", "invited@example.com"):
        assert answers[(email, "/auth/account/login")] == (401, {"detail": "Credenciais inválidas"})


# --- B2.7: notices and internal reads skip the revoked and the removed ------------------------


def pair_key(monkeypatch):
    """Let the test call the secretarIA-only routes: the pair key is the internal gate."""
    fake = SimpleNamespace(SECRETARIA_API_KEY="pair-key", SECRETARIA_API_KEY_PREVIOUS="")
    monkeypatch.setattr(internal_api, "get_settings", lambda: fake)
    return {"X-Internal-Api-Key": "pair-key"}


async def test_professional_emails_skip_revoked_and_removed(team_client, monkeypatch):
    c, owner, db, headers, _ = team_client
    key = pair_key(monkeypatch)
    await add_member(db, owner, email="active@example.com")
    await add_member(db, owner, email="revoked@example.com", access_revoked_at=datetime.now(UTC))
    gone = await add_tombstone(db, owner)
    ghost = await add_tombstone(db, owner, revoked=False)  # removed, but not revoked
    # Someone who has not entered yet is still somebody secretarIA may mail: as before.
    await add_member(
        db, owner, email="invitee@example.com", password=None, requires_password_change=True
    )

    response = await c.get(f"/internal/tenants/{owner.tenant_id}/professional-emails", headers=key)

    assert response.status_code == 200, response.text
    assert {item["email"] for item in response.json()["items"]} == {
        "active@example.com",
        "invitee@example.com",
    }
    for row in (gone, ghost):
        assert removed_email(row.id) not in response.text
        assert str(row.professional_id) not in response.text


async def test_staff_roles_and_active_managers_ignore_removed(team_client, monkeypatch):
    from brain_api.services import team as team_service

    c, owner, db, headers, _ = team_client
    key = pair_key(monkeypatch)
    # Not revoked on purpose: only `removed_at` keeps these two out.
    await add_tombstone(db, owner, revoked=False, role="secretary", professional_id=None)
    ghost_manager = await add_tombstone(db, owner, revoked=False, role="manager", is_manager=True)

    roles = await team_service.active_staff_roles(db, owner.tenant_id)
    managers = await team_service.active_managers(db, owner.tenant_id)
    answer = await c.get(f"/internal/tenants/{owner.tenant_id}/staff-roles", headers=key)

    assert roles == ["doctor"]
    assert [m.id for m in managers] == [owner.id]
    assert ghost_manager.id not in [m.id for m in managers]
    assert answer.status_code == 200, answer.text
    assert answer.json()["roles"] == ["doctor"]


async def test_removed_row_is_invisible_to_every_listing(team_client, monkeypatch):
    """The audit: every route that lists people, with one removed row that is ALSO revoked (what
    `remove_member` leaves) and one that is removed only. Neither may show up anywhere."""
    c, owner, db, headers, _ = team_client
    key = pair_key(monkeypatch)
    admin = await admin_headers(c, db)
    await add_member(db, owner, password=None, name="Pessoa Que Fica Sintetica")
    await add_member(
        db, owner, password=None, role="secretary", professional_id=None, name="Secretaria Fica"
    )
    account = StaffAccount(
        email="ghost-account@example.com", name="Conta Fantasma", password_hash="!"
    )
    db.add(account)
    await db.flush()
    gone = await add_tombstone(db, owner, name="Lapide Sintetica Sumida")
    gone_desk = await add_tombstone(
        db, owner, role="secretary", professional_id=None, name="Lapide Secretaria Sumida"
    )
    ghost = await add_tombstone(
        db, owner, revoked=False, account_id=account.id, name="Fantasma Sintetico Sumido"
    )
    await _roster(
        monkeypatch,
        {"id": str(gone.professional_id), "name": "Lapide Sintetica Sumida", "is_active": False},
        {"id": str(ghost.professional_id), "name": "Fantasma Sintetico Sumido", "is_active": False},
    )
    tenant_id = owner.tenant_id
    routes = {
        "team": ("/doctor/team", headers),
        "professionals": ("/doctor/professionals?include_inactive=true", headers),
        "secretaries": ("/doctor/secretaries", headers),
        "professional-emails": (f"/internal/tenants/{tenant_id}/professional-emails", key),
        "professional-accounts": (f"/internal/tenants/{tenant_id}/professional-accounts", key),
        "staff-roles": (f"/internal/tenants/{tenant_id}/staff-roles", key),
        "admin-tenant": (f"/admin/tenants/{tenant_id}", admin),
        "admin-tenants": ("/admin/tenants", admin),
        "admin-users": ("/admin/users?limit=100", admin),
    }
    needles = [
        "Lapide Sintetica Sumida",
        "Lapide Secretaria Sumida",
        "Fantasma Sintetico Sumido",
        "ghost-account@example.com",
        "Conta Fantasma",
    ]
    for row in (gone, gone_desk, ghost):
        needles += [removed_email(row.id), str(row.id)]
    needles += [str(gone.professional_id), str(ghost.professional_id), str(account.id)]

    for name, (path, route_headers) in routes.items():
        response = await c.get(path, headers=route_headers)
        assert response.status_code == 200, (name, response.text)
        for needle in needles:
            assert needle not in response.text, (name, needle)
    # The live people are there: the audit is not passing on empty answers.
    assert "Pessoa Que Fica Sintetica" in (await c.get("/doctor/team", headers=headers)).text
    assert "Secretaria Fica" in (await c.get("/doctor/secretaries", headers=headers)).text
