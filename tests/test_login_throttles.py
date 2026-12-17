"""Sign-in request accounting, cooldown timing and cross-method isolation."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from webauthn.helpers.exceptions import InvalidAuthenticationResponse

from tests.conftest import TEST_WEB_USER_PASSWORD, extract_csrf_token
from tests.test_passkeys import _passkey_payload, _register_mock_passkey
from ticket_pilot import database
from ticket_pilot.models import AuditEvent, LoginAttempt, LoginFailureCounter, LoginThrottle
from ticket_pilot.services import login_throttles


@dataclass
class Clock:
    """Advance the local rolling windows without real sleeps or cookie changes."""

    now: datetime = datetime(2026, 12, 17, 12, tzinfo=UTC)

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


@pytest.fixture()
def clock(monkeypatch) -> Clock:
    """Freeze only the clock used by the new controls."""

    clock = Clock()
    monkeypatch.setattr(login_throttles, "now_utc", lambda: clock.now)
    return clock


def _password(client, token, name="tech", password="wrong", ip="192.0.2.1", accept="application/json"):
    """Submit a normal form without following redirects into other pages."""

    return client.post(
        "/login",
        headers={"X-Real-IP": ip, "Accept": accept},
        data={"csrf_token": token, "username": name, "password": password},
        follow_redirects=False,
    )


def _device(client, token, ip="192.0.2.1", credential_id=b"credential-one"):
    """Request a fresh challenge for each assertion."""

    headers = {"X-Real-IP": ip, "X-CSRF-Token": token}
    assert client.post("/login/passkey/options", headers=headers, json={}).status_code == 200
    return client.post("/login/passkey/verify", headers=headers, json=_passkey_payload(credential_id))


def _reject_assertion(**_):
    """Simulate a completed, unsuccessful verification."""

    raise InvalidAuthenticationResponse("test assertion rejected")


def test_password_cooldown_across_ips_and_case_variants(client: TestClient, clock, monkeypatch) -> None:
    """Attempts denied during a delay neither verify nor extend the delay."""

    token = extract_csrf_token(client.get("/login").text)
    for index, name in enumerate(("TECH", " Tech ", "tech")):
        assert _password(client, token, name, ip=f"192.0.2.{index + 1}").status_code == 303

    with monkeypatch.context() as checks:
        checks.setattr("ticket_pilot.routes.auth.authenticate_web_user_with_status", lambda *_: pytest.fail("verification during cooldown"))
        blocked = _password(client, token, password=TEST_WEB_USER_PASSWORD, ip="192.0.2.4", accept="text/html")
        assert blocked.status_code == 429
        assert blocked.headers["retry-after"] == "5"
        assert "Try again in 5 seconds." in blocked.text
        assert TEST_WEB_USER_PASSWORD not in blocked.text
        clock.advance(4.1)
        assert _password(client, token).headers["retry-after"] == "1"

    assert client.get("/work", follow_redirects=False).status_code == 303
    with database.SessionLocal() as session:
        assert sum(session.scalars(select(LoginFailureCounter.failed_count))) == 3
        assert len(session.scalars(select(LoginAttempt).where(LoginAttempt.reason == "password_cooldown")).all()) == 2
        for row in session.scalars(select(LoginThrottle)):
            assert len(row.key_digest) == 64
            assert "tech" not in str(row.events) and "192.0.2" not in str(row.events)
    clock.advance(0.9)
    assert _password(client, token, password=TEST_WEB_USER_PASSWORD).headers["location"] == "/work"
    client.cookies.clear()
    token = extract_csrf_token(client.get("/login").text)
    for _ in range(3):
        assert _password(client, token, ip="192.0.2.5").status_code == 303
    assert _password(client, token).headers["retry-after"] == "5"


@pytest.mark.parametrize("name", ["admin", "unknown"])
def test_cooldown_progression_cap_and_expiration(client: TestClient, clock, name: str) -> None:
    """Use identical response timing rules for the administrator and unknown names."""

    token = extract_csrf_token(client.get("/login").text)
    for index, wait in enumerate((0, 0, 5, 10, 20, 40, 80, 120, 120)):
        response = _password(client, token, name, ip=f"192.0.2.{index + 1}")
        assert response.status_code == 303
        if wait:
            blocked = _password(client, token, name, ip="192.0.2.100")
            assert blocked.status_code == 429
            assert blocked.headers["retry-after"] == str(wait)
            assert name not in blocked.json()["detail"]
            clock.advance(wait)
    clock.advance(900)
    for _ in range(3):
        assert _password(client, token, name, ip="192.0.2.101").status_code == 303
    assert _password(client, token, name).headers["retry-after"] == "5"


def test_rolling_failure_window_and_idle_cleanup(client: TestClient, clock) -> None:
    """A failure exactly fifteen minutes old drops out before counting a new one."""

    token = extract_csrf_token(client.get("/login").text)
    assert _password(client, token, "other").status_code == 303
    assert _password(client, token, "admin").status_code == 303
    clock.advance(1)
    assert _password(client, token, "admin").status_code == 303
    clock.advance(899)
    assert _password(client, token, "admin").status_code == 303
    assert _password(client, token, "admin").status_code == 303
    assert _password(client, token, "admin").headers["retry-after"] == "5"
    with database.SessionLocal() as session:
        # One active account and one active IP remain.
        assert len(session.scalars(select(LoginThrottle)).all()) == 2


def test_request_limit_shared_by_all_login_posts(client: TestClient, clock) -> None:
    """Only admitted requests occupy a slot. GET and a different IP remain usable."""

    token = extract_csrf_token(client.get("/login").text)
    headers = {"X-Real-IP": "192.0.2.1", "X-CSRF-Token": token}
    assert _password(client, token, "admin").status_code == 303
    clock.advance(1)
    assert _device(client, token, credential_id=b"unknown").status_code == 400
    for _ in range(27):
        assert client.post("/login/passkey/options", headers=headers, json={}).status_code == 200
    for path, body in (("/login/passkey/options", {}), ("/login/passkey/verify", _passkey_payload())):
        response = client.post(path, headers=headers, json=body)
        assert response.status_code == 429
        assert response.headers["retry-after"] == "59"
    assert _password(client, token, "admin", "test-password").status_code == 429
    assert client.get("/login", headers=headers).status_code == 200
    assert _password(client, token, "other", ip="192.0.2.2").status_code == 303
    clock.advance(59)
    assert client.post("/login/passkey/options", headers=headers, json={}).status_code == 200
    assert _password(client, token).headers["retry-after"] == "1"
    clock.advance(1)
    assert _password(client, token, "admin", "test-password").headers["location"] == "/users"


@pytest.mark.parametrize("success_method", ["password", "passkey"])
def test_independent_cooldowns_clear_together(client: TestClient, clock, monkeypatch, success_method: str) -> None:
    """One method stays usable during the other's cooldown and clears both on success."""

    _register_mock_passkey(client, monkeypatch)
    client.cookies.clear()
    token = extract_csrf_token(client.get("/login").text)
    monkeypatch.setattr("ticket_pilot.services.passkeys.verify_authentication_response", _reject_assertion)
    for i in range(3):
        ip = f"192.0.2.{i + 1}"
        # Leave two failures in the method that will succeed.
        if i < 2 or success_method == "passkey":
            assert _password(client, token, ip=ip).status_code == 303
        if i < 2 or success_method == "password":
            assert _device(client, token, ip).status_code == 400

    if success_method == "password":
        monkeypatch.setattr("ticket_pilot.services.passkeys.verify_authentication_response", lambda **_: pytest.fail("verified during cooldown"))
        blocked = _device(client, token, "192.0.2.4")
        assert blocked.status_code == 429
        assert blocked.headers["retry-after"] == "5"
        assert _password(client, token, password=TEST_WEB_USER_PASSWORD).headers["location"] == "/work"
    else:
        assert _password(client, token, password=TEST_WEB_USER_PASSWORD).status_code == 429
        monkeypatch.setattr(
            "ticket_pilot.services.passkeys.verify_authentication_response",
            lambda **_: SimpleNamespace(new_sign_count=9, credential_device_type=SimpleNamespace(value="multi_device"), credential_backed_up=True),
        )
        assert _device(client, token, "192.0.2.4").json()["authenticated"] is True

    with database.SessionLocal() as session:
        windows = list(session.scalars(select(LoginThrottle)))
        assert windows and all(set(row.events) == {"requests"} for row in windows)
        events = session.scalars(select(AuditEvent).where(AuditEvent.action == "auth.login.throttled")).all()
        assert len(events) == 1
        assert "credential-one" not in str(events[0].details)
    client.cookies.clear()
    token = extract_csrf_token(client.get("/login").text)
    monkeypatch.setattr("ticket_pilot.services.passkeys.verify_authentication_response", _reject_assertion)
    assert _device(client, token, "192.0.2.5").status_code == 400
    assert _password(client, token, ip="192.0.2.5").status_code == 303


def test_admin_unicode_credentials_and_input_rejection(client: TestClient) -> None:
    """Exact UTF-8 password comparison and clean form rejection apply at the route."""

    password = " 🔐 Sécure +&% "
    client.app.state.application_settings = replace(client.app.state.application_settings, app_username="Opérator", app_password=password)
    token = extract_csrf_token(client.get("/login").text)
    for name, value in (("a" * 121, password), ("Opérator", "a" * 1025)):
        rejected = _password(client, token, name, value)
        assert rejected.status_code == 400
        assert password not in rejected.text
    with database.SessionLocal() as session:
        assert session.scalar(select(LoginThrottle)) is None
    assert _password(client, token, "Opérator", password.strip()).headers["location"] == "/login"
    assert _password(client, token, "Opérator", password).headers["location"] == "/users"


def test_unknown_device_cannot_accrue_an_account_cooldown(client: TestClient, clock) -> None:
    """Unknown device IDs have no account owner, but keep the legacy IP counter."""

    token = extract_csrf_token(client.get("/login").text)
    for _ in range(3):
        assert _device(client, token, credential_id=b"unregistered").status_code == 400
    with database.SessionLocal() as session:
        assert session.scalar(select(LoginFailureCounter.failed_count)) == 3
        windows = list(session.scalars(select(LoginThrottle)))
        assert len(windows) == 1
        assert len(windows[0].events["requests"]) == 6


def test_success_keeps_the_shared_ip_quota(client: TestClient, clock) -> None:
    """Signing in clears account delays but never refunds the IP reservation."""

    token = extract_csrf_token(client.get("/login").text)
    for _ in range(29):
        assert client.post("/login/passkey/options", headers={"X-CSRF-Token": token, "X-Real-IP": "192.0.2.1"}, json={}).status_code == 200
    assert _password(client, token, "admin", "test-password").headers["location"] == "/users"
    client.cookies.clear()
    token = extract_csrf_token(client.get("/login").text)
    assert _password(client, token).status_code == 429
