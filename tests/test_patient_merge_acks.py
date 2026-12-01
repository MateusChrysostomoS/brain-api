"""TASK-107 B3 (H-12, M-15): every merge request is ACKNOWLEDGED, and re-sent until it is.

- **H-12.** `/pending/complete` revokes the visit BEFORE its merge request goes out. If that
  request is lost, the visit is gone for the browser and nothing asked again. Now both requests
  record secretarIA's 202 (`merge_early_acked_at`, `merge_switched_acked_at`), the complete's
  gets the same 3 tries as the early one, and the hourly pass re-sends whichever has no ack —
  the LEGACY body for a visit the complete turned into a login (`completed_at`), the early body
  for one still waiting.
- **M-15.** A visit that was accepted leaves the selection, so the bounded batch advances
  instead of re-reading the same oldest rows while newer ones expire untouched.
- `revoked_at` alone does NOT mean "switched": a logout revokes a verified, unexchanged visit
  too. Only `completed_at` (stamped by the complete's own claim) does.
"""

from datetime import UTC, datetime, timedelta
from uuid import UUID

import httpx
import pytest
from sqlalchemy import select

from brain_api.models.patient_access import MessagePendingSession
from brain_api.services import message_switchboard
from brain_api.services.portal import visit_merge_reconcile
from brain_api.services.portal.visit_merge_reconcile import reconcile_merge_requests
from tests.test_patient_merge_state import (
    _MERGE,
    _mesh,
    _only,
    _Reply,
    _verified_row,
    _verified_visit,
)

# Everything the reconciliation looks at is at least this old.
_LATER = timedelta(minutes=10)


@pytest.fixture(autouse=True)
def _no_wait_between_merge_attempts(monkeypatch):
    monkeypatch.setattr(message_switchboard, "_MERGE_RETRY_DELAYS", (0.0, 0.0, 0.0))


async def _row(sessionmaker, visit_ref) -> MessagePendingSession:
    async with sessionmaker() as session:
        return await session.scalar(
            select(MessagePendingSession).where(MessagePendingSession.patient_id == UUID(visit_ref))
        )


async def _pass(sessionmaker, **kw) -> int:
    return await reconcile_merge_requests(sessionmaker, now=datetime.now(UTC) + _LATER, **kw)


# --- 1) The sender stamps the ack ----------------------------------------------------------


async def test_the_verification_records_the_early_ack(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch)
    handle, _, _ = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    row = await _row(sessionmaker, handle)
    assert row.merge_early_acked_at is not None
    assert row.merge_switched_acked_at is None and row.completed_at is None


async def test_a_retry_that_finally_gets_202_records_the_ack(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch, merge=[_Reply(500, None), _Reply(202, {"status": "queued"})])
    handle, _, _ = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    assert (await _row(sessionmaker, handle)).merge_early_acked_at is not None


@pytest.mark.parametrize("answer", [_Reply(500, None), _Reply(422, None), httpx.ConnectError("x")])
async def test_a_request_that_was_not_accepted_records_no_ack(pclient, monkeypatch, answer):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch, merge=answer)
    handle, _, _ = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    assert (await _row(sessionmaker, handle)).merge_early_acked_at is None


async def test_the_complete_stamps_completed_at_and_records_the_switched_ack(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch)
    handle, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    done = await client.post("/patient-access/pending/complete", headers=headers)
    assert done.status_code == 200
    row = await _row(sessionmaker, handle)
    assert row.revoked_at is not None and row.completed_at is not None
    assert row.merge_switched_acked_at is not None


async def test_the_complete_request_has_the_same_three_tries(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    # verification 202, then the complete's: 500, 500, 202.
    calls = _mesh(
        monkeypatch,
        merge=[_Reply(202, {"s": 1}), _Reply(500, None), _Reply(500, None), _Reply(202, {"s": 1})],
    )
    handle, twin_ref, headers = await _verified_visit(
        client, sessionmaker, seed, monkeypatch, twin=True
    )
    done = await client.post("/patient-access/pending/complete", headers=headers)
    assert done.status_code == 200
    merges = _only(calls, _MERGE)
    assert len(merges) == 4  # 1 early + 3 for the complete
    legacy = {
        "tenant_id": str(seed.both),
        "visit_external_id": handle,
        "into_external_id": twin_ref,
    }
    assert [m["json"] for m in merges[1:]] == [legacy] * 3
    assert (await _row(sessionmaker, handle)).merge_switched_acked_at is not None


async def test_the_complete_request_is_not_retried_when_secretaria_refuses_the_route(
    pclient, monkeypatch
):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, merge=[_Reply(202, {"s": 1}), _Reply(405, None)])
    handle, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    assert (
        await client.post("/patient-access/pending/complete", headers=headers)
    ).status_code == 200
    assert len(_only(calls, _MERGE)) == 2
    assert (await _row(sessionmaker, handle)).merge_switched_acked_at is None


async def test_a_failing_ack_write_never_breaks_the_response(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch)

    async def _boom(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(visit_merge_reconcile, "_stamp", _boom)
    _, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    assert (
        await client.post("/patient-access/pending/complete", headers=headers)
    ).status_code == 200


# --- 2) H-12: the lost complete request is re-sent, with the LEGACY body -------------------


async def test_a_lost_complete_request_is_resent_by_the_reconciliation(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    # early 202; the complete's three tries all 500; then the reconciliation's 202.
    calls = _mesh(
        monkeypatch,
        merge=[_Reply(202, {"s": 1})] + [_Reply(500, None)] * 3 + [_Reply(202, {"s": 1})],
    )
    handle, twin_ref, headers = await _verified_visit(
        client, sessionmaker, seed, monkeypatch, twin=True
    )
    assert (
        await client.post("/patient-access/pending/complete", headers=headers)
    ).status_code == 200
    assert (await _row(sessionmaker, handle)).merge_switched_acked_at is None
    before = len(_only(calls, _MERGE))

    assert await _pass(sessionmaker) == 1

    resent = _only(calls, _MERGE)[before:]
    assert [m["json"] for m in resent] == [
        {
            "tenant_id": str(seed.both),
            "visit_external_id": handle,
            "into_external_id": twin_ref,
        }
    ], "the legacy body: no browser_completed key"
    assert (await _row(sessionmaker, handle)).merge_switched_acked_at is not None
    # Accepted: the next pass has nothing to do.
    assert await _pass(sessionmaker) == 0
    assert len(_only(calls, _MERGE)) == before + 1


async def test_a_switched_visit_is_found_even_after_it_expired(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    ref, into = await _verified_row(
        sessionmaker,
        seed.both,
        completed=True,
        verified_ago=timedelta(hours=30),
        expires_in=timedelta(hours=-6),
    )
    assert await _pass(sessionmaker) == 1
    assert _only(calls, _MERGE)[0]["json"] == {
        "tenant_id": str(seed.both),
        "visit_external_id": ref,
        "into_external_id": into,
    }


async def test_a_visit_verified_more_than_48_hours_ago_is_let_go(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    await _verified_row(
        sessionmaker,
        seed.both,
        completed=True,
        verified_ago=timedelta(hours=49),
        expires_in=timedelta(hours=-20),
    )
    assert await _pass(sessionmaker) == 0
    assert _only(calls, _MERGE) == []


async def test_a_logged_out_visit_never_gets_a_switched_request(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    await _verified_row(sessionmaker, seed.both, revoked=True)
    assert await _pass(sessionmaker) == 0
    assert _only(calls, _MERGE) == []


async def test_a_real_logout_of_a_verified_unexchanged_visit_is_not_switched(pclient, monkeypatch):
    """Through the routes: the logout revokes the visit but `completed_at` stays empty."""
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    handle, _, _ = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    async with sessionmaker() as session:
        row = await session.scalar(
            select(MessagePendingSession).where(MessagePendingSession.patient_id == UUID(handle))
        )
        row.revoked_at = datetime.now(UTC)  # what `revoke_account_sessions` does to it
        await session.commit()
    before = len(_only(calls, _MERGE))
    assert await _pass(sessionmaker) == 0
    assert len(_only(calls, _MERGE)) == before


# --- 3) The accepted ones leave the selection (M-15) ---------------------------------------


async def test_a_visit_already_accepted_is_not_sent_again(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    await _verified_row(sessionmaker, seed.both, early_acked=True)
    await _verified_row(sessionmaker, seed.both, completed=True, switched_acked=True)
    assert await _pass(sessionmaker) == 0
    assert _only(calls, _MERGE) == []


async def test_each_kind_of_visit_gets_its_own_body_in_one_pass(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    waiting = await _verified_row(sessionmaker, seed.both)
    switched = await _verified_row(sessionmaker, seed.both, completed=True)
    # An early ack on a visit that was later switched does not stand in for the switched one.
    both = await _verified_row(sessionmaker, seed.both, completed=True, early_acked=True)
    assert await _pass(sessionmaker) == 3
    bodies = {m["json"]["visit_external_id"]: m["json"] for m in _only(calls, _MERGE)}
    assert bodies[waiting[0]]["browser_completed"] is False
    assert "browser_completed" not in bodies[switched[0]]
    assert "browser_completed" not in bodies[both[0]]


async def test_one_pass_walks_every_candidate_page_by_page(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    monkeypatch.setattr(visit_merge_reconcile, "_PAGE_SIZE", 2)
    refs = [
        (await _verified_row(sessionmaker, seed.both, verified_ago=timedelta(hours=h)))[0]
        for h in (5, 4, 3, 2, 1)
    ]
    assert [await _pass(sessionmaker) for _ in range(2)] == [5, 0]
    sent = [m["json"]["visit_external_id"] for m in _only(calls, _MERGE)]
    assert sent == refs  # oldest first, each exactly once


async def test_a_pass_has_a_safety_cap_and_the_next_one_goes_on(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    monkeypatch.setattr(visit_merge_reconcile, "_PAGE_SIZE", 2)
    monkeypatch.setattr(visit_merge_reconcile, "_MAX_PER_PASS", 4)
    refs = [
        (await _verified_row(sessionmaker, seed.both, verified_ago=timedelta(hours=h)))[0]
        for h in (6, 5, 4, 3, 2)
    ]
    assert [await _pass(sessionmaker) for _ in range(3)] == [4, 1, 0]
    assert [m["json"]["visit_external_id"] for m in _only(calls, _MERGE)] == refs


async def test_a_refusing_secretaria_does_not_stall_the_pass(pclient, monkeypatch):
    """404/405/422 say nothing about the NEXT visit: keep going (and stamp nothing)."""
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, merge=_Reply(422, None))
    refs = [(await _verified_row(sessionmaker, seed.both))[0] for _ in range(5)]
    assert await _pass(sessionmaker) == 0
    assert len(_only(calls, _MERGE)) == 5
    for ref in refs:
        assert (await _row(sessionmaker, ref)).merge_early_acked_at is None


async def test_reconciliation_records_the_ack_of_what_it_sent(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch)
    waiting = await _verified_row(sessionmaker, seed.both)
    switched = await _verified_row(sessionmaker, seed.both, completed=True)
    assert await _pass(sessionmaker) == 2
    assert (await _row(sessionmaker, waiting[0])).merge_early_acked_at is not None
    assert (await _row(sessionmaker, waiting[0])).merge_switched_acked_at is None
    assert (await _row(sessionmaker, switched[0])).merge_switched_acked_at is not None
    assert (await _row(sessionmaker, switched[0])).merge_early_acked_at is None


# --- 4) M-21: a few visits that always fail do not hold the others back --------------------


async def test_visits_that_always_fail_do_not_hold_the_healthy_ones_back(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    monkeypatch.setattr(visit_merge_reconcile, "_PAGE_SIZE", 2)
    stuck = [
        (await _verified_row(sessionmaker, seed.both, verified_ago=timedelta(hours=h)))[0]
        for h in (9, 8, 7)
    ]
    healthy = [
        (await _verified_row(sessionmaker, seed.both, verified_ago=timedelta(hours=h)))[0]
        for h in (6, 5, 4, 3)
    ]
    calls = _mesh(
        monkeypatch,
        merge=lambda body: (
            _Reply(500, None)
            if body["visit_external_id"] in stuck
            else _Reply(202, {"status": "queued"})
        ),
    )

    assert await _pass(sessionmaker) == 4  # every healthy one, in the FIRST pass
    for ref in healthy:
        assert (await _row(sessionmaker, ref)).merge_early_acked_at is not None
    for ref in stuck:
        assert (await _row(sessionmaker, ref)).merge_early_acked_at is None

    # And in every pass after: the stuck ones get ONE try each, the healthy are not re-sent.
    before = len(_only(calls, _MERGE))
    assert await _pass(sessionmaker) == 0
    again = [m["json"]["visit_external_id"] for m in _only(calls, _MERGE)[before:]]
    assert again == stuck


async def test_each_candidate_gets_one_try_per_pass_not_three(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, merge=_Reply(500, None))
    for _ in range(3):
        await _verified_row(sessionmaker, seed.both)
    assert await _pass(sessionmaker) == 0
    assert len(_only(calls, _MERGE)) == 3


async def test_a_pass_stops_after_ten_failures_in_a_row(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch, merge=_Reply(503, None))
    for _ in range(14):
        await _verified_row(sessionmaker, seed.both)
    assert await _pass(sessionmaker) == 0
    assert len(_only(calls, _MERGE)) == 10


async def test_a_success_resets_the_run_of_failures(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    monkeypatch.setattr(visit_merge_reconcile, "_PAGE_SIZE", 5)
    refs = [
        (await _verified_row(sessionmaker, seed.both, verified_ago=timedelta(minutes=600 - i)))[0]
        for i in range(19)
    ]
    calls = _mesh(
        monkeypatch,
        merge=lambda body: (
            _Reply(202, {"status": "queued"})
            if body["visit_external_id"] == refs[9]
            else _Reply(500, None)
        ),
    )
    # 9 failures, 1 success, 9 failures: never 10 in a row, so all 19 are tried.
    assert await _pass(sessionmaker) == 1
    assert len(_only(calls, _MERGE)) == 19


async def test_an_unset_mesh_ends_the_pass_at_once(pclient, monkeypatch):
    from brain_api.config import get_settings

    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    for _ in range(3):
        await _verified_row(sessionmaker, seed.both)
    monkeypatch.setattr(get_settings(), "SECRETARIA_API_KEY", "")
    assert await _pass(sessionmaker) == 0
    assert _only(calls, _MERGE) == []


# --- 5) M-22: the old public route has no merge, as in production ---------------------------


async def test_the_public_verify_otp_route_is_never_a_switched_visit(pclient, monkeypatch):
    from brain_api.services import secretaria_provisioning
    from tests.test_patient_access import PATIENT_EMAIL, _seed_identity
    from tests.test_patient_pending_session import _claim, _open, _prove

    async def queued(to, template, variables):
        return True

    monkeypatch.setattr(secretaria_provisioning, "send_notification_email", queued)
    client, sessionmaker, seed = pclient
    calls = _mesh(monkeypatch)
    await _seed_identity(sessionmaker, seed.both, PATIENT_EMAIL)  # the twin
    opened = (await _open(client, sessionmaker, seed.both)).json()
    handle = opened["patient_ref"]
    await _claim(client, monkeypatch, seed.both, handle)

    done = await _prove(client, sessionmaker, opened["pending_token"])
    assert done.status_code == 200, done.text

    row = await _row(sessionmaker, handle)
    assert row.superseded_by is not None and row.revoked_at is not None
    assert row.completed_at is None, "only POST /pending/complete asks for the merge"
    assert await _pass(sessionmaker) == 0
    assert _only(calls, _MERGE) == []


async def test_the_complete_route_still_stamps_completed_at(pclient, monkeypatch):
    client, sessionmaker, seed = pclient
    _mesh(monkeypatch)
    handle, _, headers = await _verified_visit(client, sessionmaker, seed, monkeypatch, twin=True)
    assert (
        await client.post("/patient-access/pending/complete", headers=headers)
    ).status_code == 200
    assert (await _row(sessionmaker, handle)).completed_at is not None
