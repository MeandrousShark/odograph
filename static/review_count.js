// Keeps the navigation's Review badges current without a page load.
//
// A write that can change how many trips need review answers with the new
// count in X-Review-Count. htmx responses are seen here; a page that writes
// with fetch passes its response's header reader to ReviewCount.update.
(() => {
  "use strict";

  // Leaves each Review link as base.html renders it for this count.
  const show = (document, count) => {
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

  const update = (header) => {
    const count = header("X-Review-Count");
    // Number() reads a missing or empty header as 0, which is a real count.
    if (!/^\d+$/.test(count ?? "")) return;
    const account = document.body.dataset.accountId;
    if (account && header("X-Odograph-Account") !== account) return;
    show(document, Number(count));
  };

  document.addEventListener("htmx:afterRequest", (event) => {
    const { xhr } = event.detail;
    update((name) => xhr.getResponseHeader(name));
  });
  window.ReviewCount = { update };
})();
