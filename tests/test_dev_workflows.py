"""Integration checks for shared cleanup, session expiry and date-scoped Review."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from tests.conftest import TEST_WEB_USER_PASSWORD, extract_csrf_token, login_as_web_user
from ticket_pilot import database
from ticket_pilot.config import settings
from ticket_pilot.enums import EntryType, JobStatus, TicketStatus, TranscriptionStatus
from ticket_pilot.models import CleanupSettings, Job, WebUser
from ticket_pilot.services.backups import BACKUP_TABLE_NAMES
from ticket_pilot.services.cleanup_settings import CleanupOptions, cleanup_settings
from ticket_pilot.services.jobs import job_time_entry_duration_minutes
from ticket_pilot.time_utils import local_date_for


def test_shared_cleanup_options(super_admin_client: TestClient) -> None:
    """Only the config admin can change validated options. Credentials stay outside the row."""
    client = super_admin_client
    path = "/config/ai-cleanup"
    page = client.get(path)
    assert page.status_code == 200
    form = {key: str(getattr(settings, key)) for key in CleanupOptions.model_fields}
    form.update(ai_cleanup_enabled="true", ai_cleanup_provider="ollama", ai_cleanup_instructions="Private cleanup prompt")
    assert client.post(path, data=form).status_code == 403
    form["csrf_token"] = extract_csrf_token(page.text)
    for key, value in [
        ("ollama_cleanup_api_base_url", "https://example.org"),
        ("gemini_api_base", "https://example.org"),
        ("groq_cleanup_api_base_url", "https://api.groq.com@other.example"),
        ("ai_cleanup_timeout_seconds", "nan"),
        ("ai_cleanup_revert_retention_hours", "-2"),
        ("ai_cleanup_max_input_chars", "0"),
        ("gemini_api_key", "invalid"),
    ]:
        assert "Settings not saved" in client.post(path, data={**form, key: value}).text
    with database.SessionLocal() as session:
        assert session.get(CleanupSettings, 1) is None
    assert "saved for all users" in client.post(path, data=form).text
    with database.SessionLocal() as session:
        assert cleanup_settings(session, settings).ai_cleanup_provider == "ollama"
        assert "gemini_api_key" not in session.get(CleanupSettings, 1).options
        assert "cleanup_settings" not in BACKUP_TABLE_NAMES
    login_as_web_user(client)
    assert client.get(path).status_code == 403
    form["csrf_token"] = extract_csrf_token(client.get("/work").text)
    assert client.post(path, data=form).status_code == 403
    client.post("/jobs/start", data={"csrf_token": form["csrf_token"]})
    for url in ("/work", "/review"):
        html = client.get(url).text
        assert "data-ai-cleanup-button" in html
        assert "Private cleanup prompt" not in html


def test_session_probe_does_not_refresh_public_activity(client: TestClient) -> None:
    """Passive checks cannot keep a shared workstation signed in."""
    response = client.post("/login", data={
        "csrf_token": extract_csrf_token(client.get("/login").text),
        "username": "tech", "password": TEST_WEB_USER_PASSWORD, "public_device": "1",
    })
    token = extract_csrf_token(response.text)
    status = client.get("/session/status", headers={"X-CSRF-Token": token})
    assert status.status_code == 204
    assert "set-cookie" not in status.headers
    assert 0 < float(status.headers["X-Session-Seconds"]) <= 900
    assert client.get("/session/status").status_code == 403
    assert 'data-skip-auto="true"' in client.post("/logout", data={"csrf_token": token}).text
    assert client.get("/session/status", headers={"X-CSRF-Token": token}).status_code == 401


def test_review_filters_and_totals(authenticated_client: TestClient, monkeypatch) -> None:
    """Filter before pagination, preserving complete local-week totals and excluding rejected time."""
    now = datetime(2026, 6, 25, 16, tzinfo=UTC)
    monkeypatch.setattr("ticket_pilot.routes.review.now_utc", lambda: now)
    monkeypatch.setattr("ticket_pilot.routes.mobile.now_utc", lambda: now)
    with database.SessionLocal() as session:
        owner = session.scalar(select(WebUser).where(WebUser.username == "tech"))
        for i, (days, status) in enumerate([
            (0, JobStatus.SUBMITTED), (0, JobStatus.REJECTED), (0, JobStatus.READY_FOR_REVIEW),
            (3, JobStatus.ACTIVE), (4, JobStatus.READY_FOR_REVIEW), (-3, JobStatus.SUBMISSION_FAILED),
        ]):
            start = now - timedelta(days=days, hours=1)
            job = Job(
                web_user_id=owner.id, ticket_number=f"T20260625.{i:04d}", status=status,
                entry_type=EntryType.TICKET_NOTE if i == 2 else EntryType.TIME_ENTRY,
                raw_start_utc=now if status == JobStatus.ACTIVE else start,
                rounded_start_utc=start, rounded_end_utc=None if status == JobStatus.ACTIVE else start + timedelta(hours=1),
                local_work_date=local_date_for(start), ticket_status=TicketStatus.IN_PROGRESS,
                idempotency_key=str(i), transcription_status=TranscriptionStatus.NOT_REQUESTED,
            )
            session.add(job)
            if i == 3:
                assert job_time_entry_duration_minutes(job, current_time=now) == 60
        session.commit()
    for period, count in [("today", 3), ("week", 5), ("", 6)]:
        html = authenticated_client.get(f"/review?period={period}").text
        assert html.count("data-review-url=") == count
        assert ("Show all dates" in html) == bool(period)
        assert 'data-today-minutes="60" data-week-minutes="180"' in html
        if period:
            assert f'?period={period}"' in html
            assert "T20260625.0004" not in html
    assert 'data-today-minutes="60" data-week-minutes="180"' in authenticated_client.get("/work").text


def test_two_live_editors_do_not_double_count() -> None:
    """Work replaces each saved duration once, including when a user moves or converts a job."""
    import shutil
    import subprocess
    from pathlib import Path

    import pytest

    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for browser-script tests")
    script = Path(__file__).resolve().parents[1] / "ticket_pilot/static/hours.js"
    harness = """
    const assert = require("node:assert/strict");
    const makeEditor = () => {
      const inputs = {
        "[data-active-job-date-input]": {value: "2026-06-25"},
        '[name="rounded_start_time"]': {value: "480"},
        '[name="rounded_stop_time"]': {value: "540"},
      };
      return {
        dataset: {hoursOriginal: "60", hoursDate: "2026-06-25"},
        inputs, type: {value: "time_entry"},
        hasAttribute: () => true, querySelector(key) { return inputs[key] || this.type; },
      };
    };
    const a = makeEditor(), b = makeEditor();
    const labels = [{}, {}];
    const summary = {
      dataset: {hoursToday: "2026-06-25", hoursWeekStart: "2026-06-22", todayMinutes: "180", weekMinutes: "240"},
      children: labels.map(label => ({querySelector: key => key === "strong" ? label : null})),
    };
    global.window = {};
    global.document = {
      querySelector: () => summary,
      querySelectorAll: key => key === "[data-hours-original]" ? [a,b] : [],
      addEventListener() {},
    };
    global.parseLocalTimeDisplay = Number;
    global.formatDurationMinutes = String;
    require(process.argv[1]);
    function expect(day, week) {
      window.refreshHourTotals();
      assert.deepEqual(labels.map(item => Number(item.textContent)), [day, week]);
    }
    expect(180, 240);
    a.inputs['[name="rounded_stop_time"]'].value = "555";
    expect(195, 255);
    expect(195, 255);
    b.inputs['[name="rounded_start_time"]'].value = "450";
    expect(225, 285);
    a.type.value = "ticket_note";
    expect(150, 210);
    b.inputs["[data-active-job-date-input]"].value = "2026-06-22";
    expect(60, 210);
    b.inputs["[data-active-job-date-input]"].value = "2026-06-21";
    expect(60, 120);
    """
    subprocess.run([node, "-e", harness, str(script)], check=True, timeout=10)
