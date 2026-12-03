"""Add an opaque lookup for the short-lived address of a pending visit.

Keep the legacy column so active pre-deployment visits can still finish. New claims store
only this fingerprint in PostgreSQL. The address itself lives in the encrypted Redis store.
"""

import sqlalchemy as sa
from alembic import op

revision = "0042_pending_email_fingerprint"
down_revision = "0041_pending_merge_acks"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("message_pending_sessions", sa.Column("email_fingerprint", sa.String(64)))
    op.create_index(
        "ix_message_pending_sessions_email_fingerprint",
        "message_pending_sessions",
        ["email_fingerprint"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_message_pending_sessions_email_fingerprint", table_name="message_pending_sessions"
    )
    op.drop_column("message_pending_sessions", "email_fingerprint")
