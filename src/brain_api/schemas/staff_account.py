"""Frozen public account contracts. No clinical permission is accepted from a client."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from brain_api.schemas.auth import TokenResponse


class MembershipOut(BaseModel):
    user_id: UUID | None = None
    invite_id: UUID | None = None
    tenant_id: UUID
    clinic_name: str
    status: Literal["active", "pending_invite", "revoked", "pending_first_access"]


class AccountResponse(BaseModel):
    session_kind: Literal["account"] = "account"
    account_token: str
    expires_in: int
    email: str
    name: str
    memberships: list[MembershipOut]
    preferred_user_id: UUID | None
    selection_state: Literal["selection_required", "preferred_active", "preferred_unavailable"]
    clinical_session: TokenResponse | None = None


class SelectMembershipIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: UUID
    remember: bool = False


class PreferenceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_id: UUID | None = None


class AcceptInviteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str


class EmailChangeRequestIn(BaseModel):
    """`POST /auth/account/email/request-code` — the person proves it is them (TASK-121)."""

    model_config = ConfigDict(extra="forbid")

    new_email: EmailStr = Field(max_length=320)
    current_password: str = Field(min_length=1, max_length=256)


class EmailChangeConfirmIn(BaseModel):
    """`PATCH /auth/account/email` — the code mailed to `new_email` moves the login."""

    model_config = ConfigDict(extra="forbid")

    new_email: EmailStr = Field(max_length=320)
    code: str = Field(pattern=r"^\d{6}$")


class AccountEmailOut(BaseModel):
    email: str
