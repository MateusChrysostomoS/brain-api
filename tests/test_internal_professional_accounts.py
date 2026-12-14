"""Tests for `GET /internal/tenants/{tenant_id}/professional-accounts` (TASK-083 Task 2).

secretarIA links a professional's agenda across clinics by the PERSON, never by e-mail or
name: the person key is `users.account_id` (-> `staff_accounts.id`), and each tenant
membership keeps its own `users.professional_id`. This read hands secretarIA the pair
`{professional_id, account_id}` for every linked user of ONE tenant -- and nothing else
(no e-mail, no name, no user id).

Same pair-key gate and tenant filter as `professional-emails` (api/internal.py).
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import brain_api.api.internal as internal_api
from brain_api.core.database import Base, get_session
from brain_api.main import app
from brain_api.models import StaffAccount, Tenant, User

_PATH = "/internal/tenants/{tenant_id}/professional-accounts"
_KEY = {"X-Internal-Api-Key": "pair-key"}


def _set_pair_key(monkeypatch, key: str = "pair-key", previous: str = "") -> None:
    fake_settings = SimpleNamespace(SECRETARIA_API_KEY=key, SECRETARIA_API_KEY_PREVIOUS=previous)
    monkeypatch.setattr(internal_api, "get_settings", lambda: fake_settings)


@pytest_asyncio.fixture
async def world():
    """A fresh DB and a client; tests seed exactly the rows they are about."""
    engine = create_async_engine(
        "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _override_get_session():
        async with sessionmaker() as session:
            yield session

    app.dependency_overrides[get_session] = _override_get_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield SimpleNamespace(client=client, sessionmaker=sessionmaker)
    app.dependency_overrides.clear()
    await engine.dispose()


async def _account(session) -> StaffAccount:
    account = StaffAccount(
        email=f"{uuid4().hex[:10]}@conta.example",
        name="Conta Sintética Nome",
        password_hash="!",
    )
    session.add(account)
    await session.flush()
    return account


async def _tenant(world, *members) -> tuple[Tenant, list[dict]]:
    """One clinic whose members are `(account | None, professional_id | None)` pairs.

    A member's `account` may be `"new"` (a fresh account) or a `StaffAccount` shared with
    another clinic. Returns the tenant and, per member, `{"account_id", "professional_id"}`.
    """
    seeded: list[dict] = []
    async with world.sessionmaker() as session, session.begin():
        tenant = Tenant(clinic_name="Clínica Sintética")
        session.add(tenant)
        await session.flush()
        for account, professional_id in members:
            if account == "new":
                account = await _account(session)
            session.add(
                User(
                    tenant_id=tenant.id,
                    account_id=account.id if account else None,
                    email=f"{uuid4().hex[:10]}@clinica.example",
                    name="Pessoa Sintética Nome",
                    password_hash="!",
                    role="doctor",
                    professional_id=professional_id,
                )
            )
            seeded.append(
                {
                    "account_id": str(account.id) if account else None,
                    "professional_id": str(professional_id) if professional_id else None,
                }
            )
    return tenant, seeded


async def _get(world, tenant_id, headers=_KEY):
    return await world.client.get(_PATH.format(tenant_id=tenant_id), headers=headers)


# --- Pair-key gate ----------------------------------------------------------------------


async def test_key_unset_is_forbidden(world):
    """conftest forces SECRETARIA_API_KEY empty: fail CLOSED (403)."""
    assert (await _get(world, uuid4())).status_code == 403


async def test_a_wrong_key_is_unauthorized(world, monkeypatch):
    _set_pair_key(monkeypatch)
    resp = await _get(world, uuid4(), headers={"X-Internal-Api-Key": "not-the-key"})
    assert resp.status_code == 401


async def test_no_key_header_is_unauthorized(world, monkeypatch):
    _set_pair_key(monkeypatch)
    assert (await _get(world, uuid4(), headers={})).status_code == 401


# --- The answer -------------------------------------------------------------------------


async def test_linked_professionals_are_returned_as_a_bare_list(world, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant, seeded = await _tenant(
        world, ("new", uuid4()), ("new", uuid4()), ("new", None), (None, uuid4())
    )

    resp = await _get(world, tenant.id)

    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body, list)
    # Only users with BOTH a professional_id and a personal account are linked.
    assert sorted(body, key=lambda i: i["professional_id"]) == sorted(
        seeded[:2], key=lambda i: i["professional_id"]
    )


async def test_tenant_without_professionals_is_an_empty_list(world, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant, _ = await _tenant(world, ("new", None))
    resp = await _get(world, tenant.id)
    assert resp.status_code == 200 and resp.json() == []


async def test_unknown_tenant_is_an_empty_list_not_an_error(world, monkeypatch):
    """Same as `professional-emails`: unknown and empty answer alike."""
    _set_pair_key(monkeypatch)
    resp = await _get(world, uuid4())
    assert resp.status_code == 200 and resp.json() == []


async def test_the_answer_carries_only_the_two_ids_never_email_or_name(world, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant, _ = await _tenant(world, ("new", uuid4()))

    resp = await _get(world, tenant.id)

    (item,) = resp.json()
    assert set(item) == {"professional_id", "account_id"}
    assert "@" not in resp.text
    assert "Nome" not in resp.text  # neither user.name nor account.name


async def test_the_same_person_in_two_clinics_keeps_one_account_id(world, monkeypatch):
    """The point of the endpoint: two memberships of one person share `account_id`."""
    _set_pair_key(monkeypatch)
    async with world.sessionmaker() as session, session.begin():
        shared = await _account(session)
    pro_a, pro_b = uuid4(), uuid4()
    clinic_a, _ = await _tenant(world, (shared, pro_a))
    clinic_b, _ = await _tenant(world, (shared, pro_b))

    body_a = (await _get(world, clinic_a.id)).json()
    body_b = (await _get(world, clinic_b.id)).json()

    assert body_a == [{"professional_id": str(pro_a), "account_id": str(shared.id)}]
    assert body_b == [{"professional_id": str(pro_b), "account_id": str(shared.id)}]


async def test_tenant_isolation(world, monkeypatch):
    """Asking about one clinic never returns another clinic's professional."""
    _set_pair_key(monkeypatch)
    alfa, _ = await _tenant(world, ("new", uuid4()))
    beta_pro = uuid4()
    beta, beta_seeded = await _tenant(world, ("new", beta_pro))

    alfa_body = (await _get(world, alfa.id)).json()
    beta_body = (await _get(world, beta.id)).json()

    assert str(beta_pro) not in [i["professional_id"] for i in alfa_body]
    assert beta_seeded[0]["account_id"] not in [i["account_id"] for i in alfa_body]
    assert [i["professional_id"] for i in beta_body] == [str(beta_pro)]


async def test_a_malformed_tenant_id_is_a_422(world, monkeypatch):
    _set_pair_key(monkeypatch)
    assert (await _get(world, "not-a-uuid")).status_code == 422


# --- Only ACCEPTED, live memberships link (final wave C1) ---------------------------------
#
# Inviting an existing e-mail writes a `User` row with the person's `account_id` at once
# (`services/staff_invitations.invite_existing`, `membership_pending=True`). Returning that
# row would let a clinic join another clinic's doctor's agenda just by typing his e-mail —
# the spec forbids it ("never by typed e-mail"). A pending invite, a revoked member or a
# disabled personal account therefore never appears here.


async def _member(world, tenant_id, account, professional_id, **state) -> None:
    async with world.sessionmaker() as session, session.begin():
        session.add(
            User(
                tenant_id=tenant_id,
                account_id=account.id,
                email=f"{uuid4().hex[:10]}@clinica.example",
                name="Pessoa Sintética Nome",
                password_hash="!account-managed",
                role="doctor",
                professional_id=professional_id,
                **state,
            )
        )


async def _shared_account(world, **state) -> StaffAccount:
    async with world.sessionmaker() as session, session.begin():
        account = await _account(session)
        for key, value in state.items():
            setattr(account, key, value)
    return account


async def test_a_pending_membership_invite_is_never_returned(world, monkeypatch):
    """Clinic C invited a doctor who works at clinic P: until he accepts, C gets nothing."""
    _set_pair_key(monkeypatch)
    shared = await _shared_account(world)
    pro_p, pro_c = uuid4(), uuid4()
    clinic_p, _ = await _tenant(world, (shared, pro_p))
    clinic_c, _ = await _tenant(world)
    await _member(world, clinic_c.id, shared, pro_c, membership_pending=True)

    assert (await _get(world, clinic_c.id)).json() == []
    # P's accepted membership is untouched by C's pending invite.
    assert (await _get(world, clinic_p.id)).json() == [
        {"professional_id": str(pro_p), "account_id": str(shared.id)}
    ]


async def test_a_revoked_member_is_never_returned(world, monkeypatch):
    _set_pair_key(monkeypatch)
    shared = await _shared_account(world)
    tenant, _ = await _tenant(world)
    await _member(world, tenant.id, shared, uuid4(), access_revoked_at=datetime.now(UTC))

    assert (await _get(world, tenant.id)).json() == []


async def test_a_disabled_personal_account_is_never_returned(world, monkeypatch):
    _set_pair_key(monkeypatch)
    disabled = await _shared_account(world, disabled_at=datetime.now(UTC))
    tenant, _ = await _tenant(world, (disabled, uuid4()))

    assert (await _get(world, tenant.id)).json() == []


async def test_an_accepted_membership_is_returned_in_each_clinic(world, monkeypatch):
    """Accepted in both clinics (pending flipped to False) -> both answer the pair."""
    _set_pair_key(monkeypatch)
    shared = await _shared_account(world)
    pro_a, pro_b = uuid4(), uuid4()
    clinic_a, _ = await _tenant(world)
    clinic_b, _ = await _tenant(world)
    await _member(world, clinic_a.id, shared, pro_a, membership_pending=False)
    await _member(world, clinic_b.id, shared, pro_b, membership_pending=False)

    assert (await _get(world, clinic_a.id)).json() == [
        {"professional_id": str(pro_a), "account_id": str(shared.id)}
    ]
    assert (await _get(world, clinic_b.id)).json() == [
        {"professional_id": str(pro_b), "account_id": str(shared.id)}
    ]


async def test_professional_accounts_ignore_removed(world, monkeypatch):
    """TASK-124: a person removed from the clinic is no professional of it any more, whatever
    their row still says. `remove_member` drops `account_id`, but the read must not depend on it:
    a removed row that still carries an account answers nothing."""
    _set_pair_key(monkeypatch)
    live_pro, removed_pro = uuid4(), uuid4()
    tenant, seeded = await _tenant(world, ("new", live_pro))
    async with world.sessionmaker() as session, session.begin():
        account = await _account(session)
        session.add(
            User(
                tenant_id=tenant.id,
                account_id=account.id,
                email=f"{uuid4().hex[:10]}@clinica.example",
                name="Pessoa Removida Sintetica",
                password_hash="!removed",
                role="doctor",
                professional_id=removed_pro,
                removed_at=datetime.now(UTC),
            )
        )

    resp = await _get(world, tenant.id)

    assert resp.status_code == 200
    assert resp.json() == seeded
    assert str(removed_pro) not in resp.text
    assert str(account.id) not in resp.text
