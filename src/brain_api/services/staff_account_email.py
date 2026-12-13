"""A person changes their OWN login e-mail (TASK-121, tasks/TASK-121/SPEC.md §8.1).

Two steps, both on the personal account (never a clinic token):

1. `request_email_change` — the current password proves the person (charged BEFORE bcrypt,
   like the login), then a 6-digit code is minted for the NEW address and bound to it. It
   never looks at whether that address is taken: the answer to step 1 must not tell.
2. `confirm_email_change` — spends the code; only then may it say `email_in_use` (whoever
   holds the code controls that mailbox, so nothing leaks). Moves the account and every
   clinic membership in ONE transaction — `staff_accounts` first, then `users`, the order
   the 0032 identity trigger needs — and voids every password-recovery door the old
   address could still open. Sessions and `credential_version` stay: the password did not
   change.

Same code mechanics as the password recovery (services/staff_account_recovery.py): keyed
hash, PASSWORD_RESET_CODE_* expiry/attempts/hourly ceiling, attempt spent by a conditional
UPDATE before comparing. Nothing here logs an address, a password or a code.
"""

import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.security import verify_password
from brain_api.models import (
    StaffAccount,
    StaffAccountEmailChange,
    StaffAccountResetCode,
    StaffAccountSession,
    User,
)
from brain_api.models.staff_password_reset_code import StaffPasswordResetCode
from brain_api.services.staff_accounts import aware, email_registered, normalized_email
from brain_api.services.staff_rate_limits import consume

PASSWORD_ATTEMPTS = 5
PASSWORD_WINDOW = timedelta(minutes=15)

EMAIL_UNCHANGED = "email_unchanged"
INVALID_PASSWORD = "invalid_password"
INVALID_CODE = "invalid_code"
EMAIL_IN_USE = "email_in_use"
TOO_MANY_ATTEMPTS = "too_many_attempts"


@dataclass(frozen=True)
class EmailChangeResult:
    # None when the call only repeated a change already made (a lost response): the old
    # address was already told once.
    old_email: str | None
    new_email: str
    name: str


def _hash(code: str) -> str:
    from brain_api.services.auth import _hash_reset_code

    return _hash_reset_code(code)


Proof = tuple[StaffAccount, StaffAccountSession]


async def request_email_change(
    session: AsyncSession, proof: Proof, new_email: str, current_password: str
) -> tuple[str, str]:
    """Mint the code for `new_email`; return `(normalized address, code)` for the mailer."""
    account = proof[0]
    address = normalized_email(new_email)
    if address == account.email:
        raise HTTPException(422, EMAIL_UNCHANGED)
    allowed = await consume(
        session,
        f"email-change-password:{account.id}",
        limit=PASSWORD_ATTEMPTS,
        window=PASSWORD_WINDOW,
    )
    await session.commit()
    if not allowed:
        raise HTTPException(429, TOO_MANY_ATTEMPTS)
    # Under the account lock, from here to the commit: the session must still be alive (a
    # sign-out or a password reset may have landed since the route's check), the password
    # is checked against the live hash, and a concurrent request or confirmation waits.
    account, _ = await _lock(session, proof)
    if not verify_password(current_password, account.password_hash):
        raise await _refuse(session, 400, INVALID_PASSWORD)
    now, settings = datetime.now(UTC), get_settings()
    row = await session.get(StaffAccountEmailChange, account.id, populate_existing=True)
    if row and aware(row.window_started_at) > now - timedelta(hours=1):
        if row.issued_in_window >= settings.PASSWORD_RESET_CODE_MAX_PER_HOUR:
            raise await _refuse(session, 429, TOO_MANY_ATTEMPTS)
        window, count = row.window_started_at, row.issued_in_window + 1
    else:
        window, count = now, 1
    code = f"{secrets.randbelow(1_000_000):06d}"
    values = dict(
        new_email=address,
        code_hash=_hash(code),
        expires_at=now + timedelta(minutes=settings.PASSWORD_RESET_CODE_EXPIRE_MINUTES),
        attempts=0,
        window_started_at=window,
        issued_in_window=count,
        consumed_at=None,
        credential_version=account.credential_version,
    )
    if row is None:
        session.add(StaffAccountEmailChange(account_id=account.id, **values))
    else:
        for key, value in values.items():
            setattr(row, key, value)
    await session.commit()
    return address, code


async def _lock(session: AsyncSession, proof: Proof) -> Proof:
    """Lock the account row and re-check the personal session under that lock (review R1):
    a session revoked, expired or outlived by a password reset since the route's check is
    a 401, exactly as the route itself would have answered."""
    from brain_api.services.account_clinics import lock_proof

    return await lock_proof(session, proof)


async def _refuse(session: AsyncSession, status: int, detail: str) -> HTTPException:
    # Commit what was spent (an attempt) and release the account lock before answering.
    await session.commit()
    return HTTPException(status, detail)


async def confirm_email_change(
    session: AsyncSession, proof: Proof, new_email: str, code: str
) -> EmailChangeResult:
    address = normalized_email(new_email)
    now, settings = datetime.now(UTC), get_settings()
    account, _ = await _lock(session, proof)
    row = await session.get(StaffAccountEmailChange, account.id, populate_existing=True)
    if account.email == address:
        # The same code again after the change went through: the answer was lost.
        if (
            row
            and row.consumed_at is not None
            and row.new_email == address
            and hmac.compare_digest(row.code_hash, _hash(code))
        ):
            await session.commit()
            return EmailChangeResult(old_email=None, new_email=address, name=account.name)
        raise await _refuse(session, 422, EMAIL_UNCHANGED)
    if (
        row is None
        or row.consumed_at is not None
        or row.new_email != address
        or aware(row.expires_at) <= now
        # Minted under a password the account no longer has (review R1).
        or row.credential_version != account.credential_version
    ):
        raise await _refuse(session, 400, INVALID_CODE)
    expected = row.code_hash
    spent = await session.execute(
        update(StaffAccountEmailChange)
        .where(
            StaffAccountEmailChange.account_id == account.id,
            StaffAccountEmailChange.code_hash == expected,
            StaffAccountEmailChange.new_email == address,
            StaffAccountEmailChange.consumed_at.is_(None),
            StaffAccountEmailChange.expires_at > now,
            StaffAccountEmailChange.attempts < settings.PASSWORD_RESET_CODE_MAX_ATTEMPTS,
        )
        .values(attempts=StaffAccountEmailChange.attempts + 1)
        .execution_options(synchronize_session=False)
    )
    if spent.rowcount != 1 or not hmac.compare_digest(expected, _hash(code)):
        raise await _refuse(session, 400, INVALID_CODE)
    if await email_registered(session, address):
        # This account's own rows still carry the OLD address, so a hit is someone else.
        raise await _refuse(session, 409, EMAIL_IN_USE)
    burned = await session.execute(
        update(StaffAccountEmailChange)
        .where(
            StaffAccountEmailChange.account_id == account.id,
            StaffAccountEmailChange.code_hash == expected,
            StaffAccountEmailChange.consumed_at.is_(None),
        )
        .values(consumed_at=now)
        .execution_options(synchronize_session=False)
    )
    if burned.rowcount != 1:
        raise await _refuse(session, 400, INVALID_CODE)
    old = account.email
    account.email = address
    account.reset_token_hash = None
    account.reset_token_expires_at = None
    members = select(User.id).where(User.account_id == account.id)
    try:
        # The account row goes first: the 0032 trigger compares every membership to it.
        await session.flush()
        await session.execute(
            update(User)
            .where(User.account_id == account.id)
            .values(email=address, reset_token_hash=None, reset_token_expires_at=None)
            .execution_options(synchronize_session=False)
        )
    except IntegrityError:
        # Someone else claimed the address between the check above and this write (the
        # 0032 trigger or a unique index refused it; review R3). Same answer as the check,
        # nothing moves — and `from None`: the database error carries the address.
        await session.rollback()
        raise HTTPException(409, EMAIL_IN_USE) from None
    # No recovery code minted for the old address may still open the account.
    await session.execute(
        update(StaffAccountResetCode)
        .where(StaffAccountResetCode.account_id == account.id)
        .values(consumed_at=now)
    )
    await session.execute(
        delete(StaffPasswordResetCode).where(StaffPasswordResetCode.user_id.in_(members))
    )
    await session.commit()
    return EmailChangeResult(old_email=old, new_email=address, name=account.name)
