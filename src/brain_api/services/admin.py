"""Admin service layer — cross-tenant reads/writes for platform admins (Part 1A).

Backs the `/admin/*` endpoints, which are role-gated to `admin` in `api/admin.py`. By
design these functions are tenant-agnostic: an admin acts across every tenant. Writes
commit explicitly (the request session is not auto-committing), mirroring `services/demo`.

Nothing here returns a `password_hash` or any secret — callers serialize through the
whitelisted `*Out` schemas in `schemas/admin.py`.
"""

import asyncio
from dataclasses import dataclass
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import delete as sa_delete, func, select, update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.billing_exclusion import is_billing_excluded
from brain_api.core.logging import get_logger
from brain_api.core.security import create_access_token, hash_password
from brain_api.models import (
    DemoRequest,
    Entitlement,
    InboundLead,
    PrecheckAccountLink,
    PrivacyRequest,
    RefreshToken,
    SignupAttempt,
    SignupIntent,
    Tenant,
    UsageEvent,
    User,
)
from brain_api.models.user import (
    ROLE_DOCTOR,
    ROLE_MANAGER,
    ROLE_TENANT_OWNER,
    ROLE_TENANT_STAFF,
)
from brain_api.schemas.admin import (
    AdminContactEmailOut,
    AdminDemoRequestOut,
    AdminDiscountOut,
    AdminTenantCreateIn,
    AdminTenantCreateOut,
    AdminTenantDetailOut,
    AdminTenantOut,
    AdminUserCreateIn,
    AdminUserOut,
    EntitlementAdminOut,
    EntitlementPatchIn,
    ImpersonationTokenOut,
)
from brain_api.services import catalog, secretaria_client, secretaria_provisioning
from brain_api.services.entitlements import ACTIVE_STATUSES
from brain_api.services.subscription_discounts import DiscountInfo, subscription_discounts

logger = get_logger(__name__)

# LEGACY (pre role-taxonomy round): still accepted here purely so a pre-existing row that
# was never backfilled (e.g. a not-yet-migrated environment) is still recognized as a
# doctor-portal user by impersonation. New rows are never written with these.
_LEGACY_DOCTOR_ROLES = (ROLE_TENANT_OWNER, ROLE_TENANT_STAFF)


def _entitlement_out(tenant_id: UUID, ent: Entitlement | None) -> EntitlementAdminOut:
    """Project an Entitlement row (or a coherent default when absent) to its admin view.

    Mirrors the "never 404 a valid tenant for entitlements" rule: a tenant without a row
    reads as all-products-off / free / inactive rather than an error.
    """
    if ent is None:
        return EntitlementAdminOut(
            tenant_id=tenant_id,
            precheck_enabled=False,
            secretaria_enabled=False,
            plan="free",
            status="inactive",
        )
    return EntitlementAdminOut.model_validate(ent)


# --- Tenants ---------------------------------------------------------------


async def list_tenants(
    session: AsyncSession, skip: int, limit: int
) -> tuple[list[AdminTenantOut], int]:
    """Return one page of tenants (newest first) + the total count.

    Assembles each row from three small queries (tenant page, their entitlement flags,
    their user counts) rather than one entity+aggregate+group_by query — robust across
    SQLite (tests) and Postgres (prod), and trivial at MVP scale.
    """
    total = await session.scalar(select(func.count()).select_from(Tenant)) or 0
    tenants = (
        await session.scalars(
            select(Tenant).order_by(Tenant.created_at.desc()).offset(skip).limit(limit)
        )
    ).all()
    if not tenants:
        return [], total

    ids = [t.id for t in tenants]
    ents = {
        e.tenant_id: e
        for e in (
            await session.scalars(select(Entitlement).where(Entitlement.tenant_id.in_(ids)))
        ).all()
    }
    counts = {
        tid: count
        for tid, count in (
            await session.execute(
                select(User.tenant_id, func.count(User.id))
                .where(User.tenant_id.in_(ids), User.removed_at.is_(None))
                .group_by(User.tenant_id)
            )
        ).all()
    }

    paying_subs = {
        t.id: str(ents[t.id].stripe_subscription_id)
        for t in tenants
        if t.id in ents and is_paying(ents[t.id])
    }
    discounts = await _discounts_for(paying_subs)

    items = [
        AdminTenantOut(
            id=t.id,
            clinic_name=t.clinic_name,
            created_at=t.created_at,
            plan=ents[t.id].plan if t.id in ents else "free",
            status=ents[t.id].status if t.id in ents else "inactive",
            precheck_enabled=ents[t.id].precheck_enabled if t.id in ents else False,
            secretaria_enabled=ents[t.id].secretaria_enabled if t.id in ents else False,
            users_count=counts.get(t.id, 0),
            billing_excluded=is_billing_excluded(t.id),
            paying=t.id in paying_subs,
            discounts=discounts.get(t.id, []),
        )
        for t in tenants
    ]
    return items, total


def is_paying(ent: Entitlement) -> bool:
    """TASK-120: the clinic pays for real — a Stripe subscription is linked, its status is
    active/trialing, and the clinic is not in the never-pays list. A clinic switched on by
    hand (courtesy or admin, `manual_products`, no subscription) is not paying."""
    return (
        bool(ent.stripe_subscription_id)
        and ent.status in ACTIVE_STATUSES
        and not is_billing_excluded(ent.tenant_id)
    )


#: At most this many Stripe reads in flight for one admin page.
_DISCOUNT_READ_CONCURRENCY = 5


async def _discounts_for(paying_subs: dict[UUID, str]) -> dict[UUID, list[AdminDiscountOut]]:
    """Coupons per paying clinic (TASK-120), read from Stripe through
    `subscription_discounts` (cached, fail-soft: an unreadable one is just left out)."""
    if not paying_subs:
        return {}
    gate = asyncio.Semaphore(_DISCOUNT_READ_CONCURRENCY)

    async def one(sub_id: str) -> tuple[DiscountInfo, ...] | None:
        async with gate:
            return await subscription_discounts(sub_id)

    keys = list(paying_subs)
    results = await asyncio.gather(*(one(paying_subs[tid]) for tid in keys))
    return {
        tid: [
            AdminDiscountOut(
                amount_off=d.amount_off,
                percent_off=d.percent_off,
                currency=d.currency,
                duration=d.duration,
            )
            for d in found
        ]
        for tid, found in zip(keys, results, strict=True)
        if found
    }


async def get_tenant_detail(session: AsyncSession, tenant_id: UUID) -> AdminTenantDetailOut:
    """Full tenant detail + its entitlement record. 404 if the tenant does not exist."""
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
    ent = await session.get(Entitlement, tenant_id)
    users_count = (
        await session.scalar(
            select(func.count())
            .select_from(User)
            .where(User.tenant_id == tenant_id, User.removed_at.is_(None))
        )
        or 0
    )
    return AdminTenantDetailOut(
        id=tenant.id,
        clinic_name=tenant.clinic_name,
        created_at=tenant.created_at,
        updated_at=tenant.updated_at,
        users_count=users_count,
        billing_excluded=is_billing_excluded(tenant.id),
        entitlements=_entitlement_out(tenant_id, ent),
    )


# --- Tenant deletion (cascade) ---------------------------------------------


@dataclass(frozen=True)
class TenantDeletionResult:
    """Outcome of a tenant deletion: brain rows removed + the secretaria leg status."""

    tenant_id: UUID
    counts: dict[str, int]  # brain-owned rows deleted, per table
    # {"status": deleted|absent|kept_has_data|skipped_unconfigured|failed}
    secretaria: dict[str, str]


async def _bulk_delete(session: AsyncSession, model: type, whereclause: object) -> int:
    """DELETE every row of `model` matching `whereclause`; return the row count."""
    result = await session.execute(sa_delete(model).where(whereclause))
    return result.rowcount or 0


async def _delete_secretaria_tenant(tenant_id: UUID) -> dict[str, str]:
    """Best-effort delete of the tenant's row in secretaria's own DB (never raises).

    Mirrors the cross-DB erasure fan-out's fail-soft markers: a failing / unconfigured /
    inapplicable secretaria leg NEVER undoes the brain deletion (which already committed).
    The tenant shares one UUID across the mesh, so this targets the same clinic there.
    """
    try:
        await secretaria_client.delete_tenant(tenant_id)
        return {"status": "deleted"}
    except HTTPException as exc:
        # 404 -> the clinic never had a secretaria row (PreCheck-only); 409 -> secretaria
        # kept it because conversation history exists; 503 -> secretaria not configured on
        # brain-api; anything else (502, ...) -> a real failure worth retrying.
        result = {
            status.HTTP_404_NOT_FOUND: "absent",
            status.HTTP_409_CONFLICT: "kept_has_data",
            status.HTTP_503_SERVICE_UNAVAILABLE: "skipped_unconfigured",
        }.get(exc.status_code, "failed")
        logger.warning(
            "admin_tenant_delete_secretaria_leg",
            tenant_id=str(tenant_id),
            upstream_status=exc.status_code,
            result=result,
        )
        return {"status": result}
    except Exception:  # defensive: the secretaria leg must never surface as a 500
        logger.warning("admin_tenant_delete_secretaria_leg_error", tenant_id=str(tenant_id))
        return {"status": "failed"}


async def delete_tenant(session: AsyncSession, tenant_id: UUID) -> TenantDeletionResult:
    """Delete a clinic and everything brain-api owns for it, then best-effort secretaria.

    404 if the tenant does not exist. Child rows are deleted EXPLICITLY in FK-safe order
    (not left to Postgres `ON DELETE CASCADE`) so the behavior is identical on SQLite
    (tests, no FK enforcement) and Postgres (prod) — the same robustness rationale as
    `list_tenants`. `privacy_requests` are LGPD audit rows that must OUTLIVE the account,
    so their `requested_by` is nulled rather than the row deleted (matching the column's
    own `ON DELETE SET NULL`); an `inbound_leads` row is detached the same way (kept, tenant
    nulled) because it records that the person reached us. The secretaria leg runs AFTER the
    brain commit and is best-effort: it can never resurrect or block the brain deletion.
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")

    # Ids of this tenant's users — needed to reach user-scoped children (and to preserve
    # the audit rows that reference them) before the users themselves are deleted.
    user_ids = list(
        (await session.scalars(select(User.id).where(User.tenant_id == tenant_id))).all()
    )

    counts: dict[str, int] = {}
    if user_ids:
        # Keep LGPD audit rows; just detach them from the users about to disappear.
        await session.execute(
            sa_update(PrivacyRequest)
            .where(PrivacyRequest.requested_by.in_(user_ids))
            .values(requested_by=None)
        )
        counts["refresh_tokens"] = await _bulk_delete(
            session, RefreshToken, RefreshToken.user_id.in_(user_ids)
        )
    else:
        counts["refresh_tokens"] = 0

    # Children of users and/or the tenant, deleted before their parents.
    counts["precheck_links"] = await _bulk_delete(
        session, PrecheckAccountLink, PrecheckAccountLink.tenant_id == tenant_id
    )
    counts["users"] = await _bulk_delete(session, User, User.tenant_id == tenant_id)
    counts["entitlements"] = await _bulk_delete(
        session, Entitlement, Entitlement.tenant_id == tenant_id
    )
    counts["usage_events"] = await _bulk_delete(
        session, UsageEvent, UsageEvent.tenant_id == tenant_id
    )
    counts["signup_attempts"] = await _bulk_delete(
        session, SignupAttempt, SignupAttempt.tenant_id == tenant_id
    )
    counts["signup_intents"] = await _bulk_delete(
        session, SignupIntent, SignupIntent.tenant_id == tenant_id
    )

    # The inbound lead is the prospecting record: it outlives the clinic with no tenant.
    # (Postgres does this through `ON DELETE SET NULL`; SQLite does not enforce FKs.)
    await session.execute(
        sa_update(InboundLead).where(InboundLead.tenant_id == tenant_id).values(tenant_id=None)
    )

    await session.delete(tenant)
    await session.commit()

    secretaria = await _delete_secretaria_tenant(tenant_id)
    return TenantDeletionResult(tenant_id=tenant_id, counts=counts, secretaria=secretaria)


# --- Entitlements ----------------------------------------------------------


# Which real catalog plan an admin-created test clinic lands on, per chosen product set.
# A catalog plan (not `free` with flags flipped) because `secretaria_tier` is derived from
# the plan and travels to secretarIA over /internal; `free` would carry tier None.
_TEST_TENANT_PLANS: dict[tuple[bool, bool], str] = {
    (False, False): catalog.PLAN_FREE,
    (True, False): catalog.PLAN_PRECHECK_ADVANCED,
    (False, True): catalog.PLAN_SECRETARIA_BASICO,
    (True, True): catalog.PLAN_COMPLETE_CLINIC_COMBO,
}


async def create_tenant(
    session: AsyncSession, payload: AdminTenantCreateIn
) -> AdminTenantCreateOut:
    """Create a clinic outside Stripe: tenant + active entitlement + owner, atomically.

    No Stripe link, ever: this path never writes `stripe_customer_id`/
    `stripe_subscription_id`, and (TASK-118) it stays out of every payment path only once the
    admin adds its id to `APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS` (`core/billing_exclusion.py`).

    The entitlement is materialized from a real catalog plan picked by the product set
    (`_TEST_TENANT_PLANS`), so addons/limits/tier are coherent with a paying clinic on the
    same products; `status="active"`. The owner is a `manager` with `is_owner` and
    `is_manager` (same idiom as `create_user`). `brain_message_enabled` keeps its default.

    After the commit, `ensure_products_provisioned` creates the downstream rows in
    secretarIA/PreCheck for the products turned on (fail-soft; lazy retry heals an outage).
    409 if the email is already registered, checked up front and on the unique constraint.
    """
    email = payload.email.lower()
    from brain_api.services.staff_accounts import adopt_new_user, email_registered

    if await email_registered(session, email):
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")

    tenant = Tenant(clinic_name=payload.clinic_name)
    session.add(tenant)
    await session.flush()  # assign tenant.id

    user = User(
        tenant_id=tenant.id,
        email=email,
        name=payload.name,
        password_hash=hash_password(payload.password),
        role=ROLE_MANAGER,
        is_manager=True,
        is_owner=True,
    )
    session.add(user)

    plan = _TEST_TENANT_PLANS[(payload.precheck, payload.secretaria)]
    ent = Entitlement(
        tenant_id=tenant.id,
        plan=plan,
        status="active",
        **catalog.compute_entitlement_state(plan),
    )
    ent.manual_products = catalog.families_enabled(ent)  # no Stripe, ever: every family is manual
    session.add(ent)
    try:
        await session.flush()
        await adopt_new_user(session, user)
        await session.commit()
    except IntegrityError:
        # A concurrent create raced the check above; users.email unique is the real guard.
        await session.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered") from None

    await session.refresh(tenant)
    await session.refresh(user)
    await session.refresh(ent)
    # DTO before the bridges: they commit (and the PreCheck one rolls back on failure).
    out = AdminTenantCreateOut(
        tenant_id=tenant.id,
        clinic_name=tenant.clinic_name,
        billing_excluded=is_billing_excluded(tenant.id),
        entitlements=EntitlementAdminOut.model_validate(ent),
        owner=AdminUserOut(
            id=user.id,
            tenant_id=user.tenant_id,
            clinic_name=tenant.clinic_name,
            email=user.email,
            name=user.name,
            role=user.role,
            is_manager=user.is_manager,
            is_owner=user.is_owner,
            created_at=user.created_at,
        ),
    )

    # Import local: onboarding_sync -> billing formaria ciclo no import.
    from brain_api.services import onboarding_sync

    await onboarding_sync.ensure_products_provisioned(session, out.tenant_id)
    return out


_CONTACT_EMAIL_ERRORS = {
    secretaria_provisioning.CONTACT_EMAIL_NOT_FOUND: (
        status.HTTP_404_NOT_FOUND,
        "secretaria_tenant_not_found",
    ),
    secretaria_provisioning.CONTACT_EMAIL_INVALID: (
        422,
        "invalid_contact_email",
    ),
    secretaria_provisioning.CONTACT_EMAIL_UNAVAILABLE: (
        status.HTTP_502_BAD_GATEWAY,
        "secretaria_unavailable",
    ),
}


def _contact_email_out(
    tenant_id: UUID, result: secretaria_provisioning.ContactEmailResult
) -> AdminContactEmailOut:
    if result.status != secretaria_provisioning.CONTACT_EMAIL_OK:
        code, detail = _CONTACT_EMAIL_ERRORS[result.status]
        raise HTTPException(code, detail)
    return AdminContactEmailOut(tenant_id=tenant_id, contact_email=result.contact_email)


async def get_contact_email(session: AsyncSession, tenant_id: UUID) -> AdminContactEmailOut:
    """The clinic's operational e-mail, read live from secretarIA. 404 `Tenant not found`
    if brain-api has no such tenant (secretarIA is not called)."""
    if await session.get(Tenant, tenant_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
    return _contact_email_out(tenant_id, await secretaria_provisioning.get_contact_email(tenant_id))


async def set_contact_email(
    session: AsyncSession, tenant_id: UUID, contact_email: str | None
) -> AdminContactEmailOut:
    """Set (or clear, with `None`) the clinic's operational e-mail in secretarIA. Nothing is
    stored in brain-api. Same 404 / mapped errors as `get_contact_email`."""
    if await session.get(Tenant, tenant_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
    result = await secretaria_provisioning.set_contact_email(tenant_id, contact_email)
    return _contact_email_out(tenant_id, result)


async def get_entitlement(session: AsyncSession, tenant_id: UUID) -> EntitlementAdminOut:
    """Read a tenant's entitlement record (defaults when no row). 404 if no such tenant."""
    if await session.get(Tenant, tenant_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
    ent = await session.get(Entitlement, tenant_id)
    return _entitlement_out(tenant_id, ent)


async def update_entitlement(
    session: AsyncSession, tenant_id: UUID, patch: EntitlementPatchIn
) -> EntitlementAdminOut:
    """Apply a partial entitlement update, materialized through the catalog (pre-Stripe).

    Upserts: a tenant with no entitlement row yet gets one created. Only the fields the
    client actually sent are applied (`exclude_unset`); a `null` for a non-nullable
    column is ignored rather than written.

    Materialization order (CONTRACTS.md §11): setting `plan` first rewrites the product
    flags, `addons` and `limits` from the catalog (`compute_entitlement_state` — the same
    derivation the future Stripe webhook recompute uses); explicit fields in the SAME
    patch then override that. A patched `addons` is normalized to the full catalog keyset
    and `limits` recomputed from it; an explicit `limits` finally merges on top as a
    manual override.
    """
    if await session.get(Tenant, tenant_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")

    ent = await session.get(Entitlement, tenant_id)
    if ent is None:
        ent = Entitlement(tenant_id=tenant_id)
        session.add(ent)

    data = patch.model_dump(exclude_unset=True)

    if data.get("plan") is not None:
        # Schema validation guarantees an assignable catalog plan (aliases normalized).
        ent.plan = data["plan"]
        ent.precheck_plan = (
            None  # a plan patch re-materializes ONE plan; the tier column is for dual rows
        )
        state = catalog.compute_entitlement_state(ent.plan)
        ent.precheck_enabled = state["precheck_enabled"]
        ent.secretaria_enabled = state["secretaria_enabled"]
        # Whole-dict reassignment is what triggers JSON change tracking; in-place edits
        # to a JSON column would not persist without flag_modified.
        ent.addons = state["addons"]
        ent.limits = state["limits"]

    if data.get("status") is not None:
        ent.status = data["status"]
    if data.get("precheck_enabled") is not None:
        ent.precheck_enabled = data["precheck_enabled"]
    if data.get("secretaria_enabled") is not None:
        ent.secretaria_enabled = data["secretaria_enabled"]

    if data.get("addons") is not None:
        # A professionals cap the admin set (`services/professional_capacity.py`) survives
        # an unrelated add-on edit while `multi_professional` stays on. A plan patch in the
        # same request is a deliberate reset, so it does not carry the cap over.
        multi = catalog.ADDON_MULTI_PROFESSIONAL
        kept_cap = (
            (ent.limits or {}).get(catalog.LIMIT_PROFESSIONALS)
            if data.get("plan") is None and (ent.addons or {}).get(multi)
            else None
        )
        # Normalize to the full keyset: plan defaults, then the patched flags on top.
        ent.addons = {**catalog.default_addons(ent.plan), **data["addons"]}
        ent.limits = catalog.compute_limits(ent.plan, ent.addons)
        if kept_cap is not None and ent.addons.get(multi):
            ent.limits = {**ent.limits, catalog.LIMIT_PROFESSIONALS: kept_cap}

    if data.get("limits") is not None:
        # Manual override merges over the (re)computed limits — an admin can raise one
        # cap without restating the rest.
        ent.limits = {**catalog.compute_limits(ent.plan, ent.addons or {}), **data["limits"]}

    if not ent.stripe_subscription_id:
        # No subscription behind the row: whatever is switched on now is manual. WITH a
        # subscription this stays untouched — the next Stripe event still owns the row
        # (documented behavior, docs/CHECKPOINT_billing_add_product.md).
        ent.manual_products = catalog.families_enabled(ent)

    await session.commit()
    await session.refresh(ent)
    out = EntitlementAdminOut.model_validate(ent)

    # Ligar um produto por aqui é um caminho de ativação como o checkout: sem as pontes,
    # a clínica fica sem linha na secretarIA/PreCheck (404 no Brain-Message). Pós-commit,
    # nunca levanta. Import local: onboarding_sync -> billing formaria ciclo no import.
    from brain_api.services import onboarding_sync

    await onboarding_sync.ensure_products_provisioned(session, tenant_id)
    return out


# --- Users -----------------------------------------------------------------


async def list_users(
    session: AsyncSession, skip: int, limit: int
) -> tuple[list[AdminUserOut], int]:
    """Return one page of users (newest first) + the total count.

    Left-joins the tenant so the table can show the clinic name (or "Platform Admin" for
    a null tenant). `password_hash` is never selected into the response shape.
    """
    # TASK-124: a person removed from a clinic (tombstone) is not a user of the platform any more.
    total = (
        await session.scalar(
            select(func.count()).select_from(User).where(User.removed_at.is_(None))
        )
        or 0
    )
    rows = (
        await session.execute(
            select(User, Tenant.clinic_name)
            .outerjoin(Tenant, User.tenant_id == Tenant.id)
            .where(User.removed_at.is_(None))
            .order_by(User.created_at.desc())
            .offset(skip)
            .limit(limit)
        )
    ).all()
    items = [
        AdminUserOut(
            id=user.id,
            tenant_id=user.tenant_id,
            clinic_name=clinic_name,
            email=user.email,
            name=user.name,
            role=user.role,
            is_manager=user.is_manager,
            is_owner=user.is_owner,
            created_at=user.created_at,
        )
        for user, clinic_name in rows
    ]
    return items, total


async def create_user(session: AsyncSession, payload: AdminUserCreateIn) -> AdminUserOut:
    """Create a user in any tenant with any role. Email is stored lower-cased.

    409 if the email already exists; 404 if a named tenant does not exist. The password
    is bcrypt-hashed here and never returned.

    `is_manager` effective value: a `manager` role IS already a manager (PreCheck-style
    idiom — a pure manager role doesn't need the flag restated), so it is forced True
    regardless of what the payload sent; any other role takes the payload's flag verbatim
    (default False). `is_owner` always takes the payload's flag verbatim — owner via admin
    tooling is a deliberate, explicit act (the admin UI does not send it today).
    """
    email = payload.email.lower()
    from brain_api.services.staff_accounts import adopt_new_user, email_registered

    if await email_registered(session, email):
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")

    clinic_name: str | None = None
    if payload.tenant_id is not None:
        tenant = await session.get(Tenant, payload.tenant_id)
        if tenant is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant not found")
        clinic_name = tenant.clinic_name

    is_manager = True if payload.role == ROLE_MANAGER else payload.is_manager

    user = User(
        tenant_id=payload.tenant_id,
        email=email,
        name=payload.name,
        password_hash=hash_password(payload.password),
        role=payload.role,
        is_manager=is_manager,
        is_owner=payload.is_owner,
    )
    session.add(user)
    try:
        await session.flush()
        await adopt_new_user(session, user)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "Email already registered") from None
    await session.refresh(user)
    return AdminUserOut(
        id=user.id,
        tenant_id=user.tenant_id,
        clinic_name=clinic_name,
        email=user.email,
        name=user.name,
        role=user.role,
        is_manager=user.is_manager,
        is_owner=user.is_owner,
        created_at=user.created_at,
    )


# --- Demo requests ---------------------------------------------------------


async def list_demo_requests(
    session: AsyncSession, skip: int, limit: int
) -> tuple[list[AdminDemoRequestOut], int]:
    """Return one page of demo requests (newest first) + the total count."""
    total = await session.scalar(select(func.count()).select_from(DemoRequest)) or 0
    rows = (
        await session.scalars(
            select(DemoRequest).order_by(DemoRequest.created_at.desc()).offset(skip).limit(limit)
        )
    ).all()
    return [AdminDemoRequestOut.model_validate(r) for r in rows], total


async def update_demo_request(
    session: AsyncSession, demo_id: UUID, new_status: str
) -> AdminDemoRequestOut:
    """Move a demo request to `contacted` / `converted` / `dismissed`. 404 if missing."""
    row = await session.get(DemoRequest, demo_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Demo request not found")
    row.status = new_status
    await session.commit()
    await session.refresh(row)
    return AdminDemoRequestOut.model_validate(row)


# --- Doctor-mode impersonation ("Modo médico") -----------------------------


@dataclass(frozen=True)
class ImpersonationMint:
    """The minted doctor session plus the target user id (for the audit log).

    `target_user_id` is kept OUT of the response (it is not in `ImpersonationTokenOut`) and
    handed back separately so the route can log a stable actor→target reference without ever
    serializing an internal id to the client.
    """

    out: ImpersonationTokenOut
    target_user_id: UUID


async def issue_impersonation_token(session: AsyncSession, target_email: str) -> ImpersonationMint:
    """Mint a tenant-scoped doctor token for the admin "Modo médico" handoff.

    Resolves `target_email` (the configured demo clinic owner) to a tenant doctor user and
    mints a NORMAL access token for them — `create_access_token(sub=user, tenant_id, role)`,
    byte-identical in shape to that user's own login — so `/doctor/*`, `/entitlements` and
    the PreCheck SSO accept it without any special-casing.

    Refuses with **404 `impersonation_target_unavailable`** when the target does not exist,
    has no tenant, or is not a doctor role: an admin must never become a "doctor with no
    tenant", which would violate `require_doctor`'s invariant. Read-only (mints, never
    writes); the caller logs the impersonation.
    """
    email = target_email.strip().lower()
    users = list(await session.scalars(select(User).where(User.email == email)))
    # E-mail alone no longer names a clinical context for impersonation.
    user = users[0] if len(users) == 1 else None
    if (
        user is None
        or user.tenant_id is None
        or user.role not in (ROLE_DOCTOR, ROLE_MANAGER, *_LEGACY_DOCTOR_ROLES)
        or user.requires_password_change
        or user.access_revoked_at is not None
        or user.membership_pending
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "impersonation_target_unavailable")
    tenant = await session.get(Tenant, user.tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "impersonation_target_unavailable")

    settings = get_settings()
    token = create_access_token(
        sub=str(user.id),
        tenant_id=str(user.tenant_id),
        role=user.role,
        professional_id=str(user.professional_id) if user.professional_id else None,
        is_owner=user.is_owner,
        is_manager=user.is_manager,
        credential_version=user.credential_version,
    )
    out = ImpersonationTokenOut(
        access_token=token,
        tenant_id=user.tenant_id,
        clinic_name=tenant.clinic_name,
        email=user.email,
        role=user.role,
        expires_in=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
    )
    return ImpersonationMint(out=out, target_user_id=user.id)
