# Portal Messaging API — the Brain-Message channel

Administrative removal of clinic patients and message histories: [TASK-029 checkpoint](CHECKPOINT_tenant_patient_cleanup.md), additive admin endpoints, integrated into local main, awaiting push and deployment.

Protection for paused OTP conversations and the legacy code routes is described in the [TASK-109 checkpoint](CHECKPOINT_portal_otp_silence.md).

> **Status:** integration reference, verified against code on **2026-09-18**. This is the
> ONE place that documents how a patient exchanges messages with a clinic through the
> Brain-Message channel (the web "Portal" `Brain-Message-Frontend`, as opposed to WhatsApp),
> and what a new product would need to build to appear on it. It does not replace
> `CONTRACTS.md` (brain-api's own auth/entitlement/billing/onboarding contract, which this
> file assumes) or any product's own `docs/CHECKPOINT_*.md` — those stay the source of truth
> for *why* a decision was made and for that product's internal implementation. This file is
> the source of truth for the **wire contract** between the four repos.
>
> Every claim below cites the file it was read from. If a citation and the running code
> disagree, the code wins — update this file in the same change that breaks it (see
> `AI_WORKFLOW.md`'s documentation rule: update docs after validating, not before).
>
> **Update 2026-10-02 (TASK-028):** §4.1 was re-read against the secretarIA change: the messages
> listing now returns the NEWEST page and gains `has_more` and `before` (secretarIA `8c68831`,
> committed, not yet deployed — see §4.1); §8.5's "re-read the whole thread" was corrected to
> match. The Portal front still needs a scroll fix to show it end to end (§4.1). Every other
> section keeps its own verification date (2026-09-18 unless a dated note in the text or the
> changelog says otherwise).

---

## 0. Topology

There is no `Brain-Message-Backend` — that repository is git-empty on purpose (confirmed:
`git log` returns nothing) and stays that way. All logic lives in three existing services
plus the frontend that talks to them:

```
                    ┌─────────────────────────────────────────────┐
                    │                 brain-api                    │
patient (browser) ─►│  /patient-access/*  (identity + switchboard) │─┬─►  secretarIA
                    └─────────────────────────────────────────────┘ │    /internal/brain-message/*
                                                                     └─►  PreCheck
                                                                          /internal/brain-message/*

clinic staff ───────────────────────────────────────────────────────────►  secretarIA
  (Brain-Message-Frontend "Chat" module)                                   /tenants/me/conversations/*
                                                                             (hub-token, direct — never via brain-api)

clinic staff ───────────────────────────────────────────────────────────►  PreCheck
  (Brain-Message-Frontend "Anamneses" module)                              /precheck-sessions/*
                                                                             (SSO token, direct, READ-ONLY)
```

Two independent network paths, not one — this is the distinction most likely to trip up a
new integration:

- **Patient → brain-api → product.** brain-api owns the patient's identity (OTP-by-e-mail,
  session, multi-clinic account) and never speaks for a product — it only decides which
  product a message is for and relays it. Verified: `brain-api/src/brain_api/api/
  patient_access.py`, `brain-api/src/brain_api/services/message_switchboard.py`.
- **Staff → product, directly.** The clinic's console (`Brain-Message-Frontend`) calls
  secretarIA's hub and PreCheck's staff endpoints itself, with its own tokens. brain-api is
  **not** in this path. Verified: `Brain-Message-Frontend/lib/real/console-api.real.ts`
  (header comment lists `hubFetch`/`precheckFetch`, never `/api/brain/` for these calls).

A product joining this channel therefore has two integration surfaces, not one: the
patient-facing pair under `/internal/brain-message/*` (this document, §2–§4) and its own
staff-facing surface (already built per-product; secretarIA's is read/write, PreCheck's is
read-only — §3.2).

| Repo | Owns | Does NOT own |
|---|---|---|
| `brain-api` | Patient identity, session, multi-clinic account, LGPD consent to be contacted, the switchboard that picks a product | Any message content, any conversation storage |
| `secretarIA` | Its own conversation/message storage for the Brain-Message channel, exactly like it already does for WhatsApp | Patient identity (receives an opaque `external_id` from brain-api) |
| `PreCheck` | Its own `precheckv2.sessions`/`answers` storage, its own conductor | Patient identity (receives an opaque `session_ref`) |
| `Brain-Message-Frontend` | Two screens: `/conversa` (patient, talks only to brain-api) and the "Chat"/"Anamneses" modules (staff, talk directly to secretarIA/PreCheck) | Any backend logic |

**A note on `tenant_id` identity.** Every `tenant_id` above is brain-api's `tenants.id` (a
UUID). The two existing products map it two different ways — a new product must pick one
before writing any query that filters by it:

- **secretarIA shares the same UUID as its own primary key**: `Tenant.id` is
  `Mapped[uuid.UUID]` (`secretaria/src/secretaria/models/tenant.py`) — no separate mapping
  column, `WHERE tenants.id = :tenant_id` just works.
- **PreCheck keeps its own integer `Clinic.id`** and stores brain-api's UUID in a separate,
  nullable, unique column, `Clinic.brain_tenant_id` (`PreCheck/app/models/clinic.py` —
  `String(36)`, NULL until the clinic is linked at onboarding).

Sharing the UUID as your own PK is simpler if your schema allows it; a mapping column is the
right call when you already have an existing integer-keyed schema to fit into (PreCheck's
case).

---

## 1. Authentication

Three unrelated credential schemes exist on this channel. Do not mix them up — each one is
checked by a different piece of code and a token from one is rejected by all the others.

### 1.1 Patient ↔ brain-api

The patient never holds a credential a product recognizes. brain-api mints purpose-scoped
JWTs of its own (`auth-jwt-multitenant` skill), verified in
`brain-api/src/brain_api/api/portal/patient_access.py` (module docstring spells out the trust
boundary):

| Token | Scope claim | Grants | Since |
|---|---|---|---|
| Account token | `patient_account` | `POST /clinics` (join a clinic by invite), end the account. Opens no thread. | 2026-09-15 |
| Clinic token | `patient_message`, one tenant | The everyday credential of the thread routes (§2–§4), one per clinic the account joined | — |
| Pending token | `patient_pending` | The thread routes of exactly one clinic, for a visitor who has proven nothing yet (no e-mail confirmed) | 2026-09-16 |

All three are mutually exclusive by decoder: `decode_patient_token`/
`decode_patient_account_token`/`decode_patient_pending_token` each accept only their own
`scope`, so a pending token can never reach an account route and vice versa. The revocable
leg is the `__Host-patient_session` (account/clinic) or `__Host-patient_pending` (pending)
HttpOnly cookie; the short-lived JWT lives in the browser's memory only, never in
`localStorage` (enforced by a test reading this file's source —
`Brain-Message-Frontend/lib/real/patient-access.ts`, header comment).

Login is e-mail + one-time code (`POST /patient-access/request-otp` /
`/verify-otp`), never a phone number — there is no WhatsApp identity on this channel. The
code e-mail (`patient_access_otp`) is sent by brain-api's own SMTP (`services/mailer.py`) since
TASK-056 (2026-10-13); before, it went through secretarIA's `/internal/notifications/email`. A
clinic joins the account only by invite (its link, its short code, or a pasted UUID) — never
by e-mail match. Full state machine: `docs/CHECKPOINT_portal_clinicas_convite.md`,
`docs/CHECKPOINT_portal_sessao_pendente.md`; the account-linking security argument is the
skill `cross-tenant-account-linking`.

**Opening a clinic's link with a live account (2026-09-24, built, not deployed).**
`POST /patient-access/pending` is the door every clinic link goes through. When the browser
carries a live `__Host-patient_session` AND sends `X-Brain-Client: web`, it mints **no visit**:
the clinic is added to that account (`add_clinic`, the `POST /clinics` machinery) and the answer
is `session_kind: "account"` with a clinic `access_token` (scope `patient_message`, renewable
like any clinic of the account) and `pending_token: null` — no e-mail, no code, no confirmation
screen (owner's decision). Anything short of that — no cookie, a revoked/expired/unknown one, a
value `/refresh` already rotated away, a pre-account login row, or no header — is the unchanged
visit, `session_kind: "pending"`. The header is both the CSRF guard for the cookie and what keeps
the portal deployed before this change (which does not send it) on the old answer. The client
must let any in-flight `/refresh` land before calling `/pending`, or it presents a rotated value
and gets a visit. secretarIA needs no new field: the identity `add_clinic` produces makes
`POST /internal/brain-message/pending-identity` answer `verified`. Contract with JSON examples,
decisions, accepted risks and proofs: `docs/CHECKPOINT_portal_sessao_ativa_pula_pendente.md`.

### 1.2 Staff ↔ product (unaffected by this channel, listed for completeness)

A clinic staff member never goes through brain-api's switchboard. secretarIA gates its hub
with an introspected hub token (`CONTRACTS.md` §12.2); PreCheck is reached with an SSO token
brain-api mints on request (`POST /sso/precheck/token`,
`brain-api/src/brain_api/api/sso.py`, `CONTRACTS.md` §10). Neither of those tokens is valid
on the `/internal/brain-message/*` routes below — they authenticate a human, not a service.

### 1.3 brain-api ↔ product — the two internal keys

This is the hop a new product actually has to implement. Both keys are **symmetric,
service-pair secrets**; neither ever reaches a browser. Verified:
`brain-api/src/brain_api/services/message_switchboard.py` (module docstring: "TWO KEYS, TWO
HEADERS, AND THEY ARE NOT INTERCHANGEABLE").

| Product | Header brain-api sends | Verified by | Missing header | Wrong value | Server key unset |
|---|---|---|---|---|---|
| secretarIA | `X-Internal-Api-Key` | `secretaria/src/secretaria/api/internal.py::require_internal_api_key` | 401 `Invalid internal API key.` (header defaults to absent, same code path as "wrong") | 401 `Invalid internal API key.` | **403** `Internal API not configured.` |
| PreCheck | `X-Internal-Token` | `PreCheck/app/core/deps.py::require_internal_api_token` | **422** (FastAPI's own validation — the header is a required parameter, so the dependency body never runs) | 401 `Token interno invalido` | **503** `Internal API nao configurada` |

Two real asymmetries a new product should decide on purpose, not by accident: whether the
header is FastAPI-required (→ 422 on a missing header, PreCheck's choice) or optional-then-
checked (→ 401, secretarIA's choice), and what an unconfigured server answers (secretarIA
treats "no key configured" as *the surface is locked* — 403; PreCheck treats it as *try again
later* — 503). Both compare in constant time (`secrets.compare_digest`), and secretarIA
additionally accepts an `INTERNAL_API_KEY_PREVIOUS` value for rotation-without-downtime —
confirm the PreCheck equivalent before assuming parity (not verified in this pass).

brain-api's own outbound side (`message_switchboard.py::_upstream`) has a third, distinct
failure: if **brain-api's own** copy of a product's base URL or key is unset, it never makes
the call and answers the *patient* with **503 `product_channel_unconfigured`** — this is an
operator misconfiguration on brain-api's side, not a statement about whether the sibling
service is healthy.

### 1.4 The pending-visit reverse call (aside)

One call runs in the opposite direction: secretarIA calls brain-api at
`POST /internal/brain-message/pending-email` to record the e-mail a visitor typed **in the
chat**, before any code is sent (`brain-api/src/brain_api/api/portal/internal.py::
claim_pending_email`, `schemas/portal/internal.py::PendingEmailClaimIn`). This exists solely so a
browser can never name the inbox a login code goes to — the address must have been captured
server-to-server, from the conversation itself. A new product does not need to implement this
to appear on the channel (§9); it is part of the *pending visitor* flow, which is optional.

### 1.5 Internal booking contact (MVP Portal, Task 7A)

| Internal route (secretarIA → brain-api) | Request | Success |
|---|---|---|
| `POST /internal/brain-message/patient-contact` | `PendingIdentityIn`: `tenant_id` and `external_id` (both UUIDs) | `200 {"email": "<address>"}` or `200 {"email": null}` |

Uses the same `X-Internal-Api-Key` authentication as the other inbound service routes
(401 for a missing/invalid key; 403 when the server key is unset). The handle must belong
to the requested tenant. The address comes from its linked `MessagePatientAccount` when
present and nonempty, otherwise from the legacy `MessagePatient.email`. Unknown,
other-tenant and addressless handles all return null. This additive read supports booking
confirmation and Calendar invitations; deploy brain-api before the secretarIA consumer.
The raw address is PII: never log it or include it unmasked in an LLM prompt. Per the
owner's 2026-09-30 plan amendment, secretarIA may store it on `Patient.email` with email
pseudonymization; that supersedes the design spec's earlier transient-use requirement.

---

## 2. Send — patient → clinic

**`POST /patient-access/threads/{product}/messages`** (brain-api,
`api/portal/patient_access.py::send_thread_message`). `product` is `"secretaria"` or `"precheck"` —
chosen by the client (the tab the patient is on), never inferred from text. Authorization:
a clinic token or a pending token (`get_thread_patient`), for the tenant that token names —
there is no field in the body that could point at another clinic.

Request body (`schemas/portal/patient_access.py::PatientMessageIn`, `extra="forbid"`):

```jsonc
{
  "text": "Gostaria de remarcar minha consulta para sexta-feira",
  "patient_name": "Ana Souza",          // optional, ≤200 chars
  "interactive_reply_id": null          // optional, ≤256 chars — see §5
}
```

`text` is capped at 4000 chars (PreCheck's own ceiling, matched here so an over-long message
is a clear 422 at the door instead of an opaque failure upstream).

**Retries without duplicates — `Idempotency-Key` (2026-09-25, optional header, text AND file).**
A client that retries a send on its own (mobile networks drop answers more often than requests)
names each MESSAGE with one id — a UUID, generated once and kept across that message's retries —
in the header `Idempotency-Key` (8–128 chars of `[A-Za-z0-9_-]`, else **400
`invalid_idempotency_key`** before any relay). brain-api (`core/idempotency.py`) then:

| the same key, same patient, same `{product}` thread… | answer |
|---|---|
| after a **200**, within 10 minutes | the first 200 again, body identical (`at` included), header `Idempotent-Replayed: true`; **not relayed** to the product, the body not even read |
| while the first attempt is **still in flight** | waits for it and returns ITS outcome |
| after a **failure** (4xx, 502, 503) | relayed for real — failures are never remembered |

A key is scoped to (patient, product) and carries no authority. Without the header, every send
is relayed exactly as before. Kept in the brain-api process's memory (one uvicorn process): a
restart inside the window forgets the keys, and horizontal scaling would need the store moved to
Postgres/Redis. Nothing reaches the products — their inbound contracts do not change.

brain-api resolves the tenant's entitlement, refuses with **403 `product_unavailable`** if
the clinic does not have that product AND the Brain-Message channel both on
(`message_switchboard.py::require_product` — one answer for "no such product", "not bought"
and "channel off", so a session cannot enumerate what a clinic pays for), then relays via
`message_switchboard.py::send_message`. The two products' inbound contracts are **shaped
differently on purpose** — this is not an oversight to fix, it mirrors how differently they
actually process a turn:

### 2.1 → secretarIA (async, 202)

```
POST /internal/brain-message/inbound          X-Internal-Api-Key: <shared secret>
{
  "tenant_id": "5b6c7a10-...-uuid",
  "external_id": "b7e21fa0-...-patient-ref-uuid",   // MessagePatient.id, opaque handle
  "text": "Gostaria de remarcar minha consulta para sexta-feira",
  "patient_name": "Ana Souza",
  "interactive_reply_id": null,
  "dedupe_id": null                              // optional idempotency key, off by default
}
```

Response: **202** `{"status": "queued"}` immediately — the turn runs on the arq worker
(`process_brain_message_inbound`), never inline in the request
(`secretaria/src/secretaria/api/internal.py::brain_message_inbound`; the `whatsapp-webhook-
arq` golden rule applies here too, by design, per that function's own docstring). **503**
`{"detail": "Queue unavailable."}` if the arq pool is down — fail-closed, so the caller learns
the message was **not** accepted rather than silently dropped.

`dedupe_id` is optional idempotency: unlike a WhatsApp webhook, brain-api calls this once per
patient action over an authenticated request, so there is normally nothing to de-duplicate;
supplying it opts into the same `processed_events` claim the WhatsApp path uses
(`schemas/internal.py::BrainMessageInbound`).

### 2.2 → PreCheck (sync, 200)

```
POST /internal/brain-message/inbound          X-Internal-Token: <shared secret>
{
  "tenant_id": "5b6c7a10-...-uuid",
  "session_ref": "b7e21fa0-...-patient-ref-uuid",   // same opaque handle, different field name
  "text": "Sim",
  "patient_name": "Ana Souza"
}
```

Response: **200**, synchronously, with the *whole next turn* already computed —
`PreCheck/app/schemas/brain_message.py::BrainMessageInboundResponse`:

```jsonc
{
  "session_ref": "b7e21fa0-...",
  "session_id": "4821",
  "clinic_id": 12,
  "state": "ACTIVE",
  "status": "question",     // see §8.3 for the full enum
  "messages": ["Perfeito, seguimos com a próxima pergunta."],
  "question": { "index": 3, "question_id": "q_sintomas", "text": "Há quanto tempo sente isso?", "type": "text" }
}
```

This is why brain-api's client just returns each product's payload through an envelope
(`RelayOut`, `extra="allow"`) instead of a shared shape: freezing one would force a
synchronized deploy the moment either side adds a field
(`schemas/portal/patient_access.py::RelayOut` docstring cites `frozen-contract-migration`).

`interactive_reply_id` (§5) rides **only** on the secretarIA leg — PreCheck's inbound model is
`extra="forbid"` with no such field, and the switchboard drops it before calling PreCheck
rather than risk a stray-key 422 from a healthy service
(`message_switchboard.py::send_message` docstring).

---

## 3. Send — clinic → patient

This half is **not** brain-api's job — the clinic's console talks to each product directly
(§0). There is no single endpoint here; there are two, with very different capabilities.

### 3.1 secretarIA — read/write

**`POST /tenants/me/conversations/{id}/messages`**
(`secretaria/src/secretaria/api/hub/conversations.py::send_message`, hub-token auth). Body:
`{"body": "<text>"}`. The endpoint dispatches by `Patient.channel` through a
`ChannelSender` (`services/channel_sender.py`):

- **WhatsApp** (`channel != "brain_message"`): the tenant's `WhatsAppClient`, addressed to
  `wa_id`. Meta carrying the message *is* the delivery; the history row is written from the
  send response afterwards.
- **Brain-Message**: `BrainMessageSender(author=MessageSender.HUMAN)`, addressed to the
  conversation (no network leg, no phone number). Writing the row **is** the delivery — the
  patient's portal polls for it (§4) — so it is flushed into the SAME transaction as the
  handover flip and commits with it, or not at all.

Either way a human send always takes the conversation over
(`HandoverManager.set_human_active`), whichever channel carried it.

**Status as of 2026-09-18 — a known bug, now fixed (uncommitted).** Until
`z_prompts/PROMPT_BRAIN_MESSAGE_SECRETARIA_CONSOLE_SEND_CHANNEL_DISPATCH.md` ran (Onda 0 of
`PLANO_PORTAL_API_MVP.md`), this endpoint built a `WhatsAppClient` **unconditionally**. A
Brain-Message patient has `wa_id=None` by design, so the Graph API received `"to": null`,
Meta answered 400, and the console saw a bare **502** the first time it was reproduced live
(2026-09-09). A same-day patch (`5b8bfdf`) contained the symptom with an inline branch that
skipped the WhatsApp call but did **not** go through `ChannelSender` — `BrainMessageSender`
was hardcoded to `sender=BOT`, so a staff reply was recorded as if the bot had said it. The
fix above (2026-09-18, **BUILT, full suite green, still UNCOMMITTED in the secretarIA working
tree — not deployed**) routes through `_staff_sender` → `ChannelSender` for real, and
`BrainMessageSender` gained an `author` parameter so a staff reply now records
`sender=MessageSender.HUMAN` correctly. Verified directly by reading
`api/hub/conversations.py::_staff_sender`/`send_message` on 2026-09-18 — do not trust a
"not executed" framing from an older draft of this same integration; re-read the code before
repeating it. Full account: `secretarIA/docs/CHECKPOINT_console_staff_messages.md` §9.

### 3.2 PreCheck — read-only, by design

PreCheck's staff surface for this channel is **`GET /precheck-sessions`** (list) and
**`GET /precheck-sessions/{session_ref}/messages`** (transcript) only — there is no reply
endpoint, no take-over. `Brain-Message-Frontend/lib/real/console-api.real.ts::
readOnlyPrecheck` refuses every write action for a PreCheck thread with a 501 naming the
reason: "the PreCheck questionnaire is read-only in the console." This is confirmed as
**intentional design**, not a gap waiting on this document's plan — none of the four waves of
`PLANO_PORTAL_API_MVP.md` change it.

---

## 4. Receive — poll

Both directions on the patient's side are pull-based; there is no push channel (WebSocket/SSE)
in this round — recorded as a deliberate decision, not an oversight
(`message_switchboard.py::list_messages` docstring).

**`GET /patient-access/threads/{product}/messages?since=<cursor>`** (brain-api). `since` is
passed through **opaque** — brain-api does not know or reformat either product's cursor
format, because re-formatting a value it does not own is exactly how a cursor silently starts
skipping a row.

**Portal history (TASK-039, local implementation 2026-10-07).** The browser-facing route also
accepts `before` (offset-aware ISO 8601, passed verbatim) and `limit` (integer 1–100, default
50). For `secretaria`, both reach the product unchanged; `before` + `since`, malformed/naive
`before` and an out-of-range `limit` return 422 before the upstream call. PreCheck ignores
valid `before`/`limit` and continues relaying its own transcript; its history is outside this
task. Tenant/patient scope still comes from the authenticated session, and the pooled DB
connection is released before the network hop. Responses preserve `has_more`, ordering and
all product fields through the existing attachment projection. No retention limit or deletion
was introduced. Deployment of TASK-039 is NOT AUTHORIZED; deploy brain-api before the frontend
when separately authorized.

### 4.1 secretarIA

```
GET /internal/brain-message/conversations/{external_id}/messages?tenant_id=...&since=2026-09-18T14:00:00Z
```

Scoped by **all three** of `tenant_id` (required query param — an `external_id` alone is a
bearer-like handle, so making the tenant optional would turn a guessed id into a cross-tenant
read), `external_id` (path) and `channel == "brain_message"`
(`api/internal.py::list_brain_message_messages`). `since` is an exclusive timestamp cursor —
**since 2026-09-19 (Onda 3) on `updated_at`, not `created_at`**: a row returns again whenever its
delivery state moves, so the client upserts by `id` (§8.5). An unknown patient or an empty conversation returns
`{"data": [], "has_more": false}`, **never 404** — this endpoint is polled, so "nothing yet" must not be
distinguishable from "wrong id" (`BrainMessageMessageList`):

```jsonc
{ "data": [
  { "id": "c1e9...", "direction": "outbound", "sender": "human",
    "body": "Sua consulta foi remarcada para sexta às 14h.",
    "created_at": "2026-09-18T14:33:10Z", "interactive": null, "interactive_reply_id": null }
], "has_more": false }
```

**Which messages come back — newest page first (2026-10-02, TASK-028).** Without `since` — the
first load, and every Portal poll, because the Portal never sends `since` and re-reads the thread
each time (`Brain-Message-Frontend/lib/real/patient-access.ts::pollMessages`) — `data` is the
**`limit` NEWEST messages** (query param `limit` of this internal leg, default 50, max 200) in ascending chronological
order (`created_at`, then `id`), and the new top-level field **`has_more`** (bool, default
`false`) says whether older messages exist. Before this change the same call returned the 50
**oldest** rows, which froze any conversation past 50 messages: the clinic's replies existed in the
database and never reached the screen (`secretarIA/docs/LACUNAS_PORTAL_2026-10-01.md` §L1).

- **`before`** (optional ISO 8601 datetime, only without `since`) — only messages with `created_at`
  **strictly before** it, with the same "newest `limit` of those, oldest first" shape, so a client
  pages backwards by passing the oldest `created_at` it already holds. It is an **opaque cursor**:
  pass back exactly the `created_at` string that was received. Re-formatting it (for example
  through a JavaScript `Date`) truncates microseconds to milliseconds and can skip older rows
  created in that same millisecond. The internal product route accepts a naive datetime;
  the Portal-facing brain-api route requires an explicit offset. `since` and `before`
  together answer **422**. TASK-039 forwards `before` and the Portal uses it when scrolling up.
- **Ties — a page may exceed `limit`.** A page never ends *inside* a group of messages with the
  same `created_at` (one transaction stamps every row it writes with the same `now()`, and the
  `before` cursor is strict). If the cut falls inside such a group, the page is extended with the
  rest of the group and `has_more` is recomputed after the extension, so `len(data)` can exceed
  `limit` by the size of that group. A consumer must not assume `len(data) <= limit`.
- **`since` is unchanged** — the rows CHANGED since the cursor, ordered by `updated_at` (§8.5);
  `has_more` is always `false` there. Scope (`tenant_id` + `external_id` + channel
  `brain_message`) is unchanged, and so is the unknown-patient answer above.
- **brain-api relays the body untouched.** `message_switchboard.list_messages` returns the
  product's body through `_project_attachments`, which rewrites only `data[].attachment`, and
  `RelayOut` is a permissive envelope — so `has_more` reaches the browser inside `payload`
  (`payload.has_more`). TASK-039 changes only parameter forwarding and validation on this leg.
- **Consumer status (2026-10-07).** TASK-031 replaced count-based scrolling with `scrollKey`
  and prunes confirmed local copies with `afterSecretariaPoll`/`unconfirmedLocal`. TASK-039
  retains older pages independently from the polled window, merges by ID (recent values win),
  preserves the visible reading position and loads older rows with an IntersectionObserver.
  A reader above the end is not pulled down by arrivals or typing. Leaving a clinic/product,
  signing out or reloading discards retained history; it is never written to browser storage.
  A disjoint recent window after suspension moves the lazy backfill cursor to that window's
  beginning so intervening rows remain reachable. See frontend
  `docs/CHECKPOINT_portal_historico_completo.md` for local proof and limits.
- **State and deploy (2026-10-02).** Committed on secretarIA's `task/TASK-028-portal-recentes`
  (`8c68831`, `api/internal.py::list_brain_message_messages`, `schemas/internal.py::
  BrainMessageMessageList`); not merged, **not deployed**, not proven in production. The deploy
  unit is the merged `main` HEAD: deploy `secretaria_api` AND `secretaria-worker` together
  (secretarIA README, "Deploy both services, or neither"; its
  `docs/superpowers/plans/2026-10-01-INDEX-execucao.md`, "Ordem de merge e de deploy"), no
  migration, and `GET /build` must read `deploy_parity: match`. This change's own code lives only
  in the API route, but `main` also carries the TASK-023 workers split, so the worker has to be
  redeployed to keep parity; `divergent` is not something to wave away. Details:
  `secretarIA/docs/CHECKPOINT_portal_mensagens_recentes.md`.

### 4.2 PreCheck

```
GET /internal/brain-message/sessions/{session_ref}/messages?tenant_id=...&since=...
```

Same non-enumerable-by-design answer: an unknown clinic or ref returns an empty transcript,
never 404 (`app/routers/internal.py::brain_message_messages`). `since` is an exclusive UTC
instant; event ids break ties within the same instant. Response shape
(`BrainMessageTranscriptResponse`) includes `history_gap` — true when the flow can no longer
prove which question a stored line belongs to (a flow was swapped, or a followup outlived its
parent), so the client knows to render defensively rather than guess.

---

## 5. Interactive messages (buttons & lists)

An outbound interactive control is stored as one JSON blob per message, in the SAME shape
secretarIA already uses for WhatsApp (`secretaria/src/secretaria/models/message.py`,
`Message.interactive`, lines 68–79 — no separate table):

```jsonc
{
  "kind": "buttons",                 // or "list"
  "body": "Você confirma a consulta de amanhã às 10h?",
  "options": [
    { "id": "confirm|9f21ab3e", "title": "Confirmar", "description": null },
    { "id": "cancel|9f21ab3e",  "title": "Cancelar",  "description": null }
  ],
  "button_label": null,              // "list" only
  "section_title": null,             // "list" only
  "calendar": { "days": ["2026-12-14", "2027-01-05"],
                "slots": { "2026-12-14": ["09:00", "09:30"] },   // optional — the day's free times
                "held":  { "2026-12-14": ["10:00"] } },          // optional — held by another patient
                                                         // "calendar" is optional, "list" only — see below
  "source": { "kind": "service", "total": 37, "pinned_ids": ["svchelp|0"],
              "next_cursor": "eyJ2IjoxLCJvIjoxMH0" }       // optional, "list" only — see §5.1
}
```

**Both send paths write this column.** `BrainMessageSender` stores the same blob the WhatsApp
path does, and `ChannelSender.interactive_history_body` flattens the options into the plain-text
`content` that history and the LLM read. The console and the Portal render the real controls from
the blob, and a Brain-Message reply resolves against it (below).

`calendar` is optional (`null` on a card without one, including older rows) and only the
Brain-Message sender writes it. `days` lists every date the
patient may pick, as `YYYY-MM-DD`, already filtered by the doctor's rules on secretarIA's side; it
sits outside `options`, so the 10-row list cap does not apply to it. A tap on a date comes back as
`interactive_reply_id: "day|<date>|0"`, and secretarIA accepts only dates on a recent card. This
repo passes the field through unchanged. Details in
`secretarIA/docs/CHECKPOINT_calendario_outra_data.md`.

Since 2026-12-04 the same object may carry the times of each day, so the Portal shows them the
moment a day is tapped: `slots` maps a date of `days` to the `HH:MM` the patient may pick, and
`held` to the ones another conversation is holding (shown, never pickable). Both keys are optional
and absent on a card without times, which is then exactly the card above. A tap on a time comes
back as `interactive_reply_id: "slot|<date>T<HH:MM>"` (the day and the time in one answer), and
secretarIA accepts it only for a time a recent card offered, then checks it against the agenda
again. Details in `secretarIA/docs/CHECKPOINT_calendario_direto.md`.

`source` is optional too (absent on old cards, WhatsApp cards, calendar cards and button cards; TASK-082,
`tasks/TASK-082/CONTRACT.md` §c3) and marks a list that is **longer than the card shows**: `options` then
holds page 1 (at most 10 rows, full titles) followed by the fixed rows named in `pinned_ids` ("Não sei",
"Particular", "Outro" — an old Portal that ignores `source` still draws them all), `kind` is
`service | professional | insurance`, `total` is the size of the list (fixed rows excluded) and
`next_cursor` is the cursor of page 2, `null` when page 1 is everything. The stored card also holds a
server-only scope and a version; neither is ever projected, because the browser needs neither — it reads the
rest of the list by the card's own id (§5.1). secretarIA writes and projects the field; this repo relays the
poll untouched (`RelayOut` allows extra keys), so reading it needs no code here.

A tap becomes `interactive_reply_id` on the **inbound** side — the id of the button/row, not
the label:

```jsonc
{ "text": "Confirmar", "interactive_reply_id": "confirm|9f21ab3e" }
```

This id is **untrusted** — unlike a WhatsApp tap it was never signed by Meta, it comes
straight from the patient's own browser through the switchboard. secretarIA's worker
(`_validated_brain_message_reply_id`) only honours it after finding it among the options its
own recent cards actually offered on that conversation; anything else is routed as plain text
(`schemas/internal.py::BrainMessageInbound` docstring). Bound at 256 chars — the longest id a
reply-button card can carry (`secretaria.core.whatsapp_limits.MAX_INTERACTIVE_REPLY_ID_CHARS`,
the same bound `brain-api/schemas/portal/patient_access.py::PatientMessageIn.interactive_reply_id`
enforces). As noted in §2.2, this field is **secretarIA-only** — PreCheck's questionnaire
takes the option's **label** as plain `text` instead, so a client sends the same tap either
way and the switchboard decides which shape to build.

PreCheck's own rendered-question shape is channel-neutral by design
(`PreCheck/app/schemas/brain_message.py::RenderedQuestion` — `type`/`options`/`list_options`),
**not** a WhatsApp payload: n8n folds the Meta interactive shape for its channel; Brain-Message
renders its own controls from the same flow data.

### 5.1 Paged option lists — `POST /patient-access/threads/{product}/messages/{message_id}/options`

TASK-082 (frozen contract: `tasks/TASK-082/CONTRACT.md` §c4/§c5, BRAIN root). A list card whose
`interactive.source` is present carries only its first page; the rest of the list is read here, **ten rows
at a time**, by scrolling and by a search that covers the **whole** list. The Portal never chooses what the
list is: it names the card (the `id` the poll returned), a cursor and a few characters of text.

**A POST with a JSON body `{cursor?, page_size?, q?}` — never a query string.** `q` is what the patient
typed, and every hop on the way writes URLs to an access log (the Portal's nginx, the reverse proxy,
uvicorn, httpx). With everything in the body, no URL on either hop carries a search, an id or a cursor.

*State (2026-11-12): built and tested in this repo (`task/TASK-082-options-proxy`), not merged, not
deployed. The secretarIA route it forwards to is built
by a parallel session (`POST /internal/brain-message/messages/{id}/options`, body-only); this edge was proved against a fake upstream that follows the contract, including the
ownership rule — the end-to-end proof is the integration session's.*

| Part | Rule |
|---|---|
| Authentication | Clinic **or** pending bearer (`get_thread_patient`), checked before anything else: 401 |
| `product` | Must be a product the clinic has on this channel, else 403 `product_unavailable` (same as every thread route). Owned but without paged lists (`precheck`) → 404 `options_not_found`, no network call. Only `secretaria` pages lists (`message_switchboard.OPTIONS_PRODUCTS`) |
| `message_id` | `^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$` (the media-id pattern), else 422 (FastAPI's list) |
| `page_size` | Body. Integer 1–10, **default 10 when the key is absent**; a JSON `null`, a non-integer or a value outside 1–10 → 422 `invalid_options_request` (the Portal omits the key rather than sending `null`) |
| `cursor` | Body. Optional and **opaque** — send back exactly what `source.next_cursor` / the previous `payload.next_cursor` said. Only its alphabet and length are checked: `^[A-Za-z0-9_-]{1,200}$`, else 422 `invalid_cursor`. A `null` or an **empty string `""` = absent** (not a 422); any other type (number, list, object) → 422 `invalid_cursor` |
| `q` | Body. Optional search text. **Composed to NFC first** (so 40 letters written as base letter + combining accent count as 40, and the product receives the composed form), then trimmed; more than **40** characters → 422 `invalid_options_query`. A `null`, or empty after trimming = no filter, and it is not forwarded. Any other type → 422 `invalid_options_query`. Accents, case and emoji are the product's business (secretarIA clamps at 60 as a safety net) |
| Anything else | A `tenant_id`, `external_id`, `scope`, `kind`… in the body → 422 `invalid_options_request` (unknown keys are refused, like every patient body); a body that is not a JSON object (an array, a string, a number, not JSON at all) → the same; in the query string → **ignored**. Never forwarded |

Checks run in this order, so each answer says only what the caller may know: 401 → 422 for `message_id` (FastAPI's
list) → 422 for the body (`invalid_options_request` / `invalid_cursor` / `invalid_options_query` by field type) →
422 `invalid_cursor` (alphabet/length) → 422 `invalid_options_query` (length) → 429 → 403 → 404 (product).

**The body is read by hand, not declared as a parameter** (`_options_body`; the schema is still published in
`/openapi.json` through `openapi_extra`). FastAPI's own 422 echoes `input` back — the rejected value, or the
**entire body** when it is not an object — and for `q` that would put the patient's search text into a response
body. The 422 here carries one of our codes and **nothing the caller sent**; a wrong-shaped body names no field
beyond the code (`tests/test_patient_options.py`, section 8, probes a dozen shapes with a sentinel string).

**What goes upstream.** `POST {SECRETARIA}/internal/brain-message/messages/{message_id}/options` with
`X-Internal-Api-Key` and the JSON body `tenant_id` = the **session's** clinic, `external_id` = the **session's**
patient, `page_size`, and `cursor` / `q` only when present. Nothing the browser sent can change the first
two, so a card that is another patient's, another clinic's or unknown is the same upstream 404
(`options_not_found`) — ownership is secretarIA's decision, taken from the identity this edge guarantees.
The pooled DB connection is released before the hop (scroll fires this in bursts).

**Response.** `RelayOut{product: "secretaria", payload, at}`. Unlike the poll, `payload` is **not** passed through
untouched: it is rebuilt from an allowlist (`message_switchboard._options_page`) — exactly `{items, next_cursor,
total}`, each item exactly `{id, title, description}` (a key an item lacks is simply absent). A field secretarIA
adds later (a `scope`, a clinic id…) never reaches the browser; a page that is not an object with an `items`
list of objects is a contract break and answers the opaque 502 `product_error`.

```jsonc
{ "items": [ { "id": "svc|Consulta de rotina", "title": "Consulta de rotina", "description": "" } ],
  "next_cursor": "eyJ2IjoxLCJvIjoyMH0",   // null on the last page; an offset past the end is items: [], null
  "total": 37 }                            // rows matching q (the whole list when q is empty)
```

The card's fixed rows (`source.pinned_ids`) are never in `items`.

| Status | Code | Meaning |
|---|---|---|
| 401 | — | Missing/invalid/expired patient session |
| 403 | `product_unavailable` | Product not offered on this channel (or channel off) |
| 404 | `options_not_found` | **One answer for every reason**: unknown id, another patient's card, another clinic's, an inbound message, a card without `source`, a product without paged lists — and any upstream 404, including a secretarIA that predates the route. The patient cannot tell these apart; the operator can: an upstream 404 whose `detail.code` is **not** `options_not_found` (no route, wrong base URL or proxy path) is logged at **WARNING** as `switchboard_options_upstream_404_unexpected` (`status`, `code_present` — never the body, never `q`). Seeing it in production means a deploy-order mistake, not a patient asking for someone else's card |
| 422 | `invalid_cursor` / `invalid_options_query` | See the table above. An **upstream** 422 becomes `invalid_cursor` when secretarIA's `detail.code` says so (the client drops the cursor and starts the list again), otherwise `invalid_options_query`; the mapped code is logged (`switchboard_options_upstream_422`, `status`, `mapped`). The upstream body is never echoed |
| 422 | `invalid_options_request` | The body is not `{cursor?, page_size?, q?}`: not JSON, not an object, an unknown key, a bad `page_size`, JSON nested past the parser's recursion limit. Nothing the caller sent is echoed |
| 400 | `There was an error parsing the body` | The client went away while the body was being read (same answer as §5's text route; never a 500) |
| 422 | (FastAPI list) | Bad `message_id` only |
| 429 | `Too many requests` | **60 per minute per patient** (`PATIENT_OPTIONS_RATE_LIMIT_PER_MINUTE`; 0 disables; in-process and fail-open like every limiter here). Keyed by the patient handle, so a pending visitor and a verified patient are throttled alike and one patient's scrolling never spends another's budget |
| 502 / 503 | `product_unreachable`, `product_error` / `product_channel_unconfigured`, `product_temporarily_unavailable` | As §8.1. An upstream 401/403 (shared key wrong) or 429 is the opaque 502, never the patient's own 401/429 |

**The search text is never stored or logged.** It travels only in request bodies (browser → brain-api →
secretarIA), so no access log on the way — the Portal's nginx, the reverse proxy, uvicorn, httpx's URL line —
receives it. `tests/test_patient_options.py` proves the outbound hop's URL is bare and that a GET form
does not exist. (An earlier draft sent `q` in the URL and filtered the logs of this process; that left the
proxies, so the contract moved `q` to a body on 2026-11-12, at the owner's request.)
Handlers log tenant ids and counts, never `q`, not even its length next to a patient id.

**Deploy order and compatibility.** secretarIA (API **and** worker) → brain-api → Brain-Message-Frontend; no
migration. A brain-api live before secretarIA's route answers 404 `options_not_found` for every card, and the
Portal only calls this route for a card that has `source`, which only the new secretarIA writes — so nothing
breaks in either order. Old cards have no `source` and never reach this route.

---

## 6. Text formatting

`*bold*`, `_italic_`, `~strike~`, `` `code` ``, ` ```mono``` ` (mono may span lines) — the
same inline syntax WhatsApp itself draws. This is a **client-side rendering convention only**:
neither brain-api nor any product interprets, strips or transforms these markers. The text
column always holds the raw marker string; only `Brain-Message-Frontend/lib/whatsapp-
format.ts` parses it into a tree (`FormatNode[]`) and renders `<strong>/<em>/<s>/<code>` —
never `dangerouslySetInnerHTML`, since a patient's text is untrusted input. A marker opens
only when not glued to a word on its left and closes only when not glued on its right (so
`2*3*4`, `ana_maria@x.com` and `* não *` all stay literal), never crosses a line break, and
nests freely outside of `code`/`mono`. A new product needs to do **nothing** to support this —
it is purely how the existing frontend draws whatever text arrives.

---

## 7. Attachments / media — built end to end (2026-09-18; all three parts uncommitted, not deployed together)

**State:** the brain-api half (part 1 of `z_prompts/PLANO_PORTAL_API_MVP.md` Onda 2) is BUILT and
tested against a wire-level fake of secretarIA — **not committed, not deployed, and inert until
secretarIA's half (`..._2_SECRETARIA.md`) and the frontend (`..._3_FRONTEND.md`) exist.** The secretarIA half is §7.5 and the frontend half §7.6 (both built the same day, both uncommitted);
the chain has NOT yet been proven in a browser with a real file in both directions. Full contract,
decisions and proofs:
`docs/CHECKPOINT_brain_message_anexos.md`. The limits live in ONE place,
`src/brain_api/core/attachments.py` — copy the numbers from there, never re-derive them.

### 7.1 Patient → brain-api: send a file

`POST /patient-access/threads/{product}/messages` — the SAME route as §2, now in two encodings:
`application/json` sends text exactly as before; `multipart/form-data` sends ONE part `file`
(JPEG/PNG/WEBP/GIF/PDF **judged by its bytes**, 1 to 20 971 520 bytes) plus the JSON fields as form
fields, `text` becoming an optional caption. Any other field is a 422. Any patient may upload —
clinic token or pending (e-mail not verified) token alike — but only on a product in
`ATTACHMENT_PRODUCTS` (`secretaria`, and `precheck` since 2026-09-22 — its wire is §7.2a). The type relayed is the sniffed one — never the browser's `Content-Type` or the
extension; a same-family wrong extension is corrected, a cross-family one refused; names are
sanitized. Budgets: `PATIENT_ATTACHMENT_RATE_LIMIT_PER_MIN` (10/patient) and, for unverified
visitors, `PATIENT_PENDING_ATTACHMENT_RATE_LIMIT_PER_MIN` (20/clinic, shared); kill switch
`PATIENT_ATTACHMENTS_ENABLED`. Success: `200` + `RelayOut`.

### 7.2 brain-api → secretarIA (what part 2 must accept)

`POST /internal/brain-message/inbound` — same path and key as §2.1, `multipart/form-data`:
`tenant_id` + `external_id` (from the session), optional `text`/`patient_name`/
`interactive_reply_id`, and one part `file` (sanitized name, sniffed `Content-Type`). secretarIA
must accept both encodings on that path, re-validate with the same constants, and accept whatever
brain-api accepted — a refusal after brain-api's check surfaces as `502 product_error` (contract
drift), except the two refusals only secretarIA can make (§7.4, lower table). Timeout `ATTACHMENT_UPSTREAM_TIMEOUT_SECONDS` (60 s per network operation). New:
`GET /internal/brain-message/media/{message_id}?tenant_id=&external_id=` → raw bytes, or one `404`
for "missing / not this conversation / no attachment" — looked up in ONE query by
`(message id, tenant_id, external_id)`: this route, not brain-api, is what keeps patient B out of
patient A's file. Transcript items gain `attachment: {content_type, size_bytes, filename} | null`,
and no field anywhere in the transcript carries a storage key or URL (brain-api rewrites only
`attachment`). secretarIA must also enforce a **persisted byte quota** per patient and per clinic
where it stores files — brain-api's limit is a best-effort count per process.

### 7.2a brain-api → PreCheck (2026-09-22)

A different wire, because PreCheck has no multipart parser
(`message_switchboard.py::_send_precheck_attachment`):

```
POST {PRECHECK_BASE_URL}/internal/brain-message/inbound-media?tenant_id=<uuid>&session_ref=<MessagePatient.id>
X-Internal-Token: <pair key>    Content-Type: <sniffed type>    Content-Length: <size>
<the file's raw bytes>
→ 200  same shape as PreCheck's /inbound (messages: [], status); its "exam received" bubble arrives by the poll
→ 409 {"detail": {"code": "attachment_consent_required"}}         before the LGPD terms were accepted
→ 422 {"detail": {"code": "attachment_unsupported_for_product"}}  a clinic without an exam pipeline
```

Those two refusals reach the patient as their own 4xx (§7.4 sentences); any other refusal is the
opaque `502 product_error`. The caption, the patient's name and a tap id are NOT sent — an exam is
pure media there, and a name in a query string is PII in every access log. PreCheck's transcript
answers with a text bubble, never an `attachment` reference, so `open_media` stays secretarIA-only
(`MEDIA_PRODUCTS`) and `GET .../threads/precheck/media/{id}` is still a `404`.

### 7.3 Receive: the reference in the poll, the bytes in the media route

`GET .../messages` rewrites each `attachment` into exactly
`{content_type, size_bytes, filename, media_path}` (a whitelist: object keys and signed URLs are
dropped; a malformed reference becomes `null`). `media_path` =
`/patient-access/threads/{product}/media/{message_id}` (relative to brain-api), which streams the
bytes under the thread's bearer (clinic or pending token) with `nosniff`, a sandboxing CSP,
`Cache-Control: private, no-store` and CORP same-origin; an upstream type outside the five is a
502, never streamed. Another patient asking for the same id gets the same `404` as a
nonexistent one. Because it needs the `Authorization` header, the portal must `fetch` it and render
the bytes — with its CSP (`img-src 'self' data:`) that means a `data:` URL or adding `blob:`.

### 7.4 Refusals — 4xx, never 5xx (permanent: resending the same file never passes)

Body `{"detail": {"code", "message"}}` (+ `max_bytes` on 413); `message` is Portuguese, shown as is.

| `code` | Status | When |
|---|---|---|
| `attachment_too_large` | 413 | file over 20 971 520 bytes, or the body over its cap (declared or streamed) |
| `attachment_type_unsupported` | 415 | content is none of the five kinds (HTML, SVG, BMP, ...) |
| `attachment_type_mismatch` | 422 | the name claims another family, or an extension outside the list |
| `attachment_empty` | 422 | 0 bytes |
| `attachment_malformed` | 422 | no `file`, two files, a repeated field, broken multipart |
| `attachment_unsupported_for_product` | 422 | kill switch off, or (from PreCheck) a clinic with no exam pipeline |
| `attachment_not_found` | 404 | media route, every reason |

Decided by the **product** after brain-api accepted the file (since 2026-09-19 relayed as these
4xx — before, both surfaced as `502 product_error`, which EasyPanel's gateway swaps for its own
"Service is not reachable" HTML page; see `docs/CHECKPOINT_brain_message_anexos.md` §10). Same
body shape, brain-api's own `message` — the product's body still never reaches the browser, and
only when the product's status agrees with this table (`core/attachments.py::PRODUCT_REFUSALS`):

| `code` | Status | When |
|---|---|---|
| `attachment_consent_required` | 409 | the patient has not accepted the LGPD terms in this conversation yet — a new visitor's first message is text, then "Concordo", then a file |
| `attachment_quota_exceeded` | 429 | secretarIA's persisted daily byte quota (per patient or per clinic) — distinct from the per-minute `429 "Too many requests"` (string `detail`) |

Storage unavailable stays the retryable `503 product_temporarily_unavailable` (§8.1).

Decisions already closed for the whole chain (do not re-litigate them; the prompts have the full
argument):

- Ships for **secretarIA first**, PreCheck explicitly deferred (its own paridade series,
  `PROMPT_BRAIN_MESSAGE_PRECHECK_PARIDADE_*.md`, is a separate, larger, already-deferred effort
  that touches production WhatsApp code and needs its own authorization).
- Scope is **transport, not clinical intelligence** — the API delivers the file; it does not
  OCR or summarize it. Reading a medical image is a PreCheck product feature, not a channel
  capability.
- secretarIA gets its **own** R2 bucket/credentials — it does not call PreCheck's storage.
- **Multipart end-to-end** (browser → brain-api → secretarIA), never base64 (avoids ~33%
  inflation and double-buffering the whole file in memory).
- **One JSON column** on `messages` (`attachment`), mirroring the `interactive` precedent —
  not a new table.
- Limit: **20 MB**, image (`jpeg`/`png`/`webp`/`gif`) + PDF — reusing the number the earlier,
  never-executed PreCheck attempt already settled on.

**When this ships, update THIS section in place — do not create a new document.** That is how
this file is meant to grow (see the changelog at the bottom).

---

### 7.5 secretarIA side (part 2) — built 2026-09-18, uncommitted, not deployed

Implements §7.2 as specified (`secretarIA/docs/CHECKPOINT_brain_message_anexos_secretaria.md`):
multipart on the same inbound path, re-validated with the same numbers; the API stores the
file in secretarIA's own R2 bucket and the worker job carries only a reference; the bot
answers with a fixed receipt, never an analysis. The poll's `attachment` carries only
`{content_type, size_bytes, filename}`; `GET /internal/brain-message/media/{id}` streams the
bytes, ownership checked in one query. Three refusals exist only on that side; brain-api passes
the two permanent ones through since 2026-09-19 (§7.4, lower table) and keeps the 503 as its
own `product_temporarily_unavailable`:

| `code` | HTTP | When |
|---|---|---|
| `attachment_consent_required` | 409 | the patient has not accepted the LGPD terms (or is unknown) |
| `attachment_quota_exceeded` | 429 | persisted rolling-24h byte quota: per patient (100 MiB) or per clinic (1 GiB) |
| `attachment_storage_unavailable` | 503 | storage unconfigured or down — retryable |

A captionless file's `body` is `"[anexo: <filename>]"`; a screen that draws the file may omit
exactly that string. Staff (direct to secretarIA): `POST /tenants/me/conversations/{id}/messages`
as multipart (Brain-Message patients only) and `GET /tenants/me/conversations/{id}/messages/{mid}/media`.

### 7.6 Frontend (part 3) — built 2026-09-18, uncommitted, not deployed

`Brain-Message-Frontend/docs/CHECKPOINT_brain_message_anexos_frontend.md`. Both surfaces (`/chat` staff,
`/conversa` patient) send ONE file per message as multipart through `XMLHttpRequest`
(`lib/real/upload.ts`), so the bubble's progress bar is the real upload percentage; the text is the
caption; nothing is validated on the client beyond the picker's `accept` list — the card shows the
backend's `detail.message` as it is, with retry of the same file and cancel. `content_type` maps to
the card kind (`image/*` → picture, `application/pdf` → PDF, else generic file). The transcript's
`attachment` becomes `Attachment.url` = `/api/brain` + `media_path` (patient) or the hub's
`.../messages/{id}/media` (staff); the bytes are fetched under the session and shown from an object
URL used only inside `<img>` and `<a download>` (nginx CSP gained `blob:` in `img-src`; `client_max_body_size
25m` and `proxy_read_timeout 90s` on the two attachment hops). A captionless file's placeholder body
is omitted. Closed 2026-09-19 on the brain-api side: secretarIA's 409/429 now reach the card as
`{code, message}` (before, a `502 product_error` that EasyPanel turned into its HTML page). Proven live on
2026-09-18 (patient side, `next dev` against production): the multipart reaches brain-api, a bad file is
refused with the real 415 message on the card, and a good file gets `503 product_temporarily_unavailable`
because production secretarIA answered 503 to the inbound multipart (storage most likely unconfigured) —
brain-api's own string replaces secretarIA's `{code, message}` on that hop. The staff side, tested the same
night straight against the hub, got secretarIA's `503 attachment_storage_unavailable` with its own message on
the card — so the blocker is secretarIA's storage configuration, not the transport.

## 8. Errors and status codes

Three different hops, three different vocabularies. None of this was written down in one
place before this document.

### 8.1 Patient ↔ brain-api (`/patient-access/threads/*`)

| Status | Meaning | Notes |
|---|---|---|
| 200 | Relayed successfully | Body is `RelayOut` — the product's own payload, passed through |
| 401 | Missing/invalid/expired patient session | Clinic or pending token |
| 403 | `product_unavailable` | Clinic does not have that product, or the Brain-Message channel is off — **one answer for both**, so a session cannot enumerate what a clinic pays for |
| 404 | `options_not_found` | Only on `.../messages/{id}/options` (§5.1): one answer for every reason a list card cannot be read (unknown, another patient's or clinic's, no pointer, product without paged lists) |
| 422 | Malformed body | `extra="forbid"`, field length/shape violations (FastAPI validation); `invalid_cursor` / `invalid_options_query` / `invalid_options_request` on §5.1 (its 422 never echoes the body) |
| 429 | Rate limited | Per-IP/per-address/per-account limiters, route-dependent (`patient_access.py` header comments name each budget); uploads have their own per-patient budget |
| 409 / 413 / 415 / 429 (+ some 404/422) | Attachment refusals | `{"detail": {"code", "message"}}` — full table in §7.4 |
| 502 | `product_unreachable` / `product_error` | The product's leg is down, or answered something brain-api could not parse/trust. **Never** the same code as 403 — a missing tab and a real outage must read differently to a support call. **In production the browser never sees this JSON:** EasyPanel's gateway replaces any 502 the app sends with its own HTML "Service is not reachable" page (observed 2026-09-18/19; a 503 passes through intact) — a client must treat a non-JSON 502 as this row, and an operator must read brain-api's log (`switchboard_upstream_error status=...`) before assuming a crash |
| 503 | `product_channel_unconfigured` / `product_temporarily_unavailable` | brain-api itself has no base URL/key for that product (operator fact), or the product answered its **own** 503 (passed through, because PreCheck's `stage_unsupported_on_channel`/`clinic_flow_not_configured` are real "not available here" facts worth showing as such) |

### 8.2 brain-api ↔ secretarIA (`/internal/brain-message/*`)

| Status | Meaning |
|---|---|
| 202 | Accepted, queued on the arq worker |
| 401 | `Invalid internal API key.` — missing or wrong `X-Internal-Api-Key` |
| 403 | `Internal API not configured.` — no server-side key at all; the surface is locked |
| 503 | `Queue unavailable.` — arq pool down; the message was **not** accepted (fail-closed, never silently dropped) |

### 8.3 brain-api ↔ PreCheck (`/internal/brain-message/*`)

| HTTP status | Meaning |
|---|---|
| 200 | Turn computed — see the **in-band** `status` field below |
| 401 | `Token interno invalido` — wrong `X-Internal-Token` |
| 404 | `no_clinic_for_brain_tenant` (pre-flight) or `flow_not_found` (inside the conductor) — two different checks, same code |
| 422 | Missing `X-Internal-Token` header at all (FastAPI required-header validation) |
| 500 | `conductor_failure` — an unmapped defect, logged with frame locations only (never bound SQL parameters, which can carry clinical text) |
| 503 | `clinic_flow_not_configured` (pre-flight) or `agent_unavailable` (mid-turn classification/state failure) |

The **200** response body also carries its own status, which is not an HTTP code and must not
be treated as one (`BrainMessageInboundResponse.status`, `PreCheck/app/schemas/
brain_message.py`):

| In-band `status` | Meaning | Client should |
|---|---|---|
| `awaiting_consent` | LGPD gate open, nothing recorded yet | Render the consent prompt |
| `question` | A question is on the table | Render `question` |
| `completed` | Questionnaire finished | Render the closing messages |
| `reset` | `/menu` wiped the session | Start over |
| `unsupported_on_channel` | The flow hit a deepening/media step that exists only on WhatsApp (n8n) | Render `UNSUPPORTED_STAGE_TEXT` as a **terminal** state for this session — this is a permanent refusal, not a transient one; retrying the same message will not help (see the skill `brain-mesh-permanent-vs-transient-refusal`) |

### 8.4 Cross-cutting rule

An unknown patient/session on any `GET .../messages` route always answers with an **empty**
list/transcript, never 404 — every one of these endpoints is polled, and a 404 would let a
caller enumerate which ids exist.

### 8.5 Message delivery state (enviado / entregue / lido / falhou) — secretarIA + brain-api

Added 2026-09-19 by the Onda 3 part 1 (secretarIA, committed `9cc9b7a`, **in production**: the
public `GET /build` reports `alembic_head 8b4d2f6e1a37` on both services, `deploy_parity: match`),
part 2 (brain-api, committed `7796949`, the read route answers 401 without a token in production,
so it is deployed) and part 3 (Brain-Message-Frontend, **committed `d56bd8f`, deployed and PROVEN
in production the same day** — `docs/CHECKPOINT_brain_message_status_entrega_frontend.md` §5.4
there: staff↔patient real accounts on the "Chrysostomo For Eyes" tenant, ticks progressing
`entregue → lido` both directions, one read call per cursor advance (~2 per side over ~25 polls),
12 interactive bubbles at 340px; only the WhatsApp-thread read-mark exclusion stayed proven
against the stub, not production, since that tenant has no WhatsApp patient). Status is mapped
1:1, read marks fire once per cursor move on both screens, never on a WhatsApp thread, never from
a hidden tab; neither client uses a `since` cursor — both re-read the thread (since 2026-10-02 its newest page, not the whole of it — secretarIA `8c68831`, committed, not yet deployed — see §4.1), which is the
upsert by `id`. **Same day, still uncommitted:** the owner asked for two follow-ups after the
production proof — the read tick's green got a contrast bump (`--tick-read`) and the interactive-
bubble width dropped the `min(…, 100%)` percentage entirely for a fixed `340px` (a stale, never-
reloaded tab had made the old rule look broken on the owner's device) — same CHECKPOINT §5.5. Full
contracts: `secretarIA/docs/CHECKPOINT_brain_message_status_entrega.md` §4 (product side) and
`brain-api/docs/CHECKPOINT_brain_message_status_entrega.md` (patient side).

**Patient ↔ brain-api (part 2):**

- `GET /patient-access/threads/secretaria/messages` passes `status`, `delivered_at`, `read_at`
  and `updated_at` through **exactly as secretarIA sent them** — `RelayOut` is untyped per
  message, so nothing here re-derives or validates the state. `since` stays opaque and brain-api
  keeps no cursor of its own: it never filters, dedupes or re-sorts rows. The client upserts by
  `id` and takes the next cursor from the largest `updated_at`.
- **`POST /patient-access/threads/{product}/messages/read`**, clinic or pending token. Body:
  exactly one of `{"up_to_message_id": "<uuid>"}` or `{"up_to": "<ISO 8601 with offset>"}` —
  the same names as secretarIA's models, `extra="forbid"`. A body naming `tenant_id`,
  `external_id` or anything else is a **422** and nothing is relayed; so is a missing, double or
  naive cursor (checked here so it never becomes an upstream 422 → `product_error` 502).
  `tenant_id` + `external_id` upstream are the SESSION's. Answers `RelayOut` whose `payload` is
  secretarIA's `{"marked", "applied"}`. On `precheck` it answers `{"marked": 0, "applied": false}`
  with no network call, so the portal may mark every thread it shows. No limiter of its own
  (the same as sending a text message). 401 / 403 / 502 / 503 as the rest of §8.1.

**Product side (part 1):**

- Every secretarIA message now carries `status` (derived, never stored: `falhou` > `lido` >
  `entregue` > `enviado`), `delivered_at`, `read_at`, `updated_at` (console also `failure_reason`).
  `enviando` stays a client-only state.
- **`since` on `GET /internal/brain-message/conversations/{external_id}/messages` now compares
  `updated_at`, not `created_at`**: a message comes back when its status changes. Consumers must
  **upsert by `id`**, and the next cursor is the largest `updated_at` received.
- Brain-Message rows are delivered on persistence. `lido` needs a read mark:
  `POST /internal/brain-message/messages/read` (patient side, `X-Internal-Api-Key`, body
  `tenant_id` + `external_id` + exactly one of `up_to_message_id` / offset-aware `up_to`, answers
  `{"marked", "applied"}`; 422 for a missing, double or naive cursor) and
  `POST /tenants/me/conversations/{id}/messages/read` (staff side, hub token).
- WhatsApp status comes only from Meta's receipts. A read mark for a WhatsApp patient returns
  `applied: false` and changes nothing.
- PreCheck: not covered.

### 8.6 The automation speaks first — `POST {SECRETARIA}/internal/brain-message/open`

Added 2026-09-19 (TASK-003 §2; brain-api side **BUILT on `task/TASK-003-brain-api`, uncommitted
to `main`, not deployed**). Until this, a patient who opened a clinic's link landed in an
**empty** conversation: secretarIA's `Conversation` is born only from an inbound message, and a
patient who has not typed has not sent one. The owner asked for the automation to greet first.

```
POST {SECRETARIA_BASE_URL}/internal/brain-message/open     X-Internal-Api-Key: <pair key>
{ "tenant_id": "<uuid>", "external_id": "<MessagePatient.id>", "patient_name": null }
→ 202 {"status": "queued"}    conversation created, greeting enqueued
→ 200 {"status": "exists"}    a conversation with a message already existed — NOTHING sent
```

**brain-api calls it from two places, both fire-and-forget**
(`api/portal/patient_access.py::_greet_if_secretaria`, `services/message_switchboard.py::
open_conversation`):

| trigger | when | why |
|---|---|---|
| `POST /patient-access/pending` | only when the visit is **created**, never on a cookie resume | a reload must not greet twice |
| `POST /patient-access/pending`, account branch (2026-09-24) | on every open with a live account cookie + `X-Brain-Client` — same rule as `/clinics` | the account's handle is greeted; secretarIA's probe answers `verified`, so no e-mail is asked, and its `exists` absorbs a reload |
| `POST /patient-access/clinics` | on every successful add | the owner's "paciente novo **da clínica**" already has a Portal account and never passes through `/pending` |

Both are gated on the **resolved product being secretarIA** — the link's `product`, or
`default_product(ent)` (the first offered tab) when the link names none.

- **No inbound message is ever fabricated.** That is the entire reason this route exists rather
  than relaying a synthetic "oi": a bubble the patient did not write must not appear in their
  own transcript.
- **Idempotence belongs to secretarIA**, not here. brain-api keeps no state about whether a
  greeting is due, which is what makes two trigger points safe.
- **It cannot fail or slow the patient's route.** It runs as a Starlette background task, after
  the response body is sent, and `open_conversation` never raises: an unconfigured mesh, a
  network error, a `404` from a secretarIA that does not have the route yet, and a `500` all
  collapse to a log line. **Deploy order is therefore free** — this service may go live before
  secretarIA's side, and the only consequence is that no greeting happens yet.
- **PreCheck now has one too** (TASK-004, 2026-09-20): the post-booking hand-off for a Portal
  patient no longer answers `501`. It calls PreCheck's `POST /internal/brain-message/open`, which
  opens the session with the welcome + LGPD gate and writes no patient-authored line. The
  `/inbound` route with `text: null` was considered and REJECTED: it is only safe in `INIT`, and a
  patient who opened the pre-consult tab before booking is already past it, where the same body
  would reach `_turn()` and could record an answer nobody gave. Contract and deploy order in
  `CONTRACTS.md` §12.3.2 (PreCheck first). **Off by default since 2026-10-19** (founder:
  "secretarIA and PreCheck share the patient Portal and nothing else"): unless
  `PORTAL_PRECHECK_HANDOFF_ENABLED`, the Portal leg answers `403 precheck_portal_handoff_disabled`
  and PreCheck is not called, so a booking with secretarIA no longer opens the pre-consult (welcome
  + a second LGPD consent). The WhatsApp leg is unchanged.
- **A PreCheck link speaks first too** (2026-09-22). `api/portal/patient_access.py::
  _open_if_precheck` → `message_switchboard.open_precheck_session`, fire-and-forget, calls that
  same PreCheck route with `{tenant_id, session_ref}` (no `patient_name`; PreCheck answers `200
  awaiting_consent` or `200 exists`). Triggers: `POST /pending` on a created **or resumed** visit
  (a patient who opened the booking link and later scans the PreCheck QR code resumes that visit,
  and PreCheck's `exists` absorbs repeats), and `POST /clinics`. Gated on the resolved product
  being **PreCheck** — never on a two-product clinic whose link names secretarIA or nothing: the
  portal polls the PreCheck thread in the background there and switches the patient to it as soon
  as it has messages (the hand-off reveal), so opening it would pull a patient away from booking.

#### 8.6.1 Speak first on ENTRY — `POST /patient-access/threads/{product}/enter` (TASK-035, 2026-10-05)

The triggers above only fire on a CREATED visit or a link opened with an account cookie, so a
refresh, a clinic picked from the list or a returning account sat on an empty or stale thread
until the patient typed. The owner's rule: the first message arrives **as soon as the patient
enters**, chosen by context.

```
POST /patient-access/threads/{product}/enter      Authorization: Bearer <clinic or pending token>
(optional body {"entry_context": {"source": "navigation|clinic_link|reminder_link", "reminder_id": uuid|null}} — null, {} or omitted is valid; any other field → 422. TASK-032: only `reminder_link` overrides the quiet-window/flow-in-progress silence; the context is untrusted intent, authorization is re-checked in secretarIA)
→ 200 {"product": "secretaria", "payload": {"scheduled": true}, "at": "..."}
→ 200 {"product": "precheck",   "payload": {"scheduled": false}, ...}   nothing is sent
→ 401 no/invalid session · 403 product not offered
```

- The Portal calls it once per thread shown (`PortalConversation.tsx` entry effect →
  `lib/real/patient-access.ts::enterThread`, decoration: failures are silent).
- brain-api forwards **every** call (background task) to secretarIA's `/open` above, with the
  identity's name; it keeps no state. Unlike `/pending`, a reload IS forwarded on purpose.
- secretarIA decides. On an empty thread `/open` greets as before. On a thread with history
  `/open` still answers `200 exists` **but now also queues `process_brain_message_enter`**, which
  sends the context-aware opening (upcoming appointment / first visit after a consult / the menu
  with [🗓️ Agendar, Outro]) unless it would talk over something: a human handling the thread,
  consent not given yet, a last message younger than 30 min, or a flow mid-way. Details in
  secretarIA `docs/CHECKPOINT_portal_primeira_mensagem.md`.
- Deploy order (TASK-032, `entry_context`): **secretarIA (migration `c2d5f8a1e4b6` first, then worker and API) →
  brain-api → frontend**. A brain-api forwarding `entry_context` to an old secretarIA gets 422 (`extra=forbid`);
  an old frontend never sends it. Without the context the behaviour is the previous one.

### 8.7 `email_masked` on `POST /internal/brain-message/pending-otp/request`

Added 2026-09-19 (TASK-003 §3, same rollout as §8.6). The response is now
`{"status": "sent", "email_masked": "a***a@gmail.com"}` — first character of the local part,
`***`, last character, `@`, and the **whole** domain (`core/email_mask.py`; a one-character
local part becomes `a***@dominio`).

secretarIA needs it because the code notice must say which inbox the code went to, and
secretarIA holds no copy of the address: the claim travels on the service leg
(`POST /internal/brain-message/pending-email`) precisely so the browser never names an inbox.
**The full address still never leaves brain-api** — not in this response, not in a log line
(`tests/test_patient_pending_session.py` pins both). `409 pending_email_missing` is unchanged,
and the field is absent from it: a visit with no captured address never reaches a `200`.
Additive — a consumer that ignores the field is unaffected.

### 8.8 The patient's name follows the account (2026-09-24)

The clinic needs the name (calendar event, professional e-mail, PreCheck hand-off). It is kept on
the clinic identity (`message_patients.name`, migration `0024`) and reaches the account's next
clinic through `account_id` only (`services/patient_access.py::account_display_name`) — never by
address or any other attribute. PII on every hop: never logged.

- **secretarIA → brain-api** `POST /internal/brain-message/patient-name`
  `{"tenant_id", "external_id", "name"}` (`extra="forbid"`, `name` 1–255) → `200 {"status":
  "saved"}`; `404 patient_not_found` when both keys do not name one identity. The typed name always
  replaces what was there. secretarIA calls it best effort after capturing a name on the Portal
  (never on WhatsApp).
- **brain-api → secretarIA** `POST /internal/brain-message/open`: `patient_name` (the field §8.6
  always had) is now filled when the clinic is added to an account that already has a name
  (`add_clinic` copies it onto the new identity). A fresh anonymous visit still sends `null`.
- **`POST /internal/brain-message/pending-otp/verify`** → `{"status": "verified", "patient_name":
  "Maria Silva" | null}` — the name of the account that owns the address the code just proved.
  Additive; the status code alone still carries the outcome.

secretarIA with a name → straight to the menu; without one → asks once, then the menu (never
e-mail or code for a verified account). Details: `docs/CHECKPOINT_portal_sessao_ativa_pula_pendente.md`
§8 and `secretarIA/docs/CHECKPOINT_portal_conta_ativa_abre_clinica.md`.

### 8.9 `POST /internal/brain-message/pending-otp/cancel` (2026-09-25)

Bug reported live: the patient tapped "Mudar e-mail" on the identity card, the chat correctly
re-asked for the address, but the Portal composer stayed locked to a six-digit-only field
(`GET /patient-access/pending/status` kept answering `otp_sent` from the OLD address's
challenge — `pending_otp_is_active` only looks at `otp_requested_at`, which `claim_pending_email`
never resets on a re-claim).

`{"tenant_id", "external_id"}` (same shape as `pending-identity`) → `200 {"status": "cancelled" |
"nothing_to_cancel"}`; `404 pending_session_not_found` for an unknown/dead/wrong-clinic visit —
same one-detail-for-every-reason as every other route on this boundary. Clears **only**
`otp_requested_at`; never touches the claimed address (`services/portal/patient_access.py::
cancel_pending_otp`). secretarIA calls it best-effort, before sending `EMAIL_REQUEST_MESSAGE`, from
`workers/tasks.py::_handle_identity_card_action`'s `identity_change_email` branch
(`services/pending_identity.py::cancel_pending_code`) — never blocks the chat message if it fails.
No migration. Tests: `tests/test_patient_pending_session.py::
test_pending_otp_cancel_drops_the_composer_out_of_code_mode` (this repo),
`secretarIA/tests/test_brain_message_email_otp_inline.py::
test_change_email_goes_back_to_the_address_question` (asserts the call fires).

---

## 9. How to adapt a new product to this channel

This is the checklist the rest of the document exists to support: **secretarIA and PreCheck
already prove the contract is per-product, not a shared library** — a third product plugs into
the same seam, not a new one.

### 9.1 What the new product's own service must build

1. **Two endpoints**, gated by a shared secret sent as a header from brain-api (pick your own
   header name and unconfigured/missing-header behavior — see §1.3 for the two existing,
   deliberately different, answers):
   - `POST .../brain-message/inbound` — accept one inbound patient message. Synchronous
     (PreCheck's model, full turn back) and fire-and-forget-then-poll (secretarIA's model,
     `202` + a worker) are **both** proven to work; pick whichever matches how your product
     already processes a turn. Do not invent a third shape without a reason.
   - `GET .../brain-message/.../messages` (or `.../sessions/{ref}/messages`) — poll the
     transcript, scoped by **both** `tenant_id` and the patient handle brain-api hands you
     (`external_id`/`session_ref` — an opaque string, never a phone number). Unknown handle →
     empty list, never 404 (§8.4).
2. **A boolean field on `ProductsOut`** (`brain-api/src/brain_api/schemas/entitlement.py`),
   backed by a new `entitlements.<product>_enabled` column — the same pattern `precheck`/
   `secretaria` already follow. The **channel** gate (`ChannelsOut.brain_message`, backed by
   `tenants.brain_message_enabled`) already exists and applies to every product automatically
   — you do not need a channel flag of your own, only the product flag. Once both are set for a
   clinic, your product starts appearing in `GET /patient-access/threads` and
   `POST /patient-access/clinics/lookup` for free — both call the same
   `message_switchboard.py::available_products()` this document's §2 uses, so there is nothing
   separate to register for discovery.
3. **A decision on `interactive_reply_id`** (§5): honour it (validate against your own recent
   "cards" before trusting it, like secretarIA does) or ignore it and read `text` only (like
   PreCheck does). Either is a legitimate, already-proven choice.

### 9.2 The small, mechanical addition brain-api's maintainer must also make

Contrary to a fully generic/config-driven dispatcher, `message_switchboard.py` hardcodes one
branch per product today (`PRODUCT_SECRETARIA`/`PRODUCT_PRECHECK`) — this is intentional
(the two contracts really do differ in shape, §2), but it does mean a third product is not
*purely* the new service's own work:

- Add a `PRODUCT_<NAME>` constant and an entry in the `PRODUCTS` tuple (controls tab order).
- Add `<NAME>_BASE_URL` / `<NAME>_...KEY` settings and a branch in `_upstream()`.
- Add one branch each to `send_message()` and `list_messages()` shaping the body/path the way
  your new product's two endpoints (§9.1) expect.

This is a handful of lines mirroring an existing branch, not a redesign — but it is real,
reviewable brain-api code, and should not be described to a new integrator as "zero backend
changes outside your own repo."

### 9.3 What the new product does NOT need to build

Everything brain-api already owns for every product on this channel: OTP/e-mail login,
session/token minting, the multi-clinic account model, LGPD consent to be contacted over this
channel, and the invite mechanism that adds a clinic to a patient's account. A new product
receives an already-authenticated patient and an opaque per-tenant handle — it never sees an
e-mail address, a cookie, or a JWT from this channel.

---

## 10. What this is NOT

- **Not the real WhatsApp Cloud API.** The WhatsApp channel itself is untouched by anything in
  this document — it continues to be `secretaria/src/secretaria/services/whatsapp.py` and
  PreCheck's n8n workflows. Brain-Message is a **second, independent** channel, not a
  reimplementation or a replacement of the first.
- **Not a public/external webhook surface.** Every route in §2–§4 lives inside the private
  `/internal/*` mesh, authenticated by a shared secret between exactly two services in this
  workspace. If a product **outside** this company ever needs to integrate, that is a new
  security surface (signed webhooks, external-facing auth, rate limiting against strangers)
  and deserves its own design and its own prompt — not a trivial extension of this file.
- **Not a substitute for each product's own `docs/CHECKPOINT_*.md`.** Those still hold the
  historical *why* behind a decision; this file holds only the current wire contract.

---

## Changelog

- **2026-09-18** — `PROMPT_BRAIN_MESSAGE_PORTAL_API_REFERENCE_DOC.md` (Onda 1 of
  `PLANO_PORTAL_API_MVP.md`). Document created: all ten sections above, each claim verified
  against the running code on this date. §7 (attachments) and the delivery-receipt note in §10
  are placeholders by design — the next wave to touch either capability must edit this file in
  place rather than create a new one.
- **2026-09-18** — `PROMPT_BRAIN_MESSAGE_ANEXOS_SECRETARIA_1_BRAIN_API.md` (Onda 2, part 1): §7
  filled in with the brain-api edge (built, not deployed) and the contract secretarIA's part 2 must
  meet; §8.1 points at the attachment refusals. Parts 2 and 3 complete §7 in place.
- **2026-09-18** — `PROMPT_BRAIN_MESSAGE_ANEXOS_SECRETARIA_3_FRONTEND.md` (Onda 2, part 3): §7.6
  added — the frontend half (both surfaces, multipart via XMLHttpRequest with real progress,
  authenticated media shown from object URLs); §7's heading and state updated to "built end to
  end, uncommitted, browser proof pending".
- **2026-09-18** — owner's decision: any patient uploads, e-mail verified or not (the pending
  token's 403 is gone); unverified uploads share a per-clinic budget. §7.1 and §7.4 updated.
- **2026-09-19** — `PROMPT_BRAIN_MESSAGE_ANEXOS_BRAIN_API_UPLOAD_CRASH.md`: the "upload crashes
  brain-api" 502 was secretarIA's `409 attachment_consent_required` flattened to `502
  product_error` and masked by EasyPanel's gateway (no crash — logs of both services). §7.4 gains
  the product-decided refusals (409 consent, 429 quota), relayed as 4xx; §7.2/§7.5/§7.6 and §8.1
  (EasyPanel masks every app 502) updated.
- **2026-09-19** — `PROMPT_BRAIN_MESSAGE_STATUS_ENTREGA_2_BRAIN_API.md` (Onda 3, part 2): §8.5
  gains the patient side — the poll relays the delivery state untouched (no brain-api cursor), and
  `POST /patient-access/threads/{product}/messages/read` relays the patient's read mark scoped by
  the session. §4.1 notes the `updated_at` cursor. Built, uncommitted, not deployed.
- **2026-09-19** — `BRAIN/tasks/TASK-003` (brain-api leg): **§8.6** — the automation speaks first.
  brain-api calls `POST {SECRETARIA}/internal/brain-message/open` fire-and-forget from two
  triggers, so a patient who opens a clinic's link no longer lands in an empty conversation; no
  inbound message is ever fabricated, and PreCheck gets no equivalent (`CONTRACTS.md` §12.3.2
  says why). **§8.7** — `email_masked` on the internal OTP-request response, so the code notice
  can name the inbox without the raw address leaving brain-api. Built on
  `task/TASK-003-brain-api`, not merged, not deployed; deploy order is free in both directions.
- **2026-09-19** — `PROMPT_BRAIN_MESSAGE_STATUS_ENTREGA_3_FRONTEND.md` (Onda 3, part 3): §8.5
  closed — Brain-Message-Frontend now drives `DeliveryTicks` and the read mark from the real
  state on both screens; committed `d56bd8f`, deployed and proven live the same day (staff↔patient
  real accounts). §10 drops the "not yet a delivery/read-receipt system" bullet — it shipped. A
  same-day owner follow-up (read-tick contrast, fixed interactive-bubble width) is noted in §8.5 as
  built but still uncommitted — update this section again once that lands.
- **2026-09-20** — TASK-004 shipped the hand-off §8.6 used to describe as missing, and took a
  bubble OUT of the Portal. `POST /internal/brain-message/open` (PreCheck) is the new leg; the
  `501 precheck_portal_handoff_unsupported` is unreachable from every valid body. secretarIA's
  post-booking hook stopped writing "abra a Pre-consulta" on the Portal conversation, because
  `Brain-Message-Frontend` now switches the patient to the pre-consult thread by itself the moment
  a hand-off fills it — no invitation, no tap, and no focus mode required. None of the three is
  deployed. Same-day, still NOT executed: `z_prompts/PROMPT_PORTAL_CALENDARIO_COMPONENTE.md`
  (`tasks/TASK-005`, a new availability endpoint this document does not describe yet — Portal
  only) and `z_prompts/PROMPT_WHATSAPP_FLOW_POC_CALENDARIO.md` (research/POC, no contract here
  unless it graduates).
- **2026-09-22** — PreCheck on the Portal, driven by its n8n conductor (sessions with Lucas and
  the PreCheck repo). **§8.6** — a PreCheck link speaks first: `_open_if_precheck` calls PreCheck's
  `/internal/brain-message/open` fire-and-forget on `/pending` (created or resumed) and `/clinics`,
  only when the resolved product is PreCheck (commit `85035c6`). **§7.1/§7.2a/§7.4** — PreCheck
  takes an exam: `ATTACHMENT_PRODUCTS` gains `precheck`, relayed as raw bytes to
  `/internal/brain-message/inbound-media`; `MEDIA_PRODUCTS` (secretarIA only) now gates the stream
  back. PreCheck's side of both is in production.
- **2026-09-24** — `PROMPT_BRAIN_MESSAGE_ENTRAR_TAMBEM_1_BRAIN_API.md` (part 1/3 of
  `PLANO_BRAIN_MESSAGE_ENTRAR_TAMBEM_SESSAO_ATIVA.md`). **§1.1** — a clinic link opened with a
  live account cookie + `X-Brain-Client` skips the visit: `PendingSessionOut` gains `session_kind`
  (`"pending"` | `"account"`) and `access_token`, `pending_token` becomes nullable. **§8.6** — the
  account branch greets through the existing trigger; no new field reaches secretarIA. Built,
  uncommitted, not deployed, no migration; deploy brain-api before Brain-Message-Frontend part 3.
  `docs/CHECKPOINT_portal_sessao_ativa_pula_pendente.md`.
- **2026-09-24** — owner: the clinic needs the patient's name. **§8.8** — `message_patients.name` (migration `0024`), `POST /internal/brain-message/patient-name`, the name on the `open` of an account's next clinic and on `pending-otp/verify`. Built, uncommitted, not deployed; `alembic upgrade head` before this brain-api.
- **2026-09-25** — **§2** gains the optional `Idempotency-Key` header on
  `POST /patient-access/threads/{product}/messages` (text and file): a retried message is relayed
  once and its first 200 replayed (`Idempotent-Replayed: true`) for 10 minutes; failures are not
  remembered; no header = today's behaviour. For the portal's automatic resend on mobile networks.
  In-process memory (`core/idempotency.py`), no migration, no change to any product's contract.
- **2026-10-02** — TASK-028 (`secretarIA/docs/LACUNAS_PORTAL_2026-10-01.md` §L1). **§4.1** —
- **2026-10-13** — TASK-056: the patient access code e-mail is sent by brain-api's own SMTP (`services/mailer.py`), no longer through secretarIA. Same template id, same `{code, ttl_minutes}`; `pending-otp/request` still answers 503 when the send is refused.
  `GET /internal/brain-message/conversations/{external_id}/messages` without `since` returns the
  NEWEST `limit` messages (oldest first) instead of the 50 oldest, so a Portal conversation past 50
  messages no longer freezes; the body gains `has_more`, and an optional `before` cursor (opaque,
  not combinable with `since`) pages backwards. A page may exceed `limit` by a group of rows with
  an equal `created_at`. brain-api relays the body untouched — no code change here, and it does not
  send `before` or `limit`, so paging back is not reachable from the Portal yet. **§8.5** —
  "re-read the whole thread" corrected. secretarIA `8c68831` on `task/TASK-028-portal-recentes`:
  committed, not merged, not deployed; the deploy unit is the merged `main` HEAD, `secretaria_api`
  AND `secretaria-worker` together, no migration, `GET /build` → `deploy_parity: match`. The Portal
  front still needs a scroll fix (keyed on the last message id, not the count) for a new reply to
  come into view in a conversation past 50 messages (§4.1, consumer note).
- **2026-10-19** — product separation (founder, binding: "secretarIA and PreCheck share the
  patient Portal and nothing else"). Live QA showed a `produto=secretaria` patient switched to
  PreCheck right after the code (the booking is born at the code, its post-booking hand-off opened
  PreCheck's welcome + LGPD, and the Portal's reveal moved the patient there) and on every reopen.
  **§8.6** — the Portal leg of `POST /internal/precheck-handoff` is off by default
  (`PORTAL_PRECHECK_HANDOFF_ENABLED=false` → `403 precheck_portal_handoff_disabled`, no upstream
  call; secretarIA maps it to its silent `NOT_ENTITLED`). Nothing else on this contract moved: the
  link's `product` on `/pending`, `_greet_if_secretaria`/`_open_if_precheck`, `/threads` and
  `/enter` are as they were. The Portal side (no reveal on the secretarIA link, PreCheck's tab only
  after the patient wrote there) is Brain-Message-Frontend's. Branch
  `fix/portal-product-separation`, not deployed, no migration.
- **2026-11-04** — "Outra data" calendar. **§5** gains the optional `interactive.calendar.days`
  and corrects the old note that only WhatsApp wrote the column. No code change in this repo: the
  blob passes through the switchboard untouched. Pair in
  `secretarIA/docs/CHECKPOINT_calendario_outra_data.md`.
- **2026-11-12** — TASK-082 (paged option lists, Portal): **§5.1** — `POST /patient-access/threads/{product}/messages/{message_id}/options`
  (JSON body, never a query string) forwards to secretarIA's `POST /internal/brain-message/messages/{id}/options` with the session's clinic and
  patient (a tenant/scope named by the browser is ignored); `cursor` opaque, `page_size` ≤ 10, `q` ≤ 40 once
  trimmed; 404 `options_not_found`, 422 `invalid_cursor` / `invalid_options_query`; 429 at 60/min/patient
  (`PATIENT_OPTIONS_RATE_LIMIT_PER_MINUTE`). `message_switchboard._call` gains a per-route `translate` hook
  (upstream 404/422 for THIS route only; every other 4xx is still the opaque 502). The search text
  travels only in bodies, so no access log on the way can hold it. **§5** gains the optional `interactive.source`;
  **§8.1** gains the 404 row. Built, committed locally, not deployed, no migration.
- **2026-11-13** — TASK-082 fix round F2 (D12), **§5.1** hardened, no route or contract change for a well-formed
  caller: a wrong-shaped body is a 422 that echoes nothing (new code `invalid_options_request`; `cursor` / `q` of a
  wrong type name their own code); `q` is NFC-composed before it is trimmed and measured, and forwarded composed;
  `payload` is an allowlist `{items, next_cursor, total}` with items `{id, title, description}`; an upstream 404
  without `detail.code == "options_not_found"` is logged at WARNING and the mapped 422 code is logged. `cursor: ""`
  = absent and `page_size: null` → 422 are now stated in the table (review finding 11: accepted as is).
- **2026-11-14** — TASK-082 F4 finding N1, **§5.1**: reading the body by hand had dropped FastAPI's own guards, so a
  body nested past the recursion limit or a client disconnect mid-body escaped as a 500. Now: nested → 422
  `invalid_options_request` (like any unreadable body), disconnect → 400 as on the text route. No contract change
  for a well-formed caller.
- **2026-12-01** — TASK-107 (visita fundida, **seção final "Visita fundida na conta"**): `GET /patient-access/pending/status`
  ganha o campo aditivo `merge` (`waiting | merging | merged | null`; `state` intacto); `verify` interno passa a pedir a
  junção (`visits/merge`) já na verificação; nova consulta
  síncrona à secretarIA `POST /internal/brain-message/visits/merge-state` (3 s, uma tentativa, nunca levanta). Sem migração.
- **2026-12-01** — TASK-107 B4 (revisão do Codex, rodada 3, M-21/M-22): `/pending/verify-otp` (rota pública legada) não carimba `completed_at` e continua sem junção; a reconciliação dá uma tentativa por candidata e percorre todas as elegíveis em páginas (teto 500), parando só após 10 falhas seguidas. Sem migração nova.
- **2026-12-01** — TASK-107 B3 (revisão do Codex, rodada 2, H-12/M-15): migração aditiva `0041_pending_merge_acks` (`merge_early_acked_at`, `merge_switched_acked_at`, `completed_at` em `message_pending_sessions`); o pedido pós-`complete` ganha as mesmas 3 tentativas; os dois pedidos registram o aceite (202); a reconciliação horária reenvia o que ficou sem aceite (antecipado para visita não trocada, corpo LEGADO para visita trocada pelo `complete`) e deixa de repetir o já aceito. **Deploy: migração `0041` antes do brain-api.**
- **2026-12-01** — TASK-107 B2 (revisão do Codex, H-08/M-08): o corpo do pedido de junção **inverteu**: a verificação interna manda
  `"browser_completed": false` explícito e o `complete` manda o corpo LEGADO (sem a chave); o pedido da verificação é tentado
  até 3 vezes (0/+2/+8 s; 404/405/422 não repetem) e reenviado a cada hora por `visit_merge_reconcile` para visitas verificadas,
  com `superseded_by`, ainda não trocadas e não expiradas (lote 50). Sem migração, sem rota nova.
- **2026-12-04** — Calendar with the times of each day. **§5**: `interactive.calendar` gains the optional
  `slots` and `held` maps and a time tap answers with `slot|<date>T<HH:MM>`. No code change in this repo: the
  blob and the reply id pass through the switchboard untouched. Pair in
  `secretarIA/docs/CHECKPOINT_calendario_direto.md`.

## Typing — o contrato de digitação, qualquer produto

Campos aditivos na listagem de mensagens de qualquer produto, preservados pelo relay dentro
 de `RelayOut.payload`:

| Campo | Default | Significado para o paciente |
| --- | --- | --- |
| `typing` | `false` | Há alguém digitando para este paciente agora. |
| `typing_by` | `null` | `automation` ou `staff`; nunca `patient`, a própria digitação. |
| `accepts_typing` | `false` | O cliente deve emitir batimentos enquanto o paciente digita. |

`POST /patient-access/threads/{product}/typing` aceita sem corpo, `null` ou `{}`. Qualquer
campo no corpo é rejeitado com 422, inclusive `tenant_id`, `external_id`, `patient_ref` e `by`.
Exige o bearer de clínica autenticado (conta) ou da visita pendente; usa exclusivamente
`patient.tenant_id` e `patient.id` da sessão. Produto/canal são autorizados antes de rede;
a conexão de banco é liberada antes do relay. Resposta:

```json
{"product": "secretaria", "payload": {"applied": true}, "at": "2026-10-04T12:00:00Z"}
```

O cliente envia no máximo um batimento a cada aproximadamente 3 s, apenas enquanto digita e
se `accepts_typing` for verdadeiro. Batimento é idempotente; não há limitador próprio.

Hoje secretarIA recebe `POST /internal/brain-message/typing`, autenticado por
`X-Internal-Api-Key`, com corpo fechado `{"tenant_id": "<uuid>", "external_id": "<patient.id>"}`,
e responde `{"applied": bool}`. Só registra o paciente quando `handover_state == HUMAN_ACTIVE`.
Com automação conduzindo ou paciente inexistente, responde `applied: false` sem escrever Redis.
PreCheck não tem rota registrada: o brain-api responde `applied: false` sem qualquer rede.
O PreCheck preenche `typing`/`typing_by` na listagem (`GET /internal/brain-message/sessions/{ref}/messages`)
**derivando do histórico**, sem estado: `typing=true` e `typing_by="automation"` quando a última linha da
sessão é do paciente e tem menos de 90 s; a primeira linha do assistente apaga o indicador, e se o n8n nunca
responder ele some em 90 s. `accepts_typing` fica sempre `false` (ninguém humano conduz o PreCheck). Limite
aceito: a abertura (`/open`) não grava linha de paciente, então não há indicador nela.
Uma falha no upstream mantém o tratamento de erros do mesh (502/503), sem expor seu corpo.

Na secretarIA a chave é `brain_message:typing:<conversation_id>:<by>`, separada por conversa
 e por quem digita: automação 90 s, equipe/paciente 6 s. Redis ausente ou indisponível falha
aberto. O paciente vê `automation` antes de `staff`; o console vê `automation` antes de
`patient`, nunca `staff` (a própria equipe). O turno limpa a marca da automação no `finally`;
a equipe limpa sua marca ao enviar uma mensagem. Morte do worker é coberta pelo TTL.

Para integrar um produto novo:

1. Implementar os três campos na listagem, com os defaults acima e sem mostrar a própria digitação.
2. Implementar sua rota interna autenticada de batimento com corpo fechado, escopo de tenant/paciente
   e resposta `{"applied": bool}`; registrar o paciente somente quando um humano conduz.
3. Adicionar o caminho em `services/message_switchboard.py::TYPING_PRODUCTS`. O cliente do Portal
   mantém o mesmo contrato, sem condição específica de produto.

Estado local e provas: `docs/CHECKPOINT_digitando_backend.md`. Ordem de deploy autorizado:
`secretaria_api` + `secretaria-worker` → brain-api. Sem migração.
# Visita fundida na conta (TASK-034, redesenhada na TASK-107)

Quando o e-mail provado já tinha identidade na clínica (`message_pending_sessions.superseded_by`
preenchido e diferente do handle da visita), a conversa da visita precisa ser juntada à da conta.
Se a clínica não tinha identidade para o e-mail, a visita vira a conta no lugar (mesmo `patient_ref`)
e não há nada a juntar.

1. **O pedido sai na verificação, não só no `complete`.** Na primeira verificação bem-sucedida
   (`POST /internal/brain-message/pending-otp/verify`; o retorno idempotente de visita já
   verificada não repete), o brain-api chama em background
   `POST {secretarIA}/internal/brain-message/visits/merge` com `tenant_id`, `visit_external_id`,
   `into_external_id` e **`"browser_completed": false` explícito** (pedido antecipado: o navegador
   ainda não trocou). Assim a junção não depende de o navegador continuar aberto.
2. **A secretarIA junta quando a visita está quieta** (sem Pix nem pergunta em andamento) e o
   Portal continua como visita até lá. `POST /patient-access/pending/complete` repete o pedido com o
   corpo **LEGADO, exatamente o de antes da TASK-107 (sem a chave `browser_completed`)**: é o que
   o brain-api antigo sempre mandou depois do `complete`, e a secretarIA nova lê a AUSÊNCIA da chave
   como "o navegador já trocou". (O contrário, `true` explícito no complete, quebraria a convivência
   de versões durante o deploy: H-08.) Uma secretarIA antiga recusa o corpo antecipado com 422 e
   nada acontece, que é a degradação desejada. O corpo de resposta do `complete` não mudou:
   `clinics` traz todas as clínicas da conta, cada uma com `access_token`, `tenant_id`,
   `patient_ref`, `expires_in`; o nível de cima é a clínica do `complete`.
3. **`GET /patient-access/pending/status` ganha `merge`** (campo aditivo; `state` não muda e não
   ganha valores): `"waiting" | "merging" | "merged" | null`. Só é calculado com `state == "verified"`
   e `superseded_by` diferente do handle; nos demais casos é `null` e não há chamada à secretarIA.
   Cada consulta é síncrona: `POST {secretarIA}/internal/brain-message/visits/merge-state` com o
   mesmo cabeçalho de chave interna e corpo `{tenant_id, visit_external_id, into_external_id}`,
   uma tentativa, timeout `SECRETARIA_MERGE_STATE_TIMEOUT_SECONDS` (3 s), resposta esperada
   `200 {"state": "none" | "waiting" | "merging" | "merged"}`. Mapeamento: `waiting`/`merging`/
   `merged` passam; `none` ou valor desconhecido, config ausente e 404/405/422 (secretarIA antiga,
   sem a rota) viram `null` (o Portal completa como antes); erro de rede, timeout, 5xx e qualquer
   outro status viram `"waiting"` (não decide nada; o próximo poll pergunta de novo).
4. **Nenhum pedido se perde em silêncio (M-08, H-12, M-15).** Os dois pedidos (o antecipado, da
   verificação, e o legado, do `complete`) são tentados até 3 vezes na tarefa de fundo (na hora,
   +2 s, +8 s) em erro de rede, timeout, 5xx ou qualquer resposta diferente de 202; 404/405/422
   (secretarIA antiga) e configuração ausente não são repetidos. Falhas não quebram a resposta.
   **O aceite fica registrado** em `message_pending_sessions` (migração aditiva
   `0041_pending_merge_acks`): `merge_early_acked_at` (202 do pedido antecipado),
   `merge_switched_acked_at` (202 do pedido do `complete`) e `completed_at` (o `POST /pending/complete`
   que transformou a visita em login; carimbado no mesmo UPDATE que revoga a visita). A rota pública
   legada `/pending/verify-otp` usa a mesma troca mas NÃO carimba `completed_at` (nem pede junção, como
   antes da TASK-107): `complete_pending_identity(..., owes_merge_request=)` não tem default. `revoked_at`
   sozinho não diz "trocada": o logout de uma visita verificada e não trocada também o preenche.
   A rotina horária de manutenção do processo da API (`services/portal/patient_access.py::
   otp_expiry_loop`, sempre ligada) chama `services/portal/visit_merge_reconcile.py::
   reconcile_merge_requests`: entre as visitas verificadas nas últimas 48 h, com `superseded_by`
   diferente do handle, reenvia (a) o pedido ANTECIPADO das ainda não trocadas (`revoked_at`
   nulo), não expiradas, verificadas há mais de 5 min e sem `merge_early_acked_at`; e (b) o corpo
   LEGADO das já trocadas (`completed_at` preenchido, há mais de 5 min) sem
   `merge_switched_acked_at`, mesmo expiradas. Visita aceita sai da seleção. Cada rodada dá UMA tentativa a cada
   candidata e percorre TODAS as elegíveis, mais antigas primeiro, em páginas de 50 (teto de 500 por
   rodada), sem parar nas primeiras falhas: poucas visitas que falham sempre não seguram as outras
   (M-21). Só para com 10 falhas SEGUIDAS ou configuração ausente (404/405/422 não contam como falha,
   mas ficam sem aceite). O pedido é idempotente na secretarIA (uma linha por clínica e
   visita). Não depende de `VISIT_RETENTION_ENABLED`.
5. Nenhum identificador nem e-mail vai para o log desta perna (só clínica, tentativa, contagens).

Estado, validação e ordem de deploy em `secretarIA/docs/CHECKPOINT_portal_visita_fundida.md`.
Ordem de deploy da TASK-107: secretarIA (rota `merge-state` + fila) antes do brain-api; o brain-api
novo contra uma secretarIA antiga degrada para `merge: null`.

# Retenção de visitas vazias (TASK-042)

Uma visita que só abriu o link (sem e-mail digitado, sem código, sem verificação, já expirada)
é apagada depois de `VISIT_RETENTION_HOURS` (24 h) pelo job `services/portal/visit_retention.py`.
Antes de apagar o próprio lado, o brain-api chama, de forma **síncrona**:

`POST {secretarIA}/internal/brain-message/visits/discard` — `X-Internal-Api-Key`, corpo fechado
(`extra="forbid"`) `{"tenant_id": UUID, "external_id": str(1..64)}`.

| Resposta | Significado | O que o brain-api faz |
|---|---|---|
| `200 {"status":"discarded"}` | a secretarIA apagou a ficha, a conversa e as mensagens do bot | apaga a visita e a identidade |
| `200 {"status":"absent"}` | a secretarIA não tem a visita | 1ª pergunta: mantém e marca `retention_kept_at`; visita já perguntada numa rodada anterior (`retention_discard_requested_at`): apaga — a secretarIA já fez a parte dela |
| `409 {"detail":"visit_not_empty"}` | o paciente escreveu, marcou ou segura um horário | mantém e marca `retention_kept_at` |
| outro (inclui 404 durante o rollout) | falha | não apaga nada; tenta na próxima rodada |

Visita com e-mail digitado nunca entra na lista (decisão do dono). Visita em que o paciente mandou qualquer coisa (texto, toque ou arquivo, para qualquer produto) nunca entra: o relay grava `message_patients.patient_wrote_at`; a saudação automática do PreCheck não grava. Em clínica com PreCheck, visitas anteriores à marca (`activity_tracked = false`) ficam. Desligado por padrão
(`VISIT_RETENTION_ENABLED`), com `VISIT_RETENTION_DRY_RUN` ligado para a primeira rodada. Ordem de
deploy: migrações `0027` e `0028` → `secretaria_api` (rota nova) → brain-api. Estado e provas em
`docs/CHECKPOINT_retencao_visitas_portal.md`.

## Regras de pagamento dos convênios (TASK-053, 2026-10-12; implementado na TASK-067 sessão 02, local)

`GET /patient-access/insurance-overview` — token da clínica OU de visita (`get_thread_patient`). A clínica é a da
sessão; nenhum parâmetro a nomeia (um `?tenant_id=` é ignorado). Exige a Secretaria contratada no canal
(`403` senão, sem nenhuma chamada à secretarIA). Resposta `RelayOut{product: "secretaria", payload, at}`; `payload`
vem da secretarIA (`GET /internal/brain-message/insurance-overview?tenant_id=`), repassado sem mudança:
`{deposit: {enabled, percent|null}, plans: [{name, payment_text, clinic_note|null, deposit: charged|not_charged|varies}]}`.
Nunca leva id, profissional, nota interna do catálogo nem dado de paciente. Somente leitura. Erros do upstream viram
`502`/`503` genéricos (corpo do upstream nunca repassado). O Portal abre isto a partir da lista de convênios do chat
(Brain-Message-Frontend, TASK-053 Task 12c — tela ainda NÃO feita). Ordem de deploy: secretarIA (API) → brain-api → front;
um brain-api publicado antes da secretarIA responde `502` genérico nessa rota, nada mais quebra.

## Conta do paciente e histórico de consultas (TASK-113, 2026-12-05; local, sem deploy)

Contrato congelado em `tasks/TASK-113/CONTRACT.md` (raiz de BRAIN), seção B. Sem migração. Código em
`api/portal/patient_access.py` (seção "The account card" + `get_consultation_history`), serviço em
`services/portal/patient_access.py` (`set_account_name`, `issue_email_change_otp`, `verify_email_change_otp`,
`change_account_email`, `EmailInUse`), repasses em `services/message_switchboard.py` (`update_patient`,
`consultation_history`). Testes: `tests/test_patient_account_card.py`.

- **B1** `GET /patient-access/account` (token da CONTA) → `{email, name|null}`; `name` = `account_display_name`.
- **B2** `PATCH /patient-access/account/name` `{name}` → `{email, name}`. Trim + espaços colapsados, 1–120, sem
  caractere de controle (`422`). Grava `name`/`name_updated_at` em TODA `MessagePatient` da conta (canal ligado ou
  não). Conta sem nenhuma clínica → `409 account_without_clinic` (não há onde guardar o nome sem migração).
- **B3** `POST /patient-access/account/email/request-code` `{email}` → `200 {detail}` genérico sempre. Código no
  NOVO endereço, escopo `email-change:<account_id>` (dentro do HMAC: nunca vale como login, e um código de login
  nunca vale aqui); mesmo orçamento durável por caixa de entrada do login; e-mail enviado depois da resposta
  (template `patient_email_change_code`). Mesmo endereço → `422 email_unchanged`. `429` pelos baldes por IP
  (`_ip_limiter`) e por conta (`_link_limiter`, chave `email-change:<account_id>`).
- **B4** `PATCH /patient-access/account/email` `{email, code}` → `{email, name, switched_account}`
  (`PatientEmailChangeOut`). Ordem: `422 email_unchanged` → `429` (`_verify_limiter`) → código
  (`400 "Código inválido ou expirado"`, gasta a tentativa) → **endereço de OUTRA CONTA** (decisão do dono,
  2026-12-06): nada muda em nenhuma conta; abre-se um login DAQUELA conta neste navegador (cookie
  `__Host-patient_session` trocado, `_switch_to_account`) e a resposta traz o perfil dela com
  `switched_account: true` — o Portal avisa e recarrega pelo `/refresh`; o login atual não é revogado (os tokens
  curtos expiram sozinhos; o cookie dele já foi substituído) → `409 email_in_use` só quando alguma clínica da
  conta já tem outra identidade SEM conta com esse endereço (nada muda) → conta + todas as identidades numa
  transação (corrida na chave única também vira `409`). Sessões continuam válidas (são por `account_id`).
- Depois do commit de B2/B4, `PATCH {SECRETARIA}/internal/brain-message/patient` (A1) para cada clínica da conta
  com a Secretaria no canal, em tarefa de fundo: falha só é logada (clínica + status, sem nome/e-mail) e não
  desfaz nada.
- **B5** `GET /patient-access/consultation-history` — token da CLÍNICA apenas (`get_current_patient`; token de
  conta ou de visita → `401`). Clínica e `patient_ref` são os do token. `403 product_unavailable` sem Secretaria
  no canal; `502`/`503` genéricos. `RelayOut{product: "secretaria", payload: <A2>, at}`.

Ordem de deploy: secretarIA (API, rotas A1/A2) → brain-api → Portal. Um brain-api publicado antes da secretarIA
responde `502` em B5 e só loga a falha dos repasses de B2/B4.
