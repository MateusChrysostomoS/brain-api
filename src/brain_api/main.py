"""FastAPI application entrypoint.

Run with:
    uvicorn brain_api.main:app --host 0.0.0.0 --port 8000
"""

import asyncio
import contextlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from brain_api.api import (
    admin,
    auth,
    billing,
    demo,
    doctor,
    entitlements,
    health,
    internal,
    internal_precheck,
    onboarding,
    privacy,
    public_demo,
    public_signup,
    public_waitlist,
    sso,
    staff_account,
    staff_first_access,
    team,
    tenant_patient_cleanup,
)
from brain_api.api.portal import internal as portal_internal, patient_access, staff_patients
from brain_api.config import get_settings
from brain_api.core.database import async_session_factory
from brain_api.core.logging import get_logger, setup_logging
from brain_api.services import mailer
from brain_api.services.portal import pending_email
from brain_api.services.portal.patient_access import PendingOtpUnavailable, otp_expiry_loop

setup_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    logger.info("api_starting", env=settings.APP_ENV)
    if not mailer.is_configured():
        # Authentication mail (reset codes, invites, patient codes) is OFF until the
        # deployed service has SMTP_* set — loud once, instead of silently per request.
        logger.warning("email_smtp_not_configured")
    # TASK-042: empty Portal visits are deleted after 24 h. brain-api has no worker, so the
    # job is a background task of the API process, off unless VISIT_RETENTION_ENABLED.
    maintenance = [asyncio.create_task(otp_expiry_loop(async_session_factory))]
    if settings.VISIT_RETENTION_ENABLED:
        from brain_api.services.portal.visit_retention import retention_loop

        maintenance.append(asyncio.create_task(retention_loop(async_session_factory)))
    # TASK-115: booked appointments go to the Stripe meter only when the owner turns it on.
    if settings.USAGE_METER_DELIVERY_ENABLED:
        from brain_api.services.meter_delivery import meter_delivery_loop

        maintenance.append(asyncio.create_task(meter_delivery_loop(async_session_factory)))
    try:
        yield
    finally:
        for task in maintenance:
            task.cancel()
        for task in maintenance:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await pending_email.close()
        logger.info("api_stopped")


def create_app() -> FastAPI:
    """Build and configure the FastAPI application."""
    app = FastAPI(
        title="Brain API",
        version="0.1.0",
        lifespan=lifespan,
    )

    @app.exception_handler(PendingOtpUnavailable)
    async def pending_otp_unavailable(_request: Request, _error: PendingOtpUnavailable):
        return JSONResponse(status_code=503, content={"detail": "otp_unavailable"})
    # CORS for the Next.js Brain portal (origins are configurable per env).
    app.add_middleware(
        CORSMiddleware,
        allow_origins=get_settings().cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.include_router(health.router, tags=["health"])
    app.include_router(auth.router, tags=["auth"])
    app.include_router(staff_first_access.router)
    app.include_router(staff_account.router)
    app.include_router(team.router)
    app.include_router(entitlements.router, tags=["entitlements"])
    app.include_router(sso.router, tags=["sso"])
    app.include_router(demo.router, tags=["demo"])
    app.include_router(public_signup.router, tags=["public"])
    app.include_router(public_waitlist.router, tags=["public"])
    app.include_router(public_demo.router, tags=["public"])
    app.include_router(admin.router, tags=["admin"])
    app.include_router(privacy.router, tags=["admin", "privacy"])
    app.include_router(tenant_patient_cleanup.router)
    app.include_router(doctor.router, tags=["doctor"])
    app.include_router(onboarding.router, tags=["doctor", "onboarding"])
    app.include_router(billing.router, tags=["billing"])
    app.include_router(patient_access.router)
    app.include_router(internal.router)
    app.include_router(portal_internal.router)
    app.include_router(staff_patients.router)
    app.include_router(staff_patients.internal_router)
    app.include_router(internal_precheck.router)
    return app


app = create_app()
