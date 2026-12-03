"""The clinic's registered patients, and registering one by e-mail (TASK-112).

The receptionist types the patient's e-mail, the patient receives a code and READS IT OUT, and
the receptionist finishes the registration. Three rules hold everything here together:

* **The code proves the inbox, nothing more.** It lives in `staff_patient_registrations` under
  a scope of its own (`staff:<tenant>`), so it cannot open the patient's account on a browser,
  and this module never issues a patient session.
* **Nothing about an address is said before its code.** Creating a registration answers the
  same whether or not the address has a Brain account; only an address ALREADY registered at
  this very clinic is recognised, and that is the clinic's own data.
* **The clinic never renames a patient.** A name the patient gave (here or at another clinic of
  the same account) wins; the clinic only fills an empty one, and what it typed is never
  stamped as said by the patient (`name_updated_at`), so it never outranks a name they give.

E-mail addresses and names are PII: never logged.
"""

import unicodedata
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.config import get_settings
from brain_api.core.logging import get_logger
from brain_api.core.ratelimit import PersistentWindowLimiter
from brain_api.models.patient_access import MessagePatient
from brain_api.models.staff_patient_registration import StaffPatientRegistration
from brain_api.models.tenant import Tenant
from brain_api.services import mailer
from brain_api.services.portal.patient_access import (
    _as_utc,
    _consume_otp,
    _reserve_otp_send,
    _scoped_code_hash,
    _upsert,
    account_display_name,
    add_clinic,
    generate_otp_code,
    normalize_email,
    open_account,
)

logger = get_logger(__name__)

REGISTRATION_EMAIL_TEMPLATE = "staff_patient_registration"

STATE_AWAITING_CODE = "awaiting_code"
STATE_CODE_EXPIRED = "code_expired"
STATE_AWAITING_NAME = "awaiting_name"

# How many rows one search reads. The match is accent-insensitive and therefore done in Python
# (no `unaccent` extension in this database); a clinic past this size needs a normalized column.
_SEARCH_SCAN_LIMIT = 5_000

# Two ceilings on top of the inbox budget every code shares (`_reserve_otp_send`): the clinic's
# own total, and one clinic against one address — so a clinic cannot use up the budget the
# patient needs to log in by themselves.
_clinic_limiter = PersistentWindowLimiter(
    "staff_patient_reg_clinic",
    lambda: (
        get_settings().STAFF_PATIENT_REGISTRATION_MAX_PER_HOUR,
        get_settings().STAFF_PATIENT_REGISTRATION_MAX_PER_DAY,
    ),
)
_address_limiter = PersistentWindowLimiter(
    "staff_patient_reg_address",
    lambda: (
        get_settings().STAFF_PATIENT_REGISTRATION_EMAIL_MAX_PER_HOUR,
        get_settings().STAFF_PATIENT_REGISTRATION_EMAIL_MAX_PER_DAY,
    ),
)


class RegistrationRateLimited(Exception):
    """This clinic (or this clinic for this address) sent all the codes it may for now."""


def _scope(tenant_id: UUID) -> str:
    return f"staff:{tenant_id}"


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def registration_state(row: StaffPatientRegistration, now: datetime | None = None) -> str:
    if row.patient_id is not None:
        return STATE_AWAITING_NAME
    dead = (
        row.consumed_at is not None
        or row.attempts >= get_settings().PATIENT_OTP_MAX_ATTEMPTS
        or _as_utc(row.expires_at) <= (now or datetime.now(UTC))
    )
    return STATE_CODE_EXPIRED if dead else STATE_AWAITING_CODE


def _stale_before(now: datetime) -> datetime:
    return now - timedelta(days=get_settings().STAFF_PATIENT_REGISTRATION_KEEP_DAYS)


async def purge_stale_registrations(session: AsyncSession) -> None:
    """Forget the registrations nobody finished. No commit (the hourly loop's transaction)."""
    await session.execute(
        delete(StaffPatientRegistration).where(
            StaffPatientRegistration.updated_at < _stale_before(datetime.now(UTC))
        )
    )


# --- The clinic's patients ---------------------------------------------------------------


async def search_registered(
    session: AsyncSession, tenant_id: UUID, query: str, limit: int
) -> tuple[list[MessagePatient], bool]:
    """Patients with an account at THIS clinic whose name or e-mail contains every word.

    An identity without `account_id` never proved an address here (an open visit, or a
    pre-account row), so it is not a registered patient. Returns `(rows, truncated)`.
    """
    rows = (
        await session.scalars(
            select(MessagePatient)
            .where(
                MessagePatient.tenant_id == tenant_id,
                MessagePatient.account_id.is_not(None),
                MessagePatient.email.is_not(None),
            )
            .order_by(MessagePatient.created_at.desc())
            .limit(_SEARCH_SCAN_LIMIT + 1)
        )
    ).all()
    words = _fold(query).split()
    matches = [
        row for row in rows if all(w in _fold(f"{row.name or ''} {row.email}") for w in words)
    ]
    matches.sort(key=lambda row: _fold(row.name or row.email or ""))
    return matches[:limit], len(matches) > limit or len(rows) > _SEARCH_SCAN_LIMIT


async def find_registered(
    session: AsyncSession, tenant_id: UUID, patient_id: UUID
) -> MessagePatient | None:
    """The registered patient of this clinic with this handle, or None for every failure."""
    patient = await session.get(MessagePatient, patient_id)
    if (
        patient is None
        or patient.tenant_id != tenant_id
        or patient.account_id is None
        or not patient.email
    ):
        return None
    return patient


async def find_by_email(
    session: AsyncSession, tenant_id: UUID, email: str
) -> MessagePatient | None:
    """The patient already registered at THIS clinic under this address, if any."""
    return await session.scalar(
        select(MessagePatient).where(
            MessagePatient.tenant_id == tenant_id,
            MessagePatient.email == normalize_email(email),
            MessagePatient.account_id.is_not(None),
        )
    )


# --- Registrations -----------------------------------------------------------------------


async def list_registrations(
    session: AsyncSession, tenant_id: UUID
) -> list[StaffPatientRegistration]:
    """What is still waiting, newest first. A patient who finished on their own is not."""
    finished = exists().where(
        MessagePatient.tenant_id == StaffPatientRegistration.tenant_id,
        MessagePatient.email == StaffPatientRegistration.email,
        MessagePatient.account_id.is_not(None),
        MessagePatient.name.is_not(None),
    )
    return list(
        await session.scalars(
            select(StaffPatientRegistration)
            .where(
                StaffPatientRegistration.tenant_id == tenant_id,
                StaffPatientRegistration.updated_at >= _stale_before(datetime.now(UTC)),
                ~finished,
            )
            .order_by(StaffPatientRegistration.created_at.desc(), StaffPatientRegistration.id)
        )
    )


async def get_registration(
    session: AsyncSession, tenant_id: UUID, registration_id: UUID
) -> StaffPatientRegistration | None:
    return await session.scalar(
        select(StaffPatientRegistration)
        .where(
            StaffPatientRegistration.id == registration_id,
            StaffPatientRegistration.tenant_id == tenant_id,
        )
        .execution_options(populate_existing=True)
    )


async def _upsert_registration(
    session: AsyncSession, tenant_id: UUID, address: str, actor_id: UUID | None, fresh: dict
) -> StaffPatientRegistration:
    """One row per (clinic, address), whatever raced. Commits."""
    await session.execute(
        _upsert(session, StaffPatientRegistration)
        .values(
            id=uuid4(),
            tenant_id=tenant_id,
            email=address,
            created_by_user_id=actor_id,
            created_at=fresh["updated_at"],
            **fresh,
        )
        .on_conflict_do_update(index_elements=["tenant_id", "email"], set_=fresh)
    )
    row = await session.scalar(
        select(StaffPatientRegistration)
        .where(
            StaffPatientRegistration.tenant_id == tenant_id,
            StaffPatientRegistration.email == address,
        )
        .execution_options(populate_existing=True)
    )
    await session.commit()
    if row is None:  # pragma: no cover - written in this same transaction
        raise RuntimeError("registration vanished after its upsert")
    return row


async def send_code(
    session: AsyncSession, tenant: Tenant, email: str, actor_id: UUID | None
) -> tuple[StaffPatientRegistration, bool]:
    """Issue a fresh code for the address and e-mail it. Returns `(row, email_sent)`.

    The same path with and without a Brain account behind the address, SMTP included, so
    neither the answer nor its timing says which. Raises `RegistrationRateLimited` or
    `OtpRateLimited`; no code is issued in either case.
    """
    address = normalize_email(email)
    tenant_id, clinic_name = tenant.id, tenant.clinic_name
    if not await _address_limiter.spend(session, f"{tenant_id}:{address}"):
        raise RegistrationRateLimited
    if not await _clinic_limiter.spend(session, str(tenant_id)):
        raise RegistrationRateLimited
    now = datetime.now(UTC)
    hours = get_settings().STAFF_PATIENT_REGISTRATION_CODE_HOURS
    await _reserve_otp_send(session, address, now)
    code = generate_otp_code()
    row = await _upsert_registration(
        session,
        tenant_id,
        address,
        actor_id,
        {
            "code_hash": _scoped_code_hash(address, _scope(tenant_id), code),
            "expires_at": now + timedelta(hours=hours),
            "attempts": 0,
            "consumed_at": None,
            "patient_id": None,
            "updated_at": now,
        },
    )
    sent = await mailer.send_email(
        address,
        REGISTRATION_EMAIL_TEMPLATE,
        {"code": code, "clinic_name": clinic_name, "ttl_hours": hours},
    )
    logger.info("staff_patient_registration_code", tenant_id=str(tenant_id), email_sent=sent)
    return row, sent


async def adopt_account_name(session: AsyncSession, patient: MessagePatient) -> None:
    """Give a patient without a name here the one they gave at another of their clinics, if any
    (what `add_clinic` does for a new clinic). Commits when there was one."""
    if patient.name or patient.account_id is None:
        return
    name = await account_display_name(session, patient.account_id)
    if name:
        patient.name = name
        await session.commit()


async def await_name(
    session: AsyncSession, patient: MessagePatient, actor_id: UUID | None
) -> StaffPatientRegistration:
    """A registered patient who never gave a name: no code to ask for, only the name."""
    now = datetime.now(UTC)
    return await _upsert_registration(
        session,
        patient.tenant_id,
        patient.email or "",
        actor_id,
        {
            "code_hash": "",
            "expires_at": now,
            "attempts": 0,
            "consumed_at": now,
            "patient_id": patient.id,
            "updated_at": now,
        },
    )


async def verify_code(
    session: AsyncSession, tenant: Tenant, row: StaffPatientRegistration, code: str
) -> MessagePatient | None:
    """Spend the code and register the patient, or None (wrong, expired, burned: one answer).

    Creates the Brain account when the address has none and puts this clinic in it. The row is
    deleted when the account already has a name; otherwise it stays as "only the name is
    missing". The caller has already checked that the clinic's channel is open, so a spent code
    always reaches `add_clinic`.
    """
    registration_id, tenant_id, address = row.id, tenant.id, row.email
    model = StaffPatientRegistration
    if not await _consume_otp(
        session,
        model,
        (model.id == registration_id) & (model.tenant_id == tenant_id),
        _scoped_code_hash(address, _scope(tenant_id), code),
    ):
        logger.info("staff_patient_registration_code_refused", tenant_id=str(tenant_id))
        return None
    account = await open_account(session, address)
    patient = await add_clinic(session, account, tenant)
    if patient is None:
        return None
    if patient.name:
        await discard(session, tenant_id, registration_id)
    else:
        current = await get_registration(session, tenant_id, registration_id)
        if current is not None:
            current.patient_id = patient.id
            current.updated_at = datetime.now(UTC)
            await session.commit()
    logger.info("staff_patient_registered", tenant_id=str(tenant_id), named=bool(patient.name))
    return patient


async def finish_with_name(
    session: AsyncSession, row: StaffPatientRegistration, name: str
) -> MessagePatient | None:
    """Fill the missing name and close the registration. None = the code was not proven yet."""
    if row.patient_id is None:
        return None
    registration_id, tenant_id = row.id, row.tenant_id
    patient = await find_registered(session, tenant_id, row.patient_id)
    if patient is None:
        return None
    # The patient may have typed their own name in the chat meanwhile: theirs stays.
    await session.refresh(patient)
    await adopt_account_name(session, patient)
    if not patient.name:
        patient.name = name
    await discard(session, tenant_id, registration_id)
    logger.info("staff_patient_named", tenant_id=str(tenant_id))
    return patient


async def discard(session: AsyncSession, tenant_id: UUID, registration_id: UUID) -> None:
    await session.execute(
        delete(StaffPatientRegistration).where(
            StaffPatientRegistration.id == registration_id,
            StaffPatientRegistration.tenant_id == tenant_id,
        )
    )
    await session.commit()
