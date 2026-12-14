"""TASK-124: taking someone off the clinic's team, hiding a revoked doctor from patients,
and the "has this person already entered the Portal" flag.

Runs on the same fixtures as `test_team.py` (`team_client`: an owner who is logged in, in-memory
SQLite, no network); the secretarIA call that hides/shows an agenda record is the autouse
`agenda_visibility` spy from `tests/conftest.py`.
"""

import pathlib
from datetime import UTC, datetime
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from pydantic import EmailStr, TypeAdapter

from brain_api.core.security import hash_password
from brain_api.models import User
from brain_api.services import secretaria_provisioning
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


async def add_tombstone(db, owner, **values):
    """A removed person's row the way `remove_member` leaves it, written straight to the DB."""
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
        access_revoked_at=now,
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


def test_migration_0050_is_the_single_head():
    module = _migration()

    assert module.revision == "0050_team_member_removal"
    assert module.down_revision == "0049_staff_email_change_codes"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)
    assert _script().get_heads() == ["0050_team_member_removal"]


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
