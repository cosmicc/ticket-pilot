"""Business rules for job capture, review, and submission."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import desc, func, or_, select
from sqlalchemy import update as sqlalchemy_update
from sqlalchemy.orm import Session

from ticket_pilot.enums import (
    EntryType,
    JobStatus,
    TicketStatus,
    TranscriptionStatus,
    WorkLocation,
    WorkTargetType,
)
from ticket_pilot.models import Job, SubmissionAttempt
from ticket_pilot.services.autotask import (
    AutotaskSubmissionError,
    build_autotask_summary_notes,
    get_autotask_provider,
    split_autotask_summary_notes,
)
from ticket_pilot.services.transcription import TranscriptionError, TranscriptionResult, get_transcription_provider
from ticket_pilot.time_utils import (
    LOCAL_TIMEZONE,
    ensure_utc,
    format_duration_minutes,
    local_date_for,
    now_utc,
    parse_local_form_datetime,
    round_end_for_technician,
    round_start_for_technician,
    rounded_duration_minutes,
    to_local,
)

AUTOTASK_TICKET_NUMBER_PATTERN = re.compile(r"^T\d{8}\.\d{4}$")
MAX_ACTIVE_JOBS = 2
MAX_CLIENT_NAME_LENGTH = 120
MAX_TICKET_TITLE_LENGTH = 240
MAX_TICKET_DESCRIPTION_LENGTH = 8000
MAX_PROJECT_TASK_NUMBER_LENGTH = 50
MAX_PROJECT_TASK_TITLE_LENGTH = 255
MAX_PROJECT_TASK_DESCRIPTION_LENGTH = 8000
MAX_PROJECT_NUMBER_LENGTH = 50
MAX_PROJECT_NAME_LENGTH = 100
MAX_TASK_STATUS_LABEL_LENGTH = 120
AUTOTASK_COMPLETE_TASK_STATUS_ID = 5
MAX_AUTOTASK_TASK_NOTE_DESCRIPTION_LENGTH = 3200
MAX_NOTE_TITLE_LENGTH = 250
ALLOWED_WORK_IN_PROGRESS_TIME_MINUTE_DELTA = {-15, 15}
AI_CLEANUP_SOURCE_MOBILE = "mobile"
AI_CLEANUP_SOURCE_REVIEW = "review"
ALLOWED_AI_CLEANUP_SOURCES = {AI_CLEANUP_SOURCE_MOBILE, AI_CLEANUP_SOURCE_REVIEW}
SUCCESSFUL_SUBMISSION_PROTECTED_MESSAGE = (
    "Submitted Autotask jobs cannot be deleted locally, resent, or have ticket identity changed. "
    "Use Submit changes for allowed submitted-field updates, or Delete From Autotask "
    "to remove the external Autotask record."
)
RECORDABLE_JOB_STATUSES = {
    JobStatus.ACTIVE,
    JobStatus.READY_FOR_REVIEW,
    JobStatus.SUBMISSION_FAILED,
}
UNSUBMITTED_TIME_ENTRY_STATUSES = {
    JobStatus.ACTIVE,
    JobStatus.READY_FOR_REVIEW,
    JobStatus.SUBMISSION_FAILED,
}
COMPLETE_SUBMISSION_BLOCKING_STATUSES = {
    JobStatus.ACTIVE,
    JobStatus.READY_FOR_REVIEW,
    JobStatus.SUBMISSION_FAILED,
}
COMPLETE_SUBMISSION_ORDER_MESSAGE = (
    "Submit all other unsubmitted time entries and ticket notes for this ticket first. "
    "The entry with ticket status Complete must be submitted last."
)
COMPLETE_TASK_SUBMISSION_ORDER_MESSAGE = (
    "Submit all other unsubmitted time entries and project task notes for this task first. "
    "The entry with task status Complete must be submitted last."
)
DESCRIPTION_RECORDING_UNAVAILABLE_MESSAGE = (
    "Audio descriptions can only be recorded before the job has been submitted to Autotask."
)
MINIMUM_TIME_ENTRY_DURATION_MINUTES = {
    WorkLocation.REMOTE: 15,
    WorkLocation.ON_SITE: 60,
}
UNASSIGNED_TOTALS_OWNER_ID = "__unassigned__"


@dataclass(frozen=True)
class ReviewFields:
    """Validated editable fields submitted from the review form."""

    # ticket_number is the reviewed Autotask ticket number.
    ticket_number: str | None

    # ticket_title is the selected Autotask ticket title shown in review.
    ticket_title: str | None

    # ticket_description is read-only context from the selected Autotask ticket.
    ticket_description: str | None

    # work_target_type determines whether ticket or task identity/status applies.
    work_target_type: WorkTargetType

    # ticket_status is required only for ordinary ticket jobs.
    ticket_status: TicketStatus | None

    # task_status_id and label are required only for project-task jobs and must
    # be verified against live/cached Autotask Tasks.status metadata by routes.
    task_status_id: int | None
    task_status_label: str | None

    # entry_type decides whether submission writes TimeEntries or TicketNotes.
    entry_type: EntryType

    # note_title is required only for customer-visible Autotask ticket notes.
    note_title: str | None

    # append_to_resolution mirrors the Autotask checkbox on the selected entry.
    append_to_resolution: bool

    # summary_notes are submitted to Autotask as time-entry notes or note body.
    summary_notes: str

    # work_location is parsed from the visible Autotask summary prefix.
    work_location: WorkLocation

    # rounded_start_utc is the reviewer-approved local start time converted to UTC.
    rounded_start_utc: datetime | None

    # rounded_end_utc is the reviewer-approved local end time converted to UTC.
    # It is optional while a job is still active.
    rounded_end_utc: datetime | None

    # local_work_date is the reviewer-selected America/Detroit date.
    local_work_date: date | None

    # client_name is the selected Autotask company display name.
    client_name: str | None

    # autotask_company_id is the selected Autotask company/account ID.
    autotask_company_id: int | None


@dataclass(frozen=True)
class JobHoursTotals:
    """Rounded time-entry totals for one job row."""

    day_minutes: int
    week_minutes: int

    @property
    def day_label(self) -> str:
        """Return the display label for this job's local-day total."""

        return format_duration_minutes(self.day_minutes) or "0 Hours"

    @property
    def week_label(self) -> str:
        """Return the display label for this job's local-week total."""

        return format_duration_minutes(self.week_minutes) or "0 Hours"


def _normalize_optional_text(text_value: str | None, *, max_length: int) -> str | None:
    """Trim user text and keep only a bounded value or None."""

    normalized_text = (text_value or "").strip()
    if not normalized_text:
        return None

    if len(normalized_text) > max_length:
        raise JobWorkflowError(f"Text fields must be {max_length} characters or fewer.")

    return normalized_text


def _apply_summary_text(job: Job, summary_text: str | None) -> Job:
    """Apply a summary value to both mutable description fields safely."""

    safe_summary_text = (summary_text or "").strip()
    if not safe_summary_text:
        return job

    if len(safe_summary_text) > 32000:
        raise JobWorkflowError("Summary notes must be 32,000 characters or fewer.")

    job.summary_notes = safe_summary_text
    job.description_text = safe_summary_text
    job.transcription_status = TranscriptionStatus.SUCCEEDED
    job.transcription_provider = "browser"
    job.transcription_error = None
    return job


def _normalize_ai_cleanup_summary(summary_text: str | None, *, field_name: str) -> str:
    """Return a bounded cleanup summary value safe to persist for undo."""

    safe_summary_text = (summary_text or "").strip()
    if not safe_summary_text:
        raise JobWorkflowError(f"{field_name} cannot be empty.")
    if len(safe_summary_text) > 32000:
        raise JobWorkflowError(f"{field_name} must be 32,000 characters or fewer.")
    return safe_summary_text


def _normalize_ai_cleanup_source(source: str) -> str:
    """Return a known cleanup source for audit and UI state."""

    normalized_source = str(source or "").strip().lower()
    if normalized_source not in ALLOWED_AI_CLEANUP_SOURCES:
        raise JobWorkflowError("AI cleanup source is invalid.")
    return normalized_source


def clear_ai_cleanup_revert_state(job: Job) -> Job:
    """Clear stored cleanup undo text after revert or successful finalization."""

    job.ai_cleanup_original_summary = None
    job.ai_cleanup_pending_summary = None
    job.ai_cleanup_source = None
    job.ai_cleanup_at_utc = None
    return job


def _job_has_ai_cleanup_revert_state(job: Job) -> bool:
    """Return whether a job contains any cleanup undo fields to minimize."""

    return any(
        (
            bool((job.ai_cleanup_original_summary or "").strip()),
            bool((job.ai_cleanup_pending_summary or "").strip()),
            bool((job.ai_cleanup_source or "").strip()),
            job.ai_cleanup_at_utc is not None,
        )
    )


def expire_ai_cleanup_revert_state(
    job: Job,
    *,
    retention_hours: float,
    current_time: datetime | None = None,
) -> bool:
    """Clear one job's cleanup undo state when it is missing or past retention."""

    if not _job_has_ai_cleanup_revert_state(job):
        return False

    cleanup_created_at = job.ai_cleanup_at_utc
    if cleanup_created_at is None or not (job.ai_cleanup_original_summary or "").strip():
        clear_ai_cleanup_revert_state(job)
        return True

    cutoff_utc = ensure_utc(current_time or now_utc()) - timedelta(hours=retention_hours)
    if ensure_utc(cleanup_created_at) <= cutoff_utc:
        clear_ai_cleanup_revert_state(job)
        return True

    return False


def expire_stale_ai_cleanup_revert_states(
    database_session: Session,
    *,
    retention_hours: float,
    job_id: str | None = None,
    web_user_id: str | None = None,
    current_time: datetime | None = None,
) -> int:
    """Clear expired cleanup undo state for matching jobs and return the count."""

    query = select(Job).where(
        or_(
            Job.ai_cleanup_original_summary.is_not(None),
            Job.ai_cleanup_pending_summary.is_not(None),
            Job.ai_cleanup_source.is_not(None),
            Job.ai_cleanup_at_utc.is_not(None),
        )
    )
    if job_id is not None:
        query = query.where(Job.id == job_id)
    if web_user_id is not None:
        query = query.where(Job.web_user_id == web_user_id)

    expired_count = 0
    for job in database_session.execute(query).scalars():
        if expire_ai_cleanup_revert_state(
            job,
            retention_hours=retention_hours,
            current_time=current_time,
        ):
            expired_count += 1

    return expired_count


def store_ai_cleanup_revert_state(
    job: Job,
    *,
    original_summary_text: str,
    cleaned_summary_text: str,
    source: str,
) -> Job:
    """Remember the latest AI cleanup state so the user can explicitly revert."""

    normalized_source = _normalize_ai_cleanup_source(source)
    original_summary = _normalize_ai_cleanup_summary(original_summary_text, field_name="Original summary")
    cleaned_summary = _normalize_ai_cleanup_summary(cleaned_summary_text, field_name="Cleaned summary")

    # Preserve the first pre-cleanup value in a cleanup cycle. This prevents a
    # crafted or repeated cleanup request from replacing the true revert target.
    if not (job.ai_cleanup_original_summary or "").strip():
        job.ai_cleanup_original_summary = original_summary

    # Submitted entries cannot autosave local notes because Autotask must be
    # patched only through Submit changes. The pending text lets reloads keep
    # showing the cleaned draft without changing the submitted local record.
    job.ai_cleanup_pending_summary = cleaned_summary if is_job_locked_after_successful_submission(job) else None
    job.ai_cleanup_source = normalized_source
    job.ai_cleanup_at_utc = now_utc()
    return job


def revert_ai_cleanup_summary(job: Job, *, source: str) -> str:
    """Restore the stored pre-cleanup summary and clear the undo state."""

    normalized_source = _normalize_ai_cleanup_source(source)
    original_summary = _normalize_ai_cleanup_summary(
        job.ai_cleanup_original_summary,
        field_name="Cleanup revert summary",
    )

    if normalized_source == AI_CLEANUP_SOURCE_MOBILE:
        if job.status != JobStatus.ACTIVE:
            raise JobWorkflowError("AI cleanup can only be reverted from Work in Progress for active jobs.")
        _apply_summary_text(job, original_summary)
    elif not is_job_locked_after_successful_submission(job):
        work_location, summary_notes = split_autotask_summary_notes(original_summary, job.work_location)
        if not summary_notes:
            raise JobWorkflowError("Cleanup revert summary cannot be empty.")
        _apply_summary_text(job, summary_notes)
        job.work_location = work_location

    clear_ai_cleanup_revert_state(job)
    return original_summary


def display_summary_notes_for_review(job: Job) -> str:
    """Return the review textarea value, including pending submitted cleanup text."""

    if (
        is_job_locked_after_successful_submission(job)
        and (job.ai_cleanup_original_summary or "").strip()
        and (job.ai_cleanup_pending_summary or "").strip()
    ):
        return str(job.ai_cleanup_pending_summary).strip()

    if job.entry_type == EntryType.TICKET_NOTE:
        return str(job.summary_notes or job.description_text or "").strip()

    return build_autotask_summary_notes(job)


def _normalize_active_time_delta_minutes(delta_minutes: int | str, *, field_name: str) -> int:
    """Normalize allowed minute deltas for active-job time adjustments."""

    try:
        normalized_delta = int(delta_minutes)
    except (TypeError, ValueError) as exc:
        raise JobWorkflowError("A valid minute delta is required.") from exc

    if normalized_delta not in ALLOWED_WORK_IN_PROGRESS_TIME_MINUTE_DELTA:
        raise JobWorkflowError(f"{field_name} adjustment must be in 15-minute increments.")

    return normalized_delta


def normalize_start_time_delta_minutes(delta_minutes: int | str) -> int:
    """Normalize allowed minute deltas for active-job rounded start adjustments."""

    return _normalize_active_time_delta_minutes(delta_minutes, field_name="Start-time")


def normalize_stop_time_delta_minutes(delta_minutes: int | str) -> int:
    """Normalize allowed minute deltas for active-job rounded stop adjustments."""

    return _normalize_active_time_delta_minutes(delta_minutes, field_name="Stop-time")


class JobWorkflowError(RuntimeError):
    """Raised when a requested job workflow transition is invalid."""


def is_job_locked_after_successful_submission(job: Job) -> bool:
    """Return whether a job has an existing successful Autotask submission."""

    # status_locked covers current records that completed the normal submission
    # path. Once this state is reached, ticket identity and destructive actions
    # stay protected; date/time/status/summary changes must go through the
    # explicit existing-entry update path.
    status_locked = job.status == JobStatus.SUBMITTED

    # external_id_locked preserves immutability for older or partially migrated
    # successful records where the remote Autotask record ID is the strongest
    # evidence that the job has already been accepted externally.
    external_id_locked = bool(job.autotask_external_id)

    # submitted_at_locked covers successful records even if a provider does not
    # return an external identifier. The timestamp is only set after a successful
    # submission in the normal workflow.
    submitted_at_locked = job.autotask_submitted_at_utc is not None

    return status_locked or external_id_locked or submitted_at_locked


def ensure_job_is_not_locked_after_successful_submission(job: Job) -> None:
    """Block review actions that are not valid after successful submission."""

    if is_job_locked_after_successful_submission(job):
        raise JobWorkflowError(SUCCESSFUL_SUBMISSION_PROTECTED_MESSAGE)


def ensure_job_is_successfully_submitted(job: Job) -> None:
    """Require a job with an existing successful Autotask submission."""

    if not is_job_locked_after_successful_submission(job):
        raise JobWorkflowError("Only submitted Autotask jobs can use Submit changes.")


def ensure_job_can_record_description(job: Job) -> None:
    """Allow audio description recording only before successful Autotask submission."""

    ensure_job_is_not_locked_after_successful_submission(job)
    if job.status not in RECORDABLE_JOB_STATUSES:
        raise JobWorkflowError(DESCRIPTION_RECORDING_UNAVAILABLE_MESSAGE)


def ensure_job_ready_for_autotask_submission(job: Job) -> None:
    """Require every local field needed before any Autotask submission attempt."""

    if job.work_target_type == WorkTargetType.PROJECT_TASK:
        if job.project_task_id is None or job.project_id is None:
            raise JobWorkflowError("Project task is required before Autotask submission.")
        if job.task_status_id is None or not (job.task_status_label or "").strip():
            raise JobWorkflowError("Task status is required before Autotask submission.")
    else:
        if not job.ticket_number:
            raise JobWorkflowError("Ticket number is required before Autotask submission.")
        if job.ticket_status is None:
            raise JobWorkflowError("Ticket status is required before Autotask submission.")
    if not (job.summary_notes or job.description_text or "").strip():
        if job.entry_type == EntryType.TICKET_NOTE:
            raise JobWorkflowError("Note description is required before Autotask submission.")
        raise JobWorkflowError("Summary notes are required before Autotask submission.")

    if job.entry_type == EntryType.TICKET_NOTE:
        if not (job.note_title or "").strip():
            raise JobWorkflowError("Note title is required before Autotask submission.")
        if (
            job.work_target_type == WorkTargetType.PROJECT_TASK
            and len((job.summary_notes or job.description_text or "").strip())
            > MAX_AUTOTASK_TASK_NOTE_DESCRIPTION_LENGTH
        ):
            raise JobWorkflowError(
                "Project task note description must be 3,200 characters or fewer."
            )
        return

    if job.rounded_end_utc is None:
        raise JobWorkflowError("End time is required before Autotask submission.")
    ensure_job_time_entry_duration_meets_minimum(job, require_complete_time_fields=True)


def list_active_jobs(database_session: Session) -> list[Job]:
    """Return all active jobs with the most recently started job first."""

    active_jobs = list(database_session.execute(select(Job).where(Job.status == JobStatus.ACTIVE)).scalars())
    active_jobs.sort(
        key=lambda job: (job.created_at_utc, job.job_slot or 0),
        reverse=True,
    )
    return active_jobs


def list_active_jobs_for_web_user(database_session: Session, web_user_id: str) -> list[Job]:
    """Return one managed user's active jobs with the newest start first."""

    active_jobs = list(
        database_session.execute(
            select(Job).where(Job.status == JobStatus.ACTIVE, Job.web_user_id == web_user_id)
        ).scalars()
    )
    active_jobs.sort(
        key=lambda job: (job.created_at_utc, job.job_slot or 0),
        reverse=True,
    )
    return active_jobs


def get_active_job(database_session: Session, web_user_id: str | None = None) -> Job | None:
    """Return the first active job, if any."""

    active_jobs = list_active_jobs_for_web_user(database_session, web_user_id) if web_user_id else list_active_jobs(database_session)
    if not active_jobs:
        return None

    return active_jobs[0]


def _next_active_job_slot(active_jobs: list[Job]) -> int:
    """Return the next available active slot between 1 and 2."""

    if len(active_jobs) >= MAX_ACTIVE_JOBS:
        raise JobWorkflowError("A maximum of two jobs can be active at one time.")

    if len(active_jobs) == 0:
        return 1

    if len(active_jobs) == 1:
        existing_slot = active_jobs[0].job_slot
        if existing_slot == 1:
            return 2
        if existing_slot == 2:
            return 1
        return 2

    occupied_slots = {job.job_slot for job in active_jobs if job.job_slot in {1, 2}}
    for slot_number in (1, 2):
        if slot_number not in occupied_slots:
            return slot_number

    raise JobWorkflowError("No active job slots are available.")


def get_job_or_raise(database_session: Session, job_id: str) -> Job:
    """Return a job by ID or raise a workflow error."""

    job = database_session.get(Job, job_id)
    if job is None:
        raise JobWorkflowError("Job was not found.")

    return job


def ensure_job_owned_by_web_user(job: Job, web_user_id: str) -> None:
    """Require that a job belongs to the current managed web user."""

    if job.web_user_id != web_user_id:
        raise JobWorkflowError("This job belongs to another web user.")


def list_review_jobs(database_session: Session, web_user_id: str | None = None) -> list[Job]:
    """Return jobs in newest-first order for the desktop review page."""

    statement = select(Job).order_by(desc(Job.created_at_utc))
    if web_user_id is not None:
        statement = statement.where(Job.web_user_id == web_user_id)
    return list(database_session.execute(statement).scalars())


def count_unsubmitted_time_entries(jobs: list[Job]) -> int:
    """Return actionable time entries that do not have an Autotask record yet."""

    return sum(
        1
        for job in jobs
        if job.entry_type != EntryType.TICKET_NOTE
        and job.status in UNSUBMITTED_TIME_ENTRY_STATUSES
        and not job.autotask_external_id
    )


def _job_totals_owner_id(job: Job) -> str:
    """Return the grouping key used for per-owner hour totals."""

    return job.web_user_id or UNASSIGNED_TOTALS_OWNER_ID


def job_local_date_for_totals(job: Job) -> date | None:
    """Return the local work date used for hour totals."""

    if job.local_work_date is not None:
        return job.local_work_date
    if job.rounded_start_utc is None:
        return None
    return local_date_for(job.rounded_start_utc)


def local_week_start(local_work_date: date) -> date:
    """Return the Monday date for a local work week."""

    return local_work_date - timedelta(days=local_work_date.weekday())


def job_time_entry_duration_minutes(job: Job, *, current_time: datetime | None = None) -> int:
    """Return rounded minutes contributed by one time-entry job."""

    if job.status == JobStatus.REJECTED or job.entry_type == EntryType.TICKET_NOTE or job.rounded_start_utc is None:
        return 0

    rounded_end_utc = (
        job.rounded_end_utc or rounded_stop_for_active_job(job, timestamp=current_time)
        if job.status == JobStatus.ACTIVE
        else job.rounded_end_utc
    )

    if rounded_end_utc is None:
        return 0

    if job.status == JobStatus.ACTIVE and job.rounded_end_utc is None:
        # The editor displays a clock time on the selected work date. Moving
        # an active entry to yesterday must not add an extra 24 hours.
        rounded_end_utc = _replace_timestamp_local_date(rounded_end_utc, local_date_for(job.rounded_start_utc))
    return max(rounded_duration_minutes(job.rounded_start_utc, rounded_end_utc), 0)


def list_jobs_for_hour_totals(database_session: Session, web_user_id: str | None = None) -> list[Job]:
    """Return jobs that may contribute to displayed hour totals."""

    statement = select(Job).where(Job.entry_type != EntryType.TICKET_NOTE)
    if web_user_id is not None:
        statement = statement.where(Job.web_user_id == web_user_id)
    return list(database_session.execute(statement).scalars())


def total_time_entry_minutes_for_local_date(
    jobs: list[Job],
    *,
    local_work_date: date,
    owner_id: str | None = None,
    current_time: datetime | None = None,
) -> int:
    """Return time-entry minutes for one local date and optional owner."""

    total_minutes = 0
    for job in jobs:
        if owner_id is not None and _job_totals_owner_id(job) != owner_id:
            continue
        if job_local_date_for_totals(job) != local_work_date:
            continue
        total_minutes += job_time_entry_duration_minutes(job, current_time=current_time)
    return total_minutes


def total_time_entry_minutes_for_local_week(
    jobs: list[Job],
    *,
    local_work_date: date,
    owner_id: str | None = None,
    current_time: datetime | None = None,
) -> int:
    """Return time-entry minutes for one local work week and optional owner."""

    week_start = local_week_start(local_work_date)
    week_end = week_start + timedelta(days=7)
    total_minutes = 0
    for job in jobs:
        if owner_id is not None and _job_totals_owner_id(job) != owner_id:
            continue
        job_local_work_date = job_local_date_for_totals(job)
        if job_local_work_date is None or not (week_start <= job_local_work_date < week_end):
            continue
        total_minutes += job_time_entry_duration_minutes(job, current_time=current_time)
    return total_minutes


def review_job_hour_totals(
    jobs: list[Job],
    *,
    current_time: datetime | None = None,
) -> dict[str, JobHoursTotals]:
    """Return per-row local day/week totals keyed by job ID."""

    day_totals: dict[tuple[str, date], int] = {}
    week_totals: dict[tuple[str, date], int] = {}
    for job in jobs:
        local_work_date = job_local_date_for_totals(job)
        if local_work_date is None:
            continue
        owner_id = _job_totals_owner_id(job)
        duration_minutes = job_time_entry_duration_minutes(job, current_time=current_time)
        day_totals[(owner_id, local_work_date)] = day_totals.get((owner_id, local_work_date), 0) + duration_minutes
        week_start = local_week_start(local_work_date)
        week_totals[(owner_id, week_start)] = week_totals.get((owner_id, week_start), 0) + duration_minutes

    row_totals: dict[str, JobHoursTotals] = {}
    for job in jobs:
        local_work_date = job_local_date_for_totals(job)
        if local_work_date is None:
            row_totals[job.id] = JobHoursTotals(day_minutes=0, week_minutes=0)
            continue
        owner_id = _job_totals_owner_id(job)
        row_totals[job.id] = JobHoursTotals(
            day_minutes=day_totals.get((owner_id, local_work_date), 0),
            week_minutes=week_totals.get((owner_id, local_week_start(local_work_date)), 0),
        )
    return row_totals


def completed_ticket_numbers_for_web_user(
    database_session: Session,
    *,
    web_user_id: str,
    ticket_numbers: set[str],
) -> set[str]:
    """Return local ticket numbers that have any Complete time entry for one user."""

    normalized_ticket_numbers = {
        ticket_number.strip().upper()
        for ticket_number in ticket_numbers
        if ticket_number and ticket_number.strip()
    }
    if not normalized_ticket_numbers:
        return set()

    rows = database_session.execute(
        select(Job.ticket_number).where(
            Job.web_user_id == web_user_id,
            Job.ticket_status == TicketStatus.COMPLETE,
            Job.ticket_number.in_(normalized_ticket_numbers),
        )
    ).scalars()
    return {
        ticket_number.strip().upper()
        for ticket_number in rows
        if ticket_number and ticket_number.strip()
    }


def hidden_service_call_ticket_numbers_for_web_user(
    database_session: Session,
    *,
    web_user_id: str,
    ticket_numbers: set[str],
) -> set[str]:
    """Return local ticket numbers that should be hidden from Home service calls."""

    normalized_ticket_numbers = {
        ticket_number.strip().upper()
        for ticket_number in ticket_numbers
        if ticket_number and ticket_number.strip()
    }
    if not normalized_ticket_numbers:
        return set()

    rows = database_session.execute(
        select(Job.ticket_number).where(
            Job.web_user_id == web_user_id,
            Job.ticket_status.in_({TicketStatus.COMPLETE, TicketStatus.FOLLOW_UP}),
            Job.ticket_number.in_(normalized_ticket_numbers),
        )
    ).scalars()
    return {
        ticket_number.strip().upper()
        for ticket_number in rows
        if ticket_number and ticket_number.strip()
    }


def hidden_service_call_project_task_ids_for_web_user(
    database_session: Session,
    *,
    web_user_id: str,
    project_task_ids: set[int],
) -> set[int]:
    """Return project tasks already completed locally by the selected user."""

    normalized_task_ids = {int(task_id) for task_id in project_task_ids if int(task_id) > 0}
    if not normalized_task_ids:
        return set()
    return {
        int(task_id)
        for task_id in database_session.execute(
            select(Job.project_task_id).where(
                Job.web_user_id == web_user_id,
                Job.work_target_type == WorkTargetType.PROJECT_TASK,
                Job.task_status_id == AUTOTASK_COMPLETE_TASK_STATUS_ID,
                Job.project_task_id.in_(normalized_task_ids),
            )
        ).scalars()
        if task_id is not None
    }


def normalize_ticket_number(ticket_number: str | None, *, required: bool) -> str | None:
    """Return a normalized Autotask ticket number or raise a workflow error."""

    normalized_ticket_number = (ticket_number or "").strip().upper()
    if not normalized_ticket_number:
        if required:
            raise JobWorkflowError("Ticket number is required.")
        return None

    if len(normalized_ticket_number) > 50:
        raise JobWorkflowError("Ticket number must be 50 characters or fewer.")

    if not AUTOTASK_TICKET_NUMBER_PATTERN.fullmatch(normalized_ticket_number):
        raise JobWorkflowError("Ticket number must match the Autotask format TYYYYMMDD.####, such as T20260326.0018.")

    return normalized_ticket_number


def normalize_ticket_status(ticket_status: TicketStatus | str | None, *, required: bool = False) -> TicketStatus | None:
    """Return a supported local ticket status or raise a workflow error."""

    if isinstance(ticket_status, TicketStatus):
        return ticket_status

    normalized_ticket_status = str(ticket_status or "").strip()
    if not normalized_ticket_status:
        if required:
            raise JobWorkflowError("Ticket status is required.")
        return None

    try:
        return TicketStatus(normalized_ticket_status)
    except ValueError as exc:
        raise JobWorkflowError("Ticket status is invalid.") from exc


def normalize_work_target_type(work_target_type: WorkTargetType | str | None) -> WorkTargetType:
    """Return a supported Autotask work-target type."""

    if isinstance(work_target_type, WorkTargetType):
        return work_target_type

    normalized_target_type = str(work_target_type or WorkTargetType.TICKET.value).strip().lower()
    try:
        return WorkTargetType(normalized_target_type)
    except ValueError as exc:
        raise JobWorkflowError("Work target must be a ticket or project task.") from exc


def normalize_positive_autotask_id(
    raw_identifier: int | str | None,
    *,
    field_label: str,
    required: bool = False,
) -> int | None:
    """Return a positive Autotask ID for a server-verified selected entity."""

    if raw_identifier is None or (isinstance(raw_identifier, str) and not raw_identifier.strip()):
        if required:
            raise JobWorkflowError(f"{field_label} is required.")
        return None
    try:
        normalized_identifier = int(raw_identifier)
    except (TypeError, ValueError) as exc:
        raise JobWorkflowError(f"{field_label} is invalid.") from exc
    if normalized_identifier <= 0:
        raise JobWorkflowError(f"{field_label} is invalid.")
    return normalized_identifier


def normalize_task_status_selection(
    task_status_id: int | str | None,
    task_status_label: str | None,
    *,
    required: bool = False,
) -> tuple[int | None, str | None]:
    """Normalize a route-verified Autotask Tasks.status choice."""

    normalized_status_id = normalize_positive_autotask_id(
        task_status_id,
        field_label="Task status",
        required=required,
    )
    normalized_status_label = _normalize_optional_text(
        task_status_label,
        max_length=MAX_TASK_STATUS_LABEL_LENGTH,
    )
    if required and normalized_status_label is None:
        raise JobWorkflowError("Task status is required.")
    return normalized_status_id, normalized_status_label


def job_target_status_is_complete(
    job: Job,
    *,
    ticket_status: TicketStatus | None = None,
    task_status_id: int | None = None,
) -> bool:
    """Return whether the selected target-specific status is Complete."""

    if job.work_target_type == WorkTargetType.PROJECT_TASK:
        selected_task_status_id = task_status_id if task_status_id is not None else job.task_status_id
        return selected_task_status_id == AUTOTASK_COMPLETE_TASK_STATUS_ID
    selected_ticket_status = ticket_status if ticket_status is not None else job.ticket_status
    return selected_ticket_status == TicketStatus.COMPLETE


def normalize_entry_type(entry_type: EntryType | str | None) -> EntryType:
    """Return the selected Autotask entry type, defaulting to time entry."""

    if isinstance(entry_type, EntryType):
        return entry_type

    normalized_entry_type = str(entry_type or EntryType.TIME_ENTRY.value).strip().lower()
    try:
        return EntryType(normalized_entry_type)
    except ValueError as exc:
        raise JobWorkflowError("Entry type must be Time entry or Ticket note.") from exc


def normalize_note_title(note_title: str | None, *, required: bool = False) -> str | None:
    """Return a bounded customer-visible ticket-note title."""

    normalized_note_title = _normalize_optional_text(note_title, max_length=MAX_NOTE_TITLE_LENGTH)
    if normalized_note_title is None and required:
        raise JobWorkflowError("Note title is required for ticket notes.")
    return normalized_note_title


def normalize_append_to_resolution(append_to_resolution: bool | str | None) -> bool:
    """Return whether submitted text should be appended to the ticket resolution."""

    if isinstance(append_to_resolution, bool):
        return append_to_resolution

    normalized_value = str(append_to_resolution if append_to_resolution is not None else "true").strip().lower()
    if normalized_value in {"1", "true", "yes", "on"}:
        return True
    if normalized_value in {"0", "false", "no", "off"}:
        return False
    raise JobWorkflowError("Append to resolution must be on or off.")


def normalize_ticket_title(ticket_title: str | None) -> str | None:
    """Return a bounded Autotask ticket title captured from ticket lookup."""

    return _normalize_optional_text(ticket_title, max_length=MAX_TICKET_TITLE_LENGTH)


def normalize_ticket_description(ticket_description: str | None) -> str | None:
    """Return a bounded Autotask ticket description captured from ticket lookup."""

    return _normalize_optional_text(ticket_description, max_length=MAX_TICKET_DESCRIPTION_LENGTH)


def normalize_client_name(client_name: str | None) -> str | None:
    """Return a safe client name value for persistence."""

    return _normalize_optional_text(client_name, max_length=MAX_CLIENT_NAME_LENGTH)


def normalize_autotask_company_id(autotask_company_id: int | str | None) -> int | None:
    """Return a positive selected Autotask company ID or None."""

    if autotask_company_id is None:
        return None

    if isinstance(autotask_company_id, str) and not autotask_company_id.strip():
        return None

    try:
        normalized_company_id = int(autotask_company_id)
    except (TypeError, ValueError) as exc:
        raise JobWorkflowError("Autotask company selection is invalid.") from exc

    if normalized_company_id <= 0:
        raise JobWorkflowError("Autotask company selection is invalid.")

    return normalized_company_id


def _normalized_autotask_company_name_key(company_name: str) -> str:
    """Return a stable comparison key for Autotask company display names."""

    return " ".join(company_name.split()).casefold()


def normalize_autotask_client_selection(
    client_name: str | None,
    autotask_company_id: int | str | None,
    *,
    required: bool = False,
) -> tuple[str | None, int | None]:
    """Normalize a client selection that must come from Autotask company lookup."""

    normalized_client_name = normalize_client_name(client_name)
    normalized_autotask_company_id = normalize_autotask_company_id(autotask_company_id)
    if normalized_client_name is None and normalized_autotask_company_id is None:
        if required:
            raise JobWorkflowError("Select a client from Autotask search results.")
        return None, None

    if normalized_client_name is None or normalized_autotask_company_id is None:
        raise JobWorkflowError("Select a client from Autotask search results.")

    return normalized_client_name, normalized_autotask_company_id


def verify_autotask_client_selection(
    client_name: str | None,
    autotask_company_id: int | str | None,
    *,
    resource_id: int | None = None,
    required: bool = False,
) -> tuple[str | None, int | None]:
    """Verify that a submitted client name matches a selected Autotask company."""

    normalized_client_name, normalized_autotask_company_id = normalize_autotask_client_selection(
        client_name,
        autotask_company_id,
        required=required,
    )
    if normalized_client_name is None or normalized_autotask_company_id is None:
        return None, None

    selected_company = get_autotask_provider().get_company_by_id(
        normalized_autotask_company_id,
        resource_id=resource_id,
    )
    if selected_company is None:
        raise JobWorkflowError("Selected Autotask client could not be verified.")

    verified_client_name = normalize_client_name(selected_company.company_name)
    if verified_client_name is None:
        raise JobWorkflowError("Selected Autotask client could not be verified.")

    if _normalized_autotask_company_name_key(normalized_client_name) != _normalized_autotask_company_name_key(verified_client_name):
        raise JobWorkflowError("Select a client from Autotask search results.")

    return verified_client_name, selected_company.company_id


def normalize_work_location(work_location: WorkLocation | str | None) -> WorkLocation:
    """Return a supported work-location mode for Autotask note prefixing."""

    if isinstance(work_location, WorkLocation):
        return work_location

    normalized_location = (work_location or WorkLocation.REMOTE.value).strip().lower().replace("-", "_").replace(" ", "_")
    try:
        return WorkLocation(normalized_location)
    except ValueError as exc:
        raise JobWorkflowError("Work location must be Remote or On-Site.") from exc


def _work_location_label(work_location: WorkLocation) -> str:
    """Return the user-facing label for a normalized work location."""

    return "On-Site" if work_location == WorkLocation.ON_SITE else "Remote"


def minimum_time_entry_duration_minutes(work_location: WorkLocation | str | None) -> int:
    """Return the required rounded time-entry duration for one work location."""

    normalized_work_location = normalize_work_location(work_location)
    return MINIMUM_TIME_ENTRY_DURATION_MINUTES[normalized_work_location]


def ensure_time_entry_duration_is_positive(
    *,
    rounded_start_utc: datetime | None,
    rounded_end_utc: datetime | None,
) -> None:
    """Reject a time range whose end is not after its start."""

    if rounded_start_utc is None or rounded_end_utc is None:
        raise JobWorkflowError("Start time and end time are required before Autotask submission.")
    if ensure_utc(rounded_end_utc) <= ensure_utc(rounded_start_utc):
        raise JobWorkflowError("End time must be after start time on the same job date.")


def ensure_time_entry_duration_meets_minimum(
    *,
    work_location: WorkLocation | str | None,
    rounded_start_utc: datetime | None,
    rounded_end_utc: datetime | None,
) -> None:
    """Reject time entries shorter than the work-location minimum."""

    normalized_work_location = normalize_work_location(work_location)
    if rounded_start_utc is None or rounded_end_utc is None:
        raise JobWorkflowError("Start time and end time are required before Autotask submission.")

    ensure_time_entry_duration_is_positive(
        rounded_start_utc=rounded_start_utc,
        rounded_end_utc=rounded_end_utc,
    )

    minimum_minutes = MINIMUM_TIME_ENTRY_DURATION_MINUTES[normalized_work_location]
    actual_minutes = rounded_duration_minutes(rounded_start_utc, rounded_end_utc)
    if actual_minutes < minimum_minutes:
        location_label = _work_location_label(normalized_work_location)
        minimum_label = format_duration_minutes(minimum_minutes)
        raise JobWorkflowError(f"{location_label} work requires at least {minimum_label}.")


def ensure_job_time_entry_duration_meets_minimum(
    job: Job,
    *,
    require_complete_time_fields: bool = False,
) -> None:
    """Reject a time-entry job when its rounded duration is too short."""

    if job.entry_type != EntryType.TIME_ENTRY:
        return

    if job.rounded_start_utc is None or job.rounded_end_utc is None:
        if require_complete_time_fields:
            raise JobWorkflowError("Start time and end time are required before Autotask submission.")
        return

    ensure_time_entry_duration_meets_minimum(
        work_location=job.work_location,
        rounded_start_utc=job.rounded_start_utc,
        rounded_end_utc=job.rounded_end_utc,
    )


def preserve_locked_active_autotask_client(
    job: Job,
    client_name: str | None,
    autotask_company_id: int | str | None,
) -> bool:
    """Validate submitted active-job client fields once identity is locked.

    Active mobile jobs lock client identity only after an open ticket has been
    selected. The UI submits hidden copies for normal form flow after that
    point, but this service-level check is the authoritative guard against
    crafted requests that try to replace the selected client while the job is
    still active.
    """

    client_identity_is_locked = bool(job.ticket_number or job.project_task_id)
    if not client_identity_is_locked:
        return False

    submitted_autotask_company_id = normalize_autotask_company_id(autotask_company_id)
    if job.autotask_company_id is not None:
        if submitted_autotask_company_id is not None and submitted_autotask_company_id != job.autotask_company_id:
            raise JobWorkflowError("The selected Autotask company is locked for this active job.")
    elif submitted_autotask_company_id is not None:
        raise JobWorkflowError("The selected Autotask client is locked for this active job.")

    submitted_client_name = normalize_client_name(client_name)
    if submitted_client_name is not None and job.client_name and submitted_client_name != job.client_name:
        raise JobWorkflowError("The selected Autotask client is locked for this active job.")

    if submitted_client_name is not None and not job.client_name and job.autotask_company_id is not None:
        job.client_name = submitted_client_name

    return True


def start_job(
    database_session: Session,
    web_user_id: str | None = None,
    ticket_number: str | None = None,
    client_name: str | None = None,
    autotask_company_id: int | str | None = None,
    work_location: WorkLocation | str | None = WorkLocation.REMOTE,
    ticket_status: TicketStatus | str | None = None,
    entry_type: EntryType | str | None = EntryType.TIME_ENTRY,
    note_title: str | None = None,
    append_to_resolution: bool | str | None = True,
    work_target_type: WorkTargetType | str | None = WorkTargetType.TICKET,
    project_task_id: int | str | None = None,
    project_task_number: str | None = None,
    project_task_title: str | None = None,
    project_task_description: str | None = None,
    project_id: int | str | None = None,
    project_number: str | None = None,
    project_name: str | None = None,
    task_status_id: int | str | None = None,
    task_status_label: str | None = None,
) -> Job:
    """Create a new active job while enforcing the two-job overlap limit."""

    active_jobs = list_active_jobs_for_web_user(database_session, web_user_id) if web_user_id else list_active_jobs(database_session)
    job_slot = _next_active_job_slot(active_jobs)
    normalized_ticket_number = normalize_ticket_number(ticket_number, required=False)
    normalized_client_name, normalized_autotask_company_id = normalize_autotask_client_selection(
        client_name,
        autotask_company_id,
    )
    normalized_work_location = normalize_work_location(work_location)
    normalized_ticket_status = normalize_ticket_status(ticket_status)
    normalized_entry_type = normalize_entry_type(entry_type)
    normalized_note_title = normalize_note_title(
        note_title,
        required=normalized_entry_type == EntryType.TICKET_NOTE,
    )
    normalized_append_to_resolution = normalize_append_to_resolution(append_to_resolution)
    normalized_work_target_type = normalize_work_target_type(work_target_type)
    normalized_project_task_id = normalize_positive_autotask_id(
        project_task_id,
        field_label="Project task",
        required=normalized_work_target_type == WorkTargetType.PROJECT_TASK,
    )
    normalized_project_id = normalize_positive_autotask_id(
        project_id,
        field_label="Project",
        required=normalized_work_target_type == WorkTargetType.PROJECT_TASK,
    )
    normalized_task_status_id, normalized_task_status_label = normalize_task_status_selection(
        task_status_id,
        task_status_label,
        required=normalized_work_target_type == WorkTargetType.PROJECT_TASK,
    )
    start_timestamp = now_utc()
    rounded_start_timestamp = round_start_for_technician(start_timestamp)
    job = Job(
        status=JobStatus.ACTIVE,
        web_user_id=web_user_id,
        work_target_type=normalized_work_target_type,
        ticket_number=normalized_ticket_number if normalized_work_target_type == WorkTargetType.TICKET else None,
        ticket_status=normalized_ticket_status if normalized_work_target_type == WorkTargetType.TICKET else None,
        project_task_id=normalized_project_task_id,
        project_task_number=_normalize_optional_text(
            project_task_number,
            max_length=MAX_PROJECT_TASK_NUMBER_LENGTH,
        ),
        project_task_title=_normalize_optional_text(
            project_task_title,
            max_length=MAX_PROJECT_TASK_TITLE_LENGTH,
        ),
        project_task_description=_normalize_optional_text(
            project_task_description,
            max_length=MAX_PROJECT_TASK_DESCRIPTION_LENGTH,
        ),
        project_id=normalized_project_id,
        project_number=_normalize_optional_text(project_number, max_length=MAX_PROJECT_NUMBER_LENGTH),
        project_name=_normalize_optional_text(project_name, max_length=MAX_PROJECT_NAME_LENGTH),
        task_status_id=normalized_task_status_id,
        task_status_label=normalized_task_status_label,
        entry_type=normalized_entry_type,
        note_title=normalized_note_title,
        append_to_resolution=normalized_append_to_resolution,
        job_slot=job_slot,
        client_name=normalized_client_name,
        autotask_company_id=normalized_autotask_company_id,
        work_location=normalized_work_location,
        raw_start_utc=start_timestamp,
        rounded_start_utc=rounded_start_timestamp,
        local_work_date=local_date_for(rounded_start_timestamp),
    )
    database_session.add(job)
    database_session.flush()
    return job


def update_active_job_ticket_number(
    database_session: Session,
    job_id: str,
    ticket_number: str | None,
    client_name: str | None = None,
    autotask_company_id: int | str | None = None,
    ticket_title: str | None = None,
    ticket_description: str | None = None,
    work_location: WorkLocation | str | None = None,
    ticket_status: TicketStatus | str | None = None,
    job_date: str | None = None,
    entry_type: EntryType | str | None = None,
    note_title: str | None = None,
    append_to_resolution: bool | str | None = None,
    task_status_id: int | str | None = None,
    task_status_label: str | None = None,
) -> Job:
    """Update active-job fields while preserving server-selected target identity."""

    job = get_job_or_raise(database_session, job_id)
    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Ticket numbers can only be updated from mobile during an active job.")

    locked_autotask_client_preserved = False
    if client_name is not None:
        locked_autotask_client_preserved = preserve_locked_active_autotask_client(job, client_name, autotask_company_id)

    if ticket_number is not None:
        previous_ticket_number = job.ticket_number
        normalized_ticket_number = normalize_ticket_number(ticket_number, required=False)
        normalized_ticket_title = normalize_ticket_title(ticket_title) if normalized_ticket_number else None
        normalized_ticket_description = normalize_ticket_description(ticket_description) if normalized_ticket_number else None
        job.ticket_number = normalized_ticket_number
        if normalized_ticket_number is None:
            job.ticket_title = None
            job.ticket_description = None
        else:
            ticket_number_changed = normalized_ticket_number != previous_ticket_number
            if normalized_ticket_title is not None:
                job.ticket_title = normalized_ticket_title
            elif ticket_number_changed:
                job.ticket_title = None
            if normalized_ticket_description is not None:
                job.ticket_description = normalized_ticket_description
            elif ticket_number_changed:
                job.ticket_description = None

    if client_name is not None and not locked_autotask_client_preserved:
        job.client_name, job.autotask_company_id = normalize_autotask_client_selection(
            client_name,
            autotask_company_id,
        )

    if work_location is not None:
        job.work_location = normalize_work_location(work_location)

    if ticket_status is not None:
        if job.work_target_type != WorkTargetType.TICKET:
            raise JobWorkflowError("Ticket status cannot be used for a project task.")
        job.ticket_status = normalize_ticket_status(ticket_status)

    if task_status_id is not None or task_status_label is not None:
        if job.work_target_type != WorkTargetType.PROJECT_TASK:
            raise JobWorkflowError("Task status can only be used for a project task.")
        job.task_status_id, job.task_status_label = normalize_task_status_selection(
            task_status_id,
            task_status_label,
            required=True,
        )

    if entry_type is not None:
        normalized_entry_type = normalize_entry_type(entry_type)
        job.entry_type = normalized_entry_type
        if normalized_entry_type == EntryType.TIME_ENTRY:
            job.note_title = None

    if note_title is not None:
        job.note_title = normalize_note_title(note_title)
    elif job.entry_type == EntryType.TICKET_NOTE and not job.note_title:
        # Active autosave can switch modes before the title is entered. The
        # title becomes mandatory when the user ends or submits the note.
        job.note_title = None

    if append_to_resolution is not None:
        job.append_to_resolution = normalize_append_to_resolution(append_to_resolution)

    if job_date is not None:
        apply_active_job_local_work_date(job, job_date)

    return job


def apply_active_job_local_work_date(job: Job, job_date: str) -> Job:
    """Move an active job to a selected local work date while preserving local times."""

    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Job date can only be changed while a job is active.")

    safe_job_date = str(job_date or "").strip()
    if len(safe_job_date) > 10:
        raise JobWorkflowError("Job date is invalid.")
    try:
        selected_local_date = date.fromisoformat(safe_job_date)
    except ValueError as exc:
        raise JobWorkflowError("Job date is invalid.") from exc

    job.rounded_start_utc = _replace_timestamp_local_date(job.rounded_start_utc, selected_local_date)
    if job.rounded_end_utc is not None:
        selected_rounded_end_utc = _replace_timestamp_local_date(job.rounded_end_utc, selected_local_date)
        ensure_time_entry_duration_is_positive(
            rounded_start_utc=job.rounded_start_utc,
            rounded_end_utc=selected_rounded_end_utc,
        )
        job.rounded_end_utc = selected_rounded_end_utc
    job.local_work_date = selected_local_date
    return job


def apply_unset_review_client(
    job: Job,
    *,
    client_name: str | None,
    autotask_company_id: int | str | None,
) -> Job:
    """Attach a first review client before ticket identity has been selected."""

    ensure_job_is_not_locked_after_successful_submission(job)
    if job.ticket_number or job.client_name or job.autotask_company_id is not None:
        raise JobWorkflowError("Client identity is already selected for this job.")

    normalized_client_name, normalized_autotask_company_id = normalize_autotask_client_selection(
        client_name,
        autotask_company_id,
        required=True,
    )
    job.client_name = normalized_client_name
    job.autotask_company_id = normalized_autotask_company_id
    return job


def _replace_timestamp_local_date(timestamp: datetime, selected_local_date: date) -> datetime:
    """Return a UTC timestamp with the same local time on a different local date."""

    local_timestamp = to_local(timestamp)
    shifted_local_timestamp = datetime.combine(
        selected_local_date,
        local_timestamp.time().replace(second=0, microsecond=0),
        tzinfo=LOCAL_TIMEZONE,
    )
    return shifted_local_timestamp.astimezone(UTC)


def delete_active_job(database_session: Session, job: Job) -> Job:
    """Delete an active in-progress job that the user explicitly discarded."""

    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Only an active job can be deleted from the mobile work page.")

    database_session.delete(job)
    return job


def apply_manual_summary_to_job(
    database_session: Session,
    job_id: str,
    summary_text: str,
) -> Job:
    """Persist manual summary text on completion when browser text was typed."""

    job = get_job_or_raise(database_session, job_id)
    # Keep the completion path permissive because description capture should not
    # block the ability to end work if no manual text was entered.
    return _apply_summary_text(job, summary_text)


def adjust_active_job_rounded_start(database_session: Session, job_id: str, delta_minutes: int | str) -> Job:
    """Shift the active rounded start time by a constrained minute delta."""

    job = get_job_or_raise(database_session, job_id)
    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Only active jobs can have rounded start times adjusted.")

    normalized_delta = normalize_start_time_delta_minutes(delta_minutes)
    requested_rounded_start_utc = round_start_for_technician(
        job.rounded_start_utc + timedelta(minutes=normalized_delta)
    )
    if job.rounded_end_utc is not None:
        ensure_time_entry_duration_is_positive(
            rounded_start_utc=requested_rounded_start_utc,
            rounded_end_utc=job.rounded_end_utc,
        )
    job.rounded_start_utc = requested_rounded_start_utc
    job.local_work_date = local_date_for(requested_rounded_start_utc)
    return job


def set_active_job_rounded_start(
    database_session: Session,
    job_id: str,
    *,
    job_date: str,
    start_time: str,
) -> Job:
    """Set an active job's rounded start time from user-facing local fields."""

    job = get_job_or_raise(database_session, job_id)
    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Only active jobs can have rounded start times edited.")

    safe_job_date = str(job_date or "").strip()
    safe_start_time = str(start_time or "").strip()
    if not safe_job_date or not safe_start_time:
        raise JobWorkflowError("Job date and rounded start time are required.")

    try:
        requested_start_utc = parse_local_form_datetime(safe_job_date, safe_start_time)
    except ValueError as exc:
        raise JobWorkflowError("Job date or time is invalid.") from exc

    rounded_start_utc = round_start_for_technician(requested_start_utc)
    if str(local_date_for(rounded_start_utc)) != safe_job_date:
        raise JobWorkflowError("Rounded start time must stay on the selected job date.")

    if job.rounded_end_utc is not None:
        ensure_time_entry_duration_is_positive(
            rounded_start_utc=rounded_start_utc,
            rounded_end_utc=job.rounded_end_utc,
        )
    job.rounded_start_utc = rounded_start_utc
    job.local_work_date = local_date_for(rounded_start_utc)
    return job


def rounded_stop_for_active_job(job: Job, timestamp: datetime | None = None) -> datetime:
    """Return the current rounded stop without rewriting it to a location minimum."""

    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Only active jobs can have a live rounded stop time.")

    stop_timestamp = timestamp or now_utc()
    rounded_stop_timestamp = round_end_for_technician(stop_timestamp)
    return rounded_stop_timestamp


def adjust_active_job_rounded_stop(database_session: Session, job_id: str, delta_minutes: int | str) -> Job:
    """Shift the active rounded stop time by a constrained minute delta."""

    job = get_job_or_raise(database_session, job_id)
    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Only active jobs can have rounded stop times adjusted.")

    normalized_delta = normalize_stop_time_delta_minutes(delta_minutes)
    current_rounded_stop = job.rounded_end_utc or rounded_stop_for_active_job(job)
    requested_rounded_stop = round_end_for_technician(
        current_rounded_stop + timedelta(minutes=normalized_delta)
    )
    ensure_time_entry_duration_is_positive(
        rounded_start_utc=job.rounded_start_utc,
        rounded_end_utc=requested_rounded_stop,
    )
    job.rounded_end_utc = requested_rounded_stop
    return job


def set_active_job_rounded_stop(
    database_session: Session,
    job_id: str,
    *,
    job_date: str,
    stop_time: str,
) -> Job:
    """Set an active job's rounded stop override from user-facing local fields."""

    job = get_job_or_raise(database_session, job_id)
    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Only active jobs can have rounded stop times edited.")

    safe_job_date = str(job_date or "").strip()
    safe_stop_time = str(stop_time or "").strip()
    if not safe_job_date or not safe_stop_time:
        raise JobWorkflowError("Job date and rounded stop time are required.")
    if str(local_date_for(job.rounded_start_utc)) != safe_job_date:
        raise JobWorkflowError("Rounded stop time must use the active job date.")

    try:
        requested_stop_utc = parse_local_form_datetime(safe_job_date, safe_stop_time)
    except ValueError as exc:
        raise JobWorkflowError("Job date or time is invalid.") from exc

    rounded_stop_utc = round_end_for_technician(requested_stop_utc)
    if str(local_date_for(rounded_stop_utc)) != safe_job_date:
        raise JobWorkflowError("Rounded stop time must stay on the selected job date.")
    ensure_time_entry_duration_is_positive(
        rounded_start_utc=job.rounded_start_utc,
        rounded_end_utc=rounded_stop_utc,
    )
    job.rounded_end_utc = rounded_stop_utc
    return job


def end_job(
    database_session: Session,
    job_id: str,
    client_name: str | None = None,
    autotask_company_id: int | str | None = None,
) -> Job:
    """End an active job and move it to review."""

    job = get_job_or_raise(database_session, job_id)
    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Only an active job can be ended.")

    locked_autotask_client_preserved = preserve_locked_active_autotask_client(job, client_name, autotask_company_id)
    submitted_client_name = normalize_client_name(client_name)
    if submitted_client_name is not None and not locked_autotask_client_preserved:
        job.client_name, job.autotask_company_id = normalize_autotask_client_selection(
            client_name,
            autotask_company_id,
            required=True,
        )
    elif not job.client_name:
        raise JobWorkflowError("Select a client from Autotask search results.")

    end_timestamp = now_utc()
    rounded_end_timestamp = job.rounded_end_utc or rounded_stop_for_active_job(job, timestamp=end_timestamp)
    if job.entry_type == EntryType.TIME_ENTRY:
        ensure_time_entry_duration_is_positive(
            rounded_start_utc=job.rounded_start_utc,
            rounded_end_utc=rounded_end_timestamp,
        )
    job.raw_end_utc = end_timestamp
    job.rounded_end_utc = rounded_end_timestamp
    job.local_work_date = local_date_for(job.rounded_start_utc)
    job.status = JobStatus.READY_FOR_REVIEW
    return job


def update_description_text(database_session: Session, job_id: str, description_text: str) -> Job:
    """Replace the active-job summary notes from browser text input."""

    job = get_job_or_raise(database_session, job_id)
    if job.status != JobStatus.ACTIVE:
        raise JobWorkflowError("Summary notes can only be recorded during an active job.")

    safe_description_text = description_text.strip()
    if not safe_description_text:
        raise JobWorkflowError("Summary notes cannot be empty.")

    return _apply_summary_text(job, safe_description_text)


def apply_transcription_result_to_job(
    database_session: Session,
    *,
    job_id: str,
    transcription_result: TranscriptionResult,
) -> Job:
    """Persist a completed speech-to-text result on a recordable job."""

    job = get_job_or_raise(database_session, job_id)
    ensure_job_can_record_description(job)

    job.summary_notes = transcription_result.text
    job.description_text = transcription_result.text
    job.transcription_provider = transcription_result.provider
    job.transcription_status = TranscriptionStatus.SUCCEEDED
    job.transcription_error = None
    return job


def apply_transcription_result_to_active_job(
    database_session: Session,
    *,
    job_id: str,
    transcription_result: TranscriptionResult,
) -> Job:
    """Persist a completed speech-to-text result on an active or review job."""

    return apply_transcription_result_to_job(
        database_session,
        job_id=job_id,
        transcription_result=transcription_result,
    )


def mark_job_transcription_failed(
    database_session: Session,
    *,
    job_id: str,
    error_message: str,
) -> Job:
    """Persist a safe transcription failure message on a recordable job."""

    job = get_job_or_raise(database_session, job_id)
    ensure_job_can_record_description(job)

    job.transcription_status = TranscriptionStatus.FAILED
    job.transcription_error = error_message
    return job


def mark_active_job_transcription_failed(
    database_session: Session,
    *,
    job_id: str,
    error_message: str,
) -> Job:
    """Persist a safe transcription failure message on an active or review job."""

    return mark_job_transcription_failed(
        database_session,
        job_id=job_id,
        error_message=error_message,
    )


def transcribe_job_audio(
    database_session: Session,
    *,
    job_id: str,
    audio_bytes: bytes,
    filename: str,
    content_type: str,
) -> Job:
    """Transcribe uploaded audio for a recordable job without storing raw audio."""

    job = get_job_or_raise(database_session, job_id)
    ensure_job_can_record_description(job)

    try:
        transcription_result = get_transcription_provider().transcribe(
            audio_bytes=audio_bytes,
            filename=filename,
            content_type=content_type,
        )
    except TranscriptionError as exc:
        mark_job_transcription_failed(database_session, job_id=job_id, error_message=str(exc))
        raise

    return apply_transcription_result_to_job(
        database_session,
        job_id=job_id,
        transcription_result=transcription_result,
    )


def transcribe_active_job_audio(
    database_session: Session,
    *,
    job_id: str,
    audio_bytes: bytes,
    filename: str,
    content_type: str,
) -> Job:
    """Transcribe uploaded audio for an active or review job without storing raw audio."""

    return transcribe_job_audio(
        database_session,
        job_id=job_id,
        audio_bytes=audio_bytes,
        filename=filename,
        content_type=content_type,
    )


def validate_review_fields(
    form_values: dict[str, str],
    *,
    require_ticket_number: bool = False,
    require_end_time_fields: bool = True,
    require_note_title: bool = False,
    enforce_minimum_duration: bool = True,
) -> ReviewFields:
    """Validate and normalize editable review form values."""

    entry_type = normalize_entry_type(form_values.get("entry_type"))
    work_target_type = normalize_work_target_type(form_values.get("work_target_type"))
    is_project_task = work_target_type == WorkTargetType.PROJECT_TASK
    ticket_number = normalize_ticket_number(
        form_values.get("ticket_number"),
        required=require_ticket_number and not is_project_task,
    )
    if ticket_number is None and require_ticket_number and not is_project_task:
        raise JobWorkflowError("Ticket number is required.")
    ticket_title = normalize_ticket_title(form_values.get("ticket_title")) if ticket_number else None
    ticket_description = normalize_ticket_description(form_values.get("ticket_description")) if ticket_number else None

    ticket_status = normalize_ticket_status(
        form_values.get("ticket_status"),
        required=not is_project_task,
    )
    task_status_id, task_status_label = normalize_task_status_selection(
        form_values.get("task_status_id"),
        form_values.get("task_status_label"),
        required=is_project_task,
    )

    note_title = normalize_note_title(
        form_values.get("note_title"),
        required=require_note_title or (entry_type == EntryType.TICKET_NOTE and require_ticket_number),
    )
    append_to_resolution = normalize_append_to_resolution(form_values.get("append_to_resolution"))
    submitted_summary_notes = form_values.get("summary_notes", "").strip()
    if not submitted_summary_notes:
        submitted_summary_notes = form_values.get("description_text", "").strip()
    if entry_type == EntryType.TICKET_NOTE:
        work_location = normalize_work_location(form_values.get("work_location"))
        summary_notes = submitted_summary_notes
    else:
        fallback_work_location = normalize_work_location(form_values.get("work_location"))
        work_location, summary_notes = split_autotask_summary_notes(
            submitted_summary_notes,
            fallback_work_location,
        )
    if not summary_notes:
        if entry_type == EntryType.TICKET_NOTE:
            raise JobWorkflowError("Note description is required.")
        raise JobWorkflowError("Summary notes are required.")

    maximum_note_length = (
        MAX_AUTOTASK_TASK_NOTE_DESCRIPTION_LENGTH
        if is_project_task and entry_type == EntryType.TICKET_NOTE
        else 32000
    )
    if len(summary_notes) > maximum_note_length:
        if entry_type == EntryType.TICKET_NOTE:
            if is_project_task:
                raise JobWorkflowError("Project task note description must be 3,200 characters or fewer.")
            raise JobWorkflowError("Note description must be 32,000 characters or fewer.")
        raise JobWorkflowError("Summary notes must be 32,000 characters or fewer.")

    job_date = form_values.get("job_date", "") or form_values.get("start_date", "")
    start_time = form_values.get("start_time", "")
    end_time = form_values.get("end_time", "")
    client_name = normalize_client_name(form_values.get("client_name"))
    autotask_company_id = normalize_autotask_company_id(form_values.get("autotask_company_id"))
    legacy_end_date = form_values.get("end_date", "")
    if legacy_end_date and job_date and legacy_end_date != job_date:
        raise JobWorkflowError("Jobs cannot span multiple dates. Use one job date with start and end times.")
    should_require_time_fields = entry_type == EntryType.TIME_ENTRY
    if should_require_time_fields and (not job_date or not start_time):
        raise JobWorkflowError("Job date and start time fields are required.")

    rounded_start_utc = None
    local_work_date = None
    if job_date and start_time:
        try:
            rounded_start_utc = round_start_for_technician(parse_local_form_datetime(job_date, start_time))
        except ValueError as exc:
            raise JobWorkflowError("Job date or time is invalid.") from exc

        local_work_date = local_date_for(rounded_start_utc)
        if str(local_work_date) != job_date:
            raise JobWorkflowError("Rounded start time must stay on the selected job date.")

    rounded_end_utc = None
    should_parse_end_time = entry_type == EntryType.TIME_ENTRY and (require_end_time_fields or bool(end_time))
    if should_parse_end_time:
        if not end_time:
            raise JobWorkflowError("End time is required.")

        if rounded_start_utc is None:
            raise JobWorkflowError("Job date and start time fields are required.")
        try:
            rounded_end_utc = round_end_for_technician(parse_local_form_datetime(job_date, end_time))
        except ValueError as exc:
            raise JobWorkflowError("Job date or time is invalid.") from exc

        if str(local_date_for(rounded_end_utc)) != job_date:
            raise JobWorkflowError("Rounded end time must stay on the selected job date.")
        if rounded_end_utc <= rounded_start_utc:
            raise JobWorkflowError("End time must be after start time on the same job date.")
        if enforce_minimum_duration:
            ensure_time_entry_duration_meets_minimum(
                work_location=work_location,
                rounded_start_utc=rounded_start_utc,
                rounded_end_utc=rounded_end_utc,
            )
    return ReviewFields(
        ticket_number=ticket_number,
        ticket_title=ticket_title,
        ticket_description=ticket_description,
        work_target_type=work_target_type,
        ticket_status=ticket_status,
        task_status_id=task_status_id,
        task_status_label=task_status_label,
        entry_type=entry_type,
        note_title=note_title,
        append_to_resolution=append_to_resolution,
        summary_notes=summary_notes,
        work_location=work_location,
        rounded_start_utc=rounded_start_utc,
        rounded_end_utc=rounded_end_utc,
        local_work_date=local_work_date,
        client_name=client_name,
        autotask_company_id=autotask_company_id,
    )


def apply_review_fields(job: Job, review_fields: ReviewFields) -> Job:
    """Apply validated review fields to a job."""

    ensure_job_is_not_locked_after_successful_submission(job)
    if review_fields.work_target_type != job.work_target_type:
        raise JobWorkflowError("The selected Autotask work target cannot be changed from Review.")

    if job.status == JobStatus.ACTIVE and review_fields.rounded_end_utc is not None:
        raise JobWorkflowError("Active jobs cannot receive an end time while active.")

    if job.work_target_type == WorkTargetType.TICKET and review_fields.ticket_number is not None:
        ticket_number_changed = review_fields.ticket_number != job.ticket_number
        job.ticket_number = review_fields.ticket_number
        if review_fields.ticket_title is not None:
            job.ticket_title = review_fields.ticket_title
        if review_fields.ticket_description is not None:
            job.ticket_description = review_fields.ticket_description
        elif ticket_number_changed:
            job.ticket_title = None
            job.ticket_description = None
    if job.work_target_type == WorkTargetType.PROJECT_TASK:
        job.task_status_id = review_fields.task_status_id
        job.task_status_label = review_fields.task_status_label
    else:
        job.ticket_status = review_fields.ticket_status
    job.entry_type = review_fields.entry_type
    job.note_title = review_fields.note_title if review_fields.entry_type == EntryType.TICKET_NOTE else None
    job.append_to_resolution = review_fields.append_to_resolution
    job.summary_notes = review_fields.summary_notes
    job.description_text = review_fields.summary_notes
    if review_fields.entry_type == EntryType.TIME_ENTRY:
        job.work_location = review_fields.work_location
    if review_fields.rounded_start_utc is not None:
        job.rounded_start_utc = review_fields.rounded_start_utc
    if review_fields.rounded_end_utc is not None:
        job.rounded_end_utc = review_fields.rounded_end_utc
    if review_fields.local_work_date is not None:
        job.local_work_date = review_fields.local_work_date
    job.client_name = review_fields.client_name
    job.autotask_company_id = review_fields.autotask_company_id
    return job


def _apply_submitted_entry_fields(job: Job, review_fields: ReviewFields) -> Job:
    """Apply only fields that can be synced to an existing Autotask record."""

    ensure_job_is_successfully_submitted(job)
    if review_fields.entry_type != job.entry_type:
        raise JobWorkflowError("Submitted entries cannot be changed between time entry and ticket note.")
    if review_fields.work_target_type != job.work_target_type:
        raise JobWorkflowError("Submitted entries cannot change their Autotask work target.")
    if review_fields.entry_type == EntryType.TIME_ENTRY and review_fields.rounded_end_utc is None:
        raise JobWorkflowError("End time is required before editing a submitted Autotask entry.")

    if job.work_target_type == WorkTargetType.PROJECT_TASK:
        job.task_status_id = review_fields.task_status_id
        job.task_status_label = review_fields.task_status_label
    else:
        job.ticket_status = review_fields.ticket_status
    job.note_title = review_fields.note_title if review_fields.entry_type == EntryType.TICKET_NOTE else None
    job.append_to_resolution = review_fields.append_to_resolution
    job.summary_notes = review_fields.summary_notes
    job.description_text = review_fields.summary_notes
    if review_fields.entry_type == EntryType.TIME_ENTRY:
        job.work_location = review_fields.work_location
    if review_fields.rounded_start_utc is not None:
        job.rounded_start_utc = review_fields.rounded_start_utc
    if review_fields.rounded_end_utc is not None:
        job.rounded_end_utc = review_fields.rounded_end_utc
    if review_fields.local_work_date is not None:
        job.local_work_date = review_fields.local_work_date
    ensure_job_time_entry_duration_meets_minimum(job)
    return job


def ensure_complete_status_submits_last(
    database_session: Session,
    job: Job,
    *,
    ticket_status: TicketStatus | None = None,
    task_status_id: int | None = None,
) -> None:
    """Block Complete while another local entry for the same target is unsubmitted."""

    if not job_target_status_is_complete(
        job,
        ticket_status=ticket_status,
        task_status_id=task_status_id,
    ):
        return

    if job.work_target_type == WorkTargetType.PROJECT_TASK:
        normalized_task_id = normalize_positive_autotask_id(
            job.project_task_id,
            field_label="Project task",
            required=True,
        )
        blocking_job_id = database_session.scalar(
            select(Job.id)
            .where(
                Job.id != job.id,
                Job.work_target_type == WorkTargetType.PROJECT_TASK,
                Job.project_task_id == normalized_task_id,
                Job.status.in_(COMPLETE_SUBMISSION_BLOCKING_STATUSES),
                Job.autotask_external_id.is_(None),
            )
            .limit(1)
        )
        blocking_message = COMPLETE_TASK_SUBMISSION_ORDER_MESSAGE
    else:
        normalized_ticket_number = normalize_ticket_number(job.ticket_number, required=True)
        blocking_job_id = database_session.scalar(
            select(Job.id)
            .where(
                Job.id != job.id,
                Job.work_target_type == WorkTargetType.TICKET,
                func.upper(func.trim(Job.ticket_number)) == normalized_ticket_number,
                Job.status.in_(COMPLETE_SUBMISSION_BLOCKING_STATUSES),
                Job.autotask_external_id.is_(None),
            )
            .limit(1)
        )
        blocking_message = COMPLETE_SUBMISSION_ORDER_MESSAGE
    if blocking_job_id is not None:
        raise JobWorkflowError(blocking_message)


def update_submitted_job_autotask_entry(
    database_session: Session,
    job: Job,
    review_fields: ReviewFields,
    *,
    resource_id: int,
) -> Job:
    """Update the existing external Autotask record for a submitted job."""

    ensure_job_is_successfully_submitted(job)
    external_id = (job.autotask_external_id or "").strip()
    if not external_id:
        raise JobWorkflowError("This submitted job does not have an Autotask record ID to update.")

    ensure_complete_status_submits_last(
        database_session,
        job,
        ticket_status=review_fields.ticket_status,
        task_status_id=review_fields.task_status_id,
    )
    previous_values = {
        "ticket_status": job.ticket_status,
        "task_status_id": job.task_status_id,
        "task_status_label": job.task_status_label,
        "entry_type": job.entry_type,
        "note_title": job.note_title,
        "append_to_resolution": job.append_to_resolution,
        "summary_notes": job.summary_notes,
        "description_text": job.description_text,
        "work_location": job.work_location,
        "rounded_start_utc": job.rounded_start_utc,
        "rounded_end_utc": job.rounded_end_utc,
        "local_work_date": job.local_work_date,
    }
    _apply_submitted_entry_fields(job, review_fields)

    try:
        if job.entry_type == EntryType.TICKET_NOTE:
            submission_result = get_autotask_provider().update_ticket_note(
                job,
                external_id,
                resource_id=resource_id,
                previous_ticket_status=previous_values["ticket_status"],
                previous_task_status_id=previous_values["task_status_id"],
            )
        else:
            submission_result = get_autotask_provider().update_time_entry(
                job,
                external_id,
                resource_id=resource_id,
                previous_ticket_status=previous_values["ticket_status"],
                previous_task_status_id=previous_values["task_status_id"],
            )
    except AutotaskSubmissionError as exc:
        submission_result = None
        for field_name, previous_value in previous_values.items():
            setattr(job, field_name, previous_value)
        job.autotask_error = str(exc)
        job.autotask_provider = "configuration"
        database_session.add(
            SubmissionAttempt(
                job_id=job.id,
                provider="configuration",
                idempotency_key=job.idempotency_key,
                succeeded=False,
                external_id=external_id,
                safe_error=str(exc),
                request_snapshot={},
            )
        )
        return job

    database_session.add(
        SubmissionAttempt(
            job_id=job.id,
            provider=submission_result.provider,
            idempotency_key=job.idempotency_key,
            succeeded=submission_result.succeeded,
            external_id=submission_result.external_id,
            safe_error=submission_result.safe_error,
            request_snapshot=submission_result.request_snapshot,
        )
    )
    job.autotask_provider = submission_result.provider
    if submission_result.succeeded:
        job.status = JobStatus.SUBMITTED
        job.autotask_external_id = submission_result.external_id or external_id
        job.autotask_error = None
        clear_ai_cleanup_revert_state(job)
    else:
        for field_name, previous_value in previous_values.items():
            setattr(job, field_name, previous_value)
        job.autotask_error = submission_result.safe_error

    return job


def delete_submitted_job_autotask_entry(database_session: Session, job: Job, *, resource_id: int) -> Job:
    """Delete a submitted job's external Autotask record and return it to review."""

    ensure_job_is_successfully_submitted(job)
    external_id = (job.autotask_external_id or "").strip()
    if not external_id:
        raise JobWorkflowError("This submitted job does not have an Autotask record ID to delete.")
    if job.entry_type == EntryType.TICKET_NOTE:
        raise JobWorkflowError(
            "Autotask does not support deleting submitted ticket notes through its REST API."
        )

    try:
        submission_result = get_autotask_provider().delete_time_entry(job, external_id, resource_id=resource_id)
    except AutotaskSubmissionError as exc:
        job.autotask_error = str(exc)
        job.autotask_provider = "configuration"
        database_session.add(
            SubmissionAttempt(
                job_id=job.id,
                provider="configuration",
                idempotency_key=job.idempotency_key,
                succeeded=False,
                external_id=external_id,
                safe_error=str(exc),
                request_snapshot={},
            )
        )
        return job

    database_session.add(
        SubmissionAttempt(
            job_id=job.id,
            provider=submission_result.provider,
            idempotency_key=job.idempotency_key,
            succeeded=submission_result.succeeded,
            external_id=external_id,
            safe_error=submission_result.safe_error,
            request_snapshot=submission_result.request_snapshot,
        )
    )
    job.autotask_provider = submission_result.provider
    if submission_result.succeeded:
        job.status = JobStatus.READY_FOR_REVIEW
        job.autotask_external_id = None
        job.autotask_submitted_at_utc = None
        job.autotask_error = None
    else:
        job.autotask_error = submission_result.safe_error

    return job


def apply_selected_ticket_from_lookup(
    job: Job,
    ticket_number: str,
    ticket_title: str | None,
    ticket_description: str | None,
    ticket_status: TicketStatus | str | None = None,
) -> Job:
    """Store a ticket selected from the server-side Autotask open-ticket lookup."""

    ensure_job_is_not_locked_after_successful_submission(job)

    normalized_ticket_number = normalize_ticket_number(ticket_number, required=True)
    normalized_ticket_title = normalize_ticket_title(ticket_title)
    normalized_ticket_description = normalize_ticket_description(ticket_description)
    job.work_target_type = WorkTargetType.TICKET
    job.ticket_number = normalized_ticket_number
    job.ticket_title = normalized_ticket_title
    job.ticket_description = normalized_ticket_description
    job.project_task_id = None
    job.project_task_number = None
    job.project_task_title = None
    job.project_task_description = None
    job.project_id = None
    job.project_number = None
    job.project_name = None
    job.task_status_id = None
    job.task_status_label = None
    if ticket_status is not None:
        job.ticket_status = normalize_ticket_status(ticket_status)
    return job


def apply_selected_project_task_from_lookup(
    job: Job,
    *,
    project_task_id: int,
    project_task_number: str | None,
    project_task_title: str,
    project_task_description: str | None,
    project_id: int,
    project_number: str | None,
    project_name: str,
    task_status_id: int,
    task_status_label: str,
) -> Job:
    """Store a project task selected from a server-verified Autotask lookup."""

    ensure_job_is_not_locked_after_successful_submission(job)
    normalized_task_id = normalize_positive_autotask_id(
        project_task_id,
        field_label="Project task",
        required=True,
    )
    normalized_project_id = normalize_positive_autotask_id(
        project_id,
        field_label="Project",
        required=True,
    )
    normalized_task_status_id, normalized_task_status_label = normalize_task_status_selection(
        task_status_id,
        task_status_label,
        required=True,
    )

    job.work_target_type = WorkTargetType.PROJECT_TASK
    job.ticket_number = None
    job.ticket_title = None
    job.ticket_description = None
    job.ticket_status = None
    job.project_task_id = normalized_task_id
    job.project_task_number = _normalize_optional_text(
        project_task_number,
        max_length=MAX_PROJECT_TASK_NUMBER_LENGTH,
    )
    job.project_task_title = _normalize_optional_text(
        project_task_title,
        max_length=MAX_PROJECT_TASK_TITLE_LENGTH,
    )
    job.project_task_description = _normalize_optional_text(
        project_task_description,
        max_length=MAX_PROJECT_TASK_DESCRIPTION_LENGTH,
    )
    job.project_id = normalized_project_id
    job.project_number = _normalize_optional_text(
        project_number,
        max_length=MAX_PROJECT_NUMBER_LENGTH,
    )
    job.project_name = _normalize_optional_text(project_name, max_length=MAX_PROJECT_NAME_LENGTH)
    job.task_status_id = normalized_task_status_id
    job.task_status_label = normalized_task_status_label
    return job


def purge_job(database_session: Session, job: Job) -> Job:
    """Delete a local unsubmitted job and related submission attempts from storage."""

    ensure_job_is_not_locked_after_successful_submission(job)

    # Remove dependent submission attempts explicitly so deletion works even when the
    # database does not enforce cascading deletes (for example in sqlite tests).
    database_session.query(SubmissionAttempt).filter_by(job_id=job.id).delete(synchronize_session=False)

    # Keep audit history intact by leaving audit event rows in place; they remain
    # with a NULLed job_id so security and troubleshooting context is preserved.
    database_session.delete(job)
    return job


def purge_submitted_job_after_failed_autotask_delete(database_session: Session, job: Job) -> Job:
    """Delete a submitted local job only after its Autotask delete path failed."""

    ensure_job_is_successfully_submitted(job)
    if not (job.autotask_external_id or "").strip():
        raise JobWorkflowError("This submitted job no longer has an Autotask record ID.")
    if not (job.autotask_error or "").strip():
        raise JobWorkflowError("Delete From Autotask must fail before this local purge is available.")

    # This is intentionally separate from purge_job because submitted jobs are
    # normally protected. It is a last-resort local cleanup after the remote
    # delete failed and the user explicitly confirms the local-only removal.
    database_session.query(SubmissionAttempt).filter_by(job_id=job.id).delete(synchronize_session=False)
    database_session.delete(job)
    return job


def reset_ticket_data(database_session: Session) -> dict[str, int]:
    """Clear persisted ticket and Autotask submission-state fields for a fresh debug state."""

    jobs_reset = (
        database_session.execute(
            sqlalchemy_update(Job).values(
                work_target_type=WorkTargetType.TICKET,
                ticket_number=None,
                ticket_title=None,
                ticket_description=None,
                project_task_id=None,
                project_task_number=None,
                project_task_title=None,
                project_task_description=None,
                project_id=None,
                project_number=None,
                project_name=None,
                task_status_id=None,
                task_status_label=None,
                autotask_company_id=None,
                ticket_status=None,
                entry_type=EntryType.TIME_ENTRY,
                note_title=None,
                append_to_resolution=True,
                autotask_provider=None,
                autotask_external_id=None,
                autotask_submitted_at_utc=None,
                autotask_error=None,
            )
        ).rowcount
        or 0
    )
    attempts_removed = database_session.query(SubmissionAttempt).delete(synchronize_session=False)

    return {
        "jobs_reset": int(jobs_reset),
        "submission_attempts_removed": int(attempts_removed),
    }


def submit_job_to_autotask(
    database_session: Session,
    job: Job,
    *,
    resource_id: int,
    default_service_desk_role_id: int | None = None,
) -> Job:
    """Submit a locally completed job to the configured Autotask provider."""

    if job.status == JobStatus.ACTIVE:
        raise JobWorkflowError("Active jobs cannot be submitted.")
    ensure_job_is_not_locked_after_successful_submission(job)
    ensure_job_ready_for_autotask_submission(job)
    ensure_complete_status_submits_last(database_session, job)

    try:
        submission_result = get_autotask_provider().submit_job(
            job,
            resource_id=resource_id,
            default_service_desk_role_id=default_service_desk_role_id,
        )
    except AutotaskSubmissionError as exc:
        submission_result = None
        job.status = JobStatus.SUBMISSION_FAILED
        job.autotask_error = str(exc)
        job.autotask_provider = "configuration"
        database_session.add(
            SubmissionAttempt(
                job_id=job.id,
                provider="configuration",
                idempotency_key=job.idempotency_key,
                succeeded=False,
                safe_error=str(exc),
                request_snapshot={},
            )
        )
        return job

    database_session.add(
        SubmissionAttempt(
            job_id=job.id,
            provider=submission_result.provider,
            idempotency_key=job.idempotency_key,
            succeeded=submission_result.succeeded,
            external_id=submission_result.external_id,
            safe_error=submission_result.safe_error,
            request_snapshot=submission_result.request_snapshot,
        )
    )

    job.autotask_provider = submission_result.provider
    if submission_result.succeeded:
        job.status = JobStatus.SUBMITTED
        job.autotask_external_id = submission_result.external_id
        job.autotask_submitted_at_utc = datetime.now(UTC)
        job.autotask_error = None
        clear_ai_cleanup_revert_state(job)
    else:
        job.status = JobStatus.SUBMISSION_FAILED
        job.autotask_error = submission_result.safe_error

    return job
