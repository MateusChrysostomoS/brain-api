"""Test helper (TASK-118): put a clinic in APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS.

`conftest.py::_billing_excluded_list_reset` empties the list before every test and
monkeypatch restores it after, so additions here never leak between tests."""

from uuid import UUID

from brain_api.config import get_settings


def exclude_from_billing(tenant_id: UUID | str) -> None:
    settings = get_settings()
    current = settings.APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS
    settings.APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS = ",".join(
        part for part in (current, str(tenant_id)) if part
    )
