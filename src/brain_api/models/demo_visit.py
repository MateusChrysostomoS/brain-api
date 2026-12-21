"""DemoVisit model - who used the public secretarIA demo (TASK-126).

ONLY who used it and how far they got: the clinic's name, the name the visitor typed (optional)
and the furthest step. What the visitor configured in the demo never leaves their browser, so
there is no column for it. Isolated like `WaitlistLead`: no tenant, user or entitlement.

`id` is a random UUID made by the visitor's browser for one run of the demo, which is what keeps
the later progress calls on the same row.
"""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, String, func, text
from sqlalchemy.orm import Mapped, mapped_column

from brain_api.core.database import Base


class DemoVisit(Base):
    """One run of the public demo."""

    __tablename__ = "demo_visits"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    clinic_name: Mapped[str] = mapped_column(String(80))
    visitor_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # configuring -> conversation -> complete; only moves forward.
    stage: Mapped[str] = mapped_column(
        String(20), default="configuring", server_default="configuring"
    )
    # Pressed "Quero a minha secretarIA" at least once.
    clicked_buy: Mapped[bool] = mapped_column(Boolean, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
