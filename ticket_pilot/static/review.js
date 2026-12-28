const TIME_STEP_MINUTES = 15;
const REVIEW_AUTOSAVE_DELAY_MS = 650;
const COMPANY_SEARCH_DELAY_MS = 400;
const MIN_COMPANY_SEARCH_CHARACTERS = 3;
const RECORDING_CHUNK_INTERVAL_MS = 2500;
const MAX_SOCKET_BUFFERED_BYTES = 2 * 1024 * 1024;
const SUMMARY_WORK_LOCATION_PREFIX_PATTERN = /^\s*(on[\s-]?site|remote)\b(?:\s*[.:\-]\s*|\s+|$)([\s\S]*)$/i;
const SUMMARY_WORK_LOCATION_DISPLAY_PREFIX_PATTERN = /^\s*(on[\s-]?site|remote)\s*[.:\-]\s*([\s\S]*)$/i;
const csrfToken = document.querySelector('meta[name="csrf-token"]')?.getAttribute("content") || "";
const RECORD_AUDIO_LABEL = "Record";
const STOP_RECORDING_LABEL = "Stop recording";
const RECORDING_STATUS_RECORDING = "Recording audio...";
const RECORDING_STATUS_SENDING = "Sending data to server...";
const RECORDING_STATUS_CONVERTING = "Converting audio to text...";
const RECORDING_STATUS_COMPLETE = "Conversion complete.";
const WEEKDAY_NAMES = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"];
const reviewAutosaveForm = document.querySelector("[data-review-autosave-form]");
const reviewAutosaveStatus = document.querySelector("[data-review-autosave-status]");
const reviewDateDisplay = document.querySelector("[data-review-date-display]");
const aiCleanupButtons = document.querySelectorAll("[data-ai-cleanup-button]");
const reviewRecordButtons = document.querySelectorAll("[data-review-record-button]");
const reviewCompanyInputs = document.querySelectorAll("[data-review-company-input]");
const confirmationForms = document.querySelectorAll("[data-confirm-message]");
const reviewTaskForms = document.querySelectorAll("[data-review-task-form]");
const submittedDeleteFallbackDialog = document.querySelector("[data-submitted-delete-fallback-dialog]");
const reviewListPreferencesForm = document.querySelector("[data-review-list-preferences]");
const reviewPageLoadingOverlay = document.querySelector("[data-review-page-loading]");
const reviewPageLoadingMessage = document.querySelector("[data-review-page-loading-message]");
const reviewEntryTypeInputs = document.querySelectorAll("[data-review-entry-type-input]");
const reviewNoteTitleInput = document.querySelector("[data-review-note-title-input]");
const reviewAppendResolutionInput = document.querySelector("[data-review-append-resolution-input]");
const reviewTaskStatusInput = document.querySelector("[data-review-task-status-input]");

let reviewAutosaveTimer = null;
let lastReviewAutosaveSnapshot = "";
let reviewAutosaveRequestInFlight = false;
let reviewAudioRecorder = null;
let reviewAudioStream = null;
let reviewAudioSocket = null;
let reviewAudioStreamFinalResolve = null;
let reviewAudioStreamFinalReject = null;
let reviewRecordingJobId = "";
let reviewAudioCompletionInProgress = false;
let reviewUploadingRecording = false;
let reviewHasRecordedAudio = false;
let reviewAudioStreamReady = false;
let reviewAudioStreamFailed = false;
let reviewStartingRecording = false;
let reviewAudioStopRequested = false;
const reviewCompanySearchTimers = new Map();

function padTwo(value) {
  return String(value).padStart(2, "0");
}

function parseTimeToMinutes(timeValue) {
  const normalizedTimeValue = String(timeValue || "").trim().toLowerCase().replace(/\s+/g, " ");
  const twelveHourMatch = normalizedTimeValue.match(/^(\d{1,2}):(\d{2})\s*([ap])\.?m\.?$/);
  if (twelveHourMatch) {
    const hour = Number(twelveHourMatch[1]);
    const minute = Number(twelveHourMatch[2]);
    const period = twelveHourMatch[3];
    if (hour < 1 || hour > 12 || minute < 0 || minute > 59) {
      return null;
    }

    const hour24 = period === "a"
      ? (hour === 12 ? 0 : hour)
      : (hour === 12 ? 12 : hour + 12);
    return hour24 * 60 + minute;
  }

  const twentyFourHourMatch = normalizedTimeValue.match(/^(\d{1,2}):(\d{2})$/);
  if (!twentyFourHourMatch) {
    return null;
  }

  const hour = Number(twentyFourHourMatch[1]);
  const minute = Number(twentyFourHourMatch[2]);
  if (hour < 0 || hour > 23 || minute < 0 || minute > 59) {
    return null;
  }

  return hour * 60 + minute;
}

function formatMinutesAsTwelveHourTime(totalMinutes) {
  const normalizedTotalMinutes = ((totalMinutes % (60 * 24)) + (60 * 24)) % (60 * 24);
  const hour24 = Math.floor(normalizedTotalMinutes / 60);
  const minute = normalizedTotalMinutes % 60;
  const hour12 = hour24 % 12 || 12;
  const period = hour24 < 12 ? "am" : "pm";
  return `${hour12}:${padTwo(minute)} ${period}`;
}

function formatDurationMinutes(totalMinutes) {
  if (!Number.isFinite(totalMinutes) || totalMinutes <= 0) {
    return "";
  }

  if (totalMinutes < 60) {
    return `${totalMinutes} ${totalMinutes === 1 ? "Minute" : "Minutes"}`;
  }

  const wholeHours = Math.floor(totalMinutes / 60);
  const remainingMinutes = totalMinutes % 60;
  if (remainingMinutes === 0) {
    return `${wholeHours} ${wholeHours === 1 ? "Hour" : "Hours"}`;
  }

  return `${(totalMinutes / 60).toFixed(2).replace(/0+$/, "").replace(/\.$/, "")} Hours`;
}

function updateReviewDurationDisplay(durationLabel = "") {
  window.refreshHourTotals?.();
  const durationDisplay = document.querySelector("[data-duration-display]");
  if (!durationDisplay) {
    return;
  }

  if (durationLabel) {
    durationDisplay.textContent = durationLabel;
    return;
  }

  const startTimeInput = document.querySelector('input[name="start_time"]');
  const endTimeInput = document.querySelector('input[name="end_time"]');
  const startMinutes = startTimeInput ? parseTimeToMinutes(startTimeInput.value) : null;
  const endMinutes = endTimeInput ? parseTimeToMinutes(endTimeInput.value) : null;
  if (startMinutes === null || endMinutes === null || endMinutes <= startMinutes) {
    durationDisplay.textContent = "";
    return;
  }

  durationDisplay.textContent = formatDurationMinutes(endMinutes - startMinutes);
}

function normalizedDateValue(dateValue) {
  const normalizedDate = String(dateValue || "").trim();
  const dateMatch = normalizedDate.match(/^(\d{4})-(\d{2})-(\d{2})$/);
  if (!dateMatch) {
    return null;
  }

  const year = Number(dateMatch[1]);
  const monthIndex = Number(dateMatch[2]) - 1;
  const day = Number(dateMatch[3]);
  const localDate = new Date(year, monthIndex, day);
  if (
    localDate.getFullYear() !== year
    || localDate.getMonth() !== monthIndex
    || localDate.getDate() !== day
  ) {
    return null;
  }

  return {normalizedDate, localDate};
}

function weekdayNameForDateValue(dateValue) {
  const dateInfo = normalizedDateValue(dateValue);
  if (!dateInfo) {
    return "";
  }

  return WEEKDAY_NAMES[dateInfo.localDate.getDay()] || "";
}

function currentDetroitDateValue() {
  const dateParts = new Intl.DateTimeFormat("en-US", {
    day: "2-digit",
    month: "2-digit",
    timeZone: "America/Detroit",
    year: "numeric",
  }).formatToParts(new Date());
  const partValues = Object.fromEntries(dateParts.map((part) => [part.type, part.value]));
  if (!partValues.year || !partValues.month || !partValues.day) {
    return "";
  }

  return `${partValues.year}-${partValues.month}-${partValues.day}`;
}

function dateValueOffset(dateValue, dayOffset) {
  const dateInfo = normalizedDateValue(dateValue);
  if (!dateInfo) {
    return "";
  }

  const adjustedDate = new Date(dateInfo.localDate);
  adjustedDate.setDate(adjustedDate.getDate() + dayOffset);
  const year = String(adjustedDate.getFullYear()).padStart(4, "0");
  const month = String(adjustedDate.getMonth() + 1).padStart(2, "0");
  const day = String(adjustedDate.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

function jobDateLabelForDateValue(dateValue, currentDateValue = currentDetroitDateValue()) {
  const dateInfo = normalizedDateValue(dateValue);
  if (!dateInfo) {
    return "";
  }

  if (dateInfo.normalizedDate === currentDateValue) {
    return "Today";
  }
  if (dateInfo.normalizedDate === dateValueOffset(currentDateValue, -1)) {
    return "Yesterday";
  }
  if (dateInfo.normalizedDate === dateValueOffset(currentDateValue, 1)) {
    return "Tomorrow";
  }

  return "";
}

function formatJobDateForDisplay(dateInfo) {
  if (!dateInfo) {
    return "";
  }

  const month = String(dateInfo.localDate.getMonth() + 1).padStart(2, "0");
  const day = String(dateInfo.localDate.getDate()).padStart(2, "0");
  const year = String(dateInfo.localDate.getFullYear()).padStart(4, "0");
  return `${month}/${day}/${year}`;
}

function jobDateDisplayTextForDateValue(dateValue, currentDateValue = currentDetroitDateValue()) {
  const dateInfo = normalizedDateValue(dateValue);
  if (!dateInfo) {
    return "";
  }

  const dateLabel = jobDateLabelForDateValue(dateValue, currentDateValue);
  const displayDate = formatJobDateForDisplay(dateInfo);
  return dateLabel ? `${displayDate}  (${dateLabel})` : displayDate;
}

function updateReviewDateWeekday(dateValue) {
  if (!reviewDateDisplay) {
    return;
  }

  reviewDateDisplay.textContent = jobDateDisplayTextForDateValue(dateValue);
}

function syncReviewStatusStack(statusElement) {
  if (!statusElement || typeof statusElement.closest !== "function") {
    return;
  }

  const statusStack = statusElement.closest(".review-status-stack");
  if (!statusStack || !statusStack.classList) {
    return;
  }

  const hasStatusText = Boolean(String(statusElement.textContent || "").trim());
  const hasServerError = Boolean(
    statusStack.querySelector && statusStack.querySelector(".error-text"),
  );
  statusStack.classList.toggle("has-status-message", hasStatusText || hasServerError);
}

function adjustTimeField(timeFieldName, deltaMinutes) {
  const timeInput = document.querySelector(`input[name="${timeFieldName}"]`);
  if (!timeInput || timeInput.disabled) {
    return;
  }

  const currentTotalMinutes = parseTimeToMinutes(timeInput.value);
  if (currentTotalMinutes === null) {
    return;
  }

  const totalMinutes = currentTotalMinutes + deltaMinutes;
  timeInput.value = formatMinutesAsTwelveHourTime(totalMinutes);
  updateReviewDurationDisplay();
}

function setReviewAutosaveStatus(message, isError = false) {
  if (!reviewAutosaveStatus) {
    return;
  }

  reviewAutosaveStatus.textContent = message;
  reviewAutosaveStatus.classList.toggle("error-text", isError);
  syncReviewStatusStack(reviewAutosaveStatus);
}

function shouldSuppressReviewAutosaveError(errorMessage) {
  const summaryTextarea = findReviewSummaryTextarea();
  const isEmptySummary = !summaryTextarea || !summaryTextarea.value.trim();
  return isEmptySummary && (
    errorMessage === "Summary notes are required."
    || errorMessage === "Note description is required."
  );
}

function showReviewPageLoading(message) {
  if (!reviewPageLoadingOverlay) {
    return;
  }

  if (reviewPageLoadingMessage) {
    reviewPageLoadingMessage.textContent = message || "Loading...";
  }
  reviewPageLoadingOverlay.classList.remove("is-hidden");
}

function setInlineLoadingStatus(statusElement, message, {isError = false} = {}) {
  if (!statusElement) {
    return;
  }

  statusElement.classList.toggle("error-text", isError);
  statusElement.classList.remove("is-loading");
  statusElement.textContent = message;
  syncReviewStatusStack(statusElement);
}

function setAiCleanupStatus(button, message, isError = false, isLoading = false) {
  const statusElement = document.querySelector("[data-ai-cleanup-status]");
  setInlineLoadingStatus(statusElement, message, {isError, isLoading});
}

function setAiCleanupButtonLoading(button, isLoading) {
  if (!button) {
    return;
  }

  button.disabled = isLoading;
  button.classList.toggle("is-loading", isLoading);
  button.setAttribute("aria-busy", isLoading ? "true" : "false");
}

function setAiCleanupButtonMode(button, mode) {
  if (!button) {
    return;
  }

  const normalizedMode = mode === "revert" ? "revert" : "cleanup";
  const labelElement = typeof button.querySelector === "function"
    ? button.querySelector("[data-ai-cleanup-label]") || button.querySelector("span")
    : null;
  button.dataset.cleanupMode = normalizedMode;
  if (labelElement) {
    labelElement.textContent = normalizedMode === "revert" ? "Revert cleanup" : "AI Cleanup";
  }
}

function toSafeMapString(value) {
  return String(value || "");
}

function getReviewCompanyPickerElements(companyInput) {
  const parentForm = companyInput ? companyInput.closest("form") : null;
  const pickerCard = companyInput ? companyInput.closest(".review-client-name-card") : null;
  return {
    companyIdInput: parentForm ? parentForm.querySelector("[data-review-company-id-input]") : null,
    resultsElement: pickerCard ? pickerCard.querySelector("[data-company-results]") : null,
    statusElement: pickerCard ? pickerCard.querySelector("[data-company-status]") : null,
  };
}

function clearReviewCompanyResults(companyInput) {
  const {resultsElement} = getReviewCompanyPickerElements(companyInput);
  if (resultsElement) {
    resultsElement.replaceChildren();
  }
}

function setReviewCompanyStatus(companyInput, message, isError = false) {
  const {statusElement} = getReviewCompanyPickerElements(companyInput);
  if (!statusElement) {
    return;
  }

  statusElement.textContent = message;
  statusElement.classList.toggle("error-text", isError);
}

async function searchAutotaskCompanies(queryText) {
  const response = await fetch(`/autotask/companies?query=${encodeURIComponent(queryText)}`, {
    headers: {Accept: "application/json"},
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.detail || "Autotask company search failed.");
  }

  return Array.isArray(payload.companies) ? payload.companies : [];
}

async function saveReviewClientSelection(companyInput, clientName, autotaskCompanyId) {
  const saveUrl = companyInput.dataset.reviewClientSaveUrl || "";
  if (!saveUrl) {
    throw new Error("Review client save endpoint is not configured.");
  }

  const response = await fetch(saveUrl, {
    method: "POST",
    headers: {
      "Accept": "application/json",
      "Content-Type": "application/json",
      "X-CSRF-Token": csrfToken,
    },
    body: JSON.stringify({
      client_name: clientName,
      autotask_company_id: autotaskCompanyId,
    }),
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.detail || "Client selection could not be saved.");
  }

  return payload;
}

function renderReviewCompanyResults(companyInput, companies) {
  const {companyIdInput, resultsElement} = getReviewCompanyPickerElements(companyInput);
  if (!companyIdInput || !resultsElement) {
    return;
  }

  resultsElement.replaceChildren();
  for (const companyOption of companies) {
    const optionButton = document.createElement("button");
    optionButton.type = "button";
    optionButton.className = "company-option-button";
    optionButton.textContent = companyOption.company_name || "Unnamed company";
    optionButton.addEventListener("click", async () => {
      const selectedClientName = companyOption.company_name || "";
      const selectedCompanyId = companyOption.company_id || "";
      companyInput.value = selectedClientName;
      companyIdInput.value = selectedCompanyId;
      resultsElement.replaceChildren();
      setReviewCompanyStatus(companyInput, "Saving client...");
      optionButton.disabled = true;
      try {
        const savedClient = await saveReviewClientSelection(companyInput, selectedClientName, selectedCompanyId);
        companyInput.readOnly = true;
        companyInput.setAttribute("aria-readonly", "true");
        companyInput.classList.add("is-locked-client-input");
        setReviewCompanyStatus(companyInput, "Client saved.");
        document.dispatchEvent(new CustomEvent("reviewClientSelected", {detail: savedClient}));
      } catch (error) {
        optionButton.disabled = false;
        setReviewCompanyStatus(companyInput, error.message || "Client selection could not be saved.", true);
      }
    });
    resultsElement.append(optionButton);
  }
}

function queueReviewCompanySearch(companyInput) {
  const queryText = toSafeMapString(companyInput.value).trim();
  const {companyIdInput} = getReviewCompanyPickerElements(companyInput);
  if (companyIdInput) {
    companyIdInput.value = "";
  }

  clearTimeout(reviewCompanySearchTimers.get(companyInput));
  clearReviewCompanyResults(companyInput);

  if (queryText.length < MIN_COMPANY_SEARCH_CHARACTERS) {
    setReviewCompanyStatus(companyInput, "");
    return;
  }

  reviewCompanySearchTimers.set(
    companyInput,
    setTimeout(async () => {
      try {
        setReviewCompanyStatus(companyInput, "Searching Autotask...");
        const companies = await searchAutotaskCompanies(queryText);
        if (companies.length === 0) {
          setReviewCompanyStatus(companyInput, "No matching Autotask companies found.");
          return;
        }

        setReviewCompanyStatus(companyInput, "");
        renderReviewCompanyResults(companyInput, companies);
      } catch (error) {
        setReviewCompanyStatus(companyInput, error.message || "Autotask company search failed.", true);
      }
    }, COMPANY_SEARCH_DELAY_MS),
  );
}

function findReviewRecordingStatus(jobId) {
  if (!jobId) {
    return null;
  }

  return document.querySelector(`[data-review-recording-status][data-job-id="${toSafeMapString(jobId)}"]`);
}

function findReviewRecordingControls(jobId) {
  const safeJobId = toSafeMapString(jobId);
  return {
    recordButton: document.querySelector(`[data-review-record-button][data-job-id="${safeJobId}"]`),
    recordButtonLabel: document.querySelector(`[data-review-record-button][data-job-id="${safeJobId}"] [data-record-audio-label]`),
    statusElement: findReviewRecordingStatus(safeJobId),
  };
}

function findReviewSummaryTextarea() {
  return document.querySelector('textarea[name="summary_notes"]');
}

function focusReviewSummaryForContinuedWork() {
  const summaryTextarea = findReviewSummaryTextarea();
  if (!summaryTextarea || summaryTextarea.disabled || summaryTextarea.readOnly) {
    return false;
  }

  summaryTextarea.focus();
  if (typeof summaryTextarea.setSelectionRange === "function") {
    const cursorPosition = toSafeMapString(summaryTextarea.value).length;
    summaryTextarea.setSelectionRange(cursorPosition, cursorPosition);
  }
  return true;
}

function reviewSummaryFocusUrl() {
  const focusUrl = new URL(window.location.href);
  focusUrl.searchParams.set("focus_target", "summary");
  return `${focusUrl.pathname}${focusUrl.search}`;
}

function applyRequestedReviewFocus() {
  try {
    const currentUrl = new URL(window.location.href);
    if (currentUrl.searchParams.get("focus_target") !== "summary") {
      return;
    }
    currentUrl.searchParams.delete("focus_target");
    if (window.history && typeof window.history.replaceState === "function") {
      window.history.replaceState({}, "", `${currentUrl.pathname}${currentUrl.search}${currentUrl.hash}`);
    }
    window.setTimeout(focusReviewSummaryForContinuedWork, 0);
  } catch (_error) {
    // Focus progression is a convenience and must never block Review.
  }
}

function setReviewRecordingStatus(jobId, message, isError = false) {
  const statusElement = findReviewRecordingStatus(jobId);
  setInlineLoadingStatus(statusElement, message, {isError});
}

function setReviewRecordingProgressStatus(activeJobId, activeMessage) {
  const safeActiveJobId = toSafeMapString(activeJobId);
  if (reviewAudioStopRequested && reviewRecordingJobId === safeActiveJobId) {
    setReviewRecordingStatus(
      safeActiveJobId,
      reviewAudioCompletionInProgress ? RECORDING_STATUS_CONVERTING : RECORDING_STATUS_SENDING,
    );
    return;
  }

  setReviewRecordingStatus(safeActiveJobId, activeMessage);
}

function setReviewRecordingUi({jobId, isRecording = false, isProcessing = false}) {
  const controls = findReviewRecordingControls(jobId);
  if (!controls.recordButton) {
    return;
  }

  controls.recordButton.disabled = isProcessing;
  controls.recordButton.classList.toggle("is-loading", isProcessing);
  controls.recordButton.setAttribute("aria-busy", isProcessing ? "true" : "false");
  controls.recordButton.setAttribute("aria-pressed", isRecording ? "true" : "false");
  if (controls.recordButtonLabel) {
    controls.recordButtonLabel.textContent = isRecording ? STOP_RECORDING_LABEL : RECORD_AUDIO_LABEL;
    controls.recordButtonLabel.dataset.state = isRecording ? "stop" : "record";
    controls.recordButton.setAttribute("aria-label", isRecording ? STOP_RECORDING_LABEL : RECORD_AUDIO_LABEL);
  }

  if (isProcessing) {
    controls.recordButton.classList.remove("is-recording");
    return;
  }

  controls.recordButton.classList.toggle("is-recording", isRecording);
}

function stopReviewAudioStreamTracks() {
  if (!reviewAudioStream) {
    return;
  }

  for (const track of reviewAudioStream.getTracks()) {
    track.stop();
  }
}

function clearReviewRecordingState() {
  reviewUploadingRecording = false;
  reviewStartingRecording = false;
  if (reviewAudioStream) {
    stopReviewAudioStreamTracks();
  }

  reviewAudioStream = null;
  reviewAudioRecorder = null;
  if (reviewAudioSocket && reviewAudioSocket.readyState === WebSocket.OPEN) {
    reviewAudioSocket.close(1000, "Recording finished.");
  }
  reviewAudioSocket = null;
  reviewAudioStreamFinalResolve = null;
  reviewAudioStreamFinalReject = null;
  reviewAudioStreamReady = false;
  reviewAudioStreamFailed = false;
  reviewHasRecordedAudio = false;
  reviewAudioStopRequested = false;
  const jobId = reviewRecordingJobId;
  reviewRecordingJobId = "";
  reviewAudioCompletionInProgress = false;
  if (jobId) {
    setReviewRecordingUi({jobId, isRecording: false, isProcessing: false});
  }
}

function reviewWebsocketUrlForAudioStream(activeJobId) {
  const websocketProtocol = window.location.protocol === "https:" ? "wss:" : "ws:";
  return `${websocketProtocol}//${window.location.host}/jobs/${encodeURIComponent(activeJobId)}/description/audio/stream`;
}

function preferredReviewRecorderMimeType() {
  if (!window.MediaRecorder || typeof MediaRecorder.isTypeSupported !== "function") {
    return "";
  }

  const supportedTypes = [
    "audio/webm;codecs=opus",
    "audio/webm",
    "video/webm;codecs=opus",
    "audio/ogg;codecs=opus",
  ];
  return supportedTypes.find((mimeType) => MediaRecorder.isTypeSupported(mimeType)) || "";
}

function reviewSummaryPrefix() {
  if (isReviewTicketNoteMode()) {
    return "";
  }

  const checkedWorkLocationInput = document.querySelector('input[name="work_location"]:checked');
  const fallbackWorkLocationInput = document.querySelector('input[name="work_location"]');
  const workLocationValue = checkedWorkLocationInput
    ? checkedWorkLocationInput.value
    : (fallbackWorkLocationInput ? fallbackWorkLocationInput.value : "remote");
  return workLocationValue === "on_site" ? "On-Site." : "Remote.";
}

function applyReviewSummaryPrefix(summaryText) {
  const safeSummaryText = String(summaryText || "").trim();
  if (!safeSummaryText) {
    return safeSummaryText;
  }
  if (isReviewTicketNoteMode()) {
    return safeSummaryText;
  }

  const prefixMatch = safeSummaryText.match(SUMMARY_WORK_LOCATION_PREFIX_PATTERN);
  if (prefixMatch) {
    const summaryBody = String(prefixMatch[2] || "").trim();
    return summaryBody ? `${reviewSummaryPrefix()} ${summaryBody}` : reviewSummaryPrefix();
  }

  return `${reviewSummaryPrefix()} ${safeSummaryText}`;
}

function replaceReviewSummaryPrefix(summaryText) {
  const safeSummaryText = String(summaryText || "").trim();
  if (!safeSummaryText) {
    return safeSummaryText;
  }
  if (isReviewTicketNoteMode()) {
    const prefixMatch = safeSummaryText.match(SUMMARY_WORK_LOCATION_PREFIX_PATTERN);
    return prefixMatch ? String(prefixMatch[2] || "").trim() : safeSummaryText;
  }

  const prefixMatch = safeSummaryText.match(SUMMARY_WORK_LOCATION_PREFIX_PATTERN);
  const summaryBody = prefixMatch ? String(prefixMatch[2] || "").trim() : safeSummaryText;
  return summaryBody ? `${reviewSummaryPrefix()} ${summaryBody}` : reviewSummaryPrefix();
}

function stripReviewSummaryDisplayPrefix(summaryText) {
  const safeSummaryText = String(summaryText || "").trim();
  if (!safeSummaryText) {
    return safeSummaryText;
  }

  const prefixMatch = safeSummaryText.match(SUMMARY_WORK_LOCATION_DISPLAY_PREFIX_PATTERN);
  return prefixMatch ? String(prefixMatch[2] || "").trim() : safeSummaryText;
}

function syncReviewSummaryForEntryMode() {
  const summaryTextarea = findReviewSummaryTextarea();
  if (!summaryTextarea) {
    return;
  }

  summaryTextarea.value = isReviewTicketNoteMode()
    ? stripReviewSummaryDisplayPrefix(summaryTextarea.value)
    : replaceReviewSummaryPrefix(summaryTextarea.value);
}

function syncReviewSummaryPrefixFromWorkLocation() {
  if (isReviewTicketNoteMode()) {
    return;
  }

  const summaryTextarea = findReviewSummaryTextarea();
  if (!summaryTextarea) {
    return;
  }

  summaryTextarea.value = replaceReviewSummaryPrefix(summaryTextarea.value);
  queueReviewAutosave(true);
}

function selectedReviewEntryType() {
  const checkedEntryTypeInput = document.querySelector('[data-review-entry-type-input]:checked');
  if (checkedEntryTypeInput) {
    return checkedEntryTypeInput.value;
  }

  const hiddenEntryTypeInput = document.querySelector('input[type="hidden"][name="entry_type"]');
  return hiddenEntryTypeInput ? hiddenEntryTypeInput.value : "time_entry";
}

function isReviewTicketNoteMode() {
  return selectedReviewEntryType() === "ticket_note";
}

function syncReviewEntryMode({syncSummaryPrefix = false} = {}) {
  const isTicketNote = isReviewTicketNoteMode();
  const formElement = document.querySelector("[data-review-task-form]");
  if (formElement) {
    formElement.classList.toggle("review-form-ticket-note", isTicketNote);
  }

  const mobileNavigationRow = document.querySelector("[data-mobile-entry-navigation-row]");
  if (mobileNavigationRow) {
    mobileNavigationRow.classList.toggle("is-entry-mode-hidden", isTicketNote);
  }

  const dateLabel = document.querySelector("[data-review-entry-date-label]");
  if (dateLabel) {
    dateLabel.textContent = isTicketNote ? "Note Date" : "Job date";
  }

  const workLocationCard = document.querySelector("[data-review-work-location-card]");
  if (workLocationCard) {
    workLocationCard.classList.toggle("work-location-card-disabled", isTicketNote);
    workLocationCard.setAttribute("aria-disabled", isTicketNote ? "true" : "false");
    workLocationCard.querySelectorAll('input[name="work_location"]').forEach((inputElement) => {
      inputElement.disabled = isTicketNote;
    });
  }

  document.querySelectorAll("[data-review-time-control]").forEach((controlElement) => {
    controlElement.disabled = isTicketNote;
    if (controlElement.tagName === "INPUT") {
      controlElement.required = !isTicketNote && controlElement.dataset.requiredForTimeEntry === "true";
    }
  });

  document.querySelectorAll("[data-review-time-field]").forEach((timeField) => {
    timeField.classList.toggle("is-hidden", isTicketNote);
  });

  document.querySelectorAll(".time-step-controls").forEach((timeControls) => {
    const controlledInputs = Array.from(timeControls.querySelectorAll("[data-review-time-control]"));
    timeControls.classList.toggle(
      "time-controls-disabled",
      controlledInputs.length > 0 && controlledInputs.every((controlElement) => controlElement.disabled),
    );
  });

  const durationRow = document.querySelector("[data-review-duration-row]");
  if (durationRow) {
    durationRow.classList.toggle("is-hidden", isTicketNote);
  }
  if (!isTicketNote) {
    updateReviewDurationDisplay();
  }

  const noteTitleField = document.querySelector("[data-review-note-title-field]");
  if (noteTitleField) {
    noteTitleField.classList.toggle("is-hidden", !isTicketNote);
  }
  if (reviewNoteTitleInput) {
    reviewNoteTitleInput.disabled = !isTicketNote;
    reviewNoteTitleInput.required = isTicketNote;
  }

  const appendResolutionField = document.querySelector("[data-review-append-resolution-field]");
  if (appendResolutionField) {
    appendResolutionField.classList.toggle("is-hidden", isTicketNote);
  }

  const summaryLabel = document.querySelector("[data-review-summary-label]");
  if (summaryLabel) {
    summaryLabel.textContent = isTicketNote ? "Note description" : "Summary notes";
  }

  const endEntryLabel = document.querySelector("[data-review-end-entry-label]");
  if (endEntryLabel) {
    endEntryLabel.textContent = isTicketNote ? "End Note" : "End Work";
  }

  document.querySelectorAll("[data-review-delete-entry-label]").forEach((deleteLabel) => {
    deleteLabel.textContent = isTicketNote ? "Delete note" : "Delete time entry";
  });

  document.querySelectorAll(".purge-form").forEach((purgeForm) => {
    purgeForm.dataset.confirmMessage = isTicketNote
      ? "This will permanently remove this local note and related debug history. Continue?"
      : "This will permanently remove this local time entry and related debug history. Continue?";
  });

  if (syncSummaryPrefix) {
    syncReviewSummaryForEntryMode();
  }
}

function updateReviewSummaryFromTranscription(activeJobId, payload) {
  const summaryTextarea = findReviewSummaryTextarea();
  if (!summaryTextarea) {
    return;
  }

  const transcriptionText = payload.summary_notes || payload.description_text || "";
  summaryTextarea.value = applyReviewSummaryPrefix(transcriptionText);
  clearReviewAutosaveTimer();
  queueReviewAutosave(true);
}

function rejectReviewAudioStream(errorMessage) {
  reviewAudioStreamFailed = true;
  if (reviewAudioStreamFinalReject) {
    reviewAudioStreamFinalReject(new Error(errorMessage));
    reviewAudioStreamFinalReject = null;
    reviewAudioStreamFinalResolve = null;
  }
}

function handleReviewAudioStreamMessage(activeJobId, rawMessage, readyHandlers) {
  let payload = null;
  try {
    payload = JSON.parse(rawMessage);
  } catch (error) {
    rejectReviewAudioStream("Audio stream returned an invalid server message.");
    if (readyHandlers && readyHandlers.reject) {
      readyHandlers.reject(new Error("Audio stream returned an invalid server message."));
    }
    return;
  }

  if (payload.type === "ready") {
    reviewAudioStreamReady = true;
    setReviewRecordingStatus(activeJobId, "Streaming audio to server...");
    if (readyHandlers && readyHandlers.resolve) {
      readyHandlers.resolve(payload);
    }
    return;
  }

  if (payload.type === "chunk_received") {
    setReviewRecordingProgressStatus(activeJobId, RECORDING_STATUS_RECORDING);
    return;
  }

  if (payload.type === "transcription_started") {
    setReviewRecordingStatus(
      activeJobId,
      payload.phase === "final" ? RECORDING_STATUS_CONVERTING : "Converting streamed audio...",
    );
    return;
  }

  if (payload.type === "partial_pending") {
    setReviewRecordingStatus(activeJobId, payload.detail || "Collecting enough audio to transcribe...");
    return;
  }

  if (payload.type === "partial") {
    setReviewRecordingProgressStatus(activeJobId, "Transcribing audio...");
    return;
  }

  if (payload.type === "final") {
    updateReviewSummaryFromTranscription(activeJobId, payload);
    if (reviewAudioStreamFinalResolve) {
      reviewAudioStreamFinalResolve(payload);
      reviewAudioStreamFinalResolve = null;
      reviewAudioStreamFinalReject = null;
    }
    return;
  }

  if (payload.type === "error") {
    const errorMessage = payload.detail || "Recording could not be transcribed.";
    rejectReviewAudioStream(errorMessage);
    if (reviewAudioRecorder && reviewRecordingJobId === activeJobId && reviewAudioRecorder.state !== "inactive") {
      reviewAudioRecorder.stop();
    }
    if (readyHandlers && readyHandlers.reject) {
      readyHandlers.reject(new Error(errorMessage));
    }
  }
}

async function openReviewAudioTranscriptionStream(activeJobId, contentType) {
  return new Promise((resolve, reject) => {
    const audioSocket = new WebSocket(reviewWebsocketUrlForAudioStream(activeJobId));
    let readySettled = false;
    const readyTimeout = window.setTimeout(() => {
      if (!readySettled) {
        readySettled = true;
        reject(new Error("Audio stream did not become ready."));
        audioSocket.close();
      }
    }, 10000);

    reviewAudioSocket = audioSocket;
    reviewAudioStreamReady = false;
    reviewAudioStreamFailed = false;

    const readyHandlers = {
      resolve: (payload) => {
        if (readySettled) {
          return;
        }
        readySettled = true;
        window.clearTimeout(readyTimeout);
        resolve(payload);
      },
      reject: (error) => {
        if (readySettled) {
          return;
        }
        readySettled = true;
        window.clearTimeout(readyTimeout);
        reject(error);
      },
    };

    audioSocket.addEventListener("open", () => {
      audioSocket.send(JSON.stringify({
        type: "start",
        csrf_token: csrfToken,
        content_type: contentType || "audio/webm",
        filename: "recording.webm",
      }));
    });

    audioSocket.addEventListener("message", (event) => {
      handleReviewAudioStreamMessage(activeJobId, event.data, readyHandlers);
    });

    audioSocket.addEventListener("error", () => {
      const error = new Error("Audio stream connection failed.");
      readyHandlers.reject(error);
      rejectReviewAudioStream(error.message);
    });

    audioSocket.addEventListener("close", () => {
      if (!readySettled) {
        readyHandlers.reject(new Error("Audio stream closed before it was ready."));
        return;
      }

      if (reviewAudioStreamFinalReject && !reviewAudioStreamFailed) {
        reviewAudioStreamFinalReject(new Error("Audio stream closed before transcription finished."));
        reviewAudioStreamFinalResolve = null;
        reviewAudioStreamFinalReject = null;
      }

      if (reviewAudioRecorder && reviewRecordingJobId === activeJobId && reviewAudioRecorder.state !== "inactive") {
        reviewAudioStreamFailed = true;
        reviewAudioRecorder.stop();
      }
    });
  });
}

async function finishReviewAudioTranscriptionStream(activeJobId) {
  if (!reviewAudioSocket || reviewAudioSocket.readyState !== WebSocket.OPEN || reviewAudioStreamFailed) {
    throw new Error("Audio transcription stream is not available.");
  }

  return new Promise((resolve, reject) => {
    reviewAudioStreamFinalResolve = resolve;
    reviewAudioStreamFinalReject = reject;
    reviewAudioSocket.send(JSON.stringify({type: "finish"}));
    setReviewRecordingStatus(activeJobId, RECORDING_STATUS_CONVERTING);
  });
}

function streamReviewAudioChunk(activeJobId, audioChunk) {
  if (!reviewAudioSocket || reviewAudioSocket.readyState !== WebSocket.OPEN || !reviewAudioStreamReady) {
    throw new Error("Audio stream is not ready.");
  }

  if (reviewAudioSocket.bufferedAmount > MAX_SOCKET_BUFFERED_BYTES) {
    throw new Error("Audio stream is backed up. Check the connection and try again.");
  }

  reviewAudioSocket.send(audioChunk);
  reviewHasRecordedAudio = true;
  setReviewRecordingProgressStatus(activeJobId, RECORDING_STATUS_RECORDING);
}

async function finalizeReviewRecordingForJob(activeJobId) {
  const safeJobId = toSafeMapString(activeJobId);
  if (!safeJobId || reviewAudioCompletionInProgress) {
    return;
  }

  reviewAudioCompletionInProgress = true;
  try {
    if (reviewAudioStreamFailed) {
      setReviewRecordingStatus(safeJobId, "Recording stream failed. Press Record and try again.", true);
      return;
    }

    if (!reviewAudioSocket || reviewAudioSocket.readyState !== WebSocket.OPEN) {
      throw new Error("Audio transcription stream is not available.");
    }

    setReviewRecordingUi({jobId: safeJobId, isProcessing: true});
    await finishReviewAudioTranscriptionStream(safeJobId);
    setReviewRecordingStatus(safeJobId, RECORDING_STATUS_COMPLETE);
  } catch (error) {
    setReviewRecordingStatus(safeJobId, error.message || "Recording stream could not finish.", true);
  } finally {
    clearReviewRecordingState();
  }
}

async function startReviewRecording(activeJobId) {
  if (!activeJobId) {
    setReviewRecordingStatus("", "No review job is available.", true);
    return;
  }

  if (reviewAudioRecorder && reviewRecordingJobId !== activeJobId) {
    setReviewRecordingStatus(activeJobId, "Another job is currently recording. Finish that session first.", true);
    return;
  }

  if (reviewAudioRecorder) {
    await stopReviewRecording(activeJobId);
    return;
  }

  if (!navigator.mediaDevices || !window.MediaRecorder) {
    setReviewRecordingStatus(activeJobId, "This browser does not support secure audio recording.", true);
    return;
  }

  setReviewRecordingStatus(activeJobId, "Preparing recorder...");
  reviewHasRecordedAudio = false;
  reviewUploadingRecording = false;
  reviewAudioCompletionInProgress = false;
  reviewAudioStopRequested = false;
  reviewAudioStream = await navigator.mediaDevices.getUserMedia({audio: true});
  const selectedMimeType = preferredReviewRecorderMimeType();
  reviewAudioRecorder = selectedMimeType
    ? new MediaRecorder(reviewAudioStream, {mimeType: selectedMimeType})
    : new MediaRecorder(reviewAudioStream);
  reviewRecordingJobId = activeJobId;
  setReviewRecordingUi({jobId: activeJobId, isRecording: true});
  await openReviewAudioTranscriptionStream(activeJobId, reviewAudioRecorder.mimeType || selectedMimeType || "audio/webm");

  reviewAudioRecorder.addEventListener("dataavailable", (event) => {
    if (event.data && event.data.size > 0) {
      try {
        streamReviewAudioChunk(activeJobId, event.data);
      } catch (error) {
        setReviewRecordingStatus(activeJobId, error.message || "Audio chunk could not be streamed.", true);
        reviewAudioStreamFailed = true;
        if (reviewAudioRecorder && reviewAudioRecorder.state !== "inactive") {
          reviewAudioRecorder.stop();
        }
      }
    }
  });

  reviewAudioRecorder.addEventListener("start", () => {
    setReviewRecordingUi({jobId: activeJobId, isRecording: true});
  });

  reviewAudioRecorder.addEventListener("stop", async () => {
    const jobId = reviewRecordingJobId;
    try {
      if (!jobId) {
        return;
      }

      stopReviewAudioStreamTracks();
      if (reviewAudioStreamFailed) {
        setReviewRecordingStatus(jobId, "Recording stream failed. Press Record and try again.", true);
        clearReviewRecordingState();
        return;
      }

      if (!reviewHasRecordedAudio) {
        setReviewRecordingStatus(jobId, "No audio was recorded. Press Record and try again.");
        clearReviewRecordingState();
        return;
      }

      await finalizeReviewRecordingForJob(jobId);
    } catch (error) {
      setReviewRecordingStatus(jobId, error.message, true);
      clearReviewRecordingState();
    }
  });

  reviewAudioRecorder.start(RECORDING_CHUNK_INTERVAL_MS);
  setReviewRecordingStatus(activeJobId, "Streaming audio to server...");
}

async function stopReviewRecording(activeJobId) {
  if (!reviewAudioRecorder || reviewUploadingRecording) {
    return;
  }

  reviewUploadingRecording = true;

  if (reviewRecordingJobId !== activeJobId) {
    setReviewRecordingStatus(activeJobId, "That job is not currently recording.");
    reviewUploadingRecording = false;
    return;
  }

  if (reviewAudioRecorder.state === "inactive") {
    reviewAudioStopRequested = true;
    setReviewRecordingUi({jobId: activeJobId, isProcessing: true});
    setReviewRecordingStatus(activeJobId, RECORDING_STATUS_SENDING);
    if (!reviewHasRecordedAudio) {
      setReviewRecordingStatus(activeJobId, "No audio was recorded. Press Record and try again.");
      clearReviewRecordingState();
      return;
    }

    await finalizeReviewRecordingForJob(activeJobId);
    return;
  }

  reviewAudioStopRequested = true;
  setReviewRecordingUi({jobId: activeJobId, isProcessing: true});
  setReviewRecordingStatus(activeJobId, RECORDING_STATUS_SENDING);
  reviewAudioRecorder.stop();
}

function isReviewRecordingBusy() {
  return Boolean(reviewAudioRecorder || reviewUploadingRecording || reviewAudioCompletionInProgress || reviewStartingRecording);
}

function handleConfirmedFormSubmit(event) {
  const formElement = event.target.closest("[data-confirm-message]");
  if (!formElement || event.defaultPrevented) {
    return;
  }

  const confirmationMessage = formElement.dataset.confirmMessage || "";
  if (confirmationMessage && !window.confirm(confirmationMessage)) {
    event.preventDefault();
    return;
  }

  if (formElement.matches("[data-review-task-form]")) {
    showReviewPageLoading(formElement.dataset.reviewLoadingMessage || "Working with Autotask...");
  }
}

function handleReviewTaskFormSubmit(event) {
  const formElement = event.target.closest("[data-review-task-form]");
  if (!formElement || event.defaultPrevented || formElement.dataset.confirmMessage) {
    return;
  }

  const submitter = event.submitter || document.activeElement;
  const loadingMessage = submitter ? submitter.dataset.reviewLoadingMessage : "";
  if (!loadingMessage) {
    return;
  }

  showReviewPageLoading(loadingMessage);
}

function showSubmittedDeleteFallbackDialog() {
  if (!submittedDeleteFallbackDialog) {
    return;
  }

  if (typeof submittedDeleteFallbackDialog.showModal === "function") {
    if (!submittedDeleteFallbackDialog.open) {
      submittedDeleteFallbackDialog.showModal();
    }
    return;
  }

  submittedDeleteFallbackDialog.setAttribute("open", "");
}

function buildReviewAutosaveSnapshot() {
  if (!reviewAutosaveForm) {
    return "";
  }

  return new URLSearchParams(new FormData(reviewAutosaveForm)).toString();
}

function clearReviewAutosaveTimer() {
  if (reviewAutosaveTimer) {
    clearTimeout(reviewAutosaveTimer);
    reviewAutosaveTimer = null;
  }
}

async function saveReviewFormInBackground() {
  if (!reviewAutosaveForm) {
    return {};
  }

  const saveUrl = reviewAutosaveForm.dataset.reviewSaveUrl || "";
  if (!saveUrl) {
    throw new Error("Review autosave endpoint is not configured.");
  }

  const response = await fetch(saveUrl, {
    method: "POST",
    headers: {Accept: "application/json"},
    body: new FormData(reviewAutosaveForm),
  });
  const payload = await response.json();
  if (!response.ok) {
    throw new Error(payload.detail || "Review changes could not be saved.");
  }

  return payload;
}

async function requestAiCleanup(cleanupUrl, summaryText) {
  const response = await fetch(cleanupUrl, {
    method: "POST",
    headers: {
      "Accept": "application/json",
      "Content-Type": "application/json",
      "X-CSRF-Token": csrfToken,
    },
    body: JSON.stringify({summary_notes: summaryText}),
  });

  let payload = {};
  try {
    payload = await response.json();
  } catch (error) {
    payload = {};
  }

  if (!response.ok) {
    throw new Error(payload.detail || `request failed with HTTP ${response.status || "error"}.`);
  }

  return payload;
}

async function requestAiCleanupRevert(revertUrl) {
  const response = await fetch(revertUrl, {
    method: "POST",
    headers: {
      "Accept": "application/json",
      "Content-Type": "application/json",
      "X-CSRF-Token": csrfToken,
    },
    body: JSON.stringify({}),
  });

  let payload = {};
  try {
    payload = await response.json();
  } catch (error) {
    payload = {};
  }

  if (!response.ok) {
    throw new Error(payload.detail || `request failed with HTTP ${response.status || "error"}.`);
  }

  return payload;
}

async function revertReviewSummaryCleanup(button, formElement, summaryTextarea) {
  const revertUrl = button.dataset.revertUrl || "";
  if (!revertUrl) {
    return;
  }

  if (isReviewRecordingBusy()) {
    setAiCleanupStatus(button, "Finish audio recording before reverting cleanup.", true);
    return;
  }

  clearReviewAutosaveTimer();
  setAiCleanupButtonLoading(button, true);
  setAiCleanupStatus(button, "Reverting cleanup...", false, true);
  try {
    const payload = await requestAiCleanupRevert(revertUrl);
    const restoredSummaryText = payload.summary_notes || payload.description_text || "";
    if (!restoredSummaryText.trim()) {
      throw new Error("Revert cleanup returned no summary text.");
    }

    summaryTextarea.value = restoredSummaryText;
    setAiCleanupButtonMode(button, "cleanup");
    if (formElement === reviewAutosaveForm) {
      lastReviewAutosaveSnapshot = buildReviewAutosaveSnapshot();
    }
    setAiCleanupStatus(button, "Cleanup reverted.");
  } catch (error) {
    setAiCleanupStatus(button, `Revert cleanup failed: ${error.message || "Summary could not be restored."}`, true);
  } finally {
    setAiCleanupButtonLoading(button, false);
  }
}

async function cleanupReviewSummary(button) {
  const cleanupUrl = button.dataset.cleanupUrl || "";
  const formElement = button.closest("form");
  const summaryTextarea = formElement ? formElement.querySelector('textarea[name="summary_notes"]') : null;
  if (!cleanupUrl || !summaryTextarea) {
    return;
  }

  if (button.dataset.cleanupMode === "revert") {
    await revertReviewSummaryCleanup(button, formElement, summaryTextarea);
    return;
  }

  const currentSummaryText = summaryTextarea.value || "";
  if (!currentSummaryText.trim()) {
    setAiCleanupStatus(button, "Add summary notes before AI cleanup.", true);
    return;
  }

  if (isReviewRecordingBusy()) {
    setAiCleanupStatus(button, "Finish audio recording before AI cleanup.", true);
    return;
  }

  clearReviewAutosaveTimer();
  setAiCleanupButtonLoading(button, true);
  setAiCleanupStatus(button, "Cleaning up summary...", false, true);
  try {
    const payload = await requestAiCleanup(cleanupUrl, currentSummaryText);
    const cleanedSummaryText = payload.summary_notes || payload.description_text || "";
    if (!cleanedSummaryText.trim()) {
      throw new Error("AI cleanup returned no summary text.");
    }

    summaryTextarea.value = cleanedSummaryText;
    setAiCleanupButtonMode(button, "revert");
    setAiCleanupStatus(button, "Summary cleaned up.");
    if (formElement === reviewAutosaveForm) {
      queueReviewAutosave(true);
    }
  } catch (error) {
    setAiCleanupStatus(button, `AI cleanup failed: ${error.message || "AI cleanup could not finish."}`, true);
  } finally {
    setAiCleanupButtonLoading(button, false);
  }
}

function persistReviewAutosaveSnapshot(queuedSnapshot) {
  if (reviewAutosaveRequestInFlight) {
    return;
  }

  reviewAutosaveRequestInFlight = true;
  setReviewAutosaveStatus("Saving changes...");
  saveReviewFormInBackground()
    .then((payload) => {
      const latestSnapshot = buildReviewAutosaveSnapshot();
      if (latestSnapshot === queuedSnapshot) {
        if (payload && payload.job_date) {
          updateReviewDateWeekday(payload.job_date);
        }
        updateReviewDurationDisplay();
        lastReviewAutosaveSnapshot = latestSnapshot;
        setReviewAutosaveStatus("Changes saved.");
      }
    })
    .catch((error) => {
      const errorMessage = error.message || "Review changes could not be saved.";
      if (shouldSuppressReviewAutosaveError(errorMessage)) {
        setReviewAutosaveStatus("");
        return;
      }
      setReviewAutosaveStatus(errorMessage, true);
    })
    .finally(() => {
      reviewAutosaveRequestInFlight = false;
      if (buildReviewAutosaveSnapshot() !== queuedSnapshot) {
        queueReviewAutosave(true, true);
      }
    });
}

function queueReviewAutosave(immediate = false, force = false) {
  if (!reviewAutosaveForm) {
    return;
  }

  const nextSnapshot = buildReviewAutosaveSnapshot();
  if (!force && nextSnapshot === lastReviewAutosaveSnapshot) {
    return;
  }

  clearReviewAutosaveTimer();
  reviewAutosaveTimer = setTimeout(() => {
    reviewAutosaveTimer = null;
    persistReviewAutosaveSnapshot(nextSnapshot);
  }, immediate ? 0 : REVIEW_AUTOSAVE_DELAY_MS);
}

function bindTimeStepButtons() {
  const timeStepButtons = document.querySelectorAll(".time-step-button");
  for (const button of timeStepButtons) {
    const timeFieldName = button.dataset.timeInput;
    const deltaMinutes = Number(button.dataset.deltaMinutes || 0);
    if (!timeFieldName || !Number.isFinite(deltaMinutes)) {
      continue;
    }

    button.addEventListener("click", (event) => {
      if (button.disabled) {
        return;
      }

      event.preventDefault();
      adjustTimeField(timeFieldName, deltaMinutes);
      queueReviewAutosave(true);
    });
  }
}

function bindReviewDurationInputs() {
  const timeInputs = document.querySelectorAll('input[name="start_time"], input[name="end_time"]');
  for (const timeInput of timeInputs) {
    timeInput.addEventListener("input", () => {
      if (timeInput.disabled) {
        return;
      }
      updateReviewDurationDisplay();
    });
    timeInput.addEventListener("blur", () => {
      if (timeInput.disabled) {
        return;
      }
      updateReviewDurationDisplay();
    });
    timeInput.addEventListener("change", () => {
      if (timeInput.disabled) {
        return;
      }
      updateReviewDurationDisplay();
      queueReviewAutosave(true);
    });
  }
  updateReviewDurationDisplay();
}

function bindReviewAutosave() {
  if (!reviewAutosaveForm) {
    return;
  }

  lastReviewAutosaveSnapshot = buildReviewAutosaveSnapshot();
  const autosaveControls = reviewAutosaveForm.querySelectorAll("input, select, textarea");
  for (const control of autosaveControls) {
    if (control.type === "hidden" || control.name === "csrf_token") {
      continue;
    }
    if (control.dataset && Object.prototype.hasOwnProperty.call(control.dataset, "reviewCompanyInput")) {
      continue;
    }

    const isDateChooserControl = control.dataset
      && Object.prototype.hasOwnProperty.call(control.dataset, "dateChooserInput");
    if (control.tagName === "SELECT" || control.type === "date" || isDateChooserControl || control.type === "radio") {
      control.addEventListener("change", () => {
        if (control.name === "job_date") {
          updateReviewDateWeekday(control.value);
        }
        if (control.name === "entry_type") {
          syncReviewEntryMode({syncSummaryPrefix: true});
        }
        queueReviewAutosave(true);
      });
      continue;
    }

    control.addEventListener("input", () => {
      queueReviewAutosave();
    });
    control.addEventListener("blur", () => {
      queueReviewAutosave(true);
    });
  }
}

function bindReviewWorkLocationControls() {
  const workLocationInputs = document.querySelectorAll('input[name="work_location"]');
  for (const workLocationInput of workLocationInputs) {
    workLocationInput.addEventListener("change", () => {
      if (workLocationInput.disabled) {
        return;
      }
      if (workLocationInput.checked) {
        syncReviewSummaryPrefixFromWorkLocation();
      }
    });
  }
}

async function loadReviewTaskStatusOptions() {
  if (!reviewTaskStatusInput) {
    return;
  }
  const statusUrl = reviewTaskStatusInput.dataset.taskStatusUrl || "";
  if (!statusUrl) {
    return;
  }
  const selectedStatusId = toSafeMapString(reviewTaskStatusInput.value);
  try {
    const response = await fetch(statusUrl, {headers: {Accept: "application/json"}});
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(payload.detail || "Task statuses could not be loaded.");
    }
    const statusOptions = Array.isArray(payload.task_statuses) ? payload.task_statuses : [];
    if (!statusOptions.length) {
      throw new Error("Autotask did not return any active task statuses.");
    }
    reviewTaskStatusInput.replaceChildren();
    for (const statusOption of statusOptions) {
      const option = document.createElement("option");
      option.value = toSafeMapString(statusOption.status_id);
      option.textContent = statusOption.label || option.value;
      option.selected = option.value === selectedStatusId;
      reviewTaskStatusInput.append(option);
    }
  } catch (error) {
    reviewTaskStatusInput.title = error.message || "Task statuses could not be loaded.";
  }
}

function createTicketOptionSpan(className, textContent) {
  const spanElement = document.createElement("span");
  spanElement.className = className;
  spanElement.textContent = textContent;
  return spanElement;
}

function appendCustomerNoteIndicator(container, hasCustomerNotes) {
  if (
    hasCustomerNotes !== true
    || !window.TicketPilotTicketNotes
    || typeof window.TicketPilotTicketNotes.createCustomerNoteIndicator !== "function"
  ) {
    return;
  }
  container.append(window.TicketPilotTicketNotes.createCustomerNoteIndicator());
}

function renderTicketOptionButton(optionButton, ticketOption) {
  const ticketNumber = ticketOption.ticket_number || "No ticket number";
  const ticketTitle = ticketOption.title || "Untitled ticket";
  const ticketStatus = ticketOption.status_label || "Unknown status";
  const companyName = ticketOption.company_name || "Unknown company";
  const startDate = toSafeMapString(ticketOption.start_date).trim() || "Not set";
  const dueByDate = toSafeMapString(ticketOption.due_by_date).trim() || "Not set";
  const locationLabel = ticketOption.work_location_label || "Not specified";
  const locationClass = ticketOption.work_location_class || "ticket-location-unknown";
  const cardHeader = document.createElement("span");
  cardHeader.className = "ticket-option-card-header";
  cardHeader.append(
    createTicketOptionSpan("ticket-option-number", ticketNumber),
    createTicketOptionSpan("ticket-location-badge", locationLabel),
  );
  const ticketTitleRow = createTicketOptionSpan("ticket-title-with-note-indicator", "");
  ticketTitleRow.append(createTicketOptionSpan("ticket-option-title", ticketTitle));
  appendCustomerNoteIndicator(ticketTitleRow, ticketOption.has_customer_notes);
  optionButton.className = `ticket-option-button ${locationClass}`;
  optionButton.replaceChildren(
    cardHeader,
    ticketTitleRow,
    createTicketOptionSpan("ticket-option-dates", `Start ${startDate} · Due by ${dueByDate}`),
    createTicketOptionSpan("ticket-option-meta", `${ticketStatus} | ${companyName}`),
  );
}

function renderProjectTaskOptionButton(optionButton, taskOption) {
  const taskNumber = taskOption.task_number || `Task ${taskOption.task_id || ""}`.trim();
  const taskTitle = taskOption.title || "Untitled project task";
  const taskStatus = taskOption.status_label || "Unknown status";
  const projectName = taskOption.project_name || "Unknown project";
  const startDate = toSafeMapString(taskOption.start_date).trim() || "Not set";
  const dueByDate = toSafeMapString(taskOption.due_by_date).trim() || "Not set";
  const locationLabel = taskOption.work_location_label || "Not specified";
  const locationClass = taskOption.work_location_class || "ticket-location-unknown";
  const cardHeader = document.createElement("span");
  cardHeader.className = "ticket-option-card-header";
  cardHeader.append(
    createTicketOptionSpan("ticket-option-number", taskNumber),
    createTicketOptionSpan("ticket-location-badge", locationLabel),
  );
  const titleRow = createTicketOptionSpan("ticket-title-with-note-indicator", "");
  titleRow.append(createTicketOptionSpan("ticket-option-title", taskTitle));
  appendCustomerNoteIndicator(titleRow, taskOption.has_customer_notes);
  optionButton.className = `ticket-option-button ${locationClass}`;
  optionButton.replaceChildren(
    cardHeader,
    titleRow,
    createTicketOptionSpan("ticket-option-dates", `Start ${startDate} · Due by ${dueByDate}`),
    createTicketOptionSpan("ticket-option-meta", `${taskStatus} | ${projectName}`),
  );
}

function appendTicketPickerSectionHeading(resultsElement, label) {
  const heading = document.createElement("p");
  heading.className = "ticket-picker-section-label";
  heading.textContent = label;
  resultsElement.append(heading);
}

function appendTicketPickerWarning(resultsElement, message) {
  const warning = document.createElement("p");
  warning.className = "ticket-picker-section-warning";
  warning.setAttribute("role", "status");
  warning.textContent = message;
  resultsElement.append(warning);
}

function setTicketPickerHeading(ticketPicker, optionCount = null) {
  const headingElement = ticketPicker.querySelector("[data-ticket-picker-heading]");
  if (!headingElement) {
    return;
  }

  headingElement.textContent = Number.isInteger(optionCount)
    ? `Open Tickets (${optionCount})`
    : "Open Tickets";
}

function setTicketLookupStatus(statusElement, message, {isError = false, isLoading = false} = {}) {
  if (!statusElement) {
    return;
  }

  statusElement.replaceChildren();
  statusElement.classList.toggle("error-text", isError);
  statusElement.classList.toggle("is-loading", isLoading);
  if (!isLoading) {
    statusElement.textContent = message;
    return;
  }

  const spinnerElement = document.createElement("span");
  spinnerElement.className = "loading-spinner";
  spinnerElement.setAttribute("aria-hidden", "true");
  const messageElement = document.createElement("span");
  messageElement.textContent = message;
  statusElement.append(spinnerElement, messageElement);
}

function bindTicketLookup() {
  const ticketPicker = document.querySelector("[data-ticket-picker]");
  if (!ticketPicker) {
    return;
  }

  const lookupUrl = ticketPicker.dataset.ticketLookupUrl;
  const ticketSelectUrl = ticketPicker.dataset.ticketSelectUrl;
  const statusElement = ticketPicker.querySelector("[data-ticket-lookup-status]");
  const resultsElement = ticketPicker.querySelector("[data-ticket-lookup-results]");
  const refreshButton = ticketPicker.querySelector("[data-ticket-picker-refresh]");
  const ticketClientLabel = ticketPicker.querySelector("[data-ticket-client-label]");
  const reviewClientNameInput = document.querySelector("[data-review-client-name-input]");
  const ticketNumberInput = document.querySelector("[data-review-ticket-number-input]");
  const ticketNumberDisplay = document.querySelector("[data-review-ticket-number-display]");
  const ticketTitleCard = document.querySelector("[data-review-ticket-title-card]");
  const ticketTitleDisplay = document.querySelector("[data-review-ticket-title-display]");
  const ticketTitleInput = document.querySelector("[data-review-ticket-title-input]");
  const ticketDescriptionInput = document.querySelector("[data-review-ticket-description-input]");
  const ticketDescriptionCard = document.querySelector("[data-review-ticket-description-card]");
  const ticketDescriptionDisplay = document.querySelector("[data-review-ticket-description-display]");
  const ticketNotesButtons = Array.from(document.querySelectorAll("[data-ticket-notes-button]"));
  const ticketTimeEntriesButtons = Array.from(document.querySelectorAll("[data-ticket-time-entries-button]"));
  const ticketNavigationButtons = Array.from(document.querySelectorAll("[data-ticket-navigation-button]"));
  const ticketHeading = document.querySelector("[data-selected-ticket-heading]");
  const selectedRowTicketDisplay = document.querySelector("[data-review-selected-row-ticket]");
  if (!lookupUrl || !ticketSelectUrl || !statusElement || !resultsElement || !ticketNumberInput) {
    return;
  }

  let hasLoadedTicketOptions = false;
  let isLookupInProgress = false;

  function currentTicketClientName() {
    return toSafeMapString(ticketPicker.dataset.ticketClientName).trim();
  }

  function applySavedClientToPicker(savedClient) {
    const savedClientName = toSafeMapString(savedClient.client_name).trim();
    ticketPicker.dataset.ticketClientName = savedClientName;
    if (reviewClientNameInput) {
      reviewClientNameInput.value = savedClientName;
      reviewClientNameInput.readOnly = true;
      reviewClientNameInput.setAttribute("aria-readonly", "true");
      reviewClientNameInput.classList.add("is-locked-client-input");
    }
    if (ticketClientLabel) {
      ticketClientLabel.textContent = savedClientName || "No client name set";
    }
    if (refreshButton) {
      refreshButton.hidden = true;
    }
    hasLoadedTicketOptions = false;
    resultsElement.replaceChildren();
    setTicketPickerClickable(Boolean(savedClientName));
  }

  function setTicketPickerClickable(isClickable) {
    ticketPicker.classList.toggle("is-clickable", isClickable);
    if (isClickable) {
      ticketPicker.setAttribute("role", "button");
      ticketPicker.setAttribute("tabindex", "0");
      ticketPicker.setAttribute("aria-disabled", "false");
      return;
    }

    ticketPicker.removeAttribute("role");
    ticketPicker.removeAttribute("tabindex");
    ticketPicker.removeAttribute("aria-disabled");
  }

  async function persistSelectedTicket(ticketOption, workTargetType = "ticket") {
    const response = await fetch(ticketSelectUrl, {
      method: "POST",
      headers: {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-CSRF-Token": csrfToken,
      },
      body: JSON.stringify({
        work_target_type: workTargetType,
        ticket_number: ticketOption.ticket_number || "",
        project_task_id: ticketOption.task_id || "",
      }),
    });
    const payload = await response.json();
    if (!response.ok) {
      throw new Error(payload.detail || "Selected ticket could not be saved.");
    }

    return payload;
  }

  function updateSelectedTicketDisplay(selectedTicket) {
    const selectedTicketNumber = selectedTicket.ticket_number || "";
    const selectedTicketTitle = selectedTicket.ticket_title || "";
    const selectedTicketDescription = selectedTicket.ticket_description || "";
    const selectedTicketDescriptionDisplayText = selectedTicketDescription || "No description exists for this ticket.";
    ticketNumberInput.value = selectedTicketNumber;
    if (ticketNumberDisplay) {
      ticketNumberDisplay.textContent = selectedTicketNumber || "Unassigned Ticket";
    }
    if (ticketTitleInput) {
      ticketTitleInput.value = selectedTicketTitle;
    }
    if (ticketTitleDisplay) {
      ticketTitleDisplay.textContent = selectedTicketTitle || selectedTicketNumber || "Unassigned Ticket";
    }
    if (ticketTitleCard) {
      ticketTitleCard.classList.toggle("is-hidden", !selectedTicketNumber);
    }
    if (ticketDescriptionInput) {
      ticketDescriptionInput.value = selectedTicketDescription;
    }
    if (ticketDescriptionDisplay) {
      ticketDescriptionDisplay.textContent = selectedTicketDescriptionDisplayText;
    }
    if (ticketDescriptionCard) {
      ticketDescriptionCard.classList.toggle("is-hidden", !selectedTicketNumber);
    }
    if (ticketHeading) {
      ticketHeading.textContent = selectedTicketTitle || selectedTicketNumber || "Unassigned Ticket";
    }
    if (selectedRowTicketDisplay) {
      selectedRowTicketDisplay.textContent = selectedTicketNumber || "No ticket";
    }
    for (const ticketNotesButton of ticketNotesButtons) {
      ticketNotesButton.dataset.ticketNotesTicketNumber = selectedTicketNumber;
    }
    if (ticketNotesButtons.length && window.TicketPilotTicketNotes) {
      if (
        selectedTicket.open_customer_note_overlay
        && typeof window.TicketPilotTicketNotes.openNewestForButton === "function"
      ) {
        window.TicketPilotTicketNotes.openNewestForButton(ticketNotesButtons[0]);
      } else {
        window.TicketPilotTicketNotes.refreshButton(ticketNotesButtons[0]);
      }
    }
    for (const ticketTimeEntriesButton of ticketTimeEntriesButtons) {
      ticketTimeEntriesButton.dataset.ticketTimeEntriesTicketNumber = selectedTicketNumber;
      if (window.TicketPilotTicketNotes) {
        window.TicketPilotTicketNotes.refreshTimeEntriesButton(ticketTimeEntriesButton);
      }
    }
    if (ticketNavigationButtons.length && window.TicketPilotNavigation) {
      window.TicketPilotNavigation.applyDestination(
        ticketNavigationButtons[0].dataset.navigationUrl || "",
        {
          available: Boolean(selectedTicket.navigation_address),
          navigation_app: selectedTicket.navigation_app,
          navigation_address: selectedTicket.navigation_address,
        },
      );
    }
  }

  async function loadReviewTicketOptions(options = {}) {
    const forceRefresh = Boolean(options.forceRefresh);
    if (isLookupInProgress || (!forceRefresh && hasLoadedTicketOptions)) {
      return;
    }

    if (!currentTicketClientName()) {
      setTicketLookupStatus(statusElement, "Client name is required before open tickets can load.", {isError: true});
      return;
    }

    if (forceRefresh) {
      hasLoadedTicketOptions = false;
    }
    isLookupInProgress = true;
    if (refreshButton) {
      refreshButton.disabled = true;
      refreshButton.setAttribute("aria-busy", "true");
    }
    ticketPicker.classList.add("is-loading");
    ticketPicker.setAttribute("aria-busy", "true");
    setTicketPickerClickable(false);
    setTicketLookupStatus(statusElement, "Loading open tickets...", {isLoading: true});
    resultsElement.replaceChildren();

    try {
      const requestUrl = forceRefresh
        ? `${lookupUrl}${lookupUrl.includes("?") ? "&" : "?"}refresh=true`
        : lookupUrl;
      const response = await fetch(requestUrl, {headers: {Accept: "application/json"}});
      const payload = await response.json();
      if (!response.ok) {
        throw new Error(payload.detail || "Autotask ticket lookup failed.");
      }

      const ticketOptions = Array.isArray(payload.tickets) ? payload.tickets : [];
      const taskOptions = Array.isArray(payload.project_tasks) ? payload.project_tasks : [];
      const projectTasksWarning = toSafeMapString(payload.project_tasks_warning).trim();
      const optionCount = ticketOptions.length + taskOptions.length;
      if (optionCount === 0 && !projectTasksWarning) {
        setTicketLookupStatus(statusElement, "No tickets or assigned project tasks found. Click this box to try again.");
        setTicketPickerClickable(true);
        return;
      }

      if (optionCount > 0) {
        hasLoadedTicketOptions = true;
        setTicketPickerHeading(ticketPicker, optionCount);
        if (refreshButton) {
          refreshButton.hidden = false;
        }
        setTicketLookupStatus(statusElement, "");
      } else {
        setTicketLookupStatus(statusElement, "No open tickets found. Project tasks are unavailable.");
      }
      if (ticketOptions.length) {
        appendTicketPickerSectionHeading(resultsElement, "Tickets");
      }
      for (const ticketOption of ticketOptions) {
        const optionButton = document.createElement("button");
        optionButton.type = "button";
        renderTicketOptionButton(optionButton, ticketOption);
        optionButton.addEventListener("click", async () => {
          optionButton.disabled = true;
          ticketPicker.classList.add("is-loading");
          ticketPicker.setAttribute("aria-busy", "true");
          setTicketLookupStatus(statusElement, "Saving selected ticket...", {isLoading: true});
          resultsElement.replaceChildren();
          try {
            const selectedTicket = await persistSelectedTicket(ticketOption);
            updateSelectedTicketDisplay(selectedTicket);
            ticketPicker.hidden = true;
            focusReviewSummaryForContinuedWork();
          } catch (error) {
            ticketPicker.classList.remove("is-loading");
            ticketPicker.removeAttribute("aria-busy");
            ticketPicker.hidden = false;
            optionButton.disabled = false;
            hasLoadedTicketOptions = false;
            setTicketLookupStatus(statusElement, error.message || "Selected ticket could not be saved.", {isError: true});
            setTicketPickerClickable(true);
          }
        });
        resultsElement.append(optionButton);
      }
      if (taskOptions.length || projectTasksWarning) {
        appendTicketPickerSectionHeading(resultsElement, "Project tasks");
      }
      if (projectTasksWarning) {
        appendTicketPickerWarning(resultsElement, projectTasksWarning);
      }
      for (const taskOption of taskOptions) {
        const optionButton = document.createElement("button");
        optionButton.type = "button";
        renderProjectTaskOptionButton(optionButton, taskOption);
        optionButton.addEventListener("click", async () => {
          optionButton.disabled = true;
          ticketPicker.classList.add("is-loading");
          ticketPicker.setAttribute("aria-busy", "true");
          setTicketLookupStatus(statusElement, "Saving selected project task...", {isLoading: true});
          resultsElement.replaceChildren();
          try {
            await persistSelectedTicket(taskOption, "project_task");
            window.location.assign(reviewSummaryFocusUrl());
          } catch (error) {
            ticketPicker.classList.remove("is-loading");
            ticketPicker.removeAttribute("aria-busy");
            optionButton.disabled = false;
            hasLoadedTicketOptions = false;
            setTicketLookupStatus(
              statusElement,
              error.message || "Selected project task could not be saved.",
              {isError: true},
            );
            setTicketPickerClickable(true);
          }
        });
        resultsElement.append(optionButton);
      }
      if (optionCount === 0) {
        setTicketPickerClickable(true);
      }
    } catch (error) {
      setTicketLookupStatus(statusElement, error.message || "Autotask ticket lookup failed.", {isError: true});
      setTicketPickerClickable(true);
    } finally {
      isLookupInProgress = false;
      ticketPicker.classList.remove("is-loading");
      ticketPicker.removeAttribute("aria-busy");
      if (refreshButton) {
        refreshButton.disabled = false;
        refreshButton.removeAttribute("aria-busy");
      }
    }
  }

  setTicketPickerClickable(!hasLoadedTicketOptions);
  document.addEventListener("reviewClientSelected", (event) => {
    applySavedClientToPicker(event.detail || {});
    loadReviewTicketOptions();
  });
  if (refreshButton) {
    refreshButton.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      loadReviewTicketOptions({forceRefresh: true});
    });
  }
  ticketPicker.addEventListener("click", (event) => {
    if (event.target.closest("button, a, input, select, textarea")) {
      return;
    }

    loadReviewTicketOptions();
  });
  ticketPicker.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" && event.key !== " ") {
      return;
    }

    event.preventDefault();
    loadReviewTicketOptions();
  });
}

const reviewRows = document.querySelectorAll(".review-table-row[data-review-url]");
for (const reviewRow of reviewRows) {
  const reviewUrl = reviewRow.getAttribute("data-review-url");
  if (!reviewUrl) {
    continue;
  }

  reviewRow.addEventListener("click", () => {
    window.location.href = reviewUrl;
  });

  reviewRow.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      window.location.href = reviewUrl;
    }
  });
}

bindTimeStepButtons();
bindReviewDurationInputs();
bindTicketLookup();
loadReviewTaskStatusOptions();
syncReviewEntryMode();
bindReviewAutosave();
bindReviewWorkLocationControls();
applyRequestedReviewFocus();

for (const reviewEntryTypeInput of reviewEntryTypeInputs) {
  reviewEntryTypeInput.addEventListener("change", () => {
    if (!reviewEntryTypeInput.checked) {
      return;
    }

    syncReviewEntryMode({syncSummaryPrefix: true});
    queueReviewAutosave(true);
  });
}

if (reviewNoteTitleInput) {
  reviewNoteTitleInput.addEventListener("input", () => queueReviewAutosave());
  reviewNoteTitleInput.addEventListener("blur", () => queueReviewAutosave(true));
}

if (reviewAppendResolutionInput) {
  reviewAppendResolutionInput.addEventListener("change", () => queueReviewAutosave(true));
}

for (const aiCleanupButton of aiCleanupButtons) {
  aiCleanupButton.addEventListener("click", () => {
    cleanupReviewSummary(aiCleanupButton);
  });
}

for (const reviewCompanyInput of reviewCompanyInputs) {
  reviewCompanyInput.addEventListener("input", () => {
    queueReviewCompanySearch(reviewCompanyInput);
  });
}

for (const reviewRecordButton of reviewRecordButtons) {
  const jobId = toSafeMapString(reviewRecordButton.dataset.jobId);
  reviewRecordButton.addEventListener("click", async () => {
    if (reviewUploadingRecording || reviewStartingRecording) {
      return;
    }

    if (reviewAudioRecorder) {
      if (reviewRecordingJobId === jobId) {
        await stopReviewRecording(jobId);
        return;
      }

      setReviewRecordingStatus(jobId, "Stop the current recording before switching jobs.", true);
      return;
    }

    setReviewRecordingUi({jobId, isRecording: true});
    setReviewRecordingStatus(jobId, "Preparing recorder...");
    reviewStartingRecording = true;
    try {
      await startReviewRecording(jobId);
    } catch (error) {
      setReviewRecordingStatus(jobId, error.message || "Recording could not start.", true);
      clearReviewRecordingState();
      reviewStartingRecording = false;
      return;
    }

    reviewStartingRecording = false;
    if (!reviewAudioRecorder || reviewRecordingJobId !== jobId) {
      setReviewRecordingUi({jobId, isRecording: false});
    }
  });
}

if (confirmationForms.length > 0) {
  document.addEventListener("submit", handleConfirmedFormSubmit);
}

if (reviewTaskForms.length > 0) {
  document.addEventListener("submit", handleReviewTaskFormSubmit);
}

if (reviewListPreferencesForm) {
  const pageSizeInput = reviewListPreferencesForm.querySelector('select[name="page_size"]');
  const hideSubmittedInput = reviewListPreferencesForm.querySelector(
    'input[type="checkbox"][name="hide_submitted_entries"]',
  );
  const hasExplicitPageSize = reviewListPreferencesForm.dataset.reviewPageSizeExplicit === "true";
  const navigationApi = window.TicketPilotNavigation;
  if (
    pageSizeInput
    && !hasExplicitPageSize
    && navigationApi
    && typeof navigationApi.isMobileDevice === "function"
  ) {
    const deviceDefaultPageSize = navigationApi.isMobileDevice() ? "10" : "20";
    if (pageSizeInput.value !== deviceDefaultPageSize) {
      pageSizeInput.value = deviceDefaultPageSize;
      reviewListPreferencesForm.requestSubmit();
    }
  }
  pageSizeInput?.addEventListener("change", () => reviewListPreferencesForm.requestSubmit());
  hideSubmittedInput?.addEventListener("change", () => reviewListPreferencesForm.requestSubmit());
}

showSubmittedDeleteFallbackDialog();
