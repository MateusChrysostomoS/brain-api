"""Database-backed budgets shared by every worker."""

import hmac
from datetime import UTC, datetime, timedelta
from secrets import randbelow

from fastapi import HTTPException
from sqlalchemy import case, delete, or_
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.models.staff_account import StaffRateBucket

LOGIN_ATTEMPTS = 10
LOGIN_WINDOW = timedelta(minutes=5)
INVITE_TENANT_LIMIT = 40
INVITE_ACTOR_LIMIT = 20
INVITE_WINDOW = timedelta(days=1)


async def consume(
    session: AsyncSession, key: str, *, limit: int, window: timedelta
) -> bool:
    """Spend one unit atomically. The caller commits with its own transaction."""
    now = datetime.now(UTC)
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    expires = now + window
    expired = StaffRateBucket.expires_at <= now
    statement = insert(StaffRateBucket).values(key=key, hits=1, expires_at=expires)
    result = await session.execute(
        statement.on_conflict_do_update(
            index_elements=[StaffRateBucket.key],
            set_={
                "hits": case((expired, 1), else_=StaffRateBucket.hits + 1),
                "expires_at": case((expired, expires), else_=StaffRateBucket.expires_at),
            },
            where=or_(expired, StaffRateBucket.hits < limit),
        )
    )
    return result.rowcount == 1


async def check_login_budget(session: AsyncSession, email: str) -> None:
    normalized = email.strip().lower()
    fingerprint = hmac.digest(
        get_settings().SECRET_KEY.encode(), f"staff-login:{normalized}".encode(), "sha256"
    ).hex()
    # Expired buckets have no security value. Sampling keeps cleanup off most login
    # requests while still removing one-off keys under sustained traffic.
    if randbelow(128) == 0:
        await session.execute(
            delete(StaffRateBucket).where(
                StaffRateBucket.key.like("login:%"),
                StaffRateBucket.expires_at <= datetime.now(UTC),
            )
        )
    allowed = await consume(
        session, f"login:{fingerprint}", limit=LOGIN_ATTEMPTS, window=LOGIN_WINDOW
    )
    # Charge before bcrypt and persist failed sign-ins independently of their response.
    await session.commit()
    if not allowed:
        raise HTTPException(
            429, "Too many attempts. Try again later.",
            headers={"Retry-After": str(int(LOGIN_WINDOW.total_seconds()))},
        )
