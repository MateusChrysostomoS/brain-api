"""TASK-097 — python-jose -> PyJWT: the token contract must not move.

python-jose (CVE-2024-33663, no upstream fix) was replaced by PyJWT. These tests pin what
the swap must preserve:

- a token minted by python-jose BEFORE the deploy (fixed vector below, generated with
  python-jose 3.3.0) still decodes — sessions alive during the deploy survive;
- the algorithm stays pinned to HS256: an HS512 token signed with the SAME key, an
  `alg: none` token, a wrong key and an expired token are all rejected (None, never raise);
- the PreCheck SSO token (`create_precheck_token`) decodes with the exact call PreCheck
  makes and keeps `sub` a string.
"""

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import jwt

from brain_api.core import security
from brain_api.core.security import create_precheck_token, decode_token

VECTOR_KEY = "test-vector-key-not-a-secret-0123456789"
# python-jose 3.3.0: jwt.encode({"sub": "42", "iat": 1700000000, "exp": 4102444800,
#   "tenant_id": "t-1", "role": "doctor"}, VECTOR_KEY, algorithm="HS256")
JOSE_HS256_VECTOR = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiI0MiIsImlhdCI6MTcwMDAwMDAwMCwiZXhwIjo0MTAyNDQ0ODAwLCJ0ZW5hbnRfaWQiOiJ0LTEi"
    "LCJyb2xlIjoiZG9jdG9yIn0."
    "_OmKI22dLO9h3RcWe9tbQJFmu00Ua0gbpy1dqfs5OFE"
)
# python-jose 3.3.0, same key, algorithm="HS512" — valid signature, wrong algorithm.
JOSE_HS512_VECTOR = (
    "eyJhbGciOiJIUzUxMiIsInR5cCI6IkpXVCJ9."
    "eyJzdWIiOiI0MiIsImV4cCI6NDEwMjQ0NDgwMH0."
    "BtfSpCTVXH-PoYEifSJa9WhP6pU0Pf52nQm03Mu1F0w2bNZxg_RSn769NyzNDFAX6up2Ck3UAGxu2uyIbQ_QxA"
)


def _settings(monkeypatch, secret=VECTOR_KEY, previous=""):
    monkeypatch.setattr(
        security,
        "get_settings",
        lambda: SimpleNamespace(
            SECRET_KEY=secret,
            SECRET_KEY_PREVIOUS=previous,
            PRECHECK_TOKEN_EXPIRE_MINUTES=5,
        ),
    )


def _b64(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).rstrip(b"=").decode()


def test_token_minted_by_python_jose_still_decodes(monkeypatch):
    _settings(monkeypatch)
    assert decode_token(JOSE_HS256_VECTOR) == {
        "sub": "42",
        "iat": 1700000000,
        "exp": 4102444800,
        "tenant_id": "t-1",
        "role": "doctor",
    }


def test_algorithm_is_pinned_to_hs256(monkeypatch):
    _settings(monkeypatch)
    assert decode_token(JOSE_HS512_VECTOR) is None
    none_token = f"{_b64({'alg': 'none', 'typ': 'JWT'})}.{_b64({'sub': '42'})}."
    assert decode_token(none_token) is None


def test_wrong_key_expired_and_garbage_return_none(monkeypatch):
    _settings(monkeypatch)
    exp_past = datetime.now(UTC) - timedelta(seconds=1)
    assert decode_token(jwt.encode({"sub": "1", "exp": exp_past}, VECTOR_KEY, "HS256")) is None
    other = jwt.encode({"sub": "1"}, "some-other-key-0123456789-abcdefghij", "HS256")
    assert decode_token(other) is None
    assert decode_token("not-a-jwt") is None
    assert decode_token("") is None


def test_precheck_sso_token_decodes_exactly_like_precheck(monkeypatch):
    _settings(monkeypatch)
    token = create_precheck_token(7)
    assert isinstance(token, str)
    header = json.loads(base64.urlsafe_b64decode(token.split(".")[0] + "=="))
    assert header["alg"] == "HS256"
    # Same call as PreCheck app/core/security.py: decode_token (TASK-097).
    payload = jwt.decode(token, VECTOR_KEY, algorithms=["HS256"], options={"verify_iat": False})
    assert payload["sub"] == "7" and int(payload["sub"]) == 7
    assert set(payload) == {"sub", "iat", "exp"}
