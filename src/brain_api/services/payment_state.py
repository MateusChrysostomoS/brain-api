"""Payment state of a clinic, as Brain decides it (TASK-093 Plano 1).

Brain (brain-api) is the ONLY authority on whether a clinic's payment is in order; the
Portal and secretarIA only read the answer. This module is the single place that maps the
resolved entitlement (`services/entitlements.py::resolve_entitlement`) to one of four words:

- `paid`       — status active/trialing AND the clinic's product on: secretarIA for a
                 secretarIA clinic (the default), PreCheck for a clinic without secretarIA
                 (`has_secretaria=False`, TASK-093 follow-up, owner 2026-11-24). A
                 subscription scheduled to cancel at the end of the period stays `paid`
                 until Stripe actually flips the status (the period was paid; no false alarm).
- `overdue`    — past_due, unpaid (billing keeps Stripe's `unpaid` since the same
                 follow-up), incomplete, incomplete_expired.
- `canceled`   — canceled.
- `never_paid` — everything else: the inert row of a fresh signup (`inactive`), no row at
                 all, an active subscription WITHOUT the clinic's product (e.g. PreCheck paid
                 but the secretarIA it chose never paid), or a status nobody knows yet (fail
                 toward "not paid", never toward an alarm).

Pure and in-process: no DB, no network, no Stripe. Which product is "the clinic's" is
decided by the caller (`services/secretaria_access.py::secretaria_access`).
"""

from typing import Literal

from brain_api.schemas.entitlement import EntitlementOut
from brain_api.services.entitlements import ACTIVE_STATUSES

PaymentState = Literal["paid", "overdue", "canceled", "never_paid"]

#: Stripe subscription statuses that mean "money is owed and not coming in".
OVERDUE_STATUSES = ("past_due", "unpaid", "incomplete", "incomplete_expired")


def payment_state(ent: EntitlementOut, *, has_secretaria: bool = True) -> PaymentState:
    """Map a resolved entitlement to `paid | overdue | canceled | never_paid`.

    `has_secretaria=False` (a clinic without secretarIA, e.g. PreCheck only) reads the payment
    through the PreCheck product instead of the secretarIA one."""
    product_on = ent.products.secretaria if has_secretaria else ent.products.precheck
    return payment_state_for(ent.status, product_on)


def payment_state_for(status: str | None, product_enabled: bool | None) -> PaymentState:
    """The same mapping from the two raw values — for callers holding the ORM row (the
    Stripe webhook compares the state before and after applying an event; only the moves
    INTO `overdue`/`canceled` matter there, and those depend on the status alone)."""
    if status in ACTIVE_STATUSES:
        return "paid" if product_enabled else "never_paid"
    if status in OVERDUE_STATUSES:
        return "overdue"
    if status == "canceled":
        return "canceled"
    return "never_paid"
