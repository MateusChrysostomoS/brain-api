"""Scope patient OTPs to the requester and persist shared inbox send limits."""

import sqlalchemy as sa
from alembic import op

revision = "0038_patient_security"
down_revision = "0037_billing_security"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "message_patient_scoped_otps",
        sa.Column("email", sa.String(255), primary_key=True),
        sa.Column("scope_hash", sa.String(64), primary_key=True),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_message_patient_scoped_otps_expires_at", "message_patient_scoped_otps", ["expires_at"]
    )
    op.create_table(
        "message_patient_otp_budgets",
        sa.Column("email", sa.String(255), primary_key=True),
        sa.Column("minute_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("minute_count", sa.Integer(), nullable=False),
        sa.Column("hour_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("hour_count", sa.Integer(), nullable=False),
        sa.Column("day_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("day_count", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_message_patient_otp_budgets_day_started_at",
        "message_patient_otp_budgets",
        ["day_started_at"],
    )


def downgrade():
    op.drop_table("message_patient_otp_budgets")
    op.drop_table("message_patient_scoped_otps")
