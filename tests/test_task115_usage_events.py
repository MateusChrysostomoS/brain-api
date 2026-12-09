"""TASK-115 Plan 2, Task 7 — `POST /internal/usage-events` for `booked_appointments`.

Strict contract for the per-appointment billing event (SPEC 6.5 / 7.5): amount 1,
`appt:<uuid>` event id, aware `occurred_at` (UTC, not in the future). The row is written
as `pending` for the delivery sweep (Task 8); nothing here talks to Stripe.
"""

from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select

import brain_api.api.internal as internal_api
from brain_api.core.database import get_session
from brain_api.main import app
from brain_api.models import Entitlement, Tenant, UsageEvent
from brain_api.schemas.internal import UsageEventIn
from brain_api.services.catalog import LIMIT_BOOKED_APPOINTMENTS, LIMIT_REMINDERS
from brain_api.services.usage import record_usage
from tests.test_rbac import ADMIN_EMAIL, ADMIN_PASSWORD, CLINIC_A, CLINIC_B, _bearer, _token

KEY = {"X-Internal-Api-Key": "pair-key"}


def _set_pair_key(monkeypatch, key: str = "pair-key") -> None:
    fake = SimpleNamespace(SECRETARIA_API_KEY=key, SECRETARIA_API_KEY_PREVIOUS="")
    monkeypatch.setattr(internal_api, "get_settings", lambda: fake)


async def _tenant_ids(client) -> dict[str, str]:
    token = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    tenants = (await client.get("/admin/tenants", headers=_bearer(token))).json()
    return {t["clinic_name"]: t["id"] for t in tenants["items"]}


def _body(tenant_id: str, **patch) -> dict:
    body = {
        "tenant_id": tenant_id,
        "feature": LIMIT_BOOKED_APPOINTMENTS,
        "amount": 1,
        "event_id": f"appt:{uuid4()}",
        "occurred_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat(),
    }
    body.update(patch)
    return body


async def _row(event_id: str) -> UsageEvent | None:
    async for db in app.dependency_overrides[get_session]():
        return await db.get(UsageEvent, event_id)
    return None


async def _usage(tenant_id: str, feature: str = LIMIT_BOOKED_APPOINTMENTS) -> int:
    async for db in app.dependency_overrides[get_session]():
        ent = await db.get(Entitlement, UUID(tenant_id))
        return (ent.usage or {}).get(feature, 0) if ent else 0
    return 0


async def _count_rows() -> int:
    async for db in app.dependency_overrides[get_session]():
        return len((await db.execute(select(UsageEvent))).scalars().all())
    return 0


async def test_booked_appointment_recorded_pending(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = _body(tenant)

    resp = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"recorded": True}
    row = await _row(body["event_id"])
    assert row is not None
    assert row.stripe_status == "pending"
    assert row.stripe_next_attempt_at is not None
    assert row.occurred_at is not None
    assert await _usage(tenant) == 1


async def test_booked_appointment_occurred_at_normalized_to_utc(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    local = (datetime.now(UTC) - timedelta(hours=2)).astimezone(timezone(timedelta(hours=-3)))
    body = _body(tenant, occurred_at=local.isoformat())

    resp = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert resp.status_code == 200, resp.text
    row = await _row(body["event_id"])
    stored = row.occurred_at
    if stored.tzinfo is None:  # SQLite drops tzinfo; the instant must still be the UTC one
        stored = stored.replace(tzinfo=UTC)
    assert abs((stored - local).total_seconds()) < 1


async def test_booked_appointment_replay_counts_once(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = _body(tenant)

    first = await client.post("/internal/usage-events", headers=KEY, json=body)
    second = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert first.json() == {"recorded": True}
    assert second.status_code == 200, second.text
    assert second.json() == {"recorded": False}
    assert await _usage(tenant) == 1
    assert await _count_rows() == 1


@pytest.mark.parametrize(
    "patch",
    [
        {"amount": 2},
        {"event_id": "appt:not-a-uuid"},
        {"event_id": "reminder:x"},
        {"event_id": f"appt:{str(uuid4()).upper()}"},
        {"event_id": f"appt:{uuid4()}-extra"},
        {"occurred_at": None},
        {"occurred_at": "2026-12-07T10:00:00"},  # naive
        {"occurred_at": "NOW_PLUS_1H"},
        {"extra": 1},
    ],
)
async def test_booked_appointment_invalid_422(client, monkeypatch, patch):
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    if patch.get("occurred_at") == "NOW_PLUS_1H":
        patch = {"occurred_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}

    resp = await client.post("/internal/usage-events", headers=KEY, json=_body(tenant, **patch))

    assert resp.status_code == 422, resp.text
    assert await _count_rows() == 0
    assert await _usage(tenant) == 0


async def test_booked_appointment_missing_occurred_at_422(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = _body(tenant)
    del body["occurred_at"]

    resp = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert resp.status_code == 422, resp.text


async def test_booked_appointment_small_clock_skew_accepted(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = _body(tenant, occurred_at=(datetime.now(UTC) + timedelta(minutes=2)).isoformat())

    resp = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert resp.status_code == 200, resp.text


async def test_event_id_reused_for_other_tenant_409(client, monkeypatch):
    _set_pair_key(monkeypatch)
    ids = await _tenant_ids(client)
    a, b = ids[CLINIC_A], ids[CLINIC_B]
    body = _body(a)
    assert (await client.post("/internal/usage-events", headers=KEY, json=body)).status_code == 200

    resp = await client.post("/internal/usage-events", headers=KEY, json={**body, "tenant_id": b})

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "usage_event_conflict"
    assert a not in resp.text  # never leak the owning tenant
    assert await _usage(b) == 0
    assert await _usage(a) == 1
    row = await _row(body["event_id"])
    assert str(row.tenant_id) == a


async def test_event_id_reused_with_other_amount_or_feature_409(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = {
        "tenant_id": tenant,
        "feature": LIMIT_REMINDERS,
        "amount": 3,
        "event_id": "legacy-evt-conflict",
    }
    assert (await client.post("/internal/usage-events", headers=KEY, json=body)).status_code == 200

    other_amount = await client.post(
        "/internal/usage-events", headers=KEY, json={**body, "amount": 4}
    )
    other_feature = await client.post(
        "/internal/usage-events",
        headers=KEY,
        json={
            **body,
            "feature": LIMIT_BOOKED_APPOINTMENTS,
            "amount": 1,
            "event_id": "legacy-evt-conflict",
        },
    )

    assert other_amount.status_code == 409
    # booked_appointments with a non-appt event id is rejected by the schema first.
    assert other_feature.status_code == 422
    assert await _usage(tenant, LIMIT_REMINDERS) == 3


async def test_appt_event_id_reposted_with_other_feature_409(client, monkeypatch):
    """Review T7-m1: the same `appt:<uuid>` re-posted as another feature (reminders, amount 1)
    is a conflict, not a new event: 409 and nothing counted."""
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = _body(tenant)
    assert (await client.post("/internal/usage-events", headers=KEY, json=body)).status_code == 200

    resp = await client.post(
        "/internal/usage-events",
        headers=KEY,
        json={
            "tenant_id": tenant,
            "feature": LIMIT_REMINDERS,
            "amount": 1,
            "event_id": body["event_id"],
        },
    )

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == "usage_event_conflict"
    assert await _usage(tenant, LIMIT_REMINDERS) == 0
    assert await _usage(tenant) == 1
    assert await _count_rows() == 1
    assert (await _row(body["event_id"])).feature == LIMIT_BOOKED_APPOINTMENTS


async def test_unknown_tenant_404(client, monkeypatch):
    _set_pair_key(monkeypatch)

    resp = await client.post("/internal/usage-events", headers=KEY, json=_body(str(uuid4())))

    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == "tenant_not_found"
    assert await _count_rows() == 0


async def test_wrong_or_missing_internal_key_rejected(client, monkeypatch):
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = _body(tenant)
    # key unset on the server -> fail closed
    unset = await client.post("/internal/usage-events", headers=KEY, json=body)
    assert unset.status_code == 403

    _set_pair_key(monkeypatch)
    wrong = await client.post(
        "/internal/usage-events", headers={"X-Internal-Api-Key": "nope"}, json=body
    )
    missing = await client.post("/internal/usage-events", json=body)
    assert wrong.status_code == 401
    assert missing.status_code in (401, 403, 422)
    assert await _count_rows() == 0


async def test_legacy_feature_still_accepted_without_occurred_at(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = {
        "tenant_id": tenant,
        "feature": LIMIT_REMINDERS,
        "amount": 2,
        "event_id": "reminder:24h:legacy-1",
    }

    resp = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"recorded": True}
    row = await _row("reminder:24h:legacy-1")
    assert row.stripe_status is None
    assert row.occurred_at is None
    assert await _usage(tenant, LIMIT_REMINDERS) == 2


@pytest.mark.parametrize("same_amount", [True, False])
async def test_concurrent_duplicate_insert_is_replay_or_conflict(
    db_session, monkeypatch, same_amount
):
    """Two deliveries race: the loser misses the pre-check and hits the primary key."""
    tenant = Tenant(clinic_name="Race Clinic")
    db_session.add(tenant)
    await db_session.commit()
    tenant_id = tenant.id
    event_id = f"appt:{uuid4()}"
    db_session.add(
        UsageEvent(id=event_id, tenant_id=tenant_id, feature=LIMIT_BOOKED_APPOINTMENTS, amount=1)
    )
    if not same_amount:
        (await db_session.get(UsageEvent, event_id)).amount = 2
    await db_session.commit()
    db_session.expunge_all()

    real_get = db_session.get
    missed = False

    async def _get_missing_once(model, ident, **kwargs):
        nonlocal missed
        if model is UsageEvent and not missed:
            missed = True
            return None
        return await real_get(model, ident, **kwargs)

    monkeypatch.setattr(db_session, "get", _get_missing_once)
    payload = UsageEventIn(
        tenant_id=tenant_id,
        feature=LIMIT_BOOKED_APPOINTMENTS,
        amount=1,
        event_id=event_id,
        occurred_at=datetime.now(UTC),
    )

    if same_amount:
        assert await record_usage(db_session, payload) is False
    else:
        with pytest.raises(HTTPException) as exc:
            await record_usage(db_session, payload)
        assert exc.value.status_code == 409
    assert await real_get(Entitlement, tenant_id) is None  # the loser counted nothing
