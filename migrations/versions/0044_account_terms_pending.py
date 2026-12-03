"""message_patient_accounts.terms_pending: who still owes the Terms (TASK-112)

Revision ID: 0044_account_terms_pending
Revises: 0043_staff_patient_registrations
Create Date: 2026-12-03 00:00:00.000000

One acceptance of the Terms counts at every clinic of the account (published Terms, 3.1), so the
question "did this person accept?" belongs to the account. An account can now be created without
the patient touching anything (the clinic registers them), so "has an account" stopped meaning
"accepted".

Every account that already exists stays as it is today (`false`: not asked again), and so does
one the PREVIOUS brain-api creates while this one rolls out - the server default covers both.

Additive: a code rollback is safe, the old code neither maps nor reads the column. Must run
BEFORE the brain-api that reads it.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0044_account_terms_pending"
down_revision: str | None = "0043_staff_patient_registrations"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "message_patient_accounts",
        sa.Column("terms_pending", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("message_patient_accounts", "terms_pending")
