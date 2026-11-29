import pytest
from starlette.requests import Request

from brain_api.core import ratelimit


def test_client_ip_uses_normalized_asgi_address():
    request = Request(
        {
            "type": "http",
            "client": ("2001:db8::14", 443),
            "headers": [(b"x-forwarded-for", b"192.0.2.17")],
        }
    )
    assert ratelimit.client_ip(request) == "2001:db8::/64"


@pytest.mark.parametrize("network", ["0.0.0.0/0", "::/0"])
def test_an_unrestricted_network_is_rejected(network):
    assert ratelimit._trusted_networks(network) == ()


def test_buckets_remain_bounded_and_expire(monkeypatch):
    clock = [1.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ratelimit, "_MAX_KEYS", 2)
    limiter = ratelimit.SlidingWindowLimiter("unit", lambda: 1)
    assert limiter.allow("a")
    assert limiter.allow("b")
    assert not limiter.allow("c")
    assert not limiter.allow("a")
    assert len(limiter._hits) == 2
    clock[0] += 61
    assert limiter.allow("c")
    assert list(limiter._hits) == ["c"]
