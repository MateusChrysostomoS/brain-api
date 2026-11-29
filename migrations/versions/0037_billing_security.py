"""Harden signup verification, Stripe event ordering and billing request budgets."""

import sqlalchemy as sa
from alembic import op

revision = "0037_billing_security"
down_revision = "0036_security_rate_events"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "signup_email_challenges",
        sa.Column("email_key", sa.String(64), primary_key=True),
        sa.Column("code_hash", sa.String(64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("next_send_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
    )
    op.create_index(
        "ix_signup_email_challenges_expires_at", "signup_email_challenges", ["expires_at"]
    )
    op.create_table(
        "signup_trial_claims",
        sa.Column("identity_key", sa.String(64), primary_key=True),
        sa.Column("intent_id", sa.Uuid(), nullable=False),
    )
    op.create_table(
        "stripe_subscription_event_order",
        sa.Column("subscription_id", sa.String(64), primary_key=True),
        sa.Column("event_created", sa.Integer(), nullable=False),
        sa.Column("deleted", sa.Boolean(), nullable=False),
    )
    op.add_column(
        "signup_intents",
        sa.Column("courtesy_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("entitlements", sa.Column("checkout_window", sa.Integer(), nullable=True))
    op.add_column(
        "entitlements",
        sa.Column("checkout_requests", sa.Integer(), server_default="0", nullable=False),
    )
    op.execute(
        "INSERT INTO stripe_subscription_event_order (subscription_id, event_created, deleted) "
        "SELECT DISTINCT stripe_subscription_id, 0, TRUE FROM entitlements "
        "WHERE status = 'canceled' AND stripe_subscription_id IS NOT NULL"
    )
    op.execute(
        "UPDATE entitlements SET precheck_enabled = FALSE "
        "WHERE status = 'trialing' AND plan IN ('complete_clinic_combo', 'brain-completo')"
    )
    op.execute(
        "UPDATE signup_intents SET "
        "onboarding_token_hash = NULL, onboarding_token_expires_at = NULL "
        "WHERE onboarding_token_hash IS NOT NULL"
    )


def downgrade():
    op.drop_column("entitlements", "checkout_requests")
    op.drop_column("entitlements", "checkout_window")
    op.drop_column("signup_intents", "courtesy_attempts")
    op.drop_table("stripe_subscription_event_order")
    op.drop_table("signup_trial_claims")
    op.drop_index("ix_signup_email_challenges_expires_at", table_name="signup_email_challenges")
    op.drop_table("signup_email_challenges")
