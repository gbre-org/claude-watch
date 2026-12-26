#!/usr/bin/env node
// Expired-sign-in detection (auth.js) and its wiring into refresh.js's poll.
//
// Usage:   QM_NODE_MODULES=<dir>/node_modules node auth.test.js

'use strict';

const path = require('path');
const fs = require('fs');

const NODE_MODULES = process.env.QM_NODE_MODULES ||
  '/tmp/queue-minisite-test/node_modules';
const { JSDOM } = require(path.join(NODE_MODULES, 'jsdom'));

const read = (...p) => fs.readFileSync(path.join(__dirname, ...p), 'utf8');

let failures = 0;
function assert(label, cond) {
  if (cond) console.log(`PASS  ${label}`);
  else { failures++; console.error(`FAIL  ${label}`); }
}
const flush = () => new Promise((r) => setImmediate(r));

function response({ status = 200, type = 'basic', contentType = 'application/json' } = {}) {
  return {
    status, type,
    ok: status >= 200 && status < 300,
    headers: { get: (k) => (k.toLowerCase() === 'content-type' ? contentType : null) },
    json: async () => ({}),
  };
}
// What fetch(..., {redirect: 'manual'}) yields for the proxy's cross-origin 302.
const expired = () => response({ status: 0, type: 'opaqueredirect', contentType: null });

function page() {
  const dom = new JSDOM(`<!doctype html><html><head></head><body>
    <div id="auth-expired" hidden><button id="auth-expired-reload"></button></div>
    <div id="topbar-meta"></div><main id="queue-root"></main>
  </body></html>`, { runScripts: 'dangerously', url: 'https://queue.test/' });
  const win = dom.window;
  const calls = [];
  win.setTimeout = () => 1;
  win.clearTimeout = () => {};
  win.setInterval = () => 0;
  let next = () => Promise.resolve(response());
  win.fetch = (url, opts) => { calls.push({ url, opts }); return next(); };
  for (const src of [read('vendor', 'morphdom-2.7.4.min.js'), read('auth.js'), read('refresh.js')]) {
    const s = win.document.createElement('script');
    s.textContent = src;
    win.document.head.appendChild(s);
  }
  const A = win.__qsiteAuth;
  const state = { reloads: 0 };
  A.reload = () => { state.reloads += 1; };
  return {
    win, A, state, calls,
    notice: () => !win.document.getElementById('auth-expired').hidden,
    poll: async (answer) => { next = answer; await win.__queueRefresh.poll(); await flush(); },
  };
}

(async () => {
  const { A } = page();
  assert('opaque redirect is expired', A.isAuthExpired(expired()));
  assert('401 is expired', A.isAuthExpired(response({ status: 401 })));
  assert('403 is expired', A.isAuthExpired(response({ status: 403 })));
  assert('HTML where JSON was asked for is expired',
    A.isAuthExpired(response({ contentType: 'text/html; charset=utf-8' })));
  assert('JSON 200 is not', !A.isAuthExpired(response()));
  assert('304 is not', !A.isAuthExpired(response({ status: 304, contentType: null })));
  assert('502 HTML error page is not',
    !A.isAuthExpired(response({ status: 502, contentType: 'text/html' })));

  let p = page();
  await p.poll(() => Promise.reject(new TypeError('Failed to fetch')));
  assert('offline does not reload', p.state.reloads === 0 && !p.notice());

  await p.poll(() => Promise.resolve(expired()));
  assert('poll asks with redirect: manual',
    p.calls.every((c) => c.opts.redirect === 'manual'));
  assert('expired poll reloads once', p.state.reloads === 1 && !p.notice());

  await p.poll(() => Promise.resolve(expired()));
  assert('second detection inside the cooldown shows the notice instead',
    p.state.reloads === 1 && p.notice());

  p.win.document.getElementById('auth-expired-reload').click();
  assert('notice button reloads', p.state.reloads === 2);

  await p.poll(() => Promise.resolve(response({ status: 502 })));
  assert('a 502 leaves the notice up', p.notice());
  await p.poll(() => Promise.resolve(response({ status: 304, contentType: null })));
  assert('a good answer clears the notice', !p.notice());

  p.win.sessionStorage.setItem('qsite.authReloadAt',
    String(Date.now() - p.A.RELOAD_COOLDOWN_MS - 1));
  await p.poll(() => Promise.resolve(expired()));
  assert('reloads again once the cooldown has passed', p.state.reloads === 3);

  p = page();
  Object.defineProperty(p.win, 'sessionStorage', { get() { throw new Error('denied'); } });
  await p.poll(() => Promise.resolve(expired()));
  assert('no storage, no loop guard: notice only', p.state.reloads === 0 && p.notice());

  if (failures) { console.error(`${failures} failure(s)`); process.exit(1); }
  console.log('all auth tests passed');
})();
