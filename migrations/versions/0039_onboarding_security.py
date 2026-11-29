"""
Limit WhatsApp test resets and remove historical subject digests from the live audit table.
"""

import sqlalchemy as sa
from alembic import op

revision = "0039_onboarding_security"
down_revision = "0038_patient_security"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tenants",
        sa.Column(
            "test_window_restart_used", sa.Boolean(), server_default=sa.false(), nullable=False
        ),
    )
    op.execute("UPDATE privacy_requests SET subject_hash = CAST(id AS VARCHAR(64))")


def downgrade() -> None:
    op.drop_column("tenants", "test_window_restart_used")
    # Historical identifiers intentionally cannot be reconstructed.
