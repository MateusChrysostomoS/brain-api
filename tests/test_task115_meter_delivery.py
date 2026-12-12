"""TASK-115 Plan 2, Task 8 — delivery of `booked_appointments` usage events to the Stripe
meter (inline attempt after the commit + the pending sweep).

No real Stripe call: `httpx.MockTransport` only, with the `sk_test_fake` placeholder key.
"""

import asyncio
import contextlib
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool
from structlog.testing import capture_logs

from brain_api.config import get_settings
from brain_api.core.database import Base, get_session
from brain_api.main import app
from brain_api.models import Entitlement, Tenant, UsageEvent
from brain_api.services import billing, meter_delivery
from brain_api.services.catalog import LIMIT_BOOKED_APPOINTMENTS, LIMIT_REMINDERS
from brain_api.services.meter_delivery import Send, Skip, Wait, decide, deliver_one, sweep_once
from tests._billing_exclusion import exclude_from_billing
from tests.billing_fakes import install_fake_settings
from tests.test_rbac import CLINIC_A
from tests.test_task115_usage_events import _body, _set_pair_key, _tenant_ids

NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
EVENT_NAME = "secretaria_booked_appointment"
CUSTOMER = "cus_test_meter_1"
KEY = {"X-Internal-Api-Key": "pair-key"}


def _aware(value: datetime | None) -> datetime | None:
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


# --- fixtures / helpers --------------------------------------------------------------


@pytest_asyncio.fixture
async def factory():
    engine = create_async_engine(
        "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
def meter_on(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "STRIPE_METER_EVENT_BOOKED_APPOINTMENTS", EVENT_NAME)
    monkeypatch.setattr(settings, "USAGE_METER_DELIVERY_ENABLED", True)
    return settings


class FakeStripe:
    """MockTransport-backed Stripe: records every request, answers from `responses`."""

    def __init__(self, monkeypatch, *responses: httpx.Response | Exception):
        install_fake_settings(monkeypatch)
        self.requests: list[httpx.Request] = []
        self._responses = list(responses) or [httpx.Response(200, json={"object": "x"})]
        transport = httpx.MockTransport(self._handle)
        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            billing.httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self._responses[0] if len(self._responses) == 1 else self._responses.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def form(self, index: int = -1) -> dict[str, str]:
        parsed = parse_qs(self.requests[index].content.decode())
        return {k: v[0] for k, v in parsed.items()}


def _stripe_error(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(
        status, json={"error": {"type": "invalid_request_error", "code": code, "message": message}}
    )


async def _seed(
    factory,
    *,
    is_test: bool = False,
    has_ent: bool = True,
    customer: str | None = CUSTOMER,
    metered: list | None = None,
    status: str = "active",
    trial: tuple[datetime, datetime] | None = None,
    occurred_at: datetime | None = None,
    next_attempt_at: datetime | None = None,
    stripe_status: str = "pending",
    created_at: datetime | None = None,
) -> str:
    event_id = f"appt:{uuid4()}"
    async with factory() as s:
        tenant = Tenant(clinic_name=f"Clinica {event_id[-6:]}")
        s.add(tenant)
        await s.flush()
        if is_test:
            exclude_from_billing(tenant.id)
        if has_ent:
            s.add(
                Entitlement(
                    tenant_id=tenant.id,
                    status=status,
                    stripe_customer_id=customer,
                    stripe_metered_prices=(
                        [LIMIT_BOOKED_APPOINTMENTS] if metered is None else metered
                    ),
                    trial_start=trial[0] if trial else None,
                    trial_end=trial[1] if trial else None,
                )
            )
        s.add(
            UsageEvent(
                id=event_id,
                tenant_id=tenant.id,
                feature=LIMIT_BOOKED_APPOINTMENTS,
                amount=1,
                occurred_at=occurred_at or NOW - timedelta(hours=2),
                stripe_status=stripe_status,
                stripe_attempts=0,
                stripe_next_attempt_at=next_attempt_at or NOW - timedelta(minutes=1),
                created_at=created_at or NOW - timedelta(minutes=5),
            )
        )
        await s.commit()
    return event_id


async def _get(factory, event_id: str) -> UsageEvent:
    async with factory() as s:
        return await s.get(UsageEvent, event_id)


async def _deliver(factory, event_id: str, now: datetime = NOW) -> str:
    async with factory() as s:
        return await deliver_one(s, event_id, now=now)


# --- decide / skip reasons --------------------------------------------------------------


@pytest.mark.parametrize(
    "setup,reason",
    [
        ("test_tenant", "test_tenant"),
        ("no_entitlement", "no_customer"),
        ("no_customer", "no_customer"),
        ("legacy_companions", "no_metered_price"),
        ("metered_null", "no_metered_price"),
        ("canceled", "no_metered_price"),
        ("occurred_in_trial", "in_trial"),
    ],
)
async def test_skip_reasons(factory, meter_on, monkeypatch, setup, reason):
    stripe = FakeStripe(monkeypatch)
    kwargs = {
        "test_tenant": {"is_test": True},
        "no_entitlement": {"has_ent": False},
        "no_customer": {"customer": None},
        "legacy_companions": {"metered": []},  # old subscription: companions are not listed
        "metered_null": {"metered": []},
        "canceled": {"metered": [], "status": "canceled"},  # deleted subscription cleared it
        "occurred_in_trial": {
            "trial": (NOW - timedelta(days=5), NOW + timedelta(days=9)),
            "occurred_at": NOW - timedelta(days=1),
        },
    }[setup]
    event_id = await _seed(factory, **kwargs)
    if setup == "metered_null":
        async with factory() as s:
            ev = await s.get(UsageEvent, event_id)
            ent = await s.get(Entitlement, ev.tenant_id)
            ent.stripe_metered_prices = None
            await s.commit()

    assert await _deliver(factory, event_id) == "skipped"

    row = await _get(factory, event_id)
    assert row.stripe_status == "skipped"
    assert row.stripe_skip_reason == reason
    assert stripe.requests == []


async def test_canceled_subscription_not_metered_even_with_price_listed(
    factory, meter_on, monkeypatch
):
    """Controller ruling: a canceled subscription is never metered, even when
    `stripe_metered_prices` still lists the feature."""
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory, status="canceled")

    assert await _deliver(factory, event_id) == "skipped"

    row = await _get(factory, event_id)
    assert row.stripe_skip_reason == "subscription_dead"
    assert stripe.requests == []


async def test_inactive_subscription_waits_then_sends_when_active(factory, meter_on, monkeypatch):
    """Controller ruling: `inactive` (Stripe incomplete / incomplete_expired / paused) is NOT
    terminal — the row stays pending with backoff and is sent once the subscription is live."""
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory, status="inactive")

    assert await _deliver(factory, event_id) == "pending"
    row = await _get(factory, event_id)
    assert row.stripe_status == "pending"
    assert row.stripe_skip_reason is None
    assert row.stripe_attempts == 1
    assert _aware(row.stripe_next_attempt_at) == NOW + timedelta(minutes=1)
    assert stripe.requests == []

    async with factory() as s:
        ent = await s.get(Entitlement, row.tenant_id)
        ent.status = "active"
        await s.commit()

    assert await _deliver(factory, event_id, now=NOW + timedelta(minutes=2)) == "sent"
    assert len(stripe.requests) == 1


async def test_inactive_subscription_that_dies_is_skipped(factory, meter_on, monkeypatch):
    """If the subscription expires instead, the deletion clears the metered prices and the
    waiting row is then skipped."""
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory, status="inactive")
    assert await _deliver(factory, event_id) == "pending"

    async with factory() as s:
        ent = await s.get(Entitlement, (await s.get(UsageEvent, event_id)).tenant_id)
        ent.stripe_metered_prices = []
        await s.commit()

    assert await _deliver(factory, event_id, now=NOW + timedelta(minutes=2)) == "skipped"
    assert (await _get(factory, event_id)).stripe_skip_reason == "no_metered_price"
    assert stripe.requests == []


def test_decide_inactive_is_wait_after_earlier_rules(meter_on):
    ev, ent, tenant = _decide_objects(NOW - timedelta(hours=1))
    ent.status = "inactive"
    assert decide(ev, ent, tenant, NOW) == Wait("subscription_inactive")
    ent.stripe_metered_prices = []
    assert decide(ev, ent, tenant, NOW) == Skip("no_metered_price")
    ent.stripe_metered_prices = [LIMIT_BOOKED_APPOINTMENTS]
    ent.stripe_customer_id = None
    assert decide(ev, ent, tenant, NOW) == Skip("no_customer")
    exclude_from_billing(tenant.id)
    assert decide(ev, ent, tenant, NOW) == Skip("test_tenant")


@pytest.mark.parametrize("status", ["active", "trialing", "past_due"])
async def test_live_statuses_are_metered(factory, meter_on, monkeypatch, status):
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory, status=status)

    assert await _deliver(factory, event_id) == "sent"
    assert len(stripe.requests) == 1


async def test_after_trial_end_is_sent(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch)
    trial = (NOW - timedelta(days=20), NOW - timedelta(days=6))
    # Exactly at trial_end is already outside the half-open trial window.
    at_end = await _seed(factory, trial=trial, occurred_at=trial[1])
    after = await _seed(factory, trial=trial, occurred_at=NOW - timedelta(days=1))

    assert await _deliver(factory, at_end) == "sent"
    assert await _deliver(factory, after) == "sent"
    assert len(stripe.requests) == 2
    row = await _get(factory, after)
    assert row.stripe_status == "sent"
    assert _aware(row.stripe_sent_at) == NOW


async def test_send_form_and_identifier(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "sent"

    assert len(stripe.requests) == 1
    request = stripe.requests[0]
    assert request.method == "POST"
    assert request.url.path == "/v1/billing/meter_events"
    assert request.headers["Stripe-Version"] == "2025-07-30.basil"
    assert request.headers["Idempotency-Key"] == f"meter-{event_id}"
    form = stripe.form()
    assert form == {
        "event_name": EVENT_NAME,
        "identifier": event_id,
        "timestamp": str(int((NOW - timedelta(hours=2)).timestamp())),
        "payload[stripe_customer_id]": CUSTOMER,
        "payload[value]": "1",
    }
    assert event_id.startswith("appt:") and UUID(event_id.removeprefix("appt:"))
    row = await _get(factory, event_id)
    assert row.stripe_attempts == 1
    assert row.stripe_status == "sent"


def _decide_objects(occurred_at: datetime, created_at: datetime = NOW):
    ev = UsageEvent(
        id="appt:x",
        feature=LIMIT_BOOKED_APPOINTMENTS,
        occurred_at=occurred_at,
        created_at=created_at,
    )
    ent = Entitlement(
        status="active",
        stripe_customer_id=CUSTOMER,
        stripe_metered_prices=[LIMIT_BOOKED_APPOINTMENTS],
    )
    tenant = Tenant(id=uuid4(), clinic_name="X")
    return ev, ent, tenant


def test_timestamp_clamped_to_window(meter_on):
    """The window is anchored on the row's `created_at`, never on `now`."""
    old = decide(*_decide_objects(NOW - timedelta(days=60)), NOW)
    assert old == Send(timestamp=int((NOW - timedelta(days=34)).timestamp()))

    future = decide(*_decide_objects(NOW + timedelta(hours=1)), NOW)
    assert future == Send(timestamp=int(NOW.timestamp()))

    inside = decide(*_decide_objects(NOW - timedelta(days=3)), NOW)
    assert inside == Send(timestamp=int((NOW - timedelta(days=3)).timestamp()))

    # SQLite hands back naive datetimes: they are UTC.
    naive = decide(*_decide_objects((NOW - timedelta(days=3)).replace(tzinfo=None)), NOW)
    assert naive == inside

    # Deciding again later gives the SAME timestamp (only stored values count).
    for later in (NOW + timedelta(minutes=10), NOW + timedelta(hours=20)):
        assert decide(*_decide_objects(NOW + timedelta(hours=1)), later) == future
        assert decide(*_decide_objects(NOW - timedelta(days=60)), later) == old


def test_too_old_is_terminal_skip(meter_on):
    created = NOW - timedelta(days=40)
    ev, ent, tenant = _decide_objects(created - timedelta(hours=1), created_at=created)
    assert decide(ev, ent, tenant, NOW) == Skip("too_old")


async def test_too_old_row_skipped_with_error_log(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch)
    created = NOW - timedelta(days=40)
    event_id = await _seed(factory, occurred_at=created, created_at=created)

    with capture_logs() as logs:
        assert await _deliver(factory, event_id) == "skipped"

    assert (await _get(factory, event_id)).stripe_skip_reason == "too_old"
    assert stripe.requests == []
    entry = next(e for e in logs if e["event"] == "meter_event_too_old")
    assert entry["log_level"] == "error"
    assert set(entry) == {"event", "log_level", "tenant_id", "event_id"}


async def test_future_occurred_at_retry_sends_identical_form(factory, meter_on, monkeypatch):
    """occurred_at 3 min ahead, first response lost: the retry is byte-identical."""
    stripe = FakeStripe(
        monkeypatch, httpx.ReadTimeout("lost"), httpx.Response(200, json={"object": "x"})
    )
    event_id = await _seed(factory, occurred_at=NOW + timedelta(minutes=3), created_at=NOW)

    assert await _deliver(factory, event_id, now=NOW + timedelta(seconds=5)) == "pending"
    assert await _deliver(factory, event_id, now=NOW + timedelta(minutes=30)) == "sent"

    first, second = stripe.requests
    assert first.content == second.content
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert stripe.form(0)["timestamp"] == str(int(NOW.timestamp()))


# --- unknown-outcome sends vs Stripe's 24 h dedup window ---------------------------------


@pytest.mark.parametrize(
    "failure", [httpx.ReadTimeout("lost"), _stripe_error(500, "api_error", "boom")]
)
async def test_unknown_outcome_then_24h_needs_reconciliation(
    factory, meter_on, monkeypatch, failure
):
    stripe = FakeStripe(monkeypatch, failure, httpx.Response(200, json={"object": "x"}))
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"
    assert _aware((await _get(factory, event_id)).stripe_send_started_at) == NOW

    with capture_logs() as logs:
        assert await _deliver(factory, event_id, now=NOW + timedelta(hours=24)) == "skipped"

    row = await _get(factory, event_id)
    assert row.stripe_skip_reason == "needs_reconciliation"
    assert len(stripe.requests) == 1
    entry = next(e for e in logs if e["event"] == "meter_event_needs_reconciliation")
    assert entry["log_level"] == "error"
    assert set(entry) == {"event", "log_level", "tenant_id", "event_id"}


async def test_unknown_outcome_retry_within_23h_is_sent(factory, meter_on, monkeypatch):
    stripe = FakeStripe(
        monkeypatch, httpx.ReadTimeout("lost"), httpx.Response(200, json={"object": "x"})
    )
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"
    assert await _deliver(factory, event_id, now=NOW + timedelta(hours=22)) == "sent"
    assert len(stripe.requests) == 2
    # The started-at mark is the FIRST unknown send's, not refreshed by later ones.
    assert _aware((await _get(factory, event_id)).stripe_send_started_at) == NOW


async def test_definite_4xx_then_24h_is_still_resent(factory, meter_on, monkeypatch):
    stripe = FakeStripe(
        monkeypatch,
        _stripe_error(400, "parameter_missing", "Missing event_name."),
        httpx.Response(200, json={"object": "x"}),
    )
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"
    assert (await _get(factory, event_id)).stripe_send_started_at is None

    assert await _deliver(factory, event_id, now=NOW + timedelta(hours=24)) == "sent"
    assert len(stripe.requests) == 2


async def test_503_unconfigured_then_later_is_still_sent(factory, meter_on, monkeypatch):
    install_fake_settings(monkeypatch, STRIPE_SECRET_KEY="")
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"
    row = await _get(factory, event_id)
    assert row.stripe_attempts == 1
    assert row.stripe_send_started_at is None

    stripe = FakeStripe(monkeypatch)  # key configured again
    assert await _deliver(factory, event_id, now=NOW + timedelta(hours=24)) == "sent"
    assert len(stripe.requests) == 1


@pytest.mark.parametrize("later", [timedelta(days=40), timedelta(hours=2)])
async def test_too_old_after_unknown_outcome_needs_reconciliation(
    factory, meter_on, monkeypatch, later
):
    """Review M1: a send that timed out (outcome unknown) must never be labelled `too_old`
    afterwards — Stripe may already have counted it. Whether the mark is older than the 23 h
    window (40 days later) or not (a row that crosses the 35-day line 2 h later)."""
    stripe = FakeStripe(monkeypatch, httpx.ReadTimeout("lost"))
    created = NOW - timedelta(days=34, hours=23)
    event_id = await _seed(factory, occurred_at=created, created_at=created)

    assert await _deliver(factory, event_id) == "pending"
    assert _aware((await _get(factory, event_id)).stripe_send_started_at) == NOW

    with capture_logs() as logs:
        assert await _deliver(factory, event_id, now=NOW + later) == "skipped"

    assert (await _get(factory, event_id)).stripe_skip_reason == "needs_reconciliation"
    assert len(stripe.requests) == 1
    entry = next(e for e in logs if e["event"] == "meter_event_needs_reconciliation")
    assert entry["log_level"] == "error"
    assert not [e for e in logs if e["event"] == "meter_event_too_old"]


@pytest.mark.parametrize("second", ["http_400", "unconfigured_503"])
async def test_unknown_outcome_mark_survives_later_definite_failure(
    factory, meter_on, monkeypatch, second
):
    """Review T8-r2: timeout (mark set) -> a later definite 4xx or 503 (the request never
    left) -> after 23 h no request is sent and the row needs reconciliation: the FIRST
    unknown-outcome mark is not cleared by a later attempt's definite refusal."""
    stripe = FakeStripe(
        monkeypatch,
        httpx.ReadTimeout("lost"),
        _stripe_error(400, "parameter_missing", "Missing event_name."),
    )
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"
    if second == "unconfigured_503":
        install_fake_settings(monkeypatch, STRIPE_SECRET_KEY="")
    assert await _deliver(factory, event_id, now=NOW + timedelta(hours=1)) == "pending"
    assert _aware((await _get(factory, event_id)).stripe_send_started_at) == NOW

    sent_before = len(stripe.requests)
    stripe = FakeStripe(monkeypatch)  # Stripe reachable and configured again
    assert await _deliver(factory, event_id, now=NOW + timedelta(hours=25)) == "skipped"

    assert (await _get(factory, event_id)).stripe_skip_reason == "needs_reconciliation"
    assert stripe.requests == []
    assert sent_before == (2 if second == "http_400" else 1)


async def test_no_metered_price_on_live_secretaria_logs_warning(factory, meter_on, monkeypatch):
    """Review L1: a clinic that pays for secretarIA (enabled, active) but whose subscription
    carries no metered appointments price is silently unbilled: WARNING, not INFO."""
    FakeStripe(monkeypatch)
    event_id = await _seed(factory, metered=[])
    async with factory() as s:
        ev = await s.get(UsageEvent, event_id)
        ent = await s.get(Entitlement, ev.tenant_id)
        ent.secretaria_enabled = True
        await s.commit()

    with capture_logs() as logs:
        assert await _deliver(factory, event_id) == "skipped"

    assert (await _get(factory, event_id)).stripe_skip_reason == "no_metered_price"
    entry = next(e for e in logs if e["event"] == "meter_event_no_metered_price")
    assert entry["log_level"] == "warning"
    assert set(entry) == {"event", "log_level", "tenant_id", "event_id"}


async def test_no_metered_price_without_secretaria_stays_info(factory, meter_on, monkeypatch):
    FakeStripe(monkeypatch)
    event_id = await _seed(factory, metered=[])  # secretaria_enabled defaults to False

    with capture_logs() as logs:
        assert await _deliver(factory, event_id) == "skipped"

    entry = next(e for e in logs if e["event"] == "meter_event_skipped")
    assert entry["log_level"] == "info"
    assert entry["reason"] == "no_metered_price"
    assert not [e for e in logs if e["event"] == "meter_event_no_metered_price"]


async def test_waiting_row_is_not_killed_after_24h(factory, meter_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "STRIPE_METER_EVENT_BOOKED_APPOINTMENTS", None)
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory)
    assert await _deliver(factory, event_id) == "pending"

    monkeypatch.setattr(get_settings(), "STRIPE_METER_EVENT_BOOKED_APPOINTMENTS", EVENT_NAME)
    assert await _deliver(factory, event_id, now=NOW + timedelta(hours=30)) == "sent"
    assert len(stripe.requests) == 1


def test_decide_order(meter_on, monkeypatch):
    ev, ent, tenant = _decide_objects(NOW - timedelta(hours=1))
    assert decide(ev, ent, None, NOW) == Skip("test_tenant")
    assert decide(ev, None, tenant, NOW) == Skip("no_customer")
    monkeypatch.setattr(get_settings(), "STRIPE_METER_EVENT_BOOKED_APPOINTMENTS", None)
    assert decide(ev, ent, tenant, NOW) == Wait("meter_not_configured")


async def test_meter_not_configured_waits(factory, meter_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "STRIPE_METER_EVENT_BOOKED_APPOINTMENTS", None)
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"

    row = await _get(factory, event_id)
    assert row.stripe_status == "pending"
    assert row.stripe_attempts == 1
    assert _aware(row.stripe_next_attempt_at) == NOW + timedelta(minutes=1)
    assert stripe.requests == []


def test_backoff_schedule():
    minutes = [meter_delivery.backoff(n) / timedelta(minutes=1) for n in range(1, 8)]
    assert minutes == [1, 5, 15, 60, 360, 360, 360]


async def test_stripe_5xx_keeps_pending_with_backoff(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch, _stripe_error(500, "api_error", "boom"))
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"
    row = await _get(factory, event_id)
    assert row.stripe_status == "pending"
    assert row.stripe_attempts == 1
    assert _aware(row.stripe_next_attempt_at) == NOW + timedelta(minutes=1)

    later = NOW + timedelta(minutes=2)
    assert await _deliver(factory, event_id, now=later) == "pending"
    row = await _get(factory, event_id)
    assert row.stripe_attempts == 2
    assert _aware(row.stripe_next_attempt_at) == later + timedelta(minutes=5)
    assert len(stripe.requests) == 2


async def test_network_error_keeps_pending(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch, httpx.ConnectError("down"))
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"
    assert (await _get(factory, event_id)).stripe_attempts == 1
    assert len(stripe.requests) == 1


async def test_not_due_row_is_left_alone(factory, meter_on, monkeypatch):
    """A row leased by another attempt (next_attempt_at in the future) is not re-sent."""
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory, next_attempt_at=NOW + timedelta(minutes=1))

    assert await _deliver(factory, event_id) == "pending"
    assert (await _get(factory, event_id)).stripe_attempts == 0
    assert stripe.requests == []


async def test_duplicate_identifier_error_marks_sent(factory, meter_on, monkeypatch):
    stripe = FakeStripe(
        monkeypatch,
        _stripe_error(
            400,
            "resource_already_exists",
            "An event with this identifier already exists.",
        ),
    )
    event_id = await _seed(factory)

    with capture_logs() as logs:
        assert await _deliver(factory, event_id) == "sent"

    row = await _get(factory, event_id)
    assert row.stripe_status == "sent"
    assert any(e["event"] == "meter_event_duplicate_identifier" for e in logs)
    assert len(stripe.requests) == 1


async def test_other_4xx_is_not_mistaken_for_duplicate(factory, meter_on, monkeypatch):
    FakeStripe(monkeypatch, _stripe_error(400, "parameter_missing", "Missing event_name."))
    event_id = await _seed(factory)

    assert await _deliver(factory, event_id) == "pending"


async def test_crash_after_stripe_accept_resends_same_identifier(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory)
    real_mark_sent = meter_delivery._mark_sent
    calls = {"n": 0}

    async def crashing_mark_sent(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("commit lost")
        return await real_mark_sent(*args, **kwargs)

    monkeypatch.setattr(meter_delivery, "_mark_sent", crashing_mark_sent)

    with pytest.raises(RuntimeError):
        await _deliver(factory, event_id)
    row = await _get(factory, event_id)
    assert row.stripe_status == "pending"
    assert row.stripe_attempts == 1
    assert _aware(row.stripe_send_started_at) == NOW  # outcome unknown: kept

    processed = await sweep_once(factory, now=NOW + timedelta(minutes=2))

    assert processed == 1
    assert (await _get(factory, event_id)).stripe_status == "sent"
    assert len(stripe.requests) == 2
    first, second = stripe.requests
    assert first.headers["Idempotency-Key"] == second.headers["Idempotency-Key"]
    assert first.headers["Idempotency-Key"] == f"meter-{event_id}"
    assert parse_qs(first.content.decode()) == parse_qs(second.content.decode())
    assert stripe.form(1)["identifier"] == event_id


async def test_sweep_skips_sent_rows(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch)
    sent = await _seed(factory, stripe_status="sent")
    skipped = await _seed(factory, stripe_status="skipped")
    pending = await _seed(factory)

    processed = await sweep_once(factory, now=NOW)

    assert processed == 1
    assert len(stripe.requests) == 1
    assert stripe.form()["identifier"] == pending
    assert (await _get(factory, sent)).stripe_attempts == 0
    assert (await _get(factory, skipped)).stripe_attempts == 0
    # A sent row handed straight to deliver_one is never re-sent either.
    assert await _deliver(factory, sent) == "sent"
    assert len(stripe.requests) == 1


async def test_sweep_respects_next_attempt_at(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch)
    due = await _seed(factory, next_attempt_at=NOW - timedelta(seconds=1))
    not_due = await _seed(factory, next_attempt_at=NOW + timedelta(minutes=10))

    assert await sweep_once(factory, now=NOW) == 1
    assert [stripe.form(i)["identifier"] for i in range(len(stripe.requests))] == [due]
    assert (await _get(factory, not_due)).stripe_status == "pending"

    assert await sweep_once(factory, now=NOW + timedelta(minutes=11)) == 1
    assert (await _get(factory, not_due)).stripe_status == "sent"


async def test_sweep_batch_limit_and_isolated_failures(factory, meter_on, monkeypatch):
    stripe = FakeStripe(monkeypatch)
    ids = [await _seed(factory) for _ in range(3)]
    real = meter_delivery.deliver_one
    calls = {"n": 0}

    async def flaky(session, event_id, now=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("one bad row")
        return await real(session, event_id, now=now)

    monkeypatch.setattr(meter_delivery, "deliver_one", flaky)

    assert await sweep_once(factory, now=NOW, batch=2) == 2
    statuses = [(await _get(factory, i)).stripe_status for i in ids]
    assert sorted(statuses) == ["pending", "pending", "sent"]
    assert calls["n"] == 2
    assert len(stripe.requests) == 1


async def test_sweep_noop_when_disabled(factory, meter_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "USAGE_METER_DELIVERY_ENABLED", False)
    stripe = FakeStripe(monkeypatch)
    event_id = await _seed(factory)

    assert await sweep_once(factory, now=NOW) == 0
    assert stripe.requests == []
    assert (await _get(factory, event_id)).stripe_status == "pending"


async def test_logs_have_no_customer_or_payload(factory, meter_on, monkeypatch):
    FakeStripe(
        monkeypatch,
        _stripe_error(500, "api_error", "boom"),
        httpx.Response(200, json={"object": "billing.meter_event"}),
    )
    event_id = await _seed(factory)
    skipped = await _seed(factory, is_test=True)

    with capture_logs() as logs:
        await _deliver(factory, event_id)
        await _deliver(factory, event_id, now=NOW + timedelta(minutes=2))
        await _deliver(factory, skipped)

    events = {e["event"] for e in logs}
    assert {"meter_event_send_failed", "meter_event_sent", "meter_event_skipped"} <= events
    failed = next(e for e in logs if e["event"] == "meter_event_send_failed")
    assert failed["error_code"] == "api_error"
    assert failed["attempts"] == 1
    for entry in logs:
        if not entry["event"].startswith("meter_event"):
            continue
        rendered = repr(entry)
        assert CUSTOMER not in rendered
        assert EVENT_NAME not in rendered
        assert "payload" not in rendered
        assert set(entry) <= {
            "event",
            "log_level",
            "tenant_id",
            "event_id",
            "attempts",
            "reason",
            "error_code",
        }


async def test_send_failure_logs_error_after_ten_attempts(factory, meter_on, monkeypatch):
    FakeStripe(monkeypatch, _stripe_error(500, "api_error", "boom"))
    event_id = await _seed(factory)
    async with factory() as s:
        row = await s.get(UsageEvent, event_id)
        row.stripe_attempts = 9
        await s.commit()

    with capture_logs() as logs:
        await _deliver(factory, event_id)

    failed = next(e for e in logs if e["event"] == "meter_event_send_failed")
    assert failed["log_level"] == "error"
    assert failed["attempts"] == 10


async def test_meter_delivery_loop_survives_errors_and_cancels(monkeypatch):
    monkeypatch.setattr(get_settings(), "USAGE_METER_SWEEP_SECONDS", 0)
    calls = {"n": 0}

    async def fake_sweep(factory, now=None, batch=50):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return 0

    monkeypatch.setattr(meter_delivery, "sweep_once", fake_sweep)
    task = asyncio.create_task(meter_delivery.meter_delivery_loop(object()))
    for _ in range(100):
        if calls["n"] >= 3:
            break
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls["n"] >= 3


def test_config_defaults():
    from brain_api.config import Settings

    fields = Settings.model_fields
    assert fields["USAGE_METER_DELIVERY_ENABLED"].default is False
    assert fields["USAGE_METER_SWEEP_SECONDS"].default == 300
    assert fields["STRIPE_METER_EVENT_BOOKED_APPOINTMENTS"].default is None


# --- inline attempt through POST /internal/usage-events ------------------------------------


@contextlib.asynccontextmanager
async def _db():
    """A session from the `client` fixture's override, always closed on exit."""
    gen = app.dependency_overrides[get_session]()
    try:
        yield await gen.__anext__()
    finally:
        await gen.aclose()


async def _point_inline_factory_at_test_db(monkeypatch) -> None:
    async with _db() as db:
        engine = db.bind
    monkeypatch.setattr(
        meter_delivery,
        "INLINE_SESSION_FACTORY",
        async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False),
    )


async def _bill_tenant(tenant_id: str) -> None:
    async with _db() as db:
        ent = await db.get(Entitlement, UUID(tenant_id))
        ent.stripe_customer_id = CUSTOMER
        ent.status = "active"
        ent.stripe_metered_prices = [LIMIT_BOOKED_APPOINTMENTS]
        await db.commit()


async def _row(event_id: str) -> UsageEvent | None:
    async with _db() as db:
        return await db.get(UsageEvent, event_id)


async def test_inline_delivery_sends_when_enabled(client, meter_on, monkeypatch):
    _set_pair_key(monkeypatch)
    await _point_inline_factory_at_test_db(monkeypatch)
    stripe = FakeStripe(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    await _bill_tenant(tenant)
    body = _body(tenant)

    resp = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"recorded": True}
    assert len(stripe.requests) == 1
    assert stripe.form()["identifier"] == body["event_id"]
    assert (await _row(body["event_id"])).stripe_status == "sent"


async def test_inline_delivery_disabled_by_flag(client, meter_on, monkeypatch):
    monkeypatch.setattr(get_settings(), "USAGE_METER_DELIVERY_ENABLED", False)
    _set_pair_key(monkeypatch)
    await _point_inline_factory_at_test_db(monkeypatch)
    stripe = FakeStripe(monkeypatch)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    await _bill_tenant(tenant)
    body = _body(tenant)

    resp = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert resp.json() == {"recorded": True}
    assert stripe.requests == []
    row = await _row(body["event_id"])
    assert row.stripe_status == "pending"
    assert row.stripe_attempts == 0


@pytest.mark.parametrize(
    "failure",
    [
        _stripe_error(500, "api_error", "boom"),
        httpx.ConnectError("down"),
    ],
)
async def test_inline_delivery_never_breaks_200(client, meter_on, monkeypatch, failure):
    _set_pair_key(monkeypatch)
    await _point_inline_factory_at_test_db(monkeypatch)
    FakeStripe(monkeypatch, failure)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    await _bill_tenant(tenant)
    body = _body(tenant)

    resp = await client.post("/internal/usage-events", headers=KEY, json=body)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"recorded": True}
    row = await _row(body["event_id"])
    assert row.stripe_status == "pending"
    assert row.stripe_attempts == 1


async def test_inline_delivery_never_breaks_200_on_internal_error(client, meter_on, monkeypatch):
    _set_pair_key(monkeypatch)
    await _point_inline_factory_at_test_db(monkeypatch)

    async def broken(*args, **kwargs):
        raise RuntimeError("db exploded")

    monkeypatch.setattr(meter_delivery, "deliver_one", broken)
    tenant = (await _tenant_ids(client))[CLINIC_A]

    resp = await client.post("/internal/usage-events", headers=KEY, json=_body(tenant))

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"recorded": True}


async def test_inline_attempt_only_for_new_booked_rows(client, meter_on, monkeypatch):
    _set_pair_key(monkeypatch)
    calls: list[str] = []

    async def spy(factory, event_id):
        calls.append(event_id)

    monkeypatch.setattr(meter_delivery, "deliver_now", spy)
    tenant = (await _tenant_ids(client))[CLINIC_A]
    body = _body(tenant)

    await client.post("/internal/usage-events", headers=KEY, json=body)
    replay = await client.post("/internal/usage-events", headers=KEY, json=body)
    other = await client.post(
        "/internal/usage-events",
        headers=KEY,
        json={"tenant_id": tenant, "feature": LIMIT_REMINDERS, "amount": 1, "event_id": "r:1"},
    )

    assert replay.json() == {"recorded": False}
    assert other.status_code == 200, other.text
    assert calls == [body["event_id"]]
