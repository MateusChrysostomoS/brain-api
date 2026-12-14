"""Doctor onboarding + multi-professional endpoints (CONTRACT_onboarding_v1.md §7).

EVERY route here is gated by `require_doctor` at the router level (same convention as
`api/doctor.py`): the JWT must be valid, carry a `tenant_id`, and have role `doctor`/
`manager`/`secretary` (LEGACY: `tenant_owner`/`tenant_staff` on a not-yet-expired
pre-taxonomy token); a platform `admin` token gets 403. ONE route is further restricted
to the tenant OWNER (`require_owner`): the onboarding kill-switch pause — a deliberately
owner-only lever, out of the day-to-day "configuracao" surface.
(Corrections round, 2026-07-22: the professional invite/self-bind actions used to be
owner-only too; they are now open to any doctor — owner OR staff — since day-to-day
professional management belongs on that same configuracao surface. Pause stays owner-only
on purpose.) The acting tenant is ALWAYS `principal.tenant_id` from the validated token;
`tenant_id` is never accepted as a query/body param.

Secretary round (2026-08-14): the clinic's human receptionist reaches this whole module,
pause included (`require_owner` accepts `secretary` as an alternative to `is_owner` — an
explicit product decision, not an oversight). The ONE route it may not have is
`POST /professionals/self`, which would hand the caller a `professional_id` and put a
receptionist in the bookable agenda; `deny_secretary` refuses it there. Inviting
secretaries is the `/secretaries*` pair at the bottom of this module.

State-machine WRITES route through `services/onboarding.py`'s pure functions (never
mutate `tenant.onboarding_state`/`blocker_reason` directly here) and
`services/onboarding_sync.py`'s I/O orchestration (secretaria bridge, config-status
pull, ativo transition). Outbound calls (secretaria, Meta Graph) live in
`services/secretaria_provisioning.py` / `services/meta_graph.py`.
"""

import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.api.billing import require_billing_manager
from brain_api.api.deps import (
    Principal,
    deny_secretary,
    is_billing_manager,
    require_doctor,
    require_owner,
    require_team_manager,
)
from brain_api.config import get_settings
from brain_api.core.billing_exclusion import is_billing_excluded
from brain_api.core.database import get_session
from brain_api.core.logging import get_logger
from brain_api.core.security import hash_password, hash_refresh_token
from brain_api.models import Entitlement, SignupAttempt, Tenant, User
from brain_api.models.user import ROLE_DOCTOR, ROLE_SECRETARY
from brain_api.schemas.onboarding import (
    AttemptIn,
    AttemptOut,
    EmbeddedSignupOut,
    LastAttemptOut,
    OnboardingActionOut,
    OnboardingStateOut,
    PauseIn,
    ProfessionalInviteIn,
    ProfessionalInviteOut,
    ProfessionalOut,
    ProfessionalSelfIn,
    ProfessionalSelfOut,
    ProfessionalsOut,
    SecretariesOut,
    SecretaryInviteIn,
    SecretaryInviteOut,
    SecretaryOut,
    TestWindowOut,
    TestWindowRestartOut,
)
from brain_api.schemas.signup import IntakeIn
from brain_api.services import (
    billing,
    catalog,
    mailer,
    meta_graph,
    onboarding,
    onboarding_sync,
    secretaria_provisioning,
    signup as signup_service,
)
from brain_api.services.team import authorize_invitation, lock_clinic

logger = get_logger(__name__)

# Router-level gate: every /doctor/onboarding* + /doctor/professionals* route requires a
# doctor/manager token (403 else). The one remaining owner-only route (pause)
# additionally depends on require_owner (corrections round, 2026-07-22: invites/
# self used to be owner-only too — see the module docstring).
router = APIRouter(prefix="/doctor", dependencies=[Depends(require_doctor)])


def _is_self_only(principal: Principal) -> bool:
    """Restrict the agenda setup roster to the caller when they lack team access.

    A doctor who is not the clinic's manager (TASK-091): sees only his own agenda, so he
    gets no colleague's e-mail and can only set up a new agenda of his own."""
    return principal.role not in {"manager", "secretary", "tenant_owner"} and not (
        principal.role == "doctor" and (principal.is_owner or principal.is_manager)
    )


async def _require_secretaria_onboarding(session: AsyncSession, tenant: Tenant) -> None:
    if not await onboarding_sync.has_secretaria_onboarding_access(session, tenant):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "secretaria_not_entitled")


async def _load_tenant(session: AsyncSession, tenant_id: UUID) -> Tenant:
    """Defensive: a valid doctor token always resolves to a real tenant row; guard
    anyway rather than let a dangling FK 500 the request."""
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None:  # pragma: no cover - see docstring.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant_not_found")
    return tenant


def _last_attempt_out(row: SignupAttempt | None) -> LastAttemptOut | None:
    if row is None:
        return None
    return LastAttemptOut(
        attempt_id=row.id,
        result=row.result,
        blocker_reason=row.blocker_reason,
        error_code=row.error_code,
        created_at=row.created_at,
    )


def _embedded_signup_out() -> EmbeddedSignupOut:
    settings = get_settings()
    return EmbeddedSignupOut(
        configured=bool(settings.META_APP_ID and settings.META_ES_CONFIG_ID),
        app_id=settings.META_APP_ID or None,
        config_id=settings.META_ES_CONFIG_ID or None,
        coexistence_feature_type=settings.META_ES_COEXISTENCE_FEATURE_TYPE or None,
    )


def _action_out(tenant: Tenant) -> OnboardingActionOut:
    return OnboardingActionOut(
        onboarding_state=tenant.onboarding_state, blocker_reason=tenant.blocker_reason
    )


# --- GET /doctor/onboarding ---------------------------------------------------------------


@router.get("/onboarding", response_model=OnboardingStateOut, summary="Onboarding state")
async def get_onboarding(
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> OnboardingStateOut:
    """The eligibility-screen state (CONTRACT_onboarding_v1.md §7). Side effects, both
    throttled/fail-soft: lazily retries the secretaria provisioning bridge, then pulls
    secretaria's config-status and runs the ativo-transition check."""
    tenant = await _load_tenant(session, principal.tenant_id)
    await onboarding_sync.ensure_secretaria_provisioned(session, tenant)
    # Mesmo retry preguiçoso para o PreCheck: uma indisponibilidade dele na hora da
    # compra se cura no primeiro load do portal. No-op depois de provisionado.
    await onboarding_sync.ensure_precheck_provisioned(session, tenant)
    await onboarding_sync.refresh_config_status(session, tenant)

    last_attempt = await onboarding_sync.get_last_attempt(session, tenant.id)
    return OnboardingStateOut(
        onboarding_state=tenant.onboarding_state,
        blocker_reason=tenant.blocker_reason,
        config_status=tenant.config_status,
        connected=tenant.connected_at is not None,
        mode_resolved=onboarding_sync.mode_resolved_hint(tenant.id),
        secretaria_provisioned=tenant.secretaria_provisioned_at is not None,
        next_retry_at=tenant.next_retry_at,
        retry_paused=tenant.retry_paused,
        config_reminder_paused=tenant.config_reminder_paused,
        last_attempt=_last_attempt_out(last_attempt),
        embedded_signup=_embedded_signup_out(),
    )


# --- POST /doctor/onboarding/attempts -----------------------------------------------------


async def _record_fail(
    session: AsyncSession, tenant: Tenant, attempt_id: UUID, error_code: str | None
) -> tuple[SignupAttempt, bool]:
    row, is_new = await onboarding.record_attempt(
        session,
        tenant,
        attempt_id=attempt_id,
        source=onboarding.ATTEMPT_SOURCE_USER,
        result=onboarding.ATTEMPT_RESULT_FAIL,
        blocker_reason=tenant.blocker_reason,
        error_code=error_code,
        day_offset=None,
    )
    await session.commit()
    return row, is_new


@router.post(
    "/onboarding/attempts",
    response_model=AttemptOut,
    summary="Record a WhatsApp-connection attempt",
    responses={422: {"description": "phone_number_id missing for a pass result."}},
)
async def post_attempt(
    payload: AttemptIn,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
) -> AttemptOut:
    """CONTRACT_onboarding_v1.md §7. Idempotent on `attempt_id`: a replay short-circuits
    BEFORE any Meta/secretaria I/O and returns the tenant's CURRENT state unchanged — no
    re-exchange, no re-connection call, no double transition.

    On `result=='pass'`: exchanges the OAuth code, confirms the chosen number is
    managed by the WABA, subscribes Meta webhooks, then connects in secretarIA.
    ONLY a successful connection reaches `record_attempt(result='pass')` — a 409
    (`phone_number_conflict`) or any other failure instead records a 'fail' attempt with
    the matching `error_code`, never a 5xx to the caller. A genuine pass then fires a
    fire-and-forget `connection_success` email and a `refresh_config_status` pull.
    """
    tenant = await _load_tenant(session, principal.tenant_id)

    await _require_secretaria_onboarding(session, tenant)

    existing = await session.get(SignupAttempt, payload.attempt_id)
    if existing is not None:
        if existing.tenant_id != tenant.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "attempt_not_found")
        return AttemptOut(
            attempt_id=existing.id,
            replayed=True,
            onboarding_state=tenant.onboarding_state,
            blocker_reason=tenant.blocker_reason,
        )

    if payload.result == onboarding.ATTEMPT_RESULT_FAIL:
        row, is_new = await _record_fail(session, tenant, payload.attempt_id, payload.error_code)
        return AttemptOut(
            attempt_id=row.id,
            replayed=not is_new,
            onboarding_state=tenant.onboarding_state,
            blocker_reason=tenant.blocker_reason,
        )

    access_token = await meta_graph.exchange_code_for_token(payload.code) if payload.code else None
    failure = None
    if not access_token:
        failure = "token_exchange_failed"
    elif not payload.waba_id or not await meta_graph.token_controls_number(
        payload.waba_id, payload.phone_number_id, access_token
    ):
        failure = "phone_number_not_verified"
    elif not await meta_graph.subscribe_app_to_waba(payload.waba_id, access_token):
        failure = "waba_subscribe_failed"

    if failure:
        row, is_new = await _record_fail(session, tenant, payload.attempt_id, failure)
        return AttemptOut(
            attempt_id=row.id,
            replayed=not is_new,
            onboarding_state=tenant.onboarding_state,
            blocker_reason=tenant.blocker_reason,
        )

    outcome = await secretaria_provisioning.connect_whatsapp(
        tenant.id,
        phone_number_id=payload.phone_number_id,
        waba_id=payload.waba_id,
        access_token=access_token,
    )
    if outcome == secretaria_provisioning.CONNECTION_CONFLICT:
        row, is_new = await _record_fail(
            session, tenant, payload.attempt_id, "phone_number_conflict"
        )
        return AttemptOut(
            attempt_id=row.id,
            replayed=not is_new,
            onboarding_state=tenant.onboarding_state,
            blocker_reason=tenant.blocker_reason,
        )
    if outcome != secretaria_provisioning.CONNECTION_OK:
        row, is_new = await _record_fail(
            session, tenant, payload.attempt_id, "secretaria_connection_failed"
        )
        return AttemptOut(
            attempt_id=row.id,
            replayed=not is_new,
            onboarding_state=tenant.onboarding_state,
            blocker_reason=tenant.blocker_reason,
        )

    # Only a successful secretaria connection ever reaches the 'pass' record. Everything that
    # follows "became connected" ('conectado', the harden_charge hook anchoring the billing
    # cycle at the Meta acceptance, the connection_success email, the config-status pull)
    # lives in ONE function, shared with the secretarIA's internal notification (TASK-093).
    row, is_new = await onboarding_sync.mark_whatsapp_connected(
        session, tenant, attempt_id=payload.attempt_id
    )

    return AttemptOut(
        attempt_id=row.id,
        replayed=not is_new,
        onboarding_state=tenant.onboarding_state,
        blocker_reason=tenant.blocker_reason,
    )


# --- POST /doctor/onboarding/resolve-blocker + pause ---------------------------------------


@router.post(
    "/onboarding/resolve-blocker",
    response_model=OnboardingActionOut,
    summary="Clear a blocker and re-enter aquecimento",
)
async def resolve_blocker(
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> OnboardingActionOut:
    tenant = await _load_tenant(session, principal.tenant_id)
    if onboarding.resolve_blocker(tenant):
        await session.commit()
    return _action_out(tenant)


@router.post(
    "/onboarding/pause",
    response_model=OnboardingActionOut,
    summary="Pause retry / config-reminder nudges (owner only)",
)
async def pause_onboarding(
    payload: PauseIn,
    principal: Principal = Depends(require_owner),
    session: AsyncSession = Depends(get_session),
) -> OnboardingActionOut:
    tenant = await _load_tenant(session, principal.tenant_id)
    if payload.retries is not None:
        tenant.retry_paused = payload.retries
    if payload.config_reminders is not None:
        tenant.config_reminder_paused = payload.config_reminders
    await session.commit()
    return _action_out(tenant)


# --- POST /doctor/onboarding/intake -------------------------------------------------------


@router.post(
    "/onboarding/intake",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Attach the pre-checkout eligibility intake to the signup intent",
    description=(
        "The authenticated mid-wizard counterpart of registration: the /cadastro wizard "
        "collects the WhatsApp-usage / prior-API / Facebook-page answers AFTER the first "
        "card (by which point the visitor is logged in), and attaches them to the pending "
        "signup intent so the Stripe webhook can seed the tenant's initial onboarding "
        "state (services.signup.provision_tenant_from_intent). Best-effort and idempotent: "
        "always 204, even when there is no pending intent to attach to."
    ),
)
async def attach_intake(
    payload: IntakeIn,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Store the intake on the caller's own tenant's pending signup intent (scoped by the
    token — `tenant_id` is never accepted from the client)."""
    await signup_service.attach_intake(session, principal.tenant_id, payload)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- GET /doctor/professionals ---------------------------------------------------------------


@router.get(
    "/professionals",
    response_model=ProfessionalsOut,
    summary="Professionals + local invite/link state",
)
async def list_professionals(
    include_inactive: bool = False,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalsOut:
    """Proxies secretaria's config-status `professionals` array, joined with the LOCAL
    brain-api user linkage (email + whether an invite is still pending)."""
    tenant = await _load_tenant(session, principal.tenant_id)
    if include_inactive:
        remote_professionals = await secretaria_provisioning.get_professionals(tenant.id)
        if remote_professionals is None:
            raise HTTPException(502, "secretaria_unavailable")
    else:
        await onboarding_sync.refresh_config_status(session, tenant)
        payload = onboarding_sync.get_cached_config_status(tenant.id) or {}
        remote_professionals = payload.get("professionals") or []

    linked_users = (
        await session.scalars(
            select(User)
            .where(User.tenant_id == tenant.id, User.professional_id.is_not(None))
            .order_by(User.created_at, User.id)
        )
    ).all()
    # TASK-124: a removed person (tombstone) is no login of the clinic any more. The record they
    # leave behind is switched off in secretarIA, so it drops out of this roster; a record that
    # is somehow ON again is still listed (patients can book it) but without a login behind it.
    live_professional_ids = {str(u.professional_id) for u in linked_users if u.removed_at is None}
    removed_professional_ids = {
        str(u.professional_id) for u in linked_users if u.removed_at is not None
    } - live_professional_ids
    by_professional_id = {str(u.professional_id): u for u in linked_users if u.removed_at is None}
    if _is_self_only(principal):
        # TASK-091 review (owner, 2026-11-23): a doctor who is not the manager never receives
        # a colleague's e-mail. His own row keeps it (and its invite state); the rest are names.
        by_professional_id = {
            pid: u for pid, u in by_professional_id.items() if str(u.id) == principal.user_id
        }
    # TASK-123 (owner, 2026-12-13): the secretary sees the roster like the manager but never a
    # login e-mail — she cannot change anyone's access, so she has no use for them.
    reveal_email = principal.role != "secretary"

    items: list[ProfessionalOut] = []
    for prof in remote_professionals:
        is_active = bool(prof.get("is_active", True))
        if not is_active and str(prof.get("id")) in removed_professional_ids:
            continue
        linked = by_professional_id.get(str(prof.get("id")))
        items.append(
            ProfessionalOut(
                id=str(prof.get("id")),
                name=prof.get("name", ""),
                is_active=is_active,
                has_calendar=bool(prof.get("has_calendar", False)),
                has_hours=bool(prof.get("has_hours", False)),
                has_services=bool(prof.get("has_services", False)),
                complete=bool(prof.get("complete", False)),
                linked_user_email=linked.email if linked and reveal_email else None,
                invite_pending=bool(linked and linked.invite_token_hash is not None),
            )
        )
    return ProfessionalsOut(items=items)


@router.post(
    "/professionals/invites",
    response_model=ProfessionalInviteOut,
    status_code=status.HTTP_201_CREATED,
    summary="Invite a professional",
    responses={
        409: {"description": "Email already registered."},
        502: {"description": "secretaria unavailable."},
    },
)
async def invite_professional(
    payload: ProfessionalInviteIn,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalInviteOut:
    """Create-or-attach the secretaria professional, then a local `doctor` user (not an
    owner/manager — plain invited staff) bound to it, then mint a single-use invite token
    (`POST /auth/exchange-invite-token`). The `professional_invite` email is fail-soft —
    the response ALWAYS carries `invite_link` so the caller can share it manually.

    Open to any doctor (owner OR staff) — corrections round, 2026-07-22; previously
    owner-only (`require_owner`).
    """
    tenant = await lock_clinic(session, principal)
    email = payload.email.lower()
    if get_settings().STAFF_ACCOUNT_CREDENTIALS_ENABLED:
        from brain_api.schemas.team import TeamInviteInput
        from brain_api.services import team

        result = await team.invite_team_member(
            session,
            principal,
            TeamInviteInput(
                name=payload.name,
                email=email,
                role="doctor",
                specialty=payload.specialty,
            ),
        )
        return ProfessionalInviteOut(
            professional_id=result.member.professional_id,
            user_id=result.member.user_id,
            invite_link=team.staff_login_url(),
        )

    from brain_api.services.staff_accounts import adopt_new_user, email_registered

    await _require_secretaria_onboarding(session, tenant)
    await authorize_invitation(session, principal, tenant)
    if await email_registered(session, email):
        raise HTTPException(status.HTTP_409_CONFLICT, "email_already_registered")

    professional = await secretaria_provisioning.create_professional(
        tenant.id, name=payload.name, specialty=payload.specialty, about=None, interactive=True
    )
    if professional is None or not professional.get("professional_id"):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "secretaria_unavailable")
    professional_id = UUID(str(professional["professional_id"]))
    if await session.scalar(
        select(User.id).where(User.professional_id == professional_id, User.removed_at.is_(None))
    ):
        raise HTTPException(409, "professional_already_linked")

    raw_token = secrets.token_urlsafe(32)
    user = User(
        tenant_id=tenant.id,
        email=email,
        name=payload.name,
        password_hash=hash_password(secrets.token_urlsafe(32)),
        role=ROLE_DOCTOR,
        professional_id=professional_id,
        invite_token_hash=hash_refresh_token(raw_token),
        invite_token_expires_at=datetime.now(UTC)
        + timedelta(hours=get_settings().INVITE_TOKEN_EXPIRE_HOURS),
    )
    session.add(user)
    await session.flush()
    await adopt_new_user(session, user)
    await session.commit()
    await session.refresh(user)

    invite_link = f"{get_settings().FRONTEND_BASE_URL}/convite?token={raw_token}"
    await mailer.send_email(
        email,
        "professional_invite",
        # services/mailer.py's professional_invite renders {name}, {clinic_name}, {link}.
        {"name": payload.name, "clinic_name": tenant.clinic_name, "link": invite_link},
    )

    logger.info(
        "professional_invited", tenant_id=str(tenant.id), professional_id=str(professional_id)
    )
    return ProfessionalInviteOut(
        professional_id=professional_id, user_id=user.id, invite_link=invite_link
    )


@router.post(
    "/professionals/self",
    response_model=ProfessionalSelfOut,
    summary="Bind the caller to a professional",
    responses={
        409: {"description": "The caller is already bound to a professional."},
        502: {"description": "secretaria unavailable."},
    },
)
async def bind_self_professional(
    payload: ProfessionalSelfIn,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> ProfessionalSelfOut:
    """Bind the CALLING user (owner or staff) to a professional — open to any doctor
    since the corrections round, 2026-07-22; previously owner-only (`require_owner`).

    Refused for a `secretary` (403 `secretary_cannot_be_professional`): this is the one
    route that WRITES `user.professional_id`, and a receptionist that acquired one would
    show up in the clinic's agenda as a bookable professional — exactly what the role is
    defined not to be (models/user.ROLE_SECRETARY).
    """
    deny_secretary(principal, "secretary_cannot_be_professional")
    tenant = await lock_clinic(session, principal, require_manager=False)
    user = await session.get(User, UUID(principal.user_id), populate_existing=True)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    if user.professional_id is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "already_bound")

    await _require_secretaria_onboarding(session, tenant)
    name = payload.name or user.name or tenant.clinic_name
    professional = await secretaria_provisioning.create_professional(
        tenant.id, name=name, specialty=payload.specialty, about=None, interactive=True
    )
    if professional is None or not professional.get("professional_id"):
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "secretaria_unavailable")

    professional_id = UUID(str(professional["professional_id"]))
    if _is_self_only(principal) and not professional.get("created"):
        # TASK-091 review: secretarIA attaches by NAME. The manager who says "também atendo"
        # may land on the row he set up for himself; a doctor who is not the manager only ever
        # gets a NEW agenda - an existing one with that name is a colleague's. Nothing was
        # written on either side yet (an attach is a pure lookup in secretarIA).
        raise HTTPException(status.HTTP_409_CONFLICT, "professional_name_in_use")
    if await session.scalar(
        select(User.id).where(
            User.professional_id == professional_id,
            User.id != user.id,
            User.removed_at.is_(None),
        )
    ):
        raise HTTPException(409, "professional_already_linked")
    user.professional_id = professional_id
    await session.commit()
    onboarding_sync.invalidate_config_status(tenant.id)
    logger.info("professional_self_bound", tenant_id=str(tenant.id), user_id=str(user.id))
    return ProfessionalSelfOut(
        professional_id=user.professional_id, created=bool(professional.get("created"))
    )


# --- GET /doctor/secretaries + POST /doctor/secretaries/invites ---------------------------


@router.get(
    "/secretaries",
    response_model=SecretariesOut,
    summary="The clinic's human secretaries (receptionists)",
)
async def list_secretaries(
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> SecretariesOut:
    """List this tenant's `secretary` users, invited or active.

    Purely LOCAL, unlike `GET /doctor/professionals`: a secretary has no row in
    secretaria's `professionals` table, so there is no config-status payload to join and
    no completeness state to report — the brain-api `users` table is the whole truth.

    Refused (403 `forbidden_role`) to a doctor who is not the clinic's manager: the list is
    names + e-mails of the clinic's staff (TASK-091 review, owner decision 2026-11-23). The
    secretary reads it without anyone's login e-mail (`email` null), like `GET /doctor/team`
    (TASK-123, owner decision 2026-12-13: she never sees a colleague's login e-mail).
    """
    if _is_self_only(principal):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "forbidden_role")
    reveal_contact = principal.role != ROLE_SECRETARY
    rows = (
        await session.scalars(
            select(User)
            .where(
                User.tenant_id == principal.tenant_id,
                User.role == ROLE_SECRETARY,
                User.removed_at.is_(None),
            )
            .order_by(User.created_at)
        )
    ).all()
    return SecretariesOut(
        items=[
            SecretaryOut(
                user_id=u.id,
                name=u.name,
                email=u.email if reveal_contact else None,
                invite_pending=u.invite_token_hash is not None,
                created_at=u.created_at,
            )
            for u in rows
        ]
    )


@router.post(
    "/secretaries/invites",
    response_model=SecretaryInviteOut,
    status_code=status.HTTP_201_CREATED,
    summary="Invite a secretary (receptionist)",
    responses={409: {"description": "Email already registered."}},
)
async def invite_secretary(
    payload: SecretaryInviteIn,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
) -> SecretaryInviteOut:
    """Create a local `secretary` user and mint a single-use invite token
    (`POST /auth/exchange-invite-token`, role-agnostic — it resolves the user by token
    hash and mints that user's normal session, so the new role needs nothing there).

    Mirrors `invite_professional` except for the one thing that defines the role: it does
    NOT call `secretaria_provisioning.create_professional`. No `professionals` row is
    created on the secretaria side and `professional_id` stays NULL, so the invitee never
    becomes bookable. That also means there is no 502 branch here — this endpoint touches
    no sibling service before committing.

    Only whoever manages the team (`require_team_manager`): never a secretary (TASK-123, owner
    decision 2026-12-13 - she sees the team but does not manage access) nor a doctor who is
    not the clinic's manager.

    The invite email REUSES secretaria's `professional_invite` template on purpose — its
    copy is already team-generic ("Você foi adicionado(a) à equipe da {clinic_name}...",
    services/email.py), it names no profession, and an unknown template id would be a
    SILENT no-send (secretaria logs `transactional_email_unknown_template` and returns
    False). Fail-soft either way: `invite_link` always comes back in the response.
    """
    email = payload.email.lower()
    if get_settings().STAFF_ACCOUNT_CREDENTIALS_ENABLED:
        from brain_api.schemas.team import TeamInviteInput
        from brain_api.services import team

        result = await team.invite_team_member(
            session,
            principal,
            TeamInviteInput(
                name=payload.name,
                email=email,
                role="secretary",
            ),
        )
        return SecretaryInviteOut(user_id=result.member.user_id, invite_link=team.staff_login_url())

    from brain_api.services.staff_accounts import adopt_new_user, email_registered

    tenant = await lock_clinic(session, principal)
    await authorize_invitation(session, principal, tenant)

    if await email_registered(session, email):
        raise HTTPException(status.HTTP_409_CONFLICT, "email_already_registered")

    raw_token = secrets.token_urlsafe(32)
    user = User(
        tenant_id=tenant.id,
        email=email,
        name=payload.name,
        password_hash=hash_password(secrets.token_urlsafe(32)),
        role=ROLE_SECRETARY,
        # Never set, by definition of the role — see models/user.ROLE_SECRETARY.
        professional_id=None,
        invite_token_hash=hash_refresh_token(raw_token),
        invite_token_expires_at=datetime.now(UTC)
        + timedelta(hours=get_settings().INVITE_TOKEN_EXPIRE_HOURS),
    )
    session.add(user)
    await session.flush()
    await adopt_new_user(session, user)
    await session.commit()
    await session.refresh(user)

    invite_link = f"{get_settings().FRONTEND_BASE_URL}/convite?token={raw_token}"
    await mailer.send_email(
        email,
        "professional_invite",
        {"name": payload.name, "clinic_name": tenant.clinic_name, "link": invite_link},
    )

    logger.info("secretary_invited", tenant_id=str(tenant.id), user_id=str(user.id))
    return SecretaryInviteOut(user_id=user.id, invite_link=invite_link)


# --- GET/POST /doctor/onboarding/test-window (Task 2: Meta/WABA acceptance window) -------


def _test_window_deadline(tenant: Tenant, days: int) -> datetime | None:
    """`test_window_started_at + days`, tz-normalized (SQLite hands back naive datetimes;
    Postgres aware — same idiom as `services/onboarding_sync.py`). `None` when the window
    has not started yet."""
    started_at = tenant.test_window_started_at
    if started_at is None:
        return None
    if started_at.tzinfo is None:
        started_at = started_at.replace(tzinfo=UTC)
    return started_at + timedelta(days=days)


@router.get(
    "/onboarding/test-window",
    response_model=TestWindowOut,
    summary="Meta/WABA acceptance test-window status",
)
async def get_test_window(
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> TestWindowOut:
    """The doctor-facing live read behind Task 2's reframing: same plan/day/subscription
    gates as the internal cron's `test_window_email_due` (services/onboarding_sync.py),
    minus the deadline/notified requirements, so the portal can show progress before (and
    after) the window ever expires.
    """
    tenant = await _load_tenant(session, principal.tenant_id)
    ent = await session.get(Entitlement, tenant.id)
    settings = get_settings()
    days_total = settings.STRIPE_TRIAL_PERIOD_DAYS
    plan = catalog.get_plan(ent.plan) if ent is not None else None

    applicable = bool(
        plan is not None
        and plan.secretaria
        and days_total > 0
        and ent is not None
        and (ent.stripe_subscription_id or ent.stripe_customer_id)
    )
    still_open = tenant.onboarding_state not in (onboarding.STATE_CONECTADO, onboarding.STATE_ATIVO)
    deadline_at = _test_window_deadline(tenant, days_total)
    expired = bool(deadline_at is not None and still_open and datetime.now(UTC) >= deadline_at)

    return TestWindowOut(
        applicable=applicable,
        days_total=days_total,
        started_at=tenant.test_window_started_at,
        deadline_at=deadline_at,
        onboarding_state=tenant.onboarding_state,
        connected_at=tenant.connected_at,
        expired=expired,
        notified=tenant.test_window_notified_at is not None,
        subscription_status=ent.status if ent is not None else None,
        can_restart=(
            applicable
            and still_open
            and not tenant.test_window_restart_used
            and is_billing_manager(principal)
            and not is_billing_excluded(tenant.id)
        ),
    )


@router.post(
    "/onboarding/test-window/restart",
    response_model=TestWindowRestartOut,
    summary="Restart the Meta/WABA acceptance test window",
    responses={
        409: {"description": "Ineligible clinic, already connected or restart already used."},
    },
)
async def restart_test_window(
    principal: Principal = Depends(require_billing_manager),
    session: AsyncSession = Depends(get_session),
) -> TestWindowRestartOut:
    """Re-checkout without a NEW Checkout Session. When the tenant's Stripe subscription is
    still live (not `canceled`/`incomplete_expired` — typically the common case: the
    original trial hasn't been auto-cancelled yet), extend its `trial_end` in place. When
    it is already gone (the usual post-deadline case: `trial_will_end` already scheduled
    and fired a `cancel_at`), create a brand-new subscription against the same customer,
    reusing a saved card as `default_payment_method` when one exists and re-deriving the
    Checkout line items from the tenant's OWN entitlement (plan + active add-ons) via the
    same `validate_selection` the checkout endpoints use. Either branch calls every Stripe
    endpoint BEFORE touching any row, then restarts the window and commits once — a Stripe
    failure never half-commits.
    """
    ent = await session.get(
        Entitlement, principal.tenant_id, with_for_update=True, populate_existing=True
    )
    tenant = await session.get(
        Tenant, principal.tenant_id, with_for_update=True, populate_existing=True
    )
    if tenant is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "tenant_not_found")
    settings = get_settings()
    plan = catalog.get_plan(ent.plan) if ent is not None else None

    if settings.STRIPE_TRIAL_PERIOD_DAYS <= 0 or plan is None or not plan.secretaria:
        raise HTTPException(status.HTTP_409_CONFLICT, "test_window_not_applicable")
    if tenant.onboarding_state in (onboarding.STATE_CONECTADO, onboarding.STATE_ATIVO):
        raise HTTPException(status.HTTP_409_CONFLICT, "already_connected")
    if not ent.stripe_customer_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "checkout_required")

    if tenant.test_window_restart_used:
        raise HTTPException(status.HTTP_409_CONFLICT, "test_window_restart_already_used")

    days = settings.STRIPE_TRIAL_PERIOD_DAYS
    now = datetime.now(UTC)
    restart_key = f"whatsapp-test-window-restart:{tenant.id}"
    # Base extension on the existing deadline to keep Stripe retries identical.
    current_deadline = _test_window_deadline(tenant, days) or now
    extension_end = current_deadline + timedelta(days=days)

    payment_methods_payload = await billing._stripe_get(
        f"/v1/payment_methods?customer={ent.stripe_customer_id}&type=card"
    )
    payment_methods = payment_methods_payload.get("data") or []
    payment_method_present = bool(payment_methods)

    live_subscription: dict | None = None
    if ent.stripe_subscription_id:
        live_subscription = await billing._stripe_get(
            f"/v1/subscriptions/{ent.stripe_subscription_id}"
        )

    if live_subscription is not None and live_subscription.get("status") not in (
        "canceled",
        "incomplete_expired",
    ):
        if live_subscription.get("status") == "trialing":
            await billing._stripe_post(
                f"/v1/subscriptions/{ent.stripe_subscription_id}",
                {
                    "trial_end": str(int(extension_end.timestamp())),
                    "proration_behavior": "none",
                    "cancel_at": "",
                },
                idempotency_key=restart_key,
            )
            now = extension_end - timedelta(days=days)
            ent.cancel_scheduled_at = None
        # ELSE the subscription already charges (`active`, `past_due`, ...): a `trial_end`
        # would turn it into a trial and FREEZE the billing of every product on it (a PreCheck
        # + secretarIA subscription is one invoice). Only the LOCAL window restarts below.
    else:
        selections = billing.paid_selections_for_entitlement(ent)
        if not selections:
            raise HTTPException(status.HTTP_409_CONFLICT, "checkout_required")

        data: dict[str, str] = {
            "customer": ent.stripe_customer_id,
            "trial_period_days": str(days),
            "proration_behavior": "none",
            "metadata[tenant_id]": str(tenant.id),
            **billing.FLEXIBLE_BILLING_MODE,
        }
        billing._append_subscription_selections(data, selections)
        if payment_methods:
            data["default_payment_method"] = payment_methods[0]["id"]

        subscription_payload = await billing._stripe_post(
            "/v1/subscriptions", data, idempotency_key=restart_key
        )
        new_subscription_id = str(subscription_payload["id"])
        billing._reset_markers_if_subscription_changed(ent, new_subscription_id)
        ent.stripe_subscription_id = new_subscription_id

    tenant.test_window_started_at = now
    tenant.test_window_restart_used = True
    tenant.test_window_notified_at = None
    await session.commit()

    logger.info("test_window_restarted", tenant_id=str(tenant.id))
    return TestWindowRestartOut(
        restarted=True,
        deadline_at=now + timedelta(days=days),
        payment_method_present=payment_method_present,
    )
