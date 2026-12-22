"""TASK-130: the flows that landed after TASK-109 keep its promise about unproven addresses.

* the account's e-mail change (TASK-113) and the registration by the clinic (TASK-112) share the
  code tables and the inbox budget with the chat: none of them may write the address there;
* the acceptance of the Terms (TASK-112) is settled in the SAME transaction that proves the code.
"""

import importlib.util
import pathlib

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from brain_api.config import get_settings
from brain_api.models.patient_access import (
    MessagePatientAccount,
    MessagePatientAccountOtp,
    MessagePatientOtpBudget,
    MessagePatientScopedOtp,
    MessagePendingSession,
)
from brain_api.services.portal import patient_access, pending_email
from tests.test_patient_access import PATIENT_EMAIL, _bearer, _peek_code
from tests.test_patient_account_card import (
    _NEW_EMAIL,
    _account,
    _account_row,
    _change,
    _change_code,
    _request_change,
)
from tests.test_patient_pending_session import _claim, _internal_key, _open
from tests.test_staff_patients import _staff, _start

_MIGRATION = (
    pathlib.Path(__file__).resolve().parents[1]
    / "migrations"
    / "versions"
    / "0052_pending_email_fingerprint.py"
)


async def _code_table_keys(sessionmaker) -> list[str]:
    async with sessionmaker() as session:
        return [
            key
            for model in (
                MessagePatientAccountOtp,
                MessagePatientOtpBudget,
                MessagePatientScopedOtp,
            )
            for key in (await session.scalars(select(model.email))).all()
        ]


async def test_the_account_email_change_never_stores_the_unproven_address(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    token, _ = await _account(client, sessionmaker, seed)

    assert (await _request_change(client, token)).status_code == 200

    keys = await _code_table_keys(sessionmaker)
    assert keys and not [key for key in keys if "@" in key]
    assert (await _account_row(sessionmaker)).email == PATIENT_EMAIL

    changed = await _change(client, token, _change_code(mail_spy))
    assert changed.status_code == 200, changed.text
    assert (await _account_row(sessionmaker)).email == _NEW_EMAIL


async def test_a_registration_by_the_clinic_keeps_the_address_out_of_the_shared_budget(pclient):
    client, sessionmaker, seed = pclient

    await _start(client, await _staff(sessionmaker, seed.both))

    keys = await _code_table_keys(sessionmaker)
    assert keys and not [key for key in keys if "@" in key]


async def test_a_failure_while_settling_the_terms_proves_nothing(pclient, monkeypatch):
    """The account, the visit and the Terms are one transaction: never an account left half made."""
    client, sessionmaker, seed = pclient
    visit = (await _open(client, sessionmaker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, visit["patient_ref"])
    accepted = await client.post(
        "/internal/brain-message/terms-acceptance",
        headers=_internal_key(monkeypatch),
        json={"tenant_id": str(seed.both), "external_id": visit["patient_ref"]},
    )
    assert accepted.status_code == 200, accepted.text
    headers = _bearer(visit["pending_token"])
    await client.post("/patient-access/pending/request-otp", headers=headers)
    code = await _peek_code(sessionmaker, None)

    async def _down(*_args):
        raise sa.exc.OperationalError("UPDATE", {"email": PATIENT_EMAIL}, Exception("down"))

    with monkeypatch.context() as broken:
        broken.setattr(patient_access, "_settle_terms", _down)
        refused = await client.post(
            "/patient-access/pending/verify-otp", headers=headers, json={"code": code}
        )
    assert refused.status_code == 503
    assert PATIENT_EMAIL not in refused.text

    async with sessionmaker() as session:
        assert await session.scalar(select(MessagePatientAccount)) is None
        pending = await session.scalar(select(MessagePendingSession))
        assert pending.verified_at is None


def test_the_migration_follows_main_and_only_adds():
    spec = importlib.util.spec_from_file_location("mig_0052", _MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.revision == "0052_pending_email_fingerprint"
    assert module.down_revision == "0051_demo_visits"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE message_pending_sessions (id VARCHAR(36), email TEXT)"))
        conn.execute(sa.text("INSERT INTO message_pending_sessions VALUES ('1', 'a@exemplo.com')"))
        before = {c["name"] for c in sa.inspect(conn).get_columns("message_pending_sessions")}
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            after = {c["name"] for c in sa.inspect(conn).get_columns("message_pending_sessions")}
            assert after - before == {"email_fingerprint"}
            row = conn.execute(
                sa.text("SELECT email, email_fingerprint FROM message_pending_sessions")
            )
            assert row.one() == ("a@exemplo.com", None)
            module.downgrade()
        assert {
            c["name"] for c in sa.inspect(conn).get_columns("message_pending_sessions")
        } == before


@pytest.mark.parametrize("address", ["joao@gmail.com", "novo@exemplo.com"])
def test_an_address_key_never_carries_the_address(address):
    key = patient_access.pending_email.otp_address_key(address)
    assert "@" not in key and address.split("@")[0] not in key


def test_the_address_lives_as_long_as_the_visit():
    # Gone earlier, a booking made after a long pause would be confirmed without the code.
    settings = type(get_settings()).model_fields
    visit_seconds = settings["PATIENT_PENDING_EXPIRE_HOURS"].default * 3600
    assert settings["PATIENT_PENDING_EMAIL_TTL_SECONDS"].default >= visit_seconds


async def test_a_visit_still_resumes_while_the_address_store_is_down(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    visit = (await _open(client, sessionmaker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, visit["patient_ref"])

    async def down(_pending):
        raise pending_email.EmailStoreUnavailable

    monkeypatch.setattr(pending_email, "read", down)
    resumed = await _open(client, sessionmaker, seed.both)
    assert resumed.status_code == 200
    assert resumed.json()["patient_ref"] == visit["patient_ref"]
    assert resumed.json()["email_claimed"] is True
    ask = await client.post(
        "/patient-access/pending/request-otp", headers=_bearer(visit["pending_token"])
    )
    assert ask.status_code == 503
