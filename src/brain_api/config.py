"""Application configuration loaded from environment variables / .env file."""

import json
from functools import lru_cache

from pydantic import PositiveInt, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Strongly-typed settings. Values come from the environment or `.env`.

    Real environment variables always take precedence over the `.env` file.
    """

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # --- Application ---
    APP_ENV: str = "dev"
    LOG_LEVEL: str = "INFO"
    # Personal staff accounts and multi-clinic memberships: on by default (no env var needed).
    STAFF_MULTI_CLINIC_ENABLED: bool = True
    STAFF_ACCOUNT_CREDENTIALS_ENABLED: bool = True

    # --- Database (asyncpg driver) — brain's own database ---
    DATABASE_URL: str = "postgresql+asyncpg://brain:brain@localhost:5432/brain"

    # --- JWT (identity authority) ---
    # HS256 signing key, shared with precheck (shared mesh secret). Generate with
    # `openssl rand -hex 64`. Empty in dev fails closed at token issue/verify time.
    SECRET_KEY: str = ""
    # Previous signing key, accepted for VERIFICATION ONLY during a rotation window
    # (tokens are always minted with SECRET_KEY). Set to the old key while rotating,
    # then clear once every token minted with it has expired. See docs/key-rotation.md.
    SECRET_KEY_PREVIOUS: str = ""
    # Access-token lifetime in minutes (keep short; this token cannot be revoked
    # before it expires — the refresh token below is the revocable long-lived leg).
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    # Refresh-token lifetime in days. Stored HASHED server-side (revocable) and
    # rotated on every use; a presented-again (already-rotated) token revokes the
    # user's whole refresh family (reuse = theft signal).
    REFRESH_TOKEN_EXPIRE_DAYS: int = 14
    # Personal staff session (`__Host-staff_account`, POST /auth/account/resume, TASK-065):
    # the session row is renewed IN PLACE (stable id — every clinical token names it by
    # `account_sid`), and the value a resume just replaced stays valid for this many
    # seconds, answered without a new cookie. Two portal tabs (or two renewals in flight)
    # present the same cookie; without this window the second one read as theft and ended
    # the whole account. Presenting the replaced value AFTER the window is still the
    # reuse/theft signal. Same design as PATIENT_SESSION_ROTATION_GRACE_SECONDS.
    STAFF_ACCOUNT_SESSION_ROTATION_GRACE_SECONDS: int = 60
    # Whether the HttpOnly refresh COOKIE (core/cookies.py) carries a Max-Age.
    # True (default): a persistent cookie that lives as long as the refresh token
    # itself, so a reload or a new tab resumes the session silently. False: a
    # SESSION cookie with no Max-Age, which the browser drops when it closes —
    # closer to the per-tab sessionStorage behaviour this replaced, and the right
    # setting for a clinic whose reception desk is a shared machine. Either way
    # the server-side token keeps its own REFRESH_TOKEN_EXPIRE_DAYS lifetime and
    # stays revocable; this only decides how long the BROWSER holds it.
    REFRESH_COOKIE_PERSISTENT: bool = True
    # Max POST /auth/token + /auth/refresh attempts per client IP per minute
    # (in-process sliding window, same machinery as the demo limiter; fail-open).
    # 0 disables (hermetic tests set 0; production keeps the default).
    AUTH_RATE_LIMIT_PER_MIN: int = 10
    # Persisted per-ADDRESS ceiling on FAILED staff logins (TASK-098): the per-IP bucket
    # above is walked around by an attacker with many IPs; this one is not. A successful
    # login clears it. <=0 disables.
    STAFF_LOGIN_FAIL_MAX_PER_HOUR: int = 10
    STAFF_LOGIN_FAIL_MAX_PER_DAY: int = 30
    # Which direct peers may speak for the client in `X-Forwarded-For` (TASK-098, S2-02).
    # `client_ip` walks the header from the RIGHT, skipping every hop inside these networks,
    # and answers the first one outside them — so whatever a client wrote at the left end is
    # never read. An empty list uses the direct peer. Configure the actual trusted
    # ingress and any forwarding frontend in deployments that use a reverse proxy.
    TRUSTED_PROXY_CIDRS: str = ""
    # TASK-118: clinics that never pay (no Stripe action, webhook ignored, no meter, no
    # payment e-mails). Same variable and value as on the secretarIA worker. JSON list or
    # comma-separated UUIDs; parsed by `core/billing_exclusion.py`.
    APPOINTMENT_BILLING_EXCLUDED_TENANT_IDS: str = ""
    # Lifetime of the tenant-scoped secretarIA HUB token minted by
    # POST /doctor/secretaria/hub-token (scope="secretaria_hub"; NOT a user JWT).
    # secretarIA introspects it against /internal/secretaria/hub-token/verify.
    HUB_TOKEN_EXPIRE_MINUTES: int = 60
    # Lifetime of the PreCheck-compatible SSO handoff token (POST /sso/precheck/token).
    # This token BECOMES the PreCheck session (the ported dashboard stores it as its
    # `precheck_token` and uses it for every PreCheck-backend call), so its lifetime is
    # the PreCheck session length — matched to PreCheck's own `access_token_expire_minutes`
    # default of 60. The handoff is same-origin (written straight to localStorage, never
    # placed in a URL/Referer/log), so the usual "short bootstrap" rationale does not apply;
    # it is still short and unrevocable, per the auth-jwt-multitenant skill.
    PRECHECK_TOKEN_EXPIRE_MINUTES: int = 60

    # --- CORS (the Next.js Brain portal + secretarIA-frontend) ---
    # Allowed browser origins, one per product frontend. Accepts a JSON array
    # (`["https://a.com","https://b.com"]`) or the legacy comma-separated form
    # (`https://a.com,https://b.com`) — see `cors_origins` below for parsing.
    CORS_ALLOW_ORIGINS: str = "http://localhost:3000"

    # --- Demo request anti-spam ---
    # Max POST /demo-requests per client IP per minute (basic, in-process).
    DEMO_RATE_LIMIT_PER_MIN: int = 5

    # --- Launch-waitlist anti-spam (pre-launch buy gate, services/waitlist.py) ---
    # Max POST /public/launch-waitlist per client IP per minute. Its OWN bucket, not the
    # /public/* signup one: a pre-launch pricing-page form must never be able to eat the
    # budget the real checkout funnel depends on once PRODUCT_LAUNCHED flips to true.
    WAITLIST_RATE_LIMIT_PER_MIN: int = 5
    # Max POST /public/demo-visits per client IP per minute (TASK-126); its own bucket. One run
    # of the demo sends about four.
    DEMO_VISIT_RATE_LIMIT_PER_MIN: int = 12

    # --- Cold signup anti-spam (public checkout -> auto-provisioning, services/signup.py) ---
    # Max requests per client IP per minute across the three /public/* signup routes
    # (signup-intents, checkout-sessions, onboarding-status share ONE bucket — same
    # in-process/fail-open SlidingWindowLimiter as demo/auth; no Redis).
    SIGNUP_RATE_LIMIT_PER_MIN: int = 10
    # Persisted ceilings on POST /public/signup-email-code (TASK-115), on top of the bucket
    # above: per client IP (answers 429) and per e-mail address (silent: same 202, no mail).
    # Stored in `security_rate_events`, so a restart gives no fresh budget. <=0 disables.
    SIGNUP_CODE_IP_MAX_PER_HOUR: int = 20
    SIGNUP_CODE_IP_MAX_PER_DAY: int = 60
    SIGNUP_CODE_EMAIL_MAX_PER_HOUR: int = 5
    SIGNUP_CODE_EMAIL_MAX_PER_DAY: int = 10
    # Lifetime of the ONE-TIME onboarding token minted by GET /public/onboarding-status
    # once a signup intent finishes provisioning. Short-lived: the browser is expected to
    # redeem it via POST /auth/exchange-onboarding-token right away. Only its hash is
    # stored (signup_intents.onboarding_token_hash); every poll before redemption mints a
    # fresh one (rotates the hash), so an intercepted-but-unused token from an earlier
    # poll stops working immediately.
    ONBOARDING_TOKEN_EXPIRE_MINUTES: int = 15

    # --- Platform admin bootstrap (scripts/seed_admin.py) ---
    # Credentials for the single platform admin seeded into a fresh DB. The seed is
    # idempotent and reads ONLY from the environment — no admin password lives in code.
    # The password is bcrypt-hashed on insert and never logged.
    ADMIN_EMAIL: str = ""
    ADMIN_PASSWORD: str = ""

    # --- Admin "doctor mode" impersonation (the portal's "Modo médico" switch) ---
    # Email of the tenant (clinic) owner that an admin's one-click "Modo médico" enters.
    # POST /admin/impersonate/token mints a tenant-scoped doctor token for THIS user, so a
    # platform admin can use the doctor portal + PreCheck/secretarIA with REAL data while
    # developing the website + API — without a second login. The target MUST be a
    # doctor/manager that carries a tenant_id (else the endpoint returns 404; an
    # admin must never become a "doctor with no tenant"). Defaults to the seeded dev clinic
    # (scripts/seed_dev.py); in production set it to a real sandbox clinic owner's email.
    # This is admin-impersonation — a deliberate exception to "admin SSO is not wired"
    # (CONTRACTS §11.3); every mint is logged at WARNING with the acting admin + target.
    IMPERSONATION_DEMO_EMAIL: str = "dra.demo@clinica.com.br"

    # --- Service-to-service (BFF proxy into precheck) ---
    # Base URL of the PreCheck backend, e.g. http://precheck:8000 on the internal
    # network (empty in dev disables the proxy routes' upstream call). brain-api proxies
    # admin "anamneses"/"metrics" and doctor "anamneses" to precheck, FORWARDING the
    # caller's brain JWT (precheck validates it itself via brain_auth) — no separate
    # internal key here.
    PRECHECK_BASE_URL: str = ""
    # Timeout (seconds) for the precheck proxy httpx client.
    PRECHECK_TIMEOUT_SECONDS: float = 10.0
    # PreCheck's internal/n8n token (X-Internal-Token), used ONLY for the LGPD privacy
    # orchestration (services/privacy.py -> PreCheck POST /api/v1/internal/privacy/*,
    # CONTRACTS.md §14). A DIFFERENT mechanism from the forwarded-brain-JWT proxy above:
    # this is a service credential, not the caller's token. Empty here => the precheck
    # leg of an erasure/export reports "skipped_unconfigured" (the rest of the
    # orchestration still runs). NEVER logged.
    PRECHECK_INTERNAL_TOKEN: str = ""
    # Base URL of the (internal-only) secretaria service, e.g. http://secretaria:8000 on
    # the internal network. Used by the /doctor appointments + patients data calls
    # (services/secretaria_internal.py, with X-Internal-Api-Key) AND the admin connection
    # (services/secretaria_client.py, with X-Admin-Token). Empty in dev → the data calls
    # return an empty page; the admin routes raise 503.
    SECRETARIA_BASE_URL: str = ""

    # --- Internal service-to-service key (into secretaria) ---
    # ACTIVE: sent as X-Internal-Api-Key when brain-api calls secretaria's /internal/*
    # (appointments + patients for the doctor portal; services/secretaria_internal.py).
    # MUST equal secretaria's OWN INTERNAL_API_KEY byte-for-byte or secretaria rejects the
    # call (401/403); brain-api then surfaces 502. Empty here → the data calls fail closed
    # to an empty page (no upstream call). A random machine secret — NEVER logged. This is
    # a DIFFERENT mechanism from SECRETARIA_ADMIN_TOKEN below (X-Admin-Token / /admin/*).
    SECRETARIA_API_KEY: str = ""
    # Previous shared key, accepted for VERIFICATION ONLY on brain-api's own inbound
    # /internal/* surface during a rotation window (outbound calls always send the
    # current SECRETARIA_API_KEY). See docs/key-rotation.md.
    SECRETARIA_API_KEY_PREVIOUS: str = ""

    # --- secretaria admin (cross-API admin connection into secretaria's /admin/*) ---
    # secretaria has NO user/role system; its only privileged surface is `/admin/*`, guarded
    # by the `X-Admin-Token` header checked against secretaria's OWN `ADMIN_TOKEN` env var
    # (secretaria api/admin.py: require_admin). That is a DIFFERENT mechanism from
    # SECRETARIA_API_KEY/X-Internal-Api-Key above, so it needs its own value here. A brain
    # PLATFORM ADMIN cannot "log in" to secretaria — instead brain-api calls secretaria's
    # admin routes on the admin's behalf, presenting this token. It MUST equal secretaria's
    # ADMIN_TOKEN byte-for-byte or secretaria returns 403; empty here fails closed (brain-api
    # raises 503 before any call). It guards a DESTRUCTIVE wipe endpoint — treat it as a
    # production credential and NEVER log it.
    SECRETARIA_ADMIN_TOKEN: str = ""
    # Timeout (seconds) for the secretaria admin httpx client.
    SECRETARIA_TIMEOUT_SECONDS: float = 10.0
    # Timeout (seconds) of the visit-merge STATE question asked on every `/pending/status` poll
    # of a verified visit (TASK-107). Much shorter than the general one: the Portal polls every
    # 4 s, and a slow answer is simply "keep waiting".
    SECRETARIA_MERGE_STATE_TIMEOUT_SECONDS: float = 3.0

    # --- Stripe billing (stripe-billing-entitlements skill) ---
    # Secret API key (sk_test_... / sk_live_...). Empty disables the billing endpoints
    # (503 billing_not_configured) — reads NEVER call Stripe either way.
    STRIPE_SECRET_KEY: str = ""
    # Webhook endpoint signing secret (whsec_...) for POST /webhooks/stripe. Empty
    # fails CLOSED: the webhook rejects every delivery (400).
    STRIPE_WEBHOOK_SECRET: str = ""
    # JSON object mapping catalog ids (plans AND add-ons, services/catalog.py) to
    # Stripe price ids, e.g. {"secretaria_basico": "price_123", "ehr": "price_456"}.
    # Per-environment (test vs live prices); the catalog itself never hardcodes one.
    STRIPE_PRICE_MAP: str = "{}"
    # Payment return routes are derived from FRONTEND_BASE_URL below.
    # Stripe API base + client timeout (base overridable only for local stubs).
    STRIPE_API_BASE: str = "https://api.stripe.com"
    STRIPE_TIMEOUT_SECONDS: float = 15.0
    # Stripe API version pinned on EVERY outgoing request (`Stripe-Version` header,
    # services/billing.py::_stripe_headers) — TASK-115: `2025-07-30.basil` is the version
    # that introduced flexible billing mode and moved `current_period_start/end` from the
    # subscription onto each subscription item. Do NOT bump to `2025-09-30.clover` or later
    # without a review of every parser. This pins only what WE send: the webhook endpoint's
    # own API version (the shape of events Stripe delivers) is set in the Stripe Dashboard
    # (TASK-115 Plan 5). The parsers accept both shapes (`billing.subscription_period` reads
    # the top-level period when present, else the items'), so the dashboard switch and this
    # pin can land in either order.
    STRIPE_API_VERSION: str = "2025-07-30.basil"
    # Currency for the cold-signup SETUP-mode Checkout Session. Required by Stripe there
    # and there only: a setup session carries no line items, so it cannot infer a currency
    # the way subscription mode does (which reads it off the prices) — omitting it makes
    # Stripe reject the request outright. Drives which payment methods the page offers.
    STRIPE_SETUP_CURRENCY: str = "brl"
    # Trial length (days) when > 0, applied ONLY as a top-level trial_period_days on the
    # subscription the cold-signup webhook creates for a plan with secretarIA
    # (services/billing.py::_create_subscription_for_signup — that path's Checkout Session
    # is mode=setup and carries no subscription). The authenticated monthly checkout and the
    # yearly setup-mode flow never carry a trial (TASK-115: `_apply_trial` has no caller).
    # The same value also sizes the WhatsApp test window (api/onboarding.py restart,
    # services/onboarding_sync.py deadline), all inert at 0. Default 0/off, and the owner
    # decided on 2026-12-09 to keep it 0 (no test period); when > 0,
    # services.billing.harden_charge ends the trial early once the tenant reaches 'ativo'.
    STRIPE_TRIAL_PERIOD_DAYS: int = 0

    # Server-side LAUNCH GATE for `POST /billing/add-product` with product=secretaria
    # (TASK C, decision D6). brain-frontend's PRODUCT_LAUNCHED (app/(site)/_lib/launch.ts) is a
    # UI-only constant; without this flag a PreCheck clinic could add secretarIA by calling the
    # API directly while the product is not on sale. Default OFF = blocked (403
    # product_not_launched). Turn it on together with PRODUCT_LAUNCHED, never before.
    BILLING_ADD_SECRETARIA_ENABLED: bool = False
    # Stripe Meter event_name for the billable_patients metered add-on price
    # (services/usage.py forwards a meter event after a successful billable_patients
    # usage record when this AND the tenant's stripe_customer_id are both set). Unset
    # disables the forward entirely (metering-only, no billing impact either way).
    STRIPE_METER_EVENT_BILLABLE_PATIENTS: str | None = None
    # Stripe Meter event_name for the active_professionals metered PLAN price (the fully
    # metered secretaria_basico model, R$80/active professional/month). Same forwarding
    # contract as STRIPE_METER_EVENT_BILLABLE_PATIENTS above: services/usage.py forwards a
    # meter event after a successful active_professionals usage record when this AND the
    # tenant's stripe_customer_id are both set; unset disables the forward entirely
    # (metering-only, no billing impact either way).
    STRIPE_METER_EVENT_ACTIVE_PROFESSIONALS: str | None = None
    # Stripe Meter event_name for the reminders metered PLAN price (24h/1h appointment
    # reminders sent OUTSIDE the WhatsApp 24h window — the third leg of the fully metered
    # secretaria_basico model, alongside billable_patients/active_professionals above).
    # Same forwarding contract: services/usage.py forwards a meter event after a
    # successful "reminders" usage record (emitted by secretarIA's reminders plugin, one
    # per billable HSM template send) when this AND the tenant's stripe_customer_id are
    # both set; unset disables the forward entirely (metering-only, no billing impact
    # either way).
    STRIPE_METER_EVENT_REMINDERS: str | None = None
    # --- Per-appointment billing (TASK-115, services/meter_delivery.py) ------------------
    # Stripe Meter event_name of the booked-appointment price (production value
    # `secretaria_booked_appointment`). Unset while delivery is on = rows WAIT (stay pending,
    # nothing lost) until it is configured.
    STRIPE_METER_EVENT_BOOKED_APPOINTMENTS: str | None = None
    # Master switch of the delivery to Stripe (inline attempt + sweep). Off: rows are still
    # recorded `pending` and are delivered once the owner turns it on.
    USAGE_METER_DELIVERY_ENABLED: bool = False
    # Seconds between two sweeps of the pending rows (only when the switch above is on).
    USAGE_METER_SWEEP_SECONDS: int = 300

    # --- PreCheck billing (precheck-billing round) ---
    # PreCheck bills FLAT-PRICE-plus-quota, never metered (unlike secretaria_basico above):
    # each PreCheck plan grants a monthly consultation quota (services/catalog.py's
    # LIMIT_PRECHECK_CONSULTATIONS), read from these three settings AT CATALOG IMPORT TIME
    # (services/catalog.py's PLANS construction) rather than hardcoded like every other
    # plan limit — a deliberate exception so an operator can retune the quota (a promo, a
    # temporary bump) with an env change + restart, no code deploy. Changing these after
    # the process has started has NO effect until restart (catalog.py reads them once).
    PRECHECK_START_CONSULTATIONS_PER_MONTH: int = 50
    PRECHECK_BASIC_CONSULTATIONS_PER_MONTH: int = 100
    PRECHECK_ADVANCED_CONSULTATIONS_PER_MONTH: int = 300
    # One avulso PreCheck consultation (POST /billing/precheck/topup, a one-off
    # mode=payment Checkout Session — services/billing.py::
    # create_precheck_topup_checkout_session). The price is per UNIT and is sent to Stripe
    # inline from PRECHECK_TOPUP_UNIT_AMOUNT_CENTS (R$ 3,00 — owner, TASK-119), so no Stripe
    # Price needs to exist for it. The doctor names the quantity in the BRAIN UI and we bill
    # `quantity x unit amount`; the credits bought never expire. The minimum is one
    # consultation (R$ 3,00 is above Stripe's smallest BRL charge); the maximum is only a
    # typo/abuse guard. Both are enforced server-side regardless of what the frontend
    # sends, and the RESULTING quantity is stamped into the Checkout Session's
    # `metadata.quantity` AT PURCHASE TIME — the webhook grant reads it back from the
    # event's own metadata, never from live settings, so retuning these can never alter a
    # purchase already paid for.
    PRECHECK_TOPUP_UNIT_AMOUNT_CENTS: int = 300
    PRECHECK_TOPUP_MIN_QUANTITY: int = 1
    PRECHECK_TOPUP_MAX_QUANTITY: int = 1000
    # What one appointment booked by the secretarIA costs, as SHOWN on the billing page
    # (GET /billing/secretaria/usage). Display only: the charge itself is the metered Stripe
    # Price behind `booked_appointments`; keep the two equal.
    SECRETARIA_APPOINTMENT_FEE_CENTS: int = 500
    # An urgent message the operator shows on every screen of every clinic (GET /notices,
    # services/portal_notices.py), e.g. an outage. Both empty = no message.
    PORTAL_EMERGENCY_NOTICE_TITLE: str = ""
    PORTAL_EMERGENCY_NOTICE_BODY: str = ""
    # Shared secret PAIR for PreCheck's OWN inbound `/internal/precheck/*` surface
    # (api/internal_precheck.py: X-Internal-Api-Key, secrets.compare_digest, fail CLOSED
    # when unset). A SEPARATE service identity from SECRETARIA_API_KEY above — PreCheck
    # must never be able to call brain-api using secretarIA's key or vice versa (each mesh
    # caller gets its own credential, auth-jwt-multitenant skill). NEVER logged.
    PRECHECK_API_KEY: str = ""
    # Rotation window ONLY: the previous key, accepted for VERIFICATION ONLY while both
    # services flip to the new value (docs/key-rotation.md). Leave empty otherwise.
    PRECHECK_API_KEY_PREVIOUS: str = ""

    # --- Onboarding / multi-professional (CONTRACT_onboarding_v1.md) ---
    # Meta Graph API app credentials for the WhatsApp Embedded Signup authorization-code
    # exchange (POST /doctor/onboarding/attempts -> services/meta_graph.py). Empty ->
    # the exchange is skipped/fails soft: an attempt carrying a `code` with no configured
    # app credentials just records as a normal 'fail' attempt
    # (error_code="token_exchange_failed"), never a 500.
    META_APP_ID: str = ""
    META_APP_SECRET: str = ""
    META_GRAPH_BASE_URL: str = "https://graph.facebook.com/v23.0"
    # Meta Embedded Signup config id. The FRONTEND needs its own copy
    # (NEXT_PUBLIC_META_APP_ID / NEXT_PUBLIC_META_ES_CONFIG_ID) to drive the JS SDK; this
    # is the backend's copy, surfaced read-only via GET /doctor/onboarding's
    # `embedded_signup` block so the portal can tell whether the flow is configured
    # without hardcoding a second source of truth. Not a secret (Meta's JS SDK takes an
    # equivalent config id client-side too) — unlike META_APP_SECRET, safe to echo back.
    META_ES_CONFIG_ID: str = ""
    # The Embedded Signup `extras.featureType` value that turns on the Coexistence flow
    # (onboarding of an existing WhatsApp Business app user, as opposed to a brand-new
    # number) — echoed read-only via GET /doctor/onboarding's `embedded_signup` block
    # (schemas/onboarding.py::EmbeddedSignupOut.coexistence_feature_type) so the frontend
    # can decide whether to offer "já uso este número no WhatsApp Business" alongside the
    # standard new-number flow. Empty ⇒ the coexistence option is not offered in the
    # portal. Not a secret (Meta's JS SDK takes the same string client-side) — unlike
    # META_APP_SECRET, safe to echo back.
    META_ES_COEXISTENCE_FEATURE_TYPE: str = "whatsapp_business_app_onboarding"
    # Public base of brain-frontend: payment returns, legacy invites and password reset.
    FRONTEND_BASE_URL: str = "http://localhost:3000"
    # Public origin of the unified portal: staff /login and patient /clinicas/.
    # Never inferred from a browser-supplied Origin. Empty disables invite links.
    # Defaults to the deployed Brain-Message frontend; override with the env var for a custom domain.
    BRAIN_MESSAGE_PUBLIC_URL: str = (
        "https://precheckv2-brain-message-frontend.cpux9k.easypanel.host"
    )
    # Fallback for the ativo transition when secretaria's Coexistence "mode resolved"
    # signal (history/smb_app_state_sync webhook fields, secretaria-side) never arrives:
    # a tenant whose WhatsApp `connected_at` is older than this many hours is treated as
    # mode-resolved anyway, so a stalled/missing signal can never permanently block
    # activation (services/onboarding_sync.py refresh_config_status).
    MODE_RESOLVE_FALLBACK_HOURS: int = 24
    # Throttle for the config-status pull from secretaria (services/onboarding_sync.py,
    # in-process TTL cache — no Redis in this service): GET /doctor/onboarding /
    # GET /doctor/professionals refresh at most once per this many seconds per tenant.
    CONFIG_STATUS_PULL_TTL_SECONDS: int = 60
    # Lifetime of a professional-invite token (POST /doctor/professionals/invites ->
    # POST /auth/exchange-invite-token). Same hashed-at-rest / single-use scheme as the
    # onboarding token (ONBOARDING_TOKEN_EXPIRE_MINUTES) but expressed in hours (a human
    # is expected to check their invite email within days, not minutes).
    INVITE_TOKEN_EXPIRE_HOURS: int = 72
    # Lifetime of a password-reset token (POST /auth/password-reset/request ->
    # /confirm). Expressed in MINUTES, not hours like the invite above: a reset link is
    # a credential-recovery secret sitting in an inbox, so it is deliberately the
    # shortest-lived token in the service. 15 minutes: since TASK-056 it is minted only
    # AFTER a correct e-mailed code, so it covers just the new-password screen.
    PASSWORD_RESET_TOKEN_EXPIRE_MINUTES: int = 15

    # --- Password reset by e-mailed code (POST /auth/password-reset/request ->
    # /verify-code -> /confirm). A 6-digit code IS guessable: what protects it is the
    # per-code attempt ceiling, the per-user hourly issue cap and the short expiry —
    # together at most 25 guesses per hour against 10^6 values.
    PASSWORD_RESET_CODE_EXPIRE_MINUTES: int = 10
    PASSWORD_RESET_CODE_MAX_ATTEMPTS: int = 5
    PASSWORD_RESET_CODE_MAX_PER_HOUR: int = 5
    # Per-ADDRESS request bucket (per minute), on top of the per-IP auth bucket.
    PASSWORD_RESET_EMAIL_RATE_LIMIT_PER_MIN: int = 3

    # --- Outbound authentication e-mail (services/mailer.py) ---
    # brain-api's own SMTP. Empty SMTP_HOST = mail OFF: every send returns False and
    # logs `email_not_configured`; startup logs `email_smtp_not_configured` once.
    # Values live ONLY in the deployed service settings (EasyPanel), never in the repo.
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True
    EMAIL_FROM_ADDRESS: str = ""
    EMAIL_FROM_NAME: str = "Brain"

    # --- Brain-Message patient access (OTP by e-mail + the patient session) ---
    # The patient's end of the second channel. A patient is NOT a `users` row: they prove
    # an e-mail with a short code and get a purpose-scoped session
    # (core/security.py PATIENT_TOKEN_SCOPE) that can reach exactly one tenant.
    #
    # Access-token lifetime, mirroring ACCESS_TOKEN_EXPIRE_MINUTES. The short leg carries
    # its session row's id (`sid`), so a logout that kills the row kills it too; it stays
    # short anyway, because a bearer copied out of memory needs no row to be replayed
    # until the moment that row is revoked.
    PATIENT_TOKEN_EXPIRE_MINUTES: int = 30
    # CEILING of the revocable leg (the `__Host-patient_session` cookie + its
    # `message_patient_sessions` row) measured from the LAST renewal, not from the login:
    # `POST /patient-access/refresh` slides both the row's `expires_at` and the cookie's
    # `Max-Age` forward by this much every time the portal reopens, so a patient who comes
    # back with any regularity never meets it. It only bites a phone that stayed away for
    # this long in a row. 90 days is the owner's decision (2026-09-14, chosen over keeping
    # 30): the portal has to feel like WhatsApp — open it, you are in — and a monthly code
    # was the opposite of that. What bounds a stolen cookie is not this number but
    # rotate-on-use + reuse detection (`services/patient_access.py::rotate_patient_session`)
    # and the account-wide logout.
    PATIENT_SESSION_EXPIRE_DAYS: int = 90
    # After a refresh rotates the cookie, the value it REPLACED keeps working for this many
    # seconds — answering with a fresh access token but no new cookie. The portal polls
    # several product threads (and several clinics) at once, so two renewals can be in
    # flight with the same cookie; the staff client had to add a single-flight lock for
    # exactly this (`Brain-Message-Frontend/lib/real/brain-session.ts`). Presenting the
    # replaced value AFTER this window is the reuse/theft signal, and revokes the account.
    # Short on purpose: it only has to cover requests that were already in flight.
    PATIENT_SESSION_ROTATION_GRACE_SECONDS: int = 60
    # Digits in the emailed code. Six is the ceiling of what a patient will retype from
    # a phone; the brute-force budget it implies is spent by PATIENT_OTP_MAX_ATTEMPTS
    # below, NOT by the code length.
    PATIENT_OTP_LENGTH: int = 6
    # How long a code stays good. Short on purpose ("expira em poucos minutos"): the
    # whole window in which an intercepted e-mail is worth anything.
    PATIENT_OTP_EXPIRE_MINUTES: int = 10
    # Wrong guesses one challenge tolerates before it is burned. This is the real
    # anti-brute-force ceiling for a 6-digit code, and it is deliberately independent of
    # the per-IP limiter, which an attacker with many IPs would otherwise walk around.
    PATIENT_OTP_MAX_ATTEMPTS: int = 5
    # Per-IP budget for POST /patient-access/request-otp, matching the demo/waitlist
    # capture limiters (the other two unauthenticated routes that send e-mail).
    PATIENT_OTP_RATE_LIMIT_PER_MIN: int = 5
    # Durable send limits shared by every entry point, including the internal chat route.
    # The daily limit also bounds the number of newly issued challenge scopes.
    PATIENT_OTP_EMAIL_RATE_LIMIT_PER_MIN: int = 3
    # Per-IP budget for POST /patient-access/verify-otp. Separate bucket from request-otp:
    # a client legitimately requests once and verifies once, and sharing a bucket would
    # let a burst of requests lock a patient out of finishing their own login.
    PATIENT_VERIFY_RATE_LIMIT_PER_MIN: int = 10
    # --- Persisted per-ADDRESS ceilings (TASK-098, revokes the S2-01 risk acceptance) -----
    # Stored in the database (`security_rate_events`), so neither a restart nor a second
    # worker resets them, and re-issuing a code does NOT reset them (the per-challenge
    # Unscoped OTPs issued by the older release still use these shared failure ceilings.
    # Every leg that issues or verifies the account code spends them: request-otp,
    # pending/request-otp, pending/verify-otp, verify-otp and the internal pending-otp pair.
    # Reference: PASSWORD_RESET_CODE_MAX_PER_HOUR (the staff recovery code). <=0 disables.
    PATIENT_OTP_ISSUE_MAX_PER_HOUR: int = 5
    PATIENT_OTP_ISSUE_MAX_PER_DAY: int = 10
    # Wrong guesses for one address, summed over every code it was sent. A right guess clears
    # them; while either window is full every guess — right or wrong — is refused.
    PATIENT_OTP_FAIL_MAX_PER_HOUR: int = 10
    PATIENT_OTP_FAIL_MAX_PER_DAY: int = 20
    # --- The clinic registers a patient by e-mail (TASK-112) ------------------------------
    # The code is read out to the receptionist, often hours later (the patient checks the
    # inbox at home), so it lives longer than a login code. What bounds guessing is
    # PATIENT_OTP_MAX_ATTEMPTS per code plus the send ceilings below; and the code only ever
    # finishes that one registration, it never opens the account.
    STAFF_PATIENT_REGISTRATION_CODE_HOURS: int = 24
    # An unfinished registration leaves the waiting list this long after its last code.
    STAFF_PATIENT_REGISTRATION_KEEP_DAYS: int = 7
    # Codes one clinic may send in total, and to one same address. <=0 disables.
    STAFF_PATIENT_REGISTRATION_MAX_PER_HOUR: int = 60
    STAFF_PATIENT_REGISTRATION_MAX_PER_DAY: int = 200
    STAFF_PATIENT_REGISTRATION_EMAIL_MAX_PER_HOUR: int = 3
    STAFF_PATIENT_REGISTRATION_EMAIL_MAX_PER_DAY: int = 5
    # Per-ACCOUNT budget for the authenticated routes that hand out a clinic session without
    # a code: POST /patient-access/clinics (the invite) and the transition-only
    # POST /patient-access/siblings/{tenant_id}/confirm. Keyed by the account, not the IP
    # (api/patient_access.py `_link_limiter` says why an IP key fails behind the portal
    # proxy). The name predates the invite model; kept so no deployed env var changes.
    PATIENT_LINK_RATE_LIMIT_PER_MIN: int = 10
    # How long after the CODE that opened the login session a sibling clinic can still be
    # confirmed for the FIRST time. Linking changes what one credential reaches, so it is
    # treated as a sensitive account change that needs a recent proof (OWASP ASVS 5.0
    # 7.5.1). Measured from the row's `created_at` — the moment of the code — and NOT
    # slid by `POST /patient-access/refresh`, on purpose: a refresh proves possession of
    # a cookie, not of the inbox, and this window is what keeps "prove once" from becoming
    # "link at any time in the next 90 days". A clinic ALREADY linked is a different case
    # and needs no window: the refresh reopens it on the strength of the recorded consent
    # (`PatientRefreshOut.linked_sessions`). Equal to PATIENT_TOKEN_EXPIRE_MINUTES today.
    # NO LONGER READ since the invite model (2026-09-15): a clinic enters an account by the
    # patient's gesture (its link or pasted code), never by a recent-login confirmation.
    # Still declared only so a deployed env var stays harmless.
    PATIENT_LINK_CONFIRM_WINDOW_MINUTES: int = 30
    # --- The PENDING visit (2026-09-16): chat first, e-mail later, code last -------------
    # How long a visitor who has proven NOTHING can keep talking on one device. Hours, not
    # the account cookie's months: what this carries is an unfinished conversation, and the
    # owner's flow expects the code within the same sitting (greeting -> e-mail -> LGPD ->
    # booking -> code). 24h leaves room for "I will finish this tonight" without leaving
    # anonymous rows reachable for a season. Raising it costs storage and widens the window
    # in which a stolen device resumes someone else's conversation; lowering it below a few
    # hours starts dropping real bookings mid-flow.
    PATIENT_PENDING_EXPIRE_HOURS: int = 24
    # The address remains transient until the code proves it. Missing Redis refuses new claims.
    PATIENT_PENDING_EMAIL_REDIS_URL: SecretStr = SecretStr("")
    # As long as the visit itself (PATIENT_PENDING_EXPIRE_HOURS; the store also caps it by the
    # visit's own expiry): an address that vanished mid-visit would let the booking go through
    # without asking for the code.
    PATIENT_PENDING_EMAIL_TTL_SECONDS: PositiveInt = 86_400
    # Dedicated Fernet key shared with secretarIA for the authenticated recovery of its card copy.
    PORTAL_OTP_PRESENTATION_KEY: SecretStr = SecretStr("")
    # --- Retention of EMPTY visits (TASK-042, owner 2026-10-09) ---------------------------
    # A visit that only opened the link (no e-mail typed, not verified, secretarIA confirms
    # no patient message) is deleted on both sides after VISIT_RETENTION_HOURS. A visit with
    # a typed e-mail is NEVER deleted (owner's decision). Off by default; the first production
    # round runs with DRY_RUN on (counts only, deletes nothing) and needs the owner's sign-off
    # before DRY_RUN is turned off. `services/portal/visit_retention.py`.
    VISIT_RETENTION_ENABLED: bool = False
    VISIT_RETENTION_DRY_RUN: bool = True
    VISIT_RETENTION_HOURS: int = 24
    # Visits examined per round, and rounds per hour. Small on purpose: one secretarIA call
    # per visit, and nothing here is urgent.
    VISIT_RETENTION_BATCH_SIZE: int = 50
    VISIT_RETENTION_INTERVAL_MINUTES: int = 60
    # Per-IP budget for POST /patient-access/pending and POST /patient-access/clinics/lookup —
    # the only two UNAUTHENTICATED routes that touch the database without a code. The first
    # writes (an identity + a session per call), so its budget is what stops a script from
    # filling `message_patients` with anonymous rows; the second only reads. Keyed by IP
    # because there is nothing else to key by before a session exists — which is also why it
    # is deliberately tighter than the OTP buckets.
    PATIENT_PENDING_RATE_LIMIT_PER_MIN: int = 5
    # --- Attachments on the Brain-Message channel (2026-09-18) ----------------------------
    # The SIZE and TYPE limits are deliberately NOT settings: they are the cross-repo contract
    # and live as constants in core/attachments.py, so no env var can make this edge accept a
    # file secretarIA then refuses. Only the operational knobs live here
    # (docs/CHECKPOINT_brain_message_anexos.md).
    # Kill switch for NEW uploads. Off = every product answers the 422
    # `attachment_unsupported_for_product` PreCheck already answers; files already stored stay
    # readable. Also the lever for the deploy order: brain-api live before secretarIA's side.
    PATIENT_ATTACHMENTS_ENABLED: bool = True
    # Per-PATIENT budget for uploads; a text message spends nothing, exactly as before. Keyed
    # by the identity for the reason PATIENT_LINK_RATE_LIMIT_PER_MIN is keyed by the account
    # (an IP key fails behind the portal proxy). The byte ceiling it implies is this x 20 MiB
    # per minute per patient; there is deliberately no second, byte-window limiter.
    PATIENT_ATTACHMENT_RATE_LIMIT_PER_MIN: int = 10
    # Per trusted client address for valid pending uploads, in addition to the identity cap.
    PATIENT_PENDING_ATTACHMENT_RATE_LIMIT_PER_MIN: int = 20
    # TEXT messages to a product thread (TASK-098, S2-03): every one becomes an AI turn
    # upstream. Per identity, plus — for visitors whose e-mail is not verified — one budget
    # shared by the whole clinic, because `POST /pending` mints a fresh identity per call
    # (same shape as the two attachment budgets above). An idempotent replay spends nothing.
    PATIENT_MESSAGE_RATE_LIMIT_PER_MIN: int = 20
    PATIENT_PENDING_MESSAGE_RATE_LIMIT_PER_MIN: int = 60
    # Before verification, an origin can use more than one visit. This additional
    # per-process bucket covers secretarIA text and the legacy visit's code request. Equal to
    # the per-clinic budget above, so several patients on one clinic's Wi-Fi are not held
    # tighter than before. Behind a proxy it depends on TRUSTED_PROXY_CIDRS: without it every
    # visitor of every clinic is the same origin (0 disables this bucket).
    PATIENT_PENDING_SECRETARIA_ORIGIN_RATE_LIMIT_PER_MIN: int = 60
    # Per-PATIENT budget for the paged-list route `.../messages/{id}/options` (TASK-082: the
    # Portal's scroll and search through a long list). Keyed by the identity, for the reason
    # `PATIENT_ATTACHMENT_RATE_LIMIT_PER_MIN` is (an IP key fails behind the portal proxy). One
    # scroll page is 10 rows and a typed search is debounced, so 60 a minute is a patient who
    # scrolls a 600-row list or retypes a search every second — far beyond a person, well below a
    # script. Per process and fail-open, like every limiter here; 0 disables it.
    PATIENT_OPTIONS_RATE_LIMIT_PER_MINUTE: int = 60
    # Timeout of the two hops that carry a FILE (the multipart inbound and the media stream).
    # Longer than SECRETARIA_TIMEOUT_SECONDS because the product stores the bytes before it
    # answers; httpx applies it per network operation, not to the whole transfer.
    ATTACHMENT_UPSTREAM_TIMEOUT_SECONDS: float = 60.0
    # --- The secretarIA -> PreCheck hand-off on the PORTAL (founder, 2026-10-19) ----------
    # "secretarIA and PreCheck share the patient Portal and nothing else (for now)." Off = the
    # Portal leg of POST /internal/precheck-handoff (`external_id`) answers 403
    # `precheck_portal_handoff_disabled` WITHOUT calling PreCheck: a booking made with
    # secretarIA no longer opens the patient's pre-consult behind their back (PreCheck's own
    # welcome and a second LGPD consent, which the Portal then switched them to). PreCheck opens
    # only when the patient goes there: a `produto=precheck` link (`_open_if_precheck`) or a
    # message in that tab. secretarIA reads the 403 as "not entitled" and stays silent. The
    # WhatsApp leg (`phone_number`) is untouched. On = TASK-004's behaviour, kept whole as the
    # lever for "for now" — never turn it on without the founder.
    PORTAL_PRECHECK_HANDOFF_ENABLED: bool = False

    @property
    def STRIPE_CHECKOUT_SUCCESS_URL(self) -> str:
        return f"{self.FRONTEND_BASE_URL.strip().rstrip('/')}/app?checkout=success"

    @property
    def STRIPE_CHECKOUT_CANCEL_URL(self) -> str:
        return f"{self.FRONTEND_BASE_URL.strip().rstrip('/')}/app?checkout=cancelled"

    # A PreCheck top-up returns straight to the billing page, which says what happened.
    @property
    def PRECHECK_TOPUP_SUCCESS_URL(self) -> str:
        return f"{self.FRONTEND_BASE_URL.strip().rstrip('/')}/app/billing/?recarga=ok"

    @property
    def PRECHECK_TOPUP_CANCEL_URL(self) -> str:
        return f"{self.FRONTEND_BASE_URL.strip().rstrip('/')}/app/billing/?recarga=cancelada"

    @property
    def STRIPE_SIGNUP_CHECKOUT_SUCCESS_URL(self) -> str:
        base = self.FRONTEND_BASE_URL.strip().rstrip("/")
        return f"{base}/checkout/sucesso/?session_id={{CHECKOUT_SESSION_ID}}"

    @property
    def STRIPE_SIGNUP_CHECKOUT_CANCEL_URL(self) -> str:
        return f"{self.FRONTEND_BASE_URL.strip().rstrip('/')}/checkout/cancelado/"

    @property
    def STRIPE_PORTAL_RETURN_URL(self) -> str:
        return f"{self.FRONTEND_BASE_URL.strip().rstrip('/')}/app"

    @property
    def cors_origins(self) -> list[str]:
        """Parse CORS_ALLOW_ORIGINS into a clean list of origins.

        Accepts a JSON array (`["https://a.com","https://b.com"]`) — the value
        starts with `[` — or falls back to the legacy comma-separated form
        (`https://a.com,https://b.com`); a malformed JSON array degrades to
        empty rather than raising, so a typo in EasyPanel fails closed (CORS
        rejects everyone) instead of crashing every request through this
        service (`services/entitlements.py` and every DB-touching route sit
        behind the same process, so `Settings()` must never raise here).

        Trailing slashes are stripped because Starlette's CORSMiddleware
        matches the request's `Origin` header EXACTLY, and an origin is
        scheme+host+port by definition — a browser never sends the trailing
        slash. Configuring `https://app.example.com/` would therefore reject
        every real browser request with a 400 "Disallowed CORS origin" while
        looking correct in the panel. Surrounding quotes are stripped for the
        same reason: some deploy panels persist the value with the quotes
        included. Mirrors secretarIA's `config.py::cors_origins` hardening
        (same bug class bit that service's CORS_ALLOW_ORIGINS on 2026-07-29).
        """
        raw = self.CORS_ALLOW_ORIGINS.strip()
        if raw.startswith("["):
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                parsed = []
            entries = [str(o) for o in parsed] if isinstance(parsed, list) else []
        else:
            entries = raw.split(",")
        origins: list[str] = []
        for entry in entries:
            origin = entry.strip().strip("'\"").rstrip("/")
            if origin:
                origins.append(origin)
        return origins

    @property
    def is_production(self) -> bool:
        return self.APP_ENV.lower() in {"production", "prod"}


@lru_cache
def get_settings() -> Settings:
    """Return a cached Settings instance (read once per process)."""
    return Settings()
