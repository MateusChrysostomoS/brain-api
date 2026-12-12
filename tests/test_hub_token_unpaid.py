"""TASK-093 Plano 1 Task 2 — the secretarIA hub token no longer locks on payment.

Owner decisions (DESIGN.md 1-2, answers of 2026-11-24, and 2026-11-25 after the review):
- a secretarIA clinic that PAID at least once and whose payment is no longer in order
  (overdue, canceled) still gets a hub token and a live session: the doctor keeps entering
  and configuring;
- a clinic that NEVER paid secretarIA (it only chose it at signup) gets no hub: it was never
  provisioned in secretarIA (review H2) and, in the owner's words (2026-11-25), a clinic
  that never paid does not even enter the Portal;
- the secretary stays silent: the reply gate secretarIA's workers read is the OTHER internal
  route (`/internal/tenants/{id}/entitlements`), which is untouched and stays closed;
- a clinic with PreCheck only (bought, or merely chosen at signup) NEVER gets the secretarIA
  hub — in the Portal it only sees anamneses;
- clinics in APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS need no payment: they are born active.

`active` changes meaning: "token and user valid AND this is a secretarIA clinic", whatever
the payment; the payment travels in the additive `payment_state`.

Characterization this relies on (tests/test_payment_state.py, Task 1 Step 5): a fresh signup
is plan=free/inactive with no products whatever it chose — the choice lives on its signup
intent; a canceled subscription keeps its `plan` anchor (billing turns only the flags off).
"""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException

from brain_api.api import doctor as doctor_api, internal as internal_api
from brain_api.api.deps import Principal
from brain_api.core.security import create_hub_token
from brain_api.models import Entitlement, SignupIntent, Tenant, User
from brain_api.schemas.internal import HubTokenVerifyIn
from tests._billing_exclusion import exclude_from_billing
from tests.hub_tokens import tamper_hub_token
from tests.signup_helpers import verified_signup
from tests.test_rbac import _bearer


async def _clinic(
    session,
    *,
    status: str | None,
    plan: str = "free",
    secretaria: bool = False,
    precheck: bool = False,
    chosen: list[str] | None = None,
    is_test: bool = False,
) -> tuple[Tenant, User]:
    """One clinic + its owner. `status=None` = no entitlement row at all; `chosen` = the
    catalog ids of its signup intent (None = no intent)."""
    tenant = Tenant(clinic_name="Clinica X")
    session.add(tenant)
    await session.flush()
    if is_test:
        exclude_from_billing(tenant.id)
    user = User(
        tenant_id=tenant.id,
        email=f"{uuid4().hex}@example.com",
        name="Dra X",
        password_hash="not-used",
        role="doctor",
        is_owner=True,
        is_manager=True,
    )
    session.add(user)
    if status is not None:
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
                name="Dra X",
                clinic_name="Clinica X",
                email=user.email,
                whatsapp_phone="+5511999990000",
                catalog_ids=chosen,
                tenant_id=tenant.id,
            )
        )
    await session.commit()
    return tenant, user


def _principal(tenant: Tenant, user: User) -> Principal:
    return Principal(
        user_id=str(user.id),
        tenant_id=tenant.id,
        role="doctor",
        is_owner=True,
        is_manager=True,
        credential_version=user.credential_version,
    )


def _token(tenant: Tenant, user: User, *, version: int | None = None) -> str:
    return create_hub_token(
        tenant_id=str(tenant.id),
        actor_user_id=str(user.id),
        credential_version=user.credential_version if version is None else version,
        role="doctor",
        is_owner=True,
        is_manager=True,
    )


async def _verify(session, token: str):
    return await internal_api.verify_hub_token(HubTokenVerifyIn(token=token), session=session)


# Clinics that ARE secretarIA clinics: the doctor enters whatever the payment.
SECRETARIA_CLINICS = {
    "paid": dict(status="active", plan="secretaria_basico", secretaria=True),
    "overdue": dict(status="past_due", plan="secretaria_basico", secretaria=True),
    # Stripe gave up retrying (owner, 2026-11-24): flags off, plan kept, row says `unpaid`
    "stripe_unpaid": dict(status="unpaid", plan="secretaria_basico", secretaria=False),
    # billing turns the flags off on cancel but keeps the plan anchor
    "canceled": dict(status="canceled", plan="secretaria_basico", secretaria=False),
    "test_clinic": dict(status="active", plan="secretaria_basico", secretaria=True, is_test=True),
}
EXPECTED_STATE = {
    "paid": "paid",
    "overdue": "overdue",
    "stripe_unpaid": "overdue",
    "canceled": "canceled",
    "test_clinic": "paid",
}

# Clinics that are NOT secretarIA clinics: no hub, whatever the payment.
NON_SECRETARIA_CLINICS = {
    "precheck_only_active": dict(
        status="active", plan="precheck_basic", precheck=True, chosen=["precheck_basic"]
    ),
    "precheck_only_overdue": dict(status="past_due", plan="precheck_basic", precheck=True),
    "precheck_only_canceled": dict(status="canceled", plan="precheck_basic"),
    "precheck_signup_never_paid": dict(status="inactive", chosen=["precheck_basic"]),
    # chose secretarIA at signup but never paid: never provisioned there, no hub (review H2)
    "never_paid_signup": dict(status="inactive", chosen=["secretaria_basico"]),
    "never_paid_combo_signup": dict(status="inactive", chosen=["complete_clinic_combo"]),
    "no_row_no_signup": dict(status=None),
    "inert_row_no_signup": dict(status="inactive"),
    # an explicit admin override switching secretarIA off on a paid clinic: unchanged (403)
    "paid_with_secretaria_switched_off": dict(
        status="active", plan="secretaria_basico", secretaria=False
    ),
    "test_clinic_precheck_only": dict(
        status="active", plan="precheck_basic", precheck=True, is_test=True
    ),
}


@pytest.mark.parametrize("case", sorted(SECRETARIA_CLINICS))
async def test_secretaria_clinic_gets_a_hub_token_whatever_the_payment(db_session, case):
    tenant, user = await _clinic(db_session, **SECRETARIA_CLINICS[case])

    out = await doctor_api.secretaria_hub_token(
        principal=_principal(tenant, user), session=db_session
    )

    assert out.hub_token


@pytest.mark.parametrize("case", sorted(SECRETARIA_CLINICS))
async def test_verify_is_active_and_reports_the_payment_state(db_session, case):
    tenant, user = await _clinic(db_session, **SECRETARIA_CLINICS[case])

    body = await _verify(db_session, _token(tenant, user))

    assert body.active is True
    assert body.tenant_id == tenant.id
    assert body.payment_state == EXPECTED_STATE[case]


@pytest.mark.parametrize("case", sorted(NON_SECRETARIA_CLINICS))
async def test_non_secretaria_clinic_is_still_refused_the_hub_token(db_session, case):
    tenant, user = await _clinic(db_session, **NON_SECRETARIA_CLINICS[case])

    with pytest.raises(HTTPException) as refused:
        await doctor_api.secretaria_hub_token(
            principal=_principal(tenant, user), session=db_session
        )

    assert refused.value.status_code == 403
    assert refused.value.detail == "secretaria_not_entitled"


@pytest.mark.parametrize("case", sorted(NON_SECRETARIA_CLINICS))
async def test_non_secretaria_clinic_session_is_still_inactive(db_session, case):
    """A token minted while the clinic still had secretarIA (then it moved to PreCheck
    only) stops working at the next request."""
    tenant, user = await _clinic(db_session, **NON_SECRETARIA_CLINICS[case])

    body = await _verify(db_session, _token(tenant, user))

    assert body.active is False


# --- (c) every non-payment check still refuses -----------------------------------------


async def test_tampered_token_is_refused(db_session):
    tenant, user = await _clinic(db_session, **SECRETARIA_CLINICS["overdue"])
    other, _ = await _clinic(db_session, **SECRETARIA_CLINICS["paid"])
    forged = tamper_hub_token(_token(tenant, user), sub=str(other.id))

    body = await _verify(db_session, forged)

    assert body.active is False
    assert body.payment_state is None


@pytest.mark.parametrize(
    "change",
    ["access_revoked_at", "requires_password_change", "membership_pending", "credential_version"],
)
async def test_user_state_still_refuses_an_unpaid_clinic_session(db_session, change):
    tenant, user = await _clinic(db_session, **SECRETARIA_CLINICS["overdue"])
    token = _token(tenant, user)
    if change == "access_revoked_at":
        user.access_revoked_at = datetime.now(UTC)
    elif change == "credential_version":
        user.credential_version = user.credential_version + 1  # password changed since
    else:
        setattr(user, change, True)
    await db_session.commit()

    body = await _verify(db_session, token)

    assert body.active is False


async def test_token_of_another_clinics_user_is_refused(db_session):
    tenant, _ = await _clinic(db_session, **SECRETARIA_CLINICS["overdue"])
    _, stranger = await _clinic(db_session, **SECRETARIA_CLINICS["paid"])

    body = await _verify(db_session, _token(tenant, stranger))

    assert body.active is False


# --- the secretary's reply gate is a different route and stays closed ------------------


@pytest.mark.parametrize("case", ["overdue", "stripe_unpaid", "canceled", "never_paid_signup"])
async def test_reply_gate_summary_still_closed_for_unpaid_clinics(db_session, case):
    """secretarIA's workers answer patients only when THIS summary says active AND
    secretaria_enabled (services/entitlements_client.py on their side). Opening the hub
    must not open it."""
    tenant, _ = await _clinic(db_session, **{**SECRETARIA_CLINICS, **NON_SECRETARIA_CLINICS}[case])

    summary = await internal_api.internal_entitlements(tenant.id, session=db_session)

    assert not (summary.active and summary.secretaria_enabled)


async def test_reply_gate_summary_open_for_paid_and_test_clinics(db_session):
    for case in ("paid", "test_clinic"):
        tenant, _ = await _clinic(db_session, **SECRETARIA_CLINICS[case])
        summary = await internal_api.internal_entitlements(tenant.id, session=db_session)
        assert summary.active and summary.secretaria_enabled, case


# --- end to end, through the real routes ------------------------------------------------


def _signup_body(email: str, catalog_ids: list[str]) -> dict:
    return {
        "name": "Dra Nova",
        "clinic_name": "Clinica Nova",
        "email": email,
        "whatsapp_phone": "+5511999990000",
        "password": "senha1234",
        "catalog_ids": catalog_ids,
    }


async def test_fresh_secretaria_signup_is_refused_through_the_route(client):
    """Chose secretarIA but never paid: no hub (review H2, owner 2026-11-25)."""
    signup = await verified_signup(
        client,
        _signup_body("nova.sec@example.com", ["secretaria_basico"])
    )
    assert signup.status_code in (200, 201), signup.text
    access = signup.json()["session"]["access_token"]

    minted = await client.post("/doctor/secretaria/hub-token", headers=_bearer(access))

    assert minted.status_code == 403, minted.text


async def test_fresh_precheck_signup_is_refused_through_the_route(client):
    signup = await verified_signup(
        client,
        _signup_body("nova.pre@example.com", ["precheck_basic"])
    )
    assert signup.status_code in (200, 201), signup.text
    access = signup.json()["session"]["access_token"]

    minted = await client.post("/doctor/secretaria/hub-token", headers=_bearer(access))

    assert minted.status_code == 403
    assert minted.json()["detail"] == "secretaria_not_entitled"
