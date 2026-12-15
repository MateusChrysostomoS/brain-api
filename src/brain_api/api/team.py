"""Managers administer only the clinic resolved from their live session."""

from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.api.deps import Principal, require_team_manager, require_team_reader
from brain_api.core.database import get_session
from brain_api.models import User
from brain_api.models.user import ROLE_SECRETARY
from brain_api.schemas.team import (
    TeamInviteInput,
    TeamInviteResult,
    TeamManagementInput,
    TeamMember,
    TeamRestoreInput,
)
from brain_api.services import team

router = APIRouter(prefix="/doctor/team", tags=["team"])


@router.get("", response_model=list[TeamMember])
async def list_team(
    principal: Principal = Depends(require_team_reader),
    session: AsyncSession = Depends(get_session),
):
    rows = await session.scalars(
        select(User)
        .where(User.tenant_id == principal.tenant_id, User.removed_at.is_(None))
        .order_by(User.created_at, User.id)
    )
    reveal = principal.role != ROLE_SECRETARY
    return [team.member_out(user, reveal_contact=reveal) for user in rows]


@router.post("/invites", response_model=TeamInviteResult, status_code=201)
async def invite(
    payload: TeamInviteInput,
    background: BackgroundTasks,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
):
    """Creates the person and answers; the e-mail leaves right after the answer (TASK-125), so
    `delivery_status` is `queued` here and `sent` / `failed` on the next read of the team."""
    return await team.invite_team_member(session, principal, payload, defer=background.add_task)


@router.patch("/{user_id}/management", response_model=TeamMember)
async def management(
    user_id: UUID,
    payload: TeamManagementInput,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
):
    return await team.set_member_management(session, principal, user_id, payload.is_manager)


@router.post("/{user_id}/first-access/resend", response_model=TeamInviteResult)
async def resend(
    user_id: UUID,
    background: BackgroundTasks,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
):
    """Same as the invite: the new access is created before the answer, the e-mail after it."""
    return await team.resend_member_first_access(
        session, principal, user_id, defer=background.add_task
    )


@router.post("/{user_id}/revoke", response_model=TeamMember)
async def revoke(
    user_id: UUID,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
):
    return await team.revoke_member_access(session, principal, user_id)


@router.post("/{user_id}/restore", response_model=TeamMember)
async def restore(
    user_id: UUID,
    payload: TeamRestoreInput,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
):
    return await team.restore_member_access(session, principal, user_id, payload.expected_version)


@router.delete(
    "/{user_id}",
    status_code=204,
    responses={
        404: {"description": "Not a member of this clinic."},
        409: {
            "description": "clinic_owner_protected, cannot_remove_self or last_manager_protected."
        },
        502: {"description": "secretaria_unavailable: nothing changed."},
    },
)
async def remove(
    user_id: UUID,
    principal: Principal = Depends(require_team_manager),
    session: AsyncSession = Depends(get_session),
) -> Response:
    """Remove a person from the clinic - or cancel an invitation they never answered."""
    await team.remove_member(session, principal, user_id)
    return Response(status_code=204)
