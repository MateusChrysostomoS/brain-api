"""Patient-access service — the account, its code, its clinics, its sessions.

The rules each part follows:

1. THE CODE IS A CREDENTIAL. It is generated with `secrets`, stored only as SHA-256, compared
   in constant time and never logged. Every guess is SPENT by one conditional UPDATE before
   the comparison, so parallel guesses cannot outrun `PATIENT_OTP_MAX_ATTEMPTS`; a right code
   is burned by a compare-and-swap, so two requests carrying it open the account once.

2. NOTHING HERE DISTINGUISHES AN UNKNOWN SUBJECT. Every helper answers `None`/`False` alike
   for an unknown address, a wrong code, an expired code, an unknown clinic and a clinic with
   the channel off. The ROUTER answers identically for all of them.

3. THE ACCOUNT IS THE ADDRESS; A CLINIC ENTERS IT ONLY BY A GESTURE AIMED AT THAT CLINIC
   (2026-09-15, replacing discovery by e-mail). Membership is `MessagePatient.account_id`. A
   clinic joins by an invite (`add_clinic`). A row from before the account joins only when
   its OWN login session is used again, or when its identity carries a confirmed link
   (`_adopt`, migration 0020's rule) — never because the address matches. A first-contact
   consent cannot be the test either: every pre-account identity carries one.

4. A CLINIC IDENTITY'S ID NEVER CHANGES. Adding a clinic reuses the row that clinic already
   had for the address: `MessagePatient.id` is secretarIA's `external_id` and PreCheck's
   `session_ref`, and the conversation history lives under it.

5. A CONVERSATION MAY START BEFORE THE ADDRESS (2026-09-16). A visitor with no e-mail gets a
   `MessagePendingSession` and an identity with `email = NULL`; the address is CLAIMED on the
   visit by secretarIA mid-chat and only moves onto the identity when a code proves it. Rules
   3 and 4 are untouched by this: nothing joins an account without a code, and the handle the
   visitor was minted is the one the account keeps. See the last section of this module.

6. NO ROLLBACK INSIDE A HELPER. A rollback expires every instance the CALLER holds, and
   reading an expired attribute is implicit IO that async SQLAlchemy refuses (a 500). Races on
   unique keys are settled by `INSERT ... ON CONFLICT` (`_upsert`) instead, and nothing
   commits while the row lock a rotation takes is held.
"""

import asyncio
import hmac
import secrets
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import and_, case, delete, exists, insert, literal, or_, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from brain_api.config import get_settings
from brain_api.core.email_mask import mask_email
from brain_api.core.invite_codes import parse_invite
from brain_api.core.logging import get_logger
from brain_api.core.ratelimit import PersistentWindowLimiter, SlidingWindowLimiter
from brain_api.core.security import generate_refresh_token, hash_refresh_token
from brain_api.models import Tenant
from brain_api.models.patient_access import (
    CONSENT_KIND_ACCOUNT_LINK,
    CONSENT_KIND_CHANNEL_ACCESS,
    CONSENT_KIND_TERMS_ACCEPTED,
    CONSENT_LEGAL_BASIS_PENDING,
    MessagePatient,
    MessagePatientAccount,
    MessagePatientAccountOtp,
    MessagePatientOtpBudget,
    MessagePatientScopedOtp,
    MessagePatientSession,
    MessagePendingSession,
    PatientConsentEvent,
)
from brain_api.services.portal import pending_email
from brain_api.services.signup_verification import purge_expired_codes

logger = get_logger(__name__)


def normalize_email(raw: str) -> str:
    """The one spelling an address is stored and looked up under (`users.email`'s rule)."""
    return raw.strip().lower()


def generate_otp_code() -> str:
    """A zero-padded decimal code of `PATIENT_OTP_LENGTH` digits, from `secrets`.

    Zero-padding matters: dropping a leading zero would shrink the space AND produce a code
    the patient cannot retype as shown. `randbelow` over the full range keeps every value
    equally likely.
    """
    digits = max(4, get_settings().PATIENT_OTP_LENGTH)
    return f"{secrets.randbelow(10**digits):0{digits}d}"


def _hash_code(code: str) -> str:
    """SHA-256 hex, the storage form. A 6-digit code IS guessable, so what protects it is
    `PATIENT_OTP_MAX_ATTEMPTS` plus the short expiry, never the hash's cost."""
    return hash_refresh_token(code)


def _scoped_code_hash(address: str, scope: str, code: str) -> str:
    secret = get_settings().SECRET_KEY.encode()
    return hmac.digest(secret, f"patient-otp:{address}:{scope}:{code}".encode(), "sha256").hex()


def _as_utc(dt: datetime) -> datetime:
    """Normalize a DB datetime for comparison (SQLite returns naive; Postgres aware)."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _upsert(session: AsyncSession, model: type):
    """An INSERT that can say ON CONFLICT — Postgres in production, SQLite in the suite."""
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql.insert(model)
    if dialect == "sqlite":
        return sqlite.insert(model)
    raise NotImplementedError(f"no ON CONFLICT insert for dialect {dialect!r}")


async def channel_open_tenant(session: AsyncSession, tenant_id: UUID) -> Tenant | None:
    """The tenant, iff it exists AND has the Brain-Message channel switched on.

    `tenants.brain_message_enabled` is the same flag `GET /entitlements` projects as
    `channels.brain_message`, so the invite gate and the thread gate cannot drift apart.
    """
    tenant = await session.get(Tenant, tenant_id)
    if tenant is None or not tenant.brain_message_enabled:
        return None
    return tenant


# --- The code: it opens the ACCOUNT ------------------------------------------------------


class OtpRateLimited(Exception):
    """The inbox has reached its durable send budget."""


class PendingOtpUnavailable(Exception):
    """Storage refused an OTP operation. The original error may include personal data."""


@contextmanager
def protect_pending_otp_storage(tenant_id: UUID, operation: str = "read"):
    try:
        yield
    except (SQLAlchemyError, pending_email.EmailStoreUnavailable) as exc:
        logger.warning(
            "patient_pending_otp_storage_unavailable",
            operation=operation,
            tenant_id=str(tenant_id),
            error_type=type(exc).__name__,
        )
        raise PendingOtpUnavailable from None


pending_otp_request_limiter = SlidingWindowLimiter(
    "pending_otp_request",
    lambda: get_settings().PATIENT_OTP_EMAIL_RATE_LIMIT_PER_MIN,
)
pending_otp_verify_limiter = SlidingWindowLimiter(
    "pending_otp_verify",
    lambda: get_settings().PATIENT_VERIFY_RATE_LIMIT_PER_MIN,
)


_legacy_fail_ceiling = PersistentWindowLimiter(
    "patient_otp_fail",
    lambda: (
        get_settings().PATIENT_OTP_FAIL_MAX_PER_HOUR,
        get_settings().PATIENT_OTP_FAIL_MAX_PER_DAY,
    ),
)


async def _reserve_otp_send(session: AsyncSession, address: str, now: datetime) -> None:
    settings = get_settings()
    minute_limit = settings.PATIENT_OTP_EMAIL_RATE_LIMIT_PER_MIN
    hour_limit = settings.PATIENT_OTP_ISSUE_MAX_PER_HOUR
    day_limit = settings.PATIENT_OTP_ISSUE_MAX_PER_DAY
    if minute_limit <= 0 and hour_limit <= 0 and day_limit <= 0:
        return
    budget = MessagePatientOtpBudget
    address_key = pending_email.otp_address_key(address)
    # Move existing counters under the new key before reserving another send. DELETE locks
    # the old row, so two concurrent first requests cannot both copy or discard the budget.
    windows = (
        ("minute", timedelta(minutes=1)),
        ("hour", timedelta(hours=1)),
        ("day", timedelta(days=1)),
    )
    counter_columns = [
        getattr(budget, f"{name}_{suffix}")
        for name, _ in windows
        for suffix in ("started_at", "count")
    ]
    legacy = (await session.execute(
        delete(budget).where(budget.email == address).returning(*counter_columns)
    )).mappings().one_or_none()
    if legacy is not None:
        moved = _upsert(session, budget).values(email=address_key, **legacy)
        merged = {}
        for name, duration in windows:
            start, count = f"{name}_started_at", f"{name}_count"
            stamp, hits = getattr(budget, start), getattr(budget, count)
            old_stamp, old_hits = getattr(moved.excluded, start), getattr(moved.excluded, count)
            cutoff = now - duration
            merged[start] = case((stamp >= old_stamp, stamp), else_=old_stamp)
            merged[count] = (
                case((stamp > cutoff, hits), else_=0)
                + case((old_stamp > cutoff, old_hits), else_=0)
            )
        await session.execute(moved.on_conflict_do_update(index_elements=["email"], set_=merged))
    minute_reset = budget.minute_started_at <= now - timedelta(minutes=1)
    hour_reset = budget.hour_started_at <= now - timedelta(hours=1)
    day_reset = budget.day_started_at <= now - timedelta(days=1)
    allowed = []
    if minute_limit > 0:
        allowed.append(or_(minute_reset, budget.minute_count < minute_limit))
    if hour_limit > 0:
        allowed.append(or_(hour_reset, budget.hour_count < hour_limit))
    if day_limit > 0:
        allowed.append(or_(day_reset, budget.day_count < day_limit))
    reserved = await session.scalar(
        _upsert(session, budget)
        .values(
            email=address_key,
            minute_started_at=now,
            minute_count=1,
            hour_started_at=now,
            hour_count=1,
            day_started_at=now,
            day_count=1,
        )
        .on_conflict_do_update(
            index_elements=["email"],
            where=and_(*allowed),
            set_={
                "minute_started_at": case((minute_reset, now), else_=budget.minute_started_at),
                "minute_count": case((minute_reset, 1), else_=budget.minute_count + 1),
                "hour_started_at": case((hour_reset, now), else_=budget.hour_started_at),
                "hour_count": case((hour_reset, 1), else_=budget.hour_count + 1),
                "day_started_at": case((day_reset, now), else_=budget.day_started_at),
                "day_count": case((day_reset, 1), else_=budget.day_count + 1),
            },
        )
        .returning(budget.email)
    )
    if reserved is None:
        raise OtpRateLimited


async def _issue_scoped_otp(session: AsyncSession, address: str, scope: str, now: datetime) -> str:
    """Reserve a send and issue within the caller's transaction."""
    await _reserve_otp_send(session, address, now)
    challenge = MessagePatientScopedOtp
    address_key = pending_email.otp_address_key(address)
    scope_hash = hash_refresh_token(scope)
    # Preserve the outstanding challenge's failed guesses when the first resend arrives
    # after deployment. A change of storage key must not open a fresh guessing window.
    legacy = (await session.execute(
        delete(challenge)
        .where(challenge.email == address, challenge.scope_hash == scope_hash)
        .returning(
            challenge.code_hash, challenge.expires_at, challenge.attempts, challenge.consumed_at
        )
    )).mappings().one_or_none()
    if legacy is not None:
        await session.execute(
            _upsert(session, challenge).values(email=address_key, scope_hash=scope_hash, **legacy)
            .on_conflict_do_nothing(index_elements=["email", "scope_hash"])
        )
    code = generate_otp_code()
    fresh = {
        "code_hash": _scoped_code_hash(address, scope, code),
        "expires_at": now + timedelta(minutes=get_settings().PATIENT_OTP_EXPIRE_MINUTES),
        "consumed_at": None,
    }
    issued = await session.scalar(
        _upsert(session, challenge)
        .values(email=address_key, scope_hash=scope_hash, attempts=0, **fresh)
        .on_conflict_do_update(
            index_elements=["email", "scope_hash"],
            where=or_(
                challenge.expires_at <= now,
                challenge.consumed_at.is_not(None),
                challenge.attempts < get_settings().PATIENT_OTP_MAX_ATTEMPTS,
            ),
            set_={
                **fresh,
                "attempts": case(
                    (
                        (challenge.expires_at <= now) | challenge.consumed_at.is_not(None),
                        0,
                    ),
                    else_=challenge.attempts,
                ),
            },
        )
        .returning(challenge.email)
    )
    if issued is None:
        raise OtpRateLimited
    return code


async def issue_account_otp(session: AsyncSession, email: str, scope: str) -> str:
    """Issue a code bound to the browser that requested it."""
    code = await _issue_scoped_otp(session, normalize_email(email), scope, datetime.now(UTC))
    await session.commit()
    logger.info("patient_otp_issued")
    return code


async def _consume_otp(
    session: AsyncSession,
    challenge,
    lookup,
    presented_hash: str,
    *,
    legacy_address: str | None = None,
) -> bool:
    now = datetime.now(UTC)
    ceiling = get_settings().PATIENT_OTP_MAX_ATTEMPTS
    eligible = (
        lookup,
        challenge.expires_at > now,
        challenge.attempts < ceiling,
        challenge.consumed_at.is_(None),
    )
    expected = await session.scalar(select(challenge.code_hash).where(*eligible))
    if expected is None:
        return False
    if legacy_address is not None and not await _legacy_fail_ceiling.spend(session, legacy_address):
        return False
    correct = secrets.compare_digest(expected, presented_hash)
    spent = await session.execute(
        update(challenge)
        .where(*eligible, challenge.code_hash == expected)
        .values(**(
            {"consumed_at": now} if correct else {"attempts": challenge.attempts + 1}
        ))
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return correct and spent.rowcount == 1


async def verify_account_otp(
    session: AsyncSession, email: str, code: str, *, scope: str | None = None
) -> bool:
    """Spend a scoped code, or an unexpired legacy code issued before rollout."""
    address = normalize_email(email)
    if scope is None:
        legacy = MessagePatientAccountOtp
        verified = await _consume_otp(
            session, legacy, legacy.email == address, _hash_code(code), legacy_address=address
        )
        if verified:
            await _legacy_fail_ceiling.clear(session, address)
        return verified
    challenge = MessagePatientScopedOtp
    scope_hash = hash_refresh_token(scope)
    address_key = pending_email.otp_address_key(address)
    keyed = await session.scalar(
        select(challenge.email).where(
            challenge.email == address_key, challenge.scope_hash == scope_hash
        )
    )
    lookup = (challenge.email == (keyed or address)) & (challenge.scope_hash == scope_hash)
    return await _consume_otp(session, challenge, lookup, _scoped_code_hash(address, scope, code))


async def otp_expiry_loop(session_factory: async_sessionmaker[AsyncSession]) -> None:
    """Discard the new OTP state after its last possible use.

    Also the hourly home of `visit_merge_reconcile` (TASK-107): this is the one always-on
    maintenance loop of the API process, and the reconciliation must not depend on the opt-in
    retention job being enabled.
    """
    from brain_api.services.portal.staff_patients import purge_stale_registrations
    from brain_api.services.portal.visit_merge_reconcile import reconcile_merge_requests

    while True:
        await asyncio.sleep(3600)
        now = datetime.now(UTC)
        try:
            async with session_factory() as session, session.begin():
                budget = MessagePatientOtpBudget
                challenge = MessagePatientScopedOtp
                await session.execute(delete(budget).where(
                    budget.day_started_at < now - timedelta(days=1),
                    budget.minute_started_at < now - timedelta(minutes=1),
                ))
                await session.execute(delete(challenge).where(challenge.expires_at < now))
                await purge_expired_codes(session)
                await purge_stale_registrations(session)
        except Exception as exc:  # noqa: BLE001 - a transient DB failure can retry next round
            logger.warning("patient_otp_expiry_failed", error_type=type(exc).__name__)
        await reconcile_merge_requests(session_factory)  # never raises


# --- The account -------------------------------------------------------------------------


async def _ensure_account(
    session: AsyncSession, address: str, *, terms_pending: bool
) -> MessagePatientAccount:
    """The account row of an address, created if missing. No commit, and no rollback: a
    concurrent creation of the same account is absorbed by `ON CONFLICT DO NOTHING`.

    `terms_pending` only ever describes an account this call CREATES."""
    await session.execute(
        _upsert(session, MessagePatientAccount)
        .values(id=uuid4(), email=address, terms_pending=terms_pending)
        .on_conflict_do_nothing(index_elements=["email"])
    )
    account = await session.scalar(
        select(MessagePatientAccount).where(MessagePatientAccount.email == address)
    )
    if account is None:  # pragma: no cover - the row was just inserted or already there
        raise RuntimeError("patient account vanished after its upsert")
    return account


async def open_account(
    session: AsyncSession, email: str, *, commit: bool = True
) -> MessagePatientAccount:
    """Get-or-create the account of an address a code JUST proved, stamp it, commit.

    Adopts the address's pre-account identities that carry a confirmed link — nothing else
    (`_adopt`). The clinic the patient came in through is added by the caller (`add_clinic`).
    A NEW account owes the Terms until somebody accepts them (`record_terms_acceptance`).
    """
    account = await _ensure_account(session, normalize_email(email), terms_pending=True)
    account.last_seen_at = datetime.now(UTC)
    await _adopt(session, account, own=None)
    if commit:
        await session.commit()
    return account


async def _adopt(
    session: AsyncSession, account: MessagePatientAccount, *, own: MessagePatient | None
) -> None:
    """Bring pre-account identities of the address into the account. No commit.

    Exactly two kinds join (migration 0020 applies the same rule to the rows it finds):

    - `own` — the identity of a pre-account login session that is being USED right now (its
      cookie renewed). That login already opened this clinic, so it keeps opening it;
    - an identity carrying a `brain_message_account_link` event: the patient confirmed it by
      name, and every login of the address already reopened it.

    Anything else that merely shares the address stays out, including a clinic the address
    once logged in at separately: from this login it was an unanswered question (or a "no",
    which the old portal never recorded). It comes back through its own session, or through
    its link or code — with the same id and history. Then every session of the account's
    identities is stamped with the account, so tokens issued before it keep working.
    """
    candidates = (
        await session.scalars(
            select(MessagePatient).where(
                MessagePatient.email == account.email,
                MessagePatient.account_id.is_(None),
            )
        )
    ).all()
    adopted: list[MessagePatient] = []
    if candidates:
        # Matched in Python, not with a SQL cast: `subject_ref` holds the hyphenated UUID
        # string, which is not how every dialect renders a UUID column as text.
        linked = {
            (tenant_id, subject_ref)
            for tenant_id, subject_ref in (
                await session.execute(
                    select(PatientConsentEvent.tenant_id, PatientConsentEvent.subject_ref).where(
                        PatientConsentEvent.kind == CONSENT_KIND_ACCOUNT_LINK,
                        PatientConsentEvent.subject_ref.in_([str(p.id) for p in candidates]),
                    )
                )
            ).all()
        }
        adopted = [
            p
            for p in candidates
            if (own is not None and p.id == own.id) or (p.tenant_id, str(p.id)) in linked
        ]
        for patient in adopted:
            patient.account_id = account.id
        if adopted:
            await session.flush()
    await session.execute(
        update(MessagePatientSession)
        .where(
            MessagePatientSession.account_id.is_(None),
            MessagePatientSession.patient_id.in_(
                select(MessagePatient.id).where(MessagePatient.account_id == account.id)
            ),
        )
        .values(account_id=account.id)
        .execution_options(synchronize_session=False)
    )
    if adopted:
        # A count only: tenant ids of several clinics on one line would join them.
        logger.info("patient_account_identities_adopted", count=len(adopted))


# --- Invites: a clinic enters the account ------------------------------------------------


async def resolve_invite(session: AsyncSession, raw: str) -> Tenant | None:
    """The open clinic a pasted link, short code or UUID names, or `None` for every failure.

    Unparseable, unknown and channel-off answer the same `None`, so the invite routes cannot
    tell anyone which clinics exist or use Brain-Message.
    """
    parsed = parse_invite(raw)
    if parsed is None:
        return None
    if isinstance(parsed, UUID):
        return await channel_open_tenant(session, parsed)
    tenant = await session.scalar(select(Tenant).where(Tenant.patient_invite_code == parsed))
    if tenant is None or not tenant.brain_message_enabled:
        return None
    return tenant


async def add_clinic(
    session: AsyncSession, account: MessagePatientAccount, tenant: Tenant, *, commit: bool = True
) -> MessagePatient | None:
    """Put `tenant` in the account and return the account's identity there. Idempotent.

    The identity is the one that clinic ALREADY had for the address when there is one (its id
    is the sibling services' handle), otherwise a new row — created with `ON CONFLICT DO
    NOTHING`, so a double tap never fails on the unique `(tenant, e-mail)` key. Its
    `brain_message_channel_access` consent is recorded exactly once, ever, by an
    `INSERT ... SELECT ... WHERE NOT EXISTS` taken under the identity's row lock: atomic on
    SQLite, serialized by the lock on Postgres. Commits. `None` only for an identity bound to
    ANOTHER account, which the unique address makes unreachable; refused rather than moved.
    """
    now = datetime.now(UTC)
    account_id, address, tenant_id = account.id, account.email, tenant.id
    await session.execute(
        _upsert(session, MessagePatient)
        .values(
            id=uuid4(),
            tenant_id=tenant_id,
            email=address,
            account_id=account_id,
            last_seen_at=now,
        )
        .on_conflict_do_nothing(index_elements=["tenant_id", "email"])
    )
    patient = await session.scalar(
        select(MessagePatient)
        .where(MessagePatient.tenant_id == tenant_id, MessagePatient.email == address)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if patient is None or patient.account_id not in (None, account_id):
        return None
    patient.account_id = account_id
    patient.last_seen_at = now
    if patient.name is None:
        # The name the account gave at ANOTHER of its clinics, so this clinic's `open` can
        # carry it and the patient is not asked again. Through `account_id` only.
        patient.name = await account_display_name(session, account_id)
    recorded = await _record_consent_once(
        session,
        tenant_id,
        str(patient.id),
        CONSENT_KIND_CHANNEL_ACCESS,
        CONSENT_LEGAL_BASIS_PENDING,
    )
    if commit:
        await session.commit()
    # The clinic and a count only — no handle: add events seconds apart from one client would
    # otherwise line up one person's handles across clinics.
    logger.info(
        "patient_clinic_added",
        tenant_id=str(tenant_id),
        consent_events_recorded=1 if recorded else 0,
    )
    return patient


async def _record_consent_once(
    session: AsyncSession, tenant_id: UUID, subject_ref: str, kind: str, legal_basis: str
) -> bool:
    """One audit row per (clinic, handle, kind), ever. No commit.

    Call it under the identity's row lock: that is what serializes two calls on Postgres."""
    columns = PatientConsentEvent.__table__.c
    recorded = await session.execute(
        insert(PatientConsentEvent).from_select(
            ["id", "tenant_id", "subject_ref", "kind", "legal_basis"],
            select(
                literal(uuid4(), columns.id.type),
                literal(tenant_id, columns.tenant_id.type),
                literal(subject_ref, columns.subject_ref.type),
                literal(kind, columns.kind.type),
                literal(legal_basis, columns.legal_basis.type),
            ).where(
                ~exists().where(
                    columns.tenant_id == tenant_id,
                    columns.subject_ref == subject_ref,
                    columns.kind == kind,
                )
            ),
        )
    )
    return recorded.rowcount == 1


# --- The Terms: one acceptance per account (TASK-112) -------------------------------------

_TERMS_LEGAL_BASIS = (
    "Aceite dos Termos de Uso e da Política de Privacidade no Portal (botão Concordo); "
    "vale para todas as clínicas da mesma conta (Termos, 3.1)"
)


async def _account_id_of_handle(session: AsyncSession, patient: MessagePatient) -> UUID | None:
    """The account behind a handle: its own, or the one its proven VISIT joined.

    A visit whose address already had an identity at the clinic keeps its handle and points at
    that identity (`superseded_by`), so the handle itself never gets an `account_id`.
    """
    if patient.account_id is not None:
        return patient.account_id
    return await session.scalar(
        select(MessagePatient.account_id)
        .join(MessagePendingSession, MessagePendingSession.superseded_by == MessagePatient.id)
        .where(
            MessagePendingSession.patient_id == patient.id,
            MessagePendingSession.tenant_id == patient.tenant_id,
            MessagePendingSession.verified_at.is_not(None),
        )
        .order_by(MessagePendingSession.verified_at.desc())
        .limit(1)
    )


async def owes_terms(session: AsyncSession, patient: MessagePatient) -> bool:
    """Has nobody accepted the Terms for this person's account yet?"""
    account_id = await _account_id_of_handle(session, patient)
    if account_id is None:
        return False
    return bool(
        await session.scalar(
            select(MessagePatientAccount.terms_pending).where(
                MessagePatientAccount.id == account_id
            )
        )
    )


async def _settle_terms(session: AsyncSession, account_id: UUID) -> None:
    """No commit."""
    await session.execute(
        update(MessagePatientAccount)
        .where(
            MessagePatientAccount.id == account_id, MessagePatientAccount.terms_pending.is_(True)
        )
        .values(terms_pending=False)
        .execution_options(synchronize_session=False)
    )


async def record_terms_acceptance(session: AsyncSession, tenant_id: UUID, patient_id: UUID) -> bool:
    """The patient tapped "Concordo" in this clinic's conversation. Commits. False = no identity.

    Kept as the handle's audit row, and settled for the whole account. A visitor who accepts
    BEFORE proving an address has no account yet: the row is what `verify_pending_identity`
    reads when the code creates it.
    """
    patient = await session.scalar(
        select(MessagePatient)
        .where(MessagePatient.id == patient_id, MessagePatient.tenant_id == tenant_id)
        .with_for_update()
    )
    if patient is None:
        return False
    await _record_consent_once(
        session, tenant_id, str(patient.id), CONSENT_KIND_TERMS_ACCEPTED, _TERMS_LEGAL_BASIS
    )
    account_id = await _account_id_of_handle(session, patient)
    if account_id is not None:
        await _settle_terms(session, account_id)
    await session.commit()
    return True


async def _visit_accepted_terms(session: AsyncSession, pending: MessagePendingSession) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    PatientConsentEvent.tenant_id == pending.tenant_id,
                    PatientConsentEvent.subject_ref == str(pending.patient_id),
                    PatientConsentEvent.kind == CONSENT_KIND_TERMS_ACCEPTED,
                )
            )
        )
    )


async def account_display_name(session: AsyncSession, account_id: UUID) -> str | None:
    """The name this ACCOUNT most recently gave at any of its clinics, or None.

    Grouped by `account_id` and nothing else: the account is the link the patient made
    (a code, an invite), so reading a sibling identity's name through it is the same
    reach `account_clinics` already has. Never by address — an unlinked row that happens
    to share the e-mail is not this person's (`cross-tenant-account-linking`).

    Most recent TYPED name first (`name_updated_at`); a name that was only copied from a
    sibling has no timestamp of its own and never outranks the one it came from.
    """
    return await session.scalar(
        select(MessagePatient.name)
        .where(MessagePatient.account_id == account_id, MessagePatient.name.is_not(None))
        .order_by(
            MessagePatient.name_updated_at.is_(None),
            MessagePatient.name_updated_at.desc(),
            MessagePatient.created_at.desc(),
        )
        .limit(1)
    )


async def set_identity_name(
    session: AsyncSession, tenant_id: UUID, patient_id: UUID, name: str
) -> bool:
    """Record the name typed into this clinic's conversation. Commits. False = no identity.

    `tenant_id` must match the identity, so one clinic's key cannot name another clinic's
    patient. The typed answer always wins over what was there (a copied or older name):
    it is what the patient just said to call them.
    """
    patient = await session.get(MessagePatient, patient_id)
    if patient is None or patient.tenant_id != tenant_id:
        return False
    patient.name = name
    patient.name_updated_at = datetime.now(UTC)
    await session.commit()
    return True


# --- The account card (TASK-113): the patient edits its own name and e-mail ---------------


async def _account_identity_refs(
    session: AsyncSession, account_id: UUID
) -> list[tuple[UUID, UUID]]:
    """`(tenant_id, patient_id)` of EVERY identity of the account — channel on or off.

    Through `account_id` only (`cross-tenant-account-linking`): a row that merely shares the
    address is somebody else's until a gesture adds it, and is never renamed or re-addressed.
    """
    rows = await session.execute(
        select(MessagePatient.tenant_id, MessagePatient.id)
        .where(MessagePatient.account_id == account_id)
        .order_by(MessagePatient.tenant_id)
    )
    return [(tenant_id, patient_id) for tenant_id, patient_id in rows.all()]


async def set_account_name(
    session: AsyncSession, account: MessagePatientAccount, name: str
) -> list[tuple[UUID, UUID]]:
    """Write `name` on every identity of the account, in one commit. Returns their refs.

    `name` is already normalized by the schema. Stamped `name_updated_at`, so it is what
    `account_display_name` answers from now on. An account with no identity has nowhere to
    keep a name (no column on the account): the empty list tells the caller, nothing commits.
    """
    refs = await _account_identity_refs(session, account.id)
    if not refs:
        return []
    await session.execute(
        update(MessagePatient)
        .where(MessagePatient.account_id == account.id)
        .values(name=name, name_updated_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    logger.info("patient_account_name_changed", identity_count=len(refs))
    return refs


def _email_change_scope(account_id: UUID) -> str:
    """The OTP scope of an e-mail change. Never `browser:...` nor a visit's scope, and the
    scope is inside the code's HMAC, so a login code cannot be spent here nor this one there."""
    return f"email-change:{account_id}"


async def issue_email_change_otp(session: AsyncSession, account_id: UUID, new_email: str) -> str:
    """A code for the NEW address, bound to the account. Commits.

    Spends the same durable per-inbox budget as every login code (`_reserve_otp_send`), so
    this route cannot be used to flood an inbox the login could not. Raises `OtpRateLimited`.
    """
    code = await _issue_scoped_otp(
        session, normalize_email(new_email), _email_change_scope(account_id), datetime.now(UTC)
    )
    await session.commit()
    logger.info("patient_email_change_otp_issued")
    return code


async def verify_email_change_otp(
    session: AsyncSession, account_id: UUID, new_email: str, code: str
) -> bool:
    """Spend the e-mail-change code of this account for this address (commits the attempt)."""
    return await verify_account_otp(session, new_email, code, scope=_email_change_scope(account_id))


class EmailInUse(Exception):
    """The new address already belongs to another account, or to another identity at one of
    this account's clinics. Nothing was changed."""


class EmailOfAnotherAccount(EmailInUse):
    """The new address is ANOTHER account's own address (checked first). The code just proved the
    patient holds that inbox, so the caller logs them into that account instead (owner decision,
    2026-12-06): neither account changes."""


async def _other_account_owns(session: AsyncSession, account_id: UUID, address: str) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    MessagePatientAccount.email == address,
                    MessagePatientAccount.id != account_id,
                )
            )
        )
    )


async def _email_taken(session: AsyncSession, account_id: UUID, address: str) -> bool:
    """Another identity at one of this account's clinics has the address (the account is checked
    apart, by `_other_account_owns`)."""
    account_tenants = select(MessagePatient.tenant_id).where(
        MessagePatient.account_id == account_id
    )
    return bool(
        await session.scalar(
            select(
                exists().where(
                    MessagePatient.email == address,
                    MessagePatient.tenant_id.in_(account_tenants),
                    or_(
                        MessagePatient.account_id.is_(None),
                        MessagePatient.account_id != account_id,
                    ),
                )
            )
        )
    )


async def change_account_email(
    session: AsyncSession, account: MessagePatientAccount, new_email: str
) -> list[tuple[UUID, UUID]]:
    """Move the account and every one of its identities to `new_email`, in ONE transaction.

    Call ONLY after `verify_email_change_otp` proved the new inbox. Raises `EmailOfAnotherAccount`
    with nothing written when the address is another account's, and `EmailInUse` when it is
    another identity's at one of this account's clinics (the unique `(tenant_id, email)` key would
    refuse it anyway). A race that slips past the check is refused by those same unique keys at
    commit: the transaction is rolled back and `EmailInUse` raised — the caller holds nothing it
    reads afterwards.

    Sessions are keyed by `account_id`, never by address, so every open login stays valid.
    Returns the `(tenant_id, patient_id)` of the identities moved.
    """
    address = normalize_email(new_email)
    account_id = account.id
    if await _other_account_owns(session, account_id, address):
        raise EmailOfAnotherAccount
    if await _email_taken(session, account_id, address):
        raise EmailInUse
    refs = await _account_identity_refs(session, account_id)
    try:
        await session.execute(
            update(MessagePatientAccount)
            .where(MessagePatientAccount.id == account_id)
            .values(email=address)
            .execution_options(synchronize_session=False)
        )
        await session.execute(
            update(MessagePatient)
            .where(MessagePatient.account_id == account_id)
            .values(email=address)
            .execution_options(synchronize_session=False)
        )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise EmailInUse from exc
    await session.refresh(account)
    logger.info("patient_account_email_changed", identity_count=len(refs))
    return refs


async def account_clinics(
    session: AsyncSession, account: MessagePatientAccount, tenant_id: UUID | None = None
) -> list[tuple[MessagePatient, Tenant]]:
    """The account's clinics whose channel is on (optionally just `tenant_id`), by name."""
    query = (
        select(MessagePatient, Tenant)
        .join(Tenant, Tenant.id == MessagePatient.tenant_id)
        .where(
            MessagePatient.account_id == account.id,
            Tenant.brain_message_enabled.is_(True),
        )
        .order_by(Tenant.clinic_name, Tenant.id)
    )
    if tenant_id is not None:
        query = query.where(MessagePatient.tenant_id == tenant_id)
    return [(patient, tenant) for patient, tenant in (await session.execute(query)).all()]


# --- The session (revocable leg) ---------------------------------------------------------


async def issue_patient_session(
    session: AsyncSession,
    account: MessagePatientAccount,
    *,
    opened_at: MessagePatient | None = None,
) -> tuple[str, UUID]:
    """Create the account's login row; return the RAW opaque token (once) and the row id.

    Byte-for-byte the `issue_refresh_token` scheme — high-entropy value out, SHA-256 in. Every
    token of this login carries the id as `sid`. `opened_at` pins the clinic the transition
    fields name (`login_clinic`).
    """
    raw = generate_refresh_token()
    row = MessagePatientSession(
        id=uuid4(),
        account_id=account.id,
        patient_id=opened_at.id if opened_at is not None else None,
        tenant_id=opened_at.tenant_id if opened_at is not None else None,
        token_hash=hash_refresh_token(raw),
        expires_at=datetime.now(UTC) + timedelta(days=get_settings().PATIENT_SESSION_EXPIRE_DAYS),
    )
    session.add(row)
    session_id = row.id
    await session.commit()
    return raw, session_id


async def pin_login_clinic(
    session: AsyncSession, login_session_id: UUID, patient: MessagePatient
) -> None:
    """Pin a login that names no clinic yet to `patient`. Never re-pins. Commits."""
    await session.execute(
        update(MessagePatientSession)
        .where(
            MessagePatientSession.id == login_session_id,
            MessagePatientSession.patient_id.is_(None),
        )
        .values(patient_id=patient.id, tenant_id=patient.tenant_id)
        .execution_options(synchronize_session=False)
    )
    await session.commit()


async def login_clinic(
    session: AsyncSession, row: MessagePatientSession, account: MessagePatientAccount
) -> MessagePatient | None:
    """The clinic a login is pinned to — what the transition fields of the answers name.

    A login keeps the clinic it came in through. One opened by e-mail alone is pinned to the
    account's first clinic the first time it has one, and keeps it: the portal deployed on
    2026-09-14 drops an account whose top-level clinic changes between renewals, and "the
    first by name" would change whenever a clinic sorting earlier is added.
    """
    if row.patient_id is not None:
        patient = await session.get(MessagePatient, row.patient_id)
        if patient is not None and patient.account_id == account.id:
            return patient
        return None
    clinics = await account_clinics(session, account)
    if not clinics:
        return None
    patient = clinics[0][0]
    await pin_login_clinic(session, row.id, patient)
    return patient


def _is_live(row: MessagePatientSession, now: datetime) -> bool:
    return row.revoked_at is None and _as_utc(row.expires_at) > now


async def _row_account(
    session: AsyncSession, row: MessagePatientSession, *, adopt: bool
) -> MessagePatientAccount | None:
    """The account a session row belongs to. No commit.

    A row issued before the account model names only its identity. With `adopt`, the row
    is being USED (its cookie renewed): its identity joins its address's account, created if
    needed (`_adopt`). Without it, the address's account is only looked up.
    """
    if row.account_id is not None:
        return await session.get(MessagePatientAccount, row.account_id)
    if row.patient_id is None:
        return None
    patient = await session.get(MessagePatient, row.patient_id)
    if patient is None or patient.tenant_id != row.tenant_id:
        return None
    if patient.email is None:
        # A PENDING identity (no address proven yet, 0021). It has no `MessagePatientSession`
        # of its own, so this is unreachable today; the guard is here because the fallback
        # below would otherwise open an account keyed by `None`.
        return None
    if patient.account_id is not None:
        account = await session.get(MessagePatientAccount, patient.account_id)
    elif adopt:
        # A login from before the account model: they were already being served.
        account = await _ensure_account(session, patient.email, terms_pending=False)
    else:
        account = await session.scalar(
            select(MessagePatientAccount).where(MessagePatientAccount.email == patient.email)
        )
    if account is not None and adopt:
        await _adopt(session, account, own=patient)
    return account


async def session_account(
    session: AsyncSession, row: MessagePatientSession
) -> MessagePatientAccount | None:
    """The account a live row belongs to, without adopting anything (read-only callers)."""
    return await _row_account(session, row, adopt=False)


async def _row_email(session: AsyncSession, row: MessagePatientSession) -> str | None:
    """The address a row belongs to — the key an account-wide revocation needs."""
    if row.account_id is not None:
        account = await session.get(MessagePatientAccount, row.account_id)
        return account.email if account is not None else None
    if row.patient_id is not None:
        patient = await session.get(MessagePatient, row.patient_id)
        return patient.email if patient is not None else None
    return None


async def find_patient_session(
    session: AsyncSession, raw_token: str
) -> MessagePatientSession | None:
    """The live row a raw cookie value names; `None` for unknown, expired and revoked alike."""
    row = await session.scalar(
        select(MessagePatientSession).where(
            MessagePatientSession.token_hash == hash_refresh_token(raw_token)
        )
    )
    if row is None or not _is_live(row, datetime.now(UTC)):
        return None
    return row


async def find_live_session(
    session: AsyncSession, session_id: UUID
) -> MessagePatientSession | None:
    """The row a token's `sid` names, iff it is neither revoked nor expired."""
    row = await session.get(MessagePatientSession, session_id)
    if row is None or not _is_live(row, datetime.now(UTC)):
        return None
    return row


async def revoke_patient_session(session: AsyncSession, row: MessagePatientSession) -> None:
    """Kill one session row (logout). Idempotent — re-revoking keeps the first stamp."""
    if row.revoked_at is None:
        row.revoked_at = datetime.now(UTC)
        await session.commit()


@dataclass(frozen=True)
class PatientSessionRenewal:
    """What `rotate_patient_session` hands back for a cookie it accepted.

    `new_raw_token` is `None` when the presented value was the one a refresh moments ago
    already replaced (inside the grace window): the browser holds the successor from that
    response, and writing another cookie here would only race it.
    """

    row: MessagePatientSession
    account: MessagePatientAccount
    new_raw_token: str | None


async def rotate_patient_session(
    session: AsyncSession, raw_token: str
) -> PatientSessionRenewal | None:
    """Renew the login a cookie names — IN PLACE — or `None` (the caller 401s).

    The row keeps its `id` (every token of the login is bound to it); what rotates is the
    VALUE: a fresh opaque token replaces `token_hash`, the old hash moves to
    `previous_token_hash` with `rotated_at`, and `expires_at` slides forward by
    `PATIENT_SESSION_EXPIRE_DAYS`. Three outcomes for a presented value:

    1. the CURRENT value of a live row → attach the account (a pre-account row adopts its own
       identity here), then rotate by compare-and-swap (`UPDATE ... WHERE token_hash =
       <presented>`, only rowcount 1 counts — `FOR UPDATE` alone was not enough on a
       database that ignores it) and commit ONCE, so nothing commits while the lock is held;
    2. the PREVIOUS value, rotated less than `PATIENT_SESSION_ROTATION_GRACE_SECONDS` ago →
       accept without rotating again (a renewal that was already in flight);
    3. the PREVIOUS value after that window → the reuse/theft signal: every session of the
       ADDRESS is revoked and `None` comes back.
    """
    now = datetime.now(UTC)
    presented = hash_refresh_token(raw_token)
    settings = get_settings()

    row = await session.scalar(
        select(MessagePatientSession)
        .where(MessagePatientSession.token_hash == presented)
        .with_for_update()
    )
    if row is not None:
        if not _is_live(row, now):
            return None
        account = await _row_account(session, row, adopt=True)
        if account is None:
            return None
        new_raw = generate_refresh_token()
        swapped = await session.execute(
            update(MessagePatientSession)
            .where(
                MessagePatientSession.id == row.id,
                MessagePatientSession.token_hash == presented,
            )
            .values(
                token_hash=hash_refresh_token(new_raw),
                previous_token_hash=presented,
                rotated_at=now,
                expires_at=now + timedelta(days=settings.PATIENT_SESSION_EXPIRE_DAYS),
            )
            .execution_options(synchronize_session=False)
        )
        if swapped.rowcount == 1:
            account.last_seen_at = now
            await session.commit()
            await session.refresh(row)
            return PatientSessionRenewal(row=row, account=account, new_raw_token=new_raw)
        # Lost the race to another renewal of this same value: nothing to undo, and no
        # rollback on purpose — the lookup below must see the winner's write.

    row = await session.scalar(
        select(MessagePatientSession)
        .where(MessagePatientSession.previous_token_hash == presented)
        # The loser of the swap above still holds the PRE-rotation instance; deciding
        # grace-vs-theft on those attributes would call the winner a thief.
        .execution_options(populate_existing=True)
    )
    if row is None or not _is_live(row, now):
        return None
    grace = timedelta(seconds=settings.PATIENT_SESSION_ROTATION_GRACE_SECONDS)
    if row.rotated_at is not None and _as_utc(row.rotated_at) + grace > now:
        account = await _row_account(session, row, adopt=True)
        if account is None:
            return None
        await session.commit()
        await session.refresh(row)
        return PatientSessionRenewal(row=row, account=account, new_raw_token=None)

    email = await _row_email(session, row)
    count = await revoke_account_sessions(session, email) if email is not None else 0
    # A count only — never the address, never a token value.
    logger.warning("patient_session_reuse_detected", count=count)
    return None


async def revoke_account_sessions(session: AsyncSession, email: str) -> int:
    """End the whole account of an address: every live session, every clinic, every device.

    Covers the account's rows AND every row still bound to an identity of the address that
    was never adopted — whoever proved that inbox reaches those anyway, and a logout can only
    take access away. `email` must come off an AUTHENTICATED row, never from a request.
    Tokens bound to these rows by `sid` die on their next request. Rows already revoked keep
    their first stamp.
    """
    address = normalize_email(email)
    now = datetime.now(UTC)
    identity_ids = select(MessagePatient.id).where(MessagePatient.email == address)
    # Use the same pending row lock as completion before revoking logins. If completion
    # wins that lock, its new login is visible to the following UPDATE in this transaction.
    await session.execute(
        update(MessagePendingSession)
        .where(
            MessagePendingSession.revoked_at.is_(None),
            or_(
                MessagePendingSession.email == address,
                MessagePendingSession.email_fingerprint == pending_email.fingerprint(address),
                MessagePendingSession.patient_id.in_(identity_ids),
                MessagePendingSession.superseded_by.in_(identity_ids),
            ),
        )
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    result = await session.execute(
        update(MessagePatientSession)
        .where(
            MessagePatientSession.revoked_at.is_(None),
            or_(
                MessagePatientSession.account_id.in_(
                    select(MessagePatientAccount.id).where(MessagePatientAccount.email == address)
                ),
                MessagePatientSession.patient_id.in_(identity_ids),
            ),
        )
        .values(revoked_at=now)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return result.rowcount or 0


# --- The PENDING visit: a conversation before any address ---------------------------------
#
# The owner's 2026-09-16 order of events: link -> chat -> e-mail -> LGPD -> real appointment ->
# code. Everything before the code happens under a `MessagePendingSession` and the identity it
# mints. Two rules carry over unchanged from the account model above and are what make this
# safe: (4) the identity's id never changes, and (3) an address grants nothing until a code
# proves it. What is NEW is only that the identity can exist before the address does.


async def open_pending_session(
    session: AsyncSession, tenant: Tenant
) -> tuple[MessagePendingSession, MessagePatient, str]:
    """Mint a handle and a visit for a visitor of `tenant`. Commits.

    Returns `(pending row, identity, RAW opaque token)` — the token exactly once, as every
    credential here is handed out: only its SHA-256 is stored.

    The identity is born with `email = NULL` and `account_id = NULL`, which is precisely what
    makes it invisible to the account machinery (`_adopt`, `add_clinic`, `account_clinics` and
    `revoke_account_sessions` all match on an address, and no NULL satisfies `=` in SQL). Its
    `id` is already the handle secretarIA and PreCheck will store, so the whole conversation —
    including the appointment booked before any code — lives under it from the first message.
    """
    now = datetime.now(UTC)
    patient = MessagePatient(
        id=uuid4(), tenant_id=tenant.id, account_id=None, email=None, last_seen_at=now
    )
    session.add(patient)
    await session.flush()
    raw = generate_refresh_token()
    pending = MessagePendingSession(
        id=uuid4(),
        patient_id=patient.id,
        tenant_id=tenant.id,
        token_hash=hash_refresh_token(raw),
        expires_at=now + timedelta(hours=get_settings().PATIENT_PENDING_EXPIRE_HOURS),
    )
    session.add(pending)
    await session.commit()
    # The clinic only. The handle would line this visit up with the siblings' logs, and there
    # is no address to leak yet precisely because this is what runs before one exists.
    logger.info("patient_pending_session_opened", tenant_id=str(tenant.id))
    return pending, patient, raw


def _pending_is_live(row: MessagePendingSession, now: datetime) -> bool:
    """Live for identity mutation = accessible and not verified yet."""
    return _pending_is_accessible(row, now) and row.verified_at is None


def _pending_is_accessible(row: MessagePendingSession, now: datetime) -> bool:
    """The pending browser may still read/exchange this visit.

    A successful inline code stamps `verified_at` but cannot mint the browser's account
    cookie: the call came from secretarIA over the service leg. The pending bearer therefore
    remains valid until `POST /patient-access/pending/complete` performs that browser-facing
    exchange and stamps `revoked_at`.
    """
    return row.revoked_at is None and _as_utc(row.expires_at) > now


async def find_pending_by_token(
    session: AsyncSession, raw_token: str
) -> MessagePendingSession | None:
    """The accessible visit a raw cookie names, including verified-before-exchange."""
    row = await session.scalar(
        select(MessagePendingSession).where(
            MessagePendingSession.token_hash == hash_refresh_token(raw_token)
        )
    )
    if row is None or not _pending_is_accessible(row, datetime.now(UTC)):
        return None
    return row


async def find_live_pending(
    session: AsyncSession, pending_id: UUID
) -> MessagePendingSession | None:
    """The accessible visit a pending token's `sid` names — re-read on EVERY request.

    The same discipline `find_live_session` applies to a login row: a 30-minute bearer must
    not outlive the row it was minted from (OWASP ASVS 5.0 7.4.1).
    """
    row = await session.get(MessagePendingSession, pending_id)
    if row is None or not _pending_is_accessible(row, datetime.now(UTC)):
        return None
    return row


async def find_pending_identity(
    session: AsyncSession, tenant_id: UUID, patient_ref: UUID
) -> MessagePendingSession | None:
    """The newest accessible visit for this exact clinic handle, or `None`.

    Both keys are required on every service-to-service operation. This is the same tenant
    boundary as `claim_pending_email`, centralized so status/request/verify cannot drift.
    """
    row = await session.scalar(
        select(MessagePendingSession)
        .where(
            MessagePendingSession.patient_id == patient_ref,
            MessagePendingSession.tenant_id == tenant_id,
        )
        .order_by(MessagePendingSession.created_at.desc())
    )
    if row is None or not _pending_is_accessible(row, datetime.now(UTC)):
        return None
    return row


@dataclass(frozen=True)
class PendingEmailClaim:
    """What `claim_pending_email` hands back: whether the claimed address is a RETURN.

    `account_exists` lets secretarIA ask the right next question: a name for a newcomer, the
    six-digit code straight away for somebody who already has an account. Restored by TASK-102
    (2026-11-29) on the owner's decision — S2-04 ("the chat reveals that an address has an
    account") is an ACCEPTED risk (`docs/CHECKPOINT_portal_email_ja_cadastrado.md`).

    `email_masked` is `mask_email` of that same normalized address, and ONLY when
    `account_exists` is true. It is built HERE so no layer above this one ever holds the raw
    address to mask, and it is byte for byte the mask `PendingOtpRequestOut.email_masked`
    later carries for this visit.
    """

    account_exists: bool
    email_masked: str | None


class PendingEmailClaimFailed(Exception):
    """The claim's database work failed. Deliberately carries NO detail.

    A SQLAlchemy error formats its bound parameters into `str(exc)` — here, the raw address —
    and an unhandled one reaches the server log with its traceback. So the original is dropped
    (`raise ... from None`) and only its TYPE is logged (TASK-102 review finding).
    """


async def claim_pending_email(
    session: AsyncSession, tenant_id: UUID, patient_ref: UUID, email: str
) -> PendingEmailClaim | None:
    """Record an unproven address on its live visit and say whether it is an account's.

    `None` when no live visit matched (unknown, dead, verified, wrong clinic) — one answer for
    every reason. The account is only READ, in the same transaction the claim commits, so the
    answer and the claim describe one snapshot; nothing here creates, adopts or links an
    account (`_ensure_account`/`_adopt` stay behind a proven code).

    Raises `PendingEmailClaimFailed` — never the database error itself, whose text carries the
    address — when the read, the write or the commit fails.
    """
    now = datetime.now(UTC)
    address = normalize_email(email)
    try:
        account_exists = (
            await session.scalar(
                select(MessagePatientAccount.id).where(MessagePatientAccount.email == address)
            )
        ) is not None
        pending = await session.scalar(
            select(MessagePendingSession)
            .where(
                MessagePendingSession.patient_id == patient_ref,
                MessagePendingSession.tenant_id == tenant_id,
                MessagePendingSession.revoked_at.is_(None),
                MessagePendingSession.verified_at.is_(None),
                MessagePendingSession.expires_at > now,
            )
            .with_for_update()
        )
        if pending is None:
            return None
        fingerprint = pending_email.fingerprint(address)
        await pending_email.record(pending, address, fingerprint)
        if pending.email_fingerprint != fingerprint and pending.email != address:
            pending.otp_requested_at = None
        pending.email = None
        pending.email_fingerprint = fingerprint
        pending.claimed_at = now
        await session.commit()
    except (SQLAlchemyError, pending_email.EmailStoreUnavailable) as exc:
        # The type only: the message and the parameters name the inbox.
        logger.warning(
            "patient_pending_email_claim_failed",
            tenant_id=str(tenant_id),
            error_type=type(exc).__name__,
        )
        raise PendingEmailClaimFailed from None
    return PendingEmailClaim(
        account_exists=account_exists,
        email_masked=mask_email(address) if account_exists else None,
    )


@dataclass(frozen=True)
class PendingOtpDelivery:
    address: str = field(repr=False)
    code: str = field(repr=False)


def _same_pending_claim(pending: MessagePendingSession):
    return and_(
        MessagePendingSession.id == pending.id,
        MessagePendingSession.claimed_at == pending.claimed_at,
        MessagePendingSession.email == pending.email,
        MessagePendingSession.email_fingerprint == pending.email_fingerprint,
    )


async def issue_pending_otp(
    session: AsyncSession, pending: MessagePendingSession
) -> PendingOtpDelivery | None:
    """Issue the account challenge for THIS unverified visit and stamp its chat state.

    Returns the address and raw code only to the caller that hands them to the mailer.
    `None` means the visit changed after the caller read it.
    """
    now = datetime.now(UTC)
    pending_id = await session.scalar(
        update(MessagePendingSession)
        .where(
            _same_pending_claim(pending),
            MessagePendingSession.revoked_at.is_(None),
            MessagePendingSession.verified_at.is_(None),
            MessagePendingSession.expires_at > now,
        )
        .values(otp_requested_at=now)
        .returning(MessagePendingSession.id)
        .execution_options(synchronize_session=False)
    )
    if pending_id is None:
        return None
    address = await pending_email.read(pending)
    if address is None:
        return None
    code = await _issue_scoped_otp(session, address, f"pending:{pending.id}", now)
    fingerprint = pending_email.fingerprint(address)
    await pending_email.record(pending, address, fingerprint)
    await session.execute(
        update(MessagePendingSession).where(MessagePendingSession.id == pending.id)
        .values(email=None, email_fingerprint=fingerprint)
        .execution_options(synchronize_session=False)
    )
    await session.refresh(pending)
    await session.commit()
    return PendingOtpDelivery(address, code)


async def clear_failed_pending_otp_delivery(
    session: AsyncSession, pending: MessagePendingSession
) -> None:
    """Clear the failed send marker if another request has not replaced it."""
    await session.execute(
        update(MessagePendingSession)
        .where(
            _same_pending_claim(pending),
            MessagePendingSession.otp_requested_at == pending.otp_requested_at,
        )
        .values(otp_requested_at=None)
        .execution_options(synchronize_session=False)
    )
    await session.commit()


async def cancel_pending_otp(
    session: AsyncSession, tenant_id: UUID, patient_ref: UUID
) -> bool:
    """Forget THIS visit's last requested challenge. Commits.

    Called service-to-service by secretarIA (`POST
    /internal/brain-message/pending-otp/cancel`) when the chat abandons the code wait to ask
    for a different address instead (`identity_change_email`,
    `secretarIA/services/pending_identity.py`) — never on a resend, which means to keep the
    challenge alive.

    Never touches `email`: the claimed address stays on the visit exactly as
    `claim_pending_email` left it (a re-claim overwrites it once the patient types the new
    one); only the WAIT is cleared, so `pending_otp_is_active` — and therefore
    `/pending/status` — stops reporting a code the conversation no longer expects. The Portal
    composer reads that status to choose between a six-digit-only field and a free-text one;
    leaving `otp_requested_at` stamped would lock the field to digits while the chat is asking
    for an address.

    `False` for a visit that had no live wait to cancel, INCLUDING an unknown, dead, or
    wrong-clinic one — the caller (secretarIA) treats every `False` the same, as "nothing to
    do", and always sends its own message regardless.
    """
    row = await session.scalar(
        select(MessagePendingSession).where(
            MessagePendingSession.patient_id == patient_ref,
            MessagePendingSession.tenant_id == tenant_id,
        )
    )
    now = datetime.now(UTC)
    if row is None or not _pending_is_live(row, now) or row.otp_requested_at is None:
        return False
    row.otp_requested_at = None
    await session.commit()
    logger.info("patient_pending_otp_cancelled", tenant_id=str(tenant_id))
    return True


def pending_otp_is_active(
    pending: MessagePendingSession, now: datetime | None = None
) -> bool:
    """Whether THIS visit's last requested challenge is still inside its TTL."""
    if pending.otp_requested_at is None:
        return False
    current = now or datetime.now(UTC)
    expires_at = _as_utc(pending.otp_requested_at) + timedelta(
        minutes=get_settings().PATIENT_OTP_EXPIRE_MINUTES
    )
    return expires_at > current


@dataclass(frozen=True)
class PendingIdentityVerification:
    account: MessagePatientAccount
    canonical: MessagePatient
    handle_kept: bool


async def verify_pending_identity(
    session: AsyncSession, pending: MessagePendingSession, code: str
) -> PendingIdentityVerification | None:
    """Prove, adopt and link the visit, but leave browser-session issuance for `/complete`.

    This is called by secretarIA over the internal leg, so it must NOT issue a login cookie
    or return an access token. It performs the identity/account work, stamps `verified_at`,
    and deliberately leaves `revoked_at` empty. The browser that already owns the pending
    bearer exchanges it afterwards; no credential ever rides in the chat transcript.
    """
    if not _pending_is_live(pending, datetime.now(UTC)):
        return None
    address = await pending_email.read(pending)
    if address is None:
        return None
    clinic = await channel_open_tenant(session, pending.tenant_id)
    if clinic is None or not pending_otp_is_active(pending):
        return None
    scope = f"pending:{pending.id}"
    if pending.email_fingerprint is None:
        has_scoped_challenge = await session.scalar(
            select(MessagePatientScopedOtp.scope_hash).where(
                MessagePatientScopedOtp.email.in_(
                    (pending_email.otp_address_key(address), address)
                ),
                MessagePatientScopedOtp.scope_hash == hash_refresh_token(scope),
            ).limit(1)
        )
        # Pre-deployment, truly unscoped codes used the previous challenge table.
        if has_scoped_challenge is None:
            scope = None
    if not await verify_account_otp(session, address, code, scope=scope):
        return None

    # Verify spends its challenge in its own transaction. Reacquire the visit and require the
    # exact same claim and send marker before any account, clinic consent or adoption is written.
    now = datetime.now(UTC)
    still_current = await session.scalar(
        select(MessagePendingSession.id)
        .where(
            _same_pending_claim(pending),
            MessagePendingSession.otp_requested_at == pending.otp_requested_at,
            MessagePendingSession.revoked_at.is_(None),
            MessagePendingSession.verified_at.is_(None),
            MessagePendingSession.expires_at > now,
        )
        .with_for_update()
    )
    if still_current is None:
        return None
    fingerprint = pending.email_fingerprint
    account = await open_account(session, address, commit=False)
    handle_kept = await adopt_pending_identity(session, pending, account.email)
    canonical = await add_clinic(session, account, clinic, commit=False)
    if canonical is None:  # defensive: the address cannot belong to another account
        return None
    if await _visit_accepted_terms(session, pending):
        await _settle_terms(session, account.id)

    now = datetime.now(UTC)
    verified_at = await session.scalar(
        update(MessagePendingSession)
        .where(
            MessagePendingSession.id == still_current,
        )
        .values(
            verified_at=now,
            superseded_by=canonical.id if canonical.id != pending.patient_id else None,
            email=None,
            email_fingerprint=None,
        )
        .returning(MessagePendingSession.verified_at)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    if verified_at is None:
        return None
    await session.refresh(pending)
    await pending_email.forget(pending, fingerprint)
    logger.info(
        "patient_pending_identity_verified",
        tenant_id=str(pending.tenant_id),
        handle_kept=handle_kept,
    )
    return PendingIdentityVerification(
        account=account,
        canonical=canonical,
        handle_kept=handle_kept,
    )


async def pending_verified_account_name(
    session: AsyncSession, pending: MessagePendingSession
) -> str | None:
    canonical = await session.get(MessagePatient, pending.superseded_by or pending.patient_id)
    if (
        canonical is None
        or canonical.tenant_id != pending.tenant_id
        or canonical.account_id is None
    ):
        return None
    return await account_display_name(session, canonical.account_id)


async def complete_pending_identity(
    session: AsyncSession, pending: MessagePendingSession, *, owes_merge_request: bool
) -> tuple[MessagePatientAccount, MessagePatient, str, UUID] | None:
    """Atomically exchange a verified visit for the browser's revocable account session.

    The conditional revoke is the one-time claim. The login row and revoke commit together,
    so a failed issuance leaves the pending bearer usable and concurrent completions cannot
    mint two live browser sessions from one visit.

    `owes_merge_request` has no default, so each caller must choose (TASK-107, M-22): the
    flow that asks secretarIA for the merge (`POST /pending/complete`) passes True and the
    visit is stamped `completed_at`, which is what the reconciliation re-sends for. The
    legacy public `/pending/verify-otp` shares this exchange but has never asked for a
    merge, and must not gain one: it passes False and leaves `completed_at` NULL.
    """
    now = datetime.now(UTC)
    if not _pending_is_accessible(pending, now) or pending.verified_at is None:
        return None
    canonical_id = pending.superseded_by or pending.patient_id
    canonical = await session.get(MessagePatient, canonical_id)
    if canonical is None or canonical.account_id is None:
        return None
    account = await session.get(MessagePatientAccount, canonical.account_id)
    if account is None:
        return None

    claimed = await session.execute(
        update(MessagePendingSession)
        .where(
            MessagePendingSession.id == pending.id,
            MessagePendingSession.revoked_at.is_(None),
            MessagePendingSession.verified_at.is_not(None),
        )
        # `completed_at` is how the merge reconciliation tells THIS revocation (a login was
        # issued) from a logout's (TASK-107).
        .values(revoked_at=now, **({"completed_at": now} if owes_merge_request else {}))
        .execution_options(synchronize_session=False)
    )
    if claimed.rowcount != 1:
        return None

    raw = generate_refresh_token()
    login = MessagePatientSession(
        id=uuid4(),
        account_id=account.id,
        patient_id=canonical.id,
        tenant_id=canonical.tenant_id,
        token_hash=hash_refresh_token(raw),
        expires_at=now + timedelta(days=get_settings().PATIENT_SESSION_EXPIRE_DAYS),
    )
    session.add(login)
    await session.commit()
    logger.info(
        "patient_pending_identity_completed",
        tenant_id=str(pending.tenant_id),
        handle_kept=pending.superseded_by is None,
    )
    return account, canonical, raw, login.id


async def adopt_pending_identity(
    session: AsyncSession, pending: MessagePendingSession, address: str
) -> bool:
    """Give the visit's identity the address a code just proved. No commit.

    ONE conditional UPDATE, and the condition is the whole design:

        SET email = :address WHERE id = :handle AND email IS NULL
                             AND NOT EXISTS (an identity of this clinic already has :address)

    `email IS NULL` keeps this from ever rewriting an identity that already has an address
    (rule 4: an id and its address are written once). The `NOT EXISTS` is the honest half: a
    clinic may ALREADY have an identity for this address — the same human talked to this same
    clinic before, from an account — and that row owns the `(tenant_id, email)` slot together
    with its own conversation history. Nothing is merged and no id is rewritten; the caller
    falls back to that existing identity and records which one on the visit
    (`close_pending_session`'s `superseded_by`).

    `False` therefore means "this clinic already had one", not "it failed".

    Residual race, stated: two adoptions of the same address at the same clinic could both see
    `NOT EXISTS` and one would then lose the unique key. Unreachable through the only caller —
    `verify_account_otp` burns the single live challenge for an address by compare-and-swap, so
    at most one request per address is ever past it.
    """
    twin = aliased(MessagePatient)
    result = await session.execute(
        update(MessagePatient)
        .where(
            MessagePatient.id == pending.patient_id,
            MessagePatient.email.is_(None),
            ~exists(
                select(literal(1))
                .select_from(twin)
                .where(twin.tenant_id == pending.tenant_id, twin.email == address)
            ),
        )
        .values(email=address, last_seen_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    return result.rowcount == 1


async def mark_patient_wrote(session: AsyncSession, patient_id: UUID) -> None:
    """Stamp that the PATIENT sent something on this visit's identity. Commits.

    Called by the relay of a patient's own message (text, tapped option or file) to either
    product — never by anything a product sends, so PreCheck's automatic greeting can never set
    it (owner, 2026-10-09). One conditional UPDATE: only identities with no address (visits),
    only the first time, so every later send matches nothing. The visit-retention job
    (`services/portal/visit_retention.py`) never deletes an identity that carries it.
    """
    await session.execute(
        update(MessagePatient)
        .where(
            MessagePatient.id == patient_id,
            MessagePatient.email.is_(None),
            MessagePatient.patient_wrote_at.is_(None),
        )
        .values(patient_wrote_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    await session.commit()


async def close_pending_session(
    session: AsyncSession,
    pending: MessagePendingSession,
    *,
    canonical: MessagePatient | None = None,
) -> None:
    """End the visit: it either became an account login, or it was abandoned. Commits.

    `canonical` is the identity the ACCOUNT ended up using at this clinic. When it is not the
    visit's own handle, the clinic already had an identity for the proven address and this
    conversation's handle stays where it is — `superseded_by` records the swap so the answer
    can tell the client which handle to carry on with, and so the trail of "that account
    started in this conversation" survives.
    """
    now = datetime.now(UTC)
    if canonical is not None:
        pending.verified_at = now
        if canonical.id != pending.patient_id:
            pending.superseded_by = canonical.id
    pending.revoked_at = pending.revoked_at or now
    await session.commit()
    logger.info(
        "patient_pending_session_closed",
        tenant_id=str(pending.tenant_id),
        verified=canonical is not None,
        superseded=pending.superseded_by is not None,
    )
