"""Local rolling limits for sign-in POSTs and independent per-account cooldowns."""

from __future__ import annotations

import hmac
import math
from datetime import timedelta

from fastapi import HTTPException, Request, status
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from ticket_pilot.models import LoginThrottle
from ticket_pilot.services.audit import record_audit_event
from ticket_pilot.services.login_failures import enforcement_client_ip_from_request, log_failed_login_attempt
from ticket_pilot.services.support_contact import application_settings_from_request
from ticket_pilot.services.users import username_normalized
from ticket_pilot.time_utils import now_utc

IP_WINDOW_SECONDS = 60
IP_REQUEST_LIMIT = 30
FAILURE_WINDOW_SECONDS = 15 * 60
# Index 0 is the delay after the first failure. Only the newest eight
# failures can affect the decision, even when the window is very busy.
COOLDOWN_SECONDS = (0, 0, 5, 10, 20, 40, 80, 120)


class LoginThrottled(HTTPException):
    """A generic retry response shared by password and Device sign-in."""

    def __init__(self, retry_after: int) -> None:
        """Expose only a rounded wait time, never the identifier or counter."""

        unit = "second" if retry_after == 1 else "seconds"
        super().__init__(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"Too many sign-in attempts. Try again in {retry_after} {unit}.",
            headers={"Retry-After": str(retry_after), "Cache-Control": "no-store"},
        )


def _locked_window(session: Session, request: Request, scope: str, value: str, lifetime: int) -> LoginThrottle:
    """Atomically create or lock a window, including concurrent first use.

    The upsert updates the housekeeping deadline only. Rejected retries never
    move the actual timestamps governing either limit. The transaction owns
    the row until the decision and its outcome have both been persisted.
    """

    secret = application_settings_from_request(request).app_secret_key.encode("utf-8")
    digest = hmac.digest(secret, f"login:{scope}:{value}".encode(), "sha256").hex()
    insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
    statement = insert(LoginThrottle).values(
        key_digest=digest,
        events={},
        expires_at_utc=now_utc() + timedelta(seconds=lifetime),
    )
    return session.scalars(
        statement.on_conflict_do_update(
            index_elements=[LoginThrottle.key_digest],
            set_={"expires_at_utc": statement.excluded.expires_at_utc},
        ).returning(LoginThrottle),
        execution_options={"populate_existing": True},
    ).one()


def _reject(session: Session, request: Request, reason: str, seconds: float, actor: str) -> None:
    """Record a bounded rejection without treating it as a credential failure."""

    wait = max(1, math.ceil(seconds))
    log_failed_login_attempt(
        session,
        request,
        submitted_username=actor,
        submitted_password="",
        reason=reason,
        lockout_applied=True,
        lockout_remaining_seconds=wait,
    )
    record_audit_event(
        session,
        actor=actor,
        request=request,
        action="auth.login.throttled",
        details={"reason": reason, "retry_after_seconds": wait},
    )
    session.commit()
    raise LoginThrottled(wait)


def admit_login_request(session: Session, request: Request) -> None:
    """Reserve one request per validated POST across all sign-in methods.

    Commit before any credential processing so workers never hold an IP lock
    during password hashing, and a later failed verification cannot refund it.
    """

    ip = enforcement_client_ip_from_request(request)
    window = _locked_window(session, request, "ip", ip, IP_WINDOW_SECONDS)
    now = now_utc()
    timestamp = now.timestamp()
    recent = [at for at in window.events.get("requests", []) if at > timestamp - IP_WINDOW_SECONDS]
    if len(recent) >= IP_REQUEST_LIMIT:
        _reject(session, request, "login_ip_rate_limit", recent[0] + IP_WINDOW_SECONDS - timestamp, "anonymous")

    window.events = {"requests": [*recent, timestamp]}
    # The upsert may have waited on another worker. Start retention at the
    # actual admission time so cleanup cannot drop a still-active request.
    window.expires_at_utc = now + timedelta(seconds=IP_WINDOW_SECONDS)
    # Bound cleanup work per admission. SKIP LOCKED leaves other workers'
    # in-flight decisions alone and avoids a global maintenance lock.
    stale = (
        select(LoginThrottle.key_digest)
        .where(LoginThrottle.expires_at_utc <= now, LoginThrottle.key_digest != window.key_digest)
        .order_by(LoginThrottle.expires_at_utc)
        .limit(16)
        .with_for_update(skip_locked=True)
    )
    session.execute(delete(LoginThrottle).where(LoginThrottle.key_digest.in_(stale)).execution_options(synchronize_session=False))
    session.commit()


def account_window(session: Session, request: Request, username: str) -> LoginThrottle:
    """Serialize decisions for both methods under the same case-folded account.

    Passwords always use the submitted name, including unknown accounts.
    Device sign-in uses only the owner of a server-resolved credential.
    """

    return _locked_window(session, request, "account", username_normalized(username), FAILURE_WINDOW_SECONDS)


def enforce_cooldown(session: Session, request: Request, window: LoginThrottle, method: str, *, actor: str) -> None:
    """Reject early retries without sleeping or extending a previous delay."""

    failures = window.events.get(method, [])
    if failures:
        delay = COOLDOWN_SECONDS[len(failures) - 1]
        remaining = failures[-1] + delay - now_utc().timestamp()
        if remaining > 0:
            _reject(session, request, f"{method}_cooldown", remaining, actor)


def record_account_failure(window: LoginThrottle, method: str) -> None:
    """Count only completed failures within the rolling 15-minute window."""

    now = now_utc()
    timestamp = now.timestamp()
    recent = [at for at in window.events.get(method, []) if at > timestamp - FAILURE_WINDOW_SECONDS]
    failures = [*recent, timestamp][-len(COOLDOWN_SECONDS) :]
    window.events = {**window.events, method: failures}
    window.expires_at_utc = now + timedelta(seconds=FAILURE_WINDOW_SECONDS)
