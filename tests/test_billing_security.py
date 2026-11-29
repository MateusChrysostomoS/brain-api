"""Local regression coverage for the signup and paid product security boundaries."""

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from fastapi import HTTPException

from brain_api.api.deps import Principal
from brain_api.models import Entitlement
from brain_api.schemas.signup import SignupIntentCreate
from brain_api.services import billing, catalog, signup, sso
from tests.billing_fakes import install_fake_settings, make_clinic, make_sub
from tests.signup_helpers import signup_email_code
from tests.test_courtesy_coupon import _cupom, _le_intent, _registra
from tests.test_rbac import OWNER_A_EMAIL
from tests.test_signup import _register_body


async def test_signup_requires_verified_email_before_account_lookup(client):
    unknown = "registration-proof@example.com"
    request_existing = await client.post(
        "/public/signup-email-code", json={"email": OWNER_A_EMAIL}
    )
    request_unknown = await client.post("/public/signup-email-code", json={"email": unknown})
    assert request_existing.status_code == request_unknown.status_code == 202
    assert request_existing.json() == request_unknown.json()

    existing = await client.post("/public/signup-intents", json=_register_body(email=OWNER_A_EMAIL))
    missing = await client.post("/public/signup-intents", json=_register_body(email=unknown))
    assert existing.status_code == missing.status_code == 400
    assert existing.json() == missing.json() == {"detail": "signup_email_verification_required"}
    assert "set-cookie" not in existing.headers and "set-cookie" not in missing.headers

    proof = await signup_email_code(client, "verified-registration@example.com")
    body = _register_body(email="verified-registration@example.com", email_code=proof)
    assert (await client.post("/public/signup-intents", json=body)).status_code == 201
    assert (await client.post("/public/signup-intents", json=body)).status_code == 400


async def test_courtesy_redemption_limit_persists_per_intent(client):
    await _cupom()
    intent_id = await _registra(client)
    request = {"intent_id": intent_id, "code": "invalid-test-code"}
    for _ in range(5):
        response = await client.post("/public/courtesy-redemptions", json=request)
        assert response.status_code == 422
        assert response.json() == {"detail": "coupon_invalid"}

    correct = await client.post(
        "/public/courtesy-redemptions", json={**request, "code": "CORTESIA100"}
    )
    assert correct.status_code == 422
    intent = await _le_intent(intent_id)
    assert intent.courtesy_attempts == 5
    assert intent.status == "pending_payment"


async def test_trial_claim_reuse_is_restricted_to_the_same_signup_intent(db_session):
    intent = uuid4()
    assert await billing._claim_signup_trial(
        db_session, intent, "card_a", "signup-a@example.com", "+55 (11) 97777-0000"
    )
    await db_session.commit()
    assert await billing._claim_signup_trial(
        db_session, intent, "card_a", "signup-a@example.com", "+55 (11) 97777-0000"
    )
    assert not await billing._claim_signup_trial(
        db_session, uuid4(), "card_a", "signup-b@example.com", "+5511977770001"
    )
    assert not await billing._claim_signup_trial(
        db_session, uuid4(), "card_b", "signup-a@example.com", "+5511977770001"
    )
    assert not await billing._claim_signup_trial(
        db_session, uuid4(), "card_b", "signup-b@example.com", "11977770000"
    )
    # Conflicts don't consume the non-matching identities from another intent.
    assert await billing._claim_signup_trial(
        db_session, uuid4(), "card_b", "signup-b@example.com", "+5511977770001"
    )


async def test_combo_connection_trial_leaves_precheck_off_until_paid(monkeypatch, db_session):
    install_fake_settings(monkeypatch)
    ent = await make_clinic(db_session, None, None)
    trial = make_sub("price_combo", status="trialing")
    billing.apply_subscription_state(ent, trial)
    assert ent.status == "trialing"
    assert ent.secretaria_enabled and not ent.precheck_enabled
    assert ent.limits[catalog.LIMIT_PRECHECK_CONSULTATIONS] == 0

    billing.apply_subscription_state(ent, {**trial, "status": "past_due"})
    assert not ent.precheck_enabled

    billing.apply_subscription_state(ent, {**trial, "status": "active"})
    assert ent.precheck_enabled and ent.secretaria_enabled
    assert ent.limits[catalog.LIMIT_PRECHECK_CONSULTATIONS] > 0


async def test_checkout_cap_and_retry_key_are_tenant_scoped(monkeypatch, db_session):
    install_fake_settings(monkeypatch)
    ent = await make_clinic(db_session, None, None)
    ent.status = "inactive"
    ent.stripe_subscription_id = None
    await db_session.commit()
    calls = []

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 11, 28, 12, 0, tzinfo=UTC)

    async def fake_post(path, data, *, idempotency_key=None):
        calls.append((path, idempotency_key))
        return {"url": "https://checkout.stripe.test/session"}

    monkeypatch.setattr(billing, "datetime", Clock)
    monkeypatch.setattr(billing, "_stripe_post", fake_post)
    selection = billing.validate_selection("precheck_basic", [])
    for _ in range(4):
        await billing.create_checkout_session(db_session, ent.tenant_id, selection)
    with pytest.raises(HTTPException) as exc:
        await billing.create_checkout_session(db_session, ent.tenant_id, selection)
    assert (exc.value.status_code, exc.value.detail) == (429, "checkout_rate_limited")
    assert len(calls) == 4
    assert len(set(calls)) == 1
    assert calls[0][1]


async def test_out_of_order_subscription_updates_do_not_restore_paid_access(
    db_session, monkeypatch
):
    install_fake_settings(monkeypatch)
    ent = await make_clinic(db_session, None, "precheck_basic")
    tenant_id = ent.tenant_id
    lower = make_sub("price_pc_basic", tenant_id=tenant_id)
    higher = make_sub("price_pc_adv", tenant_id=tenant_id)
    await billing.apply_stripe_event(
        db_session, "new-tier", "customer.subscription.updated", higher, event_created=30
    )
    await billing.apply_stripe_event(
        db_session, "old-tier", "customer.subscription.updated", lower, event_created=20
    )
    assert ent.plan == "precheck_advanced"
    await billing.apply_stripe_event(
        db_session, "deleted", "customer.subscription.deleted", higher, event_created=40
    )
    await billing.apply_stripe_event(
        db_session, "late", "customer.subscription.updated", higher, event_created=40
    )
    assert ent.status == "canceled"
    assert not ent.precheck_enabled


async def test_precheck_upgrade_with_unpaid_invoice_does_not_increase_quota(
    monkeypatch, db_session
):
    install_fake_settings(monkeypatch)
    ent = await make_clinic(db_session, None, "precheck_basic")

    async def fake_get(path):
        return make_sub("price_pc_basic", collection_method="charge_automatically")

    async def fake_post(path, data):
        return make_sub("price_pc_adv", latest_invoice={"status": "open"})

    monkeypatch.setattr(billing, "_stripe_get", fake_get)
    monkeypatch.setattr(billing, "_stripe_post_or_raise", fake_post)
    with pytest.raises(HTTPException) as exc:
        await billing.upgrade_precheck_plan(db_session, ent.tenant_id, "precheck_advanced")
    assert exc.value.detail == "precheck_upgrade_unconfirmed"
    assert ent.plan == "precheck_basic"


async def test_setup_without_active_payment_cannot_provision_precheck_or_issue_sso(db_session):
    reg = await signup.register_signup(
        db_session,
        SignupIntentCreate.model_validate(_register_body(catalog_ids=["precheck_basic"])),
    )
    await signup.provision_tenant_from_intent(
        db_session,
        reg.intent,
        stripe_customer_id="cus_fixture",
        stripe_subscription_id="sub_fixture",
        subscription_payload={"status": "incomplete"},
    )
    await db_session.commit()
    ent = await db_session.get(Entitlement, reg.user.tenant_id)
    assert ent.status == "inactive"
    assert ent.plan == catalog.PLAN_FREE and not ent.precheck_enabled
    # A pre-remediation stale flag alone cannot open the SSO gate.
    ent.precheck_enabled = True
    await db_session.commit()
    principal = Principal(str(reg.user.id), reg.user.tenant_id, reg.user.role)
    with pytest.raises(HTTPException) as exc:
        await sso.issue_precheck_token(db_session, principal)
    assert (exc.value.status_code, exc.value.detail) == (403, "precheck_not_entitled")
