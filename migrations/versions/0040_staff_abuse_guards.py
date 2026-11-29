"""Persist shared staff login and invitation rate buckets."""

import sqlalchemy as sa
from alembic import op

revision = "0040_staff_abuse_guards"
down_revision = "0039_onboarding_security"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "staff_rate_buckets",
        sa.Column("key", sa.String(88), primary_key=True),
        sa.Column("hits", sa.Integer(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_staff_rate_buckets_expires_at", "staff_rate_buckets", ["expires_at"])


def downgrade() -> None:
    op.drop_table("staff_rate_buckets")
