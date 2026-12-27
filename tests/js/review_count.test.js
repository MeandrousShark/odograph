// Behavioral tests for static/review_count.js, run by Node's built-in test
// runner: what the Review badges show after each response the page receives.
const test = require("node:test");
const assert = require("node:assert");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const SOURCE = fs.readFileSync(path.join(__dirname, "..", "..", "static", "review_count.js"), "utf8");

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

function makePage() {
  const desktop = element("a");
  const mobile = element("a", ["mobile-nav-item"]);
  mobile.insertBefore(element("svg"), null);
  mobile.insertBefore(element("span"), null);
  const listeners = new Map();
  const document = {
    body: { dataset: { accountId: "7" } },
    addEventListener: (type, callback) => listeners.set(type, callback),
    createElement: (tag) => element(tag),
    querySelectorAll(selector) {
      assert.strictEqual(selector, 'nav a[href="/review"]');
      return [desktop, mobile];
    },
  };
  // No fetch and no timers: a request the script made would throw.
  const window = {};
  vm.runInNewContext(SOURCE, { window, document });
  const withAccount = (headers) => ({ "X-Odograph-Account": "7", ...headers });
  return {
    desktop,
    mobile,
    htmx(headers) {
      const all = withAccount(headers);
      listeners.get("htmx:afterRequest")({
        detail: { xhr: { getResponseHeader: (name) => all[name] ?? null } },
      });
    },
    fetched(headers) {
      const all = new Headers(withAccount(headers));
      window.ReviewCount.update((name) => all.get(name));
    },
    badges: () => [desktop, mobile].map((link) => {
      const badge = link.children.find((child) => /nav-badge$/.test(child.className));
      return {
        badge: badge ? [badge.className, badge.textContent, badge.getAttribute("aria-hidden")] : null,
        label: link.getAttribute("aria-label"),
      };
    }),
  };
}

const shown = (count) => ["nav-badge", "mobile-nav-badge"].map((name) => (count
  ? { badge: [name, String(count), "true"], label: `Review, ${count} remaining` }
  : { badge: null, label: null }));

for (const source of ["htmx", "fetched"]) {
  test(`badges appear, change and disappear with their labels (${source})`, () => {
    const page = makePage();
    for (const count of [1, 0, 0, 1, 12]) {
      page[source]({ "X-Review-Count": String(count) });
      assert.deepStrictEqual(page.badges(), shown(count));
    }
    assert.deepStrictEqual(page.mobile.children.map((child) => child.className || child.tag),
      ["svg", "mobile-nav-badge", "span"]);
  });

  test(`a header that is not a count, or not this account's, changes nothing (${source})`, () => {
    const page = makePage();
    page[source]({ "X-Review-Count": "3" });
    for (const headers of [
      {},
      ...["", "changed", "-1", "1.5", "0x0", "1e3", "null"].map((value) => ({ "X-Review-Count": value })),
      { "X-Review-Count": "0", "X-Odograph-Account": "8" },
      { "X-Review-Count": "0", "X-Odograph-Account": "" },
    ]) {
      page[source](headers);
      assert.deepStrictEqual(page.badges(), shown(3), JSON.stringify(headers));
    }
  });
}
