"""One acceptance of the Terms per Portal ACCOUNT, asked only of who never gave it (TASK-112).

The published Terms (3.1) say the "Concordo" given once counts at every clinic of the same
account. What must never break: an account nobody accepted for (the clinic registered it, or the
patient only logged in) is never reported as accepted; one acceptance, at any clinic, settles it
everywhere; and accounts that existed before this rule are not asked again.
"""

import importlib.util
import pathlib
import uuid

import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import select

from brain_api.models import MessagePatientAccount
from brain_api.models.patient_access import CONSENT_KIND_TERMS_ACCEPTED, PatientConsentEvent
from brain_api.services import message_switchboard
from brain_api.services.portal import staff_patients
from tests.test_patient_access import PATIENT_EMAIL, _configure_mesh, _login, _spy_transport
from tests.test_patient_pending_session import _claim, _identity_call, _open, _prove
from tests.test_staff_patients import ROOT, _code, _registered, _staff, _start, _verify

REGISTER_PATH = "/internal/brain-message/registered-patients"


async def _register(client, mail_spy, staff, email=PATIENT_EMAIL, name="Pessoa Sintética") -> str:
    """The whole "Nova consulta" registration; returns the patient's handle."""
    registration = (await _start(client, staff, email))["registration"]
    done = await _verify(client, staff, registration["id"], _code(mail_spy))
    if done.json()["status"] == "name_required":
        done = await client.post(
            f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": name}
        )
    assert done.json()["status"] == "registered", done.text
    return done.json()["patient"]["patient_ref"]


async def _identity(client, monkeypatch, tenant_id, ref) -> dict:
    resp = await _identity_call(client, monkeypatch, "pending-identity", tenant_id, ref)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _accept(client, monkeypatch, tenant_id, ref):
    return await _identity_call(client, monkeypatch, "terms-acceptance", tenant_id, ref)


async def _acceptances(sessionmaker, ref) -> int:
    async with sessionmaker() as session:
        rows = await session.scalars(
            select(PatientConsentEvent).where(
                PatientConsentEvent.subject_ref == str(ref),
                PatientConsentEvent.kind == CONSENT_KIND_TERMS_ACCEPTED,
            )
        )
        return len(rows.all())


# --- Who owes the terms ---------------------------------------------------------------------


async def test_a_patient_registered_by_the_clinic_still_owes_the_terms(
    pclient, mail_spy, monkeypatch
):
    client, sessionmaker, seed = pclient
    ref = await _register(client, mail_spy, await _staff(sessionmaker, seed.both))

    assert await _identity(client, monkeypatch, seed.both, ref) == {
        "status": "verified",
        "terms_pending": True,
    }


async def test_one_acceptance_settles_every_clinic_of_the_account(pclient, mail_spy, monkeypatch):
    client, sessionmaker, seed = pclient
    here = await _register(client, mail_spy, await _staff(sessionmaker, seed.both))
    there = await _register(client, mail_spy, await _staff(sessionmaker, seed.only_secretaria))
    assert (await _identity(client, monkeypatch, seed.only_secretaria, there))["terms_pending"]

    for _ in range(2):  # a second tap on the old button records nothing new
        resp = await _accept(client, monkeypatch, seed.both, here)
        assert (resp.status_code, resp.json()) == (200, {"status": "recorded"})

    for tenant_id, ref in ((seed.both, here), (seed.only_secretaria, there)):
        assert (await _identity(client, monkeypatch, tenant_id, ref))["terms_pending"] is False
    assert await _acceptances(sessionmaker, here) == 1
    assert await _acceptances(sessionmaker, there) == 0


async def test_logging_in_is_not_an_acceptance(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    body = (await _login(client, sessionmaker, seed.both)).json()

    state = await _identity(client, monkeypatch, seed.both, body["patient_ref"])
    assert state == {"status": "verified", "terms_pending": True}


async def test_an_account_from_before_this_rule_is_not_asked_again(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    ref = await _registered(sessionmaker, seed.both, PATIENT_EMAIL, "Pessoa Antiga")

    assert (await _identity(client, monkeypatch, seed.both, ref))["terms_pending"] is False


async def test_what_the_visitor_accepted_before_the_code_counts_for_the_new_account(
    pclient, monkeypatch
):
    client, sessionmaker, seed = pclient
    visit = (await _open(client, sessionmaker, seed.both)).json()
    ref = visit["patient_ref"]
    await _claim(client, monkeypatch, seed.both, ref)
    assert (await _accept(client, monkeypatch, seed.both, ref)).status_code == 200

    assert (await _prove(client, sessionmaker, visit["pending_token"])).status_code == 200
    assert await _identity(client, monkeypatch, seed.both, ref) == {
        "status": "verified",
        "terms_pending": False,
    }


async def test_a_visit_that_joined_a_registered_patient_reads_and_settles_that_account(
    pclient, mail_spy, monkeypatch
):
    """The patient the clinic registered opens the link logged out and proves the e-mail in the
    chat: the visit's handle is not the registered one, but the person (and the terms) are."""
    client, sessionmaker, seed = pclient
    registered = await _register(client, mail_spy, await _staff(sessionmaker, seed.both))
    ref = (await _open(client, sessionmaker, seed.both)).json()["patient_ref"]
    assert ref != registered
    await _claim(client, monkeypatch, seed.both, ref)
    sent = await _identity_call(client, monkeypatch, "pending-otp/request", seed.both, ref)
    assert sent.status_code == 200, sent.text
    code = mail_spy.of("patient_access_otp")[-1][2]["code"]
    proven = await _identity_call(
        client, monkeypatch, "pending-otp/verify", seed.both, ref, code=code
    )
    assert proven.status_code == 200, proven.text

    assert await _identity(client, monkeypatch, seed.both, ref) == {
        "status": "verified",
        "terms_pending": True,
    }
    assert (await _accept(client, monkeypatch, seed.both, ref)).status_code == 200
    state = await _identity(client, monkeypatch, seed.both, registered)
    assert state["terms_pending"] is False


async def test_another_clinics_handle_or_an_unknown_one_accepts_nothing(
    pclient, mail_spy, monkeypatch
):
    client, sessionmaker, seed = pclient
    ref = await _register(client, mail_spy, await _staff(sessionmaker, seed.both))

    for tenant_id, handle in ((seed.only_secretaria, ref), (seed.both, uuid.uuid4())):
        assert (await _accept(client, monkeypatch, tenant_id, handle)).status_code == 404
    assert (await _identity(client, monkeypatch, seed.both, ref))["terms_pending"] is True
    assert await _acceptances(sessionmaker, ref) == 0


async def test_the_acceptance_route_needs_the_internal_key(pclient):
    client, _, seed = pclient
    body = {"tenant_id": str(seed.both), "external_id": str(uuid.uuid4())}
    resp = await client.post("/internal/brain-message/terms-acceptance", json=body)
    assert resp.status_code in (401, 403)


# --- The clinic's Chat shows who was registered ---------------------------------------------


async def test_a_finished_registration_puts_the_patient_in_the_clinics_chat(
    pclient, mail_spy, monkeypatch
):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, payload={"status": "ready"})

    ref = await _register(client, mail_spy, staff)

    sent = [call for call in calls if call["url"].endswith(REGISTER_PATH)]
    assert [call["json"] for call in sent] == [
        {
            "tenant_id": str(seed.both),
            "external_id": ref,
            "name": "Pessoa Sintética",
            "email": PATIENT_EMAIL,
        }
    ]
    assert sent[0]["headers"]["X-Internal-Api-Key"] == "secretaria-key-AAA"


async def test_finding_someone_already_registered_puts_them_in_the_chat_too(pclient, monkeypatch):
    """It also repairs a registration whose first call did not get through."""
    client, sessionmaker, seed = pclient
    ref = await _registered(sessionmaker, seed.both, PATIENT_EMAIL, "Pessoa Antiga")
    _configure_mesh(monkeypatch)
    calls = _spy_transport(monkeypatch, payload={"status": "ready"})

    body = await _start(client, await _staff(sessionmaker, seed.both))

    assert body["status"] == "already_registered"
    sent = [c["json"]["external_id"] for c in calls if c["url"].endswith(REGISTER_PATH)]
    assert sent == [str(ref)]


async def test_a_secretaria_that_fails_never_fails_the_registration(pclient, mail_spy, monkeypatch):
    client, sessionmaker, seed = pclient
    _configure_mesh(monkeypatch)
    _spy_transport(monkeypatch, status_code=500, payload={})

    ref = await _register(client, mail_spy, await _staff(sessionmaker, seed.both))

    async with sessionmaker() as session:
        assert await staff_patients.find_registered(session, seed.both, uuid.UUID(ref)) is not None


async def test_announcing_a_patient_never_raises(monkeypatch):
    def _broken(_product):
        raise RuntimeError("must not reach the server's background-task log")

    monkeypatch.setattr(message_switchboard, "_upstream", _broken)
    await message_switchboard.announce_registered_patient(
        tenant_id=uuid.uuid4(), patient_ref=str(uuid.uuid4()), name="X", email="x@exemplo.com"
    )


# --- The column -----------------------------------------------------------------------------


def test_the_migration_leaves_every_existing_account_as_accepted():
    path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0044_account_terms_pending.py"
    )
    spec = importlib.util.spec_from_file_location("mig_0044", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.down_revision == "0043_staff_patient_registrations"
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(sa.text("CREATE TABLE message_patient_accounts (id CHAR(32) PRIMARY KEY)"))
        conn.execute(sa.text("INSERT INTO message_patient_accounts (id) VALUES ('a')"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            # What the previous brain-api inserts while the new one is rolling out.
            conn.execute(sa.text("INSERT INTO message_patient_accounts (id) VALUES ('b')"))
            rows = conn.execute(
                sa.text("SELECT terms_pending FROM message_patient_accounts ORDER BY id")
            ).scalars()
            assert [bool(v) for v in rows] == [False, False]
            module.downgrade()
            columns = sa.inspect(conn).get_columns("message_patient_accounts")
            assert [c["name"] for c in columns] == ["id"]
    assert MessagePatientAccount.__table__.c.terms_pending.nullable is False
