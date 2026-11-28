"""Persisted security ceilings: per-address code/login budgets (TASK-098, additive)."""

import sqlalchemy as sa
from alembic import op

revision = "0036_security_rate_events"
down_revision = "0035_user_avatar"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "security_rate_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("scope", sa.String(40), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_security_rate_events_scope_key",
        "security_rate_events",
        ["scope", "key_hash", "created_at"],
    )


def downgrade():
    op.drop_index("ix_security_rate_events_scope_key", table_name="security_rate_events")
    op.drop_table("security_rate_events")
