"""TASK-124 independent tester - the shared world (clinics, people, helpers) of the journeys.

Everything runs through the real ASGI app over the in-memory database, with the SAME session the
app uses (like `pending_client`). secretarIA is the autouse `agenda_visibility` spy
(tests/agenda_spy.py): it records every "switch this doctor's agenda record off/on" call and
answers what a test programs. `create_professional` and the roster read are stubbed here. Invented
data only (fictional names, `@example.com` addresses); no network.

This module has no test of its own: the journey files pull the `world` fixture in with
`pytest_plugins = ["tests.test_tester_world"]`.
"""

from dataclasses import dataclass
from uuid import UUID, uuid4

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from passlib.context import CryptContext
from sqlalchemy import func, select

from brain_api.config import get_settings
from brain_api.core import security
from brain_api.core.database import get_session
from brain_api.core.security import hash_password
from brain_api.main import create_app
from brain_api.models import (
    Entitlement,
    RefreshToken,
    StaffAccount,
    StaffMembershipInvite,
    Tenant,
    User,
)
from brain_api.services import secretaria_provisioning, staff_rate_limits
from brain_api.services.secretaria_provisioning import (
    ACTIVE_NOT_FOUND,
    ACTIVE_OK,
    ACTIVE_REFUSED,
    ACTIVE_UNAVAILABLE,
    ProfessionalActiveResult,
)

OWNER_PASSWORD = "OwnerTest9xyz"
PERSON_PASSWORD = "PersonNew9xyz"

# What secretarIA can answer to "switch this record off/on" (see services/secretaria_provisioning).
SWITCHED_OFF = ProfessionalActiveResult(ACTIVE_OK, was_active=True, is_active=False, changed=True)
ALREADY_OFF = ProfessionalActiveResult(ACTIVE_OK, was_active=False, is_active=False, changed=False)
SWITCHED_ON = ProfessionalActiveResult(ACTIVE_OK, was_active=False, is_active=True, changed=True)
STILL_ON = ProfessionalActiveResult(ACTIVE_OK, was_active=True, is_active=True, changed=False)
UNAVAILABLE = ProfessionalActiveResult(ACTIVE_UNAVAILABLE)
REFUSED = ProfessionalActiveResult(ACTIVE_REFUSED, refusal="professional_limit_reached")
NOT_FOUND = ProfessionalActiveResult(ACTIVE_NOT_FOUND)

USER_COLUMNS = (
    "tenant_id",
    "account_id",
    "email",
    "name",
    "role",
    "is_owner",
    "is_manager",
    "professional_id",
    "password_hash",
    "requires_password_change",
    "temporary_password_expires_at",
    "credential_version",
    "access_revoked_at",
    "removed_at",
    "professional_hidden_at",
    "professional_created_by_invite",
    "membership_pending",
    "invite_delivery_status",
    "invite_token_hash",
    "invite_token_expires_at",
    "reset_token_hash",
    "reset_token_expires_at",
    "avatar_mime",
)
ACCOUNT_COLUMNS = (
    "email",
    "password_hash",
    "credential_version",
    "disabled_at",
    "requires_password_change",
    "temporary_password_expires_at",
    "preferred_user_id",
)


def bearer(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


@dataclass
class Clinic:
    id: UUID
    name: str
    owner: User
    headers: dict  # the owner's clinical session


@dataclass
class Enrolled:
    """Someone invited through the API who then completed first access (a real person)."""

    user_id: UUID
    professional_id: UUID | None
    email: str
    password: str


class World:
    """One app, one database, one secretarIA spy; clinics and people on demand."""

    def __init__(self, client, db, spy, mail, monkeypatch):
        self.c = client
        self.db = db
        self.spy = spy
        self.mail = mail
        self.monkeypatch = monkeypatch
        # What `create_professional` answers next (consumed first); default = a NEW record.
        self.create_queue: list[dict] = []
        self.created: list[dict] = []
        # What the secretarIA roster answers, per clinic (`GET /doctor/professionals`).
        self.roster: dict[UUID, list[dict]] = {}
        self._clinics = 0

    # --- the services outside brain-api, faked ---------------------------------------------
    async def _create_professional(self, tenant_id, *, name, specialty=None, about=None, **kw):
        self.created.append({"tenant_id": tenant_id, "name": name})
        if self.create_queue:
            return self.create_queue.pop(0)
        return {"professional_id": str(uuid4()), "created": True}

    async def _get_professionals(self, tenant_id):
        return self.roster.get(tenant_id, [])

    # --- clinics and sessions --------------------------------------------------------------
    async def clinic(self, name: str = "Clinica Alfa", *, secretaria: bool = True) -> Clinic:
        """A paying clinic whose owner (doctor, owner + manager, legacy password) is logged in."""
        self._clinics += 1
        tenant = Tenant(clinic_name=name)
        self.db.add(tenant)
        await self.db.flush()
        self.db.add(
            Entitlement(
                tenant_id=tenant.id,
                status="active",
                secretaria_enabled=secretaria,
                precheck_enabled=not secretaria,
            )
        )
        owner = User(
            tenant_id=tenant.id,
            email=f"dona{self._clinics}@example.com",
            name="Dona Alfa",
            password_hash=hash_password(OWNER_PASSWORD),
            role="doctor",
            is_owner=True,
            is_manager=True,
            professional_id=uuid4(),
        )
        self.db.add(owner)
        await self.db.commit()
        return Clinic(
            tenant.id, name, owner, await self.legacy_headers(owner.email, OWNER_PASSWORD)
        )

    async def admin_headers(self) -> dict:
        """A platform admin (no clinic) logged in over the legacy way."""
        admin = User(
            tenant_id=None,
            email="admin.teste@example.com",
            name="Admin Teste",
            password_hash=hash_password(OWNER_PASSWORD),
            role="admin",
        )
        self.db.add(admin)
        await self.db.commit()
        return await self.legacy_headers(admin.email, OWNER_PASSWORD)

    async def legacy_headers(self, email: str, password: str) -> dict:
        response = await self.c.post("/auth/token", json={"email": email, "password": password})
        assert response.status_code == 200, response.text
        assert not response.json().get("requires_password_change")
        return bearer(response.json()["access_token"])

    async def account_login(self, email: str, password: str = PERSON_PASSWORD):
        return await self.c.post("/auth/account/login", json={"email": email, "password": password})

    async def account_headers(self, email: str, password: str = PERSON_PASSWORD) -> dict:
        response = await self.account_login(email, password)
        assert response.status_code == 200, response.text
        return bearer(response.json()["account_token"])

    async def clinic_headers(self, email: str, user_id, password: str = PERSON_PASSWORD) -> dict:
        proof = await self.account_headers(email, password)
        response = await self.c.post(
            "/auth/account/select", headers=proof, json={"user_id": str(user_id)}
        )
        assert response.status_code == 200, response.text
        return bearer(response.json()["access_token"])

    # --- the team, as a manager -------------------------------------------------------------
    async def invite(
        self, headers, name, email, role="doctor", *, is_manager=False, specialty=None
    ):
        body = {"name": name, "email": email, "role": role, "is_manager": is_manager}
        if specialty:
            body["specialty"] = specialty
        return await self.c.post("/doctor/team/invites", headers=headers, json=body)

    async def invited(self, headers, name, email, role="doctor", **kw) -> dict:
        response = await self.invite(headers, name, email, role, **kw)
        assert response.status_code == 201, response.text
        return response.json()

    async def team(self, headers) -> dict:
        """The clinic's team keyed by user id."""
        response = await self.c.get("/doctor/team", headers=headers)
        assert response.status_code == 200, response.text
        return {member["user_id"]: member for member in response.json()}

    async def remove(self, headers, user_id):
        return await self.c.delete(f"/doctor/team/{user_id}", headers=headers)

    async def revoke(self, headers, user_id):
        return await self.c.post(f"/doctor/team/{user_id}/revoke", headers=headers)

    async def restore(self, headers, user_id, expected_version):
        return await self.c.post(
            f"/doctor/team/{user_id}/restore",
            headers=headers,
            json={"expected_version": expected_version},
        )

    # --- the e-mails the person would read ---------------------------------------------------
    def temp_password(self, email: str) -> str:
        sent = [m for m in self.mail.of("staff_temporary_password") if m[0] == email.lower()]
        assert sent, f"no first-access e-mail went to {email}"
        return sent[-1][2]["temporary_password"]

    def invite_token(self, email: str) -> str:
        sent = [m for m in self.mail.of("staff_membership_invite") if m[0] == email.lower()]
        assert sent, f"no membership invitation went to {email}"
        return sent[-1][2]["link"].split("invite=")[1]

    # --- the person's side of first access / acceptance ---------------------------------------
    async def first_access(self, email: str, new_password: str = PERSON_PASSWORD) -> dict:
        """Log in with the e-mailed temporary password and create the real one."""
        login = await self.c.post(
            "/auth/account/login", json={"email": email, "password": self.temp_password(email)}
        )
        assert login.status_code == 200, login.text
        assert login.json()["requires_password_change"] is True
        done = await self.c.post(
            "/auth/account/first-access/complete",
            headers=bearer(login.json()["access_token"]),
            json={"new_password": new_password},
        )
        assert done.status_code == 200, done.text
        return done.json()

    async def accept(self, email: str, password: str = PERSON_PASSWORD) -> list[dict]:
        """Accept the last membership invitation mailed to `email` (a person with an account)."""
        proof = await self.account_headers(email, password)
        response = await self.c.post(
            "/auth/account/invites/accept",
            headers=proof,
            json={"token": self.invite_token(email)},
        )
        assert response.status_code == 200, response.text
        return response.json()

    async def enroll(
        self, clinic: Clinic, name: str, email: str, role: str = "doctor", *, is_manager=False
    ) -> Enrolled:
        """Invite through the API and finish first access: the person has ENTERED."""
        body = await self.invited(clinic.headers, name, email, role, is_manager=is_manager)
        await self.first_access(email)
        member = body["member"]
        return Enrolled(
            UUID(member["user_id"]),
            UUID(member["professional_id"]) if member["professional_id"] else None,
            email,
            PERSON_PASSWORD,
        )

    # --- what the database says ---------------------------------------------------------------
    async def user(self, user_id) -> User:
        return await self.db.scalar(
            select(User)
            .where(User.id == UUID(str(user_id)))
            .execution_options(populate_existing=True)
        )

    async def account(self, account_id) -> StaffAccount | None:
        if account_id is None:
            return None
        return await self.db.scalar(
            select(StaffAccount)
            .where(StaffAccount.id == account_id)
            .execution_options(populate_existing=True)
        )

    async def snapshot(self, user_id) -> dict:
        """The row, its personal account, its live refresh tokens and its membership invites."""
        user = await self.user(user_id)
        account = await self.account(user.account_id)
        live_tokens = await self.db.scalar(
            select(func.count(RefreshToken.id)).where(
                RefreshToken.user_id == user.id, RefreshToken.revoked_at.is_(None)
            )
        )
        invites = (
            await self.db.execute(
                select(
                    StaffMembershipInvite.id,
                    StaffMembershipInvite.token_hash,
                    StaffMembershipInvite.accepted_at,
                )
                .where(StaffMembershipInvite.user_id == user.id)
                .order_by(StaffMembershipInvite.id)
            )
        ).all()
        return {
            "user": {column: getattr(user, column) for column in USER_COLUMNS},
            "account": None
            if account is None
            else {column: getattr(account, column) for column in ACCOUNT_COLUMNS},
            "live_refresh_tokens": live_tokens,
            "invites": [tuple(row) for row in invites],
        }

    async def account_snapshot(self, account_id) -> dict:
        account = await self.account(account_id)
        return {column: getattr(account, column) for column in ACCOUNT_COLUMNS}

    async def live_tokens(self, user_id) -> int:
        return await self.db.scalar(
            select(func.count(RefreshToken.id)).where(
                RefreshToken.user_id == UUID(str(user_id)), RefreshToken.revoked_at.is_(None)
            )
        )

    async def login_with_refresh(self, email: str, password: str):
        """`/auth/token` for someone with ONE clinic: leaves a live refresh token behind."""
        response = await self.c.post("/auth/token", json={"email": email, "password": password})
        assert response.status_code == 200, response.text
        return response.json()

    # --- spy readers --------------------------------------------------------------------------
    def agenda_calls(self) -> list[tuple]:
        """(tenant_id, professional_id, active, only_if_unconfigured_invitee), in order; ids as
        text so a test can compare them with what the API answered."""
        return [
            (
                str(call["tenant_id"]),
                str(call["professional_id"]),
                call["active"],
                call["only_if_unconfigured_invitee"],
            )
            for call in self.spy.calls
        ]

    @staticmethod
    def call(clinic_id, professional_id, active: bool, only_if_unconfigured: bool = False):
        """What `agenda_calls()` shows for one expected call."""
        return (str(clinic_id), str(professional_id), active, only_if_unconfigured)


@pytest_asyncio.fixture
async def world(db_session, monkeypatch, mail_spy, agenda_visibility):
    settings = get_settings()
    monkeypatch.setattr(settings, "BRAIN_MESSAGE_PUBLIC_URL", "https://portal.example.com/")
    # The journeys log people in many times from one fake client: lift the budgets (no test
    # here is about rate limits) and make bcrypt cheap (a test-only speed-up of the hashing).
    monkeypatch.setattr(settings, "STAFF_LOGIN_FAIL_MAX_PER_HOUR", 100_000)
    monkeypatch.setattr(settings, "STAFF_LOGIN_FAIL_MAX_PER_DAY", 100_000)
    monkeypatch.setattr(staff_rate_limits, "LOGIN_ATTEMPTS", 100_000)
    monkeypatch.setattr(staff_rate_limits, "INVITE_TENANT_LIMIT", 100_000)
    monkeypatch.setattr(staff_rate_limits, "INVITE_ACTOR_LIMIT", 100_000)
    monkeypatch.setattr(
        security, "_pwd", CryptContext(schemes=["bcrypt"], deprecated="auto", bcrypt__rounds=4)
    )
    app = create_app()

    async def get_test_session():
        yield db_session

    app.dependency_overrides[get_session] = get_test_session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test.example.com"
    ) as client:
        w = World(client, db_session, agenda_visibility, mail_spy, monkeypatch)
        monkeypatch.setattr(secretaria_provisioning, "create_professional", w._create_professional)
        monkeypatch.setattr(secretaria_provisioning, "get_professionals", w._get_professionals)
        yield w
