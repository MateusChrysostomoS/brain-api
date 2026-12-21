"""Who used the public demo (TASK-126): the public record and the admin routes."""

from uuid import uuid1, uuid4

import pytest
from sqlalchemy import func, select
from structlog.testing import capture_logs

from brain_api.core.ratelimit import SlidingWindowLimiter
from brain_api.models import DemoVisit, Entitlement, Tenant
from brain_api.services import demo_visits
from tests.test_admin_inbound_leads import _admin, _db
from tests.test_rbac import OWNER_A_EMAIL, OWNER_A_PASSWORD, _bearer, _token

PUBLIC = "/public/demo-visits"
ADMIN = "/admin/demo-visits"


def _body(**extra) -> dict:
    return {"visit_id": str(uuid4()), "clinic_name": "Clínica Exemplo", **extra}


async def _count(model) -> int:
    async with _db() as session:
        return await session.scalar(select(func.count()).select_from(model))


async def test_a_run_is_one_row_that_only_moves_forward(client):
    before = (await _count(Tenant), await _count(Entitlement))
    body = _body(visitor_name="  Pessoa Exemplo ")
    first = await client.post(PUBLIC, json=body)
    assert first.status_code == 204 and first.content == b""
    later = {**body, "stage": "complete", "clicked_buy": True, "clinic_name": "Outro nome"}
    assert (await client.post(PUBLIC, json=later)).status_code == 204
    # An old step arriving late changes nothing but the last activity.
    assert (await client.post(PUBLIC, json=body)).status_code == 204

    page = (await client.get(ADMIN, headers=await _admin(client))).json()
    assert page["total"] == 1
    row = page["items"][0]
    assert set(row) == {
        "id",
        "clinic_name",
        "visitor_name",
        "stage",
        "clicked_buy",
        "created_at",
        "last_seen_at",
    }
    assert row["id"] == body["visit_id"]
    assert (row["clinic_name"], row["visitor_name"]) == ("Clínica Exemplo", "Pessoa Exemplo")
    assert (row["stage"], row["clicked_buy"]) == ("complete", True)
    assert (await _count(Tenant), await _count(Entitlement)) == before


@pytest.mark.parametrize(
    "extra",
    [
        {"clinic_name": "   "},
        {"clinic_name": "x" * 81},
        {"clinic_name": "a\x00b"},
        {"visitor_name": "x" * 81},
        {"stage": "paid"},
        {"visit_id": "1"},
        {"visit_id": str(uuid1())},
        # The demo's configuration is not accepted, ever.
        {"services": [{"name": "Consulta"}]},
        {"email": "pessoa@clinica.example"},
    ],
)
async def test_invalid_or_extra_data_is_refused(client, extra):
    assert (await client.post(PUBLIC, json=_body(**extra))).status_code == 422
    assert await _count(DemoVisit) == 0


async def test_honeypot_is_dropped(client):
    assert (await client.post(PUBLIC, json=_body(website="http://spam"))).status_code == 204
    assert await _count(DemoVisit) == 0


async def test_rate_limit(client, monkeypatch):
    monkeypatch.setattr(demo_visits, "_limiter", SlidingWindowLimiter("t", lambda: 2))
    codes = [(await client.post(PUBLIC, json=_body())).status_code for _ in range(3)]
    assert codes == [204, 204, 429]


async def test_names_never_reach_the_log(client):
    with capture_logs() as logs:
        await client.post(PUBLIC, json=_body(clinic_name="Sigilosa", visitor_name="Fulana"))
    assert logs
    assert "Sigilosa" not in str(logs) and "Fulana" not in str(logs)


async def test_admin_routes_are_admin_only_and_delete_works(client):
    body = _body()
    await client.post(PUBLIC, json=body)
    path = f"{ADMIN}/{body['visit_id']}"
    owner = _bearer(await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD))
    assert (await client.get(ADMIN)).status_code == 401
    assert (await client.delete(path)).status_code == 401
    assert (await client.get(ADMIN, headers=owner)).status_code == 403
    assert (await client.delete(path, headers=owner)).status_code == 403
    admin = await _admin(client)
    assert (await client.delete(path, headers=admin)).status_code == 204
    assert (await client.delete(path, headers=admin)).status_code == 404
