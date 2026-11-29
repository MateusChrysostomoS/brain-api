"""Durable guards for signup verification and Stripe lifecycle processing."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from brain_api.core.database import Base


class SignupEmailChallenge(Base):
    __tablename__ = "signup_email_challenges"

    email_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    next_send_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(default=0)


class SignupTrialClaim(Base):
    __tablename__ = "signup_trial_claims"

    identity_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    intent_id: Mapped[UUID]


class StripeSubscriptionEventOrder(Base):
    __tablename__ = "stripe_subscription_event_order"

    subscription_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    event_created: Mapped[int]
    deleted: Mapped[bool]
