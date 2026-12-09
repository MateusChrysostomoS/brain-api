"""TASK-115 Plan 2 / Task 6: the anonymous signup checkout is idempotent per attempt.

The anonymous branch of `create_checkout_session_for_intent` behaves like the owner
branch: an existing Checkout Session is looked up first (open -> reused, expired -> a new
attempt, anything else -> 409), the POST key carries the attempt counter plus a digest of
the request, and `intent.checkout_url` is stored. Fakes only: no Stripe call is made.
"""

import re

from brain_api.services import billing as billing_service
from tests.test_signup import _intent_row, _register

_KEY = re.compile(
    r"^signup-checkout-(?P<intent>[0-9a-f-]{36})-(?P<attempt>\d+)-(?P<digest>[0-9a-f]{32})$"
)


class _FakeStripe:
    """Records POSTs/GETs; `status_by_session` is what GET /v1/checkout/sessions/{id} says."""

    def __init__(self, monkeypatch):
        self.posts: list[dict] = []
        self.gets: list[str] = []
        self.status_by_session: dict[str, str] = {}
        self._counter = 0
        monkeypatch.setattr(billing_service, "_stripe_post", self.post)
        monkeypatch.setattr(billing_service, "_stripe_get", self.get)

    async def post(self, path, data, *, idempotency_key=None):
        assert path == "/v1/checkout/sessions"
        self._counter += 1
        sid = f"cs_fake_{self._counter}"
        self.posts.append({"data": data, "idempotency_key": idempotency_key, "id": sid})
        self.status_by_session[sid] = "open"
        return {"id": sid, "url": f"https://checkout.stripe.test/{sid}"}

    async def get(self, path):
        assert path.startswith("/v1/checkout/sessions/"), path
        self.gets.append(path)
        sid = path.rsplit("/", 1)[1]
        return {
            "id": sid,
            "status": self.status_by_session[sid],
            "url": f"https://checkout.stripe.test/{sid}",
        }


async def _intent(client, email):
    return await _register(client, email=email, catalog_ids=["secretaria_basico"])


async def _checkout(client, intent_id):
    return await client.post("/public/checkout-sessions", json={"intent_id": intent_id})


async def test_anonymous_checkout_sends_idempotency_key(client, monkeypatch):
    intent_id = await _intent(client, "idem1@example.com")
    stripe = _FakeStripe(monkeypatch)

    resp = await _checkout(client, intent_id)

    assert resp.status_code == 200, resp.text
    assert len(stripe.posts) == 1
    match = _KEY.match(stripe.posts[0]["idempotency_key"])
    assert match, stripe.posts[0]["idempotency_key"]
    assert match["intent"] == intent_id
    assert match["attempt"] == "0"
    intent = await _intent_row(intent_id)
    assert intent.stripe_session_id == "cs_fake_1"
    assert intent.checkout_url == "https://checkout.stripe.test/cs_fake_1"


async def test_anonymous_checkout_reuses_open_session(client, monkeypatch):
    intent_id = await _intent(client, "idem2@example.com")
    stripe = _FakeStripe(monkeypatch)

    first = await _checkout(client, intent_id)
    second = await _checkout(client, intent_id)

    assert first.status_code == second.status_code == 200, second.text
    assert second.json() == first.json()
    assert len(stripe.posts) == 1  # no second POST
    assert stripe.gets == ["/v1/checkout/sessions/cs_fake_1"]


async def test_anonymous_checkout_new_attempt_after_expired(client, monkeypatch):
    intent_id = await _intent(client, "idem3@example.com")
    stripe = _FakeStripe(monkeypatch)

    first = await _checkout(client, intent_id)
    assert first.status_code == 200, first.text
    stripe.status_by_session["cs_fake_1"] = "expired"
    second = await _checkout(client, intent_id)

    assert second.status_code == 200, second.text
    assert second.json() == {"checkout_url": "https://checkout.stripe.test/cs_fake_2"}
    assert len(stripe.posts) == 2
    attempts = [_KEY.match(p["idempotency_key"])["attempt"] for p in stripe.posts]
    assert attempts == ["0", "1"]
    intent = await _intent_row(intent_id)
    assert intent.checkout_attempt == 1
    assert intent.stripe_session_id == "cs_fake_2"
    assert intent.checkout_url == "https://checkout.stripe.test/cs_fake_2"


async def test_anonymous_checkout_completed_session_409(client, monkeypatch):
    intent_id = await _intent(client, "idem4@example.com")
    stripe = _FakeStripe(monkeypatch)

    first = await _checkout(client, intent_id)
    assert first.status_code == 200, first.text
    stripe.status_by_session["cs_fake_1"] = "complete"
    second = await _checkout(client, intent_id)

    assert second.status_code == 409
    assert second.json()["detail"] == "checkout_payment_processing"
    assert len(stripe.posts) == 1
