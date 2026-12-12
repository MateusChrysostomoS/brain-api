"""TASK-093 Plano 1 Task 4 — e-mail to the clinic's gestores when the payment goes wrong.

When a Stripe event moves the clinic's payment state INTO `overdue` or `canceled`, every
active gestor with an e-mail gets one `payment_attention` mail (clinic name + link to the
Brain billing screen, nothing else). Once per CHANGE of state: a redelivered event, or a
different event that leaves the state where it was, sends nothing. Test clinics never.
"""

from datetime import UTC, datetime

import pytest

from brain_api.config import get_settings
from brain_api.models import Entitlement, Tenant, User
from brain_api.services import billing, mailer, payment_notices, pending_payment
from brain_api.services.entitlements import resolve_entitlement
from brain_api.services.payment_notices import notify_managers_payment_problem
from brain_api.services.payment_state import payment_state
from tests._billing_exclusion import exclude_from_billing

CUSTOMER = "cus_notice"


async def _clinic(session, *, is_test: bool = False) -> tuple[Tenant, dict[str, User]]:
    """A paying secretarIA clinic and a team covering every recipient rule."""
    tenant = Tenant(clinic_name="Clinica Aviso")
    session.add(tenant)
    await session.flush()
    if is_test:
        exclude_from_billing(tenant.id)
    session.add(
        Entitlement(
            tenant_id=tenant.id,
            plan="secretaria_basico",
            status="active",
            secretaria_enabled=True,
            stripe_customer_id=None if is_test else CUSTOMER,
        )
    )
    people = {
        "owner": dict(role="doctor", is_owner=True, is_manager=True),
        "manager": dict(role="manager"),
        "doctor_manager": dict(role="doctor", is_manager=True),
        "plain_doctor": dict(role="doctor"),
        "secretary": dict(role="secretary"),
        "revoked_manager": dict(role="manager", access_revoked_at=datetime.now(UTC)),
        "pending_manager": dict(role="manager", membership_pending=True),
        "first_access_manager": dict(role="manager", requires_password_change=True),
        "manager_without_email": dict(role="manager", email=""),
    }
    users: dict[str, User] = {}
    for key, fields in people.items():
        fields = {"email": f"{key}@clinica.example", **fields}
        user = User(tenant_id=tenant.id, name=f"Nome {key}", password_hash="x", **fields)
        session.add(user)
        users[key] = user
    await session.commit()
    return tenant, users


EXPECTED_RECIPIENTS = {
    "owner@clinica.example",
    "manager@clinica.example",
    "doctor_manager@clinica.example",
}


def _recipients(mail_spy) -> list[str]:
    return [to for to, _template, _vars in mail_spy.of("payment_attention")]


async def _event(session, event_id: str, event_type: str, obj: dict) -> bool:
    return await billing.apply_stripe_event(session, event_id, event_type, obj)


async def test_paid_to_overdue_mails_each_active_gestor_once(db_session, mail_spy):
    await _clinic(db_session)

    await _event(db_session, "evt_fail_1", "invoice.payment_failed", {"customer": CUSTOMER})

    assert sorted(_recipients(mail_spy)) == sorted(EXPECTED_RECIPIENTS)


async def test_overdue_to_canceled_mails_again(db_session, mail_spy):
    tenant, _ = await _clinic(db_session)
    await _event(db_session, "evt_fail_1", "invoice.payment_failed", {"customer": CUSTOMER})
    mail_spy.calls.clear()

    await _event(
        db_session,
        "evt_deleted_1",
        "customer.subscription.deleted",
        {"customer": CUSTOMER, "metadata": {"tenant_id": str(tenant.id)}},
    )

    ent = await db_session.get(Entitlement, tenant.id, populate_existing=True)
    assert ent.status == "canceled"
    assert sorted(_recipients(mail_spy)) == sorted(EXPECTED_RECIPIENTS)


async def test_redelivered_event_does_not_mail_again(db_session, mail_spy):
    await _clinic(db_session)
    await _event(db_session, "evt_fail_1", "invoice.payment_failed", {"customer": CUSTOMER})
    mail_spy.calls.clear()

    again = await _event(db_session, "evt_fail_1", "invoice.payment_failed", {"customer": CUSTOMER})

    assert again is False  # Stripe's duplicate
    assert _recipients(mail_spy) == []


async def test_another_event_in_the_same_state_does_not_mail_again(db_session, mail_spy):
    await _clinic(db_session)
    await _event(db_session, "evt_fail_1", "invoice.payment_failed", {"customer": CUSTOMER})
    mail_spy.calls.clear()

    await _event(db_session, "evt_fail_2", "invoice.payment_failed", {"customer": CUSTOMER})

    assert _recipients(mail_spy) == []


@pytest.mark.parametrize("event_type", ["invoice.payment_failed", "invoice.paid"])
async def test_invoice_events_compare_the_state_under_the_row_lock(
    db_session, mail_spy, monkeypatch, event_type
):
    """Stripe sends `invoice.payment_failed` and `customer.subscription.updated` almost
    together. The subscription path already re-reads the row FOR UPDATE; the invoice path
    must too, or on Postgres both handlers see "paid" before the change and the gestores get
    the mail twice. SQLite ignores FOR UPDATE, so this pins the lock request itself."""
    tenant, _ = await _clinic(db_session)
    locked = []
    original_get = db_session.get

    async def spy(model, ident, **kwargs):
        if model is Entitlement and kwargs.get("with_for_update"):
            locked.append(ident)
        return await original_get(model, ident, **kwargs)

    monkeypatch.setattr(db_session, "get", spy)

    await _event(db_session, "evt_lock", event_type, {"customer": CUSTOMER})

    assert tenant.id in locked


async def test_stripe_giving_up_reads_as_overdue_and_mails_the_gestores(db_session, mail_spy):
    """Stripe `unpaid` (every retry failed) on a clinic that was paying: the row keeps
    `unpaid`, the clinic reads `overdue` — not "never paid" — and the gestores hear of it."""
    tenant, _ = await _clinic(db_session)

    await _event(
        db_session,
        "evt_unpaid_1",
        "customer.subscription.updated",
        {
            "id": "sub_notice",
            "customer": CUSTOMER,
            "status": "unpaid",
            "items": {"data": [{"price": {"id": "price_ferro"}, "quantity": 1}]},
            "metadata": {"tenant_id": str(tenant.id)},
        },
    )

    ent = await db_session.get(Entitlement, tenant.id, populate_existing=True)
    assert ent.status == "unpaid"
    assert payment_state(await resolve_entitlement(db_session, tenant.id)) == "overdue"
    assert sorted(_recipients(mail_spy)) == sorted(EXPECTED_RECIPIENTS)


async def test_recovery_to_paid_sends_nothing(db_session, mail_spy):
    await _clinic(db_session)
    await _event(db_session, "evt_fail_1", "invoice.payment_failed", {"customer": CUSTOMER})
    mail_spy.calls.clear()

    await _event(db_session, "evt_paid_1", "invoice.paid", {"customer": CUSTOMER})

    assert _recipients(mail_spy) == []


async def test_test_clinic_is_never_mailed(db_session, mail_spy):
    tenant, _ = await _clinic(db_session, is_test=True)

    sent = await notify_managers_payment_problem(db_session, tenant.id, "overdue")

    assert sent == 0
    assert _recipients(mail_spy) == []


PRECHECK_TEMPLATE = "payment_attention_precheck"


def _precheck_recipients(mail_spy) -> list[str]:
    return [to for to, _template, _vars in mail_spy.of(PRECHECK_TEMPLATE)]


async def _make_precheck_only(session, tenant, *, status="active", flags_on=True) -> None:
    ent = await session.get(Entitlement, tenant.id)
    ent.plan, ent.status = "precheck_basic", status
    ent.secretaria_enabled, ent.precheck_enabled = False, flags_on
    await session.commit()


async def test_precheck_only_clinic_gets_the_precheck_mail(db_session, mail_spy):
    """TASK-093 follow-up (owner, 2026-11-24): a PreCheck-only clinic is warned too — with
    the PreCheck text, never the secretary one."""
    tenant, _ = await _clinic(db_session)
    await _make_precheck_only(db_session, tenant)

    await _event(db_session, "evt_fail_pre", "invoice.payment_failed", {"customer": CUSTOMER})

    assert _recipients(mail_spy) == []
    assert sorted(_precheck_recipients(mail_spy)) == sorted(EXPECTED_RECIPIENTS)


async def test_canceled_precheck_only_clinic_still_gets_the_precheck_mail(db_session, mail_spy):
    """Billing turns the flags off on cancel but keeps the plan: still a PreCheck clinic."""
    tenant, _ = await _clinic(db_session)
    await _make_precheck_only(db_session, tenant, status="canceled", flags_on=False)

    sent = await notify_managers_payment_problem(db_session, tenant.id, "canceled")

    assert sent == len(EXPECTED_RECIPIENTS)
    assert sorted(_precheck_recipients(mail_spy)) == sorted(EXPECTED_RECIPIENTS)


async def test_clinic_with_no_product_at_all_is_not_mailed(db_session, mail_spy):
    tenant, _ = await _clinic(db_session)
    ent = await db_session.get(Entitlement, tenant.id)
    ent.plan, ent.secretaria_enabled, ent.precheck_enabled = "free", False, False
    await db_session.commit()

    assert await notify_managers_payment_problem(db_session, tenant.id, "overdue") == 0
    assert _recipients(mail_spy) == [] and _precheck_recipients(mail_spy) == []


async def test_precheck_mail_carries_only_clinic_name_and_link(db_session, mail_spy):
    tenant, users = await _clinic(db_session)
    await _make_precheck_only(db_session, tenant)

    await notify_managers_payment_problem(db_session, tenant.id, "overdue")

    _to, template, variables = mail_spy.of(PRECHECK_TEMPLATE)[0]
    link = f"{get_settings().FRONTEND_BASE_URL.strip().rstrip('/')}/app/billing"
    assert variables == {
        "clinic_name": "Clinica Aviso",
        "link": link,
        "reason": payment_notices.RENEWAL_REASONS[None],
    }
    subject, body = mailer.render(template, variables)
    assert "Clinica Aviso" in body and link in body
    assert "secretária" not in (subject + body).lower()
    for user in users.values():
        assert user.name not in subject + body


async def test_notifier_counts_what_it_handed_to_the_mailer(db_session, mail_spy):
    tenant, _ = await _clinic(db_session)

    sent = await notify_managers_payment_problem(db_session, tenant.id, "canceled")

    assert sent == len(EXPECTED_RECIPIENTS)


@pytest.mark.parametrize("state", ["paid", "never_paid"])
async def test_notifier_ignores_states_that_are_not_a_problem(db_session, mail_spy, state):
    tenant, _ = await _clinic(db_session)

    assert await notify_managers_payment_problem(db_session, tenant.id, state) == 0
    assert _recipients(mail_spy) == []


async def test_mail_carries_only_clinic_name_and_link(db_session, mail_spy):
    tenant, users = await _clinic(db_session)

    await notify_managers_payment_problem(db_session, tenant.id, "overdue")

    _to, template, variables = mail_spy.of("payment_attention")[0]
    link = f"{get_settings().FRONTEND_BASE_URL.strip().rstrip('/')}/app/billing"
    assert variables == {
        "clinic_name": "Clinica Aviso",
        "link": link,
        "reason": payment_notices.RENEWAL_REASONS[None],
    }
    subject, body = mailer.render(template, variables)
    assert "Clinica Aviso" in body and link in body
    for user in users.values():
        assert user.name not in subject + body


# --- The reason, in the mail too (owner, 2026-12-11: "It must be in the email too") ---


@pytest.mark.parametrize(
    ("problem", "phrase"),
    [
        ("card_declined", "O banco recusou o cartão"),
        ("authentication_required", "O banco pediu que você confirme"),
        ("processing", "O banco ainda está analisando"),
    ],
)
async def test_renewal_mail_says_why(db_session, mail_spy, monkeypatch, problem, phrase):
    tenant, _ = await _clinic(db_session)
    seen = []

    async def reason(ent):
        seen.append(ent.tenant_id)
        return problem

    monkeypatch.setattr(pending_payment, "read_payment_problem", reason)

    await _event(db_session, "evt_fail_why", "invoice.payment_failed", {"customer": CUSTOMER})

    assert seen == [tenant.id]  # read once per change, not once per gestor
    mails = mail_spy.of("payment_attention")
    assert sorted(to for to, _t, _v in mails) == sorted(EXPECTED_RECIPIENTS)
    _to, template, variables = mails[0]
    assert variables["reason"] == payment_notices.RENEWAL_REASONS[problem]
    _subject, body = mailer.render(template, variables)
    assert phrase in body


async def test_precheck_renewal_mail_says_why_too(db_session, mail_spy, monkeypatch):
    tenant, _ = await _clinic(db_session)
    await _make_precheck_only(db_session, tenant)

    async def reason(_ent):
        return "card_declined"

    monkeypatch.setattr(pending_payment, "read_payment_problem", reason)

    await notify_managers_payment_problem(db_session, tenant.id, "overdue")

    _to, template, variables = mail_spy.of(PRECHECK_TEMPLATE)[0]
    _subject, body = mailer.render(template, variables)
    assert "O banco recusou o cartão" in body


async def test_an_unknown_reason_still_says_the_renewal_was_not_paid(db_session, mail_spy):
    tenant, _ = await _clinic(db_session)  # no Stripe subscription: nothing to read

    await notify_managers_payment_problem(db_session, tenant.id, "overdue")

    _to, template, variables = mail_spy.of("payment_attention")[0]
    _subject, body = mailer.render(template, variables)
    assert "A cobrança da renovação não foi paga" in body


async def test_a_reason_that_cannot_be_read_never_stops_the_mail(db_session, mail_spy, monkeypatch):
    tenant, _ = await _clinic(db_session)

    async def boom(_ent):
        raise RuntimeError("stripe down")

    monkeypatch.setattr(pending_payment, "read_payment_problem", boom)

    sent = await notify_managers_payment_problem(db_session, tenant.id, "overdue")

    assert sent == len(EXPECTED_RECIPIENTS)
    _to, _template, variables = mail_spy.of("payment_attention")[0]
    assert variables["reason"] == payment_notices.RENEWAL_REASONS[None]


async def test_canceled_mail_says_the_plan_was_canceled(db_session, mail_spy, monkeypatch):
    tenant, _ = await _clinic(db_session)

    async def never(_ent):
        raise AssertionError("a canceled plan has no renewal to explain")

    monkeypatch.setattr(pending_payment, "read_payment_problem", never)

    await notify_managers_payment_problem(db_session, tenant.id, "canceled")

    _to, template, variables = mail_spy.of("payment_attention")[0]
    assert variables["reason"] == payment_notices.CANCELED_REASON
    _subject, body = mailer.render(template, variables)
    assert "A assinatura foi cancelada" in body


async def test_a_failing_notifier_never_breaks_the_webhook(db_session, mail_spy, monkeypatch):
    tenant, _ = await _clinic(db_session)

    async def boom(*_args, **_kwargs):
        raise RuntimeError("mail outage")

    monkeypatch.setattr(payment_notices, "notify_managers_payment_problem", boom)

    applied = await _event(
        db_session, "evt_fail_1", "invoice.payment_failed", {"customer": CUSTOMER}
    )

    assert applied is True
    ent = await db_session.get(Entitlement, tenant.id, populate_existing=True)
    assert ent.status == "past_due"
