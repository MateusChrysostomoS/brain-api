"""Short-lived storage for an unverified Portal inbox address."""

import hmac
import json
from base64 import urlsafe_b64encode
from datetime import UTC, datetime
from functools import lru_cache
from uuid import UUID

from cryptography.fernet import Fernet, InvalidToken
from redis.asyncio import Redis
from redis.exceptions import RedisError

from brain_api.config import get_settings
from brain_api.core.logging import get_logger
from brain_api.models.patient_access import MessagePendingSession

logger = get_logger(__name__)


class EmailStoreUnavailable(Exception):
    """The transient store could not be used. Never carries Redis diagnostics or input."""


def _digest(purpose: str, value: str = "") -> bytes:
    return hmac.digest(get_settings().SECRET_KEY.encode(), f"{purpose}:{value}".encode(), "sha256")


def fingerprint(address: str) -> str:
    return _digest("pending-portal-email-v1", address).hex()


def otp_address_key(address: str) -> str:
    # A colon with a hex digest cannot be confused with an existing inbox address.
    return "v1:" + _digest("portal-otp-address-v1", address).hex()


@lru_cache(maxsize=1)
def _pool(url: str) -> Redis:
    return Redis.from_url(url, socket_connect_timeout=2, socket_timeout=2)


def _redis() -> Redis:
    url = get_settings().PATIENT_PENDING_EMAIL_REDIS_URL.get_secret_value()
    if not url:
        raise EmailStoreUnavailable
    try:
        return _pool(url)
    except ValueError:
        raise EmailStoreUnavailable from None


async def close() -> None:
    url = get_settings().PATIENT_PENDING_EMAIL_REDIS_URL.get_secret_value()
    if url and _pool.cache_info().currsize:
        try:
            await _pool(url).aclose()
        finally:
            _pool.cache_clear()


def _cache_key(pending: MessagePendingSession, email_fingerprint: str) -> str:
    return f"portal:pending-email:{pending.tenant_id}:{pending.id}:{email_fingerprint}"


def _storage_cipher(pending: MessagePendingSession) -> Fernet:
    context = f"{pending.tenant_id}:{pending.id}"
    return Fernet(urlsafe_b64encode(_digest("portal-pending-redis-fernet-v1", context)))


async def record(pending: MessagePendingSession, address: str, email_fingerprint: str) -> None:
    ends = pending.expires_at
    if ends.tzinfo is None:
        ends = ends.replace(tzinfo=UTC)
    remaining = (ends - datetime.now(UTC)).total_seconds()
    seconds = min(get_settings().PATIENT_PENDING_EMAIL_TTL_SECONDS, max(1, int(remaining)))
    try:
        await _redis().set(
            _cache_key(pending, email_fingerprint),
            _storage_cipher(pending).encrypt(address.encode()),
            ex=seconds,
        )
    except RedisError as exc:
        logger.warning("pending_address_store_failed", error_type=type(exc).__name__)
        raise EmailStoreUnavailable from None


async def read(pending: MessagePendingSession) -> str | None:
    email_fingerprint = pending.email_fingerprint
    if email_fingerprint is None:
        return pending.email  # a still-live visit that predated this storage
    try:
        token = await _redis().get(_cache_key(pending, email_fingerprint))
        if token is None:
            return None
        address = _storage_cipher(pending).decrypt(token).decode()
    except RedisError as exc:
        logger.warning("pending_address_read_failed", error_type=type(exc).__name__)
        raise EmailStoreUnavailable from None
    except (InvalidToken, UnicodeError):
        return None
    return address if hmac.compare_digest(fingerprint(address), email_fingerprint) else None


async def forget(pending: MessagePendingSession, email_fingerprint: str | None) -> None:
    if email_fingerprint is None:
        return
    try:
        await _redis().delete(_cache_key(pending, email_fingerprint))
    except (RedisError, EmailStoreUnavailable) as exc:
        logger.warning("pending_address_delete_failed", error_type=type(exc).__name__)


def seal_for_presentation(tenant_id: UUID, external_id: UUID, address: str) -> str | None:
    key = get_settings().PORTAL_OTP_PRESENTATION_KEY.get_secret_value()
    if not key:
        return None
    try:
        cipher = Fernet(key)
    except ValueError:
        logger.warning("portal_otp_presentation_key_invalid")
        return None
    payload = json.dumps(
        {"tenant_id": str(tenant_id), "external_id": str(external_id), "email": address}
    )
    return cipher.encrypt(payload.encode()).decode()
