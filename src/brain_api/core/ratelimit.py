"""In-process sliding-window rate limiter (CONTRACTS.md §5).

Deliberately trivial and per-process — NO Redis. Best-effort and FAIL-OPEN: it must
never raise and never 500 the request; any internal error allows the request through
(availability over strictness, since there is no shared limiter backend in play).
State resets on restart, which is fine for anti-spam / credential-stuffing blunting.

One `SlidingWindowLimiter` instance per protected surface (demo capture, auth) so their
buckets never interfere.
"""

import hashlib
import ipaddress
import threading
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from uuid import uuid4

from fastapi import Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.logging import get_logger

logger = get_logger(__name__)

_WINDOW_SECONDS = 60.0
_MAX_KEYS = 8_192


@lru_cache(maxsize=8)
def _trusted_networks(raw: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    nets = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            network = ipaddress.ip_network(part, strict=False)
            if network.prefixlen == 0:
                raise ValueError("A trusted proxy network must be restricted")
            nets.append(network)
        except ValueError:
            logger.warning("trusted_proxy_cidr_invalid")
    return tuple(nets)


def _is_trusted(value: str, nets: tuple) -> bool:
    try:
        addr = ipaddress.ip_address(value)
    except ValueError:
        return False  # not an IP (a test client's "testclient", garbage): never a proxy
    return any(addr in net for net in nets)


def _forwarded_client_ip(request: Request) -> str:
    """The client IP for a per-IP limiter key — one a client CANNOT choose (TASK-098, S2-02).

    `X-Forwarded-For` is read only when the direct TCP peer is a trusted proxy
    (`TRUSTED_PROXY_CIDRS`), and then from the RIGHT: each proxy APPENDS the address it saw,
    so the right end is what our own proxies wrote and the left end is whatever the client
    sent. The answer is the first hop, walking leftwards, that is not a trusted proxy. With
    no trusted networks configured the TCP peer itself is the answer. Reading the FIRST item
    (the previous rule) let any client mint a fresh bucket per request.
    """
    peer = request.client.host if request.client else "unknown"
    nets = _trusted_networks(get_settings().TRUSTED_PROXY_CIDRS)
    if not nets or not _is_trusted(peer, nets):
        return peer
    forwarded = request.headers.get("x-forwarded-for")
    hops = [h.strip() for h in forwarded.split(",")] if forwarded else []
    candidate = peer
    for hop in reversed(hops):
        if not hop:
            continue
        candidate = hop
        if not _is_trusted(hop, nets):
            return hop
    # Every hop was one of ours (an internal caller): the left-most one we saw.
    return candidate


def client_ip(request: Request) -> str:
    """Use the normalized peer address or the first untrusted hop."""
    try:
        addr = ipaddress.ip_address(_forwarded_client_ip(request))
    except ValueError:
        return "unknown"
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.ip_network((addr, 64), strict=False))
    return str(addr)


class SlidingWindowLimiter:
    """Per-key (client IP) sliding 60s window. `limit_getter` is read per call so a
    settings change (or a test monkeypatch) applies without rebuilding the limiter;
    a non-positive limit disables throttling."""

    def __init__(self, name: str, limit_getter: Callable[[], int]) -> None:
        self._name = name
        self._limit_getter = limit_getter
        # key -> monotonic timestamps of recent allowed hits within the window.
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        # FastAPI may serve requests on threads; guard the shared dict.
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        """True if `key` is under the limit (and records the hit), else False.

        FAIL-OPEN by contract: any unexpected error returns True (allow) rather than
        raising — the limiter must never break the request path.
        """
        try:
            limit = self._limit_getter()
            if limit <= 0:
                return True

            with self._lock:
                now = time.monotonic()
                cutoff = now - _WINDOW_SECONDS
                # Last allowed hit is ordered, so only expired keys at the front
                # need scanning. Denied requests cannot pin a bucket or evict others.
                while self._hits:
                    oldest = next(iter(self._hits.values()))
                    if oldest[-1] > cutoff:
                        break
                    self._hits.popitem(last=False)
                bucket = self._hits.get(key)
                if bucket is None:
                    if len(self._hits) >= _MAX_KEYS:
                        return False
                    self._hits[key] = deque([now])
                    return True
                while bucket and bucket[0] <= cutoff:
                    bucket.popleft()
                if len(bucket) >= limit:
                    return False
                bucket.append(now)
                self._hits.move_to_end(key)
                return True
        except Exception:  # noqa: BLE001 - fail-open: never break the request path.
            logger.warning("rate_limit_failopen", limiter=self._name)
            return True


# --- Persisted ceilings (TASK-098) --------------------------------------------------------

_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)


def _as_utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


class PersistentWindowLimiter:
    """A per-key ceiling over the last hour AND the last day, stored in the database.

    Unlike `SlidingWindowLimiter` this one is NOT fail-open and NOT per process: it bounds
    guesses at a credential, so a restart or a second worker must not hand out a fresh
    budget. Keys are stored only as SHA-256 (they are e-mail addresses).

    `spend` is race-safe the conservative way: the event is INSERTED and committed first,
    then counted; a spend that finds the window over the ceiling deletes its own row and
    answers False. N concurrent spenders all see each other, so they can only be refused
    together, never let through together. A refused spend leaves no row, so hammering a full
    window does not extend it.

    `limits_getter` returns `(per_hour, per_day)`, read per call (settings/monkeypatch).
    A non-positive value disables that window.
    """

    def __init__(self, scope: str, limits_getter: Callable[[], tuple[int, int]]) -> None:
        self._scope = scope
        self._limits_getter = limits_getter

    @staticmethod
    def _hash(key: str) -> str:
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    async def _recent(self, session: AsyncSession, key_hash: str, now: datetime) -> list[datetime]:
        """Stamps of this key's rows inside the day, pruning the older ones."""
        from brain_api.models.security_rate_event import SecurityRateEvent

        rows = (
            await session.execute(
                select(SecurityRateEvent.id, SecurityRateEvent.created_at).where(
                    SecurityRateEvent.scope == self._scope,
                    SecurityRateEvent.key_hash == key_hash,
                )
            )
        ).all()
        cutoff = now - _DAY
        stale = [r.id for r in rows if _as_utc(r.created_at) <= cutoff]
        if stale:
            await session.execute(delete(SecurityRateEvent).where(SecurityRateEvent.id.in_(stale)))
        return [_as_utc(r.created_at) for r in rows if _as_utc(r.created_at) > cutoff]

    def _over(self, stamps: list[datetime], now: datetime, *, strict: bool) -> bool:
        per_hour, per_day = self._limits_getter()
        in_hour = sum(1 for t in stamps if t > now - _HOUR)
        in_day = len(stamps)

        def full(count: int, limit: int) -> bool:
            if limit <= 0:
                return False
            return count > limit if strict else count >= limit

        return full(in_hour, per_hour) or full(in_day, per_day)

    async def is_blocked(self, session: AsyncSession, key: str) -> bool:
        """True while either window is already full. Writes nothing but the prune."""
        now = datetime.now(UTC)
        stamps = await self._recent(session, self._hash(key), now)
        await session.commit()
        return self._over(stamps, now, strict=False)

    async def spend(self, session: AsyncSession, key: str) -> bool:
        """Record one event; False (and nothing recorded) when it would exceed a ceiling."""
        from brain_api.models.security_rate_event import SecurityRateEvent

        now = datetime.now(UTC)
        key_hash = self._hash(key)
        event_id = uuid4()
        session.add(
            SecurityRateEvent(id=event_id, scope=self._scope, key_hash=key_hash, created_at=now)
        )
        await session.commit()
        stamps = await self._recent(session, key_hash, now)
        if self._over(stamps, now, strict=True):
            await session.execute(delete(SecurityRateEvent).where(SecurityRateEvent.id == event_id))
            await session.commit()
            logger.info("persistent_rate_limit_hit", limiter=self._scope)
            return False
        await session.commit()
        return True

    async def record(self, session: AsyncSession, key: str) -> None:
        """Record one event unconditionally (a failure that already happened)."""
        from brain_api.models.security_rate_event import SecurityRateEvent

        now = datetime.now(UTC)
        key_hash = self._hash(key)
        await self._recent(session, key_hash, now)
        session.add(
            SecurityRateEvent(id=uuid4(), scope=self._scope, key_hash=key_hash, created_at=now)
        )
        await session.commit()

    async def clear(self, session: AsyncSession, key: str) -> None:
        """Forget every event of this key in this scope (a success resets the failures)."""
        from brain_api.models.security_rate_event import SecurityRateEvent

        await session.execute(
            delete(SecurityRateEvent).where(
                SecurityRateEvent.scope == self._scope,
                SecurityRateEvent.key_hash == self._hash(key),
            )
        )
        await session.commit()
