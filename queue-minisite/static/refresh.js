// Live refresh tick for the queue minisite.
//
// Strategy: every REFRESH_MS we GET /api/queue, build a fresh DOM tree
// from the JSON in memory, then morphdom-merge it into the live page.
// Morphdom only touches changed nodes — open modals, in-progress drags,
// <details> expansion, scroll position, and focus all survive a tick.
//
// The Jinja template renders the canonical first paint server-side. This
// script's buildXxx() functions mirror that markup exactly so the merge
// is a no-op on unchanged items. Anything that affects the visible UI
// (data-* attrs, classes, button text, badges) MUST be reflected in
// both places — see templates/index.html § sections RUNNING/PENDING/
// DONE/ABANDONED for the source of truth.
//
// Escape hatches:
//   - data-no-morph attribute on an element causes morphdom to skip it
//     entirely (used on the action-modal and log-modal so they survive
//     refreshes; both live OUTSIDE #queue-root, so this is belt + braces).
//   - Elements with an active drag (.dragging) or active drop-target
//     highlight (.drop-target) are skipped during the merge so a
//     drag-in-progress isn't rug-pulled by a refresh that lands mid-
//     gesture.
//   - <details> open state is explicitly preserved: if the live element
//     is open, we set the new element open before morphdom diffs them.
//   - The five status sections are themselves <details class="queue-section">
//     (foldable, botchat #843). Their open state can't ride the rule above
//     (the renderer emits a static default, so a collapsed RUNNING would
//     re-open every tick), so it is resolved from localStorage — falling
//     back to the live element — in applySectionStateToEl.
//   - Scroll position is window-level on this page (the .queue-list
//     containers grow with content rather than scrolling internally), so
//     no per-section scroll capture is needed — morphdom touches the
//     subtree without re-laying out the document.
//
// On totals/error change we still run the same merge — no full
// `location.reload()` anymore. The previous behavior (reload on count
// change) was the disruption Andrew flagged: any open modal would close,
// scroll position would jump, drag would abort. This rewrite eliminates
// all of that.

(function () {
  'use strict';
  const REFRESH_MS = 5000;

  // Lookup once. The element is required — if it's absent, refresh is a
  // no-op (avoids throwing on partial DOMs / template rebuilds).
  const queueRoot = document.getElementById('queue-root');
  const topbarMeta = document.getElementById('topbar-meta');
  if (!queueRoot) return;

  // ---------------------------------------------------------------------
  // HTML escape — we build markup as strings (template-literal style)
  // because it's easier to keep in lockstep with the Jinja template than
  // a verbose createElement() ladder. All user-supplied content goes
  // through esc(); attribute values that may contain quotes go through
  // attr().
  // ---------------------------------------------------------------------
  function esc(s) {
    if (s === null || s === undefined) return '';
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }
  function attr(s) {
    if (s === null || s === undefined) return '';
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/"/g, '&quot;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  // ---------------------------------------------------------------------
  // Relative-age token wrapper. Mirrors the Jinja template's
  // `<span class="rel-age" data-rel-epoch="<unix seconds>">TEXT</span>`
  // so the shared live-age ticker (static/rel-age.js) picks up
  // refresh-rendered cards too. `age` is the server-rendered fallback
  // string; `epoch` is the unix-seconds anchor (null/absent => no tick,
  // just the static string). Must stay in lockstep with the template
  // markup so a morphdom merge is a no-op on an unchanged item.
  // ---------------------------------------------------------------------
  function relAge(age, epoch) {
    const hasEpoch = epoch !== null && epoch !== undefined && isFinite(epoch) && epoch > 0;
    const dataAttr = hasEpoch ? ` data-rel-epoch="${attr(Math.round(epoch))}"` : '';
    return `<span class="rel-age"${dataAttr}>${esc(age || '')}</span>`;
  }

  // ---------------------------------------------------------------------
  // Model tag — WHICH MODEL ran this item, as a short chip ("opus" /
  // "sonnet" / ...) with the raw transcript id on hover. Rendered in every
  // card's HEAD, the one part of a row compact density never elides, so the
  // tag survives compact the way the priority + agent-stats cells do.
  //
  // The server (app.py _shape) resolves it from the agent transcript and
  // pre-formats `model_label` (family shorthand, or the raw id when the
  // family is unrecognised — we never invent a label). It is "" whenever no
  // model is attributable — workload / hostjob items ran no model, pending
  // items have not run, and an item whose transcript is gone has no truthful
  // answer — and we then render NOTHING. Absent is absent: no "unknown"
  // placeholder. MUST mirror the model_tag() macro in templates/index.html.
  // ---------------------------------------------------------------------
  // CI chip for passive external rows (`it.kind === 'ci'`): the run's status,
  // or its final outcome once closed, plus an http(s) link to the run. Renders
  // nothing for any other row. MUST mirror the ci_tag() macro in
  // templates/index.html.
  function ciTag(it, withLink) {
    if (withLink === undefined) withLink = true;
    if (!it || it.kind !== 'ci' || !it.ci) return '';
    const ci = it.ci;
    const state = ci.outcome || ci.status || 'running';
    const cls = String(state).replace(/ /g, '-');
    const jobTxt = ci.job ? ` (${ci.job})` : '';
    let out = `<span class="badge ci-badge ci-${attr(cls)}" title="external CI run: ${attr(ci.provider)} ${attr(ci.repo)}#${attr(ci.run)}${attr(jobTxt)}">ci ${esc(state)}</span>`;
    if (withLink && ci.url) {
      out += `<a class="ci-link" href="${attr(ci.url)}" target="_blank" rel="noopener noreferrer" title="open the ${attr(ci.provider_label || 'CI')} run #${attr(ci.run)}">open run</a>`;
    }
    return out;
  }

  // Running-card body for a CI row: labelled run link (+ PR link) and the
  // owner/reaper meta line. MUST mirror the ci_body() macro in
  // templates/index.html.
  function ciBody(it) {
    if (!it || it.kind !== 'ci' || !it.ci) return '';
    const ci = it.ci;
    let line = `<span class="ci-prov">${esc(ci.provider_label || 'CI')} run</span> · <span class="ci-repo">${esc(ci.repo)}</span>`;
    if (ci.job) line += ` · <span class="ci-job">${esc(ci.job)}</span>`;
    if (ci.branch) line += ` · branch <span class="ci-branch">${esc(ci.branch)}</span>`;
    if (ci.url) line += ` → <a class="ci-link" href="${attr(ci.url)}" target="_blank" rel="noopener noreferrer">open run</a>`;
    if (ci.pr_url) line += ` · <a class="ci-link ci-pr-link" href="${attr(ci.pr_url)}" target="_blank" rel="noopener noreferrer">open PR</a>`;
    return `<p class="ci-body">${line}</p>` +
      `<div class="age ci-reaper"><span>reaped by ${esc(ci.reaper || 'ci-sync')}</span><span class="sep">·</span><span>stale alarm: queue ci check</span></div>`;
  }

  function modelTag(it) {
    const label = it.model_label || '';
    if (!label) return '';
    return `<span class="model-tag" title="model: ${attr(it.model || label)}">${esc(label)}</span>`;
  }

  // ---------------------------------------------------------------------
  // Subagent-tree collapse persistence.
  //
  // The nested subagent tree (one .subagent-tree <details> per running card,
  // keyed by `data-tree-key` = the queue id) renders DEFAULT-EXPANDED on
  // first load. The operator can collapse/expand any card's tree; we persist
  // that per-card choice in localStorage under `subtree:<queueId>` ("1"=open,
  // "0"=closed). The DEFAULT (no stored value, e.g. first ever load) is OPEN.
  //
  // Why this can't ride the generic <details> preserve-open path in
  // onBeforeElUpdated: that path only re-applies `open` when the LIVE element
  // is open. Because our server + renderer both emit `open` by default, a
  // user-COLLAPSED tree would be slammed back open on the next 5s tick. So
  // we read localStorage explicitly for .subagent-tree nodes during the merge
  // (applySubtreeStateToEl) and re-apply it after the first server paint
  // (applySubtreeState). Everything is dependency-free + fails safe to OPEN.
  // ---------------------------------------------------------------------
  const SUBTREE_KEY_PREFIX = 'subtree:';

  function readSubtreeStored(key) {
    if (!key) return null;
    try {
      return window.localStorage.getItem(SUBTREE_KEY_PREFIX + key);
    } catch (_) {
      return null; // private mode / disabled storage -> default open
    }
  }

  function writeSubtreeStored(key, isOpen) {
    if (!key) return;
    try {
      window.localStorage.setItem(SUBTREE_KEY_PREFIX + key, isOpen ? '1' : '0');
    } catch (_) { /* storage unavailable -> just don't persist */ }
  }

  // Apply the stored collapse state to a single .subagent-tree element.
  // Default (no stored value) = OPEN (expanded). Returns nothing.
  function applySubtreeStateToEl(el) {
    if (!el || !el.getAttribute) return;
    const key = el.getAttribute('data-tree-key');
    if (!key) return;
    const stored = readSubtreeStored(key);
    if (stored === '0') {
      el.removeAttribute('open');
    } else {
      // stored === '1' OR null (first load) -> expanded
      el.setAttribute('open', '');
    }
  }

  // Re-apply stored state to every subagent tree currently in the DOM. Run
  // once after the server's first paint and again after each merge tick.
  function applySubtreeState() {
    const trees = document.querySelectorAll('.subagent-tree[data-tree-key]');
    for (let i = 0; i < trees.length; i += 1) {
      applySubtreeStateToEl(trees[i]);
    }
  }

  // Persist on toggle. One delegated capturing listener catches the native
  // <details> `toggle` event from any .subagent-tree and records its new
  // open/closed state keyed by queue id.
  document.addEventListener('toggle', (ev) => {
    const t = ev.target;
    if (!t || !t.classList || !t.classList.contains('subagent-tree')) return;
    const key = t.getAttribute && t.getAttribute('data-tree-key');
    if (!key) return;
    writeSubtreeStored(key, !!t.open);
  }, true);

  // ---------------------------------------------------------------------
  // Status-section fold state (botchat #843, 2026-08-05: "can you make the
  // sections foldable").
  //
  // Each status section is a native <details class="queue-section"
  // data-section-key="running|pending|blocked|done|abandoned">. Native
  // details/summary means the toggle itself needs zero JS and is keyboard +
  // AT accessible for free. What DOES need code is surviving the 5s
  // morphdom merge: every tick rebuilds the section markup from scratch, so
  // without explicit reconciliation the renderer's DEFAULT open/closed
  // state would slam the operator's choice back every 5 seconds (the same
  // failure mode the subagent-tree persistence above was written for).
  //
  // Reconciliation rules (applySectionStateToEl, called from
  // onBeforeElUpdated with the live element in hand):
  //   - stored '1' / '0' in localStorage  -> authoritative, applied.
  //   - nothing stored (first visit, or storage unavailable/private mode)
  //     -> mirror the LIVE element's current open state, so a fold made
  //     this session still survives ticks even when persistence is dead.
  // Defaults (used by the server's first paint and by the renderers below,
  // never by the merge): RUNNING + PENDING open — the actionable work;
  // BLOCKED / DONE / ABANDONED collapsed — 40+ parked/terminal rows are
  // exactly the noise worth folding. The item count lives in the <summary>,
  // so folding hides detail but never information.
  // ---------------------------------------------------------------------
  const SECTION_KEY_PREFIX = 'section:';
  // WEDGED / QUARANTINED / OTHER default OPEN: all three are
  // attention-required by construction (the first two still HOLD THEIR SCOPE
  // while nobody works them; the third is a status this UI doesn't recognise),
  // so folding them by default would re-create a softer version of the bug
  // they were added to fix.
  const SECTION_DEFAULT_OPEN = {
    running: true,
    wedged: true,
    quarantined: true,
    pending: true,
    blocked: false,
    external: false,
    scheduled: false,
    other: true,
    done: false,
    abandoned: false,
  };

  function sectionDefaultOpen(key) {
    return SECTION_DEFAULT_OPEN[key] === true;
  }

  function readSectionStored(key) {
    if (!key) return null;
    try {
      return window.localStorage.getItem(SECTION_KEY_PREFIX + key);
    } catch (_) {
      return null; // private mode / disabled storage -> fall back
    }
  }

  function writeSectionStored(key, isOpen) {
    if (!key) return;
    try {
      window.localStorage.setItem(SECTION_KEY_PREFIX + key, isOpen ? '1' : '0');
    } catch (_) { /* storage unavailable -> just don't persist */ }
  }

  // Apply fold state to a single .queue-section element.
  //   el     — the element to mutate (during a merge this is the NEW node).
  //   liveEl — optional live/on-page counterpart. When nothing is stored we
  //            mirror its open state rather than the static default, so an
  //            un-persisted fold isn't undone by the next tick.
  function applySectionStateToEl(el, liveEl) {
    if (!el || !el.getAttribute) return;
    const key = el.getAttribute('data-section-key');
    if (!key) return;
    const stored = readSectionStored(key);
    let open;
    if (stored === '1') open = true;
    else if (stored === '0') open = false;
    else if (liveEl) open = !!liveEl.open;
    else return; // no stored pref, no live node -> leave the default alone
    if (open) el.setAttribute('open', '');
    else el.removeAttribute('open');
  }

  // Apply STORED fold prefs to every section in the DOM. Deliberately a
  // no-op for sections with no stored value: that leaves the server's (or
  // the renderer's) default in place, which is what a first-time visitor
  // and a freshly-materialized section both want.
  function applySectionState() {
    const secs = document.querySelectorAll('.queue-section[data-section-key]');
    for (let i = 0; i < secs.length; i += 1) {
      applySectionStateToEl(secs[i]);
    }
  }

  // Persist on toggle. Delegated capturing listener (the <details> nodes are
  // rebuilt every tick, so binding to the elements themselves would leak).
  document.addEventListener('toggle', (ev) => {
    const t = ev.target;
    if (!t || !t.classList || !t.classList.contains('queue-section')) return;
    const key = t.getAttribute && t.getAttribute('data-section-key');
    if (!key) return;
    writeSectionStored(key, !!t.open);
  }, true);

  // Markup helpers so the five renderers below stay in lockstep with the
  // Jinja template (details wrapper + summary-wrapped <h2>).
  function sectionOpenAttr(key) {
    return sectionDefaultOpen(key) ? ' open' : '';
  }
  function sectionHead(key, label, countHtml) {
    return (
      `<details id="section-${key}" class="queue-section" ` +
      `data-section-key="${key}"${sectionOpenAttr(key)}>` +
      `<summary class="section-summary"><h2 class="section-title">${label} ` +
      `<span class="section-count">${countHtml}</span></h2></summary>`
    );
  }

  // ---------------------------------------------------------------------
  // Source filter — filters the visible queue cards by their producer
  // (the queue item's `created_by`: `main-loop`, `workload`, …). The
  // dropdown is populated from `state.sources`, the GLOBAL distinct
  // `created_by` set computed server-side over EVERY queue item — NOT a
  // per-section facet. Before this fix there was no source dropdown at
  // all (it "showed nothing"); the fix adds one fed by real queue data.
  //
  // Filtering is purely client-side (show/hide cards via the `filtered-out`
  // class) so it composes cleanly with the morphdom refresh: each tick
  // rebuilds the cards + the dropdown options, then re-applies the active
  // selection. The selected value survives the merge via onBeforeElUpdated.
  // ---------------------------------------------------------------------
  const SOURCE_FILTER_ID = 'source-filter';

  function buildSourceFilterHTML(sources) {
    const opts = ['<option value="">all sources</option>']
      .concat((sources || []).map(
        (s) => `<option value="${attr(s)}">${esc(s)}</option>`
      ))
      .join('');
    return (
      `<label class="source-filter-label" for="${SOURCE_FILTER_ID}">` +
      `<span class="sr-only">Filter by source</span>` +
      `<select id="${SOURCE_FILTER_ID}" class="source-filter" ` +
        `aria-label="Filter queue items by source (created_by)" ` +
        `title="Filter items by source (who enqueued them)">${opts}</select>` +
      `</label>`
    );
  }

  function getSourceFilterValue() {
    const sel = document.getElementById(SOURCE_FILTER_ID);
    return sel ? (sel.value || '') : '';
  }

  function applySourceFilter() {
    const want = getSourceFilterValue();
    const cards = document.querySelectorAll('#queue-root .item');
    cards.forEach((card) => {
      if (!want) {
        card.classList.remove('filtered-out');
        return;
      }
      const by = card.getAttribute('data-created-by') || '';
      card.classList.toggle('filtered-out', by !== want);
    });
  }

  // Delegated change handler — the <select> is rebuilt every tick, so we
  // bind on document rather than the (replaceable) element itself.
  document.addEventListener('change', (e) => {
    if (e.target && e.target.id === SOURCE_FILTER_ID) {
      applySourceFilter();
    }
  });

  // ---------------------------------------------------------------------
  // Section renderers — mirror templates/index.html block-for-block.
  // Returning HTML strings keeps the diff with the template easy to
  // eyeball. The outer section element gets a stable id (#section-X) so
  // morphdom keys the merge correctly.
  // ---------------------------------------------------------------------

  // Recursive subagent-node renderer. MUST mirror the subagent_node()
  // Jinja macro in templates/index.html so morphdom doesn't flap between
  // the server paint and the SPA refresh. Node shape (from app.py
  // _build_subagent_tree): { subagent_id, label, age, age_seconds,
  // queue_id, kind: "peer"|"child", children: [...] }.
  // `kind=="peer"` nodes are co-bound subagents (same queue id, NO spawn
  // edge to the owner). The binding only associates them with the item; it
  // records no retry/supersession relationship, so they render as FLAT
  // NEUTRAL siblings — no "attempt N" badge, no "superseded"/"live HEAD"
  // framing, no implied ordering — distinguished only by id / label / age.
  // `kind=="child"` nodes are genuine spawn descendants of the owner and
  // nest under their real parent (arbitrary depth via children).
  function renderSubagentNode(sa) {
    const sid = sa.subagent_id || '';
    const isPeer = sa.kind === 'peer';
    const cls = 'subagent-node subagent-log-clickable' +
      (isPeer ? ' subagent-peer' : '');
    let html =
      `<li class="${cls}" data-subagent-id="${attr(sid)}" data-log-mode="subagent" tabindex="0" role="button" aria-label="View live log for subagent ${attr(sid)}" title="Click to tail this subagent's live log">`;
    html +=
      `<code class="subagent-id">${esc(sid.slice(0, 12))}</code>` +
      `<span class="subagent-label">${esc(sa.label || sid)}</span>` +
      `<span class="subagent-age">${relAge(sa.age, sa.age_epoch)}</span>`;
    const children = sa.children || [];
    if (children.length) {
      html += '<ul class="subagent-list subagent-children">' +
        children.map((c) => renderSubagentNode(c)).join('') +
        '</ul>';
    }
    html += '</li>';
    return html;
  }

  function renderRunningItem(it) {
    // The <article> MUST carry `id="queue-<id>"` to mirror the Jinja
    // template (templates/index.html RUNNING block: `id="queue-{{ it.id }}"`).
    // getNodeKey() below keys nodes by `el.id` FIRST, falling back to
    // `data-queue-id`. The server paints `id="queue-<id>"` (morphdom key
    // `queue-<id>`); if this renderer OMITS the id, the refreshed node keys
    // as `qid:<id>` instead — a KEY MISMATCH. On the first 5s tick morphdom
    // then can't match the keyed server card to the new node, so it DISCARDS
    // the server-painted running card (INCLUDING its nested subagent tree)
    // and inserts a freshly-built one. That wholesale discard/recreate is
    // what flapped the subagent hierarchy on refresh (a transient
    // empty/partial `it.subagents` on the rebuild renders FLAT, with no
    // in-place server tree to morph against). Emitting the id keeps the
    // morphdom key stable across paint↔refresh so the card (and its tree) is
    // updated IN PLACE — identity preserved, no discard. (Sibling renderers
    // renderBlockedItem/renderPendingItem already emit it; this one had
    // drifted. renderTerminalItem intentionally omits it to match the
    // template's done/abandoned sections, which also omit it — consistent.)
    const owner = it.owner || {};
    const isStarting = !!it.is_starting;
    const workloadLabel = it.workload_label || '';
    const isWorkload = workloadLabel.length > 0;
    const hostjobLabel = it.hostjob_label || '';
    const isHostjob = hostjobLabel.length > 0;
    // Workload- and hostjob-bound items render as RUNNING (not starting)
    // regardless of active-agents.json — they tail a plain-text output file
    // (workload: /tmp/claude-workloads/<label>.output; hostjob:
    // <HOSTJOB_LOG_DIR>/<label>/log), not a subagent JSONL. Orphan badging is
    // also suppressed for both since active-agents tracks subagents, not
    // workload / hostjob procs.
    const ownerAlive = owner.alive;
    const orphan = ownerAlive === false && !isStarting && !isWorkload && !isHostjob;
    const stateCls = (isStarting && !isWorkload && !isHostjob) ? 'state-starting' : 'state-running';
    // PR #131: starting rows are clickable too — clicking opens the
    // log modal in a polling state, retrying SSE until the agent's
    // first event lands. Must match the server-side template
    // (templates/index.html) so the SPA refresh tick doesn't overwrite
    // the server's clickable markup with a non-clickable replacement
    // every REFRESH_MS.
    const isClickable = true;
    const cardClasses = [
      'item',
      stateCls,
      'drop-zone',
      'log-clickable',
      orphan ? 'orphan' : '',
    ].filter(Boolean).join(' ');
    const startingFlag = (isStarting && !isWorkload && !isHostjob) ? '1' : '0';
    const isCi = it.kind === 'ci';
    const logMode = (isHostjob || isCi) ? 'hostjob' : (isWorkload ? 'workload' : 'live');
    // aria-label / title vary by state so screen readers + tooltips
    // describe the polling behaviour for starting rows. Mirrors the
    // template's logic.
    let logKindLabel;
    if (isHostjob) logKindLabel = 'hostjob';
    else if (isWorkload) logKindLabel = 'workload';
    else if (isStarting) logKindLabel = 'live (polling — waiting for first event)';
    else logKindLabel = 'live';
    let logViewNoun;
    if (isHostjob) logViewNoun = 'hostjob output';
    else if (isWorkload) logViewNoun = 'workload output';
    else logViewNoun = 'live log';
    const titleText = (isStarting && !isWorkload && !isHostjob)
      ? 'Click to open log viewer — polls for the agent\'s first event, then tails live. Drop a pending item here to set this as its dependency.'
      : `Click to view ${logViewNoun}. Drop a pending item here to set this as its dependency.`;
    const logModeAttr = `data-log-mode="${logMode}" tabindex="0" role="button" aria-label="View ${logKindLabel} log for ${attr(it.id)}" title="${attr(titleText)}"`;
    const workloadAttr = isWorkload ? ` data-workload-label="${attr(workloadLabel)}"` : '';
    const hostjobAttr = isHostjob ? ` data-hostjob-label="${attr(hostjobLabel)}"` : '';
    // MULTITAIL ELIGIBILITY (data-live-log-mode). Emitted ONLY when the server
    // says this row has a log to tail right now — `live_log_mode` is
    // "hostjob" / "workload" / "live" / "" and is NARROWER than logMode above:
    // every running card is clickable, but a `starting` item whose agent has
    // not written yet has nothing to read, and multitail.js must not spend a
    // pane (or one of the browser's few concurrent connections) on an empty
    // stream. MUST mirror templates/index.html — this markup replaces the
    // server paint on the first tick.
    const liveLogMode = it.live_log_mode || '';
    const liveLogAttr = (liveLogMode
      ? ` data-live-log-mode="${attr(liveLogMode)}"`
      : '') +
      (isCi ? ' data-ci-row="1"' : '') +
      (it.ci_parent ? ` data-ci-parent="${attr(it.ci_parent)}"` : '') +
      (isCi && it.ci ? ` data-ci-run="${attr(it.ci.run)}"` : '');

    let head = '';
    if (isStarting && !isWorkload && !isHostjob) {
      head += '<span class="badge state-starting" title="registered, waiting for agent to emit first event">starting</span>';
    } else {
      head += '<span class="badge state-running">running</span>';
    }
    if (isWorkload) {
      head += `<span class="badge workload-badge" title="workload-bound: tails /tmp/claude-workloads/${attr(workloadLabel)}.output">workload</span>`;
    }
    if (isHostjob) {
      head += `<span class="badge hostjob-badge" title="hostjob-bound: tails the host job log for ${attr(hostjobLabel)}">hostjob</span>`;
    }
    if (orphan) head += '<span class="badge state-orphan">orphan</span>';
    if (it.group_head) head += '<span class="badge ghead" title="head of serialization group">head</span>';
    head += `<span class="id">${esc(it.id)}</span>`;
    head += `<span class="prio" title="priority">p${esc(it.priority)}</span>`;
    head += modelTag(it) + ciTag(it, false);
    // Agent activity cell (botchat #2967) — MUST mirror the RUNNING block in
    // templates/index.html: tool-call + context-token counters for the live
    // agent bound to this queue id, in the HEAD so compact density keeps it.
    // Labels come pre-formatted from the server (full_label / short_label /
    // title) so both renderers print identical strings. Omitted entirely when
    // it.agent_stats is null (feature off / snapshot absent or stale / no
    // matching agent) — never a frozen or placeholder number. The data-*
    // attributes carry the server's formatted strings for multitail.js's
    // per-pane footer bar, which reads them off this row rather than
    // re-deriving them; MUST stay in step with templates/index.html.
    const agentStats = it.agent_stats;
    if (agentStats) {
      head += `<span class="agent-stats" title="${attr(agentStats.title || '')}" data-tool-calls="${attr(agentStats.tool_calls ?? '')}" data-context-tokens="${attr(agentStats.context_tokens ?? '')}" data-calls-text="${attr(agentStats.calls_text || '')}" data-ctx-text="${attr(agentStats.ctx_text || '')}" data-out-text="${attr(agentStats.out_text || '')}" data-last-tool="${attr(agentStats.last_tool || '')}" data-age-text="${attr(agentStats.age_text || '')}">` +
        `<span class="agent-stats-full">${esc(agentStats.full_label || '')}</span>` +
        `<span class="agent-stats-short">${esc(agentStats.short_label || '')}</span>` +
        '</span>';
    }
    head += `<button type="button" class="action-btn stop-btn" data-action="stop" data-id="${attr(it.id)}" data-summary="${attr(it.summary)}" title="Stop this running item">stop</button>`;

    const startedIso = it.started_at_iso || '';
    const ageLabel = (isStarting && !isWorkload && !isHostjob) ? 'registered' : 'running';
    let ageBlock = '';
    ageBlock += `<span ${startedIso ? `data-local-time-iso="${attr(startedIso)}" data-local-time-title-only` : ''} title="${attr(startedIso)}">${esc(ageLabel)} ${relAge(it.age, it.age_epoch)}</span>`;
    ageBlock += '<span class="sep">·</span>';
    if (isHostjob) {
      ageBlock += `<span title="hostjob output tail for ${attr(hostjobLabel)}">hostjob ${esc(hostjobLabel)}</span>`;
    } else if (isWorkload) {
      ageBlock += `<span title="workload output tail: /tmp/claude-workloads/${attr(workloadLabel)}.output">workload ${esc(workloadLabel)}</span>`;
    } else if (isStarting) {
      ageBlock += '<span class="agent-spawning" title="queue item registered, waiting for agent\'s first JSONL event"><span class="spinner" aria-hidden="true"></span>agent spawning…</span>';
    } else if (owner.mode === 'agent') {
      const aid = owner.agent_id || '';
      const aliveTxt = owner.alive ? 'alive' : 'STALE';
      ageBlock += `<span title="claude-watch agent transcript mtime (${attr(aid)})">agent ${esc(aid.slice(0, 12))} ${esc(aliveTxt)} (${relAge(owner.jsonl_age || '?', owner.jsonl_age_epoch)})</span>`;
    } else if (owner.mode === 'ci') {
      ageBlock += `<span title="passive CI row: created, updated and reaped by its syncer">${esc(owner.label || (it.ci && it.ci.owner) || 'ci syncer')}</span>`;
    } else {
      ageBlock += '<span title="no matching agent record in claude-watch state">owner unknown</span>';
    }
    if (it.created_by && owner.mode !== 'ci') ageBlock += `<span class="sep">·</span><span>by ${esc(it.created_by)}</span>`;

    let scope = '';
    if (it.scope && it.scope.length) {
      scope = '<div class="scope">' +
        it.scope.map((s) => `<span class="chip">${esc(s)}</span>`).join('') +
        '</div>';
    }

    let prompt = '';
    if (it.description) {
      prompt = '<details class="prompt-toggle">' +
        `<summary class="prompt-summary">Prompt (${esc(it.description.length)} chars)</summary>` +
        `<pre class="prompt-body">${esc(it.description)}</pre>` +
        '</details>';
    }

    // Nested subagent tree -- mirrors the RUNNING block in
    // templates/index.html. it.subagents is computed server-side by
    // app.py _build_subagent_tree for running items: subagents are
    // attributed to their owning queue item via the AUTHORITATIVE
    // agent_id->queue_id bindings (post-tool-agent-arm-hook), the owner
    // agent is DROPPED (it IS the item, not a child); genuine spawn-children
    // nest under their real parent, while co-bound same-item agents with NO
    // spawn edge render as FLAT NEUTRAL peers (kind="peer", no "attempt N").
    // Each node is rendered by the recursive renderSubagentNode() below — MUST mirror
    // the subagent_node() Jinja macro in templates/index.html so morphdom
    // doesn't flap between the server paint and this 5s SPA re-render.
    const subagents = it.subagents || [];
    let subtree = '';
    if (subagents.length) {
      const nodes = subagents.map((sa) => renderSubagentNode(sa)).join('');
      // DEFAULT-EXPANDED (`open`) + collapsible — mirrors templates/index.html
      // so morphdom doesn't flap. `data-tree-key` (the queue id) is the
      // localStorage persistence key (see applySubtreeState + the toggle
      // listener below).
      subtree = `<details class="prompt-toggle subagent-tree" open data-tree-key="${attr(it.id)}">` +
        `<summary class="prompt-summary">Subagents (${esc(subagents.length)})</summary>` +
        `<ul class="subagent-list">${nodes}</ul>` +
        '</details>';
    }

    return (
      `<article id="queue-${attr(it.id)}" class="${cardClasses}" data-queue-id="${attr(it.id)}" data-queue-status="running" data-created-by="${attr(it.created_by || '')}" data-queue-starting="${startingFlag}" data-queue-summary="${attr(it.summary)}" data-queue-description="${attr(it.description)}" data-agent-id="${attr(owner.agent_id || '')}"${workloadAttr}${hostjobAttr}${liveLogAttr} ${logModeAttr}>` +
      `<header class="item-head">${head}</header>` +
      `<p class="summary">${esc(it.summary)}</p>` +
      ciBody(it) +
      `<div class="age">${ageBlock}</div>` +
      scope +
      prompt +
      subtree +
      '</article>'
    );
  }

  function renderBlockedItem(it, cls) {
    cls = cls || 'blocked';
    const stateCls = cls === 'blocked' ? 'state-blocked' : `state-waiting-${cls}`;
    // Markup MUST mirror the BLOCKED block in templates/index.html.
    //
    // BLOCKED items are status=blocked — the owning agent moved itself
    // there via `session-task queue block <id> --reason ...`. The reason
    // is operator-set free text; it is NOT a depends_on edge. Do NOT cull
    // these by referenced-blocker state (e.g. "blocker q-XYZ is done so
    // hide this") — the operator set the block and only the operator
    // (via `session-task queue unblock`) clears it. The server-side
    // shaping in app.py already emits exactly the items with
    // ``status == "blocked"``; this renderer just mirrors the markup.
    //
    // Prior bug (q-2026-05-20-db66): this renderer + section did not
    // exist, so the SPA's first refresh tick built a queue-root WITHOUT
    // #section-blocked and morphdom discarded the server-rendered
    // blocked section. Visible symptom: "BLOCKED 1" on first paint,
    // then disappears ~5s later.
    let head = '';
    head += `<span class="badge ${stateCls}" title="parked on an external blocker or event; no live agent expected">${esc(it.badge_label || 'blocked')}</span>`;
    if (it.group_head) head += '<span class="badge ghead" title="head of serialization group">head</span>';
    head += `<span class="id">${esc(it.id)}</span>`;
    head += `<span class="prio" title="priority">p${esc(it.priority)}</span>`;
    head += modelTag(it) + ciTag(it);

    const blockedIso = it.blocked_at_iso || '';
    let ageBlock = `<span ${blockedIso ? `data-local-time-iso="${attr(blockedIso)}" data-local-time-title-only` : ''} title="${attr(blockedIso)}">blocked ${relAge(it.age, it.age_epoch)}</span>`;
    if (it.created_by) ageBlock += `<span class="sep">·</span><span>by ${esc(it.created_by)}</span>`;

    let scope = '';
    if (it.scope && it.scope.length) {
      scope = '<div class="scope">' +
        it.scope.map((s) => `<span class="chip">${esc(s)}</span>`).join('') +
        '</div>';
    }

    let reasonHtml = '';
    if (it.wait_ref) {
      reasonHtml = `<p class="description wait-line"><strong>waiting on:</strong> <code>${esc(it.wait_ref)}</code>` +
        (it.wait_note ? ` &mdash; ${esc(it.wait_note)}` : '') + '</p>';
    } else if (it.block_reason) {
      reasonHtml = `<p class="description"><strong>blocker:</strong> ${esc(it.block_reason)}</p>`;
    }

    let prompt = '';
    if (it.description) {
      prompt = '<details class="prompt-toggle">' +
        `<summary class="prompt-summary">Prompt (${esc(it.description.length)} chars)</summary>` +
        `<pre class="prompt-body">${esc(it.description)}</pre>` +
        '</details>';
    }

    // CLICKABLE (botchat #2413): the card opens the detail modal in
    // `meta` mode — no stream (a blocked item has no live agent and
    // `session-task queue block` never stamps log_archive_path), just the
    // full block reason plus the usual scope / group / timestamp / deps
    // rows. Compact density elides the `.description` paragraph that
    // carries the reason on the card, so without this the reason is
    // unreadable without switching density modes. MUST mirror the BLOCKED
    // block in templates/index.html — an affordance present only there is
    // discarded by morphdom on the first 5s tick.
    return (
      `<article id="queue-${attr(it.id)}" class="item ${stateCls} log-clickable" data-wait-class="${attr(cls)}" data-queue-id="${attr(it.id)}" data-queue-status="blocked" data-created-by="${attr(it.created_by || '')}" data-queue-summary="${attr(it.summary)}" data-queue-description="${attr(it.description)}" data-log-mode="meta" tabindex="0" role="button" aria-label="View details for ${attr(it.id)}, including the block reason" title="Click to view item details + the full block reason.">` +
      `<header class="item-head">${head}</header>` +
      `<p class="summary">${esc(it.summary)}</p>` +
      reasonHtml +
      `<div class="age">${ageBlock}</div>` +
      scope +
      prompt +
      '</article>'
    );
  }

  // Shared card fragments for the scope-holding + fallback sections. Kept as
  // helpers so the three renderers below can't drift from each other.
  function renderScope(it) {
    if (!it.scope || !it.scope.length) return '';
    return '<div class="scope">' +
      it.scope.map((s) => `<span class="chip">${esc(s)}</span>`).join('') +
      '</div>';
  }

  function renderPrompt(it) {
    if (!it.description) return '';
    return '<details class="prompt-toggle">' +
      `<summary class="prompt-summary">Prompt (${esc(it.description.length)} chars)</summary>` +
      `<pre class="prompt-body">${esc(it.description)}</pre>` +
      '</details>';
  }

  // Exit commands for a scope-holding state. MUST mirror the exit_cmd() Jinja
  // macro in templates/index.html: this markup replaces the server's paint on
  // the first 5s tick, so an affordance present only in the template silently
  // disappears — the same way the whole BLOCKED section once did
  // (q-2026-05-20-db66).
  //
  // Commands, not one-click buttons, on purpose: every exit is an assertion
  // about whether a process is still alive, and that judgement is exactly
  // what the quarantine state exists to stop the system from making on an
  // inference. The copy button (static/copy-cmd.js) removes the typing, not
  // the decision.
  function renderExitList(exits, label) {
    const heading = label || 'exits';
    const rows = exits.map(([cmd, note]) => (
      '<li class="exit">' +
      `<code class="exit-cmd">${esc(cmd)}</code>` +
      `<button type="button" class="copy-cmd-btn" data-copy="${attr(cmd)}" ` +
      `title="Copy this command" aria-label="Copy command: ${attr(cmd)}">copy</button>` +
      `<span class="exit-note">${esc(note)}</span>` +
      '</li>'
    )).join('');
    return (
      `<div class="exits"><span class="exits-label">${esc(heading)}</span>` +
      `<ul class="exit-list">${rows}</ul></div>`
    );
  }

  function renderWedgedItem(it) {
    // Markup MUST mirror the WEDGED block in templates/index.html.
    //
    // `wedged` items were dropped entirely by the old bucketing (no branch
    // matched, no else existed), so a stuck agent's row vanished from the UI
    // while it kept holding its scope.
    let head = '<span class="badge state-wedged" title="was running; the owning agent is stuck. Still holds its scope.">wedged</span>';
    if (it.group_head) head += '<span class="badge ghead" title="head of serialization group">head</span>';
    head += `<span class="id">${esc(it.id)}</span>`;
    head += `<span class="prio" title="priority">p${esc(it.priority)}</span>`;
    head += modelTag(it) + ciTag(it);

    const iso = it.wedged_at_iso || '';
    let ageBlock = `<span ${iso ? `data-local-time-iso="${attr(iso)}" data-local-time-title-only` : ''} title="${attr(iso)}">wedged ${relAge(it.age, it.age_epoch)}</span>`;
    if (it.created_by) ageBlock += `<span class="sep">·</span><span>by ${esc(it.created_by)}</span>`;

    let reasonHtml = '';
    if (it.wedged_reason) {
      reasonHtml = `<p class="description abandon-reason"><strong>wedge:</strong> ${esc(it.wedged_reason)}</p>`;
    }

    const exits = renderExitList([
      [`session-task queue unwedge ${it.id}`,
        'the agent recovered — back to running'],
      [`session-task queue abandon ${it.id} --reason "..."`,
        'give up — quarantines the item (scope stays held) unless you pass --confirmed-dead'],
    ]);

    return (
      `<article id="queue-${attr(it.id)}" class="item state-wedged" data-queue-id="${attr(it.id)}" data-queue-status="wedged" data-created-by="${attr(it.created_by || '')}" data-queue-summary="${attr(it.summary)}" data-queue-description="${attr(it.description)}">` +
      `<header class="item-head">${head}</header>` +
      `<p class="summary">${esc(it.summary)}</p>` +
      reasonHtml +
      `<div class="age">${ageBlock}</div>` +
      renderScope(it) +
      exits +
      renderPrompt(it) +
      '</article>'
    );
  }

  function renderQuarantinedItem(it) {
    // Markup MUST mirror the QUARANTINED block in templates/index.html.
    //
    // A quarantined item is an abandon that could NOT be proven safe: the
    // owning process may still be alive, so the scope stays locked and the
    // item waits on a human. Dropping it from the render (the old behavior)
    // meant the operator saw the work vanish while every later spawn on that
    // scope was refused with no visible cause.
    let head = '<span class="badge state-quarantined" title="abandoned without evidence the agent is gone — the scope is STILL HELD. Needs an operator decision.">quarantined</span>';
    if (it.quarantined_from) {
      head += `<span class="badge quarantined-from" title="status the item held when it was quarantined">from ${esc(it.quarantined_from)}</span>`;
    }
    if (it.group_head) head += '<span class="badge ghead" title="head of serialization group">head</span>';
    head += `<span class="id">${esc(it.id)}</span>`;
    head += `<span class="prio" title="priority">p${esc(it.priority)}</span>`;
    head += modelTag(it) + ciTag(it);

    const iso = it.quarantined_at_iso || '';
    let ageBlock = `<span ${iso ? `data-local-time-iso="${attr(iso)}" data-local-time-title-only` : ''} title="${attr(iso)}">quarantined ${relAge(it.age, it.age_epoch)}</span>`;
    if (it.created_by) ageBlock += `<span class="sep">·</span><span>by ${esc(it.created_by)}</span>`;

    let reasonHtml = '';
    if (it.quarantine_reason) {
      reasonHtml = `<p class="description abandon-reason"><strong>quarantine:</strong> ${esc(it.quarantine_reason)}</p>`;
    }
    reasonHtml += '<p class="description scope-held"><strong>scope still held.</strong> ' +
      'No agent is working this item, and no peer can spawn into its scope until the quarantine ends.</p>';

    // Three exits, descending evidential strength — same order the CLI
    // prints, so the two surfaces can't tell the operator different stories.
    const exits = renderExitList([
      [`session-task queue done ${it.id}`,
        'the agent came back and finished — strongest evidence it was alive'],
      [`session-task queue resurrect ${it.id}`,
        'respawn a replacement — old row goes terminal, new row carries the same scope'],
      [`session-task queue release ${it.id} --reason "..."`,
        'you assert the process is gone — terminal, frees the scope'],
    ]);

    return (
      `<article id="queue-${attr(it.id)}" class="item state-quarantined" data-queue-id="${attr(it.id)}" data-queue-status="quarantined" data-created-by="${attr(it.created_by || '')}" data-queue-summary="${attr(it.summary)}" data-queue-description="${attr(it.description)}">` +
      `<header class="item-head">${head}</header>` +
      `<p class="summary">${esc(it.summary)}</p>` +
      reasonHtml +
      `<div class="age">${ageBlock}</div>` +
      renderScope(it) +
      exits +
      renderPrompt(it) +
      '</article>'
    );
  }

  function renderOtherItem(it) {
    // Fallback card for a status with no declared section. Renders ONLY
    // fields every queue item is guaranteed to have, so it cannot break on a
    // status whose extra fields this code has never seen. Markup MUST mirror
    // the OTHER block in templates/index.html.
    const status = it.status || 'unknown';
    let head = `<span class="badge state-other" title="unrecognised status — this UI has no section for it">${esc(status)}</span>`;
    if (it.group_head) head += '<span class="badge ghead" title="head of serialization group">head</span>';
    head += `<span class="id">${esc(it.id)}</span>`;
    head += `<span class="prio" title="priority">p${esc(it.priority)}</span>`;
    head += modelTag(it) + ciTag(it);

    const iso = it.created_at_iso || '';
    let ageBlock = `<span ${iso ? `data-local-time-iso="${attr(iso)}" data-local-time-title-only` : ''} title="${attr(iso)}">created ${relAge(it.age, it.age_epoch)}</span>`;
    if (it.created_by) ageBlock += `<span class="sep">·</span><span>by ${esc(it.created_by)}</span>`;

    return (
      `<article id="queue-${attr(it.id)}" class="item state-other" data-queue-id="${attr(it.id)}" data-queue-status="${attr(status)}" data-created-by="${attr(it.created_by || '')}" data-queue-summary="${attr(it.summary)}" data-queue-description="${attr(it.description)}">` +
      `<header class="item-head">${head}</header>` +
      `<p class="summary">${esc(it.summary)}</p>` +
      `<div class="age">${ageBlock}</div>` +
      renderScope(it) +
      renderPrompt(it) +
      '</article>'
    );
  }

  function renderPendingItem(it) {
    // Markup MUST mirror the pending block in templates/index.html. Any
    // drift will cause morphdom to flap on every tick (server's first
    // paint differs from JS-rendered re-render → diff → repaint), and
    // can also drop affordances mid-session (Bug q-55b6: previous
    // version of this function omitted the force-start button + the
    // dep-link anchor / dep-remove-btn structure; first refresh after
    // server-rendered initial paint silently stripped them).
    //
    // ``ready`` class + ``ready`` badge are gated on the BACKEND's
    // ``ready_now`` field (group-head AND every depends_on resolved to
    // ``done``). The older ``group_head`` flag was FIFO-only and ignored
    // depends_on (Bug q-1b89).
    //
    // ``locked`` class + ``locked`` badge (Andrew #4430/#4432): a pending item
    // whose scope overlaps an operator ``queue lock`` is PARKED. The backend
    // sets ``ready_now`` False for it, so READY and LOCKED never co-occur;
    // LOCKED replaces READY and demotes the force-start button below.
    const cardClasses = [
      'item',
      'state-pending',
      'drop-zone',
      'draggable',
      it.ready_now ? 'ready' : '',
      it.locked ? 'locked' : '',
      (it.depends_on && it.depends_on.length) ? 'has-deps' : '',
    ].filter(Boolean).join(' ');

    let head = '';
    head += '<span class="badge state-pending">pending</span>';
    if (it.ready_now) head += '<span class="badge ghead" title="ready to spawn (group head, all deps done)">ready</span>';
    if (it.locked) head += '<span class="badge state-locked" title="parked by an operator scope lock — NOT ready to spawn; the dispatcher refuses it until the scope is unlocked">locked</span>';
    head += `<span class="id">${esc(it.id)}</span>`;
    head += `<span class="prio" title="priority">p${esc(it.priority)}</span>`;
    head += modelTag(it) + ciTag(it);
    if (it.depends_on && it.depends_on.length) {
      for (const dep of it.depends_on) {
        // Each dep is a clickable anchor (jumps to the target row)
        // with an "x" affordance to remove the edge via DELETE — must
        // match the Jinja template's structure so the page-level click
        // handlers (.dep-link, .dep-remove-btn) keep working after a
        // morphdom merge.
        head += `<span class="badge dep-badge" title="depends on ${attr(dep)} — click to scroll, x to remove">` +
          `<a class="dep-link" href="#queue-${attr(dep)}" data-dep-target="${attr(dep)}">&rarr; ${esc(dep)}</a>` +
          `<button type="button" class="dep-remove-btn" data-dep-source="${attr(it.id)}" data-dep-target="${attr(dep)}" title="Remove this dependency" aria-label="Remove dependency on ${attr(dep)}">&times;</button>` +
          `</span>`;
      }
    }
    head += '<span class="drag-handle" aria-hidden="true" title="drag to set dependency">&#x2630;</span>';
    // FORCE START is demoted to secondary on a LOCKED item (force-starting
    // bypasses the operator's scope lock); the unlock command in the body is
    // the intended way out. Mirrors the Jinja template's conditional class +
    // title.
    const forceCls = it.locked
      ? 'action-btn force-start-btn secondary force-start-locked'
      : 'action-btn force-start-btn';
    const forceTitle = it.locked
      ? 'Bypass the scope lock and promote to running anyway — prefer `queue unlock` (below) unless you mean to override the lock'
      : 'Override scope-conflict serialization and promote to running';
    head += `<button type="button" class="${forceCls}" data-action="force-start" data-id="${attr(it.id)}" data-summary="${attr(it.summary)}" title="${attr(forceTitle)}">force start</button>`;
    head += `<button type="button" class="action-btn abandon-btn" data-action="abandon" data-id="${attr(it.id)}" data-summary="${attr(it.summary)}" title="Remove this pending item from the queue">abandon</button>`;

    const createdIso = it.created_at_iso || '';
    let ageBlock = `<span ${createdIso ? `data-local-time-iso="${attr(createdIso)}" data-local-time-title-only` : ''} title="${attr(createdIso)}">created ${relAge(it.age, it.age_epoch)}</span>`;
    if (it.created_by) ageBlock += `<span class="sep">·</span><span>by ${esc(it.created_by)}</span>`;

    let scope = '';
    if (it.scope && it.scope.length) {
      scope = '<div class="scope">' +
        it.scope.map((s) => `<span class="chip">${esc(s)}</span>`).join('') +
        '</div>';
    }

    let prompt = '';
    if (it.description) {
      prompt = '<details class="prompt-toggle">' +
        `<summary class="prompt-summary">Prompt (${esc(it.description.length)} chars)</summary>` +
        `<pre class="prompt-body">${esc(it.description)}</pre>` +
        '</details>';
    }

    // LOCKED body — why the item is parked + the copyable unlock command(s).
    // MUST mirror the {% if it.locked %} block in the pending card of
    // templates/index.html (copy-not-click unlock affordance).
    let lockedBody = '';
    if (it.locked) {
      lockedBody += '<p class="description scope-locked"><strong>scope locked.</strong> ' +
        'An operator parked this scope with <code>queue lock</code>; the dispatcher will not spawn this item until it is unlocked.</p>';
      if (it.lock_reason) {
        lockedBody += `<p class="description abandon-reason"><strong>lock:</strong> ${esc(it.lock_reason)}</p>`;
      }
      const unlockExits = (it.unlock_commands || []).map((cmd) => (
        [cmd, 'release the operator scope lock — this item becomes ready to spawn again']
      ));
      lockedBody += renderExitList(unlockExits, 'unlock');
    }

    return (
      `<article id="queue-${attr(it.id)}" class="${cardClasses}" draggable="true" data-queue-id="${attr(it.id)}" data-queue-status="pending" data-created-by="${attr(it.created_by || '')}" data-queue-summary="${attr(it.summary)}" title="Drag onto another item to set as dependency">` +
      `<header class="item-head">${head}</header>` +
      `<p class="summary">${esc(it.summary)}</p>` +
      lockedBody +
      `<div class="age">${ageBlock}</div>` +
      scope +
      prompt +
      '</article>'
    );
  }

  function renderTerminalItem(it, status) {
    // Shared renderer for done + abandoned. They differ only in:
    //   - badge text + class
    //   - age anchor (completed_at_iso / abandoned_at_iso)
    //   - aria-label phrasing (archived log link)
    //   - abandoned has an optional reason paragraph
    const isDone = status === 'done';
    // An abandoned item the hostjob reaper flipped on a NON-ZERO worker exit
    // is a FAILURE, not an operator cancel — badge + label it `errored` and
    // class it `state-errored` so it's visually distinct (the backend also
    // pins these to the top of the abandoned bucket so the cap can't hide
    // them). Mirrors the SSR template branch in index.html.
    const isErroredHostjob = !isDone && !!it.is_errored_hostjob;
    const stateCls = isDone ? 'state-done' : 'state-abandoned';
    const badgeCls = isErroredHostjob ? 'state-errored' : stateCls;
    const badgeTxt = isDone ? 'done' : (isErroredHostjob ? 'errored' : 'abandoned');
    // A terminal hostjob keeps its on-disk log (<HOSTJOB_LOG_DIR>/<label>/log)
    // after completion, so the row stays clickable in hostjob mode even though
    // it has no archived agent transcript. hostjob mode takes precedence over
    // archive so a hostjob item opens its plain-text job log (its real
    // artifact). Mirrors the templates/index.html Done/Abandoned sections.
    const isHostjob = (it.hostjob_label || '').length > 0;
    const isClickable = it.has_archive || isHostjob;
    const cardClasses = [
      'item',
      stateCls,
      isErroredHostjob ? 'state-errored' : '',
      isClickable ? 'log-clickable' : '',
    ].filter(Boolean).join(' ');
    const archiveAttr = isHostjob
      ? `data-hostjob-label="${attr(it.hostjob_label)}" data-log-mode="hostjob" tabindex="0" role="button" aria-label="View hostjob output for ${attr(it.id)}" title="Click to view hostjob output."`
      : it.has_archive
      ? `data-log-mode="archive" tabindex="0" role="button" aria-label="View archived log for ${attr(it.id)}" title="Click to view archived log."`
      : '';
    const erroredAttr = isErroredHostjob ? ' data-errored-hostjob="1"' : '';

    const badgeTitle = isErroredHostjob
      ? ` title="hostjob exited non-zero (exit ${attr(it.hostjob_exit_code || '')}) — failed, not operator-cancelled"`
      : '';
    let head = `<span class="badge ${badgeCls}"${badgeTitle}>${esc(badgeTxt)}</span>` +
      `<span class="id">${esc(it.id)}</span>` +
      modelTag(it) + ciTag(it);
    if (isErroredHostjob) {
      head += `<span class="badge hostjob-badge" title="hostjob-bound: ${attr(it.hostjob_label || '')}">hostjob</span>`;
    }
    if (it.has_archive) {
      head += '<span class="badge log-badge" title="archived agent transcript available">log</span>';
    }

    const anchorIso = isDone ? it.completed_at_iso : it.abandoned_at_iso;
    const anchorLabel = isDone ? 'completed' : (isErroredHostjob ? 'errored' : 'abandoned');
    let ageBlock = `<span ${anchorIso ? `data-local-time-iso="${attr(anchorIso)}" data-local-time-title-only` : ''} title="${attr(anchorIso || '')}">${esc(anchorLabel)} ${relAge(it.age, it.age_epoch)}</span>`;
    if (it.created_by) ageBlock += `<span class="sep">·</span><span>by ${esc(it.created_by)}</span>`;

    // Must stay byte-identical in intent to templates/index.html — morphdom
    // replaces the server's first paint with this markup after ~5s, so a
    // label that exists only in the template silently disappears.
    let reasonHtml = '';
    if (!isDone && it.abandon_reason) {
      reasonHtml = `<p class="description abandon-reason"><strong>reason:</strong> ${esc(it.abandon_reason)}</p>`;
    }

    let prompt = '';
    if (it.description) {
      prompt = '<details class="prompt-toggle">' +
        `<summary class="prompt-summary">Prompt (${esc(it.description.length)} chars)</summary>` +
        `<pre class="prompt-body">${esc(it.description)}</pre>` +
        '</details>';
    }

    return (
      `<article class="${cardClasses}" data-queue-id="${attr(it.id)}" data-queue-status="${attr(status)}"${erroredAttr} data-created-by="${attr(it.created_by || '')}" data-queue-summary="${attr(it.summary)}" data-queue-description="${attr(it.description)}" ${archiveAttr}>` +
      `<header class="item-head">${head}</header>` +
      `<p class="summary">${esc(it.summary)}</p>` +
      reasonHtml +
      `<div class="age">${ageBlock}</div>` +
      prompt +
      '</article>'
    );
  }

  function renderRunningSection(state) {
    const totals = state.totals || {};
    const items = state.running || [];
    let body = '';
    if (!items.length) {
      body = '<div class="empty-mini">No running items.</div>';
    }
    body += items.map(renderRunningItem).join('');
    return (
      sectionHead('running', 'Running', esc(totals.running ?? items.length)) +
      body +
      '</details>'
    );
  }

  function renderBlockedSection(state) {
    // Three sections (blocked / external / scheduled) mirroring the Jinja
    // loop in templates/index.html.
    return renderWaitSection(state, 'blocked', 'Blocked') +
      renderWaitSection(state, 'external', 'Waiting on others') +
      renderWaitSection(state, 'scheduled', 'Scheduled');
  }

  function renderWaitSection(state, key, label) {
    // The Jinja template wraps the entire BLOCKED section in
    // `{% if blocked %}` — i.e. when the queue has zero blocked items,
    // there is NO #section-blocked element at all. Mirror that here:
    // if the SPA renders an empty #section-blocked while the server
    // omits it, morphdom would diff the two trees and re-create the
    // wrapper on every tick (and worse, never let the server's
    // omit-when-empty state stick after a refresh). Return an empty
    // string when there's nothing to render — morphdom will then
    // simply delete the wrapper if it was present before, which is
    // what we want.
    const totals = state.totals || {};
    const items = state[key] || [];
    if (!items.length) return '';
    return (
      sectionHead(key, label, esc(totals[key] ?? items.length)) +
      items.map((it) => renderBlockedItem(it, key)).join('') +
      '</details>'
    );
  }

  // WEDGED / QUARANTINED / OTHER sections. Like BLOCKED, the Jinja template
  // wraps each in `{% if ... %}`, so an empty section is ABSENT from the
  // server's paint — these renderers must return '' rather than an empty
  // wrapper or morphdom would re-create the section every tick.
  function renderWedgedSection(state) {
    const totals = state.totals || {};
    const items = state.wedged || [];
    if (!items.length) return '';
    return (
      sectionHead('wedged', 'Wedged', esc(totals.wedged ?? items.length)) +
      items.map(renderWedgedItem).join('') +
      '</details>'
    );
  }

  function renderQuarantinedSection(state) {
    const totals = state.totals || {};
    const items = state.quarantined || [];
    if (!items.length) return '';
    return (
      sectionHead('quarantined', 'Quarantined',
        esc(totals.quarantined ?? items.length)) +
      items.map(renderQuarantinedItem).join('') +
      '</details>'
    );
  }

  function renderOtherSection(state) {
    // The fallback bucket: every item whose status has no declared section.
    // This section is the structural half of the fix — without it, a status
    // added to the queue tomorrow would vanish here exactly the way `wedged`
    // and `quarantined` did, and nothing in the UI would say so.
    const totals = state.totals || {};
    const items = state.other || [];
    if (!items.length) return '';
    const count = totals.other ?? items.length;
    const statuses = (state.unknown_statuses || []).join(', ');
    const note = '<div class="section-note">' +
      `${esc(count)} item${count === 1 ? '' : 's'} with a status this UI has no section for` +
      (statuses ? ` (${esc(statuses)})` : '') +
      '. They are shown here rather than hidden. Add the status to ' +
      '<code>STATUS_SECTION</code> in <code>app.py</code>, plus a section in ' +
      '<code>templates/index.html</code> and <code>static/refresh.js</code>, ' +
      'to give it a first-class view.</div>';
    return (
      sectionHead('other', 'Other', esc(count)) +
      note +
      items.map(renderOtherItem).join('') +
      '</details>'
    );
  }

  function renderPendingSection(state) {
    const totals = state.totals || {};
    const items = state.pending || [];
    let body = '';
    if (!items.length) {
      body = '<div class="empty-mini">No pending items.</div>';
    }
    body += items.map(renderPendingItem).join('');
    return (
      sectionHead('pending', 'Pending', esc(totals.pending ?? items.length)) +
      body +
      '</details>'
    );
  }

  function renderDoneSection(state) {
    const totals = state.totals || {};
    const items = state.done_recent || [];
    let body = '';
    if (!items.length) {
      body = '<div class="empty-mini">No completed items.</div>';
    }
    body += items.map((it) => renderTerminalItem(it, 'done')).join('');
    return (
      sectionHead('done', 'Done', `${esc(items.length)} / ${esc(totals.done ?? 0)}`) +
      body +
      '</details>'
    );
  }

  function renderAbandonedSection(state) {
    const totals = state.totals || {};
    const items = state.abandoned_recent || [];
    let body = '';
    if (!items.length) {
      body = '<div class="empty-mini">No abandoned items.</div>';
    }
    body += items.map((it) => renderTerminalItem(it, 'abandoned')).join('');
    return (
      sectionHead('abandoned', 'Abandoned',
        `${esc(items.length)} / ${esc(totals.abandoned ?? 0)}`) +
      body +
      '</details>'
    );
  }

  function buildQueueDOM(state) {
    // Build a detached <main> with the sections in order. The merge
    // target is the live <main id="queue-root"> so we wrap in the same
    // tag + id.
    // Section order MUST match templates/index.html:
    //   RUNNING → WEDGED → QUARANTINED → PENDING → BLOCKED → OTHER
    //   → DONE → ABANDONED.
    // WEDGED + QUARANTINED sit directly under RUNNING because they ARE
    // in-flight items that still HOLD THEIR SCOPE — a pending item in the
    // same scope cannot spawn until one of them ends, so they have to be read
    // before the pending backlog. BLOCKED moved below PENDING 2026-08-05
    // (Andrew, botchat #833) — blocked items are parked on someone else and
    // hold nothing. OTHER (the unrecognised-status fallback) sits above the
    // terminal sections so a status this UI doesn't know about still lands in
    // the live half of the page.
    // If this order drifts from the Jinja template, morphdom re-orders
    // the sections on the first 5s tick and the page visibly jumps.
    // The pre-2026-05-20 version (q-2026-05-20-db66) omitted BLOCKED
    // entirely, so the first refresh tick after page load discarded the
    // server-rendered #section-blocked: "BLOCKED 1" → vanishes after ~5s.
    const html =
      `<main id="queue-root">` +
      renderRunningSection(state) +
      renderWedgedSection(state) +
      renderQuarantinedSection(state) +
      renderPendingSection(state) +
      renderBlockedSection(state) +
      renderOtherSection(state) +
      renderDoneSection(state) +
      renderAbandonedSection(state) +
      '</main>';
    const tpl = document.createElement('template');
    tpl.innerHTML = html;
    return tpl.content.firstElementChild;
  }

  function buildTopbarMetaDOM(state) {
    // Topbar count pills + dot + timestamp. The Info button (dropdown)
    // is OUTSIDE this element (it lives next to .meta as a sibling) so
    // we can rebuild .meta freely without disturbing the dropdown's
    // open state.
    //
    // Wait — re-read template: the .info-wrap IS inside .meta. We must
    // preserve it. Simplest: re-render the count/dot/ts as the first
    // children of a fresh .meta, then append a CLONE of the live
    // .info-wrap so morphdom sees a matching child (id=info-toggle / id=
    // info-dropdown are stable). Morphdom keys by id for the
    // info-dropdown so its hidden state is preserved naturally.
    const totals = state.totals || {};
    const startingCount = state.starting_count || 0;
    const orphanCount = state.orphan_count || 0;
    const fetchedAt = state.fetched_at || '';
    const cacheAge = state.cache_age_seconds;
    const errorTxt = state.error;

    let html = '';
    // STACKED COUNT PILLS (botchat #2983, reordered #3090): two half-height
    // nowrap rows — TOP = the agent-activity pill (right-aligned within the
    // stack via CSS), BOTTOM = the status pills — inside one .count-stack.
    // MUST mirror templates/index.html (rebuilt every tick).
    // The stack carries id="count-stack" so morphdom KEYS it (getNodeKey):
    // unkeyed, a page whose #topbar-meta still has the flat pills pairs this
    // leading <div> positionally with the only other <div> — .info-wrap,
    // which onBeforeElUpdated SKIPS — and the stack never appears.
    html += `<div class="count-stack" id="count-stack">`;
    // Agent activity bar (botchat #2967, stacked #2983, botchat-look #3066,
    // top-right #3090) — session totals from the agent-stats snapshot as the
    // TOP half-row (right-aligned within the stack by CSS):
    // ONE outlined pill `● N agents · C calls · K tok` (live dot; .active
    // info-blue when ≥1 agent, .idle muted, .stale dashed + "n/a" numerals —
    // never a frozen number). The server formats the numerals
    // (agents_text / pill_calls_text / pill_tok_text, plus pill_tok_pre — a
    // "main" qualifier: with no agent live the pill falls back to the last
    // window's calls and the MAIN loop's context, since the live sums are
    // structurally 0 then and 0/0/0 reads as a broken sensor). MUST mirror
    // templates/index.html: this subtree is rebuilt every tick. state.agent_stats
    // is null when the feature is off / snapshot absent (no row). The pill is
    // the popover's toggle (agent-bar.js, delegated): its `open` class +
    // aria-expanded mirror the LIVE popover so the rebuild never flaps it.
    const agentStatsPill = state.agent_stats;
    if (agentStatsPill) {
      const stale = !!agentStatsPill.stale;
      const nAgents = Number(agentStatsPill.agents) || 0;
      const stateCls = stale ? 'stale' : (nAgents > 0 ? 'active' : 'idle');
      const popEl = document.getElementById('agent-bar-pop');
      const popOpen = !!(popEl && !popEl.hidden);
      const title = attr((agentStatsPill.title || '') + ' — click for the per-agent breakdown');
      html += `<div class="count-row count-row-agents${stale ? ' stale' : ''}">`;
      html += `<button type="button" id="agent-bar" class="agent-bar ${stateCls}${popOpen ? ' open' : ''}" aria-haspopup="dialog" aria-expanded="${popOpen ? 'true' : 'false'}" aria-controls="agent-bar-pop" title="${title}">` +
        `<span class="agent-bar-dot" aria-hidden="true"></span>` +
        `<span class="agent-bar-num agent-bar-agents">${esc(agentStatsPill.agents_text ?? '?')}</span><span class="agent-bar-unit agent-bar-unit-long"> agents</span><span class="agent-bar-unit agent-bar-unit-short">a</span>` +
        `<span class="agent-bar-sep" aria-hidden="true">·</span>` +
        `<span class="agent-bar-num agent-bar-calls">${esc(agentStatsPill.pill_calls_text ?? agentStatsPill.calls_text ?? '?')}</span><span class="agent-bar-unit agent-bar-unit-long"> calls</span><span class="agent-bar-unit agent-bar-unit-short">c</span>` +
        `<span class="agent-bar-sep" aria-hidden="true">·</span>` +
        (agentStatsPill.pill_tok_pre ? `<span class="agent-bar-pre">${esc(agentStatsPill.pill_tok_pre)} </span>` : '') +
        `<span class="agent-bar-num agent-bar-tok">${esc(agentStatsPill.pill_tok_text ?? agentStatsPill.tok_text ?? '?')}</span><span class="agent-bar-unit agent-bar-unit-long"> tok</span><span class="agent-bar-unit agent-bar-unit-short">t</span>` +
        `</button>`;
      html += `</div>`; // .count-row-agents
    }
    html += `<div class="count-row count-row-status">`;
    html += `<span class="count count-running" title="running items">${esc(totals.running ?? 0)} running</span>`;
    if (startingCount) {
      html += `<span class="count count-starting" title="registered but agent not yet emitting events">${esc(startingCount)} starting</span>`;
    }
    // Scope-holding attention states + the unrecognised-status fallback.
    // These MUST be rendered here as well as in the Jinja template: this
    // subtree is rebuilt every tick, so a pill that exists only server-side is
    // discarded after ~5s. (The `blocked` pill was in exactly that state
    // before this change — server-rendered, then silently dropped.)
    if (totals.wedged) {
      html += `<span class="count count-wedged" title="in-flight items whose owning agent is stuck — still holding their scope">${esc(totals.wedged)} wedged</span>`;
    }
    if (totals.quarantined) {
      html += `<span class="count count-quarantined" title="abandoned without evidence the agent is gone — STILL HOLDING their scope, waiting on an operator decision">${esc(totals.quarantined)} quarantined</span>`;
    }
    if (totals.blocked) {
      html += `<span class="count count-blocked" title="items parked on an external blocker (human greenlight, third-party API, etc.) — NOT alert candidates">${esc(totals.blocked)} blocked</span>`;
    }
    if (totals.external) {
      html += `<span class="count count-waiting" title="parked on a person or vendor (reply, Apple, Debian, ...) - not our own stalled work">${esc(totals.external)} waiting on others</span>`;
    }
    if (totals.scheduled) {
      html += `<span class="count count-waiting" title="parked until a future date or recheck">${esc(totals.scheduled)} scheduled</span>`;
    }
    html += `<span class="count count-pending" title="pending items">${esc(totals.pending ?? 0)} pending</span>`;
    if (totals.other) {
      html += `<span class="count count-other" title="items whose status this UI does not recognise — rendered in the fallback section rather than hidden">${esc(totals.other)} unrecognised</span>`;
    }
    if (orphanCount) {
      html += `<span class="count count-orphan" title="running items with no live owner">${esc(orphanCount)} orphan</span>`;
    }
    html += `</div>`; // .count-row-status
    html += `</div>`; // .count-stack
    // Multitail toggle pill. Flips the whole window into the stacked-tails
    // mode (one live tail per running item that has a log); keyboard
    // equivalent is `m`. MUST be rendered here as well as in the Jinja
    // template for the same reason as the density pill and the source filter:
    // this subtree is rebuilt every tick, so a control that exists only
    // server-side is discarded ~5s after load. aria-pressed mirrors the LIVE
    // overlay state so the merge never flaps the button; the click handler is
    // delegated in multitail.js, which also re-syncs the button after a merge.
    {
      const mtEl = document.getElementById('multitail');
      const mtOpen = !!(mtEl && !mtEl.hidden);
      html +=
        `<span class="count multitail-control" title="Multitail — take over the window with one live tail per running task/workload that has a log. Keyboard: m.">` +
        `<button type="button" id="multitail-toggle" class="multitail-btn" ` +
          `aria-pressed="${mtOpen ? 'true' : 'false'}" aria-controls="multitail" ` +
          `title="Toggle multitail mode (m)">multitail</button>` +
        `</span>`;
    }
    // Density toggle pill (botchat #1944). MUST be rendered here too (not just
    // in the Jinja template): mergeTopbarMeta rebuilds #topbar-meta every tick,
    // so omitting it would let morphdom discard the server-rendered control on
    // the first tick — same class of bug as the source filter. Its aria-pressed
    // / data-density / label reflect the CURRENT html.density-compact state so
    // the merge doesn't flap the button's visual state; info.js re-syncs it
    // after each merge anyway (applyDensityButton). Click is a delegated
    // handler in info.js, so it survives the rebuild.
    {
      const compact =
        document.documentElement.classList.contains('density-compact');
      html +=
        `<span class="count density-control" title="Toggle a vertically-dense view — condenses each queue row so q-site lines up row-by-row with the pr-watch minisite in a side-by-side split. Persisted in your browser.">` +
        `<span class="density-label">density</span>` +
        `<button type="button" id="density-toggle" class="density-btn" ` +
          `aria-pressed="${compact ? 'true' : 'false'}" ` +
          `data-density="${compact ? 'compact' : 'comfortable'}">` +
          `${compact ? 'compact' : 'comfortable'}</button>` +
        `</span>`;
    }
    // Source filter dropdown. MUST be rendered here too (not just in the
    // Jinja template): mergeTopbarMeta rebuilds #topbar-meta every tick,
    // so omitting it would let morphdom discard the server-rendered
    // <select> on the first tick — the same class of bug as the dropped
    // BLOCKED section (q-2026-05-20-db66). The selected value is
    // preserved across the merge by onBeforeElUpdated. Options are
    // rebuilt from state.sources (the global distinct created_by set).
    html += buildSourceFilterHTML(state.sources || []);
    // Liveness badge: a small outlined `live` / `error` pill (botchat's
    // connection-chip look, #3066). MUST mirror templates/index.html.
    html += `<span class="dot ${errorTxt ? 'dot-err' : 'dot-ok'}" title="${errorTxt ? 'queue fetch error — showing the last-good snapshot' : 'live — refreshes every 5s'}">${errorTxt ? 'error' : 'live'}</span>`;
    // NOTE: the last-fetch clock (.ts) used to live inline here. It now
    // lives inside the info-dropdown ("last fetch" row) so the topbar row
    // is shorter and less likely to wrap on narrow viewports. Because
    // .info-wrap is skipped by morphdom (see shouldSkipElement), the clock
    // is updated directly in tick() like .cache-age — not via this rebuild.
    const tsAttrs = fetchedAt
      ? ` data-local-time-iso="${attr(fetchedAt)}" data-local-time-fmt="time" data-local-time-tooltip`
      : '';
    const tsText = fetchedAt
      ? `${esc(fetchedAt.substring(11, 19))}Z`
      : '—';

    // Re-attach the existing info-wrap (so Info dropdown state survives).
    // We append a string sentinel that morphdom's DOM diff will replace
    // with the live element via the onBeforeElUpdated hook. Simpler:
    // include the wrap markup with the SAME ids; morphdom matches by id
    // and preserves the hidden attr from the destination element.
    // BUT: open/closed state is driven by `hidden` attr only; if we
    // emit `hidden` here then morphdom will set `hidden` on the live
    // dropdown (closing it). We instead leave info-dropdown OFF
    // entirely from the merge by extracting it from the target before
    // merging — see onBeforeElUpdated below.
    html += `<div class="info-wrap">` +
      `<button type="button" id="info-toggle" class="info-btn" aria-haspopup="true" aria-expanded="false" aria-controls="info-dropdown" title="session info">ⓘ</button>` +
      `<div id="info-dropdown" class="info-dropdown" role="menu" aria-labelledby="info-toggle" hidden>` +
      `<div class="info-row"><span class="info-label">last fetch</span><span class="info-value ts" title="last fetch"${tsAttrs}>${tsText}</span></div>` +
      `<div class="info-row"><span class="info-label">user</span><span class="info-value">—</span></div>` +
      `<div class="info-row"><span class="info-label">cache</span><span class="info-value"><span class="cache-age">${esc(cacheAge !== undefined && cacheAge !== null ? cacheAge : '?')}</span>s</span></div>` +
      `<div class="info-row"><span class="info-label">api</span><span class="info-value"><a href="/api/queue">/api/queue</a></span></div>` +
      `</div></div>`;

    const wrapper = document.createElement('div');
    wrapper.className = 'meta';
    wrapper.id = 'topbar-meta';
    wrapper.innerHTML = html;
    return wrapper;
  }

  // ---------------------------------------------------------------------
  // Morphdom merge — single entry point per-tree.
  //
  // Skip rules (onBeforeElUpdated):
  //   - `data-no-morph` attribute — entire subtree skipped.
  //   - `.dragging` class — drag in progress, leave it alone.
  //   - `.drop-target` class — drop highlight active, ditto.
  //   - `#log-modal`, `#action-modal` — defensive (also tagged data-no-morph).
  //   - `#info-dropdown` — preserve open/hidden state across ticks.
  //   - <details> open: preserve from-element's open state.
  //   - <input>/<textarea>/<select>: preserve user input value + focus
  //     across the merge (morphdom doesn't update form values by default
  //     for elements with a typed value, but be explicit).
  // ---------------------------------------------------------------------
  function shouldSkipElement(fromEl) {
    if (!(fromEl instanceof Element)) return false;
    if (fromEl.hasAttribute && fromEl.hasAttribute('data-no-morph')) return true;
    if (fromEl.id === 'log-modal' || fromEl.id === 'action-modal') return true;
    // Skip the entire info-wrap subtree — its contents (user email,
    // cache_age value) update via separate paths and we don't want to
    // toggle the dropdown's hidden state during a refresh tick.
    if (fromEl.classList && fromEl.classList.contains('info-wrap')) return true;
    if (fromEl.id === 'info-toggle' || fromEl.id === 'info-dropdown') return true;
    if (fromEl.classList && (fromEl.classList.contains('dragging') || fromEl.classList.contains('drop-target'))) return true;
    return false;
  }

  function onBeforeElUpdated(fromEl, toEl) {
    if (shouldSkipElement(fromEl)) return false;

    // Preserve <details> expansion across the tick.
    //
    // Subagent trees (.subagent-tree, keyed by data-tree-key) have their own
    // persistence: the canonical open/closed state lives in localStorage and
    // defaults to OPEN. Apply that to the freshly-built node so a user's
    // COLLAPSE survives — the generic "preserve if live open" rule below
    // can't express a collapse because both server + renderer emit `open` by
    // default (the new node is always open, so the tree would re-expand on
    // every tick). applySubtreeStateToEl reads localStorage and sets/clears
    // `open` accordingly (default open when unset).
    // Status sections (.queue-section) are <details> too, and they need the
    // same explicit treatment for the same reason: the renderer always emits
    // the STATIC default (running/pending open, the rest closed), so the
    // generic "preserve if live open" rule below could not express a
    // user-COLLAPSED running section — it would spring open every 5s.
    // applySectionStateToEl resolves localStorage first, then falls back to
    // the live element's state. Must be checked BEFORE the generic branch.
    if (fromEl.classList && fromEl.classList.contains('queue-section')) {
      applySectionStateToEl(toEl, fromEl);
    } else if (fromEl.classList && fromEl.classList.contains('subagent-tree')) {
      applySubtreeStateToEl(toEl);
    } else if (fromEl.tagName === 'DETAILS' && fromEl.open) {
      // Generic disclosures (Prompt blocks, etc.): if the live element is
      // open, mirror it onto the new element BEFORE morphdom diffs them.
      // Otherwise the server's `closed` state would slam the user-opened
      // panel shut on every tick.
      toEl.setAttribute('open', '');
    }

    // Preserve focused input/textarea state — value + focus.
    if ((fromEl.tagName === 'INPUT' || fromEl.tagName === 'TEXTAREA') &&
        document.activeElement === fromEl) {
      toEl.value = fromEl.value;
    }

    // Preserve the source-filter selection across the tick. The dropdown
    // is rebuilt every refresh (options can change as new producers
    // enqueue items), but the user's chosen value must persist. Copy the
    // live value onto the freshly-built <select> BEFORE morphdom diffs
    // them; if the previously-selected source is no longer an option,
    // the assignment is a no-op and the select falls back to "all".
    if (fromEl.tagName === 'SELECT' && fromEl.id === SOURCE_FILTER_ID) {
      toEl.value = fromEl.value;
    }

    // Preserve LocalTime hydration:
    //   - LocalTime.hydrate() replaces textContent with a localized
    //     time string and stamps `data-local-time-rendered=<iso>` to
    //     stay idempotent on subsequent calls.
    //   - Morphdom would by default REMOVE the `data-local-time-rendered`
    //     attr (missing from our renderer) AND replace the localized
    //     textContent with the server's UTC string, causing flicker.
    //   - When the iso hasn't changed, copy the rendered marker AND
    //     keep the live textContent.
    //
    // CRITICAL (botchat #2039): the queue-item age lines are `title-only`
    // nodes — LocalTime only sets their `title` tooltip, NEVER their
    // textContent. Their VISIBLE content is app markup: the label plus a
    // nested live-ticking `<span class="rel-age" data-rel-epoch>` (#1913).
    // Copying `fromEl.textContent` onto `toEl` for those nodes FLATTENS the
    // nested rel-age span into a plain text node — so after the first 5s
    // merge the ticker can no longer find `.rel-age[data-rel-epoch]` and the
    // timestamp FREEZES (already-present cards froze; only freshly-inserted
    // cards, which skip onBeforeElUpdated, kept ticking — the "some tick, some
    // don't" symptom). So the textContent copy is gated to NON-title-only
    // nodes (the info-dropdown last-fetch clock, where hydrate DOES own the
    // textContent). Title-only nodes preserve only the tooltip, leaving the
    // nested rel-age span intact for the ticker.
    if (fromEl.hasAttribute && fromEl.hasAttribute('data-local-time-iso')) {
      const fromIso = fromEl.getAttribute('data-local-time-iso');
      const toIso = toEl.getAttribute('data-local-time-iso');
      const fromRendered = fromEl.getAttribute('data-local-time-rendered');
      if (fromRendered && fromRendered === fromIso && fromIso === toIso) {
        // Already-hydrated node, iso unchanged — preserve.
        toEl.setAttribute('data-local-time-rendered', fromRendered);
        if (!fromEl.hasAttribute('data-local-time-title-only')) {
          // Non-title-only: LocalTime owns the textContent — preserve it.
          toEl.textContent = fromEl.textContent;
        }
        if (fromEl.title) toEl.title = fromEl.title;
      }
    }

    // Skip identical nodes (cheap fast-path; morphdom does this
    // internally too but skipping the descent saves a few cycles on
    // large prompt blobs).
    if (fromEl.isEqualNode && fromEl.isEqualNode(toEl)) return false;
    return true;
  }

  function onBeforeNodeDiscarded(node) {
    // Don't discard the action / log modals if morphdom encounters them
    // (it shouldn't, since they're outside #queue-root, but defensive).
    if (node && node.id === 'log-modal') return false;
    if (node && node.id === 'action-modal') return false;
    if (node && node.id === 'info-dropdown') return false;
    return true;
  }

  // Morphdom keys nodes by `el.id` by default. Our queue items use
  // `data-queue-id` (one card → one queue item) — without a custom key
  // resolver morphdom would match articles by sibling position, which
  // means moving an item between sections would discard + recreate the
  // node (losing focus, in-flight state, the .dragging escape hatch).
  // Returning data-queue-id makes morphdom track the card as a stable
  // entity across reorders.
  function getNodeKey(node) {
    if (node.nodeType !== 1) return undefined;
    if (node.id) return node.id;
    if (node.getAttribute) {
      const qid = node.getAttribute('data-queue-id');
      if (qid) return 'qid:' + qid;
    }
    return undefined;
  }

  function mergeQueueRoot(state) {
    const newRoot = buildQueueDOM(state);
    if (!window.morphdom) return false;
    window.morphdom(queueRoot, newRoot, {
      onBeforeElUpdated: onBeforeElUpdated,
      onBeforeNodeDiscarded: onBeforeNodeDiscarded,
      getNodeKey: getNodeKey,
      childrenOnly: false,
    });
    return true;
  }

  function mergeTopbarMeta(state) {
    if (!topbarMeta) return false;
    const newMeta = buildTopbarMetaDOM(state);
    if (!window.morphdom) return false;
    window.morphdom(topbarMeta, newMeta, {
      onBeforeElUpdated: onBeforeElUpdated,
      onBeforeNodeDiscarded: onBeforeNodeDiscarded,
      getNodeKey: getNodeKey,
      childrenOnly: false,
    });
    // Hand the agent-bar popover (agent-bar.js) the fresh header payload so
    // an OPEN breakdown repaints live with the tick, and a payload that went
    // away (feature off / snapshot gone) closes it. The popover lives OUTSIDE
    // #topbar-meta, so the morph above never touches it — this hook is the
    // only way it learns about new data.
    if (window.__qsiteAgentBar && typeof window.__qsiteAgentBar.update === 'function') {
      window.__qsiteAgentBar.update(state.agent_stats || null);
    }
    return true;
  }

  // ---------------------------------------------------------------------
  // STALE-BUILD BANNER (botchat #4947)
  //
  // This page never reloads on its own — it polls /api/queue and morphs the
  // result in — so an open tab keeps running whatever JS it loaded, for as long
  // as it stays open. A deploy is invisible to it. The server stamps the build
  // that rendered the page on <body data-asset-version> and ships the live
  // build in each payload's `asset_version`; a difference means THIS PAGE is
  // out of date, and the only honest thing to do is say so.
  //
  // We do not reload automatically. A tab that reloaded itself would discard
  // open multitail panes, scroll position, dismissed panes and any confirm
  // dialog mid-flight; the viewer picks the moment.
  //
  // Both values must be non-empty to count as a mismatch: an older server that
  // ships no version at all, or a page rendered before the stamp existed, must
  // not make every tab shout about a difference it cannot actually establish.
  // ---------------------------------------------------------------------
  function pageAssetVersion() {
    const body = document.body;
    return (body && body.getAttribute('data-asset-version')) || '';
  }

  function applyBuildVersion(state) {
    const banner = document.getElementById('stale-build');
    if (!banner) return;
    const mine = pageAssetVersion();
    const served = (state && typeof state.asset_version === 'string')
      ? state.asset_version
      : '';
    banner.hidden = !(mine && served && mine !== served);
  }

  // The banner is server-rendered once and never morphed, so a direct listener
  // is safe here (unlike the topbar pills, which are rebuilt every tick).
  (function bindStaleBuildReload() {
    const btn = document.getElementById('stale-build-reload');
    if (!btn) return;
    btn.addEventListener('click', (ev) => {
      ev.preventDefault();
      try { window.location.reload(); } catch (_) { /* nothing else to try */ }
    });
  })();

  // ---------------------------------------------------------------------
  // Tick — fetch + merge. After a successful merge re-hydrate local-time
  // so any new timestamp elements are converted to the viewer's tz.
  // ---------------------------------------------------------------------
  // Polling discipline (a tab left open must never hammer the server):
  //   - at most ONE request in flight; the next poll is scheduled only after
  //     the previous one settles (setTimeout chain, not setInterval);
  //   - nothing is scheduled while the tab is hidden; becoming visible polls
  //     immediately;
  //   - conditional requests: the last ETag rides If-None-Match and a 304
  //     skips the merge entirely;
  //   - errors back off exponentially (REFRESH_MS * 2^n, capped), reset on
  //     the next success.
  const MAX_BACKOFF_MS = 60000;
  let pollTimer = null;
  let inFlight = false;
  let failures = 0;
  let lastEtag = null;

  function nextDelay() {
    if (failures <= 0) return REFRESH_MS;
    return Math.min(MAX_BACKOFF_MS, REFRESH_MS * Math.pow(2, failures));
  }

  function schedulePoll() {
    if (pollTimer !== null) { clearTimeout(pollTimer); pollTimer = null; }
    if (document.hidden) return;  // resumed by the visibilitychange handler
    pollTimer = setTimeout(poll, nextDelay());
  }

  async function poll() {
    pollTimer = null;
    if (inFlight) return;  // never overlap requests
    inFlight = true;
    try {
      await tick();
    } finally {
      inFlight = false;
      schedulePoll();
    }
  }

  async function tick() {
    try {
      const headers = {};
      if (lastEtag) headers['If-None-Match'] = lastEtag;
      // 'manual' so an expired sign-in is visible at all -- see auth.js.
      const r = await fetch('/api/queue', { cache: 'no-store', redirect: 'manual', headers });
      if (window.__qsiteAuth && window.__qsiteAuth.check(r)) { failures += 1; return; }
      if (r.status === 304) { failures = 0; return; }
      if (!r.ok) { failures += 1; return; }
      const j = await r.json();
      failures = 0;
      lastEtag = r.headers.get('ETag') || null;

      mergeQueueRoot(j);
      mergeTopbarMeta(j);

      // Is the build this page is running still the one the server serves?
      applyBuildVersion(j);

      // Re-apply the active source filter to the freshly-merged cards.
      // New/changed cards default to visible; this hides any that don't
      // match the current selection.
      applySourceFilter();

      // Re-apply persisted subagent-tree collapse state (default expanded).
      // onBeforeElUpdated already handles UPDATED nodes; this also covers any
      // newly-ADDED card whose tree morphdom inserted this tick.
      applySubtreeState();

      // Re-apply STORED status-section fold state. onBeforeElUpdated already
      // reconciled sections that existed before this tick; this covers a
      // section morphdom just INSERTED (e.g. #section-blocked materializing
      // when the first blocked item appears) — it would otherwise show the
      // renderer default instead of the operator's saved choice. Sections
      // with no stored pref are left untouched.
      applySectionState();

      // Update the cache-age value inside the (skipped) info-dropdown so
      // it stays live without re-rendering the whole subtree.
      const cacheAgeEl = document.querySelector('.cache-age');
      if (cacheAgeEl) {
        cacheAgeEl.textContent =
          (j.cache_age_seconds !== undefined && j.cache_age_seconds !== null)
            ? j.cache_age_seconds
            : '?';
      }

      // Update the last-fetch clock (.ts). It lives inside the
      // morphdom-SKIPPED .info-wrap subtree now (moved out of the inline
      // topbar row so that row doesn't wrap on narrow viewports), so the
      // mergeTopbarMeta rebuild never touches it. Refresh its ISO attr
      // directly; LocalTime.hydrate() below re-renders the displayed time.
      const tsEl = document.querySelector('.info-dropdown .ts');
      if (tsEl) {
        const fetchedAt = j.fetched_at || '';
        if (fetchedAt) {
          tsEl.setAttribute('data-local-time-iso', fetchedAt);
          tsEl.setAttribute('data-local-time-fmt', 'time');
          // Fallback text (overwritten by hydrate on next line).
          tsEl.textContent = `${fetchedAt.substring(11, 19)}Z`;
        } else {
          tsEl.removeAttribute('data-local-time-iso');
          tsEl.textContent = '—';
        }
      }

      if (window.LocalTime && typeof window.LocalTime.hydrate === 'function') {
        try { window.LocalTime.hydrate(); } catch (_) { /* defensive */ }
      }
      // Re-render live-ticking relative-age tokens on freshly-merged cards
      // immediately (rather than waiting up to 1s for the standalone
      // interval), so a card that just changed anchor shows the right age.
      if (window.RelAge && typeof window.RelAge.tick === 'function') {
        try { window.RelAge.tick(); } catch (_) { /* defensive */ }
      }
    } catch (_) {
      // Network blip — back off, then try again.
      failures += 1;
    }
  }

  // Apply persisted subagent-tree collapse state to the server's first
  // paint (which always emits `open`). A previously-collapsed card is
  // restored to collapsed; everything else stays expanded (the default).
  applySubtreeState();

  // Same for the status sections: the server paints the STATIC defaults
  // (running/pending open, blocked/done/abandoned collapsed); re-apply any
  // fold the operator persisted on a previous visit.
  applySectionState();

  // Don't fire the first tick immediately on load — the server-rendered
  // first paint is already correct. Schedule the recurring tick.
  schedulePoll();
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (pollTimer !== null) { clearTimeout(pollTimer); pollTimer = null; }
    } else if (!inFlight) {
      if (pollTimer !== null) { clearTimeout(pollTimer); pollTimer = null; }
      poll();
    }
  });

  // Expose internals for the test harness (test.html in the repo). The
  // production page never reads these but they exist so a smoke test can
  // exercise buildQueueDOM + the merge with synthetic JSON snapshots.
  window.__queueRefresh = {
    relAge,
    applyBuildVersion,
    pageAssetVersion,
    buildQueueDOM,
    buildTopbarMetaDOM,
    buildSourceFilterHTML,
    applySourceFilter,
    getSourceFilterValue,
    mergeQueueRoot,
    mergeTopbarMeta,
    onBeforeElUpdated,
    applySubtreeState,
    applySubtreeStateToEl,
    applySectionState,
    applySectionStateToEl,
    sectionDefaultOpen,
    poll,
    schedulePoll,
    pollState: () => ({ inFlight, failures, lastEtag, scheduled: pollTimer !== null }),
  };
})();
