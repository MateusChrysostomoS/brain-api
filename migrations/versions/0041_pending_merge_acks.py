"""message_pending_sessions: merge acks and completed_at (TASK-107 B3, H-12 / M-15)

Revision ID: 0041_pending_merge_acks
Revises: 0040_staff_abuse_guards
Create Date: 2026-12-01 00:00:00.000000

The merge requests brain-api sends secretarIA about a verified visit (the EARLY one, when the
code is verified, and the one after `POST /pending/complete`) now leave a record of secretarIA's
202, and the hourly reconciliation re-sends whichever has none:

* `merge_early_acked_at`    -- secretarIA accepted the early request (`browser_completed: false`);
* `merge_switched_acked_at` -- it accepted the request that follows the complete (legacy body);
* `completed_at`            -- the complete turned this visit into a login. `revoked_at` alone
  cannot say so: a logout revokes a verified, unexchanged visit too.

Purely additive and nullable: the previous brain-api neither maps nor reads them, so a code
rollback is safe. Must run BEFORE the brain-api that maps them (the ORM selects every column on
each pending-session read). Existing rows stay NULL, which is the right reading: no ack on file.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0041_pending_merge_acks"
down_revision: str | None = "0040_staff_abuse_guards"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("merge_early_acked_at", "merge_switched_acked_at", "completed_at")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(
            "message_pending_sessions",
            sa.Column(name, sa.DateTime(timezone=True), nullable=True),
        )


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("message_pending_sessions", name)
