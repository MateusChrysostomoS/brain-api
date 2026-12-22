"""The switchboard — one patient session, two product backends, zero text classification.

WHICH PRODUCT A MESSAGE BELONGS TO IS NEVER INFERRED HERE. The client says it, in the URL
(`/patient-access/threads/{product}/messages`), because the patient already said it by
picking a tab. Reading the text to guess would be a second, silent router that disagrees
with the one the patient can see — and would send an anamnesis answer to the booking
agent the first time someone types "sim". The only decision this module makes is whether
the named product is one the CLINIC actually has, which is an entitlement read, not a
guess.

TWO KEYS, TWO HEADERS, AND THEY ARE NOT INTERCHANGEABLE.
  secretarIA  ->  `X-Internal-Api-Key`  =  SECRETARIA_API_KEY
  PreCheck    ->  `X-Internal-Token`    =  PRECHECK_INTERNAL_TOKEN
Both are SERVICE-PAIR secrets (`auth-jwt-multitenant`): they authenticate brain-api to a
sibling service and nothing else. They are used HERE, on the outbound hop, precisely
because this hop is service-to-service. They authenticate NO end user — the patient's own
request into brain-api was authenticated one layer up by a scoped session token, and that
token never travels onward. Anyone tempted to let a browser present one of these keys
should re-read `api/internal.py`: the same secret would then be a login for every tenant
at once.

FAIL CLOSED, BUT SAY WHICH KIND OF CLOSED. An unconfigured upstream and a refused product
are different facts for the patient: "this clinic does not offer that here" (403) must
never be spelled the same as "the service is down" (502/503), or a support call about a
missing tab becomes unanswerable.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime
from typing import Any, BinaryIO
from uuid import UUID

import httpx
from fastapi import HTTPException, status
from fastapi.concurrency import run_in_threadpool

from brain_api.config import get_settings
from brain_api.core import attachments
from brain_api.core.attachments import AttachmentKind, CheckedAttachment
from brain_api.core.logging import get_logger
from brain_api.schemas.entitlement import EntitlementOut

logger = get_logger(__name__)

PRODUCT_SECRETARIA = "secretaria"
PRODUCT_PRECHECK = "precheck"
#: Display order of the tabs the patient sees; also the iteration order of `/threads`.
PRODUCTS: tuple[str, ...] = (PRODUCT_SECRETARIA, PRODUCT_PRECHECK)
#: Products that take a file FROM the patient (`send_attachment`). The validation in
#: `core/attachments.py` is product-agnostic and is the same for both. PreCheck joined on
#: 2026-09-22 with its own wire (raw bytes, see `send_attachment`).
ATTACHMENT_PRODUCTS: frozenset[str] = frozenset({PRODUCT_SECRETARIA, PRODUCT_PRECHECK})
#: Products whose transcript carries a file reference that streams BACK to the browser
#: (`_project_attachments`, `open_media`). Not the same set: PreCheck keeps an exam for its
#: pipeline and answers with a plain text bubble ("📎 Imagem enviada"), never a reference, so
#: it has no media route to stream from.
MEDIA_PRODUCTS: frozenset[str] = frozenset({PRODUCT_SECRETARIA})
#: Products whose transcript carries a delivery state and that take a patient read mark
#: (`mark_read`). PreCheck is out of this round for the same reason as attachments
#: (z_prompts/PROMPT_BRAIN_MESSAGE_STATUS_ENTREGA_2_BRAIN_API.md, decision 1).
READ_RECEIPT_PRODUCTS: frozenset[str] = frozenset({PRODUCT_SECRETARIA})
#: Products whose cards page a long list server-side (`list_options`, TASK-082). PreCheck's lists
#: are short and inline, so it has no options route to ask.
OPTIONS_PRODUCTS: frozenset[str] = frozenset({PRODUCT_SECRETARIA})
#: The ceilings of that route (tasks/TASK-082/CONTRACT.md §c5), owned here so the router and the
#: relay cannot drift: a page is at most 10 rows, a search at most 40 characters once trimmed, and
#: the cursor is opaque — only its alphabet and length are checked, never its content.
OPTIONS_PAGE_SIZE_MAX = 10
OPTIONS_QUERY_MAX_CHARS = 40
OPTIONS_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,200}")
#: The four answers this route adds. One 404 for every reason a card may not be read (unknown id,
#: another patient's, another clinic's, a card with no pointer, a product without lists).
#: `invalid_options_request` is a body that is not the shape of `{cursor, page_size, q}` at all
#: (a wrong type for `page_size`, an unknown key, an array): it names no field and echoes nothing.
OPTIONS_NOT_FOUND = "options_not_found"
INVALID_OPTIONS_QUERY = "invalid_options_query"
INVALID_OPTIONS_REQUEST = "invalid_options_request"
INVALID_CURSOR = "invalid_cursor"
#: What one row of a page may carry to the browser (D12 b) — secretarIA's page is passed through an
#: allowlist, so a field it grows later (a scope, a clinic id...) never reaches the patient.
_OPTIONS_ITEM_FIELDS = ("id", "title", "description")

# secretarIA's inbound scheme (secretaria api/internal.py: APIKeyHeader X-Internal-Api-Key).
_SECRETARIA_KEY_HEADER = "X-Internal-Api-Key"
# PreCheck's inbound scheme (PreCheck app/core/deps.py: require_internal_api_token). A
# DIFFERENT header AND a different secret from secretarIA's — the two services were built
# independently and never converged on one name. Sending either key under the other
# header authenticates nothing.
_PRECHECK_TOKEN_HEADER = "X-Internal-Token"


def available_products(ent: EntitlementOut) -> list[str]:
    """The products this tenant may talk to on the Brain-Message channel, in tab order.

    TWO gates, both required, and they answer different questions:
      * `channels.brain_message` — is this clinic reachable on this CHANNEL at all? Off
        means no thread exists, however many products were bought. A patient holding a
        valid session for a clinic that has since switched the channel off sees nothing,
        which is the honest answer.
      * `products.{secretaria,precheck}` — did this clinic buy that PRODUCT?

    Collapsing them into one flag was tempting and is wrong: a clinic turning WhatsApp
    back on for a migration would silently lose its products, or a clinic without
    PreCheck would get a PreCheck tab. They are independent facts (see `ChannelsOut`).
    """
    if not ent.channels.brain_message:
        return []
    enabled = {
        PRODUCT_SECRETARIA: ent.products.secretaria,
        PRODUCT_PRECHECK: ent.products.precheck,
    }
    return [product for product in PRODUCTS if enabled[product]]


def default_product(ent: EntitlementOut) -> str | None:
    """The thread a link that names NO product opens on — the first one offered, or None.

    `available_products` is already in tab order (`PRODUCTS`), so this is literally "the tab
    the portal lands on". Deriving it from that list instead of hardcoding `"secretaria"` is
    the point: a clinic that has only PreCheck lands on PreCheck, and the answer here cannot
    drift from the tabs the patient actually sees.
    """
    offered = available_products(ent)
    return offered[0] if offered else None


def require_product(ent: EntitlementOut, product: str) -> None:
    """403 unless `product` is one this tenant may reach right now.

    The SAME 403 for "no such product", "not bought" and "channel off": distinguishing
    them would let a patient session enumerate what a clinic pays for.
    """
    if product not in available_products(ent):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "product_unavailable")


def _upstream(product: str) -> tuple[str, dict[str, str]]:
    """`(base_url, headers)` for `product`, or 503 when its leg of the mesh is unset.

    503 and not 502: nothing failed upstream — this deployment simply has no address or
    no key for that service, which is an operator fact, not a patient-visible outage of
    the sibling. Neither secret is ever returned to a caller or logged; only WHICH one is
    missing is (the name, never the value).
    """
    settings = get_settings()
    if product == PRODUCT_SECRETARIA:
        base, key, header = (
            settings.SECRETARIA_BASE_URL,
            settings.SECRETARIA_API_KEY,
            _SECRETARIA_KEY_HEADER,
        )
        missing = "SECRETARIA_BASE_URL" if not base else "SECRETARIA_API_KEY"
    elif product == PRODUCT_PRECHECK:
        base, key, header = (
            settings.PRECHECK_BASE_URL,
            settings.PRECHECK_INTERNAL_TOKEN,
            _PRECHECK_TOKEN_HEADER,
        )
        missing = "PRECHECK_BASE_URL" if not base else "PRECHECK_INTERNAL_TOKEN"
    else:  # pragma: no cover - `require_product` rejects unknown products first.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "product_unavailable")

    if not base or not key:
        logger.warning("switchboard_unconfigured", product=product, reason=missing)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "product_channel_unconfigured")
    return base, {header: key}


async def _call(
    product: str,
    method: str,
    path: str,
    *,
    json: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    content: AsyncIterator[bytes] | None = None,
    content_headers: dict[str, str] | None = None,
    timeout: float | None = None,
    refusals: frozenset[str] = frozenset(),
    translate: Callable[[httpx.Response], HTTPException | None] | None = None,
) -> Any:
    """One authenticated hop into a sibling service. Upstream bodies NEVER reach the patient.

    A patient is not an operator: secretarIA's and PreCheck's error bodies name flows,
    clinics and internal states, and forwarding them would leak the mesh's shape to
    anyone with an e-mail address. So every upstream failure collapses to one of two
    generic answers, and the detail goes to the log instead.

    The one status that is passed THROUGH in spirit is 503: PreCheck answers it for
    `stage_unsupported_on_channel` and `clinic_flow_not_configured`, which are real
    "try again / not available here" facts the client should show as such rather than as
    a hard error.

    `refusals` names the attachment refusals a caller lets through (`send_attachment`,
    `attachments.PRODUCT_REFUSALS`): an upstream 4xx whose `detail.code` is one of them, at
    the status this service's own table gives it, becomes that `AttachmentRefused` — this
    service's code and sentence, still never the upstream's body.

    `translate` is the same idea for a route whose 4xx are the PATIENT'S facts rather than a
    broken mesh (`list_options`: a card that is not theirs, a search the product refused). It is
    asked about every 4xx and either returns the `HTTPException` — this service's status and
    code — or `None`, and `None` falls through to the opaque 502 below like any other 4xx. The
    upstream's body is read at most for a `detail.code`, never echoed.
    """
    base, headers = _upstream(product)
    settings = get_settings()
    if timeout is None:
        timeout = (
            settings.SECRETARIA_TIMEOUT_SECONDS
            if product == PRODUCT_SECRETARIA
            else settings.PRECHECK_TIMEOUT_SECONDS
        )
    try:
        async with httpx.AsyncClient(base_url=base, timeout=timeout) as client:
            resp = await client.request(
                method,
                path,
                headers={**headers, **(content_headers or {})},
                json=json,
                params=params,
                content=content,
            )
    except httpx.RequestError as exc:
        logger.warning(
            "switchboard_upstream_unreachable", product=product, error=type(exc).__name__
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "product_unreachable") from exc

    code = _refusal_code(resp) if refusals and 400 <= resp.status_code < 500 else None
    # `.get`: a code a caller lists but the table lacks falls through to the opaque 502 below
    # instead of a KeyError — the table, not the caller, decides what a refusal is.
    table_status = attachments.REFUSALS.get(code, (None, ""))[0] if code in refusals else None
    if table_status == resp.status_code:
        logger.info(
            "switchboard_upstream_refused",
            product=product,
            path=path,
            status=resp.status_code,
            code=code,
        )
        raise attachments.AttachmentRefused(code)
    if translate is not None and 400 <= resp.status_code < 500:
        translated = translate(resp)
        if translated is not None:
            logger.info(
                "switchboard_upstream_refused",
                product=product,
                path=path,
                status=resp.status_code,
            )
            raise translated
    if resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        logger.warning("switchboard_upstream_degraded", product=product, path=path)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "product_temporarily_unavailable")
    if resp.status_code >= 400:
        # 401/403 here means the shared key is WRONG (both sides set, different values) —
        # an operator problem that must never surface as the patient's own 401.
        logger.error(
            "switchboard_upstream_error",
            product=product,
            path=path,
            status=resp.status_code,
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "product_error")
    try:
        return resp.json()
    except ValueError:  # pragma: no cover - a 2xx non-JSON body is a contract break.
        logger.error("switchboard_upstream_not_json", product=product, path=path)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "product_error") from None


def _refusal_code(resp: httpx.Response) -> str | None:
    """`detail.code` of an upstream error body shaped `{"detail": {"code": ...}}`, else None."""
    try:
        body = resp.json()
    except ValueError:
        return None
    detail = body.get("detail") if isinstance(body, dict) else None
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None


async def pending_otp_is_paused(*, tenant_id: UUID, patient_ref: UUID) -> bool:
    """Let the legacy OTP routes respect the same pause as the Portal conversation."""
    try:
        payload = await _call(
            PRODUCT_SECRETARIA,
            "GET",
            "/internal/brain-message/otp-silence",
            params={"tenant_id": str(tenant_id), "external_id": str(patient_ref)},
            timeout=2.0,
        )
    except (HTTPException, httpx.InvalidURL):
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "product_temporarily_unavailable"
        ) from None
    if not isinstance(payload, dict) or not isinstance(payload.get("paused"), bool):
        logger.warning("switchboard_pending_otp_pause_contract")
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "product_temporarily_unavailable"
        )
    return payload["paused"]


async def send_message(
    product: str,
    *,
    tenant_id: UUID,
    patient_ref: str,
    text: str,
    patient_name: str | None = None,
    interactive_reply_id: str | None = None,
) -> dict[str, Any]:
    """Relay one patient message to `product`'s inbound endpoint.

    The two contracts differ in shape AND in kind, and the difference is not cosmetic:

    * secretarIA takes `external_id` and answers 202 with `{"status": "queued"}` — the
      agent turn runs on its arq worker, so there is no reply to return. The client polls.
    * PreCheck takes `session_ref` and answers 200 with the whole next turn, synchronously
      (its `/agent/next-question` was always called that way).

    Both bodies are built field-by-field rather than by splatting a dict: PreCheck's
    request model is `extra="forbid"`, so one stray key — `dedupe_id`, say, which
    secretarIA accepts — is a 422 from a service that is working perfectly
    (`frozen-contract-migration`).

    `tenant_id` and `patient_ref` come from the validated session, never from the request
    body. That is the whole tenant-isolation argument for this hop: a patient cannot name
    a clinic or a patient handle, so there is nothing to tamper with.

    `interactive_reply_id` (a tap on a reply button / list row) rides only on the
    secretarIA leg: it is the one product whose inbound contract knows the field, and
    sending it to PreCheck would be the exact stray-key 422 described above. PreCheck's
    questionnaire accepts the option's label as `text`, which the client sends either way.
    """
    if product == PRODUCT_SECRETARIA:
        body: dict[str, Any] = {
            "tenant_id": str(tenant_id),
            "external_id": patient_ref,
            "text": text,
        }
        if patient_name:
            body["patient_name"] = patient_name
        if interactive_reply_id:
            body["interactive_reply_id"] = interactive_reply_id
        return await _call(product, "POST", "/internal/brain-message/inbound", json=body)

    body = {
        "tenant_id": str(tenant_id),
        "session_ref": patient_ref,
        "text": text,
    }
    if patient_name:
        body["patient_name"] = patient_name
    return await _call(product, "POST", "/internal/brain-message/inbound", json=body)


async def list_messages(
    product: str,
    *,
    tenant_id: UUID,
    patient_ref: str,
    since: str | None = None,
    before: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Poll `product` for this patient's transcript.

    Polling, not WebSockets, on purpose for this first version: secretarIA answers 202 and
    finishes the turn on a worker, so SOMETHING has to ask again either way, and a poll is
    a plain GET through the same nginx proxy the rest of the mesh already goes through. A
    push channel (SSE or a socket) is a real future optimization — it would cut the idle
    request rate and the "reply appears up to one interval late" feel — and it is NOT a
    requirement of this round. Recorded here so it is a decision, not an oversight.

    Both GET routes carry the tenant determined by the authenticated patient
    session. PreCheck filters the bm: session by clinic as well as reference;
    references shared across clinics therefore cannot cross the boundary.

    DELIVERY STATE (2026-09-19). secretarIA's messages carry `status` (enviado | entregue |
    lido | falhou), `delivered_at`, `read_at` and `updated_at`, and they pass through here
    untouched: the state is derived ONCE, by secretarIA (`models/message.py::status_of`
    there), and a second derivation here could only disagree with it. For the same reason
    `since` stays opaque — on secretarIA it now means "CHANGED strictly after" (compared
    against `updated_at`), so one message can come back on several polls as its state moves,
    and the client upserts by `id`. This service never filters, dedupes or re-sorts rows.
    """
    if product == PRODUCT_SECRETARIA:
        params: dict[str, Any] = {"tenant_id": str(tenant_id), "limit": limit}
        if since:
            params["since"] = since
        if before:
            params["before"] = before
        payload = await _call(
            product,
            "GET",
            f"/internal/brain-message/conversations/{patient_ref}/messages",
            params=params,
        )
        return _project_attachments(product, payload)

    params = {"tenant_id": str(tenant_id)}
    if since:
        params["since"] = since
    return await _call(
        product,
        "GET",
        f"/internal/brain-message/sessions/{patient_ref}/messages",
        params=params,
    )


# --- Opening the conversation (2026-09-19): the automation speaks first --------------------

_OPEN_PATH = "/internal/brain-message/open"

#: Outcomes of `open_conversation`, for the log line and for tests. They are OBSERVATIONS,
#: never a decision the caller acts on: every one of them means "the patient's request is
#: finished either way". `queued` = secretarIA created the conversation and enqueued the
#: greeting (202); `exists` = there was already a conversation with a message, so nothing was
#: sent (200); `unconfigured` = this deployment has no secretarIA leg; `failed` = anything
#: else, including a 404 from a secretarIA that does not have the route yet.
OPEN_QUEUED = "queued"
OPEN_EXISTS = "exists"
OPEN_UNCONFIGURED = "unconfigured"
OPEN_FAILED = "failed"


async def open_conversation(
    *, tenant_id: UUID, patient_ref: str, patient_name: str | None = None,
    entry_context: dict | None = None,
) -> str:
    """Ask secretarIA to open this patient's conversation and greet them — FIRE AND FORGET.

    THE ONE FUNCTION IN THIS MODULE THAT NEVER RAISES, and the module's "fail closed, loudly"
    rule is suspended here on purpose. Every other hop happens while a patient waits for its
    answer, so a failure has to become their error. This one has no patient waiting: it is a
    side effect scheduled AFTER the response to `POST /patient-access/pending` (or
    `POST /patient-access/clinics`) has already been written. There is nothing left to fail.
    Turning an unreachable secretarIA into an exception here could only mean one thing — a
    patient who opened a clinic's link gets an error instead of a conversation, because the
    clinic's *greeting* could not be sent. That trade is never worth making.

    NO INBOUND MESSAGE IS FABRICATED. This route exists precisely so the greeting does not
    need one: secretarIA's conversation is otherwise born only from a patient message
    (`workers/tasks.py::_get_or_create_conversation` there), and the alternative — relaying a
    synthetic "oi" the patient never typed — would put a bubble in their own transcript that
    they did not write. TASK-003 §2 forbids it, and so does the `/pending` docstring's
    "NOTHING IS PRE-CREATED UPSTREAM" note, which this replaces for secretarIA only.

    IDEMPOTENCE IS THE CALLEE'S, NOT OURS. secretarIA answers `200 {"status": "exists"}` when
    the conversation already has a message and only `202 {"status": "queued"}` when it is
    genuinely new (TASK-003 §2). That is why this may be called from two places without any
    state kept here, and why a retry is harmless: guessing locally whether a greeting is due
    would be a second, silently diverging copy of a decision secretarIA already owns.

    Returns one of the `OPEN_*` constants, for the caller's tests and this module's log —
    never for control flow. `patient_name` is PII and is forwarded but never logged; nor is
    the handle, for the reason `services/patient_access.py` gives (it would line one person's
    visits up across clinics in the log).
    """
    try:
        base, headers = _upstream(PRODUCT_SECRETARIA)
    except HTTPException:
        # `_upstream` raises the patient-facing 503 this path has nobody to show it to.
        logger.warning("brain_message_open_unconfigured", tenant_id=str(tenant_id))
        return OPEN_UNCONFIGURED

    body: dict[str, Any] = {
        "tenant_id": str(tenant_id),
        "external_id": patient_ref,
        "patient_name": patient_name,
    }
    if entry_context is not None:
        body["entry_context"] = entry_context
    try:
        async with httpx.AsyncClient(
            base_url=base, timeout=get_settings().SECRETARIA_TIMEOUT_SECONDS
        ) as client:
            resp = await client.request("POST", _OPEN_PATH, headers=headers, json=body)
    except httpx.HTTPError as exc:
        # `HTTPError`, not `RequestError`: a background task swallowing its own failure must
        # not be the thing that lets a read/decode error escape into the server's task log.
        logger.warning(
            "brain_message_open_unreachable", tenant_id=str(tenant_id), error=type(exc).__name__
        )
        return OPEN_FAILED
    except Exception as exc:  # noqa: BLE001 - see below; the docstring's promise is absolute
        # The only blanket catch in this module, and it is load-bearing rather than lazy.
        # "Never raises" has to hold for EVERY exception, not the expected ones: `httpx.
        # InvalidURL` is not an `HTTPError` (it inherits straight from `Exception`), so an
        # operator typo in `SECRETARIA_BASE_URL` would otherwise escape a background task and
        # surface as "Exception in ASGI application" AFTER a perfectly good response — the
        # most confusing possible failure. `Exception`, not `BaseException`, so a
        # `CancelledError` during shutdown still propagates and the task is cancelled properly.
        logger.error(
            "brain_message_open_unexpected_error",
            tenant_id=str(tenant_id),
            error=type(exc).__name__,
        )
        return OPEN_FAILED

    if resp.status_code == status.HTTP_202_ACCEPTED:
        logger.info("brain_message_open_queued", tenant_id=str(tenant_id))
        return OPEN_QUEUED
    if resp.status_code == status.HTTP_200_OK:
        logger.info("brain_message_open_exists", tenant_id=str(tenant_id))
        return OPEN_EXISTS
    # 404 included, and expected during the rollout window: this service may go live before
    # secretarIA has the route. The greeting simply does not happen, which is exactly today's
    # behaviour — the patient can still write first (`brain-mesh-opaque-5xx-diagnosis`: the
    # status is logged so a missing route is not mistaken for a mesh outage).
    logger.warning(
        "brain_message_open_refused", tenant_id=str(tenant_id), upstream_status=resp.status_code
    )
    return OPEN_FAILED


_REGISTERED_PATH = "/internal/brain-message/registered-patients"


async def announce_registered_patient(
    *, tenant_id: UUID, patient_ref: str, name: str, email: str
) -> None:
    """Tell secretarIA the clinic registered this patient, so its Chat lists them. NEVER RAISES.

    No message is sent to anyone: secretarIA only creates the (empty) conversation. Scheduled
    after the registration's own answer, and losing it is cheap - booking the consultation
    creates the same conversation, and looking the patient up again repeats this call. Name and
    e-mail are PII: forwarded, never logged.
    """
    try:
        base, headers = _upstream(PRODUCT_SECRETARIA)
        async with httpx.AsyncClient(
            base_url=base, timeout=get_settings().SECRETARIA_TIMEOUT_SECONDS
        ) as client:
            resp = await client.request(
                "POST",
                _REGISTERED_PATH,
                headers=headers,
                json={
                    "tenant_id": str(tenant_id),
                    "external_id": patient_ref,
                    "name": name,
                    "email": email,
                },
            )
    except Exception as exc:  # noqa: BLE001 - "never raises" must hold for EVERY exception
        logger.warning(
            "registered_patient_announce_failed",
            tenant_id=str(tenant_id),
            error=type(exc).__name__,
        )
        return
    logger.info(
        "registered_patient_announced",
        tenant_id=str(tenant_id),
        upstream_status=resp.status_code,
    )


_MERGE_PATH = "/internal/brain-message/visits/merge"
MERGE_QUEUED = "queued"
MERGE_UNCONFIGURED = "unconfigured"
MERGE_FAILED = "failed"
# 404/405/422: a secretarIA that does not know the route or the early body (an OLD one,
# during the rollout). Retrying cannot help, so it is told apart from `MERGE_FAILED`.
MERGE_REFUSED = "refused"
_MERGE_REFUSALS = frozenset({404, 405, 422})
# Seconds to wait BEFORE each attempt of `merge_visit_early`: now, +2 s, +8 s later.
_MERGE_RETRY_DELAYS: tuple[float, ...] = (0, 2, 8)


async def merge_visit(*, tenant_id: UUID, visit_ref: str, into_ref: str, early: bool) -> str:
    """Ask secretarIA to fold a visit's conversation into the account's — FIRE AND FORGET.

    Same contract as `open_conversation`: it never raises, because it runs after a response
    has been written and there is nobody to show an error to. A secretarIA that has not got
    the route yet answers 404 — the visit's chat is then simply left orphaned, exactly
    today's behaviour. Handles are ids, never logged.

    Since TASK-107 it is asked at two moments, and `early` — which has NO default, so a
    caller cannot forget to choose — says which one, because the BODY differs (H-08):

    - `early=False`, from `POST /pending/complete`: the LEGACY body, exactly as before
      TASK-107, with no `browser_completed` key. It is what an old brain-api has always
      sent after the complete, so a new secretarIA reads its absence as "the browser
      already switched".
    - `early=True`, from the internal code verification: the same body plus an explicit
      `"browser_completed": false` (the browser has NOT switched yet; the merge may only
      run when the visit is quiet). An old secretarIA refuses it with 422 and nothing
      happens, which is the wanted degradation.
    """
    try:
        base, headers = _upstream(PRODUCT_SECRETARIA)
    except HTTPException:
        logger.warning("brain_message_merge_unconfigured", tenant_id=str(tenant_id))
        return MERGE_UNCONFIGURED
    body: dict[str, Any] = {
        "tenant_id": str(tenant_id),
        "visit_external_id": visit_ref,
        "into_external_id": into_ref,
    }
    if early:
        body["browser_completed"] = False
    try:
        async with httpx.AsyncClient(
            base_url=base, timeout=get_settings().SECRETARIA_TIMEOUT_SECONDS
        ) as client:
            resp = await client.request("POST", _MERGE_PATH, headers=headers, json=body)
    except Exception as exc:  # noqa: BLE001 - "never raises" must hold for EVERY exception
        logger.error(
            "brain_message_merge_unexpected_error",
            tenant_id=str(tenant_id),
            error=type(exc).__name__,
        )
        return MERGE_FAILED
    if resp.status_code == status.HTTP_202_ACCEPTED:
        logger.info("brain_message_merge_queued", tenant_id=str(tenant_id))
        return MERGE_QUEUED
    logger.warning(
        "brain_message_merge_refused", tenant_id=str(tenant_id), upstream_status=resp.status_code
    )
    return MERGE_REFUSED if resp.status_code in _MERGE_REFUSALS else MERGE_FAILED


async def _merge_with_retries(
    *, tenant_id: UUID, visit_ref: str, into_ref: str, early: bool
) -> str:
    result = MERGE_FAILED
    for attempt, delay in enumerate(_MERGE_RETRY_DELAYS, start=1):
        if delay:
            await asyncio.sleep(delay)
        result = await merge_visit(
            tenant_id=tenant_id, visit_ref=visit_ref, into_ref=into_ref, early=early
        )
        if result != MERGE_FAILED:
            return result
        logger.warning(
            "brain_message_merge_attempt_failed",
            tenant_id=str(tenant_id),
            early=early,
            attempt=attempt,
            attempts=len(_MERGE_RETRY_DELAYS),
        )
    return result


async def merge_visit_early(*, tenant_id: UUID, visit_ref: str, into_ref: str) -> str:
    """The early merge request, tried up to 3 times (now, +2 s, +8 s) — FIRE AND FORGET.

    Runs as a background task after the code verification, where one lost POST would leave
    no durable request on secretarIA's side (TASK-107, M-08). Retried on a network error,
    timeout, 5xx or any answer that is not 202; NOT on 404/405/422 (an old secretarIA) nor
    when the mesh is unset. Never raises. Whoever sends it records the 202 (see
    `services/portal/visit_merge_reconcile.py`), and the hourly pass there re-sends it
    until it is accepted. Logs carry the clinic and the attempt, never a handle.
    """
    return await _merge_with_retries(
        tenant_id=tenant_id, visit_ref=visit_ref, into_ref=into_ref, early=True
    )


async def merge_visit_switched(*, tenant_id: UUID, visit_ref: str, into_ref: str) -> str:
    """The request that follows `POST /pending/complete` (LEGACY body), with the same 3 tries.

    The complete has already revoked the visit when this runs, so a lost request is not
    recoverable from the browser (TASK-107, H-12): the 202 is recorded and the hourly
    reconciliation re-sends it until accepted. Never raises.
    """
    return await _merge_with_retries(
        tenant_id=tenant_id, visit_ref=visit_ref, into_ref=into_ref, early=False
    )


_MERGE_STATE_PATH = "/internal/brain-message/visits/merge-state"
MERGE_STATE_WAITING = "waiting"
MERGE_STATE_MERGING = "merging"
MERGE_STATE_MERGED = "merged"
_MERGE_STATES = frozenset({MERGE_STATE_WAITING, MERGE_STATE_MERGING, MERGE_STATE_MERGED})
# A secretarIA that does not have the route yet (rollout order) answers one of these.
_MERGE_STATE_NO_ROUTE = frozenset(
    {
        status.HTTP_404_NOT_FOUND,
        status.HTTP_405_METHOD_NOT_ALLOWED,
        422,  # the constant's name changed across Starlette versions; the number did not
    }
)


async def merge_state(*, tenant_id: UUID, visit_ref: str, into_ref: str) -> str | None:
    """Where secretarIA's merge of this visit stands — SYNCHRONOUS, one try, never raises.

    Asked on every `/pending/status` poll of a verified visit that a twin identity replaces
    (TASK-107), so the Portal knows when it may switch. Returns what the status route puts in
    its `merge` field:

    - `"waiting"` / `"merging"` / `"merged"` -> the same word;
    - `None` -> "no opinion", the Portal completes as it always did: `{"state": "none"}`, a
      word this code does not know, an unset mesh, or a secretarIA without the route
      (404/405/422);
    - `"waiting"` also for a broken hop (network, timeout, 5xx, any other status): a failure
      says nothing about the merge, so it must never be read as "done" — the next poll asks
      again.

    The short timeout is its own setting. Handles are ids and never logged.
    """
    try:
        base, headers = _upstream(PRODUCT_SECRETARIA)
    except HTTPException:
        logger.warning("brain_message_merge_state_unconfigured", tenant_id=str(tenant_id))
        return None
    body = {
        "tenant_id": str(tenant_id),
        "visit_external_id": visit_ref,
        "into_external_id": into_ref,
    }
    try:
        async with httpx.AsyncClient(
            base_url=base, timeout=get_settings().SECRETARIA_MERGE_STATE_TIMEOUT_SECONDS
        ) as client:
            resp = await client.request("POST", _MERGE_STATE_PATH, headers=headers, json=body)
    except Exception as exc:  # noqa: BLE001 - "never raises" must hold for EVERY exception
        logger.warning(
            "brain_message_merge_state_unreachable",
            tenant_id=str(tenant_id),
            error=type(exc).__name__,
        )
        return MERGE_STATE_WAITING
    if resp.status_code in _MERGE_STATE_NO_ROUTE:
        logger.info(
            "brain_message_merge_state_no_route",
            tenant_id=str(tenant_id),
            upstream_status=resp.status_code,
        )
        return None
    if resp.status_code != status.HTTP_200_OK:
        logger.warning(
            "brain_message_merge_state_refused",
            tenant_id=str(tenant_id),
            upstream_status=resp.status_code,
        )
        return MERGE_STATE_WAITING
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    answer = payload.get("state") if isinstance(payload, dict) else None
    return answer if isinstance(answer, str) and answer in _MERGE_STATES else None


_DISCARD_PATH = "/internal/brain-message/visits/discard"
DISCARD_DISCARDED = "discarded"
DISCARD_ABSENT = "absent"
DISCARD_NOT_EMPTY = "not_empty"
DISCARD_FAILED = "failed"
DISCARD_UNCONFIGURED = "unconfigured"


async def discard_empty_visit(*, tenant_id: UUID, visit_ref: str) -> str:
    """Ask secretarIA to delete an EMPTY visit's conversation — and wait for the answer.

    The retention job (`services/portal/visit_retention.py`, TASK-042) deletes its own rows
    ONLY after this returns `DISCARD_DISCARDED`; every other outcome keeps them. Unlike
    `merge_visit` this is synchronous, because the answer is the permission.

    Outcomes: `200 {"status": "discarded"}` -> `DISCARD_DISCARDED`, `200 {"status":
    "absent"}` -> `DISCARD_ABSENT` (secretarIA never had it), `409` -> `DISCARD_NOT_EMPTY`
    (the patient wrote, booked or holds a slot), anything else -> `DISCARD_FAILED` (including
    404 while secretarIA does not have the route yet: the visit simply stays). Never raises;
    the handle is an id and still never logged.
    """
    try:
        base, headers = _upstream(PRODUCT_SECRETARIA)
    except HTTPException:
        return DISCARD_UNCONFIGURED
    body = {"tenant_id": str(tenant_id), "external_id": visit_ref}
    try:
        async with httpx.AsyncClient(
            base_url=base, timeout=get_settings().SECRETARIA_TIMEOUT_SECONDS
        ) as client:
            resp = await client.request("POST", _DISCARD_PATH, headers=headers, json=body)
    except Exception as exc:  # noqa: BLE001 - "never raises" must hold for EVERY exception
        logger.warning(
            "visit_retention_discard_error", tenant_id=str(tenant_id), error=type(exc).__name__
        )
        return DISCARD_FAILED
    if resp.status_code == status.HTTP_409_CONFLICT:
        return DISCARD_NOT_EMPTY
    if resp.status_code == status.HTTP_200_OK:
        try:
            payload = resp.json()
        except ValueError:
            payload = None
        answer = payload.get("status") if isinstance(payload, dict) else None
        if answer in (DISCARD_DISCARDED, DISCARD_ABSENT):
            return answer
    logger.warning(
        "visit_retention_discard_refused",
        tenant_id=str(tenant_id),
        upstream_status=resp.status_code,
    )
    return DISCARD_FAILED


async def open_precheck_session(*, tenant_id: UUID, patient_ref: str) -> str:
    """Ask PreCheck to open this patient's session and greet — FIRE AND FORGET, like above.

    The PreCheck twin of `open_conversation`, for a link that names PreCheck (2026-09-22). It
    calls the SAME route the portal hand-off already uses (`services/precheck_handoff.py::
    request_portal_handoff`): `POST {PRECHECK}/internal/brain-message/open`, which seeds the
    session at `INIT` and asks the conductor for its welcome + LGPD consent WITHOUT an inbound
    message. So nothing is fabricated in the patient's transcript — the reason this module
    refused to greet PreCheck until PreCheck grew that route.

    Everything `open_conversation` promises holds here too, for the same reasons: it never
    raises, it logs neither the handle nor a name, and idempotence is the callee's. PreCheck
    answers `200 {"status": "exists"}` for a session already open and writes nothing past
    `INIT`, which is what lets the caller fire on a RESUMED visit as well (see
    `api/portal/patient_access.py::_open_if_precheck`).

    Outcomes: `200 awaiting_consent` → `OPEN_QUEUED` (opened, greeting on its way),
    `200 exists` → `OPEN_EXISTS`, anything else → `OPEN_FAILED` / `OPEN_UNCONFIGURED`.
    `patient_name` is deliberately not sent: a visit that opened from a link has none, and
    PreCheck's request model is `extra="forbid"`, so only declared keys travel.
    """
    try:
        base, headers = _upstream(PRODUCT_PRECHECK)
    except HTTPException:
        logger.warning("precheck_open_unconfigured", tenant_id=str(tenant_id))
        return OPEN_UNCONFIGURED

    body = {"tenant_id": str(tenant_id), "session_ref": patient_ref}
    try:
        async with httpx.AsyncClient(
            base_url=base, timeout=get_settings().PRECHECK_TIMEOUT_SECONDS
        ) as client:
            resp = await client.request("POST", _OPEN_PATH, headers=headers, json=body)
    except httpx.HTTPError as exc:
        logger.warning(
            "precheck_open_unreachable", tenant_id=str(tenant_id), error=type(exc).__name__
        )
        return OPEN_FAILED
    except Exception as exc:  # noqa: BLE001 - same absolute promise as `open_conversation`
        logger.error(
            "precheck_open_unexpected_error", tenant_id=str(tenant_id), error=type(exc).__name__
        )
        return OPEN_FAILED

    if resp.status_code == status.HTTP_200_OK:
        try:
            upstream = resp.json().get("status")
        except (ValueError, AttributeError):
            upstream = None
        outcome = OPEN_EXISTS if upstream == "exists" else OPEN_QUEUED
        logger.info("precheck_open_ok", tenant_id=str(tenant_id), outcome=outcome)
        return outcome
    # 404 included: a clinic without `brain_tenant_id`, or a PreCheck without the route yet.
    # The patient can still write first — an `INIT` session greets on any message.
    logger.warning(
        "precheck_open_refused", tenant_id=str(tenant_id), upstream_status=resp.status_code
    )
    return OPEN_FAILED


# --- Read receipts (2026-09-19): the patient's "I have seen up to here" --------------------


async def mark_read(
    product: str,
    *,
    tenant_id: UUID,
    patient_ref: str,
    up_to_message_id: UUID | None = None,
    up_to: datetime | None = None,
) -> dict[str, Any]:
    """Tell `product` the patient has seen their conversation up to ONE cursor.

    `POST /internal/brain-message/messages/read`, answering `{"marked": int, "applied": bool}`,
    passed on as is. The body is built field by field because secretarIA's model is
    `extra="forbid"` (`frozen-contract-migration`), and its scope keys are the SESSION's — the
    same `tenant_id` + `external_id` pair as the poll, so a patient can mark only the
    conversation they could read.

    A product without read receipts (PreCheck, this round) is answered HERE with the "does not
    apply" secretarIA itself gives a WhatsApp patient: `applied: false`, nothing changed, no
    network call. So the portal may mark every thread it shows without knowing which products
    keep a state — an error for a background side effect would only be noise to the patient.
    """
    if product not in READ_RECEIPT_PRODUCTS:
        return {"marked": 0, "applied": False}
    body: dict[str, Any] = {"tenant_id": str(tenant_id), "external_id": patient_ref}
    if up_to_message_id is not None:
        body["up_to_message_id"] = str(up_to_message_id)
    if up_to is not None:
        body["up_to"] = up_to.isoformat()
    return await _call(product, "POST", "/internal/brain-message/messages/read", json=body)


async def insurance_overview(*, tenant_id: UUID) -> dict[str, Any]:
    """The clinic's convenio rules as a patient may see them (TASK-053, owner decision 2026-10-12).

    `GET /internal/brain-message/insurance-overview` on secretarIA, scoped by the SESSION's
    tenant (the caller passes `patient.tenant_id`, never input). secretarIA's answer carries
    no id, doctor or patient data by construction; it passes through untouched, like the poll.
    """
    return await _call(
        PRODUCT_SECRETARIA,
        "GET",
        "/internal/brain-message/insurance-overview",
        params={"tenant_id": str(tenant_id)},
    )


async def consultation_history(*, tenant_id: UUID, patient_ref: str) -> dict[str, Any]:
    """The patient's own appointments at the clinic (TASK-113, CONTRACT.md A2/B5).

    `GET /internal/brain-message/consultation-history` on secretarIA. Both scopes come off the
    SESSION (the clinic token's identity), never from input. secretarIA answers the staff
    route's shape (`own`, `for_others`, `restricted`, `truncated`) and it passes through
    untouched; an unknown patient is 200 with empty lists on its side, not an error here.
    """
    return await _call(
        PRODUCT_SECRETARIA,
        "GET",
        "/internal/brain-message/consultation-history",
        params={"tenant_id": str(tenant_id), "patient_ref": patient_ref},
    )


_PATIENT_UPDATE_PATH = "/internal/brain-message/patient"


async def update_patient(
    *,
    tenant_id: UUID,
    patient_ref: str,
    name: str | None = None,
    email: str | None = None,
) -> bool:
    """Push the account's new name and/or e-mail to secretarIA (TASK-113, CONTRACT.md A1).

    NEVER RAISES: it runs after the change was committed and answered, and the contract says a
    failed push does not undo it. `True` only for secretarIA's 204. A 404 is a clinic whose
    secretarIA never saw this patient (nothing to update) and is logged as such. Name and
    e-mail are PII: forwarded, never logged — the log names the clinic and the status only.
    """
    body: dict[str, Any] = {"tenant_id": str(tenant_id), "patient_ref": patient_ref}
    if name is not None:
        body["name"] = name
    if email is not None:
        body["email"] = email
    fields = sorted(k for k in ("name", "email") if k in body)
    try:
        base, headers = _upstream(PRODUCT_SECRETARIA)
        async with httpx.AsyncClient(
            base_url=base, timeout=get_settings().SECRETARIA_TIMEOUT_SECONDS
        ) as client:
            resp = await client.request("PATCH", _PATIENT_UPDATE_PATH, headers=headers, json=body)
    except Exception as exc:  # noqa: BLE001 - "never raises" must hold for EVERY exception
        logger.warning(
            "patient_update_push_failed",
            tenant_id=str(tenant_id),
            fields=fields,
            error=type(exc).__name__,
        )
        return False
    if resp.status_code == status.HTTP_204_NO_CONTENT:
        logger.info("patient_update_pushed", tenant_id=str(tenant_id), fields=fields)
        return True
    logger.warning(
        "patient_update_push_refused",
        tenant_id=str(tenant_id),
        fields=fields,
        upstream_status=resp.status_code,
    )
    return False


def _options_refusal(resp: httpx.Response) -> HTTPException | None:
    """What a 4xx from the options route means to the PATIENT (CONTRACT.md §c5, D6).

    404 is the one answer for "that card is not yours to read" — unknown, someone else's, another
    clinic's, a card without a pointer — and 422 is a search or cursor the product refused after
    this edge let it through. A refused CURSOR is told apart, because the client's answer to it is
    different (drop the cursor and start the list again); every other 422 is the search itself.
    Anything else (401/403 = a wrong shared key, 429...) is an operator fact: the opaque 502.

    Two things are logged here, because the patient's answer hides them (D12 a). A 404 whose
    `detail.code` is not `options_not_found` is NOT "that card is not yours": it is a secretarIA
    that predates the route, or a wrong base URL / proxy path — a deploy-order mistake that would
    otherwise look exactly like a patient asking for someone else's card — so it is a WARNING.
    And the 422 code that was mapped is logged, so "bad cursor" and "bad search" can be told apart
    afterwards. Never the body, never `q`: status, a boolean and our own code only.
    """
    if resp.status_code == status.HTTP_404_NOT_FOUND:
        upstream_code = _refusal_code(resp)
        if upstream_code != OPTIONS_NOT_FOUND:
            logger.warning(
                "switchboard_options_upstream_404_unexpected",
                status=resp.status_code,
                code_present=upstream_code is not None,
            )
        return HTTPException(status.HTTP_404_NOT_FOUND, OPTIONS_NOT_FOUND)
    if resp.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY:
        code = INVALID_CURSOR if _refusal_code(resp) == INVALID_CURSOR else INVALID_OPTIONS_QUERY
        logger.info("switchboard_options_upstream_422", status=resp.status_code, mapped=code)
        return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, code)
    return None


def _options_page(payload: Any) -> dict[str, Any]:
    """The page the browser may see: only `{items, next_cursor, total}`.

    Each item is only `{id, title, description}`. An allowlist, not a pass-through (D12 b):
    secretarIA owns the page, but it is not trusted to stay narrow — an upstream bug that adds a
    field (a `scope`, a clinic id) must not reach the patient's browser. A page that is not that
    shape at all is a contract break: the opaque 502.
    """
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        logger.error("switchboard_options_page_malformed")
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "product_error")
    return {
        "items": [
            {field: item[field] for field in _OPTIONS_ITEM_FIELDS if field in item}
            for item in items
        ],
        "next_cursor": payload.get("next_cursor"),
        "total": payload.get("total"),
    }


async def list_options(
    product: str,
    *,
    tenant_id: UUID,
    patient_ref: str,
    message_id: str,
    page_size: int,
    cursor: str | None = None,
    q: str | None = None,
) -> dict[str, Any]:
    """One page of the options behind a Portal list card (TASK-082, CONTRACT.md §c4/§c5).

    `POST /internal/brain-message/messages/{message_id}/options` on secretarIA, which rebuilds the
    list from the pointer it stored on the card and answers `{items, next_cursor, total}`, which is
    passed on through an allowlist (`_options_page`) — unlike the poll, nothing else it says gets
    through. Who may read the card is secretarIA's decision and it makes it
    from the pair this function sends — `tenant_id` and `external_id` are the SESSION's, so a
    card of another patient or clinic is the same 404 as one that never existed. The browser
    names the card, a cursor and a few characters of text; it can name no scope, no clinic, no kind.

    `q` is a patient's free text and is NEVER logged here — `_call` logs the path and status only,
    and everything travels in the JSON BODY, so the URL httpx prints at INFO (and any proxy on the
    way logs) carries no ids, no cursor and no search text.
    """
    if product not in OPTIONS_PRODUCTS or not attachments.is_media_id(message_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, OPTIONS_NOT_FOUND)
    body: dict[str, Any] = {
        "tenant_id": str(tenant_id),
        "external_id": patient_ref,
        "page_size": page_size,
    }
    if cursor:
        body["cursor"] = cursor
    if q:
        body["q"] = q
    page = await _call(
        product,
        "POST",
        f"/internal/brain-message/messages/{message_id}/options",
        json=body,
        translate=_options_refusal,
    )
    return _options_page(page)


# A new product implements the same internal heartbeat and transcript typing fields,
# then joins by adding its route here (docs/PORTAL_MESSAGING_API.md, "Typing").
TYPING_PRODUCTS: dict[str, str] = {PRODUCT_SECRETARIA: "/internal/brain-message/typing"}


async def send_typing(product: str, *, tenant_id: UUID, patient_ref: str) -> dict[str, Any]:
    """Relay a session-scoped heartbeat, or answer locally without a network call."""
    path = TYPING_PRODUCTS.get(product)
    if path is None:
        return {"applied": False}
    body = {"tenant_id": str(tenant_id), "external_id": patient_ref}
    return await _call(product, "POST", path, json=body)


# --- Attachments (2026-09-18): the multipart relay, the transcript reference, the stream ---


async def send_attachment(
    product: str,
    *,
    tenant_id: UUID,
    patient_ref: str,
    attachment: CheckedAttachment,
    file: BinaryIO,
    text: str | None = None,
    patient_name: str | None = None,
    interactive_reply_id: str | None = None,
) -> dict[str, Any]:
    """Relay one patient message WITH a file to `product`'s inbound, as `multipart/form-data`.

    The SAME internal route and the SAME field names as `send_message`'s JSON body — only the
    encoding changes, plus one file part named `file`. What that part says about the file is
    this service's finding, never the browser's: the content type is the one SNIFFED from the
    bytes and the name is the cleaned one (`core/attachments.py`). The file streams from
    Starlette's spool in chunks — never re-encoded (no base64), never held in memory whole.

    httpx encodes the body (it owns the boundary and the quoting of names), but it reads a
    file synchronously, and measures it first through `fileno()` — which rolls a spooled file
    over to disk. On the event loop, every one of those reads would stall every other request
    this service is serving. So the encoder is built, and then iterated, in a worker thread
    (`_off_the_loop`); only the network write stays on the loop.

    The product validates again on its side and must accept whatever this edge accepted (same
    constants). If it refuses anyway, that is drift between the two repos rather than a
    patient error, so it surfaces as the ordinary `product_error` 502 with the upstream status
    in this service's log (brain-mesh-opaque-5xx-diagnosis). The exception is what only the
    product can know — consent in THIS conversation, its daily quota — relayed as the
    patient's own 4xx (`attachments.PRODUCT_REFUSALS`).

    PreCheck takes a different wire (`_send_precheck_attachment`).
    """
    if product not in ATTACHMENT_PRODUCTS:  # pragma: no cover - the router refuses first.
        raise attachments.AttachmentRefused(attachments.ATTACHMENT_UNSUPPORTED_FOR_PRODUCT)
    if product == PRODUCT_PRECHECK:
        return await _send_precheck_attachment(
            tenant_id=tenant_id, patient_ref=patient_ref, attachment=attachment, file=file
        )
    data = {"tenant_id": str(tenant_id), "external_id": patient_ref}
    if text:
        data["text"] = text
    if patient_name:
        data["patient_name"] = patient_name
    if interactive_reply_id:
        data["interactive_reply_id"] = interactive_reply_id
    # A relative URL on purpose: the request is only an ENCODER here, so it carries no Host;
    # its two headers below are the whole framing of the body it built.
    encoded = await run_in_threadpool(
        httpx.Request,
        "POST",
        _INBOUND_PATH,
        data=data,
        files={"file": (attachment.filename, file, attachment.kind.content_type)},
    )
    return await _call(
        product,
        "POST",
        _INBOUND_PATH,
        content=_off_the_loop(encoded.stream),
        content_headers={
            name: encoded.headers[name]
            for name in ("Content-Type", "Content-Length")
            if name in encoded.headers
        },
        timeout=get_settings().ATTACHMENT_UPSTREAM_TIMEOUT_SECONDS,
        refusals=attachments.PRODUCT_REFUSALS,
    )


_INBOUND_PATH = "/internal/brain-message/inbound"
_PRECHECK_MEDIA_PATH = "/internal/brain-message/inbound-media"
#: What PreCheck may refuse a file with and have the patient read it as its own 4xx: the shared
#: product refusals, plus "this conversation takes no files" — PreCheck's answer for a clinic
#: whose conductor has no exam pipeline, which is the patient's fact, not an outage.
_PRECHECK_REFUSALS = attachments.PRODUCT_REFUSALS | {attachments.ATTACHMENT_UNSUPPORTED_FOR_PRODUCT}
_FILE_CHUNK_BYTES = 64 * 1024


async def _send_precheck_attachment(
    *, tenant_id: UUID, patient_ref: str, attachment: CheckedAttachment, file: BinaryIO
) -> dict[str, Any]:
    """PreCheck's file wire (2026-09-22): the RAW bytes, addressed by query, no multipart.

    `POST {PRECHECK}/internal/brain-message/inbound-media?tenant_id=..&session_ref=..`, body =
    the file itself, `Content-Type` = the SNIFFED type. PreCheck has no multipart parser and
    re-sniffs the bytes on its side. It answers in the same shape as its `/inbound`, and its
    reply (the "exam received" bubble) arrives through the ordinary poll.

    The caption, the patient's name and a tap id are deliberately NOT sent: PreCheck treats an
    exam as pure media, and a name in a query string is PII in every access log on the way.
    The tenant and the handle come off the session, exactly as on every other hop.
    """
    return await _call(
        PRODUCT_PRECHECK,
        "POST",
        _PRECHECK_MEDIA_PATH,
        params={"tenant_id": str(tenant_id), "session_ref": patient_ref},
        content=_off_the_loop(_file_chunks(file)),
        content_headers={
            "Content-Type": attachment.kind.content_type,
            "Content-Length": str(attachment.size_bytes),
        },
        timeout=get_settings().ATTACHMENT_UPSTREAM_TIMEOUT_SECONDS,
        refusals=_PRECHECK_REFUSALS,
    )


def _file_chunks(file: BinaryIO) -> Iterator[bytes]:
    """The spooled upload, from its start, in chunks — read in a worker thread by the caller."""
    while chunk := file.read(_FILE_CHUNK_BYTES):
        yield chunk


async def _off_the_loop(stream: Iterable[bytes]) -> AsyncIterator[bytes]:
    """A SYNC byte stream, pulled one chunk per worker-thread hop — never on the event loop."""
    chunks = iter(stream)
    while (chunk := await run_in_threadpool(next, chunks, None)) is not None:
        yield chunk


def _project_attachments(product: str, payload: Any) -> Any:
    """Rewrite each transcript message's `attachment` into the only shape a browser may see.

    Everything else in the transcript passes through untouched (`RelayOut` says why). This
    one key is the exception because it is where storage could leak: the product keeps an
    object key, and could one day add a signed URL, and neither may reach the patient — the
    portal's CSP would block the URL, and a URL that works for whoever holds it is a
    credential. What leaves is a whitelist (type, size, name) plus `media_path`, the route
    that streams the file under the patient's own session. A malformed reference becomes
    null, with a log line, rather than a broken message.
    """
    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return payload
    for item in items:
        if isinstance(item, dict) and item.get("attachment") is not None:
            item["attachment"] = _attachment_ref(product, item)
    return payload


def _attachment_ref(product: str, item: dict[str, Any]) -> dict[str, Any] | None:
    raw = item["attachment"] if isinstance(item["attachment"], dict) else {}
    message_id, content_type = item.get("id"), raw.get("content_type")
    kind = attachments.ALLOWED_KINDS.get(content_type) if isinstance(content_type, str) else None
    size, name = raw.get("size_bytes"), raw.get("filename")
    if (
        kind is None
        or type(size) is not int
        or not 0 < size <= attachments.MAX_ATTACHMENT_BYTES
        or not isinstance(message_id, str)
        or not attachments.is_media_id(message_id)
    ):
        logger.warning("switchboard_attachment_ref_invalid", product=product)
        return None
    return {
        "content_type": kind.content_type,
        "size_bytes": size,
        "filename": attachments.safe_filename(name if isinstance(name, str) else None, kind),
        "media_path": f"/patient-access/threads/{product}/media/{message_id}",
    }


_MEDIA_PATH = "/internal/brain-message/media/{message_id}"


@dataclass(frozen=True)
class MediaStream:
    """An attachment on its way from the product to the browser.

    The upstream connection is released twice over, and either is enough: `chunks` closes it
    when it ends however it ends (`_capped`), and the router also hands `aclose` to Starlette
    as the response's background task. `aclose` is idempotent, so the second is harmless.
    """

    kind: AttachmentKind
    content_length: int | None
    chunks: AsyncIterator[bytes]
    aclose: Callable[[], Awaitable[None]]


async def open_media(
    product: str, *, tenant_id: UUID, patient_ref: str, message_id: str
) -> MediaStream:
    """Open `product`'s stream of ONE attachment, scoped to this patient's own conversation.

    `GET /internal/brain-message/media/{message_id}?tenant_id=..&external_id=..` — both query
    values off the SESSION, exactly like the poll. The product answers 404 unless the message
    belongs to that conversation, and that 404 goes on as the same `attachment_not_found` a
    nonexistent id gets.

    Re-checked here, because the answer lands in a browser under this service's origin: the
    type must be an accepted kind (a `text/html` from a confused or compromised upstream is
    refused, never streamed), a declared length over the ceiling is refused, and the body is
    cut at the ceiling whatever the upstream claimed.
    """
    if product not in MEDIA_PRODUCTS or not attachments.is_media_id(message_id):
        raise _media_not_found()
    base, headers = _upstream(product)
    client = httpx.AsyncClient(
        base_url=base, timeout=get_settings().ATTACHMENT_UPSTREAM_TIMEOUT_SECONDS
    )
    try:
        response = await client.send(
            client.build_request(
                "GET",
                _MEDIA_PATH.format(message_id=message_id),
                headers=headers,
                params={"tenant_id": str(tenant_id), "external_id": patient_ref},
            ),
            stream=True,
        )
    except httpx.HTTPError as exc:
        await client.aclose()
        logger.warning(
            "switchboard_upstream_unreachable", product=product, error=type(exc).__name__
        )
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "product_unreachable") from exc

    async def aclose() -> None:
        await response.aclose()
        await client.aclose()

    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    kind = attachments.ALLOWED_KINDS.get(media_type)
    length = _declared_length(response)
    oversized = length is not None and length > attachments.MAX_ATTACHMENT_BYTES
    if response.status_code != status.HTTP_200_OK or kind is None or oversized:
        await aclose()
        raise _media_failure(product, response.status_code, kind is not None, oversized)
    return MediaStream(
        kind=kind,
        content_length=length,
        chunks=_capped(product, response.aiter_bytes(), aclose),
        aclose=aclose,
    )


def _declared_length(response: httpx.Response) -> int | None:
    """The upstream's Content-Length when it describes the bytes sent on, else None.

    A body sent with a Content-Encoding is decoded on the way (`aiter_bytes`), so its declared
    length describes different bytes and is dropped.
    """
    raw = response.headers.get("content-length", "")
    if response.headers.get("content-encoding") or not raw.isdigit():
        return None
    return int(raw)


def _media_not_found() -> HTTPException:
    refused = attachments.AttachmentRefused(attachments.ATTACHMENT_NOT_FOUND)
    return HTTPException(refused.status_code, refused.detail)


def _media_failure(
    product: str, status_code: int, type_accepted: bool, oversized: bool
) -> HTTPException:
    """An upstream answer that will not be streamed, mapped the way `_call` maps its own."""
    if status_code == status.HTTP_404_NOT_FOUND:
        # Also what a product WITHOUT the route answers (deploy order) — hence the log line.
        logger.info("switchboard_media_not_found", product=product)
        return _media_not_found()
    if status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
        logger.warning("switchboard_upstream_degraded", product=product, path=_MEDIA_PATH)
        return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "product_temporarily_unavailable")
    logger.error(
        "switchboard_upstream_error",
        product=product,
        path=_MEDIA_PATH,
        status=status_code,
        type_accepted=type_accepted,
        oversized=oversized,
    )
    return HTTPException(status.HTTP_502_BAD_GATEWAY, "product_error")


async def _capped(
    product: str, chunks: AsyncIterator[bytes], aclose: Callable[[], Awaitable[None]]
) -> AsyncIterator[bytes]:
    """`chunks`, cut at the attachment ceiling, releasing the upstream however it ends.

    The cut is for an upstream that lies about size. The `finally` is for a patient who goes
    away mid-download: Starlette runs a response's background task on that path only while
    the server negotiates ASGI HTTP spec < 2.4 (uvicorn 0.49 says 2.3), and this does not
    depend on it — an abandoned generator is finalized, and its `finally` runs, either way.
    """
    sent = 0
    try:
        async for chunk in chunks:
            sent += len(chunk)
            if sent > attachments.MAX_ATTACHMENT_BYTES:
                logger.error("switchboard_media_oversized", product=product)
                return
            yield chunk
    finally:
        await aclose()
