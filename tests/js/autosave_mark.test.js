// Behavioral tests for trip detail's saved mark. static/autosave_mark.js
// runs as-is in a small browser-shaped VM and is driven by the htmx events
// an autosave dispatches.
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SCRIPT_PATH = path.join(__dirname, "..", "..", "static", "autosave_mark.js");

function makeBrowser() {
  const listeners = new Map();
  const timers = new Map();
  let nextTimer = 1;
  let nextXhr = 1;

  const emit = (type, detail, target) => {
    const event = { type, detail, target, defaultPrevented: false, preventDefault() {} };
    for (const callback of listeners.get(type) || []) callback(event);
  };

  const makeField = () => {
    const mark = { textContent: "" };
    const field = {
      mark,
      querySelector(selector) {
        return selector === "[data-saved-mark]" ? mark : null;
      },
    };
    field.control = {
      closest(selector) {
        return selector === "[data-autosave-field]" ? field : null;
      },
    };
    return field;
  };

  const window = {
    setTimeout(callback) {
      const id = nextTimer++;
      timers.set(id, callback);
      return id;
    },
    clearTimeout(id) {
      timers.delete(id);
    },
  };
  const document = {
    addEventListener(type, callback) {
      const callbacks = listeners.get(type) || [];
      callbacks.push(callback);
      listeners.set(type, callbacks);
    },
  };
  const context = { console, document, window };
  vm.createContext(context);
  vm.runInContext(fs.readFileSync(SCRIPT_PATH, "utf8"), context, { filename: SCRIPT_PATH });

  return {
    makeField,
    // Starts an autosave from the field's control and returns its xhr.
    save(field) {
      const xhr = { id: nextXhr++ };
      emit("htmx:beforeRequest", { elt: field.control, xhr });
      return xhr;
    },
    finish(xhr, successful) {
      emit("htmx:afterRequest", { xhr, successful });
    },
    type(field) {
      emit("input", undefined, field.control);
    },
    runTimers() {
      const pending = [...timers.values()];
      timers.clear();
      pending.forEach((callback) => callback());
    },
  };
}

test("a successful autosave shows a brief saved mark", () => {
  const browser = makeBrowser();
  const field = browser.makeField();

  browser.finish(browser.save(field), true);
  assert.strictEqual(field.mark.textContent, "Saved");

  browser.runTimers();
  assert.strictEqual(field.mark.textContent, "");
});

test("a failed autosave shows no mark", () => {
  const browser = makeBrowser();
  const field = browser.makeField();

  browser.finish(browser.save(field), false);
  assert.strictEqual(field.mark.textContent, "");
});

test("a save overtaken by a later save of the same field shows no mark", () => {
  const browser = makeBrowser();
  const field = browser.makeField();

  const first = browser.save(field);
  const second = browser.save(field);
  browser.finish(first, true);
  assert.strictEqual(field.mark.textContent, "");

  browser.finish(second, true);
  assert.strictEqual(field.mark.textContent, "Saved");
});

test("a save overtaken by a later edit of the same field shows no mark", () => {
  const browser = makeBrowser();
  const field = browser.makeField();

  const xhr = browser.save(field);
  browser.type(field);
  browser.finish(xhr, true);
  assert.strictEqual(field.mark.textContent, "");
});

test("a new edit hides a shown mark", () => {
  const browser = makeBrowser();
  const field = browser.makeField();

  browser.finish(browser.save(field), true);
  browser.type(field);
  assert.strictEqual(field.mark.textContent, "");
});

test("fields are tracked separately", () => {
  const browser = makeBrowser();
  const purpose = browser.makeField();
  const notes = browser.makeField();

  const purposeSave = browser.save(purpose);
  browser.type(notes);
  browser.finish(purposeSave, true);
  assert.strictEqual(purpose.mark.textContent, "Saved");
  assert.strictEqual(notes.mark.textContent, "");
});

test("requests outside an autosaving field are ignored", () => {
  const browser = makeBrowser();
  const outside = { closest: () => null };
  const xhr = { id: "other" };
  assert.doesNotThrow(() => {
    browser.finish(xhr, true);
  });
  const field = browser.makeField();
  field.control = outside;
  browser.finish(browser.save(field), true);
  assert.strictEqual(field.mark.textContent, "");
});
