"""Avatar storage behind an interface (TASK-091 T5).

`AvatarStore` is the seam: today `DbAvatarStore` keeps the (already downscaled) image in
`users.avatar_image`; swapping to Cloudinary/R2 later means a new implementation, with no
change to the routes or the front end. Nothing here logs image bytes or paths.
"""

from typing import Protocol
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.models import User

MAX_AVATAR_BYTES = 200 * 1024


class InvalidAvatar(ValueError):
    """The payload is not an acceptable avatar (type or size)."""


def sniff_image_mime(data: bytes) -> str | None:
    """Decide png/jpeg/webp from the magic bytes ONLY (never filename/Content-Type)."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_avatar(data: bytes) -> str:
    """Return the detected mime, or raise `InvalidAvatar`."""
    if not data:
        raise InvalidAvatar("empty")
    if len(data) > MAX_AVATAR_BYTES:
        raise InvalidAvatar("too_large")
    mime = sniff_image_mime(data)
    if mime is None:
        raise InvalidAvatar("unsupported_type")
    return mime


class AvatarStore(Protocol):
    async def put(self, user_id: UUID, data: bytes, mime: str) -> None: ...

    async def get(self, user_id: UUID) -> tuple[bytes, str] | None: ...

    async def delete(self, user_id: UUID) -> None: ...


class DbAvatarStore:
    """Stores the image on the user row. Caller owns the commit."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def put(self, user_id: UUID, data: bytes, mime: str) -> None:
        await self._session.execute(
            update(User).where(User.id == user_id).values(avatar_image=data, avatar_mime=mime)
        )

    async def get(self, user_id: UUID) -> tuple[bytes, str] | None:
        row = (
            await self._session.execute(
                select(User.avatar_image, User.avatar_mime).where(User.id == user_id)
            )
        ).one_or_none()
        if row is None or row[0] is None or not row[1]:
            return None
        return bytes(row[0]), row[1]

    async def delete(self, user_id: UUID) -> None:
        await self._session.execute(
            update(User).where(User.id == user_id).values(avatar_image=None, avatar_mime=None)
        )
