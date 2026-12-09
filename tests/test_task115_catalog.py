"""TASK-115 Plan 2, Task 1 — catalog offers (secretaria_anual, booked_appointments, combo quota)."""

from types import SimpleNamespace

from brain_api.services import billing, catalog


def test_secretaria_anual_is_assignable_yearly_secretaria_plan():
    p = catalog.get_plan("secretaria_anual")
    assert p and p.secretaria and not p.precheck and p.interval == "year"
    assert p.secretaria_tier == catalog.TIER_BASICO
    assert p.base_limits == catalog.get_plan("secretaria_basico").base_limits
    assert "secretaria_anual" in catalog.ASSIGNABLE_PLAN_IDS


def test_monthly_plans_default_interval():
    assert {
        catalog.get_plan(i).interval
        for i in ("secretaria_basico", "complete_clinic_combo", "precheck_basic")
    } == {"month"}


def test_combo_carries_precheck_basic_quota():  # D6
    combo = catalog.get_plan("complete_clinic_combo")
    basic = catalog.get_plan("precheck_basic")
    assert (
        combo.base_limits[catalog.LIMIT_PRECHECK_CONSULTATIONS]
        == basic.base_limits[catalog.LIMIT_PRECHECK_CONSULTATIONS]
    )


def test_booked_appointments_is_a_limit_key():
    assert "booked_appointments" in catalog.LIMIT_KEYS
    assert catalog.compute_limits("secretaria_anual")["booked_appointments"] == 0


def test_compose_accepts_anual_as_secretaria_slot():
    state = catalog.compose_entitlement_state("secretaria_anual", "precheck_start")
    assert state["plan"] == "secretaria_anual" and state["precheck_plan"] == "precheck_start"


def test_manual_precheck_from_combo_is_basic():
    ent = SimpleNamespace(
        plan="complete_clinic_combo", precheck_plan=None, manual_products=["precheck"]
    )
    assert billing._manual_precheck_plan(ent) == "precheck_basic"


def test_secretaria_plan_ids_and_display_names():
    assert catalog.SECRETARIA_PLAN_IDS == (
        "secretaria_basico",
        "secretaria_anual",
        "complete_clinic_combo",
    )
    assert catalog.PLAN_SECRETARIA_ANUAL == "secretaria_anual"
    assert catalog.get_plan("secretaria_anual").name == "secretarIA Anual"
    assert catalog.get_plan("secretaria_basico").name == "secretarIA Mensal"
    assert catalog.get_plan("complete_clinic_combo").name == "PreCheck + secretarIA"
