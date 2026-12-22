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

No migration, no new store, no new key. Deploy the secretarIA API and worker with the pause route
before brain-api: a configured secretarIA without that route makes the legacy code routes answer
503. Confirm `TRUSTED_PROXY_CIDRS` (above). Rolling brain-api back needs no data step.

## The typed address stays on the visit (owner, 2026-12-22)

TASK-109 first moved an unproven address out of PostgreSQL into an encrypted 24-hour store. The
owner refused it: whoever talks to a clinic keeps the conversation, address included. The address is
`message_pending_sessions.email`, as before the task, and it is not cleared by the proof or by the
visit's expiry. It is still claimed, never proven, and grants nothing until the code.

The proof of the code, the account, the clinic link and the Terms are written in one transaction
(`services/portal/patient_access.py::verify_pending_identity`), against the same claim the code was
sent to. Database errors on these routes answer a generic 503 and log only the error type.

Use `tests/test_portal_otp_silence.py` for pause, storage-error redaction, the relay payload, shared
limits, proxy trust and a PreCheck-only clinic, and `tests/test_task130_email_flows.py` for the kept
address and the single transaction.
