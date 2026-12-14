"""TASK-091 review fixes (owner decisions of 2026-11-23).

* A doctor who is not the clinic's manager never receives a colleague's e-mail: in
  `GET /doctor/professionals` only HIS own row keeps `linked_user_email`, and
  `GET /doctor/secretaries` (names + e-mails of the receptionists) is refused to him.
  The manager, the owner and the secretary see the list exactly as before.
* "Você também atende pacientes?" (`POST /doctor/professionals/self`): the manager who
  says yes gets his agenda, as before. A doctor who is not the manager may only get a NEW
  agenda - never be attached to an existing one that happens to carry the name he sent
  (secretarIA attaches by name), which would hand him a colleague's agenda.
"""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from brain_api.services import onboarding_sync, secretaria_provisioning
from tests.test_onboarding_endpoints import (
    _create_staff,
    _noop_async,
    _tenant_ids,
    secretaria_onboarding_client,  # noqa: F401
)
from tests.test_rbac import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    CLINIC_A,
    OWNER_A_EMAIL,
    OWNER_A_PASSWORD,
    OWNER_A_PROFESSIONAL_ID,
    OWNER_B_EMAIL,
    OWNER_B_PASSWORD,
    _bearer,
    _token,
)

STAFF_EMAIL = "t091.plain.doctor@a.com"
STAFF_PROFESSIONAL_ID = uuid4()


@pytest.fixture(autouse=True)
def _clear_config_status_cache():
    onboarding_sync._config_status_cache.clear()
    yield
    onboarding_sync._config_status_cache.clear()


async def _db_session():
    from brain_api.core.database import get_session
    from brain_api.main import app

    return app.dependency_overrides[get_session]()


async def _link(email: str, professional_id: UUID | None) -> None:
    from brain_api.models import User

    gen = await _db_session()
    db = await gen.__anext__()
    user = await db.scalar(select(User).where(User.email == email))
    user.professional_id = professional_id
    await db.commit()
    await gen.aclose()


async def _professional_of(email: str) -> UUID | None:
    from brain_api.models import User

    gen = await _db_session()
    db = await gen.__anext__()
    user = await db.scalar(select(User).where(User.email == email))
    value = user.professional_id
    await gen.aclose()
    return value


async def _plain_doctor_token(client, *, linked: bool) -> str:
    admin_token = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    tenant_a_id = (await _tenant_ids(client, admin_token))[CLINIC_A]
    await _create_staff(client, admin_token, tenant_a_id, STAFF_EMAIL)
    if linked:
        await _link(STAFF_EMAIL, STAFF_PROFESSIONAL_ID)
    return await _token(client, STAFF_EMAIL, "staffpass1")


def _roster(monkeypatch) -> None:
    async def fake_config_status(tenant_id):
        return {
            "professionals": [
                {"id": str(OWNER_A_PROFESSIONAL_ID), "name": "Owner A", "is_active": True},
                {"id": str(STAFF_PROFESSIONAL_ID), "name": "Plain Doctor", "is_active": True},
            ]
        }

    monkeypatch.setattr(secretaria_provisioning, "get_config_status", fake_config_status)


# --- colleagues' e-mails -------------------------------------------------------------------


@pytest.mark.usefixtures("secretaria_onboarding_client")
async def test_plain_doctor_sees_only_his_own_email_in_the_roster(client, monkeypatch):
    _roster(monkeypatch)
    token = await _plain_doctor_token(client, linked=True)

    response = await client.get("/doctor/professionals", headers=_bearer(token))

    assert response.status_code == 200, response.text
    by_id = {item["id"]: item for item in response.json()["items"]}
    assert by_id[str(STAFF_PROFESSIONAL_ID)]["linked_user_email"] == STAFF_EMAIL
    assert by_id[str(OWNER_A_PROFESSIONAL_ID)]["linked_user_email"] is None
    assert OWNER_A_EMAIL not in response.text


@pytest.mark.usefixtures("secretaria_onboarding_client")
async def test_plain_doctor_never_gets_emails_in_the_inactive_roster_either(client, monkeypatch):
    async def all_rows(tenant_id):
        return [{"id": str(OWNER_A_PROFESSIONAL_ID), "name": "Owner A", "is_active": False}]

    monkeypatch.setattr(secretaria_provisioning, "get_professionals", all_rows, raising=False)
    token = await _plain_doctor_token(client, linked=True)

    response = await client.get(
        "/doctor/professionals?include_inactive=true", headers=_bearer(token)
    )

    assert response.status_code == 200, response.text
    assert OWNER_A_EMAIL not in response.text


@pytest.mark.usefixtures("secretaria_onboarding_client")
async def test_manager_still_sees_every_email(client, monkeypatch):
    _roster(monkeypatch)
    await _plain_doctor_token(client, linked=True)
    token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)

    response = await client.get("/doctor/professionals", headers=_bearer(token))

    by_id = {item["id"]: item for item in response.json()["items"]}
    assert by_id[str(OWNER_A_PROFESSIONAL_ID)]["linked_user_email"] == OWNER_A_EMAIL
    assert by_id[str(STAFF_PROFESSIONAL_ID)]["linked_user_email"] == STAFF_EMAIL


async def test_plain_doctor_cannot_list_the_secretaries(client):
    token = await _plain_doctor_token(client, linked=True)

    response = await client.get("/doctor/secretaries", headers=_bearer(token))

    assert response.status_code == 403
    assert response.json()["detail"] == "forbidden_role"


async def test_manager_still_lists_the_secretaries(client):
    token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)

    response = await client.get("/doctor/secretaries", headers=_bearer(token))

    assert response.status_code == 200, response.text


# --- "Você também atende pacientes?" -------------------------------------------------------


@pytest.mark.usefixtures("secretaria_onboarding_client")
async def test_plain_doctor_is_never_attached_to_an_existing_agenda(client, monkeypatch):
    existing_colleague_row = str(uuid4())
    monkeypatch.setattr(
        secretaria_provisioning,
        "create_professional",
        _noop_async({"professional_id": existing_colleague_row, "created": False}),
    )
    token = await _plain_doctor_token(client, linked=False)

    response = await client.post(
        "/doctor/professionals/self", json={"name": "Dr. Colega"}, headers=_bearer(token)
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "professional_name_in_use"
    assert await _professional_of(STAFF_EMAIL) is None


@pytest.mark.usefixtures("secretaria_onboarding_client")
async def test_plain_doctor_still_gets_a_new_agenda_of_his_own(client, monkeypatch):
    new_id = str(uuid4())
    monkeypatch.setattr(
        secretaria_provisioning,
        "create_professional",
        _noop_async({"professional_id": new_id, "created": True}),
    )
    token = await _plain_doctor_token(client, linked=False)

    response = await client.post("/doctor/professionals/self", json={}, headers=_bearer(token))

    assert response.status_code == 200, response.text
    assert str(await _professional_of(STAFF_EMAIL)) == new_id


@pytest.mark.usefixtures("secretaria_onboarding_client")
async def test_manager_who_also_attends_gets_his_agenda(client, monkeypatch):
    # Owner B is the manager of clinic B and starts without an agenda. secretarIA may hand
    # back an existing row carrying his own name (one he set up before saying "também atendo").
    existing_own_row = str(uuid4())
    monkeypatch.setattr(
        secretaria_provisioning,
        "create_professional",
        _noop_async({"professional_id": existing_own_row, "created": False}),
    )
    token = await _token(client, OWNER_B_EMAIL, OWNER_B_PASSWORD)

    response = await client.post("/doctor/professionals/self", json={}, headers=_bearer(token))

    assert response.status_code == 200, response.text
    assert str(await _professional_of(OWNER_B_EMAIL)) == existing_own_row


# --- TASK-123: the secretary reads the roster without anyone's login e-mail -----------------

SECRETARY_EMAIL = "t123.secretary@a.com"


async def _secretary_token(client) -> str:
    admin_token = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    tenant_a_id = (await _tenant_ids(client, admin_token))[CLINIC_A]
    response = await client.post(
        "/admin/users",
        headers=_bearer(admin_token),
        json={
            "email": SECRETARY_EMAIL,
            "name": "Desk",
            "password": "staffpass1",
            "role": "secretary",
            "tenant_id": tenant_a_id,
        },
    )
    assert response.status_code == 201, response.text
    return await _token(client, SECRETARY_EMAIL, "staffpass1")


async def _mark_invite_pending(email: str) -> None:
    from brain_api.models import User

    gen = await _db_session()
    db = await gen.__anext__()
    user = await db.scalar(select(User).where(User.email == email))
    user.invite_token_hash = "0" * 64
    await db.commit()
    await gen.aclose()


@pytest.mark.usefixtures("secretaria_onboarding_client")
async def test_secretary_gets_the_roster_without_login_emails(client, monkeypatch):
    _roster(monkeypatch)
    await _plain_doctor_token(client, linked=True)
    await _mark_invite_pending(STAFF_EMAIL)
    token = await _secretary_token(client)

    response = await client.get("/doctor/professionals", headers=_bearer(token))

    assert response.status_code == 200, response.text
    by_id = {item["id"]: item for item in response.json()["items"]}
    assert set(by_id) == {str(OWNER_A_PROFESSIONAL_ID), str(STAFF_PROFESSIONAL_ID)}
    assert all(item["linked_user_email"] is None for item in by_id.values())
    assert by_id[str(STAFF_PROFESSIONAL_ID)]["invite_pending"] is True
    assert OWNER_A_EMAIL not in response.text
    assert STAFF_EMAIL not in response.text


@pytest.mark.usefixtures("secretaria_onboarding_client")
async def test_secretary_never_gets_emails_in_the_inactive_roster_either(client, monkeypatch):
    async def all_rows(tenant_id):
        return [{"id": str(OWNER_A_PROFESSIONAL_ID), "name": "Owner A", "is_active": False}]

    monkeypatch.setattr(secretaria_provisioning, "get_professionals", all_rows, raising=False)
    token = await _secretary_token(client)

    response = await client.get(
        "/doctor/professionals?include_inactive=true", headers=_bearer(token)
    )

    assert response.status_code == 200, response.text
    assert OWNER_A_EMAIL not in response.text

