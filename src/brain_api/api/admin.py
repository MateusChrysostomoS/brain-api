"""Platform-admin endpoints (RBAC task, Part 1A) — `auth-jwt-multitenant` skill.

EVERY route here is gated by `require_role("admin")` declared at the router level, so a
non-admin JWT gets `403` before any handler runs and no admin route can be added without
the gate. Admins are platform-level (no `tenant_id`) and act across all tenants.

Responses serialize through whitelisted `*Out` schemas (no `password_hash`, no
`*_encrypted`) per `tenant-secrets-encryption`. Mutations log a stable actor reference
(`principal.user_id`) — never the email, token, or password.
"""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.api.deps import Principal, get_current_principal, require_role
from brain_api.config import get_settings
from brain_api.core.database import get_session
from brain_api.core.logging import get_logger
from brain_api.schemas.admin import (
    AdminContactEmailIn,
    AdminContactEmailOut,
    AdminDemoRequestOut,
    AdminDemoRequestPatchIn,
    AdminInboundLeadOut,
    AdminInboundLeadPatchIn,
    AdminTenantCreateIn,
    AdminTenantCreateOut,
    AdminTenantDeleteOut,
    AdminTenantDetailOut,
    AdminTenantOut,
    AdminUserCreateIn,
    AdminUserOut,
    EntitlementAdminOut,
    EntitlementPatchIn,
    ImpersonationTokenOut,
    Page,
    ProfessionalCapacityIn,
    ProfessionalCapacityOut,
)
from brain_api.schemas.demo_visit import AdminDemoVisitOut
from brain_api.schemas.secretaria import SecretariaResetIn
from brain_api.services import (
    admin as admin_service,
    demo_visits,
    inbound_leads,
    precheck_client,
    professional_capacity,
    secretaria_client,
)

logger = get_logger(__name__)

# Router-level gate: all /admin/* require an `admin` role (403 otherwise).
router = APIRouter(prefix="/admin", dependencies=[Depends(require_role("admin"))])


# --- Tenants ---------------------------------------------------------------


@router.get("/tenants", response_model=Page[AdminTenantOut], summary="List tenants")
async def list_tenants(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
) -> Page[AdminTenantOut]:
    """All tenants, newest first, with plan/product flags + user count."""
    items, total = await admin_service.list_tenants(session, skip, limit)
    return Page(items=items, total=total, skip=skip, limit=limit)


@router.post(
    "/tenants",
    response_model=AdminTenantCreateOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create a test clinic (tenant + active entitlement + owner), no Stripe",
    responses={
        409: {"description": "Email already registered."},
        422: {"description": "Invalid email, blank name or password outside policy."},
    },
)
async def create_tenant(
    payload: AdminTenantCreateIn,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> AdminTenantCreateOut:
    """Create a clinic for testing, with only the products the admin picked turned on,
    already `active` and provisioned downstream. It never pays only while its id is in
    APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS (TASK-118)."""
    result = await admin_service.create_tenant(session, payload)
    logger.info(
        "admin_tenant_created",
        actor_user_id=principal.user_id,
        tenant_id=str(result.tenant_id),
        owner_user_id=str(result.owner.id),
        precheck=payload.precheck,
        secretaria=payload.secretaria,
    )
    return result


@router.get(
    "/tenants/{tenant_id}",
    response_model=AdminTenantDetailOut,
    summary="Tenant detail",
    responses={404: {"description": "Tenant not found."}},
)
async def get_tenant(
    tenant_id: UUID,
    session: AsyncSession = Depends(get_session),
) -> AdminTenantDetailOut:
    """Full tenant detail + entitlement record. No credentials fields."""
    return await admin_service.get_tenant_detail(session, tenant_id)


@router.get(
    "/tenants/{tenant_id}/entitlements",
    response_model=EntitlementAdminOut,
    summary="Read tenant entitlements",
    responses={404: {"description": "Tenant not found."}},
)
async def get_tenant_entitlements(
    tenant_id: UUID,
    session: AsyncSession = Depends(get_session),
) -> EntitlementAdminOut:
    """The entitlement record for one tenant (coherent defaults if no row yet)."""
    return await admin_service.get_entitlement(session, tenant_id)


@router.delete(
    "/tenants/{tenant_id}",
    response_model=AdminTenantDeleteOut,
    summary="Delete a tenant and everything it owns (cascade)",
    responses={404: {"description": "Tenant not found."}},
)
async def delete_tenant(
    tenant_id: UUID,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> AdminTenantDeleteOut:
    """Permanently delete a clinic: its users, entitlements, usage, PreCheck links, signup
    records and refresh tokens (LGPD audit rows survive), then best-effort its row in
    secretaria's own DB. IRREVERSIBLE. Admin-only (router gate); the actor + per-table
    counts + secretaria leg are logged at WARNING. 404 if the tenant does not exist.
    """
    result = await admin_service.delete_tenant(session, tenant_id)
    logger.warning(
        "admin_tenant_deleted",
        actor_user_id=principal.user_id,
        tenant_id=str(tenant_id),
        counts=result.counts,
        secretaria=result.secretaria,
    )
    return AdminTenantDeleteOut(
        tenant_id=result.tenant_id, deleted=result.counts, secretaria=result.secretaria
    )


@router.patch(
    "/tenants/{tenant_id}/entitlements",
    response_model=EntitlementAdminOut,
    summary="Update tenant entitlements",
    responses={404: {"description": "Tenant not found."}},
)
async def patch_tenant_entitlements(
    tenant_id: UUID,
    patch: EntitlementPatchIn,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> EntitlementAdminOut:
    """Manually activate/deactivate products or set plan/status (MVP, pre-Stripe)."""
    result = await admin_service.update_entitlement(session, tenant_id, patch)
    logger.info(
        "admin_entitlement_updated",
        actor_user_id=principal.user_id,
        tenant_id=str(tenant_id),
    )
    return result


_CAPACITY_RESPONSES = {
    404: {"description": "Tenant not found."},
}


@router.get(
    "/tenants/{tenant_id}/professional-capacity",
    response_model=ProfessionalCapacityOut,
    summary="Read how many professionals a clinic may keep active",
    responses=_CAPACITY_RESPONSES,
)
async def get_professional_capacity(
    tenant_id: UUID,
    session: AsyncSession = Depends(get_session),
) -> ProfessionalCapacityOut:
    """The cap (`limits.professionals`), the add-on flag and the live active count."""
    return await professional_capacity.get_capacity(session, tenant_id)


@router.put(
    "/tenants/{tenant_id}/professional-capacity",
    response_model=ProfessionalCapacityOut,
    summary="Set how many professionals a clinic may keep active",
    responses={
        **_CAPACITY_RESPONSES,
        409: {
            "description": (
                "`stripe_managed` (a subscription owns the row), `secretaria_disabled`, "
                "or `below_active_professionals` (cap under the live roster)."
            )
        },
    },
)
async def put_professional_capacity(
    tenant_id: UUID,
    body: ProfessionalCapacityIn,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalCapacityOut:
    """Set the cap and switch `multi_professional` on. Idempotent; never deactivates."""
    return await professional_capacity.set_capacity(
        session, tenant_id, body.max_professionals, actor_user_id=principal.user_id
    )


_CONTACT_EMAIL_RESPONSES = {
    404: {
        "description": "`Tenant not found`, or `secretaria_tenant_not_found` (no secretarIA row)."
    },
    502: {"description": "`secretaria_unavailable`."},
}


@router.get(
    "/tenants/{tenant_id}/contact-email",
    response_model=AdminContactEmailOut,
    summary="Read a clinic's operational e-mail (held by secretarIA)",
    responses=_CONTACT_EMAIL_RESPONSES,
)
async def get_contact_email(
    tenant_id: UUID,
    session: AsyncSession = Depends(get_session),
) -> AdminContactEmailOut:
    """`contact_email` is `null` when the clinic has none registered."""
    return await admin_service.get_contact_email(session, tenant_id)


@router.patch(
    "/tenants/{tenant_id}/contact-email",
    response_model=AdminContactEmailOut,
    summary="Set or clear a clinic's operational e-mail (held by secretarIA)",
    responses={
        **_CONTACT_EMAIL_RESPONSES,
        422: {"description": "Body without the key, invalid e-mail, or `invalid_contact_email`."},
    },
)
async def patch_contact_email(
    tenant_id: UUID,
    body: AdminContactEmailIn,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> AdminContactEmailOut:
    """Trimmed + lowercased; `null`/blank clears it. Stored in secretarIA only. The log
    carries the actor, the tenant and whether it was cleared — never the address."""
    result = await admin_service.set_contact_email(session, tenant_id, body.contact_email)
    logger.info(
        "admin_contact_email_updated",
        actor_user_id=principal.user_id,
        tenant_id=str(tenant_id),
        cleared=body.contact_email is None,
    )
    return result


# --- Users -----------------------------------------------------------------


@router.get("/users", response_model=Page[AdminUserOut], summary="List users")
async def list_users(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
) -> Page[AdminUserOut]:
    """All users across all tenants, newest first. Never includes `password_hash`."""
    items, total = await admin_service.list_users(session, skip, limit)
    return Page(items=items, total=total, skip=skip, limit=limit)


@router.post(
    "/users",
    response_model=AdminUserOut,
    status_code=status.HTTP_201_CREATED,
    summary="Create user",
    responses={
        404: {"description": "Named tenant not found."},
        409: {"description": "Email already registered."},
        422: {"description": "Bad role/tenant combination or password too long."},
    },
)
async def create_user(
    payload: AdminUserCreateIn,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> AdminUserOut:
    """Create a user in any tenant with any role (how we onboard doctor accounts)."""
    user = await admin_service.create_user(session, payload)
    logger.info(
        "admin_user_created",
        actor_user_id=principal.user_id,
        created_user_id=str(user.id),
        role=user.role,
        tenant_id=str(user.tenant_id) if user.tenant_id else None,
    )
    return user


# --- Demo requests ---------------------------------------------------------


@router.get(
    "/demo_requests",
    response_model=Page[AdminDemoRequestOut],
    summary="List demo requests",
)
async def list_demo_requests(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
) -> Page[AdminDemoRequestOut]:
    """All demo requests, newest first (brain's own `demo_requests` table)."""
    items, total = await admin_service.list_demo_requests(session, skip, limit)
    return Page(items=items, total=total, skip=skip, limit=limit)


@router.patch(
    "/demo_requests/{demo_id}",
    response_model=AdminDemoRequestOut,
    summary="Update demo request status",
    responses={404: {"description": "Demo request not found."}},
)
async def patch_demo_request(
    demo_id: UUID,
    patch: AdminDemoRequestPatchIn,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> AdminDemoRequestOut:
    """Mark a demo request `contacted` / `converted` / `dismissed`."""
    result = await admin_service.update_demo_request(session, demo_id, patch.status)
    logger.info(
        "admin_demo_request_updated",
        actor_user_id=principal.user_id,
        demo_request_id=str(demo_id),
        new_status=patch.status,
    )
    return result


# --- Inbound signup leads (TASK-115) ---------------------------------------
# The contact data a lead typed (e-mail, name, phone, clinic name) is returned to the admin
# but never logged: the log lines below carry only ids.

_LEAD_NOT_FOUND = {404: {"description": "`inbound_lead_not_found`."}}


@router.get(
    "/inbound-leads",
    response_model=Page[AdminInboundLeadOut],
    summary="List inbound signup leads",
)
async def list_inbound_leads(
    stage: Literal["verified", "checkout_started", "subscribed", "paid", "lost"] | None = Query(
        None
    ),
    abandoned: bool | None = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
) -> Page[AdminInboundLeadOut]:
    """People who verified an e-mail in the public signup, most recent activity first.
    `abandoned` = still verified/checkout_started and idle for 24h or more."""
    items, total = await inbound_leads.list_leads(
        session, stage=stage, abandoned=abandoned, skip=skip, limit=limit
    )
    return Page(items=items, total=total, skip=skip, limit=limit)


@router.patch(
    "/inbound-leads/{lead_id}",
    response_model=AdminInboundLeadOut,
    summary="Update what the team did about an inbound lead",
    responses=_LEAD_NOT_FOUND,
)
async def patch_inbound_lead(
    lead_id: UUID,
    patch: AdminInboundLeadPatchIn,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> AdminInboundLeadOut:
    """Set `contact_status`; the funnel stage is never editable by hand."""
    result = await inbound_leads.set_contact_status(session, lead_id, patch.contact_status)
    logger.info(
        "admin_inbound_lead_updated",
        actor_user_id=principal.user_id,
        lead_id=str(lead_id),
        contact_status=patch.contact_status,
    )
    return result


@router.delete(
    "/inbound-leads/{lead_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete an inbound lead",
    responses=_LEAD_NOT_FOUND,
)
async def delete_inbound_lead(
    lead_id: UUID,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Permanently remove the lead (IRREVERSIBLE). Logged at WARNING with ids only."""
    await inbound_leads.delete_lead(session, lead_id)
    logger.warning(
        "admin_inbound_lead_deleted", actor_user_id=principal.user_id, lead_id=str(lead_id)
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Who used the public demo (TASK-126) ------------------------------------


@router.get(
    "/demo-visits", response_model=Page[AdminDemoVisitOut], summary="List who used the demo"
)
async def list_demo_visits(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    session: AsyncSession = Depends(get_session),
) -> Page[AdminDemoVisitOut]:
    """Runs of the public demo, most recent activity first."""
    rows, total = await demo_visits.list_visits(session, skip, limit)
    items = [AdminDemoVisitOut.model_validate(row) for row in rows]
    return Page(items=items, total=total, skip=skip, limit=limit)


@router.delete(
    "/demo-visits/{visit_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a demo visit",
    responses={404: {"description": "`demo_visit_not_found`."}},
)
async def delete_demo_visit(
    visit_id: UUID,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Permanently remove the row (IRREVERSIBLE). Logged with ids only."""
    await demo_visits.delete_visit(session, visit_id)
    logger.warning(
        "admin_demo_visit_deleted", actor_user_id=principal.user_id, visit_id=str(visit_id)
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- Doctor-mode impersonation ("Modo médico") -----------------------------


@router.post(
    "/impersonate/token",
    response_model=ImpersonationTokenOut,
    summary="Mint a doctor session for the admin 'Modo médico' switch",
    responses={
        404: {"description": "Configured impersonation target clinic not found/seeded."},
    },
)
async def impersonate_token(
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> ImpersonationTokenOut:
    """Mint a tenant-scoped doctor token so an admin can enter the doctor portal ("Modo
    médico") with REAL PreCheck/secretarIA data — for developing the website + API.

    One-click: it always targets the configured demo clinic (`IMPERSONATION_DEMO_EMAIL`);
    the admin does not choose a tenant. The router-level `require_role("admin")` gate is the
    sole authorization. Each mint is logged at WARNING with the acting admin + target user /
    tenant (the minted token itself is NEVER logged). This deliberately crosses the
    "admin SSO is not wired" boundary (CONTRACTS §11.3 / §11.4) for an admin-only dev tool;
    the issued token is shape-identical to that doctor's own login. Returns
    `404 impersonation_target_unavailable` if the demo clinic is not seeded/configured.
    """
    target_email = get_settings().IMPERSONATION_DEMO_EMAIL
    result = await admin_service.issue_impersonation_token(session, target_email)
    logger.warning(
        "admin_impersonation_issued",
        actor_user_id=principal.user_id,
        target_user_id=str(result.target_user_id),
        target_tenant_id=str(result.out.tenant_id),
        target_role=result.out.role,
    )
    return result.out


# --- PreCheck admin proxies (anamneses + metrics) ---------------------------
# The admin's own brain JWT is forwarded verbatim (never logged); PreCheck re-validates it
# and re-checks the `admin` role on its side. Cross-tenant: unlike the doctor-portal
# anamneses proxy (`/doctor/anamneses`, scoped to the caller's own tenant), these admin
# routes see every tenant's data, gated only by the caller's brain `admin` role.


@router.get("/anamneses", summary="PreCheck anamneses, cross-tenant (proxied)")
async def list_admin_anamneses(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    authorization: str | None = Header(default=None),
    principal: Principal = Depends(get_current_principal),
) -> object:
    """Proxy PreCheck's admin anamneses list (brain-api -> precheck
    `/api/v1/admin/anamneses`). Returns PreCheck's payload verbatim.
    """
    logger.info("admin_anamneses_proxy", actor_user_id=principal.user_id)
    return await precheck_client.list_admin_anamneses(authorization or "", skip, limit)


@router.get("/anamneses/{anamnesis_id}", summary="PreCheck anamnesis detail (proxied)")
async def get_admin_anamnesis(
    anamnesis_id: int,
    authorization: str | None = Header(default=None),
    principal: Principal = Depends(get_current_principal),
) -> object:
    """Proxy a single PreCheck anamnesis detail (brain-api -> precheck
    `/api/v1/admin/anamneses/{id}`). Returns PreCheck's payload verbatim.
    """
    logger.info(
        "admin_anamnesis_detail_proxy", actor_user_id=principal.user_id, anamnesis_id=anamnesis_id
    )
    return await precheck_client.get_admin_anamnesis(authorization or "", anamnesis_id)


@router.get("/metrics", summary="PreCheck metrics overview (proxied)")
async def get_admin_metrics(
    days: int = Query(30, ge=1, le=3650),
    all_time: bool = Query(False, alias="all"),
    authorization: str | None = Header(default=None),
    principal: Principal = Depends(get_current_principal),
) -> object:
    """Proxy PreCheck's admin metrics overview (brain-api -> precheck
    `/api/v1/admin/metrics`). Returns PreCheck's payload verbatim.
    """
    logger.info("admin_metrics_proxy", actor_user_id=principal.user_id)
    return await precheck_client.get_admin_metrics(authorization or "", days, all_time)


# --- secretaria (service-to-service admin connection) ----------------------
# secretaria has no user identity to authorize against, so unlike the PreCheck proxy above
# (which forwards the caller's JWT) these forward NOTHING from the caller — brain-api
# authenticates to secretaria with the shared SECRETARIA_ADMIN_TOKEN. The brain `admin`
# role is enforced by the router-level gate; the service credential lives in the client.


@router.get("/secretaria/tenants", summary="secretaria tenants (proxied admin)")
async def get_secretaria_tenants(
    principal: Principal = Depends(get_current_principal),
) -> object:
    """List secretaria clinics + calendar health (brain-api -> secretaria `/admin/tenants`).

    Returns secretaria's payload verbatim. 503 if secretaria's base URL or admin token is
    not configured on brain-api; 502 if secretaria is unreachable. The shared admin token is
    never logged or echoed.
    """
    logger.info("admin_secretaria_tenants_proxy", actor_user_id=principal.user_id)
    return await secretaria_client.list_tenants()


@router.post(
    "/secretaria/reset",
    summary="Wipe secretaria conversation data (DESTRUCTIVE)",
    responses={
        400: {"description": "confirm was not true."},
        502: {"description": "secretaria unreachable."},
        503: {"description": "secretaria base URL / admin token not configured."},
    },
)
async def reset_secretaria(
    payload: SecretariaResetIn,
    principal: Principal = Depends(get_current_principal),
) -> object:
    """Proxy secretaria's destructive data wipe (brain-api -> secretaria `/admin/reset`).

    TWO independent guards run before anything is wiped: the brain `admin` role (router
    gate) and an explicit `confirm: true` body here. The actor is logged at WARNING; the
    shared admin token is never logged or echoed.
    """
    if not payload.confirm:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Set confirm: true to proceed.")
    logger.warning(
        "admin_secretaria_reset_invoked",
        actor_user_id=principal.user_id,
        include_tenants=payload.include_tenants,
    )
    return await secretaria_client.reset_data(include_tenants=payload.include_tenants)
