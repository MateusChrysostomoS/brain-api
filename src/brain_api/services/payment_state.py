"""Payment state of a clinic, as Brain decides it (TASK-093 Plano 1).

Brain (brain-api) is the ONLY authority on whether a clinic's payment is in order; the
Portal and secretarIA only read the answer. This module is the single place that maps the
resolved entitlement (`services/entitlements.py::resolve_entitlement`) to one of four words:

- `paid`       — status active/trialing AND the secretarIA product on. A subscription
                 scheduled to cancel at the end of the period stays `paid` until Stripe
                 actually flips the status (the period was paid; no false alarm).
- `overdue`    — past_due, unpaid, incomplete, incomplete_expired.
- `canceled`   — canceled.
- `never_paid` — everything else: the inert row of a fresh signup (`inactive`), no row at
                 all, an active subscription WITHOUT secretarIA (e.g. PreCheck only), or a
                 status nobody knows yet (fail toward "not paid", never toward an alarm).

Pure and in-process: no DB, no network, no Stripe.
"""

from typing import Literal

from brain_api.schemas.entitlement import EntitlementOut
from brain_api.services.entitlements import ACTIVE_STATUSES

PaymentState = Literal["paid", "overdue", "canceled", "never_paid"]

#: Stripe subscription statuses that mean "money is owed and not coming in".
OVERDUE_STATUSES = ("past_due", "unpaid", "incomplete", "incomplete_expired")


def payment_state(ent: EntitlementOut) -> PaymentState:
    """Map a resolved entitlement to `paid | overdue | canceled | never_paid`."""
    return payment_state_for(ent.status, ent.products.secretaria)


def payment_state_for(status: str | None, secretaria_enabled: bool | None) -> PaymentState:
    """The same mapping from the two raw values — for callers holding the ORM row (the
    Stripe webhook compares the state before and after applying an event)."""
    if status in ACTIVE_STATUSES:
        return "paid" if secretaria_enabled else "never_paid"
    if status in OVERDUE_STATUSES:
        return "overdue"
    if status == "canceled":
        return "canceled"
    return "never_paid"
