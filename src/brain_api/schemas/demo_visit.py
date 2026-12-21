"""Schemas of the public demo's history (TASK-126, CONTRACTS.md 4.3)."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

DemoStage = Literal["configuring", "conversation", "complete"]


class DemoVisitIn(BaseModel):
    """Body of `POST /public/demo-visits`.

    `extra="forbid"` on purpose: nothing the visitor configured in the demo may be sent here,
    not even by mistake.
    """

    model_config = ConfigDict(extra="forbid")

    visit_id: UUID
    clinic_name: str = Field(min_length=1, max_length=80)
    visitor_name: str | None = Field(default=None, max_length=80)
    stage: DemoStage = "configuring"
    clicked_buy: bool = False
    # HONEYPOT (CONTRACTS.md 5): never persisted.
    website: str | None = Field(default=None, max_length=255)

    @field_validator("visit_id")
    @classmethod
    def _random_id(cls, v: UUID) -> UUID:
        """Only a random (v4) id: a guessable one would let a visitor touch another's row."""
        if v.version != 4:
            raise ValueError("visit_id must be a random UUID")
        return v

    @field_validator("clinic_name")
    @classmethod
    def _trim_clinic(cls, v: str) -> str:
        v = v.strip()
        if not v or "\x00" in v:
            raise ValueError("clinic_name must not be blank")
        return v

    @field_validator("visitor_name")
    @classmethod
    def _trim_visitor(cls, v: str | None) -> str | None:
        if v is not None and "\x00" in v:
            raise ValueError("visitor_name is not valid")
        return (v or "").strip() or None


class AdminDemoVisitOut(BaseModel):
    """One run of the demo, for the platform admin only. Never goes into a log line."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    clinic_name: str
    visitor_name: str | None
    stage: str
    clicked_buy: bool
    created_at: datetime
    last_seen_at: datetime
