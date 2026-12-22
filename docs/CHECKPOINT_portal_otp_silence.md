# Portal OTP pause (TASK-109)

The Portal waits for a code in the clinic's conversation. secretarIA owns the pause for that
conversation. The switchboard forwards the thread's `paused` flag and the send result
`{"status": "paused"}`. An older browser can use the same thread without understanding
those fields.

## Legacy code routes

For a clinic offering secretarIA in the Portal, with a secretarIA mesh configured, the legacy
browser routes ask `GET /internal/brain-message/otp-silence` with `tenant_id` and `external_id`
from the authenticated visit. The hop uses the normal service key and expects
`{"paused": true|false}`. The check happens before code issue or verification. A paused
request returns the ordinary generic 200 and skips email. A paused verification returns the
ordinary invalid-code 400 and leaves the challenge untouched. If the configured service or
contract is unavailable, both operations return the generic 503. The mesh call uses a
two-second timeout after returning the database connection to the pool.

A deployment with the whole secretarIA mesh unset, or a clinic offering only PreCheck,
uses its existing legacy path. The browser may still complete an identity it has already
proved. A code issue admitted before the pause can already be in progress when the pause
starts.

## Rate limits

The existing minute limits by visit now cover the secretarIA internal and legacy browser
OTP routes together. The persisted per-address send budget continues to cover every path
into code issuance, including account access. The switchboard also limits text sent by
unverified visitors to secretarIA across visits and clinics from a single trusted client
address. Legacy code requests for secretarIA use the same budget. Configure the per-process
limit with `PATIENT_PENDING_SECRETARIA_ORIGIN_RATE_LIMIT_PER_MIN` (60 by default, 0 disables).
Confirm `TRUSTED_PROXY_CIDRS` before deploying: without it all visitors share one bucket.
The proxy trust settings determine which client address applies. The address stays in the
in-process limiter and is omitted from the log and the service hop.

## Rollout and evidence

Apply additive migration `0052_pending_email_fingerprint` to the brain-api database before
starting the new brain-api (the ORM reads the new field). Point `PATIENT_PENDING_EMAIL_REDIS_URL`
at a private Redis instance and provision the same dedicated `PORTAL_OTP_PRESENTATION_KEY` in
both services. Deploy the secretarIA API and worker with the pause route before brain-api,
then roll out the Portal. Older secretarIA versions ignore the presentation endpoint and the
new worker continues using its local copy if the brain-api endpoint is not present during rollout.

Replace the old brain-api writers together. Once an address is stored in Redis, a pre-TASK-109
brain-api cannot read it or honor the newly keyed budgets. Keep the migration applied and roll
back to a Redis-compatible release if it is necessary to revert UI or behavior. An old release
requires a planned interruption and visitors with new pending claims would need to type the
address and request a code again.

## Pending address storage

An unverified address lives under a clinic- and visit-scoped Redis key encrypted with Fernet.
The TTL is `PATIENT_PENDING_EMAIL_TTL_SECONDS` (24 hours, the life of a visit, capped by
what remains of it), so a visitor who pauses mid-booking is still asked for the code.
If the store is down, an existing visit still opens; code requests and checks fail closed.
An accepted resend refreshes that window and verification ends it. If it expired, the browser
reports an unclaimed visit and the chat can solicit the address again. The pending SQL row
stores a keyed fingerprint and the time the address was first claimed. That time continues to
exclude the conversation from empty-visit retention. Email on the account itself is written
only after a correct code. Logout still finds pending sessions for the address by fingerprint.

Every new scoped challenge and send budget uses a separate keyed digest. Existing rows using
the old key remain valid. A new request transfers any existing budget or challenge counters
before using the derived key. The normal OTP expiry job ages out older challenges and budgets.
Tenant patient cleanup removes both generations for orphaned accounts and preserves accounts
shared with another clinic. Legacy pending records remain usable during their original visit
lifetime and are cleared when a new request replaces their address or a code proves it. For a
separate authorized cleanup of historical addresses, inventory legacy rows by expiration and
count first, exclude live visits, and preserve `claimed_at` so retention cannot remove the chat.
The deployment and migration above run no historical cleanup.

The address-recovery GET route is service-authenticated, bound to one clinic and visit, and
returns only a sealed envelope for the help card. The consumer validates its scope and
60-second age before caching a new encrypted presentation copy. Both the endpoint and the
patient's secretarIA transcript use `Cache-Control: private, no-store`.

Use `tests/test_portal_otp_silence.py` for pause, storage-error redaction, the relay payload,
shared limits, proxy trust, and a PreCheck-only clinic. `tests/test_pending_email_privacy.py`
covers new visits, predeployment code compatibility, the authenticated sealed envelope and
existing send budgets.
