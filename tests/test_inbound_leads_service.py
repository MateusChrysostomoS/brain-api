"""Stage machine and writers of the inbound signup leads (TASK-115)."""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.models import InboundLead, Tenant
from brain_api.services import inbound_leads
from brain_api.services.inbound_leads import (
    abandoned_clause,
    can_advance,
    is_abandoned,
    mark_checkout_started,
    mark_lost,
    mark_paid,
    mark_subscribed,
    on_stripe_event,
    record_privacy_acceptance,
    record_verified,
)


async def _tenant(session: AsyncSession) -> UUID:
    tenant = Tenant(clinic_name="Clinica Teste")
    session.add(tenant)
    await session.commit()
    return tenant.id


async def _verified(session: AsyncSession, **overrides) -> UUID:
    values = {
        "email": "lead@example.com",
        "name": "Pessoa Teste",
        "clinic_name": "Clinica Teste",
        "phone": "+5511999990000",
        "catalog_ids": ["secretaria_basico"],
    } | overrides
    if "tenant_id" not in values:
        values["tenant_id"] = await _tenant(session)
    await record_verified(session, **values)
    return values["tenant_id"]


async def _leads(session: AsyncSession) -> list[InboundLead]:
    rows = await session.scalars(
        select(InboundLead).order_by(InboundLead.email).execution_options(populate_existing=True)
    )
    return list(rows)


async def _lead(session: AsyncSession) -> InboundLead:
    (lead,) = await _leads(session)
    return lead


@pytest.fixture
def log_spy(monkeypatch):
    events: list[tuple[str, dict]] = []

    class _Spy:
        def warning(self, event, **fields):
            events.append((event, fields))

    monkeypatch.setattr(inbound_leads, "logger", _Spy())
    return events


@pytest.mark.parametrize(
    "current,target,ok",
    [
        ("verified", "checkout_started", True),
        ("checkout_started", "verified", False),
        ("paid", "subscribed", False),
        ("subscribed", "paid", True),
        ("verified", "lost", True),
        ("paid", "lost", False),
        ("lost", "checkout_started", False),
        ("lost", "paid", True),
    ],
)
def test_can_advance(current, target, ok):
    assert can_advance(current, target) is ok


async def test_record_verified_upserts_on_normalized_email(db_session):
    tenant_id = await _verified(db_session, email="Foo@X.com ")
    lead = await _lead(db_session)
    assert lead.stage == "verified" and lead.contact_status == "new"
    assert lead.consent_version is None and lead.consent_at is None
    created_at = lead.created_at
    lead.contact_status = "contacted"
    await db_session.commit()
    await record_privacy_acceptance(db_session, tenant_id=tenant_id, version="2026-12-07")

    await _verified(db_session, email="foo@x.com", name="Novo", tenant_id=tenant_id)

    lead = await _lead(db_session)
    assert lead.email == "foo@x.com"
    assert lead.name == "Novo"
    assert lead.contact_status == "contacted"
    assert lead.consent_version == "2026-12-07" and lead.consent_at is not None
    assert lead.created_at == created_at


async def test_first_privacy_acceptance_wins(db_session):
    tenant_id = await _verified(db_session)
    await record_privacy_acceptance(db_session, tenant_id=tenant_id, version="2026-12-07")
    consent_at = (await _lead(db_session)).consent_at

    await record_privacy_acceptance(db_session, tenant_id=tenant_id, version="2027-01-01")

    lead = await _lead(db_session)
    assert lead.consent_version == "2026-12-07"
    assert lead.consent_at == consent_at


async def test_checkout_started_records_the_new_selection_and_activity(db_session):
    tenant_id = await _verified(db_session)
    # Backdated: two consecutive now() calls can return the same value on Windows.
    lead = await _lead(db_session)
    lead.last_activity_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()
    before = (await _lead(db_session)).last_activity_at

    await mark_checkout_started(db_session, tenant_id=tenant_id, catalog_ids=["precheck_basic"])

    lead = await _lead(db_session)
    assert lead.stage == "checkout_started"
    assert lead.catalog_ids == ["precheck_basic"]
    assert lead.last_activity_at > before
    assert lead.subscribed_at is None and lead.first_paid_at is None


async def test_stage_never_regresses_and_timestamps_stick(db_session):
    tenant_id = await _verified(db_session)
    await mark_paid(db_session, tenant_id=tenant_id)
    lead = await _lead(db_session)
    assert lead.stage == "paid"
    assert lead.subscribed_at is not None and lead.first_paid_at is not None
    subscribed_at, first_paid_at = lead.subscribed_at, lead.first_paid_at

    await mark_subscribed(db_session, tenant_id=tenant_id)
    await mark_checkout_started(db_session, tenant_id=tenant_id, catalog_ids=["ehr"])
    await mark_paid(db_session, tenant_id=tenant_id)

    lead = await _lead(db_session)
    assert lead.stage == "paid"
    assert lead.subscribed_at == subscribed_at
    assert lead.first_paid_at == first_paid_at


async def test_lost_only_without_payment_and_resubscribe_recovers(db_session):
    never_paid = await _verified(db_session, email="a@example.com")
    await mark_subscribed(db_session, tenant_id=never_paid)
    await mark_lost(db_session, tenant_id=never_paid)
    assert (await _lead(db_session)).stage == "lost"
    await mark_subscribed(db_session, tenant_id=never_paid)
    assert (await _lead(db_session)).stage == "subscribed"

    paid = await _verified(db_session, email="b@example.com")
    await mark_paid(db_session, tenant_id=paid)
    await mark_lost(db_session, tenant_id=paid)
    assert [lead.stage for lead in await _leads(db_session)] == ["subscribed", "paid"]


async def test_lost_is_refused_once_a_payment_was_ever_seen(db_session):
    tenant_id = await _verified(db_session)
    lead = await _lead(db_session)
    lead.stage = "subscribed"
    lead.first_paid_at = datetime.now(UTC)
    await db_session.commit()

    await mark_lost(db_session, tenant_id=tenant_id)

    assert (await _lead(db_session)).stage == "subscribed"


async def test_verifying_again_reopens_a_lost_lead_and_it_can_advance(db_session):
    tenant_id = await _verified(db_session)
    await mark_lost(db_session, tenant_id=tenant_id)
    assert (await _lead(db_session)).stage == "lost"

    await _verified(db_session, tenant_id=tenant_id)
    # Same session, no re-read in between: the writer must not act on the cached "lost".
    await mark_checkout_started(db_session, tenant_id=tenant_id, catalog_ids=["ehr"])

    assert (await _lead(db_session)).stage == "checkout_started"


async def test_writers_without_a_lead_row_are_noops(db_session, log_spy):
    tenant_id = await _tenant(db_session)

    await mark_subscribed(db_session, tenant_id=tenant_id)
    await mark_checkout_started(db_session, tenant_id=tenant_id, catalog_ids=["ehr"])
    await mark_paid(db_session, tenant_id=tenant_id)
    await mark_lost(db_session, tenant_id=tenant_id)
    await record_privacy_acceptance(db_session, tenant_id=tenant_id, version="2026-12-07")

    assert await _leads(db_session) == []
    assert log_spy == []


async def test_writers_without_a_tenant_leave_detached_leads_alone(db_session, log_spy):
    """Deleting a clinic leaves its lead with no tenant; `tenant_id=None` must not match it."""
    await _verified(db_session)
    lead = await _lead(db_session)
    lead.tenant_id = None
    lead.last_activity_at = datetime.now(UTC) - timedelta(hours=1)
    await db_session.commit()
    before = (await _lead(db_session)).last_activity_at

    await mark_checkout_started(db_session, tenant_id=None, catalog_ids=["ehr"])
    await mark_subscribed(db_session, tenant_id=None)
    await mark_paid(db_session, tenant_id=None)
    await mark_lost(db_session, tenant_id=None)
    await record_privacy_acceptance(db_session, tenant_id=None, version="2026-12-07")

    lead = await _lead(db_session)
    assert lead.stage == "verified" and lead.catalog_ids == ["secretaria_basico"]
    assert lead.last_activity_at == before
    assert lead.consent_at is None and lead.consent_version is None
    assert lead.subscribed_at is None and lead.first_paid_at is None
    assert log_spy == []


async def test_on_stripe_event_zero_invoice_does_not_mark_paid(db_session):
    tenant_id = await _verified(db_session)
    event = {"tenant_id": tenant_id, "event_type": "invoice.paid", "entitlement_status": "trialing"}

    await on_stripe_event(db_session, obj={"amount_paid": 0}, **event)
    await on_stripe_event(db_session, obj={}, **event)
    assert (await _lead(db_session)).stage == "verified"

    await on_stripe_event(db_session, obj={"amount_paid": 14999}, **event)
    assert (await _lead(db_session)).stage == "paid"


async def test_on_stripe_event_deleted_marks_lost_only_when_canceled(db_session):
    tenant_id = await _verified(db_session)
    event = {"tenant_id": tenant_id, "event_type": "customer.subscription.deleted", "obj": {}}

    await on_stripe_event(db_session, entitlement_status="active", **event)
    assert (await _lead(db_session)).stage == "verified"

    await on_stripe_event(db_session, entitlement_status="canceled", **event)
    assert (await _lead(db_session)).stage == "lost"


async def test_on_stripe_event_swallows_an_unreadable_amount(db_session, log_spy):
    tenant_id = await _verified(db_session)

    await on_stripe_event(
        db_session,
        tenant_id=tenant_id,
        event_type="invoice.paid",
        obj={"amount_paid": "not-a-number"},
        entitlement_status="active",
    )

    assert (await _lead(db_session)).stage == "verified"
    assert log_spy == [
        ("inbound_lead_write_failed", {"step": "on_stripe_event", "error_type": "ValueError"})
    ]


async def test_a_failing_write_is_swallowed(db_session, monkeypatch, log_spy):
    tenant_id = await _tenant(db_session)

    async def boom(*args, **kwargs):
        raise RuntimeError("db down for lead@example.com")

    with monkeypatch.context() as patched:
        patched.setattr(db_session, "execute", boom)
        assert await _verified(db_session, tenant_id=tenant_id) == tenant_id

    assert await _leads(db_session) == []
    # No PII: the exception message never reaches the log.
    assert log_spy == [
        ("inbound_lead_write_failed", {"step": "record_verified", "error_type": "RuntimeError"})
    ]


async def test_a_half_done_write_is_undone_and_the_callers_work_survives(db_session, monkeypatch):
    tenant_id = await _verified(db_session)

    async def half_done(session, *args, **kwargs):
        lead = await session.scalar(select(InboundLead))
        lead.stage = "paid"
        await session.flush()
        raise RuntimeError("after the write")

    monkeypatch.setattr(inbound_leads, "_advance", half_done)
    pending = Tenant(clinic_name="Do chamador")
    db_session.add(pending)

    await mark_paid(db_session, tenant_id=tenant_id)

    assert pending.clinic_name == "Do chamador"
    await db_session.rollback()  # whatever the writer did not commit is gone now
    assert (await _lead(db_session)).stage == "verified"
    names = await db_session.scalars(select(Tenant.clinic_name))
    assert "Do chamador" in list(names)


async def test_a_failing_commit_is_swallowed_and_leaves_the_session_usable(
    db_session, monkeypatch, log_spy
):
    tenant_id = await _verified(db_session)

    async def boom():
        raise RuntimeError("commit failed")

    with monkeypatch.context() as patched:
        patched.setattr(db_session, "commit", boom)
        await mark_subscribed(db_session, tenant_id=tenant_id)

    assert not db_session.in_transaction()
    assert log_spy == [
        ("inbound_lead_write_failed", {"step": "mark_subscribed", "error_type": "RuntimeError"})
    ]
    # Reads and writes still work. (No assertion on the stage: pysqlite commits on RELEASE
    # SAVEPOINT, so SQLite cannot show what a failed commit would lose on Postgres.)
    await mark_paid(db_session, tenant_id=tenant_id)
    assert (await _lead(db_session)).stage == "paid"


async def test_a_failing_rollback_is_swallowed_too(db_session, monkeypatch, log_spy):
    tenant_id = await _verified(db_session)

    async def boom():
        raise RuntimeError("connection gone")

    with monkeypatch.context() as patched:
        patched.setattr(db_session, "commit", boom)
        patched.setattr(db_session, "rollback", boom)
        await mark_subscribed(db_session, tenant_id=tenant_id)

    assert [event for event, _ in log_spy] == ["inbound_lead_write_failed"] * 2


async def test_a_writer_on_a_poisoned_session_still_writes(db_session):
    """A caller that swallowed a failed flush/commit without rolling back hands over an
    inactive session; the lead write must recover it instead of being silently lost."""
    tenant_id = await _verified(db_session)

    db_session.add(Tenant(clinic_name=None))  # NOT NULL: the flush fails
    with pytest.raises(Exception):  # noqa: B017 - any DB error poisons the session the same way
        await db_session.commit()
    assert not db_session.is_active

    await mark_subscribed(db_session, tenant_id=tenant_id)

    assert db_session.is_active
    lead = await _lead(db_session)
    assert lead.stage == "subscribed" and lead.subscribed_at is not None


async def test_abandoned_after_24h_only_for_unfinished_stages(db_session):
    now = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
    cases = {
        "a@example.com": ("verified", 25, True),
        "b@example.com": ("checkout_started", 23, False),
        "c@example.com": ("subscribed", 48, False),
        "d@example.com": ("checkout_started", 24, True),
        "e@example.com": ("paid", 48, False),
        "f@example.com": ("lost", 48, False),
    }
    for email, (stage, hours, _) in cases.items():
        db_session.add(
            InboundLead(
                email=email,
                name="N",
                clinic_name="C",
                phone="+5511999990000",
                stage=stage,
                last_activity_at=now - timedelta(hours=hours),
            )
        )
    await db_session.commit()
    expected = {email for email, (_, _, abandoned) in cases.items() if abandoned}

    in_python = {lead.email for lead in await _leads(db_session) if is_abandoned(lead, now=now)}
    in_sql = set(await db_session.scalars(select(InboundLead.email).where(abandoned_clause(now))))

    assert in_python == expected
    assert in_sql == expected
