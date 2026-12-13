"""Discounts on a clinic's Stripe subscription, for the admin tenants table (TASK-120).

The owner gives some clinics a custom price as a Stripe coupon on the subscription (e.g.
R$ 49,99 off the monthly fee, forever). Nothing local records it: the webhook keeps only
the plan, status and period. So the admin list asks Stripe, but only for the clinics that
actually pay (live subscription, see `services/admin.py::list_tenants`), with a short
in-process cache so paging the table does not hammer Stripe.

Fail-soft by design: any Stripe failure (no key, network, unknown id) returns `None` and the
table simply shows no discount mark. It never turns the admin list into a 5xx.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from brain_api.core.logging import get_logger

logger = get_logger(__name__)

#: How long one subscription's discounts are reused before asking Stripe again.
CACHE_TTL_SECONDS = 300


@dataclass(frozen=True)
class DiscountInfo:
    """One coupon applied to a subscription. Exactly one of `amount_off` (smallest currency
    unit, e.g. 4999 = R$ 49,99) and `percent_off` is set; `duration` is Stripe's
    `once | repeating | forever`."""

    amount_off: int | None
    percent_off: float | None
    currency: str | None
    duration: str | None


_cache: dict[str, tuple[float, tuple[DiscountInfo, ...]]] = {}


def clear_cache() -> None:
    """Forget every cached answer (tests)."""
    _cache.clear()


def _coupon_of(discount: dict[str, Any]) -> dict[str, Any] | str | None:
    """The coupon of a Discount object, in both API shapes: `discount.coupon` (up to
    `2025-07-30.basil`, the version brain-api pins) and `discount.source.coupon` (later)."""
    coupon = discount.get("coupon")
    if coupon is None:
        source = discount.get("source")
        if isinstance(source, dict):
            coupon = source.get("coupon")
    return coupon


def _info(coupon: dict[str, Any]) -> DiscountInfo | None:
    amount_off = coupon.get("amount_off")
    percent_off = coupon.get("percent_off")
    if amount_off is None and percent_off is None:
        return None
    return DiscountInfo(
        amount_off=int(amount_off) if amount_off is not None else None,
        percent_off=float(percent_off) if percent_off is not None else None,
        currency=str(coupon["currency"]) if coupon.get("currency") else None,
        duration=str(coupon["duration"]) if coupon.get("duration") else None,
    )


async def _fetch(subscription_id: str) -> tuple[DiscountInfo, ...]:
    # Imported here: `billing` is a large module and this one is imported by `admin`.
    from brain_api.services import billing

    sub = await billing._stripe_get(
        f"/v1/subscriptions/{quote(subscription_id, safe='')}?expand[]=discounts",
        missing_ok=True,
    )
    raw: list[Any] = list(sub.get("discounts") or [])
    legacy = sub.get("discount")  # older API versions: one Discount object
    if isinstance(legacy, dict):
        raw.append(legacy)

    found: list[DiscountInfo] = []
    seen: set[str] = set()
    for discount in raw:
        if not isinstance(discount, dict):
            continue  # an id Stripe did not expand: nothing to read
        discount_id = str(discount.get("id") or "")
        if discount_id and discount_id in seen:
            continue
        seen.add(discount_id)
        coupon = _coupon_of(discount)
        if isinstance(coupon, str):
            coupon = await billing._stripe_get(
                f"/v1/coupons/{quote(coupon, safe='')}", missing_ok=True
            )
        if isinstance(coupon, dict):
            info = _info(coupon)
            if info is not None:
                found.append(info)
    return tuple(found)


async def subscription_discounts(subscription_id: str) -> tuple[DiscountInfo, ...] | None:
    """The coupons on `subscription_id` (empty tuple = no discount), or `None` when Stripe
    could not be read. Successful answers are cached for `CACHE_TTL_SECONDS`."""
    now = time.monotonic()
    hit = _cache.get(subscription_id)
    if hit is not None and now - hit[0] < CACHE_TTL_SECONDS:
        return hit[1]
    try:
        found = await _fetch(subscription_id)
    except Exception as exc:  # noqa: BLE001 - fail-soft: the table just shows no mark
        logger.warning("admin_subscription_discounts_failed", error_type=type(exc).__name__)
        return None
    _cache[subscription_id] = (now, found)
    return found
