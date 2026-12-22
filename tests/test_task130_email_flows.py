"""TASK-130: the code flow after the help and the pause.

* the acceptance of the Terms (TASK-112) is settled in the SAME transaction that proves the code;
* the address a visitor typed stays on the visit, proven or not (owner, 2026-12-22).
"""

from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy import select

from brain_api.models.patient_access import MessagePatientAccount, MessagePendingSession
from brain_api.services.portal import patient_access
from tests.test_patient_access import PATIENT_EMAIL, _bearer, _peek_code
from tests.test_patient_pending_session import _claim, _internal_key, _open


async def test_an_unproven_address_is_kept_after_the_visit_expires(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    visit = (await _open(client, sessionmaker, seed.both)).json()
    await _claim(client, monkeypatch, seed.both, visit["patient_ref"])
    ask = await client.post(
        "/patient-access/pending/request-otp", headers=_bearer(visit["pending_token"])
    )
    assert ask.status_code == 200
    async with sessionmaker() as session:
        gone = datetime.now(UTC) - timedelta(days=2)
        await session.execute(sa.update(MessagePendingSession).values(expires_at=gone))
        await session.commit()
        pending = await session.scalar(select(MessagePendingSession))
        assert pending.verified_at is None
        assert pending.email == PATIENT_EMAIL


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
