# ruff: noqa: F811 - `team_client`/`pending_client` are pytest fixtures imported from other test modules
"""TASK-125: the first-access / invitation e-mail leaves AFTER the answer, never before it.

`defer` is a route's `BackgroundTasks.add_task`: the team routes pass it, every other caller
(onboarding, restore) does not and keeps the synchronous delivery. These tests hold the jobs in a
collector so "answered, nothing sent yet" and "job ran" are two separate, observable moments.
"""

import threading
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from brain_api.api.deps import Principal
from brain_api.config import get_settings
from brain_api.core.security import hash_password, verify_password
from brain_api.models import Entitlement, StaffAccount, StaffMembershipInvite, Tenant, User
from brain_api.schemas.team import TeamInviteInput
from brain_api.services import mailer, secretaria_provisioning, staff_accounts, team
from tests.test_onboarding_endpoints import _FakeResponse, _install_fake_provisioning_httpx
from tests.test_staff_first_access import pending_client  # noqa: F401
from tests.test_team import team_client  # noqa: F401

pytestmark = pytest.mark.usefixtures("staff_accounts_enabled")


class Deferred:
    """What a route's BackgroundTasks would hold: the jobs, not yet run."""

    def __init__(self) -> None:
        self.jobs: list[tuple] = []

    def __call__(self, func, *args, **kwargs) -> None:
        self.jobs.append((func, args, kwargs))

    async def run(self) -> None:
        jobs, self.jobs = self.jobs, []
        for func, args, kwargs in jobs:
            await func(*args, **kwargs)


async def _clinic(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "BRAIN_MESSAGE_PUBLIC_URL", "https://portal.example.test")
    tenant = Tenant(clinic_name="Clinica Teste")
    db_session.add(tenant)
    await db_session.flush()
    db_session.add(Entitlement(tenant_id=tenant.id, status="active", secretaria_enabled=True))
    manager_id = uuid4()
    db_session.add(
        User(
            id=manager_id,
            tenant_id=tenant.id,
            email="manager@example.com",
            name="Manager",
            role="manager",
            is_manager=True,
            password_hash="test-only-not-for-login",
        )
    )
    await db_session.commit()
    return tenant, Principal(str(manager_id), tenant.id, "manager", is_manager=True)


def _desk(email: str = "desk@example.com", role: str = "secretary") -> TeamInviteInput:
    return TeamInviteInput(name="Desk", email=email, role=role)


async def _row(db_session, user_id: UUID) -> User:
    return await db_session.get(User, user_id, populate_existing=True)


# --- first access (a new person, a temporary password) --------------------------------------


async def test_deferred_invite_answers_queued_and_sends_nothing_yet(
    db_session, monkeypatch, mail_spy
):
    _, manager = await _clinic(db_session, monkeypatch)
    deferred = Deferred()
    result = await team.invite_team_member(db_session, manager, _desk(), defer=deferred)
    assert result.delivery_status == "queued"
    assert result.member.delivery_status == "queued"
    assert result.member.access_status == "pending_first_access"
    assert mail_spy.calls == []
    assert len(deferred.jobs) == 1
    assert (await _row(db_session, result.member.user_id)).invite_delivery_status == "queued"


async def test_deferred_job_sends_the_same_mail_once_and_marks_sent(
    db_session, monkeypatch, mail_spy
):
    _, manager = await _clinic(db_session, monkeypatch)
    deferred = Deferred()
    result = await team.invite_team_member(db_session, manager, _desk(), defer=deferred)
    await deferred.run()
    ((to, template, variables),) = mail_spy.calls
    assert (to, template) == ("desk@example.com", "staff_temporary_password")
    assert set(variables) == {"name", "clinic_name", "email", "temporary_password", "login_url"}
    assert variables["login_url"] == "https://portal.example.test/login"
    user = await _row(db_session, result.member.user_id)
    assert user.invite_delivery_status == "sent"
    assert verify_password(variables["temporary_password"], user.password_hash)


async def test_deferred_job_marks_failed_when_the_mailer_refuses(db_session, monkeypatch, mail_spy):
    _, manager = await _clinic(db_session, monkeypatch)
    mail_spy.result = False
    deferred = Deferred()
    result = await team.invite_team_member(db_session, manager, _desk(), defer=deferred)
    await deferred.run()
    assert (await _row(db_session, result.member.user_id)).invite_delivery_status == "failed"


async def test_deferred_job_marks_failed_when_the_mailer_raises_and_never_logs_the_password(
    db_session, monkeypatch, caplog
):
    _, manager = await _clinic(db_session, monkeypatch)
    seen: list[str] = []

    async def boom(to, template, variables):
        seen.append(variables["temporary_password"])
        raise RuntimeError("smtp down")

    monkeypatch.setattr(mailer, "send_email", boom)
    deferred = Deferred()
    result = await team.invite_team_member(db_session, manager, _desk(), defer=deferred)
    with caplog.at_level("DEBUG"):
        await deferred.run()  # must not raise
    assert (await _row(db_session, result.member.user_id)).invite_delivery_status == "failed"
    assert seen and seen[0] not in caplog.text


@pytest.mark.parametrize(
    "change",
    ["revoked", "removed", "newer_generation", "expired", "already_entered"],
)
async def test_deferred_job_sends_nothing_when_the_invitation_no_longer_stands(
    db_session, monkeypatch, mail_spy, change
):
    _, manager = await _clinic(db_session, monkeypatch)
    deferred = Deferred()
    result = await team.invite_team_member(db_session, manager, _desk(), defer=deferred)
    user = await _row(db_session, result.member.user_id)
    now = datetime.now(UTC)
    if change == "revoked":
        user.access_revoked_at = now
    elif change == "removed":
        user.removed_at = now
    elif change == "newer_generation":
        user.credential_version += 1
    elif change == "expired":
        user.temporary_password_expires_at = now - timedelta(hours=1)
    else:
        user.requires_password_change = False
    await db_session.commit()
    await deferred.run()
    assert mail_spy.calls == []
    assert (await _row(db_session, user.id)).invite_delivery_status == "queued"


async def test_a_stale_job_never_overwrites_a_newer_resend(db_session, monkeypatch, mail_spy):
    _, manager = await _clinic(db_session, monkeypatch)
    first, second = Deferred(), Deferred()
    invited = await team.invite_team_member(db_session, manager, _desk(), defer=first)
    resent = await team.resend_member_first_access(
        db_session, manager, invited.member.user_id, defer=second
    )
    assert resent.delivery_status == "queued"
    await first.run()  # the OLD generation: its password is already dead, so it must not go out
    assert mail_spy.calls == []
    await second.run()
    ((to, _template, variables),) = mail_spy.calls
    assert to == "desk@example.com"
    user = await _row(db_session, invited.member.user_id)
    assert user.invite_delivery_status == "sent"
    assert verify_password(variables["temporary_password"], user.password_hash)


async def test_toggling_management_while_a_first_access_is_queued_never_leaves_it_queued(
    db_session, monkeypatch, mail_spy
):
    """The toggle moves the credential version, so the queued job will not send. The row must
    not stay "queued" forever: it says nothing was requested, and "Reenviar" sends a fresh one."""

    async def create(tenant_id, *, name, specialty, about, **kwargs):
        return {"professional_id": str(uuid4()), "created": True}

    monkeypatch.setattr(secretaria_provisioning, "create_professional", create)
    _, manager = await _clinic(db_session, monkeypatch)
    first = Deferred()
    invited = await team.invite_team_member(
        db_session, manager, _desk("dr@example.com", "doctor"), defer=first
    )
    toggled = await team.set_member_management(db_session, manager, invited.member.user_id, True)
    assert toggled.delivery_status == "not_requested"
    await first.run()  # the old job: the version moved, so it sends nothing
    assert mail_spy.calls == []
    assert (await _row(db_session, invited.member.user_id)).invite_delivery_status == (
        "not_requested"
    )
    second = Deferred()
    resent = await team.resend_member_first_access(
        db_session, manager, invited.member.user_id, defer=second
    )
    assert resent.delivery_status == "queued"
    await second.run()
    assert len(mail_spy.calls) == 1
    assert (await _row(db_session, invited.member.user_id)).invite_delivery_status == "sent"


async def test_a_job_that_runs_twice_sends_once(db_session, monkeypatch, mail_spy):
    _, manager = await _clinic(db_session, monkeypatch)
    deferred = Deferred()
    await team.invite_team_member(db_session, manager, _desk(), defer=deferred)
    jobs = list(deferred.jobs)
    await deferred.run()
    deferred.jobs = jobs
    await deferred.run()
    assert len(mail_spy.calls) == 1


async def test_without_defer_nothing_changes_the_mail_goes_out_before_the_answer(
    db_session, monkeypatch, mail_spy
):
    _, manager = await _clinic(db_session, monkeypatch)
    result = await team.invite_team_member(db_session, manager, _desk())
    assert result.delivery_status == "sent"
    assert len(mail_spy.calls) == 1


# --- the connection is not held while the mail goes out ---------------------------------------
#
# FastAPI closes a route's session only AFTER the response AND its background tasks, so a
# transaction still open when the service returns would keep a pooled connection "idle in
# transaction" for the whole SMTP conversation (and an AccessShareLock that blocks a migration).


async def test_the_request_session_holds_no_transaction_once_a_first_access_is_queued(
    db_session, monkeypatch
):
    _, manager = await _clinic(db_session, monkeypatch)
    invited = await team.invite_team_member(db_session, manager, _desk(), defer=Deferred())
    assert not db_session.in_transaction()
    await team.resend_member_first_access(
        db_session, manager, invited.member.user_id, defer=Deferred()
    )
    assert not db_session.in_transaction()


async def test_the_request_session_holds_no_transaction_once_a_membership_invite_is_queued(
    db_session, monkeypatch
):
    _, manager = await _two_clinics_with_a_known_person(db_session, monkeypatch)
    invited = await team.invite_team_member(
        db_session,
        manager,
        TeamInviteInput(name="Person", email="person@example.com", role="manager"),
        defer=Deferred(),
    )
    assert not db_session.in_transaction()
    await team.resend_member_first_access(
        db_session, manager, invited.member.user_id, defer=Deferred()
    )
    assert not db_session.in_transaction()


async def test_route_the_request_session_holds_no_transaction_while_the_job_sends(
    team_client, monkeypatch
):
    c, _owner, db, headers, _emails = team_client
    held: list[bool] = []
    real = mailer.send_email

    async def watching(to, template, variables):
        held.append(db.in_transaction())  # `db` is the session the route used
        return await real(to, template, variables)

    monkeypatch.setattr(mailer, "send_email", watching)
    data = {"name": "Desk", "email": "desk@example.com", "role": "secretary"}
    invited = await c.post("/doctor/team/invites", headers=headers, json=data)
    assert invited.status_code == 201
    uid = invited.json()["member"]["user_id"]
    resent = await c.post(f"/doctor/team/{uid}/first-access/resend", headers=headers)
    assert resent.status_code == 200
    assert held == [False, False]


# --- the password hash ------------------------------------------------------------------------


async def test_hashing_runs_off_the_event_loop(db_session, monkeypatch):
    _, manager = await _clinic(db_session, monkeypatch)
    threads: list[int] = []

    def spy(password: str) -> str:
        threads.append(threading.get_ident())
        return hash_password(password)

    monkeypatch.setattr(team, "hash_password", spy)
    await team.invite_team_member(db_session, manager, _desk(), defer=Deferred())
    assert threads and threading.get_ident() not in threads


async def test_resend_hashes_once_and_gives_the_account_and_the_user_the_same_hash(
    db_session, monkeypatch
):
    _, manager = await _clinic(db_session, monkeypatch)
    invited = await team.invite_team_member(db_session, manager, _desk(), defer=Deferred())
    calls: list[str] = []

    def spy(password: str) -> str:
        calls.append(password)
        return hash_password(password)

    monkeypatch.setattr(team, "hash_password", spy)
    await team.resend_member_first_access(
        db_session, manager, invited.member.user_id, defer=Deferred()
    )
    user = await _row(db_session, invited.member.user_id)
    account = await db_session.get(StaffAccount, user.account_id, populate_existing=True)
    assert len(calls) == 1
    assert account.password_hash == user.password_hash
    assert verify_password(calls[0], user.password_hash)


# --- an invitation to a person who already has an account --------------------------------------


async def _two_clinics_with_a_known_person(db_session, monkeypatch):
    monkeypatch.setattr(get_settings(), "STAFF_MULTI_CLINIC_ENABLED", True)
    monkeypatch.setattr(get_settings(), "BRAIN_MESSAGE_PUBLIC_URL", "https://portal.example.test")
    a, b = Tenant(clinic_name="A"), Tenant(clinic_name="B")
    db_session.add_all([a, b])
    await db_session.flush()
    db_session.add(Entitlement(tenant_id=b.id, status="active", secretaria_enabled=True))
    original = User(
        tenant_id=a.id,
        email="person@example.com",
        name="Person",
        role="doctor",
        password_hash=hash_password("Password123"),
        is_manager=True,
    )
    db_session.add(original)
    await db_session.flush()
    account = await staff_accounts.adopt_user(db_session, original)
    manager_id = uuid4()
    db_session.add(
        User(
            id=manager_id,
            tenant_id=b.id,
            email="manager@example.com",
            name="Manager",
            role="manager",
            is_manager=True,
            password_hash="test-only-not-for-login",
        )
    )
    await db_session.commit()
    return account, Principal(str(manager_id), b.id, "manager", is_manager=True)


async def test_deferred_membership_invite_queues_then_sends_and_records_both_rows(
    db_session, monkeypatch, mail_spy
):
    _, manager = await _two_clinics_with_a_known_person(db_session, monkeypatch)
    deferred = Deferred()
    result = await team.invite_team_member(
        db_session,
        manager,
        TeamInviteInput(name="Person", email="person@example.com", role="manager"),
        defer=deferred,
    )
    assert result.delivery_status == "queued"
    assert mail_spy.calls == []
    invite = await db_session.scalar(select(StaffMembershipInvite))
    assert invite.delivery_status == "queued"
    await deferred.run()
    ((to, template, variables),) = mail_spy.calls
    assert (to, template) == ("person@example.com", "staff_membership_invite")
    assert variables["link"].startswith("https://portal.example.test/login?invite=")
    await db_session.refresh(invite)
    assert invite.delivery_status == "sent"
    assert (await _row(db_session, result.member.user_id)).invite_delivery_status == "sent"


async def test_a_replaced_membership_invitation_is_never_mailed_by_its_stale_job(
    db_session, monkeypatch, mail_spy
):
    _, manager = await _two_clinics_with_a_known_person(db_session, monkeypatch)
    first, second = Deferred(), Deferred()
    invited = await team.invite_team_member(
        db_session,
        manager,
        TeamInviteInput(name="Person", email="person@example.com", role="manager"),
        defer=first,
    )
    resent = await team.resend_member_first_access(
        db_session, manager, invited.member.user_id, defer=second
    )
    assert resent.delivery_status == "queued"
    await first.run()
    assert mail_spy.calls == []
    await second.run()
    assert len(mail_spy.of("staff_membership_invite")) == 1
    invite = await db_session.scalar(select(StaffMembershipInvite))
    await db_session.refresh(invite)
    assert invite.delivery_status == "sent"


@pytest.mark.parametrize("change", ["accepted", "expired", "revoked", "removed"])
async def test_a_membership_job_sends_nothing_when_the_invitation_no_longer_stands(
    db_session, monkeypatch, mail_spy, change
):
    _, manager = await _two_clinics_with_a_known_person(db_session, monkeypatch)
    deferred = Deferred()
    invited = await team.invite_team_member(
        db_session,
        manager,
        TeamInviteInput(name="Person", email="person@example.com", role="manager"),
        defer=deferred,
    )
    invite = await db_session.scalar(select(StaffMembershipInvite))
    user = await _row(db_session, invited.member.user_id)
    now = datetime.now(UTC)
    if change == "accepted":
        invite.accepted_at = now
    elif change == "expired":
        invite.expires_at = now - timedelta(hours=1)
    elif change == "revoked":
        user.access_revoked_at = now
    else:
        user.removed_at = now
    await db_session.commit()
    await deferred.run()
    assert mail_spy.calls == []
    await db_session.refresh(invite)
    assert invite.delivery_status == "queued"
    assert (await _row(db_session, user.id)).invite_delivery_status == "queued"


# --- the agenda record in secretarIA -----------------------------------------------------------


async def test_a_deferred_doctor_invite_asks_secretaria_for_the_early_answer(
    db_session, monkeypatch
):
    _, manager = await _clinic(db_session, monkeypatch)
    asked: list[dict] = []

    async def create(tenant_id, *, name, specialty, about, **kwargs):
        asked.append(kwargs)
        return {"professional_id": str(uuid4()), "created": True}

    monkeypatch.setattr(secretaria_provisioning, "create_professional", create)
    await team.invite_team_member(
        db_session, manager, _desk("dr@example.com", "doctor"), defer=Deferred()
    )
    assert asked == [{"interactive": True, "defer_followups": True}]


async def test_a_synchronous_doctor_invite_keeps_the_old_secretaria_call(db_session, monkeypatch):
    _, manager = await _clinic(db_session, monkeypatch)
    asked: list[dict] = []

    async def create(tenant_id, *, name, specialty, about, **kwargs):
        asked.append(kwargs)
        return {"professional_id": str(uuid4()), "created": True}

    monkeypatch.setattr(secretaria_provisioning, "create_professional", create)
    await team.invite_team_member(db_session, manager, _desk("dr@example.com", "doctor"))
    assert asked == [{"interactive": True}]


async def test_create_professional_sends_the_flag_only_when_asked(monkeypatch):
    captured = _install_fake_provisioning_httpx(
        monkeypatch, response=_FakeResponse(200, {"professional_id": "p", "created": True})
    )
    await secretaria_provisioning.create_professional(
        uuid4(), name="Dr", specialty=None, about=None, interactive=True, defer_followups=True
    )
    assert captured["json"]["defer_followups"] is True
    await secretaria_provisioning.create_professional(
        uuid4(), name="Dr", specialty=None, about=None, interactive=True
    )
    assert "defer_followups" not in captured["json"]


# --- the routes ---------------------------------------------------------------------------------


async def _listed(c, headers, email):
    rows = (await c.get("/doctor/team", headers=headers)).json()
    return next(row for row in rows if row["email"] == email)


async def test_route_invite_answers_queued_and_the_row_ends_sent(team_client, mail_spy):
    c, _owner, _db, headers, emails = team_client
    response = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Desk", "email": "desk@example.com", "role": "secretary"},
    )
    assert response.status_code == 201
    assert response.json()["delivery_status"] == "queued"
    assert response.json()["member"]["delivery_status"] == "queued"
    assert response.json()["member"]["access_status"] == "pending_first_access"
    assert "temporary_password" not in response.text
    assert len(emails) == 1  # the background job has run by the time the client call returns
    assert (await _listed(c, headers, "desk@example.com"))["delivery_status"] == "sent"


async def test_route_invite_whose_mail_fails_ends_failed_and_is_not_invited_twice(
    team_client, mail_spy
):
    c, _owner, _db, headers, _emails = team_client
    mail_spy.result = False
    data = {"name": "Desk", "email": "desk@example.com", "role": "secretary"}
    response = await c.post("/doctor/team/invites", headers=headers, json=data)
    assert response.status_code == 201
    assert response.json()["delivery_status"] == "queued"
    assert (await _listed(c, headers, "desk@example.com"))["delivery_status"] == "failed"
    assert (await c.post("/doctor/team/invites", headers=headers, json=data)).status_code == 409


async def test_route_resend_answers_queued_and_the_new_password_is_the_one_mailed(
    team_client, mail_spy
):
    c, _owner, _db, headers, emails = team_client
    invited = (
        await c.post(
            "/doctor/team/invites",
            headers=headers,
            json={"name": "Desk", "email": "desk@example.com", "role": "secretary"},
        )
    ).json()
    old = emails[-1]["variables"]["temporary_password"]
    resent = await c.post(
        f"/doctor/team/{invited['member']['user_id']}/first-access/resend", headers=headers
    )
    assert resent.status_code == 200
    assert resent.json()["delivery_status"] == "queued"
    assert len(emails) == 2
    new = emails[-1]["variables"]["temporary_password"]
    assert new != old
    assert (await _listed(c, headers, "desk@example.com"))["delivery_status"] == "sent"
    login = await c.post("/auth/token", json={"email": "desk@example.com", "password": new})
    assert login.status_code == 200
