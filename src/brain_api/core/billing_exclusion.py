"""Clinics that never pay: the env list `APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS`.

TASK-118 (2026-12-11, owner decision): the old per-tenant flag `Tenant.is_test` is gone. A
clinic stays outside every payment path (Stripe checkout/portal, webhook, usage meter,
payment e-mails) only while its id is in this list. The same variable, with the same
value, is read by the secretarIA worker (`config.py::appointment_billing_excluded_tenants`),
so one list governs both services.

Format: a JSON list (`["<uuid>", ...]`, value starting with `[`) or comma-separated UUIDs;
whitespace and surrounding quotes are ignored. An entry that is not a UUID is logged and
skipped (never crashes the API and never widens the list).
"""

from __future__ import annotations

import json
from uuid import UUID

from brain_api.config import get_settings
from brain_api.core.logging import get_logger

logger = get_logger(__name__)


def parse_excluded(raw: str) -> frozenset[UUID]:
    value = (raw or "").strip()
    if not value:
        return frozenset()
    items: list[object]
    if value.startswith("["):
        try:
            loaded = json.loads(value)
            items = list(loaded) if isinstance(loaded, list) else []
        except ValueError:
            logger.warning("billing_excluded_list_bad_json")
            return frozenset()
    else:
        items = list(value.split(","))
    out: set[UUID] = set()
    bad = 0
    for item in items:
        text = str(item).strip().strip("'\"").strip()
        if not text:
            continue
        try:
            out.add(UUID(text))
        except ValueError:
            bad += 1
    if bad:
        logger.warning("billing_excluded_list_bad_entries", count=bad)
    return frozenset(out)


def excluded_tenant_ids() -> frozenset[UUID]:
    return parse_excluded(get_settings().APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS)


def is_billing_excluded(tenant_id: UUID | None) -> bool:
    return tenant_id is not None and tenant_id in excluded_tenant_ids()
