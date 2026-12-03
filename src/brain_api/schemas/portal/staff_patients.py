"""Wire shapes of the clinic's own patient list and registrations (TASK-112)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class PortalPatientOut(BaseModel):
    """`patient_ref` is the handle secretarIA knows the patient by (`external_id`)."""

    patient_ref: UUID
    name: str | None
    email: str


class PortalPatientSearchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    q: str = Field("", max_length=120)
    limit: int = Field(20, ge=1, le=50)


class PortalPatientListOut(BaseModel):
    items: list[PortalPatientOut]
    # More patients matched than were returned: the screen asks for a narrower search.
    truncated: bool


class RegistrationOut(BaseModel):
    id: UUID
    email: str
    state: Literal["awaiting_code", "code_expired", "awaiting_name"]
    code_expires_at: datetime
    created_at: datetime


class RegistrationListOut(BaseModel):
    items: list[RegistrationOut]


class RegistrationCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    email: EmailStr = Field(max_length=255)


class RegistrationVerifyIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, max_length=12)

    @field_validator("code")
    @classmethod
    def _digits_only(cls, value: str) -> str:
        """The code is dictated over the phone and typed as "123 456" or "123-456"."""
        return "".join(ch for ch in value if ch.isdigit())


class RegistrationNameIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(max_length=120)

    @field_validator("name")
    @classmethod
    def _a_persons_name(cls, value: str) -> str:
        name = " ".join(value.split())
        if len(name) < 2 or not any(ch.isalpha() for ch in name):
            raise ValueError("a name needs at least two characters and one letter")
        if any(ch in "@<>{}\\" or not ch.isprintable() for ch in name):
            raise ValueError("the name has characters that are not allowed")
        return name


class RegistrationResultOut(BaseModel):
    """Exactly one of `registration` / `patient` is set, according to `status`.

    `code_sent` / `name_required` carry the registration; `already_registered` / `registered`
    carry the patient. `email_sent` is False when the mail server refused the message: the
    registration exists and a resend is all it needs.
    """

    status: Literal["code_sent", "name_required", "already_registered", "registered"]
    registration: RegistrationOut | None = None
    patient: PortalPatientOut | None = None
    email_sent: bool | None = None


class RegisteredPatientIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    external_id: UUID


class RegisteredPatientOut(BaseModel):
    name: str | None
    email: str
