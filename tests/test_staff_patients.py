"""The clinic's patient list and the registration by e-mail + dictated code (TASK-112).

What must never break: one clinic never sees or finishes another's registration, the code opens
nothing but this registration, an address says nothing about itself before its code, and a name
the patient already has is never overwritten by the clinic.
"""

import importlib.util
import pathlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import func, select

from brain_api.config import get_settings
from brain_api.core.security import create_access_token
from brain_api.models import MessagePatient, MessagePatientAccount, Tenant, User
from brain_api.models.patient_access import (
    CONSENT_KIND_CHANNEL_ACCESS,
    MessagePatientSession,
    PatientConsentEvent,
)
from brain_api.models.staff_patient_registration import StaffPatientRegistration
from brain_api.services import mailer
from brain_api.services.portal import staff_patients
from tests.test_patient_access import PATIENT_EMAIL, _login

TEMPLATE = staff_patients.REGISTRATION_EMAIL_TEMPLATE
SEARCH = "/doctor/portal-patients/search"
ROOT = "/doctor/patient-registrations"


async def _staff(sessionmaker, tenant_id, role="secretary") -> dict:
    """A real team member of the clinic and the header their browser sends."""
    user_id = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        session.add(
            User(
                id=user_id,
                tenant_id=tenant_id,
                email=f"{user_id}@equipe.test",
                name="Equipe",
                password_hash="x",
                role=role,
            )
        )
    token = create_access_token(sub=str(user_id), tenant_id=str(tenant_id), role=role)
    return {"Authorization": f"Bearer {token}"}


async def _registered(sessionmaker, tenant_id, email, name) -> uuid.UUID:
    async with sessionmaker() as session, session.begin():
        account = await session.scalar(
            select(MessagePatientAccount).where(MessagePatientAccount.email == email)
        )
        if account is None:
            account = MessagePatientAccount(email=email)
            session.add(account)
            await session.flush()
        patient = MessagePatient(
            tenant_id=tenant_id,
            account_id=account.id,
            email=email,
            name=name,
            name_updated_at=datetime.now(UTC) if name else None,
        )
        session.add(patient)
        await session.flush()
        return patient.id


def _code(mail_spy) -> str:
    return mail_spy.of(TEMPLATE)[-1][2]["code"]


def _wrong(code: str) -> str:
    return "000000" if code != "000000" else "111111"


async def _start(client, headers, email=PATIENT_EMAIL) -> dict:
    resp = await client.post(ROOT, headers=headers, json={"email": email})
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _verify(client, headers, registration_id, code):
    return await client.post(
        f"{ROOT}/{registration_id}/verify", headers=headers, json={"code": code}
    )


async def _pending(client, headers) -> list[dict]:
    return (await client.get(ROOT, headers=headers)).json()["items"]


async def _count(sessionmaker, model) -> int:
    async with sessionmaker() as session:
        return await session.scalar(select(func.count()).select_from(model)) or 0


# --- The whole path ------------------------------------------------------------------------


async def test_a_person_without_an_account_is_registered_with_code_and_name(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)

    started = await _start(client, staff, "  Nova.Pessoa@Exemplo.com ")
    assert (started["status"], started["email_sent"]) == ("code_sent", True)
    registration = started["registration"]
    assert registration["state"] == "awaiting_code"
    assert mail_spy.last[0] == "nova.pessoa@exemplo.com"
    # Nothing exists until the code is proven, and the list survives a page reload.
    assert await _count(sessionmaker, MessagePatientAccount) == 0
    assert [row["id"] for row in await _pending(client, staff)] == [registration["id"]]

    code = _code(mail_spy)
    verified = await _verify(client, staff, registration["id"], f"{code[:3]} {code[3:]}")
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "name_required"
    assert (await _pending(client, staff))[0]["state"] == "awaiting_name"

    named = await client.post(
        f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": "  Nova   Pessoa "}
    )
    patient = named.json()["patient"]
    assert named.json()["status"] == "registered"
    assert (patient["name"], patient["email"]) == ("Nova Pessoa", "nova.pessoa@exemplo.com")
    assert await _pending(client, staff) == []
    found = (await client.post(SEARCH, headers=staff, json={"q": "nova"})).json()
    assert found == {"items": [patient], "truncated": False}
    # The clinic got a patient, not a way into the patient's account.
    assert await _count(sessionmaker, MessagePatientSession) == 0


async def test_an_existing_account_brings_its_own_name_only_after_the_code(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    await _registered(sessionmaker, seed.only_secretaria, PATIENT_EMAIL, "Maria Silva")
    staff = await _staff(sessionmaker, seed.both)

    started = await _start(client, staff)
    unknown = await _start(client, staff, "ninguem@exemplo.com")
    assert "Maria" not in str(started)
    for answer in (started, unknown):
        for volatile in ("id", "email", "created_at", "code_expires_at"):
            answer["registration"].pop(volatile)
    assert started == unknown  # an account elsewhere is invisible

    registration_id = next(
        row["id"] for row in await _pending(client, staff) if row["email"] == PATIENT_EMAIL
    )
    code = next(v["code"] for to, _, v in mail_spy.of(TEMPLATE) if to == PATIENT_EMAIL)
    verified = (await _verify(client, staff, registration_id, code)).json()
    assert verified["status"] == "registered"
    assert verified["patient"]["name"] == "Maria Silva"
    assert PATIENT_EMAIL not in [row["email"] for row in await _pending(client, staff)]
    async with sessionmaker() as session:
        kinds = (
            await session.scalars(
                select(PatientConsentEvent.kind).where(PatientConsentEvent.tenant_id == seed.both)
            )
        ).all()
        assert kinds == [CONSENT_KIND_CHANNEL_ACCESS]
        assert await session.scalar(select(func.count()).select_from(MessagePatientAccount)) == 1


async def test_the_patient_logs_in_later_and_is_the_same_patient(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    await _verify(client, staff, registration["id"], _code(mail_spy))
    named = await client.post(
        f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": "Maria Silva"}
    )
    login = await _login(client, sessionmaker, seed.both)
    assert login.status_code == 200, login.text
    async with sessionmaker() as session:
        rows = (
            await session.scalars(
                select(MessagePatient).where(MessagePatient.tenant_id == seed.both)
            )
        ).all()
    assert [str(row.id) for row in rows] == [named.json()["patient"]["patient_ref"]]


async def test_already_registered_here_needs_no_code(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    ref = await _registered(sessionmaker, seed.both, PATIENT_EMAIL, "Maria Silva")
    staff = await _staff(sessionmaker, seed.both)
    answer = await _start(client, staff, PATIENT_EMAIL.upper())
    assert answer["status"] == "already_registered"
    assert answer["patient"]["patient_ref"] == str(ref)
    assert mail_spy.calls == [] and await _pending(client, staff) == []


async def test_registered_here_without_a_name_only_asks_the_name(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    await _registered(sessionmaker, seed.both, PATIENT_EMAIL, None)
    staff = await _staff(sessionmaker, seed.both)
    answer = await _start(client, staff)
    assert answer["status"] == "name_required" and mail_spy.calls == []
    named = await client.post(
        f"{ROOT}/{answer['registration']['id']}/name", headers=staff, json={"name": "Maria"}
    )
    assert named.json()["patient"]["name"] == "Maria"


async def test_the_patients_own_name_wins_over_the_clinics(pclient):
    client, sessionmaker, seed = pclient
    ref = await _registered(sessionmaker, seed.both, PATIENT_EMAIL, None)
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    async with sessionmaker() as session, session.begin():
        (await session.get(MessagePatient, ref)).name = "Nome Dito Pela Paciente"
    assert await _pending(client, staff) == []  # finished on their own: off the list
    named = await client.post(
        f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": "Outro"}
    )
    assert named.json()["patient"]["name"] == "Nome Dito Pela Paciente"


async def test_a_name_given_at_another_clinic_wins_over_the_clinics(pclient):
    """Nameless here, "Maria Silva" elsewhere: the clinic is not even asked for a name."""
    client, sessionmaker, seed = pclient
    await _registered(sessionmaker, seed.both, PATIENT_EMAIL, None)
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    await _registered(sessionmaker, seed.only_secretaria, PATIENT_EMAIL, "Maria Silva")
    named = await client.post(
        f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": "Mari S."}
    )
    assert named.json()["patient"]["name"] == "Maria Silva"
    async with sessionmaker() as session, session.begin():
        row = await session.get(MessagePatient, uuid.UUID(named.json()["patient"]["patient_ref"]))
        row.name = None
    again = await _start(client, staff)
    assert (again["status"], again["patient"]["name"]) == ("already_registered", "Maria Silva")


async def test_the_clinics_name_never_outranks_one_the_patient_gives(pclient):
    client, sessionmaker, seed = pclient
    ref = await _registered(sessionmaker, seed.both, PATIENT_EMAIL, None)
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    await client.post(f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": "Mari S."})
    async with sessionmaker() as session:
        patient = await session.get(MessagePatient, ref)
        assert (patient.name, patient.name_updated_at) == ("Mari S.", None)


# --- The code ------------------------------------------------------------------------------


async def test_wrong_codes_burn_the_challenge_and_a_resend_replaces_it(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    first = _code(mail_spy)
    for _ in range(get_settings().PATIENT_OTP_MAX_ATTEMPTS):
        refused = await _verify(client, staff, registration["id"], _wrong(first))
        assert (refused.status_code, refused.json()["detail"]) == (400, "invalid_or_expired_code")
    # Burned: even the right one is refused, with the same answer.
    assert (await _verify(client, staff, registration["id"], first)).status_code == 400
    assert (await _pending(client, staff))[0]["state"] == "code_expired"
    assert await _count(sessionmaker, MessagePatientAccount) == 0

    resent = await client.post(f"{ROOT}/{registration['id']}/resend", headers=staff)
    assert resent.json()["registration"]["state"] == "awaiting_code"
    assert resent.json()["registration"]["id"] == registration["id"]
    assert (await _verify(client, staff, registration["id"], _code(mail_spy))).status_code == 200


async def test_an_expired_code_registers_nobody(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    async with sessionmaker() as session, session.begin():
        row = await session.get(StaffPatientRegistration, uuid.UUID(registration["id"]))
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    assert (await _pending(client, staff))[0]["state"] == "code_expired"
    assert (await _verify(client, staff, registration["id"], _code(mail_spy))).status_code == 400
    assert await _count(sessionmaker, MessagePatient) == 0


async def test_the_dictated_code_does_not_open_the_account(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    await _start(client, staff)
    resp = await client.post(
        "/patient-access/verify-otp",
        json={"tenant_id": str(seed.both), "email": PATIENT_EMAIL, "code": _code(mail_spy)},
    )
    assert resp.status_code in (400, 401)
    assert await _count(sessionmaker, MessagePatientSession) == 0


async def test_the_name_cannot_come_before_the_code(pclient):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    resp = await client.post(
        f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": "Maria"}
    )
    assert (resp.status_code, resp.json()["detail"]) == (409, "code_not_verified")
    assert await _count(sessionmaker, MessagePatient) == 0


@pytest.mark.parametrize("name", ["", " ", "a", "123", "a@b.c", "<b>Ana</b>", "x" * 121])
async def test_what_is_not_a_name_is_refused(pclient, name):
    client, sessionmaker, seed = pclient
    await _registered(sessionmaker, seed.both, PATIENT_EMAIL, None)
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    resp = await client.post(
        f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": name}
    )
    assert resp.status_code == 422


# --- Limits and failures -------------------------------------------------------------------


async def test_one_clinic_cannot_flood_one_inbox(pclient, mail_spy, monkeypatch):
    client, sessionmaker, seed = pclient
    monkeypatch.setattr(get_settings(), "STAFF_PATIENT_REGISTRATION_EMAIL_MAX_PER_HOUR", 2)
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    resent = await client.post(f"{ROOT}/{registration['id']}/resend", headers=staff)
    assert resent.status_code == 200
    live = _code(mail_spy)
    refused = await client.post(ROOT, headers=staff, json={"email": PATIENT_EMAIL})
    assert (refused.status_code, refused.json()["detail"]) == (429, "registration_rate_limited")
    assert len(mail_spy.of(TEMPLATE)) == 2
    # The refused attempt did not break the code the patient already holds.
    assert (await _verify(client, staff, registration["id"], live)).status_code == 200


async def test_the_inbox_budget_is_shared_with_the_login_code(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_ISSUE_MAX_PER_HOUR", 1)
    staff = await _staff(sessionmaker, seed.both)
    other = await _staff(sessionmaker, seed.only_secretaria)
    await _start(client, staff)
    refused = await client.post(ROOT, headers=other, json={"email": PATIENT_EMAIL})
    assert refused.status_code == 429


async def test_a_refused_email_is_reported_and_kept_for_a_resend(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    mail_spy.result = False
    assert (await _start(client, staff))["email_sent"] is False
    assert len(await _pending(client, staff)) == 1


async def test_a_clinic_without_the_portal_cannot_register(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.channel_off)
    resp = await client.post(ROOT, headers=staff, json={"email": PATIENT_EMAIL})
    assert (resp.status_code, resp.json()["detail"]) == (409, "portal_channel_off")
    assert mail_spy.calls == []


async def test_old_registrations_leave_the_list_and_are_purged(pclient):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    async with sessionmaker() as session, session.begin():
        row = await session.get(StaffPatientRegistration, uuid.UUID(registration["id"]))
        row.updated_at = datetime.now(UTC) - timedelta(days=8)
    assert await _pending(client, staff) == []
    async with sessionmaker() as session, session.begin():
        await staff_patients.purge_stale_registrations(session)
    assert await _count(sessionmaker, StaffPatientRegistration) == 0


async def test_discarding_is_idempotent_and_keeps_the_patient(pclient):
    client, sessionmaker, seed = pclient
    await _registered(sessionmaker, seed.both, PATIENT_EMAIL, None)
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    for _ in range(2):
        resp = await client.delete(f"{ROOT}/{registration['id']}", headers=staff)
        assert resp.status_code == 204
    assert await _pending(client, staff) == []
    assert await _count(sessionmaker, MessagePatient) == 1


# --- Isolation and access --------------------------------------------------------------------


async def test_another_clinic_can_neither_see_nor_touch_a_registration(pclient, mail_spy):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    intruder = await _staff(sessionmaker, seed.only_secretaria)
    registration = (await _start(client, staff))["registration"]
    path = f"{ROOT}/{registration['id']}"

    assert await _pending(client, intruder) == []
    code = _code(mail_spy)
    assert (await _verify(client, intruder, registration["id"], code)).status_code == 404
    assert (await client.post(f"{path}/resend", headers=intruder)).status_code == 404
    name = await client.post(f"{path}/name", headers=intruder, json={"name": "Maria"})
    assert name.status_code == 404
    assert (await client.delete(path, headers=intruder)).status_code == 204
    # The delete of a stranger removed nothing, and the owner still finishes.
    assert (await _verify(client, staff, registration["id"], code)).status_code == 200


async def test_the_list_has_only_this_clinics_registered_patients(pclient):
    client, sessionmaker, seed = pclient
    jose = await _registered(sessionmaker, seed.both, "jose@exemplo.com", "José Antônio")
    await _registered(sessionmaker, seed.both, "ana@exemplo.com", "Ana Lima")
    await _registered(sessionmaker, seed.only_secretaria, "jose2@exemplo.com", "José Alheio")
    async with sessionmaker() as session, session.begin():
        session.add(MessagePatient(tenant_id=seed.both, name="José Visitante"))
        session.add(MessagePatient(tenant_id=seed.both, email="jose3@exemplo.com"))
    staff = await _staff(sessionmaker, seed.both, role="doctor")

    async def search(q: str, limit: int = 20) -> dict:
        resp = await client.post(SEARCH, headers=staff, json={"q": q, "limit": limit})
        assert resp.status_code == 200, resp.text
        return resp.json()

    assert [p["patient_ref"] for p in (await search("jose ANTONIO"))["items"]] == [str(jose)]
    assert [p["name"] for p in (await search(""))["items"]] == ["Ana Lima", "José Antônio"]
    assert [p["name"] for p in (await search("ana@exemplo"))["items"]] == ["Ana Lima"]
    assert (await search("%"))["items"] == []
    assert (await search("", limit=1))["truncated"] is True


async def test_only_the_clinic_team_enters(pclient):
    anonymous, _, _ = pclient
    for method, path in (
        ("POST", SEARCH),
        ("GET", ROOT),
        ("POST", ROOT),
        ("DELETE", f"{ROOT}/{uuid.uuid4()}"),
    ):
        assert (await anonymous.request(method, path, json={})).status_code == 401, path


async def test_codes_names_and_addresses_stay_out_of_the_logs(pclient, mail_spy, capsys):
    client, sessionmaker, seed = pclient
    staff = await _staff(sessionmaker, seed.both)
    registration = (await _start(client, staff))["registration"]
    await _verify(client, staff, registration["id"], _code(mail_spy))
    await client.post(f"{ROOT}/{registration['id']}/name", headers=staff, json={"name": "Zulmira"})
    logged = capsys.readouterr().out
    assert "staff_patient_named" in logged
    for secret in (_code(mail_spy), PATIENT_EMAIL, "Zulmira"):
        assert secret not in logged


# --- The internal route secretarIA asks -------------------------------------------------------


async def test_secretaria_learns_name_and_email_of_a_registered_patient_only(
    pclient, monkeypatch
):
    client, sessionmaker, seed = pclient
    monkeypatch.setattr(get_settings(), "SECRETARIA_API_KEY", "k" * 32)
    ref = await _registered(sessionmaker, seed.both, PATIENT_EMAIL, "Maria Silva")
    async with sessionmaker() as session, session.begin():
        visit = MessagePatient(tenant_id=seed.both, name="Visita")
        session.add(visit)

    async def ask(tenant_id, external_id, key="k" * 32):
        return await client.post(
            "/internal/brain-message/registered-patient",
            headers={"X-Internal-Api-Key": key},
            json={"tenant_id": str(tenant_id), "external_id": str(external_id)},
        )

    ok = await ask(seed.both, ref)
    assert ok.json() == {"name": "Maria Silva", "email": PATIENT_EMAIL}
    assert (await ask(seed.only_secretaria, ref)).status_code == 404
    assert (await ask(seed.both, visit.id)).status_code == 404
    assert (await ask(seed.both, uuid.uuid4())).status_code == 404
    assert (await ask(seed.both, ref, key="wrong")).status_code == 401


# --- The e-mail and the migration --------------------------------------------------------------


def test_the_email_says_who_asks_and_what_the_code_does():
    subject, body = mailer.render(
        TEMPLATE, {"code": "123456", "clinic_name": "Instituto Gicovate", "ttl_hours": 24}
    )
    assert subject == "Instituto Gicovate quer cadastrar você — Brain"
    for piece in ("123456", "Instituto Gicovate", "24 horas", "não abre a sua conta"):
        assert piece in body


async def test_the_clinic_cleanup_erases_its_registrations(pclient):
    from brain_api.services.tenant_patient_cleanup import _brain_scope

    client, sessionmaker, seed = pclient
    await _start(client, await _staff(sessionmaker, seed.both))
    async with sessionmaker() as session:
        _, _, mine = await _brain_scope(session, seed.both)
        _, _, theirs = await _brain_scope(session, seed.only_secretaria)
        assert await session.get(Tenant, seed.both) is not None
    assert mine["staff_patient_registrations"] == 1
    assert theirs["staff_patient_registrations"] == 0


def test_the_migration_builds_the_table_the_model_maps():
    path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "migrations"
        / "versions"
        / "0043_staff_patient_registrations.py"
    )
    spec = importlib.util.spec_from_file_location("mig_0043", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert len(module.revision) <= 32  # alembic_version.version_num is VARCHAR(32)

    engine = sa.create_engine("sqlite://")
    with engine.begin() as conn:
        for table in ("tenants", "message_patients"):
            conn.execute(sa.text(f"CREATE TABLE {table} (id CHAR(32) PRIMARY KEY)"))
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
            built = {
                c["name"]: c["nullable"]
                for c in sa.inspect(conn).get_columns("staff_patient_registrations")
            }
            model = StaffPatientRegistration.__table__
            assert built == {c.name: bool(c.nullable) for c in model.columns}
            unique = sa.inspect(conn).get_unique_constraints("staff_patient_registrations")
            assert [u["column_names"] for u in unique] == [["tenant_id", "email"]]
            module.downgrade()
            assert "staff_patient_registrations" not in sa.inspect(conn).get_table_names()
