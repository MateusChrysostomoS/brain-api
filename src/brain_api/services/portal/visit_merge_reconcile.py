"""Merge requests about a verified visit: record secretarIA's ack, re-send until it has one.

Two requests tell secretarIA to fold a visit's conversation into the account's, and each is
the only durable record it has that a merge is wanted (TASK-107):

  * the EARLY one, sent when the code is verified (`browser_completed: false`), so the merge
    does not depend on the tab staying open;
  * the one that follows `POST /pending/complete` (the LEGACY body, no `browser_completed`),
    which tells it the browser already switched.

Both are tried up to 3 times by the background task that sends them
(`message_switchboard.merge_visit_early` / `merge_visit_switched`), and `send_and_record`
stamps `merge_early_acked_at` / `merge_switched_acked_at` when secretarIA answers 202. The
complete revokes the visit BEFORE its request goes out, so a request lost there cannot be
recovered from the browser (H-12): that is what the hourly pass below is for
(`patient_access.otp_expiry_loop`, the always-on maintenance loop; the retention loop is opt-in
and cannot carry a safety net). It selects verified visits replaced by another identity
(`superseded_by`), verified in the last 48 h, that still lack an ack:

  (a) NOT yet switched (`revoked_at` NULL), unexpired and verified at least `_MIN_AGE` ago (the
      normal request may still be in flight), without `merge_early_acked_at` -> the early body;
  (b) already switched by the complete (`completed_at`, which a logout's revocation does NOT
      set), switched at least `_MIN_AGE` ago, without `merge_switched_acked_at` -> the legacy
      body. It does not depend on the visit being unexpired: the browser is already gone.

A visit that was accepted leaves the selection (M-15). The request is idempotent on secretarIA's
side (one row per clinic and visit).

A pass gives each candidate ONE try (the pass itself is the retry, an hour later) and walks ALL
the eligible ones, oldest first, in keyset pages of `_PAGE_SIZE` up to `_MAX_PER_PASS`, so a
few visits that always fail (M-21) cannot hold the healthy ones behind them: failures are not
remembered, the cursor just moves on. It stops early only after `_MAX_CONSECUTIVE_FAILURES`
failures IN A ROW (secretarIA is down) or an unset mesh. A 404/405/422 (an old secretarIA)
shows secretarIA is reachable: it is not a failure and breaks the run -- but it stays
unacknowledged, so those visits are tried again each pass until they leave the 48 h window.

The log is counts only: never a handle, never an address.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from brain_api.core.logging import get_logger
from brain_api.models.patient_access import MessagePendingSession
from brain_api.services import message_switchboard

logger = get_logger(__name__)

# Rows read per query (a keyset page), and the safety cap of visits tried in one pass.
_PAGE_SIZE = 50
_MAX_PER_PASS = 500
# A request younger than this is left to the one already on its way (and its retries).
_MIN_AGE = timedelta(minutes=5)
# Visits verified longer ago than this are let go.
_WINDOW = timedelta(hours=48)
# A pass stops after this many failed requests IN A ROW (secretarIA is down).
_MAX_CONSECUTIVE_FAILURES = 10


def factory_of(session: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """A session factory on the same engine as a request's session.

    A background task runs AFTER the response, when the request's session is closed, so it
    needs its own to record the ack.
    """
    return async_sessionmaker(bind=session.bind, class_=AsyncSession, expire_on_commit=False)


async def _stamp(
    session_factory: async_sessionmaker[AsyncSession], pending_id: UUID, early: bool
) -> None:
    column = (
        MessagePendingSession.merge_early_acked_at
        if early
        else MessagePendingSession.merge_switched_acked_at
    )
    async with session_factory() as session:
        await session.execute(
            update(MessagePendingSession)
            .where(MessagePendingSession.id == pending_id, column.is_(None))
            .values({column.key: datetime.now(UTC)})
            .execution_options(synchronize_session=False)
        )
        await session.commit()


async def _record(
    session_factory: async_sessionmaker[AsyncSession], pending_id: UUID, early: bool
) -> None:
    try:
        await _stamp(session_factory, pending_id, early)
    except Exception as exc:  # noqa: BLE001 - the request WAS accepted; the pass just re-sends it
        logger.warning("visit_merge_ack_not_recorded", early=early, error_type=type(exc).__name__)


async def send_and_record(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    pending_id: UUID,
    tenant_id: UUID,
    visit_ref: str,
    into_ref: str,
    early: bool,
) -> str:
    """Send one request (3 tries) and record secretarIA's 202. A background task: never raises."""
    send = (
        message_switchboard.merge_visit_early if early else message_switchboard.merge_visit_switched
    )
    result = await send(tenant_id=tenant_id, visit_ref=visit_ref, into_ref=into_ref)
    if result == message_switchboard.MERGE_QUEUED:
        await _record(session_factory, pending_id, early)
    return result


def _unacknowledged(now: datetime):
    """The rows that still lack an ack: (a) waiting early ones, (b) already switched ones."""
    verified = [
        MessagePendingSession.verified_at.is_not(None),
        MessagePendingSession.verified_at > now - _WINDOW,
        MessagePendingSession.superseded_by.is_not(None),
        MessagePendingSession.superseded_by != MessagePendingSession.patient_id,
    ]
    waiting = and_(
        MessagePendingSession.revoked_at.is_(None),
        MessagePendingSession.merge_early_acked_at.is_(None),
        MessagePendingSession.verified_at < now - _MIN_AGE,
        MessagePendingSession.expires_at > now,
    )
    switched = and_(
        MessagePendingSession.completed_at.is_not(None),
        MessagePendingSession.merge_switched_acked_at.is_(None),
        MessagePendingSession.completed_at < now - _MIN_AGE,
    )
    return and_(*verified, or_(waiting, switched))


async def _next_page(
    session_factory: async_sessionmaker[AsyncSession],
    now: datetime,
    after: tuple[datetime, UUID] | None,
    limit: int,
):
    """The next `limit` unacknowledged visits after the keyset cursor `(verified_at, id)`."""
    query = select(
        MessagePendingSession.id,
        MessagePendingSession.tenant_id,
        MessagePendingSession.patient_id,
        MessagePendingSession.superseded_by,
        MessagePendingSession.completed_at.is_not(None),
        MessagePendingSession.verified_at,
    ).where(_unacknowledged(now))
    if after is not None:
        verified_at, row_id = after
        query = query.where(
            or_(
                MessagePendingSession.verified_at > verified_at,
                and_(
                    MessagePendingSession.verified_at == verified_at,
                    MessagePendingSession.id > row_id,
                ),
            )
        )
    async with session_factory() as session:
        return (
            await session.execute(
                query.order_by(MessagePendingSession.verified_at, MessagePendingSession.id).limit(
                    limit
                )
            )
        ).all()


async def reconcile_merge_requests(
    session_factory: async_sessionmaker[AsyncSession], *, now: datetime | None = None
) -> int:
    """One pass over every eligible visit. Returns how many requests secretarIA accepted.

    One try per candidate, all of them (keyset pages, at most `_MAX_PER_PASS`), oldest first;
    it ends early only on `_MAX_CONSECUTIVE_FAILURES` failures in a row or an unset mesh.
    Never raises.
    """
    current = now or datetime.now(UTC)
    accepted = failed = refused = tried = 0
    failures_in_a_row = 0
    after: tuple[datetime, UUID] | None = None
    stop = False
    while not stop and tried < _MAX_PER_PASS:
        try:
            rows = await _next_page(
                session_factory, current, after, min(_PAGE_SIZE, _MAX_PER_PASS - tried)
            )
        except Exception as exc:  # noqa: BLE001 - a transient DB failure retries next pass
            logger.warning("visit_merge_reconcile_failed", error_type=type(exc).__name__)
            break
        if not rows:
            break
        for pending_id, tenant_id, visit_id, into_id, switched, verified_at in rows:
            after = (verified_at, pending_id)
            tried += 1
            # One try per visit here: the next pass, an hour later, is the retry.
            result = await message_switchboard.merge_visit(
                tenant_id=tenant_id,
                visit_ref=str(visit_id),
                into_ref=str(into_id),
                early=not switched,
            )
            if result == message_switchboard.MERGE_QUEUED:
                accepted += 1
                failures_in_a_row = 0
                await _record(session_factory, pending_id, early=not switched)
            elif result == message_switchboard.MERGE_REFUSED:
                refused += 1  # secretarIA answered: it is reachable, just not for this route
                failures_in_a_row = 0
            else:
                failed += 1
                failures_in_a_row += 1
                if (
                    result == message_switchboard.MERGE_UNCONFIGURED
                    or failures_in_a_row >= _MAX_CONSECUTIVE_FAILURES
                ):
                    stop = True
                    break
        if len(rows) < _PAGE_SIZE:
            break
    logger.info(
        "visit_merge_reconcile_round",
        candidates=tried,
        accepted=accepted,
        failed=failed,
        refused=refused,
    )
    return accepted
