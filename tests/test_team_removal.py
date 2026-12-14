"""TASK-124: taking someone off the clinic's team, hiding a revoked doctor from patients,
and the "has this person already entered the Portal" flag.

Runs on the same fixtures as `test_team.py` (`team_client`: an owner who is logged in, in-memory
SQLite, no network); the secretarIA call that hides/shows an agenda record is the autouse
`agenda_visibility` spy from `tests/conftest.py`.
"""

import pathlib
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
