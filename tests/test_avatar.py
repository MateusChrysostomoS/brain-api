"""TASK-091 T5 — user avatar stored in the database behind `AvatarStore`.

Type is decided by the BYTES (magic numbers), never by filename/Content-Type; size cap is
200 KB; only the caller's own avatar is reachable (`/auth/me/avatar`); GET needs login.
"""

import logging

from tests.test_rbac import (
    OWNER_A_EMAIL,
    OWNER_A_PASSWORD,
    OWNER_B_EMAIL,
    OWNER_B_PASSWORD,
    _bearer,
    _token,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 64
MAX = 200 * 1024


async def _login(client, email, password):
    return _bearer(await _token(client, email, password))


async def _put(client, headers, body, ctype="application/octet-stream"):
    return await client.put(
        "/auth/me/avatar", content=body, headers={**headers, "Content-Type": ctype}
    )


async def test_upload_valid_types_and_roundtrip(client):
    h = await _login(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    for body, mime in ((PNG, "image/png"), (JPEG, "image/jpeg"), (WEBP, "image/webp")):
        resp = await _put(client, h, body)
        assert resp.status_code == 200, resp.text
        got = await client.get("/auth/me/avatar", headers=h)
        assert got.status_code == 200
        assert got.content == body
        assert got.headers["content-type"] == mime


async def test_me_exposes_avatar_url_only_when_set(client):
    h = await _login(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    assert (await client.get("/auth/me", headers=h)).json()["user"]["avatar_url"] is None
    assert (await _put(client, h, PNG)).status_code == 200
    url = (await client.get("/auth/me", headers=h)).json()["user"]["avatar_url"]
    assert url and url.startswith("/auth/me/avatar")
    assert (await client.delete("/auth/me/avatar", headers=h)).status_code == 204
    assert (await client.get("/auth/me", headers=h)).json()["user"]["avatar_url"] is None
    assert (await client.get("/auth/me/avatar", headers=h)).status_code == 404


async def test_type_decided_by_bytes_not_content_type(client):
    h = await _login(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    # Lying Content-Type on a non-image payload.
    resp = await _put(client, h, b"<svg onload=alert(1)/>", ctype="image/png")
    assert resp.status_code == 422
    resp = await _put(client, h, b"GIF89a" + b"\x00" * 20, ctype="image/png")
    assert resp.status_code == 422
    # Real PNG bytes with a wrong declared type are accepted and served as png.
    assert (await _put(client, h, PNG, ctype="text/plain")).status_code == 200
    assert (await client.get("/auth/me/avatar", headers=h)).headers["content-type"] == "image/png"


async def test_too_large_and_empty_are_422(client):
    h = await _login(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    assert (await _put(client, h, PNG + b"\x00" * MAX)).status_code == 422
    assert (await _put(client, h, b"")).status_code == 422
    assert (await _put(client, h, PNG + b"\x00" * (MAX - len(PNG)))).status_code == 200


async def test_only_own_avatar(client):
    ha = await _login(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    hb = await _login(client, OWNER_B_EMAIL, OWNER_B_PASSWORD)
    assert (await _put(client, ha, PNG)).status_code == 200
    assert (await client.get("/auth/me/avatar", headers=hb)).status_code == 404
    assert (await client.get("/auth/me", headers=hb)).json()["user"]["avatar_url"] is None
    # B deleting does not touch A.
    assert (await client.delete("/auth/me/avatar", headers=hb)).status_code == 204
    assert (await client.get("/auth/me/avatar", headers=ha)).content == PNG


async def test_requires_login(client):
    assert (await client.get("/auth/me/avatar")).status_code == 401
    assert (await client.put("/auth/me/avatar", content=PNG)).status_code == 401
    assert (await client.delete("/auth/me/avatar")).status_code == 401


async def test_no_bytes_in_logs(client, caplog):
    h = await _login(client, OWNER_A_EMAIL, OWNER_A_PASSWORD)
    caplog.set_level(logging.DEBUG)
    marker = PNG + b"SECRETPIXELS"
    await _put(client, h, marker)
    await client.get("/auth/me/avatar", headers=h)
    assert "SECRETPIXELS" not in caplog.text
