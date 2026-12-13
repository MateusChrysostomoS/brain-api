"""Pending change of a person's own login e-mail (TASK-121).

One row per personal account: the 6-digit code (keyed hash) mailed to the NEW address,
bound to that address and to the account's `credential_version` at the time the password
was proven (a password reset voids it), with the same expiry/attempt/hourly-issue
bookkeeping as `staff_account_reset_codes`. A new request replaces the row.

Deploy order: this migration FIRST (new table, nothing reads it yet), then the brain-api
code that serves `/auth/account/email/*`.

Revision ID: 0049_staff_email_change_codes
Revises: 0048_topup_credits_permanent
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0049_staff_email_change_codes"
down_revision: str | None = "0048_topup_credits_permanent"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "staff_account_email_changes",
        sa.Column(
            "account_id",
            sa.Uuid(),
            sa.ForeignKey("staff_accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("new_email", sa.String(320), nullable=False),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("issued_in_window", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("consumed_at", sa.DateTime(timezone=True)),
        sa.Column("credential_version", sa.Integer(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("staff_account_email_changes")
