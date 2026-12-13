"""TASK-121: a person changes their OWN login e-mail (services/staff_account_email.py).

Password first, then a 6-digit code mailed to the NEW address and bound to it. The change
moves the account and every clinic membership at once; the old address keeps no open door
(pending password recovery is voided) and stops signing in.
"""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from brain_api.core.security import hash_password
from brain_api.models import (
    StaffAccount,
    StaffAccountEmailChange,
    StaffAccountResetCode,
    StaffAccountSession,
    Tenant,
    User,
)
from brain_api.services import staff_account_email, staff_accounts
from brain_api.services.auth import issue_password_reset_code, verify_password_reset_code
from brain_api.services.staff_account_email import (
    EmailChangeResult,
    confirm_email_change,
    request_email_change,
)
from brain_api.services.staff_account_recovery import change_password

PASSWORD = "Password123"


async def _person(db, *, clinics: int = 1) -> StaffAccount:
    """`pessoa@example.test` with a personal account and `clinics` memberships."""
    tenants = [Tenant(clinic_name=f"Clinic {i}") for i in range(clinics)]
    db.add_all(tenants)
    await db.flush()
    first = User(
        tenant_id=tenants[0].id,
        email="pessoa@example.test",
        name="Pessoa",
        role="doctor",
        password_hash=hash_password(PASSWORD),
    )
    db.add(first)
    await db.flush()
    account = await staff_accounts.adopt_user(db, first)
    for tenant in tenants[1:]:
        db.add(
            User(
                tenant_id=tenant.id,
                account_id=account.id,
                email="pessoa@example.test",
                name="Pessoa",
                role="doctor",
                password_hash="!account-managed",
                membership_pending=False,
            )
        )
    await db.commit()
    return account


async def _proof(db, account: StaffAccount) -> tuple[StaffAccount, StaffAccountSession]:
    """A live personal session for `account` — what `current_account` hands the routes."""
    row, _ = await staff_accounts.open_account_session(db, account)
    return account, row


async def _other_owner(db, kind: str, email: str = "outra@example.test") -> None:
    """Someone else holding `email`: a personal account, a legacy row, or an admin."""
    tenant = None
    if kind != "admin":
        tenant = Tenant(clinic_name="Other")
        db.add(tenant)
        await db.flush()
    user = User(
        tenant_id=tenant.id if tenant else None,
        email=email,
        name="Outra",
        role="admin" if kind == "admin" else "doctor",
        password_hash=hash_password("OtherPass123"),
    )
    db.add(user)
    await db.flush()
    if kind == "account":
        await staff_accounts.adopt_user(db, user)
    await db.commit()


def _status(exc: pytest.ExceptionInfo) -> tuple[int, str]:
    return exc.value.status_code, exc.value.detail


# --- Step 1: request the code ------------------------------------------------------------


async def test_request_returns_code_bound_to_normalized_address(db_session):
    account = await _person(db_session)
    address, code = await request_email_change(
        db_session, await _proof(db_session, account), " Nova@Example.TEST ", PASSWORD
    )
    assert address == "nova@example.test"
    assert len(code) == 6 and code.isdigit()
    row = await db_session.get(StaffAccountEmailChange, account.id, populate_existing=True)
    assert row is not None
    assert row.new_email == "nova@example.test"
    assert row.attempts == 0
    assert row.consumed_at is None


async def test_request_wrong_password_is_400_and_charged(db_session):
    account = await _person(db_session)
    for _ in range(5):
        with pytest.raises(HTTPException) as exc:
            await request_email_change(
                db_session, await _proof(db_session, account), "nova@example.test", "errada"
            )
        assert _status(exc) == (400, "invalid_password")
    with pytest.raises(HTTPException) as exc:
        await request_email_change(
            db_session, await _proof(db_session, account), "nova@example.test", PASSWORD
        )
    assert _status(exc) == (429, "too_many_attempts")


async def test_request_same_address_ignoring_case_is_unchanged(db_session):
    account = await _person(db_session)
    with pytest.raises(HTTPException) as exc:
        await request_email_change(
            db_session, await _proof(db_session, account), " PESSOA@example.test ", PASSWORD
        )
    assert _status(exc) == (422, "email_unchanged")
    assert await db_session.get(StaffAccountEmailChange, account.id) is None


async def test_request_address_in_use_still_issues_code(db_session):
    account = await _person(db_session)
    await _other_owner(db_session, "account")
    address, code = await request_email_change(
        db_session, await _proof(db_session, account), "outra@example.test", PASSWORD
    )
    assert address == "outra@example.test"
    assert len(code) == 6
    assert await db_session.get(StaffAccountEmailChange, account.id) is not None


async def test_request_issue_ceiling_is_429(db_session):
    account = await _person(db_session)
    for i in range(5):
        await request_email_change(
            db_session, await _proof(db_session, account), f"n{i}@example.test", PASSWORD
        )
    with pytest.raises(HTTPException) as exc:
        await request_email_change(
            db_session, await _proof(db_session, account), "n9@example.test", PASSWORD
        )
    assert _status(exc) == (429, "too_many_attempts")


# --- Step 2: confirm ---------------------------------------------------------------------


async def test_confirm_moves_account_and_every_membership(db_session):
    account = await _person(db_session, clinics=2)
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", PASSWORD
    )
    result = await confirm_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", code
    )
    assert result == EmailChangeResult(
        old_email="pessoa@example.test", new_email="nova@example.test", name="Pessoa"
    )
    await db_session.refresh(account)
    assert account.email == "nova@example.test"
    users = list(await db_session.scalars(select(User).where(User.account_id == account.id)))
    assert len(users) == 2
    for user in users:
        await db_session.refresh(user)
    assert {user.email for user in users} == {"nova@example.test"}
    assert (
        await staff_accounts.authenticate_account(db_session, "nova@example.test", PASSWORD)
        is not None
    )
    assert (
        await staff_accounts.authenticate_account(db_session, "pessoa@example.test", PASSWORD)
        is None
    )


async def test_confirm_wrong_code_spends_attempt(db_session):
    account = await _person(db_session)
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", PASSWORD
    )
    wrong = "000000" if code != "000000" else "111111"
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(
            db_session, await _proof(db_session, account), "nova@example.test", wrong
        )
    assert _status(exc) == (400, "invalid_code")
    row = await db_session.get(StaffAccountEmailChange, account.id, populate_existing=True)
    assert row.attempts == 1
    for _ in range(4):
        with pytest.raises(HTTPException):
            await confirm_email_change(
                db_session, await _proof(db_session, account), "nova@example.test", wrong
            )
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(
            db_session, await _proof(db_session, account), "nova@example.test", code
        )
    assert _status(exc) == (400, "invalid_code")
    await db_session.refresh(account)
    assert account.email == "pessoa@example.test"


async def test_confirm_expired_code_is_invalid(db_session):
    account = await _person(db_session)
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", PASSWORD
    )
    row = await db_session.get(StaffAccountEmailChange, account.id, populate_existing=True)
    row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(
            db_session, await _proof(db_session, account), "nova@example.test", code
        )
    assert _status(exc) == (400, "invalid_code")
    await db_session.refresh(account)
    assert account.email == "pessoa@example.test"


async def test_confirm_address_must_match_request(db_session):
    account = await _person(db_session)
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "a@example.test", PASSWORD
    )
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(
            db_session, await _proof(db_session, account), "b@example.test", code
        )
    assert _status(exc) == (400, "invalid_code")


async def test_second_request_replaces_first(db_session):
    account = await _person(db_session)
    _, code_a = await request_email_change(
        db_session, await _proof(db_session, account), "a@example.test", PASSWORD
    )
    _, code_b = await request_email_change(
        db_session, await _proof(db_session, account), "b@example.test", PASSWORD
    )
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(
            db_session, await _proof(db_session, account), "a@example.test", code_a
        )
    assert _status(exc) == (400, "invalid_code")
    result = await confirm_email_change(
        db_session, await _proof(db_session, account), "b@example.test", code_b
    )
    assert result.new_email == "b@example.test"


@pytest.mark.parametrize("owner", ["account", "legacy_user", "admin"])
async def test_confirm_in_use_is_409_and_changes_nothing(db_session, owner):
    account = await _person(db_session)
    await _other_owner(db_session, owner)
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "outra@example.test", PASSWORD
    )
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(
            db_session, await _proof(db_session, account), "outra@example.test", code
        )
    assert _status(exc) == (409, "email_in_use")
    await db_session.refresh(account)
    assert account.email == "pessoa@example.test"
    mine = list(await db_session.scalars(select(User).where(User.account_id == account.id)))
    for user in mine:
        await db_session.refresh(user)
    assert {user.email for user in mine} == {"pessoa@example.test"}


async def test_confirm_retry_after_success_is_success(db_session):
    account = await _person(db_session)
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", PASSWORD
    )
    await confirm_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", code
    )
    again = await confirm_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", code
    )
    assert again == EmailChangeResult(old_email=None, new_email="nova@example.test", name="Pessoa")


async def test_confirm_kills_pending_password_recovery(db_session):
    account = await _person(db_session)
    issued = await issue_password_reset_code(db_session, "pessoa@example.test")
    assert issued is not None
    recovery_code = issued[1]
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", PASSWORD
    )
    await confirm_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", code
    )
    assert (
        await verify_password_reset_code(db_session, "pessoa@example.test", recovery_code) is None
    )
    assert await verify_password_reset_code(db_session, "nova@example.test", recovery_code) is None
    reset_row = await db_session.get(StaffAccountResetCode, account.id, populate_existing=True)
    assert reset_row is not None and reset_row.consumed_at is not None
    await db_session.refresh(account)
    assert account.reset_token_hash is None


async def test_confirm_keeps_sessions_and_credential_version(db_session):
    account = await _person(db_session)
    row, _ = await staff_accounts.open_account_session(db_session, account)
    await db_session.commit()
    version = account.credential_version
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", PASSWORD
    )
    await confirm_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", code
    )
    await db_session.refresh(account)
    assert account.credential_version == version
    live = await db_session.get(StaffAccountSession, row.id, populate_existing=True)
    assert live.revoked_at is None


# Review R1 — the proof is re-checked under the account lock: a session that died between
# the route's check and the lock (sign-out, a password reset) moves nothing.


async def test_request_refuses_a_session_that_died_meanwhile(db_session):
    account = await _person(db_session)
    proof = await _proof(db_session, account)
    proof[1].revoked_at = datetime.now(UTC)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await request_email_change(db_session, proof, "nova@example.test", PASSWORD)
    assert exc.value.status_code == 401
    assert await db_session.get(StaffAccountEmailChange, account.id) is None


async def test_confirm_refuses_a_session_that_died_meanwhile(db_session):
    account = await _person(db_session)
    proof = await _proof(db_session, account)
    _, code = await request_email_change(db_session, proof, "nova@example.test", PASSWORD)
    proof[1].revoked_at = datetime.now(UTC)
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(db_session, proof, "nova@example.test", code)
    assert exc.value.status_code == 401
    await db_session.refresh(account)
    assert account.email == "pessoa@example.test"


async def test_confirm_refuses_a_proof_older_than_a_password_reset(db_session):
    account = await _person(db_session)
    proof = await _proof(db_session, account)
    _, code = await request_email_change(db_session, proof, "nova@example.test", PASSWORD)
    await change_password(db_session, account, "OutraSenha123")
    await db_session.commit()
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(db_session, proof, "nova@example.test", code)
    assert exc.value.status_code == 401
    await db_session.refresh(account)
    assert account.email == "pessoa@example.test"


async def test_code_minted_before_a_password_reset_is_dead_in_a_new_session(db_session):
    """The code carries the credential its password proof was made under: after a reset,
    whoever kept it cannot spend it through the next sign-in (a shared computer)."""
    account = await _person(db_session)
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "nova@example.test", PASSWORD
    )
    await change_password(db_session, account, "OutraSenha123")
    await db_session.commit()
    fresh = await _proof(db_session, account)
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(db_session, fresh, "nova@example.test", code)
    assert _status(exc) == (400, "invalid_code")
    await db_session.refresh(account)
    assert account.email == "pessoa@example.test"


# Review R3 — the address taken by someone else between the availability check and the
# write: the database refuses it, and the answer is the same 409 as the check's.


async def test_confirm_losing_the_address_to_a_concurrent_claim_is_409(db_session, monkeypatch):
    account = await _person(db_session)
    _, code = await request_email_change(
        db_session, await _proof(db_session, account), "outra@example.test", PASSWORD
    )
    await _other_owner(db_session, "account")

    async def free(session, address):  # the check ran just before the other claim landed
        return False

    monkeypatch.setattr(staff_account_email, "email_registered", free)
    with pytest.raises(HTTPException) as exc:
        await confirm_email_change(
            db_session, await _proof(db_session, account), "outra@example.test", code
        )
    assert _status(exc) == (409, "email_in_use")
    await db_session.refresh(account)
    assert account.email == "pessoa@example.test"
    emails = set(await db_session.scalars(select(User.email).where(User.account_id == account.id)))
    assert emails == {"pessoa@example.test"}
