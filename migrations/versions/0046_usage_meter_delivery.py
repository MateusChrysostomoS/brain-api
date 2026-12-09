"""usage meter delivery + trial/metered columns (TASK-115 Plan 2)

Revision ID: 0046_usage_meter_delivery
Revises: 0045_inbound_leads
Create Date: 2026-12-09 00:00:00.000000

Additive: nullable/defaulted columns only. `usage_events` gains the Stripe meter-delivery
state (status, attempts, next attempt, sent-at, skip reason, occurred_at, and the start of a
send whose outcome may be unknown) plus a partial index
over the pending rows; `entitlements` gains the trial window and the list of metered prices on
the live subscription. A code rollback is safe, the old code never maps them. Must run BEFORE
the brain-api that writes them.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0046_usage_meter_delivery"
down_revision: str | None = "0045_inbound_leads"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("usage_events", sa.Column("occurred_at", sa.DateTime(timezone=True)))
    op.add_column("usage_events", sa.Column("stripe_status", sa.String(length=16)))
    op.add_column(
        "usage_events",
        sa.Column("stripe_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("usage_events", sa.Column("stripe_next_attempt_at", sa.DateTime(timezone=True)))
    op.add_column("usage_events", sa.Column("stripe_sent_at", sa.DateTime(timezone=True)))
    op.add_column("usage_events", sa.Column("stripe_skip_reason", sa.String(length=32)))
    op.add_column("usage_events", sa.Column("stripe_send_started_at", sa.DateTime(timezone=True)))
    op.create_index(
        "ix_usage_events_stripe_pending",
        "usage_events",
        ["stripe_status", "stripe_next_attempt_at"],
        postgresql_where=sa.text("stripe_status = 'pending'"),
    )

    op.add_column("entitlements", sa.Column("trial_start", sa.DateTime(timezone=True)))
    op.add_column("entitlements", sa.Column("trial_end", sa.DateTime(timezone=True)))
    op.add_column("entitlements", sa.Column("stripe_metered_prices", sa.JSON()))


def downgrade() -> None:
    op.drop_column("entitlements", "stripe_metered_prices")
    op.drop_column("entitlements", "trial_end")
    op.drop_column("entitlements", "trial_start")

    op.drop_index("ix_usage_events_stripe_pending", table_name="usage_events")
    op.drop_column("usage_events", "stripe_send_started_at")
    op.drop_column("usage_events", "stripe_skip_reason")
    op.drop_column("usage_events", "stripe_sent_at")
    op.drop_column("usage_events", "stripe_next_attempt_at")
    op.drop_column("usage_events", "stripe_attempts")
    op.drop_column("usage_events", "stripe_status")
    op.drop_column("usage_events", "occurred_at")
