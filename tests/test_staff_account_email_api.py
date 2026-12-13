"""TASK-121 routes: POST /auth/account/email/request-code and PATCH /auth/account/email.

Only the personal account token reaches them (the person changing their OWN address);
a clinic token is refused. A wrong password answers 400, never 401, because the Portal
treats 401 as "session expired" and would resume and retry.
"""

import pytest
from structlog.testing import capture_logs

from tests.test_rbac import OWNER_A_EMAIL, OWNER_A_PASSWORD, OWNER_B_EMAIL

pytestmark = pytest.mark.usefixtures("staff_accounts_enabled")

SENT = {"detail": "Enviamos um código para esse e-mail."}


async def _login(client, email=OWNER_A_EMAIL, password=OWNER_A_PASSWORD):
    return await client.post("/auth/account/login", json={"email": email, "password": password})


async def _account(client) -> dict:
    result = await _login(client)
    assert result.status_code == 200
    body = result.json()
    return {"Authorization": f"Bearer {body['account_token']}"}


async def _request(client, headers, new_email, password=OWNER_A_PASSWORD):
    return await client.post(
        "/auth/account/email/request-code",
        headers=headers,
        json={"new_email": new_email, "current_password": password},
    )


async def _confirm(client, headers, new_email, code):
    return await client.patch(
        "/auth/account/email", headers=headers, json={"new_email": new_email, "code": code}
    )


async def test_full_change_then_login_with_new_only(client, mail_spy):
    headers = await _account(client)
    asked = await _request(client, headers, "novo@a.com")
    assert asked.status_code == 200
    assert asked.json() == SENT
    assert asked.headers["cache-control"] == "no-store"
    to, _, variables = mail_spy.of("staff_email_change_code")[-1]
    assert to == "novo@a.com"
    code = variables["code"]

    changed = await _confirm(client, headers, "novo@a.com", code)
    assert changed.status_code == 200
    assert changed.json() == {"email": "novo@a.com"}
    assert changed.headers["cache-control"] == "no-store"
    notice_to, _, notice_vars = mail_spy.of("staff_email_changed_notice")[-1]
    assert notice_to == OWNER_A_EMAIL
    assert "novo@a.com" not in str(notice_vars)

    assert (await _login(client, "novo@a.com")).status_code == 200
    assert (await _login(client, OWNER_A_EMAIL)).status_code == 401
    assert (await client.get("/auth/account/memberships", headers=headers)).status_code == 200


async def test_request_same_body_for_free_and_used_address(client):
    headers = await _account(client)
    free = await _request(client, headers, "livre@a.com")
    used = await _request(client, headers, OWNER_B_EMAIL)
    assert free.status_code == used.status_code == 200
    assert free.json() == used.json() == SENT


async def test_wrong_password_is_400_not_401(client, mail_spy):
    headers = await _account(client)
    result = await _request(client, headers, "novo@a.com", password="senha-errada")
    assert result.status_code == 400
    assert result.json()["detail"] == "invalid_password"
    assert mail_spy.of("staff_email_change_code") == []


async def test_in_use_only_on_confirm(client, mail_spy):
    headers = await _account(client)
    assert (await _request(client, headers, OWNER_B_EMAIL)).status_code == 200
    code = mail_spy.of("staff_email_change_code")[-1][2]["code"]
    result = await _confirm(client, headers, OWNER_B_EMAIL, code)
    assert result.status_code == 409
    assert result.json()["detail"] == "email_in_use"
    assert mail_spy.of("staff_email_changed_notice") == []


async def test_clinical_token_is_refused(client):
    body = (await _login(client)).json()
    proof = {"Authorization": f"Bearer {body['account_token']}"}
    selected = await client.post(
        "/auth/account/select",
        headers=proof,
        json={"user_id": body["memberships"][0]["user_id"], "remember": False},
    )
    clinical = {"Authorization": f"Bearer {selected.json()['access_token']}"}
    assert (await _request(client, clinical, "novo@a.com")).status_code == 401
    assert (await _confirm(client, clinical, "novo@a.com", "123456")).status_code == 401


async def test_extra_fields_are_422(client):
    headers = await _account(client)
    result = await client.post(
        "/auth/account/email/request-code",
        headers=headers,
        json={"new_email": "novo@a.com", "current_password": OWNER_A_PASSWORD, "email": "x"},
    )
    assert result.status_code == 422


async def test_logs_carry_no_address_or_code(client, mail_spy):
    headers = await _account(client)
    with capture_logs() as logs:
        await _request(client, headers, "novo@a.com")
        code = mail_spy.of("staff_email_change_code")[-1][2]["code"]
        await _confirm(client, headers, "novo@a.com", code)
    events = {entry.get("event") for entry in logs}
    assert {"staff_account_email_change_requested", "staff_account_email_changed"} <= events
    text = str(logs)
    for secret in ("novo@a.com", OWNER_A_EMAIL, code, OWNER_A_PASSWORD):
        assert secret not in text
