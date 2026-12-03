"""`/doctor/portal-patients/search` and `/doctor/patient-registrations` — the clinic's own patients
(TASK-112): what the agenda's "Nova consulta" lists, and how it registers someone new.

Open to the whole clinic team (`require_doctor` admits doctor, manager and secretary): whoever
can book a consultation must be able to say whose it is. The clinic ALWAYS comes from the token,
so no body or query can reach another clinic's patients. Names and e-mails are PII: never logged.
"""

from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from brain_api.api.deps import Principal, require_doctor
from brain_api.api.internal import require_internal_api_key
from brain_api.core.database import get_session
from brain_api.core.ratelimit import SlidingWindowLimiter
from brain_api.models.patient_access import MessagePatient
from brain_api.models.staff_patient_registration import StaffPatientRegistration
from brain_api.models.tenant import Tenant
from brain_api.schemas.portal.staff_patients import (
    PortalPatientListOut,
    PortalPatientOut,
    PortalPatientSearchIn,
    RegisteredPatientIn,
    RegisteredPatientOut,
    RegistrationCreateIn,
    RegistrationListOut,
    RegistrationNameIn,
    RegistrationOut,
    RegistrationResultOut,
    RegistrationVerifyIn,
)
from brain_api.services import message_switchboard
from brain_api.services.portal import staff_patients as service
from brain_api.services.portal.patient_access import OtpRateLimited, channel_open_tenant

router = APIRouter(prefix="/doctor", tags=["doctor"], dependencies=[Depends(require_doctor)])
internal_router = APIRouter(
    prefix="/internal", tags=["internal"], dependencies=[Depends(require_internal_api_key)]
)

# Typing in the search box fires one request per pause; this only stops a script from walking
# the list. Per user, not per IP: a whole clinic shares one address.
_search_limiter = SlidingWindowLimiter("staff_patient_search", lambda: 120)


def _patient_out(patient: MessagePatient) -> PortalPatientOut:
    return PortalPatientOut(
        patient_ref=patient.id, name=patient.name or None, email=patient.email or ""
    )


def _registration_out(row: StaffPatientRegistration) -> RegistrationOut:
    return RegistrationOut(
        id=row.id,
        email=row.email,
        state=service.registration_state(row),
        code_expires_at=row.expires_at,
        created_at=row.created_at,
    )


def _complete(
    background_tasks: BackgroundTasks, patient: MessagePatient, outcome: str
) -> RegistrationResultOut:
    """The clinic has this patient, named: answer it, and have its Chat list them."""
    background_tasks.add_task(
        message_switchboard.announce_registered_patient,
        tenant_id=patient.tenant_id,
        patient_ref=str(patient.id),
        name=patient.name or "",
        email=patient.email or "",
    )
    return RegistrationResultOut(status=outcome, patient=_patient_out(patient))


def _name_required(row: StaffPatientRegistration) -> RegistrationResultOut:
    return RegistrationResultOut(status="name_required", registration=_registration_out(row))


def _actor(principal: Principal) -> UUID | None:
    try:
        return UUID(principal.user_id)
    except ValueError:
        return None


async def _open_tenant(principal: Principal, session: AsyncSession) -> Tenant:
    """Registering means "can talk to this clinic on the Portal", so the Portal must be on."""
    tenant = await channel_open_tenant(session, principal.tenant_id)
    if tenant is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "portal_channel_off")
    return tenant


async def _registration(
    registration_id: UUID, principal: Principal, session: AsyncSession
) -> StaffPatientRegistration:
    row = await service.get_registration(session, principal.tenant_id, registration_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "registration_not_found")
    return row


async def _send(
    session: AsyncSession, tenant: Tenant, email: str, principal: Principal
) -> RegistrationResultOut:
    try:
        row, sent = await service.send_code(session, tenant, email, _actor(principal))
    except (service.RegistrationRateLimited, OtpRateLimited):
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "registration_rate_limited"
        ) from None
    return RegistrationResultOut(
        status="code_sent", registration=_registration_out(row), email_sent=sent
    )


@router.post(
    "/portal-patients/search",
    response_model=PortalPatientListOut,
    summary="Patients registered at the caller's clinic",
)
async def portal_patients(
    payload: PortalPatientSearchIn,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> PortalPatientListOut:
    """A POST that changes nothing: what is typed is a person's name or e-mail, and a query string
    ends up in every access log on the way."""
    if not _search_limiter.allow(principal.user_id):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too_many_requests")
    rows, truncated = await service.search_registered(
        session, principal.tenant_id, payload.q, payload.limit
    )
    return PortalPatientListOut(items=[_patient_out(row) for row in rows], truncated=truncated)


@router.get(
    "/patient-registrations",
    response_model=RegistrationListOut,
    summary="Registrations this clinic is waiting a code (or a name) for",
)
async def registrations(
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> RegistrationListOut:
    rows = await service.list_registrations(session, principal.tenant_id)
    return RegistrationListOut(items=[_registration_out(row) for row in rows])


@router.post(
    "/patient-registrations",
    response_model=RegistrationResultOut,
    summary="Start registering a patient: e-mail them a code",
    responses={
        409: {"description": "`portal_channel_off`: the clinic has no Portal."},
        429: {"description": "`registration_rate_limited`: too many codes for now."},
    },
)
async def create_registration(
    payload: RegistrationCreateIn,
    background_tasks: BackgroundTasks,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> RegistrationResultOut:
    """Already registered HERE -> that patient, no e-mail. Otherwise one answer, `code_sent`,
    whether or not the address has an account at Brain."""
    tenant = await _open_tenant(principal, session)
    known = await service.find_by_email(session, principal.tenant_id, payload.email)
    if known is not None:
        await service.adopt_account_name(session, known)
    if known is not None and known.name:
        return _complete(background_tasks, known, "already_registered")
    if known is not None:
        return _name_required(await service.await_name(session, known, _actor(principal)))
    return await _send(session, tenant, payload.email, principal)


@router.post(
    "/patient-registrations/{registration_id}/resend",
    response_model=RegistrationResultOut,
    summary="Send a fresh code; the previous one stops working",
)
async def resend_registration(
    registration_id: UUID,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> RegistrationResultOut:
    tenant = await _open_tenant(principal, session)
    row = await _registration(registration_id, principal, session)
    if row.patient_id is not None:
        return _name_required(row)
    return await _send(session, tenant, row.email, principal)


@router.post(
    "/patient-registrations/{registration_id}/verify",
    response_model=RegistrationResultOut,
    summary="Finish with the code the patient read out",
    responses={400: {"description": "`invalid_or_expired_code`: wrong, expired or burned."}},
)
async def verify_registration(
    registration_id: UUID,
    payload: RegistrationVerifyIn,
    background_tasks: BackgroundTasks,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> RegistrationResultOut:
    tenant = await _open_tenant(principal, session)
    row = await _registration(registration_id, principal, session)
    if row.patient_id is not None:
        return _name_required(row)
    patient = await service.verify_code(session, tenant, row, payload.code)
    if patient is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid_or_expired_code")
    if patient.name:
        return _complete(background_tasks, patient, "registered")
    return _name_required(await _registration(registration_id, principal, session))


@router.post(
    "/patient-registrations/{registration_id}/name",
    response_model=RegistrationResultOut,
    summary="Give the name of a patient who has none yet",
    responses={409: {"description": "`code_not_verified`: the code comes first."}},
)
async def name_registration(
    registration_id: UUID,
    payload: RegistrationNameIn,
    background_tasks: BackgroundTasks,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> RegistrationResultOut:
    row = await _registration(registration_id, principal, session)
    patient = await service.finish_with_name(session, row, payload.name)
    if patient is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "code_not_verified")
    return _complete(background_tasks, patient, "registered")


@router.delete(
    "/patient-registrations/{registration_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Drop a registration from the waiting list",
)
async def discard_registration(
    registration_id: UUID,
    principal: Principal = Depends(require_doctor),
    session: AsyncSession = Depends(get_session),
) -> None:
    """Idempotent. Never removes a patient: one who already proved the code stays registered."""
    await service.discard(session, principal.tenant_id, registration_id)


@internal_router.post(
    "/brain-message/registered-patient",
    response_model=RegisteredPatientOut,
    summary="Name and e-mail of a patient REGISTERED at this clinic (internal)",
    responses={404: {"description": "Not a registered patient of this clinic."}},
)
async def registered_patient(
    payload: RegisteredPatientIn,
    session: AsyncSession = Depends(get_session),
) -> RegisteredPatientOut:
    """secretarIA -> brain-api, before a staff consultation is linked to a patient it has never
    seen: the handle came from a browser, and only brain-api knows whose it is."""
    patient = await service.find_registered(session, payload.tenant_id, payload.external_id)
    if patient is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "patient_not_found")
    return RegisteredPatientOut(name=patient.name or None, email=patient.email or "")
