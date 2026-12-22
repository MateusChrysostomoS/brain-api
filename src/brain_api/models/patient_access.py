"""Patient-access models — the PATIENT's end of the Brain-Message channel.

Everything above this line in the repo models a CLINIC's people (`users`, tied to a
tenant, with a role and a password). These tables model the other side: a patient with no
WhatsApp number, who proves an e-mail address and talks to the clinics they chose.

WHY A SEPARATE IDENTITY POPULATION, AND NOT A `User` ROW
`users` is the staff population — every gate in `api/deps.py` reads a role off it, and
`require_doctor`/`require_tenant` would then be one accidental role string away from
letting a patient into the portal. A patient has no role, no password and no portal; the
only thing they can do is talk to the products their clinics bought. Keeping them in their
own tables means no staff gate can ever resolve to a patient, by construction rather than
by review.

THE ACCOUNT IS THE ADDRESS; A CLINIC ENTERS IT ONLY BY THE PATIENT'S GESTURE (2026-09-15)
E-mail + code open a `MessagePatientAccount` — no clinic is needed to log in. A clinic joins
the account only when the patient opens that clinic's link or pastes its link or short code
(`tenants.patient_invite_code`). This REPLACES the 2026-09-12 design, in which a proven
address DISCOVERED every clinic that knew it and the patient confirmed each one by name: no
clinic appears by an e-mail match any more. Membership is `MessagePatient.account_id`; a row
with the same address and no account is invisible to the account until a gesture adds it.

ONE CLINIC IDENTITY PER (tenant, e-mail), AND ITS ID NEVER CHANGES
`MessagePatient.id` is the ONLY handle secretarIA and PreCheck get (`external_id` /
`session_ref`, PreCheck's `bm:<id>`). Adding a clinic REUSES the row that clinic already had
for the address — its conversation history lives under that id — and never merges rows or
hands one clinic's handle to another. It is deliberately NOT reconciled with a WhatsApp
patient who may be the same human: secretarIA looks its patients up by
`(tenant_id, channel, external_id)`, brain-api holds no phone number to link on, and merging
the two would join two consent trails — an LGPD decision nothing in the code asks for.

THE CONVERSATION CAN START BEFORE THE ADDRESS (2026-09-16)
A new patient now reaches the chat with no login at all: a `MessagePendingSession` carries
the visit, its `MessagePatient` (`email = NULL`) carries the handle, and the address arrives
mid-conversation — claimed first, proven by code only after the appointment is booked. The
rule above is unchanged and is what makes this safe: the handle minted for the visitor is the
one the account keeps. Nothing about membership moves earlier — an address still grants
nothing until a code proves it.

NOTHING HERE IS EVER STORED IN THE CLEAR EXCEPT THE E-MAIL
The OTP is a credential: only its SHA-256 lands in `code_hash`, the same discipline
`users.reset_token_hash` and `refresh_tokens.token_hash` already follow
(tenant-secrets-encryption: never persist, never log, a secret in plain text). The e-mail is
not a credential — it is the login identifier, exactly like `users.email`.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from brain_api.core.database import Base

#: The patient opened the Brain-Message channel with this clinic. Recorded ONCE per
#: `MessagePatient`, when that clinic enters the account (a login's invite, the invite route,
#: or the pre-account login). Mirrors secretarIA's `ConsentEvent.kind` convention
#: ("first_contact_service" recorded once at patient creation, never per message).
CONSENT_KIND_CHANNEL_ACCESS = "brain_message_channel_access"

#: HISTORICAL (2026-09-12 → 2026-09-15): the patient confirmed, by name, a clinic discovered
#: by e-mail. Nothing writes it since the invite model; migration 0020 and the adoption of
#: pre-account rows (`services/patient_access.py::_adopt`) read it as proof that the patient
#: chose that clinic.
CONSENT_KIND_ACCOUNT_LINK = "brain_message_account_link"

#: The patient tapped "Concordo" in a clinic's conversation (TASK-112, reported by secretarIA).
#: Recorded once per handle; what it settles is the whole account (`terms_pending`).
CONSENT_KIND_TERMS_ACCEPTED = "terms_accepted"

#: Same placeholder secretarIA records today, and for the same reason: which LGPD basis
#: applies (execução de contrato vs. consentimento) is pending a lawyer's sign-off, and a
#: confidently-wrong basis in an audit trail is worse than an honest marker.
CONSENT_LEGAL_BASIS_PENDING = "TODO_LAWYER"


class MessagePatientAccount(Base):
    """One patient account: the proven address, and nothing else.

    Created by the first verified code for the address (`services/patient_access.py::
    open_account`), with or without a clinic. Its clinics are the `MessagePatient` rows that
    point at it; its logins are the `message_patient_sessions` rows that point at it. No
    name, no phone, no clinic of its own: the address IS the account, so a family sharing an
    inbox shares it (the accepted risk recorded since the 2026-09-12 checkpoint).
    """

    __tablename__ = "message_patient_accounts"
    __table_args__ = (UniqueConstraint("email", name="uq_message_patient_accounts_email"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # Lower-cased on write by the service, like `users.email`.
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    # TASK-112 (0044): nobody accepted the Terms for this account yet, so the first conversation
    # it opens asks. Set when a code creates the account (a code proves an inbox, it accepts
    # nothing), cleared by the first "Concordo" at ANY clinic. False on every older account.
    terms_pending: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=False, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MessagePatientAccountOtp(Base):
    """The pending e-mail challenge for one ADDRESS — at most one, ever.

    The account twin of `MessagePatientOtp`, keyed by the address alone because the code now
    opens the account, not a clinic. Kept out of `message_patient_accounts` for the reason the
    old challenge was kept out of `message_patients`: a code is issued for an address that may
    never verify, and `request-otp` must not mint an account for any address anybody types.

    Re-issuing OVERWRITES the row (one live code at a time) and resets `attempts`.
    """

    __tablename__ = "message_patient_account_otps"
    __table_args__ = (UniqueConstraint("email", name="uq_message_patient_account_otps_email"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    # SHA-256 hex of the code. The code itself exists only in the e-mail that carried it.
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Wrong guesses against THIS challenge: the real ceiling for a 6-digit code, independent
    # of the per-IP limiter an attacker with many IPs would walk around.
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"), default=0)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MessagePatientScopedOtp(Base):
    """An inbox challenge bound to one browser or one pending visit."""

    __tablename__ = "message_patient_scoped_otps"

    # Kept under the legacy column name. New rows use a keyed digest of the address.
    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    scope_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"), default=0)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class MessagePatientOtpBudget(Base):
    """Durable per-inbox issuance accounting shared by all portal entry points."""

    __tablename__ = "message_patient_otp_budgets"

    # Kept under the legacy column name. New rows use a keyed digest of the address.
    email: Mapped[str] = mapped_column(String(255), primary_key=True)
    minute_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    minute_count: Mapped[int] = mapped_column(Integer)
    hour_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    hour_count: Mapped[int] = mapped_column(Integer)
    day_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    day_count: Mapped[int] = mapped_column(Integer)


class MessagePatient(Base):
    """One patient's stable identity on the Brain-Message channel of ONE clinic.

    `id` IS the wire identifier: it is passed to secretarIA as `external_id` and to PreCheck
    as `session_ref`, as a canonical 36-char lowercase UUID string. That fits both columns
    with room to spare (secretarIA caps `external_id` at 64, PreCheck caps `session_ref` at
    120), and it carries no personal data of its own — which is why the sibling services can
    log it whole.

    Scoped by (tenant_id, email): the SAME human at two clinics is two independent patients
    with two independent handles. The account groups them (`account_id`) and never rewrites
    one or hands one clinic's handle to another.
    """

    __tablename__ = "message_patients"
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_message_patients_tenant_email"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # The account this clinic belongs to, or NULL: a row whose address never made a gesture
    # at this clinic (no code there, no confirmation, no invite) is not the account's, even
    # though the address matches. SET NULL on purpose — the clinic's identity and its
    # conversation handle outlive an account row.
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message_patient_accounts.id", ondelete="SET NULL"), index=True, nullable=True
    )
    # Lower-cased on write by the service, like `users.email`. Indexed (0020): the account's
    # adoption of pre-account rows looks identities up by address across clinics.
    #
    # NULLABLE SINCE 0021: a PENDING identity has no address yet. A visitor who opened the
    # clinic's link and started talking gets this row (and therefore a handle) BEFORE typing
    # an e-mail; the address is written exactly once, when a code proves it
    # (`services/patient_access.py::adopt_pending_identity`). NULL is never an address: every
    # lookup here is `email == <something>`, which no NULL row can satisfy in SQL, so a pending
    # row is invisible to the account machinery until it is adopted. The unique
    # `(tenant_id, email)` key keeps holding for real addresses — Postgres and SQLite both
    # treat NULLs as distinct, so a clinic may have many pending rows at once and at most one
    # identity per address.
    email: Mapped[str | None] = mapped_column(String(255), index=True, nullable=True)
    # The name the patient typed into THIS clinic's conversation (0024), reported by
    # secretarIA over the service leg (`POST /internal/brain-message/patient-name`). PII:
    # never logged, never returned to a browser. It exists so that the next clinic the same
    # ACCOUNT is added to receives it on its `open` and does not ask again — the clinic needs
    # it for the calendar event and the flow messages (owner, 2026-09-24). Read across
    # clinics ONLY through `account_id` (`services/patient_access.py::account_display_name`),
    # never by address or any other attribute.
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    name_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # TASK-042 (0028): the first time the PATIENT sent anything through the Portal relay —
    # typed text, a tapped option or a file — to ANY product (secretarIA or PreCheck). Never
    # set by a product's own messages (PreCheck greets on its own the moment a link opens).
    # It is what lets the visit-retention job tell "only opened the link" from "started the
    # questionnaire" without asking PreCheck. Stamped only on rows with no address (visits).
    patient_wrote_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # TASK-042 (0028): True for identities created by a brain-api that stamps
    # `patient_wrote_at`; the migration leaves every older row False. An untracked visit may
    # have written to PreCheck before the stamp existed, so at a PreCheck clinic the
    # retention job only touches tracked visits.
    activity_tracked: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), default=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class MessagePatientOtp(Base):
    """LEGACY (0018): the per-clinic challenge of the pre-account login.

    Nothing in this brain-api writes or reads it since the account model (2026-09-15); the
    previous deploy still does during the deploy window. Kept mapped so the table's shape is
    not lost before a later migration drops it.
    """

    __tablename__ = "message_patient_otps"
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_message_patient_otps_tenant_email"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"), default=0)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MessagePatientSession(Base):
    """The revocable long leg of a patient session — the sibling of `refresh_tokens`.

    Same scheme, same reasons: an opaque high-entropy value handed to the browser once, only
    its SHA-256 stored, so a DB read never yields a usable credential. The short legs are JWTs
    whose `sid` names THIS row (`core/security.py`), so a logout that kills the row kills
    them on their next request.

    Since 2026-09-15 a login's row belongs to the ACCOUNT (`account_id`): the account token
    and every clinic token of that login name it. `patient_id`/`tenant_id` are only the clinic
    the login was OPENED AT (the login's invite, or the pre-account body's `tenant_id`), kept
    so the transition body of `/refresh` names the same clinic on every renewal — the portal
    deployed on 2026-09-14 drops an account whose login clinic changes. A login opened by
    e-mail alone has both NULL until it has a clinic, then is pinned to its first
    (`services/patient_access.py::login_clinic`). Rows from before the account model carry
    them too, and a row per
    clinic linked by confirmation (never a cookie) may still exist until it expires;
    `api/patient_access.py::_authenticate_patient` accepts both shapes.

    A login's row is RENEWED IN PLACE (`POST /patient-access/refresh`): the opaque value
    rotates and `expires_at` slides, but `id` never changes, because every token of the login
    is bound to it. The staff `refresh_tokens` table rotates by inserting a successor row;
    here that would be a silent logout of every clinic.
    """

    __tablename__ = "message_patient_sessions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    account_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message_patient_accounts.id", ondelete="CASCADE"), index=True, nullable=True
    )
    patient_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message_patients.id", ondelete="CASCADE"), index=True, nullable=True
    )
    tenant_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    # The hash the LAST refresh replaced, and when. The previous value stays answerable for
    # `PATIENT_SESSION_ROTATION_GRACE_SECONDS` so two renewals in flight with the same cookie
    # are not mistaken for theft (`services/patient_access.py::rotate_patient_session`).
    previous_token_hash: Mapped[str | None] = mapped_column(String(64), index=True, nullable=True)
    rotated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Slid forward by each refresh.
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The moment of the CODE; a refresh never moves it.
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class MessagePendingSession(Base):
    """A visitor who is TALKING but has proven nothing yet (2026-09-16).

    THE PROBLEM IT SOLVES. Until now every patient identity was born from a verified code:
    no code, no `MessagePatient`, and therefore no handle to talk under. The owner reversed
    the order — a new patient opens the clinic's link, lands straight in the chat, gives an
    e-mail DURING the conversation, books a real appointment, and only then receives a code.
    Something has to carry the conversation across all of that, and it cannot be the account
    session: there is no account yet.

    WHAT IT IS, AND WHAT IT IS NOT. This row is a SESSION, not an identity. The identity is
    the `MessagePatient` it points at (`patient_id`), minted with `email = NULL` at the same
    moment — that row's id is the handle the siblings see (`external_id` / `session_ref`), and
    it never changes afterwards, exactly like every other identity here. Killing a pending
    session never touches the identity or its conversation.

    WHY ITS OWN TABLE AND NOT A `message_patient_sessions` ROW. Those rows with a NULL
    `account_id` already MEAN something specific: a login from before the account model, whose
    identity joins its address's account the moment its cookie is renewed
    (`services/patient_access.py::_adopt`). A pending visitor has no address to join anything
    by, and letting the two shapes share a table would make that distinction a matter of
    reading three nullable columns in the right order. Here it is structural: a pending
    session cannot be mistaken for a login, and `_authenticate_patient` / `/refresh` never see
    one (auth-jwt-multitenant — a new kind of token gets a new kind of row).

    A claimed address lives briefly in encrypted Redis. The visit holds a fingerprint for
    lookup and logout. Only a proven code moves an address onto `MessagePatient` or into an
    account. The old `email` field is read for visits opened before TASK-109.

    Same credential discipline as its siblings: the browser gets a high-entropy opaque token
    once, only its SHA-256 is stored (`token_hash`), and the short leg is a scoped JWT naming
    this row as `sid`.
    """

    __tablename__ = "message_pending_sessions"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # The handle minted for this visitor. CASCADE because the identity is this session's whole
    # reason to exist while it is pending; once adopted, the session is closed and the identity
    # outlives it under the account.
    patient_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("message_patients.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # The ONE clinic this session may ever reach. Denormalized from the identity on purpose:
    # every gate reads it off this row, so a token can never widen past the link that opened it.
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Read-only compatibility for pre-TASK-109 claims. New writes clear this column.
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email_fingerprint: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # Stamped only after brain-api accepted the request to issue a challenge for THIS visit.
    # The account OTP is keyed by address, so without this visit-local marker a login code
    # requested elsewhere for the same inbox would make the Portal think this conversation
    # had already reached its post-booking code step.
    otp_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Stamped when a code proves the address. The visit deliberately remains readable until
    # the browser exchanges it for the account session (`POST /pending/complete`); only that
    # browser-facing request can set the HttpOnly account cookie and return the scoped tokens.
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # The identity the account ended up using at this clinic, when it is NOT `patient_id` —
    # i.e. the clinic ALREADY had an identity for the proven address, so this conversation's
    # handle could not take the `(tenant_id, email)` slot. Nothing is merged and no id is
    # rewritten (that rule has no exceptions); this column is how the answer tells the client
    # which handle to carry on with. NULL in the ordinary case.
    superseded_by: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("message_patients.id", ondelete="SET NULL"), nullable=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # TASK-042 (0027): the visit-retention job asked secretarIA about this empty-looking visit
    # and was told to keep it (the patient wrote, or secretarIA never heard of it). Kept for
    # good; the job never asks again. NULL for every visit the job has not decided on.
    retention_kept_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # Stamped (and committed) BEFORE the job asks secretarIA to discard. A later `absent`
    # on a stamped visit means secretarIA already did its half, so brain-api deletes its own.
    retention_discard_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # TASK-107 (0041): the exchange that turned this visit into a login. `revoked_at` alone
    # cannot say so: a logout revokes a verified, unexchanged visit too. Stamped by the
    # complete's own claim UPDATE.
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # TASK-107 (0041): secretarIA answered 202 to the EARLY merge request (sent when the code
    # was verified) / to the one sent after the complete (legacy body). NULL = not accepted
    # yet, which is what `visit_merge_reconcile` re-sends.
    merge_early_acked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    merge_switched_acked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class PatientConsentEvent(Base):
    """LGPD consent/legal-basis audit trail for a Brain-Message patient.

    Shaped after secretarIA's `consent_events` deliberately — same columns, same semantics,
    same `legal_basis` placeholder — so the two channels' trails can be read (and, later,
    erased) by one process rather than two dialects. The one rename is secretarIA's `wa_id`,
    whose name already lies over there: it holds a `channel="brain_message"` patient's
    `external_id` too. Here the field is born with the honest name and the SAME `String(64)`
    width, which is what makes the two interchangeable.

    `CONSENT_KIND_CHANNEL_ACCESS` is recorded exactly ONCE per `MessagePatient`, when that
    clinic enters the account — never per message, never per login, never per invite replay.
    """

    __tablename__ = "patient_consent_events"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # `MessagePatient.id` as a string — the same subject handle the sibling services see.
    subject_ref: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(48), nullable=False)
    legal_basis: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
