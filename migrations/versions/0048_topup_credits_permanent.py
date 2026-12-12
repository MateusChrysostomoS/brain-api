"""PreCheck top-up credits never expire (TASK-119).

`consumed` counts how many consultations of a purchase were already spent beyond the
monthly quota; `expires_at` becomes nullable and NULL means "never". Credits still valid
when this runs become permanent with nothing consumed: a clinic that had already gone
beyond its quota in the current cycle gets those few consultations back, once. Credits
that had already ended stay ended.

Deploy order: this migration FIRST (the new column has a server default, so the old code
keeps inserting), then the brain-api code that reads `consumed`.

Revision ID: 0048_topup_credits_permanent
Revises: 0047_drop_tenant_is_test
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0048_topup_credits_permanent"
down_revision: str | None = "0047_drop_tenant_is_test"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "precheck_topup_credits",
        sa.Column("consumed", sa.Integer(), nullable=False, server_default="0"),
    )
    op.alter_column(
        "precheck_topup_credits",
        "expires_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=True,
    )
    op.execute(
        "UPDATE precheck_topup_credits SET expires_at = NULL WHERE expires_at > CURRENT_TIMESTAMP"
    )


def downgrade() -> None:
    # A permanent credit has no end date to restore: it ends now, as the old rule would
    # have ended it at the close of its cycle.
    op.execute(
        "UPDATE precheck_topup_credits SET expires_at = CURRENT_TIMESTAMP WHERE expires_at IS NULL"
    )
    op.alter_column(
        "precheck_topup_credits",
        "expires_at",
        existing_type=sa.DateTime(timezone=True),
        nullable=False,
    )
    op.drop_column("precheck_topup_credits", "consumed")
