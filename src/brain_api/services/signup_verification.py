"""E-mail ownership proof independent of staff account registration."""

import hmac
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, delete, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.models import SignupEmailChallenge

CODE_TTL_MINUTES = 10
_MAX_ATTEMPTS = 5
_RESEND_MINUTES = 2


def _email_key(email: str) -> str:
    return _digest(f"email:{email.strip().lower()}")


def _code_hash(email_key: str, code: str) -> str:
    return _digest(f"code:{email_key}:{code}")


def _digest(value: str) -> str:
    return hmac.digest(
        get_settings().SECRET_KEY.encode(), f"signup-verification:{value}".encode(), "sha256"
    ).hex()


async def request_code(session: AsyncSession, email: str) -> str | None:
    """Reserve one e-mail per address per resend interval, regardless of account state."""
    now = datetime.now(UTC)
    email_key = _email_key(email)
    code = f"{secrets.randbelow(100_000_000):08d}"
    values = {
        "code_hash": _code_hash(email_key, code),
        "expires_at": now + timedelta(minutes=CODE_TTL_MINUTES),
        "next_send_at": now + timedelta(minutes=_RESEND_MINUTES),
        "attempts": 0,
    }
    insert = postgres_insert if session.get_bind().dialect.name == "postgresql" else sqlite_insert
    issued = await session.scalar(
        insert(SignupEmailChallenge)
        .values(email_key=email_key, **values)
        .on_conflict_do_update(
            index_elements=[SignupEmailChallenge.email_key],
            set_=values,
            where=SignupEmailChallenge.next_send_at <= now,
        )
        .returning(SignupEmailChallenge.email_key)
    )
    await session.commit()
    return code if issued is not None else None


async def consume_code(session: AsyncSession, email: str, code: str) -> bool:
    """Charge an attempt and invalidate a correct proof in one atomic write."""
    now = datetime.now(UTC)
    email_key = _email_key(email)
    expected = _code_hash(email_key, code)
    challenge = SignupEmailChallenge
    matched = await session.scalar(
        update(challenge)
        .where(
            challenge.email_key == email_key,
            challenge.expires_at > now,
            challenge.attempts < _MAX_ATTEMPTS,
        )
        .values(
            attempts=case(
                (challenge.code_hash == expected, _MAX_ATTEMPTS),
                else_=challenge.attempts + 1,
            )
        )
        .returning(challenge.code_hash)
    )
    await session.commit()
    return matched is not None and hmac.compare_digest(matched, expected)


async def purge_expired_codes(session: AsyncSession) -> None:
    """Delete expired challenges in the caller's maintenance transaction."""
    await session.execute(
        delete(SignupEmailChallenge).where(SignupEmailChallenge.expires_at <= datetime.now(UTC))
    )
