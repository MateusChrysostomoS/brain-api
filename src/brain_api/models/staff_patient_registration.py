"""A patient registration the CLINIC started and is waiting a code for (TASK-112)."""

import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from brain_api.core.database import Base


class StaffPatientRegistration(Base):
    """One (clinic, e-mail) pair, carrying its own code challenge.

    The code is deliberately NOT one of the account challenges (`MessagePatientScopedOtp`): the
    patient tells it to a third person, so it must only ever finish THIS registration. It opens
    no session and the clinic never receives a patient token.

    Life: code sent -> code proven (`consumed_at`, `patient_id`) -> row deleted as soon as the
    patient has a name. A row with `patient_id` is therefore exactly "only the name is missing".
    """

    __tablename__ = "staff_patient_registrations"
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_staff_patient_registrations_tenant_email"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    # By value, no FK: an audit hint that must not keep a removed team member's row alive.
    created_by_user_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True)
    # The four columns `services/portal/patient_access.py::_consume_otp` works on.
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"), default=0)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    patient_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message_patients.id", ondelete="CASCADE"), nullable=True
    )
    # Both stamped in Python, from the same clock the expiry is computed with.
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
