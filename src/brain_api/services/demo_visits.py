"""History of who used the public demo (TASK-126): record, list, delete.

No tenant, no entitlement, no Stripe, no e-mail. The limiter is its own instance (one per
protected surface, core/ratelimit.py) and fails open: the demo must work without this history.
"""

from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.ratelimit import SlidingWindowLimiter
from brain_api.models import DemoVisit
from brain_api.schemas.demo_visit import DemoVisitIn

_STAGES = ("configuring", "conversation", "complete")

_limiter = SlidingWindowLimiter("demo_visits", lambda: get_settings().DEMO_VISIT_RATE_LIMIT_PER_MIN)


def check_rate_limit(client_ip: str) -> bool:
    return _limiter.allow(client_ip)


def _advance(row: DemoVisit, payload: DemoVisitIn) -> None:
    """Progress only moves forward; the names stay as first typed."""
    if _STAGES.index(payload.stage) > _STAGES.index(row.stage):
        row.stage = payload.stage
    row.clicked_buy = row.clicked_buy or payload.clicked_buy
    row.last_seen_at = datetime.now(UTC)


async def record_visit(session: AsyncSession, payload: DemoVisitIn) -> None:
    """Create the row of this run, or move it forward."""
    row = await session.get(DemoVisit, payload.visit_id)
    if row is None:
        session.add(
            DemoVisit(
                id=payload.visit_id,
                clinic_name=payload.clinic_name,
                visitor_name=payload.visitor_name,
                stage=payload.stage,
                clicked_buy=payload.clicked_buy,
            )
        )
        try:
            await session.commit()
            return
        except IntegrityError:
            # Two calls of the same run raced: the other one created the row.
            await session.rollback()
            row = await session.get(DemoVisit, payload.visit_id)
            if row is None:  # pragma: no cover - deleted between the two statements
                return
    _advance(row, payload)
    await session.commit()


async def list_visits(session: AsyncSession, skip: int, limit: int) -> tuple[list[DemoVisit], int]:
    """One page, most recent activity first, plus the total."""
    total = await session.scalar(select(func.count()).select_from(DemoVisit)) or 0
    rows = await session.scalars(
        select(DemoVisit)
        .order_by(DemoVisit.last_seen_at.desc(), DemoVisit.id)
        .offset(skip)
        .limit(limit)
    )
    return list(rows), total


async def delete_visit(session: AsyncSession, visit_id: UUID) -> None:
    row = await session.get(DemoVisit, visit_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "demo_visit_not_found")
    await session.delete(row)
    await session.commit()
