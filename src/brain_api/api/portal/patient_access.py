"""Patient-access router — the ONLY browser-facing surface a patient can reach.

THE TRUST BOUNDARY, SPELLED OUT ONCE AND ENFORCED IN CODE (auth-jwt-multitenant):

  browser (patient)  --->  brain-api      : `Authorization: Bearer <scoped patient JWT>`
                                            + `__Host-patient_session` cookie
  brain-api          --->  secretarIA     : `X-Internal-Api-Key`  (service-pair secret)
  brain-api          --->  PreCheck       : `X-Internal-Token`    (service-pair secret)

The two internal keys are SYMMETRIC secrets shared by exactly two services and must NEVER
authenticate an end user. The patient's own leg uses purpose-scoped JWTs instead, and
`api/deps.py::get_current_principal` rejects ANY token carrying a `scope`, so neither kind
below can open a staff route.

THREE PATIENT TOKENS, EACH NARROWER THAN THE LAST:
- the ACCOUNT token (`scope=patient_account`, since 2026-09-15): e-mail + code open the
  account; this token adds clinics by invite (`POST /clinics`) and ends the account. It opens
  no thread.
- one CLINIC token per clinic of the account (`scope=patient_message`, one tenant): the
  everyday credential of the thread routes.
- the PENDING token (`scope=patient_pending`, since 2026-09-16): a visitor who has proven
  NOTHING, talking to one clinic through the link they opened. It reaches the thread routes of
  that clinic and its own four routes, and nothing else — no account exists to reach.
The first two name the login's session row as `sid`, so a logout ends every leg; the third
names a `message_pending_sessions` row instead, which is why no decoder accepts two of them.
A clinic enters an account only by the patient's gesture — the clinic's link on login, or its
link/code pasted later — never by an e-mail match
(docs/CHECKPOINT_portal_clinicas_convite.md, docs/CHECKPOINT_portal_sessao_pendente.md).
"""

import asyncio
import json
import unicodedata
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Path,
    Query,
    Request,
    Response,
    status,
)
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.background import BackgroundTask
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException
from starlette.requests import ClientDisconnect
from starlette.types import Message, Receive

from brain_api.config import get_settings
from brain_api.core import attachments, idempotency
from brain_api.core.cookies import (
    clear_patient_pending_cookie,
    clear_patient_session_cookie,
    has_client_header,
    read_patient_pending_cookie,
    read_patient_session_cookie,
    require_client_header,
    set_patient_pending_cookie,
    set_patient_session_cookie,
)
from brain_api.core.database import get_session
from brain_api.core.logging import get_logger
from brain_api.core.ratelimit import SlidingWindowLimiter, client_ip
from brain_api.core.security import (
    create_patient_account_token,
    create_patient_pending_token,
    create_patient_token,
    decode_patient_account_token,
    decode_patient_pending_token,
    decode_patient_token,
    generate_refresh_token,
)
from brain_api.models import Tenant
from brain_api.models.patient_access import (
    MessagePatient,
    MessagePatientAccount,
    MessagePatientSession,
    MessagePendingSession,
)
from brain_api.schemas.entitlement import EntitlementOut
from brain_api.schemas.portal.patient_access import (
    ClinicInviteIn,
    ClinicLookupIn,
    ClinicPublicOut,
    ClinicSessionOut,
    ConfirmSiblingIn,
    MessageOut,
    OtpRequestIn,
    OtpVerifyIn,
    PatientAccountNameIn,
    PatientAccountOut,
    PatientAccountProfileOut,
    PatientAttachmentForm,
    PatientEmailChangeIn,
    PatientEmailChangeOut,
    PatientEmailChangeRequestIn,
    PatientEnterIn,
    PatientMessageIn,
    PatientOptionsIn,
    PatientReadMarkIn,
    PatientTypingIn,
    PendingProgressOut,
    PendingSessionIn,
    PendingSessionOut,
    PendingVerifyIn,
    PublicProductsOut,
    RelayOut,
    SiblingCandidateOut,
    ThreadListOut,
    ThreadOut,
)
from brain_api.services import mailer, message_switchboard
from brain_api.services.entitlements import resolve_entitlement
from brain_api.services.portal import patient_access, pending_email, visit_merge_reconcile

logger = get_logger(__name__)

router = APIRouter(prefix="/patient-access", tags=["patient-access"])

# Three buckets for the unauthenticated login, three abuse cases (config.py says why).
_ip_limiter = SlidingWindowLimiter(
    "patient_otp_ip", lambda: get_settings().PATIENT_OTP_RATE_LIMIT_PER_MIN
)
_OTP_BROWSER_COOKIE = "__Host-patient_otp"
_verify_limiter = SlidingWindowLimiter(
    "patient_otp_verify", lambda: get_settings().PATIENT_VERIFY_RATE_LIMIT_PER_MIN
)
# A fourth, for the authenticated routes that hand out a clinic session without a code (the
# invite and the transition confirm). Keyed by the ACCOUNT, not by IP: behind the portal's
# same-origin proxy the first X-Forwarded-For hop is either client-controlled or the proxy's
# own address, so a per-IP key would be spoofable or one bucket for every patient.
_link_limiter = SlidingWindowLimiter(
    "patient_account_link", lambda: get_settings().PATIENT_LINK_RATE_LIMIT_PER_MIN
)
# A fifth, for the two routes a stranger can reach with NO credential at all (the pending
# visit and the pre-login clinic lookup). Keyed by IP because nothing else exists yet, and
# deliberately the tightest budget in the file: `POST /pending` WRITES an identity and a
# session per call, so this is what stands between a script and a table full of anonymous
# rows. Same caveat as `_ip_limiter` behind the portal proxy, and the same answer: it is the
# only key a request without a session has.
_pending_limiter = SlidingWindowLimiter(
    "patient_pending_open", lambda: get_settings().PATIENT_PENDING_RATE_LIMIT_PER_MIN
)
# A sixth, for uploads (2026-09-18). Keyed by the patient HANDLE for the reason
# `_link_limiter` is keyed by the account; only a message that carries a file spends it, so a
# text conversation is exactly as unthrottled as before.
_attachment_limiter = SlidingWindowLimiter(
    "patient_attachment", lambda: get_settings().PATIENT_ATTACHMENT_RATE_LIMIT_PER_MIN
)
# A seventh, for the uploads of visitors whose e-mail is not verified. Keyed by the CLINIC:
# `POST /pending` mints a fresh identity — and so a fresh `_attachment_limiter` budget — per
# call, so a per-patient key alone lets one script multiply its rate by minting visits. One
# budget shared by all unverified uploads of a clinic bounds the total; a verified patient
# never spends it.
_pending_attachment_limiter = SlidingWindowLimiter(
    "patient_pending_attachment",
    lambda: get_settings().PATIENT_PENDING_ATTACHMENT_RATE_LIMIT_PER_MIN,
)
# Two for TEXT messages (TASK-098, S2-03): each one is an AI turn upstream. Same shape as the
# two upload budgets above — per handle, plus one per-CLINIC budget shared by every unverified
# visitor, because `POST /pending` mints a fresh handle (and so a fresh per-handle budget) per
# call. Spent inside `_relay_send`, so an idempotent replay never reaches them.
_message_limiter = SlidingWindowLimiter(
    "patient_message", lambda: get_settings().PATIENT_MESSAGE_RATE_LIMIT_PER_MIN
)
_pending_message_limiter = SlidingWindowLimiter(
    "patient_pending_message",
    lambda: get_settings().PATIENT_PENDING_MESSAGE_RATE_LIMIT_PER_MIN,
)
_pending_secretaria_origin_limiter = SlidingWindowLimiter(
    "patient_pending_secretaria_origin",
    lambda: get_settings().PATIENT_PENDING_SECRETARIA_ORIGIN_RATE_LIMIT_PER_MIN,
)
# An eighth, for the paged lists (TASK-082). Keyed by the patient HANDLE — the identity the session
# names, so it holds for a pending visitor and a verified patient alike — and spent by every
# request that reaches the route with valid input, scroll and search both.
_options_limiter = SlidingWindowLimiter(
    "patient_options", lambda: get_settings().PATIENT_OPTIONS_RATE_LIMIT_PER_MINUTE
)


# The e-mail template services/mailer.py renders (brain-api's own SMTP since TASK-056).
_OTP_EMAIL_TEMPLATE = "patient_access_otp"
# The ONE answer `request-otp` ever gives: true whether or not the address, the clinic or
# the channel exist, so the route cannot be used to discover any of them.
_OTP_REQUEST_MESSAGE = "Se esse e-mail puder entrar por aqui, enviamos um código para ele."
# Same message for a wrong, expired, used or never-issued code.
_OTP_INVALID = "Código inválido ou expirado"
_REAUTH_REQUIRED = "reauthentication_required"
_SIBLING_NOT_FOUND = "sibling_not_found"
# One answer for an unparseable invite, an unknown clinic and a clinic with the channel off.
_INVITE_NOT_FOUND = "clinic_invite_not_found"
# The pending visit has no address yet: secretarIA has not claimed one over the internal leg.
# Named, not generic, because this is the one refusal a CLIENT can act on - it means "ask for
# the e-mail in the chat first", not "you are not allowed".
_PENDING_EMAIL_MISSING = "pending_email_missing"


def _bearer_value(authorization: str | None) -> str | None:
    if not authorization or not authorization.lower().startswith("bearer "):
        return None
    return authorization[7:].strip()


async def _authenticate_patient(
    authorization: str | None, session: AsyncSession
) -> tuple[MessagePatient, MessagePatientSession] | None:
    """The live clinic identity + session row behind a CLINIC token, or `None`.

    All fail-closed and indistinguishable to the caller:

    1. the token decodes with exactly `scope=patient_message` and names `sub`, `tenant_id`,
       `sid` and `login_sid` (an account token, a staff token or a pre-`sid` token fail);
    2. the row `sid` names is live, and so is `login_sid`'s when they differ — so a logout
       ends this leg too (OWASP ASVS 5.0 7.4.1);
    3. the identity exists with the token's tenant, re-read from the row, never trusted from
       the claim;
    4. the identity belongs to the row's account. A row from before the account model that no
       request has attached yet is instead bound to exactly the identity it was issued for.
    """
    token = _bearer_value(authorization)
    if token is None:
        return None
    claims = decode_patient_token(token)
    if claims is None:
        return None
    try:
        patient_ref = UUID(str(claims["sub"]))
        tenant_id = UUID(str(claims["tenant_id"]))
        session_id = UUID(str(claims["sid"]))
        login_session_id = UUID(str(claims["login_sid"]))
    except (ValueError, KeyError):
        return None

    row = await patient_access.find_live_session(session, session_id)
    if row is None:
        return None
    patient = await session.get(MessagePatient, patient_ref)
    if patient is None or patient.tenant_id != tenant_id:
        return None
    if row.account_id is not None:
        if patient.account_id != row.account_id:
            return None
    elif row.patient_id != patient.id or row.tenant_id != tenant_id:
        return None
    if login_session_id != session_id and (
        await patient_access.find_live_session(session, login_session_id) is None
    ):
        return None
    return patient, row


async def _authenticate_account(
    authorization: str | None, session: AsyncSession
) -> tuple[MessagePatientAccount, MessagePatientSession] | None:
    """The account + login row behind an ACCOUNT token, or `None` (a clinic token fails)."""
    token = _bearer_value(authorization)
    if token is None:
        return None
    claims = decode_patient_account_token(token)
    if claims is None:
        return None
    try:
        account_id = UUID(str(claims["sub"]))
        session_id = UUID(str(claims["sid"]))
    except (ValueError, KeyError):
        return None
    row = await patient_access.find_live_session(session, session_id)
    if row is None or row.account_id != account_id:
        return None
    account = await session.get(MessagePatientAccount, account_id)
    if account is None:
        return None
    return account, row


def _expired_patient_cookie_headers() -> dict[str, str]:
    """The `Set-Cookie` that deletes the patient cookie, as raise-able headers.

    FastAPI discards the injected `Response` when a route RAISES, so a rejection that must
    also expire the cookie carries the header on the `HTTPException` itself.
    """
    probe = Response()
    clear_patient_session_cookie(probe)
    return {"set-cookie": probe.headers["set-cookie"]}


async def get_current_patient(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> MessagePatient:
    """Turn a CLINIC token into its live `MessagePatient`, or 401.

    The tenant every thread route acts on is the one returned here — derived from the
    validated token and its rows, never from a header, a query, a cookie or a body.
    """
    if _bearer_value(authorization) is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    found = await _authenticate_patient(authorization, session)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    return found[0]


async def get_current_patient_login(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> tuple[MessagePatient, MessagePatientSession]:
    """`get_current_patient` plus the row its token is bound to (the transition confirm)."""
    if _bearer_value(authorization) is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    found = await _authenticate_patient(authorization, session)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    return found


async def get_current_account(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> tuple[MessagePatientAccount, MessagePatientSession]:
    """Turn an ACCOUNT token into its account + login row, or 401."""
    if _bearer_value(authorization) is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    found = await _authenticate_account(authorization, session)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    return found


# --- The PENDING visit: chat first, e-mail later, code last (2026-09-16) -------------------
#
# A FOURTH surface next to the account's three, and the owner's flow is what forces it:
#
#     link -> chat -> e-mail (typed in the conversation) -> LGPD -> REAL appointment -> code
#
# Every step before the last one happens with nothing proven. The routes below are therefore
# the only ones in this module that a stranger can reach with no credential at all, and each
# one is narrowed by something other than authentication:
#
#   * `POST /clinics/lookup`  reads nothing but three fields the invite link already implies;
#   * `POST /pending`         writes, so it is the tightest per-IP budget in the file;
#   * `POST /pending/request-otp` and `/pending/verify-otp` need a pending token AND an address
#     this repo received from secretarIA, never from the caller.
#
# What a pending token CANNOT do is as important as what it can: it is refused by
# `decode_patient_token` and `decode_patient_account_token`, so it opens no account route, adds
# no clinic, and reaches exactly one tenant — the one whose link minted it.


async def _authenticate_pending(
    authorization: str | None, session: AsyncSession
) -> tuple[MessagePatient, MessagePendingSession] | None:
    """The live identity + visit behind a PENDING token, or `None`. All failures alike.

    Mirrors `_authenticate_patient` step for step, against the OTHER row type:

    1. the token decodes with exactly `scope=patient_pending` and names `sub`, `tenant_id`, `sid`;
    2. the `message_pending_sessions` row `sid` names is live — not expired, not revoked, and
       not already turned into an account login (`_pending_is_live`);
    3. the row's handle and clinic MATCH the claims, re-read from the row rather than trusted;
    4. the identity exists with that clinic.
    """
    token = _bearer_value(authorization)
    if token is None:
        return None
    claims = decode_patient_pending_token(token)
    if claims is None:
        return None
    try:
        patient_ref = UUID(str(claims["sub"]))
        tenant_id = UUID(str(claims["tenant_id"]))
        pending_id = UUID(str(claims["sid"]))
    except (ValueError, KeyError):
        return None

    row = await patient_access.find_live_pending(session, pending_id)
    if row is None or row.patient_id != patient_ref or row.tenant_id != tenant_id:
        return None
    patient = await session.get(MessagePatient, patient_ref)
    if patient is None or patient.tenant_id != tenant_id:
        return None
    return patient, row


async def get_thread_identity(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> tuple[MessagePatient, bool]:
    """The identity behind EITHER a clinic token or a pending token, and which one it was.

    The thread routes take both because a thread is the one thing both populations do: a
    logged-in patient of a clinic, and a visitor still in the conversation that will become
    one. Everything those routes need — `tenant_id` and the handle — comes off the identity
    either way, and neither token can name a clinic it was not minted for.

    The flag is `True` for a clinic token. Pending credentials have tighter relay budgets.

    Order matters only for cost: a clinic token is the common case, and a pending token fails
    `decode_patient_token` without a query.
    """
    if _bearer_value(authorization) is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    found = await _authenticate_patient(authorization, session)
    if found is not None:
        return found[0], True
    pending = await _authenticate_pending(authorization, session)
    if pending is not None:
        return pending[0], False
    raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")


async def get_thread_patient(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> MessagePatient:
    """`get_thread_identity` without the flag — what every thread route but the upload needs."""
    patient, _ = await get_thread_identity(authorization, session)
    return patient


async def get_current_pending(
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> tuple[MessagePatient, MessagePendingSession]:
    """Turn a PENDING token into its identity + visit, or 401 (a clinic token is refused)."""
    if _bearer_value(authorization) is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing bearer token")
    found = await _authenticate_pending(authorization, session)
    if found is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    return found


def _clinic_session(
    patient: MessagePatient, tenant: Tenant, login_session_id: UUID
) -> ClinicSessionOut:
    """A clinic token bound to the login row (`sid` = `login_sid`): no row per clinic."""
    return ClinicSessionOut(
        access_token=create_patient_token(
            tenant_id=str(patient.tenant_id),
            patient_ref=str(patient.id),
            session_id=str(login_session_id),
            login_session_id=str(login_session_id),
        ),
        expires_in=get_settings().PATIENT_TOKEN_EXPIRE_MINUTES * 60,
        tenant_id=patient.tenant_id,
        clinic_name=tenant.clinic_name,
        patient_ref=patient.id,
    )


async def _account_body(
    session: AsyncSession,
    account: MessagePatientAccount,
    login_session_id: UUID,
    opened_at: MessagePatient | None,
    *,
    invited_tenant_id: UUID | None = None,
    for_refresh: bool = False,
) -> PatientAccountOut:
    """`verify-otp`'s and `refresh`'s body: the account token and one token per clinic.

    The transition fields are filled for the portal deployed on 2026-09-14. Their top-level
    clinic is the one the login came in through — the SAME on every renewal, which that
    portal requires (it drops an account whose login clinic changes) — even if that clinic
    has since switched the channel off, as the pre-account refresh did. A login opened by
    e-mail alone names the clinic it was pinned to (`login_clinic`), and nothing while the
    account has none — never "the first by name", which moves when a clinic is added.
    """
    rows = await patient_access.account_clinics(session, account)
    clinics = [_clinic_session(patient, tenant, login_session_id) for patient, tenant in rows]
    primary: ClinicSessionOut | None = None
    if opened_at is not None:
        primary = next((c for c in clinics if c.tenant_id == opened_at.tenant_id), None)
        if primary is None:
            tenant = await session.get(Tenant, opened_at.tenant_id)
            if tenant is not None:
                primary = _clinic_session(opened_at, tenant, login_session_id)

    body = PatientAccountOut(
        account_token=create_patient_account_token(
            account_id=str(account.id), session_id=str(login_session_id)
        ),
        expires_in=get_settings().PATIENT_TOKEN_EXPIRE_MINUTES * 60,
        clinics=clinics,
        invited_tenant_id=invited_tenant_id,
        sibling_candidates=[
            SiblingCandidateOut(tenant_id=c.tenant_id, clinic_name=c.clinic_name)
            for c in clinics
            if primary is None or c.tenant_id != primary.tenant_id
        ],
        linked_sessions=clinics if for_refresh else [],
    )
    if primary is not None:
        body.access_token = primary.access_token
        body.tenant_id = primary.tenant_id
        body.patient_ref = primary.patient_ref
        body.clinic_name = primary.clinic_name
    return body


@router.post(
    "/request-otp",
    response_model=MessageOut,
    summary="E-mail a login code to a patient",
    description=(
        "Sends a short code to the address. ALWAYS returns the same 200 body. With the "
        "deprecated `tenant_id`, the code is sent only while that clinic has the channel on."
    ),
    responses={429: {"description": "Rate limited (per-IP and per-address budgets)."}},
)
async def request_otp(
    payload: OtpRequestIn,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> MessageOut:
    """Begin the login of the ACCOUNT.

    The per-IP bucket protects the service. Issuance reserves the durable inbox budget.
    """
    address = patient_access.normalize_email(payload.email)
    if not _ip_limiter.allow(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")

    if payload.tenant_id is not None and (
        await patient_access.channel_open_tenant(session, payload.tenant_id) is None
    ):
        # The pre-account body keeps its old gate: no clinic on the channel, no code.
        logger.info("patient_otp_requested_no_channel")
        return MessageOut(detail=_OTP_REQUEST_MESSAGE)

    raw = request.cookies.get(_OTP_BROWSER_COOKIE) or generate_refresh_token()
    try:
        code = await patient_access.issue_account_otp(session, address, f"browser:{raw}")
    except patient_access.OtpRateLimited:
        return MessageOut(detail=_OTP_REQUEST_MESSAGE)
    response.set_cookie(
        _OTP_BROWSER_COOKIE,
        raw,
        max_age=get_settings().PATIENT_OTP_EXPIRE_MINUTES * 60,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )
    # Fail-soft and AFTER the response (TASK-056): brain-api's own SMTP takes seconds, and
    # an in-request send would let timing tell which branch mailed.
    background.add_task(
        mailer.send_email,
        address,
        _OTP_EMAIL_TEMPLATE,
        {"code": code, "ttl_minutes": get_settings().PATIENT_OTP_EXPIRE_MINUTES},
    )
    logger.info("patient_otp_requested", with_clinic=payload.tenant_id is not None)
    return MessageOut(detail=_OTP_REQUEST_MESSAGE)


@router.post(
    "/verify-otp",
    response_model=PatientAccountOut,
    summary="Exchange a code for the patient's account session",
    responses={
        400: {"description": "Unknown, wrong, expired or already-used code."},
        422: {"description": "Malformed body, or both `invite` and `tenant_id`."},
        429: {"description": "Rate limited (per-IP verify budget)."},
    },
)
async def verify_otp(
    payload: OtpVerifyIn,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> PatientAccountOut:
    """Burn the code, open (or create) the account, add the invited clinic, open the session.

    - `invite` (the clinic's link, code or UUID): the first contact through a clinic's link —
      the account comes back with that clinic in it, in one request. An invite that names
      nothing usable does not fail a correct code; `invited_tenant_id` is just null.
    - deprecated `tenant_id`: the portal deployed on 2026-09-14. Login + invite of that
      clinic, and — as before — a clinic without the channel fails with the code's 400,
      checked BEFORE the code is spent.

    Both legs of the session are issued here: the opaque revocable token as the HttpOnly
    cookie, the short tokens in the body for the client to hold IN MEMORY.
    """
    if not _verify_limiter.allow(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")

    legacy_clinic: Tenant | None = None
    if payload.tenant_id is not None:
        legacy_clinic = await patient_access.channel_open_tenant(session, payload.tenant_id)
        if legacy_clinic is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, _OTP_INVALID)

    raw = request.cookies.get(_OTP_BROWSER_COOKIE)
    if not await patient_access.verify_account_otp(
        session, payload.email, payload.code, scope=f"browser:{raw}" if raw else None
    ):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _OTP_INVALID)
    account = await patient_access.open_account(session, payload.email)

    clinic = legacy_clinic
    if clinic is None and payload.invite is not None:
        clinic = await patient_access.resolve_invite(session, payload.invite)
    invited = (
        await patient_access.add_clinic(session, account, clinic) if clinic is not None else None
    )
    # The clinic the transition fields name for this login, pinned at insert for its whole
    # life: the one it came in through, else the account's first at this moment.
    opened_at = invited
    if opened_at is None:
        existing = await patient_access.account_clinics(session, account)
        opened_at = existing[0][0] if existing else None

    raw_session, session_id = await patient_access.issue_patient_session(
        session, account, opened_at=opened_at
    )
    set_patient_session_cookie(response, raw_session)
    # The clinic it came in through, if any — never the address, never the account.
    logger.info(
        "patient_session_issued",
        tenant_id=str(invited.tenant_id) if invited is not None else None,
        invite_sent=payload.invite is not None or payload.tenant_id is not None,
    )
    return await _account_body(
        session,
        account,
        session_id,
        opened_at,
        invited_tenant_id=invited.tenant_id if invited is not None else None,
    )


@router.post(
    "/refresh",
    response_model=PatientAccountOut,
    summary="Renew the patient session silently — no code, no prompt",
    description=(
        "Reads the `__Host-patient_session` cookie and answers with a fresh account token "
        "and one token per clinic of the account. The cookie is rotated and its lifetime "
        "slides forward; presenting the value it replaced after a short grace window ends "
        "the whole account (reuse signal)."
    ),
    responses={
        401: {
            "description": (
                "No patient cookie, or one that is unknown, expired, revoked or reused. "
                "A rejected cookie is also expired in the browser."
            )
        },
        403: {"description": "Cookie presented without X-Brain-Client (CSRF guard)."},
    },
)
async def refresh(
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> PatientAccountOut:
    """The silent renewal behind "opened the portal, already logged in".

    The cookie is the ONLY credential here, so `require_client_header` runs BEFORE the value
    is spent (auth-jwt-multitenant). What comes back is the account and EVERY clinic in it
    (`clinics`, and `linked_sessions` for the transition portal) — never a clinic the
    account does not have.
    """
    raw = read_patient_session_cookie(request)
    if raw is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing patient session")
    require_client_header(request)

    renewal = await patient_access.rotate_patient_session(session, raw)
    if renewal is None:
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED,
            "Invalid or expired session",
            headers=_expired_patient_cookie_headers(),
        )
    if renewal.new_raw_token is not None:
        set_patient_session_cookie(response, renewal.new_raw_token)

    opened_at = await patient_access.login_clinic(session, renewal.row, renewal.account)
    body = await _account_body(
        session, renewal.account, renewal.row.id, opened_at, for_refresh=True
    )
    # Counts only — never the address, never a token.
    logger.info(
        "patient_session_refreshed",
        rotated=renewal.new_raw_token is not None,
        clinic_count=len(body.clinics),
    )
    return body


@router.post(
    "/logout",
    response_model=MessageOut,
    summary="End the patient session — the whole account when a bearer is sent",
)
async def logout(
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> MessageOut:
    """Revoke server-side sessions and clear the cookie. Always 200.

    - WITH a valid account token or clinic token: the whole ACCOUNT ends — every live
      session, at every clinic, on every device (`revoke_account_sessions`).
    - WITHOUT one: only the session in this browser's cookie, and with it every token of
      that login (they all name its row).

    Never refused, and no CSRF header: the worst a forged logout achieves is signing someone
    out. ORDER MATTERS: the bearer is resolved BEFORE the cookie's row is revoked — they
    usually name the same row, and revoking first would shrink an account logout into a
    device logout.
    """
    # The address behind whichever valid bearer came — account or clinic token — read off
    # the authenticated row, never from the request. Nothing is created or adopted on the
    # way out.
    address: str | None = None
    account_login = await _authenticate_account(authorization, session)
    if account_login is not None:
        address = account_login[0].email
    else:
        clinic_login = await _authenticate_patient(authorization, session)
        if clinic_login is not None:
            address = clinic_login[0].email

    raw = read_patient_session_cookie(request)
    if raw:
        cookie_row = await patient_access.find_patient_session(session, raw)
        if cookie_row is not None:
            await patient_access.revoke_patient_session(session, cookie_row)

    if address is not None:
        count = await patient_access.revoke_account_sessions(session, address)
        logger.info("patient_account_sessions_revoked", count=count)
        clear_patient_pending_cookie(response)
    clear_patient_session_cookie(response)
    return MessageOut(detail="Sessão encerrada")


@router.post(
    "/clinics",
    response_model=ClinicSessionOut,
    summary="Add a clinic to the account by its link, short code or id — no code needed",
    description=(
        "The patient opened another clinic's link, or pasted its link or code. Needs the "
        "ACCOUNT token. Idempotent: a clinic already in the account answers with its session "
        "and records nothing new."
    ),
    responses={
        401: {"description": "Missing or invalid account token (a clinic token is refused)."},
        404: {"description": "No usable clinic — one answer for every reason."},
        422: {"description": "Empty, oversized or extra fields."},
        429: {"description": "Rate limited (per-account budget)."},
    },
)
async def add_clinic_by_invite(
    payload: ClinicInviteIn,
    background_tasks: BackgroundTasks,
    login: tuple[MessagePatientAccount, MessagePatientSession] = Depends(get_current_account),
    session: AsyncSession = Depends(get_session),
) -> ClinicSessionOut:
    """Increment the account with the clinic the invite names.

    No code and no recent-login window, by the owner's decision ("apenas incrementar"). The
    risk accepted, stated: whoever holds a live account token (30 minutes, page memory) can
    add clinics to that account and receive their tokens — the same reach page memory
    already has, since every clinic token of the account lives there too, and nothing
    outside that account becomes readable. The inbox was proven by the login's code.

    THE SECOND GREETING TRIGGER (TASK-003 §2, correction of 2026-09-19). The owner asked for
    the automation to speak first to a patient who is new **to the clinic**, not new to the
    Portal — and that patient arrives HERE, not at `/pending`: they already have an account,
    and opening a new clinic's link adds it to that account. Gating this on "was the clinic
    actually new" is deliberately NOT done: the honest answer is not "is the row new" (the
    identity may predate this account) but "does a conversation with a message exist", which
    only secretarIA knows. It owns that answer and returns `exists` without sending anything,
    so the greeting stays single without a second, drifting copy of the rule living here.
    """
    account, login_row = login
    login_session_id = login_row.id
    if not _link_limiter.allow(str(account.id)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    clinic = await patient_access.resolve_invite(session, payload.invite)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _INVITE_NOT_FOUND)
    patient = await patient_access.add_clinic(session, account, clinic)
    if patient is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _INVITE_NOT_FOUND)
    if login_row.patient_id is None:
        # A login opened by e-mail alone names its first clinic from now on (`login_clinic`).
        await patient_access.pin_login_clinic(session, login_session_id, patient)
    # After `add_clinic`, which commits. No `product` to honour: this route carries no link
    # parameter, so the portal lands on whatever tab `default_product` names.
    ent = await resolve_entitlement(session, clinic.id)
    _greet_if_secretaria(
        background_tasks,
        ent,
        tenant_id=clinic.id,
        patient_ref=patient.id,
        patient_name=patient.name,
    )
    _open_if_precheck(background_tasks, ent, tenant_id=clinic.id, patient_ref=patient.id)
    return _clinic_session(patient, clinic, login_session_id)


# --- The account card (TASK-113, tasks/TASK-113/CONTRACT.md B1-B4) --------------------------
#
# The patient reads and edits the account's own name and e-mail. ACCOUNT token only: a clinic
# token names one clinic's identity, and these change every clinic of the account at once.
# The e-mail moves in two steps — a code mailed to the NEW address, bound to this account
# (`email-change:<account_id>`, never a login scope) — and only the second step can refuse an
# address in use, so the first one cannot be used to learn which addresses have accounts.

_EMAIL_CHANGE_TEMPLATE = "patient_email_change_code"
_EMAIL_CHANGE_REQUEST_MESSAGE = "Se esse e-mail puder ser usado, enviamos um código para ele."
_EMAIL_UNCHANGED = "email_unchanged"
_EMAIL_IN_USE = "email_in_use"
_ACCOUNT_WITHOUT_CLINIC = "account_without_clinic"


async def _switch_to_account(
    session: AsyncSession,
    response: Response,
    address: str,
) -> PatientEmailChangeOut:
    """Open a login of the account that owns `address` in this browser (cookie only: the client
    reloads and renews through `/refresh`, as after any login).

    The current login is NOT revoked here: the page still open keeps polling with its short tokens
    until the patient reads the notice and reloads — revoking now would throw them out to "session
    expired" first. Its cookie is replaced, so that login can never be renewed; its tokens die on
    their own short expiry."""
    other = await patient_access.open_account(session, address)
    clinics = await patient_access.account_clinics(session, other)
    raw_session, _ = await patient_access.issue_patient_session(
        session, other, opened_at=clinics[0][0] if clinics else None
    )
    set_patient_session_cookie(response, raw_session)
    logger.info("patient_account_email_change_switched", clinic_count=len(clinics))
    profile = await _profile(session, other)
    return PatientEmailChangeOut(**profile.model_dump(), switched_account=True)


async def _profile(
    session: AsyncSession, account: MessagePatientAccount
) -> PatientAccountProfileOut:
    return PatientAccountProfileOut(
        email=account.email,
        name=await patient_access.account_display_name(session, account.id),
    )


async def _schedule_patient_push(
    session: AsyncSession,
    background_tasks: BackgroundTasks,
    refs: list[tuple[UUID, UUID]],
    *,
    name: str | None = None,
    email: str | None = None,
) -> None:
    """After the commit: tell secretarIA of each clinic that offers it (CONTRACT.md A1).

    Background tasks run after the answer is written, so a slow or failing secretarIA neither
    delays nor undoes the change (`update_patient` never raises and logs without PII). A
    clinic whose channel is off or that has no secretarIA is skipped: nothing there to update.
    """
    for tenant_id, patient_id in refs:
        ent = await resolve_entitlement(session, tenant_id)
        if message_switchboard.PRODUCT_SECRETARIA not in message_switchboard.available_products(
            ent
        ):
            continue
        background_tasks.add_task(
            message_switchboard.update_patient,
            tenant_id=tenant_id,
            patient_ref=str(patient_id),
            name=name,
            email=email,
        )


@router.get(
    "/account",
    response_model=PatientAccountProfileOut,
    summary="The patient's own account: e-mail and the most recent name",
    responses={
        401: {"description": "Missing or invalid account token (a clinic token is refused)."}
    },
)
async def get_account(
    login: tuple[MessagePatientAccount, MessagePatientSession] = Depends(get_current_account),
    session: AsyncSession = Depends(get_session),
) -> PatientAccountProfileOut:
    account, _ = login
    return await _profile(session, account)


@router.patch(
    "/account/name",
    response_model=PatientAccountProfileOut,
    summary="Rename the patient at every clinic of the account",
    description=(
        "Trimmed and inner whitespace collapsed; 1-120 characters. Written on every clinic "
        "identity of the account, then pushed to secretarIA of each clinic that offers it "
        "(after the answer; a failed push does not undo the change)."
    ),
    responses={
        401: {"description": "Missing or invalid account token (a clinic token is refused)."},
        409: {"description": "`account_without_clinic`: no clinic to keep a name on."},
        422: {"description": "Empty, over 120 characters, control characters, extra fields."},
    },
)
async def change_account_name(
    payload: PatientAccountNameIn,
    background_tasks: BackgroundTasks,
    login: tuple[MessagePatientAccount, MessagePatientSession] = Depends(get_current_account),
    session: AsyncSession = Depends(get_session),
) -> PatientAccountProfileOut:
    account, _ = login
    refs = await patient_access.set_account_name(session, account, payload.name)
    if not refs:
        raise HTTPException(status.HTTP_409_CONFLICT, _ACCOUNT_WITHOUT_CLINIC)
    await _schedule_patient_push(session, background_tasks, refs, name=payload.name)
    return await _profile(session, account)


@router.post(
    "/account/email/request-code",
    response_model=MessageOut,
    summary="E-mail a confirmation code to the NEW address of the account",
    description=(
        "ALWAYS the same 200 body for a new address, whether or not it can be used: an "
        "address in use is refused only by `PATCH /account/email`. The code is bound to this "
        "account and never opens a login."
    ),
    responses={
        401: {"description": "Missing or invalid account token (a clinic token is refused)."},
        422: {"description": "Malformed address, or `email_unchanged` (the current address)."},
        429: {"description": "Rate limited (per-IP and per-account budgets)."},
    },
)
async def request_email_change_code(
    payload: PatientEmailChangeRequestIn,
    request: Request,
    background: BackgroundTasks,
    login: tuple[MessagePatientAccount, MessagePatientSession] = Depends(get_current_account),
    session: AsyncSession = Depends(get_session),
) -> MessageOut:
    account, _ = login
    address = patient_access.normalize_email(payload.email)
    if address == account.email:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, _EMAIL_UNCHANGED)
    if not _ip_limiter.allow(client_ip(request)) or not _link_limiter.allow(
        f"email-change:{account.id}"
    ):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    try:
        code = await patient_access.issue_email_change_otp(session, account.id, address)
    except patient_access.OtpRateLimited:
        return MessageOut(detail=_EMAIL_CHANGE_REQUEST_MESSAGE)
    # After the response, like the login code: timing must not tell which branch mailed.
    background.add_task(
        mailer.send_email,
        address,
        _EMAIL_CHANGE_TEMPLATE,
        {"code": code, "ttl_minutes": get_settings().PATIENT_OTP_EXPIRE_MINUTES},
    )
    return MessageOut(detail=_EMAIL_CHANGE_REQUEST_MESSAGE)


@router.patch(
    "/account/email",
    response_model=PatientEmailChangeOut,
    summary="Move the account to the new address the code was mailed to",
    description=(
        "Spends the code first; then moves the account and every clinic identity of it in one "
        "transaction. Open sessions stay valid. Pushed to secretarIA of each clinic that offers "
        "it after the answer (a failed push does not undo the change). When the address is "
        "ANOTHER account's own, nothing moves: a login of that other account is opened in this "
        "browser (the session cookie is replaced), answered with `switched_account: true` — the "
        "client reloads through `/refresh`. The current tokens are left to expire."
    ),
    responses={
        400: {"description": "Wrong, expired, used or never-issued code (the login's message)."},
        401: {"description": "Missing or invalid account token (a clinic token is refused)."},
        409: {
            "description": "`email_in_use`: another identity's at one of this account's clinics "
            "(not an account of its own). Nothing changed."
        },
        422: {"description": "Malformed body, or `email_unchanged`."},
        429: {"description": "Rate limited (per-IP verify budget)."},
    },
)
async def change_account_email(
    payload: PatientEmailChangeIn,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    login: tuple[MessagePatientAccount, MessagePatientSession] = Depends(get_current_account),
    session: AsyncSession = Depends(get_session),
) -> PatientEmailChangeOut:
    account, _ = login
    address = patient_access.normalize_email(payload.email)
    if address == account.email:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, _EMAIL_UNCHANGED)
    if not _verify_limiter.allow(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    if not await patient_access.verify_email_change_otp(session, account.id, address, payload.code):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _OTP_INVALID)
    try:
        refs = await patient_access.change_account_email(session, account, address)
    except patient_access.EmailOfAnotherAccount:
        # Owner decision (2026-12-06): the code proved this inbox, which is another account's
        # login anyway — enter THAT account; neither account's address changes.
        return await _switch_to_account(session, response, address)
    except patient_access.EmailInUse:
        logger.info("patient_account_email_change_refused", reason=_EMAIL_IN_USE)
        raise HTTPException(status.HTTP_409_CONFLICT, _EMAIL_IN_USE) from None
    await _schedule_patient_push(session, background_tasks, refs, email=address)
    profile = await _profile(session, account)
    return PatientEmailChangeOut(**profile.model_dump())


@router.post(
    "/siblings/{tenant_id}/confirm",
    response_model=ClinicSessionOut,
    deprecated=True,
    summary="TRANSITION ONLY — reopen a clinic that is already in the account",
    description=(
        "For the portal deployed on 2026-09-14, which reopens each `sibling_candidates` entry "
        "marked `already_linked`. Links nothing: a clinic outside the account is a 404. Needs "
        "the login's clinic token AND that login's cookie. Remove with that portal."
    ),
    responses={
        401: {"description": "Invalid token, or a token not bound to this browser's login."},
        404: {"description": "Not a clinic of this account — one answer for every reason."},
        422: {"description": "The body names a different clinic than the path."},
        429: {"description": "Rate limited (per-account budget)."},
    },
)
async def confirm_sibling(
    payload: ConfirmSiblingIn,
    request: Request,
    tenant_id: UUID,
    login: tuple[MessagePatient, MessagePatientSession] = Depends(get_current_patient_login),
    session: AsyncSession = Depends(get_session),
) -> ClinicSessionOut:
    """Hand the transition portal a token for a clinic the account ALREADY has.

    Kept gated as before — the bearer's row must be this browser's cookie row — because a
    clinic token must not become every clinic's token from another device. Nothing new is
    granted, so there is no recent-login window any more.
    """
    if payload.tenant_id != tenant_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "tenant_mismatch")
    _, login_row = login
    raw = read_patient_session_cookie(request)
    cookie_row = await patient_access.find_patient_session(session, raw) if raw else None
    if cookie_row is None or cookie_row.id != login_row.id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, _REAUTH_REQUIRED)
    account = await patient_access.session_account(session, cookie_row)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _SIBLING_NOT_FOUND)
    if not _link_limiter.allow(str(account.id)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    found = await patient_access.account_clinics(session, account, tenant_id)
    if not found:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _SIBLING_NOT_FOUND)
    patient, clinic = found[0]
    return _clinic_session(patient, clinic, login_row.id)


@router.get(
    "/threads",
    response_model=ThreadListOut,
    summary="Which product threads this patient may open",
    responses={401: {"description": "Missing or invalid patient session."}},
)
async def list_threads(
    patient: MessagePatient = Depends(get_thread_patient),
    session: AsyncSession = Depends(get_session),
) -> ThreadListOut:
    """Exactly `EntitlementOut.products` intersected with `channels.brain_message`.

    An EMPTY list, not a 403, when the channel is off: the patient holds a valid session and
    the honest answer is "there is nothing here". The 403 lives on the per-thread routes.
    """
    ent = await resolve_entitlement(session, patient.tenant_id)
    products = message_switchboard.available_products(ent)
    logger.info(
        "patient_threads_listed",
        tenant_id=str(patient.tenant_id),
        count=len(products),
    )
    return ThreadListOut(data=[ThreadOut(product=p, clinic_name=ent.clinic_name) for p in products])


# --- Sending: JSON (text) or multipart (a file), one resource (2026-09-18) ------------------

# Ceiling for a body with no file: the JSON variant, and each text field of the multipart one.
# Generous — the real bounds are the models' (4000 + 200 + 256 characters) — it only keeps a
# body from being read into memory unbounded now that this route reads it itself.
_TEXT_BODY_LIMIT = 64 * 1024
_TEXT_BODY_TIMEOUT_SECONDS = 10
# `PatientAttachmentForm` has three fields; the slack lets an extra one be refused BY NAME
# (the model's 422) instead of by count.
_MAX_FORM_FIELDS = 8
# FastAPI's own words for a body it could not read at all; kept so the answer is unchanged.
_BODY_UNREADABLE = "There was an error parsing the body"

_ATTACHMENT_FORM_SCHEMA = {
    "type": "object",
    "required": ["file"],
    "properties": {
        "file": {
            "type": "string",
            "format": "binary",
            "description": (
                "ONE file: JPEG, PNG, WEBP, GIF or PDF, judged by its content, up to "
                f"{attachments.MAX_ATTACHMENT_BYTES} bytes."
            ),
        },
        **PatientAttachmentForm.model_json_schema()["properties"],
    },
    "additionalProperties": False,
}


class _BodyTooLarge(MultiPartException):
    """Raised from inside the body stream when a request outgrows its cap.

    A `MultiPartException` on purpose: Starlette's parser closes — and so deletes — every
    part it spooled when one escapes it, so an aborted upload leaves nothing behind.
    """


class _CappedReceive:
    """An ASGI `receive` that refuses to deliver more than `limit` body bytes.

    Content-Length is checked before a byte is read, but a chunked body has none: this is
    what bounds that case, WHILE it streams and before the parser spools any of it.
    """

    def __init__(self, receive: Receive, limit: int) -> None:
        self._receive = receive
        self._limit = limit
        self._seen = 0
        self.exceeded = False

    async def __call__(self) -> Message:
        message = await self._receive()
        if message["type"] == "http.request":
            self._seen += len(message.get("body", b""))
            if self._seen > self._limit:
                self.exceeded = True
                raise _BodyTooLarge("request body over the cap")
        return message


def _media_type(request: Request) -> str:
    return request.headers.get("content-type", "").split(";", 1)[0].strip().lower()


def _declared_length(request: Request) -> int | None:
    raw = request.headers.get("content-length")
    if raw is None or not raw.isascii() or not raw.isdecimal():
        return None
    digits = raw.lstrip("0")
    return 10**18 if len(digits) > 18 else int(digits or "0")


def _body_errors(exc: ValidationError) -> RequestValidationError:
    """Pydantic's errors placed under `body`, as FastAPI reports those of a declared body."""
    return RequestValidationError(
        [{**error, "loc": ("body", *error["loc"])} for error in exc.errors(include_url=False)]
    )


async def _read_json_message(request: Request) -> PatientMessageIn:
    """The JSON body, judged exactly as FastAPI judged it while the route still declared it.

    FastAPI's strict content type, rule for rule: an empty body is a missing one, a body that
    is not `application/json` (or `+json`) is not an object, bad JSON is `json_invalid`, and
    every model error sits under `body` — so the JSON client sees the same 422 it always did.
    """
    raw = await _read_capped_text_body(request)
    if not raw:
        raise _missing_body()
    media = _media_type(request)
    is_json = media == "application/json" or (
        media.startswith("application/") and media.endswith("+json")
    )
    if not is_json:
        raise _not_an_object(raw.decode("utf-8", errors="replace"))
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RequestValidationError(
            [
                {
                    "type": "json_invalid",
                    "loc": ("body", exc.pos),
                    "msg": "JSON decode error",
                    "input": {},
                    "ctx": {"error": exc.msg},
                }
            ]
        ) from None
    except (ValueError, RecursionError):
        # Bytes that are no Unicode, a number past Python's digit limit, nesting past the
        # recursion limit: FastAPI answers each with this 400 — never a 500 and a traceback.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _BODY_UNREADABLE) from None
    if data is None:  # JSON `null` is an absent body to FastAPI, and so here
        raise _missing_body()
    if not isinstance(data, dict):  # an array, a string, a number: not an object
        raise _not_an_object(data)
    try:
        return PatientMessageIn.model_validate(data)
    except ValidationError as exc:
        raise _body_errors(exc) from None


async def _read_capped_text_body(request: Request) -> bytes:
    declared = _declared_length(request)
    if declared is not None and declared > _TEXT_BODY_LIMIT:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body_too_large")
    receive = _CappedReceive(request.receive, _TEXT_BODY_LIMIT)
    try:
        async with asyncio.timeout(_TEXT_BODY_TIMEOUT_SECONDS):
            return await Request(request.scope, receive).body()
    except _BodyTooLarge:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "body_too_large") from None
    except TimeoutError:
        raise HTTPException(status.HTTP_408_REQUEST_TIMEOUT, "body_read_timeout") from None
    except ClientDisconnect:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _BODY_UNREADABLE) from None


def _missing_body() -> RequestValidationError:
    return RequestValidationError(
        [{"type": "missing", "loc": ("body",), "msg": "Field required", "input": None}]
    )


def _not_an_object(value: object) -> RequestValidationError:
    return RequestValidationError(
        [
            {
                "type": "model_attributes_type",
                "loc": ("body",),
                "msg": "Input should be a valid dictionary or object to extract fields from",
                "input": value,
            }
        ]
    )


def _attachment_parts(form: FormData) -> tuple[PatientAttachmentForm, UploadFile]:
    """The ONE file part (`file`) and the text fields, the latter judged like the JSON body."""
    items = form.multi_items()
    uploads = [(key, value) for key, value in items if isinstance(value, UploadFile)]
    if len(uploads) != 1 or uploads[0][0] != "file":
        raise attachments.AttachmentRefused(attachments.ATTACHMENT_MALFORMED)
    texts = [(key, value) for key, value in items if isinstance(value, str)]
    if len({key for key, _ in texts}) != len(texts):  # the same field twice
        raise attachments.AttachmentRefused(attachments.ATTACHMENT_MALFORMED)
    try:
        fields = PatientAttachmentForm.model_validate({k: v for k, v in texts if v != ""})
    except ValidationError as exc:
        raise _body_errors(exc) from None
    return fields, uploads[0][1]


async def _relay_attachment(
    request: Request, product: str, patient: MessagePatient, verified: bool
) -> RelayOut:
    """The multipart branch. Every refusal is logged by its CODE, with the clinic and the
    product — never the file's name (patients name files after themselves), never a byte."""
    try:
        return await _checked_relay(request, product, patient, verified)
    except attachments.AttachmentRefused as refused:
        logger.info(
            "patient_attachment_refused",
            tenant_id=str(patient.tenant_id),
            product=product,
            code=refused.code,
        )
        raise HTTPException(refused.status_code, refused.detail) from None


async def _checked_relay(
    request: Request, product: str, patient: MessagePatient, verified: bool
) -> RelayOut:
    """Every cheap refusal first, then the body, then the file itself.

    Cost order: nothing reads a byte of the file until the product takes files and the patient
    still has its own budget. A valid pending upload also spends the client's address budget.
    The size is refused as declared before the body is read, and as streamed while it is
    read. Only then is the file sniffed, checked and relayed — and every part the parser
    finished is closed, which deletes its spool (memory up to 1 MiB, then an anonymous
    temporary file), in `finally` whatever happened. A part it never finished — a truncated
    or broken body — is Starlette's to drop and goes with the garbage collector. Nothing is
    ever kept.
    """
    if (
        product not in message_switchboard.ATTACHMENT_PRODUCTS
        or not get_settings().PATIENT_ATTACHMENTS_ENABLED
    ):
        raise attachments.AttachmentRefused(attachments.ATTACHMENT_UNSUPPORTED_FOR_PRODUCT)
    if not _attachment_limiter.allow(str(patient.id)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    cap = attachments.MAX_ATTACHMENT_BYTES + attachments.MULTIPART_OVERHEAD_BYTES
    declared = _declared_length(request)
    if declared is not None and declared > cap:
        raise attachments.AttachmentRefused(attachments.ATTACHMENT_TOO_LARGE)

    receive = _CappedReceive(request.receive, cap)
    try:
        form = await Request(request.scope, receive).form(
            max_files=1, max_fields=_MAX_FORM_FIELDS, max_part_size=_TEXT_BODY_LIMIT
        )
    except StarletteHTTPException:
        # Starlette answers every parser refusal with a 400 that names its own limits; the
        # patient gets ours instead — 413 for the size cap, one "malformed" for the rest.
        code = (
            attachments.ATTACHMENT_TOO_LARGE
            if receive.exceeded
            else attachments.ATTACHMENT_MALFORMED
        )
        raise attachments.AttachmentRefused(code) from None
    except (ValueError, ClientDisconnect):
        # What Starlette does not translate: python-multipart's own parse errors (a broken
        # part header) and a client that went away mid-body. Malformed, not a 500.
        raise attachments.AttachmentRefused(attachments.ATTACHMENT_MALFORMED) from None
    try:
        fields, upload = _attachment_parts(form)
        head = await upload.read(attachments.SNIFF_BYTES)
        await upload.seek(0)
        checked = attachments.check_attachment(head, upload.size or 0, upload.filename)
        if not verified and not _pending_attachment_limiter.allow(client_ip(request)):
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
        result = await message_switchboard.send_attachment(
            product,
            tenant_id=patient.tenant_id,
            patient_ref=str(patient.id),
            attachment=checked,
            file=upload.file,
            text=fields.text,
            patient_name=fields.patient_name,
            interactive_reply_id=fields.interactive_reply_id,
        )
    finally:
        await form.close()
    logger.info(
        "patient_attachment_relayed",
        tenant_id=str(patient.tenant_id),
        patient_ref=str(patient.id),
        product=product,
        verified=verified,
        content_type=checked.kind.content_type,
        size_bytes=checked.size_bytes,
    )
    return RelayOut(product=product, payload=result, at=datetime.now(UTC))


@router.post(
    "/threads/{product}/messages",
    response_model=RelayOut,
    summary="Send one message on a product thread — text, or a file with an optional caption",
    description=(
        "`application/json` (`PatientMessageIn`) sends text, exactly as before. "
        "`multipart/form-data` sends ONE file in the part `file` plus the same fields as form "
        "fields, `text` becoming an optional caption: JPEG, PNG, WEBP, GIF or PDF judged by "
        "its content, up to 20 MiB, on a product that takes files (secretaria, precheck) — any "
        "patient, clinic or pending token alike. Refusals of a file are 4xx with "
        '`{"detail": {"code", "message"}}` (docs/CHECKPOINT_brain_message_anexos.md).'
    ),
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": PatientMessageIn.model_json_schema()},
                "multipart/form-data": {"schema": _ATTACHMENT_FORM_SCHEMA},
            },
        }
    },
    responses={
        401: {"description": "Missing or invalid patient session."},
        403: {"description": "The clinic does not offer that product on this channel."},
        413: {"description": "The file, or the whole body, is over the ceiling."},
        415: {"description": "The file's real type is not an accepted one."},
        422: {
            "description": (
                "Malformed body; a file whose name contradicts its content; or a conversation "
                "that takes no files (the kill switch off, or a PreCheck clinic without an "
                "exam pipeline)."
            )
        },
        429: {
            "description": (
                "Rate limited: the per-patient upload budget, and for a pending (unverified) "
                "visitor also a valid-upload budget per client address."
            )
        },
        502: {"description": "The product backend failed or is misconfigured."},
        503: {"description": "That product's leg of the mesh is unconfigured or degraded."},
    },
)
async def send_thread_message(
    request: Request,
    response: Response,
    product: str = Path(
        description="secretaria | precheck — chosen by the CLIENT, never inferred."
    ),
    idempotency_key: str | None = Header(
        None,
        alias=idempotency.HEADER,
        description=(
            "Optional. One id per MESSAGE (a UUID), kept across the client's retries: a repeat "
            "within 10 minutes answers the first 200 again, with `Idempotent-Replayed: true`, "
            "and is NOT relayed to the product. Failures are not remembered."
        ),
    ),
    identity: tuple[MessagePatient, bool] = Depends(get_thread_identity),
    session: AsyncSession = Depends(get_session),
) -> RelayOut:
    """Relay to the named product's internal inbound endpoint.

    `tenant_id` and the patient handle come from the SESSION, never from the body or the
    path: there is no input a patient could point at another clinic. `require_product` runs
    BEFORE any upstream call, so an unowned product costs zero network and leaks nothing.

    TWO ENCODINGS OF ONE RESOURCE (2026-09-18). JSON is the original contract, unchanged.
    Multipart is a message WITH a file, relayed as multipart end to end — never base64, which
    would inflate it by a third and force the whole file into memory to re-encode.

    The body is read HERE rather than declared, and that is a security property: FastAPI
    parses a declared body before any dependency runs, so a declared `UploadFile` would let an
    UNAUTHENTICATED caller make this service spool an unbounded upload. Here the session and
    the entitlement are settled before the first byte of the body is read.
    """
    patient, verified = identity
    ent = await resolve_entitlement(session, patient.tenant_id)
    message_switchboard.require_product(ent, product)
    # TASK-042: the patient is sending something (to either product), so this visit is not
    # "only opened the link" any more. Stamped before the relay: a send that fails upstream
    # still means the patient wrote, and keeping the visit is the safe side.
    await patient_access.mark_patient_wrote(session, patient.id)
    # The database is done with — release its connection BEFORE any client-paced I/O. The
    # session's own teardown runs only after the response is sent, so otherwise a patient
    # dribbling a body (or a slow upload on a mobile link) holds a pooled connection all the
    # while, and ~15 of them starve every other route of this service. Nothing here commits:
    # closing ends a read-only transaction, and `patient`'s loaded fields stay readable.
    await session.close()

    key = idempotency_key
    if key is None:  # today's clients: every request is relayed, exactly as before
        return await _relay_send(request, product, patient, verified)
    if not idempotency.is_valid_key(key):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid_idempotency_key")
    # Checked before the body is read: a replayed upload is answered without spooling the file
    # again, and without spending the patient's upload budget a second time.
    result, replayed = await idempotency.patient_sends.run(
        f"{patient.id}:{product}",
        key,
        lambda: _relay_send(request, product, patient, verified),
    )
    if replayed:
        response.headers[idempotency.REPLAYED_HEADER] = "true"
        logger.info("patient_message_replayed", tenant_id=str(patient.tenant_id), product=product)
    return result


async def _relay_send(
    request: Request, product: str, patient: MessagePatient, verified: bool
) -> RelayOut:
    """One real relay of the request's message — text or file — to the product."""
    if _media_type(request) == "multipart/form-data":
        return await _relay_attachment(request, product, patient, verified)

    if not verified and product == message_switchboard.PRODUCT_SECRETARIA:
        _require_pending_secretaria_origin(request)
    if not _message_limiter.allow(str(patient.id)) or (
        not verified and not _pending_message_limiter.allow(str(patient.tenant_id))
    ):
        logger.info("patient_message_throttled", tenant_id=str(patient.tenant_id), product=product)
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    payload = await _read_json_message(request)
    result = await message_switchboard.send_message(
        product,
        tenant_id=patient.tenant_id,
        patient_ref=str(patient.id),
        text=payload.text,
        patient_name=payload.patient_name,
        interactive_reply_id=payload.interactive_reply_id,
    )
    logger.info(
        "patient_message_relayed",
        tenant_id=str(patient.tenant_id),
        patient_ref=str(patient.id),
        product=product,
    )
    return RelayOut(product=product, payload=result, at=datetime.now(UTC))


def _check_pending_turn_budget(patient: MessagePatient, verified: bool) -> None:
    if not verified and (
        not _message_limiter.allow(str(patient.id))
        or not _pending_message_limiter.allow(str(patient.tenant_id))
    ):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")


def _require_pending_secretaria_origin(request: Request) -> None:
    if not _pending_secretaria_origin_limiter.allow(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")


@router.get(
    "/threads/{product}/messages",
    response_model=RelayOut,
    summary="Read the recent window or an older page of one product thread",
    responses={
        401: {"description": "Missing or invalid patient session."},
        403: {"description": "The clinic does not offer that product on this channel."},
        422: {"description": "Invalid before/limit, or since and before used together."},
        502: {"description": "The product backend failed or is misconfigured."},
        503: {"description": "That product's leg of the mesh is unconfigured or degraded."},
    },
)
async def poll_thread_messages(
    response: Response,
    product: str = Path(description="secretaria | precheck."),
    since: str | None = Query(
        default=None,
        description=(
            "Cursor, passed to the product verbatim. On secretaria it means rows CHANGED "
            "strictly after this instant — new ones and ones whose delivery state moved — so "
            "the same message may come back on a later poll: upsert by `id`, never append, and "
            "take the next cursor from the largest `updated_at` received."
        ),
    ),
    before: str | None = Query(
        default=None, description="Older messages, strictly before this offset-aware ISO instant."
    ),
    limit: int = Query(default=50, ge=1, le=100, description="secretaria page size (1–100)."),
    patient: MessagePatient = Depends(get_thread_patient),
    session: AsyncSession = Depends(get_session),
) -> RelayOut:
    """Poll the product's transcript for this patient.

    `since` is passed through opaque: each backend defines its own cursor, and re-formatting
    a value this service does not own is how a cursor silently starts skipping a row. Each
    message's delivery state (`status`, `delivered_at`, `read_at`, `updated_at` on secretaria)
    is the product's and passes through as it came (`message_switchboard.list_messages`).
    """
    if before is not None:
        if since is not None:
            raise HTTPException(status_code=422, detail="since_and_before_are_exclusive")
        try:
            instant = datetime.fromisoformat(before.replace("Z", "+00:00"))
            if instant.utcoffset() is None:
                raise ValueError("Offset required")
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="before_requires_offset_aware_iso") from exc
    ent = await resolve_entitlement(session, patient.tenant_id)
    message_switchboard.require_product(ent, product)
    # Release the pooled connection before the upstream hop, same as `send_thread_message`
    # and `mark_thread_read` — this is the MOST called route (every client poll), so holding
    # a connection here for the duration of the upstream request is the fastest way to starve
    # the pool.
    await session.close()

    result = await message_switchboard.list_messages(
        product,
        tenant_id=patient.tenant_id,
        patient_ref=str(patient.id),
        since=since,
        before=before,
        limit=limit,
    )
    if product == message_switchboard.PRODUCT_SECRETARIA:
        response.headers["Cache-Control"] = "private, no-store"
    return RelayOut(product=product, payload=result, at=datetime.now(UTC))


@router.get(
    "/insurance-overview",
    response_model=RelayOut,
    summary="The clinic's convenio rules, as the patient may see them",
    description=(
        "TASK-053 (owner decision 2026-10-12). Opened from the convenio list in the Portal "
        "chat: for each convenio the payment text, the clinic's own note on an 'Outro' plan "
        "and whether the Pix deposit applies. The clinic is the session's - no parameter names "
        "it. The payload is secretarIA's, passed through; it never carries ids, doctors or "
        "patient data. Read-only."
    ),
    responses={
        401: {"description": "Missing or invalid patient session."},
        403: {"description": "The clinic does not offer the Secretaria on this channel."},
        502: {"description": "The product backend failed or is misconfigured."},
        503: {"description": "That product's leg of the mesh is unconfigured or degraded."},
    },
)
async def get_insurance_overview(
    patient: MessagePatient = Depends(get_thread_patient),
    session: AsyncSession = Depends(get_session),
) -> RelayOut:
    ent = await resolve_entitlement(session, patient.tenant_id)
    message_switchboard.require_product(ent, message_switchboard.PRODUCT_SECRETARIA)
    # Release the pooled connection before the upstream hop, like the poll.
    await session.close()
    payload = await message_switchboard.insurance_overview(tenant_id=patient.tenant_id)
    return RelayOut(
        product=message_switchboard.PRODUCT_SECRETARIA, payload=payload, at=datetime.now(UTC)
    )


@router.get(
    "/consultation-history",
    response_model=RelayOut,
    summary="The patient's own appointments at the session's clinic",
    description=(
        "TASK-113. Same two sections as the team's conversation panel (`own`, `for_others`), "
        "never restricted. CLINIC token only: the clinic and the patient are the token's, no "
        "parameter names either. The payload is secretarIA's, passed through. Read-only."
    ),
    responses={
        401: {"description": "Missing or invalid clinic token (an account token too)."},
        403: {"description": "The clinic does not offer the Secretaria on this channel."},
        502: {"description": "The product backend failed or is misconfigured."},
        503: {"description": "That product's leg of the mesh is unconfigured or degraded."},
    },
)
async def get_consultation_history(
    patient: MessagePatient = Depends(get_current_patient),
    session: AsyncSession = Depends(get_session),
) -> RelayOut:
    tenant_id, patient_ref = patient.tenant_id, str(patient.id)
    ent = await resolve_entitlement(session, tenant_id)
    message_switchboard.require_product(ent, message_switchboard.PRODUCT_SECRETARIA)
    # Release the pooled connection before the upstream hop, like the poll.
    await session.close()
    payload = await message_switchboard.consultation_history(
        tenant_id=tenant_id, patient_ref=patient_ref
    )
    return RelayOut(
        product=message_switchboard.PRODUCT_SECRETARIA, payload=payload, at=datetime.now(UTC)
    )


@router.post(
    "/threads/{product}/messages/read",
    response_model=RelayOut,
    summary="Mark the clinic's messages on a product thread as read by the patient",
    description=(
        "Called when the portal SHOWS the thread to the patient. Body: exactly one of "
        "`up_to_message_id` (the last message seen) or `up_to` (an offset-aware instant). The "
        "clinic's messages up to that cursor become `lido`; idempotent. The conversation is the "
        "session's own — the body cannot name a clinic or a patient. The payload is the "
        'product\'s `{"marked", "applied"}`; a product without read receipts (precheck) answers '
        '`{"marked": 0, "applied": false}` and changes nothing.'
    ),
    responses={
        401: {"description": "Missing or invalid patient session."},
        403: {"description": "The clinic does not offer that product on this channel."},
        422: {"description": "Not exactly one cursor, a naive `up_to`, or any other field."},
        502: {"description": "The product backend failed or is misconfigured."},
        503: {"description": "That product's leg of the mesh is unconfigured or degraded."},
    },
)
async def mark_thread_read(
    payload: PatientReadMarkIn,
    product: str = Path(description="secretaria | precheck."),
    patient: MessagePatient = Depends(get_thread_patient),
    session: AsyncSession = Depends(get_session),
) -> RelayOut:
    """Relay the patient's read mark, scoped by the SESSION like every thread route.

    `tenant_id` and `external_id` upstream are `patient.tenant_id` and `patient.id` — never
    the body, which `PatientReadMarkIn` keeps closed — so a patient can mark as read only the
    conversation `GET .../messages` would show them. `require_product` first, as everywhere:
    an unowned product costs no network. No limiter of its own, on purpose: it is held to the
    same budget as sending a text message, which has none either (decision 4 of the prompt);
    the upstream write is one idempotent UPDATE, cheaper than the agent turn a send enqueues.
    """
    ent = await resolve_entitlement(session, patient.tenant_id)
    message_switchboard.require_product(ent, product)
    # Release the pooled connection before the upstream hop (up to its timeout) — the portal
    # calls this on every poll that brings something new, see `send_thread_message`.
    await session.close()

    result = await message_switchboard.mark_read(
        product,
        tenant_id=patient.tenant_id,
        patient_ref=str(patient.id),
        up_to_message_id=payload.up_to_message_id,
        up_to=payload.up_to,
    )
    logger.info(
        "patient_thread_read_marked",
        tenant_id=str(patient.tenant_id),
        product=product,
        applied=result.get("applied"),
        marked=result.get("marked"),
    )
    return RelayOut(product=product, payload=result, at=datetime.now(UTC))


@router.post(
    "/threads/{product}/typing",
    response_model=RelayOut,
    summary="The patient is typing (heartbeat)",
    description=(
        "Send every ~3 s while typing, only when the transcript says `accepts_typing`. "
        "Recorded by the product only while a human conducts; `payload.applied` reports it."
    ),
    responses={
        401: {"description": "Missing or invalid patient session."},
        403: {"description": "The clinic does not offer that product on this channel."},
        422: {"description": "A body field was sent."},
        429: {"description": "The pending visitor or clinic has reached its turn budget."},
        502: {"description": "The product backend failed or is misconfigured."},
        503: {"description": "The product's mesh leg is unconfigured or degraded."},
    },
)
async def patient_typing(
    product: str = Path(description="secretaria | precheck | any product the clinic offers."),
    payload: PatientTypingIn | None = None,
    patient: MessagePatient = Depends(get_thread_patient),
    session: AsyncSession = Depends(get_session),
) -> RelayOut:
    ent = await resolve_entitlement(session, patient.tenant_id)
    message_switchboard.require_product(ent, product)
    await session.close()  # release the pooled connection before the upstream hop
    result = await message_switchboard.send_typing(
        product, tenant_id=patient.tenant_id, patient_ref=str(patient.id)
    )
    return RelayOut(product=product, payload=result, at=datetime.now(UTC))


@router.post(
    "/threads/{product}/enter",
    response_model=RelayOut,
    summary="The patient is looking at this conversation (speak first)",
    description=(
        "Call once each time the conversation is shown — page load, refresh, picking the "
        "clinic in the list, the switch to the account after the code. For secretarIA this "
        "asks the automation to speak first: a greeting on an empty thread, or the "
        "context-aware opening (upcoming appointment, the first visit after a consult, the "
        "menu) on one with history. secretarIA alone decides whether anything is due — it "
        "stays silent mid-flow, mid-onboarding and right after the last message — so calling "
        "this on every load is safe. Fire-and-forget: `payload.scheduled` only says the request "
        "was handed on. Other products: nothing is sent and `scheduled` is false."
    ),
    responses={
        401: {"description": "Missing or invalid patient session."},
        403: {"description": "The clinic does not offer that product on this channel."},
        422: {"description": "A body field was sent."},
    },
)
async def enter_thread(
    background_tasks: BackgroundTasks,
    product: str = Path(description="secretaria | precheck | any product the clinic offers."),
    payload: PatientEnterIn | None = None,
    identity: tuple[MessagePatient, bool] = Depends(get_thread_identity),
    session: AsyncSession = Depends(get_session),
) -> RelayOut:
    """The trigger the Portal was missing (owner, 2026-10-05): before it, only a NEW visit
    (`POST /pending`) or a link opened with an account cookie asked secretarIA to speak, so a
    refresh, a clinic picked from the list or a returning account sat on an empty or stale
    thread until the patient typed. Same identity scope as every thread route (the token names
    the clinic and the handle; the body names nothing), and the same background-task discipline
    as `_greet_if_secretaria`: the upstream can never fail or slow this answer.
    """
    patient, verified = identity
    ent = await resolve_entitlement(session, patient.tenant_id)
    message_switchboard.require_product(ent, product)
    scheduled = product == message_switchboard.PRODUCT_SECRETARIA
    if scheduled:
        _check_pending_turn_budget(patient, verified)
        await session.close()
        background_tasks.add_task(
            message_switchboard.open_conversation,
            tenant_id=patient.tenant_id,
            patient_ref=str(patient.id),
            patient_name=patient.name,
            **({"entry_context": payload.entry_context.model_dump(mode="json")}
               if payload is not None and payload.entry_context is not None else {}),
        )
    return RelayOut(product=product, payload={"scheduled": scheduled}, at=datetime.now(UTC))


def _media_headers(media: message_switchboard.MediaStream) -> dict[str, str]:
    """What makes a stored file safe to hand a browser from this origin.

    `nosniff` pins the type the switchboard verified; the CSP sandbox disarms anything active
    should the URL ever be opened as a page; `no-store` keeps a patient's file out of every
    cache on the way and off the browser's disk; CORP stops other sites embedding it. Images
    go `inline`, a PDF as a download. The name is generic on purpose: the real one — which
    may carry PII — is the transcript's `attachment.filename`, and a header is one more
    place it would be copied into logs.
    """
    disposition = "inline" if media.kind.family == "image" else "attachment"
    headers = {
        "Content-Disposition": f'{disposition}; filename="anexo.{media.kind.extension}"',
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "default-src 'none'; sandbox",
        "Cache-Control": "private, no-store",
        "Cross-Origin-Resource-Policy": "same-origin",
    }
    if media.content_length is not None:
        headers["Content-Length"] = str(media.content_length)
    return headers


@router.get(
    "/threads/{product}/media/{message_id}",
    response_class=StreamingResponse,
    summary="Download one file of this patient's own thread",
    description=(
        "Streams the file a transcript message carries (its `attachment.media_path`). Needs "
        "the same bearer as the thread (clinic or pending token), so the browser fetches the "
        "bytes and renders them itself — the URL alone opens nothing. 404 alike for a file "
        "that does not exist and for one of another conversation."
    ),
    responses={
        200: {
            "description": "The file's bytes, typed as verified.",
            "content": {content_type: {} for content_type in attachments.ALLOWED_CONTENT_TYPES},
        },
        401: {"description": "Missing or invalid patient session."},
        403: {"description": "The clinic does not offer that product on this channel."},
        404: {"description": "No such file IN THIS CONVERSATION — one answer for every reason."},
        422: {"description": "A malformed id."},
        502: {"description": "The product backend failed, or answered a type it may not."},
        503: {"description": "That product's leg of the mesh is unconfigured or degraded."},
    },
)
async def get_thread_media(
    product: str = Path(description="secretaria | precheck."),
    message_id: str = Path(
        pattern=attachments.MEDIA_ID_PATTERN,
        description="The `id` of the message that carries the file, as the poll returned it.",
    ),
    patient: MessagePatient = Depends(get_thread_patient),
    session: AsyncSession = Depends(get_session),
) -> StreamingResponse:
    """Stream one attachment back to the patient whose conversation holds it.

    OWNERSHIP IS NEVER DECIDED BY THE ID. The id names a file; whose file it may be is the
    session's clinic and handle, which travel with every upstream request, and the product
    answers 404 unless the message belongs to THAT conversation. Another patient asking for
    the same id gets the very same 404 as an id that never existed — this route never
    confirms a file exists to someone who cannot read it.

    A stream through here, never a signed bucket URL: the portal's CSP is
    `img-src 'self' data:`, so a third-party storage URL would be blocked, and a URL that
    works for whoever holds it is exactly the kind of credential this module avoids. The bytes
    pass through without being written anywhere.
    """
    ent = await resolve_entitlement(session, patient.tenant_id)
    message_switchboard.require_product(ent, product)
    await session.close()  # before the client-paced download — see `send_thread_message`
    media = await message_switchboard.open_media(
        product, tenant_id=patient.tenant_id, patient_ref=str(patient.id), message_id=message_id
    )
    logger.info(
        "patient_media_streamed",
        tenant_id=str(patient.tenant_id),
        product=product,
        content_type=media.kind.content_type,
    )
    return StreamingResponse(
        media.chunks,
        media_type=media.kind.content_type,
        headers=_media_headers(media),
        background=BackgroundTask(media.aclose),
    )


def _options_body(raw: bytes) -> PatientOptionsIn:
    """The options request body, or ONE 422 that names the field at fault and echoes nothing.

    FastAPI's own 422 carries `input` — the rejected value, or the entire body when it is not an
    object. This one carries only our code: `invalid_cursor` / `invalid_options_query` when that
    field is the wrong type, `invalid_options_request` for everything else (not JSON, not an
    object, an unknown key, a `page_size` outside 1-10 or not an integer). Nothing here is logged.
    """
    refused = HTTPException(
        status.HTTP_422_UNPROCESSABLE_ENTITY, message_switchboard.INVALID_OPTIONS_REQUEST
    )
    try:
        parsed: Any = json.loads(raw)
    except (ValueError, RecursionError):
        # Not JSON, not UTF-8 (JSONDecodeError and UnicodeDecodeError are both ValueError), a
        # number past Python's digit limit, or nesting past the recursion limit: one refusal,
        # never a 500 and a traceback (F4 N1).
        raise refused from None
    try:
        return PatientOptionsIn.model_validate(parsed)
    except ValidationError as exc:
        fields = {err["loc"][0] for err in exc.errors(include_input=False) if err["loc"]}
        if "cursor" in fields:
            code = message_switchboard.INVALID_CURSOR
        elif "q" in fields:
            code = message_switchboard.INVALID_OPTIONS_QUERY
        else:
            raise refused from None
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, code) from None


async def _options_raw(request: Request) -> bytes:
    return await _read_capped_text_body(request)


@router.post(
    "/threads/{product}/messages/{message_id}/options",
    response_model=RelayOut,
    summary="One page of the options behind a list card (scroll and search)",
    description=(
        "TASK-082. A Portal list card (services, doctors, convenios) carries its first page and a "
        "`source` pointer; the rest is read here, 10 at a time, by scrolling or by typing a search "
        "that covers the WHOLE list. The card is the `id` the poll returned; which list it is, and "
        "for whom, was fixed server-side when it was written - the browser can name no scope, "
        "clinic or patient, and a `tenant_id`/`external_id` in the query is ignored. 404 "
        "`options_not_found` alike for a card that does not exist, one of another patient or "
        "clinic, one without a pointer, and a product with no paged lists. `cursor` is the "
        "`source.next_cursor` / previous `payload.next_cursor`, opaque - send it back as received. "
        "`q` is composed (NFC), trimmed and at most 40 characters, accents and case are ignored "
        "by the product; an empty `q` is no filter. Everything goes in the JSON body "
        "`{cursor, page_size, q}`, never in the URL: `q` is what the patient typed, and every "
        "proxy on the way logs URLs. Payload: `{items: [{id, title, description}], "
        "next_cursor | null, total}` and nothing else (`total` = rows matching `q`; the fixed "
        "rows of the card are never in `items`). `q` is never stored or logged."
    ),
    # The body is read by hand (see the handler), so FastAPI cannot document it from a parameter.
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": PatientOptionsIn.model_json_schema()}},
        }
    },
    responses={
        401: {"description": "Missing or invalid patient session."},
        403: {"description": "The clinic does not offer that product on this channel."},
        404: {"description": "`options_not_found` - one answer for every reason."},
        408: {"description": "Timed out reading the request body."},
        413: {"description": "Request body over the size limit."},
        422: {
            "description": (
                "`invalid_cursor`, `invalid_options_query` (`q` over 40 characters, or a search "
                "the product refused), `invalid_options_request` (the body is not the shape "
                "above - never echoed), or a bad card id (FastAPI's own list)."
            )
        },
        429: {"description": "Too many requests - per-patient budget."},
        502: {"description": "The product backend failed or is misconfigured."},
        503: {"description": "The product's leg of the mesh is unconfigured or degraded."},
    },
)
async def get_message_options(
    request: Request,
    product: str = Path(description="`secretaria` - the only product with paged lists."),
    message_id: str = Path(
        pattern=attachments.MEDIA_ID_PATTERN,
        description="The `id` of the list card, as the poll returned it.",
    ),
    patient: MessagePatient = Depends(get_thread_patient),
    session: AsyncSession = Depends(get_session),
) -> RelayOut:
    """Relay one page of a list card's options, scoped by the SESSION like every thread route.

    `tenant_id` and `external_id` upstream are `patient.tenant_id` and `patient.id` — nothing the
    browser sent — so secretarIA, which owns the card, answers 404 unless the card was written for
    THIS patient at THIS clinic; this edge cannot see the card, so it never decides ownership, it
    only guarantees the identity that decision is made from.

    The BODY is read and validated by hand, not declared as a parameter, for two reasons: the
    contract names the refusals (`invalid_cursor`, `invalid_options_query`), and FastAPI's own 422
    echoes the rejected `input` back — the offending value, or the whole body for a wrong-shaped
    one — which, for `q`, would put the patient's search text in a response body and in whatever
    records it. Here a body that is not `{cursor?, page_size?, q?}` is one 422 code that names the
    field at fault and nothing it was sent (`_options_body`). An empty `cursor` or `q` is the same
    as an absent one, and nothing about either is logged.

    `q` is composed to NFC FIRST, then trimmed and measured: forty letters written as base letter +
    combining accent are forty letters, not eighty code points, and the product receives the one
    composed form whichever way the keyboard or the OS wrote it.
    """
    if not _options_limiter.allow(str(patient.id)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")

    # Authentication used the session. Release the pooled connection before the client read.
    await session.close()
    body = _options_body(await _options_raw(request))
    cursor, q, page_size = body.cursor, body.q, body.page_size
    if cursor and message_switchboard.OPTIONS_CURSOR.fullmatch(cursor) is None:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, message_switchboard.INVALID_CURSOR
        )
    search = unicodedata.normalize("NFC", q or "").strip()
    if len(search) > message_switchboard.OPTIONS_QUERY_MAX_CHARS:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, message_switchboard.INVALID_OPTIONS_QUERY
        )
    ent = await resolve_entitlement(session, patient.tenant_id)
    message_switchboard.require_product(ent, product)
    if product not in message_switchboard.OPTIONS_PRODUCTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, message_switchboard.OPTIONS_NOT_FOUND)
    # Scroll fires this in bursts: release the pooled connection before the upstream hop.
    await session.close()

    payload = await message_switchboard.list_options(
        product,
        tenant_id=patient.tenant_id,
        patient_ref=str(patient.id),
        message_id=message_id,
        page_size=page_size,
        cursor=cursor or None,
        q=search or None,
    )
    return RelayOut(product=product, payload=payload, at=datetime.now(UTC))


def _greet_if_secretaria(
    background_tasks: BackgroundTasks,
    ent: EntitlementOut,
    *,
    tenant_id: UUID,
    patient_ref: UUID,
    product: str | None = None,
    patient_name: str | None = None,
) -> None:
    """Schedule the clinic's automation to SPEAK FIRST, once this response has been written.

    The owner's requirement (TASK-003 §2): "todo link aberto por um paciente novo da clínica
    (...) é preciso que a nossa automação mande mensagem automaticamente, sem a necessidade do
    paciente mandar a mensagem". Until now a patient who opened a link landed in an EMPTY
    conversation, because secretarIA's conversation is born from an inbound message and there
    was none.

    WHY A BACKGROUND TASK AND NOT AN `await` HERE. Starlette runs it after the response body
    is sent, so the two properties the contract demands are structural rather than hopeful: a
    failure cannot turn this route's `200` into an error (the answer is already gone), and a
    slow or hung secretarIA cannot add a single millisecond the patient can perceive. A short
    timeout would have bounded the damage; it would not have removed it.

    ONLY FOR secretarIA. `product="precheck"` triggers nothing HERE: PreCheck's opening lives in
    `_open_if_precheck` (2026-09-22), through PreCheck's own `/internal/brain-message/open` —
    never through a relayed message the patient did not send, which TASK-003 forbids.

    `product` is the one the LINK named; `None` means the portal will land on
    `default_product(ent)` — the same first-offered tab it renders.

    `patient_name` is the name the ACCOUNT already gave at another of its clinics
    (`add_clinic` copies it onto this identity), so secretarIA greets without asking it again.
    A fresh anonymous visit has none. PII: forwarded, never logged.
    """
    resolved = product or message_switchboard.default_product(ent)
    if resolved != message_switchboard.PRODUCT_SECRETARIA:
        return
    background_tasks.add_task(
        message_switchboard.open_conversation,
        tenant_id=tenant_id,
        patient_ref=str(patient_ref),
        patient_name=patient_name,
    )


def _open_if_precheck(
    background_tasks: BackgroundTasks,
    ent: EntitlementOut,
    *,
    tenant_id: UUID,
    patient_ref: UUID,
    product: str | None = None,
) -> None:
    """The PreCheck twin of `_greet_if_secretaria` (2026-09-22): a PreCheck link speaks first.

    PreCheck grew `POST /internal/brain-message/open` (the route the portal hand-off already
    calls), so the limitation `_greet_if_secretaria` documents is lifted for PreCheck through
    that route — never through a fabricated inbound.

    Fires ONLY when the resolved product is PreCheck: an explicit `produto=precheck` link, or a
    clinic whose sole offered product is PreCheck. NEVER on a clinic that offers both and a link
    that names secretarIA or nothing — the portal polls the PreCheck thread in the background on
    the general link and SWITCHES the patient to that tab as soon as it has messages (the
    hand-off reveal). Opening a PreCheck session there would pull a patient who came to book
    away from the booking. Since 2026-10-19 that is the founder's rule for both products ("they
    share the Portal and nothing else"): this is the ONLY automatic PreCheck opening left on the
    Portal — the post-booking hand-off is off (`PORTAL_PRECHECK_HANDOFF_ENABLED`) and the
    secretarIA link never probes or switches.

    Unlike the secretarIA greeting, it also fires on a RESUMED visit: a patient who opened the
    clinic's booking link earlier and now scans its PreCheck QR code resumes the same visit,
    and without this their PreCheck thread would sit empty. PreCheck's `exists` makes a repeat
    cost one round trip and nothing else.
    """
    resolved = product or message_switchboard.default_product(ent)
    if resolved != message_switchboard.PRODUCT_PRECHECK:
        return
    background_tasks.add_task(
        message_switchboard.open_precheck_session,
        tenant_id=tenant_id,
        patient_ref=str(patient_ref),
    )


async def _public_products(session: AsyncSession, tenant_id: UUID) -> PublicProductsOut:
    """The clinic's products AS REACHABLE ON THIS CHANNEL — the same computation as `/threads`.

    `available_products` is deliberately reused rather than reading `ent.products` directly:
    it applies both gates (the product AND `channels.brain_message`), so what a visitor is
    offered before logging in cannot disagree with the tabs they get after.
    """
    ent = await resolve_entitlement(session, tenant_id)
    offered = set(message_switchboard.available_products(ent))
    return PublicProductsOut(
        secretaria=message_switchboard.PRODUCT_SECRETARIA in offered,
        precheck=message_switchboard.PRODUCT_PRECHECK in offered,
    )


@router.post(
    "/clinics/lookup",
    response_model=ClinicPublicOut,
    summary="What a clinic offers on this channel — before any login",
    description=(
        "Resolves the clinic's link, short code or id and answers with its name and the "
        "products reachable on the Brain-Message channel. No session, no e-mail, no code: it "
        "is what the portal needs to render the secretarIA/PreCheck toggle on a first visit."
    ),
    responses={
        404: {"description": "No usable clinic — one answer for every reason."},
        429: {"description": "Rate limited (per-IP budget)."},
    },
)
async def lookup_clinic(
    payload: ClinicLookupIn,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> ClinicPublicOut:
    """The pre-login half of `GET /entitlements`, narrowed to what a visitor may know.

    Three fields leave: the clinic's id, its name, and two booleans. Plan, status, limits,
    usage and add-ons stay behind the staff token — a visitor has no business reading what a
    clinic pays, and `false` for "never bought" is indistinguishable here from `false` for
    "subscription lapsed", which is the honest answer either way.
    """
    if not _pending_limiter.allow(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    clinic = await patient_access.resolve_invite(session, payload.invite)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _INVITE_NOT_FOUND)
    products = await _public_products(session, clinic.id)
    logger.info("clinic_public_lookup", tenant_id=str(clinic.id))
    return ClinicPublicOut(tenant_id=clinic.id, clinic_name=clinic.clinic_name, products=products)


async def _open_with_account(
    request: Request,
    session: AsyncSession,
    background_tasks: BackgroundTasks,
    clinic: Tenant,
    ent: EntitlementOut,
    products: PublicProductsOut,
    *,
    product: str | None,
) -> PendingSessionOut | None:
    """The clinic's link opened by a browser that ALREADY carries a live account (2026-09-24).

    The owner's decision, closed: "tendo o paciente logado no nosso portal, teria que nem
    perguntar o e-mail, apenas começar a conversa e tal clínica ficará salva no portal desse
    paciente". So no visit is minted, no e-mail is asked, no code is sent: the clinic enters
    the account the way `POST /clinics` puts it there (`add_clinic` — idempotent, the
    `brain_message_channel_access` consent recorded once) and the answer carries an ordinary
    CLINIC token bound to the login row, as any clinic of the account gets from `/refresh`.

    `None` means "no usable account here — carry on as before", for EVERY reason, so a missing,
    expired, revoked or rotated-away cookie leaves the route byte-for-byte what it was:

    * `X-Brain-Client` must be present. The cookie becomes a credential that WRITES (a clinic
      into the account), and a cookie-authenticated write is CSRF-guarded in this repo
      (auth-jwt-multitenant). Without it the cookie is ignored rather than refused — which is
      also what keeps the portal deployed before this change working: it does not send the
      header here and reads `pending_token` unconditionally (the CHECKPOINT has the order).
    * the cookie must name a LIVE login row — `find_patient_session`, the one validator every
      other cookie reader uses (`confirm_sibling`, `logout`): unknown, expired and revoked
      alike. It does not rotate the value: that stays `/refresh`'s job, and a second rotating
      reader would race the portal's single-flight renewal into the reuse detector.
    * the row must belong to an ACCOUNT (`account_id`). A login from before the account model
      joins one only when `/refresh` renews it (`_row_account(adopt=True)`); resolving it here
      by address would be exactly the e-mail match that never grants
      (cross-tenant-account-linking). The portal renews on mount, so in practice it has one.

    What the account can reach is decided by the ROW, never by the request: the body is
    `invite` + `product` (`extra="forbid"`), so there is no field through which one person's
    cookie could name another person's account or identity.

    The greeting is the SAME trigger `POST /clinics` fires, and needs no new contract:
    secretarIA probes `POST /internal/brain-message/pending-identity` before its first turn,
    and an identity `add_clinic` produced carries the proven address, so the probe answers
    `verified` — the branch that goes straight to the main menu instead of asking for an
    e-mail (`_handle_pre_consent_identity` there). A clinic already in the account is
    re-greeted only if its conversation is empty; secretarIA's `exists` owns that answer.
    """
    raw = read_patient_session_cookie(request)
    if raw is None or not has_client_header(request):
        return None
    login_row = await patient_access.find_patient_session(session, raw)
    if login_row is None or login_row.account_id is None:
        return None
    account = await session.get(MessagePatientAccount, login_row.account_id)
    if account is None:
        return None
    # Read before `add_clinic` commits; the instance is not re-read after.
    login_session_id, login_unpinned = login_row.id, login_row.patient_id is None
    # The same per-account budget as `POST /clinics`, for the same reason: this hands out a
    # clinic session without a code. Spent only once the account is authenticated.
    if not _link_limiter.allow(str(account.id)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")

    patient = await patient_access.add_clinic(session, account, clinic)
    if patient is None:
        # An identity of this clinic bound to ANOTHER account — unreachable while the address
        # is unique per account. Declined, not forced: the visit below grants nothing.
        return None
    if login_unpinned:
        # A login opened by e-mail alone names its first clinic from now on (`login_clinic`).
        await patient_access.pin_login_clinic(session, login_session_id, patient)
    _greet_if_secretaria(
        background_tasks,
        ent,
        tenant_id=clinic.id,
        patient_ref=patient.id,
        product=product,
        patient_name=patient.name,
    )
    _open_if_precheck(
        background_tasks, ent, tenant_id=clinic.id, patient_ref=patient.id, product=product
    )

    opened = _clinic_session(patient, clinic, login_session_id)
    # The clinic only — never the handle, the account or the address.
    logger.info("patient_pending_skipped_for_account", tenant_id=str(clinic.id))
    return PendingSessionOut(
        session_kind="account",
        access_token=opened.access_token,
        expires_in=opened.expires_in,
        tenant_id=opened.tenant_id,
        clinic_name=opened.clinic_name,
        patient_ref=opened.patient_ref,
        products=products,
    )


@router.post(
    "/pending",
    response_model=PendingSessionOut,
    summary="Open (or resume) a conversation with no login at all",
    description=(
        "Mints the handle secretarIA and PreCheck will know this visitor by, plus a token "
        "scoped to that one clinic and one HttpOnly cookie so a reload resumes the same "
        "conversation. Presenting a live pending cookie for the SAME clinic resumes it "
        "instead of minting a second one. A live ACCOUNT cookie sent with `X-Brain-Client` "
        "mints no visit at all: the clinic is added to that account and the answer carries "
        '`session_kind: "account"` with a clinic `access_token` instead of `pending_token`.'
    ),
    responses={
        403: {"description": "The clinic does not offer that product on this channel."},
        404: {"description": "No usable clinic — one answer for every reason."},
        429: {"description": "Rate limited (per-IP budget; per-account on the account branch)."},
    },
)
async def open_pending(
    payload: PendingSessionIn,
    request: Request,
    response: Response,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> PendingSessionOut:
    """The door a patient with no account walks through — for EITHER product.

    `product` is checked with `require_product`, the same function the relay uses, so a direct
    PreCheck link to a clinic without PreCheck is refused here rather than at the first
    message. There is deliberately NO booking gate: the owner closed that on 2026-09-16
    ("todos os produtos, sem gate"). Opening PreCheck automatically right after secretarIA
    confirms an appointment stays a proactive behaviour elsewhere — it is not a condition of
    access, and nothing in this file treats it as one.

    NOTHING IS PRE-CREATED UPSTREAM — **except each product's opening**: secretarIA's greeting
    since 2026-09-19, PreCheck's since 2026-09-22 (`_open_if_precheck`, through PreCheck's
    `/internal/brain-message/open`, on a created OR resumed visit — its docstring says why).
    A synthetic patient message is still never relayed. secretarIA's route opens the
    conversation and greets WITHOUT an inbound (`_greet_if_secretaria`), so a patient who opens
    a link is spoken to first instead of landing in an empty thread. It fires only on a CREATED
    visit — a reload that resumes this same visit through the cookie must not produce a second
    greeting — and only when the resolved product is secretarIA.

    A BROWSER THAT IS ALREADY SOMEBODY'S ACCOUNT (2026-09-24) never reaches the visit below:
    `_open_with_account` adds the clinic to that account and answers `session_kind="account"`.
    It wins over a pending cookie, even one for this same clinic — the owner's "nem perguntar
    o e-mail" — and anything short of a live account row plus `X-Brain-Client` falls through
    to exactly the behaviour described here.

    RESUME, AND ITS ONE LIMIT: the cookie holds the most recent visit. Opening a DIFFERENT
    clinic's link replaces it, and the previous conversation stops being reachable from this
    browser (the row itself lives out its expiry). Accepted for this round — holding several
    clinics at once is what the ACCOUNT does, and it needs a proven address to exist.
    """
    if not _pending_limiter.allow(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    clinic = await patient_access.resolve_invite(session, payload.invite)
    if clinic is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, _INVITE_NOT_FOUND)

    ent = await resolve_entitlement(session, clinic.id)
    if payload.product is not None:
        message_switchboard.require_product(ent, payload.product)
    offered = set(message_switchboard.available_products(ent))
    products = PublicProductsOut(
        secretaria=message_switchboard.PRODUCT_SECRETARIA in offered,
        precheck=message_switchboard.PRODUCT_PRECHECK in offered,
    )

    # BEFORE the pending cookie is even read: a browser that already carries a live account
    # never gets a visit minted for it (2026-09-24, `_open_with_account`).
    with_account = await _open_with_account(
        request, session, background_tasks, clinic, ent, products, product=payload.product
    )
    if with_account is not None:
        return with_account

    raw_cookie = read_patient_pending_cookie(request)
    pending = (
        await patient_access.find_pending_by_token(session, raw_cookie) if raw_cookie else None
    )
    patient: MessagePatient | None = None
    if pending is not None and pending.tenant_id == clinic.id:
        patient = await session.get(MessagePatient, pending.patient_id)
    resumed = patient is not None
    if not resumed:
        pending, patient, raw_cookie = await patient_access.open_pending_session(session, clinic)
        set_patient_pending_cookie(response, raw_cookie)
        # AFTER the visit is committed (`open_pending_session` commits), so secretarIA can
        # already read the handle back over its own service leg when it runs.
        _greet_if_secretaria(
            background_tasks,
            ent,
            tenant_id=clinic.id,
            patient_ref=patient.id,
            product=payload.product,
        )
    # Created OR resumed — see `_open_if_precheck` for why a resume counts here.
    _open_if_precheck(
        background_tasks,
        ent,
        tenant_id=clinic.id,
        patient_ref=patient.id,
        product=payload.product,
    )

    # The clinic and whether this was a resume — never the handle, never the address.
    logger.info("patient_pending_opened", tenant_id=str(clinic.id), resumed=resumed)
    try:
        email_claimed = (
            pending.verified_at is not None or await pending_email.read(pending) is not None
        )
    except pending_email.EmailStoreUnavailable:
        # Resuming must not depend on the address store: the row still says an address was
        # given. Asking for or checking a code keeps failing closed.
        email_claimed = pending.email_fingerprint is not None
    return PendingSessionOut(
        session_kind="pending",
        pending_token=create_patient_pending_token(
            tenant_id=str(clinic.id), patient_ref=str(patient.id), session_id=str(pending.id)
        ),
        expires_in=get_settings().PATIENT_TOKEN_EXPIRE_MINUTES * 60,
        tenant_id=clinic.id,
        clinic_name=clinic.clinic_name,
        patient_ref=patient.id,
        products=products,
        email_claimed=email_claimed,
    )


@router.get(
    "/pending/status",
    response_model=PendingProgressOut,
    summary="Read the pending chat's identity step without exposing identity data",
    responses={401: {"description": "Missing or invalid pending token."}},
)
async def pending_status(
    visit: tuple[MessagePatient, MessagePendingSession] = Depends(get_current_pending),
    session: AsyncSession = Depends(get_session),
) -> PendingProgressOut:
    """The typed state the Portal uses for its composer; no copy matching required.

    A verified visit that a twin identity replaces also reports `merge` (TASK-107), asked of
    secretarIA live on every poll; every other state costs no upstream call.
    """
    _, pending = visit
    if pending.verified_at is None:
        await session.close()
        with patient_access.protect_pending_otp_storage(pending.tenant_id):
            if await pending_email.read(pending) is None:
                return PendingProgressOut(state="pending_unclaimed")
        if patient_access.pending_otp_is_active(pending):
            return PendingProgressOut(state="otp_sent")
        return PendingProgressOut(state="pending_claimed")
    if pending.superseded_by is None or pending.superseded_by == pending.patient_id:
        return PendingProgressOut(state="verified")
    # Read before releasing the connection, which must not be held through the upstream hop
    # (the Portal polls this every few seconds).
    tenant_id = pending.tenant_id
    visit_ref = str(pending.patient_id)
    into_ref = str(pending.superseded_by)
    await session.close()
    merge = await message_switchboard.merge_state(
        tenant_id=tenant_id, visit_ref=visit_ref, into_ref=into_ref
    )
    return PendingProgressOut(state="verified", merge=merge)


@router.post(
    "/pending/complete",
    response_model=PatientAccountOut,
    summary="Exchange an inline-verified visit for the browser's account session",
    responses={
        401: {"description": "Missing or invalid pending token."},
        409: {"description": "The inline code has not been verified yet."},
    },
)
async def complete_pending(
    response: Response,
    background_tasks: BackgroundTasks,
    visit: tuple[MessagePatient, MessagePendingSession] = Depends(get_current_pending),
    session: AsyncSession = Depends(get_session),
) -> PatientAccountOut:
    """The only leg allowed to promote the browser after secretarIA verified its code.

    The service callback cannot set a cookie in the patient's browser and must never send
    tokens through the transcript. This request already carries the scoped pending bearer;
    it atomically spends that visit, writes the HttpOnly account cookie and returns the same
    `PatientAccountOut` every ordinary OTP login uses.
    """
    _, pending = visit
    # Read the handles before the one-time exchange commits.
    visit_ref = str(pending.patient_id)
    into_ref = str(pending.superseded_by) if pending.superseded_by else None
    tenant_id = pending.tenant_id
    pending_id = pending.id
    # The background task outlives this request's session: it gets its own.
    ack_factory = visit_merge_reconcile.factory_of(session)
    completed = await patient_access.complete_pending_identity(
        session, pending, owes_merge_request=True
    )
    if completed is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "pending_verification_incomplete")
    account, canonical, raw_session, session_id = completed
    set_patient_session_cookie(response, raw_session)
    clear_patient_pending_cookie(response)
    if into_ref is not None and into_ref != visit_ref:
        # The LEGACY body (no `browser_completed`): the tab has switched for good. Tried 3
        # times, the 202 recorded, and re-sent by the hourly pass until it is (H-12).
        background_tasks.add_task(
            visit_merge_reconcile.send_and_record,
            ack_factory,
            pending_id=pending_id,
            tenant_id=tenant_id,
            visit_ref=visit_ref,
            into_ref=into_ref,
            early=False,
        )
    return await _account_body(
        session,
        account,
        session_id,
        canonical,
        invited_tenant_id=canonical.tenant_id,
    )


async def _has_secretaria_portal(session: AsyncSession, tenant_id: UUID) -> bool:
    settings = get_settings()
    if not (
        settings.SECRETARIA_BASE_URL
        or settings.SECRETARIA_API_KEY
        or settings.SECRETARIA_API_KEY_PREVIOUS
    ):
        return False
    ent = await resolve_entitlement(session, tenant_id)
    return message_switchboard.PRODUCT_SECRETARIA in message_switchboard.available_products(ent)


async def _pending_otp_is_paused(session: AsyncSession, pending: MessagePendingSession) -> bool:
    # The read above ends before the network hop. A burst of calls to slow upstream
    # must not keep the database connections needed by the rest of the Portal.
    await session.commit()
    return await message_switchboard.pending_otp_is_paused(
        tenant_id=pending.tenant_id, patient_ref=pending.patient_id
    )


@router.post(
    "/pending/request-otp",
    response_model=MessageOut,
    summary="E-mail the code to the address THIS conversation captured",
    description=(
        "Takes no address: the one used was captured by "
        "secretarIA over the internal leg when the patient typed it in the chat. Always the "
        "same 200 body once the visit has one."
    ),
    responses={
        401: {"description": "Missing or invalid pending token."},
        409: {"description": "This conversation has not captured an e-mail yet."},
        429: {"description": "Rate limited (per-IP and per-address budgets)."},
        503: {"description": "The conversation's code service is temporarily unavailable."},
    },
)
async def request_pending_otp(
    request: Request,
    background: BackgroundTasks,
    visit: tuple[MessagePatient, MessagePendingSession] = Depends(get_current_pending),
    session: AsyncSession = Depends(get_session),
) -> MessageOut:
    """Send the code that will turn this conversation into an account.

    THE BODY IS EMPTY AND THAT IS THE POINT. A pending token proves only "this browser opened
    this conversation"; letting it also NAME the inbox to be mailed would make it a way to
    send a code anywhere. The address comes from the service leg
    (`POST /internal/brain-message/pending-email`) or the route refuses.

    Same OTP rules as the account login — the same generator, the same 10-minute expiry, the
    same per-attempt ceiling, and both limiters (per-IP for the service, per address for the
    inbox a distributed attacker would flood).
    """
    _, pending = visit
    if not _ip_limiter.allow(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    if await _has_secretaria_portal(session, pending.tenant_id):
        _require_pending_secretaria_origin(request)
        if not patient_access.pending_otp_request_limiter.allow(str(pending.id)):
            return MessageOut(detail=_OTP_REQUEST_MESSAGE)
        if await _pending_otp_is_paused(session, pending):
            return MessageOut(detail=_OTP_REQUEST_MESSAGE)
    with patient_access.protect_pending_otp_storage(pending.tenant_id):
        if await pending_email.read(pending) is None:
            raise HTTPException(status.HTTP_409_CONFLICT, _PENDING_EMAIL_MISSING)

    try:
        with patient_access.protect_pending_otp_storage(pending.tenant_id, "request"):
            delivery = await patient_access.issue_pending_otp(session, pending)
    except patient_access.OtpRateLimited:
        return MessageOut(detail=_OTP_REQUEST_MESSAGE)
    if delivery is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _OTP_INVALID)
    # Fail-soft and AFTER the response (TASK-056), like request_otp above.
    background.add_task(
        mailer.send_email,
        delivery.address,
        _OTP_EMAIL_TEMPLATE,
        {"code": delivery.code, "ttl_minutes": get_settings().PATIENT_OTP_EXPIRE_MINUTES},
    )
    logger.info("patient_pending_otp_requested", tenant_id=str(pending.tenant_id))
    return MessageOut(detail=_OTP_REQUEST_MESSAGE)


@router.post(
    "/pending/verify-otp",
    response_model=PatientAccountOut,
    summary="Turn the pending conversation into a real account session",
    responses={
        400: {"description": "Unknown, wrong, expired or already-used code."},
        401: {"description": "Missing or invalid pending token."},
        409: {"description": "This conversation has not captured an e-mail yet."},
        429: {"description": "Rate limited (per-IP verify budget)."},
        503: {"description": "The conversation's code service is temporarily unavailable."},
    },
)
async def verify_pending_otp(
    payload: PendingVerifyIn,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
    visit: tuple[MessagePatient, MessagePendingSession] = Depends(get_current_pending),
) -> PatientAccountOut:
    """Burn the code, open the account, and KEEP THE HANDLE this conversation was born with.

    The order is the whole feature, and each step is the account model's own code:

    1. the clinic must still have the channel on — checked BEFORE the code is spent, exactly
       as the deprecated `tenant_id` body does, so a closed clinic never burns a good code;
    2. `verify_account_otp` on the CAPTURED address (never one from this body);
    3. `open_account` — the address's account, created if this is its first;
    4. `adopt_pending_identity` — the visitor's handle takes the address, so `patient_ref` is
       the SAME before and after the code and the appointment booked minutes ago stays where
       secretarIA put it. It declines only when this clinic ALREADY had an identity for the
       address; then that row is the account's, this conversation's handle keeps its own id
       (nothing is merged, ever) and the visit records the swap in `superseded_by`;
    5. `add_clinic` — the clinic enters the account, and the `brain_message_channel_access`
       consent is recorded exactly ONCE by the same `WHERE NOT EXISTS` every other path uses;
    6. the full account session replaces the visit: account cookie set, pending cookie
       cleared, pending row closed.

    What comes back is the ordinary `verify-otp` body, so a client that already speaks the
    account contract needs nothing new. When step 4 declined, the top-level `patient_ref` is
    the clinic's pre-existing handle and differs from the pending one — that difference IS the
    signal to switch threads.
    """
    _, pending = visit
    if not _verify_limiter.allow(client_ip(request)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    if pending.verified_at is None and await _has_secretaria_portal(session, pending.tenant_id):
        if not patient_access.pending_otp_verify_limiter.allow(str(pending.id)):
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
        if await _pending_otp_is_paused(session, pending):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, _OTP_INVALID)
    if pending.verified_at is None:
        with patient_access.protect_pending_otp_storage(pending.tenant_id, "verify"):
            if await pending_email.read(pending) is None:
                raise HTTPException(status.HTTP_409_CONFLICT, _PENDING_EMAIL_MISSING)
            verified = await patient_access.verify_pending_identity(session, pending, payload.code)
        if verified is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, _OTP_INVALID)

    # The legacy public route: it has never asked for a merge and must not start (M-22).
    with patient_access.protect_pending_otp_storage(pending.tenant_id):
        completed = await patient_access.complete_pending_identity(
            session, pending, owes_merge_request=False
        )
    if completed is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _OTP_INVALID)
    account, canonical, raw_session, session_id = completed
    set_patient_session_cookie(response, raw_session)
    clear_patient_pending_cookie(response)
    # The clinic and whether the handle survived — never the address, never a token.
    logger.info(
        "patient_pending_session_verified",
        tenant_id=str(pending.tenant_id),
        handle_kept=pending.superseded_by is None,
    )
    return await _account_body(
        session, account, session_id, canonical, invited_tenant_id=canonical.tenant_id
    )
