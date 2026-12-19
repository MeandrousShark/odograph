// Brief "Saved" mark for trip detail's autosaving fields.
//
// Each field container carries `data-autosave-field` and holds one
// `data-saved-mark` live region. The mark shows only when the field's latest
// save succeeds: a failed save shows none (the page's request error alert
// covers it), and so does a save that a later edit or save of the same field
// has overtaken. It loads as a classic browser script and as a CommonJS
// module, so it can be exercised without a browser.
(() => {
  "use strict";

  const SAVED_TEXT = "Saved";
  const SHOW_MS = 2000;

  const createAutosaveMarks = (timers) => {
    const fields = new Map();
    const pending = new Map();

    const fieldOf = (elt) =>
      (elt && elt.closest ? elt.closest("[data-autosave-field]") : null);

    const stateOf = (field) => {
      let state = fields.get(field);
      if (!state) {
        state = { generation: 0, timer: null };
        fields.set(field, state);
      }
      return state;
    };

    const hide = (field, state) => {
      if (state.timer !== null) timers.clearTimeout(state.timer);
      state.timer = null;
      const mark = field.querySelector("[data-saved-mark]");
      if (mark && mark.textContent !== "") mark.textContent = "";
    };

    // Any edit makes an earlier save stale for its field.
    const edited = (elt) => {
      const field = fieldOf(elt);
      if (!field) return;
      const state = stateOf(field);
      state.generation += 1;
      hide(field, state);
    };

    const requested = (xhr, elt) => {
      const field = fieldOf(elt);
      if (!field || !xhr) return;
      const state = stateOf(field);
      state.generation += 1;
      hide(field, state);
      pending.set(xhr, { field, generation: state.generation });
    };

    const completed = (xhr, successful) => {
      const entry = pending.get(xhr);
      if (!entry) return;
      pending.delete(xhr);
      const state = stateOf(entry.field);
      if (!successful || state.generation !== entry.generation) return;
      const mark = entry.field.querySelector("[data-saved-mark]");
      if (!mark) return;
      mark.textContent = SAVED_TEXT;
      state.timer = timers.setTimeout(() => {
        state.timer = null;
        mark.textContent = "";
      }, SHOW_MS);
    };

    return { edited, requested, completed };
  };

  const install = (doc, timers) => {
    const marks = createAutosaveMarks(timers);
    doc.addEventListener("input", (event) => marks.edited(event.target));
    doc.addEventListener("htmx:beforeRequest", (event) => {
      if (event.defaultPrevented) return;
      marks.requested(event.detail.xhr, event.detail.elt);
    });
    doc.addEventListener("htmx:afterRequest", (event) => {
      marks.completed(event.detail.xhr, event.detail.successful);
    });
    return marks;
  };

  const AutosaveMark = { SAVED_TEXT, SHOW_MS, createAutosaveMarks, install };

  if (typeof window !== "undefined") {
    window.AutosaveMark = AutosaveMark;
    if (typeof document !== "undefined") {
      install(document, {
        setTimeout: window.setTimeout.bind(window),
        clearTimeout: window.clearTimeout.bind(window),
      });
    }
  }
  if (typeof module !== "undefined" && module.exports) module.exports = AutosaveMark;
})();
