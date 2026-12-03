import json
from datetime import UTC, datetime
from time import monotonic

from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import select, update

from brain_api.config import get_settings
from brain_api.models.patient_access import (
    MessagePatientAccount,
    MessagePatientOtpBudget,
    MessagePatientScopedOtp,
    MessagePendingSession,
)
from brain_api.services.portal import pending_email
from tests.test_patient_access import PATIENT_EMAIL, _bearer, _peek_code
from tests.test_patient_pending_session import _claim, _internal_key, _open


async def test_an_unverified_visitor_address_is_not_stored_in_sql(
    pclient, monkeypatch, mail_spy, pending_email_redis
):
    client, maker, seed = pclient
    visit = (await _open(client, maker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, visit["patient_ref"])
    headers = _bearer(visit["pending_token"])
    result = await client.post("/patient-access/pending/request-otp", headers=headers)
    assert result.status_code == 200
    assert mail_spy.of("patient_access_otp")[-1][0] == PATIENT_EMAIL

    async with maker() as session:
        pending = await session.scalar(select(MessagePendingSession))
        assert pending.email is None
        assert pending.email_fingerprint == pending_email.fingerprint(PATIENT_EMAIL)
        for model in (MessagePatientOtpBudget, MessagePatientScopedOtp):
            stored = await session.scalar(select(model.email))
            assert stored and "@" not in stored
        assert await session.scalar(select(MessagePatientAccount)) is None
    ((key, (ciphertext, expires)),) = pending_email_redis.values.items()
    assert PATIENT_EMAIL not in key
    assert PATIENT_EMAIL.encode() not in ciphertext
    assert 0 < expires - monotonic() <= get_settings().PATIENT_PENDING_EMAIL_TTL_SECONDS

    code = await _peek_code(maker, None)
    result = await client.post(
        "/patient-access/pending/verify-otp", headers=headers, json={"code": code}
    )
    assert result.status_code == 200
    assert not pending_email_redis.values
    async with maker() as session:
        assert await session.scalar(select(MessagePatientAccount.email)) == PATIENT_EMAIL


async def test_presentation_route_is_authenticated_scoped_sealed_and_non_cacheable(
    pclient, monkeypatch, pending_email_redis
):
    client, maker, seed = pclient
    visit = (await _open(client, maker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, visit["patient_ref"])
    key = Fernet.generate_key()
    monkeypatch.setattr(get_settings(), "PORTAL_OTP_PRESENTATION_KEY", SecretStr(key.decode()))
    path = "/internal/brain-message/pending-otp/address"
    params = {"tenant_id": str(seed.both), "external_id": visit["patient_ref"]}
    assert (await client.get(path, params=params)).status_code == 401
    headers = _internal_key(monkeypatch)
    result = await client.get(path, headers=headers, params=params)
    assert result.status_code == 200
    assert result.headers["Cache-Control"] == "private, no-store"
    assert PATIENT_EMAIL not in result.text
    envelope = json.loads(Fernet(key).decrypt(result.json()["email_encrypted"], ttl=60))
    assert envelope == {**params, "email": PATIENT_EMAIL}

    wrong_clinic = await client.get(
        path, headers=headers, params={**params, "tenant_id": str(seed.only_secretaria)}
    )
    assert wrong_clinic.json() == {"email_encrypted": None}
    pending_email_redis.values.clear()
    expired = await client.get(path, headers=headers, params=params)
    assert expired.json() == wrong_clinic.json()
    progress = await client.get(
        "/patient-access/pending/status", headers=_bearer(visit["pending_token"])
    )
    assert progress.json()["state"] == "pending_unclaimed"


async def test_old_send_budget_continues_to_cap_new_scoped_requests(pclient, monkeypatch, mail_spy):
    client, maker, seed = pclient
    visit = (await _open(client, maker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, visit["patient_ref"])
    monkeypatch.setattr(get_settings(), "PATIENT_OTP_ISSUE_MAX_PER_HOUR", 1)
    now = datetime.now(UTC)
    async with maker() as session:
        session.add(
            MessagePatientOtpBudget(
                email=PATIENT_EMAIL,
                minute_started_at=now,
                minute_count=1,
                hour_started_at=now,
                hour_count=1,
                day_started_at=now,
                day_count=1,
            )
        )
        await session.commit()
    response = await client.post(
        "/patient-access/pending/request-otp", headers=_bearer(visit["pending_token"])
    )
    assert response.status_code == 200
    assert not mail_spy.calls


async def test_predeployment_visit_and_scoped_code_still_verify(
    pclient, monkeypatch, pending_email_redis
):
    client, maker, seed = pclient
    visit = (await _open(client, maker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, visit["patient_ref"])
    headers = _bearer(visit["pending_token"])
    requested = await client.post("/patient-access/pending/request-otp", headers=headers)
    assert requested.status_code == 200
    code = await _peek_code(maker, None)
    async with maker() as session:
        await session.execute(
            update(MessagePendingSession).values(email=PATIENT_EMAIL, email_fingerprint=None)
        )
        await session.execute(update(MessagePatientScopedOtp).values(email=PATIENT_EMAIL))
        await session.commit()
    pending_email_redis.values.clear()
    verified = await client.post(
        "/patient-access/pending/verify-otp", headers=headers, json={"code": code}
    )
    assert verified.status_code == 200
