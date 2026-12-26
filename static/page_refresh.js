// Keeps figures outside a swapped fragment in step with committed writes:
// the header's Review badges, and the totals on a place page.
//
// It loads as a classic browser script and as a CommonJS module, so
// tests/js/ runs the same file with no build step.
(() => {
  "use strict";

  // One reload at a time. A request during a reload starts one more when it
  // ends, failed or not, so the last reload always begins after the last
  // write answered, whatever order the writes committed in.
  const createRefresher = (reload) => {
    let running = false;
    let waiting = false;

    const start = async () => {
      running = true;
      do {
        waiting = false;
        try {
          await reload();
        } catch (_) {
          // The figures keep their value until the next write or page load.
        }
      } while (waiting);
      running = false;
    };

    return {
      request() {
        if (running) waiting = true;
        else start();
      },
    };
  };

  const pause = (ms) => new Promise((resolve) => { setTimeout(resolve, ms); });

  // The server refuses a second request for an account while one is running,
  // and a refused write sends the reader away from the page. So these reads
  // run one after another, start only once the page's own htmx requests are
  // done, and briefly hold an action started during one.
  const SETTLE_MS = 50;
  const HOLD_LIMIT_MS = 2000;
  const BUSY_RETRY_MS = [250, 500, 1000, 2000];

  const createReader = (document) => {
    const requests = new Set();
    let last = Promise.resolve();
    let reading = null;
    let held = Promise.resolve();

    // Read from the request itself: htmx reports no end for one whose
    // element has left the page.
    const pageIsBusy = () => {
      for (const xhr of requests) {
        if (xhr.readyState === 0 || xhr.readyState === 4) requests.delete(xhr);
      }
      return requests.size > 0;
    };

    document.addEventListener("htmx:beforeSend", (event) => { requests.add(event.detail.xhr); });
    document.addEventListener("htmx:confirm", (event) => {
      // Only what the reader pressed: page scripts watch the requests they
      // start themselves and must see them start.
      if (!reading || !event.detail.triggeringEvent) return;
      event.preventDefault();
      const wait = reading;
      held = held
        .then(() => Promise.race([wait, pause(HOLD_LIMIT_MS)]))
        .then(() => Promise.race([event.detail.issueRequest(), pause(HOLD_LIMIT_MS)]))
        .catch(() => {});
    });

    // Plain fetch, not htmx: a background read must not clear or raise the
    // page's request error. Refuses anything but this account's own answer,
    // such as the sign-in page an expired session is redirected to.
    const fetchOnce = async (url) => {
      do { await pause(SETTLE_MS); } while (pageIsBusy());
      const account = document.body.dataset.accountId;
      let done;
      const current = new Promise((resolve) => { done = resolve; });
      reading = current;
      try {
        const response = await fetch(url, {
          cache: "no-store",
          headers: account ? { "X-Odograph-Account": account } : {},
        });
        if (response.status === 503) return null;
        if (!response.ok || response.redirected
            || (account && response.headers.get("X-Odograph-Account") !== account)) {
          throw new Error("refresh failed");
        }
        return await response.text();
      } finally {
        // The server lets go of the account just after its answer arrives.
        setTimeout(() => {
          if (reading === current) reading = null;
          done();
        }, SETTLE_MS);
      }
    };

    const read = async (url) => {
      for (const delay of BUSY_RETRY_MS) {
        const text = await fetchOnce(url);
        if (text !== null) return text;
        await pause(delay);
      }
      throw new Error("the server stayed busy");
    };

    return (url) => {
      const result = last.then(() => read(url));
      last = result.catch(() => {});
      return result;
    };
  };

  // Leaves each Review link as base.html renders it for this count.
  const showReviewCount = (document, count) => {
    if (!Number.isSafeInteger(count) || count < 0) throw new Error("invalid count");
    for (const link of document.querySelectorAll('nav a[href="/review"]')) {
      const badgeClass = link.classList.contains("mobile-nav-item")
        ? "mobile-nav-badge" : "nav-badge";
      let badge = link.querySelector(`.${badgeClass}`);
      if (count === 0) {
        badge?.remove();
        link.removeAttribute("aria-label");
        continue;
      }
      if (!badge) {
        badge = document.createElement("span");
        badge.className = badgeClass;
        badge.setAttribute("aria-hidden", "true");
        // Before the mobile link's label; the desktop link has bare text.
        link.insertBefore(badge, link.querySelector("span"));
      }
      badge.textContent = String(count);
      link.setAttribute("aria-label", `Review, ${count} remaining`);
    }
  };

  // A write that can change how many trips need review marks its response.
  // htmx responses are seen here; a page that writes with fetch passes its
  // response's header reader to window.noteReviewWrite itself.
  const watchReviewCount = (window, document, read) => {
    const refresher = createRefresher(async () => {
      showReviewCount(document, JSON.parse(await read("/review/count")).count);
    });
    window.noteReviewWrite = (header) => {
      if (header("X-Review-Count") === "changed") refresher.request();
    };
    document.addEventListener("htmx:afterRequest", (event) => {
      const { xhr } = event.detail;
      window.noteReviewWrite((name) => xhr.getResponseHeader(name));
    });
  };

  const PageRefresh = { createRefresher, createReader, showReviewCount };

  if (typeof window !== "undefined") {
    window.PageRefresh = PageRefresh;
    PageRefresh.read = createReader(document);
    watchReviewCount(window, document, PageRefresh.read);
  }
  if (typeof module !== "undefined" && module.exports) module.exports = PageRefresh;
})();
