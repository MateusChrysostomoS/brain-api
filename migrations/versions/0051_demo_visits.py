"""demo_visits: who used the public secretarIA demo, and how far they got (TASK-126)

Revision ID: 0051_demo_visits
Revises: 0050_team_member_removal
Create Date: 2026-12-21 00:00:00.000000

Additive: a new table only. A code rollback is safe, the old code never maps it. Must run BEFORE
the brain-api that writes visits.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0051_demo_visits"
down_revision: str | None = "0050_team_member_removal"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "demo_visits",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("clinic_name", sa.String(length=80), nullable=False),
        sa.Column("visitor_name", sa.String(length=80), nullable=True),
        sa.Column("stage", sa.String(length=20), server_default="configuring", nullable=False),
        sa.Column("clicked_buy", sa.Boolean(), server_default=sa.text("false"), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "last_seen_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_demo_visits_last_seen_at", "demo_visits", ["last_seen_at"])


def downgrade() -> None:
    op.drop_index("ix_demo_visits_last_seen_at", table_name="demo_visits")
    op.drop_table("demo_visits")
