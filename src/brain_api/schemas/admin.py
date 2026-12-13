"""Pydantic v2 schemas for the platform-admin vertical (RBAC task, Part 1A).

Every response model WHITELISTS non-sensitive fields (tenant-secrets-encryption
never-leak rule). No `*Out` here declares `password_hash`, any `*_encrypted` column, or
any other secret — so an admin listing can never serialize one even if a raw ORM row is
handed to the wrong serializer (`extra="ignore"` drops stray attributes).

These endpoints are reachable ONLY by a platform `admin` JWT (router-level
`require_role("admin")`); see `api/admin.py`.
"""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from brain_api.services import catalog


class Page[T](BaseModel):
    """A uniform paginated envelope: `items` plus the resolved window + total count.

    `skip`/`limit` echo the request so the client can render pagination without
    re-deriving them. Used by every admin list endpoint.
    """

    items: list[T]
    total: int
    skip: int
    limit: int


# --- Tenants ---------------------------------------------------------------


class AdminTenantOut(BaseModel):
    """A tenant row for the admin tenants table.

    Assembled by the service (joins the entitlement flags + a user count); not a 1:1
    attribute map, so it is constructed explicitly rather than via `from_attributes`.
    Carries NO credentials (the `tenants` table holds none; secrets would live in a
    separate `tenant_credentials` table that does not exist here).
    """

    id: UUID
    clinic_name: str
    created_at: datetime
    plan: str
    status: str
    precheck_enabled: bool
    secretaria_enabled: bool
    users_count: int
    # TASK-118: id is in APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS (never pays).
    billing_excluded: bool = False
    # TASK-120: pays for real — a Stripe subscription linked, status active/trialing, and
    # not in the never-pays list. Courtesy / admin-enabled clinics (no subscription) are false.
    paying: bool = False
    # TASK-120: coupons on that subscription, read live from Stripe (cached). Empty when
    # there is none, when the clinic is not paying, or when Stripe could not be read.
    discounts: list["AdminDiscountOut"] = Field(default_factory=list)


class AdminDiscountOut(BaseModel):
    """One coupon on a paying clinic's subscription. Exactly one of `amount_off` (smallest
    currency unit: 4999 = R$ 49,99) and `percent_off` is set. `duration` is Stripe's
    `once | repeating | forever`."""

    amount_off: int | None = None
    percent_off: float | None = None
    currency: str | None = None
    duration: str | None = None


class EntitlementAdminOut(BaseModel):
    """Full entitlement record for one tenant (admin read).

    The Stripe linkage ids are scaffold identifiers (not secrets) and are surfaced for
    the admin; no token, key, or `*_encrypted` value is present on this model.
    """

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    tenant_id: UUID
    precheck_enabled: bool
    secretaria_enabled: bool
    plan: str
    precheck_plan: str | None = None
    # Families switched on outside Stripe (courtesy / admin / test clinic), see
    # `Entitlement.manual_products`.
    manual_products: list[str] = Field(default_factory=list)
    status: str
    addons: dict = Field(default_factory=dict)
    limits: dict = Field(default_factory=dict)
    usage: dict = Field(default_factory=dict)
    period_start: datetime | None = None
    period_end: datetime | None = None
    stripe_customer_id: str | None = None
    stripe_subscription_id: str | None = None
    updated_at: datetime | None = None


class AdminTenantDetailOut(BaseModel):
    """Full tenant detail (admin). Embeds the resolved entitlement record."""

    id: UUID
    clinic_name: str
    created_at: datetime
    updated_at: datetime
    users_count: int
    billing_excluded: bool = False
    entitlements: EntitlementAdminOut


class AdminTenantDeleteOut(BaseModel):
    """Result of deleting a clinic in cascade (DELETE /admin/tenants/{id}).

    `deleted` counts the brain-owned rows removed, per table. `secretaria.status` reports
    the cross-DB leg into secretaria's own database: `deleted` (its tenant row was
    removed), `absent` (it never had one — a PreCheck-only clinic), `kept_has_data`
    (secretaria refused because conversation history exists), `skipped_unconfigured`
    (secretaria not wired on brain-api), or `failed` (retryable error). A non-`deleted`
    secretaria status never means the brain deletion failed — that already committed.
    """

    tenant_id: UUID
    deleted: dict[str, int]
    secretaria: dict[str, str]


class AdminTenantCreateIn(BaseModel):
    """Create a TEST clinic outside Stripe: tenant + active entitlement + owner, one call.

    The admin picks which products to switch on (`precheck`/`secretaria`, both default
    False — any subset, including none). The owner is a `manager` with `is_owner` and
    `is_manager` set. Password policy is the same as `AdminUserCreateIn` (8–72 chars,
    letter + digit, bcrypt), hashed by the service and never echoed or logged.
    """

    model_config = ConfigDict(extra="forbid")

    clinic_name: str = Field(min_length=1, max_length=255)
    email: EmailStr = Field(max_length=320)
    name: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=8, max_length=72)
    precheck: bool = False
    secretaria: bool = False

    @field_validator("clinic_name", "name")
    @classmethod
    def _not_blank(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v

    @field_validator("password")
    @classmethod
    def _password_policy(cls, v: str) -> str:
        return _check_password_composition(v)


class AdminTenantCreateOut(BaseModel):
    """Result of `POST /admin/tenants`: the new tenant id, its entitlement as written and
    the owner user. Carries no `password_hash`. The entitlement's Stripe ids are always
    `null` here. `billing_excluded` says whether the id is already in
    APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS (normally false for a brand-new id)."""

    tenant_id: UUID
    clinic_name: str
    billing_excluded: bool
    entitlements: "EntitlementAdminOut"
    owner: "AdminUserOut"


class EntitlementPatchIn(BaseModel):
    """Partial update of a tenant's entitlement (admin manual activation, pre-Stripe).

    Every field is optional — only those present are applied. This is how a product/plan
    is switched on for a tenant before Stripe exists. All values are validated against
    the catalog (`services/catalog.py`): `plan` must be an assignable catalog plan,
    `addons` keys must be known add-on ids (bool values), `limits` keys must be known
    limit keys (non-negative ints). Setting `plan` re-materializes products/addons/limits
    from the catalog; explicit fields in the same patch override that (see the service).
    """

    model_config = ConfigDict(extra="forbid")

    precheck_enabled: bool | None = None
    secretaria_enabled: bool | None = None
    plan: str | None = Field(default=None, max_length=32)
    status: Literal["active", "trialing", "past_due", "canceled", "inactive"] | None = None
    addons: dict[str, bool] | None = None
    limits: dict[str, int] | None = None

    @field_validator("plan")
    @classmethod
    def _plan_in_catalog(cls, v: str | None) -> str | None:
        """Only assignable catalog plans may be written (legacy aliases normalize).

        A reserved slot (available=False, e.g. a future second tier) would be rejected
        until product defines it — no tenant may be put on a plan with no feature set.
        The catalog has no such slot today (single secretaria_basico plan).
        """
        if v is None:
            return v
        plan = catalog.get_plan(v)
        if plan is None or plan.id not in catalog.ASSIGNABLE_PLAN_IDS:
            raise ValueError(
                f"unknown or unassignable plan {v!r}; "
                f"assignable: {sorted(catalog.ASSIGNABLE_PLAN_IDS)}"
            )
        return plan.id

    @field_validator("addons")
    @classmethod
    def _addon_keys_in_catalog(cls, v: dict[str, bool] | None) -> dict[str, bool] | None:
        if v is not None and (unknown := set(v) - catalog.ADDON_IDS):
            raise ValueError(f"unknown addon ids: {sorted(unknown)}")
        return v

    @field_validator("limits")
    @classmethod
    def _limit_keys_in_catalog(cls, v: dict[str, int] | None) -> dict[str, int] | None:
        if v is not None:
            if unknown := set(v) - catalog.LIMIT_KEYS:
                raise ValueError(f"unknown limit keys: {sorted(unknown)}")
            if negative := [k for k, n in v.items() if n < 0]:
                raise ValueError(f"limits must be >= 0: {sorted(negative)}")
        return v


#: Ceiling for an admin-set professional capacity. A typo (e.g. 1000) must be refused,
#: not silently granted; raise it here if a real clinic ever needs more.
ADMIN_MAX_PROFESSIONALS = 50

#: Why a clinic's professional capacity cannot be edited by the admin right now.
#: `stripe_managed` — a Stripe subscription owns the row (the next webhook would undo the
#: edit). `secretaria_disabled` — the cap only means something to the secretarIA.
CapacityBlockedReason = Literal["stripe_managed", "secretaria_disabled"]


class ProfessionalCapacityIn(BaseModel):
    """`PUT /admin/tenants/{id}/professional-capacity` — the ONE field the admin sets.

    Closed body (`extra="forbid"`): the add-on flag and every other limit are derived
    server-side, never accepted from the client.
    """

    model_config = ConfigDict(extra="forbid")

    max_professionals: int = Field(ge=1, le=ADMIN_MAX_PROFESSIONALS)


class ProfessionalCapacityOut(BaseModel):
    """How many professionals a clinic may keep active, and how many it has now.

    `active_professionals` is read live from the secretarIA roster; `None` means it could
    not be read (secretarIA unconfigured/unreachable, or the product is off) — never 0.
    `editable` is False exactly when `blocked_reason` is set.
    """

    tenant_id: UUID
    max_professionals: int
    multi_professional: bool
    active_professionals: int | None
    editable: bool
    blocked_reason: CapacityBlockedReason | None = None
    max_allowed: int = ADMIN_MAX_PROFESSIONALS


# --- Clinic operational e-mail (lives in secretarIA, `Tenant.contact_email`) ----


class AdminContactEmailIn(BaseModel):
    """`PATCH /admin/tenants/{id}/contact-email`. The key is REQUIRED (no default): `null`
    or a blank string clears the e-mail, an absent key is a 422 so a client bug can never
    silently erase it. The value is trimmed and lowercased before validation."""

    model_config = ConfigDict(extra="forbid")

    contact_email: EmailStr | None = Field(max_length=320)

    @field_validator("contact_email", mode="before")
    @classmethod
    def _normalize(cls, v: object) -> object:
        if isinstance(v, str):
            v = v.strip().lower()
            return v or None
        return v


class AdminContactEmailOut(BaseModel):
    """The clinic's operational e-mail as secretarIA holds it (`null` = none registered)."""

    model_config = ConfigDict(extra="forbid")

    tenant_id: UUID
    contact_email: str | None


# --- Users -----------------------------------------------------------------


def _check_password_composition(v: str) -> str:
    """Minimum composition: length is enforced by the Field; require letter + digit so a
    purely-numeric or purely-alphabetic password is rejected (422). Shared by every admin
    schema that takes a password, so the policy cannot drift between them."""
    if not any(c.isalpha() for c in v) or not any(c.isdigit() for c in v):
        raise ValueError("password must contain at least one letter and one digit")
    return v


class AdminUserOut(BaseModel):
    """A user row for the admin users table. NEVER declares `password_hash`.

    `clinic_name` is `None` for a platform admin (no tenant); the portal renders that as
    "Platform Admin". Built by the service (joins the tenant name). `is_manager`/
    `is_owner` are role-taxonomy round booleans (always present, default False for admin
    rows and for a plain `doctor` that is neither).
    """

    id: UUID
    tenant_id: UUID | None
    clinic_name: str | None
    email: str
    name: str
    role: str
    is_manager: bool
    is_owner: bool
    created_at: datetime


class AdminUserCreateIn(BaseModel):
    """Create a user in any tenant, with any role (admin tooling, Part 1A).

    Password is bcrypt-hashed by the service and never echoed back. bcrypt truncates at
    72 bytes, so a longer password is rejected (422) rather than silently truncated.

    `is_manager`/`is_owner` (role-taxonomy round): explicit opt-in flags, both default
    False. `is_owner` via admin tooling is a deliberate, explicit act — the admin UI does
    not send it today, so every admin-created user reads as a non-owner unless a caller
    sets it by hand. `is_manager` is likewise explicit for a `doctor`; for role `manager`
    the service forces it True regardless (a pure manager role is trivially "a manager" —
    same idiom as PreCheck's role/flag handling).

    `secretary` (secretary round, 2026-08-14) is a tenant role like doctor/manager: it
    requires a `tenant_id` and takes both flags verbatim (nothing is forced — a
    receptionist is neither the clinic's owner nor its manager unless a caller says so).
    """

    email: EmailStr = Field(max_length=320)
    name: str = Field(min_length=1, max_length=255)
    # Policy: 8–72 chars (bcrypt's 72-byte ceiling), at least one letter and one digit.
    password: str = Field(min_length=8, max_length=72)
    role: Literal["admin", "doctor", "manager", "secretary"]
    # Required for tenant roles; must be absent for a platform admin (validated below).
    tenant_id: UUID | None = None
    is_manager: bool = False
    is_owner: bool = False

    @field_validator("password")
    @classmethod
    def _password_policy(cls, v: str) -> str:
        return _check_password_composition(v)

    @model_validator(mode="after")
    def _check_role_tenant_consistency(self) -> "AdminUserCreateIn":
        """A platform admin has no tenant, and cannot also be marked owner/manager (those
        are tenant-scoped clinic concepts); every tenant role must name a tenant."""
        if self.role == "admin":
            if self.tenant_id is not None:
                raise ValueError("admin users are platform-level and take no tenant_id")
            if self.is_manager or self.is_owner:
                raise ValueError("admin users cannot be marked is_manager/is_owner")
        elif self.tenant_id is None:
            raise ValueError("doctor/manager/secretary users require a tenant_id")
        return self


# --- Demo requests ---------------------------------------------------------


class AdminDemoRequestOut(BaseModel):
    """A demo/lead row for the admin demo-requests table (brain's own table)."""

    model_config = ConfigDict(from_attributes=True, extra="ignore")

    id: UUID
    name: str
    email: str
    clinic: str | None
    profile: str | None
    product_interest: str | None
    message: str | None
    source: str | None
    status: str
    created_at: datetime


class AdminDemoRequestPatchIn(BaseModel):
    """Move a demo request along the pipeline.

    The portal's three row actions ("Marcar como contatado", "Converter em tenant",
    "Descartar") map to these three target statuses. `new` is the initial state and is
    not a valid PATCH target.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["contacted", "converted", "dismissed"]


# --- Inbound signup leads (TASK-115) ---------------------------------------


class AdminInboundLeadOut(BaseModel):
    """A person who proved an e-mail in the public signup, and how far they got.

    Built by the service (`abandoned` is derived from the stage and the last activity, not
    stored). Carries contact data typed into the form: it is for the admin table only and
    never goes into a log line.
    """

    model_config = ConfigDict(extra="ignore")

    id: UUID
    email: str
    name: str
    clinic_name: str
    phone: str
    catalog_ids: list[str]
    tenant_id: UUID | None
    stage: str
    created_at: datetime
    last_activity_at: datetime
    subscribed_at: datetime | None
    first_paid_at: datetime | None
    consent_at: datetime | None
    consent_version: str | None
    contact_status: str
    abandoned: bool


class AdminInboundLeadPatchIn(BaseModel):
    """Record what the team did about a lead. Nothing else is editable."""

    model_config = ConfigDict(extra="forbid")

    contact_status: Literal["new", "contacted", "converted", "dismissed"]


# --- Doctor-mode impersonation ("Modo médico") -----------------------------


class ImpersonationTokenOut(BaseModel):
    """A minted doctor session for the admin "Modo médico" handoff.

    `access_token` is shape-identical to that doctor's own `/auth/token` login (claims
    `sub`=doctor user / `tenant_id` / `role`), so the doctor portal + PreCheck SSO accept
    it UNCHANGED — the admin literally acts as that clinic's user. The remaining fields are
    non-secret display data the portal shows in the "you are in doctor mode" banner; no
    `password_hash` or other secret ever rides along.
    """

    access_token: str
    token_type: str = "bearer"
    tenant_id: UUID
    clinic_name: str
    email: str
    role: str
    expires_in: int
