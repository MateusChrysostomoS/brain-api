"""TASK-115 Plan 2, Task 3 — migration 0046 (usage meter delivery + trial/metered columns).

Model round-trips run on the in-memory SQLite built from the models; the migration FILE is
exercised hermetically (OLD-shaped tables, `upgrade()`/`downgrade()`), like 0041/0045.
"""

import importlib.util
import pathlib
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from brain_api.models.entitlement import Entitlement
from brain_api.models.tenant import Tenant
from brain_api.models.usage_event import UsageEvent

ROOT = pathlib.Path(__file__).resolve().parents[1]
MIGRATION = ROOT / "migrations" / "versions" / "0046_usage_meter_delivery.py"
_USAGE_NEW = {
    "occurred_at",
    "stripe_status",
    "stripe_attempts",
    "stripe_next_attempt_at",
    "stripe_sent_at",
    "stripe_skip_reason",
    "stripe_send_started_at",
}
_ENT_NEW = {"trial_start", "trial_end", "stripe_metered_prices"}


def _load():
    spec = importlib.util.spec_from_file_location("mig_0046", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _script() -> ScriptDirectory:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(config)


async def test_usage_event_round_trips_the_delivery_columns(db_session):
    tenant = Tenant(clinic_name="Clinic")
    db_session.add(tenant)
    await db_session.flush()
    when = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
    db_session.add(
        UsageEvent(
            id="booked:abc",
            tenant_id=tenant.id,
            feature="booked_appointments",
            amount=1,
            occurred_at=when,
            stripe_status="pending",
            stripe_next_attempt_at=when,
        )
    )
    # A legacy writer that knows nothing about the new columns.
    db_session.add(UsageEvent(id="legacy:1", tenant_id=tenant.id, feature="reminders", amount=1))
    await db_session.flush()
    db_session.expire_all()

    row = await db_session.get(UsageEvent, "booked:abc")
    assert row.stripe_status == "pending"
    assert row.stripe_attempts == 0
    assert row.occurred_at.replace(tzinfo=UTC) == when
    assert row.stripe_sent_at is None and row.stripe_skip_reason is None
    assert row.stripe_send_started_at is None
    legacy = await db_session.get(UsageEvent, "legacy:1")
    assert legacy.stripe_status is None and legacy.occurred_at is None
    assert legacy.stripe_attempts == 0


async def test_entitlement_round_trips_trial_and_metered_prices(db_session):
    tenant = Tenant(clinic_name="Clinic")
    db_session.add(tenant)
    await db_session.flush()
    start = datetime(2026, 12, 1, tzinfo=UTC)
    end = datetime(2026, 12, 15, tzinfo=UTC)
    db_session.add(
        Entitlement(
            tenant_id=tenant.id,
            trial_start=start,
            trial_end=end,
            stripe_metered_prices=["booked_appointments"],
        )
    )
    other = Tenant(clinic_name="Other")
    db_session.add(other)
    await db_session.flush()
    db_session.add(Entitlement(tenant_id=other.id))
    await db_session.flush()
    tenant_id, other_id = tenant.id, other.id
    db_session.expire_all()

    ent = await db_session.get(Entitlement, tenant_id)
    assert ent.trial_end.replace(tzinfo=UTC) == end
    assert ent.trial_start.replace(tzinfo=UTC) == start
    assert ent.stripe_metered_prices == ["booked_appointments"]
    blank = await db_session.get(Entitlement, other_id)
    assert blank.trial_start is None and blank.trial_end is None
    assert blank.stripe_metered_prices is None


def test_model_columns_and_pending_index():
    usage = UsageEvent.__table__
    for name in _USAGE_NEW - {"stripe_attempts"}:
        assert usage.c[name].nullable is True
    assert usage.c.stripe_attempts.nullable is False
    assert usage.c.stripe_attempts.server_default is not None
    index = next(i for i in usage.indexes if i.name == "ix_usage_events_stripe_pending")
    assert [c.name for c in index.columns] == ["stripe_status", "stripe_next_attempt_at"]
    entitlements = Entitlement.__table__
    for name in _ENT_NEW:
        assert entitlements.c[name].nullable is True


def test_migration_chain_head():
    module = _load()
    assert module.revision == "0046_usage_meter_delivery"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)
    script = _script()
    # Later tasks added migrations on top; the head itself is asserted in
    # tests/test_migration_0041_pending_merge_acks.py.
    assert script.get_revision(module.revision) is not None
    previous = [p for p in (ROOT / "migrations" / "versions").glob("0045_*.py")]
    assert len(previous) == 1
    prev_revision = script.get_revision(module.down_revision)
    assert prev_revision is not None
    assert pathlib.Path(prev_revision.path) == previous[0]


def _columns(conn, table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(conn).get_columns(table)}


def test_upgrade_adds_and_downgrade_drops_the_columns():
    module = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "CREATE TABLE usage_events (id VARCHAR(128) PRIMARY KEY, tenant_id VARCHAR(36), "
                "feature VARCHAR(32), amount INTEGER, created_at DATETIME)"
            )
        )
        conn.execute(sa.text("CREATE TABLE entitlements (tenant_id VARCHAR(36) PRIMARY KEY)"))
        conn.execute(sa.text("INSERT INTO entitlements (tenant_id) VALUES ('t0')"))
        conn.execute(
            sa.text(
                "INSERT INTO usage_events (id, tenant_id, feature, amount) "
                "VALUES ('old', 't0', 'reminders', 1)"
            )
        )
        before_usage = _columns(conn, "usage_events")
        before_ent = _columns(conn, "entitlements")

        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()

        assert _columns(conn, "usage_events") == before_usage | _USAGE_NEW
        assert _columns(conn, "entitlements") == before_ent | _ENT_NEW
        indexes = {i["name"]: i for i in sa.inspect(conn).get_indexes("usage_events")}
        assert indexes["ix_usage_events_stripe_pending"]["column_names"] == [
            "stripe_status",
            "stripe_next_attempt_at",
        ]
        # The old row keeps working, and raw inserts get the attempts default.
        row = conn.execute(
            sa.text("SELECT stripe_status, stripe_attempts FROM usage_events WHERE id='old'")
        ).one()
        assert tuple(row) == (None, 0)
        conn.execute(
            sa.text(
                "INSERT INTO usage_events (id, tenant_id, feature, amount) "
                "VALUES ('raw', 't0', 'booked_appointments', 1)"
            )
        )
        assert (
            conn.execute(
                sa.text("SELECT stripe_attempts FROM usage_events WHERE id='raw'")
            ).scalar_one()
            == 0
        )

        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        assert _columns(conn, "usage_events") == before_usage
        assert _columns(conn, "entitlements") == before_ent
        assert "ix_usage_events_stripe_pending" not in {
            i["name"] for i in sa.inspect(conn).get_indexes("usage_events")
        }
