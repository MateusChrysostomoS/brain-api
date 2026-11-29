"""Resolve agenda access from the acting user's current clinic membership."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.models import User
from brain_api.models.user import ROLE_SECRETARY

AGENDA_SCOPE_CLINIC = "clinic"
AGENDA_SCOPE_OWN = "own"


def agenda_scope_for(role: str) -> str:
    return AGENDA_SCOPE_CLINIC if role == ROLE_SECRETARY else AGENDA_SCOPE_OWN


async def resolve_agenda_scope(session: AsyncSession, tenant_id: UUID, actor: object) -> str:
    try:
        user_id = UUID(str(actor))
    except (ValueError, TypeError, AttributeError):
        return AGENDA_SCOPE_OWN
    user = await session.get(User, user_id)
    if user is None or user.tenant_id != tenant_id:
        return AGENDA_SCOPE_OWN
    return agenda_scope_for(user.role)
