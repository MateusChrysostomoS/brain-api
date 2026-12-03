"""staff_patient_registrations: a clinic registers a patient by e-mail (TASK-112)

Revision ID: 0043_staff_patient_registrations
Revises: 0041_pending_merge_acks
Create Date: 2026-12-03 00:00:00.000000

One row per (clinic, e-mail) the clinic is waiting a code for. It survives a page reload, which
is what lets the receptionist keep working and finish later.

Purely additive: the previous brain-api neither maps nor reads this table, so a code rollback is
safe. Must run BEFORE the brain-api that serves `/doctor/patient-registrations`.

NUMBERING: 0042 belongs to TASK-109 (`0042_pending_email_fingerprint`), which is ready but not
in `main` yet. Both start from 0041, so whichever lands SECOND must point its `down_revision` at
the other one, or Alembic refuses to upgrade with two heads.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0043_staff_patient_registrations"
down_revision: str | None = "0041_pending_merge_acks"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "staff_patient_registrations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("created_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("consumed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "patient_id",
            sa.Uuid(),
            sa.ForeignKey("message_patients.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "tenant_id", "email", name="uq_staff_patient_registrations_tenant_email"
        ),
    )


def downgrade() -> None:
    op.drop_table("staff_patient_registrations")
