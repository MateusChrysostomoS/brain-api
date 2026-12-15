"""Team e-mail delivery AFTER the HTTP answer left (TASK-125).

A team route hands its `BackgroundTasks.add_task` to `services/team.py` as `defer`. The service
marks the row `queued`, commits, answers, and these jobs then send the e-mail and record the
outcome. They are built so that a late or repeated job can never do harm:

* a job only sends while the invitation it was queued for still stands - same credential version,
  not revoked / removed / cancelled / expired, still `queued` - which is the rule the delivery
  check endpoint (`GET /internal/tenants/{id}/team/{user_id}/delivery`) already applies;
* it only records its result on that same row, version and `queued` state, so a resend or a cancel
  that happened in between always wins;
* it opens its OWN short sessions on the request's database and never holds one while the SMTP
  conversation lasts. The route's session is NOT closed by then - FastAPI closes a dependency only
  after the response and its background tasks - so the services end their transaction (commit,
  nothing left open) before they hand the job over;
* it never raises, and never writes the temporary password, the link or the address anywhere.

Nothing here runs unless a caller passes `defer`: onboarding and restore keep delivering inline.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from brain_api.core import database
from brain_api.core.logging import get_logger
from brain_api.models import StaffMembershipInvite, User
from brain_api.services import mailer

logger = get_logger(__name__)

#: A route's `BackgroundTasks.add_task`: `defer(job, *args, **kwargs)`.
Defer = Callable[..., None]

SessionFactory = async_sessionmaker[AsyncSession]


def session_factory_of(session: AsyncSession) -> SessionFactory:
    """Sessions on the SAME database as `session`.

    A job must not borrow the route's session (it is still open while background tasks run, and it
    is not the job's to commit), so it gets a factory of its own; deriving it from the request's
    session keeps tests and production on whatever database the request used."""
    if session.bind is None:
        return database.async_session_factory
    return async_sessionmaker(session.bind, class_=AsyncSession, expire_on_commit=False)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=UTC)


async def _first_access_stands(factory: SessionFactory, user_id: UUID, version: int) -> bool:
    async with factory() as session:
        user = await session.get(User, user_id, populate_existing=True)
        return bool(
            user is not None
            and user.credential_version == version
            and user.invite_delivery_status == "queued"
            and user.requires_password_change
            and user.access_revoked_at is None
            and user.removed_at is None
            and user.temporary_password_expires_at is not None
            and _aware(user.temporary_password_expires_at) > datetime.now(UTC)
        )


async def _record_first_access(
    factory: SessionFactory, user_id: UUID, version: int, status: str
) -> None:
    async with factory() as session:
        await session.execute(
            update(User)
            .where(
                User.id == user_id,
                User.credential_version == version,
                User.invite_delivery_status == "queued",
            )
            .values(invite_delivery_status=status)
        )
        await session.commit()


async def send_first_access(
    factory: SessionFactory,
    *,
    user_id: UUID,
    version: int,
    to: str,
    variables: dict[str, str],
) -> None:
    """The temporary-password first-access e-mail of a person queued at `version`. Never raises."""
    try:
        if not await _first_access_stands(factory, user_id, version):
            return
        try:
            sent = bool(await mailer.send_email(to, "staff_temporary_password", variables))
        except Exception:
            # A dependency failure must not expose request bodies or the generated password.
            sent = False
        await _record_first_access(factory, user_id, version, "sent" if sent else "failed")
    except Exception as exc:
        logger.warning("team_first_access_job_failed", code=type(exc).__name__)


async def _membership_stands(
    factory: SessionFactory,
    user_id: UUID,
    invitation_id: UUID,
    token_hash: str,
    version: int,
) -> bool:
    async with factory() as session:
        user = await session.get(User, user_id, populate_existing=True)
        invitation = await session.get(StaffMembershipInvite, invitation_id, populate_existing=True)
        return bool(
            user is not None
            and invitation is not None
            and user.credential_version == version
            and user.invite_delivery_status == "queued"
            and user.membership_pending
            and user.access_revoked_at is None
            and user.removed_at is None
            and invitation.token_hash == token_hash
            and invitation.membership_version == version
            and invitation.accepted_at is None
            and _aware(invitation.expires_at) > datetime.now(UTC)
        )


async def _record_membership(
    factory: SessionFactory,
    user_id: UUID,
    invitation_id: UUID,
    token_hash: str,
    version: int,
    status: str,
) -> None:
    async with factory() as session:
        await session.execute(
            update(User)
            .where(
                User.id == user_id,
                User.credential_version == version,
                User.membership_pending.is_(True),
                User.invite_delivery_status == "queued",
            )
            .values(invite_delivery_status=status)
        )
        await session.execute(
            update(StaffMembershipInvite)
            .where(
                StaffMembershipInvite.id == invitation_id,
                StaffMembershipInvite.token_hash == token_hash,
                StaffMembershipInvite.delivery_status == "queued",
            )
            .values(delivery_status=status)
        )
        await session.commit()


async def send_membership_invite(
    factory: SessionFactory,
    *,
    user_id: UUID,
    invitation_id: UUID,
    token_hash: str,
    version: int,
    to: str,
    variables: dict[str, str],
) -> None:
    """The invitation e-mail of a person who already has an account, queued at `version`
    with the invitation holding `token_hash`. Never raises."""
    try:
        if not await _membership_stands(factory, user_id, invitation_id, token_hash, version):
            return
        try:
            sent = bool(await mailer.send_email(to, "staff_membership_invite", variables))
        except Exception:
            sent = False
        await _record_membership(
            factory, user_id, invitation_id, token_hash, version, "sent" if sent else "failed"
        )
    except Exception as exc:
        logger.warning("team_membership_invite_job_failed", code=type(exc).__name__)
