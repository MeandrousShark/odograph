// Keeps figures outside a swapped fragment in step with committed writes:
// the header's Review badges, and the totals on a place page.
//
// It loads as a classic browser script and as a CommonJS module, so
// tests/js/ runs the same file with no build step.
(() => {
  "use strict";

  // One reload at a time. A request made after a reload has begun reading
  // starts one more when it ends, failed or not, so the last read always
  // begins after the last write answered, whatever order the writes
  // committed in. `reload` calls its argument each time it begins reading.
  const createRefresher = (reload) => {
    let running = false;
    let waiting = false;

    const begun = () => { waiting = false; };
    const start = async () => {
      running = true;
      do {
        begun();
        try {
          await reload(begun);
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

  // The server refuses a request that overlaps another from its account, so
  // a background read gives way to the reader: it starts once the page has
  // been quiet for a while, so quick actions are followed by one read, and
  // stops when the reader starts something. The server still finishes a
  // stopped read, so an action that meets one can be refused. The reader's
  // own requests are never delayed or changed.
  const QUIET_MS = 400;
  const POLL_MS = 50;
  const READ_LIMIT_MS = 15000;
  const BUSY_RETRY_MS = [250, 500, 1000];

  const createReader = (window, document) => {
    const requests = new Set();
    let lastActivity = 0;
    let current = null;
    let queue = Promise.resolve();

    // Also called by a page that sends its own fetch, just before it does.
    const yieldToUser = () => {
      lastActivity = Date.now();
      current?.abort();
    };

    // Read from the request itself: htmx reports no end for one whose
    // element has left the page.
    const pageIsBusy = () => {
      for (const xhr of requests) {
        if (xhr.readyState === 0 || xhr.readyState === 4) requests.delete(xhr);
      }
      return requests.size > 0 || Boolean(window.archiveController?.isWriteBusy?.());
    };

    const untilQuiet = async () => {
      for (;;) {
        if (pageIsBusy()) lastActivity = Date.now();
        const left = lastActivity + QUIET_MS - Date.now();
        if (left <= 0) return;
        await pause(Math.min(left, POLL_MS));
      }
    };

    document.addEventListener("htmx:beforeRequest", yieldToUser);
    document.addEventListener("htmx:beforeSend", (event) => { requests.add(event.detail.xhr); });
    document.addEventListener("htmx:afterRequest", () => { lastActivity = Date.now(); });
    document.addEventListener("submit", yieldToUser, true);
    document.addEventListener("click", (event) => {
      const link = event.target.closest?.("a[href]");
      if (link && link.origin === window.location.origin) yieldToUser();
    }, true);

    // Plain fetch, not htmx: a background read must not clear or raise the
    // page's request error. Refuses anything but this account's own answer,
    // such as the sign-in page an expired session is redirected to.
    const fetchOnce = async (url) => {
      const account = document.body.dataset.accountId;
      const controller = new AbortController();
      const limit = AbortSignal.timeout(READ_LIMIT_MS);
      limit.addEventListener("abort", () => controller.abort());
      current = controller;
      try {
        const response = await fetch(url, {
          cache: "no-store",
          headers: account ? { "X-Odograph-Account": account } : {},
          signal: controller.signal,
        });
        if (response.status === 503) return { busy: true };
        if (!response.ok || response.redirected
            || (account && response.headers.get("X-Odograph-Account") !== account)) {
          throw new Error("refresh failed");
        }
        return { text: await response.text() };
      } catch (error) {
        if (controller.signal.aborted && !limit.aborted) return { yielded: true };
        throw error;
      } finally {
        current = null;
      }
    };

    const readWhenQuiet = async (url, begun) => {
      let refused = 0;
      for (;;) {
        await untilQuiet();
        begun();
        const result = await fetchOnce(url);
        if (result.text !== undefined) return result.text;
        if (result.busy) {
          if (refused === BUSY_RETRY_MS.length) throw new Error("the server stayed busy");
          await pause(BUSY_RETRY_MS[refused]);
          refused += 1;
        }
      }
    };

    // One read at a time; one that fails lets the next run.
    const read = (url, begun) => {
      const result = queue.then(() => readWhenQuiet(url, begun));
      queue = result.catch(() => {});
      return result;
    };

    return { read, yieldToUser };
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
    const refresher = createRefresher(async (begun) => {
      showReviewCount(document, JSON.parse(await read("/review/count", begun)).count);
    });
    window.noteReviewWrite = (header) => {
      if (header("X-Review-Count") === "changed") refresher.request();
    };
    document.addEventListener("htmx:afterRequest", (event) => {
      const { xhr } = event.detail;
      window.noteReviewWrite((name) => xhr.getResponseHeader(name));
    });
  };

  const PageRefresh = { createRefresher };

  if (typeof window !== "undefined") {
    window.PageRefresh = PageRefresh;
    Object.assign(PageRefresh, createReader(window, document));
    watchReviewCount(window, document, PageRefresh.read);
  }
  if (typeof module !== "undefined" && module.exports) module.exports = PageRefresh;
})();
