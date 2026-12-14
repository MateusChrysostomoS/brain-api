"""brain-api's INBOUND service-to-service API (`/internal/*`) — INTERNAL ONLY.

The reverse direction of the existing brain-api -> secretaria data path: secretarIA
calls BACK into brain-api to (a) introspect a doctor-hub token and (b) read a tenant's
entitlement summary for its plugin gates. Same trust boundary, same shared secret PAIR:
the caller sends `X-Internal-Api-Key` = its `INTERNAL_API_KEY`, which MUST equal our
`SECRETARIA_API_KEY` byte-for-byte — one secret, both directions (CONTRACTS.md §12.1).

Gate semantics mirror secretaria's `require_internal_api_key`: fail CLOSED when our
key is unset (403), 401 on mismatch, constant-time compare, the candidate key is never
logged. During a rotation window `SECRETARIA_API_KEY_PREVIOUS` is also accepted
(verification only — docs/key-rotation.md).

No user JWT is accepted here and none is forwarded: the hub token is purpose-scoped
(`scope=secretaria_hub`) and the entitlement answer is recomputed live from the local
row (stripe-billing-entitlements: never from a token, never from Stripe).
"""

import secrets
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid5

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response, Security, status
from fastapi.security import APIKeyHeader
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.database import get_session
from brain_api.core.logging import get_logger
from brain_api.core.security import decode_hub_token
from brain_api.models import Entitlement, StaffAccount, Tenant, User
from brain_api.schemas.internal import (
    HubTokenVerifyIn,
    HubTokenVerifyOut,
    InternalEntitlementOut,
    InternalOnboardingEventIn,
    InternalOnboardingEventOut,
    InternalOnboardingListOut,
    InternalOnboardingTenantOut,
    InternalProfessionalAccountOut,
    InternalProfessionalEmailOut,
    InternalProfessionalEmailsOut,
    InternalStaffRolesOut,
    InternalWhatsAppConnectedIn,
    InternalWhatsAppConnectedOut,
    PrecheckHandoffIn,
    PrecheckHandoffOut,
    StaffDeliveryUpdate,
    UsageEventIn,
    UsageEventOut,
)
from brain_api.services import onboarding_sync
from brain_api.services.entitlements import ACTIVE_STATUSES, resolve_entitlement
from brain_api.services.hub_scope import AGENDA_SCOPE_OWN, resolve_agenda_scope
from brain_api.services.payment_state import payment_state
from brain_api.services.precheck_handoff import request_handoff, request_portal_handoff
from brain_api.services.secretaria_access import secretaria_access
from brain_api.services.staff_first_access import aware
from brain_api.services.team import active_staff_roles
from brain_api.services.usage import record_usage

logger = get_logger(__name__)

_internal_key_scheme = APIKeyHeader(
    name="X-Internal-Api-Key",
    auto_error=False,
    description=(
        "Service-to-service shared secret (the brain<->secretaria pair key). "
        "Configure via SECRETARIA_API_KEY."
    ),
)


def require_internal_api_key(
    key: Annotated[str | None, Security(_internal_key_scheme)] = None,
) -> None:
    """Gate `/internal/*` on the shared pair key. Fail CLOSED; never log the candidate.

    Accepts the current key or, during a rotation window, the previous one — so the
    two services can be flipped one at a time with zero mesh downtime.
    """
    settings = get_settings()
    expected = settings.SECRETARIA_API_KEY
    if not expected:
        logger.warning("internal_auth_unconfigured")
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Internal API not configured.")
    accepted = [expected]
    if settings.SECRETARIA_API_KEY_PREVIOUS:
        accepted.append(settings.SECRETARIA_API_KEY_PREVIOUS)
    if not key or not any(secrets.compare_digest(key, candidate) for candidate in accepted):
        logger.warning("internal_auth_failed")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid internal API key.")


router = APIRouter(
    prefix="/internal",
    tags=["internal"],
    dependencies=[Depends(require_internal_api_key)],
)

_INTERNAL_RESPONSES = {
    401: {"description": "Missing or invalid X-Internal-Api-Key."},
    403: {"description": "SECRETARIA_API_KEY not configured on the server."},
}


_MAX_ROLE_CLAIM_LENGTH = 32


def _role_claims(claims: dict[str, Any]) -> tuple[str | None, bool | None, bool | None]:
    """Parse-safe `(role, is_owner, is_manager)` from a validated hub-token payload.

    A malformed claim reads as absent (`None`), never a 500 — same convention as the
    `professional_id` parse. `role` must be a non-empty string of at most 32 characters;
    the flags must be real booleans (`"true"`, `1` and lists are NOT coerced).
    """
    raw_role = claims.get("role")
    role = (
        raw_role
        if isinstance(raw_role, str) and 0 < len(raw_role) <= _MAX_ROLE_CLAIM_LENGTH
        else None
    )
    is_owner = claims.get("is_owner")
    is_manager = claims.get("is_manager")
    return (
        role,
        is_owner if isinstance(is_owner, bool) else None,
        is_manager if isinstance(is_manager, bool) else None,
    )


@router.post(
    "/secretaria/hub-token/verify",
    response_model=HubTokenVerifyOut,
    summary="Introspect a secretarIA hub token (internal)",
    responses=_INTERNAL_RESPONSES,
)
async def verify_hub_token(
    payload: HubTokenVerifyIn,
    session: AsyncSession = Depends(get_session),
) -> HubTokenVerifyOut:
    """The LIVE subscription answer behind secretarIA's `verify_subscription_token`.

    `active=true` requires ALL of: a validly-signed, unexpired token with
    `scope=secretaria_hub` (a user JWT is rejected outright); a live, non-revoked actor of
    this clinic on the token's credential version; and a clinic that HAS secretarIA —
    paid for at least once, WHATEVER its payment now (TASK-093,
    `services/secretaria_access.py`; a PreCheck-only clinic stays `active=false`).
    Everything else is `active=false` — the caller fails closed. Always 200 for an
    authenticated service caller (the refusal is data, not an HTTP error).

    `payment_state` (TASK-093, additive): `paid | overdue | canceled | never_paid` for a
    valid token and user (also when `active=false`), null when either is refused. The
    patient-reply gate is NOT this route: it is
    `GET /internal/tenants/{id}/entitlements` (below), unchanged.

    `agenda_scope`: "clinic" or "own", read live from the user named by the token's
    `act` claim; "own" for refused tokens or anything that cannot be proven.
    """
    claims = decode_hub_token(payload.token)
    if claims is None:
        return HubTokenVerifyOut(active=False)
    try:
        tenant_id = UUID(str(claims["sub"]))
    except ValueError:
        return HubTokenVerifyOut(active=False)

    # Parse-safe: a malformed/absent claim just reads as no professional scope, never a
    # 500 (same convention as api/deps.py's Principal parsing).
    professional_id: UUID | None = None
    raw_professional_id = claims.get("professional_id")
    if raw_professional_id:
        try:
            professional_id = UUID(str(raw_professional_id))
        except ValueError:
            professional_id = None

    ent = await resolve_entitlement(session, tenant_id)
    active = await secretaria_access(session, tenant_id, ent)
    try:
        actor_id = UUID(str(claims.get("act")))
    except (ValueError, TypeError):
        return HubTokenVerifyOut(active=False)
    actor = await session.get(User, actor_id, populate_existing=True)
    version = claims.get("credential_version", 0)
    if (
        actor is None
        or actor.tenant_id != tenant_id
        or actor.access_revoked_at is not None
        or actor.requires_password_change
        or actor.membership_pending
        or type(version) is not int
        or version != actor.credential_version
    ):
        return HubTokenVerifyOut(active=False)
    if claims.get("account_sid"):
        from brain_api.services.staff_accounts import live_session

        try:
            account, _ = await live_session(session, UUID(str(claims["account_sid"])))
            if actor.account_id != account.id:
                return HubTokenVerifyOut(active=False)
        except (ValueError, TypeError, HTTPException):
            return HubTokenVerifyOut(active=False)
    if actor.account_id:
        from brain_api.models import StaffAccount

        account = await session.get(StaffAccount, actor.account_id, populate_existing=True)
        if not account or account.disabled_at or account.requires_password_change:
            return HubTokenVerifyOut(active=False)
    professional_id = actor.professional_id
    if not active:
        logger.info("hub_token_refused", tenant_id=str(tenant_id), status=ent.status)
    role, is_owner, is_manager = _role_claims(claims)
    # Owner decision 2026-10-09 A: current user permissions, never token role state.
    agenda_scope = (
        await resolve_agenda_scope(session, tenant_id, claims.get("act"))
        if active
        else AGENDA_SCOPE_OWN
    )
    return HubTokenVerifyOut(
        active=active,
        tenant_id=tenant_id,
        professional_id=professional_id,
        role=role,
        is_owner=is_owner,
        is_manager=is_manager,
        agenda_scope=agenda_scope,
        payment_state=payment_state(ent),
    )


@router.get("/tenants/{tenant_id}/team/{user_id}/delivery")
async def staff_delivery_check(
    tenant_id: UUID,
    user_id: UUID,
    credential_version: int = Query(ge=0),
    session: AsyncSession = Depends(get_session),
) -> dict:
    user = await session.get(User, user_id, populate_existing=True)
    valid = bool(
        user
        and user.tenant_id == tenant_id
        and user.requires_password_change
        and user.access_revoked_at is None
        and user.credential_version == credential_version
        and user.temporary_password_expires_at
        and aware(user.temporary_password_expires_at) > datetime.now(UTC)
    )
    return {
        "deliverable": valid,
        "expires_at": user.temporary_password_expires_at if valid else None,
    }


@router.post("/tenants/{tenant_id}/team/{user_id}/delivery", status_code=204)
async def staff_delivery_update(
    tenant_id: UUID,
    user_id: UUID,
    payload: StaffDeliveryUpdate,
    session: AsyncSession = Depends(get_session),
) -> Response:
    conditions = [
        User.id == user_id,
        User.tenant_id == tenant_id,
        User.credential_version == payload.credential_version,
        User.requires_password_change.is_(True),
        User.access_revoked_at.is_(None),
    ]
    if payload.status == "failed":
        conditions.append(User.invite_delivery_status != "sent")
    await session.execute(
        update(User).where(*conditions).values(invite_delivery_status=payload.status)
    )
    await session.commit()
    return Response(status_code=204)


@router.get(
    "/tenants/{tenant_id}/entitlements",
    response_model=InternalEntitlementOut,
    summary="Entitlement summary for a tenant (internal)",
    responses=_INTERNAL_RESPONSES,
)
async def internal_entitlements(
    tenant_id: Annotated[UUID, Path(description="Tenant UUID — the only scope.")],
    session: AsyncSession = Depends(get_session),
) -> InternalEntitlementOut:
    """The entitlement summary secretarIA's plugin registry gates on (PROMPT 3 seam).

    Same resolution as `GET /entitlements` (coherent defaults when no row; catalog-
    normalized addons/limits) minus the browser-facing fields.
    """
    ent = await resolve_entitlement(session, tenant_id)
    return InternalEntitlementOut(
        tenant_id=tenant_id,
        status=ent.status,
        active=ent.status in ACTIVE_STATUSES,
        secretaria_enabled=ent.products.secretaria,
        plan=ent.plan,
        secretaria_tier=ent.secretaria_tier,
        addons=ent.addons,
        limits=ent.limits,
    )


@router.get(
    "/tenants/{tenant_id}/professional-emails",
    response_model=InternalProfessionalEmailsOut,
    summary="Contact email per linked professional (internal)",
    responses=_INTERNAL_RESPONSES,
)
async def internal_professional_emails(
    tenant_id: Annotated[UUID, Path(description="Tenant UUID — the only scope.")],
    session: AsyncSession = Depends(get_session),
) -> InternalProfessionalEmailsOut:
    """Where to reach each of a tenant's professionals by email.

    brain-api is the single writer of identity, so a professional's address
    lives HERE (`users.email`, linked by `users.professional_id`) and nowhere
    else — secretarIA has no email column on `professionals` and deliberately
    will not get one, because a second copy would drift the moment a doctor
    changed their address. This is the read that lets secretarIA notify a
    professional about a new booking without holding that copy.

    Same join `GET /doctor/professionals` already does to fill
    `linked_user_email`, minus the secretaria-side roster proxy — the caller
    already knows its own roster and only needs the addresses.

    A professional with no linked user (created without an invite) is simply
    ABSENT from `items` rather than present with a null: the answer is "who can
    we reach", not "who exists". Users with no `professional_id` — a
    `secretary`, or an owner before linkage — are excluded by the same filter.

    Someone whose access was revoked, or who was removed from the clinic
    (TASK-124), is not reachable either: they are no longer told about bookings.
    A person who was invited and has not entered yet still is, as before.
    """
    rows = (
        await session.execute(
            select(User.professional_id, User.email).where(
                User.tenant_id == tenant_id,
                User.professional_id.is_not(None),
                User.email.is_not(None),
                User.access_revoked_at.is_(None),
                User.removed_at.is_(None),
            )
        )
    ).all()
    return InternalProfessionalEmailsOut(
        items=[
            InternalProfessionalEmailOut(professional_id=str(professional_id), email=email)
            for professional_id, email in rows
            if email
        ]
    )


@router.get(
    "/tenants/{tenant_id}/professional-accounts",
    response_model=list[InternalProfessionalAccountOut],
    summary="Personal account per linked professional (internal)",
    responses=_INTERNAL_RESPONSES,
)
async def internal_professional_accounts(
    tenant_id: Annotated[UUID, Path(description="Tenant UUID — the only scope.")],
    session: AsyncSession = Depends(get_session),
) -> list[InternalProfessionalAccountOut]:
    """Which person (personal account) stands behind each of a tenant's professionals.

    secretarIA shares one agenda across the clinics where the SAME person works
    (TASK-083). Identity is brain-api's alone, so the person key is read here: a
    membership's `users.professional_id` paired with its `users.account_id`. The same
    person has the same `account_id` in every clinic and a different `professional_id`
    in each.

    Same tenant scope and professional filter as `professional-emails`, restricted to
    users with a personal account (a user with no account has no person key to link on).
    Only the two ids are returned — never an e-mail or a name — and an unknown tenant
    answers an empty list.

    Only a membership the PERSON accepted and still holds is returned: not
    `membership_pending` (inviting an existing e-mail writes the user row with the
    person's `account_id` before he accepts — `services/staff_invitations.invite_existing`),
    not revoked (`access_revoked_at`), not removed (`removed_at`, TASK-124: a removed row
    also loses its `account_id`, but this read does not depend on that), and the personal
    account not disabled. Otherwise a clinic could join another clinic's doctor's agenda
    just by typing his e-mail (TASK-083 final wave C1). A member who drops out of this list
    is unlinked by secretarIA's next reconciliation.
    """
    rows = (
        await session.execute(
            select(User.professional_id, User.account_id)
            .join(StaffAccount, StaffAccount.id == User.account_id)
            .where(
                User.tenant_id == tenant_id,
                User.professional_id.is_not(None),
                User.account_id.is_not(None),
                User.membership_pending.is_(False),
                User.access_revoked_at.is_(None),
                User.removed_at.is_(None),
                StaffAccount.disabled_at.is_(None),
            )
        )
    ).all()
    return [
        InternalProfessionalAccountOut(
            professional_id=str(professional_id), account_id=str(account_id)
        )
        for professional_id, account_id in rows
    ]


@router.get(
    "/tenants/{tenant_id}/staff-roles",
    response_model=InternalStaffRolesOut,
    summary="Distinct roles of a tenant's active members (internal)",
    responses={**_INTERNAL_RESPONSES, 404: {"description": "Unknown tenant."}},
)
async def internal_staff_roles(
    tenant_id: Annotated[UUID, Path(description="Tenant UUID — the only scope.")],
    session: AsyncSession = Depends(get_session),
) -> InternalStaffRolesOut:
    """Which roles this clinic has among the members who can act NOW (TASK-052 Task 16).

    secretarIA's release of a PAID slot (`services/brain_staff.fetch_has_secretary`)
    picks the patient's decision deadline from the CLINIC's closing time when the clinic
    has a working `secretary`, else from the consultation doctor's. The hub token of whoever
    releases cannot answer it (it names who acts, not who the clinic has), so it is read
    here, live, from the identity authority (`services/team.active_staff_roles`).

    An unknown tenant is `404 tenant_not_found`, unlike `professional-emails`' empty list:
    "no secretary" (`False`) and "unknown" (`None`) are different answers to the caller,
    even though both fall back to the doctor's closing time today.
    """
    if await session.get(Tenant, tenant_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant_not_found")
    return InternalStaffRolesOut(roles=await active_staff_roles(session, tenant_id))


@router.post(
    "/usage-events",
    response_model=UsageEventOut,
    summary="Record one usage event (internal, metering leg)",
    responses={
        **_INTERNAL_RESPONSES,
        404: {"description": "Unknown tenant (`tenant_not_found`); nothing was written."},
        409: {
            "description": (
                "`usage_event_conflict`: this `event_id` already exists for a different "
                "(tenant, feature, amount). Nothing was touched. Callers treat it as "
                "delivered (the original event stands)."
            )
        },
    },
)
async def create_usage_event(
    payload: UsageEventIn,
    session: AsyncSession = Depends(get_session),
) -> UsageEventOut:
    """The inbound metering write path (stripe-billing-entitlements: METERING leg only —
    no Stripe call here, see `services/usage.py`'s TODO for the future meter forward).

    Idempotent on `payload.event_id` (the caller's own key, e.g.
    "reminder:24h:<appointment_id>"): a replayed event is `200 {"recorded": false}`, not
    an error, and does NOT double-increment `entitlements.usage`. `feature` is validated
    against the catalog's `LIMIT_KEYS` at the schema layer (422 on an unknown feature).

    `booked_appointments` (TASK-115, per-appointment billing) has a strict contract:
    `amount == 1`, `event_id == "appt:<lowercase uuid>"`, and an aware `occurred_at` (the
    appointment start, normalised to UTC, at most 5 minutes in the future) — otherwise 422.
    Its ledger row is stored `pending` for the Stripe delivery sweep. An unknown tenant is
    `404 tenant_not_found`; the same `event_id` with a different tenant/feature/amount is
    `409 usage_event_conflict` (the caller counts that as delivered; secretarIA owns the
    retry), without naming the other tenant.
    """
    recorded = await record_usage(session, payload)
    return UsageEventOut(recorded=recorded)


@router.post(
    "/precheck-handoff",
    response_model=PrecheckHandoffOut,
    summary="Hand off a patient session to PreCheck (internal)",
    responses={
        **_INTERNAL_RESPONSES,
        403: {
            "description": "Tenant not entitled to PreCheck (inactive status or precheck disabled)."
        },
        404: {"description": "No PreCheck clinic mapped to this tenant."},
        409: {"description": "Patient already has a conflicting active PreCheck session."},
        502: {
            "description": "PreCheck upstream error / network failure "
            "(generic detail, never the upstream body)."
        },
        503: {
            "description": "PRECHECK_BASE_URL/PRECHECK_INTERNAL_TOKEN not configured, "
            "or PreCheck itself degraded."
        },
    },
)
async def precheck_handoff(
    payload: PrecheckHandoffIn,
    session: AsyncSession = Depends(get_session),
) -> PrecheckHandoffOut:
    """secretarIA -> brain-api -> PreCheck (CONTRACTS.md §12.3): pre-seed a WhatsApp
    patient session in PreCheck ahead of any keyword matching, one leg of three.

    brain-api is the entitlement AUTHORITY here — PreCheck is never asked to re-check
    it. Not active/trialing OR `precheck_enabled=false` -> `403 precheck_not_entitled`,
    fail closed, BEFORE any upstream call. Otherwise the outbound leg
    (`services/precheck_handoff.request_handoff`) forwards to PreCheck and maps its
    response 1:1 (see that module's docstring for the full status matrix). No DB write
    on this path; nothing is cached or retried here.

    ### The `external_id` leg (a Portal patient) — no longer a `501`

    TASK-003 §5.1 asked for a Portal patient (`wa_id IS NULL`, so no phone number) to be
    handed off by `external_id`, and stopped at a deliberate `501`: PreCheck's
    `/internal/precheck-handoff` requires `phone_number` (`^\\d{8,15}$`), and the only
    route that takes a `session_ref` was `/internal/brain-message/inbound` — the *inbound*
    route, whose empty-`text` behaviour that task could not read the PreCheck repo to
    verify. TASK-004 read it, and the answer is that `inbound` is safe ONLY at `INIT`:
    past it, an empty text reaches PreCheck's `_turn()` and can save an answer the patient
    never gave. So the fix was not to reuse `inbound` — it was
    `POST {PRECHECK}/internal/brain-message/open`, which never calls the questionnaire
    agent, never writes a patient line, and writes nothing at all on a session that has
    already started. `services/precheck_handoff.request_portal_handoff` is that leg; the
    `501` is gone and unreachable from any valid body.

    Both legs answer with the same two words (`seeded` / `already_active`) and the same
    status matrix, so secretarIA branches once, not per channel.

    ### The `external_id` leg is OFF by default (founder, 2026-10-19)

    "secretarIA and PreCheck share the patient Portal and nothing else." On the Portal this
    leg was the one thing they shared besides it: a booking with secretarIA opened PreCheck's
    session — its welcome and a second LGPD consent — and the Portal switched the patient
    there. Unless `PORTAL_PRECHECK_HANDOFF_ENABLED`, it now answers
    `403 precheck_portal_handoff_disabled` after the entitlement gate and before any upstream
    call; secretarIA maps every 403 to its silent `NOT_ENTITLED`. The WhatsApp leg is not
    affected.
    """
    ent = await resolve_entitlement(session, payload.tenant_id)
    entitled = ent.status in ACTIVE_STATUSES and ent.products.precheck
    if not entitled:
        logger.info(
            "precheck_handoff_not_entitled",
            tenant_id=str(payload.tenant_id),
            status=ent.status,
        )
        raise HTTPException(status.HTTP_403_FORBIDDEN, "precheck_not_entitled")

    phone_number = payload.phone_number
    if phone_number is None:
        # A PORTAL patient (`external_id`), handed off by handle rather than by phone —
        # see the route docstring for why this is a different upstream route and not the
        # same one with a different field. `booked_service` is not forwarded on this leg
        # (PreCheck's opening route does not declare it, and its model is `extra="forbid"`).
        if not get_settings().PORTAL_PRECHECK_HANDOFF_ENABLED:
            # THE SEPARATION (see the docstring): PreCheck opens only when the patient goes
            # there, never because they booked with secretarIA. Nothing reaches PreCheck.
            logger.info("precheck_portal_handoff_disabled", tenant_id=str(payload.tenant_id))
            raise HTTPException(status.HTTP_403_FORBIDDEN, "precheck_portal_handoff_disabled")
        result = await request_portal_handoff(
            payload.tenant_id,
            str(payload.external_id),
            patient_name=payload.patient_name,
        )
        return PrecheckHandoffOut(status=result["status"])

    # Context fields pass straight through — no gate of their own: "may this clinic
    # receive PreCheck" stays purely ent.status/ent.products.precheck, checked above.
    result = await request_handoff(
        payload.tenant_id,
        phone_number,
        patient_name=payload.patient_name,
        booked_service=payload.booked_service,
    )
    return PrecheckHandoffOut(status=result["status"])


# --- Onboarding crons (CONTRACT_onboarding_v1.md §5 items 7-8; secretaria pulls/posts) ---


@router.get(
    "/onboarding/tenants",
    response_model=InternalOnboardingListOut,
    summary="Tenants the onboarding crons must still act on (internal)",
    responses=_INTERNAL_RESPONSES,
)
async def list_onboarding_tenants(
    session: AsyncSession = Depends(get_session),
) -> InternalOnboardingListOut:
    """secretaria's `run_onboarding_nudges` cron pulls this hourly to decide who needs a
    retry nudge / config reminder / D+30 manual-review flag / D+60 closing email / (Task 2)
    a past-deadline Meta/WABA test-window email (`test_window_email_due`, computed
    server-side per row — see `services.onboarding_sync.test_window_email_due`).
    Includes every tenant where `onboarding_state != 'ativo'` OR
    `config_status != 'completa'`.
    """
    tenants = await onboarding_sync.list_onboarding_tenants(session)
    if not tenants:
        return InternalOnboardingListOut(items=[])

    settings = get_settings()
    ids = [t.id for t in tenants]
    owners = {
        u.tenant_id: u
        for u in (
            await session.scalars(
                select(User).where(User.tenant_id.in_(ids), User.is_owner.is_(True))
            )
        ).all()
    }
    entitlements = {
        e.tenant_id: e
        for e in (
            await session.scalars(select(Entitlement).where(Entitlement.tenant_id.in_(ids)))
        ).all()
    }

    items = []
    for t in tenants:
        ent = entitlements.get(t.id)
        owner = owners.get(t.id)
        items.append(
            InternalOnboardingTenantOut(
                tenant_id=t.id,
                onboarding_state=t.onboarding_state,
                blocker_reason=t.blocker_reason,
                config_status=t.config_status,
                onboarding_anchor_at=t.onboarding_anchor_at,
                next_retry_at=t.next_retry_at,
                retry_paused=t.retry_paused,
                config_reminder_paused=t.config_reminder_paused,
                config_reminder_anchor_at=t.config_reminder_anchor_at,
                last_config_reminder_at=t.last_config_reminder_at,
                closing_email_sent_at=t.closing_email_sent_at,
                manual_review_flagged_at=t.manual_review_flagged_at,
                owner_email=owner.email if owner else None,
                owner_name=owner.name if owner else None,
                clinic_name=t.clinic_name,
                subscription_active=ent is not None and ent.status in ACTIVE_STATUSES,
                # Task 2: Meta/WABA acceptance test-window reframe.
                test_window_email_due=onboarding_sync.test_window_email_due(t, ent, settings),
                test_window_days=settings.STRIPE_TRIAL_PERIOD_DAYS,
                test_window_restart_url=f"{settings.FRONTEND_BASE_URL}/app/reativar",
            )
        )
    return InternalOnboardingListOut(items=items)


@router.post(
    "/onboarding/tenants/{tenant_id}/events",
    response_model=InternalOnboardingEventOut,
    summary="Record a cron bookkeeping event for a tenant (internal)",
    responses={**_INTERNAL_RESPONSES, 404: {"description": "Unknown tenant."}},
)
async def post_onboarding_event(
    tenant_id: Annotated[UUID, Path(description="Tenant UUID.")],
    payload: InternalOnboardingEventIn,
    session: AsyncSession = Depends(get_session),
) -> InternalOnboardingEventOut:
    """CONTRACT_onboarding_v1.md §5 item 8. `closing_email_sent`/`manual_review_flagged`
    are one-shot (idempotent no-op once already set, `applied:false`);
    `retry_nudge_sent`/`config_reminder_sent` are recurring and always apply."""
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant_not_found")
    applied = await onboarding_sync.apply_onboarding_event(session, tenant, payload)
    return InternalOnboardingEventOut(applied=applied)


# --- WhatsApp connected by the secretarIA backend (TASK-093 Plano 3) ----------------------

# Namespace for brain-api's own `signup_attempts.id` derived from the secretarIA's attempt id:
# the same (tenant, attempt) always maps to the same row, so a resend is a replay.
_SECRETARIA_WHATSAPP_ATTEMPT_NS = UUID("6f0b3c2e-9a4d-4e7b-8c1f-2d5a7e9b0c34")


def secretaria_whatsapp_attempt_uuid(tenant_id: UUID, attempt_id: str) -> UUID:
    """brain-api's `signup_attempts.id` for one secretarIA WhatsApp attempt (deterministic)."""
    return uuid5(_SECRETARIA_WHATSAPP_ATTEMPT_NS, f"{tenant_id}:{attempt_id}")


@router.post(
    "/tenants/{tenant_id}/whatsapp-connected",
    response_model=InternalWhatsAppConnectedOut,
    summary="The secretarIA connected this clinic's WhatsApp (internal)",
    responses={**_INTERNAL_RESPONSES, 404: {"description": "Unknown tenant."}},
)
async def whatsapp_connected(
    tenant_id: Annotated[UUID, Path(description="Tenant UUID.")],
    payload: InternalWhatsAppConnectedIn,
    session: AsyncSession = Depends(get_session),
) -> InternalWhatsAppConnectedOut:
    """Run brain-api's "became connected" logic for a connection the secretarIA made itself.

    The SAME function the doctor's `POST /doctor/onboarding/attempts` runs
    (`onboarding_sync.mark_whatsapp_connected`): 'conectado', the `harden_charge` hook, the
    connection_success email, the config-status pull. Idempotent on (tenant, attempt_id): a
    resend (the secretarIA retries until it gets a 200) fires nothing again.
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant_not_found")
    _row, is_new = await onboarding_sync.mark_whatsapp_connected(
        session,
        tenant,
        attempt_id=secretaria_whatsapp_attempt_uuid(tenant_id, payload.attempt_id),
    )
    logger.info(
        "internal_whatsapp_connected",
        tenant_id=str(tenant_id),
        replayed=not is_new,
        onboarding_state=tenant.onboarding_state,
    )
    return InternalWhatsAppConnectedOut(
        onboarding_state=tenant.onboarding_state, replayed=not is_new
    )
