"""Tenant-locked team mutations; no platform-wide admin surface or shared passwords."""

import asyncio
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.api.deps import Principal
from brain_api.config import get_settings
from brain_api.core.security import hash_password, hash_refresh_token
from brain_api.models import (
    Entitlement,
    RefreshToken,
    StaffAccount,
    StaffMembershipInvite,
    Tenant,
    User,
)
from brain_api.schemas.team import TeamInviteInput, TeamInviteResult, TeamMember
from brain_api.services import (
    invite_delivery,
    mailer,
    onboarding_sync,
    secretaria_provisioning,
    staff_rate_limits,
)
from brain_api.services.invite_delivery import Defer
from brain_api.services.secretaria_provisioning import (
    ACTIVE_OK,
    ACTIVE_REFUSED,
    ACTIVE_UNAVAILABLE,
)
from brain_api.services.staff_first_access import generate_temporary_password

MAX_PENDING_INVITES = 50


def can_manage_team(user: User) -> bool:
    return bool(
        user.role == "manager" or (user.role == "doctor" and (user.is_owner or user.is_manager))
    )


def has_entered(user: User) -> bool:
    """The person went through the Portal's first access in THIS clinic: no temporary password
    to change, no membership invitation to accept, no legacy invite link left (TASK-124). Until
    then the Equipe screen lists them apart, as a pending invitation, not as part of the team."""
    return not (user.requires_password_change or user.membership_pending or user.invite_token_hash)


def removed_email(user_id: UUID) -> str:
    """What a removed person's row carries in place of their e-mail (TASK-124).

    Syntactically valid for `EmailStr` (every response model that could list the row accepts
    it), on the reserved `example.com` domain (mail to it is never delivered), and unique per row
    (so `uq_users_tenant_email` and `uq_users_unlinked_email` keep holding). The real address is
    free for a new invitation the moment the row is removed."""
    return f"removed-{user_id}@example.com"


@dataclass(frozen=True)
class AgendaPlan:
    """What taking this person out of the picture means for their agenda record (TASK-124)."""

    call: bool  # ask secretarIA to switch the record off for patients
    shell_only: bool = False  # ... and only if it is an invitee shell nobody set up
    detach: bool = False  # (removal only) leave the record alone and drop the link to it


def agenda_plan(user: User) -> AgendaPlan:
    """SPEC 8.2. Nobody to hide without an agenda record. Someone who entered the Portal owns the
    record: it is switched off. Someone who never entered owns it only if THIS invitation created
    it; an older invitation (no memory of it) switches off only an unconfigured shell, and a
    record that already existed is not theirs to take away: it is left alone, unlinked."""
    if user.professional_id is None:
        return AgendaPlan(False)
    if has_entered(user):
        return AgendaPlan(True)
    if user.professional_created_by_invite is True:
        return AgendaPlan(True)
    if user.professional_created_by_invite is False:
        return AgendaPlan(False, detach=True)
    return AgendaPlan(True, shell_only=True)


def member_out(user: User, *, reveal_contact: bool = True) -> TeamMember:
    """`reveal_contact=False` (the secretary's read, TASK-123) hides the login e-mail and whether a
    first-access mail went out; names, roles and the access state stay."""
    state = (
        "revoked"
        if user.access_revoked_at
        else (
            "pending_first_access"
            if user.requires_password_change or user.invite_token_hash or user.membership_pending
            else "active"
        )
    )
    return TeamMember(
        user_id=user.id,
        name=user.name,
        email=user.email if reveal_contact else None,
        role=user.role,
        is_manager=user.is_manager,
        is_owner=user.is_owner,
        professional_id=user.professional_id,
        access_status=state,
        delivery_status=user.invite_delivery_status if reveal_contact else "not_requested",
        access_version=user.credential_version,
        has_entered=has_entered(user),
    )


def staff_login_url() -> str:
    settings = get_settings()
    url = settings.BRAIN_MESSAGE_PUBLIC_URL.strip()
    parsed = urlsplit(url)
    if (
        not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path.rstrip("/") != ""
        or parsed.scheme not in ("http", "https")
        or (settings.APP_ENV not in ("dev", "test") and parsed.scheme != "https")
    ):
        raise HTTPException(503, "staff_login_url_not_configured")
    return f"{url.rstrip('/')}/login"


async def lock_clinic(
    session: AsyncSession, principal: Principal, *, require_manager: bool = True
) -> Tenant:
    tenant = await session.scalar(
        select(Tenant).where(Tenant.id == principal.tenant_id).with_for_update()
    )
    if tenant is None:
        raise HTTPException(404, "Clinic not found")
    actor = await session.get(User, UUID(principal.user_id), populate_existing=True)
    if (
        not actor
        or actor.tenant_id != tenant.id
        or actor.access_revoked_at
        or actor.requires_password_change
        or actor.membership_pending
        or actor.credential_version != principal.credential_version
    ):
        raise HTTPException(401, "Invalid or expired token")
    if require_manager and not can_manage_team(actor):
        raise HTTPException(403, "team_manager_required")
    return tenant


async def target_member(
    session: AsyncSession, tenant_id: UUID, user_id: UUID, *, include_removed: bool = False
) -> User:
    """The clinic's row locked for update. A removed person (TASK-124 tombstone) does not exist
    for every team action: 404 like any unknown id. Only the removal itself asks for them
    (`include_removed=True`) so it can answer "already removed" instead of "not found"."""
    conditions = [User.id == user_id, User.tenant_id == tenant_id]
    if not include_removed:
        conditions.append(User.removed_at.is_(None))
    user = await session.scalar(
        select(User).where(*conditions).with_for_update().execution_options(populate_existing=True)
    )
    if user is None:
        raise HTTPException(404, "Team member not found")
    return user


async def authorize_invitation(
    session: AsyncSession, principal: Principal, tenant: Tenant, *, creates_pending: bool = False
) -> None:
    """Gate and budget an invitation while its caller holds the clinic lock."""
    entitlement = await session.get(Entitlement, tenant.id, populate_existing=True)
    if (
        entitlement is None
        or entitlement.status not in ("active", "trialing")
        or not (entitlement.secretaria_enabled or entitlement.precheck_enabled)
    ):
        raise HTTPException(403, "team_invites_require_active_product")
    if creates_pending:
        pending = await session.scalar(
            select(func.count(User.id)).where(
                User.tenant_id == tenant.id,
                User.access_revoked_at.is_(None),
                User.removed_at.is_(None),
                or_(
                    User.requires_password_change.is_(True),
                    User.membership_pending.is_(True),
                    User.invite_token_hash.is_not(None),
                ),
            )
        )
        if pending >= MAX_PENDING_INVITES:
            raise HTTPException(409, "team_pending_invite_limit")

    actor = await session.get(User, UUID(principal.user_id))
    if actor is None:
        raise HTTPException(401, "Invalid or expired token")
    for key, limit in (
        (f"invite-tenant:{tenant.id}", staff_rate_limits.INVITE_TENANT_LIMIT),
        (f"invite-actor:{actor.account_id or actor.id}", staff_rate_limits.INVITE_ACTOR_LIMIT),
    ):
        if not await staff_rate_limits.consume(
            session, key, limit=limit, window=staff_rate_limits.INVITE_WINDOW
        ):
            raise HTTPException(429, "team_invite_rate_limit")


async def require_remaining_manager(session: AsyncSession, tenant_id: UUID, target: User) -> None:
    if target.is_owner:
        raise HTTPException(409, "clinic_owner_protected")
    if (
        not can_manage_team(target)
        or target.access_revoked_at
        or target.requires_password_change
        or target.membership_pending
    ):
        return
    other = await session.scalar(
        select(User.id)
        .outerjoin(StaffAccount, StaffAccount.id == User.account_id)
        .where(
            User.tenant_id == tenant_id,
            User.id != target.id,
            User.access_revoked_at.is_(None),
            User.removed_at.is_(None),
            User.requires_password_change.is_(False),
            User.membership_pending.is_(False),
            or_(
                User.account_id.is_(None),
                StaffAccount.disabled_at.is_(None)
                & StaffAccount.requires_password_change.is_(False),
            ),
            or_(
                User.is_owner.is_(True),
                User.role == "manager",
                (User.role == "doctor") & User.is_manager.is_(True),
            ),
        )
    )
    if other is None:
        raise HTTPException(409, "last_manager_protected")


async def _hash(password: str) -> str:
    """bcrypt costs ~0.25 s of CPU: run it in a thread so the event loop keeps answering other
    requests meanwhile (TASK-125)."""
    return await asyncio.to_thread(hash_password, password)


async def _queue_first_access(
    session: AsyncSession, user: User, variables: dict[str, str], defer: Defer
) -> TeamInviteResult:
    """Answer first, e-mail after (TASK-125): mark the row `queued` at its current credential
    version, commit, and hand the send to `defer`. The job (`services/invite_delivery.py`) records
    `sent` / `failed` itself and skips a version that a resend or a cancel already replaced."""
    version = user.credential_version
    queued = await session.execute(
        update(User)
        .where(
            User.id == user.id,
            User.credential_version == version,
            User.invite_delivery_status == "not_requested",
        )
        .values(invite_delivery_status="queued")
    )
    # Read the row back INSIDE the transaction that wrote it, then commit: a refresh after the
    # commit would open a new transaction, and a route's session is closed only after its
    # background tasks - i.e. a pooled connection would sit "idle in transaction" for the whole
    # SMTP conversation (and the commit does not expire anything: expire_on_commit is off).
    await session.refresh(user)
    await session.commit()
    if queued.rowcount == 1:
        defer(
            invite_delivery.send_first_access,
            invite_delivery.session_factory_of(session),
            user_id=user.id,
            version=version,
            to=user.email,
            variables=variables,
        )
    return TeamInviteResult(member=member_out(user), delivery_status=user.invite_delivery_status)


async def deliver_first_access(
    session: AsyncSession,
    user: User,
    tenant: Tenant,
    password: str,
    url: str,
    *,
    defer: Defer | None = None,
) -> TeamInviteResult:
    variables = {
        "name": user.name,
        "clinic_name": tenant.clinic_name,
        "email": user.email,
        "temporary_password": password,
        "login_url": url,
    }
    if defer is not None:
        return await _queue_first_access(session, user, variables, defer)
    version = user.credential_version
    try:
        sent = await mailer.send_email(user.email, "staff_temporary_password", variables)
    except Exception:
        # A dependency failure must not expose request bodies or the generated password.
        sent = False
    # brain-api delivers directly since TASK-056: the outcome is known here, so the
    # status is final. "queued" remains a valid value only for rows written before.
    status = "sent" if sent else "failed"
    await session.execute(
        update(User)
        .where(
            User.id == user.id,
            User.credential_version == version,
            User.invite_delivery_status == "not_requested",
        )
        .values(invite_delivery_status=status)
    )
    await session.commit()
    await session.refresh(user)
    return TeamInviteResult(member=member_out(user), delivery_status=user.invite_delivery_status)


async def _invite_never_activated_account(
    session: AsyncSession,
    account: StaffAccount,
    tenant: Tenant,
    payload: TeamInviteInput,
    professional_id: UUID | None,
    professional_created: bool | None,
    url: str,
    defer: Defer | None = None,
) -> TeamInviteResult | None:
    """First-access invitation of a personal account that never got past its temporary password
    and is linked to no clinic (TASK-124): a new row of this clinic on that same account, a fresh
    72 h temporary password (the old one stops working) and the usual first-access e-mail.

    `None` when the account is not in that state (any more, once locked): the caller then
    invites it the usual way. The caller holds the clinic lock; with no row on the account there
    is no other lock holder to cross with."""
    account = await session.scalar(
        select(StaffAccount)
        .where(StaffAccount.id == account.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        account is None
        or account.disabled_at
        or not account.requires_password_change
        or await session.scalar(select(User.id).where(User.account_id == account.id).limit(1))
    ):
        return None
    password = generate_temporary_password()
    password_hash = await _hash(password)
    expires_at = datetime.now(UTC) + timedelta(hours=72)
    user = User(
        tenant_id=tenant.id,
        account_id=account.id,
        name=payload.name,
        email=account.email,
        role=payload.role,
        is_manager=payload.is_manager,
        is_owner=False,
        professional_id=professional_id,
        professional_created_by_invite=professional_created,
        password_hash=password_hash,
        requires_password_change=True,
        temporary_password_expires_at=expires_at,
    )
    session.add(user)
    account.password_hash = password_hash
    account.temporary_password_expires_at = expires_at
    account.credential_version += 1
    await session.commit()
    await session.refresh(user)
    onboarding_sync.invalidate_config_status(tenant.id)
    return await deliver_first_access(session, user, tenant, password, url, defer=defer)


async def invite_team_member(
    session: AsyncSession,
    principal: Principal,
    payload: TeamInviteInput,
    *,
    defer: Defer | None = None,
) -> TeamInviteResult:
    """Invite a person to the clinic.

    `defer` (a route's `BackgroundTasks.add_task`, TASK-125) means "answer as soon as the person
    is created": the e-mail leaves right after the answer, the row is `queued` until it does, and
    secretarIA is asked to do its best-effort follow-ups (Google calendar, agenda link) after
    ITS answer too. Without `defer` (onboarding) everything happens before the answer, as before."""
    url = staff_login_url()  # fail before remote or local creation
    tenant = await lock_clinic(session, principal)
    await authorize_invitation(session, principal, tenant, creates_pending=True)
    email = str(payload.email).lower()
    account = await session.scalar(select(StaffAccount).where(StaffAccount.email == email))
    if account and account.disabled_at:
        raise HTTPException(409, "email_already_registered")
    existing = list(await session.scalars(select(User).where(User.email == email)))
    if existing and not get_settings().STAFF_ACCOUNT_CREDENTIALS_ENABLED:
        raise HTTPException(409, "email_already_registered")
    if existing and account is None and len(existing) == 1:
        from brain_api.services.staff_accounts import adopt_user

        account = await adopt_user(session, existing[0])
    if await session.scalar(
        select(User.id).where(User.email == email, User.tenant_id == tenant.id)
    ):
        raise HTTPException(409, "email_already_registered")
    if existing and (not get_settings().STAFF_MULTI_CLINIC_ENABLED or account is None):
        raise HTTPException(409, "email_already_registered")
    professional_id = None
    # TASK-124: did THIS invitation create the agenda record (secretarIA `created`)? Cancelling
    # the invitation later switches off only a record that was created for it. None = unknown.
    professional_created: bool | None = None
    if payload.role == "doctor":
        remote = await secretaria_provisioning.create_professional(
            tenant.id,
            name=payload.name,
            specialty=payload.specialty,
            about=None,
            interactive=True,
            **({"defer_followups": True} if defer is not None else {}),
        )
        if not remote or not remote.get("professional_id"):
            raise HTTPException(502, "secretaria_unavailable")
        professional_id = UUID(str(remote["professional_id"]))
        created = remote.get("created")
        professional_created = created if isinstance(created, bool) else None
        if await session.scalar(
            select(User.id).where(
                User.tenant_id == tenant.id,
                User.professional_id == professional_id,
                User.removed_at.is_(None),
            )
        ):
            raise HTTPException(409, "professional_already_linked")
    if account:
        if not get_settings().STAFF_MULTI_CLINIC_ENABLED:
            raise HTTPException(409, "email_already_registered")
        from brain_api.services.staff_invitations import invite_existing

        try:
            credentials_enabled = get_settings().STAFF_ACCOUNT_CREDENTIALS_ENABLED
            if account.requires_password_change and credentials_enabled:
                # TASK-124: an account that never got past its temporary password and has no
                # clinic left (the invitation that created it was cancelled) cannot accept a
                # membership invitation - it has no password of its own yet. Invite it the
                # first-access way, on the same account.
                first_access = await _invite_never_activated_account(
                    session,
                    account,
                    tenant,
                    payload,
                    professional_id,
                    professional_created,
                    url,
                    defer,
                )
                if first_access is not None:
                    return first_access
            return await invite_existing(
                session,
                account,
                tenant,
                payload,
                professional_id,
                url,
                professional_created=professional_created,
                defer=defer,
            )
        except IntegrityError:
            await session.rollback()
            raise HTTPException(409, "email_already_registered") from None
    password = generate_temporary_password()
    password_hash = await _hash(password)
    user = User(
        tenant_id=tenant.id,
        name=payload.name,
        email=email,
        role=payload.role,
        is_manager=payload.is_manager,
        professional_id=professional_id,
        professional_created_by_invite=professional_created,
        password_hash=password_hash,
        requires_password_change=True,
        temporary_password_expires_at=datetime.now(UTC) + timedelta(hours=72),
    )
    session.add(user)
    try:
        await session.flush()
        from brain_api.services.staff_accounts import adopt_new_user

        await adopt_new_user(session, user)
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "email_already_registered") from None
    await session.refresh(user)
    onboarding_sync.invalidate_config_status(tenant.id)
    return await deliver_first_access(session, user, tenant, password, url, defer=defer)


async def set_member_management(
    session: AsyncSession, principal: Principal, user_id: UUID, enabled: bool
) -> TeamMember:
    tenant = await lock_clinic(session, principal)
    user = await target_member(session, tenant.id, user_id)
    if user.role != "doctor":
        raise HTTPException(422, "only_doctor_management_can_change")
    if user.is_owner:
        raise HTTPException(409, "clinic_owner_protected")
    if user.access_revoked_at:
        raise HTTPException(409, "access_revoked")
    if user.is_manager != enabled:
        if not enabled:
            await require_remaining_manager(session, tenant.id, user)
        user.is_manager = enabled
        user.credential_version += 1
        if user.membership_pending or user.invite_delivery_status == "queued":
            # The version moved, so a queued e-mail job (TASK-125) will no longer send: settle the
            # row instead of leaving it "queued" forever; "Reenviar" sends a fresh one.
            user.invite_delivery_status = "not_requested"
        await session.commit()
    return member_out(user)


async def resend_member_first_access(
    session: AsyncSession,
    principal: Principal,
    user_id: UUID,
    *,
    defer: Defer | None = None,
) -> TeamInviteResult:
    """Send the first access again. `defer` as in `invite_team_member` (TASK-125): the new
    password / link is created and committed here, the e-mail leaves after the answer."""
    url = staff_login_url()
    before = await session.scalar(
        select(User).where(User.id == user_id, User.tenant_id == principal.tenant_id)
    )
    locked_account_id = before.account_id if before else None
    if locked_account_id:
        await session.scalar(
            select(StaffAccount)
            .where(StaffAccount.id == locked_account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    tenant = await lock_clinic(session, principal)
    user = await target_member(session, tenant.id, user_id)
    if user.account_id and user.account_id != locked_account_id:
        # Adoption crossed the initial read; restart before writing with account -> user locks.
        await session.commit()
        return await resend_member_first_access(session, principal, user_id, defer=defer)
    if user.access_revoked_at:
        raise HTTPException(409, "first_access_not_pending")
    if user.membership_pending:
        from brain_api.services.staff_invitations import resend_invitation

        await authorize_invitation(session, principal, tenant)
        return await resend_invitation(session, user, tenant, url, defer=defer)
    if user.access_revoked_at or (not user.requires_password_change and not user.invite_token_hash):
        raise HTTPException(409, "first_access_not_pending")
    await authorize_invitation(session, principal, tenant)
    password = generate_temporary_password()
    password_hash = await _hash(password)  # once: the account and the user share it
    if user.account_id:
        account = await session.scalar(
            select(StaffAccount).where(StaffAccount.id == user.account_id).with_for_update()
        )
        if not account or not account.requires_password_change:
            raise HTTPException(409, "first_access_not_pending")
        account.password_hash = password_hash
        account.temporary_password_expires_at = datetime.now(UTC) + timedelta(hours=72)
        account.credential_version += 1
    user.password_hash = password_hash
    user.requires_password_change = True
    user.temporary_password_expires_at = datetime.now(UTC) + timedelta(hours=72)
    user.credential_version += 1
    user.invite_token_hash = None
    user.invite_token_expires_at = None
    user.invite_delivery_status = "not_requested"
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    await session.commit()
    return await deliver_first_access(session, user, tenant, password, url, defer=defer)


async def revoke_member_access(
    session: AsyncSession, principal: Principal, user_id: UUID
) -> TeamMember:
    tenant = await lock_clinic(session, principal)
    user = await target_member(session, tenant.id, user_id)
    await require_remaining_manager(session, tenant.id, user)
    if user.access_revoked_at is None:
        # TASK-124: a revoked doctor must also disappear from what patients can book. That is
        # asked of secretarIA BEFORE anything is written here: if it cannot be done, nothing
        # changes (fail closed) - a doctor who looks revoked but is still bookable is worse.
        plan = agenda_plan(user)
        hidden = False
        if plan.call:
            result = await secretaria_provisioning.set_professional_active(
                tenant.id,
                user.professional_id,
                active=False,
                only_if_unconfigured_invitee=plan.shell_only,
            )
            if result.outcome in (ACTIVE_UNAVAILABLE, ACTIVE_REFUSED):
                raise HTTPException(502, "secretaria_unavailable")
            # Only a record THIS call switched off is ours to switch on again at restore.
            hidden = result.outcome == ACTIVE_OK and result.was_active and not result.is_active
        # An unconsumed legacy invite is an obligation, not an active membership.
        if user.invite_token_hash:
            user.requires_password_change = True
        user.access_revoked_at = datetime.now(UTC)
        user.credential_version += 1
        user.invite_token_hash = None
        user.invite_token_expires_at = None
        if hidden:
            user.professional_hidden_at = user.access_revoked_at
        await session.execute(
            update(RefreshToken)
            .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
            .values(revoked_at=datetime.now(UTC))
        )
        await session.commit()
        if plan.call:
            onboarding_sync.invalidate_config_status(tenant.id)
    return member_out(user)


async def remove_member(session: AsyncSession, principal: Principal, user_id: UUID) -> None:
    """Take a person off THIS clinic's team (TASK-124); also how a pending invitation is cancelled.

    The row stays as a tombstone: who they were, their role and the link to their agenda record
    are kept for the history, while the identity is freed - the e-mail (so the address can be
    invited again), the personal-account link, the credentials, the photo and every pending
    invite or token - and every list, count and lookup of the clinic ignores it. Nothing of the
    person's OTHER clinics is touched: the personal account (password, sessions) is left alone,
    except that a temporary password nobody ever used dies with its only invitation.

    The agenda record goes first, and fails closed: if secretarIA cannot switch it off, nothing
    here changes. Removing someone already removed is a no-op (idempotent)."""
    # Match restore's lock order: personal account, then the clinic, then the row.
    before = await session.scalar(
        select(User).where(User.id == user_id, User.tenant_id == principal.tenant_id)
    )
    account_id = before.account_id if before else None
    account = None
    if account_id:
        account = await session.scalar(
            select(StaffAccount)
            .where(StaffAccount.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    tenant = await lock_clinic(session, principal)
    user = await target_member(session, tenant.id, user_id, include_removed=True)
    if user.account_id != account_id:
        # Adoption crossed the initial read; restart before writing with account -> user locks.
        await session.commit()
        return await remove_member(session, principal, user_id)
    if user.removed_at is not None:
        return None
    if user.is_owner:
        raise HTTPException(409, "clinic_owner_protected")
    if str(user.id) == principal.user_id:
        raise HTTPException(409, "cannot_remove_self")
    await require_remaining_manager(session, tenant.id, user)
    plan = agenda_plan(user)
    result = None
    if plan.call:
        result = await secretaria_provisioning.set_professional_active(
            tenant.id,
            user.professional_id,
            active=False,
            only_if_unconfigured_invitee=plan.shell_only,
        )
        if result.outcome in (ACTIVE_UNAVAILABLE, ACTIVE_REFUSED):
            raise HTTPException(502, "secretaria_unavailable")
    # An old invitation asked secretarIA to switch off only a shell nobody set up; if the record
    # answered "still active" it was somebody's, so the tombstone must not point at it either.
    detach = plan.detach or bool(
        plan.shell_only and result is not None and result.outcome == ACTIVE_OK and result.is_active
    )
    now = datetime.now(UTC)
    old_account_id = user.account_id
    user.removed_at = now
    if user.access_revoked_at is None:
        user.access_revoked_at = now
    user.credential_version += 1
    user.email = removed_email(user.id)
    user.account_id = None
    user.password_hash = "!removed"
    user.avatar_image = None
    user.avatar_mime = None
    user.invite_token_hash = None
    user.invite_token_expires_at = None
    user.reset_token_hash = None
    user.reset_token_expires_at = None
    user.professional_hidden_at = None
    if detach:
        user.professional_id = None
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    # Open AND accepted invitations of this row: the (account, clinic) pair is unique, and the
    # same person must be invitable again.
    invites = StaffMembershipInvite.user_id == user.id
    if old_account_id:
        invites = or_(
            invites,
            and_(
                StaffMembershipInvite.account_id == old_account_id,
                StaffMembershipInvite.tenant_id == tenant.id,
            ),
        )
    await session.execute(delete(StaffMembershipInvite).where(invites))
    if account is not None:
        if account.preferred_user_id == user.id:
            account.preferred_user_id = None
        # A temporary password nobody ever used belonged to this invitation only.
        if (
            account.requires_password_change
            and await session.scalar(
                select(User.id).where(User.account_id == account.id, User.id != user.id).limit(1)
            )
            is None
        ):
            account.password_hash = hash_password(secrets.token_urlsafe(32))
            account.temporary_password_expires_at = now
            account.credential_version += 1
    await session.commit()
    if plan.call:
        onboarding_sync.invalidate_config_status(tenant.id)
    return None


async def restore_member_access(
    session: AsyncSession, principal: Principal, user_id: UUID, expected_version: int
) -> TeamMember:
    """Give the access back, then (TASK-124) show the doctor to patients again if - and only if -
    the revocation was what hid them. The access is back whatever the second step says."""
    member = await _restore_access(session, principal, user_id, expected_version)
    return await reactivate_hidden_professional(session, principal.tenant_id, member)


async def reactivate_hidden_professional(
    session: AsyncSession, tenant_id: UUID, member: TeamMember
) -> TeamMember:
    """Switch the agenda record back on when the revocation switched it off.

    The mark is `professional_hidden_at`. This never undoes the restore: a plan with no seat left
    (`refused`) or a secretarIA out of reach (`unavailable`) is only REPORTED on the member
    (`professional_reactivation`). With `refused` the mark is cleared (asking again would get the
    same answer until the clinic changes plan); with `unavailable` it is kept, so restoring again
    - or any later attempt - tries once more. No mark: nothing to do, and secretarIA is not
    called (a record the clinic had already turned off by choice stays off)."""
    # Only this row is locked: re-read now that the restore committed, so a revoke that slipped in
    # between is seen (and wins), and one that comes next waits for this call to finish.
    user = await session.scalar(
        select(User)
        .where(User.id == member.user_id, User.tenant_id == tenant_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        user is None
        or user.removed_at is not None
        or user.access_revoked_at is not None
        or user.professional_hidden_at is None
        or user.professional_id is None
    ):
        await session.commit()
        return member
    result = await secretaria_provisioning.set_professional_active(
        tenant_id, user.professional_id, active=True
    )
    reactivation = None
    if result.outcome == ACTIVE_UNAVAILABLE:
        reactivation = "unavailable"
    else:
        user.professional_hidden_at = None
        if result.outcome == ACTIVE_REFUSED:
            reactivation = "refused"
    await session.commit()
    if result.outcome != ACTIVE_UNAVAILABLE:
        onboarding_sync.invalidate_config_status(tenant_id)
    return member.model_copy(update={"professional_reactivation": reactivation})


async def _restore_access(
    session: AsyncSession, principal: Principal, user_id: UUID, expected_version: int
) -> TeamMember:
    # Match setup/reset/invitation lock order: account before clinic and membership.
    before = await session.scalar(
        select(User).where(User.id == user_id, User.tenant_id == principal.tenant_id)
    )
    account_id = before.account_id if before else None
    account = None
    if account_id:
        account = await session.scalar(
            select(StaffAccount)
            .where(StaffAccount.id == account_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    tenant = await lock_clinic(session, principal)
    user = await target_member(session, tenant.id, user_id)
    if user.account_id != account_id:
        await session.commit()
        return await _restore_access(session, principal, user_id, expected_version)
    if user.is_owner:
        raise HTTPException(409, "clinic_owner_protected")
    if user.access_revoked_at is None:
        # Retrying the same successful transition must not remove a later grant.
        if user.credential_version not in (expected_version, expected_version + 1):
            raise HTTPException(409, "team_member_changed")
        return member_out(user)
    if user.credential_version != expected_version:
        raise HTTPException(409, "team_member_changed")
    if account_id and (not account or account.disabled_at):
        raise HTTPException(409, "account_unavailable")
    if user.requires_password_change and account and not account.requires_password_change:
        # Never replace a personal password that has already been established.
        raise HTTPException(409, "first_access_not_pending")
    if user.requires_password_change or user.membership_pending:
        await authorize_invitation(session, principal, tenant, creates_pending=True)
    values = {
        "access_revoked_at": None,
        "credential_version": User.credential_version + 1,
        "invite_token_hash": None,
        "invite_token_expires_at": None,
    }
    if user.role == "doctor":
        values["is_manager"] = False
    password = None
    invitation = None
    raw_invitation = None
    url = None
    if user.requires_password_change:
        # Owner decision: restoration also resends the first-access e-mail. Only
        # an unfinished personal credential may get a new temporary password.
        url = staff_login_url()
        password = generate_temporary_password()
        password_hash = hash_password(password)
        expires_at = datetime.now(UTC) + timedelta(hours=72)
        values["password_hash"] = password_hash
        values["temporary_password_expires_at"] = expires_at
        values["invite_delivery_status"] = "not_requested"
    elif user.membership_pending:
        url = staff_login_url()
        invitation = await session.scalar(
            select(StaffMembershipInvite)
            .where(
                StaffMembershipInvite.user_id == user.id,
                StaffMembershipInvite.accepted_at.is_(None),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if invitation is None:
            raise HTTPException(409, "first_access_not_pending")
        raw_invitation = secrets.token_urlsafe(32)
        values["invite_delivery_status"] = "not_requested"
    changed = await session.execute(
        update(User)
        .where(
            User.id == user.id,
            User.tenant_id == tenant.id,
            User.access_revoked_at.is_not(None),
            User.credential_version == expected_version,
        )
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if changed.rowcount != 1:
        raise HTTPException(409, "team_member_changed")
    if password and account:
        account.password_hash = password_hash
        account.temporary_password_expires_at = expires_at
        account.credential_version += 1
    if invitation:
        invitation.membership_version = expected_version + 1
        invitation.token_hash = hash_refresh_token(raw_invitation)
        invitation.expires_at = datetime.now(UTC) + timedelta(hours=72)
        invitation.is_manager = False if user.role == "doctor" else user.is_manager
        invitation.delivery_status = "not_requested"
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None))
        .values(revoked_at=datetime.now(UTC))
    )
    await session.commit()
    await session.refresh(user)
    if password:
        return (await deliver_first_access(session, user, tenant, password, url)).member
    if invitation:
        from brain_api.services.staff_invitations import deliver_invitation

        return (
            await deliver_invitation(session, user, invitation, tenant, raw_invitation, url)
        ).member
    return member_out(user)


async def active_staff_roles(session: AsyncSession, tenant_id: UUID) -> list[str]:
    """Distinct `role`s of the tenant's members who can act now, sorted; never a person.

    "Active" = the team screen's own state (`member_out` == "active": not revoked, no
    pending first access, invite or membership) AND, for a linked personal account, the
    account rule `require_remaining_manager` already applies (not disabled, not waiting
    for its first password). Read live, every call (TASK-052 Task 16: secretarIA asks
    whether the clinic has a working secretary; nothing is cached on either side).
    """
    rows = await session.scalars(
        select(User.role)
        .distinct()
        .outerjoin(StaffAccount, StaffAccount.id == User.account_id)
        .where(*_live_member_conditions(tenant_id))
    )
    return sorted({role for role in rows.all() if role})


def _live_member_conditions(tenant_id: UUID) -> tuple:
    """WHERE clauses of "a member of this clinic who can act now" (needs the outer join on
    `StaffAccount`): not revoked, not removed (TASK-124), no pending first access, invite or
    membership, and a linked personal account neither disabled nor waiting for its first
    password. Shared by `active_staff_roles` and `active_managers` so both read the same rule."""
    return (
        User.tenant_id == tenant_id,
        User.access_revoked_at.is_(None),
        User.removed_at.is_(None),
        User.requires_password_change.is_(False),
        User.membership_pending.is_(False),
        User.invite_token_hash.is_(None),
        or_(
            User.account_id.is_(None),
            StaffAccount.disabled_at.is_(None)
            & StaffAccount.requires_password_change.is_(False),
        ),
    )


async def active_managers(session: AsyncSession, tenant_id: UUID) -> list[User]:
    """The clinic's gestores who can act now (TASK-093: who gets the payment e-mail).

    "Active" = `_live_member_conditions`; "gestor" = `can_manage_team` (a `manager`, or a
    `doctor` who is owner or manager) — never a secretary. Read live, every call.
    """
    rows = await session.scalars(
        select(User)
        .outerjoin(StaffAccount, StaffAccount.id == User.account_id)
        .where(*_live_member_conditions(tenant_id))
    )
    return [user for user in rows.all() if can_manage_team(user)]
