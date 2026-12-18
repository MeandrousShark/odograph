// "Ends the next day" note for the manual trip form and the trip edit card.
//
// Both forms save an end time at or before the start time as an overnight
// trip, ending on the following day. The note beside the end time says so
// while the times are being entered. Listeners are delegated from the
// document, so edit cards swapped in by htmx are covered too. It loads as a
// classic browser script and as a CommonJS module, so the rule can be
// exercised without a browser.
(() => {
  "use strict";

  const NOTE_TEXT = "ends the next day";
  const TIME = /^(\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?$/;

  const timeSeconds = (value) => {
    const match = TIME.exec(String(value === null || value === undefined ? "" : value).trim());
    if (!match) return null;
    return Number(match[1]) * 3600 + Number(match[2]) * 60 + Number(match[3] || 0);
  };

  // Mirrors the server's rule: an end at or before the start is the next day.
  const endsNextDay = (start, end) => {
    const startSeconds = timeSeconds(start);
    const endSeconds = timeSeconds(end);
    return startSeconds !== null && endSeconds !== null && endSeconds <= startSeconds;
  };

  const updateNote = (form) => {
    if (!form || !form.querySelector) return;
    const note = form.querySelector("[data-next-day-note]");
    const start = form.querySelector('input[name="start_time"]');
    const end = form.querySelector('input[name="end_time"]');
    if (!note || !start || !end) return;
    const text = endsNextDay(start.value, end.value) ? NOTE_TEXT : "";
    // Rewriting the same text would repeat the announcement on every keystroke.
    if (note.textContent !== text) note.textContent = text;
  };

  const onTimeEdit = (event) => {
    const target = event.target;
    if (!target || !target.matches ||
        !target.matches('input[name="start_time"], input[name="end_time"]')) return;
    updateNote(target.closest ? target.closest("form") : null);
  };

  const NextDayNote = { NOTE_TEXT, endsNextDay, updateNote, onTimeEdit };

  if (typeof document !== "undefined" && document.addEventListener) {
    document.addEventListener("input", onTimeEdit);
    document.addEventListener("change", onTimeEdit);
  }
  if (typeof window !== "undefined") window.NextDayNote = NextDayNote;
  if (typeof module !== "undefined" && module.exports) module.exports = NextDayNote;
})();
