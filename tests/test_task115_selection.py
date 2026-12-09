"""TASK-115 Plan 2 Task 2: every secretarIA plan is sold as ONE flat price + ONE
`{plan}_metered_appointments` price; legacy per-patient/professional/reminder companions are
never attached to a new subscription but old subscriptions carrying them stay recognised.
"""

import json

import pytest
from fastapi import HTTPException
from structlog.testing import capture_logs

from brain_api.services import billing
from tests.billing_fakes import PRICE_MAP, install_fake_settings, make_sub


@pytest.fixture(autouse=True)
def _settings(monkeypatch):
    install_fake_settings(monkeypatch)


def _install_map_without(monkeypatch, *keys: str) -> None:
    price_map = {k: v for k, v in PRICE_MAP.items() if k not in keys}
    install_fake_settings(monkeypatch, STRIPE_PRICE_MAP=json.dumps(price_map))


def test_interfaces():
    assert billing.METERED_APPOINTMENTS_SUFFIX == "_metered_appointments"
    assert set(billing.LEGACY_METERED_SUFFIXES) == {
        "_metered_patients",
        "_metered_professionals",
        "_metered_reminders",
    }
    assert billing.metered_appointments_price_for("secretaria_anual") == "price_sec_y_appt"
    assert billing.metered_appointments_price_for("precheck_basic") is None


@pytest.mark.parametrize(
    "plan,flat,appt",
    [
        ("secretaria_basico", "price_sec_m", "price_sec_m_appt"),
        ("secretaria_anual", "price_sec_y", "price_sec_y_appt"),
        ("complete_clinic_combo", "price_combo", "price_combo_appt"),
    ],
)
def test_items_are_flat_plus_appointments_only(plan, flat, appt):
    items = billing._selection_price_items(billing.validate_selection(plan, []))
    assert items == [(flat, "1"), (appt, None)]  # no legacy companions, ever


def test_addons_sit_between_flat_and_appointments():
    items = billing._selection_price_items(
        billing.validate_selection("secretaria_basico", ["multi_professional"])
    )
    assert items == [("price_sec_m", "1"), ("price_multipro", "1"), ("price_sec_m_appt", None)]


def test_secretaria_plan_without_appointments_price_is_503(monkeypatch):
    _install_map_without(monkeypatch, "secretaria_anual_metered_appointments")
    with pytest.raises(HTTPException) as exc:
        billing.validate_selection("secretaria_anual", [])
    assert exc.value.status_code == 503
    assert exc.value.detail == "price_not_configured:secretaria_anual_metered_appointments"


def test_secretaria_plan_without_flat_price_is_503(monkeypatch):
    # The three legacy companions are still in the map: they no longer waive the flat price.
    _install_map_without(monkeypatch, "secretaria_basico")
    with pytest.raises(HTTPException) as exc:
        billing.validate_selection("secretaria_basico", [])
    assert exc.value.status_code == 503
    assert exc.value.detail == "price_not_configured:secretaria_basico"


def test_precheck_tier_needs_no_appointments_price():
    items = billing._selection_price_items(billing.validate_selection("precheck_basic", []))
    assert items == [("price_pc_basic", "1")]


def test_unknown_metered_suffix_rejected():  # parse-time guard still loud
    with pytest.raises(ValueError):
        billing._parse_price_map('{"secretaria_basico_metered_foo": "p"}')


def test_legacy_suffixes_still_parse():
    parsed = billing._parse_price_map(
        json.dumps(
            {
                "secretaria_basico_metered_patients": "a",
                "secretaria_basico_metered_professionals": "b",
                "secretaria_basico_metered_reminders": "c",
                "secretaria_basico_metered": "d",
                "secretaria_anual_metered_appointments": "e",
            }
        )
    )
    assert parsed["secretaria_anual_metered_appointments"] == "e"


@pytest.mark.parametrize(
    "prices,expected",
    [
        (["price_sec_y", "price_sec_y_appt"], "secretaria_anual"),
        (["price_sec_y_appt"], "secretaria_anual"),  # companion alone is evidence
        (["price_sec_m", "price_sec_m_appt"], "secretaria_basico"),
        (["price_sec_pat", "price_sec_pro", "price_sec_rem"], "secretaria_basico"),  # legacy
        (["price_combo", "price_combo_appt"], "complete_clinic_combo"),
    ],
)
def test_families_from_new_and_legacy_items(prices, expected):
    assert billing._families_from_subscription(make_sub(*prices)).secretaria_plan == expected


def test_appointments_companion_is_not_an_addon():
    fam = billing._families_from_subscription(make_sub("price_sec_y", "price_sec_y_appt"))
    assert fam.addon_qty == {}


def test_monthly_and_yearly_items_together_resolve_to_yearly_and_log():
    with capture_logs() as logs:
        fam = billing._families_from_subscription(make_sub("price_sec_m", "price_sec_y"))
    assert fam.secretaria_plan == "secretaria_anual"
    conflicts = [e for e in logs if e["event"] == "stripe_subscription_conflicting_plans"]
    assert conflicts and conflicts[0]["kind"] == "several_secretaria_plans"


def test_yearly_preference_does_not_depend_on_item_order():
    fam = billing._families_from_subscription(make_sub("price_sec_y_appt", "price_sec_pat"))
    assert fam.secretaria_plan == "secretaria_anual"


def test_proration_for_secretaria_items_invoices_now():
    items = billing._selection_price_items(billing.validate_selection("secretaria_basico", []))
    assert billing.proration_for_items(items) == "always_invoice"
