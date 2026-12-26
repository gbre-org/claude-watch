// Expired-sign-in detection for the queue minisite.
//
// The page sits behind a sign-in proxy. When the session expires, every
// request is answered with a 302 to the sign-in page on ANOTHER origin. A
// plain fetch() follows it, fails CORS and rejects -- indistinguishable from
// being offline -- so the page would just sit there showing stale data. The
// poll therefore asks with redirect: 'manual', which turns that 302 into an
// `opaqueredirect` response (status 0). Only a real server answer can produce
// one; a network outage still rejects, and never reloads the page.
//
// On detection the page reloads, so the sign-in flow runs as a top-level
// navigation and comes back here. At most one automatic reload per
// RELOAD_COOLDOWN_MS (remembered in sessionStorage); inside that window a
// notice with a manual button shows instead.
(function () {
  'use strict';

  const RELOAD_COOLDOWN_MS = 5 * 60 * 1000;
  const KEY = 'qsite.authReloadAt';

  // `response` is the answer to a request for JSON.
  function isAuthExpired(response) {
    if (!response) return false;
    if (response.type === 'opaqueredirect') return true;
    if (response.status === 401 || response.status === 403) return true;
    // A sign-in page served in place of the data.
    const type = (response.headers && response.headers.get('content-type')) || '';
    return response.status === 200 && /^\s*text\/html/i.test(type);
  }

  function reload() {
    try { window.location.reload(); } catch (_) { /* the notice stays up */ }
  }

  function showNotice(show) {
    const el = document.getElementById('auth-expired');
    if (el) el.hidden = !show;
  }

  // True when this call reloaded the page. Without working sessionStorage
  // there is no loop guard, so there is no automatic reload either.
  function reloadOnce() {
    try {
      const last = Number(window.sessionStorage.getItem(KEY)) || 0;
      if (Date.now() - last < RELOAD_COOLDOWN_MS) return false;
      window.sessionStorage.setItem(KEY, String(Date.now()));
    } catch (_) {
      return false;
    }
    api.reload();
    return true;
  }

  // Feed every poll response through here. True = the session is gone and the
  // caller must not use the response.
  function check(response) {
    if (!isAuthExpired(response)) {
      // Only a good answer clears the notice; a 502 says nothing either way.
      if (response && (response.ok || response.status === 304)) showNotice(false);
      return false;
    }
    if (!reloadOnce()) showNotice(true);
    return true;
  }

  const button = document.getElementById('auth-expired-reload');
  if (button) button.addEventListener('click', () => api.reload());

  const api = { isAuthExpired, check, reload, RELOAD_COOLDOWN_MS };
  window.__qsiteAuth = api;
})();
