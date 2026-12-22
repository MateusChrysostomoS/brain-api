"""Test configuration.

pytest imports conftest before any test module, so configuring the environment
here guarantees `get_settings()` (lru_cached at first import of brain_api) reads
test values — letting the test modules use ordinary top-level imports.
"""

import os
from time import monotonic

import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

os.environ.setdefault("SECRET_KEY", "test-secret-key-not-for-production")
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
os.environ.setdefault("APP_ENV", "dev")
# The whole suite logs in dozens of times from one fake IP inside a minute; disable the
# per-IP auth limiter by default (the rate-limit tests monkeypatch their own limit).
os.environ.setdefault("AUTH_RATE_LIMIT_PER_MIN", "0")
# Same reasoning for the shared /public/* signup limiter (tests/test_signup.py exercises
# all three routes, sharing ONE bucket, many times per run); the dedicated rate-limit
# test monkeypatches its own limiter instance instead of relying on this setting.
os.environ.setdefault("SIGNUP_RATE_LIMIT_PER_MIN", "0")
# Same reasoning for the persisted per-IP ceiling on signup codes (the suite requests codes
# from one fake IP); tests/test_signup_security_ceilings.py monkeypatches its own limits.
os.environ.setdefault("SIGNUP_CODE_IP_MAX_PER_HOUR", "0")
os.environ.setdefault("SIGNUP_CODE_IP_MAX_PER_DAY", "0")
# Same reasoning for the launch-waitlist limiter (tests/test_launch_waitlist.py posts the
# same route many times from one fake IP); its rate-limit test monkeypatches the limiter
# instance directly instead of relying on this setting.
os.environ.setdefault("WAITLIST_RATE_LIMIT_PER_MIN", "0")
# Same for the demo history (tests/test_demo_visits.py swaps the limiter itself).
os.environ.setdefault("DEMO_VISIT_RATE_LIMIT_PER_MIN", "0")
# Same reasoning for the four Brain-Message patient-access buckets
# (tests/test_patient_access.py logs a patient in dozens of times from one fake IP and
# one address, and confirms sibling clinics many times more); the dedicated rate-limit
# tests monkeypatch the limiter instances.
os.environ.setdefault("PATIENT_OTP_RATE_LIMIT_PER_MIN", "0")
os.environ.setdefault("PATIENT_OTP_EMAIL_RATE_LIMIT_PER_MIN", "0")
os.environ.setdefault("PATIENT_VERIFY_RATE_LIMIT_PER_MIN", "0")
os.environ.setdefault("PATIENT_LINK_RATE_LIMIT_PER_MIN", "0")
# Same reasoning for the fifth bucket, the one the UNAUTHENTICATED pending routes share
# (tests/test_patient_pending_session.py opens a visit in nearly every test, from one fake IP,
# against a budget that is deliberately the tightest in the app); its own rate-limit test
# monkeypatches the limiter instance.
os.environ.setdefault("PATIENT_PENDING_RATE_LIMIT_PER_MIN", "0")
os.environ.setdefault("PATIENT_PENDING_SECRETARIA_ORIGIN_RATE_LIMIT_PER_MIN", "0")
# Same reasoning for the per-address password-reset bucket (tests/test_password_reset.py
# requests codes for one address many times); its own test swaps the limiter instance.
os.environ.setdefault("PASSWORD_RESET_EMAIL_RATE_LIMIT_PER_MIN", "0")

# Mesh upstreams are UNSET in tests: the proxy / internal-data clients then degrade to an
# empty page with no network. Force-empty here (real env beats the .env file in
# pydantic-settings) so a populated local `.env` (real URLs/keys) cannot bleed in and make
# these hermetic tests attempt real connections. Configured-path tests monkeypatch settings.
for _mesh_var in (
    "PRECHECK_BASE_URL",
    "PRECHECK_INTERNAL_TOKEN",
    "SECRETARIA_BASE_URL",
    "SECRETARIA_API_KEY",
    "SECRETARIA_API_KEY_PREVIOUS",
    "SECRETARIA_ADMIN_TOKEN",
    "PATIENT_PENDING_EMAIL_REDIS_URL",
    "PORTAL_OTP_PRESENTATION_KEY",
):
    os.environ[_mesh_var] = ""

# Same bleed, other services: tests that assert the UNSET behaviour of these keys (billing
# 503 without a Stripe key — which otherwise called the REAL Stripe API —, PreCheck usage
# events failing closed, Embedded Signup unconfigured) failed on any machine whose `.env`
# sets them. Force-empty like the mesh vars; configured-path tests monkeypatch settings.
for _external_var in (
    "STRIPE_SECRET_KEY",
    "PRECHECK_API_KEY",
    "PRECHECK_API_KEY_PREVIOUS",
    "META_APP_ID",
    "META_ES_CONFIG_ID",
    # Outbound SMTP (services/mailer.py): a local `.env` must never make a test send mail.
    "SMTP_HOST",
    "SMTP_USERNAME",
    "SMTP_PASSWORD",
    "EMAIL_FROM_ADDRESS",
):
    os.environ[_external_var] = ""

# Stripe billing (stripe-billing-entitlements skill, tests/test_billing.py). The webhook
# secret is a fixed test value so signed-payload tests can compute a real HMAC. The price
# map covers every catalog id the billing tests exercise. STRIPE_SECRET_KEY deliberately
# stays UNSET so no code path can ever hit the real Stripe API — checkout/portal happy-path
# tests monkeypatch settings instead.
os.environ.setdefault("STRIPE_WEBHOOK_SECRET", "whsec_test_secret")
os.environ.setdefault(
    "STRIPE_PRICE_MAP",
    (
        # "secretaria_basico" is the single fully-metered plan that replaced the
        # ferro/bronze_1/bronze_2 tier ladder (2026-07-22) — see catalog.py's
        # LEGACY_PLAN_ALIASES. "secretaria_bronze_1" is retired outright (no alias) and
        # deliberately absent here: it would now be rejected as an unknown catalog id.
        # "precheck" is the LEGACY alias for precheck_basic (precheck-billing round,
        # 2026-08-01) — kept spelled this way here deliberately so tests exercise the
        # alias-normalization path (_parse_price_map); "precheck_start",
        # "precheck_advanced" and "precheck_topup" (the avulso consultation's one-off
        # PER-UNIT price) are spelled canonically. TASK-115: every secretarIA plan is sold
        # as its flat price + a `{plan}_metered_appointments` price (both required).
        '{"complete_clinic_combo": "price_combo", "secretaria_basico": "price_ferro", '
        '"complete_clinic_combo_metered_appointments": "price_combo_appt", '
        '"secretaria_basico_metered_appointments": "price_ferro_appt", '
        '"secretaria_anual": "price_anual", '
        '"secretaria_anual_metered_appointments": "price_anual_appt", '
        '"precheck": "price_precheck", "precheck_start": "price_precheck_start", '
        '"precheck_advanced": "price_precheck_advanced", '
        '"precheck_topup": "price_precheck_topup", '
        '"multi_professional": "price_multipro", "reactivation_pack": "price_react", '
        '"ehr": "price_ehr"}'
    ),
)

# Re-export the seeded in-memory app fixture so any test module can request `client` by
# name (pytest injection) without importing it — avoids the F811 "redefinition" lint that
# importing a fixture and shadowing it as a parameter would otherwise trigger.
import pytest  # noqa: E402

from brain_api.core.database import Base  # noqa: E402
from tests.agenda_spy import AgendaSpy  # noqa: E402
from tests.mail_spy import MailSpy  # noqa: E402
from tests.test_patient_access import pclient  # noqa: E402, F401
from tests.test_rbac import client  # noqa: E402, F401


@pytest_asyncio.fixture
async def db_session():
    """A bare `AsyncSession` over a FRESH in-memory SQLite DB (all tables created).

    For unit-testing a service function directly (e.g. services/onboarding.py,
    services/signup.py) without the FastAPI/httpx `client` fixture's app wiring — just a
    session + real ORM models. Independent of `client`'s own engine (a different DB per
    test either way).
    """
    engine = create_async_engine(
        "sqlite+aiosqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sessionmaker = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with sessionmaker() as session:
        yield session
    await engine.dispose()


@pytest.fixture(autouse=True)
def mail_spy(monkeypatch):
    """Replace the real SMTP sender for every test (see tests/mail_spy.py)."""
    from brain_api.services import mailer

    spy = MailSpy()
    monkeypatch.setattr(mailer, "send_email", spy)
    return spy


@pytest.fixture(autouse=True)
def agenda_visibility(monkeypatch):
    """Replace secretarIA's "switch this doctor's agenda record on/off" call for every test.

    Revoking or removing a doctor fails closed when secretarIA cannot be reached, and the mesh is
    unconfigured here (see tests/agenda_spy.py): the spy answers instead, and records the calls.
    """
    from brain_api.services import secretaria_provisioning

    spy = AgendaSpy()
    monkeypatch.setattr(secretaria_provisioning, "set_professional_active", spy)
    return spy


@pytest.fixture(autouse=True)
def _billing_excluded_list_reset(monkeypatch):
    """TASK-118: every test starts with an empty APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS."""
    from brain_api.config import get_settings

    monkeypatch.setattr(get_settings(), "APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS", "")


@pytest.fixture(autouse=True)
def pending_email_redis(monkeypatch):
    """The real store encrypts/decrypts against an isolated ephemeral test transport."""
    from brain_api.services.portal import pending_email

    class MemoryRedis:
        values: dict[str, tuple[bytes, float]]

        def __init__(self):
            self.values = {}

        async def get(self, key):
            row = self.values.get(key)
            if row is None:
                return None
            if row[1] <= monotonic():
                self.values.pop(key)
                return None
            return row[0]

        async def set(self, key, value, *, ex):
            self.values[key] = value, monotonic() + ex
            return True

        async def delete(self, key):
            self.values.pop(key, None)

    store = MemoryRedis()
    monkeypatch.setattr(pending_email, "_redis", lambda: store)
    return store


@pytest.fixture
def legacy_staff_invites(monkeypatch):
    """Run a test against the legacy invite flow (staff credentials flag off)."""
    from brain_api.config import get_settings

    monkeypatch.setattr(get_settings(), "STAFF_ACCOUNT_CREDENTIALS_ENABLED", False)

@pytest.fixture
def staff_accounts_enabled(monkeypatch):
    from brain_api.config import get_settings

    monkeypatch.setattr(get_settings(), "STAFF_ACCOUNT_CREDENTIALS_ENABLED", True)
