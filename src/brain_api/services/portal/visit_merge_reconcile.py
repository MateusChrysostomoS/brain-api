"""Re-send the EARLY visit-merge request for visits that may never have got it (TASK-107, M-08).

When a visit's code is verified, brain-api asks secretarIA, once and in the background, to fold
the visit's conversation into the account's (`message_switchboard.merge_visit_early`, up to 3
tries). That request is the only durable record secretarIA has that a merge is wanted: if all
three tries fail (secretarIA down, its queue unavailable) and the browser is closed, nothing
asks again — the visit would stay verified for good, with its conversation orphaned.

This is the net under that: a periodic pass (`patient_access.otp_expiry_loop`, hourly — the
always-on maintenance loop; the retention loop is opt-in and cannot carry a safety net) that
asks again for every visit that is

  * verified and replaced by another identity (`superseded_by`, different from the visit's own),
  * NOT yet switched (`revoked_at` is NULL — `POST /pending/complete` revokes it, and the
    complete sends its own request), and
  * not expired (an expired visit's cookie is dead and nobody is waiting on it),

and was verified at least `_MIN_AGE` ago, so the normal request, still in flight or in its
retries, is not doubled. The request is idempotent on secretarIA's side (one row per clinic and
visit). Oldest first and bounded, so a backlog cannot turn one pass into a flood; a pass stops
after a few failures in a row instead of hammering a secretarIA that is down.

The log is counts only: never a handle, never an address.
"""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from brain_api.core.logging import get_logger
from brain_api.models.patient_access import MessagePendingSession
from brain_api.services import message_switchboard

logger = get_logger(__name__)

# Visits asked per pass.
_BATCH_SIZE = 50
# A visit verified more recently than this is left to the request already on its way.
_MIN_AGE = timedelta(minutes=5)
# A pass stops after this many failed requests in a row.
_MAX_CONSECUTIVE_FAILURES = 3


async def reconcile_early_merge_requests(
    session_factory: async_sessionmaker[AsyncSession], *, now: datetime | None = None
) -> int:
    """One bounded pass. Returns how many requests secretarIA accepted. Never raises."""
    current = now or datetime.now(UTC)
    try:
        async with session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        MessagePendingSession.tenant_id,
                        MessagePendingSession.patient_id,
                        MessagePendingSession.superseded_by,
                    )
                    .where(
                        MessagePendingSession.verified_at.is_not(None),
                        MessagePendingSession.verified_at < current - _MIN_AGE,
                        MessagePendingSession.superseded_by.is_not(None),
                        MessagePendingSession.superseded_by != MessagePendingSession.patient_id,
                        MessagePendingSession.revoked_at.is_(None),
                        MessagePendingSession.expires_at > current,
                    )
                    .order_by(MessagePendingSession.verified_at)
                    .limit(_BATCH_SIZE)
                )
            ).all()
    except Exception as exc:  # noqa: BLE001 - a transient DB failure retries next pass
        logger.warning("visit_merge_reconcile_failed", error_type=type(exc).__name__)
        return 0

    accepted = failed = 0
    failures_in_a_row = 0
    for tenant_id, visit_id, into_id in rows:
        result = await message_switchboard.merge_visit(
            tenant_id=tenant_id, visit_ref=str(visit_id), into_ref=str(into_id), early=True
        )
        if result == message_switchboard.MERGE_QUEUED:
            accepted += 1
            failures_in_a_row = 0
            continue
        failed += 1
        failures_in_a_row += 1
        if (
            result == message_switchboard.MERGE_UNCONFIGURED
            or failures_in_a_row >= _MAX_CONSECUTIVE_FAILURES
        ):
            break
    logger.info(
        "visit_merge_reconcile_round",
        candidates=len(rows),
        accepted=accepted,
        failed=failed,
    )
    return accepted
