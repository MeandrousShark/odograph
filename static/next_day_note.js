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
  // The forms a time input's value can take: HH:MM, HH:MM:SS or
  // HH:MM:SS with a fraction. The server reads the fraction to the
  // microsecond, so this compares at the same precision; anything else is
  // left without a note.
  const TIME = /^(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?$/;

  const timeMicroseconds = (value) => {
    const match = TIME.exec(String(value === null || value === undefined ? "" : value));
    if (!match) return null;
    const [hours, minutes, seconds] = [match[1], match[2], match[3] || "0"].map(Number);
    if (hours > 23 || minutes > 59 || seconds > 59) return null;
    const fraction = Number((match[4] || "").slice(0, 6).padEnd(6, "0"));
    return ((hours * 60 + minutes) * 60 + seconds) * 1e6 + fraction;
  };

  // Mirrors the server's rule: an end at or before the start is the next day.
  const endsNextDay = (start, end) => {
    const startTime = timeMicroseconds(start);
    const endTime = timeMicroseconds(end);
    return startTime !== null && endTime !== null && endTime <= startTime;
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
