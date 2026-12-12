"""Drop tenants.is_test (TASK-118): who never pays is APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS.

Deploy order: the brain-api code that no longer reads the column FIRST, then this
migration (the old code selects `is_test` and would fail without it). Before running it,
copy the ids of the clinics that had `is_test = true` into the env list on brain-api and
on the secretarIA worker.

Revision ID: 0047_drop_tenant_is_test
Revises: 0046_usage_meter_delivery
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0047_drop_tenant_is_test"
down_revision: str | None = "0046_usage_meter_delivery"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("tenants", "is_test")


def downgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column("is_test", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
