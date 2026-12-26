// Behavioral tests for static/page_refresh.js and the place page's inline
// script that uses it, run by Node's built-in test runner. The server is a
// fake whose stored value changes when a write commits, so the assertions are
// about what the page ends up showing, not about how often it asked.
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const ROOT = path.join(__dirname, "..", "..");
const SOURCE = fs.readFileSync(path.join(ROOT, "static", "page_refresh.js"), "utf8");
const { createRefresher } = require(path.join(ROOT, "static", "page_refresh.js"));

// Page timers run at once, in order, so this many turns outlast every wait.
const settle = async () => {
  for (let turn = 0; turn < 40; turn += 1) await new Promise((resolve) => setImmediate(resolve));
};

function element(tag, classes = []) {
  const attributes = new Map();
  return {
    tag,
    className: classes.join(" "),
    textContent: "",
    parent: null,
    children: [],
    classList: { contains: (name) => classes.includes(name) },
    getAttribute: (name) => attributes.get(name) ?? null,
    setAttribute: (name, value) => attributes.set(name, String(value)),
    removeAttribute: (name) => attributes.delete(name),
    insertBefore(child, before) {
      child.parent = this;
      const index = before ? this.children.indexOf(before) : this.children.length;
      this.children.splice(index, 0, child);
    },
    remove() { this.parent.children.splice(this.parent.children.indexOf(this), 1); },
    querySelector(selector) {
      return this.children.find((child) => (selector.startsWith(".")
        ? child.className === selector.slice(1) : child.tag === selector)) || null;
    },
  };
}

// The page: both Review links, the place page's summary and status, and
// fetches the test answers by hand.
function makePage({ withPlaceScript = false } = {}) {
  const desktop = element("a");
  const mobile = element("a", ["mobile-nav-item"]);
  const label = element("span");
  label.textContent = "Review";
  mobile.insertBefore(element("svg"), null);
  mobile.insertBefore(label, null);
  const summary = { innerHTML: "loaded with the page" };
  const status = { textContent: "" };
  const listeners = new Map();
  const fetches = [];
  const document = {
    body: { dataset: { accountId: "7" } },
    addEventListener(type, callback) {
      listeners.set(type, [...(listeners.get(type) || []), callback]);
    },
    createElement: (tag) => element(tag),
    getElementById: (id) => ({ "place-year-summary": summary, "place-summary-status": status })[id],
    querySelectorAll(selector) {
      assert.strictEqual(selector, 'nav a[href="/review"]');
      return [desktop, mobile];
    },
  };
  const window = {};
  const emit = (type, detail) => {
    const event = { detail, defaultPrevented: false, preventDefault() { this.defaultPrevented = true; } };
    for (const callback of listeners.get(type) || []) callback(event);
    return event;
  };
  const context = {
    window, document,
    // The hold limit is the one wait the tests must not let win.
    setTimeout: (run, ms) => { if (ms !== 2000 || !window.neverExpires) setImmediate(run); },
    fetch: (url, options) => new Promise((resolve, reject) => {
      fetches.push({ url, options, resolve, reject });
    }),
  };
  vm.createContext(context);
  vm.runInContext(SOURCE, context);
  if (withPlaceScript) {
    const template = fs.readFileSync(path.join(ROOT, "app", "templates", "place.html"), "utf8");
    const start = template.lastIndexOf('<script nonce="{{ csp_nonce }}">');
    const script = template.slice(template.indexOf(">", start) + 1, template.indexOf("</script>", start))
      .replace(/\{\{.*\}\}/, '"/places/3/summary?year=2026"');
    vm.runInContext(script, context);
  }
  return {
    window, emit, desktop, mobile, summary, status, fetches,
    // A finished htmx request. A failed one carries no marker headers.
    answer(headers = {}) {
      const xhr = { getResponseHeader: (name) => headers[name] ?? null };
      emit("htmx:afterRequest", { xhr });
      return settle();
    },
    badges() {
      return [desktop, mobile].map((link) => {
        const badge = link.children.find((child) => /nav-badge$/.test(child.className));
        return badge && {
          className: badge.className, text: badge.textContent,
          hidden: badge.getAttribute("aria-hidden"), label: link.getAttribute("aria-label"),
        };
      });
    },
  };
}

function reply(request, body, { ok = true, status = 200, redirected = false, account = "7" } = {}) {
  request.resolve({
    ok, status, redirected,
    headers: { get: (name) => (name === "X-Odograph-Account" ? account : null) },
    text: async () => (typeof body === "string" ? body : JSON.stringify(body)),
  });
  return settle();
}

const MARKED = { "X-Review-Count": "changed" };
const shown = (count) => [
  { className: "nav-badge", text: String(count), hidden: "true", label: `Review, ${count} remaining` },
  { className: "mobile-nav-badge", text: String(count), hidden: "true", label: `Review, ${count} remaining` },
];

test("requests during a reload start exactly one more when it ends", async () => {
  const ends = [];
  const refresher = createRefresher(() => new Promise((resolve) => ends.push(resolve)));
  refresher.request();
  refresher.request();
  refresher.request();
  assert.strictEqual(ends.length, 1);
  ends[0]();
  await settle();
  assert.strictEqual(ends.length, 2);
  ends[1]();
  await settle();
  assert.strictEqual(ends.length, 2);
  refresher.request();
  assert.strictEqual(ends.length, 3);
});

test("a reload that fails or throws still runs the one waiting behind it", async () => {
  let runs = 0;
  const failures = [];
  const refresher = createRefresher(() => {
    runs += 1;
    if (runs === 3) throw new Error("synchronous failure");
    return new Promise((resolve, reject) => failures.push(reject));
  });
  refresher.request();
  refresher.request();
  failures[0](new Error("offline"));
  await settle();
  assert.strictEqual(runs, 2);
  failures[1](new Error("offline"));
  await settle();
  refresher.request();
  await settle();
  refresher.request();
  assert.strictEqual(runs, 4);
});

test("badges appear, change and disappear with their labels", async () => {
  const page = makePage();
  for (const count of [1, 0, 1, 12]) {
    await page.answer(MARKED);
    await reply(page.fetches.at(-1), { count });
    assert.deepStrictEqual(page.badges(), count ? shown(count) : [undefined, undefined]);
    if (!count) {
      assert.strictEqual(page.desktop.getAttribute("aria-label"), null);
      assert.strictEqual(page.mobile.getAttribute("aria-label"), null);
    }
  }
  assert.deepStrictEqual(page.mobile.children.map((child) => child.className || child.tag),
    ["svg", "mobile-nav-badge", "span"]);
  assert.deepStrictEqual(JSON.parse(JSON.stringify(page.fetches[0].options)),
    { cache: "no-store", headers: { "X-Odograph-Account": "7" } });
});

test("an unmarked response asks for nothing", async () => {
  const page = makePage();
  await page.answer({ "X-Archive-Write": "success" });
  await page.answer();
  page.window.noteReviewWrite(() => null);
  await settle();
  assert.strictEqual(page.fetches.length, 0);
});

test("a fetch response goes through the same one-at-a-time count", async () => {
  const page = makePage();
  await page.answer(MARKED);
  page.window.noteReviewWrite((name) => MARKED[name] ?? null);
  await settle();
  assert.strictEqual(page.fetches.length, 1);
  await reply(page.fetches[0], { count: 1 });
  await reply(page.fetches[1], { count: 0 });
  assert.deepStrictEqual(page.badges(), [undefined, undefined]);
});

test("writes committed out of order leave the last count", async () => {
  const page = makePage();
  let stored = 2;
  // The second write sent commits and answers first.
  stored -= 1;
  await page.answer(MARKED);
  const early = stored;
  stored -= 1;
  await page.answer(MARKED);
  await reply(page.fetches[0], { count: early });
  await reply(page.fetches[1], { count: stored });
  assert.strictEqual(page.fetches.length, 2);
  assert.deepStrictEqual(page.badges(), [undefined, undefined]);
});

test("a failed count keeps the badges and the next marked write still gets its own", async () => {
  const page = makePage();
  await page.answer(MARKED);
  await reply(page.fetches[0], { count: 3 });
  const failures = [
    (request) => request.reject(new Error("offline")),
    (request) => reply(request, {}, { ok: false }),
    (request) => reply(request, "<html>", { redirected: true }),
    (request) => reply(request, { count: 9 }, { account: "8" }),
    (request) => reply(request, { count: "9" }),
  ];
  for (const fail of failures) {
    await page.answer(MARKED);
    fail(page.fetches.at(-1));
    await settle();
    assert.deepStrictEqual(page.badges(), shown(3));
  }
  await page.answer(MARKED);
  await page.answer(MARKED);
  page.fetches.at(-1).reject(new Error("offline"));
  await settle();
  await reply(page.fetches.at(-1), { count: 2 });
  assert.deepStrictEqual(page.badges(), shown(2));
});

test("the place page's totals follow writes that commit in reverse order", async () => {
  const page = makePage({ withPlaceScript: true });
  const committed = { "X-Archive-Write": "success" };
  await page.answer(committed);
  await page.answer(committed);
  assert.deepStrictEqual(page.fetches.map((request) => request.url), ["/places/3/summary?year=2026"]);
  await reply(page.fetches[0], "after the second write");
  await reply(page.fetches[1], "after both writes");
  assert.strictEqual(page.fetches.length, 2);
  assert.strictEqual(page.summary.innerHTML, "after both writes");
});

test("a write that fails after one committed reloads nothing and loses nothing", async () => {
  const page = makePage({ withPlaceScript: true });
  await page.answer({ "X-Archive-Write": "success" });
  await page.answer();
  await reply(page.fetches[0], "after the first write");
  assert.strictEqual(page.fetches.length, 1);
  assert.strictEqual(page.summary.innerHTML, "after the first write");
});

test("totals that cannot be reloaded are kept and said to be old", async () => {
  const page = makePage({ withPlaceScript: true });
  await page.answer({ "X-Archive-Write": "success" });
  await page.answer({ "X-Archive-Write": "success" });
  await reply(page.fetches[0], "<html>sign in", { redirected: true });
  assert.strictEqual(page.summary.innerHTML, "loaded with the page");
  assert.match(page.status.textContent, /^The update was saved, but the totals could not be refreshed\./);
  await reply(page.fetches[1], "fresh");
  assert.strictEqual(page.summary.innerHTML, "fresh");
  assert.strictEqual(page.status.textContent, "");
});

test("the totals and the count are read one after the other", async () => {
  const page = makePage({ withPlaceScript: true });
  await page.answer({ "X-Archive-Write": "success", ...MARKED });
  assert.strictEqual(page.fetches.length, 1);
  await reply(page.fetches[0], page.fetches[0].url === "/review/count" ? { count: 1 } : "fresh");
  assert.strictEqual(page.fetches.length, 2);
  await reply(page.fetches[1], page.fetches[1].url === "/review/count" ? { count: 1 } : "fresh");
  assert.strictEqual(page.summary.innerHTML, "fresh");
  assert.deepStrictEqual(page.badges(), shown(1));
});

test("a read waits for the page's own requests, even one that is never reported ended", async () => {
  const page = makePage();
  const xhr = { readyState: 1 };
  page.emit("htmx:beforeSend", { xhr });
  await page.answer(MARKED);
  assert.strictEqual(page.fetches.length, 0);
  xhr.readyState = 4;
  await settle();
  assert.strictEqual(page.fetches.length, 1);
});

test("a read the server is too busy for is tried again, a few times", async () => {
  const page = makePage();
  await page.answer(MARKED);
  await reply(page.fetches[0], "busy", { ok: false, status: 503, account: null });
  await reply(page.fetches[1], { count: 2 });
  assert.deepStrictEqual(page.badges(), shown(2));
  await page.answer(MARKED);
  for (let index = 2; index < 6; index += 1) {
    await reply(page.fetches[index], "busy", { ok: false, status: 503, account: null });
  }
  assert.strictEqual(page.fetches.length, 6);
  assert.deepStrictEqual(page.badges(), shown(2));
});

test("an action pressed during a read is sent after it, one at a time", async () => {
  const page = makePage();
  page.window.neverExpires = true;
  const sent = [];
  const press = (name, triggeringEvent = {}) => page.emit("htmx:confirm", {
    triggeringEvent,
    issueRequest: () => new Promise((resolve) => { sent.push({ name, resolve }); }),
  }).defaultPrevented;
  assert.strictEqual(press("before any read"), false);
  await page.answer(MARKED);
  assert.strictEqual(press("first"), true);
  assert.strictEqual(press("second"), true);
  assert.strictEqual(press("started by a script", null), false);
  await settle();
  assert.deepStrictEqual(sent, []);
  await reply(page.fetches[0], { count: 1 });
  assert.deepStrictEqual(sent.map((request) => request.name), ["first"]);
  sent[0].resolve();
  await settle();
  assert.deepStrictEqual(sent.map((request) => request.name), ["first", "second"]);
  assert.strictEqual(press("after the read"), false);
});

test("a read that never ends holds an action only briefly", async () => {
  const page = makePage();
  await page.answer(MARKED);
  let sent = false;
  page.emit("htmx:confirm", { triggeringEvent: {}, issueRequest: async () => { sent = true; } });
  await settle();
  assert.strictEqual(sent, true);
});
