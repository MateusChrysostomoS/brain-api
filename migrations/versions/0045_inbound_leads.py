"""inbound_leads: who proved an e-mail in the public signup, and how far they got (TASK-115)

Revision ID: 0045_inbound_leads
Revises: 0044_account_terms_pending
Create Date: 2026-12-07 00:00:00.000000

Additive: a new table only, nothing existing is altered. A code rollback is safe, the old code
never maps it. Must run BEFORE the brain-api that writes leads.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0045_inbound_leads"
down_revision: str | None = "0044_account_terms_pending"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "inbound_leads",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("clinic_name", sa.String(length=255), nullable=False),
        sa.Column("phone", sa.String(length=32), nullable=False),
        sa.Column("catalog_ids", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=True),
        sa.Column("stage", sa.String(length=20), server_default="verified", nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "last_activity_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column("subscribed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("first_paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("consent_version", sa.String(length=32), nullable=True),
        sa.Column("contact_status", sa.String(length=20), server_default="new", nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("email"),
    )
    op.create_index("ix_inbound_leads_tenant_id", "inbound_leads", ["tenant_id"])
    op.create_index(
        "ix_inbound_leads_stage_activity", "inbound_leads", ["stage", "last_activity_at"]
    )


def downgrade() -> None:
    op.drop_index("ix_inbound_leads_stage_activity", table_name="inbound_leads")
    op.drop_index("ix_inbound_leads_tenant_id", table_name="inbound_leads")
    op.drop_table("inbound_leads")
