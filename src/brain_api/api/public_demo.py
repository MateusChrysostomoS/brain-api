"""Public history of the secretarIA demo (TASK-126, CONTRACTS.md 4.3).

ONE unauthenticated route, `POST /public/demo-visits`, called by the Portal's `/demo` when a run
starts, moves forward or presses "Quero a minha secretarIA". It stores who used the demo and how
far they got - never what they configured. It always answers an empty 204, so it tells the caller
nothing about any row, and the names are never logged.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.core.database import get_session
from brain_api.core.logging import get_logger
from brain_api.core.ratelimit import client_ip
from brain_api.schemas.demo_visit import DemoVisitIn
from brain_api.services import demo_visits

logger = get_logger(__name__)

router = APIRouter()


@router.post(
    "/public/demo-visits",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Record who used the public demo",
    responses={429: {"description": "Rate limited (basic per-IP anti-spam)."}},
)
async def record_demo_visit(
    request: Request,
    payload: DemoVisitIn,
    session: AsyncSession = Depends(get_session),
) -> Response:
    if payload.website and payload.website.strip():
        logger.info("demo_visit_honeypot_dropped")
        return Response(status_code=status.HTTP_204_NO_CONTENT)
    if not demo_visits.check_rate_limit(client_ip(request)):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Muitas solicitações. Tente novamente em instantes.",
        )
    await demo_visits.record_visit(session, payload)
    logger.info("demo_visit_recorded", stage=payload.stage, clicked_buy=payload.clicked_buy)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
