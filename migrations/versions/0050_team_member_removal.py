"""Taking someone off the clinic's team: three nullable columns on `users` (TASK-124).

* `removed_at`                     -- the person was removed from THIS clinic. The row stays as a
  tombstone (name, role and the link to the agenda record are kept for the history; the e-mail is
  swapped for an unusable value, the personal-account link and the credentials are dropped), so
  the e-mail and the unique indexes are free for a new invitation.
* `professional_hidden_at`         -- revoking a doctor's access also switched the doctor's agenda
  record off for patients; this says that call really switched an ACTIVE record off, so giving the
  access back knows it must switch it on again (and never reactivates a record the clinic had
  already turned off by choice).
* `professional_created_by_invite` -- the invitation CREATED the agenda record (secretarIA said
  `created`). NULL on every row written before this column: those use the "unconfigured invitee
  shell" rule when the invitation is cancelled.

Purely additive and nullable (no default): the previous brain-api neither maps nor reads them, so
the SCHEMA never blocks a code rollback. The previous CODE does not know tombstones, though: once
somebody was removed it would list that row as a revoked member with a placeholder e-mail, so roll
the code back before the first removal or clean those rows by hand. Must run BEFORE the brain-api
that maps the columns (the ORM selects every column on each users read). Existing rows read NULL,
which is the right reading for all three.

Deploy order: this migration FIRST, then the secretarIA API (new internal endpoint
`PUT /internal/tenants/{id}/professionals/{id}/active`), then the brain-api. A brain-api that comes
up before the secretarIA refuses to revoke or remove a doctor (`502 secretaria_unavailable`) and
changes nothing: it fails closed, never half way.

Revision ID: 0050_team_member_removal
Revises: 0049_staff_email_change_codes
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0050_team_member_removal"
down_revision: str | None = "0049_staff_email_change_codes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("users", sa.Column("removed_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "users", sa.Column("professional_hidden_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("users", sa.Column("professional_created_by_invite", sa.Boolean(), nullable=True))


def downgrade() -> None:
    op.drop_column("users", "professional_created_by_invite")
    op.drop_column("users", "professional_hidden_at")
    op.drop_column("users", "removed_at")
