"""A person who proved an e-mail in the public signup, and how far they got (TASK-115).

One row per e-mail. It holds contact data typed into the signup form, so none of it belongs in
a log line.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from brain_api.core.database import Base

# Funnel position, in order.
STAGE_VERIFIED = "verified"
STAGE_CHECKOUT_STARTED = "checkout_started"
STAGE_SUBSCRIBED = "subscribed"
STAGE_PAID = "paid"
STAGE_LOST = "lost"
STAGES: tuple[str, ...] = (
    STAGE_VERIFIED,
    STAGE_CHECKOUT_STARTED,
    STAGE_SUBSCRIBED,
    STAGE_PAID,
    STAGE_LOST,
)

# What the team did about the lead, independent of the funnel position.
CONTACT_STATUSES = ("new", "contacted", "converted", "dismissed")


def _now() -> datetime:
    return datetime.now(UTC)


class InboundLead(Base):
    __tablename__ = "inbound_leads"
    __table_args__ = (Index("ix_inbound_leads_stage_activity", "stage", "last_activity_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    name: Mapped[str] = mapped_column(String(255))
    clinic_name: Mapped[str] = mapped_column(String(255))
    phone: Mapped[str] = mapped_column(String(32))
    catalog_ids: Mapped[list] = mapped_column(JSON, server_default=text("'[]'"), default=list)
    # SET NULL: removing a clinic must not erase the record that this person reached us.
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="SET NULL"), index=True, nullable=True
    )
    stage: Mapped[str] = mapped_column(
        String(20), server_default=STAGE_VERIFIED, default=STAGE_VERIFIED
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, server_default=func.now()
    )
    last_activity_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, server_default=func.now()
    )
    subscribed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    first_paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    consent_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    contact_status: Mapped[str] = mapped_column(String(20), server_default="new", default="new")
