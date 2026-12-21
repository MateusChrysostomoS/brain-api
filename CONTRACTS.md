# brain-api — API & Data Contracts (Phase 1)

The [security checkpoint](docs/CHECKPOINT_auditoria_seguranca_20261127.md) records the TASK-100 rollout and the controls spanning multiple services.

## Additive contract: tenant patient cleanup (TASK-029, integrated into local main)

Admin JWT (`require_role("admin")`) gates `GET /admin/tenants/{tenant_id}/patient-cleanup/preview` and `POST /admin/tenants/{tenant_id}/patient-cleanup`. POST body requires strict boolean `confirm=true` and exact `clinic_name`. Response contains `tenant_id`, `clinic_name`, aggregate `status` (`ready/blocked/completed/partial`), `products` with per-product `status/counts/blockers/warnings`, and global `warnings`. No patient content is returned. Brain calls SecretarIA via `X-Internal-Api-Key` and Precheck via `X-Internal-Token`, using existing configuration. A partial operation is retryable; no distributed rollback. Scope, prerequisites and Swagger workflow: [checkpoint](docs/CHECKPOINT_tenant_patient_cleanup.md). Not deployed.

> **Status:** authoritative. Phase 2 (backend) and Phase 3 (frontend) build against
> THIS document. If an implementation detail disagrees with this file, this file wins
> until it is amended here first.

`brain-api` is the **identity authority + BFF** for the Brain platform. It owns
`users`, `tenants`, `entitlements`, and `demo_requests` inside its own **`brain`
database** in the shared Postgres service. It faces the browser (the unified portal in
`brain-frontend`). In Phase 1, `secretaria` and `precheck` were internal-only and not
called from here. **The RBAC round (§11–§12) extends this:** brain-api now exposes
role-gated `/admin/*` and `/doctor/*` portals and acts as a **read proxy into PreCheck**
(forwarding the caller's brain JWT). It also calls **`secretaria`** two ways: the admin
connection (`X-Admin-Token`, §11.2) and the **doctor appointments/patients data path**
(`X-Internal-Api-Key`, §12.1). No browser ever calls `precheck`/`secretaria` directly.

Stack (mirrors `secretarIA`): Python 3.12, FastAPI, async SQLAlchemy 2.0 (asyncpg),
Alembic (async env), pydantic v2 / pydantic-settings, structlog, uv + hatchling.
Auth adds **python-jose** (JWT, HS256) and **passlib[bcrypt]** (passwords) per the
`auth-jwt-multitenant` skill. No Redis/arq — there is no off-request async work in this
task.

---

## 0. Cross-service boundaries & decisions (read first)

1. **brain-api is its own identity authority.** Its JWT follows `auth-jwt-multitenant`:
   HS256, signed with `SECRET_KEY`, claims `sub` / `tenant_id` / `role` / `iat` / `exp`.
   `sub` is the brain **user UUID** (string). Passwords are bcrypt.

2. **SSO into PreCheck is IMPLEMENTED (this task; full contract in §10).** PreCheck mints
   its own minimal token (`precheck_token`, claims `sub`=*integer* user id + `exp`, its
   own `users` table), so a brain-api JWT (UUID `sub`) is **not** a drop-in `precheck_token`.
   The bridge does **not** reuse the brain JWT — `POST /sso/precheck/token` MINTS a second,
   PreCheck-shaped token (`sub` = the **integer** PreCheck user id, `exp`, HS256, signed
   with the **same** `SECRET_KEY`) for a brain user that (a) belongs to a tenant entitled to
   PreCheck and (b) has a row in the new `precheck_account_links` table mapping their brain
   UUID → PreCheck integer id. PreCheck validates it with its existing auth **unchanged** —
   no PreCheck code change; the only requirement is the shared-secret invariant (§10.5). The
   portal's `/dashboard` is the ported PreCheck app served **same-origin** inside
   `brain-frontend`, so the minted token is written straight to `localStorage["precheck_token"]`
   and the dashboard picks it up — no second login.

3. **Product-access lives in `GET /entitlements`, NOT in the JWT and NOT in
   `/auth/me`.** Per `auth-jwt-multitenant` (no entitlements in the token) and
   `stripe-billing-entitlements` (entitlement resolved server-side at request time).
   `/auth/me` is **identity only**. The frontend calls `/entitlements` after login to
   decide which products to show/link. This matches the existing frontend
   `getEntitlements()` call site.

4. **`POST /demo-requests` is isolated lead capture.** It does NOT create a tenant, does
   NOT touch entitlements, does NOT call Stripe, and triggers NO async work. It is
   separate from PreCheck's pre-existing `/leads/demo-request` funnel.

---

## 1. HTTP conventions

- **Base URL (frontend):** `process.env.NEXT_PUBLIC_MANAGE_API_BASE_URL`. No hardcoded
  domain anywhere. Empty in dev.
- **Content type:** `application/json` for request and response bodies.
- **Auth header:** `Authorization: Bearer <jwt>` on protected endpoints.
- **Error envelope:** FastAPI default — `{"detail": "<message>"}` (string) or, for
  422 validation errors, `{"detail": [ {loc, msg, type}, ... ]}`. The frontend already
  reads `body.detail` (string) and falls back to `res.statusText`.
- **CORS:** brain-api allows the portal origin(s) via `CORS_ALLOW_ORIGINS`
  (comma-separated), `allow_credentials=True`, methods/headers `*`.
- **Timestamps:** ISO-8601 UTC strings (`...Z`) in responses.
- **IDs:** UUID v4 as canonical string form.

---

## 2. Authentication

### 2.1 `POST /auth/token` — login (public)

Exchange email + password for a brain-api access token.

**Request body**
```json
{ "email": "dra.demo@clinica.com.br", "password": "••••••••" }
```
| field | type | rules |
|---|---|---|
| `email` | string | required, valid email, ≤ 320 chars, compared case-insensitively |
| `password` | string | required, 1–72 chars (bcrypt truncates at 72 bytes → reject longer with 422) |

**Response `200`** (plus the `__Host-refresh_token` cookie, §2.1c)
```json
{ "access_token": "<jwt>", "token_type": "bearer", "refresh_token": "<opaque>",
  "expires_in": 1800, "name": "Dra. Demo", "email": "dra.demo@clinica.com.br",
  "professional_id": "…uuid|null" }
```
> `access_token`/`token_type` intentionally identical to PreCheck's `TokenResponse`
> and the frontend's existing `LoginResponse` type, so the client stores
> `data.access_token` unchanged. `refresh_token` (opaque, high-entropy — the revocable
> long-lived session leg) and `expires_in` (access lifetime, seconds) are **additive**
> auth-hardening fields; consumers that ignore them keep working (30-min sessions).
> `name`/`professional_id` are additive identity fields (§16). `email` is additive too
> (2026-08-31) and now load-bearing: a portal that resumes its session from the cookie
> never saw a login form, so it has no submitted address to fall back on, and the access
> token deliberately carries no email claim.

**Status codes**
- `200` success
- `401` `{"detail": "Credenciais inválidas"}` — unknown email OR bad password
  (do **not** distinguish the two; same message, constant-time-ish path)
- `422` validation error (malformed email, password > 72 bytes)
- `429` rate limited. The per-IP budget (`AUTH_RATE_LIMIT_PER_MIN`, 10/min) is shared
  with `/auth/refresh`. Password attempts also spend the shared per-address budget (§5).

**JWT claims** (HS256, `SECRET_KEY`, pinned `algorithms=["HS256"]`)
| claim | value |
|---|---|
| `sub` | brain user id, UUID **string** |
| `tenant_id` | tenant UUID **string**, or `null` for a platform `admin` |
| `role` | `"admin"` \| `"doctor"` \| `"manager"` (role-taxonomy round; **legacy** `"tenant_owner"` \| `"tenant_staff"` still validates on an already-issued pre-taxonomy token through its ~30min TTL, §12) |
| `is_owner` | bool, role-taxonomy round. The clinic OWNER. **Always present** (default `false`), unlike `professional_id` — a legacy token simply has no claim, which parses as `false`, never a `401` |
| `is_manager` | bool, role-taxonomy round. "Also a manager" — no gate of its own yet. Same always-present convention as `is_owner` |
| `iat` | issued-at (UTC) |
| `exp` | `iat + ACCESS_TOKEN_EXPIRE_MINUTES` (default **30**) |

No entitlements, no secrets, no plan flags in the token (skill rule). Verification
also accepts `SECRET_KEY_PREVIOUS` during a rotation window (mint always uses the
current key — `docs/key-rotation.md`). A token carrying a `scope` claim (e.g. the
secretarIA hub token, §12.2) is **rejected** by every user-facing dependency — scoped
service tokens are not user sessions.

---

### 2.1a `POST /auth/refresh` — rotate the session (public, rate-limited)

Presents a refresh token from **either** the `__Host-refresh_token` cookie (§2.1c, the
normal path) **or** `{"refresh_token": "<opaque>"}` in the body (the compatibility leg)
→ `200` with a **new** `TokenResponse` pair (same shape as §2.1). Rotate-on-use: the
presented token is revoked and exactly one successor is issued. Refresh tokens are stored
**hashed** (sha256) in `refresh_tokens` (§6.3a) — a DB read never yields a usable
credential.

**The cookie wins when both are sent.** A client presenting both is one caught
mid-deploy, and the cookie holds the leg the server rotated last.

- `403 missing_client_header` when the **cookie** is the credential and
  `X-Brain-Client: web` is absent (§2.1c). The check fires **before** rotation, so a
  forged request cannot burn the victim's token, and it does **not** clear the cookie.
- `401` no token presented at all, or unknown / expired / revoked, or the user no longer
  exists. When the **cookie** was the failing leg the response also **expires it**
  (`Max-Age=0`), so a dead cookie cannot make every future boot start with a doomed
  refresh. A failing **body** leg leaves the cookie untouched.
- **Reuse detection:** presenting an already-rotated (revoked) token revokes the
  user's ENTIRE active refresh family and returns `401` — a stolen rotated token
  cannot be replayed, and the legitimate client simply logs in again.
- `429` shared per-IP budget with `/auth/token`.

### 2.1b `POST /auth/logout` — revoke a refresh token (public)

Cookie and/or body (`{"refresh_token": "<opaque>"}`) → always `204` (no token-existence
oracle), **and always expires the cookie**. Revokes BOTH legs when both are presented, so
a client mid-migration cannot leave one alive. Ends the revocable leg; the short-lived
access token simply expires. A plan cancellation or admin action can likewise revoke rows
server-side.

**No `X-Brain-Client` check here, unlike §2.1a — deliberately.** The worst a forged logout
achieves is signing the user out; requiring the header would buy that back with a strictly
worse failure, since a logout refused with `403` leaves the cookie in place after the
portal has already dropped its in-memory session, and the next reload silently signs the
user back in. A route whose failure mode is "still logged in" must not be able to fail.

### 2.1c The `__Host-refresh_token` cookie + `X-Brain-Client` (added 2026-08-31)

Every route that mints a session pair — §2.1 login, §2.1a refresh, §2.3/§16.3 the two
token exchanges, and §15 cold-signup registration — also writes the refresh token to:

```
Set-Cookie: __Host-refresh_token=<opaque>; Max-Age=1209600; Path=/; Secure; HttpOnly; SameSite=Lax
```

`POST /admin/impersonate/token` ("Modo médico", §11.4) is the one session-ish route that
**never** touches it: that token has no refresh leg, and writing (or leaving) a cookie
there would silently change who the browser is.

**Why, and why each attribute.** The portals used to keep BOTH legs in `sessionStorage`,
where any script on the page can read them — one XSS handed an attacker a 14-day
revocable-but-unrevoked credential. `HttpOnly` closes that. `SameSite=Lax` (never `None`)
is possible because each frontend now reverse-proxies brain-api under its OWN origin at
`/api/*`, so the browser sees a first-party cookie — which also keeps Safari/Firefox
tracking prevention from silently evicting it mid-session. The `__Host-` prefix pins the
cookie to exactly one host (no `Domain`, `Path=/`, `Secure` enforced by the browser),
which matters because every service here sits under a **shared** `*.easypanel.host`
parent that a neighbour could otherwise write cookies for. `Path` cannot be narrowed:
`__Host-` mandates `/`, which also makes brain-api independent of where the frontend
mounted the proxy.

`X-Brain-Client: web` is the CSRF guard on the one route where the cookie is the
credential. It is load-bearing rather than belt-and-braces: `SameSite` compares
*registrable domains*, and whether `easypanel.host` is a public suffix is not something
this service can assume — if it is not, a neighbour under that parent counts as same-site.
A cross-site `<form>` cannot set a request header at all, and a cross-site `fetch()` that
tries triggers a CORS preflight this service answers only for `CORS_ALLOW_ORIGINS`.

**Not required anywhere else**, and must not be: every other authenticated route reads a
bearer `Authorization` header, which a cross-site request cannot forge either — demanding
it there would break the mesh's service-to-service callers, Stripe's webhook and any
not-yet-migrated frontend, for no gain.

`REFRESH_COOKIE_PERSISTENT=false` switches the cookie to a **session** cookie (no
`Max-Age`), which dies with the browser — the right setting for a clinic whose reception
desk is a shared machine. The server-side token keeps its own TTL and revocability either
way.

**The body leg stays for now.** `refresh_token` in the §2.1 response and in the §2.1a /
§2.1b request bodies is unchanged, so a client that has not migrated keeps working. It is
removable only once BOTH portals are confirmed migrated and stable in production.

---

### 2.2 `GET /auth/me` — current identity (protected)

Returns the authenticated user + tenant **identity only**. No credentials, no secrets,
no entitlements (`tenant-secrets-encryption` never-leak rule; whitelisted `*Out` schema).

**Auth:** `Authorization: Bearer <jwt>` required.

**Response `200`**
```json
{
  "user": {
    "id": "8f1c…uuid",
    "email": "dra.demo@clinica.com.br",
    "name": "Dra. Demo",
    "role": "doctor"
  },
  "tenant": {
    "id": "2b9a…uuid",
    "clinic_name": "Consultório Dr. Aurélio Lima"
  }
}
```
- `tenant` is `null` when the principal is a platform `admin` (no `tenant_id`).
- **Never** includes `password_hash`, any `*_encrypted` column, or product/plan flags.

**Status codes:** `200`; `401` missing/invalid/expired token.

---

### 2.6 `POST /auth/password-reset/*` — forgotten-password recovery (public, rate-limited)

TASK-057 local: após adoção segura, recuperação acompanha a conta pessoal sem restaurar vínculos. Sessão pessoal/seleção/convites, campos operacionais aditivos e matriz de rollout: [STAFF_ACCOUNT_CONTRACT.md](docs/STAFF_ACCOUNT_CONTRACT.md). Não publicado; contrato legado abaixo continua durante expansão.

The **unauthenticated** recovery path for clinic staff, as opposed to `/auth/set-password`
(§15.1), which requires a live session. Three steps, all sharing the per-IP auth bucket with
§2.1/§2.1a. **Since TASK-056 (2026-10-13) the person proves the mailbox with a 6-digit
e-mailed code; the emailed link of 2026-08-14 no longer exists.**

| Method | Path | Body | Response |
|---|---|---|---|
| `POST` | `/auth/password-reset/request` | `{email}` | `200 {"detail": "Se houver uma conta com esse e-mail, enviamos um código para ele."}` — **always the same body**, registered or not (§2.6.1). `429` per IP or per address. `422` malformed address |
| `POST` | `/auth/password-reset/verify-code` | `{email, code}` (`code` = exactly 6 ASCII digits) | `200 {"reset_token": str}`; `400 {"detail": "Código inválido ou expirado"}` for unknown e-mail **and** wrong/expired/exhausted code alike; `422` malformed; `429` |
| `POST` | `/auth/password-reset/confirm` | `{token, new_password}` | `200 {detail}`; `400 "Token inválido ou expirado"`; `422` password policy; `429` |

`POST /auth/password-reset/verify` (the link pre-flight) was **removed** in TASK-056. All
three answers above carry `Cache-Control: no-store`.

**Code rules.**

| Rule | Value |
|---|---|
| Code | 6 digits, `secrets.randbelow`, leading zeros kept |
| Code lifetime | `PASSWORD_RESET_CODE_EXPIRE_MINUTES` = 10 |
| Wrong attempts per code | `PASSWORD_RESET_CODE_MAX_ATTEMPTS` = 5, spent by a conditional UPDATE before comparing (race-safe); then the code is dead |
| Codes per user per hour | `PASSWORD_RESET_CODE_MAX_PER_HOUR` = 5, persisted (survives restarts); above it no e-mail, same answer |
| Requests per address | `PASSWORD_RESET_EMAIL_RATE_LIMIT_PER_MIN` = 3 (in-process), on top of the per-IP bucket |
| Re-issue | overwrites the previous code and zeroes the attempts — one live code per user |
| Revoked access (`access_revoked_at`) | no code, same answer |
| Storage | `staff_password_reset_codes` (§6.2a): HMAC-SHA256 keyed by `SECRET_KEY`, never the code |
| Reset token | minted only by a correct code: `secrets.token_urlsafe(32)` stored as sha256 in `users.reset_token_hash`, `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` = 15, single use |

Ceiling for a guesser: 5 codes/hour × 5 attempts = 25 guesses per hour against 10⁶ values.

**E-mail.** Template `password_reset_code` (`{name, code, ttl_minutes}`) sent by brain-api's
own SMTP (`services/mailer.py`, §7 `SMTP_*`), **after** the response (`BackgroundTasks`) so
SMTP latency does not mark the matching branch. Fail-soft: a failed send never changes the
answer.

**Password policy on confirm.** Identical to `SignupIntentCreate` / `SetPasswordIn` /
`AdminUserCreateIn`: 8-72 chars (bcrypt's ceiling), at least one letter **and** one digit.
A rejected password does **not** burn the token — the user can retry. Confirming bumps
`credential_version`, clears `requires_password_change`, burns pending invites and
**revokes every refresh token of the user**.

#### 2.6.1 Anti-enumeration

`/request` has exactly **one** return path, so status, body and headers are identical
whether or not the email belongs to an account. Known, accepted limitations:

- **Timing is not perfectly constant.** The matched branch does one DB write the
  unmatched one does not (the e-mail itself is already off the response path).
- **A malformed address returns `422`, not the generic `200`.** This is *not* a leak:
  `EmailStr` rejects on format alone, before the handler runs. A well-formed
  *unregistered* address still gets the same `200` as a real one.

`/verify-code` answers the same `400` for an unknown e-mail and for a wrong code; `/confirm`
the same `400` for unknown, expired and already-used tokens. Logs carry `user_id` only —
never the e-mail, the code or the token. (Pinned by `tests/test_password_reset.py`.)

---

## 3. Entitlements

### 3.1 `GET /entitlements` — resolved entitlement state (protected)

The single source of truth the portal calls to decide which products to show/link and
what plan/limits apply. **Resolved in-process from the local `entitlements` row** keyed
by the JWT's `tenant_id`. **Never** calls Stripe (`stripe-billing-entitlements`).

**Auth:** `Authorization: Bearer <jwt>` required; tenant resolved **server-side** from
the token's `tenant_id` (never from a client-supplied id).

**Response `200`**
```json
{
  "tenant_id": "2b9a…uuid",
  "clinic_name": "Consultório Dr. Aurélio Lima",
  "products": { "precheck": true, "secretaria": true },
  "channels": { "whatsapp": true, "brain_message": false },
  "plan": "complete_clinic_combo",
  "secretaria_tier": "basico",
  "status": "active",
  "addons": {
    "reactivation_pack": true, "verified_identity": true,
    "multi_professional": false, "multi_unit": false, "ehr": false,
    "pix_deposit": false, "analytics_bi": false, "analytics_bi_advanced": false,
    "human_backup_24_7": false
  },
  "limits": { "professionals": 1, "units": 1, "messages": 400, "reminders": 0, "hsm_proactive": 200 },
  "usage": {}
}
```
| field | type | notes |
|---|---|---|
| `tenant_id` | uuid string | from the token |
| `clinic_name` | string | from `tenants.clinic_name` |
| `products.precheck` | bool | `entitlements.precheck_enabled` |
| `products.secretaria` | bool | `entitlements.secretaria_enabled` |
| `channels.whatsapp` | bool | `tenants.whatsapp_enabled` |
| `channels.brain_message` | bool | `tenants.brain_message_enabled` |
| `plan` | string | a **catalog plan id** (§3.2); legacy rows may still carry an alias (e.g. `"brain-completo"`) |
| `secretaria_tier` | string \| null | derived from the plan via the catalog: `basico` \| null |
| `addons` | object | the **full formalized keyset** (§3.2): every add-on id → bool. Normalized through the catalog, so pre-catalog rows still read complete |
| `limits` | object | the **full formalized keyset** (§3.2): every limit key → int ≥ 0 |
| `status` | string | `active` \| `trialing` \| `past_due` \| `unpaid` \| `canceled` \| `inactive` (`unpaid` since TASK-093: Stripe gave up retrying a subscription that was paying; not live, gates closed) |
| `usage` | object | usage counters scaffold (metering round), e.g. `{}` or `{"messages": 0}` |
| `payment_state` | string | **TASK-093, additive.** `paid` \| `overdue` \| `canceled` \| `never_paid` (`services/payment_state.py`): `paid` = status active/trialing AND the clinic's product on — `products.secretaria` for a clinic with `secretaria_access`, `products.precheck` for one without (PreCheck only; TASK-093 follow-up, owner 2026-11-24); `overdue` = past_due/unpaid/incomplete/incomplete_expired; `canceled` = canceled; anything else = `never_paid`. Brain is the only authority. Consumers: missing field (older brain-api) → treat as `paid`; unknown value → generic "not in order" notice, never hide the portal |
| `can_manage_billing` | bool | **TASK-093, additive, per CALLER.** Same rule as `require_billing_manager`: a gestor (`manager`, or a `doctor` with `is_owner`/`is_manager`), never a `secretary`, and `false` inside a test clinic (its billing routes answer 403) |
| `secretaria_access` | bool | **TASK-093, additive.** The clinic HAS secretarIA — paid for it at least once — whatever its payment now (`services/secretaria_access.py`, the same rule as the hub token, §12). Only CHOSEN at signup and never paid = `false` (review H2, owner 2026-11-25). `false` (PreCheck only, or nothing) → the Portal shows only what the clinic has (anamneses); `payment_state=never_paid` → the Portal does not open at all ("no Brain product yet" + link to the plans); `true` + `payment_state` ≠ `paid` → doctor enters and configures, secretary silent |

> **TASK-093:** `payment_state`, `can_manage_billing` and `secretaria_access` exist ONLY on
> this route (`schemas/entitlement.py::EntitlementReadOut`); `EntitlementOut` embedded
> elsewhere (doctor profile, billing confirmations) is unchanged. Since the TASK-093 follow-up
> (owner, 2026-11-24) billing keeps Stripe `unpaid` as `status: "unpaid"` (reads `overdue`);
> `incomplete` (first payment never went through) is still written `inactive` (reads
> `never_paid`).

**Resolution rules**
- If no `entitlements` row exists for the tenant, return a **default**: `products` both
  `false`, `plan: "free"`, `status: "inactive"`, `addons`/`limits` full keysets all
  false/zero, `usage: {}`. (Never 404 for a valid tenant — the portal must always render
  a coherent state.)
- `channels` is read from the **`tenants`** row, not `entitlements` and not the catalog: a
  delivery channel is *how* the clinic talks to patients (operational, tenant-owned),
  while a plan is *what* it bought. It is therefore correct even in the default branch
  above — a tenant with no entitlement row can still be live on WhatsApp. Two independent
  booleans, not an exclusive enum (`0017_message_channels`): a clinic migrating off
  WhatsApp is legitimately on **both** at once. A missing `tenants` row degrades to both
  `false`, matching the `clinic_name: ""` rule.
- `addons`/`limits` are normalized through the catalog on read: catalog defaults for the
  row's plan, with whatever the row materialized layered on top. Product flags are the
  row's own columns (they can diverge from the plan via an explicit admin override).
- `admin` principals (no `tenant_id`): respond `409 {"detail": "No tenant in context"}`
  (the unified portal logs in as a tenant user; admin uses other tooling).

**Status codes:** `200`; `401` missing/invalid token; `409` token has no tenant.

> **Frontend mapping** (`lib/manage-api.ts` `getEntitlements()` → existing
> `Entitlements` type `{ precheck, secretaria, plan, clinicName }`):
> `precheck = products.precheck`, `secretaria = products.secretaria`,
> `plan = plan`, `clinicName = clinic_name`. The `/app` shell consumes those four
> fields unchanged — no dashboard rewrite. (`secretaria_tier` and the populated
> `addons`/`limits` are additive; existing consumers ignore them.)

### 3.2 Catalog — plans, tiers & add-ons (`services/catalog.py`)

The **single source of truth** for everything commercial: plan/add-on ids, which
products each plan enables, the `addons`/`limits` keys it sets, and the (placeholder)
Stripe price ids. Nothing else hardcodes a plan flag or price. Admin PATCH (§11)
materializes entitlement rows FROM the catalog today; the Stripe webhook recompute
(billing round) will reuse the same `compute_entitlement_state` helper.

**Plans** (`plan` column values; every plan is currently assignable — the reserved-slot
concept, `available=false`, was retired 2026-07-22 along with the tier ladder below):

| plan id | products | secretarIA tier | implied add-ons | notes |
|---|---|---|---|---|
| `free` | — | — | — | default / no subscription |
| `precheck_start` | precheck | — | — | entry tier: **50** consultations/month (`LIMIT_PRECHECK_CONSULTATIONS`, from `PRECHECK_START_CONSULTATIONS_PER_MONTH`) |
| `precheck_basic` | precheck | — | — | **100**/month (`PRECHECK_BASIC_CONSULTATIONS_PER_MONTH`) |
| `precheck_advanced` | precheck | — | — | **300**/month (`PRECHECK_ADVANCED_CONSULTATIONS_PER_MONTH`) |
| `secretaria_basico` | secretaria | `basico` | — | "secretarIA Mensal": ONE flat monthly price + ONE metered price per appointment booked by the secretary (§13.3). Replaces the retired `secretaria_ferro`/`secretaria_bronze_1`/`secretaria_bronze_2` tier ladder (2026-07-22) and the fully-metered model that followed it (TASK-115) |
| `secretaria_anual` | secretaria | `basico` | — | "secretarIA Anual" (TASK-115): same capabilities and limits as the monthly plan, flat price billed YEARLY + the same per-appointment metered price billed monthly (`PlanDef.interval = "year"`) |
| `complete_clinic_combo` | precheck + secretaria | `basico` | `reactivation_pack`, `verified_identity` | "PreCheck + secretarIA": flat monthly price + the per-appointment metered price. Carries PreCheck's **Basic** quota (**100**/month; TASK-115, was Advanced). `discount_pct=15` is metadata; the real price lives in Stripe |

The three PreCheck rows are the **tier ladder** (`catalog.PRECHECK_TIER_PLAN_IDS`,
cheapest first) — the set `POST /billing/precheck/upgrade` accepts as a swap target
(§13.6). They differ ONLY in the monthly consultation quota; the combo is PreCheck-
enabled too but is deliberately NOT a tier (swapping into a PreCheck-only plan would
drop its secretarIA side). A subscription that carries a non-monthly item (the yearly
`secretaria_anual` flat price) answers `409 subscription_shape_unsupported` before any
Stripe write (TASK-115 review H1: the upgrade re-anchors the whole cycle).

Legacy aliases: `"precheck"` → `precheck_basic` (the 2026-08-01 split of one PreCheck
plan into tiers; a third, `precheck_start`, joined 2026-09-03),
`"brain-completo"` → `complete_clinic_combo`, `"secretaria_ferro"` →
`secretaria_basico` (old seeded rows still resolve to that plan; its PRICING is the
current one, §13.3; a PATCH write normalizes to the canonical id). `"secretaria_bronze_1"` is **not** aliased — its flat-fee shape was
retired outright (confirmed no live subscribers to preserve). Unknown/stale plan
strings resolve to *no* catalog plan → tier/implied-add-on gates **fail closed**.

**Add-on ids** (the formalized `entitlements.addons` keys — always all present, bool):
`reactivation_pack` (proactive reactivation of inactive patients via HSM templates
outside the 24h window — 24h/1h appointment reminders are now a CORE capability on
every plan, counted under the `reminders` limit key, §13.5, not part of this
add-on), `verified_identity` (Meta Verified for Business), `multi_professional`
(+1 professional per unit), `multi_unit` (+1 unit per unit), `ehr` (iClinic/Doctoralia/
Memed/Conexa), `pix_deposit` (**retired from sale 2026-10-28** — the sinal via Pix is a
core secretarIA capability gated only by the clinic's own payment settings, and
secretarIA no longer reads this flag; the key stays in the keyset, `catalog.AddonDef.
sellable=False` makes checkout drop it, the signup add-on PATCH refuse it with
`addon_not_available`, and `GET /public/checkout-config` report it `available: false`),
`analytics_bi` (BI summary), `analytics_bi_advanced` (fixed-price advanced BI
dashboard — a **distinct** key, NOT implied by `analytics_bi`; no limit grants, bills
as one flat line item), `human_backup_24_7`.

**Limit keys** (the formalized `entitlements.limits` keys — always all present, int ≥ 0):
`professionals`, `units`, `messages` (conversations/month), `hsm_proactive`
(reactivation HSM sends/month). Plan base limits + the **additive** grants of active
add-ons (per unit; Stripe item quantities scale them in the billing round), computed by
`compute_limits`. `reminders` (24h/1h HSM sends outside the WhatsApp 24h window) is
**metering-only** now (2026-07-22), same pattern as `billable_patients`/
`active_professionals` (§13.5): no plan or add-on grants it a base quota (stays `0`) —
it exists purely so `POST /internal/usage-events` accepts `feature: "reminders"` and the
Stripe meter-event forward has a validated key. `booked_appointments` (TASK-115) is
metering-only too (base `0` on every plan) and is the one usage the current secretarIA
prices bill (§13.7).

**The single gate — `services.entitlements.is_entitled(ent, key)`**: the one helper
every gate reuses (brain-api now; secretarIA's plugin registry consumes the same
semantics over `GET /entitlements`). Pure and in-process — no network, no Stripe.
`key` is an add-on id or a tier. Rules: `status` must be `active`/`trialing` (else
`false`, whatever was bought); an add-on passes if ON in `addons` **or** implied by the
plan (a combo is a plan that implies add-ons); a tier passes if the plan's tier ranks
`>=` the asked tier (only one tier, `basico`, exists since the 2026-07-22 ferro/
bronze_1/bronze_2 ladder retirement — the rank check stays in place for if/when a future
tier is ever added); an unknown key raises `ValueError` (programmer error — loud, never
silently deny/grant).

---

## 4. Agendar demo (lead capture)

### 4.1 `POST /demo-requests` — public demo request

Backs the "Agendar demo" form (`ContactForm`, Brain + secretarIA variants). Persists a
row to `demo_requests` and returns a confirmation payload. Public, unauthenticated.

**Request body**
```json
{
  "name": "Dr. Aurélio Lima",
  "email": "voce@clinica.com.br",
  "clinic": "Consultório Dr. Aurélio Lima",
  "profile": "clinica_privada",
  "product_interest": "ambos",
  "message": "Quero ver como agenda retornos."
}
```
| field | type | rules |
|---|---|---|
| `name` | string | required, 1–255, trimmed |
| `email` | string | required, valid email, ≤ 320 |
| `clinic` | string \| null | optional, ≤ 255 |
| `profile` | enum \| null | optional; one of `clinica_privada`, `medico_autonomo`, `secretaria_municipal`, `hospital`, `outro` |
| `product_interest` | enum \| null | optional; one of `precheck`, `secretaria`, `ambos` |
| `message` | string \| null | optional, ≤ 2000 |
| `source` | enum \| null | optional client hint; one of `brain`, `secretaria`, `precheck` (defaults to `brain`) |

> The existing `ContactForm` has a **single** radio group whose meaning depends on the
> variant. Frontend mapping (Phase 3): `brain` variant radio → `product_interest`
> (`PreCheck`→`precheck`, `secretarIA`→`secretaria`, `Os dois`→`ambos`); `secretaria`
> variant radio → `profile`. Whichever the form does not collect is sent `null`. Both
> enum fields are therefore **optional** server-side.

**Response `201`**
```json
{
  "id": "c1d2…uuid",
  "status": "new",
  "message": "Recebemos seu pedido! Nossa equipe entra em contato em até 1 dia útil."
}
```

**Status codes**
- `201` created
- `422` validation error (missing name/email, bad enum, oversized field)
- `429` rate limited (basic anti-spam; see §5)

**Persistence:** one row in `demo_requests` (status defaults to `new`). No tenant
creation, no entitlement writes, no Stripe, no async jobs.

### 4.2 `POST /public/launch-waitlist` — pre-launch waiting list (public)

Backs the pre-launch buy gate: while brain-frontend's `PRODUCT_LAUNCHED` flag
(`app/(site)/_lib/launch.ts`) is false, every pricing CTA opens an "Estamos quase lá"
modal instead of `/cadastro` or Stripe Checkout, and that modal posts here. Same isolated
shape as §4.1 (honeypot `website`, per-IP limiter, no tenant/entitlement/Stripe/async).

Body `{name, email, plan_hint?}` → `201 {id, message}`. **IDEMPOTENT per e-mail**
(lowercased; `waitlist_leads.email` is UNIQUE): a repeat submission refreshes `name` /
`plan_hint`, never `created_at`, and returns the SAME `id` with identical copy — the
response never reveals whether the address was already on the list.

`plan_hint` is a free-form sales hint (the clicked card's catalog ids joined by `,`),
deliberately NOT validated against `services/catalog.py`. See
`docs/CHECKPOINT_launch_waitlist.md`.

### 4.3 `POST /public/demo-visits` — who used the public demo (public, TASK-126)

Called by the Portal's `/demo`. Body `{visit_id, clinic_name, visitor_name?, stage?,
clicked_buy?}` (`extra=forbid`; names up to 80 characters; `visit_id` a random v4 UUID made by
the browser for one run; `stage ∈ {configuring, conversation, complete}`) → always an empty
`204`. Repeating a `visit_id` moves the SAME row forward: the stage never goes back,
`clicked_buy` never returns to false and the names stay as first typed. `422` invalid body,
`429` rate limited. **What the visitor configured in the demo is never sent nor stored.**
Honeypot `website` as in §4.1. Names are never logged. Table: §6.4b.

---

## 5. Anti-spam / rate limiting (basic)

- `POST /demo-requests`: lightweight per-client-IP limit (e.g. 5 / minute). Keep it
  trivial and in-process (no Redis dependency); on trip return `429`. Optional honeypot
  field (`website`) — if present & non-empty, silently accept-and-drop (`201`, no row).
- `POST /auth/token` + `POST /auth/refresh`: **implemented** — shared per-IP sliding
  window (`AUTH_RATE_LIMIT_PER_MIN`, default 10/min, `core/ratelimit.py`) to blunt
  credential stuffing / token brute force. `0` disables (hermetic tests).
- `POST /auth/token` and `POST /auth/account/login` share a database-backed budget
  of 10 password attempts per five minutes, keyed by the normalized address.
  Current-password checks in `POST /auth/set-password` spend the same budget.
- `POST /public/launch-waitlist` (§4.2): its OWN bucket
  (`WAITLIST_RATE_LIMIT_PER_MIN`, default 5/min) — deliberately NOT the `/public/*` signup
  bucket, so a pre-launch marketing form can never eat the budget the real checkout funnel
  depends on. One limiter instance per protected surface is the rule here.
- `POST /public/demo-visits` (§4.3): its OWN bucket (`DEMO_VISIT_RATE_LIMIT_PER_MIN`,
  default 12/min).

The in-process limits fail open. Password checks depend on a successfully persisted
attempt. Invitation budgets use the same database enforcement (§16.3).

---

## 6. Database tables (brain database)

All UUID PKs `default=uuid.uuid4`; `created_at`/`updated_at` are
`DateTime(timezone=True)` with `server_default=func.now()` (and `onupdate=func.now()`
for `updated_at`). Conventions exactly mirror `secretarIA` models.

### 6.1 `tenants` (non-sensitive identity/config)
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `clinic_name` | String(255) | not null |
| `created_at` | DateTime(tz) | server_default now() |
| `updated_at` | DateTime(tz) | server_default now(), onupdate now() |
| `onboarding_state` | String(40) | not null, server_default `'pending'`; enum + transitions in §16.1. Migration `0007` backfilled every pre-existing tenant to `'ativo'` |
| `blocker_reason` | String(40) | nullable; enum in §16.1 |
| `config_status` | String(40) | not null, server_default `'incompleta'`; enum in §16.1. Migration `0007` backfilled every pre-existing tenant to `'completa'` |
| `onboarding_anchor_at` | DateTime(tz) | nullable; retry-cadence anchor, set at provisioning (§16.1) |
| `next_retry_at` | DateTime(tz) | nullable; next retry-nudge due time, §16.1/§16.5 |
| `connected_at` | DateTime(tz) | nullable; set on a passing `POST /doctor/onboarding/attempts`, §16.2 |
| `activated_at` | DateTime(tz) | nullable; set when `onboarding_state` reaches `ativo`, §16.1 |
| `secretaria_provisioned_at` | DateTime(tz) | nullable; set once the secretaria provisioning bridge succeeds, §16.5 |
| `config_reminder_anchor_at` | DateTime(tz) | nullable; config-reminder cadence anchor, §16.5 |
| `last_config_reminder_at` | DateTime(tz) | nullable; updated by `POST /internal/onboarding/tenants/{id}/events`, §16.5 |
| `closing_email_sent_at` | DateTime(tz) | nullable; one-shot marker, §16.5 |
| `manual_review_flagged_at` | DateTime(tz) | nullable; one-shot marker, §16.5 |
| `retry_paused` / `config_reminder_paused` | Boolean | not null, server_default false; owner kill switches, `POST /doctor/onboarding/pause` (§16.2) |

> Per `tenant-secrets-encryption`, secrets would live in a separate
> `tenant_credentials` table — **not created in this task** (no tenant secrets are
> stored here). The never-leak discipline is still enforced via whitelisted `*Out`
> schemas + structlog redaction.

### 6.2 `users`
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `tenant_id` | UUID FK → `tenants.id` `ON DELETE CASCADE` | **nullable** (null for platform `admin`); indexed |
| `email` | String(320) | **unique**, indexed, not null (store lower-cased) |
| `name` | String(255) | not null |
| `password_hash` | String(255) | not null; **bcrypt** (never serialized/logged) |
| `role` | String(32) | not null; `admin` \| `doctor` \| `manager` \| `secretary` (role-taxonomy round; legacy `tenant_owner`/`tenant_staff` rows are backfilled to `doctor` by migration `0012_role_taxonomy`, §12). **Plain string — no native enum, no CHECK constraint**; validated purely at the application layer (`models/user.ROLES`, `api/deps.py`'s role tuples, `schemas/admin.AdminUserCreateIn`'s `Literal`). That is why adding `secretary` needed no DDL (`0013_secretary_role` is a documented no-op); a future round that adds a DB-level constraint must include every value here |
| `is_manager` | Boolean | not null, `server_default false`; role-taxonomy round — "also a manager", no gate of its own yet |
| `is_owner` | Boolean | not null, `server_default false`; role-taxonomy round — the clinic OWNER (`onboarding_sync.get_owner`, §16); exactly one per tenant in the steady state, not DB-enforced |
| `created_at` | DateTime(tz) | server_default now() |
| `updated_at` | DateTime(tz) | server_default now(), onupdate now() |
| `professional_id` | UUID | nullable, **no FK** — cross-service value reference to `secretaria.professionals.id` (same convention as `tenant_id`-style refs elsewhere, §0 of the onboarding contract). Carried into the JWT (§16.4). **Always NULL for a `secretary`** — the role is defined by not being bookable (§12) |
| `invite_token_hash` | String(64) | nullable, indexed; sha256 of a professional- or secretary-invite token, single-use (§16.3). Redemption gives the invited user scoped password setup proof. |
| `invite_token_expires_at` | DateTime(tz) | nullable; `INVITE_TOKEN_EXPIRE_HOURS` from mint, §16.3 |
| `reset_token_hash` | String(64) | nullable, indexed; sha256 of a password-reset token (`hash_refresh_token`), single-use, §2.6. Deliberately mirrors `invite_token_hash` above — same scheme, no separate table. Added by migration `0014_password_reset` |
| `reset_token_expires_at` | DateTime(tz) | nullable; `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` (default 15) from mint, §2.6. Minted only by a correct e-mailed code (TASK-056); one pending per user |
| `removed_at` | DateTime(tz) | nullable; TASK-124, migration `0050`. The person was removed from THIS clinic: the row stays as a tombstone (name, role, dates, `professional_id` unless detached) while `email` becomes `removed-<id>@example.com`, `account_id` NULL, `password_hash` `!removed`; every list, count and lookup of the clinic ignores it |
| `professional_hidden_at` | DateTime(tz) | nullable; TASK-124. Revoking this doctor's access ALSO switched an ACTIVE agenda record off in secretarIA; "Devolver acesso" switches it back on only when this is set (a record the clinic had turned off by choice stays off) |
| `professional_created_by_invite` | Boolean | nullable; TASK-124. The invitation CREATED the agenda record (secretarIA `created`); only such a record is switched off when the invitation is cancelled. NULL = a row written before the column (the safe "unconfigured invitee" rule applies) |

### 6.2a `staff_password_reset_codes` (e-mailed reset code — §2.6, migration `0030`)

| Column | Type | Notes |
|---|---|---|
| `user_id` | UUID | PK, FK `users.id` ON DELETE CASCADE — one live code per user |
| `code_hash` | String(64) | HMAC-SHA256 of the 6-digit code keyed by `SECRET_KEY`; the code itself exists only in the e-mail |
| `expires_at` | DateTime(tz) | issue + `PASSWORD_RESET_CODE_EXPIRE_MINUTES` (10) |
| `attempts` | Integer | wrong guesses against this code; at `PASSWORD_RESET_CODE_MAX_ATTEMPTS` (5) the code is dead |
| `window_started_at` | DateTime(tz) | start of the 1-hour issue window |
| `issued_in_window` | Integer | codes issued in the window; capped by `PASSWORD_RESET_CODE_MAX_PER_HOUR` (5) |

When the multi-clinic roadmap moves the password to a personal account, this table and `users.reset_token_*` move with it.

### 6.3 `entitlements` (one row per tenant)
Shape from `stripe-billing-entitlements`, extended with the explicit product flags the
task requires.
| column | type | notes |
|---|---|---|
| `tenant_id` | UUID | **PK**, FK → `tenants.id` `ON DELETE CASCADE` |
| `precheck_enabled` | Boolean | not null, server_default false |
| `secretaria_enabled` | Boolean | not null, server_default false |
| `plan` | String(32) | not null, server_default `'free'`; a catalog plan id (§3.2) |
| `status` | String(32) | not null, server_default `'inactive'` |
| `addons` | JSON | not null, server_default `'{}'`; materialized to the full add-on keyset (§3.2) by admin PATCH / future webhook recompute |
| `limits` | JSON | not null, server_default `'{}'`; materialized to the full limit keyset (§3.2) |
| `usage` | JSON | not null, server_default `'{}'` (metering round) |
| `period_start` | DateTime(tz) | nullable; start of the current billing period (`billing.subscription_period`: the subscription's own pair, else the item that renews first) |
| `period_end` | DateTime(tz) | nullable; end of that period |
| `trial_start` | DateTime(tz) | nullable; TASK-115 (`0046`), the subscription's trial window; `NULL` = none/unknown |
| `trial_end` | DateTime(tz) | nullable; TASK-115 (`0046`). An appointment inside `[trial_start, trial_end)` is never billed (§13.7) |
| `stripe_metered_prices` | JSON | nullable; TASK-115 (`0046`), feature keys whose metered price is on the live subscription (today `["booked_appointments"]` or `[]`); `NULL` = unknown/none, both mean "not billed". The three columns are written only from a subscription object (`billing._apply_period_trial_and_meters`) |
| `stripe_customer_id` | String(64) | nullable, indexed (scaffold; unused this task) |
| `stripe_subscription_id` | String(64) | nullable (scaffold) |
| `charge_hardened_at` | DateTime(tz) | nullable; set by `services.billing.harden_charge` once a still-trialing subscription's trial is ended early on reaching `ativo` (idempotent — skipped once set), §13.4/§16.1 |
| `cancel_scheduled_at` | DateTime(tz) | nullable; set by the `customer.subscription.trial_will_end` handler when it schedules a Stripe `cancel_at` for a tenant that never activated; cleared by `harden_charge` if the tenant activates afterward, §13.6 |
| `updated_at` | DateTime(tz) | server_default now(), onupdate now() |

### 6.3a `refresh_tokens` (revocable session leg — §2.1a)
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `user_id` | UUID FK → `users.id` `ON DELETE CASCADE` | indexed |
| `token_hash` | String(64) | **unique**, indexed; sha256 hex of the opaque token — the raw value is never stored |
| `expires_at` | DateTime(tz) | not null (`REFRESH_TOKEN_EXPIRE_DAYS`) |
| `revoked_at` | DateTime(tz) | nullable; revoked rows are KEPT for reuse detection |
| `created_at` | DateTime(tz) | server_default now() |

### 6.3b `processed_stripe_events` (webhook idempotency — §13.3)
| column | type | notes |
|---|---|---|
| `id` | String(255) | **PK** — the Stripe `event.id` (natural dedupe key) |
| `event_type` | String(64) | not null |
| `created_at` | DateTime(tz) | server_default now() |

> Inserted in the SAME transaction as the entitlement mutation, so a failed apply
> rolls the marker back and Stripe's redelivery legitimately reprocesses.

### 6.3d `usage_events` (internal usage-event ledger — metering leg, §12.2)
| column | type | notes |
|---|---|---|
| `id` | String(128) | **PK** — the CALLER's own idempotency key (e.g. `"reminder:24h:<appointment_id>"`), not a generated id |
| `tenant_id` | UUID FK → `tenants.id` `ON DELETE CASCADE` | not null, indexed |
| `feature` | String(32) | not null; a catalog `LIMIT_KEYS` id |
| `amount` | Integer | not null |
| `created_at` | DateTime(tz) | server_default now() |
| `occurred_at` | DateTime(tz) | nullable; when the usage happened (`booked_appointments`: the appointment start, UTC). Other features store whatever was sent and never read it |
| `stripe_status` | String(16) | nullable; `pending` \| `sent` \| `skipped`; `NULL` = not delivered by the pipeline of §13.7 |
| `stripe_attempts` | Integer | not null, server_default 0; counts every try, waits included |
| `stripe_next_attempt_at` | DateTime(tz) | nullable; when a `pending` row is due (also the lease) |
| `stripe_sent_at` | DateTime(tz) | nullable |
| `stripe_skip_reason` | String(32) | nullable; why a row is `skipped` (§13.7) |
| `stripe_send_started_at` | DateTime(tz) | nullable; start of the FIRST send whose outcome may be unknown (timeout, 5xx, lost commit). Cleared when that same attempt was definitely not recorded (4xx refusal, never sent). Older than 23 h = never resent (§13.7) |

Partial index `ix_usage_events_stripe_pending (stripe_status, stripe_next_attempt_at)
WHERE stripe_status = 'pending'`; the `stripe_*` columns and `occurred_at` come from migration
`0046_usage_meter_delivery`.

> Inserted in the SAME transaction as the `entitlements.usage[feature]` increment (one
> commit), so the marker and the counter can never drift apart. Stripe is called only
> AFTER that commit: the inline attempt of §13.7 (`booked_appointments`) or the best-effort
> forward of §13.5 (the legacy metered features).

### 6.4 `demo_requests` (isolated lead capture)
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `name` | String(255) | not null |
| `email` | String(320) | not null, indexed |
| `clinic` | String(255) | nullable |
| `profile` | String(40) | nullable (enum-validated at the schema layer) |
| `product_interest` | String(32) | nullable (enum-validated at the schema layer) |
| `message` | Text | nullable |
| `source` | String(32) | nullable, default `'brain'` |
| `status` | String(32) | not null, server_default `'new'`; `new` \| `contacted` \| `converted` \| `dismissed` |
| `created_at` | DateTime(tz) | server_default now(), indexed |

### 6.4a `waitlist_leads` (pre-launch buy gate — added in migration `0011`)
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `name` | String(255) | not null |
| `email` | String(320) | not null, **UNIQUE**, indexed (stored lowercased — this is what makes §4.2 idempotent) |
| `plan_hint` | String(255) | nullable; catalog ids joined by `,`, free-form (never enum-validated) |
| `created_at` | DateTime(tz) | server_default now(), indexed; means FIRST asked — never rewritten on a repeat submission |

No FKs: like `demo_requests`, this is isolated lead capture and references no
tenant/user/entitlement.

### 6.4b `demo_visits` (TASK-126 — added in migration `0051`)
| column | type | notes |
|---|---|---|
| `id` | UUID | PK; the browser's random `visit_id` |
| `clinic_name` | String(80) | not null |
| `visitor_name` | String(80) | nullable |
| `stage` | String(20) | not null, server_default `'configuring'`; `configuring` \| `conversation` \| `complete`, forward only |
| `clicked_buy` | Boolean | not null, server_default false; pressed "Quero a minha secretarIA" |
| `created_at` | DateTime(tz) | server_default now() |
| `last_seen_at` | DateTime(tz) | server_default now(), indexed |

No FKs and no column for the demo's configuration. Migration **`0051_demo_visits`** (revises
`0050_team_member_removal`) is additive and must run BEFORE the brain-api that writes visits.

### 6.5 `precheck_account_links` (SSO identity map — added in migration `0002`)
Maps a brain user (UUID) to their PreCheck user (integer). One row per brain user; it is
the only thing that authorizes minting a PreCheck token for a brain login (§10).
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `brain_user_id` | UUID FK → `users.id` `ON DELETE CASCADE` | **unique** (`uq_precheck_links_brain_user`) — one PreCheck user per brain user |
| `precheck_user_id` | BigInteger | not null, **unique** (`uq_precheck_links_precheck_user`); logical ref to `precheck.users.id` in PreCheck's **separate** DB — **no FK** by design |
| `tenant_id` | UUID FK → `tenants.id` `ON DELETE CASCADE` | not null, indexed; asserted to match the acting principal's tenant before minting |
| `created_at` | DateTime(tz) | server_default now() |

### 6.3c `privacy_requests` (LGPD audit trail — §14)
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `kind` | String(16) | not null; `erasure` \| `export` |
| `subject_type` | String(16) | not null; `patient` \| `user` |
| `subject_hash` | String(64) | not null, indexed; legacy field holding the opaque request ID |
| `requested_by` | UUID FK → `users.id` `ON DELETE SET NULL` | nullable; the acting admin (the audit row outlives the admin account) |
| `status` | String(16) | not null; `completed` \| `partial` |
| `result` | JSON | not null; COUNTS + per-service status ONLY — never personal data |
| `created_at` | DateTime(tz) | server_default now() |

### 6.3e `signup_attempts` (onboarding connection-attempt idempotency ledger — §16.2)
| column | type | notes |
|---|---|---|
| `id` | UUID | **PK** — client-supplied `attempt_id`; the id IS the idempotency key (no server-generated id), mirrors `usage_events`' natural-key dedupe pattern |
| `tenant_id` | UUID FK → `tenants.id` `ON DELETE CASCADE` | not null, indexed |
| `source` | String(20) | not null; `user` \| `retry_nudge` \| `intake` |
| `day_offset` | Integer | nullable |
| `result` | String(10) | not null; `pass` \| `fail` |
| `blocker_reason` | String(40) | nullable; the RESOLVED blocker (`map_error_to_blocker`), not the raw error |
| `error_code` | String(120) | nullable |
| `created_at` | DateTime(tz) | server_default now() |

> Single writer: `services/onboarding.py::record_attempt` (§16.1) — no other code path
> inserts here.

### 6.6 `signup_intents` (cold-signup lead → Stripe Checkout → auto-provisioning — §15)
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `name` | String(255) | not null |
| `clinic_name` | String(255) | not null |
| `email` | String(320) | not null; stored lower-cased (mirrors `users.email`), reused as-is for the registered `User` row |
| `whatsapp_phone` | String(32) | not null |
| `catalog_ids` | JSON | not null, server_default `'[]'`; the validated selection — exactly one plan id + N add-on ids (`schemas/signup.py` enforces this at request time) |
| `intake` | JSON | nullable; optional eligibility answers (§15.1a), attached via `POST /doctor/onboarding/intake` (§16.2) or inline, consumed once at ACTIVATION by `services.onboarding.provision_defaults` |
| `status` | String(32) | not null, server_default `'pending_payment'`; `pending_payment` \| `completed` \| `failed` |
| `failure_reason` | String(255) | nullable; set on `failed` (e.g. `tenant_missing` — the linked tenant no longer exists at activation time; a pre-split intent) |
| `stripe_session_id` | String(255) | nullable, indexed; the latest Checkout Session for this intent (a retry overwrites it) |
| `stripe_customer_id` / `stripe_subscription_id` | String(64) | nullable |
| `tenant_id` | UUID FK → `tenants.id` `ON DELETE SET NULL` | nullable in schema, but set at REGISTRATION now (`register_signup` links the tenant immediately — no longer deferred to the webhook) |
| `onboarding_token_hash` | String(64) | Legacy. Migration 0036 clears this field. Checkout no longer issues login credentials. |
| `onboarding_token_expires_at` / `onboarding_token_used_at` | DateTime(tz) | nullable |
| `created_at` / `updated_at` | DateTime(tz) | server_default now() (`updated_at` also onupdate now()) |

### 6.6a `inbound_leads` (who proved an e-mail in the public signup, and how far they got — §15.3; migration `0045`)
One row per person. Contact data typed into the signup form: it is shown to the admin (§11.5) and
never written to a log line.
| column | type | notes |
|---|---|---|
| `id` | UUID | PK |
| `email` | String(320) | not null, **UNIQUE**; trimmed + lower-cased (`inbound_leads.normalize_email`). A second verification of the same address updates the row, it never adds one |
| `name` | String(255) | not null; as typed at registration |
| `clinic_name` | String(255) | not null |
| `phone` | String(32) | not null; the WhatsApp number typed at registration (`signup_intents.whatsapp_phone`) |
| `catalog_ids` | JSON | not null, server_default `'[]'`; the selection at the last accepted write (registration, then `checkout_started`) |
| `tenant_id` | UUID FK → `tenants.id` `ON DELETE SET NULL` | nullable, indexed; set at verification. The row OUTLIVES the clinic: deleting a clinic detaches it (`services/admin.py::delete_tenant` also nulls it explicitly, because SQLite does not enforce FKs) |
| `stage` | String(20) | not null, server_default `'verified'`; `verified` \| `checkout_started` \| `subscribed` \| `paid` \| `lost` (rules in §15.3) |
| `created_at` | DateTime(tz) | server_default now() |
| `last_activity_at` | DateTime(tz) | server_default now(); touched by every accepted stage write, including a repeated checkout click. Drives `abandoned` (§11.5) |
| `subscribed_at` | DateTime(tz) | nullable; first time the lead reached `subscribed` or `paid` |
| `first_paid_at` | DateTime(tz) | nullable; first `invoice.paid` with `amount_paid > 0`. A lead with this set can never become `lost` |
| `consent_at` | DateTime(tz) | nullable; **null until the buyer accepts the privacy text after subscribing** (`POST /billing/privacy-acceptance`); the first acceptance is kept |
| `consent_version` | String(32) | nullable; the privacy-text date (`YYYY-MM-DD`) sent with that acceptance |
| `contact_status` | String(20) | not null, server_default `'new'`; `new` \| `contacted` \| `converted` \| `dismissed` — what the team did, independent of `stage` (only `PATCH /admin/inbound-leads/{id}` writes it) |

Indexes: unique on `email`, `ix_inbound_leads_tenant_id`, `ix_inbound_leads_stage_activity (stage, last_activity_at)`.
Migration **`0045_inbound_leads`** (revises `0044_account_terms_pending`) is additive: a new table
only, a code rollback is safe, and it must run BEFORE the brain-api that writes leads. Single
writer module: `services/inbound_leads.py` (§15.3 lists its four call sites).

Migration **`0046_usage_meter_delivery`** (TASK-115, revises `0045_inbound_leads`) is additive:
the `usage_events` columns and partial index of §6.3d plus `entitlements.trial_start` /
`trial_end` / `stripe_metered_prices` (§6.3). It must run BEFORE the brain-api that writes them.

Migration **`0001`** creates `tenants`/`users`/`entitlements`/`demo_requests`; migration
**`0002`** adds `precheck_account_links`; migration **`0003`** adds `refresh_tokens` +
`processed_stripe_events`; migration **`0004`** adds `privacy_requests`; migration
**`0005`** adds `usage_events`; migration **`0006`** adds `signup_intents`; migration
**`0007`** adds the onboarding-state-machine columns on `tenants` (+ backfill),
`signup_attempts`, the `professional_id`/invite-token columns on `users`,
`entitlements.charge_hardened_at`, and `signup_intents.intake`; migration **`0008`** adds
`entitlements.cancel_scheduled_at` (§13.6, billing meter pricing round).

---

## 7. Configuration / env vars (brain-api `.env`)

| var | default | purpose |
|---|---|---|
| `APP_ENV` | `dev` | env name (`dev`/`staging`/`production`) |
| `LOG_LEVEL` | `INFO` | structlog level |
| `DATABASE_URL` | `postgresql+asyncpg://…/brain` | the **brain** database |
| `SECRET_KEY` | — | JWT HS256 signing key. **MUST be byte-identical to the PreCheck backend's `SECRET_KEY`** — the minted SSO token (§10) is only valid if both services share it |
| `SECRET_KEY_PREVIOUS` | `""` | rotation window ONLY: old key accepted for verification while issued tokens age out; mint always uses `SECRET_KEY` (`docs/key-rotation.md`) |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | `30` | brain access-token TTL (short; refresh is the long leg) |
| `REFRESH_TOKEN_EXPIRE_DAYS` | `14` | refresh-token TTL (§2.1a; hashed at rest, rotate-on-use). Also the `Max-Age` of the `__Host-refresh_token` cookie (§2.1c) |
| `REFRESH_COOKIE_PERSISTENT` | `true` | `false` emits a **session** cookie instead (no `Max-Age`) — it dies with the browser. The right setting for a shared reception-desk machine; the server-side token keeps its own TTL and revocability either way (§2.1c) |
| `AUTH_RATE_LIMIT_PER_MIN` | `10` | per-IP `/auth/token` + `/auth/refresh` budget (§5); `0` disables |
| `HUB_TOKEN_EXPIRE_MINUTES` | `60` | TTL of the minted secretarIA hub token (§12.2) |
| `PRECHECK_TOKEN_EXPIRE_MINUTES` | `60` | TTL of the minted PreCheck SSO token (§10); matches PreCheck's own session length |
| `CORS_ALLOW_ORIGINS` | `http://localhost:3000` | comma-separated portal origins |
| `DEMO_RATE_LIMIT_PER_MIN` | `5` | basic demo-request anti-spam |
| `WAITLIST_RATE_LIMIT_PER_MIN` | `5` | pre-launch waitlist anti-spam (§4.2); own bucket, not the signup one |
| `ADMIN_EMAIL` | `""` | platform admin bootstrap (`scripts/seed_admin.py`); env-only, never in code |
| `ADMIN_PASSWORD` | `""` | platform admin bootstrap; bcrypt-hashed on insert, never logged |
| `IMPERSONATION_DEMO_EMAIL` | `dra.demo@clinica.com.br` | tenant (clinic) owner the admin "Modo médico" switch enters (§11.4). Must be a `doctor`/`manager` (legacy: `tenant_owner`/`tenant_staff`) carrying a `tenant_id`, else `POST /admin/impersonate/token` is `404`. Defaults to the seeded dev clinic; in production point at a real sandbox clinic owner |
| `PRECHECK_BASE_URL` | `""` | PreCheck backend base URL for the BFF read proxy (§11.1). Empty → list proxies return an empty page locally |
| `PRECHECK_TIMEOUT_SECONDS` | `10` | timeout for the precheck proxy httpx client |
| `PRECHECK_INTERNAL_TOKEN` | `""` | PreCheck's internal/n8n token (`X-Internal-Token`) — a service credential, distinct from the forwarded-brain-JWT proxy above. Used for the LGPD privacy orchestration (§14; empty → the precheck leg of an erasure/export reports `skipped_unconfigured`, the rest still runs) **and** the secretarIA→PreCheck patient handoff (§12.3; empty **or** `PRECHECK_BASE_URL` empty → `503 precheck_handoff_not_configured`, fails LOUD — no degrade) |
| `SECRETARIA_BASE_URL` | `""` | secretaria base URL. Used by the doctor appointments/patients data path (§12.1) **and** the admin connection (§11.2). Empty → §12.1 returns an empty page; §11.2 routes return `503` |
| `SECRETARIA_API_KEY` | `""` | **the brain↔secretaria PAIR key** (one secret, both directions, §12.1): sent as `X-Internal-Api-Key` for brain-api → secretaria `/internal/*`, AND verified on brain-api's own inbound `/internal/*` (§12.2 — secretarIA introspecting hub tokens / reading entitlements). **MUST equal secretaria's own `INTERNAL_API_KEY`** byte-for-byte; a **mismatch** ⇒ `401` ⇒ caller surfaces `502`. **Unset on either side** ⇒ outbound data path degrades to an empty page; inbound surface fails closed `403`. Random machine secret; never logged |
| `SECRETARIA_API_KEY_PREVIOUS` | `""` | rotation window ONLY: old pair key accepted on the inbound verifier (`docs/key-rotation.md`) |
| `SECRETARIA_ADMIN_TOKEN` | `""` | secretaria admin connection (§11.2): sent as `X-Admin-Token`. **MUST equal secretaria's own `ADMIN_TOKEN`** or secretaria returns `403`. A DESTRUCTIVE-endpoint secret — never logged. Empty → §11.2 routes `503` |
| `SECRETARIA_TIMEOUT_SECONDS` | `10` | timeout for the secretaria admin httpx client |
| `STRIPE_SECRET_KEY` | `""` | Stripe secret API key (§13). Empty ⇒ billing endpoints `503`; entitlement reads never touch Stripe regardless |
| `STRIPE_WEBHOOK_SECRET` | `""` | webhook signing secret (§13.3). Empty **fails CLOSED**: every delivery rejected `400` |
| `STRIPE_PRICE_MAP` | `{}` | JSON: catalog id (§3.2) → Stripe price id, per environment. Unknown ids rejected at parse time (accepts the `"secretaria_ferro"` legacy alias, normalized to `secretaria_basico`; `precheck_topup` is accepted too). Every secretarIA plan needs TWO keys: `{plan_id}` (flat) and `{plan_id}_metered_appointments` (§13.3); each `*_metered_appointments` price id must be used by no other key (rejected at parse time). The legacy `{plan_id}_metered_patients` / `_metered_professionals` / `_metered_reminders` keys stay accepted so old subscriptions are recognised, but are never attached to a new one; the single `{plan_id}_metered` key is tolerated and ignored. **A brain-api older than TASK-115 rejects the new keys** (every billing call then fails), so the map and the code change together (`docs/CHECKPOINT_task115_billing.md`) |
| `STRIPE_CHECKOUT_SUCCESS_URL` / `STRIPE_CHECKOUT_CANCEL_URL` / `STRIPE_PORTAL_RETURN_URL` | localhost portal | browser return URLs for Checkout / Billing Portal |
| `STRIPE_API_BASE` / `STRIPE_TIMEOUT_SECONDS` | `https://api.stripe.com` / `15` | Stripe HTTP client (async httpx; the SDK is used only for webhook signature verification) |
| `STRIPE_API_VERSION` | `2025-07-30.basil` | `Stripe-Version` header on EVERY outgoing request (`billing._stripe_headers`). Pins requests only; the webhook endpoint's own version is set in the Stripe Dashboard (§13.3) |
| `SIGNUP_RATE_LIMIT_PER_MIN` | `10` | per-IP budget shared by all three `/public/*` cold-signup routes (§15.1; `core/ratelimit.py`, in-process, fail-open) |
| `SIGNUP_CODE_IP_MAX_PER_HOUR` / `SIGNUP_CODE_IP_MAX_PER_DAY` | `20` / `60` | persisted per-client-IP ceiling on `POST /public/signup-email-code` (§15.1): over it the route answers `429`. Stored in `security_rate_events` (scope `signup_code_ip`, key hashed), so a restart gives no fresh budget. `<= 0` disables that window. **Only meaningful if `TRUSTED_PROXY_CIDRS` is set to the real ingress networks** (`docs/CHECKPOINT_TASK098_tetos_seguranca.md`); with the code default (empty) the client IP is the proxy's address and every signup shares this one bucket |
| `SIGNUP_CODE_EMAIL_MAX_PER_HOUR` / `SIGNUP_CODE_EMAIL_MAX_PER_DAY` | `5` / `10` | persisted per-e-mail ceiling on the same route (scope `signup_code_email`, key = SHA-256 of the lower-cased address). **Silent**: over it the route still answers the same `202` and sends no mail. `<= 0` disables that window |
| `ONBOARDING_TOKEN_EXPIRE_MINUTES` | `15` | lifetime of the one-time token `GET /public/onboarding-status` mints (§15.2) |
| `STRIPE_SIGNUP_CHECKOUT_SUCCESS_URL` / `STRIPE_SIGNUP_CHECKOUT_CANCEL_URL` | `""` (falls back to `STRIPE_CHECKOUT_SUCCESS_URL`/`_CANCEL_URL`) | cold-signup Checkout Sessions land on a **public** onboarding page (the buyer has no session yet); the success URL should carry Stripe's `{CHECKOUT_SESSION_ID}` template so the page can poll `GET /public/onboarding-status` (§15.1) |
| `STRIPE_SETUP_CURRENCY` | `brl` | currency for the **`mode=setup`** Checkout Sessions (cold signup, §15.1; existing account buying the yearly plan, §13.3). Required by Stripe there and there only — a setup session carries no line items, so it cannot infer a currency off a price the way subscription mode does, and the request is rejected outright without it. Also drives which payment methods the hosted page offers |
| `STRIPE_TRIAL_PERIOD_DAYS` | `0` | trial length (days), applied when `> 0` and only to secretarIA plans on the cold signup: authenticated checkouts (monthly and yearly) carry no trial; the cold-signup path has no subscription on its session at all (`mode=setup`, §15.1) and applies it as a TOP-LEVEL `trial_period_days` on the `POST /v1/subscriptions` the webhook makes. Deploy sets it high enough (recommend ~75) to outlast the 60-day onboarding retry window before Stripe would otherwise charge a still-unconnected tenant; `harden_charge` (§13.4) ends the trial early on activation regardless of this value |
| `STRIPE_METER_EVENT_BILLABLE_PATIENTS` | `None` | Stripe Meter `event_name` for the `billable_patients` metered price; unset disables the forward entirely — metering-only, no billing impact either way. LEGACY price, not attached to new subscriptions (§13.3) |
| `STRIPE_METER_EVENT_ACTIVE_PROFESSIONALS` | `None` | Stripe Meter `event_name` for the LEGACY `active_professionals` metered price (superseded fully-metered model, §13.3/§13.5); same forward/fail-soft contract as `STRIPE_METER_EVENT_BILLABLE_PATIENTS` — unset disables the forward entirely |
| `STRIPE_METER_EVENT_REMINDERS` | `None` | Stripe Meter `event_name` for the `reminders` metered price (LEGACY price: reminders sent outside the WhatsApp 24h window, superseded fully-metered model, §13.3/§13.5); same forward/fail-soft contract as `STRIPE_METER_EVENT_BILLABLE_PATIENTS` — unset disables the forward entirely |
| `STRIPE_METER_EVENT_BOOKED_APPOINTMENTS` | `None` | Stripe Meter `event_name` of the per-appointment price (production value `secretaria_booked_appointment`). Unset while delivery is on = rows WAIT as `pending` (§13.7) |
| `USAGE_METER_DELIVERY_ENABLED` | `false` | master switch of the delivery of `booked_appointments` to Stripe (inline attempt + sweep, §13.7). Off = rows are recorded `pending` and delivered once it is on |
| `USAGE_METER_SWEEP_SECONDS` | `300` | seconds between two sweeps of the `pending` rows |
| `META_APP_ID` / `META_APP_SECRET` | `""` | Meta Graph API app credentials for the WhatsApp Embedded Signup code→token exchange (`POST /doctor/onboarding/attempts` → `services/meta_graph.py`, §16.2). Empty ⇒ the exchange is skipped/fails soft — never a 500 |
| `META_GRAPH_BASE_URL` | `https://graph.facebook.com/v23.0` | Meta Graph API base for the token exchange |
| `META_ES_CONFIG_ID` | `""` | Meta Embedded Signup config id; echoed read-only via `GET /doctor/onboarding`'s `embedded_signup` block (§16.2) so the portal knows whether the flow is wired without a second source of truth. Not a secret — unlike `META_APP_SECRET` |
| `META_ES_COEXISTENCE_FEATURE_TYPE` | `"whatsapp_business_app_onboarding"` | The Embedded Signup `extras.featureType` value that turns on the Coexistence flow (onboarding an existing WhatsApp Business app user, vs. a brand-new number); echoed read-only via `GET /doctor/onboarding`'s `embedded_signup.coexistence_feature_type` (§16.2) so the portal can decide whether to offer that option. Empty ⇒ not offered. Not a secret |
| `FRONTEND_BASE_URL` | `http://localhost:3000` | builds the professional-invite link (`POST /doctor/professionals/invites` → `{FRONTEND_BASE_URL}/convite?token=...`, §16.3) |
| `MODE_RESOLVE_FALLBACK_HOURS` | `24` | fallback for the `ativo` transition when secretaria's Coexistence "mode resolved" signal never arrives: a tenant whose `connected_at` is older than this many hours is treated as mode-resolved anyway, so a stalled signal can never permanently block activation (§16.1, `onboarding_sync.refresh_config_status`) |
| `CONFIG_STATUS_PULL_TTL_SECONDS` | `60` | throttle (in-process TTL cache, per-tenant) on how often `GET /doctor/onboarding` / `GET /doctor/professionals` re-pull secretaria's config-status (§16.5) |
| `INVITE_TOKEN_EXPIRE_HOURS` | `72` | lifetime of a professional-invite token (`POST /doctor/professionals/invites` → `POST /auth/exchange-invite-token`, §16.3); same hashed-at-rest/single-use scheme as the onboarding token, expressed in hours since a human is expected to check an invite email within days, not minutes |
| `PASSWORD_RESET_CODE_EXPIRE_MINUTES` / `PASSWORD_RESET_CODE_MAX_ATTEMPTS` / `PASSWORD_RESET_CODE_MAX_PER_HOUR` / `PASSWORD_RESET_EMAIL_RATE_LIMIT_PER_MIN` | `10` / `5` / `5` / `3` | e-mailed reset code rules, §2.6 |
| `PASSWORD_RESET_TOKEN_EXPIRE_MINUTES` | `15` | reset token minted by a correct code, §2.6 |
| `SMTP_HOST` / `SMTP_PORT` / `SMTP_USERNAME` / `SMTP_PASSWORD` / `SMTP_USE_TLS` | `""` / `587` / `""` / `""` / `true` | brain-api's own SMTP for authentication e-mail (`services/mailer.py`, TASK-056): reset code, staff temporary password, professional/secretary invite, patient access code. **Empty `SMTP_HOST` = mail off** (sends return False, startup logs `email_smtp_not_configured`). Set only in the deployed service |
| `EMAIL_FROM_ADDRESS` / `EMAIL_FROM_NAME` | `""` / `Brain` | From identity of those e-mails (`EMAIL_FROM_ADDRESS` falls back to `SMTP_USERNAME`) |

`get_settings()` is `@lru_cache`d. `cors_origins` is a parsed-list property.

---

## 8. Frontend call sites (Phase 3)

Typed client functions, env-based base URL, no hardcoded domain:

| client fn (in `lib/manage-api.ts`) | endpoint | used by |
|---|---|---|
| `login(email, password)` | `POST /auth/token` | the existing login screen (design kept) |
| `getMe()` | `GET /auth/me` | optional identity hydrate |
| `getEntitlements(session)` | `GET /entitlements` (Bearer) | `/app` dashboard shell |
| `submitDemoRequest(payload)` | `POST /demo-requests` | `ContactForm` (Brain + secretarIA) |
| `getPrecheckSsoToken(session)` | `POST /sso/precheck/token` (Bearer) | `/app` "Abrir painel completo" → store `precheck_token` → `/dashboard` |

- Login flow: existing design (`AuthShell` + `PasswordField`) → `login()` → store JWT in
  the brain session (`brain.session`, sessionStorage — the key `/app` already reads) →
  route to `/app` → `getEntitlements()` → conditionally show/link PreCheck + SecretarIA.
- The **invented standalone login screen does not exist** in the current tree (verified)
  — nothing to remove; the existing `/login` design is the one we keep/wire.
- `ContactForm.handleSubmit` calls `submitDemoRequest()` and shows the existing success
  state on `201`.
- **PreCheck SSO handoff:** `/app`'s "Abrir painel completo" calls `getPrecheckSsoToken()`,
  writes the returned token to `localStorage["precheck_token"]` (the ported `lib/auth.ts
  setToken`, same origin as `/dashboard`), then routes to `/dashboard`. `403
  precheck_not_entitled` and `409 precheck_account_not_linked` render inline messages (via
  `ManageApiError.status`), never a crash.

---

## 9. Skill compliance map (which skill governs each backend module)

| module | skill |
|---|---|
| `core/security.py` (JWT mint/verify, bcrypt), `api/deps.py` (Principal, role/tenant scope) | `auth-jwt-multitenant` |
| `models/entitlement.py`, `services/entitlements.py` (`resolve_entitlement`, `is_entitled`), `GET /entitlements` | `stripe-billing-entitlements` |
| `services/catalog.py` (plans/tiers/add-ons/limits source of truth, §3.2), admin PATCH materialization in `services/admin.py` | `stripe-billing-entitlements` (catalog feeds the local row; reads never touch Stripe; prices only as placeholder ids until the billing round) |
| `schemas/*Out` whitelists (no `*_encrypted`/`password_hash`), `core/logging.py` `redact_secrets` | `tenant-secrets-encryption` |
| `POST /demo-requests` (sync, isolated) | n/a — `whatsapp-webhook-arq` explicitly skipped (no async work) |
| `core/security.py create_precheck_token`, `services/sso.py`, `api/sso.py` | `auth-jwt-multitenant` (pinned HS256, minimal claims, short TTL, shared secret) |
| `services/secretaria_internal.py` (`X-Internal-Api-Key` data calls), secretaria `api/internal.py` (`require_internal_api_key`) | `auth-jwt-multitenant` (service-to-service shared key, fail-closed, constant-time compare, key never logged) |
| `services/sso.py` entitlement gate (reuses `resolve_entitlement`) | `stripe-billing-entitlements` (in-process read, never Stripe) |
| `models/precheck_link.py` (identity map; never serialized/logged) | `tenant-secrets-encryption` (never-leak posture) |
| `services/billing.py`, `api/billing.py` (checkout/portal + webhook recompute, §13), `models/processed_stripe_event.py` | `stripe-billing-entitlements` (webhook = sole billing writer; signature verified; idempotent per event id; reads never call Stripe) |
| `models/refresh_token.py`, `services/auth.py` refresh flow, `POST /auth/refresh|logout`, `core/ratelimit.py` | `auth-jwt-multitenant` (short access TTL + revocable hashed refresh, rotate-on-use, reuse detection, rate-limited login) |
| `models/privacy_request.py`, `services/privacy.py`, `api/privacy.py` (§14) | `auth-jwt-multitenant` (router-level admin gate, service-to-service shared credentials into secretaria/precheck, fail-closed on missing config) + `tenant-secrets-encryption` (never-leak: `subject_hash` not the raw identifier, audit `result` is counts-only, no `password_hash` in an export) |
| `core/security.py` hub token (`create_hub_token`/`decode_hub_token`), `api/internal.py` (inbound pair-key gate + introspection), `POST /doctor/secretaria/hub-token` | `auth-jwt-multitenant` (purpose-scoped token, live server-side entitlement check, no user JWT into secretarIA) |

---

## 10. Cross-product SSO — PreCheck handoff (implemented)

The bridge that lets a PreCheck-entitled brain user open the PreCheck dashboard from the
portal **without a second login**. brain-api does **not** proxy PreCheck and does **not**
reuse the brain JWT; it mints a separate, PreCheck-shaped token and lets PreCheck validate
it with its existing, **unchanged** auth.

### 10.1 `POST /sso/precheck/token` — mint a PreCheck session (protected)

**Auth:** `Authorization: Bearer <brain jwt>` required; tenant resolved server-side
(`require_tenant` — a platform `admin` with no tenant gets `409 "No tenant in context"`).

**Flow (`services/sso.py`):**
1. Resolve entitlements in-process (the same `resolve_entitlement` as §3 — **no Stripe**).
   Require `products.precheck` and status `active` or `trialing`. Otherwise return
   **`403 {"detail": "precheck_not_entitled"}`**.
2. Look up `precheck_account_links` by `brain_user_id` (the JWT `sub`). No row →
   **`409 {"detail": "precheck_account_not_linked"}`** (a typed signal, not a crash — the
   portal shows "ask your admin to connect your PreCheck account"). Defense-in-depth: if
   the link's `tenant_id` ≠ the principal's tenant, also `409`.
3. Mint with `create_precheck_token(link.precheck_user_id)` and return it.

**Response `200`**
```json
{ "token": "<precheck-compatible jwt>", "token_type": "bearer", "expires_in": 3600 }
```
| field | type | notes |
|---|---|---|
| `token` | string | PreCheck-shaped JWT (see §10.2) |
| `token_type` | string | `"bearer"` |
| `expires_in` | int | seconds; `PRECHECK_TOKEN_EXPIRE_MINUTES × 60` |

**Status codes:** `200`; `401` missing/invalid brain token; `403` not entitled to PreCheck
**or `secretary_precheck_not_allowed`**; `409` no tenant in context **or** account not linked.

The `secretary` check runs FIRST, before the entitlement and account-link gates. This route
is gated only by `require_tenant` (any tenant-scoped role passes), so without that explicit
line the "secretarIA-only" boundary would not exist in code at all — an entitled, linked
secretary would mint a perfectly valid PreCheck session. See §12's secretary round note.

### 10.2 The minted token (how it conforms to PreCheck)

PreCheck validates with `jose.jwt.decode(token, SECRET_KEY, algorithms=["HS256"])` and then
`User.id == int(payload["sub"])` (PreCheck `app/core/security.py` + `app/core/deps.py`). It
reads **only** `sub` and `exp`. The minted token therefore is:

| claim | value |
|---|---|
| `sub` | the **integer** `precheck_user_id`, as a **string** (PreCheck casts to `int`) |
| `iat` | issued-at (UTC) — hygiene; PreCheck ignores it |
| `exp` | `iat + PRECHECK_TOKEN_EXPIRE_MINUTES` (default 60) |

Algorithm **HS256**, signed with **`SECRET_KEY`**. No brain identity, tenant, role, or
secret rides along — only what PreCheck's verifier needs (`auth-jwt-multitenant`).

### 10.3 Lifetime

The minted token **becomes** the PreCheck session (the ported dashboard stores it as
`precheck_token` and uses it for every PreCheck-backend call), so its TTL is the PreCheck
session length — matched to PreCheck's own default (60 min) via
`PRECHECK_TOKEN_EXPIRE_MINUTES`. The handoff is same-origin (written directly to localStorage,
never placed in a URL/Referer/log), so there is no URL-leak surface demanding a shorter
bootstrap token.

### 10.4 Frontend handoff (same-origin)

`/dashboard` is the **ported PreCheck app inside `brain-frontend`** (route group `(SignIn)`),
served from the **same origin** as `/app`. So `/app` writes the minted token to
`localStorage["precheck_token"]` (the ported `lib/auth.ts setToken`) and navigates to
`/dashboard`; the dashboard's existing guard (`isAuthed()` → `precheck_token`) passes and its
`lib/api.ts` sends `Authorization: Bearer <token>` to the **real PreCheck backend**
(`NEXT_PUBLIC_API_URL`), which validates as in §10.2. No token ever appears in a URL.

### 10.5 Deployment invariant (REQUIRED) & onboarding

- **Shared secret:** brain-api `SECRET_KEY` **must equal** the PreCheck backend `SECRET_KEY`
  (both read the env var `SECRET_KEY`; PreCheck via `app/core/config.py` `secret_key`,
  brain-api via `config.py` `SECRET_KEY`). If they differ, PreCheck rejects the minted token
  with 401. This is the **only** coupling; no PreCheck code changed. Rotating this key
  without SSO downtime is a two-deploy procedure (`SECRET_KEY_PREVIOUS` verify window on
  brain-api, then flip PreCheck) — `docs/key-rotation.md` §1.
- **Creating a link (onboarding):** `uv run python scripts/link_precheck_account.py
  --brain-email <email> --precheck-user-id <int>` (idempotent; guards the reverse-unique).
  The PreCheck integer id comes from PreCheck's own users table (separate DB). For a local
  end-to-end, `make seed` also creates the demo link when `DEMO_PRECHECK_USER_ID` is set.
- **No PreCheck change required.** PreCheck's backend already trusts any `SECRET_KEY`-signed
  HS256 token whose `sub` resolves to a real `users.id`; its frontend isn't in the path (the
  portal uses the same-origin ported copy). Had the portal instead linked to a *separate*
  PreCheck origin, a thin token-intake route on PreCheck would have been required — it is not,
  here.

---

## 11. Platform-admin API (RBAC round) — role `admin`

Every `/admin/*` route is gated by `require_role("admin")` at the **router** level: a
non-admin brain JWT gets `403 {"detail": "Insufficient role"}`, no token `401`, before any
handler runs. Admins have `tenant_id = null` and act across all tenants. Responses use
whitelisted `*Out` schemas (never `password_hash` / `*_encrypted`). List endpoints share a
**`Page`** envelope `{ "items": [...], "total": N, "skip": s, "limit": l }` with `skip >= 0`,
`1 <= limit <= 100` (default 50), newest first.

| method | path | notes |
|---|---|---|
| `GET` | `/admin/tenants` | `Page` of `{id, clinic_name, created_at, plan, status, precheck_enabled, secretaria_enabled, users_count}` |
| `GET` | `/admin/tenants/{tenant_id}` | detail `{id, clinic_name, created_at, updated_at, users_count, entitlements{…}}`; `404` if unknown. **No credentials fields** |
| `GET` | `/admin/tenants/{tenant_id}/entitlements` | entitlement record (coherent defaults if no row); `404` unknown tenant |
| `PATCH` | `/admin/tenants/{tenant_id}/entitlements` | partial `{precheck_enabled?, secretaria_enabled?, plan?, status?, addons?, limits?}`; **upserts** the row; `404` unknown tenant; **catalog-validated** (§3.2): `plan` must be an assignable catalog plan (legacy aliases normalize to the canonical id; reserved slots rejected), `addons` keys must be known add-on ids, `limits` keys known limit keys with values ≥ 0 — else `422`. **Materialization order:** `plan` first rewrites products+`addons`+`limits` from the catalog (`compute_entitlement_state`); explicit fields in the same patch override it; a patched `addons` normalizes to the full keyset and recomputes `limits`; an explicit `limits` merges on top as a manual override. How a product is manually switched on pre-Stripe |
| `GET` | `/admin/tenants/{tenant_id}/contact-email` | `{tenant_id, contact_email: string\|null}` — the clinic's operational e-mail, read live from secretarIA (`GET /internal/tenants/{id}/contact-email`); nothing stored in brain-api. `404 Tenant not found` (unknown in brain), `404 secretaria_tenant_not_found` (PreCheck-only clinic, no secretarIA row), `502 secretaria_unavailable` (unconfigured/unreachable/401/403/5xx) |
| `PATCH` | `/admin/tenants/{tenant_id}/contact-email` | body `{contact_email: EmailStr\|null}` — **key required**, `extra=forbid`; trimmed + lowercased, `null`/`""` clears; same response as GET. Forwards to secretarIA `PATCH /internal/tenants/{id}/contact-email`. Errors as GET plus `422` (bad body, missing key, or secretarIA's `invalid_contact_email`). Logs actor + tenant + `cleared`, never the address. Contract: `docs/CHECKPOINT_admin_clinic_contact_email.md` |
| `GET` | `/admin/users` | `Page` of `{id, tenant_id, clinic_name|null, email, name, role, is_manager, is_owner, created_at}`. **Never** `password_hash` |
| `POST` | `/admin/users` | `201` create in any tenant/role. Body `{email, name, password, role, tenant_id?, is_manager?, is_owner?}` — `role: "admin"\|"doctor"\|"manager"\|"secretary"`; `is_manager`/`is_owner` (role-taxonomy round) default `false`, explicit opt-in (the admin UI does not send `is_owner` today, so an admin-created user always reads as a non-owner unless a caller sets it by hand); for role `manager` the service forces `is_manager=true` regardless of the payload — nothing is forced for `secretary` (a receptionist is neither owner nor manager unless a caller says so). **Password policy: 8–72 chars, at least one letter and one digit** (bcrypt's 72-byte ceiling; `422` otherwise). `admin` ⇒ `tenant_id` must be null AND `is_manager`/`is_owner` must be false; tenant roles ⇒ `tenant_id` required+existing. `409` dup email, `404` unknown tenant, `422` bad combo / policy violation |
| `GET` | `/admin/demo_requests` | `Page` of brain's own demo leads, newest first |
| `PATCH` | `/admin/demo_requests/{id}` | set `status ∈ {contacted, converted, dismissed}`; `404` unknown, `422` other value. (Portal actions "Marcar como contatado" / "Converter em tenant" / "Descartar") |
| `GET` | `/admin/inbound-leads` | **(TASK-115)** `Page` of `AdminInboundLeadOut` (§11.5), most recent `last_activity_at` first. Query `stage ∈ {verified, checkout_started, subscribed, paid, lost}` (anything else `422`), `abandoned` (bool), `skip>=0`, `1<=limit<=100` |
| `PATCH` | `/admin/inbound-leads/{lead_id}` | **(TASK-115)** body `{contact_status ∈ {new, contacted, converted, dismissed}}`, `extra=forbid` (the funnel `stage` is never editable by hand); returns the updated `AdminInboundLeadOut`; `404 inbound_lead_not_found`, `422` other value or field |
| `DELETE` | `/admin/inbound-leads/{lead_id}` | **(TASK-115)** `204`, IRREVERSIBLE; removes only the lead row (§11.5); `404 inbound_lead_not_found` |
| `GET` | `/admin/demo-visits` | **(TASK-126)** `Page` of `{id, clinic_name, visitor_name, stage, clicked_buy, created_at, last_seen_at}`, most recent `last_seen_at` first. Query `skip>=0`, `1<=limit<=100` |
| `DELETE` | `/admin/demo-visits/{visit_id}` | **(TASK-126)** `204`, IRREVERSIBLE; `404 demo_visit_not_found` |
| `GET` | `/admin/anamneses` | **proxy** → PreCheck `GET /api/v1/admin/anamneses` (§11.1), cross-tenant. Query `skip>=0`, `1<=limit<=100`. Unconfigured `PRECHECK_BASE_URL` ⇒ empty page `{items:[], total:0, skip, limit, "stub":true}` |
| `GET` | `/admin/anamneses/{id}` | **proxy** → PreCheck `GET /api/v1/admin/anamneses/{id}` (§11.1); returns PreCheck's payload verbatim. **No fallback**: unconfigured `PRECHECK_BASE_URL` ⇒ `503 precheck_not_configured` |
| `GET` | `/admin/metrics` | **proxy** → PreCheck `GET /api/v1/admin/metrics` (§11.1). Query `days` (default 30, `1<=days<=3650`), `all` (bool, default false). Unconfigured `PRECHECK_BASE_URL` ⇒ stub `{"stub": true}` (not a `Page` — this endpoint isn't a list) |
| `GET` | `/admin/secretaria/tenants` | **proxy** → secretaria `GET /admin/tenants` (§11.2); clinics + calendar health, verbatim |
| `POST` | `/admin/secretaria/reset` | **proxy** → secretaria `POST /admin/reset` (§11.2). **DESTRUCTIVE.** Body `{confirm: true, include_tenants?: false}`; `400` if `confirm` not true |
| `POST` | `/admin/impersonate/token` | mint a tenant-scoped **doctor** token for the admin "Modo médico" switch (§11.4). No body; targets `IMPERSONATION_DEMO_EMAIL`. `404 impersonation_target_unavailable` if that clinic is not seeded/configured |

> **Admin tabs update (2026-08-07, `docs/CHECKPOINT_role_taxonomy_admin_tabs.md`).** The old
> `GET /admin/inbound` proxy (PreCheck's own inbound-leads view) is **REMOVED** — the portal's
> "Inbound" admin tab is now 100% native, backed entirely by `GET /admin/demo_requests` above
> (brain's own `demo_requests` table, no PreCheck round-trip). In its place, three NEW
> cross-tenant PreCheck proxies power an "Anamneses" + "Métricas" admin view: `GET
> /admin/anamneses[/{id}]` and `GET /admin/metrics`, documented in §11.1 below.

### 11.1 brain-api → PreCheck read proxy (supersedes §0's "not called")

The RBAC round adds read proxies where brain-api forwards the **caller's brain JWT**
verbatim to PreCheck, which validates it itself (`precheck app/core/brain_auth.py`) and
role-gates/scopes the result. There is **no separate internal key**: the same token that
authorized the brain-api route authorizes the upstream call. `PRECHECK_BASE_URL` selects the
upstream; **unset** ⇒ list proxies return an empty page `{items:[], total:0, …, "stub":true}`
(keeps the portal rendering locally) and detail ⇒ `503 precheck_not_configured`. An upstream
`4xx` (e.g. PreCheck's own `403` for a non-admin) is surfaced verbatim; `5xx`/network ⇒ `502`.
The forwarded `Authorization` header is never logged. Proxy routes: `GET
/doctor/anamneses[/{id}]` (§12, tenant-scoped) and, cross-tenant, `GET
/admin/anamneses[/{id}]` + `GET /admin/metrics` (§11, admin-only — `services/precheck_client.py`
`list_admin_anamneses` / `get_admin_anamnesis` / `get_admin_metrics`). The admin metrics route
degrades differently from the list proxies when unconfigured: `{"stub": true}` rather than an
empty `Page`, since it is not itself paginated.

### 11.2 brain-api → secretaria admin connection (service-to-service)

secretaria has **no user/role system** — its only privileged surface is `/admin/*`, guarded
by a shared secret (`X-Admin-Token` vs secretaria's `ADMIN_TOKEN`). So a brain `admin`
**cannot SSO into secretaria** the way a doctor SSOs into PreCheck. Instead brain-api calls
secretaria's admin routes **on the admin's behalf**, presenting `SECRETARIA_ADMIN_TOKEN`
(≠ the PreCheck pattern: nothing from the caller is forwarded — secretaria has no notion of
the caller). The brain `admin` role is enforced by the router gate; the service credential
lives in `services/secretaria_client.py` and is never logged or echoed. `SECRETARIA_BASE_URL`
**or** `SECRETARIA_ADMIN_TOKEN` unset ⇒ `503` (`secretaria_not_configured` /
`secretaria_admin_not_configured`) **before any network call**; secretaria's own `4xx` (e.g.
`403` bad token) surfaces verbatim; `5xx`/network ⇒ `502`. `POST /admin/secretaria/reset` is
**destructive** and double-guarded: the router `admin` gate **and** an explicit `confirm:true`
body (a missing/false confirm is `400`, before any upstream call); invocations log a WARNING
with the actor id.

### 11.3 Cross-mesh super-admin provisioning (`scripts/provision_superadmin.ps1`)

There is **no DB cascade** (three separate databases). One super-admin is provisioned per
service via that service's own mechanism, orchestrated by the mesh-root script:
**(1) brain-api** `scripts/create_admin.py` → platform admin (`role=admin`, `tenant_id=NULL`);
**(2) PreCheck** its existing `python -m app.scripts.create_admin --superadmin` → native
superadmin (`role=admin`, `clinic_id=NULL`), **no PreCheck code change**;
**(3) secretaria** nothing to create — the script only **verifies** the §11.2 admin link.
The brain admin already reaches PreCheck's brain-portal admin routes via the shared
`SECRET_KEY`; the PreCheck superadmin row is what unlocks PreCheck's **native** console
(`/admin/clinics`, `/admin/users`, rotate-key), which a brain UUID-`sub` token cannot.
**Admin SSO is intentionally not wired** — `/sso/precheck/token` requires a tenant and admins
have none; brain portal and PreCheck remain separate logins. The **one** deliberate exception
is the admin-only "Modo médico" dev switch (§11.4), which does not SSO the admin *as an admin*
but instead lets them **act as a chosen clinic's doctor** via a minted tenant-scoped token.

### 11.4 Admin "Modo médico" impersonation (`POST /admin/impersonate/token`)

A platform admin has no tenant, so by default it cannot use the doctor portal or open
PreCheck/secretarIA (every `/doctor/*` route + `/sso/precheck/token` reject a tenant-less
token — §12, §10). This endpoint is an **admin-only convenience for developing the website +
API**: it lets an admin enter the doctor portal **as a real clinic user**, with live data, in
one click — without a second login.

**Auth:** `Authorization: Bearer <admin jwt>`; the router-level `require_role("admin")` gate is
the sole authorization (a non-admin gets `403`). **No request body.**

**Flow (`services/admin.issue_impersonation_token`):**
1. Resolve `IMPERSONATION_DEMO_EMAIL` (the configured demo/sandbox clinic owner) to a user.
   If absent, tenant-less, or not a `doctor`/`manager` (legacy: `tenant_owner`/`tenant_staff`)
   → **`404 {"detail": "impersonation_target_unavailable"}`** (an admin must never become a
   "doctor with no tenant", which would violate `require_doctor`'s invariant).
2. Mint a **normal** access token via `create_access_token(sub=<doctor user>, tenant_id, role,
   is_owner, is_manager)` — byte-identical in shape to that user's own `/auth/token` login
   (§2.1), including the role-taxonomy booleans read straight off the target's row. No extra
   claim, no secret. The admin's own token is untouched and not embedded.

**Response `200`**
```json
{
  "access_token": "<doctor jwt>",
  "token_type": "bearer",
  "tenant_id": "2b9a…uuid",
  "clinic_name": "Consultório Dr. Aurélio Lima",
  "email": "dra.demo@clinica.com.br",
  "role": "doctor",
  "expires_in": 3600
}
```
The non-`access_token` fields are non-secret display data for the portal's "you are in doctor
mode" banner. **Status codes:** `200`; `401` missing/invalid admin token; `403` not an admin;
`404` target clinic not seeded/configured.

**Audit:** each mint logs `admin_impersonation_issued` at **WARNING** with the acting admin's
`user_id` + the target user/tenant/role. The minted token is **never** logged.

**Frontend handoff (`brain-frontend`, same-origin sessionStorage):** the admin header's "Modo
médico" button calls this, **stashes** the admin session, swaps the minted doctor session into
`brain.session`, records a `brain.impersonation` marker, and routes to `/doctor/dashboard`. The
doctor portal shows a banner whose "Voltar ao admin" **restores** the stashed admin session.
Because the minted token is an ordinary doctor token, the existing doctor guards + `/doctor/*`
calls + the PreCheck SSO all work unchanged. (Logging out clears the marker + stash.)

### 11.5 Inbound signup leads (TASK-115) — `/admin/inbound-leads`

The people who proved an e-mail in the public signup (§15), and how far they got. Same
router-level `require_role("admin")` gate and `Page` envelope as the rest of §11. This is the
data behind brain-frontend `/admin/inbound`; the older `demo_requests` routes above stay as they
are. The table and the stage rules are §6.6a and §15.3; the writer is `services/inbound_leads.py`.

`GET /admin/inbound-leads?stage=verified&abandoned=true&skip=0&limit=50` → `200`:

```json
{
  "items": [
    {
      "id": "5b0c8a52-6a64-4f8e-9d1e-2f4f3f7a9c10",
      "email": "ana@example.com",
      "name": "Ana Souza",
      "clinic_name": "Clínica Souza",
      "phone": "+5511999990000",
      "catalog_ids": ["secretaria_basico"],
      "tenant_id": "0f6a1d1e-3c0b-4a52-8d63-7b7a9f2e1c44",
      "stage": "verified",
      "created_at": "2026-12-07T13:02:11.512345Z",
      "last_activity_at": "2026-12-07T13:02:11.512345Z",
      "subscribed_at": null,
      "first_paid_at": null,
      "consent_at": null,
      "consent_version": null,
      "contact_status": "new",
      "abandoned": true
    }
  ],
  "total": 1,
  "skip": 0,
  "limit": 50
}
```

- `abandoned` is DERIVED, never stored: `stage ∈ {verified, checkout_started}` AND
  `last_activity_at` is 24 h or more in the past. The `abandoned` query filter is that same
  predicate in SQL (`true` = only those, `false` = everything else). It **ignores `contact_status`**:
  a lead the team already contacted or dismissed is still `abandoned: true`, so a client that wants
  "abandoned and not yet handled" must also filter on `contact_status` itself.
- `tenant_id` is `null` once the clinic was deleted. `consent_at`/`consent_version` are `null`
  until the buyer accepts the privacy text after subscribing (§15.3).
- Every field of the item is listed above; the schema is a whitelist (`AdminInboundLeadOut`).

`PATCH /admin/inbound-leads/{lead_id}` with `{"contact_status": "contacted"}` → `200` with the
same item shape (only `contact_status` changed; `last_activity_at` is NOT touched, so marking a
lead never makes it "fresh"). `404 {"detail": "inbound_lead_not_found"}` for an unknown id;
`422` for any other value or any extra key.

`DELETE /admin/inbound-leads/{lead_id}` → `204`, no body. It deletes the lead row only. The
account's own signup data (`signup_intents`, the user) is governed by the existing LGPD flow
(§14), not by this route. `404 inbound_lead_not_found`. Logged at WARNING with the actor and lead
id only.

Logging: the three routes log ids and the new `contact_status`, never the lead's e-mail, name,
phone or clinic name.

---

## 12. Doctor (tenant) API (RBAC round) — roles `doctor` / `manager` / `secretary`

> **Role-taxonomy update (2026-08-07, `docs/CHECKPOINT_role_taxonomy_admin_tabs.md`).**
> `tenant_owner`/`tenant_staff` collapsed into a single `doctor` role; `manager` is a NEW role
> that gets every gate `doctor` gets (product decision: full doctor access, semantically the
> clinic's gestor). What the old role string used to carry is now two independent booleans on
> `User`/the JWT (§2.1): `is_owner` (the clinic OWNER — preserves every owner-only gate, e.g.
> onboarding pause, via `require_owner`) and `is_manager` ("also a manager", no gate of its own
> yet). `admin` is untouched. **Legacy tokens**: an already-issued `tenant_owner`/`tenant_staff`
> token (no `is_owner`/`is_manager` claims) keeps authenticating through its ~30min TTL — every
> gate below accepts the legacy role strings alongside the new ones (`api/deps.py`'s
> `_LEGACY_DOCTOR_ROLES`); `require_owner` additionally falls back to `role == "tenant_owner"`
> when the claim is absent. Migration `0012_role_taxonomy` backfills every existing row
> (`tenant_owner` → `doctor` + `is_owner=is_manager=true`; `tenant_staff` → `doctor`).

> **Secretary round (2026-08-14, `docs/CHECKPOINT_secretary_role.md`).** A 4th role,
> `secretary` — the clinic's HUMAN receptionist, not the secretarIA bot. Product decision:
> **secretarIA-only** (never PreCheck/clinical) and **full power inside secretarIA** — every
> professional's agenda, the whole configuracao surface, team management (invites for doctors
> AND other secretaries), billing, and the onboarding pause. So `secretary` is in
> `DOCTOR_ROLES` (passes `require_doctor`) and passes `require_owner` as an ALTERNATIVE to
> `is_owner`. It is NEVER a professional: `professional_id` stays `NULL` forever, so a
> secretary never appears in the bookable agenda. Migration `0013_secretary_role` is a
> deliberate **no-op** — `users.role` is a plain `String(32)` with no enum/CHECK, so a new
> role string needs no DDL and there is nothing to backfill.
>
> The role is a widening, so the boundary lives in three explicit `deny_secretary`
> (`api/deps.py`) call sites — `grep -rn deny_secretary src` enumerates it completely:
>
> | route | code | why |
> |---|---|---|
> | `POST /sso/precheck/token` (§10.1) | `403 secretary_precheck_not_allowed` | minting a PreCheck session |
> | `GET /doctor/anamneses` | `403 secretary_precheck_not_allowed` | clinical records, proxied from PreCheck |
> | `GET /doctor/anamneses/{id}` | `403 secretary_precheck_not_allowed` | idem |
> | `POST /doctor/professionals/self` (§16.3) | `403 secretary_cannot_be_professional` | the only route that WRITES `professional_id` |
>
> PreCheck's own `BRAIN_DOCTOR_ROLES` (`app/core/brain_auth.py`) does not list `secretary`
> either, so the anamneses proxy is refused twice over — but that second refusal is a remote
> `403` surfacing as an opaque upstream error, which is why the local gate exists.

Every `/doctor/*` route is gated by `require_doctor` at the router level: a valid brain JWT
whose `role ∈ {doctor, manager, secretary}` (legacy: `tenant_owner`/`tenant_staff`, §2.1)
**and** that carries a `tenant_id`. Despite the name, `require_doctor` is the
"tenant-scoped operational portal" gate, not a clinical one — it gates the `/doctor/*` URL
space. A platform `admin` token gets `403` (wrong portal — admins use
`/admin/*`). The acting tenant is ALWAYS `principal.tenant_id` from the validated token;
**`tenant_id` is never accepted as a query or body param**, so a doctor cannot read another
tenant's data by forging an id. Owner-only routes additionally require `require_owner`, which
gates on `principal.is_owner` (legacy fallback: `role == "tenant_owner"`; alternative:
`role == "secretary"`) rather than a role string.

| method | path | notes |
|---|---|---|
| `GET` | `/doctor/me` | `{user{id,email,name,role}, tenant{id,clinic_name}, entitlements{…}}`. Identity + products, no secrets |
| `PATCH` | `/doctor/me` | self-edit the CALLER'S OWN low-risk fields ("Meu Perfil" foundation round; today: `name` only). Body `{name}` (`DoctorMeUpdateIn`, `extra="forbid"` — `email`/`role`/`tenant_id`/`password` in the body are rejected `422` by the schema itself, never silently dropped). Returns the refreshed `DoctorMeOut` (same shape as `GET /doctor/me`) |
| `GET` | `/doctor/appointments` | **proxy** → secretaria `GET /internal/tenants/{tenant_id}/appointments` (§12.1), `X-Internal-Api-Key`, scoped to `principal.tenant_id`. `{"data": [...]}`; query `skip>=0`, `1<=limit<=100`. Unconfigured mesh → `{"data": [], "stub": true}` |
| `GET` | `/doctor/patients` | **proxy** → secretaria `GET /internal/tenants/{tenant_id}/patients` (§12.1) (same auth/scope/fallback as appointments) |
| `GET` | `/doctor/anamneses` | **proxy** → PreCheck `GET /api/v1/doctor/anamneses` (§11.1); tenant-scoped by the forwarded token. `403 secretary_precheck_not_allowed` for a `secretary` (clinical data — see the secretary round note above) |
| `GET` | `/doctor/anamneses/{id}` | **proxy** → PreCheck `GET /api/v1/doctor/anamneses/{id}`; PreCheck enforces the record belongs to the token's tenant/clinic. Same `403` for a `secretary` |
| `POST` | `/doctor/secretaria/hub-token` | mint the tenant-scoped secretarIA **hub token** (§12.2). Gated on the clinic HAVING secretarIA (TASK-093: paid for it at least once, whatever the payment now — `services/secretaria_access.py`; only chosen at signup and never paid = no): `403 secretaria_not_entitled` for a clinic without secretarIA (PreCheck only, or nothing). Before TASK-093: status active/trialing AND secretaria enabled. `200 {hub_token, token_type, expires_in}` |

### 12.1 brain-api → secretaria internal data connection (service-to-service)

The doctor portal's appointments + patients come from `secretaria`, which is **internal-only**
(no browser, no human, no JWT ever reaches it — `auth-jwt-multitenant`). secretaria exposes an
`/internal/*` surface guarded by a shared **`X-Internal-Api-Key`** secret; brain-api calls it
with `SECRETARIA_API_KEY` (`services/secretaria_internal.py`). This is a **third, distinct**
service-to-service shape:

- **vs PreCheck proxy (§11.1):** PreCheck forwards the caller's *brain JWT*; here nothing from
  the caller is forwarded — secretaria has no notion of the user. The acting tenant is carried
  in the **URL path** and filled by brain-api from `principal.tenant_id` (never a client param),
  so a doctor cannot read another tenant's data by forging an id.
- **vs secretaria admin (§11.2):** that uses `X-Admin-Token` / `SECRETARIA_ADMIN_TOKEN` on
  `/admin/*` (a different secret + surface). `SECRETARIA_API_KEY` ≠ `SECRETARIA_ADMIN_TOKEN`.

**Key pairing (deployment invariant):** brain-api `SECRETARIA_API_KEY` **must equal** secretaria's
own `INTERNAL_API_KEY`, byte-for-byte (set both in Easypanel; generate with
`python -c "import secrets; print(secrets.token_hex(32))"`). A random machine secret — it comes
from no external provider. On **either** side empty / mismatched: secretaria's `require_internal_api_key`
rejects with **401** (missing/wrong key) or **403** (server key unconfigured); the key is never logged.
**This same PAIR key now guards both directions** — the billing/auth round added an inbound
`/internal/*` surface on brain-api that secretarIA calls with its `INTERNAL_API_KEY` (§12.2); one
secret, two directions, rotated together via the `*_PREVIOUS` verify window (`docs/key-rotation.md` §2).

**brain-api behaviour (`services/secretaria_internal.py`):** an **unconfigured** mesh degrades, a
**misconfigured** one errors. `SECRETARIA_BASE_URL` **or** `SECRETARIA_API_KEY` unset *here* ⇒ the
list calls fail closed to an empty page `{"data": [], "stub": true}` (the portal still renders) —
**no** upstream call, **no** `500`. If **secretaria's own** key is unset it answers `403`, which
brain-api **also** degrades to that empty page (an unset key on **either** side ⇒ empty page, per
acceptance criterion #1). A genuinely failing upstream — network, secretaria `5xx`, **or** a key
**mismatch** (both sides set but different ⇒ secretaria `401`) — collapses to **`502`** with a
generic detail; secretaria's status/body is never surfaced and a key problem is never mis-reported
as the doctor's own `401`. Routes: `GET /doctor/appointments`, `GET /doctor/patients`.

**secretaria endpoints** (`api/internal.py`, every route `Depends(require_internal_api_key)`):
`GET /internal/tenants/{tenant_id}/appointments` and `.../patients`, each `{"data": [...]}` with
lean per-row schemas (`schemas/internal.py`) that deliberately omit internal Google ids; query
`limit` (`1..200`, default 50) + `offset` (`>=0`).

### 12.2 secretarIA doctor-hub auth — hub token + introspection (billing/auth round)

secretarIA's doctor hub (`api/hub/*`: config, calendar, OAuth) authenticates a bearer
token via `core/subscription.py::verify_subscription_token`. That seam is now REAL
(the MVP fake token is gone):

1. **Mint (brain-api):** `POST /doctor/secretaria/hub-token` (§12 table) mints a
   **purpose-scoped** JWT — claims `{sub: <tenant_id>, scope: "secretaria_hub",
   act: <acting user id>, iat, exp}` (`HUB_TOKEN_EXPIRE_MINUTES`, default 60), signed
   with `SECRET_KEY`. It is **NOT a user JWT**: it has no `role`/`tenant_id` claims, and
   brain-api's own `get_current_principal` rejects any token carrying a `scope` claim.
   No user JWT ever reaches secretarIA.
2. **Present (portal → secretarIA hub):** the portal sends it as
   `Authorization: Bearer <hub_token>` to secretarIA's hub endpoints.
3. **Introspect (secretarIA → brain-api):** secretarIA never validates it locally. It
   calls `POST /internal/secretaria/hub-token/verify` with `X-Internal-Api-Key` (the
   §12.1 PAIR key) and body `{"token": ...}`. brain-api answers
   `{"active": bool, "tenant_id": uuid|null, "professional_id": uuid|null, "agenda_scope": "clinic"|"own", "role": str|null, "is_owner": bool|null, "is_manager": bool|null}`
   where `active` requires ALL of: valid
   signature/expiry/scope, entitlement status `active|trialing`, `secretaria_enabled`.
   The entitlement is re-read LIVE on every introspection — a cancellation locks the
   hub within secretarIA's short positive-cache TTL (`SUBSCRIPTION_CACHE_TTL_SECONDS`,
   default 60s). secretarIA FAILS CLOSED on any error/unconfigured mesh.

   **TASK-093 (2026-11-24, local, supersedes the `active` rule above):** `active` no
   longer depends on the payment. It requires: valid signature/expiry/scope, a live
   non-revoked actor of this tenant on the token's credential version, and a clinic that
   HAS secretarIA — paid for it at least once — whatever its payment now (only chosen at
   signup and never paid = no, review H2 2026-11-25)
   (`services/secretaria_access.py`). A clinic without secretarIA (PreCheck only, or
   nothing) stays `active:false` (and the mint stays `403 secretaria_not_entitled`). The
   answer gains the additive `payment_state`: `paid|overdue|canceled|never_paid`, `null`
   when the token or its user is refused (a valid session of a clinic without secretarIA
   still carries it). Whether the secretary answers PATIENTS is the separate summary
   `GET /internal/tenants/{id}/entitlements` (unchanged). An older secretarIA ignores
   `payment_state` and opens the hub on `active` — risk accepted by the owner, see
   `docs/CHECKPOINT_pagamento_sem_bloqueio_portal.md`.

   `agenda_scope` is read from the current tenant membership named by the token's
   `act` claim. Secretaries receive `"clinic"`. Doctors and managers receive
   `"own"`, including owners. With `"own"` and no current `professional_id`,
   the agenda is empty. Refused or indeterminate tokens receive `"own"`.
   The secretarIA hub enforces this scope on reads and writes.
   `role` / `is_owner` / `is_manager` (TASK-020) are the acting user's role claims, copied
   parse-safe from the TOKEN (not re-read live, unlike `agenda_scope`): a wrong type or a
   missing claim yields `null`, never a 500. secretarIA uses them to gate manager-only
   actions (e.g. the clinic's Pix key and payment settings) and fails closed on `null`.
   Known trade-off (owner-accepted): a manager demoted mid-session keeps manager powers
   until the hub token expires, whereas `agenda_scope` follows the change within the
   cache TTL. Aligning the two is a future task, not a defect of this contract.
   Existing secretarIA versions ignore this additive response key. Deploy this
   producer before the R7 consumer; mutable permissions take effect within its
   positive-cache TTL, including sessions whose tokens predate the role change.

**brain-api inbound `/internal/*` surface** (`api/internal.py`; every route gated by
the PAIR key, fail-closed 403 unconfigured / 401 mismatch, constant-time, never logged;
accepts `SECRETARIA_API_KEY_PREVIOUS` during rotation):

| method | path | notes |
|---|---|---|
| `POST` | `/internal/secretaria/hub-token/verify` | introspection above. Always `200` for an authenticated service caller — refusal is `active:false`, not an HTTP error. Answer also carries `professional_id`, `agenda_scope`, `role`, `is_owner`, `is_manager` and (TASK-093) `payment_state` (see §12.2 step 3). |
| `GET` | `/internal/tenants/{tenant_id}/entitlements` | entitlement summary `{tenant_id, status, active, secretaria_enabled, plan, secretaria_tier, addons, limits}` — the gate data secretarIA's plugin registry consumes (same `is_entitled` semantics, §3.2) |
| `POST` | `/internal/usage-events` | usage ledger (§6.3d) and, for `booked_appointments`, the billing leg (§13.7). Body `{tenant_id, feature, amount, event_id, occurred_at?}` — `feature` must be a catalog `LIMIT_KEYS` id, `amount` `1..10000`, `event_id` (1..128 chars) is the CALLER's own idempotency key (e.g. `"reminder:24h:<appointment_id>"`). **`booked_appointments` is strict** (else `422`): `amount` exactly `1`, `event_id` = `appt:<lowercase uuid>`, `occurred_at` required, timezone-aware (send UTC; another offset is normalised to UTC) and at most 5 min in the future (it is the appointment start). Inserts a `usage_events` row AND increments `entitlements.usage[feature]` in ONE transaction (upserts the entitlement row if missing). `200 {"recorded": true}`; a replay with the same `(tenant_id, feature, amount)` is `200 {"recorded": false}` (no double count). `404 tenant_not_found` (unknown tenant, nothing written). `409 usage_event_conflict` (this `event_id` already exists for a different tenant/feature/amount; nothing touched, the other tenant is never named). **For the caller (secretarIA): `404` and `409` are TERMINAL — never retry them forever; `409` counts as delivered** (TASK-115 SPEC §9). Both apply to every `feature`, not only `booked_appointments`. With delivery on, a new `booked_appointments` row also gets one inline Stripe attempt before the answer (it never changes the answer) |
| `POST` | `/internal/precheck-handoff` | secretarIA → brain-api → PreCheck patient handoff (§12.3). Body `{tenant_id}` + **exactly one** handle: `phone_number` (digits only, `8..15`) **or** `external_id` (UUID, the Portal patient's `MessagePatient.id` — TASK-003 §5.1); both or neither → `422`. Plus the OPTIONAL booking context `patient_name?` / `booked_service?` (both `str|null`, ≤255 chars — FEAT 38). Entitlement-gated: `403 precheck_not_entitled` unless status active/trialing AND `precheck_enabled`. `phone_number` forwards to PreCheck (full status matrix in §12.3); `external_id` opens the Portal patient's session through PreCheck's `/internal/brain-message/open` — **see §12.3.2**; **off by default since 2026-10-19** (`PORTAL_PRECHECK_HANDOFF_ENABLED=false` → `403 precheck_portal_handoff_disabled`, nothing sent upstream). No DB write |

### 12.3 secretarIA → PreCheck patient handoff (`POST /internal/precheck-handoff`)

**Purpose:** when a patient messages a clinic's WhatsApp number and secretarIA
recognizes them (or the flow otherwise needs one), secretarIA calls brain-api to
**pre-seed** a PreCheck session for that patient — a session that already exists the
moment PreCheck's own webhook sees the first message, so PreCheck's usual "figure out
who this is from keyword matching on the first message" bootstrap is skipped entirely.
brain-api does **not** create or store anything for this: it is a single orchestration
hop, entitlement-gated, with no new local state (one leg of three — the sibling legs
live in secretarIA and PreCheck, built independently against this same frozen
contract).

**Hub-and-spoke rationale:** secretarIA **never** calls PreCheck directly. brain-api is
the identity/entitlement **authority** (`auth-jwt-multitenant`,
`stripe-billing-entitlements`) for every tenant in the mesh — secretarIA has no
notion of whether a tenant is entitled to PreCheck, and PreCheck is deliberately never
asked to re-check it (a tenant that loses its PreCheck entitlement must stop getting
seeded sessions the moment brain-api's row says so, with no separate place for that
rule to drift out of sync). brain-api sits at the hub of both spokes it already
maintains — `SECRETARIA_API_KEY` inbound (§12.1/§12.2) and `PRECHECK_INTERNAL_TOKEN`
outbound (§14) — so this handoff reuses both without introducing a third pairwise
service credential.

**Inbound (secretarIA → brain-api):** joins the existing `/internal/*` router
(`api/internal.py`), gated by the SAME pair key as every other route on it
(`X-Internal-Api-Key` = `SECRETARIA_API_KEY`, §12.1/§12.2; fail-closed `403`
unconfigured / `401` mismatch). Body `{"tenant_id": "<uuid>", "phone_number":
"<digits>"}`; `phone_number` must match `^\d{8,15}$` and `tenant_id` must parse as a
UUID, else `422`.

**Two handles since 2026-09-19 (TASK-003 §5.1), exactly one per request.** A patient of the
**Portal** has `wa_id IS NULL` by design, so no phone number can name them; the body therefore
also accepts `external_id` (a UUID — brain-api's `MessagePatient.id`, the same handle
`message_switchboard.send_message` already sends secretarIA as `external_id`). `phone_number`
stopped being a *required field* but did not stop being *mandatory*: a model validator demands
exactly one of the two, so **both → `422`** and **neither → `422`**, and an explicit `null`
counts as absent. The legacy two-field body is byte-for-byte unaffected. **The `external_id`
leg reaches PreCheck through a DIFFERENT route; §12.3.2 says which and why.**

**Optional booking context (FEAT 38):** the body also accepts `patient_name` and
`booked_service` — both `str | None`, default `None`, `max_length=255`, both forwarded
verbatim (no normalization, no truncation) and neither participating in ANY gate here.
`PrecheckHandoffIn` keeps `extra="forbid"`: this widened the KNOWN field set, it did not
relax validation, so a typo'd or not-yet-known field name still `422`s the WHOLE request
— which is the deploy-order constraint spelled out in §12.3.1.

**Entitlement gate (brain-api is the authority — checked BEFORE any upstream call):**
the tenant's local `entitlements` row (`services/entitlements.py::resolve_entitlement`,
same resolution as every other gate in this file) must have `status` in
`active`/`trialing` **AND** `precheck_enabled = true`. Anything else — no row, wrong
status, or the product flag off — is `403 {"detail": "precheck_not_entitled"}`. This
mirrors the pre-TASK-093 `secretaria_not_entitled` gate on `POST /doctor/secretaria/hub-token`
(§12 table) but for the PreCheck product flag instead of secretarIA's. (TASK-093 relaxed only
the hub-token mint to "the clinic has secretarIA, whatever the payment"; this PreCheck gate
is unchanged.)

**Outbound (brain-api → PreCheck, `services/precheck_handoff.py`):** only reached once
entitled. `PRECHECK_BASE_URL` or `PRECHECK_INTERNAL_TOKEN` empty ⇒ `503
{"detail": "precheck_handoff_not_configured"}` — **unlike** the doctor-portal read
proxies (§12.1), an unconfigured mesh here does **not** degrade to an empty/stub
response: a handoff that silently doesn't happen is worse than a loud failure, since
secretarIA has no other way to know the patient's session was never seeded. Otherwise:

```
POST {PRECHECK_BASE_URL}/internal/precheck-handoff
X-Internal-Token: <PRECHECK_INTERNAL_TOKEN>
{"brain_tenant_id": "<tenant_id as string>", "phone_number": "<phone_number>",
 "patient_name": "<patient_name>",     <- present ONLY when supplied (FEAT 38)
 "booked_service": "<booked_service>"} <- present ONLY when supplied (FEAT 38)
```

A context field left unset is **absent from the JSON entirely**, never sent as an explicit
`null`: a caller that supplies neither produces a payload byte-identical to the
pre-FEAT-38 one, which is what makes deploying this hop on its own a no-op. (Both spellings
land as `None` in PreCheck's schema, so this is about keeping the wire minimal and the
pre/post-FEAT-38 payloads identical — not about protecting a stored value; PreCheck's own
write path already refuses to let a `None` overwrite one.)

Note the upstream path is **`/internal/precheck-handoff`**, NOT under `/api/v1` — a
different PreCheck router than the `/api/v1/internal/privacy/*` LGPD leg (§14) that
shares the same `PRECHECK_INTERNAL_TOKEN` credential and `X-Internal-Token` header
shape (`services/privacy.py`'s `_call_precheck` is the precedent this mirrors) but is
otherwise an unrelated surface.

**PreCheck-side contract (frozen; PreCheck implements the receiving side
independently)** — for cross-reference only, brain-api does not own this:

- `POST /internal/precheck-handoff`, header `X-Internal-Token` checked against
  PreCheck's own internal token (must equal `PRECHECK_INTERNAL_TOKEN` byte-for-byte).
- Body `{"brain_tenant_id": "<uuid string>", "phone_number": "<digits>"}`, plus the
  optional `patient_name` / `booked_service` (PreCheck's own FEAT 37, commit `293677e`),
  which it persists into `precheckv2.sessions`. PreCheck's `PrecheckHandoffRequest` is
  **not** `extra="forbid"` — verified by reading that file, NOT inferred from our
  same-named sibling — so forwarding either field to a PreCheck that predates FEAT 37 is
  a silent no-op rather than a break.
- `200 {"status": "seeded"}` — a fresh session was pre-created.
- `200 {"status": "already_active"}` — the patient already had a live session; no-op,
  not an error.
- `404` — no PreCheck clinic is mapped to `brain_tenant_id`.
- `409` — the patient already has a **conflicting** active session (distinct from
  `already_active`: this is a state PreCheck refuses to silently overwrite).
- `503` — PreCheck itself is degraded (e.g. its own upstream dependency down).

**Response mapping (brain-api → secretarIA; upstream body is passed through ONLY on
`200` — every error response is brain-api's OWN generic detail, never PreCheck's raw
body, mirroring `services/secretaria_internal.py`'s no-leak rule):**

| upstream (PreCheck) | brain-api response |
|---|---|
| `200 {"status": "seeded"}` | `200 {"status": "seeded"}` |
| `200 {"status": "already_active"}` | `200 {"status": "already_active"}` |
| `404` | `404 {"detail": "no_clinic_for_tenant"}` |
| `409` | `409 {"detail": "conflicting_active_session"}` |
| `503` | `503` (generic detail) |
| `422` / other `4xx` / `5xx` | `502` (generic detail) |
| network error / timeout | `502` (generic detail) |
| *(pre-upstream)* not entitled | `403 {"detail": "precheck_not_entitled"}` |
| *(pre-upstream)* mesh unconfigured | `503 {"detail": "precheck_handoff_not_configured"}` |

No DB write on this path (brain-api keeps no new state for the handoff itself). Every
outcome is logged structured with `tenant_id` + the outcome — **never** the token, and
— since FEAT 38 — never `patient_name` or `booked_service` either (see §12.3.1).

### 12.3.1 Deploy order for the booking-context fields (FEAT 37–40)

This endpoint is the **strict hop** of the mesh, so extending its body is an ordered
operation, not a free-form change (skill: `frozen-contract-migration`). The chain and its
mandatory order:

```
DDL in precheckv2  ->  PreCheck (FEAT 37: accepts + persists)
                   ->  brain-api (FEAT 38: accepts + forwards)   <- this repo
                   ->  secretarIA (FEAT 39: starts SENDING)
                   ->  n8n (FEAT 40: reads the columns)
```

**FEAT 39 must never ship before FEAT 38 is live.** `PrecheckHandoffIn` is
`extra="forbid"`, so a secretarIA that sends `patient_name` to a brain-api that doesn't yet
know it gets a `422` on the ENTIRE handoff — including the already-shipped trigger that
needs neither field. secretarIA swallows that into `HandoffOutcome.UNAVAILABLE`, so the
symptom is a previously-working handoff going silently dead, **indistinguishable from an
infrastructure outage**. That symptom, on a flow that used to work, means this order was
violated. FEAT 38 itself may ship at any point in between: both fields are optional and
nothing forwards them until secretarIA opts in.
Per-leg status, verification and pending steps: `docs/CHECKPOINT_precheck_handoff_context.md`.

**PII.** `patient_name` is the first patient-identifying free text this path has ever
carried. It must appear in no log line here — not on success, not in a warning, not inside
an exception rendered into one. `booked_service` is held to the same bar for lack of any
operational reason to log it. `services/precheck_handoff.py` logs `tenant_id` + outcome
only, and `tests/test_precheck_handoff.py::test_context_never_reaches_a_log_line` fails if
either value reaches a logger call (asserting on the recorded call args — structlog's
`PrintLoggerFactory` bypasses stdlib logging, so `caplog` cannot see these lines).

### 12.3.2 `external_id` (a Portal patient) — the Portal leg

> **Off by default since 2026-10-19** — founder's decision, binding: "secretarIA and PreCheck
> share the patient Portal and nothing else (for now)". With `PORTAL_PRECHECK_HANDOFF_ENABLED`
> false (the default) this leg answers `403 precheck_portal_handoff_disabled` right after the
> entitlement gate and calls nothing upstream; secretarIA maps every `403` to `NOT_ENTITLED`, its
> silent no-op. A Portal patient's pre-consult opens only when they go to PreCheck (a
> `produto=precheck` link → `_open_if_precheck`, or a message in that tab). The `phone_number`
> leg is unaffected. Everything below describes the leg as it runs when the setting is on.

Added 2026-09-19 as a validated `501` (TASK-003 §5.1); **closed 2026-09-20 (TASK-004)**. The
`501` no longer exists and is unreachable from any valid body (pinned by
`tests/test_precheck_handoff.py::test_501_is_unreachable_from_every_valid_body`).

A Portal patient is `wa_id IS NULL` by design, so `phone_number` cannot name them and
PreCheck's `POST /internal/precheck-handoff` — which requires `phone_number` matching
`^\d{8,15}$` — cannot serve them. TASK-003 stopped there because the only other candidate,
`POST {PRECHECK}/internal/brain-message/inbound`, is the **inbound** route and that task could
not read the PreCheck repo to learn what a null `text` does.

**What reading it established** (TASK-004): `inbound` with an empty `text` is safe only while
the session is at `INIT`, where PreCheck's `_open` writes a `"patient"` line just `if text:`.
Past `INIT` the same body reaches its `_turn()`, which asks the questionnaire agent to classify
a message nobody wrote and can SAVE an answer as if the patient had given it — and that state
is the ordinary case, not an edge one: a patient who opened the pre-consult tab before booking
is already `ACTIVE`. So `inbound` was never the right route.

**The route this leg calls instead:**

```
POST {PRECHECK_BASE_URL}/internal/brain-message/open
Header: X-Internal-Token: <PRECHECK_INTERNAL_TOKEN>   (same credential as the WhatsApp leg)
Body:   { "tenant_id": "<uuid>", "session_ref": "<handle>", "patient_name"?: "<str>" }
→ 200 { "status": "awaiting_consent", ... }   session was INIT; welcome + LGPD written
→ 200 { "status": "exists", ... }             already started; NOTHING written
→ 404 / 503                                   no clinic for tenant / no active flow
```

It never calls PreCheck's agent, never writes a patient line, and writes nothing at all past
`INIT` — so retrying it is free.

**Mapping back onto this contract.** `awaiting_consent → seeded`, `exists → already_active`,
so `PrecheckHandoffOut` keeps its two-value `Literal` and secretarIA branches once rather than
per channel. A `200` whose `status` is neither word is a `502`, never a guess. Every other
status maps exactly as the WhatsApp leg's (§12.3): `404 → 404`, `503 → 503`, anything else or
a network error → `502`.

**`booked_service` is NOT forwarded on this leg.** PreCheck's opening route does not declare
it and its request model is `extra="forbid"`, so sending it would be a `422` from a service
working perfectly (`frozen-contract-migration`). `patient_name` IS forwarded — FEAT 40 uses it
so the patient is not asked their name twice. Widening the opening route to accept
`booked_service` is a PreCheck-side change, recorded in `tasks/TASK-004/TASK.md`.

**Synchronous, unlike the auto-greeting.** `message_switchboard.open_conversation` is
fire-and-forget because nothing consumes its result; this leg is awaited because secretarIA
sends the pre-consult invitation ONLY on `seeded`/`already_active`, so a status invented before
the upstream answered would invite a patient to a questionnaire that may not exist.

**Deploy order.** PreCheck must carry `/internal/brain-message/open` **before** a brain-api
that calls it; an older PreCheck answers `404`, which this leg maps to `404 no_clinic_for_tenant`
— indistinguishable from a real mapping problem. The `501` it replaces was permanent, so no
caller retried it, and there is no in-flight state to migrate.

---

## 13. Billing — Stripe (billing/auth round; `stripe-billing-entitlements`)

Three concerns, never conflated: **entitlement** = the local `entitlements` row (§3;
reads never call Stripe); **billing** = Stripe (checkout, portal, subscriptions);
**metering** = the `usage_events` ledger (§6.3d), of which `booked_appointments` is billed through
a Stripe Meter (§13.7). On the billing path, the **webhook is
the ONLY writer** of `plan/status/addons/limits/period_*` — the client never says what
it paid. (The admin PATCH §11 remains the manual/pre-Stripe override path.)

Price ids are per-environment (`STRIPE_PRICE_MAP`: catalog id → price id); the catalog
(§3.2) stays the single source of WHAT is sellable. Stripe API calls are async httpx,
form-encoded; the `stripe` SDK is used solely for webhook signature verification.

| method | path | notes |
|---|---|---|
| `POST` | `/billing/checkout` | tenant JWT (`require_tenant`). Body `{plan, addons?: [...]}` — catalog ids only (`tenant_id` stamped into `metadata`; existing `stripe_customer_id` reused). A **monthly** plan: `mode=subscription` Checkout Session with `subscription_data.metadata.tenant_id` and flexible billing mode. The **yearly** plan (`billing.needs_server_side_subscription`): `mode=setup` (card capture only) with `metadata.kind=existing_tenant_setup` + `metadata.catalog_ids`; the webhook creates the subscription (§13.1). `200 {url}`. `422` unknown/unassignable plan or unknown addon (plan-implied addons are silently dropped — the combo already charges for them); `503 billing_not_configured` / `price_not_configured:<id>` (also `<plan>_metered_appointments`); `502` Stripe failure |
| `GET` | `/billing/pending-payment` | tenant JWT, billing managers only (`403 billing_role_required` / `test_tenant_billing_disabled`). `200 {"pending": {"url", "expires_at"} \| null}`: Stripe's hosted invoice page while the first charge of a subscription is still payable (23 h, TASK-115). Read live from Stripe; any Stripe failure answers `null`. `POST /billing/checkout` answers `409 payment_pending` during that window |
| `POST` | `/billing/portal` | tenant JWT. Opens the Billing Portal for the tenant's `stripe_customer_id`. `200 {url}`; `409 no_billing_account` before first checkout; `503`/`502` as above |
| `POST` | `/webhooks/stripe` | **public + signature-verified** (`Stripe-Signature` HMAC over the RAW body; unset `STRIPE_WEBHOOK_SECRET` fails CLOSED `400`). Idempotent per `event.id` (§6.3b) — replay ⇒ `200 {"received": true, "duplicate": true}`, no re-apply. The marker + mutation commit in ONE transaction; an apply error 500s so Stripe redelivers |

### 13.1 Webhook → entitlement recompute (the sole billing writer)

| event | effect on the tenant's `entitlements` row |
|---|---|
| `checkout.session.completed` | link `stripe_customer_id` + `stripe_subscription_id` (tenant from `metadata.tenant_id`/`client_reference_id`). Plan/status recompute rides the sibling `customer.subscription.*` events. **One live subscription per clinic:** when `metadata.kind=existing_tenant` and the row already links a DIFFERENT subscription that Stripe still reports `active`/`trialing`/`past_due`, the new one is canceled (`DELETE /v1/subscriptions/{id}`), the row is not touched and ERROR `duplicate_subscription_canceled` asks for a manual refund of its first payment; a Stripe failure = not acked, Stripe redelivers. With `metadata.kind=existing_tenant_setup` (yearly plan, TASK-115) it instead CREATES the subscription from the saved card under the row lock (`billing._apply_tenant_setup_checkout`): selection re-derived from `metadata.catalog_ids`; an earlier subscription carrying this `checkout_session_id` is reused; `Idempotency-Key: tenant-sub-{session_id}`; no trial. `422` selection = acked, nothing created; `503 price_not_configured` / `502` = not acked, Stripe redelivers; another live subscription (local status, or Stripe's answer for the linked id) = nothing charged, ERROR `tenant_setup_checkout_blocked` |
| `customer.subscription.created` / `.updated` | ignored when it names another subscription while the linked one is alive (local status, or Stripe's answer when the status is not live yet), when its subscription was already deleted or the event is older than the last one applied, and when the row is `canceled` for that same id. Exception to the last one: a subscription never applied to the row (no `stripe_subscription_event_order` record — a re-subscription whose `checkout.session.completed` arrived first) that Stripe reports `active`/`trialing`/`past_due` is applied (a Stripe failure = not acked, Stripe redelivers). Otherwise **full recompute**: items' price ids → catalog ids (one plan + N add-ons; add-on `quantity` scales its additive limit grants); `compute_entitlement_state` writes plan, products, full-keyset `addons`/`limits`; Stripe status maps `active/trialing/past_due/canceled/unpaid` → same (`unpaid` since TASK-093; not live), anything else → `inactive` (fail closed); `period_start/end` from `current_period_*` (top level, else the items — both Stripe shapes), plus `trial_start/end` and `stripe_metered_prices` (§6.3). Unknown price ids are logged + ignored; a subscription with NO recognized plan updates status/period only (never guesses a plan) |
| `customer.subscription.deleted` | `status=canceled`, **both product flags off** (billing-managed access ends with the subscription; admin PATCH can manually re-enable) |
| `customer.subscription.trial_will_end` | after a row-locked re-read + a LIVE `GET /v1/subscriptions/{id}` verify, schedules a Stripe `cancel_at` (using the LIVE `trial_end`) for a secretarIA-bearing subscription still genuinely trialing that never activated, stamping `cancel_scheduled_at`; no-op once hardened/already scheduled/plan doesn't enable secretarIA/not still trialing locally OR live (§13.6) |
| `invoice.payment_failed` | `status=past_due` (tenant resolved by `customer` id); no change when `billing_reason=subscription_create` — a declined first invoice leaves the subscription `incomplete` and mails the gestores the payment page (`services/pending_payment.py`) |
| `invoice.paid` | `past_due` recovers to `active` |

Tenant resolution order: our own `metadata.tenant_id` (stamped at checkout — the
trusted link) → `client_reference_id` → lookup by `stripe_customer_id`. An
unresolvable event is marked processed + logged (redelivery cannot do better).

### 13.2 Product gates ripple automatically

The webhook writing `precheck_enabled`/`secretaria_enabled` is immediately visible to:
`GET /entitlements` (§3.1 — the portal's product cards), the PreCheck SSO gate (§10 —
`403 precheck_not_entitled`), the hub-token mint + introspection (§12.2 —
`secretaria_not_entitled` / `active:false`), and `is_entitled` tier/add-on gates (§3.2).
No cache sits between the row and any gate.

### 13.3 secretarIA per-appointment pricing + subscription trial (TASK-115)

Two purchase-time behaviors, both implemented ONCE in `services/billing.py`. The purchase
paths — `create_checkout_session` (§13, the authenticated tenant upsell: `mode=subscription`,
or `mode=setup` for the yearly plan) and the cold signup (§15.1, whose Checkout Session is
`mode=setup` and whose SUBSCRIPTION is created server-side by
`_create_subscription_for_signup` at webhook time) — do not share a request builder, because
Stripe rejects `line_items` and `subscription_data` in setup mode. What they DO share is the
price list itself: `_selection_price_items` is the one builder of the ordered
`(price_id, quantity)` pairs a validated selection implies, projected two ways —
`_append_checkout_line_items` (`line_items[i]`, Checkout) and `_append_subscription_items`
(`items[i]`, `POST /v1/subscriptions`). So the paths can never disagree about WHAT is billed.

- **Flat price + one metered price.** Every secretarIA plan (`secretaria_basico`,
  `secretaria_anual`, `complete_clinic_combo`) is sold as its flat price
  (`STRIPE_PRICE_MAP[{plan_id}]`) plus the per-booked-appointment price
  (`{plan_id}_metered_appointments`, no `quantity` field). Order: plan, add-ons, metered.
  `validate_selection` requires BOTH (`503 price_not_configured:{plan_id}` or
  `:{plan_id}_metered_appointments`): without the second, appointments would pile up in the
  ledger and never be invoiced. All metered prices feed the same Stripe Meter.
- **Legacy companions.** `{plan_id}_metered_patients` / `_metered_professionals` /
  `_metered_reminders` stay parseable and reverse-mappable, so a subscription from the
  superseded fully-metered model still resolves to its plan, but they are never attached to a
  new subscription and never replace the flat price. Such subscriptions carry no
  appointment price, so their appointments are not billed (§13.7). The single
  `{plan_id}_metered` key is ignored.
- **Plan evidence on the webhook.** A flat item, a `_metered_appointments` item or a legacy
  companion each prove the plan (`_plan_id_from_metered_companion`), never an add-on. If one
  subscription evidences both monthly and yearly, yearly wins (`_preferred_secretaria_plan`,
  logged).
- **Flexible billing mode and API version.** Every subscription brain-api creates asks for
  `billing_mode[type]=flexible` (`FLEXIBLE_BILLING_MODE`; under `subscription_data` on a
  subscription-mode session): the signup webhook, the test-window restart and the yearly
  setup flow. Every request pins `Stripe-Version` = `STRIPE_API_VERSION`
  (`2025-07-30.basil`). In that version the billing period lives on each item:
  `subscription_period` takes the top-level pair when present, else the item that renews
  first. The webhook endpoint's own API version is a Stripe Dashboard setting.
- **Yearly plan.** A yearly flat price and a monthly metered price cannot share a
  subscription-mode Checkout Session, hence `mode=setup` + server-side creation (§13.1).
- **Adding secretarIA to a live subscription** (add-product) always sells the monthly plan and,
  because it has a flat item, is prorated and charged at once (`proration_for_items` →
  `always_invoice`).
- **Yearly subscriptions are "talk to us"** (TASK-115 review H1). When the live subscription
  has any non-monthly item — `price.recurring.interval != "month"`, or a price id that
  reverse-maps to a catalog plan with `interval != "month"` (`billing.has_non_monthly_item`) —
  `POST /billing/add-product` (preview AND confirm) and `POST /billing/precheck/upgrade`
  answer `409 subscription_shape_unsupported`; no preview, no update reaches Stripe.
- **Price map uniqueness.** Each `{plan_id}_metered_appointments` price id must not be used by
  any other key of `STRIPE_PRICE_MAP`; otherwise the map is rejected at parse time (the error
  names the keys, never the price id). Older keys are not checked against each other.
- **Stripe error logs.** `stripe_api_error` logs Stripe's `error.message` with Stripe object
  ids (`cus_`, `price_`, `sub_`, `pm_`, `seti_`, `cs_`, `si_`, `in_`, `pi_`) and e-mail
  addresses masked; `StripeApiError.message` keeps the raw text for the callers that match on it.
- **Connection trial.** Eligibility is checked when the signup webhook retrieves the
  saved card. Each card fingerprint, normalized e-mail and normalized phone can claim
  one connection trial. A past claim or unavailable card fingerprint leaves signup
  unpaid and requires an explicit paid checkout. For the combined plan, secretarIA
  activates during the connection trial and PreCheck activates after payment.
- **Authenticated checkout.** All selections are paid. A durable four-per-minute
  budget applies per tenant, and identical requests share a Stripe idempotency key
  for two minutes.
- **PreCheck tier upgrade.** A higher tier starts a new paid cycle with a credit for
  unused time on the prior plan. Stripe must confirm the invoice payment before the
  new quota is saved. An active subscription with automatic collection is required.
  This endpoint refuses tier reductions.
- **Webhook ordering.** Subscription creation and updates use the signed Stripe
  event timestamp. A recorded deletion prevents delayed events from reactivating
  that subscription. Same-second updates are reconciled against the live subscription.

### 13.4 Charge hardening — ending a trial early on activation

`services.billing.harden_charge(session, tenant)`: once a tenant's onboarding reaches
`ativo` (§16.1), a subscription still sitting in its Stripe trial no longer needs the
grace period the trial exists to cover. Reads the entitlement with `session.get(...,
with_for_update=True, populate_existing=True)` — a row lock (no-op on SQLite, real on
Postgres) that serializes against a concurrently-applying `trial_will_end` webhook event
locking the SAME row (§13.6): whichever of the two gets there first commits its marker
before the other's own locked re-read proceeds, so neither can ever act on a stale
pre-commit snapshot of the other. Only acts when the (freshly re-read) entitlement
carries a `stripe_subscription_id` AND `status == "trialing"`; posts `POST
/v1/subscriptions/{id}` `{trial_end: "now", proration_behavior: "none", cancel_at: ""}`,
then stamps `entitlements.charge_hardened_at` (§6.3) AND resets `cancel_scheduled_at` to
`None` in the same commit — idempotent, a no-op once `charge_hardened_at` is already set.
The `cancel_at: ""` unconditionally CLEARS any Stripe-side scheduled cancellation (a no-op
when none was scheduled) — the counterpart of the `trial_will_end` handler's `cancel_at`
scheduling (§13.6): if that handler already scheduled a cancellation before this tenant
activated, activation must clear it on the Stripe side too, not just guard against future
redeliveries locally. A Stripe failure is caught, logged, and returns `False` without
raising (the ativo transition itself is not rolled back). Called from exactly one place:
`services/onboarding_sync.py::refresh_config_status`, immediately after it flips a tenant
to `ativo`.

### 13.5 Catalog limit keys (metering only, no quota)

`services/catalog.py::LIMIT_KEYS` carries FOUR metering-only keys of secretarIA:

- `LIMIT_BOOKED_APPOINTMENTS = "booked_appointments"` (TASK-115) — one event per appointment
  booked by the secretary; the only one the current prices bill (§13.7). It is NOT in
  `services/usage.py::_METER_EVENT_SETTINGS`: it has its own delivery pipeline.

- `LIMIT_BILLABLE_PATIENTS = "billable_patients"` — distinct (professional, patient)
  pairs billed this month; secretaria's `run_patient_usage_metering` cron (out of this
  repo) is the caller.
- `LIMIT_ACTIVE_PROFESSIONALS = "active_professionals"` — monthly metered headcount
  of the superseded fully-metered model (§13.3, legacy price only); a sibling change
  in secretarIA's own repo emits `feature="active_professionals"` from its cron. NOT the
  same concern as the pre-existing `LIMIT_PROFESSIONALS = "professionals"` key: that one
  is the QUOTA (how many may be configured on the calendar, a plan/add-on grant); this
  one is the BILLED COUNT (how many were active this month, what Stripe actually charges
  for).
- `LIMIT_REMINDERS = "reminders"` — monthly metered count of 24h/1h appointment reminder
  sends that fall OUTSIDE the WhatsApp 24h customer-service window (billable HSM
  template sends), billed only by the superseded fully-metered model (§13.3, legacy price)
  alongside `billable_patients`/`active_professionals`; secretarIA's reminders plugin (a
  CORE capability on every plan, gated on subscription activity rather than this limit)
  emits `feature="reminders"` from its send path. Retires the old `secretaria_bronze_1`
  flat-fee 200/month reminders quota (2026-07-22), which was already unenforced anywhere
  in code.

Plan base limits stay `0` (unlimited-by-quota) for all four. The three older keys exist
purely so `POST /internal/usage-events` (§12.2) accepts `feature:
"billable_patients"` / `feature: "active_professionals"` / `feature: "reminders"` (422
otherwise) and so `services/usage.py`'s best-effort Stripe meter-event forward (only a LEGACY
subscription has a price that bills it; see also
`STRIPE_METER_EVENT_BILLABLE_PATIENTS` / `STRIPE_METER_EVENT_ACTIVE_PROFESSIONALS` /
`STRIPE_METER_EVENT_REMINDERS`, §7) has a validated feature id to key off per feature
(`services/usage.py::_METER_EVENT_SETTINGS` maps feature → the Settings attribute
holding its Stripe Meter `event_name`).

### 13.6 Trial-expiry cancellation (`trial_will_end` → `cancel_at`)

A subscription whose trial expires without the tenant ever reaching `ativo` (Meta never
approves WhatsApp Coexistence) must be CANCELLED at trial end instead of silently
charged. `apply_stripe_event`'s `customer.subscription.trial_will_end` branch handles
Stripe's own pre-expiry warning event (fired ~3 days before `trial_end` by default) by
scheduling a NATIVE Stripe cancellation rather than brain-api tracking the deadline
itself. The design went through an adversarial-review hardening pass — the ordering
below (cheap check → lock → plan scope → live verify → act) is deliberate, cheapest/
local checks first:

1. **Cheap short-circuit (event payload, no I/O).** `obj.get("status") == "trialing"` on
   the EVENT's own embedded subscription object. Stripe fires `trial_will_end` in TWO
   situations: the normal ~3-day pre-expiry warning, AND immediately whenever a trial is
   ended right now (`trial_end="now"`) — exactly what `harden_charge` does on
   activation; the immediate-end firing reports a non-`"trialing"` status here. This is
   NOT the authoritative check (an unverified assumption about what Stripe embeds in the
   payload) — it exists purely to skip most stale firings for free, before paying for a
   row lock or a live Stripe call.
2. **Row-locked re-read.** `session.get(Entitlement, ..., with_for_update=True,
   populate_existing=True)` — the SAME lock `harden_charge` (§13.4) takes on this row.
   Locking here serializes the two critical sections: a `trial_will_end` redelivery
   racing `harden_charge`'s own `trial_end="now"` firing of THIS SAME event type can
   never be evaluated against a pre-harden snapshot — it blocks until harden's commit
   lands, then sees `charge_hardened_at` already set. FOR UPDATE is a no-op on SQLite
   (tests unaffected), real row-locking on Postgres.
3. **Local guards, evaluated on the FRESH locked state:** `status == "trialing"`;
   `charge_hardened_at is None` (tenant hasn't activated); `cancel_scheduled_at is None`
   (idempotency — a cancellation is already scheduled, so a redelivery is at most a
   harmless no-op and the redundant Stripe call is skipped); `stripe_subscription_id`
   present.
4. **Plan scope — secretarIA-bearing plans only.** `catalog.get_plan(ent.plan)` must
   resolve to a plan with `.secretaria = True`. Coexistence-conditional billing applies
   ONLY to plans that enable the secretarIA product: a PreCheck-only plan has no
   WhatsApp/Coexistence component and structurally can never reach `ativo`
   (`harden_charge` fires only from secretarIA onboarding) — without this gate, a
   happily-paying PreCheck customer's trial would get auto-cancelled at trial end. An
   unresolved plan (`None`) is treated the same way: fail toward charging a possibly-
   legit subscription, never toward killing one.
5. **Live-subscription verification (the ONE Stripe read in this module).** `GET
   /v1/subscriptions/{id}` (`_stripe_get`, a GET counterpart of `_stripe_post`, same
   503/502 mapping) — schedules ONLY when the LIVE `status == "trialing"` AND the LIVE
   `trial_end` is more than one hour out; the CANCEL uses the LIVE `trial_end`, never the
   event's. This covers the residual hole step 1-3 cannot: `harden_charge`'s Stripe call
   can SUCCEED while its own DB commit then FAILS (e.g. a connection drop) — the local
   markers would stay `None` even though the trial already ended on Stripe's side. The
   live object is the authority; nothing here trusts what the event payload claims.
6. **Schedule.** `POST /v1/subscriptions/{id}` `{cancel_at: <LIVE trial_end>,
   proration_behavior: "none"}`, then stamps `entitlements.cancel_scheduled_at` (§6.3).
7. **Propagate, don't swallow.** Deliberately NO try/except anywhere in this branch
   (neither around the GET nor the POST) — unlike `harden_charge`'s fail-soft (which has
   another retry trigger: the next config-status refresh), this handler has NO other
   trigger point. A failure here PROPAGATES so the webhook route 500s (`api/billing.py`
   already documents apply-errors → 500) and Stripe redelivers on its own ~3-day retry
   schedule, matching this event's lead time. The `ProcessedStripeEvent` marker commits
   ONLY together with the mutation (§6.3b) — an aborted apply leaves neither committed,
   so the redelivery reprocesses cleanly rather than being seen as an already-applied
   duplicate.
8. **What actually revokes access.** This handler never revokes anything itself — when
   the scheduled `cancel_at` fires, Stripe emits `customer.subscription.deleted`, and the
   EXISTING handling (§13.1: `status=canceled`, both product flags off) performs the
   entitlement revocation, same as any other cancellation.
9. **Clearing.** `harden_charge` (§13.4, also row-locked) clears both the Stripe-side
   `cancel_at` and the local `cancel_scheduled_at` marker if the tenant activates after a
   cancellation was already scheduled.

**Markers do not survive a resubscription.** `apply_stripe_event`'s
`_reset_markers_if_subscription_changed` resets BOTH `charge_hardened_at` and
`cancel_scheduled_at` to `None` whenever an incoming, non-null `stripe_subscription_id`
DIFFERS from the one already stored (checked in both the `checkout.session.completed` and
the `customer.subscription.created`/`.updated` branches, wherever a subscription id gets
linked) — a redelivery of the SAME id changes nothing. The markers describe the lifecycle
of the SUBSCRIPTION they were applied to, not the tenant: without this reset, a tenant's
SECOND subscription (cancel → resubscribe) would inherit the first one's markers,
permanently disabling both `harden_charge` and this handler for that tenant — the new
trial would run out completely unprotected and the tenant would simply get charged
whether or not it ever activated (empirically confirmed during this round's adversarial
review).

### 13.7 Per-appointment usage delivery (`services/meter_delivery.py`, TASK-115)

`usage_events` is the source of truth; Stripe is a write-only sink fed from it. A
`booked_appointments` row is written `pending` and leaves that state once, to `sent` or
`skipped`. Two ways out, both through `deliver_one`: one inline attempt right after the
commit (`deliver_now`, never raises) and the sweep (`meter_delivery_loop`, started by
`main.py::lifespan` every `USAGE_METER_SWEEP_SECONDS`). Both are no-ops unless
`USAGE_METER_DELIVERY_ENABLED`.

**Decision (`decide`, first match wins).**

| outcome | reason | when |
|---|---|---|
| skip | `test_tenant` | test clinic, or the tenant is gone |
| skip | `no_customer` | no entitlement row or no `stripe_customer_id` |
| skip | `no_metered_price` | `booked_appointments` not in `stripe_metered_prices` |
| skip | `subscription_dead` | entitlement status `canceled` |
| skip | `too_old` | the timestamp to send is more than 35 days old |
| wait | `subscription_inactive` | status `inactive` (Stripe incomplete/paused) |
| skip | `in_trial` | `occurred_at` inside `[trial_start, trial_end)` |
| wait | `meter_not_configured` | `STRIPE_METER_EVENT_BOOKED_APPOINTMENTS` unset |
| send | | otherwise (`active`, `trialing` outside the window, `past_due`, `unpaid`) |

A row with `stripe_send_started_at` set (a send whose outcome is unknown) is skipped
`needs_reconciliation` when either it is not skipped by a rule above and the mark is older
than 23 h (Stripe only dedups an identifier for about 24 h, so a resend could bill twice), or
the rule above says `too_old` (whatever the mark's age: it may already have been counted).
So `too_old` is only ever stored for a row with no unknown-outcome send. A `wait` keeps the
row `pending` (reason logged, not stored). `no_metered_price` on a clinic with secretarIA
enabled and `active` logs WARNING `meter_event_no_metered_price` (it should have been
metered); other skips log INFO `meter_event_skipped`.

**What is sent** (`POST /v1/billing/meter_events`): `event_name`, `identifier` = the event id,
`timestamp` = `occurred_at` clamped to `[created_at - 34 days, created_at]` (stored values
only, so every retry is byte-identical), `payload[stripe_customer_id]`, `payload[value]=1`,
with `Idempotency-Key: meter-<id>`. Before the call the row is leased (attempts + 1, next try
pushed, committed); on Postgres a second worker skips a locked row. Backoff: 1, 5, 15, 60
minutes, then every 6 h; ERROR log from the 10th attempt. A "duplicate identifier" answer
counts as `sent`.

---

## 14. LGPD privacy orchestration — role `admin`

Full design rationale (why three separate databases need an orchestrator, idempotency,
partial-result/retry semantics, erase-vs-anonymize per service) lives in
`docs/cross-db-erasure.md`. This section is the contract summary.

Every route here is gated by `require_role("admin")` at the router level (mirrors
§11) — a non-admin brain JWT gets `403` before any handler runs. There is no tenant
scoping: an admin can act on any subject in any tenant (the LGPD data-subject-request
use case can name any patient/user in the mesh).

| method | path | notes |
|---|---|---|
| `POST` | `/admin/privacy/erasure` | Cross-database erasure ("right to be forgotten"). Idempotent — a second run on an already-erased subject yields zero counts and still `200 completed` |
| `POST` | `/admin/privacy/export` | Cross-database export (data portability). Response carries the full aggregated bundle per service; the persisted audit row does NOT |

**Request body** (both routes, identical shape)
```json
{ "subject_type": "patient", "email": null, "wa_id": "5511999999999", "tenant_id": "2b9a…uuid", "confirm": true }
```
| field | type | rules |
|---|---|---|
| `subject_type` | enum | required; `patient` \| `user` |
| `email` | string \| null | required if `subject_type="user"`; optional additional identifier if `subject_type="patient"` |
| `wa_id` | string \| null | required if `subject_type="patient"`; ignored for `user` |
| `tenant_id` | uuid \| null | required if `subject_type="patient"`; ignored for `user` |
| `confirm` | bool | must be `true` — checked in the route (mirrors the secretaria reset guard, §11.2); `false`/missing → `400` BEFORE any local or upstream work |

A subject-combo violation (`user` with no `email`; `patient` missing `wa_id`/`tenant_id`)
is `422`. `subject_type="user"` targeting a platform `admin` user is refused
`409 admin_cannot_be_erased` (erasure only) — an admin account can never be wiped
through this path.

**Response `200`** (both routes)
```json
{
  "status": "completed",
  "brain": { "erased": { "users": 1, "demo_requests": 2 } },
  "secretaria": { "erased": { "patients": 1, "conversations": 4, "messages": 37, "appointments": 2 } },
  "precheck": { "erased": { "anamneses": 1 } },
  "request_id": "c1d2…uuid"
}
```
| field | type | notes |
|---|---|---|
| `status` | string | `completed` \| `partial` — `partial` if any upstream leg failed or was unconfigured; still `200`, never an HTTP error. The caller retries (idempotent) |
| `brain` | object | brain-api's own leg: erasure counts, or (export) the collected bundle |
| `secretaria` | object | secretaria's own JSON body, or `{"status": "failed" \| "skipped_unconfigured" \| "not_applicable"}` |
| `precheck` | object | precheck's own JSON body, or `{"status": "failed" \| "skipped_unconfigured"}` |
| `request_id` | uuid | the persisted `privacy_requests.id` (§6.3c) |

`secretaria`'s `not_applicable` marker is specific to that service: secretaria has no
notion of a brain "user" (only patients keyed by `wa_id` within a tenant, §12.1), so a
`subject_type="user"` request has nothing to send it — this is expected, NOT a
configuration problem, and does not flip `status` to `partial`.

### 14.1 Upstream contract (fixed — the other two services implement the receiving side)

- **secretaria** — `X-Internal-Api-Key` = `SECRETARIA_API_KEY` (the SAME pair key as
  §12.1), base `SECRETARIA_BASE_URL`:
  - `GET /internal/privacy/tenants/{tenant_id}/subjects/{wa_id}/export` → `200` bundle.
  - `DELETE /internal/privacy/tenants/{tenant_id}/subjects/{wa_id}` → `200
    {"erased": {"patients": n, "conversations": n, "messages": n, "appointments": n}}`.
  - Only called when the subject carries BOTH `wa_id` and `tenant_id` (i.e.
    `subject_type="patient"`); otherwise `not_applicable` (no network call).
- **precheck** — `X-Internal-Token` = `PRECHECK_INTERNAL_TOKEN` (a NEW, separate service
  credential — distinct from the forwarded-brain-JWT proxy pattern of §11.1), base
  `PRECHECK_BASE_URL`:
  - `POST /api/v1/internal/privacy/export {"email": str|null, "patient_phone": str|null}`
    → `200` bundle.
  - `POST /api/v1/internal/privacy/erase` (same body) → `200 {"erased": {...counts...}}`.
  - Always called for both subject types (`email` and/or `patient_phone`=`wa_id`, at
    least one is always present per the request validation above).

Either leg being unset locally (`SECRETARIA_BASE_URL`/`SECRETARIA_API_KEY` or
`PRECHECK_BASE_URL`/`PRECHECK_INTERNAL_TOKEN`) degrades that leg to
`skipped_unconfigured` — the rest of the orchestration still runs, and `status`
becomes `partial`. A genuinely failing upstream (network error, 4xx/5xx) degrades to
`{"status": "failed"}` the same way — no upstream response body is ever surfaced
(no leak), and no leg failure raises an HTTP error of its own.

### 14.2 Audit trail

`services/privacy.py` persists exactly ONE `privacy_requests` row (§6.3c) per
invocation, whose `result` stores counts + per-service status only — never the raw
identifier or (for export) the collected data itself. Each erasure additionally logs
`privacy_erasure_executed` at **WARNING** with the acting admin's `user_id`,
`subject_type`, and `subject_hash` — NEVER the raw email/wa_id (`docs/cross-db-erasure.md`
"identifiers only as sha256" rule).

---

## 15. Cold signup — self-serve pay-and-provision (public, no human in the loop)

> **Register-at-first-card update (2026-07-21, `docs/CHECKPOINT_register_at_first_card.md`).**
> The writer split below REPLACES the old "webhook is the sole writer" invariant. The
> lead now becomes a full tenant + owner user (**real, self-chosen password**) + INERT
> entitlement the instant the first card is submitted, so the owner can log back in from
> any device afterwards regardless of whether they finish the wizard or pay. The Stripe
> webhook only ACTIVATES that inert entitlement. This vertical originally shipped in
> migration `0006` (2026-07-16); `docs/CHECKPOINT_onboarding_multiprofessional.md` covers
> the earlier `signup_intents.intake` addition. **No migration** was needed for the split
> (`signup_intents.tenant_id` was already nullable; the inert entitlement uses existing
> `entitlements` defaults).

The bridge from a public "stranger fills a form" lead to a paying, logged-in tenant, with
**no admin/human step**. `services/signup.py` is authoritative; `api/public_signup.py`
exposes three UNAUTHENTICATED, rate-limited routes (`SIGNUP_RATE_LIMIT_PER_MIN`, one
shared `SlidingWindowLimiter` bucket across all three — same in-process/fail-open
machinery as §5). **Two writers, split by concern** (this replaces the old single-writer
rule): `register_signup` is the SOLE writer of the Tenant + owner User + inert Entitlement
(at the first card); `provision_tenant_from_intent` (the Stripe webhook apply path) is the
SOLE writer that ACTIVATES that inert entitlement to the purchased plan. Entitlements are
otherwise still only ever recomputed by webhooks (§13's invariant is intact — registration
writes an *inert* row, never a paid one).

### 15.1 Endpoints

| method | path | auth | notes |
|---|---|---|---|
| `POST` | `/public/signup-email-code` | public | Body `{email, website?}`. Uniform `202` with no account lookup. A short-lived, single-use code proves mailbox access before signup. Two persisted ceilings (§15.3, §7 `SIGNUP_CODE_*`): per client IP → `429` with `Retry-After: 3600`; per e-mail address → SILENT (same `202`, no mail). |
| `POST` | `/public/signup-intents` | public | REGISTERS the lead at the first card. Body: `name`, `clinic_name`, `email`, verified `email_code`, `whatsapp_phone`, **`password`** (8-72 chars, ≥1 letter + ≥1 digit — same policy as `set-password`, else `422`), `catalog_ids` (exactly one assignable non-free plan id + any number of add-on ids, else `422`), optional `intake` (§15.1a), honeypot `website`. Creates the Tenant + owner User (this password) + INERT Entitlement + linked intent in one transaction (`register_signup`). `201 {intent_id, session}` where `session` is the SAME `TokenResponse` (§2.1) login returns — the caller saves it immediately and is logged in from here on. `409 email_already_registered` (up-front check AND the `users.email` unique constraint). A filled honeypot silently accepts-and-drops (`201` with a synthetic all-zero id + empty session, never persisted — mirrors `POST /demo-requests`, §5). **Lead side effect (§15.3):** a successful registration upserts the `inbound_leads` row for this e-mail at `verified`; the honeypot, `400` and `409` write nothing |
| `PATCH` | `/public/signup-intents/{intent_id}` | public | **(corrections round, 2026-07-22)** Body `{catalog_ids}` — replaces the selection on a still-`pending_payment` intent (the pre-checkout add-on picker, called right before `POST /public/checkout-sessions`). Re-validates with the SAME rule as registration above (`schemas.signup._validate_catalog_ids`, factored out and shared by both schemas): known ids only, exactly one assignable non-free plan, else `422`. `404 signup_intent_not_found` unknown id; `409 intent_not_pending` once `status != "pending_payment"`; `409 plan_change_not_allowed` if the derived plan differs from the one already stored (add-ons are the only mutable part); `409 addon_not_available` if a requested add-on has no price in `billing.price_id_for` for this environment (defense-in-depth on top of the `addons` field below). `200 {intent_id, catalog_ids, status}`, persisted order normalized (plan id first, add-ons deduped). Shares the SAME `_limiter` bucket as the other three `/public/*` routes in this table |
| `POST` | `/public/checkout-sessions` | public | Body `{intent_id}`. Creates a **`mode=setup`** Checkout Session (card capture ONLY — no line items, no subscription, no trial) for a `pending_payment` intent; `404` unknown intent, `409` already left `pending_payment` or `checkout_payment_processing` (the intent's earlier session is neither open nor expired). An earlier session that is still `open` is returned again, with no new one. Setup mode is deliberate: Stripe's hosted page renders an unsuppressable "X-day free trial" banner for any subscription-mode session carrying a trial, and that framing is the one this product does not want. The real subscription (same `STRIPE_TRIAL_PERIOD_DAYS`) is created server-side at webhook time (§15.2 step 0). Setup-mode specifics, all verified against the live Stripe API: `currency` (`STRIPE_SETUP_CURRENCY`, §7) is REQUIRED — there are no prices to infer it from; `customer_creation=always` is REQUIRED — Stripe otherwise defaults to `if_required`, `customer_email` alone does not make one required, and a completed session comes back `customer: null`, leaving nothing to subscribe; `phone_number_collection` is REJECTED (payment/subscription mode only — the number already rides `SignupIntent.whatsapp_phone` anyway). `client_reference_id`/`metadata[signup_intent_id]` carry the INTENT id (never a tenant id — the routing invariant), tagged `metadata[kind]=signup_intent` so the webhook (§13.1/15.2) routes it here instead of the tenant-linking path. `billing.validate_selection` (§13.3) still runs, purely to FAIL FAST (422/503) before a checkout URL is handed to the buyer; the selection is re-derived at webhook time, where it actually builds the subscription items. `billing._apply_setup_custom_text` supplies the only billing wording on the page. `200 {checkout_url}`; `503`/`502` as §13's checkout errors. The intent keeps only the LATEST `stripe_session_id`. **Anonymous path only (§15.3):** the Stripe call carries a deterministic `Idempotency-Key` (`signup-checkout-{intent_id}-{attempt}-{request digest}`), so the same request replays the original session for ~24 h instead of opening a second one, and a Stripe error is replayed with it; success also moves the intent's `inbound_leads` row to `checkout_started` |
| `GET` | `/public/onboarding-status?session_id=` | public | Resolves a Checkout Session id to `{status, products, onboarding_token: null}`. Unknown IDs return 404. |
| `POST` | `/auth/exchange-onboarding-token` | public | Compatibility endpoint. Always rejects legacy checkout tokens with `401 invalid_onboarding_token`. Owners sign in through the regular session or login. |
| `POST` | `/auth/set-password` | Bearer | Body `{new_password, current_password?}`. An established credential requires its current password. Valid invitation setup proof (§16.3) sets the first password without that field. `204` success, `401` invalid or expired proof, `403 current_password_required` missing or incorrect current password. A successful change invalidates prior access and refresh generations. The invitation flow plants the initial refresh cookie on the `204` response. |
| `GET` | `/public/checkout-config` | public | `200 {trial_period_days: <STRIPE_TRIAL_PERIOD_DAYS>, addons: [{id, available}]}` — static, non-secret checkout-funnel config so the pre-checkout disclosure copy can quote the REAL deployed trial length instead of a hardcoded second source of truth. `addons` **(corrections round, 2026-07-22)**: one entry per `catalog.ADDON_IDS` id, stable alphabetical order, `available` = `billing.price_id_for(id)` is configured in this environment (same lookup the PATCH route's `addon_not_available` guard above uses). Deliberately NOT part of the shared `_limiter` bucket above (no rate limit, no DB touch) — a pricing-page view must never eat the per-IP signup budget |

#### 15.1a Pre-checkout intake (`IntakeIn`)

Optional; when sent, all three answers are required together (`schemas/signup.py::IntakeIn`,
`extra="forbid"`): `whatsapp_usage: business_7d_plus|business_recent|none`, `prior_api:
yes|no|unknown`, `fb_page: yes_admin|yes_unknown_admin|no`. Collected by the wizard's LATER
steps (after the first card), so it is normally attached via the **authenticated**
`POST /doctor/onboarding/intake` (§16.2 — the visitor is logged in from registration
onward) rather than a second public endpoint; it is also still accepted inline on
`POST /public/signup-intents`. Stored verbatim on `signup_intents.intake` (§6.6) and
consumed exactly once, at ACTIVATION, by `services.onboarding.provision_defaults` →
`derive_initial_state` / `initial_next_retry_at` (§16.1) to seed the tenant's onboarding
state. Omitted ⇒ `None`, treated identically to "no signal".

### 15.2 Activation (webhook-driven; the sole entitlement-activation writer)

The tenant + owner user + inert entitlement already exist (registration, §15.1). The
webhook only ACTIVATES the entitlement. `services.billing.apply_stripe_event` recognizes a
cold-signup `checkout.session.completed` by `metadata.kind == "signup_intent"` (§13.1) and
routes to `_apply_signup_intent_checkout` → `services.signup.provision_tenant_from_intent`
INSTEAD of the tenant-linking logic — otherwise the intent id riding `client_reference_id`
would be misread as a tenant id. Idempotent on `intent.status == "completed"` (a
redelivered event is a no-op; NO LONGER keyed on `intent.tenant_id`, which registration
always sets). Steps:

0. **CREATE the Stripe subscription** (`_apply_signup_intent_checkout` →
   `_create_subscription_for_signup`) — new since the §15.1 session became `mode=setup`,
   which saves a card and nothing else. A `GET /v1/setup_intents/{id}` resolves the saved
   card, then a `POST /v1/subscriptions` creates the real subscription against the
   session's Customer, with the items `_append_subscription_items` derives from
   `intent.catalog_ids` (§13.3), `default_payment_method`, top-level `trial_period_days`,
   flexible billing mode (§13.3), and `metadata[signup_intent_id]` + `metadata[tenant_id]`. Both Stripe calls happen
   BEFORE any local write. Idempotency, in the order it fires: the
   `processed_stripe_events` row → an `intent.status == "completed"` check made BEFORE any
   Stripe call (an already-activated intent REUSES `intent.stripe_subscription_id` and
   never re-POSTs) → a deterministic `Idempotency-Key` (`signup-sub-{intent_id}`) as a
   backstop for the crash-before-commit window only, since Stripe expires those keys after
   ~24h but redelivers a failing webhook for ~3 days. Failure handling: a TRANSIENT failure
   (502 — Stripe erroring, or a SetupIntent with no `payment_method` yet) PROPAGATES so the
   webhook does not ack and Stripe redelivers; a PERMANENT one (422/503 from
   `validate_selection`, e.g. `STRIPE_PRICE_MAP` edited between checkout and webhook) marks
   the intent `failed`/`subscription_create_failed` and acks. An event that carries a
   `subscription` instead (a subscription-mode session — anything predating this change)
   skips this step entirely.
1. Look the tenant up via `intent.tenant_id` (never creates one). Missing tenant (a
   pre-split intent, or a deleted tenant) ⇒ `intent.status = "failed"`,
   `failure_reason = "tenant_missing"`, no writes — the webhook still acks and marks the
   Stripe event processed. A setup completion carrying no `customer` (unreachable now that
   the session sets `customer_creation=always`) is failed the same way,
   `failure_reason = "stripe_customer_missing"` — deliberately NOT degraded into an
   activation, since an entitlement with no subscription behind it is silent, unmonitored
   revenue loss. Either failure surfaces to the buyer as `status: "failed"` on
   `GET /public/onboarding-status`.
2. `services.onboarding.provision_defaults(tenant, intent.intake, now)` (§16.1) — seeds
   `onboarding_state`/`blocker_reason`/`onboarding_anchor_at`/`config_reminder_anchor_at`/
   `next_retry_at` from the (by-now-attached) intake, overwriting the model-default
   `pending` the tenant sat in while unpaid.
3. ACTIVATE the existing inert `Entitlement`: plan/products/addons/limits materialized
   directly from `intent.catalog_ids` via `catalog.compute_entitlement_state` (not from the
   `customer.subscription.created` event, which can race the webhook) + the Stripe
   customer/subscription ids. `status`, period, trial window and `stripe_metered_prices`
   come from the subscription payload step 0 returned (`billing._apply_period_trial_and_meters`),
   the status mapped through the same `_STATUS_MAP` the
   `customer.subscription.*` handler uses — so a freshly created signup lands `trialing`,
   NOT `active`. That matters for money: `harden_charge` (§13.4) and the `trial_will_end`
   auto-cancel (§13.6) both no-op unless the row says `trialing`, so a hardcoded "active"
   would mean a connected tenant is never billed on its normal cadence AND a tenant Meta
   never approved is charged anyway. `"active"` remains the fallback for the legacy
   subscription-mode path (no payload). Later `subscription.*` events reconcile via
   `metadata.tenant_id` (stamped in step 0) or the `stripe_customer_id` fallback (§13.1).

The owner keeps the REAL password chosen at registration — the onboarding-token exchange
(§15.1) is only a resume-in-another-browser fallback now, not the sole way in. Does **not**
call the secretaria provisioning bridge inline — `secretaria_provisioned_at` (§6.1) stays
null coming out of this function. That I/O is a later attachment on top (§16.5):
`services.billing.apply_stripe_event` calls `onboarding_sync.ensure_secretaria_provisioned`
in a best-effort, fully self-contained try/except right after a successful ACTIVATION (the
`Tenant` is returned only when the intent's status transitioned to `completed` THIS call,
so the bridge fires exactly once, never on a redelivery), and `GET /doctor/onboarding`
(§16.2) lazily retries it on every load.

### 15.3 Inbound leads, signup-code ceilings, anonymous checkout key (TASK-115)

Every person who proves an e-mail in this funnel leaves one `inbound_leads` row (§6.6a) so the
team can follow up on whoever did not finish. Reading and handling it is §11.5. Documented from
`services/inbound_leads.py`; checkpoint and decisions in `docs/CHECKPOINT_inbound_leads.md`.

**Stage rule (`inbound_leads.can_advance`).** `verified` → `checkout_started` → `subscribed` →
`paid`, forward only; a write that would not move forward is ignored (but still touches
`last_activity_at`). `lost` is reachable from `verified`, `checkout_started` and `subscribed`,
never from `paid`, and never once `first_paid_at` is set. A `lost` lead can only leave `lost` by
going to `subscribed` or `paid` (a resubscription) — or back to `verified` when the same e-mail
verifies again (see the table).

**What each step writes.** Every writer is a no-op when the tenant has no lead (an existing
account buying another clinic, an admin-created clinic) or when `tenant_id` is null.

| step | writer | effect on the lead |
|---|---|---|
| `POST /public/signup-intents` succeeds (§15.1) | `record_verified` | **upsert by e-mail**: new row at `verified`, or the existing row refreshed (name, clinic, phone, `catalog_ids`, `tenant_id`, `last_activity_at`). Consent, `contact_status` and the payment timestamps survive. A lead at `lost` goes back to `verified`; any other stage is kept. A honeypot hit, a `400` (bad code) and a `409` (e-mail already registered) write nothing |
| `POST /public/checkout-sessions` creates a session, **anonymous path only** | `mark_checkout_started` | → `checkout_started`, `catalog_ids` refreshed from the intent. `last_activity_at` is touched even when the lead is already further along. A repeated click that gets the still-open session back returns early and writes nothing |
| Stripe `checkout.session.completed` of a signup intent activates the tenant (§15.2) | `mark_subscribed` | → `subscribed`, `subscribed_at` set. Runs right after the webhook commit and BEFORE the product-provisioning bridges |
| `POST /public/courtesy-redemptions` succeeds | `mark_subscribed` | → `subscribed` (a courtesy activation is an activation). Runs after provisioning. It can never become `paid` or `lost` through Stripe: there is nothing in Stripe for it |
| Stripe `invoice.paid` with `amount_paid > 0` (§13.1) | `mark_paid` | → `paid`, `first_paid_at` set. A zero-amount trial invoice does nothing |
| Stripe `customer.subscription.deleted` whose resulting entitlement status is `canceled` | `mark_lost` | → `lost`, unless `first_paid_at` is set |
| `POST /billing/privacy-acceptance` (below) | `record_privacy_acceptance` | `consent_at` + `consent_version`, first acceptance only |

**Fail-soft.** A lead write must never break a signup or a webhook. Each writer runs in a
savepoint, commits the caller's session, swallows any `Exception` and logs only the step name and
the error type (never the contact data). If the caller left the session in a failed state, the
writer rolls it back first. Consequences for callers: a writer runs LAST, after the caller's own
commit, with everything it still needs copied to local variables (a failed commit rolls back and
expires every loaded object). The Stripe webhook still answers as before whether or not the lead
write worked.

**`POST /billing/privacy-acceptance`** — the privacy text the buyer accepts AFTER subscribing.

| | |
|---|---|
| auth | Bearer, same gate as `POST /billing/checkout` (`require_billing_manager`: a tenant in the token, not a test clinic, and a billing manager/owner) |
| body | `{"version": "2026-12-01"}` — the date of the privacy text; `extra=forbid`. Validated by SHAPE only (`^\d{4}-\d{2}-\d{2}$`): the API does not know which dates are real versions |
| `204` | no body. Also returned when the clinic has no lead or the write failed (fail-soft): this call must never block the buyer |
| `401` | missing/invalid token |
| `403` | `test_tenant_billing_disabled` (test clinic) or `billing_role_required` (not a billing manager) |
| `409` | token has no tenant |
| `422` | `version` is not `YYYY-MM-DD`, or any other key in the body |

So a client must treat **any non-`204`** as non-blocking. The first acceptance wins; a second call
does not overwrite `consent_at` or `consent_version`. A lead has `consent_at = null` until this
call.

**`POST /public/signup-email-code` ceilings (§7: `SIGNUP_CODE_*`).** On top of the shared
in-process per-IP bucket (`SIGNUP_RATE_LIMIT_PER_MIN`, `429`), the route has two persisted
ceilings in `security_rate_events` (they survive a restart):
1. **Per client IP** (`SIGNUP_CODE_IP_MAX_PER_HOUR`=20, `_PER_DAY`=60): over it the route answers
   `429` `{"detail": "Muitas solicitações. Tente novamente em instantes."}` with `Retry-After:
   3600`. Every call spends it, including a honeypot hit. It is only per-person if
   `client_ip` can see the real client (`TRUSTED_PROXY_CIDRS`, §7).
2. **Per e-mail address** (`SIGNUP_CODE_EMAIL_MAX_PER_HOUR`=5, `_PER_DAY`=10): **silent**. Over it
   the route answers the same `202 {"detail": "Se o e-mail estiver correto, você receberá um
   código."}` and sends no mail, so the response reveals nothing about a mailbox. The address is
   counted only when a code was actually issued, and the key is a SHA-256 of the lower-cased
   address.

**Anonymous checkout: stored session first, then the idempotency key.** Both the anonymous and
the existing-account path look the intent's stored `stripe_session_id` up before creating one:
`open` → its URL is returned; `expired` → `checkout_attempt` + 1 and a new session; anything
else → `409 checkout_payment_processing`. For the anonymous path (no `owner_account_id`) the
creation sends `Idempotency-Key: signup-checkout-{intent_id}-{attempt}-{digest}`, where
`digest` is the first 32 hex characters of the SHA-256 of the sorted-key JSON of the request
parameters. It covers a crash between Stripe's answer and our commit: the same request replays
the ORIGINAL session (Stripe keeps keys ~24 h) instead of opening a parallel one; a changed
setting changes the digest, so it never hits Stripe's "same key, different parameters" `400`.
The side effect is that a Stripe **error** answered to that exact request is also replayed for
~24 h. The existing-account key is `signup-checkout-{intent_id}-{attempt}`.

---

## 16. Onboarding state machine & multi-professional (onboarding round)

See `docs/CHECKPOINT_coexistence.md` for the "WhatsApp Coexistence onboarding" round
(2026-08-09) that added `META_ES_COEXISTENCE_FEATURE_TYPE`, `embedded_signup.
coexistence_feature_type`, `meta_graph.subscribe_app_to_waba`, and the
`waba_subscribe_failed`/`no_phone_number_id` `error_code` vocabulary documented below.

Built against the frozen cross-service `CONTRACT_onboarding_v1.md` (scratchpad copy; not
checked into this repo). Migration `0007_onboarding_state_machine` (§6.1/§6.2/§6.3/§6.3e).
Scope discipline: `services/onboarding.py` is PURE logic (no HTTP/secretaria/Stripe calls;
every function either returns a value or mutates the `Tenant`/`SignupAttempt` ORM objects
it's handed, in memory — the caller commits); `services/onboarding_sync.py` is the I/O
orchestration layer on top of it.

### 16.1 State machine

**`tenants.onboarding_state`** (String(40)): `pending → aquecimento →
{aguardando_elegibilidade | aguardando_acao_manual} → conectado → ativo`. A cold-signup
tenant now sits in the model-default `pending` from registration until payment — the
webhook's `provision_defaults` (§15.2 step 2) derives the real starting state at
ACTIVATION. Such registered-but-unpaid tenants appear in the onboarding cron list (§16.5)
with `subscription_active=false`, which the secretarIA cron uses to skip them (no nudges
for a tenant that hasn't paid).

**`tenants.blocker_reason`** (String(40), nullable): `atividade_insuficiente` |
`numero_em_outro_bsp` | `sem_acesso_admin_waba` | `sem_pagina_facebook` | `outro`.

**`tenants.config_status`** (String(40)): `incompleta` | `configurado_aguardando_numero` |
`completa` — driven entirely by secretaria's config-status pull (§16.5), never by the
onboarding-state transitions above.

| transition | trigger | effect |
|---|---|---|
| entitlement ACTIVATION | `services.onboarding.provision_defaults` (§15.2, at the Stripe webhook — NOT at tenant creation, which now leaves the tenant in the model-default `pending` until paid) | `derive_initial_state(intake)`: `prior_api=='yes'` → `aguardando_acao_manual`/`numero_em_outro_bsp`; `fb_page=='yes_unknown_admin'` → `aguardando_acao_manual`/`sem_acesso_admin_waba`; `fb_page=='no'` → `aquecimento`/`sem_pagina_facebook`; else (incl. no intake) → `aquecimento`/`None`. Anchors `onboarding_anchor_at`/`config_reminder_anchor_at` at `now`; when the derived state is `aquecimento`/`aguardando_elegibilidade`, calibrates `next_retry_at` via `initial_next_retry_at` (`whatsapp_usage=='business_7d_plus'` → `now`, else `now + 3d`) |
| `POST /doctor/onboarding/attempts`, pass | `services.onboarding.record_attempt` (§16.2) | → `conectado`; `connected_at=now`; blocker cleared; `next_retry_at=None` |
| `POST /doctor/onboarding/attempts`, fail | `services.onboarding.record_attempt` | resolves the blocker via `map_error_to_blocker` (below); → `aguardando_acao_manual` when that blocker requires manual action (`numero_em_outro_bsp`/`sem_acesso_admin_waba`/`sem_pagina_facebook`), else `aguardando_elegibilidade`. **Never regresses** a tenant already `ativo`/`conectado` — the attempt is still recorded (audit), the tenant's state/blocker are left untouched |
| `POST /doctor/onboarding/resolve-blocker` | `services.onboarding.resolve_blocker` | from `aguardando_acao_manual`, or any state still carrying a `blocker_reason` (except `conectado`/`ativo`, untouched): → `aquecimento`, blocker cleared, `next_retry_at = now + 3d` |
| config-status pull → activation | `services.onboarding_sync.refresh_config_status` (§16.5) | `conectado` AND `config_status=='completa'` AND (secretaria says `mode_resolved` OR `connected_at` older than `MODE_RESOLVE_FALLBACK_HOURS`) → calls secretaria `/activate`; only a genuine `{"activated": true}` → `ativo`, `activated_at=now`, then `services.billing.harden_charge` (§13.4) |

**`map_error_to_blocker(error_code, declared)`** (always returns a valid
`blocker_reason`, case-insensitive substring match on `error_code`): contains
`"previously"`/`"another"`/`"in use"` → `numero_em_outro_bsp`; contains
`"page"`/`"permission"`/`"admin"` → `sem_acesso_admin_waba`; otherwise falls back to
`declared` when it's a known blocker, else `outro`. (The second rule is an
implementation addition beyond the original frozen contract text, which specified only
the first — see the CHECKPOINT doc's Deviations section.)

**`signup_attempts`** (§6.3e) is the append-only audit ledger `record_attempt` writes to,
keyed by client-supplied `attempt_id` (idempotent replay — same id returns the existing
row, no second transition).

### 16.2 Doctor onboarding endpoints (`api/onboarding.py`, prefix `/doctor`)

Router-level `require_doctor` (valid JWT, `doctor`/`manager` — legacy: `tenant_owner`/
`tenant_staff` — carries `tenant_id` — a platform `admin` gets `403`, same convention as §12).
`pause` additionally requires `require_owner` (gates on `principal.is_owner`, §12).

| method | path | notes |
|---|---|---|
| `GET` | `/doctor/onboarding` | `{onboarding_state, blocker_reason, config_status, connected, mode_resolved, secretaria_provisioned, next_retry_at, retry_paused, config_reminder_paused, last_attempt: {attempt_id, result, blocker_reason, error_code, created_at}\|null, embedded_signup: {configured, app_id, config_id, coexistence_feature_type}}`. Side effects, both throttled/fail-soft: lazily retries the secretaria provisioning bridge (§15.2), then `refresh_config_status` (§16.5). `embedded_signup.configured` requires BOTH `META_APP_ID` and `META_ES_CONFIG_ID` set (§7); `coexistence_feature_type` is independent — it mirrors `META_ES_COEXISTENCE_FEATURE_TYPE` (§7), `null` when unset, and tells the frontend whether to offer the Coexistence "já uso este número no WhatsApp Business" option |
| `POST` | `/doctor/onboarding/attempts` | Body `{attempt_id, result: pass\|fail, code?, phone_number_id?, waba_id?, error_code?}` (`phone_number_id` required when `result=='pass'`, `422` otherwise). **Idempotent on `attempt_id`** — a replay short-circuits before any Meta/secretaria I/O and returns the tenant's current state unchanged. On `pass`: optional Meta Graph code→token exchange (`services/meta_graph.py`; a failure here folds into a `fail` attempt with `error_code="token_exchange_failed"`, never a hard error), then — only when BOTH `waba_id` and the exchanged `access_token` are present — `meta_graph.subscribe_app_to_waba` (a failure folds into a `fail` attempt with `error_code="waba_subscribe_failed"`; missing either input just skips the subscribe step, logged as `meta_waba_subscribe_skipped`, and continues), then `secretaria_provisioning.connect_whatsapp`. Only a genuinely successful connection ever reaches `record_attempt(result="pass")` — a `409 phone_number_conflict` or any other failure instead records a `fail` attempt with the matching `error_code`, never a 5xx to the caller. A genuine pass fires a fire-and-forget `connection_success` email + a `refresh_config_status` pull. `200 {attempt_id, replayed, onboarding_state, blocker_reason}`. **`error_code` vocabulary** (this endpoint, either backend- or frontend-supplied on a `fail` result): `token_exchange_failed`, `waba_subscribe_failed`, `phone_number_conflict`, `secretaria_connection_failed` (all backend-recorded, above) plus `no_phone_number_id` (frontend-supplied — sent when the Meta Embedded Signup flow finishes with no `phone_number_id` in its payload; no backend code change, just a normal `fail` attempt through this same endpoint) |
| `POST` | `/doctor/onboarding/resolve-blocker` | No body. `200 {onboarding_state, blocker_reason}` |
| `POST` | `/doctor/onboarding/pause` | owner **or `secretary`** (`require_owner`, §12 — the only route behind that gate). Body `{retries?, config_reminders?}` — each present field sets the matching kill-switch column directly; omitted/`null` leaves it untouched. `200 {onboarding_state, blocker_reason}` |
| `POST` | `/doctor/onboarding/intake` | Body `IntakeIn` (§15.1a). Attaches the cold-signup wizard's eligibility answers to the caller's own pending signup intent (scoped by the token — `tenant_id` never accepted from the client), which the activation webhook (§15.2) then reads to seed onboarding state. Best-effort/idempotent: always `204`, even with no pending intent to attach to |

### 16.3 Team: professionals, secretaries & invites (`api/onboarding.py`, prefix `/doctor`)

Router-level `require_doctor` (as §16.2). **Corrections round, 2026-07-22: neither
professional route below requires the OWNER role specifically anymore** — both moved from
the owner-only dependency (named `require_tenant_owner` at the time; renamed `require_owner`
in the role-taxonomy round, §12) to plain `require_doctor`, so any doctor (owner OR staff)
may invite or self-bind a professional (`docs/CHECKPOINT_onboarding_multiprofessional.md`'s
own "Update 2026-07-22" section). Since the secretary round (§12) a `secretary` may invite
too — both professionals and other secretaries — but NOT self-bind
(`403 secretary_cannot_be_professional`). `POST /doctor/onboarding/pause` (§16.2) now
accepts owner OR secretary.

| method | path | notes |
|---|---|---|
| `GET` | `/doctor/professionals` | Proxies secretaria's config-status `professionals[]` (§16.5), joined with the LOCAL `users.professional_id` linkage (email + whether an invite is still pending, i.e. `invite_token_hash is not null`). Runs `refresh_config_status` first. A doctor who is not the manager gets `linked_user_email` only on his own row (TASK-091); the `secretary` gets it `null` on every row, `invite_pending` kept (TASK-123). `200 {items: [{id, name, is_active, has_calendar, has_hours, has_services, complete, linked_user_email, invite_pending}]}` |
| `POST` | `/doctor/professionals/invites` | Body `{name, email, specialty?}`. `409 email_already_registered`. Creates-or-attaches the secretaria professional (`secretaria_provisioning.create_professional` — `None`/error ⇒ `502 secretaria_unavailable`, a foreground write the doctor is waiting on), then a local `doctor` `User` bound to it (`professional_id` set; `is_owner`/`is_manager` left at their `false` default — an invited professional is neither), mints a single-use invite token (`INVITE_TOKEN_EXPIRE_HOURS`, §7), sends the fail-soft `professional_invite` email. `201 {professional_id, user_id, invite_link}` — `invite_link` is ALWAYS present (even if the email failed) so the caller can share it manually |
| `POST` | `/doctor/professionals/self` | Body `{name?, specialty?}` (`name` defaults to the caller's own user name, then the clinic name). `409 already_bound` if the caller already has a `professional_id`. `403 secretary_cannot_be_professional` for a `secretary` — the only route that WRITES `professional_id`, so it is the one that would make a receptionist bookable. Same secretaria create-or-attach as above (`502` on failure); sets `professional_id` on the CALLER'S OWN user row (owner or staff). `200 {professional_id, created}` |
| `GET` | `/doctor/secretaries` | The tenant's `secretary` users. Purely LOCAL — a secretary has no row in secretaria's `professionals`, so there is no config-status join and no completeness state. `200 {items: [{user_id, name, email, invite_pending, created_at}]}`; for a `secretary` caller `email` is `null` (TASK-123: she never sees a colleague's login e-mail) |
| `POST` | `/doctor/secretaries/invites` | Body `{name, email}` (no `specialty`). `409 email_already_registered`. Creates a local `secretary` `User` with `professional_id=None` and mints the same single-use invite token as the professional invite. **Does NOT call `secretaria_provisioning.create_professional`** — no `professionals` row is created, which is what keeps a receptionist out of the agenda; consequently there is no `502` branch (no sibling service is touched before the commit). Sends the fail-soft `professional_invite` email — the template is REUSED deliberately: its copy is already team-generic ("Você foi adicionado(a) à equipe da {clinic_name}…") and an unknown template id would be a SILENT no-send in secretaria (`transactional_email_unknown_template`). `201 {user_id, invite_link}` — `invite_link` always present |

Team invitations require a clinic manager and an active or trialing entitlement with
an enabled product. Creation, resend, and restoration that sends an email share daily
budgets of 40 deliveries per clinic and 20 per actor across clinics. At most 50 non-revoked
members can be pending first access. The API returns
`403 team_invites_require_active_product`, `409 team_pending_invite_limit`, or
`429 team_invite_rate_limit` when the guard refuses the request.

Legacy invitation links are redeemed through `POST /auth/exchange-invite-token` with
`{token}`. Redemption consumes the link and returns the `TokenResponse` shape with
`refresh_token: null` and a 15-minute bearer proof accepted by `POST /auth/set-password`.
The resulting `204` plants a refresh cookie for the new credential generation. The client
can then exchange that cookie for a full staff session through `POST /auth/refresh`.

### 16.4 JWT `professional_id` claim

`create_access_token(..., professional_id: str | None = None)` and
`create_hub_token(..., professional_id: str | None = None)` (`core/security.py`) both add
the claim only when the acting user's `users.professional_id` is set. `Principal`
(`api/deps.py`) gains `professional_id: UUID | None`, parsed defensively (a malformed
claim resolves to `None`, never a 500). `GET /auth/me` (§2.2) and the login/refresh
`TokenResponse` (§2.1) now also expose `professional_id` and `name` on the user block. The
hub-token leg (§12.2) lets secretarIA's hub scope a professional's own view without a
second token type.

### 16.5 Internal onboarding surface — secretaria's crons pull/push this

Three internal endpoints on the existing pair-key-gated `api/internal.py` router (§12.1's
`SECRETARIA_API_KEY` invariant — same secret, same fail-closed-on-mismatch behavior):

| method | path | notes |
|---|---|---|
| `GET` | `/internal/onboarding/tenants` | secretaria's `run_onboarding_nudges` cron pulls this hourly. `{items: [{tenant_id, onboarding_state, blocker_reason, config_status, onboarding_anchor_at, next_retry_at, retry_paused, config_reminder_paused, config_reminder_anchor_at, last_config_reminder_at, closing_email_sent_at, manual_review_flagged_at, owner_email, owner_name, clinic_name, subscription_active}]}`. Includes every tenant where `onboarding_state != 'ativo'` OR `config_status != 'completa'` (`onboarding_sync.list_onboarding_tenants`). `subscription_active` = entitlement status in `ACTIVE_STATUSES` (§13). Batched owner + entitlement lookups (avoids N+1, mirrors `services/admin.py::list_tenants`'s style) |
| `POST` | `/internal/onboarding/tenants/{tenant_id}/events` | Body `{event: retry_nudge_sent\|config_reminder_sent\|closing_email_sent\|manual_review_flagged, at, next_retry_at?}`. `retry_nudge_sent` updates `next_retry_at`; `config_reminder_sent` updates `last_config_reminder_at`; the other two are ONE-SHOT (no-op, `applied:false`, once their `*_at` column is already set) — `closing_email_sent`/`manual_review_flagged` update their own timestamp. `404` unknown tenant. `200 {applied: bool}`, never an HTTP error for an already-applied one-shot |
| `POST` | `/internal/tenants/{tenant_id}/whatsapp-connected` | TASK-093 Plano 3 (LOCAL, flag da secretarIA desligada por padrão). secretarIA avisa que conectou o WhatsApp da clínica pelo caminho novo. Body `{attempt_id (1–64), phone_number_id (1–64), waba_id?}` (extra forbid). Roda `onboarding_sync.mark_whatsapp_connected` — a mesma lógica "virou conectado" do `POST /doctor/onboarding/attempts` (tentativa `pass` → `conectado`; só tentativa nova: `billing.harden_charge`, e-mail `connection_success`, `refresh_config_status`). Idempotente: id do `signup_attempts` = `uuid5(namespace fixo, "tenant:attempt_id")`, repetir devolve `replayed:true` sem cobrar/enviar de novo. `200 {onboarding_state, replayed}`; `404` clínica desconhecida. Ver `docs/CHECKPOINT_whatsapp_backend.md` |

**`services/secretaria_provisioning.py`** is the outbound half of this integration — the
WRITE-side sibling of the existing READ-only `services/secretaria_internal.py` (§12.1).
Same shared secret (`X-Internal-Api-Key` = `SECRETARIA_API_KEY`, must equal secretaria's
own `INTERNAL_API_KEY` byte-for-byte), same base-url/timeout settings, same
never-leak-upstream-body discipline. Six functions map 1:1 to secretaria's internal
surface: `provision_tenant` (§15.2), `connect_whatsapp` (§16.2, returns a 3-way outcome
`CONNECTION_OK`/`CONNECTION_CONFLICT`/`CONNECTION_ERROR` instead of raising, so the caller
can fold it into a `signup_attempts` result), `get_config_status` (§16.5 above),
`create_professional` (§16.3), `activate_tenant` (§16.1), `send_notification_email`
(fire-and-forget, used by the `connection_success` and `professional_invite` emails).
Every function returns `None`/a sentinel/`False` on ANY failure instead of raising — an
unconfigured mesh, network error, secretaria's own `403` (its key unconfigured), a `401`
key mismatch, or a `5xx` are all "no answer this time"; whether that's fail-soft
(provisioning bridge, config-status pull, activation, notification emails — all
best-effort) or must surface as an error (the invite/self-bind routes map a `None` from
`create_professional` to `502`, since those are foreground writes) is decided at the call
site, not in this module.

`services/onboarding_sync.py::refresh_config_status` is the throttled puller
(`CONFIG_STATUS_PULL_TTL_SECONDS`, §7 — an in-process, per-tenant TTL cache, no Redis,
mirrors `core/ratelimit.py`'s rationale) that both `GET /doctor/onboarding` and `GET
/doctor/professionals` call before reading. `get_cached_config_status`/
`mode_resolved_hint` read the last successfully-pulled payload without forcing a new
pull.


### 16.6 Internal professional-email surface — who secretarIA may notify

One more endpoint on the same pair-key-gated `api/internal.py` router (§12.1's
`SECRETARIA_API_KEY` invariant — same secret, same fail-closed-on-mismatch behavior):

| method | path | notes |
|---|---|---|
| `GET` | `/internal/tenants/{tenant_id}/professional-emails` | `{items: [{professional_id, email}]}`. The SECRETARIA-side `professional_id` (`users.professional_id`) so the caller can key on it directly. Same join `GET /doctor/professionals` already does to fill `linked_user_email`, minus the secretaria-side roster proxy. Professionals with no linked user are ABSENT (not present-with-null) — the question is "who can we reach", not "who exists"; users with no `professional_id` (a `secretary`, or an owner before linkage) are excluded by the same filter. An unknown tenant answers `200 {items: []}`, never a `404` — a caller that already holds the pair key learns nothing from the difference, and a booking's post-hooks must not have to distinguish them |
| `GET` | `/internal/tenants/{tenant_id}/staff-roles` | `{roles: [...]}` — distinct `users.role` values (sorted) of the tenant's ACTIVE members: not revoked, no pending first access / invite token / membership, and a linked personal account (if any) neither disabled nor waiting for its first password (`services/team.active_staff_roles`, read live). Only roles, never a person. Unknown tenant → `404 tenant_not_found` (deliberately unlike `professional-emails`: the caller treats "no secretary" and "unknown" differently). Consumer: secretarIA `services/brain_staff.fetch_has_secretary` at the release of a PAID slot (TASK-052 Task 16 — the patient's deadline follows the clinic's closing when `"secretary"` is present, else the doctor's; any failure → doctor's). TASK-067 s06, LOCAL |
| `GET` | `/internal/tenants/{tenant_id}/professional-accounts` | **Bare list** (not `{items}`): `[{professional_id, account_id}]`, both UUID strings. `professional_id` = `users.professional_id` (this tenant membership, secretarIA-side id); `account_id` = `users.account_id` -> `staff_accounts.id`, the person key: the SAME in every clinic where one person works, with a different `professional_id` per clinic. Same tenant scope and `professional_id IS NOT NULL` filter as `professional-emails`, additionally restricted to users with a personal account (no account = no person key) AND to a membership the person ACCEPTED and still holds: `membership_pending = false`, `access_revoked_at IS NULL`, and the `staff_accounts` row not disabled (`disabled_at IS NULL`). Inviting an existing e-mail writes the user row with the person's `account_id` before he accepts, so a pending invite / revoked member / disabled account is ABSENT — otherwise a clinic could join another clinic's doctor's agenda by typing his e-mail (TASK-083 final wave C1, overturning the earlier "pending/revoked stay listed" ruling). Dropping out of this list is what makes secretarIA's reconciliation unlink that professional. Never an e-mail, name or user id — the agenda link is keyed on the person, not on anything typed. Unknown tenant or nobody linked -> `200 []`; 401/403 as the rest of this table. No new table or column (§6 unchanged). Consumer: secretarIA `services/brain_professionals.py` / `services/agenda_linking.py` (shared agenda across clinics, TASK-083). LOCAL |

**TASK-124 (local):** `professional-emails` also skips revoked and removed people (appointment notices stop), and `professional-accounts` and `staff-roles` skip removed rows; see the TASK-124 section at the end of this file.

**Why an endpoint and not a column on secretaria's `professionals`.** brain-api is the
single writer of identity (§12.1's premise, and the reason `linked_user_email` is
resolved here rather than mirrored). A `professionals.email` copy in secretarIA would
have no propagation path: the day a doctor changes their address through brain-api, the
copy goes stale silently and the clinic keeps mailing an abandoned inbox. So secretarIA
ASKS, once per booking, from `services/brain_professionals.py` (the read-side sibling of
its `services/brain_onboarding.py`).

The accepted consequence is that a `Professional` created WITHOUT an invite has no linked
user and therefore no address, so secretarIA's booking-notification hook
(`plugins/professional_notification.py`) is a logged no-op for them. Both frontends'
professionals screen states this explicitly on the row ("Sem e-mail vinculado — não
recebe aviso de nova consulta") rather than leaving it blank.

## TASK-054 — Clinic team and restricted staff first access (local)

Additive identity fields: `is_owner`, `is_manager`, `requires_password_change`,
`credential_version`. Normal authentication re-reads live user/tenant/permissions;
revoked or pending users and stale versions cannot use operational endpoints.
Legacy tokens without a version remain compatible for version-zero users.

`POST /auth/token` with a temporary password returns `requires_password_change=true`,
a `staff_password_setup` token (maximum 10 minutes) and the HttpOnly
`__Host-staff_setup` cookie, without a normal refresh. `/auth/first-access/resume`
requires the browser CSRF header; `/auth/first-access/complete` accepts only the
restricted bearer and `{new_password}`, performs versioned completion, and returns
the normal session. Personal password must differ from temporary and fit bcrypt's
72-byte ceiling. Temporary passwords expire in 72 hours. Existing accounts and
already-issued legacy invite links are not forced into the new flow.

`POST /doctor/team/invites` and the per-user management/resend/revoke/restore routes
require live management of the caller's clinic (`403 team_manager_required`).
`GET /doctor/team` also admits the clinic's `secretary` (TASK-123, `require_team_reader`):
she sees the same rows with `email: null` and `delivery_status: "not_requested"` on every
row (her own included) — names, roles and access state only; every write still refuses her. Inputs admit `doctor`,
`manager`, `secretary`; only doctors may optionally carry management. No ownership
transfer, cross-clinic email association, or credential in a response. Owner/last
active manager are protected. Revocation preserves appointments/professional data.

`GET /doctor/professionals?include_inactive=true` is a fresh complete roster.
Foreground professional creation sends additive `interactive=true` to secretaria;
old bootstrap calls remain unchanged. All interactive linkage checks existing owners.

New `staff_temporary_password` mail template uses encrypted Redis job envelopes and
versioned internal delivery callbacks under the mesh key. Queue acceptance is not
delivery. Configuration `BRAIN_MESSAGE_PUBLIC_URL` points to the unified portal root;
the staff login path `/login` is appended in code. Missing/invalid configuration refuses creation.

Implementation, validation, publication order and limits:
`docs/CHECKPOINT_equipe_primeiro_acesso.md`. Local only; no deployment authorized.

## TASK-091 T5 — User profile photo (local, additive)

`UserOut` (inside `GET /auth/me`) gains `avatar_url: string | null` — the relative path
`/auth/me/avatar` when the user has a photo, else `null`.

| Route | Auth | Behaviour |
|---|---|---|
| `PUT /auth/me/avatar` | bearer (any role) | Body = raw image bytes (not multipart). Accepts png / jpeg / webp, ≤ 200 KB (204 800 bytes). The type is decided by the **magic bytes**; filename and `Content-Type` are ignored. Returns the updated `UserOut` (200). `422` (`avatar_empty` / `avatar_too_large` / `avatar_unsupported_type`) otherwise. |
| `GET /auth/me/avatar` | bearer | Streams the caller's own image with its detected `Content-Type`, `Cache-Control: private, no-cache`, `X-Content-Type-Options: nosniff`. `404 avatar_not_found` when unset; `401` without login. |
| `DELETE /auth/me/avatar` | bearer | Clears the photo. `204`, idempotent. |

Only the caller's own photo is reachable (the user id comes from the token; there is no
id in the path). Storage sits behind `services/avatar_store.py::AvatarStore`
(`DbAvatarStore` today: `users.avatar_image` bytea, `users.avatar_mime`; the image column is
`deferred`, never loaded with the user row). Swapping to an external store changes only
that implementation. No log line carries image bytes or paths. Front end shrinks the photo
to ≤ 256 px before upload. Migration `0035_user_avatar` (additive, single head); deploy
migration → API. Not deployed.

## TASK-119 — avulso credits, secretarIA counter, portal notices (local, not deployed)

All three are Bearer + tenant-scoped (`require_tenant`) and always answer 200.

- `GET /billing/precheck/usage` — additive fields: `plan_remaining` (int, what is left of the
  monthly quota), `topup_unit_amount_cents` (int, 300), `topup_currency` ("brl"),
  `topup_min_quantity` (1), `topup_max_quantity` (1000). `remaining = plan_remaining + topup_credits`.
  `topup_expires_at` is always `null`: purchased credits never expire and are consumed only by usage
  beyond the monthly quota, oldest first.
- `POST /billing/precheck/topup` — same body/answers; the price is sent inline to Stripe
  (`price_data`, `PRECHECK_TOPUP_UNIT_AMOUNT_CENTS`), so `503 price_not_configured` no longer exists.
  Checkout returns to `/app/billing/?recarga=ok|cancelada`.
- `GET /billing/secretaria/usage` -> `{secretaria_enabled, billed, period_start, period_end,
  unit_amount_cents, currency, counted, waiting_delivery, not_billed, estimated_amount_cents}`.
  `counted` = `booked_appointments` ledger events in the period, minus the skipped ones.
- `GET /notices` -> `{notices: [{code, level: "urgent"|"info", params, title, body}]}`. Codes:
  `precheck_credits_exhausted` (`params.quota`, `params.renews_at`), `operator_message` (carries its
  own `title`/`body`). Clients MUST ignore codes they do not know.

## TASK-124 — Team: remove from the clinic, invitations apart, doctor hidden from patients (local, not deployed)

Migration `0050_team_member_removal` (additive, nullable: `users.removed_at`, `users.professional_hidden_at`,
`users.professional_created_by_invite`; §6.2) goes **before** the code. Deploy order: migration -> secretarIA API ->
brain-api -> Portal. Design: `tasks/TASK-124/SPEC.md`; behaviour, limits and tests: `docs/CHECKPOINT_equipe_remocao.md`.

`TeamMember` (every `/doctor/team` answer) gains `has_entered: bool` (default `true`; `false` until the person went
through THIS clinic's first access: temporary password, membership invitation or legacy invite link) and
`professional_reactivation: "refused" | "unavailable" | null` (only the answer to `POST .../restore`: the access came
back but the doctor's agenda record was not switched on again; `null` everywhere else).

| Route | Change |
|---|---|
| `GET /doctor/team` | no removed rows; `has_entered` on every row |
| `POST /doctor/team/{id}/revoke` | switches the doctor's agenda record off in secretarIA BEFORE writing; `502 secretaria_unavailable` with nothing changed if it cannot (network, key, 5xx, plan refusal, route missing); `professional_hidden_at` is set only when this call switched an ACTIVE record off |
| `POST /doctor/team/{id}/restore` | access comes back as before (`409 team_member_changed` etc. unchanged); then switches the record back on only if `professional_hidden_at` is set; the outcome is `professional_reactivation` |
| `DELETE /doctor/team/{id}` | **new**, manager only (`403 team_manager_required` otherwise): removes the person from this clinic, or cancels a pending invitation. `204` (again `204` when already removed). `404 Team member not found` (another clinic or unknown), `409 clinic_owner_protected`, `409 cannot_remove_self`, `409 last_manager_protected`, `502 secretaria_unavailable` (nothing changed) |
| `POST /doctor/team/invites` | stores `professional_created_by_invite`; an e-mail whose personal account never got past its temporary password and has no clinic is invited the first-access way (new 72 h temporary password, the old one dies) |
| `GET /doctor/professionals`, `GET /doctor/secretaries` | no removed people; an inactive agenda record of a removed person is dropped from the roster |
| `GET /internal/tenants/{id}/professional-emails` | also skips REVOKED people (appointment notices stop) and removed ones (§16.6) |
| `GET /internal/tenants/{id}/professional-accounts`, `.../staff-roles` | skip removed rows (revoked ones already were skipped) |
| `/admin/tenants`, `/admin/tenants/{id}`, `/admin/users` | counts and lists ignore removed rows; deleting a clinic still deletes them all |

Consumes from secretarIA (internal, key-gated): `PUT /internal/tenants/{tenant_id}/professionals/{professional_id}/active`,
body `{active, only_if_unconfigured_invitee}` -> `200 {professional_id, is_active, was_active, changed}`; on
`active=true` the plan may refuse with `403 multi_professional_not_entitled` / `409 professional_limit_reached`; its own
`404` carries the detail `Unknown professional`. brain-api reads the answer as `ok | refused | not_found | unavailable`
(`services/secretaria_provisioning.set_professional_active`); every other answer, including a `404` without that exact
detail, is `unavailable` (fail closed). Response bodies are never logged: ids and status only.

A removed person who signs in (SPEC §9.13): `POST /auth/account/login` answers `200` with `memberships: []`,
`preferred_user_id: null`, `selection_state: "selection_required"`, `clinical_session: null` (the personal account and
the person's other clinics are untouched); a person without a personal account, or invited and never entered, gets
`401 Credenciais inválidas` on `/auth/account/login` and `/auth/token`. `/auth/account/select` for the removed clinic
answers `404 membership_not_found`.

## TASK-125 — Team invite: the answer leaves before the e-mail does (on main, not deployed)

No migration, no new setting. Deploy order (any order works): secretarIA API -> brain-api -> Portal. Behaviour, limits and
tests: `docs/CHECKPOINT_convite_rapido.md`.

| Route | Change |
|---|---|
| `POST /doctor/team/invites` | answers `delivery_status: "queued"` (it used to wait for the SMTP delivery and say `sent` / `failed`); the first-access e-mail (temporary password) or the membership invitation leaves right AFTER the answer and the row ends `sent` or `failed`. The final state is read from `GET /doctor/team` (`delivery_status`) |
| `POST /doctor/team/{id}/first-access/resend` | same: `queued` first, then `sent` / `failed` |
| `POST /doctor/team/{id}/restore` | **unchanged** (still delivers inline) |

`queued` is a value the contract already had (`not_requested`, `queued`, `sent`, `failed`). The job only sends, and only
records its result, while the invitation it was queued for still stands: same `credential_version`, still `queued`, not
revoked or removed, temporary password not expired (membership invitation: still pending, same token, not accepted, not
expired); a resend, cancel, revoke, removal or change of management in between wins and the old job does nothing (a change
of management also settles a still-`queued` first access back to `not_requested`). A server restart between the
answer and the job leaves the row `queued` until "Reenviar". Neither the temporary password, the link nor the address
is ever written to a log.

Sends to secretarIA (internal): `POST /internal/tenants/{tenant_id}/professionals` gains the optional body field
`defer_followups: true`, sent only for an Equipe doctor invite; a secretarIA that does not know it ignores it (the invite is
then slow as before, never wrong).
