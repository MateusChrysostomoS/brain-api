"""Auth endpoints (CONTRACTS.md §2): login + current identity.

`POST /auth/token` mints a brain-api JWT carrying only stable identity
(`sub`/`tenant_id`/`role`) — no entitlements, no secrets (auth-jwt-multitenant rule).
`GET /auth/me` returns identity-only response models that whitelist non-sensitive
fields, so `password_hash` can never be serialized (tenant-secrets-encryption rule).

The Authorization header, the token and the password are NEVER logged; login success
logs only a stable `user_id` reference.

THE REFRESH LEG TRAVELS IN A COOKIE (2026-08-31). Every route here that mints a
session pair also writes the opaque refresh token to the HttpOnly
`__Host-refresh_token` cookie — see `core/cookies.py` for why each attribute is
what it is. `POST /auth/refresh` and `POST /auth/logout` accept the token from
EITHER that cookie or the JSON body, preferring the cookie; the body leg is kept
only until both portals are confirmed migrated in production, and is what makes
this round purely additive for a client that has not moved yet.
"""

from uuid import UUID

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    Header,
    HTTPException,
    Request,
    Response,
    status,
)
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.api.deps import Principal, get_current_principal, get_token_principal
from brain_api.config import get_settings
from brain_api.core.cookies import (
    STAFF_ACCOUNT_COOKIE_NAME,
    clear_refresh_cookie,
    clear_staff_account_cookie,
    clear_staff_setup_cookie,
    read_refresh_cookie,
    require_client_header,
    set_refresh_cookie,
)
from brain_api.core.database import get_session
from brain_api.core.logging import get_logger
from brain_api.core.ratelimit import PersistentWindowLimiter, SlidingWindowLimiter, client_ip
from brain_api.core.security import (
    STAFF_INVITE_PASSWORD_SCOPE,
    STAFF_INVITE_PASSWORD_TTL,
    create_access_token,
    decode_staff_token,
)
from brain_api.models import User
from brain_api.schemas.auth import (
    ExchangeInviteTokenIn,
    ExchangeOnboardingTokenIn,
    LoginRequest,
    LogoutRequest,
    MeResponse,
    MessageOut,
    PasswordResetCodeVerifyIn,
    PasswordResetConfirmIn,
    PasswordResetRequestIn,
    PasswordResetTokenOut,
    RefreshRequest,
    SetPasswordIn,
    TenantOut,
    TokenResponse,
    UserOut,
)
from brain_api.services import mailer, signup as signup_service, staff_rate_limits
from brain_api.services.auth import (
    authenticate,
    complete_password_reset as _complete_password_reset,
    exchange_invite_token as _exchange_invite_token,
    get_tenant,
    get_user,
    issue_password_reset_code,
    issue_refresh_token,
    revoke_refresh_token,
    rotate_refresh_token,
    set_password as _set_password,
    verify_password_reset_code,
)
from brain_api.services.avatar_store import (
    MAX_AVATAR_BYTES,
    DbAvatarStore,
    InvalidAvatar,
    validate_avatar,
)

logger = get_logger(__name__)

router = APIRouter(prefix="/auth")

# One bucket for the credential-bearing endpoints (login + refresh) — blunts credential
# stuffing / token brute force. In-process + fail-open per CONTRACTS.md §5.
_limiter = SlidingWindowLimiter("auth", lambda: get_settings().AUTH_RATE_LIMIT_PER_MIN)


# Persisted per-ADDRESS ceiling on failed logins (TASK-098, S1-02): the per-IP bucket alone
# is walked around by an attacker with many IPs. Spent only by a FAILED login, cleared by a
# successful one; checked before the password is even compared.
_login_fail_ceiling = PersistentWindowLimiter(
    "staff_login_fail",
    lambda: (
        get_settings().STAFF_LOGIN_FAIL_MAX_PER_HOUR,
        get_settings().STAFF_LOGIN_FAIL_MAX_PER_DAY,
    ),
)


def _login_key(email: str) -> str:
    return str(email).strip().lower()


async def record_login_failure(session: AsyncSession, email: str) -> None:
    """Spend one unit of the address's persisted failed-login budget."""
    await _login_fail_ceiling.record(session, _login_key(email))


async def clear_login_failures(session: AsyncSession, email: str) -> None:
    """A successful login forgets the address's failures."""
    await _login_fail_ceiling.clear(session, _login_key(email))


async def _check_auth_rate_limit(
    request: Request, session: AsyncSession | None = None, email: str | None = None
) -> None:
    """429 when the client IP exceeds the per-minute auth budget (fail-open inside), or —
    when `email` is given — when that address already spent its persisted failure budget."""
    if not _limiter.allow(client_ip(request)):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Try again in a minute.",
        )
    if (
        email is not None
        and session is not None
        and await _login_fail_ceiling.is_blocked(session, _login_key(email))
    ):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Try again later.",
        )


def build_session_response(
    user: User,
    refresh_token: str | None,
    *,
    account_session_id: str | None = None,
    invite_password_setup: bool = False,
) -> TokenResponse:
    """Assemble the access+refresh response for a (re)authenticated user.

    The single place the session pair (access JWT + opaque refresh) is built, reused by
    every path that mints a session: login, refresh, the two token exchanges here, AND the
    cold-signup registration in `api/public_signup.py` (imported from there) so a freshly
    registered lead gets a session byte-identical to a normal login.

    Prefer `issue_session` below unless you genuinely have no `Response` to write
    the cookie onto — a session minted without the cookie can never be resumed
    after a reload, because the migrated portals keep the access token in memory
    only.
    """
    return TokenResponse(
        access_token=create_access_token(
            sub=str(user.id),
            tenant_id=str(user.tenant_id) if user.tenant_id else None,
            role=user.role,
            professional_id=str(user.professional_id) if user.professional_id else None,
            is_owner=user.is_owner,
            is_manager=user.is_manager,
            credential_version=user.credential_version,
            account_session_id=account_session_id,
            invite_password_setup=invite_password_setup,
        ),
        refresh_token=refresh_token,
        expires_in=(
            int(STAFF_INVITE_PASSWORD_TTL.total_seconds())
            if invite_password_setup
            else get_settings().ACCESS_TOKEN_EXPIRE_MINUTES * 60
        ),
        name=user.name,
        email=user.email,
        professional_id=user.professional_id,
        user_id=user.id,
        tenant_id=user.tenant_id,
        role=user.role,
    )


def issue_session(response: Response, user: User, refresh_token: str) -> TokenResponse:
    """Build the session pair AND plant the refresh cookie on the outgoing response.

    Every route that hands a browser a brand-new session goes through here, so the
    cookie can never drift out of step with the token in the body — including
    after a ROTATION, where the cookie must carry the successor and never the
    token just spent.

    Deliberately NOT used by `POST /admin/impersonate/token` ("Modo médico"):
    that route mints an access token with no refresh leg at all, and overwriting
    the admin's own cookie with a tenant-scoped one — or leaving it in place for
    the impersonated session to silently rotate — would quietly swap who the
    browser is. The frontend marks that session non-refreshable for the same
    reason.
    """
    if (
        user.requires_password_change
        or user.access_revoked_at is not None
        or user.membership_pending
    ):
        raise HTTPException(401, "Invalid or expired token")
    clear_staff_setup_cookie(response)
    clear_staff_account_cookie(response)
    set_refresh_cookie(response, refresh_token)
    return build_session_response(user, refresh_token)


def _expired_cookie_headers() -> dict[str, str]:
    """The `Set-Cookie` that deletes the refresh cookie, as raise-able headers.

    Needed because FastAPI throws away the injected `Response` when a route
    RAISES: `HTTPException` is rendered by an exception handler that never sees
    it. Building the header off a throwaway `Response` keeps `core/cookies.py`
    the single source of truth for the cookie's attributes — and they must match
    exactly, or the browser treats the delete as a different cookie and keeps the
    original.
    """
    probe = Response()
    clear_refresh_cookie(probe)
    return {"set-cookie": probe.headers["set-cookie"]}


@router.post(
    "/token",
    response_model=TokenResponse,
    summary="Log in",
    description="Exchange email + password for a brain-api access token.",
    responses={
        401: {"description": "Unknown email or bad password."},
        422: {"description": "Malformed email or password longer than 72 bytes."},
        429: {"description": "Rate limited (per-IP auth budget)."},
    },
)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> TokenResponse:
    """Authenticate the credentials and mint the access + refresh session pair."""
    await _check_auth_rate_limit(request, session, payload.email)
    await staff_rate_limits.check_login_budget(session, payload.email)
    user = await authenticate(session, payload.email, payload.password)
    if user is None:
        await record_login_failure(session, payload.email)
        # Same message for unknown email and bad password — do not distinguish.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciais inválidas",
        )
    await clear_login_failures(session, payload.email)
    if user.requires_password_change:
        from brain_api.api.staff_first_access import setup_response

        return setup_response(response, user)
    refresh = await issue_refresh_token(session, user.id, expected_version=user.credential_version)
    # Stable reference only — never log the email, password or either token.
    logger.info("login", user_id=str(user.id))
    return issue_session(response, user, refresh)


@router.post(
    "/refresh",
    response_model=TokenResponse,
    summary="Refresh the session",
    description="Rotate a refresh token: the presented one is revoked, a new pair is issued.",
    responses={
        401: {"description": "No refresh token presented, or it is unknown/expired/reused."},
        403: {"description": "Cookie-authenticated without X-Brain-Client (CSRF guard)."},
        429: {"description": "Rate limited (per-IP auth budget)."},
    },
)
async def refresh(
    request: Request,
    response: Response,
    payload: RefreshRequest | None = None,
    session: AsyncSession = Depends(get_session),
) -> TokenResponse:
    """Rotate-on-use: one refresh token yields exactly one successor. Reuse of an
    already-rotated token revokes the user's whole refresh family (theft signal).

    TWO WAYS IN, ONE PREFERRED. The `__Host-refresh_token` cookie wins whenever the
    browser sent one; the JSON body is the compatibility leg for a portal that has
    not migrated yet. Preferring the cookie matters during the migration itself: a
    client that presents both is one caught mid-deploy, and the cookie holds the
    leg this server rotated last.

    THE COOKIE IS THE ONLY AMBIENT CREDENTIAL IN THIS SERVICE, so it is the only
    one needing a CSRF guard — the browser attaches it to a cross-site form POST
    without the page asking. `X-Brain-Client` closes that: a form cannot set a
    request header, and a cross-site fetch() that tries is stopped by the CORS
    preflight. The body leg needs no such check (anyone able to put a valid refresh
    token in a request body already has the token).
    """
    await _check_auth_rate_limit(request)
    from_cookie = read_refresh_cookie(request)
    if from_cookie is not None:
        require_client_header(request)
    presented = from_cookie or (payload.refresh_token if payload else None)
    if not presented:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
        )
    result = await rotate_refresh_token(session, presented)
    if result is None:
        # A cookie that can never work again must not survive the rejection: left
        # in place it makes every future boot of that browser start with a doomed
        # /auth/refresh, and after a reuse-triggered family revocation it is
        # precisely the credential we just decided to distrust. Cleared ONLY when
        # the cookie is what failed — a legacy body-leg rejection says nothing
        # about a cookie that may belong to a live session in the same browser.
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired refresh token",
            headers=_expired_cookie_headers() if from_cookie else None,
        )
    logger.info("token_refreshed", user_id=str(result.user.id))
    return issue_session(response, result.user, result.new_refresh_token)


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Log out",
    description="Revoke a refresh token. Always 204 (no token-existence oracle).",
)
async def logout(
    request: Request,
    payload: LogoutRequest | None = None,
    session: AsyncSession = Depends(get_session),
) -> Response:
    """End the revocable leg. The short-lived access token simply expires.

    Revokes BOTH legs when both are presented, so a client caught mid-migration
    cannot leave one of them alive, and always expires the cookie in the browser.

    NO `X-Brain-Client` CHECK HERE, unlike /auth/refresh — deliberately. The worst
    a forged logout achieves is signing the user out, while requiring the header
    would buy that back with a strictly worse failure: a logout refused with 403
    leaves the cookie in place after the portal has already dropped its in-memory
    session, so the very next reload silently signs the user back in. A route
    whose failure mode is "still logged in" must not be able to fail.
    """
    presented = {
        token
        for token in (
            read_refresh_cookie(request),
            payload.refresh_token if payload else None,
        )
        if token
    }
    for token in presented:
        await revoke_refresh_token(session, token)
    from brain_api.services.staff_accounts import end_cookie_account

    await end_cookie_account(session, request.cookies.get(STAFF_ACCOUNT_COOKIE_NAME, ""))
    await session.commit()
    response = Response(status_code=status.HTTP_204_NO_CONTENT)
    clear_refresh_cookie(response)
    clear_staff_setup_cookie(response)
    clear_staff_account_cookie(response)
    return response


@router.get(
    "/me",
    response_model=MeResponse,
    summary="Current identity",
    description="Return the authenticated user + tenant (identity only, no secrets).",
    responses={401: {"description": "Missing, invalid or expired token."}},
)
async def me(
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> MeResponse:
    """Resolve the principal back to its user (and tenant) rows, identity only."""
    # `principal.user_id` is the JWT `sub` — a UUID string.
    user = await get_user(session, UUID(principal.user_id))
    if user is None:
        # Token was valid but the user no longer exists (e.g. deleted after issue).
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    # None for a platform admin (no tenant context) -> tenant=None.
    tenant = await get_tenant(session, user.tenant_id) if user.tenant_id else None
    return MeResponse(
        user=UserOut.model_validate(user),
        tenant=TenantOut.model_validate(tenant) if tenant else None,
    )


async def _read_avatar_body(request: Request) -> bytes:
    """Read the raw body, aborting as soon as it exceeds the cap (no unbounded buffering)."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_AVATAR_BYTES:
        raise HTTPException(422, "avatar_too_large")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_AVATAR_BYTES:
            raise HTTPException(422, "avatar_too_large")
        chunks.append(chunk)
    return b"".join(chunks)


@router.put(
    "/me/avatar",
    response_model=UserOut,
    summary="Set my profile photo",
    description=(
        "Raw image bytes in the body (png/jpeg/webp, <= 200 KB). The type is decided by the "
        "bytes, never by Content-Type. Only the caller's own photo can be changed."
    ),
    responses={
        401: {"description": "Missing, invalid or expired token."},
        422: {"description": "Not png/jpeg/webp, empty, or larger than 200 KB."},
    },
)
async def put_my_avatar(
    request: Request,
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> UserOut:
    data = await _read_avatar_body(request)
    try:
        mime = validate_avatar(data)
    except InvalidAvatar as exc:
        raise HTTPException(422, f"avatar_{exc}") from None
    user_id = UUID(principal.user_id)
    await DbAvatarStore(session).put(user_id, data, mime)
    await session.commit()
    user = await session.get(User, user_id, populate_existing=True)
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token")
    return UserOut.model_validate(user)


@router.get(
    "/me/avatar",
    summary="Get my profile photo",
    responses={
        200: {"content": {"image/png": {}, "image/jpeg": {}, "image/webp": {}}},
        401: {"description": "Missing, invalid or expired token."},
        404: {"description": "No photo set."},
    },
)
async def get_my_avatar(
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> Response:
    found = await DbAvatarStore(session).get(UUID(principal.user_id))
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "avatar_not_found")
    data, mime = found
    return Response(
        content=data,
        media_type=mime,
        headers={"Cache-Control": "private, no-cache", "X-Content-Type-Options": "nosniff"},
    )


@router.delete(
    "/me/avatar",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove my profile photo",
    responses={401: {"description": "Missing, invalid or expired token."}},
)
async def delete_my_avatar(
    principal: Principal = Depends(get_current_principal),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await DbAvatarStore(session).delete(UUID(principal.user_id))
    await session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/exchange-onboarding-token",
    response_model=TokenResponse,
    summary="Exchange a signup onboarding token for a session",
    description=(
        "Redeem the ONE-TIME token minted by GET /public/onboarding-status once a cold "
        "signup finishes provisioning (services/signup.py). Single-use: burned on success."
    ),
    responses={
        401: {"description": "Unknown, expired, already-used token, or unprovisioned intent."},
        429: {"description": "Rate limited (per-IP auth budget)."},
    },
)
async def exchange_onboarding_token(
    payload: ExchangeOnboardingTokenIn,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> TokenResponse:
    """Mint the SAME session pair a password login would, for the provisioned owner."""
    await _check_auth_rate_limit(request)
    result = await signup_service.exchange_onboarding_token(session, payload.token)
    if result is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_onboarding_token",
        )
    refresh = await issue_refresh_token(
        session, result.user.id, expected_version=result.user.credential_version
    )
    # Stable references only — never the token.
    logger.info(
        "onboarding_token_exchanged",
        intent_id=str(result.intent_id),
        tenant_id=str(result.user.tenant_id),
    )
    return issue_session(response, result.user, refresh)


@router.post(
    "/exchange-invite-token",
    response_model=TokenResponse,
    summary="Exchange an invitation for password setup proof",
    description=(
        "Redeem the single-use invitation for proof accepted only by /auth/set-password."
    ),
    responses={
        401: {"description": "Unknown, expired, or already-used token."},
        429: {"description": "Rate limited (per-IP auth budget)."},
    },
)
async def exchange_invite_token(
    payload: ExchangeInviteTokenIn,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> TokenResponse:
    """Return scoped proof. The session starts after the password is set."""
    await _check_auth_rate_limit(request)
    user = await _exchange_invite_token(session, payload.token)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="invalid_invite_token",
        )
    # Stable references only — never the token.
    logger.info(
        "invite_token_exchanged",
        user_id=str(user.id),
        tenant_id=str(user.tenant_id) if user.tenant_id else None,
    )
    response.headers["Cache-Control"] = "no-store"
    return build_session_response(user, None, invite_password_setup=True)


@router.post(
    "/set-password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Set the caller's own password",
    description=(
        "Replace a password after verifying the current one, or redeem scoped "
        "invitation proof to establish the first password."
    ),
    responses={
        401: {"description": "Missing, invalid or expired token."},
        403: {"description": "Missing or incorrect current password."},
    },
)
async def set_password(
    payload: SetPasswordIn,
    request: Request,
    authorization: str | None = Header(default=None),
    session: AsyncSession = Depends(get_session),
) -> Response:
    await _check_auth_rate_limit(request)
    invite = (
        decode_staff_token(authorization[7:].strip(), STAFF_INVITE_PASSWORD_SCOPE)
        if authorization and authorization.lower().startswith("bearer ")
        else None
    )
    if invite:
        try:
            user_id = UUID(invite["sub"])
            version = invite["credential_version"]
        except (KeyError, ValueError, TypeError):
            raise HTTPException(401, "Invalid or expired token") from None
        if type(version) is not int or version < 0:
            raise HTTPException(401, "Invalid or expired token")
    else:
        principal = await get_current_principal(get_token_principal(authorization), session)
        user_id = UUID(principal.user_id)
        version = principal.credential_version
        if payload.current_password is not None:
            user = await get_user(session, user_id)
            if user is None:
                raise HTTPException(401, "Invalid or expired token")
            await staff_rate_limits.check_login_budget(session, user.email)
    refresh = await _set_password(
        session,
        user_id,
        payload.new_password,
        current_password=payload.current_password,
        expected_version=version,
        invite_setup=invite is not None,
    )
    logger.info("password_set", user_id=str(user_id))
    response = Response(
        status_code=status.HTTP_204_NO_CONTENT, headers={"Cache-Control": "no-store"}
    )
    clear_staff_account_cookie(response)
    clear_staff_setup_cookie(response)
    if refresh:
        set_refresh_cookie(response, refresh)
    else:
        clear_refresh_cookie(response)
    return response


# --- Password reset (CONTRACTS.md §2.6) -------------------------------------
#
# The UNAUTHENTICATED recovery path, as opposed to /set-password above which requires a
# live session: request (e-mails a code) -> verify-code (code -> reset token) -> confirm.
#
# Before this existed, brain-frontend's "Esqueci a senha" called PreCheck's API — so for
# any user that exists only in brain-api (every self-serve signup) the reset silently did
# nothing: PreCheck found no such email and, correctly, returned its generic success.
# TASK-056 (2026-10-13): the link became a 6-digit e-mailed code, sent by brain-api itself.

# The ONE answer the request endpoint ever gives — true whether or not the address
# belongs to an account.
_RESET_REQUEST_MESSAGE = "Se houver uma conta com esse e-mail, enviamos um código para ele."
# Same answer for unknown e-mail and for wrong / expired / exhausted code —
# distinguishing them would reveal which addresses have accounts.
_RESET_CODE_INVALID = "Código inválido ou expirado"
# Same message for unknown, expired and already-used tokens — distinguishing them would
# reveal whether a token ever existed.
_RESET_TOKEN_INVALID = "Token inválido ou expirado"

# Per-ADDRESS bucket on top of the per-IP auth bucket: protects one inbox from a
# distributed flood. It applies to every address alike, so a 429 reveals nothing.
_reset_email_limiter = SlidingWindowLimiter(
    "password_reset_email", lambda: get_settings().PASSWORD_RESET_EMAIL_RATE_LIMIT_PER_MIN
)


def _no_store(response: Response) -> None:
    # A code exchange or reset answer must never sit in a browser or proxy cache.
    response.headers["Cache-Control"] = "no-store"


@router.post(
    "/password-reset/request",
    response_model=MessageOut,
    summary="E-mail a password reset code",
    description=(
        "E-mails a 6-digit code (10 min, 5 attempts). ALWAYS returns the same 200 body, "
        "whether or not the address belongs to an account, to prevent enumeration."
    ),
    responses={429: {"description": "Rate limited (per IP or per address)."}},
)
async def password_reset_request(
    payload: PasswordResetRequestIn,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> MessageOut:
    """Begin the reset flow.

    ENUMERATION: one `return` for every branch. The e-mail goes out AFTER the response
    (BackgroundTasks), so SMTP latency does not mark the matching branch; what remains is
    one extra database write — a documented, accepted limitation.
    """
    _no_store(response)
    await _check_auth_rate_limit(request)
    if not _reset_email_limiter.allow(str(payload.email).strip().lower()):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many attempts. Try again in a minute.",
        )
    issued = await issue_password_reset_code(session, str(payload.email))
    if issued is not None:
        user, code = issued
        background.add_task(
            mailer.send_email,
            user.email,
            "password_reset_code",
            {
                "name": user.name,
                "code": code,
                "ttl_minutes": get_settings().PASSWORD_RESET_CODE_EXPIRE_MINUTES,
            },
        )
        logger.info("password_reset_code_requested")
    return MessageOut(detail=_RESET_REQUEST_MESSAGE)


@router.post(
    "/password-reset/verify-code",
    response_model=PasswordResetTokenOut,
    summary="Exchange a reset code for a reset token",
    description="Burns a correct code and returns a single-use token for /confirm (15 min).",
    responses={
        400: {"description": "Unknown e-mail, wrong, expired or exhausted code."},
        429: {"description": "Rate limited (per-IP auth budget)."},
    },
)
async def password_reset_verify_code(
    payload: PasswordResetCodeVerifyIn,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> PasswordResetTokenOut:
    _no_store(response)
    await _check_auth_rate_limit(request)
    token = await verify_password_reset_code(session, str(payload.email), payload.code)
    if token is None:
        logger.info("password_reset_code_rejected")
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _RESET_CODE_INVALID)
    return PasswordResetTokenOut(reset_token=token)


@router.post(
    "/password-reset/confirm",
    response_model=MessageOut,
    summary="Set a new password with a reset token",
    description=(
        "Consumes the token from /verify-code and sets the new password; every existing "
        "session of the user is revoked. Afterwards the user logs in through POST /auth/token."
    ),
    responses={
        400: {"description": "Unknown, expired or already-used token."},
        422: {"description": "Password shorter than 8, longer than 72, or not letter+digit."},
        429: {"description": "Rate limited (per-IP auth budget)."},
    },
)
async def password_reset_confirm(
    payload: PasswordResetConfirmIn,
    request: Request,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> MessageOut:
    _no_store(response)
    await _check_auth_rate_limit(request)
    user = await _complete_password_reset(session, payload.token, payload.new_password)
    if user is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, _RESET_TOKEN_INVALID)
    logger.info("password_reset_completed")
    return MessageOut(detail="Senha redefinida com sucesso")
