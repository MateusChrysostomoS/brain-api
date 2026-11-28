"""SecurityRateEvent — one spent unit of a PERSISTED security ceiling (TASK-098).

The in-process `SlidingWindowLimiter` (core/ratelimit.py) resets on restart and is per
worker, which is fine for anti-spam but not for a ceiling that bounds guesses at a 6-digit
code. Those ceilings live here instead: one row per event, counted per `(scope, key_hash)`
over the last hour/day by `core/ratelimit.py::PersistentWindowLimiter`.

`key_hash` is the SHA-256 of the limiter key (an e-mail address, normalized): the table
never holds an address in clear, so it adds no personal data to what the service stores.
Rows older than the longest window are pruned by the limiter itself on every write.
"""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from brain_api.core.database import Base


class SecurityRateEvent(Base):
    __tablename__ = "security_rate_events"
    __table_args__ = (
        Index("ix_security_rate_events_scope_key", "scope", "key_hash", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Which ceiling: `patient_otp_issue`, `patient_otp_fail`, `staff_login_fail`.
    scope: Mapped[str] = mapped_column(String(40), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    # Set by the limiter in Python (UTC), never by the server clock, so the window it counts
    # and the instant it stamped come from one clock.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
