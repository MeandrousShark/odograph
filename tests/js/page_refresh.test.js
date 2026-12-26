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

const turn = () => new Promise((resolve) => setImmediate(resolve));

// Page time, moved by hand.
function makeClock() {
  let now = 1000;
  let timers = [];
  return {
    now: () => now,
    setTimeout: (run, ms) => { timers.push({ at: now + ms, run }); },
    async advance(ms) {
      const end = now + ms;
      await turn();
      for (;;) {
        const next = timers.filter((timer) => timer.at <= end).sort((a, b) => a.at - b.at)[0];
        if (!next) break;
        timers = timers.filter((timer) => timer !== next);
        now = Math.max(now, next.at);
        next.run();
        await turn();
      }
      now = end;
    },
  };
}
// Longer than the quiet time.
const QUIET = 500;
const settle = turn;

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
  const clock = makeClock();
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
  const window = { location: { origin: "https://test" } };
  const emit = (type, detail) => {
    for (const callback of listeners.get(type) || []) callback({ detail, target: detail });
  };
  const context = {
    window, document,
    setTimeout: clock.setTimeout,
    Date: { now: clock.now },
    AbortController,
    AbortSignal: { timeout: (ms) => {
      const controller = new AbortController();
      clock.setTimeout(() => controller.abort(), ms);
      return controller.signal;
    } },
    fetch: (url, options) => new Promise((resolve, reject) => {
      const request = { url, options, resolve, reject, aborted: false };
      options.signal.addEventListener("abort", () => {
        request.aborted = true;
        reject(new Error("aborted"));
      });
      fetches.push(request);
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
    clock,
    // An htmx request, in the order htmx 1.9 reports one.
    send() {
      const xhr = { readyState: 1 };
      emit("htmx:beforeRequest", { xhr });
      emit("htmx:beforeSend", { xhr });
      return (headers = {}) => {
        xhr.readyState = 4;
        xhr.getResponseHeader = (name) => headers[name] ?? null;
        emit("htmx:afterRequest", { xhr });
      };
    },
    // A finished one, and the quiet after it. A failed one carries no marker.
    async answer(headers = {}) {
      this.send()(headers);
      await clock.advance(QUIET);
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
  assert.strictEqual(page.fetches[0].options.cache, "no-store");
  assert.strictEqual(page.fetches[0].options.headers["X-Odograph-Account"], "7");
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
  const first = page.send();
  const second = page.send();
  // The second write sent commits and answers first.
  stored -= 1;
  second(MARKED);
  await page.clock.advance(QUIET);
  assert.strictEqual(page.fetches.length, 0);
  stored -= 1;
  first(MARKED);
  await page.clock.advance(QUIET);
  await reply(page.fetches[0], { count: stored });
  await page.clock.advance(QUIET);
  assert.strictEqual(page.fetches.length, 1);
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
  // One that arrives during a request that then fails.
  await page.answer(MARKED);
  page.window.noteReviewWrite((name) => MARKED[name] ?? null);
  page.fetches.at(-1).reject(new Error("offline"));
  await settle();
  await reply(page.fetches.at(-1), { count: 2 });
  assert.deepStrictEqual(page.badges(), shown(2));
});

const COMMITTED = { "X-Archive-Write": "success" };
const TOTALS = "/places/3/summary?year=2026";

test("the place page's totals follow writes that commit in reverse order", async () => {
  const page = makePage({ withPlaceScript: true });
  const first = page.send();
  page.send()(COMMITTED);
  await page.clock.advance(QUIET);
  first(COMMITTED);
  await page.clock.advance(QUIET);
  assert.deepStrictEqual(page.fetches.map((request) => request.url), [TOTALS]);
  await reply(page.fetches[0], "after both writes");
  await page.clock.advance(QUIET);
  assert.strictEqual(page.fetches.length, 1);
  assert.strictEqual(page.summary.innerHTML, "after both writes");
});

test("a write that fails after one committed still leaves the committed totals", async () => {
  const page = makePage({ withPlaceScript: true });
  await page.answer(COMMITTED);
  await page.answer();
  assert.deepStrictEqual(page.fetches.map((request) => request.aborted), [true, false]);
  await reply(page.fetches[1], "after the first write");
  assert.strictEqual(page.summary.innerHTML, "after the first write");
});

test("totals that cannot be reloaded are kept and said to be old", async () => {
  const page = makePage({ withPlaceScript: true });
  await page.answer(COMMITTED);
  await reply(page.fetches[0], "<html>sign in", { redirected: true });
  assert.strictEqual(page.summary.innerHTML, "loaded with the page");
  assert.match(page.status.textContent, /^The update was saved, but the totals could not be refreshed\./);
  await page.answer(COMMITTED);
  await reply(page.fetches[1], "fresh");
  assert.strictEqual(page.summary.innerHTML, "fresh");
  assert.strictEqual(page.status.textContent, "");
});

test("quick writes read the totals once, after the last", async () => {
  const page = makePage({ withPlaceScript: true });
  for (let index = 0; index < 5; index += 1) {
    page.send()(COMMITTED);
    await page.clock.advance(300);
  }
  assert.strictEqual(page.fetches.length, 0);
  await page.clock.advance(QUIET);
  assert.deepStrictEqual(page.fetches.map((request) => request.url), [TOTALS]);
});

test("the count and the totals are read one after the other", async () => {
  const page = makePage({ withPlaceScript: true });
  await page.answer({ ...COMMITTED, ...MARKED });
  assert.deepStrictEqual(page.fetches.map((request) => request.url), ["/review/count"]);
  await reply(page.fetches[0], { count: 1 });
  await page.clock.advance(QUIET);
  assert.deepStrictEqual(page.fetches.map((request) => request.url), ["/review/count", TOTALS]);
});

test("a read waits for the page's requests and the archive's write", async () => {
  const page = makePage();
  let writing = true;
  page.window.archiveController = { isWriteBusy: () => writing };
  const finish = page.send();
  page.window.noteReviewWrite((name) => MARKED[name] ?? null);
  await page.clock.advance(5000);
  finish();
  await page.clock.advance(5000);
  assert.strictEqual(page.fetches.length, 0);
  writing = false;
  await page.clock.advance(350);
  assert.strictEqual(page.fetches.length, 0);
  await page.clock.advance(100);
  assert.strictEqual(page.fetches.length, 1);
});

test("a request htmx never reports ended does not block reads", async () => {
  const page = makePage();
  const xhr = { readyState: 1 };
  page.emit("htmx:beforeSend", { xhr });
  page.window.noteReviewWrite((name) => MARKED[name] ?? null);
  await page.clock.advance(QUIET);
  xhr.readyState = 4;
  await page.clock.advance(QUIET);
  assert.strictEqual(page.fetches.length, 1);
});

test("whatever the reader starts stops a read, which runs again after", async () => {
  const link = (origin) => ({ closest: () => ({ origin }) });
  const page = makePage();
  await page.answer(MARKED);
  const starts = [
    () => page.send()(),
    () => page.emit("submit", {}),
    () => page.emit("click", link("https://test")),
    () => page.window.PageRefresh.yieldToUser(),
  ];
  for (const start of starts) {
    const count = page.fetches.length;
    start();
    assert.strictEqual(page.fetches.at(-1).aborted, true);
    await page.clock.advance(350);
    assert.strictEqual(page.fetches.length, count);
    await page.clock.advance(QUIET);
    assert.strictEqual(page.fetches.length, count + 1);
  }
  page.emit("click", link("https://elsewhere"));
  page.emit("click", { closest: () => null });
  assert.strictEqual(page.fetches.at(-1).aborted, false);
  await reply(page.fetches.at(-1), { count: 4 });
  assert.deepStrictEqual(page.badges(), shown(4));
});

test("a read that hangs is given up and the next one runs", async () => {
  const page = makePage({ withPlaceScript: true });
  await page.answer({ ...COMMITTED, ...MARKED });
  await page.clock.advance(15000 + QUIET);
  assert.deepStrictEqual(page.fetches.map((request) => [request.url, request.aborted]),
    [["/review/count", true], [TOTALS, false]]);
  await page.clock.advance(15000);
  assert.match(page.status.textContent, /could not be refreshed/);
  await page.answer(MARKED);
  await reply(page.fetches.at(-1), { count: 2 });
  assert.deepStrictEqual(page.badges(), shown(2));
});

test("a refused read is tried again a few times, further apart", async () => {
  const page = makePage();
  const refuse = () => reply(page.fetches.at(-1), "busy", { ok: false, status: 503, account: null });
  await page.answer(MARKED);
  await refuse();
  await page.clock.advance(249);
  assert.strictEqual(page.fetches.length, 1);
  await page.clock.advance(1);
  await reply(page.fetches[1], { count: 2 });
  assert.deepStrictEqual(page.badges(), shown(2));
  await page.answer(MARKED);
  for (let index = 0; index < 6; index += 1) {
    await refuse();
    await page.clock.advance(1000);
  }
  assert.strictEqual(page.fetches.length, 6);
  assert.deepStrictEqual(page.badges(), shown(2));
});
