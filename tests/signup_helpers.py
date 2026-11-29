"""Helpers for tests going through the local signup e-mail challenge."""

from brain_api.services import mailer


async def signup_email_code(client, email: str) -> str:
    response = await client.post("/public/signup-email-code", json={"email": email})
    assert response.status_code == 202
    return mailer.send_email.of("signup_email_code")[-1][2]["code"]


async def verified_signup(client, body: dict):
    code = await signup_email_code(client, body["email"])
    return await client.post("/public/signup-intents", json={**body, "email_code": code})
