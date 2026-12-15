"""TASK-124 on a REAL PostgreSQL: remove someone from the clinic, invite them again, revoke and give
the access back - alone, and when two of those operations meet.

The ordinary suite runs on in-memory SQLite, which has no row locks, no `guard_staff_identity_email`
trigger (migration 0032) and no real concurrency. This file rehearses what only PostgreSQL can show.
Opt-in, like tests/test_staff_account_postgres.py:

    STAFF_TEST_POSTGRES_URL=postgresql+asyncpg://postgres@127.0.0.1:<port>/task057_<name> \\
        python -m pytest tests/test_team_removal_postgres.py -p no:cacheprovider -q

The URL must be local and the database name must start with `task057_`. Unlike its sibling this file
never truncates anything: every test builds its own clinics and people with unique ids and addresses
and deletes them at the end, so it can share a disposable database with the other Postgres files.

What is real here: the database, its indexes, the 0032 trigger, the row locks, the transactions
(every operation runs on a session - a connection - of its own, like one request), bcrypt (with the
work factor lowered, see `quick_bcrypt`) and the brain-api service code. What is a double:
secretarIA (`SlowSecretaria`: remembers each agenda record's switch, takes its time, and tells the
test when a call is in flight) and the mailer (the autouse `mail_spy`). No network, no real service.

A test marked `# DEFECT:` fails on purpose: it states the behaviour the product must have.
"""

import asyncio
import os
import random
import subprocess
import sys
import time
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from fastapi import HTTPException
from passlib.context import CryptContext
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from brain_api.api.deps import Principal
from brain_api.config import get_settings
from brain_api.core import security
from brain_api.core.security import hash_password, verify_password
from brain_api.models import (
    Entitlement,
    RefreshToken,
    StaffAccount,
    StaffMembershipInvite,
    Tenant,
    User,
)
from brain_api.models.staff_account import StaffRateBucket
from brain_api.schemas.team import TeamInviteInput
from brain_api.services import secretaria_provisioning, staff_accounts, team
from brain_api.services.auth import issue_refresh_token
from brain_api.services.secretaria_provisioning import ACTIVE_OK, ProfessionalActiveResult
from brain_api.services.staff_account_recovery import (
    complete_reset,
    find_account,
    find_reset_account,
    issue_code,
    verify_code,
)
from brain_api.services.staff_invitations import accept_invitation
from brain_api.services.team import removed_email
from tests.agenda_spy import AgendaSpy

URL = os.environ.get("STAFF_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(not URL, reason="requires disposable local PostgreSQL")
ROOT = Path(__file__).resolve().parents[1]

PERSONAL_PASSWORD = "SenhaPessoal9"
NEW_PASSWORD = "SenhaNova12345"
# How long the fake secretarIA takes when a test wants two operations to overlap: long enough to
# start a rival while the first one sits inside the call (holding whatever locks it took).
SLOW = 1.2
# The picture of "who waits for whom" is taken this long after the rival starts.
SETTLE = 0.3
# For the observation tests, where the point is that someone is NOT held up by the slow call.
VERY_SLOW = 2.0


def migration(*arguments):
    env = {**os.environ, "DATABASE_URL": URL, "PYTHONPATH": str(ROOT / "src")}
    result = subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr[-3000:]


@pytest.fixture(scope="module")
def migrated():
    parsed = make_url(URL)
    assert parsed.host in ("127.0.0.1", "localhost")
    assert parsed.database.startswith("task057_")
    migration("upgrade", "head")


@pytest_asyncio.fixture
async def pg(migrated):
    parsed = make_url(URL)
    assert parsed.host in ("127.0.0.1", "localhost")
    assert parsed.database.startswith("task057_")
    engine = create_async_engine(URL, pool_size=10)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def quick_bcrypt(monkeypatch):
    """Same bcrypt, 4 rounds instead of 12: the hashing is synchronous and would otherwise freeze
    the event loop for a quarter of a second inside every lock window. Nothing verified changes."""
    monkeypatch.setattr(
        security, "_pwd", CryptContext(schemes=["bcrypt"], bcrypt__rounds=4, deprecated="auto")
    )


# --- secretarIA double ------------------------------------------------------------------------


class SlowSecretaria(AgendaSpy):
    """`tests/agenda_spy.AgendaSpy` that answers like a secretarIA with a memory.

    `records` is the state of every agenda record (True = offered to patients); a switch answers
    what the record was and became. `*_delay` is how long each kind of call takes, and the
    `*_entered` events tell a test that a call is now in flight - the caller is parked inside it,
    holding every lock it had taken. `timeline` is the order of enter/exit marks.
    """

    def __init__(self):
        super().__init__()
        self.active_delay = 0.0
        self.create_delay = 0.0
        self.records: dict[UUID, bool] = {}
        self.created: list[dict] = []
        self.timeline: list[tuple[float, str]] = []
        self.active_entered = asyncio.Event()
        self.create_entered = asyncio.Event()

    def mark(self, what: str) -> None:
        self.timeline.append((time.monotonic(), what))

    def exit_time(self, kind: str) -> float:
        return max(moment for moment, what in self.timeline if what == f"{kind}:exit")

    async def __call__(
        self, tenant_id, professional_id, *, active, only_if_unconfigured_invitee=False
    ):
        self.calls.append(
            {
                "tenant_id": tenant_id,
                "professional_id": professional_id,
                "active": active,
                "only_if_unconfigured_invitee": only_if_unconfigured_invitee,
            }
        )
        self.mark("active:enter")
        self.active_entered.set()
        await asyncio.sleep(self.active_delay)
        was = self.records.get(professional_id, True)
        self.records[professional_id] = active
        self.mark("active:exit")
        return ProfessionalActiveResult(
            ACTIVE_OK, was_active=was, is_active=active, changed=was != active
        )

    async def create(self, tenant_id, *, name, specialty, about, interactive=False, **_):
        self.mark("create:enter")
        self.create_entered.set()
        await asyncio.sleep(self.create_delay)
        professional_id = uuid4()
        self.records[professional_id] = True
        self.created.append(
            {"tenant_id": tenant_id, "name": name, "professional_id": professional_id}
        )
        self.mark("create:exit")
        return {"professional_id": str(professional_id), "created": True}


# --- the world a test lives in ----------------------------------------------------------------


@dataclass
class Clinic:
    tenant_id: UUID
    owner_id: UUID
    principal: Principal


@dataclass
class Person:
    id: UUID
    tenant_id: UUID
    account_id: UUID | None
    email: str
    professional_id: UUID | None
    name: str


class World:
    """Clinics, people and the operations a request would run, each on a session of its own."""

    def __init__(self, factory, secretaria, mail):
        self.factory = factory
        self.secretaria = secretaria
        self.mail = mail
        self.tenants: list[UUID] = []
        self.accounts: list[UUID] = []
        self.emails: list[str] = []
        self.buckets_before: set[str] = set()

    # -- building ------------------------------------------------------------------------------

    def address(self, label: str) -> str:
        address = f"{label}-{uuid4().hex[:12]}@example.com"
        self.emails.append(address)
        return address

    async def clinic(self, label="Clinica Sintetica") -> Clinic:
        """A paying clinic with an owner (a doctor with a personal account) who can invite."""
        owner_email = self.address("dono")
        async with self.factory() as session:
            tenant = Tenant(clinic_name=f"{label} {uuid4().hex[:6]}")
            session.add(tenant)
            await session.flush()
            session.add(Entitlement(tenant_id=tenant.id, status="active", secretaria_enabled=True))
            account = StaffAccount(
                email=owner_email,
                name="Dono Sintetico",
                password_hash=hash_password(PERSONAL_PASSWORD),
            )
            session.add(account)
            await session.flush()
            owner = User(
                tenant_id=tenant.id,
                account_id=account.id,
                email=owner_email,
                name="Dono Sintetico",
                password_hash="!account-managed",
                role="doctor",
                is_owner=True,
                is_manager=True,
                professional_id=uuid4(),
            )
            session.add(owner)
            await session.commit()
        self.tenants.append(tenant.id)
        self.accounts.append(account.id)
        principal = Principal(
            user_id=str(owner.id),
            tenant_id=tenant.id,
            role="doctor",
            is_owner=True,
            is_manager=True,
            credential_version=0,
        )
        return Clinic(tenant.id, owner.id, principal)

    async def activated_account(self, label="pessoa") -> tuple[UUID, str]:
        """A personal account that already chose its own password (it can accept invitations)."""
        address = self.address(label)
        async with self.factory() as session:
            account = StaffAccount(
                email=address,
                name="Pessoa Sintetica",
                password_hash=hash_password(PERSONAL_PASSWORD),
            )
            session.add(account)
            await session.commit()
        self.accounts.append(account.id)
        return account.id, address

    async def membership(
        self, clinic, account_id, address, *, name="Pessoa Sintetica", role="doctor", **extra
    ) -> Person:
        """An established row of `clinic` for a personal account (the person already entered)."""
        professional_id = extra.pop("professional_id", uuid4() if role == "doctor" else None)
        async with self.factory() as session:
            row = User(
                tenant_id=clinic.tenant_id,
                account_id=account_id,
                email=address,
                name=name,
                password_hash="!account-managed",
                role=role,
                professional_id=professional_id,
                **extra,
            )
            session.add(row)
            await session.commit()
        if professional_id:
            self.secretaria.records[professional_id] = True
        return Person(row.id, clinic.tenant_id, account_id, address, professional_id, name)

    async def person(self, clinic, *, label="pessoa", **extra) -> Person:
        """A doctor who already entered, with a personal account of their own (the usual case)."""
        account_id, address = await self.activated_account(label)
        return await self.membership(clinic, account_id, address, **extra)

    async def legacy_person(self, clinic, *, label="legado", **extra) -> Person:
        """A doctor who already entered and has NO personal account (a row from before them)."""
        address = self.address(label)
        professional_id = uuid4()
        async with self.factory() as session:
            row = User(
                tenant_id=clinic.tenant_id,
                email=address,
                name="Pessoa Sintetica",
                password_hash=hash_password(PERSONAL_PASSWORD),
                role="doctor",
                professional_id=professional_id,
                **extra,
            )
            session.add(row)
            await session.commit()
        self.secretaria.records[professional_id] = True
        return Person(row.id, clinic.tenant_id, None, address, professional_id, "Pessoa Sintetica")

    async def reset_rate_limits(self):
        """Forget the invitation counters of these clinics and owners (40 per clinic, 20 per owner
        per window): a stress test sends more invitations than that."""
        keys = [f"invite-tenant:{tenant}" for tenant in self.tenants]
        keys += [f"invite-actor:{account}" for account in self.accounts]
        async with self.factory() as session:
            await session.execute(delete(StaffRateBucket).where(StaffRateBucket.key.in_(keys)))
            await session.commit()

    async def remember_rate_buckets(self):
        async with self.factory() as session:
            self.buckets_before = set(await session.scalars(select(StaffRateBucket.key)))

    async def cleanup(self):
        async with self.factory() as session:
            # Tenants first: their rows (tombstones included), invitations, entitlements and refresh
            # tokens cascade; only then can the personal accounts go.
            await session.execute(delete(Tenant).where(Tenant.id.in_(self.tenants)))
            await session.execute(delete(StaffAccount).where(StaffAccount.email.in_(self.emails)))
            # The throttling counters this test caused (invitations, HTTP logins): not the ones
            # that were already there.
            created = set(await session.scalars(select(StaffRateBucket.key))) - self.buckets_before
            if created:
                await session.execute(
                    delete(StaffRateBucket).where(StaffRateBucket.key.in_(created))
                )
            await session.commit()
        await self.reset_rate_limits()

    # -- the operations (one request each) -----------------------------------------------------

    async def invite(self, clinic, *, email, name="Pessoa Sintetica", role="doctor"):
        payload = TeamInviteInput(name=name, email=email, role=role)
        async with self.factory() as session:
            return await team.invite_team_member(session, clinic.principal, payload)

    async def remove(self, clinic, user_id):
        async with self.factory() as session:
            return await team.remove_member(session, clinic.principal, user_id)

    async def revoke(self, clinic, user_id):
        async with self.factory() as session:
            return await team.revoke_member_access(session, clinic.principal, user_id)

    async def restore(self, clinic, user_id, version):
        async with self.factory() as session:
            return await team.restore_member_access(session, clinic.principal, user_id, version)

    async def resend(self, clinic, user_id):
        async with self.factory() as session:
            return await team.resend_member_first_access(session, clinic.principal, user_id)

    async def accept(self, account_id, token):
        async with self.factory() as session:
            account = await session.get(StaffAccount, account_id)
            return await accept_invitation(session, account, token)

    async def memberships(self, account_id) -> dict[UUID, str]:
        """tenant -> status, as the account's own login lists them."""
        async with self.factory() as session:
            account = await session.get(StaffAccount, account_id)
            listed = await staff_accounts.list_memberships(session, account)
        return {item.tenant_id: item.status for item in listed}

    async def refresh_token_for(self, user_id) -> None:
        async with self.factory() as session:
            await issue_refresh_token(session, user_id)

    @asynccontextmanager
    async def http(self):
        """The real app over ASGI, one database session per request (like production)."""
        from httpx import ASGITransport, AsyncClient

        from brain_api.core.database import get_session
        from brain_api.main import create_app

        app = create_app()

        async def session_per_request():
            async with self.factory() as session:
                yield session

        app.dependency_overrides[get_session] = session_per_request
        async with AsyncClient(transport=ASGITransport(app=app), base_url="https://test") as client:
            yield client

    # -- looking (always from a session of its own: nothing is cached) --------------------------

    async def snap(self, model, key) -> dict:
        async with self.factory() as session:
            row = await session.get(model, key, populate_existing=True)
            if row is None:
                return {}
            return {
                column.name: getattr(row, column.name)
                for column in model.__table__.columns
                if column.name != "avatar_image"
            }

    async def count(self, model, *where) -> int:
        async with self.factory() as session:
            return await session.scalar(select(func.count()).select_from(model).where(*where))

    async def users_of(self, *where) -> list[dict]:
        async with self.factory() as session:
            rows = await session.scalars(select(User).where(*where).order_by(User.created_at))
            return [
                {
                    c.name: getattr(row, c.name)
                    for c in User.__table__.columns
                    if c.name != "avatar_image"
                }
                for row in rows
            ]

    async def lock_picture(self) -> list[dict]:
        """Every other backend of this database: its state and which backends block it."""
        async with self.factory() as session:
            rows = await session.execute(
                text(
                    "SELECT pid, state, wait_event_type, wait_event, "
                    "pg_blocking_pids(pid) AS blocked_by "
                    "FROM pg_stat_activity WHERE datname = current_database() "
                    "AND pid <> pg_backend_pid() AND backend_type = 'client backend'"
                )
            )
            return [dict(row._mapping) for row in rows]

    # -- mail ------------------------------------------------------------------------------------

    def mails(self, address, template) -> list[dict]:
        return [v for to, name, v in self.mail.calls if to == address and name == template]

    def mail_to(self, address, template) -> dict:
        found = self.mails(address, template)
        assert found, f"no '{template}' mail went to {address}"
        return found[-1]

    def temporary_password(self, address) -> str:
        return self.mail_to(address, "staff_temporary_password")["temporary_password"]

    def invitation_token(self, address) -> str:
        return self.mail_to(address, "staff_membership_invite")["link"].split("?invite=")[1]


@pytest_asyncio.fixture
async def world(pg, monkeypatch, mail_spy, quick_bcrypt):
    settings = get_settings()
    monkeypatch.setattr(settings, "BRAIN_MESSAGE_PUBLIC_URL", "https://portal.example.com/")
    monkeypatch.setattr(settings, "STAFF_ACCOUNT_CREDENTIALS_ENABLED", True)
    monkeypatch.setattr(settings, "STAFF_MULTI_CLINIC_ENABLED", True)
    secretaria = SlowSecretaria()
    monkeypatch.setattr(secretaria_provisioning, "set_professional_active", secretaria)
    monkeypatch.setattr(secretaria_provisioning, "create_professional", secretaria.create)
    built = World(pg, secretaria, mail_spy)
    await built.remember_rate_buckets()
    yield built
    await built.cleanup()


# --- running things together ------------------------------------------------------------------


@dataclass
class Outcome:
    name: str
    value: object = None
    error: Exception | None = None
    started: float = 0.0
    finished: float = 0.0

    @property
    def ok(self) -> bool:
        return self.error is None

    def says(self) -> str:
        """What happened, in one line (no secrets: ids and error classes only)."""
        error = self.error
        if error is None:
            return f"{self.name}: ok"
        if isinstance(error, HTTPException):
            return f"{self.name}: HTTP {error.status_code} {error.detail}"
        if isinstance(error, DBAPIError):
            driver = getattr(error.orig, "__cause__", None) or error.orig
            return f"{self.name}: {type(driver).__name__} {str(error.orig).splitlines()[0][:200]}"
        return f"{self.name}: {type(error).__name__} {str(error)[:200]}"

    def business(self) -> tuple[int, str] | None:
        """(status, detail) when the operation was refused the clean way, otherwise None."""
        error = self.error
        return (error.status_code, error.detail) if isinstance(error, HTTPException) else None


async def timed(name, awaitable) -> Outcome:
    outcome = Outcome(name, started=time.monotonic())
    try:
        outcome.value = await awaitable
    except Exception as error:  # the point is to see exactly which one
        outcome.error = error
    outcome.finished = time.monotonic()
    return outcome


def assert_no_database_error(*outcomes: Outcome) -> None:
    """A deadlock, an integrity error or any crash (a 5xx included) is a failure; a clean refusal
    (404, 409, ...) is not."""
    for outcome in outcomes:
        refusal = outcome.business()
        assert outcome.ok or (refusal is not None and refusal[0] < 500), outcome.says()


async def finish(world, tasks, timeout=30) -> list[Outcome]:
    """Wait for every task; a hang fails the test (with the lock picture) instead of blocking."""
    done, pending = await asyncio.wait(tasks, timeout=timeout)
    if pending:
        picture = await world.lock_picture()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        pytest.fail(f"{len(pending)} operation(s) still hung after {timeout}s: {picture}")
    return [task.result() for task in tasks]


async def overlap(world, first, rival, *, entered: asyncio.Event, settle=SETTLE):
    """Run `first`; once it reports (through `entered`) that it sits inside its secretarIA call,
    holding every lock it took, start `rival`; a moment later take the picture of who waits for
    whom, then wait for both. Returns (first outcome, rival outcome, the picture)."""
    entered.clear()
    one = asyncio.create_task(timed("first", first))
    waiting = asyncio.create_task(entered.wait())
    await asyncio.wait({one, waiting}, timeout=15, return_when=asyncio.FIRST_COMPLETED)
    if not entered.is_set():
        waiting.cancel()
        outcomes = await finish(world, [one], timeout=5)
        pytest.fail(f"the first operation never reached secretarIA: {outcomes[0].says()}")
    two = asyncio.create_task(timed("rival", rival))
    await asyncio.sleep(settle)
    picture = await world.lock_picture()
    first_outcome, rival_outcome = await finish(world, [one, two])
    return first_outcome, rival_outcome, picture


async def staggered(world, first, second, gap):
    """Run `first`, `gap` seconds later `second`: both contend for whatever they share."""
    one = asyncio.create_task(timed("first", first))
    await asyncio.sleep(gap)
    two = asyncio.create_task(timed("second", second))
    return await finish(world, [one, two])


def parked_holders_blocking_others(picture) -> list[dict]:
    """Backends waiting on a lock held by a backend that is idle INSIDE its transaction - that is,
    parked in the secretarIA call with its locks still held."""
    parked = {row["pid"] for row in picture if row["state"] == "idle in transaction"}
    return [row for row in picture if set(row["blocked_by"]) & parked]


def who_waits(picture) -> str:
    """One line for the notes: what each waiting backend waits on, and what state its blocker is in
    (`idle in transaction` = parked inside the secretarIA call with its locks held)."""
    states = {row["pid"]: row["state"] for row in picture}
    waiting = [
        f"{row['wait_event_type']}/{row['wait_event']} behind "
        + "+".join(states.get(pid, "?") for pid in row["blocked_by"])
        for row in picture
        if row["blocked_by"]
    ]
    return "; ".join(waiting) or "nobody waits"


def note(text_: str) -> None:
    print(f"[postgres rehearsal] {text_}")


async def after(delay, awaitable):
    await asyncio.sleep(delay)
    return await awaitable


def assert_is_tombstone(row):
    """The shape of a removed person's row (CHECKPOINT: "A lapide"), whoever it belonged to."""
    assert row["removed_at"] is not None
    assert row["access_revoked_at"] is not None
    assert row["email"] == removed_email(row["id"])
    assert row["account_id"] is None
    assert row["password_hash"] == "!removed"
    assert row["invite_token_hash"] is None and row["invite_token_expires_at"] is None
    assert row["reset_token_hash"] is None and row["reset_token_expires_at"] is None
    assert row["professional_hidden_at"] is None
    assert row["avatar_mime"] is None


def assert_tombstone(row, *, name, role, professional_id, version_before, bump=1):
    """A tombstone that also kept who the person was, one generation per change, as read back."""
    assert_is_tombstone(row)
    assert row["credential_version"] == version_before + bump
    assert (row["name"], row["role"], row["professional_id"]) == (name, role, professional_id)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


# ==== the harness itself: would it notice a deadlock, or a hang? ==================================


async def lock_tenants_in_order(world, first, second, pause):
    """Two `SELECT ... FOR UPDATE` on clinics, `pause` apart, in one transaction (a toy that takes
    its locks in whatever order the test says)."""
    async with world.factory() as session:
        for number, tenant_id in enumerate((first, second)):
            if number:
                await asyncio.sleep(pause)
            await session.execute(
                text("SELECT 1 FROM tenants WHERE id = :id FOR UPDATE"), {"id": tenant_id}
            )
        await session.commit()


async def test_harness_teeth_a_real_deadlock_is_seen_and_reported(world):
    """Two requests that take the same two clinic locks in opposite orders really deadlock on
    PostgreSQL (one is aborted after `deadlock_timeout`); the runner must show it as a database
    error, and `assert_no_database_error` must refuse it - otherwise the E tests prove nothing."""
    a, b = await world.clinic("Clinica A"), await world.clinic("Clinica B")

    one, two = await finish(
        world,
        [
            asyncio.create_task(
                timed("a-then-b", lock_tenants_in_order(world, a.tenant_id, b.tenant_id, 0.3))
            ),
            asyncio.create_task(
                timed("b-then-a", lock_tenants_in_order(world, b.tenant_id, a.tenant_id, 0.3))
            ),
        ],
    )

    victims = [outcome for outcome in (one, two) if not outcome.ok]
    note(f"harness teeth, opposite lock order: {one.says()} | {two.says()}")
    assert len(victims) == 1 and isinstance(victims[0].error, DBAPIError)
    assert "deadlock" in victims[0].says().lower()
    with pytest.raises(AssertionError):
        assert_no_database_error(one, two)


async def test_harness_teeth_a_hang_becomes_a_failure_not_a_frozen_run(world):
    clinic = await world.clinic()
    async with world.factory() as holder:
        await holder.execute(
            text("SELECT 1 FROM tenants WHERE id = :id FOR UPDATE"), {"id": clinic.tenant_id}
        )
        stuck = asyncio.create_task(
            timed("stuck", lock_tenants_in_order(world, clinic.tenant_id, clinic.tenant_id, 0))
        )

        with pytest.raises(pytest.fail.Exception) as hung:
            await finish(world, [stuck], timeout=1)

        assert "still hung" in str(hung.value)
        await holder.rollback()


# ==== A. a person with NO personal account (legacy first access) =================================


async def test_a_person_without_a_personal_account_is_removed_and_invited_again(world, monkeypatch):
    monkeypatch.setattr(get_settings(), "STAFF_ACCOUNT_CREDENTIALS_ENABLED", False)
    clinic, elsewhere = await world.clinic(), await world.clinic()
    address = world.address("legado")

    invited = await world.invite(clinic, email=address)

    first_id = invited.member.user_id
    first = await world.snap(User, first_id)
    assert (first["account_id"], first["requires_password_change"], first["removed_at"]) == (
        None,
        True,
        None,
    )
    assert first["email"] == address and first["professional_created_by_invite"] is True
    assert invited.delivery_status == "sent" and invited.member.has_entered is False
    first_password = world.temporary_password(address)
    assert verify_password(first_password, first["password_hash"])
    assert await world.count(StaffAccount, StaffAccount.email == address) == 0

    # Control: while the row is live, the address is taken - by the service AND by the database
    # (a second unlinked row with the same address in another clinic violates the partial index).
    with pytest.raises(HTTPException) as duplicate:
        await world.invite(clinic, email=address)
    assert (duplicate.value.status_code, duplicate.value.detail) == (
        409,
        "email_already_registered",
    )
    async with world.factory() as session:
        session.add(
            User(
                tenant_id=elsewhere.tenant_id,
                email=address,
                name="Duplicada",
                password_hash="x",
                role="doctor",
            )
        )
        with pytest.raises(IntegrityError) as refused:
            await session.commit()
    assert "uq_users_unlinked_email" in str(refused.value)

    assert await world.remove(clinic, first_id) is None

    tombstone = await world.snap(User, first_id)
    assert_tombstone(
        tombstone,
        name="Pessoa Sintetica",
        role="doctor",
        professional_id=first["professional_id"],
        version_before=first["credential_version"],
    )
    assert await world.count(User, User.email == address) == 0  # the address is free
    assert [
        (c["tenant_id"], c["professional_id"], c["active"]) for c in world.secretaria.calls
    ] == [(clinic.tenant_id, first["professional_id"], False)]
    assert world.secretaria.records[first["professional_id"]] is False

    again = await world.invite(clinic, email=address)  # no IntegrityError, no 409

    second_id = again.member.user_id
    assert second_id != first_id
    second = await world.snap(User, second_id)
    assert second["email"] == address and second["removed_at"] is None
    assert (second["account_id"], second["requires_password_change"]) == (None, True)
    assert second["professional_id"] != first["professional_id"]  # a NEW agenda record
    second_password = world.temporary_password(address)
    assert second_password != first_password
    assert verify_password(second_password, second["password_hash"])
    assert not verify_password(first_password, second["password_hash"])
    assert await world.snap(User, first_id) == tombstone  # the tombstone stayed exactly as it was
    assert (
        await world.count(User, User.tenant_id == clinic.tenant_id, User.name == "Pessoa Sintetica")
        == 2
    )


@pytest.mark.parametrize("credentials", [False, True], ids=["no_accounts_yet", "accounts_on"])
async def test_a_a_legacy_person_who_entered_is_removed_and_the_address_invited_again(
    world, monkeypatch, credentials
):
    """The other legacy shape: a row from before personal accounts whose person DID enter (real
    password, no account). Removed, the address is free again; invited again, it gets a brand-new
    first access (and, once accounts are on, a personal account of its own)."""
    monkeypatch.setattr(get_settings(), "STAFF_ACCOUNT_CREDENTIALS_ENABLED", credentials)
    clinic = await world.clinic()
    person = await world.legacy_person(clinic)
    before = await world.snap(User, person.id)
    assert (before["account_id"], before["requires_password_change"]) == (None, False)

    assert await world.remove(clinic, person.id) is None

    assert_tombstone(
        await world.snap(User, person.id),
        name=person.name,
        role="doctor",
        professional_id=person.professional_id,
        version_before=before["credential_version"],
    )
    assert world.secretaria.records[person.professional_id] is False
    assert await world.count(User, User.email == person.email) == 0

    again = await world.invite(clinic, email=person.email)

    row = await world.snap(User, again.member.user_id)
    assert row["id"] != person.id and row["email"] == person.email and row["removed_at"] is None
    assert row["requires_password_change"] is True
    assert row["professional_id"] != person.professional_id  # a new agenda record, not the old one
    temporary = world.temporary_password(person.email)
    if credentials:
        assert row["account_id"] is not None
        account = await world.snap(StaffAccount, row["account_id"])
        assert account["email"] == person.email and verify_password(
            temporary, account["password_hash"]
        )
    else:
        assert row["account_id"] is None
        assert verify_password(temporary, row["password_hash"])
        assert await world.count(StaffAccount, StaffAccount.email == person.email) == 0


# ==== B. a person with an ESTABLISHED personal account that works in another clinic ===============


async def test_b_established_account_leaves_and_returns_without_touching_the_other_clinic(world):
    x, y = await world.clinic("Clinica X"), await world.clinic("Clinica Y")
    account_id, address = await world.activated_account()
    in_x = await world.membership(x, account_id, address)
    async with world.factory() as session:
        account = await session.get(StaffAccount, account_id)
        account.preferred_user_id = in_x.id  # the clinic the person remembers is X
        await session.commit()
    await world.refresh_token_for(in_x.id)
    x_before = await world.snap(User, in_x.id)
    account_before = await world.snap(StaffAccount, account_id)

    # Y invites the address: a membership invitation (the account is established), then accepted.
    invited = await world.invite(y, email=address)
    in_y = invited.member.user_id
    row = await world.snap(User, in_y)
    assert (row["membership_pending"], row["requires_password_change"]) == (True, False)
    assert row["account_id"] == account_id and row["professional_created_by_invite"] is True
    assert await world.count(StaffMembershipInvite, StaffMembershipInvite.user_id == in_y) == 1
    accepted = await world.accept(account_id, world.invitation_token(address))
    assert accepted.id == in_y and accepted.membership_pending is False
    await world.refresh_token_for(in_y)
    assert await world.memberships(account_id) == {x.tenant_id: "active", y.tenant_id: "active"}
    in_y_row = await world.snap(User, in_y)

    assert await world.remove(y, in_y) is None

    tombstone = await world.snap(User, in_y)
    assert_tombstone(
        tombstone,
        name="Pessoa Sintetica",
        role="doctor",
        professional_id=in_y_row["professional_id"],
        version_before=in_y_row["credential_version"],
    )
    # No invitation of (account, Y) is left - not even the accepted one: UNIQUE(account, tenant)
    # would refuse the next invitation.
    assert (
        await world.count(
            StaffMembershipInvite,
            StaffMembershipInvite.account_id == account_id,
            StaffMembershipInvite.tenant_id == y.tenant_id,
        )
        == 0
    )
    # Clinic X, its row, its sessions, its agenda record and the personal account: untouched.
    assert await world.snap(User, in_x.id) == x_before
    assert await world.snap(StaffAccount, account_id) == account_before
    assert await world.memberships(account_id) == {x.tenant_id: "active"}
    async with world.factory() as session:
        revoked = {
            (await session.get(User, token.user_id)).tenant_id: token.revoked_at is not None
            for token in await session.scalars(
                select(RefreshToken).where(RefreshToken.user_id.in_([in_x.id, in_y]))
            )
        }
    assert revoked == {x.tenant_id: False, y.tenant_id: True}
    assert [(c["tenant_id"], c["active"]) for c in world.secretaria.calls] == [(y.tenant_id, False)]
    assert world.secretaria.records[in_x.professional_id] is True
    assert world.secretaria.records[in_y_row["professional_id"]] is False

    # Invited again: the unique (account, clinic) pair and the address are free; accepted again.
    again = await world.invite(y, email=address)

    new_id = again.member.user_id
    assert new_id != in_y
    renewed = await world.snap(User, new_id)
    assert (renewed["account_id"], renewed["membership_pending"]) == (account_id, True)
    assert renewed["email"] == address and renewed["removed_at"] is None
    assert await world.memberships(account_id) == {
        x.tenant_id: "active",
        y.tenant_id: "pending_invite",
    }
    accepted_again = await world.accept(account_id, world.invitation_token(address))
    assert accepted_again.id == new_id and accepted_again.membership_pending is False
    assert await world.memberships(account_id) == {x.tenant_id: "active", y.tenant_id: "active"}
    assert await world.snap(User, in_y) == tombstone  # still the old tombstone, untouched
    assert await world.snap(User, in_x.id) == x_before


async def test_b_removal_makes_the_account_forget_the_removed_clinic_only(world):
    x, y = await world.clinic("Clinica X"), await world.clinic("Clinica Y")
    account_id, address = await world.activated_account()
    in_x = await world.membership(x, account_id, address)
    in_y = await world.membership(y, account_id, address)

    async def remember(row):
        async with world.factory() as session:
            account = await session.get(StaffAccount, account_id)
            account.preferred_user_id = row.id
            await session.commit()
        return await world.snap(StaffAccount, account_id)

    # The remembered clinic is X: removing the person from Y leaves the account exactly as it was.
    before = await remember(in_x)
    assert before["preferred_user_id"] == in_x.id
    assert await world.remove(y, in_y.id) is None
    assert await world.snap(StaffAccount, account_id) == before

    # The remembered clinic is Y (a new row there, the first one is a tombstone now): removing the
    # person from Y makes the account forget it, and changes nothing else on the account.
    in_y_again = await world.membership(y, account_id, address)
    before = await remember(in_y_again)
    assert before["preferred_user_id"] == in_y_again.id
    assert await world.remove(y, in_y_again.id) is None
    after = await world.snap(StaffAccount, account_id)
    assert after["preferred_user_id"] is None
    assert {k: v for k, v in after.items() if k != "preferred_user_id"} == {
        k: v for k, v in before.items() if k != "preferred_user_id"
    }
    assert await world.memberships(account_id) == {x.tenant_id: "active"}


# ==== C. a personal account that NEVER got past its temporary password ===========================


async def test_c_a_never_activated_person_is_cancelled_and_invited_again_on_the_same_account(world):
    clinic = await world.clinic()
    address = world.address("nunca")

    first = await world.invite(clinic, email=address)

    first_id = first.member.user_id
    first_row = await world.snap(User, first_id)
    account_id = first_row["account_id"]
    assert account_id is not None
    temporary_1 = world.temporary_password(address)
    account_1 = await world.snap(StaffAccount, account_id)
    assert account_1["requires_password_change"] is True
    assert verify_password(temporary_1, account_1["password_hash"])

    assert await world.remove(clinic, first_id) is None  # "cancel the invitation"

    tombstone = await world.snap(User, first_id)
    assert_tombstone(
        tombstone,
        name="Pessoa Sintetica",
        role="doctor",
        professional_id=first_row["professional_id"],
        version_before=first_row["credential_version"],
    )
    account_2 = await world.snap(StaffAccount, account_id)
    assert account_2["requires_password_change"] is True  # still never activated ...
    assert not verify_password(temporary_1, account_2["password_hash"])  # ... but the password died
    assert account_2["temporary_password_expires_at"] <= datetime.now(UTC)
    assert account_2["credential_version"] == account_1["credential_version"] + 1
    assert account_2["email"] == address
    assert await world.count(User, User.account_id == account_id) == 0  # linked to no clinic
    assert await world.count(User, User.email == address) == 0

    second = await world.invite(clinic, email=address)  # `_invite_never_activated_account`

    second_id = second.member.user_id
    assert second_id != first_id
    row = await world.snap(User, second_id)
    assert row["account_id"] == account_id  # the SAME account
    assert (row["requires_password_change"], row["membership_pending"]) == (True, False)
    assert row["email"] == address and row["removed_at"] is None
    assert row["professional_created_by_invite"] is True
    assert row["professional_id"] != first_row["professional_id"]
    assert (
        second.member.access_status == "pending_first_access" and second.delivery_status == "sent"
    )
    temporary_2 = world.temporary_password(address)
    assert temporary_2 != temporary_1
    account_3 = await world.snap(StaffAccount, account_id)
    assert verify_password(temporary_2, account_3["password_hash"])
    assert not verify_password(temporary_1, account_3["password_hash"])
    assert account_3["credential_version"] == account_2["credential_version"] + 1
    assert abs(
        account_3["temporary_password_expires_at"] - (datetime.now(UTC) + timedelta(hours=72))
    ) < timedelta(minutes=2)
    assert await world.snap(User, first_id) == tombstone
    assert await world.count(StaffAccount, StaffAccount.email == address) == 1  # still one account

    # The invitee really gets in: the old password is refused, the new one opens first access, a
    # password is chosen, and the account's own login lists the new clinic row.
    async with world.http() as client:
        old = await client.post(
            "/auth/account/login", json={"email": address, "password": temporary_1}
        )
        assert old.status_code == 401
        login = await client.post(
            "/auth/account/login", json={"email": address, "password": temporary_2}
        )
        assert login.status_code == 200, login.text
        assert login.json()["requires_password_change"] is True
        done = await client.post(
            "/auth/first-access/complete",
            headers=bearer(login.json()["access_token"]),
            json={"new_password": NEW_PASSWORD},
        )
        assert done.status_code == 200, done.text
        final = await client.post(
            "/auth/account/login", json={"email": address, "password": NEW_PASSWORD}
        )
        assert final.status_code == 200, final.text
        assert [m["user_id"] for m in final.json()["memberships"]] == [str(second_id)]
        assert [m["status"] for m in final.json()["memberships"]] == ["active"]
    assert (await world.snap(StaffAccount, account_id))["requires_password_change"] is False


@dataclass
class Stranded:
    """A NEW address invited by two clinics before it entered either, then clinic 1 gave up."""

    clinic_1: Clinic
    clinic_2: Clinic
    address: str
    account_id: UUID
    temporary: str
    first_id: UUID
    second_id: UUID


async def two_clinics_then_the_first_gives_up(world, how) -> Stranded:
    """Clinic 1 invites a new address (first access, temporary password); clinic 2 invites it too
    (the account is not activated yet and already has a row, so clinic 2 can only send a
    MEMBERSHIP invitation); then clinic 1 cancels its invitation (`how="remove"`) or revokes it."""
    clinic_1, clinic_2 = await world.clinic("Clinica Um"), await world.clinic("Clinica Dois")
    address = world.address("preso")
    first = await world.invite(clinic_1, email=address)
    temporary = world.temporary_password(address)
    second = await world.invite(clinic_2, email=address)
    account_id = (await world.snap(User, first.member.user_id))["account_id"]
    waiting = await world.snap(User, second.member.user_id)
    assert (waiting["membership_pending"], waiting["requires_password_change"]) == (True, False)
    assert waiting["account_id"] == account_id
    if how == "remove":
        assert await world.remove(clinic_1, first.member.user_id) is None
    else:
        assert (await world.revoke(clinic_1, first.member.user_id)).access_status == "revoked"
    return Stranded(
        clinic_1,
        clinic_2,
        address,
        account_id,
        temporary,
        first.member.user_id,
        second.member.user_id,
    )


# DEFECT: when the first of two clinics cancels (or revokes) a new person's invitation, the
# temporary password that the second clinic is still waiting on stops opening the login. This is
# the finding "D1" of docs/CHECKPOINT_equipe_remocao.md (known, left unfixed on purpose): these two
# cases prove that it reproduces on PostgreSQL too. Integrator ruling: marked xfail(strict) so the
# opt-in run stays green while D1 is open; the day D1 is fixed they XPASS, strict turns that into a
# failure, and the mark must be removed (the assertion may also need to change with the fix chosen).
@pytest.mark.xfail(
    strict=True,
    reason="D1 known limit (docs/CHECKPOINT_equipe_remocao.md): the second clinic's invitation is "
    "stranded when the first one cancels or revokes; left unfixed on purpose in TASK-124",
)
@pytest.mark.parametrize("how", ["remove", "revoke"])
async def test_c_d1_cancelling_the_first_invitation_strands_the_second_clinics_invitation(
    world, how
):
    """The same new address is invited by clinic 1 (first access, temporary password) and then by
    clinic 2 (the account is not activated and already has a row, so clinic 2 gets a MEMBERSHIP
    invitation, which nobody can accept until the account has chosen a password). Clinic 1 then
    cancels its invitation (`remove_member`) or revokes the access (`revoke_member_access`).

    The temporary password is kept alive (the account still has a row, clinic 2's) - but that row
    is `membership_pending`, not `requires_password_change`, and `/auth/account/login` looks for
    the first-access row only. So the account says "temporary password still valid" and the login
    answers 401: the person can never finish first access, hence never accept clinic 2's
    invitation (`accept_invitation` refuses a never-activated account too). What must hold: the
    person the second clinic is waiting for can log in with the temporary password they were sent
    (SPEC 5: "o convidado nunca conseguir entrar")."""
    s = await two_clinics_then_the_first_gives_up(world, how)

    account = await world.snap(StaffAccount, s.account_id)
    carriers = await world.users_of(
        User.account_id == s.account_id,
        User.requires_password_change.is_(True),
        User.access_revoked_at.is_(None),
        User.removed_at.is_(None),
    )
    async with world.http() as client:
        login = await client.post(
            "/auth/account/login", json={"email": s.address, "password": s.temporary}
        )
    still_valid = verify_password(s.temporary, account["password_hash"])
    hours_left = (
        account["temporary_password_expires_at"] - datetime.now(UTC)
    ).total_seconds() / 3600
    note(
        f"D1 after {how}: account still requires its first password="
        f"{account['requires_password_change']}, temporary password still verifies={still_valid} "
        f"({hours_left:.1f} h left), live rows carrying the first access={len(carriers)}, "
        f"login with it answers {login.status_code}"
    )
    assert login.status_code == 200, (
        f"the temporary password still verifies={still_valid} ({hours_left:.1f} h left) and "
        f"clinic 2 is waiting for this person, but no live row carries the first access "
        f"({len(carriers)} found) and the login answers {login.status_code}"
    )


@pytest.mark.parametrize("how", ["remove", "revoke"])
async def test_c_d1_the_documented_way_out_works_forgot_password_then_accept(world, how):
    """The way out that CHECKPOINT gives for D1 - "esqueci minha senha" and then accept the
    invitation - really works on PostgreSQL: the recovery code is accepted for a never-activated
    account, the reset activates it, and clinic 2's invitation can then be accepted."""
    s = await two_clinics_then_the_first_gives_up(world, how)
    other_clinic = {s.clinic_2.tenant_id: "pending_invite"}
    if how == "revoke":
        other_clinic[s.clinic_1.tenant_id] = "revoked"
    assert await world.memberships(s.account_id) == other_clinic

    async with world.factory() as session:
        account = await find_account(session, s.address)
        issued = await issue_code(session, account)
    assert issued, "no recovery code was issued to a never-activated account"
    async with world.factory() as session:
        account = await find_account(session, s.address)
        token = await verify_code(session, account, issued[1])
    assert token, "the e-mailed recovery code was refused"
    async with world.factory() as session:
        account = await find_reset_account(session, token)
        assert await complete_reset(session, account, token, NEW_PASSWORD) is not None
    account = await world.snap(StaffAccount, s.account_id)
    assert account["requires_password_change"] is False
    assert verify_password(NEW_PASSWORD, account["password_hash"])
    assert not verify_password(s.temporary, account["password_hash"])

    accepted = await world.accept(s.account_id, world.invitation_token(s.address))

    assert accepted.id == s.second_id and accepted.membership_pending is False
    assert await world.memberships(s.account_id) == {**other_clinic, s.clinic_2.tenant_id: "active"}
    async with world.http() as client:
        login = await client.post(
            "/auth/account/login", json={"email": s.address, "password": NEW_PASSWORD}
        )
    assert login.status_code == 200, login.text


# ==== D. a doctor who has entered: revoke, restore ===============================================


async def test_d_revoke_and_restore_hide_and_show_the_agenda_record_of_that_clinic_only(world):
    x, y = await world.clinic("Clinica X"), await world.clinic("Clinica Y")
    account_id, address = await world.activated_account()
    in_x = await world.membership(x, account_id, address)
    in_y = await world.membership(y, account_id, address)
    for person in (in_x, in_y):
        await world.refresh_token_for(person.id)
    x_before = await world.snap(User, in_x.id)
    account_before = await world.snap(StaffAccount, account_id)
    y_before = await world.snap(User, in_y.id)

    revoked = await world.revoke(y, in_y.id)

    assert revoked.access_status == "revoked"
    row = await world.snap(User, in_y.id)
    assert row["access_revoked_at"] is not None
    assert row["professional_hidden_at"] == row["access_revoked_at"]  # the mark: THIS call hid it
    assert row["removed_at"] is None
    assert row["credential_version"] == y_before["credential_version"] + 1
    assert world.secretaria.calls == [
        {
            "tenant_id": y.tenant_id,
            "professional_id": in_y.professional_id,
            "active": False,
            "only_if_unconfigured_invitee": False,
        }
    ]
    assert world.secretaria.records[in_y.professional_id] is False
    async with world.factory() as session:
        sessions = {
            (await session.get(User, token.user_id)).tenant_id: token.revoked_at is not None
            for token in await session.scalars(
                select(RefreshToken).where(RefreshToken.user_id.in_([in_x.id, in_y.id]))
            )
        }
    assert sessions == {x.tenant_id: False, y.tenant_id: True}
    assert await world.snap(User, in_x.id) == x_before
    assert await world.memberships(account_id) == {x.tenant_id: "active", y.tenant_id: "revoked"}

    restored = await world.restore(y, in_y.id, revoked.access_version)

    assert restored.access_status == "active" and restored.professional_reactivation is None
    row = await world.snap(User, in_y.id)
    assert row["access_revoked_at"] is None and row["professional_hidden_at"] is None
    assert row["credential_version"] == y_before["credential_version"] + 2
    assert [
        (c["tenant_id"], c["professional_id"], c["active"]) for c in world.secretaria.calls
    ] == [
        (y.tenant_id, in_y.professional_id, False),
        (y.tenant_id, in_y.professional_id, True),
    ]
    assert world.secretaria.records[in_y.professional_id] is True
    assert world.secretaria.records[in_x.professional_id] is True
    assert await world.snap(User, in_x.id) == x_before
    assert await world.snap(StaffAccount, account_id) == account_before
    assert await world.memberships(account_id) == {x.tenant_id: "active", y.tenant_id: "active"}
    assert world.mail.calls == []  # nobody was e-mailed by revoking or giving the access back


# ==== E. locks and concurrency ===================================================================


@pytest.mark.parametrize("shape", ["personal_account", "legacy_without_account"])
async def test_e1_two_removals_of_the_same_person_act_once(world, shape):
    clinic = await world.clinic()
    person = await (
        world.person(clinic) if shape == "personal_account" else world.legacy_person(clinic)
    )
    before = await world.snap(User, person.id)
    world.secretaria.active_delay = SLOW

    first, second, picture = await overlap(
        world,
        world.remove(clinic, person.id),
        world.remove(clinic, person.id),
        entered=world.secretaria.active_entered,
    )

    note(
        f"E1 {shape}: {first.says()} | {second.says()} | rival waited="
        f"{second.finished - second.started:.2f}s | {who_waits(picture)}"
    )
    assert_no_database_error(first, second)
    assert first.ok and second.ok and first.value is None and second.value is None
    assert len(world.secretaria.calls) == 1  # the second one saw the tombstone and did nothing
    assert_tombstone(
        await world.snap(User, person.id),
        name=person.name,
        role="doctor",
        professional_id=person.professional_id,
        version_before=before["credential_version"],
        bump=1,  # acted ONCE
    )
    assert second.finished >= world.secretaria.exit_time("active")  # it really waited its turn
    assert parked_holders_blocking_others(picture)  # ... behind a transaction parked in the call


@pytest.mark.parametrize("holder", ["remove", "revoke", "invite"])
async def test_e2_an_invitation_and_a_removal_of_someone_else_take_turns_in_the_clinic(
    world, holder
):
    clinic = await world.clinic()
    leaving = await world.person(clinic)
    newcomer = world.address("recem")
    before = await world.snap(User, leaving.id)
    if holder == "invite":
        world.secretaria.create_delay = SLOW
        gate, call = world.secretaria.create_entered, "create"
        first = world.invite(clinic, email=newcomer, name="Pessoa Recem Chegada")
        rival = world.remove(clinic, leaving.id)
    else:
        world.secretaria.active_delay = SLOW
        gate, call = world.secretaria.active_entered, "active"
        first = (
            world.remove(clinic, leaving.id)
            if holder == "remove"
            else world.revoke(clinic, leaving.id)
        )
        rival = world.invite(clinic, email=newcomer, name="Pessoa Recem Chegada")

    one, two, picture = await overlap(world, first, rival, entered=gate)

    note(
        f"E2 {holder}-holds: {one.says()} | {two.says()} | rival waited="
        f"{two.finished - two.started:.2f}s | {who_waits(picture)}"
    )
    assert_no_database_error(one, two)
    assert one.ok and two.ok
    invited_rows = await world.users_of(User.email == newcomer)
    assert len(invited_rows) == 1
    assert (invited_rows[0]["requires_password_change"], invited_rows[0]["removed_at"]) == (
        True,
        None,
    )
    assert invited_rows[0]["tenant_id"] == clinic.tenant_id
    assert len(world.secretaria.created) == 1
    leaving_row = await world.snap(User, leaving.id)
    if holder == "revoke":
        assert leaving_row["access_revoked_at"] is not None and leaving_row["removed_at"] is None
    else:
        assert_tombstone(
            leaving_row,
            name=leaving.name,
            role="doctor",
            professional_id=leaving.professional_id,
            version_before=before["credential_version"],
        )
    assert world.secretaria.records[leaving.professional_id] is False
    # Whoever came second finished after the first one was out of the secretarIA call.
    assert two.finished >= world.secretaria.exit_time(call)
    assert parked_holders_blocking_others(picture)


async def test_e3_a_removal_waits_for_a_revocation_in_flight(world):
    clinic = await world.clinic()
    person = await world.person(clinic)
    before = await world.snap(User, person.id)
    world.secretaria.active_delay = SLOW

    revoke, remove, picture = await overlap(
        world,
        world.revoke(clinic, person.id),
        world.remove(clinic, person.id),
        entered=world.secretaria.active_entered,
    )

    note(
        f"E3 revoke-then-remove: {revoke.says()} | {remove.says()} | rival waited="
        f"{remove.finished - remove.started:.2f}s | {who_waits(picture)}"
    )
    assert_no_database_error(revoke, remove)
    assert revoke.ok and revoke.value.access_status == "revoked"
    assert remove.ok and remove.value is None
    row = await world.snap(User, person.id)
    assert_tombstone(
        row,
        name=person.name,
        role="doctor",
        professional_id=person.professional_id,
        version_before=before["credential_version"],
        bump=2,  # the revocation, then the removal
    )
    assert row["access_revoked_at"] < row["removed_at"]  # the revocation date is kept
    assert [c["active"] for c in world.secretaria.calls] == [False, False]
    assert world.secretaria.records[person.professional_id] is False
    assert remove.finished >= world.secretaria.exit_time("active")


async def test_e3_a_revocation_that_arrives_during_a_removal_is_refused_cleanly(world):
    clinic = await world.clinic()
    person = await world.person(clinic)
    before = await world.snap(User, person.id)
    world.secretaria.active_delay = SLOW

    remove, revoke, picture = await overlap(
        world,
        world.remove(clinic, person.id),
        world.revoke(clinic, person.id),
        entered=world.secretaria.active_entered,
    )

    note(
        f"E3 remove-then-revoke: {remove.says()} | {revoke.says()} | rival waited="
        f"{revoke.finished - revoke.started:.2f}s | {who_waits(picture)}"
    )
    assert remove.ok and remove.value is None
    assert revoke.business() == (404, "Team member not found")
    assert len(world.secretaria.calls) == 1
    assert_tombstone(
        await world.snap(User, person.id),
        name=person.name,
        role="doctor",
        professional_id=person.professional_id,
        version_before=before["credential_version"],
    )
    assert world.secretaria.records[person.professional_id] is False
    assert revoke.finished >= world.secretaria.exit_time("active")
    assert parked_holders_blocking_others(picture)


async def test_e3_a_removal_waits_for_the_second_phase_of_a_restore(world):
    clinic = await world.clinic()
    person = await world.person(clinic)
    before = await world.snap(User, person.id)
    revoked = await world.revoke(clinic, person.id)
    world.secretaria.active_delay = SLOW

    restore, remove, picture = await overlap(
        world,
        world.restore(clinic, person.id, revoked.access_version),
        world.remove(clinic, person.id),
        entered=world.secretaria.active_entered,  # the restore's call that shows the doctor again
    )

    note(
        f"E3 restore-phase2-then-remove: {restore.says()} | {remove.says()} | rival waited="
        f"{remove.finished - remove.started:.2f}s | {who_waits(picture)}"
    )
    assert_no_database_error(restore, remove)
    assert restore.ok and restore.value.access_status == "active"
    assert restore.value.professional_reactivation is None
    assert remove.ok and remove.value is None
    assert [c["active"] for c in world.secretaria.calls] == [False, True, False]
    assert world.secretaria.records[person.professional_id] is False  # the last word is the removal
    assert_tombstone(
        await world.snap(User, person.id),
        name=person.name,
        role="doctor",
        professional_id=person.professional_id,
        version_before=before["credential_version"],
        bump=3,  # revoke, restore, remove
    )
    assert remove.finished >= world.secretaria.exit_time("active")


async def test_e3_a_restore_that_arrives_during_a_removal_is_refused_cleanly(world):
    clinic = await world.clinic()
    person = await world.person(clinic)
    before = await world.snap(User, person.id)
    revoked = await world.revoke(clinic, person.id)
    world.secretaria.active_delay = SLOW

    remove, restore, picture = await overlap(
        world,
        world.remove(clinic, person.id),
        world.restore(clinic, person.id, revoked.access_version),
        entered=world.secretaria.active_entered,
    )

    note(
        f"E3 remove-then-restore: {remove.says()} | {restore.says()} | rival waited="
        f"{restore.finished - restore.started:.2f}s | {who_waits(picture)}"
    )
    assert remove.ok and remove.value is None
    assert restore.business() == (404, "Team member not found")
    assert [c["active"] for c in world.secretaria.calls] == [False, False]
    assert world.secretaria.records[person.professional_id] is False
    assert_tombstone(
        await world.snap(User, person.id),
        name=person.name,
        role="doctor",
        professional_id=person.professional_id,
        version_before=before["credential_version"],
        bump=2,
    )
    assert restore.finished >= world.secretaria.exit_time("active")


async def test_e3_two_revocations_at_once_call_secretaria_once(world):
    clinic = await world.clinic()
    person = await world.person(clinic)
    before = await world.snap(User, person.id)
    world.secretaria.active_delay = SLOW

    first, second, picture = await overlap(
        world,
        world.revoke(clinic, person.id),
        world.revoke(clinic, person.id),
        entered=world.secretaria.active_entered,
    )

    note(f"E3 revoke+revoke: {first.says()} | {second.says()}")
    assert_no_database_error(first, second)
    assert first.ok and second.ok
    assert first.value.access_status == second.value.access_status == "revoked"
    assert len(world.secretaria.calls) == 1
    row = await world.snap(User, person.id)
    assert row["credential_version"] == before["credential_version"] + 1  # revoked once
    assert row["professional_hidden_at"] is not None


async def test_e3_two_restores_at_once_show_the_doctor_once(world):
    clinic = await world.clinic()
    person = await world.person(clinic)
    before = await world.snap(User, person.id)
    revoked = await world.revoke(clinic, person.id)
    world.secretaria.active_delay = SLOW

    first, second, picture = await overlap(
        world,
        world.restore(clinic, person.id, revoked.access_version),
        world.restore(clinic, person.id, revoked.access_version),
        entered=world.secretaria.active_entered,
    )

    note(
        f"E3 restore+restore: {first.says()} | {second.says()} | rival waited="
        f"{second.finished - second.started:.2f}s | {who_waits(picture)}"
    )
    assert_no_database_error(first, second)
    assert first.ok and second.ok
    assert first.value.access_status == second.value.access_status == "active"
    assert [c["active"] for c in world.secretaria.calls] == [False, True]
    row = await world.snap(User, person.id)
    assert row["access_revoked_at"] is None and row["professional_hidden_at"] is None
    assert row["credential_version"] == before["credential_version"] + 2  # one revoke, one restore
    assert world.secretaria.records[person.professional_id] is True


async def test_e3_a_removal_between_the_two_phases_of_a_restore_leaves_the_doctor_hidden(world):
    clinic = await world.clinic()
    person = await world.person(clinic)
    revoked = await world.revoke(clinic, person.id)

    async with world.factory() as session:  # phase 1: the access comes back
        member = await team._restore_access(
            session, clinic.principal, person.id, revoked.access_version
        )
    assert member.access_status == "active"
    assert await world.remove(clinic, person.id) is None  # ... the removal slips in ...
    async with world.factory() as session:  # ... phase 2 finds a removed person and does nothing
        result = await team.reactivate_hidden_professional(session, clinic.tenant_id, member)

    assert result.professional_reactivation is None
    assert [c["active"] for c in world.secretaria.calls] == [False, False]  # never shown again
    assert world.secretaria.records[person.professional_id] is False


async def test_e3_a_revocation_between_the_two_phases_of_a_restore_keeps_the_mark(world):
    clinic = await world.clinic()
    person = await world.person(clinic)
    revoked = await world.revoke(clinic, person.id)
    async with world.factory() as session:
        member = await team._restore_access(
            session, clinic.principal, person.id, revoked.access_version
        )

    again = await world.revoke(clinic, person.id)  # revoked again before phase 2
    async with world.factory() as session:
        result = await team.reactivate_hidden_professional(session, clinic.tenant_id, member)

    assert result.professional_reactivation is None
    assert world.secretaria.records[person.professional_id] is False
    assert (await world.snap(User, person.id))[
        "professional_hidden_at"
    ] is not None  # mark survives
    restored = await world.restore(clinic, person.id, again.access_version)  # a later restore
    assert restored.access_status == "active"
    assert world.secretaria.records[person.professional_id] is True
    assert (await world.snap(User, person.id))["professional_hidden_at"] is None


@pytest.mark.parametrize("head_start", [0.0, 0.01, 0.05])
@pytest.mark.parametrize("first_to_start", ["remove", "invite"])
async def test_e4_cancelling_an_invitation_while_the_same_address_is_invited_again(
    world, first_to_start, head_start
):
    clinic = await world.clinic()
    address = world.address("corrida")
    invited = await world.invite(clinic, email=address)
    cancelled = invited.member.user_id
    before = await world.snap(User, cancelled)
    account_id = before["account_id"]
    temporary_1 = world.temporary_password(address)
    remove = world.remove(clinic, cancelled)
    reinvite = world.invite(clinic, email=address)

    if first_to_start == "remove":
        removal, invitation = await staggered(world, remove, reinvite, head_start)
    else:
        invitation, removal = await staggered(world, reinvite, remove, head_start)

    note(
        f"E4 same clinic, {first_to_start} first (+{head_start}s): {removal.says()} | "
        f"{invitation.says()}"
    )
    assert_no_database_error(removal, invitation)
    assert removal.ok and removal.value is None
    assert invitation.ok or invitation.business() == (409, "email_already_registered")
    assert_tombstone(
        await world.snap(User, cancelled),
        name="Pessoa Sintetica",
        role="doctor",
        professional_id=before["professional_id"],
        version_before=before["credential_version"],
    )
    account = await world.snap(StaffAccount, account_id)
    live = await world.users_of(User.email == address)
    assert not verify_password(temporary_1, account["password_hash"])  # the cancelled one is dead
    if invitation.ok:
        assert len(live) == 1 and live[0]["id"] != cancelled
        assert (live[0]["account_id"], live[0]["requires_password_change"]) == (account_id, True)
        assert verify_password(world.temporary_password(address), account["password_hash"])
        assert await world.count(StaffAccount, StaffAccount.email == address) == 1
    else:
        assert live == []  # the invitation was refused before the removal: nothing half done


@pytest.mark.parametrize("holder", ["remove", "invite"])
async def test_e4_cancelling_in_one_clinic_while_another_clinic_invites_the_same_address(
    world, holder
):
    clinic_1, clinic_2 = await world.clinic("Clinica Um"), await world.clinic("Clinica Dois")
    address = world.address("duas")
    invited = await world.invite(clinic_1, email=address)
    cancelled = invited.member.user_id
    before = await world.snap(User, cancelled)
    account_id = before["account_id"]
    temporary_1 = world.temporary_password(address)
    if holder == "remove":
        world.secretaria.active_delay = SLOW
        gate, call = world.secretaria.active_entered, "active"
        first = world.remove(clinic_1, cancelled)
        rival = world.invite(clinic_2, email=address)
    else:
        world.secretaria.create_delay = SLOW
        gate, call = world.secretaria.create_entered, "create"
        first = world.invite(clinic_2, email=address)
        rival = world.remove(clinic_1, cancelled)

    one, two, picture = await overlap(world, first, rival, entered=gate)

    note(
        f"E4 two clinics, {holder} holds: {one.says()} | {two.says()} | rival waited="
        f"{two.finished - two.started:.2f}s | {who_waits(picture)}"
    )
    assert_no_database_error(one, two)
    assert one.ok and two.ok
    assert_tombstone(
        await world.snap(User, cancelled),
        name="Pessoa Sintetica",
        role="doctor",
        professional_id=before["professional_id"],
        version_before=before["credential_version"],
    )
    live = await world.users_of(User.email == address)
    assert [(row["tenant_id"], row["account_id"]) for row in live] == [
        (clinic_2.tenant_id, account_id)
    ]
    # Whichever order the locks were taken in, the invitee ends with ONE working first access.
    assert (live[0]["requires_password_change"], live[0]["membership_pending"]) == (True, False)
    account = await world.snap(StaffAccount, account_id)
    assert not verify_password(temporary_1, account["password_hash"])
    assert verify_password(world.temporary_password(address), account["password_hash"])
    assert await world.count(StaffAccount, StaffAccount.email == address) == 1
    if holder == "remove":
        # The removal holds the personal account's lock while it waits for secretarIA, so the OTHER
        # clinic's invitation of the same address queues behind it - and goes on afterwards.
        assert two.finished >= world.secretaria.exit_time(call)
        assert parked_holders_blocking_others(picture)


async def test_e4_two_clinics_inviting_a_cancelled_address_at_once_leave_no_one_stranded(world):
    clinic_1 = await world.clinic("Clinica Um")
    clinic_2, clinic_3 = await world.clinic("Clinica Dois"), await world.clinic("Clinica Tres")
    address = world.address("alvo")
    invited = await world.invite(clinic_1, email=address)
    account_id = (await world.snap(User, invited.member.user_id))["account_id"]
    temporary_1 = world.temporary_password(address)
    assert await world.remove(clinic_1, invited.member.user_id) is None
    # Both invitations sit inside the (slow) agenda call, each holding its own clinic, when they
    # reach for the same personal account.
    world.secretaria.create_delay = 0.4

    two, three = await finish(
        world,
        [
            asyncio.create_task(timed("clinic 2", world.invite(clinic_2, email=address))),
            asyncio.create_task(timed("clinic 3", world.invite(clinic_3, email=address))),
        ],
    )

    note(f"E4 double re-invite: {two.says()} | {three.says()}")
    assert_no_database_error(two, three)
    assert two.ok and three.ok
    rows = await world.users_of(User.account_id == account_id)
    assert len(rows) == 2
    carriers = [row for row in rows if row["requires_password_change"]]
    waiting = [row for row in rows if row["membership_pending"]]
    assert len(carriers) == 1 and len(waiting) == 1 and carriers[0]["id"] != waiting[0]["id"]
    account = await world.snap(StaffAccount, account_id)
    temporary_2 = world.temporary_password(address)
    assert verify_password(temporary_2, account["password_hash"])
    assert not verify_password(temporary_1, account["password_hash"])
    # And the person gets into both: first access in one clinic, then the other invitation.
    async with world.http() as client:
        login = await client.post(
            "/auth/account/login", json={"email": address, "password": temporary_2}
        )
        assert login.status_code == 200, login.text
        done = await client.post(
            "/auth/first-access/complete",
            headers=bearer(login.json()["access_token"]),
            json={"new_password": NEW_PASSWORD},
        )
        assert done.status_code == 200, done.text
    accepted = await world.accept(account_id, world.invitation_token(address))
    assert accepted.id == waiting[0]["id"]
    assert set((await world.memberships(account_id)).values()) == {"active"}
    assert len(await world.memberships(account_id)) == 2


@pytest.mark.parametrize("first_to_start", ["complete", "remove"])
@pytest.mark.parametrize("head_start", [0.0, 0.05])
async def test_e5_choosing_the_password_while_the_invitation_is_cancelled(
    world, first_to_start, head_start
):
    clinic = await world.clinic()
    address = world.address("senha")
    invited = await world.invite(clinic, email=address)
    cancelled = invited.member.user_id
    before = await world.snap(User, cancelled)
    account_id = before["account_id"]
    temporary = world.temporary_password(address)
    async with world.http() as client:
        login = await client.post(
            "/auth/account/login", json={"email": address, "password": temporary}
        )
        assert login.status_code == 200, login.text
        complete = client.post(
            "/auth/account/first-access/complete",
            headers=bearer(login.json()["access_token"]),
            json={"new_password": NEW_PASSWORD},
        )
        remove = world.remove(clinic, cancelled)
        if first_to_start == "complete":
            completion, removal = await staggered(world, complete, remove, head_start)
        else:
            removal, completion = await staggered(world, remove, complete, head_start)

        note(
            f"E5 {first_to_start} first (+{head_start}s): {removal.says()} | "
            f"{completion.says()} status="
            f"{getattr(completion.value, 'status_code', None)}"
        )
        assert_no_database_error(removal, completion)
        assert removal.ok and removal.value is None
        assert completion.ok and completion.value.status_code in (200, 401), completion.says()
        assert_tombstone(
            await world.snap(User, cancelled),
            name="Pessoa Sintetica",
            role="doctor",
            professional_id=before["professional_id"],
            version_before=before["credential_version"],
            # Choosing the password is one more generation of the row when it got in first.
            bump=2 if completion.value.status_code == 200 else 1,
        )
        account = await world.snap(StaffAccount, account_id)
        assert await world.count(User, User.account_id == account_id) == 0
        if completion.value.status_code == 200:
            # The person got in first: the account is theirs now, with no clinic to enter.
            assert account["requires_password_change"] is False
            assert verify_password(NEW_PASSWORD, account["password_hash"])
            final = await client.post(
                "/auth/account/login", json={"email": address, "password": NEW_PASSWORD}
            )
            assert final.status_code == 200 and final.json()["memberships"] == []
        else:
            # The cancellation won: the password was NOT set and the temporary one is dead.
            assert account["requires_password_change"] is True
            assert not verify_password(NEW_PASSWORD, account["password_hash"])
            assert not verify_password(temporary, account["password_hash"])


async def test_e4_two_clinics_inviting_the_same_brand_new_address_at_once(world):
    """Nobody has this address yet and two clinics invite it at the same moment, each inside the
    agenda call when the other starts. The database arbitrates (the partial unique index on
    unlinked addresses, the account's unique address, the 0032 trigger's advisory lock): one clinic
    gets the first access and the other is refused cleanly (or becomes a membership invitation);
    never a crash, never two accounts, never two first accesses."""
    clinic_1, clinic_2 = await world.clinic("Clinica Um"), await world.clinic("Clinica Dois")
    address = world.address("simultanea")
    world.secretaria.create_delay = 0.4

    one, two = await finish(
        world,
        [
            asyncio.create_task(timed("clinic 1", world.invite(clinic_1, email=address))),
            asyncio.create_task(timed("clinic 2", world.invite(clinic_2, email=address))),
        ],
    )

    rows = await world.users_of(User.email == address)
    created = {made["professional_id"] for made in world.secretaria.created}
    orphans = created - {row["professional_id"] for row in rows}
    note(
        f"E4 same brand-new address at once: {one.says()} | {two.says()} | agenda records created="
        f"{len(created)}, left with nobody behind them={len(orphans)}"
    )
    assert_no_database_error(one, two)
    assert one.ok or two.ok
    for outcome in (one, two):
        assert outcome.ok or outcome.business() == (409, "email_already_registered"), outcome.says()
    assert await world.count(StaffAccount, StaffAccount.email == address) == 1
    assert len({row["account_id"] for row in rows}) == 1 and rows[0]["account_id"] is not None
    assert len([row for row in rows if row["requires_password_change"]]) == 1
    assert len(world.mails(address, "staff_temporary_password")) == 1


@pytest.mark.parametrize("first_to_start", ["accept", "remove"])
@pytest.mark.parametrize("head_start", [0.0, 0.03])
async def test_e8_accepting_an_invitation_while_it_is_cancelled(world, first_to_start, head_start):
    """`accept_invitation` takes account -> invitation -> row (no clinic lock); the removal takes
    account -> clinic -> row. Whichever gets the account first, the end is the same: a tombstone
    and no membership in that clinic (the acceptance either happened and was undone by the removal,
    or was refused because the invitation is gone)."""
    x, y = await world.clinic("Clinica X"), await world.clinic("Clinica Y")
    account_id, address = await world.activated_account()
    in_x = await world.membership(x, account_id, address)
    invited = await world.invite(y, email=address)
    pending = invited.member.user_id
    token = world.invitation_token(address)
    before = await world.snap(User, pending)
    x_before = await world.snap(User, in_x.id)
    accept, remove = world.accept(account_id, token), world.remove(y, pending)
    if first_to_start == "accept":
        acceptance, removal = await staggered(world, accept, remove, head_start)
    else:
        removal, acceptance = await staggered(world, remove, accept, head_start)

    note(
        f"E8 {first_to_start} first (+{head_start}s): removal {removal.says()} | "
        f"acceptance {acceptance.says()}"
    )
    assert_no_database_error(removal, acceptance)
    assert removal.ok and removal.value is None
    assert acceptance.ok or acceptance.business() == (404, "membership_invite_not_found")
    tombstone = await world.snap(User, pending)
    assert_is_tombstone(tombstone)
    assert tombstone["professional_id"] == before["professional_id"]
    assert await world.memberships(account_id) == {x.tenant_id: "active"}
    assert (
        await world.count(StaffMembershipInvite, StaffMembershipInvite.account_id == account_id)
        == 0
    )
    assert await world.snap(User, in_x.id) == x_before
    assert [c["active"] for c in world.secretaria.calls if c["tenant_id"] == y.tenant_id] == [False]


async def test_e6_resending_the_first_access_while_the_invitation_is_cancelled(world):
    """`resend_member_first_access` takes account -> clinic -> row, like the removal. A resend that
    arrives while the removal holds them must find a tombstone (clean 404) and must not bring the
    cancelled temporary password back to life, nor send it by e-mail."""
    clinic = await world.clinic()
    address = world.address("reenvio")
    invited = await world.invite(clinic, email=address)
    cancelled = invited.member.user_id
    before = await world.snap(User, cancelled)
    account_id = before["account_id"]
    temporary = world.temporary_password(address)
    assert len(world.mails(address, "staff_temporary_password")) == 1
    world.secretaria.active_delay = SLOW

    removal, resend, picture = await overlap(
        world,
        world.remove(clinic, cancelled),
        world.resend(clinic, cancelled),
        entered=world.secretaria.active_entered,
    )

    note(
        f"E6 remove-then-resend: {removal.says()} | {resend.says()} | rival waited="
        f"{resend.finished - resend.started:.2f}s | {who_waits(picture)}"
    )
    assert removal.ok and removal.value is None
    assert resend.business() == (404, "Team member not found")
    assert resend.finished >= world.secretaria.exit_time("active")
    assert parked_holders_blocking_others(picture)
    assert_tombstone(
        await world.snap(User, cancelled),
        name="Pessoa Sintetica",
        role="doctor",
        professional_id=before["professional_id"],
        version_before=before["credential_version"],
    )
    account = await world.snap(StaffAccount, account_id)
    assert not verify_password(temporary, account["password_hash"])
    assert account["temporary_password_expires_at"] <= datetime.now(UTC)
    assert len(world.mails(address, "staff_temporary_password")) == 1  # no second e-mail went out


HAMMER_ROUNDS = 40


async def test_e7_a_random_hammer_on_two_clinics_finds_no_deadlock_and_no_broken_state(world):
    """The pairs above, shuffled. In each round two to four operations (remove, revoke, restore,
    invite, resend) start within a few milliseconds of each other, against the same two clinics,
    the same people and the same few addresses: one person works in both clinics, one new address
    is invited by both. A fixed seed and 40 rounds. Any operation may be refused the clean way
    (404, 409, ...); none may crash, deadlock or hang. Afterwards the database has to be coherent:
    every tombstone has the tombstone shape, nobody revoked or removed keeps a live session, no
    invitation points at a removed row, an account without any row has no usable temporary
    password, and what the (fake) secretarIA offers matches who is revoked, removed or active."""
    rng = random.Random(20261214)
    world.secretaria.active_delay = 0.03
    world.secretaria.create_delay = 0.03
    clinic_1, clinic_2 = await world.clinic("Martelo Um"), await world.clinic("Martelo Dois")
    clinics = {clinic_1.tenant_id: clinic_1, clinic_2.tenant_id: clinic_2}
    shared_account, shared = await world.activated_account("compartilhada")
    away_account, away = await world.activated_account("distante")
    entered = [
        await world.membership(clinic_1, shared_account, shared),
        await world.membership(clinic_2, shared_account, shared),
        await world.person(clinic_1, label="dr1"),
        await world.person(clinic_1, label="dr2"),
        await world.legacy_person(clinic_2),
    ]
    for person in entered:
        await world.refresh_token_for(person.id)
    brand_new = [world.address("novo") for _ in range(3)]
    await world.invite(clinic_1, email=brand_new[0])
    await world.invite(clinic_2, email=brand_new[0])  # the same new person, in two clinics
    await world.invite(clinic_1, email=brand_new[1])
    addresses = [shared, away, *brand_new]
    kinds = ["remove"] * 3 + ["revoke"] * 2 + ["restore"] * 2 + ["invite"] * 4 + ["resend"] * 2
    tally: Counter = Counter()
    crashes: list[str] = []

    for round_number in range(HAMMER_ROUNDS):
        await world.reset_rate_limits()
        live = await world.users_of(
            User.tenant_id.in_(list(clinics)), User.removed_at.is_(None), User.is_owner.is_(False)
        )
        tasks = []
        for _ in range(rng.randint(2, 4)):
            kind = rng.choice(kinds)
            delay = rng.choice([0.0, 0.0, 0.005, 0.02, 0.05])
            if kind == "invite" or not live:
                kind = "invite"
                operation = world.invite(
                    rng.choice([clinic_1, clinic_2]), email=rng.choice(addresses)
                )
            else:
                row = rng.choice(live)
                clinic = clinics[row["tenant_id"]]
                if kind == "remove":
                    operation = world.remove(clinic, row["id"])
                elif kind == "revoke":
                    operation = world.revoke(clinic, row["id"])
                elif kind == "restore":
                    operation = world.restore(clinic, row["id"], row["credential_version"])
                else:
                    operation = world.resend(clinic, row["id"])
            tasks.append(asyncio.create_task(timed(kind, after(delay, operation))))
        for outcome in await finish(world, tasks):
            refusal = outcome.business()
            if outcome.ok:
                tally[outcome.name, "ok"] += 1
            elif refusal and refusal[0] < 500:
                tally[outcome.name, f"refused {refusal[0]} {refusal[1]}"] += 1
            else:
                crashes.append(f"round {round_number}: {outcome.says()}")

    note(
        "E7 hammer, "
        + str(sum(tally.values()) + len(crashes))
        + " operations: "
        + ", ".join(f"{kind} {what} x{count}" for (kind, what), count in sorted(tally.items()))
    )
    assert not crashes, crashes
    assert sum(count for (_, what), count in tally.items() if what == "ok") >= 20

    tenants = list(clinics)
    rows = await world.users_of(User.tenant_id.in_(tenants))
    for row in rows:
        if row["removed_at"] is not None:
            assert_is_tombstone(row)
        if row["professional_hidden_at"] is not None:
            assert row["access_revoked_at"] is not None, "the hidden mark outlived the revocation"
        offered = world.secretaria.records.get(row["professional_id"])
        if offered is not None and not row["is_owner"]:
            in_service = row["removed_at"] is None and row["access_revoked_at"] is None
            assert offered is in_service, (
                f"secretarIA offers={offered}, the row is "
                f"removed={row['removed_at'] is not None}, "
                f"revoked={row['access_revoked_at'] is not None}"
            )
    async with world.factory() as session:
        live_sessions = await session.scalar(
            select(func.count())
            .select_from(RefreshToken)
            .join(User, User.id == RefreshToken.user_id)
            .where(
                User.tenant_id.in_(tenants),
                RefreshToken.revoked_at.is_(None),
                or_(User.removed_at.is_not(None), User.access_revoked_at.is_not(None)),
            )
        )
        dangling = await session.scalar(
            select(func.count())
            .select_from(StaffMembershipInvite)
            .join(User, User.id == StaffMembershipInvite.user_id)
            .where(User.tenant_id.in_(tenants), User.removed_at.is_not(None))
        )
        homeless = list(
            await session.scalars(
                select(StaffAccount).where(
                    StaffAccount.email.in_(world.emails),
                    StaffAccount.requires_password_change.is_(True),
                    ~select(User.id).where(User.account_id == StaffAccount.id).exists(),
                )
            )
        )
    assert live_sessions == 0, "someone revoked or removed still has a live session"
    assert dangling == 0, "an invitation still points at a removed row"
    now = datetime.now(UTC)
    for account in homeless:
        assert account.temporary_password_expires_at <= now, (
            "a temporary password outlived its rows"
        )
    orphans = {made["professional_id"] for made in world.secretaria.created} - {
        row["professional_id"] for row in rows
    }
    removed = len([row for row in rows if row["removed_at"] is not None])
    note(
        f"E7 end state: {len(rows)} rows ({removed} tombstones), never-activated accounts with no "
        f"row left={len(homeless)}, agenda records created for an invitation that left no row="
        f"{len(orphans)}"
    )


# ==== what holds what: observations about the locks ==============================================


async def test_observation_another_clinic_is_not_held_up_by_a_slow_secretaria_call(world):
    """Removal/revocation keep the transaction open while secretarIA answers (up to its 10 s
    timeout), but the locks are the clinic's own: a second clinic goes on."""
    clinic, other = await world.clinic("Clinica Um"), await world.clinic("Clinica Dois")
    person = await world.person(clinic)
    world.secretaria.active_delay = VERY_SLOW

    removal, invitation, picture = await overlap(
        world,
        world.remove(clinic, person.id),
        world.invite(other, email=world.address("outra")),
        entered=world.secretaria.active_entered,
    )

    note(
        f"observation other clinic: invitation took {invitation.finished - invitation.started:.2f}s"
        f" while the removal was parked for {VERY_SLOW}s; {who_waits(picture)}"
    )
    assert removal.ok and invitation.ok
    assert invitation.finished < world.secretaria.exit_time("active")  # not held up
    assert not parked_holders_blocking_others(picture)


async def test_observation_the_second_phase_of_a_restore_holds_only_the_persons_row(world):
    """CHECKPOINT: "o religar do Devolver acesso segura só a trava da linha": while secretarIA is
    asked to show the doctor again, another person of the SAME clinic can still be invited."""
    clinic = await world.clinic()
    person = await world.person(clinic)
    revoked = await world.revoke(clinic, person.id)
    world.secretaria.active_delay = VERY_SLOW

    restore, invitation, picture = await overlap(
        world,
        world.restore(clinic, person.id, revoked.access_version),
        world.invite(clinic, email=world.address("outro")),
        entered=world.secretaria.active_entered,
    )

    note(
        f"observation restore phase 2: invitation of someone else took "
        f"{invitation.finished - invitation.started:.2f}s while the doctor was being shown again"
    )
    assert restore.ok and invitation.ok
    assert invitation.finished < world.secretaria.exit_time("active")
    assert not parked_holders_blocking_others(picture)
