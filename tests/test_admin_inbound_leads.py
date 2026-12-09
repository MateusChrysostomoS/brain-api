"""Platform-admin routes over the inbound signup leads (TASK-115)."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from structlog.testing import capture_logs

from brain_api.core.database import get_session
from brain_api.main import app
from brain_api.models import InboundLead, Tenant
from tests.test_rbac import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    CLINIC_A,
    CLINIC_B,
    MISSING_ID,
    OWNER_A_EMAIL,
    OWNER_A_PASSWORD,
    _bearer,
    _token,
)

ROUTE = "/admin/inbound-leads"
FIELDS = {
    "id",
    "email",
    "name",
    "clinic_name",
    "phone",
    "catalog_ids",
    "tenant_id",
    "stage",
    "created_at",
    "last_activity_at",
    "subscribed_at",
    "first_paid_at",
    "consent_at",
    "consent_version",
    "contact_status",
    "abandoned",
}
PII = ("segredo.pessoal", "Fulana Sigilosa", "Consultorio Reservado", "+5511988887777")


async def _admin(client) -> dict:
    return _bearer(await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD))


@asynccontextmanager
async def _db():
    """A session of the `client` fixture's database, closed on exit. Closing matters: the
    fixture shares one SQLite connection, so a session left open would roll back later."""
    sessions = app.dependency_overrides[get_session]()
    try:
        yield await anext(sessions)
    finally:
        await sessions.aclose()


async def _seed(email: str, *, stage="verified", hours_ago=0, tenant_id=None, **values) -> str:
    """Insert a lead into the `client` fixture's database and return its id."""
    values = {"name": "Pessoa", "clinic_name": "Clinica", "phone": "+5511999990000"} | values
    async with _db() as session:
        lead = InboundLead(
            email=email,
            stage=stage,
            tenant_id=tenant_id,
            last_activity_at=datetime.now(UTC) - timedelta(hours=hours_ago),
            **values,
        )
        session.add(lead)
        await session.commit()
        return str(lead.id)


async def _tenant_id(clinic_name: str) -> UUID:
    async with _db() as session:
        return await session.scalar(select(Tenant.id).where(Tenant.clinic_name == clinic_name))


async def _list(client, headers, query="") -> dict:
    resp = await client.get(f"{ROUTE}{query}", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


def _emails(page: dict) -> list[str]:
    return [item["email"] for item in page["items"]]


async def test_list_shape_and_filters(client):
    await _seed("a@example.com", hours_ago=25)
    await _seed("b@example.com", stage="checkout_started", hours_ago=1, catalog_ids=["ehr"])
    await _seed("c@example.com", stage="paid", hours_ago=48)
    admin = await _admin(client)

    page = await _list(client, admin)

    assert page["total"] == 3 and page["skip"] == 0 and page["limit"] == 50
    # Most recent activity first.
    assert _emails(page) == ["b@example.com", "a@example.com", "c@example.com"]
    first = page["items"][0]
    assert set(first) == FIELDS
    assert first["catalog_ids"] == ["ehr"] and first["contact_status"] == "new"
    assert [item["abandoned"] for item in page["items"]] == [False, True, False]

    abandoned = await _list(client, admin, "?abandoned=true")
    assert _emails(abandoned) == ["a@example.com"] and abandoned["total"] == 1
    active = await _list(client, admin, "?abandoned=false")
    assert _emails(active) == ["b@example.com", "c@example.com"] and active["total"] == 2
    paid = await _list(client, admin, "?stage=paid")
    assert _emails(paid) == ["c@example.com"] and paid["total"] == 1
    assert (await _list(client, admin, "?stage=paid&abandoned=true"))["total"] == 0

    window = await _list(client, admin, "?skip=1&limit=1")
    assert window["total"] == 3 and window["skip"] == 1 and window["limit"] == 1
    assert _emails(window) == ["a@example.com"]

    for query in ("?stage=bogus", "?limit=0", "?limit=101", "?skip=-1"):
        assert (await client.get(f"{ROUTE}{query}", headers=admin)).status_code == 422, query


async def test_patch_contact_status(client):
    lead_id = await _seed("a@example.com", hours_ago=25)
    admin = await _admin(client)
    url = f"{ROUTE}/{lead_id}"

    resp = await client.patch(url, headers=admin, json={"contact_status": "contacted"})

    assert resp.status_code == 200, resp.text
    assert set(resp.json()) == FIELDS
    assert resp.json()["contact_status"] == "contacted"
    # Following up is the team's act, not the person's: it does not end the abandonment.
    assert resp.json()["abandoned"] is True
    assert (await _list(client, admin))["items"][0]["contact_status"] == "contacted"

    for body in (
        {"contact_status": "bogus"},
        {"stage": "paid"},
        {"contact_status": "contacted", "stage": "paid"},
        {},
    ):
        assert (await client.patch(url, headers=admin, json=body)).status_code == 422, body

    missing = await client.patch(
        f"{ROUTE}/{MISSING_ID}", headers=admin, json={"contact_status": "contacted"}
    )
    assert missing.status_code == 404
    assert missing.json()["detail"] == "inbound_lead_not_found"


async def test_delete_is_204_and_gone(client):
    lead_id = await _seed("a@example.com")
    await _seed("b@example.com")
    admin = await _admin(client)

    resp = await client.delete(f"{ROUTE}/{lead_id}", headers=admin)

    assert resp.status_code == 204 and resp.content == b""
    page = await _list(client, admin)
    assert page["total"] == 1 and _emails(page) == ["b@example.com"]
    again = await client.delete(f"{ROUTE}/{lead_id}", headers=admin)
    assert again.status_code == 404
    assert again.json()["detail"] == "inbound_lead_not_found"


async def test_non_admin_is_403_everywhere(client):
    lead_id = await _seed("a@example.com")
    owner = _bearer(await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD))
    url = f"{ROUTE}/{lead_id}"
    body = {"contact_status": "contacted"}

    assert (await client.get(ROUTE, headers=owner)).status_code == 403
    assert (await client.patch(url, headers=owner, json=body)).status_code == 403
    assert (await client.delete(url, headers=owner)).status_code == 403
    assert (await client.patch(url, json=body)).status_code == 401
    assert (await client.delete(url)).status_code == 401

    page = await _list(client, await _admin(client))
    assert page["total"] == 1 and page["items"][0]["contact_status"] == "new"


async def test_logs_carry_no_pii(client):
    email, name, clinic_name, phone = "segredo.pessoal@example.com", *PII[1:]
    lead_id = await _seed(email, name=name, clinic_name=clinic_name, phone=phone)
    admin = await _admin(client)

    with capture_logs() as logs:
        await _list(client, admin)
        await client.patch(
            f"{ROUTE}/{lead_id}", headers=admin, json={"contact_status": "dismissed"}
        )
        await client.delete(f"{ROUTE}/{lead_id}", headers=admin)

    (updated,) = [e for e in logs if e["event"] == "admin_inbound_lead_updated"]
    (deleted,) = [e for e in logs if e["event"] == "admin_inbound_lead_deleted"]
    assert updated["lead_id"] == lead_id and updated["contact_status"] == "dismissed"
    assert deleted["lead_id"] == lead_id and deleted["log_level"] == "warning"
    assert updated["actor_user_id"] and deleted["actor_user_id"]
    for value in PII:
        assert value not in repr(logs)


async def test_delete_tenant_detaches_its_lead(client):
    tenant_a, tenant_b = await _tenant_id(CLINIC_A), await _tenant_id(CLINIC_B)
    await _seed("a@example.com", tenant_id=tenant_a, hours_ago=2)
    await _seed("b@example.com", tenant_id=tenant_b, hours_ago=1)
    admin = await _admin(client)

    resp = await client.delete(f"/admin/tenants/{tenant_a}", headers=admin)

    assert resp.status_code == 200, resp.text
    page = await _list(client, admin)
    assert {item["email"]: item["tenant_id"] for item in page["items"]} == {
        "a@example.com": None,
        "b@example.com": str(tenant_b),
    }
