"""User profile photo stored in the database (TASK-091 T5, additive)."""

import sqlalchemy as sa
from alembic import op

revision = "0035_user_avatar"
down_revision = "0034_account_clinic_signup"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("avatar_image", sa.LargeBinary(), nullable=True))
    op.add_column("users", sa.Column("avatar_mime", sa.String(32), nullable=True))


def downgrade():
    op.drop_column("users", "avatar_mime")
    op.drop_column("users", "avatar_image")
