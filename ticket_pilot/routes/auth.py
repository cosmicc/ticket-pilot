"""Local application authentication routes."""

from __future__ import annotations

from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from ticket_pilot.database import get_database_session
from ticket_pilot.security import (
    PASSWORD_AUTH_METHOD,
    PUBLIC_DEVICE_IDLE_TIMEOUT_SECONDS,
    SUPER_ADMIN_SESSION_KIND,
    add_flash_message,
    authenticate_username,
    authenticated_at_utc_from_session,
    current_user_kind,
    current_username,
    login_session,
    login_web_user_session,
    logout_session,
    public_device_last_activity_utc_from_session,
    require_authenticated_username,
    validate_csrf_header,
    validate_csrf_token,
    verify_password,
)
from ticket_pilot.services.audit import record_audit_event
from ticket_pilot.services.login_failures import log_successful_login_attempt, reset_login_failure_counter
from ticket_pilot.services.login_inputs import PasswordLogin, read_password_login
from ticket_pilot.services.login_protection import (
    current_login_lockout,
    record_failed_login_attempt_and_maybe_block,
    record_local_login_lockout,
)
from ticket_pilot.services.login_throttles import account_window, admit_login_request, enforce_cooldown, record_account_failure
from ticket_pilot.services.support_contact import application_settings_from_request, disabled_account_message
from ticket_pilot.services.users import authenticate_web_user_with_status, mark_web_user_login_succeeded
from ticket_pilot.ui import template_context, templates

router = APIRouter(tags=["auth"])


@router.get("/session/status")
def session_status(request: Request) -> Response:
    """Report the shorter remaining lifetime without refreshing public device activity."""
    require_authenticated_username(request)
    # A different login in another tab must not leave the previous user's editor active.
    validate_csrf_header(request)
    now = datetime.now(UTC)
    login_time = authenticated_at_utc_from_session(request.session) or now
    remaining = application_settings_from_request(request).session_timeout_seconds - (now - login_time).total_seconds()
    activity = public_device_last_activity_utc_from_session(request.session)
    if activity:
        remaining = min(remaining, PUBLIC_DEVICE_IDLE_TIMEOUT_SECONDS - (now - activity).total_seconds())
    return Response(status_code=204, headers={"Cache-Control": "no-store", "X-Session-Seconds": str(max(0, remaining))})


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> Response:
    """Render the local app login page."""

    if current_username(request):
        redirect_url = "/users" if current_user_kind(request) == SUPER_ADMIN_SESSION_KIND else "/work"
        return RedirectResponse(url=redirect_url, status_code=303)

    return templates.TemplateResponse(request, "login.html", template_context(
        request, skip_auto_sign_in=request.session.pop("skip_auto_sign_in", False)
    ))


@router.post("/login")
def login(
    request: Request,
    credentials: PasswordLogin = Depends(read_password_login),
    database_session: Session = Depends(get_database_session),
) -> RedirectResponse:
    """Run synchronous database and password checks off the event loop."""

    submitted_username = credentials.username
    submitted_password = credentials.password
    public_device = credentials.public_device
    application_settings = application_settings_from_request(request)
    admit_login_request(database_session, request)
    window = account_window(database_session, request, submitted_username)
    lockout_state = current_login_lockout(
        database_session,
        request,
        submitted_username=submitted_username,
        application_settings=application_settings,
    )
    if lockout_state.locked:
        record_local_login_lockout(
            database_session,
            request,
            submitted_username=submitted_username,
            submitted_password=submitted_password,
            lockout_state=lockout_state,
        )
        database_session.commit()
        remaining_minutes = max((lockout_state.remaining_seconds + 59) // 60, 1)
        add_flash_message(
            request,
            f"Too many failed sign-in attempts. Try again in about {remaining_minutes} minutes.",
            "error",
        )
        return RedirectResponse(url="/login", status_code=303)

    enforce_cooldown(database_session, request, window, PASSWORD_AUTH_METHOD, actor=submitted_username)
    if authenticate_username(submitted_username, application_settings) and verify_password(submitted_password, application_settings):
        database_session.delete(window)
        reset_login_failure_counter(database_session, request, submitted_username=submitted_username)
        log_successful_login_attempt(
            database_session,
            request,
            username=submitted_username,
            user_kind="super_admin",
            authentication_method="password",
        )
        record_audit_event(
            database_session,
            actor=submitted_username,
            action="auth.login.succeeded",
            request=request,
            details={"username": submitted_username, "user_kind": "super_admin", "public_device": public_device},
        )
        database_session.commit()
        login_session(request, submitted_username, public_device=public_device)
        add_flash_message(request, "Signed in.", "success")
        return RedirectResponse(url="/users", status_code=303)

    web_user_authentication = authenticate_web_user_with_status(
        database_session,
        submitted_username,
        submitted_password,
    )
    web_user = web_user_authentication.user
    if web_user is not None:
        database_session.delete(window)
        reset_login_failure_counter(database_session, request, submitted_username=web_user.username)
        password_change_required = bool(web_user.password_must_change)
        mark_web_user_login_succeeded(web_user)
        log_successful_login_attempt(
            database_session,
            request,
            username=web_user.username,
            user_kind="web_user",
            web_user_id=web_user.id,
            authentication_method="password",
        )
        record_audit_event(
            database_session,
            actor=web_user.username,
            action="auth.login.succeeded",
            request=request,
            details={
                "username": web_user.username,
                "user_kind": "web_user",
                "web_user_id": web_user.id,
                "temporary_credential_change_required": password_change_required,
                "public_device": public_device,
            },
        )
        database_session.commit()
        login_web_user_session(
            request,
            username=web_user.username,
            web_user_id=web_user.id,
            password_change_required=password_change_required,
            public_device=public_device,
        )
        if password_change_required:
            add_flash_message(request, "Change your temporary password before using TicketPilot.", "error")
            return RedirectResponse(url="/config?password_required=1", status_code=303)
        add_flash_message(request, "Signed in.", "success")
        return RedirectResponse(url="/work", status_code=303)

    record_account_failure(window, PASSWORD_AUTH_METHOD)
    if web_user_authentication.disabled_user is not None:
        disabled_user = web_user_authentication.disabled_user
        record_audit_event(
            database_session,
            actor=disabled_user.username,
            action="auth.login.failed",
            request=request,
            details={
                "username": disabled_user.username,
                "user_kind": "web_user",
                "web_user_id": disabled_user.id,
                "reason": "account_disabled",
            },
        )
        record_failed_login_attempt_and_maybe_block(
            database_session,
            request,
            submitted_username=submitted_username,
            submitted_password=submitted_password,
            reason="account_disabled",
            application_settings=application_settings,
        )
        database_session.commit()
        add_flash_message(request, disabled_account_message(application_settings), "error")
        return RedirectResponse(url="/login", status_code=303)

    record_audit_event(
        database_session,
        actor=submitted_username or "unknown",
        action="auth.login.failed",
        request=request,
        details={"username": submitted_username, "reason": "invalid_credentials"},
    )
    record_failed_login_attempt_and_maybe_block(
        database_session,
        request,
        submitted_username=submitted_username,
        submitted_password=submitted_password,
        reason="invalid_credentials",
        application_settings=application_settings,
    )
    database_session.commit()
    add_flash_message(request, "Invalid username or password.", "error")
    return RedirectResponse(url="/login", status_code=303)


@router.post("/logout")
async def logout(
    request: Request,
    database_session: Session = Depends(get_database_session),
) -> RedirectResponse:
    """Clear the local app session."""

    form_data = await request.form()
    validate_csrf_token(request, str(form_data.get("csrf_token", "")))
    actor = current_username(request) or "unknown"
    record_audit_event(database_session, actor=actor, action="auth.logout", request=request)
    database_session.commit()
    logout_session(request)
    request.session["skip_auto_sign_in"] = True
    return RedirectResponse(url="/login", status_code=303)
