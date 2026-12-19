// Behavioral tests for the "ends the next day" note on the manual trip form
// and the trip edit card. static/next_day_note.js and the manual form's own
// script run as-is in a small browser-shaped VM, so the Now buttons are
// exercised through the page's real handler.
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.join(__dirname, "..", "..");
const NOTE_PATH = path.join(ROOT, "static", "next_day_note.js");
const MANUAL_SCRIPT_PATH = path.join(ROOT, "app", "templates", "_manual_trip_script.html");
const NextDayNote = require(NOTE_PATH);

// Noon thirty in the display timezone, for the Now buttons.
const NOW = "2026-03-01T12:30:00Z";

function makeBrowser() {
  const listeners = new Map();
  const forms = [];

  const dispatch = (type, target) => {
    const event = { type, target, defaultPrevented: false, preventDefault() {} };
    for (const callback of listeners.get(type) || []) callback(event);
  };

  const makeForm = ({ start = "", end = "" } = {}) => {
    const note = { textContent: "", writes: 0 };
    const form = { note, fields: {} };
    const field = (name, value) => ({
      name,
      value,
      matches(selector) {
        return selector.split(",").some((part) => part.trim() === `input[name="${name}"]`);
      },
      closest(selector) {
        return selector === "form" ? form : null;
      },
      dispatchEvent(event) {
        dispatch(event.type, this);
        return true;
      },
    });
    form.fields.start_time = field("start_time", start);
    form.fields.end_time = field("end_time", end);
    form.querySelector = (selector) => {
      if (selector === "[data-next-day-note]") return note;
      const match = selector.match(/^input\[name="([^"]+)"\]$/);
      return match ? form.fields[match[1]] || null : null;
    };
    form.edit = (name, value) => {
      form.fields[name].value = value;
      dispatch("input", form.fields[name]);
    };
    forms.push(form);
    return form;
  };

  const document = {
    addEventListener(type, callback) {
      const callbacks = listeners.get(type) || [];
      callbacks.push(callback);
      listeners.set(type, callbacks);
    },
    getElementById() {
      return null;
    },
    // The manual page holds one form; its Now buttons look fields up by name.
    querySelector(selector) {
      const match = selector.match(/^\[name="([^"]+)"\]$/);
      return match && forms[0] ? forms[0].fields[match[1]] || null : null;
    },
  };

  class Event {
    constructor(type, init = {}) {
      this.type = type;
      this.bubbles = Boolean(init.bubbles);
    }
  }
  class FixedDate extends Date {
    constructor(...args) {
      if (args.length) super(...args);
      else super(NOW);
    }
  }

  const context = { console, document, Event, Date: FixedDate, Intl, Number, parseFloat };
  context.window = context;
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(NOTE_PATH, "utf8"), context, { filename: NOTE_PATH });

  const loadManualScript = () => {
    const source = fs.readFileSync(MANUAL_SCRIPT_PATH, "utf8")
      .replace(/\{\{ csp_nonce \}\}/g, "")
      .replace(/\{\{ csrf \}\}/g, "test-token")
      .replace(/\{\{ display_tz \}\}/g, "UTC")
      .replace(/\{\{ map_tile_url \| tojson \}\}/g, '"/tiles/{z}/{x}/{y}.png"')
      .replace(/\{\{ map_tile_attribution \| tojson \}\}/g, '"test tiles"')
      .replace(/^.*?<script[^>]*>/s, "")
      .replace(/<\/script>\s*$/s, "");
    vm.runInContext(source, context, { filename: MANUAL_SCRIPT_PATH });
  };

  const clickNow = (fieldName) => {
    const button = {
      dataset: { timeNowField: fieldName },
      closest(selector) {
        return selector === "[data-time-now-field]" ? this : null;
      },
    };
    dispatch("click", button);
  };

  return { makeForm, loadManualScript, clickNow };
}

test("an end at or before the start ends the next day", () => {
  const { endsNextDay } = NextDayNote;
  assert.strictEqual(endsNextDay("09:00", "08:59"), true);
  assert.strictEqual(endsNextDay("09:00", "09:00"), true);
  assert.strictEqual(endsNextDay("23:30", "00:15"), true);
  assert.strictEqual(endsNextDay("09:00:30", "09:00"), true);
  assert.strictEqual(endsNextDay("09:00", "09:01"), false);
  assert.strictEqual(endsNextDay("09:00", "09:00:01"), false);
  assert.strictEqual(endsNextDay("", "08:00"), false);
  assert.strictEqual(endsNextDay("09:00", ""), false);
  assert.strictEqual(endsNextDay(null, undefined), false);
  // Fractions count to the microsecond, as the server parses them.
  assert.strictEqual(endsNextDay("09:00", "09:00:00.5"), false);
  assert.strictEqual(endsNextDay("09:00:00.5", "09:00:00.25"), true);
  assert.strictEqual(endsNextDay("09:00:00.500", "09:00:00.5"), true);
  assert.strictEqual(endsNextDay("09:00:00.1234567", "09:00:00.1234561"), true);
  assert.strictEqual(endsNextDay("09:00:00.123456", "09:00:00.123457"), false);
  // Values the server refuses get no note.
  assert.strictEqual(endsNextDay("9:00", "08:00"), false);
  assert.strictEqual(endsNextDay("09:00", "24:00"), false);
  assert.strictEqual(endsNextDay("09:60", "08:00"), false);
});

test("the edit card's note follows edits to either time and clearing", () => {
  const browser = makeBrowser();
  const card = browser.makeForm({ start: "09:00", end: "09:30" });

  card.edit("end_time", "08:00");
  assert.strictEqual(card.note.textContent, "ends the next day");
  card.edit("end_time", "09:00");
  assert.strictEqual(card.note.textContent, "ends the next day");
  card.edit("start_time", "07:00");
  assert.strictEqual(card.note.textContent, "");
  card.edit("start_time", "10:00");
  assert.strictEqual(card.note.textContent, "ends the next day");
  card.edit("end_time", "");
  assert.strictEqual(card.note.textContent, "");
  card.edit("end_time", "09:59");
  card.edit("start_time", "");
  assert.strictEqual(card.note.textContent, "");
});

test("the note is only rewritten when it changes, so it is not re-announced", () => {
  const browser = makeBrowser();
  const card = browser.makeForm({ start: "09:00" });
  let writes = 0;
  let text = "";
  Object.defineProperty(card.note, "textContent", {
    get() { return text; },
    set(value) { writes += 1; text = value; },
  });

  card.edit("end_time", "08:00");
  card.edit("end_time", "08:30");
  card.edit("end_time", "08:45");
  assert.strictEqual(text, "ends the next day");
  assert.strictEqual(writes, 1);
});

test("the manual form's note follows its Now buttons and clearing", () => {
  const browser = makeBrowser();
  const form = browser.makeForm({ start: "13:00" });
  browser.loadManualScript();

  browser.clickNow("end_time");
  assert.strictEqual(form.fields.end_time.value, "12:30");
  assert.strictEqual(form.note.textContent, "ends the next day");

  form.edit("start_time", "08:00");
  assert.strictEqual(form.note.textContent, "");

  // Now on the start makes it equal to the end, which is still next day.
  browser.clickNow("start_time");
  assert.strictEqual(form.fields.start_time.value, "12:30");
  assert.strictEqual(form.note.textContent, "ends the next day");

  form.edit("end_time", "");
  assert.strictEqual(form.note.textContent, "");

  browser.clickNow("end_time");
  assert.strictEqual(form.note.textContent, "ends the next day");
  form.edit("start_time", "");
  assert.strictEqual(form.note.textContent, "");
});
