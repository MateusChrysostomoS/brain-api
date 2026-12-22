"""TASK-124 independent tester - J8: migration 0050 (`removed_at`, `professional_hidden_at`,
`professional_created_by_invite` on `users`).

Hermetic, like the repo's other migration tests: the migration FILE is loaded and run against an
OLD-shaped `users` table on in-memory SQLite. The shape of the old table is taken from the ORM
model itself (every column but the three new ones), so a column the model gained and the migration
forgot would show.
"""

import importlib.util
import pathlib

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from brain_api.core.database import Base
from brain_api.models import User

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "versions" / "0050_team_member_removal.py"
NEW = {"removed_at", "professional_hidden_at", "professional_created_by_invite"}


def load():
    spec = importlib.util.spec_from_file_location("mig_0050_tester", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def script() -> ScriptDirectory:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(config)


def old_users_table(conn) -> None:
    """`users` as the previous release had it: today's whole schema (real defaults, indexes) with
    the three new columns taken away again, so only what the migration adds is missing."""
    Base.metadata.create_all(conn)
    for name in sorted(NEW):
        conn.execute(sa.text(f"ALTER TABLE users DROP COLUMN {name}"))


def columns_of(conn) -> dict[str, dict]:
    return {c["name"]: c for c in sa.inspect(conn).get_columns("users")}


def test_the_revision_follows_0049_and_there_is_one_head():
    module = load()
    assert module.revision == "0050_team_member_removal"
    assert module.down_revision == "0049_staff_email_change_codes"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)
    directory = script()
    assert directory.get_heads() == ["0052_pending_email_fingerprint"]
    assert directory.get_revision("0050_team_member_removal").down_revision == (
        "0049_staff_email_change_codes"
    )
    assert directory.get_revision("0049_staff_email_change_codes") is not None


def test_the_model_declares_the_three_columns_nullable_and_the_right_types():
    table = User.__table__
    for name in ("removed_at", "professional_hidden_at"):
        assert table.c[name].nullable is True
        assert table.c[name].type.timezone is True
        assert table.c[name].server_default is None
    flag = table.c["professional_created_by_invite"]
    assert flag.nullable is True and isinstance(flag.type, sa.Boolean)
    assert flag.server_default is None  # NULL must stay "an old row", never an implicit False
    for name in NEW:
        assert not table.c[name].index and not table.c[name].unique


def test_upgrade_adds_exactly_the_three_nullable_columns_and_keeps_every_row_as_it_was():
    module = load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        old_users_table(conn)
        assert NEW.isdisjoint(columns_of(conn))
        conn.execute(
            sa.text(
                "INSERT INTO users (id, email, name, password_hash, role) "
                "VALUES ('u1', 'quem@example.com', 'Quem Teste', 'x', 'doctor')"
            )
        )
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()

        after = columns_of(conn)
        # the migration made the table match the model: no column missing, none extra
        assert set(after) == {c.name for c in User.__table__.columns}
        for name in NEW:
            assert after[name]["nullable"] is True, name
            assert after[name]["default"] is None, name
        # existing rows read NULL on all three: nobody is "removed", nobody is "hidden", and no old
        # invitation claims to have created its agenda record
        row = conn.execute(
            sa.text(
                "SELECT email, removed_at, professional_hidden_at, professional_created_by_invite "
                "FROM users"
            )
        ).one()
        assert tuple(row) == ("quem@example.com", None, None, None)
        # and the removed-people filter every list uses keeps that row visible
        visible = conn.execute(sa.text("SELECT count(*) FROM users WHERE removed_at IS NULL"))
        assert visible.scalar() == 1


def test_downgrade_restores_the_old_shape_and_the_data():
    module = load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        old_users_table(conn)
        old = set(columns_of(conn))
        conn.execute(
            sa.text(
                "INSERT INTO users (id, email, name, password_hash, role) "
                "VALUES ('u1', 'quem@example.com', 'Quem Teste', 'x', 'doctor')"
            )
        )
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            conn.execute(
                sa.text(
                    "UPDATE users SET removed_at = '2026-12-14 10:00:00', "
                    "professional_created_by_invite = 1 WHERE id = 'u1'"
                )
            )
            module.downgrade()
        assert set(columns_of(conn)) == old
        kept = conn.execute(sa.text("SELECT id, email, name, role FROM users")).one()
        assert tuple(kept) == ("u1", "quem@example.com", "Quem Teste", "doctor")
        # round trip: it can be applied again
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        assert NEW <= set(columns_of(conn))
