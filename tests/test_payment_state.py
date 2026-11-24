"""TASK-093 Plano 1 Task 1 — the payment-state mapper (`services/payment_state.py`).

Brain is the ONLY authority on "is this clinic's payment in order" (DESIGN.md, owner
decision 5). One pure function turns the resolved entitlement into exactly one of
`paid | overdue | canceled | never_paid`; secretarIA and the Portal only read it.
"""

from uuid import uuid4

import pytest

from brain_api.models import Entitlement, Tenant
from brain_api.schemas.entitlement import ChannelsOut, EntitlementOut, ProductsOut
from brain_api.schemas.signup import SignupIntentCreate
from brain_api.services import signup as signup_service
from brain_api.services.entitlements import resolve_entitlement
from brain_api.services.payment_state import payment_state


def _ent(status: str, *, secretaria: bool = True, precheck: bool = False) -> EntitlementOut:
    return EntitlementOut(
        tenant_id=uuid4(),
        clinic_name="Clinica",
        products=ProductsOut(precheck=precheck, secretaria=secretaria),
        channels=ChannelsOut(whatsapp=False, brain_message=True),
        plan="secretaria_basico" if secretaria else "free",
        status=status,
    )


@pytest.mark.parametrize(
    ("status", "secretaria", "expected"),
    [
        ("active", True, "paid"),
        ("trialing", True, "paid"),
        # Bought nothing for secretarIA: not "in order" for the secretary, never alarming.
        ("active", False, "never_paid"),
        ("trialing", False, "never_paid"),
        ("past_due", True, "overdue"),
        ("unpaid", True, "overdue"),
        ("incomplete", True, "overdue"),
        ("incomplete_expired", True, "overdue"),
        ("canceled", True, "canceled"),
        # The inert row a fresh signup gets (and the no-row default of resolve_entitlement).
        ("inactive", False, "never_paid"),
        # A status Stripe may invent tomorrow: never "paid", never an alarm word.
        ("paused", True, "never_paid"),
        ("", True, "never_paid"),
    ],
)
def test_payment_state_table(status: str, secretaria: bool, expected: str) -> None:
    assert payment_state(_ent(status, secretaria=secretaria)) == expected


def test_cancel_at_period_end_still_active_reads_paid() -> None:
    """A subscription scheduled to cancel at the end of the period is still `active` in our
    row until Stripe flips it (the schedule lives in `cancel_scheduled_at`, which the
    resolved entitlement does not even carry): the period was paid, so no false alarm."""
    assert payment_state(_ent("active", secretaria=True)) == "paid"


@pytest.mark.parametrize(
    ("status", "precheck", "expected"),
    [
        ("active", True, "paid"),
        ("trialing", True, "paid"),
        ("active", False, "never_paid"),
        ("past_due", True, "overdue"),
        ("unpaid", False, "overdue"),
        ("canceled", False, "canceled"),
        ("inactive", False, "never_paid"),
    ],
)
def test_clinic_without_secretaria_reads_its_payment_through_precheck(
    status: str, precheck: bool, expected: str
) -> None:
    """TASK-093 follow-up (owner, 2026-11-24): a PreCheck-only clinic that pays reads `paid`
    — its payment is about the product it has, not about a secretary it never bought."""
    ent = _ent(status, secretaria=False, precheck=precheck)
    assert payment_state(ent, has_secretaria=False) == expected


def test_secretaria_clinic_still_reads_through_the_secretary() -> None:
    """PreCheck paid but the secretarIA it chose never paid: still `never_paid` for it."""
    ent = _ent("active", secretaria=False, precheck=True)
    assert payment_state(ent, has_secretaria=True) == "never_paid"


def test_overdue_and_canceled_do_not_depend_on_the_product_flag() -> None:
    """The billing problem is about the subscription, whatever product flags it left."""
    assert payment_state(_ent("past_due", secretaria=False)) == "overdue"
    assert payment_state(_ent("canceled", secretaria=False)) == "canceled"


# --- Step 5: characterization (Task 2 depends on it) -----------------------------------
#
# RESULT (recorded 2026-11-24, see the assertions below):
# - A clinic fresh out of `register_signup` (even one that picked a secretarIA plan) has
#   plan="free", status="inactive", products precheck=False / secretaria=False. The plan it
#   chose lives on the signup intent, NOT on the entitlement.
# - A PreCheck-only clinic has status active/trialing, precheck=True, secretaria=False.
# So `products.secretaria` alone CANNOT tell "never paid" from "PreCheck only" (both False);
# the STATUS can: a PreCheck-only clinic is active/trialing, a never-paid one is not.


async def test_characterize_fresh_signup(db_session) -> None:
    reg = await signup_service.register_signup(
        db_session,
        SignupIntentCreate(
            name="Dra Teste",
            clinic_name="Clinica Nova",
            email="nova@example.com",
            whatsapp_phone="+5511999990000",
            password="senha1234",
            catalog_ids=["secretaria_basico"],
        ),
    )
    await db_session.commit()
    ent = await resolve_entitlement(db_session, reg.user.tenant_id)
    assert (ent.plan, ent.status) == ("free", "inactive")
    assert (ent.products.precheck, ent.products.secretaria) == (False, False)
    assert payment_state(ent) == "never_paid"


async def test_characterize_precheck_only_clinic(db_session) -> None:
    tenant = Tenant(clinic_name="So PreCheck")
    db_session.add(tenant)
    await db_session.flush()
    db_session.add(
        Entitlement(
            tenant_id=tenant.id,
            plan="precheck_basic",
            precheck_plan=None,
            status="active",
            precheck_enabled=True,
            secretaria_enabled=False,
        )
    )
    await db_session.commit()
    ent = await resolve_entitlement(db_session, tenant.id)
    assert ent.status == "active"
    assert (ent.products.precheck, ent.products.secretaria) == (True, False)
    assert payment_state(ent) == "never_paid"
