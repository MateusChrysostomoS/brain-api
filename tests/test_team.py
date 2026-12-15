"""Clinic-scoped team administration and first-access delivery; no external calls."""

from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from brain_api.config import get_settings
from brain_api.core.security import verify_password
from brain_api.models import Entitlement, Tenant, User
from brain_api.services import mailer, secretaria_provisioning, staff_rate_limits, team
from tests.test_staff_first_access import pending_client, temp_login  # noqa: F401


@pytest_asyncio.fixture
async def team_client(pending_client, monkeypatch, mail_spy):
    c, owner, db = pending_client
    owner.requires_password_change = False
    owner.temporary_password_expires_at = None
    owner.is_owner = True
    owner.is_manager = True
    db.add(Entitlement(tenant_id=owner.tenant_id, status="active", secretaria_enabled=True))
    await db.commit()
    monkeypatch.setattr(
        get_settings(), "BRAIN_MESSAGE_PUBLIC_URL", "https://portal.example.com/"
    )
    captured = []

    # brain-api sends the first-access e-mail itself (TASK-056): record what the mailer
    # got, and let `mail_spy.result` decide whether the send "worked".
    async def send(to, template, variables):
        captured.append({"to": to, "template": template, "variables": variables})
        return await mail_spy(to, template, variables)

    async def not_through_secretaria(*args, **kwargs):
        raise AssertionError("first-access e-mail must not go through secretarIA")

    async def create(tenant_id, *, name, specialty, about, **kwargs):
        return {"professional_id": str(uuid4()), "created": True}

    monkeypatch.setattr(mailer, "send_email", send)
    monkeypatch.setattr(
        secretaria_provisioning, "send_notification_email", not_through_secretaria
    )
    monkeypatch.setattr(secretaria_provisioning, "create_professional", create)
    token = (await temp_login(c)).json()["access_token"]
    yield c, owner, db, {"Authorization": f"Bearer {token}"}, captured


async def test_unactivated_clinics_cannot_invite(team_client):
    c, owner, db, headers, emails = team_client
    entitlement = await db.get(Entitlement, owner.tenant_id)
    entitlement.status = "inactive"
    await db.commit()
    response = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Test Member", "email": "member@example.com", "role": "secretary"},
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "team_invites_require_active_product"
    assert not emails


async def test_invite_and_resend_share_actor_budget(team_client, monkeypatch):
    c, _, db, headers, emails = team_client
    monkeypatch.setattr(staff_rate_limits, "INVITE_ACTOR_LIMIT", 1)
    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Test Member", "email": "member@example.com", "role": "secretary"},
    )
    assert invited.status_code == 201
    uid = invited.json()["member"]["user_id"]
    response = await c.post(f"/doctor/team/{uid}/first-access/resend", headers=headers)
    assert response.status_code == 429
    assert len(emails) == 1
    await db.rollback()


async def test_pending_invite_cap_prevents_creating_another_member(team_client, monkeypatch):
    c, _, _, headers, emails = team_client
    monkeypatch.setattr(team, "MAX_PENDING_INVITES", 1)
    for email, expected in (("first@example.com", 201), ("next@example.com", 409)):
        response = await c.post(
            "/doctor/team/invites",
            headers=headers,
            json={"name": "Test Member", "email": email, "role": "secretary"},
        )
        assert response.status_code == expected
    assert len(emails) == 1


@pytest.mark.parametrize(
    "role,is_manager",
    [("doctor", False), ("doctor", True), ("manager", True), ("secretary", False)],
)
async def test_invite_roles_receive_private_temporary_password(team_client, role, is_manager):
    c, owner, db, headers, emails = team_client
    response = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={
            "name": "New Staff",
            "email": "new@example.com",
            "role": role,
            "is_manager": is_manager,
        },
    )
    assert response.status_code == 201
    body = response.json()
    assert body["member"]["access_status"] == "pending_first_access"
    assert body["member"]["role"] == role
    assert body["member"]["is_manager"] is is_manager
    assert bool(body["member"]["professional_id"]) is (role == "doctor")
    user = await db.get(User, UUID(body["member"]["user_id"]))
    password = emails[0]["variables"]["temporary_password"]
    assert verify_password(password, user.password_hash)
    assert password != "TemporaryTest7"
    assert password not in response.text
    assert "password_hash" not in response.text
    assert emails[0]["variables"]["login_url"] == "https://portal.example.com/login"
    logged = await c.post("/auth/token", json={"email": "new@example.com", "password": password})
    assert logged.status_code == 200 and logged.json()["requires_password_change"] is True


async def test_team_management_restricted_and_clinic_scoped(team_client):
    c, owner, db, headers, emails = team_client
    owner.is_owner = False
    owner.is_manager = False
    await db.commit()
    assert (await c.get("/doctor/team", headers=headers)).status_code == 403
    owner.is_owner = True
    await db.commit()
    tenant = Tenant(clinic_name="Other Clinic")
    db.add(tenant)
    await db.flush()
    foreign = User(
        tenant_id=tenant.id,
        name="Foreign",
        email="foreign@example.com",
        password_hash=owner.password_hash,
        role="doctor",
    )
    db.add(foreign)
    await db.commit()
    for action in ("revoke", "first-access/resend"):
        assert (
            await c.post(f"/doctor/team/{foreign.id}/{action}", headers=headers)
        ).status_code == 404
    assert (
        await c.patch(
            f"/doctor/team/{foreign.id}/management", headers=headers, json={"is_manager": True}
        )
    ).status_code == 404
    assert (await c.post(f"/doctor/team/{owner.id}/revoke", headers=headers)).status_code == 409


async def test_secretary_cannot_grant_access_even_with_inconsistent_owner_flag(team_client):
    # TASK-123: she now READS the team (without anyone's login e-mail); granting stays refused.
    c, owner, db, headers, emails = team_client
    owner.role = "secretary"
    await db.commit()
    listed = await c.get("/doctor/team", headers=headers)
    assert listed.status_code == 200
    assert all(row["email"] is None for row in listed.json())
    invited = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Desk", "email": "desk@example.com", "role": "secretary"},
    )
    assert invited.status_code == 403
    assert invited.json()["detail"] == "team_manager_required"
    assert not emails


async def _add_colleague(db, owner, *, email="colleague@example.com", delivery="sent"):
    colleague = User(
        tenant_id=owner.tenant_id,
        name="Colleague",
        email=email,
        password_hash=owner.password_hash,
        role="doctor",
    )
    colleague.invite_delivery_status = delivery
    db.add(colleague)
    await db.commit()
    return colleague


async def _make_plain_secretary(db, owner):
    owner.role = "secretary"
    owner.is_owner = False
    owner.is_manager = False
    await db.commit()


async def test_secretary_reads_the_team_without_login_emails(team_client):
    """TASK-123: the secretary sees the Equipe like the manager — names, roles, access state —
    but never a colleague's (or her own) login e-mail, nor whether a first-access mail went out."""
    c, owner, db, headers, _ = team_client
    await _add_colleague(db, owner)
    await _make_plain_secretary(db, owner)

    response = await c.get("/doctor/team", headers=headers)

    assert response.status_code == 200, response.text
    rows = response.json()
    assert {row["name"] for row in rows} == {"Staff", "Colleague"}
    assert all(row["email"] is None for row in rows)
    assert all(row["delivery_status"] == "not_requested" for row in rows)
    assert "colleague@example.com" not in response.text
    assert "staff@example.com" not in response.text


async def test_manager_still_reads_every_login_email(team_client):
    c, owner, db, headers, _ = team_client
    await _add_colleague(db, owner)

    response = await c.get("/doctor/team", headers=headers)

    assert response.status_code == 200, response.text
    by_email = {row["email"]: row for row in response.json()}
    assert set(by_email) == {"staff@example.com", "colleague@example.com"}
    assert by_email["colleague@example.com"]["delivery_status"] == "sent"


async def _add_desk(db, owner):
    desk = User(
        tenant_id=owner.tenant_id,
        name="Desk",
        email="desk@example.com",
        password_hash=owner.password_hash,
        role="secretary",
    )
    db.add(desk)
    await db.commit()
    return desk


async def test_secretary_reads_the_secretaries_list_without_login_emails(team_client):
    """TASK-123 review C1: the older roster route (`GET /doctor/secretaries`) gives her the same
    reduced view as `/doctor/team` - names and invite state, never a login e-mail."""
    c, owner, db, headers, _ = team_client
    await _add_desk(db, owner)
    await _make_plain_secretary(db, owner)

    response = await c.get("/doctor/secretaries", headers=headers)

    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert {item["name"] for item in items} == {"Staff", "Desk"}
    assert all(item["email"] is None for item in items)
    assert "desk@example.com" not in response.text
    assert "staff@example.com" not in response.text


async def test_manager_still_reads_the_secretaries_login_emails(team_client):
    c, owner, db, headers, _ = team_client
    await _add_desk(db, owner)

    response = await c.get("/doctor/secretaries", headers=headers)

    assert response.status_code == 200, response.text
    assert [item["email"] for item in response.json()["items"]] == ["desk@example.com"]


async def test_secretary_cannot_change_any_access(team_client):
    c, owner, db, headers, emails = team_client
    colleague = await _add_colleague(db, owner)
    await _make_plain_secretary(db, owner)

    attempts = [
        c.post(
            "/doctor/team/invites",
            headers=headers,
            json={"name": "Desk", "email": "desk@example.com", "role": "secretary"},
        ),
        c.patch(
            f"/doctor/team/{colleague.id}/management", headers=headers, json={"is_manager": True}
        ),
        c.post(f"/doctor/team/{colleague.id}/revoke", headers=headers),
        c.post(
            f"/doctor/team/{colleague.id}/restore", headers=headers, json={"expected_version": 0}
        ),
        c.post(f"/doctor/team/{colleague.id}/first-access/resend", headers=headers),
    ]
    for attempt in attempts:
        response = await attempt
        assert response.status_code == 403, response.text
        assert response.json()["detail"] == "team_manager_required"
    assert not emails


async def test_resend_changes_generation_and_old_password_is_invalid(team_client):
    c, owner, db, headers, emails = team_client
    body = (
        await c.post(
            "/doctor/team/invites",
            headers=headers,
            json={"name": "Desk", "email": "desk@example.com", "role": "secretary"},
        )
    ).json()
    old = emails[-1]["variables"]["temporary_password"]
    resent = await c.post(
        f"/doctor/team/{body['member']['user_id']}/first-access/resend", headers=headers
    )
    assert resent.status_code == 200
    new = emails[-1]["variables"]["temporary_password"]
    assert new != old
    assert (
        await c.post("/auth/token", json={"email": "desk@example.com", "password": old})
    ).status_code == 401
    assert (
        await c.post("/auth/token", json={"email": "desk@example.com", "password": new})
    ).status_code == 200


async def test_mail_failure_does_not_claim_sent_or_duplicate_user(team_client, mail_spy):
    c, owner, db, headers, emails = team_client

    mail_spy.result = False
    data = {"name": "Desk", "email": "desk@example.com", "role": "secretary"}
    response = await c.post("/doctor/team/invites", headers=headers, json=data)
    assert response.status_code == 201
    # TASK-125: the answer leaves before the e-mail does, so it never claims "sent" (nor "failed");
    # the outcome is on the next read of the team.
    assert response.json()["delivery_status"] == "queued"
    listed = (await c.get("/doctor/team", headers=headers)).json()
    assert [m["delivery_status"] for m in listed if m["email"] == "desk@example.com"] == ["failed"]
    assert (await c.post("/doctor/team/invites", headers=headers, json=data)).status_code == 409


async def test_doctor_can_be_manager_without_losing_professional_link(team_client):
    c, owner, db, headers, emails = team_client
    body = (
        await c.post(
            "/doctor/team/invites",
            headers=headers,
            json={"name": "Doctor", "email": "doctor@example.com", "role": "doctor"},
        )
    ).json()
    member = body["member"]
    updated = await c.patch(
        f"/doctor/team/{member['user_id']}/management", headers=headers, json={"is_manager": True}
    )
    assert updated.status_code == 200
    assert updated.json()["is_manager"] is True
    assert updated.json()["professional_id"] == member["professional_id"]
    assert updated.json()["role"] == "doctor"


async def test_first_access_mail_goes_through_brain_api_mailer(team_client, mail_spy):
    c, owner, db, headers, emails = team_client
    response = await c.post(
        "/doctor/team/invites",
        headers=headers,
        json={"name": "Desk", "email": "desk@example.com", "role": "secretary"},
    )
    assert response.status_code == 201
    assert response.json()["delivery_status"] == "queued"  # TASK-125: e-mail after the answer
    listed = (await c.get("/doctor/team", headers=headers)).json()
    assert [m["delivery_status"] for m in listed if m["email"] == "desk@example.com"] == ["sent"]
    ((to, _template, variables),) = mail_spy.of("staff_temporary_password")
    assert to == "desk@example.com"
    assert set(variables) == {"name", "clinic_name", "email", "temporary_password", "login_url"}
    # The fixture's secretarIA stub raises if anything is routed there.
