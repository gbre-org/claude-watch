#!/usr/bin/env node
// The CI pane's volatile in-progress block must render the producer's ANSI
// SGR colour instead of printing it. Regression: the block was written with
// textContent, so the (invisible) ESC byte vanished and a pytest progress row
// showed as `[0m[32m.[0m[32m.` literal text.
//
// Usage: node multitail-ci-ansi.test.js   (exit 0 on success)

'use strict';

const path = require('path');
const fs = require('fs');

const NODE_MODULES = process.env.QM_NODE_MODULES ||
  '/tmp/queue-minisite-test/node_modules';
const { JSDOM } = require(path.join(NODE_MODULES, 'jsdom'));
const STATIC_DIR = path.dirname(path.resolve(__filename));
const src = fs.readFileSync(path.join(STATIC_DIR, 'multitail.js'), 'utf8');
const ansiSrc = fs.readFileSync(path.join(STATIC_DIR, 'ansi.js'), 'utf8');

const html = `<!doctype html><html><body>
  <header class="topbar"><div class="meta" id="topbar-meta">
    <span class="count multitail-control"><button type="button" id="multitail-toggle"
      aria-pressed="false" aria-controls="multitail">multitail</button></span></div></header>
  <main id="queue-root">
    <article class="item state-running log-clickable" data-queue-id="q-ci"
      data-queue-status="running" data-queue-summary="CI run" data-log-mode="live"
      data-live-log-mode="ci"></article>
  </main>
  <section id="multitail" class="multitail" data-no-morph hidden>
    <header class="multitail-head"><h2 id="multitail-title">multitail</h2>
      <span id="multitail-count"></span><button type="button" id="multitail-exit">exit</button></header>
    <div id="multitail-panes"></div><p id="multitail-empty" hidden>Nothing</p>
  </section></body></html>`;

const dom = new JSDOM(html, { runScripts: 'outside-only' });
const { window } = dom;
const { document } = window;
const streams = [];
window.EventSource = class {
  constructor(url) { this.url = url; this.closed = false; streams.push(this); }
  close() { this.closed = true; }
  emit(o) { if (this.onmessage) this.onmessage({ data: JSON.stringify(o) }); }
};
window.eval(ansiSrc);
window.eval(src);

let failures = 0;
function assert(label, cond, detail) {
  if (cond) console.log('  ok  ' + label);
  else { failures += 1; console.error('  FAIL ' + label + (detail ? '\n       ' + detail : '')); }
}

document.getElementById('multitail-toggle').click();
const pane = document.querySelector('#multitail-panes .mt-pane[data-queue-id="q-ci"]');
const es = streams.find((s) => !s.closed);
es.emit({ type: 'meta', kind: 'stream-start', mode: 'ci', label: 'q-ci' });

const E = '\u001b';
// The pattern from the screenshot: stamped pytest progress, green dots,
// yellow skips, a percentage, plus a markup-looking payload that must stay inert.
const progress = '2026-12-01T18:47:22.83Z ' + E + '[0m' +
  (E + '[32m.').repeat(3) + E + '[0m' + (E + '[33ms').repeat(2) + E + '[0m [ 42%]';
es.emit({ type: 'meta', kind: 'ci-status', ts: 1, final: false, lines: [
  "job 'tests' in_progress",
  progress,
  E + '[31m<img src=x onerror=alert(1)>' + E + '[0m',
  'progress 10%\r' + E + '[2Kprogress 90%',
] });

const live = pane.querySelector('.mt-pane-stream .mt-ci-live');
assert('in-progress block exists', !!live);
const text = live ? live.textContent : '';
assert('no literal SGR text', !/\[\d+(?:;\d+)*m/.test(text), JSON.stringify(text));
assert('no ESC byte left', text.indexOf(E) === -1);
assert('dots and skips visible in order',
  text.indexOf('...ss [ 42%]') !== -1, JSON.stringify(text));
assert('timestamp kept', text.indexOf('2026-12-01T18:47:22.83Z') !== -1);
assert('green dots are a styled span',
  Array.from(live.querySelectorAll('span')).some(
    (s) => s.textContent === '...' && (s.className || s.getAttribute('style'))),
  live && live.innerHTML);
assert('markup stays inert text', !!live && live.querySelector('img') === null &&
  text.indexOf('<img src=x onerror=alert(1)>') !== -1);
assert('CR rewrite keeps only the final frame',
  text.indexOf('progress 90%') !== -1 && text.indexOf('progress 10%') === -1,
  JSON.stringify(text));

es.emit({ type: 'meta', kind: 'ci-status', ts: 2, final: false,
  lines: [E + '[32mok' + E + '[0m'] });
assert('block is rewritten per frame', live.textContent === 'ok',
  JSON.stringify(live.textContent));

console.log(failures ? failures + ' failure(s)' : 'all passed');
process.exit(failures ? 1 : 0);
