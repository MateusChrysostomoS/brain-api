"""Internal service-to-service PROVISIONING client into secretaria (`X-Internal-Api-Key`).

Sibling of `services/secretaria_internal.py` (the doctor-portal READ path: appointments +
patients, which degrades every failure to an empty page). This module is the WRITE/config
side of the same `/internal/*` surface (CONTRACT_onboarding_v1.md §4): provisioning a
secretaria tenant row, connecting a WhatsApp number, pulling config-status, creating a
professional, activating a tenant, and enqueueing a transactional email. Same shared
secret (`SECRETARIA_API_KEY` sent as `X-Internal-Api-Key`, MUST equal secretaria's own
`INTERNAL_API_KEY`), same base-url/timeout settings, same never-leak-upstream-body
discipline as `secretaria_internal.py` and `secretaria_client.py`.

Every function here returns `None` / a tagged sentinel / `False` on failure instead of
raising an `HTTPException` — an unconfigured mesh, a network error, secretaria's own 403
(its key unconfigured), a key mismatch (401), and any 5xx are ALL "no answer this time"
to the caller, which decides for itself whether that is fail-soft (the provisioning
bridge, the config-status pull, activation, and notification emails are all best-effort
per CONTRACT_onboarding_v1.md scope A/B) or must surface as an error (the
professional-invite/self-bind routes map a `None` from `create_professional` to a clean
502 — those are foreground writes the doctor is waiting on). Nothing here raises itself,
unlike `secretaria_client.py`/`precheck_handoff.py`: the same operations are reused in
both fail-soft and fail-loud contexts depending on which endpoint calls them, so the
mapping has to live at the call site.

The key is NEVER logged (structlog `redact_secrets` also blanks it defensively).
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx

from brain_api.config import get_settings
from brain_api.core.logging import get_logger

logger = get_logger(__name__)

# secretaria's inbound scheme header (secretaria api/internal.py: APIKeyHeader X-Internal-Api-Key).
_INTERNAL_KEY_HEADER = "X-Internal-Api-Key"

# connect_whatsapp() outcomes. A small, stable vocabulary the caller (api/onboarding.py)
# switches on to decide the resulting signup_attempts.result/error_code — deliberately
# NOT raw HTTP status codes, so the router logic reads as business outcomes.
CONNECTION_OK = "connected"
CONNECTION_CONFLICT = "conflict"
CONNECTION_ERROR = "error"


async def _request(
    method: str,
    path: str,
    *,
    json: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    preserve_professional_refusals: bool = False,
) -> httpx.Response | None:
    """Call `method path` on secretaria's internal surface with the shared pair key.

    Returns the raw response so callers can distinguish meaningful status codes (404,
    409, ...) from a hard failure. Returns `None` — NEVER raises — when: the mesh is
    unconfigured locally (`SECRETARIA_BASE_URL`/`SECRETARIA_API_KEY` unset), secretaria
    is unreachable (network error/timeout), secretaria answers 403 (ITS OWN key is
    unconfigured — the same "unconfigured on either side" fold `secretaria_internal.py`
    uses), or 401 (a key MISMATCH — both sides set but different). Every case is logged
    at WARNING with the path only, never the key or the request body. Interactive
    professional creation may preserve allowlisted plan refusals for its caller.
    """
    settings = get_settings()
    base, key = settings.SECRETARIA_BASE_URL, settings.SECRETARIA_API_KEY
    if not base or not key:
        logger.warning(
            "secretaria_provisioning_unconfigured",
            path=path,
            reason="base_url" if not base else "secretaria_api_key",
        )
        return None

    try:
        async with httpx.AsyncClient(
            base_url=base, timeout=settings.SECRETARIA_TIMEOUT_SECONDS
        ) as client:
            resp = await client.request(
                method, path, headers={_INTERNAL_KEY_HEADER: key}, json=json, params=params
            )
    except httpx.RequestError:
        logger.warning("secretaria_provisioning_unreachable", path=path)
        return None

    if resp.status_code == 403:
        if preserve_professional_refusals:
            try:
                body = resp.json()
            except ValueError:
                body = None
            detail = body.get("detail") if isinstance(body, dict) else None
            if detail in ("multi_professional_not_entitled", "professional_limit_reached"):
                return resp
        logger.warning("secretaria_provisioning_unconfigured_upstream", path=path)
        return None
    if resp.status_code == 401:
        logger.warning("secretaria_provisioning_key_mismatch", path=path)
        return None
    return resp


async def provision_tenant(
    tenant_id: UUID, *, clinic_name: str, contact_email: str | None, timezone: str
) -> bool:
    """`POST /internal/tenants` — create (or idempotently confirm) the secretaria tenant
    row for a brain tenant. Returns whether the call succeeded (2xx); never raises."""
    resp = await _request(
        "POST",
        "/internal/tenants",
        json={
            "tenant_id": str(tenant_id),
            "clinic_name": clinic_name,
            "contact_email": contact_email,
            "timezone": timezone,
        },
    )
    if resp is None:
        return False
    if resp.status_code >= 400:
        logger.warning(
            "secretaria_provision_tenant_failed",
            tenant_id=str(tenant_id),
            upstream_status=resp.status_code,
        )
        return False
    return True


async def connect_whatsapp(
    tenant_id: UUID, *, phone_number_id: str, waba_id: str | None, access_token: str | None
) -> str:
    """`POST /internal/tenants/{id}/whatsapp-connection`.

    Returns `CONNECTION_OK`, `CONNECTION_CONFLICT` (secretaria's 409
    `phone_number_conflict` — another tenant already holds this number), or
    `CONNECTION_ERROR` (anything else: unconfigured mesh, network error, 404 unknown
    tenant, 5xx). Never raises — the caller folds this into a `signup_attempts` outcome.
    """
    resp = await _request(
        "POST",
        f"/internal/tenants/{tenant_id}/whatsapp-connection",
        json={
            "phone_number_id": phone_number_id,
            "waba_id": waba_id,
            "access_token": access_token,
        },
    )
    if resp is None:
        return CONNECTION_ERROR
    if resp.status_code == 200:
        return CONNECTION_OK
    if resp.status_code == 409:
        return CONNECTION_CONFLICT
    logger.warning(
        "secretaria_connect_whatsapp_failed",
        tenant_id=str(tenant_id),
        upstream_status=resp.status_code,
    )
    return CONNECTION_ERROR


async def get_config_status(tenant_id: UUID) -> dict[str, Any] | None:
    """`GET /internal/tenants/{id}/config-status` — `None` on any failure (fail-soft;
    the caller simply skips this refresh cycle and tries again later)."""
    resp = await _request("GET", f"/internal/tenants/{tenant_id}/config-status")
    if resp is None or resp.status_code >= 400:
        return None
    return resp.json()


async def get_professionals(tenant_id: UUID) -> list[dict[str, Any]] | None:
    """Fresh full roster; None must not be mistaken for an empty clinic."""
    resp = await _request("GET", f"/internal/tenants/{tenant_id}/professionals")
    if resp is None or resp.status_code >= 400:
        return None
    rows = resp.json()
    return rows if isinstance(rows, list) else None


async def create_professional(
    tenant_id: UUID,
    *,
    name: str,
    specialty: str | None,
    about: str | None,
    interactive: bool = False,
    defer_followups: bool = False,
) -> dict[str, Any] | None:
    """`POST /internal/tenants/{id}/professionals` (attach-by-name, idempotent on
    secretaria's side: a case-insensitive match on an existing active professional
    returns it with `created=false`). `None` on any failure — the caller (the
    invite/self-bind routes) maps that to a clean 502, since these are foreground writes
    the doctor is waiting on, unlike this module's other fail-soft callers.

    `defer_followups` (TASK-125) asks secretaria to answer as soon as the record exists and to do
    its best-effort follow-ups (the Google calendar, the agenda link) after the answer. The field
    is sent only when asked, and an older secretaria simply ignores it."""
    resp = await _request(
        "POST",
        f"/internal/tenants/{tenant_id}/professionals",
        json={
            "name": name,
            "specialty": specialty,
            "about": about,
            **({"interactive": True} if interactive else {}),
            **({"defer_followups": True} if defer_followups else {}),
        },
        preserve_professional_refusals=interactive,
    )
    if interactive and resp is not None and resp.status_code in (403, 409):
        from fastapi import HTTPException

        detail = resp.json().get("detail")
        if detail in ("multi_professional_not_entitled", "professional_limit_reached"):
            raise HTTPException(resp.status_code, detail)
    if resp is None:
        return None
    if resp.status_code >= 400:
        logger.warning("secretaria_create_professional_failed", upstream_status=resp.status_code)
        return None
    return resp.json()


#: `set_professional_active()` outcomes. Business outcomes, not raw HTTP codes: the caller fails
#: CLOSED on `UNAVAILABLE` (nothing may change while the doctor could still be shown to patients),
#: reads `REFUSED` as the plan saying no, and treats `NOT_FOUND` as "nothing to hide".
ACTIVE_OK = "ok"
ACTIVE_REFUSED = "refused"
ACTIVE_NOT_FOUND = "not_found"
ACTIVE_UNAVAILABLE = "unavailable"

_PROFESSIONAL_PLAN_REFUSALS = ("multi_professional_not_entitled", "professional_limit_reached")

#: secretarIA's own 404 on that route: the agenda record is not this clinic's. A 404 with any other
#: detail (FastAPI's `Not Found` of a route that does not exist yet) is an outage, not this answer.
_UNKNOWN_PROFESSIONAL = "Unknown professional"


def _answer_matches_request(
    is_active: bool, *, active: bool, only_if_unconfigured_invitee: bool
) -> bool:
    """Does a 200 answer agree with what was asked?

    A 200 that says the record is in the OPPOSITE state of the one requested is not a success:
    revoking or removing would go on with the doctor still offered to patients, which is exactly
    what failing closed exists to prevent. The one legitimate mismatch is the guarded OFF
    (`only_if_unconfigured_invitee`): it leaves a configured record untouched and says so
    (`is_active` true, `changed` false)."""
    if active:
        return is_active
    return only_if_unconfigured_invitee or not is_active


@dataclass(frozen=True)
class ProfessionalActiveResult:
    """Tagged outcome of `set_professional_active`. `refusal` is set only for `REFUSED`; the three
    flags only for `OK` (what the agenda record was and became, and whether this call moved it)."""

    outcome: str
    refusal: str | None = None
    was_active: bool = False
    is_active: bool = False
    changed: bool = False


async def set_professional_active(
    tenant_id: UUID,
    professional_id: UUID,
    *,
    active: bool,
    only_if_unconfigured_invitee: bool = False,
) -> ProfessionalActiveResult:
    """`PUT /internal/tenants/{id}/professionals/{id}/active` (TASK-124): switch one doctor's agenda
    record off (hidden from every list a patient chooses from) or back on (takes a plan seat again).

    Unlike this module's fail-soft callers, the answer must tell "secretarIA could not be reached"
    from "the plan refused": a revoke/remove that cannot hide the doctor must change NOTHING. So
    an unconfigured mesh, a network error, a key mismatch, any 5xx (the plan gate's 503 included),
    an unknown refusal and a 200 whose body cannot be read are all `ACTIVE_UNAVAILABLE`. Only the
    two plan codes are `ACTIVE_REFUSED` (an `active=True` call). `ACTIVE_NOT_FOUND` is only
    secretarIA's own 404 (`Unknown professional`): any other 404 - the route is missing on a
    secretarIA that is older than this brain-api - is an outage too, so a revoke or a removal
    never goes through without the doctor having been hidden. The response body is never logged:
    ids and the status only."""
    path = f"/internal/tenants/{tenant_id}/professionals/{professional_id}/active"
    resp = await _request(
        "PUT",
        path,
        json={"active": active, "only_if_unconfigured_invitee": only_if_unconfigured_invitee},
        preserve_professional_refusals=True,
    )
    if resp is None:
        return ProfessionalActiveResult(ACTIVE_UNAVAILABLE)
    status = resp.status_code
    try:
        body = resp.json()
    except ValueError:
        body = None
    detail = body.get("detail") if isinstance(body, dict) else None
    if status == 404 and detail == _UNKNOWN_PROFESSIONAL:
        return ProfessionalActiveResult(ACTIVE_NOT_FOUND)
    if status in (403, 409) and detail in _PROFESSIONAL_PLAN_REFUSALS:
        return ProfessionalActiveResult(ACTIVE_REFUSED, refusal=detail)
    if (
        status == 200
        and isinstance(body, dict)
        and all(isinstance(body.get(key), bool) for key in ("was_active", "is_active", "changed"))
        and _answer_matches_request(
            body["is_active"],
            active=active,
            only_if_unconfigured_invitee=only_if_unconfigured_invitee,
        )
    ):
        return ProfessionalActiveResult(
            ACTIVE_OK,
            was_active=body["was_active"],
            is_active=body["is_active"],
            changed=body["changed"],
        )
    logger.warning(
        "secretaria_set_professional_active_failed",
        tenant_id=str(tenant_id),
        professional_id=str(professional_id),
        upstream_status=status,
    )
    return ProfessionalActiveResult(ACTIVE_UNAVAILABLE)


@dataclass(frozen=True)
class ContactEmailResult:
    """Tagged outcome of a contact-email call; `contact_email` is set only for `OK`.

    `status` is one of `CONTACT_EMAIL_*` — business outcomes, not raw HTTP codes."""

    status: str
    contact_email: str | None = None


CONTACT_EMAIL_OK = "ok"
CONTACT_EMAIL_NOT_FOUND = "not_found"  # secretaria has no row for this tenant
CONTACT_EMAIL_INVALID = "invalid"  # secretaria refused the address (422)
CONTACT_EMAIL_UNAVAILABLE = "unavailable"  # unconfigured/unreachable/401/403/5xx/bad body


def _contact_email_result(resp: httpx.Response | None, *, tenant_id: UUID) -> ContactEmailResult:
    """Fold a secretaria answer into a `ContactEmailResult`. Never logs the address."""
    if resp is None:
        return ContactEmailResult(CONTACT_EMAIL_UNAVAILABLE)
    if resp.status_code == 404:
        return ContactEmailResult(CONTACT_EMAIL_NOT_FOUND)
    if resp.status_code == 422:
        return ContactEmailResult(CONTACT_EMAIL_INVALID)
    if resp.status_code != 200:
        logger.warning(
            "secretaria_contact_email_failed",
            tenant_id=str(tenant_id),
            upstream_status=resp.status_code,
        )
        return ContactEmailResult(CONTACT_EMAIL_UNAVAILABLE)
    try:
        body = resp.json()
    except ValueError:
        body = None
    if not isinstance(body, dict) or "contact_email" not in body:
        logger.warning("secretaria_contact_email_bad_body", tenant_id=str(tenant_id))
        return ContactEmailResult(CONTACT_EMAIL_UNAVAILABLE)
    value = body["contact_email"]
    if value is not None and not isinstance(value, str):
        logger.warning("secretaria_contact_email_bad_body", tenant_id=str(tenant_id))
        return ContactEmailResult(CONTACT_EMAIL_UNAVAILABLE)
    return ContactEmailResult(CONTACT_EMAIL_OK, value)


async def get_contact_email(tenant_id: UUID) -> ContactEmailResult:
    """`GET /internal/tenants/{id}/contact-email` — the clinic's operational e-mail."""
    resp = await _request("GET", f"/internal/tenants/{tenant_id}/contact-email")
    return _contact_email_result(resp, tenant_id=tenant_id)


async def set_contact_email(tenant_id: UUID, contact_email: str | None) -> ContactEmailResult:
    """`PATCH /internal/tenants/{id}/contact-email` — set it, or clear it with `None`.
    The address is sent in the body only; it is never logged here."""
    resp = await _request(
        "PATCH",
        f"/internal/tenants/{tenant_id}/contact-email",
        json={"contact_email": contact_email},
    )
    return _contact_email_result(resp, tenant_id=tenant_id)


async def activate_tenant(tenant_id: UUID) -> dict[str, Any] | None:
    """`POST /internal/tenants/{id}/activate` — `None` on any failure (fail-soft; the
    ativo transition simply stays pending and is retried on the next config-status
    pull, `services/onboarding_sync.py::refresh_config_status`)."""
    resp = await _request("POST", f"/internal/tenants/{tenant_id}/activate", json={})
    if resp is None or resp.status_code >= 400:
        return None
    return resp.json()


async def send_notification_email(to: str, template: str, variables: dict[str, Any]) -> bool:
    """`POST /internal/notifications/email` — fire-and-forget. Returns whether it was
    queued; callers NEVER let a `False` block the operation that triggered the email
    (CONTRACT_onboarding_v1.md: the connection-success and professional-invite emails
    are both explicitly fail-soft — the invite response carries `invite_link` regardless
    so the owner can always share it manually)."""
    resp = await _request(
        "POST",
        "/internal/notifications/email",
        json={"to": to, "template": template, "variables": variables},
    )
    if resp is not None and resp.status_code >= 400:
        # The `None` paths already log inside `_request`; this one did not, and that is
        # how a refused send stayed invisible on BOTH sides of the mesh. Template and
        # status only — never `to` (PII) and never `variables`, which on the patient-login
        # path carries the one-time `code` itself.
        logger.warning(
            "secretaria_notification_email_refused",
            template=template,
            upstream_status=resp.status_code,
        )
    if resp is None or resp.status_code >= 400:
        return False
    return resp.json().get("queued") is True
