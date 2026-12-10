"""TASK-115 (sandbox proof, finding F1): a visitor who registered in the public signup,
left before paying and came back signed in must still be able to buy from /app/planos.

Before the fix every `POST /billing/checkout` of that clinic answered
409 `signup_checkout_required` (the unfinished anonymous signup intent), and no screen
offered the old signup payment again: a dead end for exactly the leads the funnel tracks.
Now the plan checkout retires the abandoned signup first (its Stripe page is closed, so it
can never be paid later) and goes on with the purchase the buyer chose.
"""

from brain_api.services import billing as billing_service
from tests.signup_helpers import verified_signup
from tests.test_billing import _event, _post_webhook
from tests.test_rbac import _bearer
from tests.test_signup import _install_setup_mode_stripe_fakes, _intent_row, _register_body


async def _abandoned_signup(client, email: str) -> tuple[str, str]:
    """Register (e-mail proved, account created) and stop before paying.
    Returns (intent_id, access_token)."""
    resp = await verified_signup(
        client, _register_body(email=email, catalog_ids=["secretaria_basico"])
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    return body["intent_id"], body["session"]["access_token"]


def _install_plan_checkout_fakes(monkeypatch, *, old_session_status: str | None) -> list[dict]:
    """Stripe doubles for: reading the old signup session, expiring it, and creating the
    new plan checkout. Returns the recorded POSTs."""
    posts: list[dict] = []

    async def fake_get(path: str, **_kwargs) -> dict:
        if path == "/v1/checkout/sessions/cs_old_signup":
            assert old_session_status is not None
            return {"id": "cs_old_signup", "status": old_session_status, "url": "https://old"}
        raise AssertionError(f"unexpected _stripe_get path: {path}")

    async def fake_post(path: str, data: dict, *, idempotency_key: str | None = None) -> dict:
        posts.append({"path": path, "data": data})
        if path == "/v1/checkout/sessions/cs_old_signup/expire":
            return {"id": "cs_old_signup", "status": "expired"}
        if path == "/v1/checkout/sessions":
            return {"id": "cs_plan", "url": "https://checkout.stripe.test/plan"}
        raise AssertionError(f"unexpected _stripe_post path: {path}")

    monkeypatch.setattr(billing_service, "_stripe_get", fake_get)
    monkeypatch.setattr(billing_service, "_stripe_post", fake_post)
    return posts


async def _open_old_signup_page(client, monkeypatch, intent_id: str) -> None:
    """The visitor reached Stripe once ("Ir para pagamento") and left the page open."""
    _install_setup_mode_stripe_fakes(monkeypatch, session_id="cs_old_signup")
    resp = await client.post("/public/checkout-sessions", json={"intent_id": intent_id})
    assert resp.status_code == 200, resp.text


async def test_abandoned_before_payment_page_can_buy_from_plans(client, monkeypatch):
    intent_id, token = await _abandoned_signup(client, "f1.never.paid@example.com")
    posts = _install_plan_checkout_fakes(monkeypatch, old_session_status=None)

    resp = await client.post(
        "/billing/checkout",
        headers=_bearer(token),
        json={"plan": "secretaria_anual", "addons": []},
    )

    assert resp.status_code == 200, resp.text
    assert [p["path"] for p in posts] == ["/v1/checkout/sessions"]
    intent = await _intent_row(intent_id)
    assert intent.status == "failed"
    assert intent.failure_reason == "superseded_by_plan_checkout"


async def test_open_old_signup_page_is_closed_before_the_new_purchase(client, monkeypatch):
    intent_id, token = await _abandoned_signup(client, "f1.open.page@example.com")
    await _open_old_signup_page(client, monkeypatch, intent_id)
    posts = _install_plan_checkout_fakes(monkeypatch, old_session_status="open")

    resp = await client.post(
        "/billing/checkout",
        headers=_bearer(token),
        json={"plan": "secretaria_basico", "addons": []},
    )

    assert resp.status_code == 200, resp.text
    # The old page is expired FIRST, so it can never be paid next to the new purchase.
    assert [p["path"] for p in posts] == [
        "/v1/checkout/sessions/cs_old_signup/expire",
        "/v1/checkout/sessions",
    ]
    assert (await _intent_row(intent_id)).status == "failed"


async def test_old_signup_page_already_paid_blocks_a_second_purchase(client, monkeypatch):
    intent_id, token = await _abandoned_signup(client, "f1.processing@example.com")
    await _open_old_signup_page(client, monkeypatch, intent_id)
    posts = _install_plan_checkout_fakes(monkeypatch, old_session_status="complete")

    resp = await client.post(
        "/billing/checkout",
        headers=_bearer(token),
        json={"plan": "secretaria_basico", "addons": []},
    )

    assert resp.status_code == 409
    assert resp.json()["detail"] == "checkout_payment_processing"
    assert posts == []
    assert (await _intent_row(intent_id)).status == "pending_payment"


async def test_a_late_completion_of_the_retired_signup_creates_nothing(client, monkeypatch):
    intent_id, token = await _abandoned_signup(client, "f1.late@example.com")
    await _open_old_signup_page(client, monkeypatch, intent_id)
    _install_plan_checkout_fakes(monkeypatch, old_session_status="open")
    assert (
        await client.post(
            "/billing/checkout",
            headers=_bearer(token),
            json={"plan": "secretaria_basico", "addons": []},
        )
    ).status_code == 200

    calls = _install_setup_mode_stripe_fakes(monkeypatch, session_id="cs_old_signup")
    resp = await _post_webhook(
        client,
        _event(
            "evt_f1_late",
            "checkout.session.completed",
            {
                "id": "cs_old_signup",
                "customer": "cus_late",
                "setup_intent": "seti_late",
                "client_reference_id": intent_id,
                "metadata": {"kind": "signup_intent", "signup_intent_id": intent_id},
            },
        ),
    )

    assert resp.status_code == 200, resp.text
    assert not [c for c in calls if c["path"] == "/v1/subscriptions"]
    intent = await _intent_row(intent_id)
    assert intent.status == "failed"
    assert intent.failure_reason == "superseded_by_plan_checkout"
