"""Pydantic v2 schemas for brain-api's INBOUND /internal/* surface (secretarIA-facing).

Service-to-service payloads only (X-Internal-Api-Key callers — today secretarIA).
Nothing here carries a secret, a password hash, or a raw token back out: the hub token
arrives in the request body, is validated in-memory, and only booleans/ids leave.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from brain_api.services import catalog

_PHONE_RE = re.compile(r"^\d{8,15}$")
#: `booked_appointments` event ids: "appt:" + canonical lowercase UUID (SPEC 6.5).
_APPT_EVENT_ID_RE = re.compile(r"appt:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: Tolerated caller clock skew for `occurred_at` in the future.
_OCCURRED_AT_MAX_SKEW = timedelta(minutes=5)


class HubTokenVerifyIn(BaseModel):
    """`POST /internal/secretaria/hub-token/verify` body — the opaque hub bearer."""

    model_config = ConfigDict(extra="forbid")

    token: str = Field(min_length=1, max_length=2048)


class StaffDeliveryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    credential_version: int = Field(ge=0)
    status: Literal["sent", "failed"]


class HubTokenVerifyOut(BaseModel):
    """Introspection result: is this hub session allowed to act, and for which tenant.

    `active` is the LIVE answer (valid token AND entitlement active/trialing AND
    secretaria enabled) — secretarIA never caches it beyond a short TTL and never
    decides it locally. `tenant_id` is present whenever the token itself was valid,
    so a refused-but-valid session can be logged tenant-scoped on the caller side.
    `professional_id` rides the same way (present when the token carried one, parsed
    safely — a malformed claim reads as absent, never a 500).

    `role` / `is_owner` / `is_manager` (TASK-020) are the acting user's role claims,
    passed through so secretarIA can gate clinic-manager-only actions. All optional:
    `null` means the token did not carry a well-formed value (a pre-TASK-020 token, or a
    malformed claim). brain-api does not interpret them here; secretarIA fails closed.

    `agenda_scope` tells secretarIA whose appointments the session may see;
    "own" whenever brain-api cannot prove more, including refused sessions.

    TASK-093 — `active` no longer depends on the payment: it means "valid token, valid
    user, and the clinic HAS secretarIA (paid for it at least once)", so a doctor of a
    clinic that is overdue / canceled keeps using the hub to configure; one that only chose
    secretarIA at signup and never paid gets no hub (review H2, owner 2026-11-25). A
    clinic without secretarIA (PreCheck only) is still `active=false`. The payment travels
    in `payment_state` (`paid | overdue | canceled | never_paid`, `services/payment_state.py`),
    `null` when the token or its user was refused. Whether the secretary answers PATIENTS is NOT
    decided here: secretarIA's workers read `GET /internal/tenants/{id}/entitlements`
    (unchanged). An older secretarIA ignores `payment_state` and opens the hub on `active`.
    """

    active: bool
    tenant_id: UUID | None = None
    professional_id: UUID | None = None
    role: str | None = None
    is_owner: bool | None = None
    is_manager: bool | None = None
    # Read live from the acting user's row; older secretarIA versions ignore this key.
    agenda_scope: Literal["clinic", "own"] = "own"
    # TASK-093, additive: payment state for a valid token+user (even if active=false), else null.
    payment_state: str | None = None


class InternalEntitlementOut(BaseModel):
    """`GET /internal/tenants/{tenant_id}/entitlements` — the summary secretarIA's
    plugin gates consume (same `is_entitled` semantics, evaluated from these fields)."""

    tenant_id: UUID
    status: str
    active: bool
    secretaria_enabled: bool
    plan: str
    secretaria_tier: str | None
    addons: dict = Field(default_factory=dict)
    limits: dict = Field(default_factory=dict)


class UsageEventIn(BaseModel):
    """`POST /internal/usage-events` body — one billable/meterable action, already done.

    `event_id` is the CALLER's own idempotency key (e.g. "reminder:24h:<appointment_id>")
    — events get redelivered, and `services/usage.py` dedupes on it via `session.get`
    before applying anything. `feature` must be a catalog limit key (`LIMIT_KEYS`) so a
    typo'd feature name 422s instead of silently creating an untracked counter.
    """

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    feature: str
    amount: int = Field(ge=1, le=10000)
    event_id: str = Field(min_length=1, max_length=128)
    #: When the usage happened (TASK-115: the appointment start). Required for — and only
    #: meaningful to — `booked_appointments`; legacy features may omit it and it is ignored.
    occurred_at: datetime | None = None

    @field_validator("feature")
    @classmethod
    def _feature_in_catalog(cls, v: str) -> str:
        if v not in catalog.LIMIT_KEYS:
            raise ValueError(f"unknown feature {v!r}; known: {sorted(catalog.LIMIT_KEYS)}")
        return v

    @model_validator(mode="after")
    def _booked_appointments_contract(self) -> "UsageEventIn":
        """Strict per-appointment contract (SPEC 6.5/7.5): one event = one appointment."""
        if self.feature != catalog.LIMIT_BOOKED_APPOINTMENTS:
            return self
        if self.amount != 1:
            raise ValueError("booked_appointments requires amount == 1")
        if not _APPT_EVENT_ID_RE.fullmatch(self.event_id):
            raise ValueError("booked_appointments event_id must be 'appt:<lowercase uuid>'")
        if self.occurred_at is None:
            raise ValueError("booked_appointments requires occurred_at")
        if self.occurred_at.tzinfo is None or self.occurred_at.utcoffset() is None:
            raise ValueError("occurred_at must be timezone-aware")
        occurred = self.occurred_at.astimezone(UTC)
        if occurred > datetime.now(UTC) + _OCCURRED_AT_MAX_SKEW:
            raise ValueError("occurred_at must not be in the future")
        self.occurred_at = occurred
        return self


class UsageEventOut(BaseModel):
    """`POST /internal/usage-events` response. `recorded=False` means a duplicate
    `event_id` was replayed — the ledger and the entitlement counter were NOT touched
    again. Always `200` either way (a duplicate is not an error, per idempotency)."""

    recorded: bool


class PrecheckHandoffIn(BaseModel):
    """`POST /internal/precheck-handoff` body — secretarIA names the patient by tenant + ONE
    handle; brain-api resolves entitlement and forwards to PreCheck (CONTRACTS.md §12.3).

    `phone_number` is digits only (no `+`/spaces/punctuation), 8-15 chars — the same shape
    PreCheck's own contract expects.

    `external_id` (2026-09-19, TASK-003 §5.1) is the alternative for a patient of the **Portal**,
    who has `wa_id IS NULL` by design and therefore no phone number to be named by. It is
    brain-api's `MessagePatient.id`, spelled as the caller knows it — the same name and the same
    value `PendingEmailClaimIn`/`PendingIdentityIn` already use, and the same handle
    `message_switchboard.send_message` sends as `external_id` on every relayed message.

    **EXACTLY ONE of the two, never both and never neither** — both present is `422`, as is
    neither. The pair is not a preference order: a body carrying both would be describing two
    different patients and there is no defensible rule for picking one.

    Declared as `UUID` rather than the contract's literal `str | None`: the handle IS a UUID
    here (`MessagePatient.id`) and both sibling internal schemas already type it that way, so a
    value that cannot be one could never resolve to a patient. Registered as a deviation in
    `tasks/TASK-003/results/brain-api.md`.

    > **The `external_id` leg reaches PreCheck through a DIFFERENT route** —
    > `/internal/brain-message/open`, not `/internal/precheck-handoff`, which is keyed on a
    > phone number. See CONTRACTS.md §12.3.2 (TASK-004) for why the inbound route was not it.

    `patient_name`/`booked_service` are OPTIONAL booking context (FEAT 38) forwarded
    verbatim to PreCheck; they do not participate in any gate here. `booked_service` rides
    only the `phone_number` leg — PreCheck's opening route does not declare it."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    # Optional ONLY in the schema sense: the model validator below still demands one of the
    # two handles, so the legacy two-field body validates and 422s exactly as it did.
    phone_number: Annotated[str, StringConstraints(min_length=8, max_length=15)] | None = None
    external_id: UUID | None = None

    # --- Optional booking context (FEAT 38) --------------------------------------
    # This model is the STRICT hop of the mesh (`extra="forbid"` above): until it knows
    # a field name, a sender using it 422s the WHOLE handoff — including the already
    # -shipped trigger that needs neither field. So this widening must be live BEFORE
    # secretarIA starts sending (FEAT 39); see the `frozen-contract-migration` skill.
    # `extra="forbid"` stays exactly as it was — this enlarges the KNOWN field set, it
    # does not relax validation.
    #
    # Both default to None so this schema deployed ALONE is a no-op: today's two-field
    # body keeps validating and forwarding byte-identically.
    #
    # PII: `patient_name` is patient-identifying free text — it must never reach a log
    # line on this path, nor an exception rendered into one (services/precheck_handoff.py).
    patient_name: str | None = Field(default=None, max_length=255)
    # The clinic's own appointment type, RAW — no normalization (product decision).
    booked_service: str | None = Field(default=None, max_length=255)

    @field_validator("phone_number")
    @classmethod
    def _phone_shape(cls, v: str | None) -> str | None:
        # `None` reaches here only when the caller sent an explicit `"phone_number": null`;
        # an omitted field keeps the default without running validators. Either way the
        # absence is the model validator's business, not the shape check's.
        if v is not None and not _PHONE_RE.match(v):
            raise ValueError("phone_number must be 8-15 digits")
        return v

    @model_validator(mode="after")
    def _exactly_one_handle(self) -> "PrecheckHandoffIn":
        """One handle, never two, never none — `422` otherwise (TASK-003 §5.1).

        Written as an equality on two `is None` tests so both wrong shapes take the SAME
        branch and produce the same message: a caller must not be able to learn, from the
        error, which of the two this service would have preferred.
        """
        if (self.phone_number is None) == (self.external_id is None):
            raise ValueError("exactly one of phone_number or external_id is required")
        return self


class PrecheckHandoffOut(BaseModel):
    """`POST /internal/precheck-handoff` response — PreCheck's own 200 body passed
    through verbatim (never re-derived): `seeded` for a freshly pre-seeded session,
    `already_active` when the patient already had one live."""

    status: Literal["seeded", "already_active"]


# --- Onboarding crons (CONTRACT_onboarding_v1.md §5 items 7-8; secretaria pulls/posts) ---


class InternalOnboardingTenantOut(BaseModel):
    """One row of `GET /internal/onboarding/tenants` — everything secretaria's onboarding
    crons (`run_onboarding_nudges`) need to decide who gets a retry nudge / config
    reminder / D+30 flag / D+60 closing email, without a second round-trip."""

    tenant_id: UUID
    onboarding_state: str
    blocker_reason: str | None
    config_status: str
    onboarding_anchor_at: datetime | None
    next_retry_at: datetime | None
    retry_paused: bool
    config_reminder_paused: bool
    config_reminder_anchor_at: datetime | None
    last_config_reminder_at: datetime | None
    closing_email_sent_at: datetime | None
    manual_review_flagged_at: datetime | None
    owner_email: str | None
    owner_name: str | None
    clinic_name: str
    subscription_active: bool
    # --- Task 2: Meta/WABA acceptance test-window reframe -----------------------------
    #: Whether this tenant's paid Stripe trial ran out before it ever reached
    #: 'conectado'/'ativo' and nobody has been notified yet
    #: (services.onboarding_sync.test_window_email_due). secretaria's cron POSTs
    #: `test_window_email_sent` (below) once it has actually sent the email.
    test_window_email_due: bool
    #: `Settings.STRIPE_TRIAL_PERIOD_DAYS` — the test-window length in days, so the cron
    #: never has to hardcode it.
    test_window_days: int
    #: `{FRONTEND_BASE_URL}/app/reativar` — where the email should send the tenant to
    #: restart the window (POST /doctor/onboarding/test-window/restart).
    test_window_restart_url: str


class InternalOnboardingListOut(BaseModel):
    items: list[InternalOnboardingTenantOut]


class InternalOnboardingEventIn(BaseModel):
    """`POST /internal/onboarding/tenants/{tenant_id}/events` body — one cron
    bookkeeping event. `retry_nudge_sent`/`config_reminder_sent` are RECURRING and
    always applied; `closing_email_sent`/`manual_review_flagged`/`test_window_email_sent`
    are ONE-SHOT (idempotent no-op once already set) — see
    `services/onboarding_sync.py::apply_onboarding_event`. `test_window_email_sent`
    (Task 2) sets `tenants.test_window_notified_at = at`.
    """

    model_config = ConfigDict(extra="forbid")

    event: Literal[
        "retry_nudge_sent",
        "config_reminder_sent",
        "closing_email_sent",
        "manual_review_flagged",
        "test_window_email_sent",
    ]
    at: datetime
    next_retry_at: datetime | None = None


class InternalOnboardingEventOut(BaseModel):
    """`applied=False` means a one-shot marker was already set — not an error."""

    applied: bool


class InternalWhatsAppConnectedIn(BaseModel):
    """`POST /internal/tenants/{tenant_id}/whatsapp-connected` body (TASK-093 Plano 3).

    The secretarIA connected the clinic's WhatsApp itself; `attempt_id` is ITS attempt id
    (the idempotency key - brain-api derives its own `signup_attempts` id from it). The ids
    are informational only: the number/token live in the secretarIA, never here.
    """

    model_config = ConfigDict(extra="forbid")

    attempt_id: str = Field(min_length=1, max_length=64)
    phone_number_id: str = Field(min_length=1, max_length=64)
    waba_id: str | None = Field(default=None, max_length=64)


class InternalWhatsAppConnectedOut(BaseModel):
    """`replayed=True`: this attempt was already recorded - nothing fired again."""

    onboarding_state: str
    replayed: bool


class InternalProfessionalEmailOut(BaseModel):
    """One professional's contact address, as secretarIA needs to reach them.

    `professional_id` is the SECRETARIA-side id (`users.professional_id`),
    which is what the caller holds — it knows appointments, not brain-api user
    ids. Serialised as a string so the consumer can compare it against
    `str(appointment.professional_id)` without a parse step.
    """

    professional_id: str
    email: str


class InternalProfessionalEmailsOut(BaseModel):
    """`GET /internal/tenants/{tenant_id}/professional-emails` response.

    A batch over the WHOLE tenant rather than a per-professional lookup: the
    consumer (secretarIA's post-booking notification hook) asks once per
    booking, and a per-id endpoint would invite an N+1 the moment anything
    needs two. Professionals with no linked user are simply absent — this is a
    "who can we reach" answer, not a roster.
    """

    items: list[InternalProfessionalEmailOut]


class InternalProfessionalAccountOut(BaseModel):
    """One linked professional's person key, as secretarIA needs to share their agenda.

    `professional_id` is the SECRETARIA-side id of this tenant membership
    (`users.professional_id`); `account_id` is the personal account behind it
    (`users.account_id` -> `staff_accounts.id`), the same for every clinic the person
    works in. Both serialised as strings. Deliberately NO e-mail, name or user id: the
    agenda link is keyed on the person, never on anything a person types.
    """

    professional_id: str
    account_id: str


class InternalStaffRolesOut(BaseModel):
    """`GET /internal/tenants/{tenant_id}/staff-roles` response (TASK-052 Task 16).

    The distinct roles (`users.role`, sorted) of the tenant's ACTIVE members — only roles,
    never a person: secretarIA needs to know whether the clinic has a working `secretary`.
    """

    roles: list[str]
