"""TASK-093 Plano 3, Task 4: the secretarIA tells brain-api "this clinic's WhatsApp is connected".

The secretarIA backend can now connect WhatsApp itself (behind its own flag). brain-api keeps
owning the onboarding state and the charge tied to it, so it exposes
`POST /internal/tenants/{tenant_id}/whatsapp-connected` (pair key). The endpoint reuses the
SAME "became connected" logic `POST /doctor/onboarding/attempts` runs - extracted into
`services/onboarding_sync.py::mark_whatsapp_connected`, not copied: 'conectado', the
`harden_charge` hook, the connection_success email, the config-status pull.

Stripe is faked (`billing._stripe_post`); nothing leaves the process.
"""

from uuid import uuid4

from brain_api.services import billing as billing_service, onboarding_sync, secretaria_provisioning
from tests.test_onboarding_endpoints import _set_pair_key
from tests.test_rbac import (
    ADMIN_EMAIL,
    ADMIN_PASSWORD,
    CLINIC_A,
    OWNER_A_EMAIL,
    OWNER_A_PASSWORD,
    _bearer,
    _token,
)
from tests.test_test_window import (
    _link_and_set_plan,
    _noop_async,
    _prove_meta_connection,
    _tenant_ids,
)

KEY = {"X-Internal-Api-Key": "pair-key"}
BODY = {"attempt_id": "att-1", "phone_number_id": "109876543210", "waba_id": "998877665544"}


def _url(tenant_id) -> str:
    return f"/internal/tenants/{tenant_id}/whatsapp-connected"


async def _clinic_a_on_trial(client, suffix: str) -> str:
    admin_token = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    tenant_id = (await _tenant_ids(client, admin_token))[CLINIC_A]
    await _link_and_set_plan(
        client, tenant_id, customer_id=f"cus_wa_{suffix}", subscription_id=f"sub_wa_{suffix}"
    )
    return tenant_id


def _fake_outbound(monkeypatch) -> dict:
    calls: dict = {"stripe": [], "email": []}

    async def fake_stripe_post(path, data):
        calls["stripe"].append((path, data))
        return {}

    async def fake_email(to, template, variables):
        calls["email"].append((to, template))
        return True

    monkeypatch.setattr(billing_service, "_stripe_post", fake_stripe_post)
    monkeypatch.setattr(secretaria_provisioning, "send_notification_email", fake_email)
    monkeypatch.setattr(secretaria_provisioning, "get_config_status", _noop_async(None))
    return calls


async def test_marks_conectado_and_fires_the_same_charge_hook(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant_id = await _clinic_a_on_trial(client, "new")
    calls = _fake_outbound(monkeypatch)

    resp = await client.post(_url(tenant_id), headers=KEY, json=BODY)

    assert resp.status_code == 200, resp.text
    assert resp.json() == {"onboarding_state": "conectado", "replayed": False}
    assert calls["stripe"] == [
        (
            "/v1/subscriptions/sub_wa_new",
            {"trial_end": "now", "proration_behavior": "none", "cancel_at": ""},
        )
    ]
    assert calls["email"] == [(OWNER_A_EMAIL, "connection_success")]
    owner_token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    onboarding = (await client.get("/doctor/onboarding", headers=_bearer(owner_token))).json()
    assert onboarding["onboarding_state"] == "conectado"
    assert onboarding["connected"] is True


async def test_repeating_the_call_charges_and_emails_once(client, monkeypatch):
    _set_pair_key(monkeypatch)
    tenant_id = await _clinic_a_on_trial(client, "again")
    calls = _fake_outbound(monkeypatch)

    first = await client.post(_url(tenant_id), headers=KEY, json=BODY)
    second = await client.post(_url(tenant_id), headers=KEY, json=BODY)

    assert first.status_code == second.status_code == 200
    assert second.json() == {"onboarding_state": "conectado", "replayed": True}
    assert len(calls["stripe"]) == 1
    assert len(calls["email"]) == 1


async def test_another_attempt_never_charges_twice(client, monkeypatch):
    # harden_charge's own guard (charge_hardened_at) keeps a second connection free.
    _set_pair_key(monkeypatch)
    tenant_id = await _clinic_a_on_trial(client, "other")
    calls = _fake_outbound(monkeypatch)

    await client.post(_url(tenant_id), headers=KEY, json=BODY)
    await client.post(_url(tenant_id), headers=KEY, json={**BODY, "attempt_id": "att-2"})

    assert len(calls["stripe"]) == 1


async def test_unknown_clinic_is_404(client, monkeypatch):
    _set_pair_key(monkeypatch)
    _fake_outbound(monkeypatch)
    resp = await client.post(_url(uuid4()), headers=KEY, json=BODY)
    assert resp.status_code == 404


async def test_wrong_or_missing_key_is_refused(client, monkeypatch):
    admin_token = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    tenant_id = (await _tenant_ids(client, admin_token))[CLINIC_A]
    unset = await client.post(_url(tenant_id), headers=KEY, json=BODY)
    assert unset.status_code == 403  # SECRETARIA_API_KEY unset (conftest) -> fail closed.

    _set_pair_key(monkeypatch)
    wrong = await client.post(
        _url(tenant_id), headers={"X-Internal-Api-Key": "not-the-key"}, json=BODY
    )
    assert wrong.status_code == 401
    missing = await client.post(_url(tenant_id), json=BODY)
    assert missing.status_code in (401, 403)


async def test_malformed_body_is_422(client, monkeypatch):
    _set_pair_key(monkeypatch)
    admin_token = await _token(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    tenant_id = (await _tenant_ids(client, admin_token))[CLINIC_A]
    for bad in ({}, {**BODY, "attempt_id": ""}, {**BODY, "extra": 1}):
        resp = await client.post(_url(tenant_id), headers=KEY, json=bad)
        assert resp.status_code == 422, bad


async def test_the_doctor_attempt_route_goes_through_the_same_function(client, monkeypatch):
    # A verified legacy connection calls the same waiter as the internal notification.
    await _clinic_a_on_trial(client, "legacy")
    _prove_meta_connection(monkeypatch)
    monkeypatch.setattr(
        secretaria_provisioning,
        "connect_whatsapp",
        _noop_async(secretaria_provisioning.CONNECTION_OK),
    )
    seen: list = []
    real = onboarding_sync.mark_whatsapp_connected

    async def spy(session, tenant, **kwargs):
        seen.append(kwargs["attempt_id"])
        return await real(session, tenant, **kwargs)

    monkeypatch.setattr(onboarding_sync, "mark_whatsapp_connected", spy)
    _fake_outbound(monkeypatch)
    owner_token = await _token(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    attempt_id = str(uuid4())
    resp = await client.post(
        "/doctor/onboarding/attempts",
        headers=_bearer(owner_token),
        json={
            "attempt_id": attempt_id,
            "result": "pass",
            "phone_number_id": "5511999990000",
            "waba_id": "123",
            "code": "meta_oauth_code",
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["onboarding_state"] == "conectado"
    assert [str(a) for a in seen] == [attempt_id]
