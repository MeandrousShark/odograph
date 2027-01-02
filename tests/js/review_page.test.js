// Behavioral tests for the inline Review page controller. The template
// script is loaded as-is in a small browser-shaped VM, so these exercise
// htmx event ordering and live form state instead of copying its handlers.
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SCRIPT_PATH = path.join(
  __dirname,
  "..",
  "..",
  "app",
  "templates",
  "review.html"
);
const ReviewState = require(
  path.join(__dirname, "..", "..", "static", "review_state.js")
);

function makeAttributeStore() {
  const attributes = new Map();
  return {
    hasAttribute(name) {
      return attributes.has(name);
    },
    getAttribute(name) {
      return attributes.get(name) ?? null;
    },
    setAttribute(name, value) {
      attributes.set(name, String(value));
    },
    removeAttribute(name) {
      attributes.delete(name);
    },
  };
}

// Just enough of Leaflet to build a map. Like the real library, a
// non-finite coordinate throws when it becomes a LatLng.
function makeLeaflet() {
  const maps = [];
  const latLng = (point) => {
    if (!point.every(Number.isFinite)) throw new Error(`Invalid LatLng object: (${point})`);
    return point;
  };
  const bounds = { pad() { return this; }, isValid() { return true; } };
  const layer = () => ({
    addTo(map) {
      map.layers.push(this);
      return this;
    },
    getBounds() {
      return bounds;
    },
  });
  return {
    maps,
    Browser: { mobile: false },
    map(element) {
      const map = {
        element,
        layers: [],
        removed: false,
        fitBounds() {},
        invalidateSize() {},
        remove() { this.removed = true; },
      };
      maps.push(map);
      return map;
    },
    latLngBounds(points) {
      points.forEach(latLng);
      return bounds;
    },
    tileLayer() { return layer(); },
    geoJSON() { return layer(); },
    polyline(points) {
      points.forEach(latLng);
      return layer();
    },
    marker(point) {
      latLng(point);
      return layer();
    },
  };
}

// A #review-map element as _review_card.html renders it.
function mapElement(startLat, startLon, endLat, endLon) {
  return {
    id: "review-map",
    offsetWidth: 0,
    offsetHeight: 0,
    dataset: { startLat, startLon, endLat, endLon },
  };
}

function makeBrowser({ initialMap = null } = {}) {
  const listeners = new Map();
  const bodyListeners = new Map();
  const requests = [];
  let currentForm;
  let nextRequestId = 1;
  let context;
  let observedUndoAction = null;
  let currentCard = {
    id: "review-card",
    isConnected: true,
    renderedBy: null,
  };

  const addListener = (store, type, callback) => {
    const callbacks = store.get(type) || [];
    callbacks.push(callback);
    store.set(type, callbacks);
  };

  const control = (id, name, value = "", tagName = "input") => {
    const attrs = makeAttributeStore();
    const item = {
      ...attrs,
      id,
      name,
      value,
      tagName,
      disabled: false,
      checked: false,
      isConnected: true,
      closest(selector) {
        return selector === "form" ? currentForm : null;
      },
      getAttribute(name) {
        if (name === "hx-post") {
          if (id === "review-next") return "/review/42/tag";
          if (id === "review-skip") return "/review/42/skip";
        }
        return attrs.getAttribute(name);
      },
      matches(selector) {
        if (selector === "#review-form [data-purpose-input]") return name === "purpose";
        return selector === "#review-form input[name=\"category\"]" && name === "category";
      },
    };
    return item;
  };

  const formAttrs = makeAttributeStore();
  const fields = {
    purpose: control("review-purpose", "purpose", "old purpose"),
    notes: control("review-notes", "notes", "old notes"),
    vehicle: control("review-vehicle", "vehicle_id", "7", "select"),
    exclusion: control("review-exclusion", "exclusion", "", "select"),
    category: control("review-business", "category", "business"),
    from: control("review-from", "from", "2026-09-01"),
    to: control("review-to", "to", "2026-09-30"),
    filterVehicle: control("review-filter-vehicle", "vehicle", "7"),
    q: control("review-q", "q", "client"),
  };
  fields.category.checked = true;
  fields.personal = control("review-personal", "category", "personal");
  const controls = [
    fields.purpose,
    fields.notes,
    fields.vehicle,
    fields.exclusion,
    fields.category,
  ];
  const next = control("review-next", "");
  const skip = control("review-skip", "");
  const undo = control("review-undo", "");
  controls.push(next, skip, undo);

  const form = {
    ...formAttrs,
    isConnected: true,
    elements: {
      from: fields.from,
      to: fields.to,
      vehicle: fields.filterVehicle,
      q: fields.q,
    },
    querySelector(selector) {
      if (selector === 'input[name="category"]:checked') {
        if (fields.category.checked) return fields.category;
        return fields.personal.checked ? fields.personal : null;
      }
      if (selector === 'input[name="category"][value="business"]') return fields.category;
      if (selector === 'input[name="category"][value="personal"]') return fields.personal;
      return null;
    },
    querySelectorAll(selector) {
      if (selector === "input, select, textarea, button") return controls;
      if (selector === "[data-review-disabled-before-write]") {
        return controls.filter((item) => item.hasAttribute("data-review-disabled-before-write"));
      }
      return [];
    },
  };
  currentForm = form;

  const body = {
    isConnected: true,
    addEventListener(type, callback) {
      addListener(bodyListeners, type, callback);
    },
  };
  const announcer = {
    id: "review-announcer",
    writes: 0,
    text: "",
    get textContent() { return this.text; },
    set textContent(value) { this.writes += 1; this.text = value; },
  };
  const makeCard = (parts, map = null) => ({
    id: "review-card",
    parts,
    querySelector(selector) {
      if (selector === "#review-map") return map;
      return selector in this.parts ? { textContent: this.parts[selector] } : null;
    },
  });
  let pageCard = makeCard({ ".review-remaining": "5 remaining" });

  const document = {
    body,
    documentElement: {
      contains(item) {
        return Boolean(item && item.isConnected);
      },
    },
    addEventListener(type, callback) {
      addListener(listeners, type, callback);
    },
    getElementById(id) {
      if (id === "review-form") return currentForm;
      if (id === "review-next") return next;
      if (id === "review-skip") return skip;
      if (id === "review-undo") return undo;
      if (id === "review-announcer") return announcer;
      if (id === "review-card") return pageCard;
      if (id === "review-map") return initialMap;
      return null;
    },
    querySelector(selector) {
      if (selector === "#review-card" && currentCard.isConnected) return currentCard;
      return null;
    },
  };

  const emit = (type, detail) => {
    const event = {
      detail,
      defaultPrevented: false,
      preventDefault() {
        this.defaultPrevented = true;
      },
    };
    for (const callback of listeners.get(type) || []) callback(event);
    return event;
  };

  const dispatch = (type, target) => {
    const event = { target, defaultPrevented: false, preventDefault() {} };
    for (const callback of listeners.get(type) || []) callback(event);
    return event;
  };

  const collect = (source, values) => {
    if (values) return { ...values };
    if (source === body) return {};
    return {
      purpose: fields.purpose.value,
      notes: fields.notes.value,
      vehicle_id: fields.vehicle.value,
      exclusion: fields.exclusion.value,
      category: fields.category.checked ? fields.category.value : "",
      from: fields.from.value,
      to: fields.to.value,
      vehicle: fields.filterVehicle.value,
      q: fields.q.value,
    };
  };

  // The same event detail htmx 1.9.12 builds. The swap an htmx.ajax caller
  // asks for is in `etc`, never in `requestConfig`.
  const issue = (method, path, options = {}) => {
    const source = options.source || body;
    const xhr = { id: nextRequestId++ };
    const parameters = collect(source, options.values);
    const target = typeof options.target === "string"
      ? document.querySelector(options.target)
      : options.target || null;
    const detail = {
      elt: source,
      xhr,
      target,
      requestConfig: {
        boosted: undefined,
        useUrlParams: false,
        parameters,
        unfilteredParameters: parameters,
        headers: {},
        target,
        verb: method.toLowerCase(),
        errors: [],
        withCredentials: false,
        timeout: 0,
        path,
        triggeringEvent: undefined,
      },
      etc: { values: options.values, targetOverride: target, swapOverride: options.swap },
      boosted: undefined,
      select: null,
      pathInfo: { requestPath: path, finalRequestPath: path, anchor: undefined },
    };
    const event = emit("htmx:beforeRequest", detail);
    if (event.defaultPrevented) return Promise.resolve({ cancelled: true });
    const request = { method, path, source, xhr, parameters, detail };
    requests.push(request);
    return new Promise((resolve, reject) => {
      request.resolve = resolve;
      request.reject = reject;
    });
  };

  const wired = [];
  let haltNextAjax = null;
  const htmx = {
    process(element) { wired.push(element); },
    ajax(method, path, options) {
      // A validation halt resolves the promise before htmx:beforeRequest, and
      // a bad target rejects it there.
      if (haltNextAjax) {
        const how = haltNextAjax;
        haltNextAjax = null;
        return how === "reject" ? Promise.reject(new Error("halted")) : Promise.resolve();
      }
      if (path.endsWith("/undo")) observedUndoAction = context.lastReviewAction;
      return issue(method, path, options);
    },
  };

  const L = makeLeaflet();
  context = {
    console,
    document,
    htmx,
    L,
    getComputedStyle() {
      return { getPropertyValue: () => "" };
    },
    window: null,
    ReviewState,
    Promise,
    queueMicrotask,
    setTimeout,
    clearTimeout,
    cancelAnimationFrame() {},
    requestAnimationFrame() { return 1; },
  };
  vm.createContext(context);
  context.window = context;

  let source = fs.readFileSync(SCRIPT_PATH, "utf8");
  const scriptStart = source.indexOf('<script nonce="{{ csp_nonce }}">') + '<script nonce="{{ csp_nonce }}">'.length;
  const scriptEnd = source.indexOf("</script>", scriptStart);
  source = source.slice(scriptStart, scriptEnd)
    .replace(/\{\{ map_tile_url \| tojson \}\}/g, '"/tiles/{z}/{x}/{y}.png"')
    .replace(/\{\{ map_tile_attribution \| tojson \}\}/g, '"test tiles"');
  vm.runInContext(source, context, { filename: SCRIPT_PATH });

  // With no swap asked for, htmx takes hx-swap from the source or its
  // ancestors. Nothing above a request from the body sets one, which leaves
  // the default.
  const swapStyle = (detail) => detail.etc.swapOverride ||
    (detail.elt === body ? "innerHTML" : "outerHTML");

  const complete = async (request, successful, { detachForm = false, offline = false } = {}) => {
    if (detachForm) {
      for (const item of controls) item.isConnected = false;
      form.isConnected = false;
      currentForm = null;
      if (successful && /\/review\/\d+\/(?:tag|skip)$/.test(request.path)) {
        currentCard.isConnected = false;
        currentCard = {
          id: "review-card",
          isConnected: true,
          renderedBy: null,
        };
      }
    }
    if (successful && request.path.endsWith("/undo") && request.detail.target === currentCard &&
        swapStyle(request.detail) === "outerHTML") {
      currentCard.renderedBy = request;
    }
    emit("htmx:afterRequest", {
      ...request.detail,
      successful,
    });
    // htmx rejects its promise for a request that never got a response.
    if (offline) request.reject?.(new Error("offline"));
    else request.resolve?.();
    await flush();
  };

  // htmx:afterSettle for a card replacement passes the new card; an autosave
  // passes the existing one (`same: true`). Only the pieces the announcer
  // reads are modeled.
  const settle = (parts, { same = false, elt, map = null } = {}) => {
    let card;
    if (same) card = pageCard;
    else card = pageCard = makeCard(parts, map);
    const event = { target: body, detail: { elt: elt || card } };
    for (const callback of bodyListeners.get("htmx:afterSettle") || []) callback(event);
  };

  // htmx:afterSwap fires with the new card before htmx settles it, and with
  // the card already on screen (`same: true`) after an hx-swap="none" save.
  const swap = ({ same = false } = {}) => {
    const card = same ? pageCard : (pageCard = makeCard({}));
    for (const callback of bodyListeners.get("htmx:afterSwap") || []) {
      callback({ target: body, detail: { elt: card } });
    }
    return card;
  };

  return {
    context,
    maps: L.maps,
    announcer,
    settle,
    swap,
    wired,
    dispatch,
    body,
    form,
    fields,
    next,
    skip,
    undo,
    controls,
    get reviewCard() {
      return currentCard;
    },
    requests,
    issue,
    complete,
    restoreForm() {
      currentForm = form;
      form.isConnected = true;
      for (const item of controls) item.isConnected = true;
    },
    observedUndoAction: () => observedUndoAction,
    haltNextAjax(how = "resolve") { haltNextAjax = how; },
  };
}

async function flush() {
  for (let index = 0; index < 8; index += 1) await Promise.resolve();
}

test("queued Next does not record Undo state and replays with newer visible fields", async () => {
  const browser = makeBrowser();
  const autosave = browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });

  browser.fields.notes.value = "latest notes";
  const queuedNext = browser.issue("POST", "/review/42/tag", { source: browser.next });
  assert.strictEqual(browser.context.pendingReviewAction, null);
  assert.strictEqual(browser.requests.length, 1);

  await browser.complete(browser.requests[0], true);
  assert.strictEqual(await queuedNext.then((result) => result.cancelled), true);
  assert.strictEqual(browser.requests.length, 2);
  assert.strictEqual(browser.requests[1].path, "/review/42/tag");
  assert.strictEqual(browser.requests[1].parameters.notes, "latest notes");
  assert.strictEqual(browser.context.pendingReviewAction.tripId, "42");
  await autosave;
});

test("an advancing request locks fields and restores their prior state after failure", async () => {
  const browser = makeBrowser();
  browser.fields.category.checked = false;
  browser.next.disabled = true;
  const request = browser.issue("POST", "/review/42/skip", { source: browser.skip });

  assert.ok(browser.controls.every((control) => control.disabled));
  assert.strictEqual(browser.form.getAttribute("aria-busy"), "true");

  await browser.complete(browser.requests[0], false);
  assert.strictEqual(browser.form.getAttribute("aria-busy"), null);
  assert.strictEqual(browser.next.disabled, true);
  assert.strictEqual(browser.skip.disabled, false);
  assert.strictEqual(browser.fields.notes.disabled, false);
  await request;
});

test("successful card swaps discard queued writes from detached sources", async () => {
  const browser = makeBrowser();
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
  assert.strictEqual(browser.requests.length, 1);

  await browser.complete(browser.requests[0], true, { detachForm: true });
  assert.strictEqual(browser.requests.length, 1);
  assert.strictEqual(browser.context.lastReviewAction.tripId, "42");
});

test("queued Undo resolves and renders into the replacement review card", async () => {
  const browser = makeBrowser();
  const originalCard = browser.reviewCard;
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  browser.issue("POST", "/review/42/undo", {
    source: browser.body,
    target: "#review-card",
    swap: "outerHTML",
    values: { kind: "tag", from: "", to: "", vehicle: "", q: "" },
  });
  assert.strictEqual(browser.requests.length, 1);

  await browser.complete(browser.requests[0], true, { detachForm: true });
  const replacementCard = browser.reviewCard;
  assert.notStrictEqual(replacementCard, originalCard);
  assert.strictEqual(originalCard.isConnected, false);
  assert.strictEqual(browser.requests.length, 2);
  assert.strictEqual(browser.requests[1].detail.target, replacementCard);

  await browser.complete(browser.requests[1], true);
  assert.strictEqual(browser.reviewCard.renderedBy, browser.requests[1]);
});

test("queued Undo replays after action bookkeeping and preserves failed Undo state", async () => {
  const browser = makeBrowser();
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  browser.issue("POST", "/review/42/undo", {
    source: browser.body,
    target: "#review-card",
    swap: "outerHTML",
    values: { kind: "tag", from: "", to: "", vehicle: "", q: "" },
  });
  assert.strictEqual(browser.requests.length, 1);

  await browser.complete(browser.requests[0], true, { detachForm: true });
  assert.strictEqual(browser.observedUndoAction()?.tripId, "42");
  assert.strictEqual(browser.requests.length, 2);

  await browser.complete(browser.requests[1], false);
  assert.ok(browser.context.lastReviewAction);

  browser.context.triggerReviewUndo();
  assert.strictEqual(browser.undo.disabled, true);
  assert.strictEqual(browser.requests.length, 3);
  await browser.complete(browser.requests[2], true);
  assert.strictEqual(browser.context.lastReviewAction, null);
  assert.strictEqual(browser.undo.disabled, true);
});

test("Undo clicked during a field save replaces the card when it is replayed", async () => {
  const browser = makeBrowser();
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  await browser.complete(browser.requests[0], true, { detachForm: true });
  browser.restoreForm();

  browser.issue("POST", "/trips/43/notes", { source: browser.fields.notes });
  browser.dispatch("click", browser.undo);
  assert.strictEqual(browser.requests.length, 2);

  await browser.complete(browser.requests[1], true);
  assert.strictEqual(browser.requests.length, 3);
  assert.strictEqual(browser.requests[2].path, "/review/42/undo");
  assert.strictEqual(browser.requests[2].parameters.kind, "tag");
  await browser.complete(browser.requests[2], true);
  assert.strictEqual(browser.reviewCard.renderedBy, browser.requests[2]);
});

test("a field save replayed after a failure sends the latest values and its own swap", async () => {
  for (const [name, path] of [["purpose", "/trips/42/purpose"], ["exclusion", "/review/42/exclusion"]]) {
    const browser = makeBrowser();
    browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
    browser.issue("POST", path, { source: browser.fields[name] });
    assert.strictEqual(browser.requests.length, 1);

    browser.fields.notes.value = "latest notes";
    browser.fields[name].value = "latest value";
    await browser.complete(browser.requests[0], false);
    assert.strictEqual(browser.requests.length, 2);
    assert.strictEqual(browser.requests[1].path, path);
    assert.strictEqual(browser.requests[1].parameters.notes, "latest notes");
    assert.strictEqual(browser.requests[1].parameters[name], "latest value");
    assert.strictEqual(browser.requests[1].source, browser.fields[name]);
    assert.strictEqual(browser.requests[1].detail.etc.swapOverride, undefined);
  }
});

// A page whose last action was Next on `tripId`, showing a card again.
async function browserWithUndo(tripId = "41") {
  const browser = makeBrowser();
  const source = browser.next;
  const post = source.getAttribute;
  source.getAttribute = (name) => (name === "hx-post" ? `/review/${tripId}/tag` : post(name));
  browser.issue("POST", `/review/${tripId}/tag`, { source });
  await browser.complete(browser.requests[0], true, { detachForm: true });
  source.getAttribute = post;
  browser.restoreForm();
  assert.strictEqual(browser.context.lastReviewAction.tripId, tripId);
  assert.strictEqual(browser.undo.disabled, false);
  return browser;
}

const ADVANCES = [["next", "/review/42/tag"], ["skip", "/review/42/skip"]];

test("Undo waits while Next or Skip is queued or in flight, and a failure keeps it", async () => {
  for (const [name, path] of ADVANCES) {
    const browser = await browserWithUndo();
    const undoDoesNothing = () => {
      assert.strictEqual(browser.undo.disabled, true);
      const sent = browser.requests.length;
      browser.dispatch("click", browser.undo);
      assert.strictEqual(browser.requests.length, sent);
      assert.strictEqual(browser.context.undoRequestInFlight, null);
    };

    browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
    assert.strictEqual(browser.undo.disabled, false);
    browser.issue("POST", path, { source: browser[name] });
    undoDoesNothing();

    await browser.complete(browser.requests[1], true);
    assert.strictEqual(browser.requests[2].path, path);
    undoDoesNothing();

    await browser.complete(browser.requests[2], false);
    assert.strictEqual(browser.requests.length, 3);
    assert.strictEqual(browser.context.lastReviewAction.tripId, "41");
    assert.strictEqual(browser.undo.disabled, false);
  }
});

test("a successful queued advance replaces the earlier Undo action", async () => {
  for (const [name, path] of ADVANCES) {
    const browser = await browserWithUndo();
    browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
    browser.issue("POST", path, { source: browser[name] });
    await browser.complete(browser.requests[1], true);
    await browser.complete(browser.requests[2], true, { detachForm: true });
    assert.strictEqual(browser.context.lastReviewAction.tripId, "42");
    assert.strictEqual(browser.undo.disabled, false);

    browser.dispatch("click", browser.undo);
    assert.strictEqual(browser.requests[3].path, "/review/42/undo");
  }
});

test("an advance dropped with its card no longer holds Undo", async () => {
  const browser = await browserWithUndo();
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  browser.issue("POST", "/review/42/skip", { source: browser.skip });
  await browser.complete(browser.requests[1], true, { detachForm: true });
  assert.strictEqual(browser.requests.length, 2);
  assert.strictEqual(browser.undo.disabled, false);
});

for (const how of ["resolve", "reject"]) test(`after a halted replay (${how}) the next press waits behind an active save`, async () => {
  const browser = await browserWithUndo();
  browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  browser.haltNextAjax(how);
  await browser.complete(browser.requests[1], true);
  assert.strictEqual(browser.requests.length, 2);
  assert.strictEqual(browser.undo.disabled, false);

  browser.issue("POST", "/trips/42/purpose", { source: browser.fields.purpose });
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  assert.strictEqual(browser.requests.length, 3);

  await browser.complete(browser.requests[2], true);
  assert.strictEqual(browser.requests.length, 4);
  assert.strictEqual(browser.requests[3].path, "/review/42/tag");
});

for (const how of ["resolve", "reject"]) test(`a halted Undo replay (${how}) can be pressed again`, async () => {
  const browser = await browserWithUndo();
  browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
  browser.dispatch("click", browser.undo);
  assert.strictEqual(browser.undo.disabled, true);
  browser.haltNextAjax(how);
  await browser.complete(browser.requests[1], true);
  assert.strictEqual(browser.requests.length, 2);
  assert.strictEqual(browser.undo.disabled, false);

  browser.dispatch("click", browser.undo);
  assert.strictEqual(browser.requests.length, 3);
  assert.ok(browser.requests[2].path.endsWith("/undo"));
});

test("a replayed Next that goes offline frees the queue", async () => {
  const browser = await browserWithUndo();
  browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  await browser.complete(browser.requests[1], true);
  await browser.complete(browser.requests[2], false, { offline: true });
  assert.strictEqual(browser.undo.disabled, false);

  browser.issue("POST", "/review/42/tag", { source: browser.next });
  assert.strictEqual(browser.requests.length, 4);
});

test("active Undo locks Review fields and restores them after failure", async () => {
  const browser = makeBrowser();
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  await browser.complete(browser.requests[0], true, { detachForm: true });
  browser.restoreForm();
  browser.context.triggerReviewUndo();
  assert.strictEqual(browser.requests.length, 2);
  assert.ok(browser.controls.every((control) => control.disabled));

  browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
  browser.issue("POST", "/review/42/skip", { source: browser.skip });
  assert.strictEqual(browser.requests.length, 2);

  await browser.complete(browser.requests[1], false);
  assert.strictEqual(browser.form.getAttribute("aria-busy"), null);
  assert.strictEqual(browser.fields.notes.disabled, false);
  assert.strictEqual(browser.skip.disabled, false);
  // The Skip is still queued, so Undo waits for it.
  assert.strictEqual(browser.undo.disabled, true);
  assert.strictEqual(browser.requests.length, 3);
  await browser.complete(browser.requests[2], true);
  assert.strictEqual(browser.requests.length, 4);
  await browser.complete(browser.requests[3], false);
  assert.strictEqual(browser.undo.disabled, false);
});

test("successful Undo swaps away locked sources and drops their queued writes", async () => {
  const browser = makeBrowser();
  browser.issue("POST", "/review/42/tag", { source: browser.next });
  await browser.complete(browser.requests[0], true, { detachForm: true });
  browser.restoreForm();
  browser.context.triggerReviewUndo();
  browser.issue("POST", "/trips/42/notes", { source: browser.fields.notes });
  assert.strictEqual(browser.requests.length, 2);

  await browser.complete(browser.requests[1], true, { detachForm: true });
  assert.strictEqual(browser.requests.length, 2);
  assert.strictEqual(browser.context.lastReviewAction, null);
});

function changePurpose(browser, value) {
  browser.fields.purpose.value = value;
  browser.dispatch("change", browser.fields.purpose);
}

test("a nonblank purpose checks Business when no category is chosen", () => {
  const browser = makeBrowser();
  browser.fields.category.checked = false;
  browser.next.disabled = true;

  changePurpose(browser, "Client visit");

  assert.strictEqual(browser.fields.category.checked, true);
  assert.strictEqual(browser.fields.personal.checked, false);
  assert.strictEqual(browser.next.disabled, false);
  // Nothing was submitted: the category still only commits on Next.
  assert.strictEqual(browser.requests.length, 0);
});

test("a whitespace-only or cleared purpose leaves the category alone", () => {
  const browser = makeBrowser();
  browser.fields.category.checked = false;
  browser.next.disabled = true;

  changePurpose(browser, "   ");
  changePurpose(browser, "");

  assert.strictEqual(browser.fields.category.checked, false);
  assert.strictEqual(browser.next.disabled, true);
});

test("a purpose edit never overrides a chosen category or unchecks one", () => {
  const browser = makeBrowser();
  browser.fields.category.checked = false;
  browser.fields.personal.checked = true;
  browser.context.syncReviewCategorySelection();

  changePurpose(browser, "Client visit");
  assert.strictEqual(browser.fields.personal.checked, true);
  assert.strictEqual(browser.fields.category.checked, false);

  browser.fields.personal.checked = false;
  browser.fields.category.checked = true;
  changePurpose(browser, "");
  assert.strictEqual(browser.fields.category.checked, true);
});

test("an auto-selected Business is committed so re-activating it clears it", () => {
  const browser = makeBrowser();
  browser.fields.category.checked = false;

  changePurpose(browser, "Client visit");
  assert.strictEqual(browser.context.committedReviewCategory, "business");

  // Activation precedes the click event: the radio is already checked.
  browser.dispatch("click", browser.fields.category);
  assert.strictEqual(browser.fields.category.checked, false);
  assert.strictEqual(browser.context.committedReviewCategory, null);
});

test("a swapped-in card is wired and its category re-read before it settles", () => {
  const browser = makeBrowser();
  // The new card arrives with no category, after one that had Business.
  browser.fields.category.checked = false;
  const card = browser.swap();
  assert.deepStrictEqual(browser.wired, [card]);

  browser.fields.category.checked = true;
  browser.dispatch("click", browser.fields.category);
  assert.strictEqual(browser.fields.category.checked, true);
});

test("an autosave's swap event on the card already on screen does not wire it again", () => {
  const browser = makeBrowser();
  browser.swap({ same: true });
  assert.deepStrictEqual(browser.wired, []);

  const card = browser.swap();
  browser.swap({ same: true });
  browser.swap({ same: true });
  assert.deepStrictEqual(browser.wired, [card]);
});

test("announcer is empty on initial load", () => {
  const browser = makeBrowser();
  assert.strictEqual(browser.announcer.textContent, "");
  assert.strictEqual(browser.announcer.writes, 0);
});

test("a swapped-in card announces its remaining count once per settle", () => {
  const browser = makeBrowser();
  browser.settle({ ".review-remaining": "\n    4 remaining\n  " });
  assert.strictEqual(browser.announcer.textContent, "4 remaining");
  browser.settle({ ".review-remaining": "3 remaining" });
  assert.strictEqual(browser.announcer.textContent, "3 remaining");
});

test("a replacement card with the same count still announces (Skip)", () => {
  const browser = makeBrowser();
  browser.settle({ ".review-remaining": "4 remaining" });
  browser.settle({ ".review-remaining": "4 remaining" });
  assert.strictEqual(browser.announcer.writes, 2);
});

test("done and empty states announce their message", () => {
  const browser = makeBrowser();
  browser.settle({ ".review-remaining": "1 remaining" });
  browser.settle({ ".review-state-message": "No more unclassified trips in this pass." });
  assert.strictEqual(browser.announcer.textContent, "No more unclassified trips in this pass.");
  browser.settle({ ".review-state-message": "Nothing to review." });
  assert.strictEqual(browser.announcer.textContent, "Nothing to review.");
});

test("autosave settles on the existing card do not rewrite the announcer", () => {
  const browser = makeBrowser();
  browser.settle({ ".review-remaining": "2 remaining" });
  assert.strictEqual(browser.announcer.writes, 1);
  browser.settle({}, { same: true });
  browser.settle({}, { same: true });
  assert.strictEqual(browser.announcer.writes, 1);
  assert.strictEqual(browser.announcer.textContent, "2 remaining");
});

test("the card present at load is not announced by an autosave settle", () => {
  const browser = makeBrowser();
  browser.settle({}, { same: true });
  assert.strictEqual(browser.announcer.writes, 0);
});

test("a replacement card with no count or done message leaves the announcer alone", () => {
  const browser = makeBrowser();
  browser.settle({ ".review-remaining": "2 remaining" });
  browser.settle({});
  assert.strictEqual(browser.announcer.writes, 1);
  assert.strictEqual(browser.announcer.textContent, "2 remaining");
});

test("a first card without coordinates leaves later cards their maps and listeners", () => {
  // An imported detected trip has no coordinates, which once reached the
  // map as the text "None" and stopped the page script.
  const browser = makeBrowser({ initialMap: mapElement("None", "None", "None", "None") });
  assert.strictEqual(browser.maps.length, 0);

  const second = mapElement("40.0", "-74.0", "40.1", "-74.1");
  browser.settle({ ".review-remaining": "4 remaining" }, { map: second });

  assert.strictEqual(browser.maps.length, 1);
  assert.strictEqual(browser.maps[0].element, second);
  // Listeners registered after the map setup still ran for this settle.
  assert.strictEqual(browser.announcer.textContent, "4 remaining");
  assert.strictEqual(browser.undo.disabled, true);
});

test("a card whose coordinates are not finite gets no map", () => {
  const browser = makeBrowser({ initialMap: mapElement("40.0", "-74.0", "40.1", "-74.1") });
  assert.strictEqual(browser.maps.length, 1);

  for (const coordinates of [
    ["", "-74.0", "40.1", "-74.1"],
    ["40.0", "Infinity", "40.1", "-74.1"],
    ["40.0", "-74.0", "NaN", "-74.1"],
    ["40.0", "-74.0", "40.1", undefined],
  ]) {
    browser.settle({ ".review-remaining": "3 remaining" }, { map: mapElement(...coordinates) });
  }

  // The previous card's map is torn down and no new one is built.
  assert.strictEqual(browser.maps.length, 1);
  assert.strictEqual(browser.maps[0].removed, true);
  assert.strictEqual(browser.context.reviewMap, null);

  browser.settle({ ".review-remaining": "2 remaining" }, { map: mapElement("41", "-75", "41.2", "-75.2") });
  assert.strictEqual(browser.maps.length, 2);
  assert.strictEqual(browser.announcer.textContent, "2 remaining");
});

test("an undo notice is announced ahead of the card's count", () => {
  const browser = makeBrowser();
  browser.settle({
    ".review-undo-notice": "Skip undone. The trip is back in the review queue.",
    ".review-remaining": "\n  5 remaining\n",
  });
  assert.strictEqual(
    browser.announcer.textContent,
    "Skip undone. The trip is back in the review queue. 5 remaining",
  );
  assert.strictEqual(browser.announcer.writes, 1);

  // The next card has no notice, so only its count is announced.
  browser.settle({ ".review-remaining": "4 remaining" });
  assert.strictEqual(browser.announcer.textContent, "4 remaining");
});
