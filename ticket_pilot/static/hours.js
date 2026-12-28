// Recompute from the immutable server totals, replacing each editor's initial
// contribution once. Rapid edits and overlapping save responses cannot accumulate.
(() => {
  const summary = document.querySelector("[data-hours-today]");
  if (!summary) return;
  const editors = document.querySelectorAll("[data-hours-original]");
  const cards = summary.children;
  const weekStart = Date.parse(summary.dataset.hoursWeekStart);
  const weekEnd = weekStart + 7 * 86400000;
  function render(card, minutes) {
    const label = formatDurationMinutes(minutes) || "0 Hours";
    const full = card.querySelector("strong");
    if (full.textContent !== label) full.textContent = label;
    const compact = card.querySelector(".review-hours-compact-value");
    if (compact) {
      compact.textContent = minutes > 0 && minutes < 60 ? minutes + "m" : Number((minutes / 60).toFixed(2)) + "h";
      compact.setAttribute("aria-label", label);
    }
  }

  const rows = document.querySelectorAll("[data-row-date]");
  function monday(date) {
    const day = new Date(date);
    return day.getTime() - ((day.getUTCDay() + 6) % 7) * 86400000;
  }

  function refresh() {
    let today = Number(summary.dataset.todayMinutes);
    let week = Number(summary.dataset.weekMinutes);
    function add(date, minutes) {
      if (date === summary.dataset.hoursToday) today += minutes;
      const day = Date.parse(date);
      if (day >= weekStart && day < weekEnd) week += minutes;
    }
    for (const editor of editors) {
      if (editor.dataset.hoursExcluded === "true") continue;
      const work = editor.hasAttribute("data-active-job-card");
      const parse = work ? parseLocalTimeDisplay : parseTimeToMinutes;
      const date = editor.querySelector(work ? "[data-active-job-date-input]" : '[name="job_date"]')?.value;
      const start = editor.querySelector(work ? '[name="rounded_start_time"]' : '[name="start_time"]');
      const stop = editor.querySelector(work ? '[name="rounded_stop_time"]' : '[name="end_time"]');
      if (!date || !start || !stop) continue;
      const type = editor.querySelector('[name="entry_type"]:checked, input[type="hidden"][name="entry_type"]');
      const from = parse(start.value);
      const to = parse(stop.value);
      if (type?.value !== "ticket_note" && (from === null || to === null)) continue;
      const originalDate = editor.dataset.hoursDate;
      const original = Number(editor.dataset.hoursOriginal);
      // Retain the authoritative elapsed duration across DST changes until edited.
      const unchanged = date === originalDate && start.value === start.defaultValue && stop.value === stop.defaultValue
        && (!type || type.type === "hidden" || type.defaultChecked);
      const minutes = unchanged ? original : type?.value === "ticket_note" ? 0 : Math.max(0, to - from);
      add(originalDate, -original);
      add(date, minutes);
      // Editable Review has one owner. Each visible row still represents
      // its saved date until the next list render.
      for (const row of rows) {
        const rowDate = row.dataset.rowDate;
        const dayDelta = (date === rowDate ? minutes : 0) - (originalDate === rowDate ? original : 0);
        const weekDelta = (monday(date) === monday(rowDate) ? minutes : 0)
          - (monday(originalDate) === monday(rowDate) ? original : 0);
        row.querySelector("[data-day-hours]").textContent = formatDurationMinutes(Number(row.dataset.rowDay) + dayDelta) || "0 Hours";
        row.querySelector("[data-week-hours]").textContent = formatDurationMinutes(Number(row.dataset.rowWeek) + weekDelta) || "0 Hours";
      }
    }
    render(cards[0], today);
    render(cards[1], week);
  }
  window.refreshHourTotals = refresh;
  document.addEventListener("change", event => {
    if (event.target.matches('[name="job_date"], [name="entry_type"]')) refresh();
  });
})();
