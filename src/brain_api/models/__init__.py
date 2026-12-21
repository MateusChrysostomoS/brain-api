"""ORM models.

Importing this package registers every table on `Base.metadata`, which is what Alembic
autogenerate and the migrations env rely on.
"""

from brain_api.models.courtesy_coupon import CourtesyCoupon
from brain_api.models.demo_request import DemoRequest
from brain_api.models.demo_visit import DemoVisit
from brain_api.models.entitlement import Entitlement
from brain_api.models.inbound_lead import InboundLead
from brain_api.models.patient_access import (
    MessagePatient,
    MessagePatientAccount,
    MessagePatientAccountOtp,
    MessagePatientOtp,
    MessagePatientSession,
    MessagePendingSession,
    PatientConsentEvent,
)
from brain_api.models.precheck_link import PrecheckAccountLink
from brain_api.models.precheck_topup_credit import PrecheckTopupCredit
from brain_api.models.privacy_request import PrivacyRequest
from brain_api.models.processed_stripe_event import ProcessedStripeEvent
from brain_api.models.refresh_token import RefreshToken
from brain_api.models.security_rate_event import SecurityRateEvent
from brain_api.models.signup_attempt import SignupAttempt
from brain_api.models.signup_intent import SignupIntent
from brain_api.models.signup_security import (
    SignupEmailChallenge,
    SignupTrialClaim,
    StripeSubscriptionEventOrder,
)
from brain_api.models.staff_account import (
    StaffAccount,
    StaffAccountEmailChange,
    StaffAccountResetCode,
    StaffAccountSession,
    StaffMembershipInvite,
)
from brain_api.models.staff_password_reset_code import StaffPasswordResetCode
from brain_api.models.staff_patient_registration import StaffPatientRegistration
from brain_api.models.tenant import Tenant
from brain_api.models.usage_event import UsageEvent
from brain_api.models.user import User
from brain_api.models.waitlist_lead import WaitlistLead

__all__ = [
    "CourtesyCoupon",
    "DemoRequest",
    "DemoVisit",
    "Entitlement",
    "InboundLead",
    "MessagePatient",
    "MessagePatientAccount",
    "MessagePatientAccountOtp",
    "MessagePatientOtp",
    "MessagePatientSession",
    "MessagePendingSession",
    "PatientConsentEvent",
    "PrecheckAccountLink",
    "PrecheckTopupCredit",
    "PrivacyRequest",
    "ProcessedStripeEvent",
    "RefreshToken",
    "SecurityRateEvent",
    "SignupAttempt",
    "SignupEmailChallenge",
    "SignupIntent",
    "SignupTrialClaim",
    "StaffPasswordResetCode",
    "StaffPatientRegistration",
    "StaffAccount",
    "StaffAccountEmailChange",
    "StaffAccountResetCode",
    "StaffAccountSession",
    "StaffMembershipInvite",
    "StripeSubscriptionEventOrder",
    "Tenant",
    "UsageEvent",
    "User",
    "WaitlistLead",
]
