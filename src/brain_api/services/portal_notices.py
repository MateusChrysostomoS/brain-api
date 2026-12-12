"""Notices shown on EVERY screen of a clinic's portals (`GET /notices`, TASK-119).

One list, one place to add to: each provider below looks at the clinic and returns a
notice or None, and `notices_for` runs them in order (most urgent first). A new kind of
urgent warning is a new provider here plus its words in the portals; the screens already
draw whatever this returns.

Today:
- `operator_message`: a message the operator set for everyone
  (`PORTAL_EMERGENCY_NOTICE_TITLE` / `_BODY`), e.g. an outage. Carries its own words.
- `precheck_credits_exhausted`: the clinic used its whole monthly PreCheck quota and holds
  no purchased credit, so no new pre-consultation can start.

A payment that is not in order is NOT here: the portals already read it from
`GET /entitlements` (`payment_state`), and that notice stays theirs.

Read-only, local DB only, and a provider that fails is skipped: a notice never breaks a
screen.
"""

from collections.abc import Awaitable, Callable
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.logging import get_logger
from brain_api.models import Entitlement
from brain_api.schemas.billing import PortalNoticeOut
from brain_api.services import precheck_billing

logger = get_logger(__name__)

CODE_OPERATOR_MESSAGE = "operator_message"
CODE_PRECHECK_CREDITS_EXHAUSTED = "precheck_credits_exhausted"

NoticeProvider = Callable[
    [AsyncSession, Entitlement | None, datetime], Awaitable[PortalNoticeOut | None]
]


async def _operator_message(
    session: AsyncSession, ent: Entitlement | None, now: datetime
) -> PortalNoticeOut | None:
    settings = get_settings()
    title = settings.PORTAL_EMERGENCY_NOTICE_TITLE.strip()
    body = settings.PORTAL_EMERGENCY_NOTICE_BODY.strip()
    if not title and not body:
        return None
    return PortalNoticeOut(
        code=CODE_OPERATOR_MESSAGE, level="urgent", title=title or None, body=body or None
    )


async def _precheck_credits_exhausted(
    session: AsyncSession, ent: Entitlement | None, now: datetime
) -> PortalNoticeOut | None:
    if ent is None:
        return None
    summary = await precheck_billing.usage_summary(session, ent, now)
    if not summary.enforced or summary.remaining > 0:
        return None
    return PortalNoticeOut(
        code=CODE_PRECHECK_CREDITS_EXHAUSTED,
        level="urgent",
        params={"quota": summary.quota, "renews_at": summary.window_end.isoformat()},
    )


#: In display order. Add a provider here to raise a new notice on every screen.
PROVIDERS: tuple[NoticeProvider, ...] = (_operator_message, _precheck_credits_exhausted)


async def notices_for(
    session: AsyncSession, ent: Entitlement | None, now: datetime
) -> list[PortalNoticeOut]:
    found: list[PortalNoticeOut] = []
    for provider in PROVIDERS:
        try:
            notice = await provider(session, ent, now)
        except Exception as exc:  # noqa: BLE001 — a notice never breaks a screen
            logger.warning(
                "portal_notice_failed", provider=provider.__name__, error_type=type(exc).__name__
            )
            continue
        if notice is not None:
            found.append(notice)
    return found
