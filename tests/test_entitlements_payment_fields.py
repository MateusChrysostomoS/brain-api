"""TASK-093 Plano 1 Task 3 — `GET /entitlements` tells the Portal about the payment.

Three ADDITIVE fields on the payload the Portal already reads after login:
- `payment_state`: `paid | overdue | canceled | never_paid` (services/payment_state.py);
- `can_manage_billing`: may this caller fix the payment? Same rule as the billing routes'
  `require_billing_manager` (a "gestor": manager, or a doctor owner/manager; never a
  secretary; never inside a test clinic, whose billing routes all answer 403);
- `secretaria_access`: does the clinic have secretarIA (paid for it at least once),
  whatever the payment now — the same rule as the hub token. Merely CHOSEN at signup and
  never paid is False (review H2, owner 2026-11-25). False (e.g. PreCheck only) means
  the Portal shows only what the clinic has: anamneses (owner answer, 2026-11-24).
Every pre-existing field keeps its exact value.
"""

from uuid import uuid4

import pytest

from brain_api.api import entitlements as entitlements_api
from brain_api.api.deps import Principal
from brain_api.models import Entitlement, SignupIntent, Tenant
from brain_api.services.entitlements import resolve_entitlement
from tests._billing_exclusion import exclude_from_billing
from tests.test_rbac import OWNER_A_EMAIL, OWNER_A_PASSWORD, _bearer, _token

NEW_FIELDS = {"payment_state", "can_manage_billing", "secretaria_access", "payment_problem"}


async def _clinic(
    session,
    *,
    status: str,
    plan: str = "free",
    secretaria: bool = False,
    precheck: bool = False,
    chosen: list[str] | None = None,
    is_test: bool = False,
) -> Tenant:
    tenant = Tenant(clinic_name="Clinica Y")
    session.add(tenant)
    await session.flush()
    if is_test:
        exclude_from_billing(tenant.id)
    session.add(
        Entitlement(
            tenant_id=tenant.id,
            plan=plan,
            status=status,
            secretaria_enabled=secretaria,
            precheck_enabled=precheck,
        )
    )
    if chosen is not None:
        session.add(
            SignupIntent(
                name="Dra Y",
                clinic_name="Clinica Y",
                email=f"{uuid4().hex}@example.com",
                whatsapp_phone="+5511999990000",
                catalog_ids=chosen,
                tenant_id=tenant.id,
            )
        )
    await session.commit()
    return tenant


def _caller(tenant: Tenant, *, role="doctor", is_owner=False, is_manager=False) -> Principal:
    return Principal(
        user_id=str(uuid4()),
        tenant_id=tenant.id,
        role=role,
        is_owner=is_owner,
        is_manager=is_manager,
    )


async def _read(session, principal: Principal):
    return await entitlements_api.get_entitlements(principal=principal, session=session)


CLINICS = {
    "paid": dict(status="active", plan="secretaria_basico", secretaria=True),
    "overdue": dict(status="past_due", plan="secretaria_basico", secretaria=True),
    "canceled": dict(status="canceled", plan="secretaria_basico"),
    "never_paid": dict(status="inactive", chosen=["secretaria_basico"]),
}


@pytest.mark.parametrize("state", sorted(CLINICS))
async def test_payment_state_for_each_state(db_session, state):
    tenant = await _clinic(db_session, **CLINICS[state])

    out = await _read(db_session, _caller(tenant, is_owner=True, is_manager=True))

    assert out.payment_state == state
    # never paid = no product yet: only chosen at signup (review H2, owner 2026-11-25)
    assert out.secretaria_access is (state != "never_paid")


async def test_precheck_only_clinic_has_no_secretaria_access(db_session):
    tenant = await _clinic(
        db_session, status="active", plan="precheck_basic", precheck=True,
        chosen=["precheck_basic"],
    )

    out = await _read(db_session, _caller(tenant, is_owner=True, is_manager=True))

    assert out.secretaria_access is False
    assert out.payment_state == "paid"  # read through PreCheck, the product it has


# TASK-093 follow-up (owner, 2026-11-24): the payment banner works for PreCheck clinics too.
PRECHECK_ONLY = {
    "paid": dict(
        status="active", plan="precheck_basic", precheck=True, chosen=["precheck_basic"]
    ),
    "overdue": dict(status="past_due", plan="precheck_basic", precheck=True),
    "canceled": dict(status="canceled", plan="precheck_basic"),
    "never_paid": dict(status="inactive", chosen=["precheck_basic"]),
}


@pytest.mark.parametrize("state", sorted(PRECHECK_ONLY))
async def test_precheck_only_clinic_reads_its_payment_through_precheck(db_session, state):
    tenant = await _clinic(db_session, **PRECHECK_ONLY[state])

    out = await _read(db_session, _caller(tenant, is_owner=True, is_manager=True))

    assert out.payment_state == state
    assert out.secretaria_access is False


async def test_precheck_signup_never_paid_has_no_secretaria_access(db_session):
    tenant = await _clinic(db_session, status="inactive", chosen=["precheck_basic"])

    out = await _read(db_session, _caller(tenant, is_owner=True, is_manager=True))

    assert out.secretaria_access is False


@pytest.mark.parametrize(
    ("role", "is_owner", "is_manager", "expected"),
    [
        ("manager", False, False, True),
        ("doctor", True, False, True),
        ("doctor", False, True, True),
        ("doctor", False, False, False),  # a doctor who is not a gestor
        ("secretary", False, False, False),
        ("secretary", True, True, False),  # a secretary never manages billing
    ],
)
async def test_can_manage_billing_follows_the_billing_role_rule(
    db_session, role, is_owner, is_manager, expected
):
    tenant = await _clinic(db_session, **CLINICS["overdue"])

    out = await _read(
        db_session, _caller(tenant, role=role, is_owner=is_owner, is_manager=is_manager)
    )

    assert out.can_manage_billing is expected


async def test_test_clinic_manager_cannot_manage_billing(db_session):
    """The billing routes answer 403 inside a test clinic; never offer a dead button."""
    tenant = await _clinic(
        db_session, status="active", plan="secretaria_basico", secretaria=True, is_test=True
    )

    out = await _read(db_session, _caller(tenant, role="manager"))

    assert out.can_manage_billing is False
    assert out.payment_state == "paid"


@pytest.mark.parametrize("state", sorted(CLINICS))
async def test_old_fields_are_unchanged(db_session, state):
    tenant = await _clinic(db_session, **CLINICS[state])

    out = await _read(db_session, _caller(tenant, role="manager"))
    before = await resolve_entitlement(db_session, tenant.id)

    assert out.model_dump(exclude=NEW_FIELDS) == before.model_dump()


# --- Why the renewal was not paid, for the Portal too (owner, 2026-12-11) ---------------


async def test_overdue_clinic_carries_the_reason(db_session, monkeypatch):
    tenant = await _clinic(db_session, **CLINICS["overdue"])
    seen = []

    async def reason(ent):
        seen.append(ent.tenant_id)
        return "card_declined"

    monkeypatch.setattr(entitlements_api.pending_payment, "read_payment_problem", reason)

    out = await _read(db_session, _caller(tenant, role="manager"))

    assert out.payment_state == "overdue"
    assert out.payment_problem == "card_declined"
    assert seen == [tenant.id]


@pytest.mark.parametrize("state", ["paid", "canceled", "never_paid"])
async def test_only_an_overdue_clinic_asks_stripe_why(db_session, monkeypatch, state):
    """Every Portal login reads this route: only an overdue clinic costs a Stripe read."""
    tenant = await _clinic(db_session, **CLINICS[state])

    async def never(_ent):
        raise AssertionError("no Stripe read outside an overdue payment")

    monkeypatch.setattr(entitlements_api.pending_payment, "read_payment_problem", never)

    out = await _read(db_session, _caller(tenant, role="manager"))

    assert out.payment_problem is None


async def test_a_reason_that_cannot_be_read_never_breaks_the_route(db_session, monkeypatch):
    tenant = await _clinic(db_session, **CLINICS["overdue"])

    async def boom(_ent):
        raise RuntimeError("stripe down")

    monkeypatch.setattr(entitlements_api.pending_payment, "read_payment_problem", boom)

    out = await _read(db_session, _caller(tenant, role="manager"))

    assert out.payment_state == "overdue"
    assert out.payment_problem is None


async def test_route_carries_the_new_fields_on_the_wire(client):
    """Clínica A of the seeded client is PreCheck-only and its owner is a gestor."""
    owner = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)

    resp = await client.get("/entitlements", headers=_bearer(owner))

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["payment_state"] == "paid"  # PreCheck-only and paying
    assert body["can_manage_billing"] is True
    assert body["secretaria_access"] is False
    assert body["payment_problem"] is None  # paying: nothing to explain
    for old in ("products", "channels", "plan", "status", "addons", "limits", "usage"):
        assert old in body
    assert body["products"] == {"precheck": True, "secretaria": False}
