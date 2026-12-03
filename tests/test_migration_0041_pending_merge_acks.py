"""Migration 0041 — message_pending_sessions merge acks + completed_at (TASK-107 B3).

Hermetic, like 0033: loads the migration FILE and runs `upgrade()`/`downgrade()` against an
OLD-shaped table on in-memory SQLite.
"""

import importlib.util
import pathlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from brain_api.models.patient_access import MessagePendingSession

MIGRATION = (
    pathlib.Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "0041_pending_merge_acks.py"
)
_NEW = {"merge_early_acked_at", "merge_switched_acked_at", "completed_at"}


def _load():
    spec = importlib.util.spec_from_file_location("mig_0041", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chain_and_id_length():
    module = _load()
    assert module.revision == "0041_pending_merge_acks"
    assert module.down_revision == "0040_staff_abuse_guards"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)


def test_the_chain_still_has_a_single_head():
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(pathlib.Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option(
        "script_location", str(pathlib.Path(__file__).resolve().parents[1] / "migrations")
    )
    script = ScriptDirectory.from_config(config)
    head = "0042_pending_email_fingerprint"
    assert script.get_heads() == [head]
    assert script.get_revision(head).down_revision == "0041_pending_merge_acks"


def test_the_model_declares_the_three_nullable_columns():
    table = MessagePendingSession.__table__
    for name in _NEW:
        assert table.c[name].nullable is True
        assert table.c[name].type.timezone is True


def _columns(conn) -> set[str]:
    return {c["name"] for c in sa.inspect(conn).get_columns("message_pending_sessions")}


def test_upgrade_is_additive_and_downgrade_restores_the_old_shape():
    module = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE message_pending_sessions ("
                "id VARCHAR(36) PRIMARY KEY, verified_at DATETIME, revoked_at DATETIME)"
            )
        )
        conn.execute(
            sa.text(
                "INSERT INTO message_pending_sessions (id, verified_at, revoked_at) "
                "VALUES ('v1', '2026-12-01', NULL)"
            )
        )
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        assert _NEW <= _columns(conn)
        row = conn.execute(
            sa.text(
                "SELECT id, merge_early_acked_at, merge_switched_acked_at, completed_at "
                "FROM message_pending_sessions"
            )
        ).one()
        assert tuple(row) == ("v1", None, None, None)  # existing rows are untouched
        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        assert _columns(conn) == {"id", "verified_at", "revoked_at"}
