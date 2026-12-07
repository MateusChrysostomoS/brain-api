"""Migration 0045 — the `inbound_leads` table (TASK-115).

Hermetic, like 0041: loads the migration FILE and runs `upgrade()`/`downgrade()` against
in-memory SQLite, with only the FK target (`tenants`) created beforehand.
"""

import importlib.util
import pathlib

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from brain_api.models import inbound_lead
from brain_api.models.inbound_lead import InboundLead

MIGRATION = (
    pathlib.Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "0045_inbound_leads.py"
)
_COLUMNS = {
    "id",
    "email",
    "name",
    "clinic_name",
    "phone",
    "catalog_ids",
    "tenant_id",
    "stage",
    "created_at",
    "last_activity_at",
    "subscribed_at",
    "first_paid_at",
    "consent_at",
    "consent_version",
    "contact_status",
}
_NULLABLE = {"tenant_id", "subscribed_at", "first_paid_at", "consent_at", "consent_version"}


def _load():
    spec = importlib.util.spec_from_file_location("mig_0045", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_revision_chain_and_id_length():
    module = _load()
    assert module.revision == "0045_inbound_leads"
    assert module.down_revision == "0044_account_terms_pending"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)


def test_model_matches_the_spec_columns():
    table = InboundLead.__table__
    assert set(table.c.keys()) == _COLUMNS
    assert table.c.email.unique is True
    assert table.c.tenant_id.nullable is True
    fk = next(iter(table.c.tenant_id.foreign_keys))
    assert fk.column.table.name == "tenants" and fk.ondelete == "SET NULL"
    assert {c.name for c in table.c if c.nullable} == _NULLABLE
    indexes = {index.name: [c.name for c in index.columns] for index in table.indexes}
    assert indexes["ix_inbound_leads_tenant_id"] == ["tenant_id"]
    assert indexes["ix_inbound_leads_stage_activity"] == ["stage", "last_activity_at"]


def test_stage_and_contact_status_constants():
    assert inbound_lead.STAGES == (
        "verified",
        "checkout_started",
        "subscribed",
        "paid",
        "lost",
    )
    assert inbound_lead.STAGES == (
        inbound_lead.STAGE_VERIFIED,
        inbound_lead.STAGE_CHECKOUT_STARTED,
        inbound_lead.STAGE_SUBSCRIBED,
        inbound_lead.STAGE_PAID,
        inbound_lead.STAGE_LOST,
    )
    assert inbound_lead.CONTACT_STATUSES == ("new", "contacted", "converted", "dismissed")


def test_upgrade_creates_and_downgrade_drops_the_table():
    module = _load()
    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE tenants (id VARCHAR(36) PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()

        inspector = sa.inspect(conn)
        assert "inbound_leads" in inspector.get_table_names()
        assert {c["name"] for c in inspector.get_columns("inbound_leads")} == _COLUMNS
        uniques = [u["column_names"] for u in inspector.get_unique_constraints("inbound_leads")]
        indexes = {i["name"]: i for i in inspector.get_indexes("inbound_leads")}
        uniques += [i["column_names"] for i in indexes.values() if i["unique"]]
        assert ["email"] in uniques
        assert indexes["ix_inbound_leads_tenant_id"]["column_names"] == ["tenant_id"]
        assert indexes["ix_inbound_leads_stage_activity"]["column_names"] == [
            "stage",
            "last_activity_at",
        ]

        # `id` has only a Python-side default, so raw SQL has to supply it.
        conn.execute(
            sa.text(
                "INSERT INTO inbound_leads "
                "(id, email, name, clinic_name, phone, last_activity_at, created_at) "
                "VALUES ('l1', 'lead@example.com', 'Lead', 'Clinic', '+5511999990000', "
                "'2026-12-07', '2026-12-07')"
            )
        )
        row = conn.execute(
            sa.text("SELECT stage, contact_status, catalog_ids FROM inbound_leads")
        ).one()
        assert tuple(row) == ("verified", "new", "[]")  # the server defaults

        with Operations.context(MigrationContext.configure(conn)):
            module.downgrade()
        assert "inbound_leads" not in sa.inspect(conn).get_table_names()
