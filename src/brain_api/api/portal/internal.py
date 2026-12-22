"""brain-api's INBOUND service-to-service API for the Portal (Brain-Message channel) —
the `/internal/brain-message/pending-*` routes — INTERNAL ONLY.

Split out of `api/internal.py` (purely mechanical, 2026-09-21): same trust boundary, same
shared secret PAIR as the rest of `/internal/*` — the caller sends `X-Internal-Api-Key` =
its `INTERNAL_API_KEY`, which MUST equal our `SECRETARIA_API_KEY` byte-for-byte — one
secret, both directions (CONTRACTS.md §12.1).

Gate semantics mirror secretaria's `require_internal_api_key`: fail CLOSED when our
key is unset (403), 401 on mismatch, constant-time compare, the candidate key is never
logged. During a rotation window `SECRETARIA_API_KEY_PREVIOUS` is also accepted
(verification only — docs/key-rotation.md).
"""

from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.api.internal import require_internal_api_key
from brain_api.config import get_settings
from brain_api.core.database import get_session
from brain_api.core.email_mask import mask_email
from brain_api.core.logging import get_logger
from brain_api.models.patient_access import (
    MessagePatient,
    MessagePatientAccount,
    MessagePendingSession,
)
from brain_api.schemas.portal.internal import (
    PatientContactOut,
    PatientNameIn,
    PatientNameOut,
    PendingEmailClaimIn,
    PendingEmailClaimOut,
    PendingIdentityIn,
    PendingIdentityStatusOut,
    PendingOtpAddressOut,
    PendingOtpCancelOut,
    PendingOtpRequestOut,
    PendingOtpVerifyIn,
    PendingOtpVerifyOut,
    TermsAcceptanceOut,
)
from brain_api.services import mailer
from brain_api.services.portal import patient_access, pending_email, visit_merge_reconcile

logger = get_logger(__name__)

_OTP_EMAIL_TEMPLATE = "patient_access_otp"

router = APIRouter(
    prefix="/internal",
    tags=["internal"],
    dependencies=[Depends(require_internal_api_key)],
)

_INTERNAL_RESPONSES = {
    401: {"description": "Missing or invalid X-Internal-Api-Key."},
    403: {"description": "SECRETARIA_API_KEY not configured on the server."},
}


@router.post(
    "/brain-message/patient-contact",
    response_model=PatientContactOut,
    summary="Booking contact address of one Brain-Message patient (internal)",
    responses=_INTERNAL_RESPONSES,
)
async def patient_contact(
    payload: PendingIdentityIn,
    session: AsyncSession = Depends(get_session),
) -> PatientContactOut:
    """Return the booking contact for a handle belonging to the requested clinic.

    Prefer the proven account address, falling back to the legacy patient address.
    Unknown and other-tenant handles receive the same empty response. Never logged.
    """
    patient = await session.get(MessagePatient, payload.external_id)
    if patient is None or patient.tenant_id != payload.tenant_id:
        return PatientContactOut()
    email = patient.email
    if patient.account_id is not None:
        account = await session.get(MessagePatientAccount, patient.account_id)
        if account is not None and account.email:
            email = account.email
    return PatientContactOut(email=email or None)


@router.post(
    "/brain-message/pending-email",
    response_model=PendingEmailClaimOut,
    summary="Record the e-mail a pending conversation captured (internal)",
    responses={
        **_INTERNAL_RESPONSES,
        404: {
            "description": (
                "Not a live pending visit — one answer for an unknown handle, the wrong "
                "clinic, an expired visit and one already turned into an account."
            )
        },
    },
)
async def claim_pending_email(
    payload: PendingEmailClaimIn,
    session: AsyncSession = Depends(get_session),
) -> PendingEmailClaimOut:
    """secretarIA -> brain-api: the visitor typed an address into the chat.

    The address is kept temporarily in encrypted Redis, never on the identity or account.
    The code that proves it is
    requested by the browser afterwards, and that route takes no address — it reads this one.
    That split is the whole point of doing this on the service leg (schemas/internal.py).

    `tenant_id` and `external_id` must BOTH match the visit, so a clinic's key cannot move an
    address onto another clinic's conversation.
    """
    try:
        claim = await patient_access.claim_pending_email(
            session, payload.tenant_id, payload.external_id, payload.email
        )
    except patient_access.PendingEmailClaimFailed:
        # The service already logged the error TYPE; the original error (whose text holds the
        # address) never reaches this layer. secretarIA reads any non-200 as "unavailable".
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "claim_unavailable") from None
    if claim is None:
        logger.info("pending_email_claim_not_found", tenant_id=str(payload.tenant_id))
        raise HTTPException(status.HTTP_404_NOT_FOUND, "pending_session_not_found")
    # The clinic only — never the address, never the handle (see the module's PII note).
    # `account_exists` names no inbox, so it may ride along; the mask may not be logged.
    logger.info(
        "pending_email_claimed",
        tenant_id=str(payload.tenant_id),
        account_exists=claim.account_exists,
    )
    # Both extra fields come STRAIGHT FROM THE SERVICE: the mask is built next to the address
    # it describes (`patient_access.PendingEmailClaim`) so this layer never holds a raw one.
    # `email_masked` is `None` unless an account was found (TASK-102 restored this, owner's
    # decision: S2-04 is an accepted risk).
    return PendingEmailClaimOut(
        status="claimed",
        account_exists=claim.account_exists,
        email_masked=claim.email_masked,
    )


@router.post(
    "/brain-message/pending-identity",
    response_model=PendingIdentityStatusOut,
    summary="Read the PII-free identity state of one Brain-Message conversation",
    responses=_INTERNAL_RESPONSES,
)
async def pending_identity_status(
    payload: PendingIdentityIn,
    session: AsyncSession = Depends(get_session),
) -> PendingIdentityStatusOut:
    """Tell secretarIA whether this exact clinic handle still needs an address.

    The answer deliberately carries no address, account id or token. A verified legacy
    identity (address present even if account adoption is waiting for its old cookie) also
    counts as verified: that patient already proved the inbox and must not be asked again.
    Proving an inbox is not accepting the Terms, which is what `terms_pending` says.
    """
    patient = await session.get(MessagePatient, payload.external_id)
    if patient is None or patient.tenant_id != payload.tenant_id:
        return PendingIdentityStatusOut(status="unknown")
    pending = await patient_access.find_pending_identity(
        session, payload.tenant_id, payload.external_id
    )
    if pending is not None:
        if pending.verified_at is not None:
            return await _verified_status(session, patient)
        with patient_access.protect_pending_otp_storage(payload.tenant_id):
            claimed = await pending_email.read(pending) is not None
        return PendingIdentityStatusOut(
            status="pending_claimed" if claimed else "pending_unclaimed"
        )
    if patient.email is not None:
        return await _verified_status(session, patient)
    return PendingIdentityStatusOut(status="unknown")


async def _verified_status(
    session: AsyncSession, patient: MessagePatient
) -> PendingIdentityStatusOut:
    return PendingIdentityStatusOut(
        status="verified", terms_pending=await patient_access.owes_terms(session, patient)
    )


@router.post(
    "/brain-message/terms-acceptance",
    response_model=TermsAcceptanceOut,
    summary="Record that the patient accepted the Terms in a conversation (internal)",
    responses={
        **_INTERNAL_RESPONSES,
        404: {"description": "No identity with this handle at this clinic."},
    },
)
async def record_terms_acceptance(
    payload: PendingIdentityIn,
    session: AsyncSession = Depends(get_session),
) -> TermsAcceptanceOut:
    """secretarIA -> brain-api: the patient tapped "Concordo" (TASK-112). Idempotent.

    One acceptance settles the whole account, so no other clinic asks this person again.
    """
    if not await patient_access.record_terms_acceptance(
        session, payload.tenant_id, payload.external_id
    ):
        logger.info("terms_acceptance_identity_not_found", tenant_id=str(payload.tenant_id))
        raise HTTPException(status.HTTP_404_NOT_FOUND, "patient_not_found")
    logger.info("terms_acceptance_recorded", tenant_id=str(payload.tenant_id))
    return TermsAcceptanceOut(status="recorded")


@router.post(
    "/brain-message/pending-otp/request",
    response_model=PendingOtpRequestOut,
    summary="Send the pending visit's post-booking code (internal)",
    responses={
        **_INTERNAL_RESPONSES,
        404: {"description": "No accessible visit for this clinic handle."},
        409: {"description": "The conversation has not captured an e-mail."},
        429: {"description": "Rate limited for this visit."},
        503: {"description": "The notification service did not accept the e-mail."},
    },
)
async def request_pending_otp_internal(
    payload: PendingIdentityIn,
    session: AsyncSession = Depends(get_session),
) -> PendingOtpRequestOut:
    """Service leg used by the post-booking hook; takes no address by design.

    Answers with the address MASKED (TASK-003 §3) so the card secretarIA renders can name the
    inbox the code went to. The raw value stays here: it is read from the visit row, handed to
    the notification leg, and the only form of it that leaves this function is
    `mask_email`'s. Nothing below logs it either — the lines here carry `tenant_id` only.
    """
    pending = await patient_access.find_pending_identity(
        session, payload.tenant_id, payload.external_id
    )
    if pending is None or pending.verified_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "pending_session_not_found")
    with patient_access.protect_pending_otp_storage(payload.tenant_id):
        if await pending_email.read(pending) is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "pending_email_missing")
    if not patient_access.pending_otp_request_limiter.allow(str(pending.id)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")

    try:
        with patient_access.protect_pending_otp_storage(payload.tenant_id, "request"):
            delivery = await patient_access.issue_pending_otp(session, pending)
    except patient_access.OtpRateLimited:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests") from None
    if delivery is None:  # state changed between lookup and issue
        raise HTTPException(status.HTTP_404_NOT_FOUND, "pending_session_not_found")
    queued = await mailer.send_email(
        delivery.address,
        _OTP_EMAIL_TEMPLATE,
        {"code": delivery.code, "ttl_minutes": get_settings().PATIENT_OTP_EXPIRE_MINUTES},
    )
    if not queued:
        with patient_access.protect_pending_otp_storage(payload.tenant_id):
            await patient_access.clear_failed_pending_otp_delivery(session, pending)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "notification_unavailable")
    logger.info("patient_pending_otp_requested_internal", tenant_id=str(payload.tenant_id))
    return PendingOtpRequestOut(status="sent", email_masked=mask_email(delivery.address))


@router.get(
    "/brain-message/pending-otp/address",
    response_model=PendingOtpAddressOut,
    summary="Recover the current delivery address for an authenticated service's help card",
    responses=_INTERNAL_RESPONSES,
)
async def pending_otp_address(
    tenant_id: UUID,
    external_id: UUID,
    response: Response,
    session: AsyncSession = Depends(get_session),
) -> PendingOtpAddressOut:
    response.headers["Cache-Control"] = "private, no-store"
    with patient_access.protect_pending_otp_storage(tenant_id):
        pending = await patient_access.find_pending_identity(session, tenant_id, external_id)
        if pending is None or pending.verified_at is not None:
            return PendingOtpAddressOut()
        address = await pending_email.read(pending)
    if address is None:
        return PendingOtpAddressOut()
    return PendingOtpAddressOut(
        email_encrypted=pending_email.seal_for_presentation(tenant_id, external_id, address)
    )


@router.post(
    "/brain-message/pending-otp/cancel",
    response_model=PendingOtpCancelOut,
    summary="Forget this visit's active code wait (internal)",
    responses={
        **_INTERNAL_RESPONSES,
        404: {"description": "No accessible visit for this clinic handle."},
    },
)
async def cancel_pending_otp_internal(
    payload: PendingIdentityIn,
    session: AsyncSession = Depends(get_session),
) -> PendingOtpCancelOut:
    """Called when the chat abandons the code wait to ask for a different address instead.

    Clears only the WAIT (`otp_requested_at`), never the claimed address — see
    `services/portal/patient_access.py::cancel_pending_otp` for why. A visit that is unknown,
    dead or wrong-clinic is the 404 every other route on this boundary uses; a live visit with
    nothing to cancel is still a 200 (`nothing_to_cancel`), because the caller already knows
    the visit exists.
    """
    pending = await patient_access.find_pending_identity(
        session, payload.tenant_id, payload.external_id
    )
    if pending is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "pending_session_not_found")
    cancelled = await patient_access.cancel_pending_otp(
        session, payload.tenant_id, payload.external_id
    )
    return PendingOtpCancelOut(status="cancelled" if cancelled else "nothing_to_cancel")


@router.post(
    "/brain-message/pending-otp/verify",
    response_model=PendingOtpVerifyOut,
    summary="Verify the code typed in the Brain-Message conversation (internal)",
    responses={
        **_INTERNAL_RESPONSES,
        400: {"description": "Wrong, expired, used or exhausted code."},
        404: {"description": "No accessible visit for this clinic handle."},
        409: {"description": "The conversation has not captured an e-mail."},
        429: {"description": "Rate limited for this visit."},
    },
)
async def verify_pending_otp_internal(
    payload: PendingOtpVerifyIn,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
) -> PendingOtpVerifyOut:
    """Prove the address without attempting to mint a browser credential on this leg.

    A successful retry is idempotent while the browser has not completed the exchange. The
    visitor's pending bearer remains readable until `/patient-access/pending/complete` sets
    the HttpOnly account cookie and returns the ordinary account tokens.

    A NEW verification of a visit that a twin identity replaces (`superseded_by`) also asks
    secretarIA to fold the visit's conversation into the account's (TASK-107). It is asked
    here, not only at `/pending/complete`, so the merge does not depend on the browser
    staying open; the Portal keeps polling `merge` on `/pending/status` until it is done.
    Fire and forget like the old leg, but tried up to 3 times (now, +2 s, +8 s), and
    re-sent hourly by `visit_merge_reconcile` while the visit stays unswitched. The idempotent retry
    below returns before this, so it never asks twice.
    """
    pending = await patient_access.find_pending_identity(
        session, payload.tenant_id, payload.external_id
    )
    if pending is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "pending_session_not_found")
    with patient_access.protect_pending_otp_storage(payload.tenant_id):
        if pending.verified_at is not None:
            return await _verified_out(session, pending)
        if await pending_email.read(pending) is None:
            raise HTTPException(status.HTTP_409_CONFLICT, "pending_email_missing")
    if not patient_access.pending_otp_verify_limiter.allow(str(pending.id)):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many requests")
    with patient_access.protect_pending_otp_storage(payload.tenant_id, "verify"):
        verified = await patient_access.verify_pending_identity(session, pending, payload.code)
    if verified is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid_or_expired_code")
    if pending.superseded_by is not None and pending.superseded_by != pending.patient_id:
        background_tasks.add_task(
            visit_merge_reconcile.send_and_record,
            visit_merge_reconcile.factory_of(session),
            pending_id=pending.id,
            tenant_id=pending.tenant_id,
            visit_ref=str(pending.patient_id),
            into_ref=str(pending.superseded_by),
            early=True,
        )
    return await _verified_out(session, pending)


async def _verified_out(
    session: AsyncSession, pending: MessagePendingSession
) -> PendingOtpVerifyOut:
    """`verified`, plus the proven address's account name when it has one.

    Only ever reached AFTER the code proved `address` (or on the idempotent retry of a visit
    already proven) — the proof that joins the visit to that account at `/pending/complete`
    is the same one that lets this clinic learn the name now. The name is PII: not logged.
    """
    with patient_access.protect_pending_otp_storage(pending.tenant_id):
        name = await patient_access.pending_verified_account_name(session, pending)
    return PendingOtpVerifyOut(status="verified", patient_name=name)


@router.post(
    "/brain-message/patient-name",
    response_model=PatientNameOut,
    summary="Record the name a Brain-Message conversation captured (internal)",
    responses={
        **_INTERNAL_RESPONSES,
        404: {"description": "No identity with this handle at this clinic."},
    },
)
async def record_patient_name(
    payload: PatientNameIn,
    session: AsyncSession = Depends(get_session),
) -> PatientNameOut:
    """secretarIA -> brain-api: the patient answered "qual é o seu nome?" at this clinic.

    Kept on THIS clinic's identity; the account's next clinic receives it on its `open`
    (`services/patient_access.py::add_clinic` -> `account_display_name`), so the patient is
    not asked again (owner, 2026-09-24). `tenant_id` and `external_id` must both match the
    identity. The name is PII: the log line carries the clinic only.
    """
    saved = await patient_access.set_identity_name(
        session, payload.tenant_id, payload.external_id, payload.name.strip()
    )
    if not saved:
        logger.info("patient_name_identity_not_found", tenant_id=str(payload.tenant_id))
        raise HTTPException(status.HTTP_404_NOT_FOUND, "patient_not_found")
    logger.info("patient_name_recorded", tenant_id=str(payload.tenant_id))
    return PatientNameOut(status="saved")
