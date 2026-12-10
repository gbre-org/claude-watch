"""queue-minisite — session-task work-queue viewer + stop button.

Auth is expected to be handled UPSTREAM (e.g. oauth2-proxy / nginx
``auth_request``). This container trusts ``X-Auth-Request-Email`` for
display purposes only — the upstream proxy is responsible for enforcing
any access control before requests reach us. The ``location /`` block in
the reverse proxy covers EVERY route below it, including
``/api/queue/stop`` — there is no per-route auth in this app.

Read path: ``GET /api/queue`` (and ``GET /``) read ``queue.json`` from a
host bind mount (``$QUEUE_JSON``, default ``/queue/queue.json``).

Write paths (both shell out to a vendored copy of
``session-task queue abandon <id>``):
  - ``POST /api/queue/stop``    — Stop button on RUNNING items
    (added 2026-05-01)
  - ``POST /api/queue/abandon`` — Abandon button on PENDING items
    (added 2026-05-01)

Both endpoints differ only in which current statuses they accept; the
underlying queue.json mutation, group-head recompute, completed-tasks
log, and ``queue-abandoned`` claude-event emit are byte-identical to
the host-side CLI's behavior. The vendored binary mutates the SAME
queue.json (now mounted rw under ``$HOME/.config/session/``) and emits
a ``queue-abandoned`` claude-event, exactly as the host-side CLI would.
The abandoned status flips ``group_head=False`` and (for running items)
triggers the obligation-gate path: the running agent's next non-exempt
tool call sees its queue id is no longer ``running`` and is denied —
that's the "kill" mechanism. We do NOT call ``claude-watch agent kill``
because (a) the Rust binary is glibc and the container is alpine, and
(b) ``agent kill`` only works while a child process is actually
running, which is racy and unreliable. Abandon-only is the documented
mechanism. For pending items there's no agent yet — abandoning simply
removes the item before any work begins.

Owner-liveness logic mirrors the work-queue-exporter at
``monitoring/work-queue-exporter/work_queue_exporter.py`` — keep them in
sync if the queue.json schema evolves. Source of truth (post-2026-05-01-v3):
``claude-watch active-agents`` JSON state file (``AGENT_STATE_JSON``).
For each running queue item we look up the agent record by ``queue_id``
parsed from the agent's first user message and use its ``alive`` flag.

Cached for ``CACHE_TTL_SECONDS`` (default 5s) so the front-end's 5s
auto-refresh doesn't re-stat the queue file every tick.
"""

from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

# Shared loader / dedup logic — see claude_agents.py alongside this file.
from claude_agents import agent_records_by_queue_id as _agent_records_by_qid
from claude_agents import agents_by_queue_id as _agents_by_qid
from claude_agents import load_agent_state as _load_state
from claude_agents import load_agent_queue_bindings as _agents_bindings_by_qid

QUEUE_PATH = os.environ.get("QUEUE_JSON", "/queue/queue.json")
# Persistent completed-tasks archive (append-only history log). session-task
# appends one JSON line per queue done/abandon here (see `log_completed` in
# tools/session-task/session-task). The DONE view UNIONs this archive with the
# done items still resident in queue.json, so the view (a) survives a
# queue.json reset — which wipes the live done tail, the root cause of the
# empty "DONE 0/0" section — and (b) reflects the FULL completion history, not
# just whatever items happen to still be in queue.json. Default: sibling of
# QUEUE_PATH (both live under ~/.config/session, already bind-mounted rw), so
# no new mount is required; override via COMPLETED_TASKS_JSONL.
COMPLETED_TASKS_PATH = os.environ.get(
    "COMPLETED_TASKS_JSONL",
    os.path.join(os.path.dirname(QUEUE_PATH), "completed-tasks.jsonl"),
)
AGENT_STATE_PATH = os.environ.get(
    "AGENT_STATE_JSON", "/agents-state/active-agents.json"
)
# Root of `~/.claude/projects/` (mounted read-only so we can tail the
# active subagent JSONL transcripts for the live-log view). Each session
# directory contains a `subagents/` subdir with `agent-<id>.jsonl` files.
AGENTS_JSONL_ROOT = os.environ.get(
    "AGENTS_JSONL_ROOT", "/agents-jsonl"
)
# Authoritative agent_id -> queue_id bindings, written by the
# ``post-tool-agent-arm-hook`` PostToolUse hook every time the main loop
# (or a subagent) successfully fires an Agent tool call. Shape on disk::
#
#     {"bindings": {"<agent_id>": {"queue_id": "q-XXXX",
#                                  "registered_at": <int>, ...}, ...}}
#
# This is the SOURCE OF TRUTH for "which queue item dispatched which
# agent" — strictly better than re-parsing the ``Queue item: q-XXXX``
# marker out of each subagent's transcript (which the prior tree did and
# which mis-attributed an item's own owner + retry siblings UNDER the
# item, producing a bogus one-level self-nesting). The host already
# bind-mounts ``~/.config/claude`` into the container (the obligations
# write path), so this file is reachable at the default path below with
# no new mount required; we still surface an explicit env override for
# clarity + tests. Fail-soft: a missing / corrupt file yields ``{}`` and
# the tree falls back to the transcript-marker attribution.
AGENT_QUEUE_BINDINGS_PATH = os.environ.get(
    "AGENT_QUEUE_BINDINGS_JSON",
    "/queue-home/.config/claude/agent-queue-bindings.json",
)
# Live per-agent activity counters (tool calls + tokens) for RUNNING queue
# items + session totals in the header (botchat #2967). Source: an atomic JSON
# snapshot a host-side cron rewrites every minute (producer: this repo's
# ``tools/cw-agent-stats/cw-agent-stats``, library ``agentstats.py`` beside
# it — the whole feature left botchat 2026-08-22), shape::
#
#     {"version": 2, "generated_at": <epoch>, "live_window_seconds": 900,
#      "main": {"session_id", "context_tokens", "last_write_at", "age_seconds"},
#      "agents": [{"agent_id", "queue_id", "tool_calls", "context_tokens",
#                  "output_tokens", "last_tool", "started_at",
#                  "last_write_at", "age_seconds", "finished", ...}],
#      "totals": {"agents", "tool_calls", "context_tokens", "output_tokens"}}
#
# We JOIN ``agents[].queue_id`` onto the running rows; we never re-fold
# transcripts ourselves. Empty env var = feature OFF (no read at all). A
# missing / unreadable / unparseable file = feature HIDDEN (no pill, no
# cell). A snapshot older than AGENT_STATS_STALE_SECONDS (by ``generated_at``
# OR file mtime, whichever is older) is STALE: the header pill reads "n/a"
# and every per-row cell is BLANK — a frozen number is worse than no number.
#
# The producer replaces the file atomically (tmp + rename), so a deployment
# must bind-mount its DIRECTORY (or mirror the host path), not the single
# file: a single-file bind mount pins the original inode and goes stale on
# the first rewrite — the same trap documented for SESSION_TASK_BIN.
#
# DEFAULT PATH = a SIBLING of ``AGENT_STATE_PATH`` (active-agents.json). The
# producer's own default is ``<claude-watch state dir>/agent-stats.json``
# (``$CLAUDE_WATCH_STATE_DIR``, else ``/var/lib/claude-watch`` — the same dir
# the daemon writes ``active-agents.json`` into), and that dir is what the
# compose stack already bind-mounts here as ``/agents-state`` (CW_STATE_PATH).
# Deriving the default from AGENT_STATE_JSON keeps producer and consumer in
# agreement with ZERO extra config wherever the state dir is shared: in the
# container it resolves to ``/agents-state/agent-stats.json``; run bare on the
# host it resolves to ``/var/lib/claude-watch/agent-stats.json`` if
# AGENT_STATE_JSON points there. Set the env var to override (e.g. a
# named-volume state dir the host cron cannot write into: mount the
# producer's output dir separately and point this at it).
AGENT_STATS_PATH = os.environ.get(
    "QUEUE_MINISITE_AGENT_STATS_FILE",
    os.path.join(os.path.dirname(AGENT_STATE_PATH), "agent-stats.json"),
)
AGENT_STATS_STALE_SECONDS = float(
    os.environ.get("QUEUE_MINISITE_AGENT_STATS_STALE_SECONDS", "60")
)
# Persistent archive directory for spawning-subagent transcripts. The
# vendored session-task `_archive_agent_transcript` copies the active
# JSONL into this directory at queue-done / queue-abandon time and
# stamps `log_archive_path` (the relative filename) on the queue item.
# We read those archives back via `GET /api/queue/<id>/archive` to
# render the same live-log modal in archive mode for historical
# entries. Default mirrors the host path inside the container's HOME.
QUEUE_LOG_ARCHIVE_DIR = os.environ.get(
    "QUEUE_LOG_ARCHIVE_DIR", "/queue-home/.config/session/queue-logs"
)
# Passive CI rows (`session-task queue ci ...`, rows with `kind: "ci"`) have
# no log file of their own. Their live log comes from an OPERATOR-SUPPLIED
# command that prints the job's log to stdout, polled incrementally. The
# template is split with shlex and each token is `str.format`-ed with the
# row's fields -- {provider} {repo} {run} {job} {log_ref} {sha} {branch}
# {qid} -- then executed WITHOUT a shell. Example:
#   QUEUE_MINISITE_CI_LOG_CMD="ci-log --provider {provider} --repo {repo} --run {run} --job {job}"
# Empty/unset = CI rows get no multitail pane (an empty pane is worse than
# none) and the stream endpoint reports `no-log-source`.
CI_LOG_CMD = os.environ.get("QUEUE_MINISITE_CI_LOG_CMD", "").strip()
# Seconds between polls of the log command while the row is open.
CI_LOG_POLL_SECONDS = float(os.environ.get("QUEUE_MINISITE_CI_LOG_POLL_SECONDS", "5"))
# Hard timeout (seconds) for ONE invocation of the log command.
CI_LOG_CMD_TIMEOUT = float(os.environ.get("QUEUE_MINISITE_CI_LOG_CMD_TIMEOUT", "30"))
# Largest log kept per poll (bytes); the TAIL is kept when a log is longer.
CI_LOG_MAX_BYTES = int(os.environ.get("QUEUE_MINISITE_CI_LOG_MAX_BYTES", str(4 * 1024 * 1024)))
# Exit code the log command uses for "PENDING": the run is not finished and the
# provider has not published a log yet (e.g. GitHub only serves a job's log once
# that job completes). It is NOT a failure: stdout carries progress / a status
# line, which is streamed as ordinary data, so the pane never settles on
# "launch failed / no log" for a healthy in-progress run.
CI_LOG_PENDING_RC = 5
# ci-log prints finished jobs' logs (append-only), then this line, then a
# volatile block (running jobs' steps). Only the volatile block may change
# non-monotonically, so it is streamed as a `ci-status` frame, not as lines.
CI_LOG_STATUS_MARKER = "===== in progress ====="

# Workload output directory (tail target for workload-bound queue items).
# `workload run <label> -- <cmd>` writes:
#   /tmp/claude-workloads/<label>.output  (line-oriented stdout/stderr)
#   /tmp/claude-workloads/<label>.exit    (created on workload exit)
# The host path is /tmp/claude-workloads; we bind-mount that dir read-only
# at /workloads inside the container. Override via WORKLOAD_LOG_DIR.
WORKLOAD_LOG_DIR = os.environ.get("WORKLOAD_LOG_DIR", "/workloads")
# Hostjob output directory (tail target for hostjob-bound queue items).
# The `hostjob` runner (`examples/compose/bin/hostjob`) writes a per-label DIRECTORY:
#   ~/.cache/hostjob/<label>/log        (line-oriented stdout/stderr)
#   ~/.cache/hostjob/<label>/heartbeat  (progress heartbeat, optional)
# NOTE the layout differs from workload's flat `<label>.output`: hostjob
# nests the log file inside a per-label dir, so the tail path is
# `<HOSTJOB_LOG_DIR>/<label>/log`. The default is the hostjob runner's
# own STATE_ROOT, `~/.cache/hostjob` (expanded at import time), so the
# per-label log resolves to `~/.cache/hostjob/<label>/log`. This dir must
# be readable by the minisite process; if the minisite runs in a
# container, bind-mount the host's `~/.cache/hostjob` into it (there is no
# `/hostjobs` mount). Override the location via HOSTJOB_LOG_DIR.
HOSTJOB_LOG_DIR = os.environ.get(
    "HOSTJOB_LOG_DIR",
    os.path.join(os.path.expanduser("~"), ".cache", "hostjob"),
)
# Logs PUSHED from a remote runner (a hostjob on another machine streams its
# output to this host via `session-task queue hostjob-log-sink`) land in
# `<HOSTJOB_PUSHED_LOG_DIR>/<label>/log`, under the already-mounted session
# state dir, because the runner's own cache dir does not exist here.
HOSTJOB_PUSHED_LOG_DIR = os.environ.get(
    "HOSTJOB_PUSHED_LOG_DIR",
    os.path.join(os.path.dirname(QUEUE_LOG_ARCHIVE_DIR.rstrip("/")), "hostjob-logs"),
)


def _hostjob_log_path(label: str) -> Path:
    """Local runner log if present, else the pushed-from-remote copy."""
    local = Path(HOSTJOB_LOG_DIR) / label / "log"
    if local.exists():
        return local
    pushed = Path(HOSTJOB_PUSHED_LOG_DIR) / label / "log"
    return pushed if pushed.exists() else local


# Live-tail broker base URL. The hostjob reaper tees each worker output line
# to a tiny host-side localhost line broker (`hostjob broker`, examples/compose/bin/hostjob)
# that the minisite subscribes to over `host.docker.internal`. This is the
# fix for the Docker Desktop VirtioFS coherence gap: a macOS-host writer
# holding the log fd open freezes the guest reader's cached inode size, so a
# bind-mount tail goes deaf until the writer exits. The broker carries the
# LIVE delta over a fully host<->guest-coherent kernel socket; the
# bind-mounted file stays the durable backfill source AND the fallback when
# the broker is unavailable (graceful degradation to the pre-broker
# file-poll behavior). Default targets the Docker-Desktop gateway host on the
# broker's conventional loopback port 8799.
HOSTJOB_BROKER_URL = os.environ.get(
    "HOSTJOB_BROKER_URL", "http://host.docker.internal:8799"
)
# Grace (seconds) the host-side broker waits between SIGTERM and SIGKILL when
# the Stop button kills a hostjob worker (see ``_hostjob_broker_stop``). Kept
# small so the stop POST returns well within the front-end's patience; the
# broker still hard-kills after this if the worker ignores SIGTERM.
HOSTJOB_STOP_GRACE_SECONDS = int(os.environ.get("HOSTJOB_STOP_GRACE_SECONDS", "5"))
# Label format: same as queue-id-ish — letters, digits, dots, dashes,
# underscores. Path-traversal guard for the tail endpoint. Shared by both
# the workload and hostjob label extractors / tail endpoints.
_WORKLOAD_LABEL_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
CACHE_TTL_SECONDS = float(os.environ.get("CACHE_TTL_SECONDS", "5"))
# How long a rendered /api/queue body is reused across requests (any client).
API_PAYLOAD_TTL_SECONDS = float(os.environ.get("API_PAYLOAD_TTL_SECONDS", "5"))
# Cap on the recent done / abandoned tails — full list is hundreds of items.
RECENT_DONE_LIMIT = int(os.environ.get("RECENT_DONE_LIMIT", "30"))
RECENT_ABANDONED_LIMIT = int(os.environ.get("RECENT_ABANDONED_LIMIT", "20"))

# "Starting" window — a queue item is RUNNING per session-task once
# `queue register` lands, but the harness may not have spawned the
# Agent tool yet, OR the agent may have spawned but not yet written
# its first JSONL event that claude-watch's active-agents poller can
# see. During this window we render a dedicated STARTING pill so the
# zero-content state is visually distinct from a steady-state RUNNING
# item. Heuristic: status==running AND no agent record in
# active-agents.json AND registered_at is within this many seconds.
# Beyond the window the item is treated as a regular running item with
# `owner unknown` (i.e. the existing orphan-ish path) — that's the
# bug-detection signal we don't want to swallow.
STARTING_WINDOW_SECONDS = float(os.environ.get("STARTING_WINDOW_SECONDS", "60"))

# ---------------------------------------------------------------------------
# Status -> section registry (the "no status may go invisible" rule)
# ---------------------------------------------------------------------------
#
# The render pass used to bucket items with a hardcoded if/elif chain and
# SILENTLY DROP anything that matched no branch. That is a bug factory, not a
# bug: every status added to the queue after the chain was written became
# invisible in the UI the moment it shipped, with no error, no count, and no
# empty-section placeholder to hint that rows were being eaten.
#
# Two statuses were already being eaten this way:
#
#   * ``wedged``      — an in-flight item whose owning agent is stuck. It
#                       still OWNS ITS SCOPE.
#   * ``quarantined`` — ``queue abandon`` was called on a scope-owning item
#                       without positive evidence the process is gone. It
#                       still OWNS ITS SCOPE and is waiting on a human to
#                       pick one of three exits.
#
# Both are exactly the rows an operator must see: the work looks like it
# vanished while the scope stays locked and the next spawn on that scope is
# refused for a reason the UI never explains.
#
# The fix is structural rather than two more hardcoded branches. Bucketing is
# table-driven from ``STATUS_SECTION`` and anything unrecognised falls into
# ``SECTION_UNKNOWN_KEY`` — a section that always renders (and logs a warning
# once per unseen status) — so a status added tomorrow shows up as an
# unstyled-but-VISIBLE row instead of disappearing. Adding a first-class
# section for a new status then becomes a presentation upgrade, never a
# prerequisite for it being visible at all.
SECTION_UNKNOWN_KEY = "other"

# status (as written by session-task) -> payload/section key. Every value here
# must have a matching section in templates/index.html AND in
# static/refresh.js' buildQueueDOM — see the mirroring note in refresh.js.
STATUS_SECTION: dict[str, str] = {
    "running": "running",
    "wedged": "wedged",
    "quarantined": "quarantined",
    "pending": "pending",
    # `waiting` (work parked on a named external event, or a finished
    # agent awaiting the coordinator's ack) shares the blocked section: it
    # is parked with no live owner by design. Its badge reads "waiting on
    # <thing>" (badge_label), never "running"/orphaned.
    # A `waiting` row is further split by _wait_class() into blocked /
    # external / scheduled; "blocked" here is only the fallback.
    "waiting": "blocked",
    "blocked": "blocked",
    "done": "done",
    "abandoned": "abandoned",
}

# Payload keys for the live (non-capped) sections, in render order. Kept as a
# tuple so the payload, the totals map and the tests all read from one list.
SECTION_KEYS: tuple[str, ...] = (
    "running",
    "wedged",
    "quarantined",
    "pending",
    "blocked",
    "external",
    "scheduled",
    "done",
    "abandoned",
    SECTION_UNKNOWN_KEY,
)

# Statuses we've already warned about, so an unrecognised status logs once per
# process rather than once per render tick (the page refreshes every 5s).
_warned_unknown_statuses: set[str] = set()


def _note_unknown_status(status: str) -> None:
    """Log (once per process) that a queue status has no declared section.

    Deliberately non-fatal: the row still renders in the fallback section.
    The log line is the second half of the guarantee — the operator sees the
    row, and whoever maintains this file sees that a section is missing.
    """
    if status in _warned_unknown_statuses:
        return
    _warned_unknown_statuses.add(status)
    try:
        app.logger.warning(
            "queue item has unrecognised status %r — rendering it in the "
            "'%s' fallback section. Add it to STATUS_SECTION (app.py) plus a "
            "section in templates/index.html and static/refresh.js to give "
            "it a first-class view.",
            status,
            SECTION_UNKNOWN_KEY,
        )
    except Exception:  # pragma: no cover — logging must never break a render
        pass

# Path to the vendored session-task script inside the container. Same
# Python-stdlib-only implementation as the in-repo
# tools/session-task/session-task; copied in at Docker build time. See Dockerfile.
SESSION_TASK_BIN = os.environ.get("SESSION_TASK_BIN", "/app/session-task")
# Stop endpoint timeout — the abandon op is local file I/O + a single
# claude-event emit, well under a second in practice.
STOP_TIMEOUT_SECONDS = float(os.environ.get("STOP_TIMEOUT_SECONDS", "10"))
# Queue id format: "q-" followed by lowercase hex/digit/dash chunks.
# Mirrors the canonical format used by session-task. Strict pattern keeps
# subprocess invocation safe even if upstream gating ever drifts.
_QUEUE_ID_RE = re.compile(r"^q-[a-z0-9-]{4,64}$")
# Queue-item marker embedded in an agent's first user message. The
# main loop seeds every spawn prompt with a ``Queue item: q-XXXX`` line
# (the queue-gate hook enforces it), so a subagent's transcript carries
# the q-id of the item it belongs to. We parse it to attribute each
# subagent to its owning queue item (see ``_list_session_subagents`` +
# the per-item filter in ``_shape``).
_QUEUE_MARKER_RE = re.compile(r"Queue item:\s*(q-[a-z0-9-]{4,64})")
# Reason length cap — the value is stored verbatim in queue.json; no
# need to allow paragraphs.
_MAX_REASON_LEN = 500


def _session_task_preflight() -> "tuple[Any, int] | None":
    """Verify ``SESSION_TASK_BIN`` is actually OPENABLE before shelling out.

    The script reaches the container via a docker-compose bind mount. A
    SINGLE-FILE bind mount binds the source *inode* at container start; when
    the host file is later replaced via atomic rename — which is exactly how
    ``tools/session-task/session-task`` is edited, deployed, and how a git
    checkout lands it — the container's mount keeps pointing at the now-
    UNLINKED inode. The path still lists via ``ls`` (the mount dentry
    survives) but ``open()`` fails with ENOENT, so ``python3
    /app/session-task ...`` dies with rc=2 and every write endpoint
    (force-start, abandon, depend) fails opaquely as "session-task <op>
    failed". This preflight converts that into an actionable diagnostic.

    The DURABLE fix is bind-mounting the containing DIRECTORY rather than the
    file (a directory mount resolves the filename fresh on each ``open()``,
    so atomic-rename replacement is picked up transparently) — see the
    queue-minisite service in ``examples/compose/docker-compose.yml``. This
    preflight is defense-in-depth so a future stale mount is diagnosable
    instead of silent.

    Returns ``None`` when the binary is readable, else an
    ``(json_response, status_code)`` tuple the caller returns directly.
    """
    try:
        with open(SESSION_TASK_BIN, "rb"):
            pass
    except OSError as exc:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": (
                        f"session-task binary is not readable at "
                        f"{SESSION_TASK_BIN!r}: {exc}. This usually means the "
                        f"bind-mounted script went stale (host file replaced "
                        f"via atomic rename after the container started) — "
                        f"recreate the queue-minisite container to refresh "
                        f"the mount."
                    ),
                    "session_task_bin": SESSION_TASK_BIN,
                }
            ),
            500,
        )
    return None

# Errored-hostjob detection. The `hostjob` runner (`examples/compose/bin/hostjob`) flips
# its queue item to `abandoned` with `abandon_reason = "hostjob exit <N>"`
# when the host worker exits NON-ZERO (see the reaper's `finalize_queue`).
# That conflates a FAILED hostjob with an operator CANCEL — and, worse,
# the errored item then sinks into the time-sorted, capped `abandoned`
# bucket where it can fall out of the visible window entirely. We can't
# change the upstream `queue abandon` call (it lives in the separate,
# `examples/compose/bin/hostjob`), so we recover the distinction here at
# render time: an abandoned item whose reason matches this pattern with a
# NON-ZERO exit code is an ERRORED hostjob. The minisite then badges it
# distinctly and pins it to the top of the abandoned section so it is
# never hidden. (`hostjob exit 0` is not produced by the reaper — rc==0
# flips to `done` — but we still gate on non-zero to be defensive.)
_HOSTJOB_EXIT_RE = re.compile(r"^hostjob exit (\d+)$")

# Whitelabel branding hooks. All values are read from the environment
# with empty / generic defaults so the public open-source build renders
# cleanly without any private branding bleeding through. A deployer
# overrides them via an env_file mounted on the container.
#
#   QUEUE_SITE_TITLE        — <title> + header label. Default: "queue".
#   QUEUE_SITE_LOGO_URL     — header logo image URL. May be an absolute
#                             URL or a relative path served by this app
#                             (anything under /static/). Empty = no logo
#                             rendered, unless QUEUE_SITE_LOGO_DEFAULT=1
#                             is set in which case the bundled
#                             claude-watch eye glyph at
#                             /static/claude-watch-logo.png is used.
#   QUEUE_SITE_BRAND        — short brand string rendered in the
#                             footer. Empty = no brand text.
#   QUEUE_SITE_FAVICON_URL  — favicon override. Empty falls back to
#                             the bundled generic favicons in
#                             static/branding/.
#
# The favicon set and logo.svg live in static/BRANDING/ rather than static/
# itself so a deploy can replace every brand asset with ONE read-only folder
# mount over static/branding. Mounting the files one by one pins each host
# inode (an atomic rewrite on the host then never reaches the container), and
# mounting static/ would shadow this app's own frontend — refresh.js,
# live-log.js, style.css, vendored morphdom — right out of the image.
# static/claude-watch-logo.png stays OUTSIDE that folder deliberately: it is
# the app's own default logo, not a brand slot for a deploy to overwrite.
SITE_TITLE = os.environ.get("QUEUE_SITE_TITLE", "queue").strip() or "queue"
SITE_LOGO_URL = os.environ.get("QUEUE_SITE_LOGO_URL", "").strip()
SITE_BRAND = os.environ.get("QUEUE_SITE_BRAND", "").strip()
SITE_FAVICON_URL = os.environ.get("QUEUE_SITE_FAVICON_URL", "").strip()
SITE_LOGO_DEFAULT = os.environ.get("QUEUE_SITE_LOGO_DEFAULT", "").strip() in (
    "1",
    "true",
    "yes",
)

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Static-asset cache-busting
# ---------------------------------------------------------------------------
# The reverse proxy passes upstream Cache-Control through, and we serve
# ``Cache-Control: no-cache`` for /static/* (Flask default for ``send_file``
# with ``cache_timeout=0``). That's fine for a cold reload — the browser
# revalidates via If-None-Match. BUT the modal's live-log EventSource holds
# a reference to the live-log.js renderer in memory across deploys: a tab
# opened before a JS update keeps running the OLD code, even after the
# container restarts and EventSource reconnects. q-2026-05-13-d57b
# (PR #133 follow-up) caught this — after deploying \r-transient render
# support the modal STILL stacked rsync progress lines for any tab opened
# pre-deploy because that tab's JS didn't know about the new ``transient``
# field. Hard-refresh worked, but that's a manual step we shouldn't need.
#
# Fix: append ``?v=<mtime>`` to every ``url_for('static', ...)`` call so a
# new-mtime deploy produces a new URL the browser MUST refetch. Mtime is
# stat'd lazily and cached forever per-path within a process — a deploy
# restarts the container so the cache is wiped naturally. Missing files
# (typo / wrong filename) silently fall through with no version param so
# the normal Flask 404 still surfaces.
_STATIC_MTIME_CACHE: dict[str, str] = {}


def _static_mtime_version(filename: str) -> str:
    """Return a short version token derived from the file's mtime.

    Empty string on stat failure so the caller renders the bare URL.
    """
    cached = _STATIC_MTIME_CACHE.get(filename)
    if cached is not None:
        return cached
    try:
        # ``app.static_folder`` is set by Flask to ``<app_root>/static`` by
        # default; resolve filename against it so we can't escape via "..".
        # ``send_static_file`` does the same safe-join — we mirror it here.
        full = os.path.join(app.static_folder or "", filename)
        # Reject path-traversal: the resolved path must live under the
        # static folder.
        full_real = os.path.realpath(full)
        root_real = os.path.realpath(app.static_folder or "")
        if not full_real.startswith(root_real + os.sep) and full_real != root_real:
            _STATIC_MTIME_CACHE[filename] = ""
            return ""
        mtime = int(os.path.getmtime(full_real))
        version = format(mtime, "x")
    except OSError:
        version = ""
    _STATIC_MTIME_CACHE[filename] = version
    return version


@app.url_defaults
def _add_static_version(endpoint: str, values: dict[str, Any]) -> None:
    """Inject ``v=<mtime>`` into every ``url_for('static', ...)`` call."""
    if endpoint != "static":
        return
    filename = values.get("filename")
    if not filename or "v" in values:
        return
    version = _static_mtime_version(filename)
    if version:
        values["v"] = version


@dataclass
class _Cache:
    payload: dict[str, Any] = field(default_factory=dict)
    fetched_at: float = 0.0
    error: str | None = None
    # (st_mtime_ns, st_size) of queue.json when ``payload`` was parsed. When the
    # TTL lapses but the file is byte-for-byte the same version, the 11MB
    # re-parse is skipped (only the clock moved).
    sig: tuple[int, int] | None = None


_cache = _Cache()


@dataclass
class _ApiPayloadCache:
    """Rendered ``GET /api/queue`` body, shared by every client.

    Building the payload shapes every queue row (tens of thousands once the
    done/abandoned history piles up), so it is done at most once per
    ``API_PAYLOAD_TTL_SECONDS`` however many tabs poll, and the serialized bytes
    plus a content ETag are kept so unchanged polls answer 304.
    """

    gen: float = -1.0  # _cache.fetched_at the body was built from
    built_at: float = 0.0
    body: bytes = b""
    etag: str = ""


_api_cache = _ApiPayloadCache()


@dataclass
class _ArchiveCache:
    # DONE entries parsed from completed-tasks.jsonl, newest-first + deduped.
    entries: list[dict[str, Any]] = field(default_factory=list)
    mtime: float = -1.0
    size: int = -1


_archive_cache = _ArchiveCache()


@dataclass
class _AgentStatsCache:
    # Parsed agent-stats snapshot, keyed on the file's (mtime, size) so the
    # 5s poll re-reads only when the producer actually rewrote it. Staleness
    # is NOT cached — it is re-derived from ``generated_at`` / mtime against
    # the wall clock on every call, so a producer that stops writing flips
    # the view to "n/a" within the stale window even though nothing on disk
    # changed.
    data: dict[str, Any] | None = None
    mtime: float = -1.0
    size: int = -1


_agent_stats_cache = _AgentStatsCache()

# Strips the `[queue <id>]` / `[queue <id> abandoned]` layer prefix that
# session-task prepends to the archived task string, so we render the bare
# task text (matching session-task's own `_entry_display_task`).
_QUEUE_LAYER_PREFIX_RE = re.compile(r"^\[queue [^\]]+\]\s*")


def _load_completed_done_entries() -> list[dict[str, Any]]:
    """Parse the completed-tasks archive, returning DONE rows newest-first.

    Each returned dict: ``{"id", "completed_at", "task", "group_id"}`` with
    ``task`` already stripped of the ``[queue <id>]`` prefix. Only DONE rows
    are returned — abandon / merge / block / resurrect / etc. rows (which
    carry a non-``done`` ``event`` field) and legacy abandon rows (whose
    ``[queue <id> abandoned]`` marker lives inside the prefix) are dropped;
    this feeds the DONE section only.

    Cached on the file's ``(mtime, size)``: a ~4600-line (and growing)
    archive is parsed once per change, not once per request. Newest-first by
    ``completed_at`` and deduped by id (last-writer-wins — an id can recur if
    a q-id is re-created + re-completed). Fail-soft: any stat/read/parse error
    yields the last good cache (or an empty list).
    """
    try:
        st = os.stat(COMPLETED_TASKS_PATH)
    except OSError:
        return []
    if _archive_cache.mtime == st.st_mtime and _archive_cache.size == st.st_size:
        return _archive_cache.entries

    entries: list[dict[str, Any]] = []
    try:
        with open(
            COMPLETED_TASKS_PATH, "r", encoding="utf-8", errors="replace"
        ) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                # DONE only. A structured `event` other than "done" marks a
                # non-completion lifecycle row (abandon/merge/block/…).
                event = row.get("event")
                if event and event != "done":
                    continue
                task = row.get("task", "") or ""
                # Legacy abandon rows predate the `event` field: the marker
                # lives INSIDE the `[queue <id> abandoned]` prefix (before the
                # first "]"), so we only look there — never in the free-text
                # body, which could legitimately contain the word "abandoned".
                head = task.split("]", 1)[0]
                if "abandoned" in head:
                    continue
                qid = row.get("id")
                if not isinstance(qid, str) or not qid:
                    continue
                entries.append(
                    {
                        "id": qid,
                        "completed_at": row.get("completed_at")
                        or row.get("abandoned_at")
                        or "",
                        "task": _QUEUE_LAYER_PREFIX_RE.sub("", task),
                        "group_id": row.get("group_id", "") or "",
                    }
                )
    except OSError:
        return _archive_cache.entries

    # Newest-first (uniform `+00:00`-suffixed ISO strings compare correctly).
    entries.sort(key=lambda e: e.get("completed_at") or "", reverse=True)
    seen: set[str] = set()
    deduped: list[dict[str, Any]] = []
    for e in entries:
        if e["id"] in seen:
            continue
        seen.add(e["id"])
        deduped.append(e)

    _archive_cache.entries = deduped
    _archive_cache.mtime = st.st_mtime
    _archive_cache.size = st.st_size
    return deduped


def _shape_archived_done(entry: dict[str, Any], now: datetime) -> dict[str, Any]:
    """Shape an archive-only completed task into a DONE card dict.

    The archive row is sparse (id, completed_at, task, group_id). We
    synthesize a minimal queue-item and run it through the shared ``_shape``
    so every field the template / refresh.js reads for a done item exists and
    the card renders identically to a live queue.json done item. Marked
    ``from_archive=True`` (sourced from history, no live queue entry); no
    transcript path survives in the archive, so ``has_archive`` is False and
    the View-log button is simply absent.
    """
    completed_at = entry.get("completed_at") or ""
    synthetic = {
        "id": entry.get("id", ""),
        "status": "done",
        "completed_at": completed_at,
        # No created/registered timestamp survives in the archive; anchor
        # created_at on completion so age math + created_at_iso stay sane.
        "created_at": completed_at,
        "group_id": entry.get("group_id", ""),
        "description": entry.get("task", "") or "",
        "summary": entry.get("task", "") or "",
    }
    shaped = _shape(synthetic, now, {}, items=None)
    shaped["from_archive"] = True
    return shaped


def _empty_queue() -> dict[str, Any]:
    """Canonical empty queue.json skeleton.

    Mirrors `_queue_empty()` in tools/session-task/session-task so the
    front-end and downstream readers (`_render_payload`, `_classify_owner`,
    etc.) see the same shape as a freshly-written queue with no items.

    `schema_version` is intentionally omitted here — it's only meaningful
    on a real on-disk queue. Callers that need it read via
    `data.get("schema_version")`, which returns None for the empty case.
    """
    return {"items": [], "locked_scopes": {}}


def _read_queue() -> tuple[dict[str, Any], str | None]:
    """Read queue.json from the bind mount. Returns (data, error).

    A missing queue.json (ENOENT) is treated as an empty queue — this is
    the legitimate fresh-install / fresh-laptop state, not an error. The
    front-end renders an empty list rather than a red error banner.
    Other OSErrors (permission denied, I/O errors) still surface as errors.
    """
    try:
        with open(QUEUE_PATH, "r") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}, f"unexpected queue.json shape: {type(data).__name__}"
        return data, None
    except FileNotFoundError:
        return _empty_queue(), None
    except OSError as exc:
        return {}, f"queue.json unreadable: {exc}"
    except ValueError as exc:
        return {}, f"queue.json non-JSON: {exc}"


def _queue_file_sig() -> tuple[int, int] | None:
    try:
        st = os.stat(QUEUE_PATH)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _cached_queue() -> tuple[dict[str, Any], str | None]:
    now = time.time()
    if now - _cache.fetched_at < CACHE_TTL_SECONDS and _cache.fetched_at > 0:
        return _cache.payload, _cache.error
    # fetched_at == 0 means a write route busted the cache: always re-read.
    sig = _queue_file_sig()
    if (
        _cache.fetched_at > 0
        and sig is not None
        and sig == _cache.sig
        and _cache.error is None
        and _cache.payload
    ):
        _cache.fetched_at = now
        return _cache.payload, _cache.error
    data, err = _read_queue()
    if err is None:
        _cache.payload = data
        _cache.sig = sig
    else:
        _cache.sig = None
    _cache.error = err
    _cache.fetched_at = now
    return _cache.payload, _cache.error


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(
            timezone.utc
        )
    except (ValueError, TypeError):
        return None


def _humanize_age(seconds: float | None) -> str:
    if seconds is None:
        return "?"
    secs = int(seconds)
    if secs < 0:
        secs = abs(secs)
        suffix = "from now"
    else:
        suffix = "ago"
    if secs < 60:
        return f"{secs}s {suffix}"
    if secs < 3600:
        return f"{secs // 60}m {suffix}"
    if secs < 86400:
        h, m = divmod(secs, 3600)
        return f"{h}h {m // 60}m {suffix}"
    d, rem = divmod(secs, 86400)
    return f"{d}d {rem // 3600}h {suffix}"


def _spawn_parent_map_for(agent_ids: list[str]) -> dict[str, str]:
    """Merged ``child -> parent`` spawn graph covering ``agent_ids``.

    Resolves each agent's parent main-loop session (``_session_id_for_subagent``)
    and unions that session's spawn graph (``_session_subagent_parent_map``,
    reconstructed from the transcripts' Agent/Task launch records). Sessions
    are visited once, so the usual case — several co-bound agents of ONE
    main-loop session — costs a single directory scan. Fail-soft: agents whose
    session cannot be resolved simply contribute no edges.
    """
    out: dict[str, str] = {}
    seen_sessions: set[str] = set()
    for aid in agent_ids:
        if not aid:
            continue
        session_id = _session_id_for_subagent(aid)
        if not session_id or session_id in seen_sessions:
            continue
        seen_sessions.add(session_id)
        out.update(_session_subagent_parent_map(session_id))
    return out


def _load_agent_state() -> dict[str, dict[str, Any]]:
    """Map queue_id -> OWNING agent record from claude-watch's active-agents
    JSON.

    THE ONE PLACE owner attribution is decided, so the dashboard cards, the
    nested subagent tree and the live-log / multitail streams can never
    disagree about which agent IS a queue item.

    Why this is more than a call to the shared dedup helper: claude-watch maps
    agents to queue items by the ``Queue item: q-XXXX`` marker in each
    transcript's first user message, and a subagent INHERITS that line from
    the prompt of the agent that spawned it. So a running agent and every
    agent it spawns are all recorded under the SAME queue id, and the helper's
    liveness/freshness tiebreak would hand ownership to whichever of them
    wrote last — which, once the parent is parked in a tool call waiting on
    its children, is a child. The item's owner then flips mid-run to its own
    subagent, and the subagent tree (which correctly refuses to render the
    OWNER as a child of itself) re-emits the real owner as a co-bound peer:
    one agent, two rows, two log streams.

    So for any queue id with more than one record we reconstruct the spawn
    graph from the transcripts (evidence: the Agent/Task launch records) and
    let the shared helper drop descendants before it ranks anything. Contested
    queue ids are rare, so the scan is skipped entirely in the common case.
    """
    state = _load_state(AGENT_STATE_PATH)
    contested: list[str] = [
        str(rec.get("agent_id") or "")
        for records in _agent_records_by_qid(state).values()
        if len(records) > 1
        for rec in records
    ]
    parent_of = _spawn_parent_map_for(contested) if contested else {}
    return _agents_by_qid(state, parent_of)


def _fmt_count(n: Any) -> str:
    """Abbreviate a counter for a narrow cell: 820, 8.2K, 82K, 1.2M.

    Non-numeric / negative input renders as ``?`` so a producer hiccup can
    never throw the whole card render.
    """
    try:
        v = float(n)
    except (TypeError, ValueError):
        return "?"
    if v < 0:
        return "?"
    if v < 1000:
        return str(int(v))
    if v < 10_000:
        return f"{v / 1000:.1f}K".replace(".0K", "K")
    if v < 1_000_000:
        return f"{int(v // 1000)}K"
    if v < 10_000_000:
        return f"{v / 1_000_000:.1f}M".replace(".0M", "M")
    return f"{int(v // 1_000_000)}M"


def _agent_stats_empty(enabled: bool) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "available": False,
        "stale": False,
        "age_seconds": None,
        "generated_at": None,
        "by_queue_id": {},
        "by_agent_id": {},
        "totals": None,
        "main": None,
    }


def _read_agent_stats_file() -> dict[str, Any] | None:
    """Read + parse the snapshot, cached on (mtime, size). None = absent."""
    if not AGENT_STATS_PATH:
        return None
    try:
        st = os.stat(AGENT_STATS_PATH)
    except OSError:
        _agent_stats_cache.data = None
        _agent_stats_cache.mtime = -1.0
        _agent_stats_cache.size = -1
        return None
    if (
        _agent_stats_cache.data is not None
        and _agent_stats_cache.mtime == st.st_mtime
        and _agent_stats_cache.size == st.st_size
    ):
        return _agent_stats_cache.data
    try:
        with open(AGENT_STATS_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    parsed = {"raw": raw, "file_mtime": st.st_mtime}
    _agent_stats_cache.data = parsed
    _agent_stats_cache.mtime = st.st_mtime
    _agent_stats_cache.size = st.st_size
    return parsed


def _fmt_dur(secs: Any) -> str:
    """Compact duration for the agent popover: ``48s``, ``5m12s``, ``12m``,
    ``1h5m``. Mirrors the botchat badge's fmtSecs (the look being ported).
    ``?`` for non-numeric / negative input."""
    try:
        s = float(secs)
    except (TypeError, ValueError):
        return "?"
    if s < 0:
        return "?"
    if s < 60:
        return f"{int(round(s))}s"
    if s < 3600:
        m = int(s // 60)
        return f"{m}m{int(round(s % 60))}s" if s < 600 else f"{m}m"
    h, rem = divmod(int(s), 3600)
    return f"{h}h{rem // 60}m"


def _iso_to_epoch(ts: Any) -> float | None:
    """Parse the producer's ISO-8601 stamps (``2026-08-22T04:48:35.946Z``)
    to an epoch; None when absent / unparseable."""
    if not isinstance(ts, str) or not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# The subset of a shaped agent record the header popover prints (one row per
# live agent) — projected so /api/queue does not ship every per-row label
# twice (the running-row cell already carries the full shape).
_POPOVER_ROW_KEYS = (
    "agent_id", "queue_id", "description", "agent_type", "last_tool",
    "tool_calls", "context_tokens", "output_tokens", "running_seconds", "finished",
    "calls_text", "ctx_text", "out_text", "age_text", "last_write_text",
)


def _shape_agent_stat(rec: dict[str, Any], now_ts: float | None = None) -> dict[str, Any]:
    """Per-agent counters + the display strings both renderers print.

    Labels are built HERE (not in JS) so the Jinja first paint and the 5s
    refresh.js rebuild are byte-identical and the formatting has one home.
    The same record feeds the running-row cell AND one row of the header
    pill's per-agent popover (description / type / queue id / last tool /
    calls / ctx / out / age since spawn).
    """
    calls = rec.get("tool_calls")
    ctx = rec.get("context_tokens")
    out = rec.get("output_tokens")
    age = rec.get("age_seconds")
    last_tool = rec.get("last_tool") or ""
    calls_s = _fmt_count(calls)
    ctx_s = _fmt_count(ctx)
    title_bits = [f"{calls_s} tool calls", f"{ctx_s} context tokens"]
    if out is not None:
        title_bits.append(f"{_fmt_count(out)} output tokens")
    if last_tool:
        title_bits.append(f"last tool {last_tool}")
    if isinstance(age, (int, float)):
        title_bits.append(f"last write {_humanize_age(float(age))}")
    if rec.get("finished"):
        title_bits.append("finished")
    # Age since the agent's FIRST transcript entry (its spawn), not its last
    # write — that is what the popover's "age" column shows.
    started_epoch = _iso_to_epoch(rec.get("started_at"))
    since_start = None
    if started_epoch is not None:
        now_ts = time.time() if now_ts is None else now_ts
        since_start = max(0.0, now_ts - started_epoch)
    return {
        "agent_id": rec.get("agent_id") or "",
        "queue_id": rec.get("queue_id") if isinstance(rec.get("queue_id"), str) else "",
        "description": rec.get("description") if isinstance(rec.get("description"), str) else "",
        "agent_type": rec.get("agent_type") if isinstance(rec.get("agent_type"), str) else "",
        "tool_calls": calls,
        "context_tokens": ctx,
        "output_tokens": out,
        "last_tool": last_tool,
        "started_at": rec.get("started_at") if isinstance(rec.get("started_at"), str) else "",
        "running_seconds": round(since_start, 1) if since_start is not None else None,
        # Popover cell strings (one formatter: here).
        "calls_text": calls_s,
        "ctx_text": ctx_s,
        "out_text": _fmt_count(out) if out is not None else "–",
        "age_text": _fmt_dur(since_start) if since_start is not None else "?",
        "last_write_text": _fmt_dur(age) if isinstance(age, (int, float)) else "",
        "age_seconds": age,
        "finished": bool(rec.get("finished")),
        # Comfortable: ``11 calls · 82K tok``. Compact: ``11·82Kt``.
        "full_label": f"{calls_s} calls · {ctx_s} tok",
        "short_label": f"{calls_s}·{ctx_s}t",
        "title": " · ".join(title_bits),
    }


def _agent_stats_window(totals_raw: dict[str, Any], window_mins: int) -> dict[str, Any] | None:
    """The snapshot's ``totals.window_*`` block (producer v4+), or None.

    ``totals.agents`` / ``tool_calls`` / ``context_tokens`` / ``output_tokens``
    are LIVE-only sums: they are 0 whenever no subagent happens to be running
    this instant, however busy the last quarter-hour was. The producer also
    publishes the same figures over the whole live window — finished agents
    included (``agents_spawned`` + ``window_tool_calls`` /
    ``window_context_tokens`` / ``window_output_tokens``) — and that is what
    the header pill falls back to when nothing is live, so an idle moment
    reads "no agents running, here is what just happened" instead of a row of
    zeros that looks like a dead sensor.

    None when every window key is missing (a producer older than snapshot v4);
    callers then keep the live-only numbers.
    """
    keys = ("window_tool_calls", "window_context_tokens", "window_output_tokens")
    if not any(k in totals_raw for k in keys):
        return None
    n = totals_raw.get("agents_spawned")
    calls = totals_raw.get("window_tool_calls")
    ctx = totals_raw.get("window_context_tokens")
    out = totals_raw.get("window_output_tokens")
    return {
        "minutes": window_mins,
        "agents": n,
        "tool_calls": calls,
        "context_tokens": ctx,
        "output_tokens": out,
        "agents_text": _fmt_count(n),
        "calls_text": _fmt_count(calls),
        "ctx_text": _fmt_count(ctx),
        "out_text": _fmt_count(out) if out is not None else "–",
    }


def _load_agent_stats(now_ts: float | None = None) -> dict[str, Any]:
    """Normalised agent-stats view for the render pass + /api/agent-stats.

    Returns::

        {"enabled", "available", "stale", "age_seconds", "generated_at",
         "by_queue_id": {qid: shaped}, "by_agent_id": {aid: shaped},
         "totals": {"agents", "tool_calls", "context_tokens",
                    "output_tokens", "main_context_tokens", "label"} | None,
         "main": {...} | None}

    ``available`` is False when the feature is off or the file is missing /
    unreadable (render NOTHING). ``stale`` is True when the snapshot is
    older than AGENT_STATS_STALE_SECONDS — ``by_queue_id`` is then EMPTY and
    ``totals`` is None so no consumer can paint a frozen number; the header
    shows an explicit "n/a" instead. Dedup when several agents carry the
    same queue_id (a retry): unfinished beats finished, then the most
    recently written (smallest age_seconds) wins.
    """
    enabled = bool(AGENT_STATS_PATH)
    parsed = _read_agent_stats_file() if enabled else None
    if parsed is None:
        return _agent_stats_empty(enabled)
    raw = parsed["raw"]
    now_ts = time.time() if now_ts is None else now_ts
    gen = raw.get("generated_at")
    ages: list[float] = []
    if isinstance(gen, (int, float)):
        ages.append(max(0.0, now_ts - float(gen)))
    ages.append(max(0.0, now_ts - float(parsed["file_mtime"])))
    age = max(ages)
    view = _agent_stats_empty(enabled)
    view["available"] = True
    view["age_seconds"] = round(age, 1)
    view["generated_at"] = gen if isinstance(gen, (int, float)) else None
    if age > AGENT_STATS_STALE_SECONDS:
        view["stale"] = True
        return view
    by_qid: dict[str, dict[str, Any]] = {}
    by_aid: dict[str, dict[str, Any]] = {}
    # Popover rows: one per distinct agent, in the producer's order (the
    # producer already restricts the list to the live window).
    rows: list[dict[str, Any]] = []
    for rec in raw.get("agents") or []:
        if not isinstance(rec, dict):
            continue
        shaped = _shape_agent_stat(rec, now_ts)
        aid = shaped["agent_id"]
        if aid and aid not in by_aid:
            by_aid[aid] = shaped
            rows.append({k: shaped.get(k) for k in _POPOVER_ROW_KEYS})
        qid = rec.get("queue_id")
        if not isinstance(qid, str) or not qid:
            continue
        prev = by_qid.get(qid)
        if prev is None:
            by_qid[qid] = shaped
            continue
        if prev["finished"] and not shaped["finished"]:
            by_qid[qid] = shaped
            continue
        if prev["finished"] == shaped["finished"]:
            p_age = prev.get("age_seconds")
            n_age = shaped.get("age_seconds")
            if isinstance(n_age, (int, float)) and (
                not isinstance(p_age, (int, float)) or n_age < p_age
            ):
                by_qid[qid] = shaped
    view["by_queue_id"] = by_qid
    view["by_agent_id"] = by_aid
    totals_raw = raw.get("totals") if isinstance(raw.get("totals"), dict) else {}
    main_raw = raw.get("main") if isinstance(raw.get("main"), dict) else {}
    n_agents = totals_raw.get("agents")
    if n_agents is None:
        n_agents = len(by_aid)
    calls = totals_raw.get("tool_calls")
    ctx = totals_raw.get("context_tokens")
    out = totals_raw.get("output_tokens")
    main_ctx = main_raw.get("context_tokens")
    window_mins = int(raw.get("live_window_seconds") or 0) // 60
    # The WINDOW figures (producer v4+): every agent seen in the live window,
    # FINISHED ONES INCLUDED. ``calls``/``ctx``/``out`` above cover only the
    # still-running agents, so they collapse to 0 the instant the last one
    # returns — which is exactly what made the pill read "0 agents · 0 calls ·
    # 0 tok" through a quiet quarter-hour and look broken. ``None`` when the
    # producer predates v4; every consumer below degrades to the live sums.
    window = _agent_stats_window(totals_raw, window_mins)
    label = f"{_fmt_count(n_agents)} agents · {_fmt_count(calls)} calls · {_fmt_count(ctx)} tok"
    title_bits = [
        f"{_fmt_count(n_agents)} live agents (last {window_mins}m window)",
        f"{_fmt_count(calls)} tool calls",
        f"{_fmt_count(ctx)} context tokens",
    ]
    if out is not None:
        title_bits.append(f"{_fmt_count(out)} output tokens")
    if window is not None:
        title_bits.append(
            f"last {window_mins}m: {window['agents_text']} agents · "
            f"{window['calls_text']} calls · {window['out_text']} out"
        )
    if main_ctx is not None:
        title_bits.append(f"main loop context {_fmt_count(main_ctx)} tokens")
    title_bits.append(f"snapshot {_humanize_age(age)}")
    main_label = f"main {_fmt_count(main_ctx)}" if main_ctx is not None else ""
    main_age = main_raw.get("age_seconds")
    host = raw.get("host") if isinstance(raw.get("host"), str) else ""
    view["totals"] = {
        "agents": n_agents,
        "tool_calls": calls,
        "context_tokens": ctx,
        "output_tokens": out,
        "main_context_tokens": main_ctx,
        "label": label,
        "main_label": main_label,
        "title": " · ".join(title_bits),
        # Header pill numerals + popover strings (one formatter: here).
        # calls_text / tok_text / out_text are the LIVE-agent sums the popover
        # head prints; the pill's own two numerals are chosen in
        # ``_agent_stats_header`` (pill_calls_text / pill_tok_text) because
        # they fall back to the window / main loop when nothing is live. The
        # footer prints main_text / main_age_text / age_text.
        "agents_text": _fmt_count(n_agents),
        "calls_text": _fmt_count(calls),
        "tok_text": _fmt_count(ctx),
        "out_text": _fmt_count(out) if out is not None else "–",
        "main_text": _fmt_count(main_ctx) if main_ctx is not None else "",
        "main_age_text": _fmt_dur(main_age) if isinstance(main_age, (int, float)) else "",
        "age_text": _fmt_dur(age),
        "host": host,
        "rows": rows,
        "window": window,
        "window_minutes": window_mins,
    }
    view["main"] = {
        "session_id": main_raw.get("session_id"),
        "context_tokens": main_ctx,
        "age_seconds": main_age,
    }
    return view


def _agent_stats_header(view: dict[str, Any]) -> dict[str, Any] | None:
    """The header agent-bar payload: None = render no pill (off / absent).

    One outlined pill — ``● N agents · C calls · K tok`` (botchat's topbar
    badge look, botchat #3066) — plus everything its click-to-open popover
    prints: per-agent ``rows`` (description / type / queue id / last tool /
    calls / ctx / out / age), the main loop's context size and the snapshot
    freshness footer. ``label`` / ``main_label`` stay for API consumers
    (same numbers, the long form). Stale: every numeral reads ``n/a``,
    ``rows`` is empty and ``main`` is None — never a frozen number.

    The three numerals the PILL prints are ``agents_text`` /
    ``pill_calls_text`` / ``pill_tok_text`` (+ ``pill_tok_pre``, a "main"
    qualifier), NOT the plain ``calls_text`` / ``tok_text`` — those stay the
    live-agent sums the popover head and API consumers read. With at least one
    live agent the pill is the live sums, unchanged. With none it falls back
    to the last-window figures (``window``) for calls and to the MAIN LOOP's
    context for tokens, because the live sums are structurally 0 then and a
    header reading "0 agents · 0 calls · 0 tok" reads as a broken sensor
    rather than as an idle minute (claude-watch #676)."""
    if not view.get("available"):
        return None
    if view.get("stale"):
        age = view.get("age_seconds")
        age_txt = _humanize_age(age) if isinstance(age, (int, float)) else "?"
        return {
            "stale": True,
            "agents": None,
            "tool_calls": None,
            "context_tokens": None,
            "output_tokens": None,
            "agents_text": "n/a",
            "calls_text": "n/a",
            "tok_text": "n/a",
            "out_text": "n/a",
            "pill_calls_text": "n/a",
            "pill_tok_text": "n/a",
            "pill_tok_pre": "",
            "main": None,
            "window": None,
            "rows": [],
            "host": "",
            "age_seconds": age,
            "age_text": _fmt_dur(age) if isinstance(age, (int, float)) else "?",
            "label": "agents n/a",
            "main_label": "",
            "title": f"agent-stats snapshot is stale (written {age_txt}) — counters withheld rather than frozen",
        }
    t = view.get("totals") or {}
    m = view.get("main") or {}
    main = None
    if m.get("context_tokens") is not None:
        main = {
            "context_tokens": m.get("context_tokens"),
            "text": t.get("main_text", ""),
            "age_seconds": m.get("age_seconds"),
            "age_text": t.get("main_age_text", ""),
        }
    window = t.get("window")
    # Pill numerals. Live agents => the live sums (unchanged). None live =>
    # what the window did (calls) + the main loop's context (tokens), so the
    # pill still carries information instead of three zeros.
    live_now = bool(t.get("agents"))
    if live_now:
        pill_calls = t.get("calls_text", "?")
        pill_tok = t.get("tok_text", "?")
        pill_tok_pre = ""
    else:
        pill_calls = (window or {}).get("calls_text") or t.get("calls_text", "?")
        if main is not None:
            pill_tok = main["text"] or "?"
            pill_tok_pre = "main"
        else:
            pill_tok = (window or {}).get("ctx_text") or t.get("tok_text", "?")
            pill_tok_pre = ""
    return {
        "stale": False,
        "agents": t.get("agents"),
        "tool_calls": t.get("tool_calls"),
        "context_tokens": t.get("context_tokens"),
        "output_tokens": t.get("output_tokens"),
        "agents_text": t.get("agents_text", "?"),
        "calls_text": t.get("calls_text", "?"),
        "tok_text": t.get("tok_text", "?"),
        "out_text": t.get("out_text", "–"),
        "pill_calls_text": pill_calls,
        "pill_tok_text": pill_tok,
        "pill_tok_pre": pill_tok_pre,
        "main": main,
        "window": window,
        "rows": list(t.get("rows") or []),
        "host": t.get("host", ""),
        "age_seconds": view.get("age_seconds"),
        "age_text": t.get("age_text", "?"),
        "label": t.get("label", ""),
        "main_label": t.get("main_label", ""),
        "title": t.get("title", ""),
    }


def _load_agent_queue_bindings() -> dict[str, str]:
    """Map ``agent_id -> queue_id`` from the arm-hook bindings file.

    Reads ``AGENT_QUEUE_BINDINGS_PATH`` (written by
    ``post-tool-agent-arm-hook``) and flattens the nested record shape
    ``{"bindings": {aid: {"queue_id": qid, ...}}}`` to a flat
    ``{aid: qid}`` lookup. This is the AUTHORITATIVE parent-attribution
    signal the subagent tree groups on — see ``_build_subagent_tree``.

    Fail-soft: returns ``{}`` on missing file, unreadable file, bad JSON,
    or any unexpected shape. The tree degrades to transcript-marker
    attribution when the map is empty, so a missing mount never blanks
    the tree.
    """
    try:
        raw = Path(AGENT_QUEUE_BINDINGS_PATH).read_text(encoding="utf-8")
    except OSError:
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(data, dict):
        return {}
    bindings = data.get("bindings")
    if not isinstance(bindings, dict):
        return {}
    out: dict[str, str] = {}
    for aid, rec in bindings.items():
        if not isinstance(aid, str):
            continue
        if isinstance(rec, dict):
            qid = rec.get("queue_id")
        elif isinstance(rec, str):
            # Tolerate a flat {aid: qid} shape too (forward-compat / tests).
            qid = rec
        else:
            qid = None
        if isinstance(qid, str) and _QUEUE_ID_RE.match(qid):
            out[aid] = qid
    return out


def _load_owner_bindings_by_qid() -> dict[str, str]:
    """queue_id -> agent_id from the arm-hook bindings file (newest wins).

    Inverse of ``_load_agent_queue_bindings`` (which returns agent_id ->
    queue_id for the subagent tree). Used by ``_classify_owner`` to attribute
    an owner to a running item the instant it is spawned -- before
    claude-watch's active-agents poller keys a transcript record under its
    queue id. Fail-soft (delegates to the shared helper, which returns {} on
    any read/parse error).
    """
    return _agents_bindings_by_qid(AGENT_QUEUE_BINDINGS_PATH)


def _classify_owner(
    item: dict[str, Any],
    now: datetime,
    agent_by_qid: dict[str, dict[str, Any]],
    owner_bindings: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compute owner liveness for a running item — mirrors work-queue-exporter.

    Source of truth (post-2026-05-01-v3): claude-watch active-agents JSON.
    Joined on `queue_id` parsed from each agent's first user message.

    Returns dict with keys:
      mode: 'agent' | 'unknown'
      alive: bool | None  (None when we have no agent record)
      agent_id: str  (empty when no record)
      jsonl_age_seconds: float | None
      jsonl_age: humanized string
      is_starting: bool — True when status==running but the agent has
        not yet appeared in the active-agents map AND `registered_at`
        is within STARTING_WINDOW_SECONDS. This is the gap between
        `session-task queue register` flipping the row to running and
        the spawned Agent's first JSONL write being picked up by
        claude-watch's poller. After the window expires the item is
        no longer "starting" — it's a regular running item with no
        owner, which surfaces as the existing "owner unknown" path
        (a real anomaly worth showing).
    """
    iid = item.get("id", "")
    if _is_ci_item(item):
        # Passive CI row: owned + reaped by its syncer, not an agent.
        return {
            "mode": "ci",
            "owner_source": "ci-syncer",
            "alive": None,
            "agent_id": "",
            "label": _ci_view(item)["owner"],
            "jsonl_age_seconds": None,
            "jsonl_age": "?",
            "jsonl_age_epoch": None,
            "is_starting": False,
        }
    agent = agent_by_qid.get(iid)
    if agent is not None:
        age = agent.get("jsonl_age_seconds")
        return {
            "mode": "agent",
            "owner_source": "active-agents",
            "alive": bool(agent.get("alive")),
            "agent_id": agent.get("agent_id", ""),
            "jsonl_age_seconds": age,
            "jsonl_age": _humanize_age(age),
            # Anchor epoch (unix seconds) the jsonl_age is measured FROM, so the
            # live-ticking relative-age token can re-render it client-side.
            "jsonl_age_epoch": (now.timestamp() - age) if age is not None else None,
            "is_starting": False,
        }

    # No agent record keyed on THIS queue id. Before falling through to the
    # spawn-race / orphaned disambiguation, honor an owner stamped on the
    # item by `session-task queue register` (#3615/#3617). A subagent
    # RESUMED onto a rotated queue id (d6cb -> e8cd rebind) keeps its
    # ORIGINAL spawn marker, so claude-watch's active-agents map still keys
    # it under the OLD qid and `agent_by_qid.get(iid)` misses it — yet the
    # agent is alive and running THIS item. The register-time stamp records
    # the true owner; recover its liveness from the same state via any
    # record carrying that agent_id (the rebound agent is present in the
    # map under its old qid), so the dashboard shows the owner instead of
    # "owner unknown".
    stamped_aid = item.get("agent_id")
    if isinstance(stamped_aid, str) and stamped_aid:
        rec = next(
            (
                r
                for r in agent_by_qid.values()
                if isinstance(r, dict) and r.get("agent_id") == stamped_aid
            ),
            None,
        )
        if rec is not None:
            age = rec.get("jsonl_age_seconds")
            return {
                "mode": "agent",
                "owner_source": "queue-stamp",
                "alive": bool(rec.get("alive")),
                "agent_id": stamped_aid,
                "jsonl_age_seconds": age,
                "jsonl_age": _humanize_age(age),
                "jsonl_age_epoch": (now.timestamp() - age)
                if age is not None
                else None,
                "is_starting": False,
            }
        # Owner known (stamped) but not resolvable in active-agents state
        # (state stale, or the agent is between transcript writes). Surface
        # the KNOWN owner rather than "owner unknown"; leave alive=None so
        # no orphan badge fires on an ambiguous liveness signal.
        return {
            "mode": "agent",
            "owner_source": "queue-stamp",
            "alive": None,
            "agent_id": stamped_aid,
            "jsonl_age_seconds": None,
            "jsonl_age": "?",
            "jsonl_age_epoch": None,
            "is_starting": False,
        }

    # Still unresolved via active-agents (by qid) and the register-time
    # stamp. Consult the arm-hook bindings (queue_id -> agent_id): a bound
    # qid was DEFINITIVELY spawned by the main loop's Agent tool -- the
    # PostToolUse arm-hook wrote the binding synchronously at spawn -- so it
    # is OWNED even while claude-watch's active-agents poller (60s) has not
    # yet keyed a transcript record under this qid. That spawn-to-poll gap is
    # exactly what previously surfaced as a spurious "owner unknown". Recover
    # liveness from any active-agents record carrying that agent_id (the same
    # join the stamped-owner path uses above); when none resolves, surface the
    # KNOWN owner with alive=None (owner attributed, liveness ambiguous -- no
    # orphan badge).
    if owner_bindings is None:
        owner_bindings = _load_owner_bindings_by_qid()
    bound_aid = owner_bindings.get(iid)
    if bound_aid:
        rec = next(
            (
                r
                for r in agent_by_qid.values()
                if isinstance(r, dict) and r.get("agent_id") == bound_aid
            ),
            None,
        )
        if rec is not None:
            age = rec.get("jsonl_age_seconds")
            return {
                "mode": "agent",
                "owner_source": "arm-hook-binding",
                "alive": bool(rec.get("alive")),
                "agent_id": bound_aid,
                "jsonl_age_seconds": age,
                "jsonl_age": _humanize_age(age),
                "jsonl_age_epoch": (now.timestamp() - age)
                if age is not None
                else None,
                "is_starting": False,
            }
        return {
            "mode": "agent",
            "owner_source": "arm-hook-binding",
            "alive": None,
            "agent_id": bound_aid,
            "jsonl_age_seconds": None,
            "jsonl_age": "?",
            "jsonl_age_epoch": None,
            "is_starting": False,
        }

    # No agent record yet — could be (a) spawn race (STARTING) or
    # (b) genuinely orphaned / agent-state-stale (owner unknown).
    # Disambiguate via registered_at recency.
    registered = _parse_iso(
        item.get("registered_at") or item.get("started_at")
    )
    is_starting = False
    if registered is not None:
        age_since_register = (now - registered).total_seconds()
        if 0 <= age_since_register <= STARTING_WINDOW_SECONDS:
            is_starting = True
    return {
        "mode": "unknown",
        "owner_source": "none",
        "alive": None,
        "agent_id": "",
        "jsonl_age_seconds": None,
        "jsonl_age": "?",
        "jsonl_age_epoch": None,
        "is_starting": is_starting,
    }


def _resolve_stream_agent_id(
    qid: str,
    item: dict[str, Any] | None,
    agent_by_qid: dict[str, dict[str, Any]],
    owner_bindings: dict[str, str] | None = None,
) -> tuple[str, str]:
    """Resolve the agent whose transcript belongs to queue item ``qid``.

    Returns ``(agent_id, source)``; ``("", "")`` when no owner resolves at
    all. ``source`` is the rung of the ladder that answered —
    ``active-agents`` / ``queue-stamp`` / ``arm-hook-binding``.

    WHY THIS IS NOT JUST ``agent_by_qid.get(qid)``: the agent -> queue
    mapping in claude-watch's active-agents JSON is derived from the
    ``Queue item: q-XXXX`` marker in the agent's FIRST user message, so it
    records the queue id the agent was SPAWNED with and never changes. When
    the main loop resumes a live agent onto a NEW queue item (the documented
    pattern — ``queue register <new-qid> --agent-id <agent_id>``), the queue
    row records the new owner correctly but the agent record still reports
    the original queue id. A lookup keyed on the new queue id therefore
    misses, and the live-log / multitail pane showed "no active agent record
    found" for an agent that was alive and working the whole time.

    The queue row is the authoritative ownership record, so we ask it rather
    than duplicating the current queue id back into the agent record (where
    it could drift again). This delegates to ``_classify_owner`` so the
    dashboard card and the log stream resolve the owner through ONE ladder:
    active-agents by queue id, then the register-time stamp, then the
    arm-hook spawn binding.
    """
    if isinstance(item, dict):
        owner = _classify_owner(
            item, datetime.now(timezone.utc), agent_by_qid, owner_bindings
        )
        aid = owner.get("agent_id") or ""
        if aid:
            return str(aid), str(owner.get("owner_source") or "queue-owner")
        return "", ""
    # No queue row at all (queue.json reset / item archived out) — the
    # active-agents map is the only signal left.
    rec = agent_by_qid.get(qid)
    if rec is not None and rec.get("agent_id"):
        return str(rec.get("agent_id")), "active-agents"
    return "", ""


_TASK_TOKEN_PREFIX = "task:"


def _task_token_target(tok: Any) -> str | None:
    """Return the queue id referenced by a ``task:<id>`` scope token, or None.

    Mirrors session-task's helper of the same name. Inert dep markers live
    in an item's ``scope`` as ``task:q-XXXX`` tokens (canonical encoding
    since 2026-05-08); ``--depends-on`` is parser sugar that appends one,
    and the read-time migration in session-task translates any legacy
    ``depends_on`` list entries into the same shape.
    """
    if not isinstance(tok, str):
        return None
    if not tok.startswith(_TASK_TOKEN_PREFIX):
        return None
    target = tok[len(_TASK_TOKEN_PREFIX):]
    return target or None


# ---- Scope-token overlap + manual-lock detection --------------------------
# Ported byte-for-byte from ``_tokens_overlap`` / ``_locked_tokens_blocking_item``
# in ``~/repos/claude-watch/tools/session-task/session-task``. The minisite
# mirrors session-task's readiness logic in-process (rather than shelling out
# per item every render), so it must also mirror the manual-lock gate: a
# pending item whose scope overlaps an operator-declared locked scope is PARKED
# (``queue lock`` was used) and is NOT ready — even though it is a group head
# with all deps done. Without this, the SPA rendered such an item as READY +
# FORCE START while the dispatcher's spawn-gate (``_item_is_ready``) correctly
# refused it: a mislabel that made a locked-parked item look like a ready item
# nothing was forcing (Andrew #4430/#4432).
_PATH_TOKEN_PREFIX = "path:"


def _is_task_token(tok: Any) -> bool:
    return isinstance(tok, str) and tok.startswith(_TASK_TOKEN_PREFIX)


def _is_path_token(tok: Any) -> bool:
    return isinstance(tok, str) and tok.startswith(_PATH_TOKEN_PREFIX)


def _path_token_segments(tok: str) -> list[str]:
    """Segment list of a normalized ``path:<repo>/<a>/<b>`` token.

    First element is the repo; remainder is the within-repo path. Mirrors
    session-task's helper of the same name.
    """
    body = tok[len(_PATH_TOKEN_PREFIX):]
    return body.split("/")


def _path_token_repo(tok: str) -> str:
    """Repo name embedded in a ``path:`` token."""
    return _path_token_segments(tok)[0]


def _tokens_overlap(a: Any, b: Any) -> bool:
    """Return True if two normalized scope tokens overlap.

    Byte-for-byte mirror of session-task's ``_tokens_overlap`` — the same
    overlap semantics the lock machinery uses to decide which pending items a
    ``queue lock <scope>`` parks. See that function for the full contract:
    ``*`` overlaps everything; ``file:`` prefix match; ``path:`` same-repo
    segment-prefix; ``repo:X`` covers any ``path:X/...``; ``task:`` and other
    typed tokens overlap only on exact match.
    """
    if a == "*" or b == "*":
        return True
    a_is_file = isinstance(a, str) and a.startswith("file:")
    b_is_file = isinstance(b, str) and b.startswith("file:")
    if a_is_file and b_is_file:
        pa = a[len("file:"):]
        pb = b[len("file:"):]

        def with_sep(p: str) -> str:
            return p if p.endswith("/") else p + "/"

        if pa == pb:
            return True
        wa = with_sep(pa)
        wb = with_sep(pb)
        return wa.startswith(wb) or wb.startswith(wa)
    a_is_path = _is_path_token(a)
    b_is_path = _is_path_token(b)
    if a_is_path and b_is_path:
        sa = _path_token_segments(a)
        sb = _path_token_segments(b)
        if sa[0] != sb[0]:
            return False
        ra = sa[1:]
        rb = sb[1:]
        if len(ra) <= len(rb):
            return rb[: len(ra)] == ra
        return ra[: len(rb)] == rb
    a_is_repo = isinstance(a, str) and a.startswith("repo:")
    b_is_repo = isinstance(b, str) and b.startswith("repo:")
    if a_is_repo and b_is_path:
        return a[len("repo:"):] == _path_token_repo(b)
    if b_is_repo and a_is_path:
        return b[len("repo:"):] == _path_token_repo(a)
    return a == b


def _locked_tokens_blocking_item(
    item: dict[str, Any], locked_scopes: dict[str, Any] | None
) -> list[str]:
    """Locked-scope tokens that overlap this item's scope (empty if none).

    Mirrors session-task's helper. A "lock" is a token key in queue.json's
    ``locked_scopes`` map; an item is parked when ANY of its scope tokens
    overlaps ANY locked token, using ``_tokens_overlap`` semantics.
    """
    if not locked_scopes:
        return []
    item_scope = item.get("scope") or []
    blockers: list[str] = []
    for tok in locked_scopes.keys():
        for it_tok in item_scope:
            if _tokens_overlap(it_tok, tok):
                blockers.append(tok)
                break
    return blockers


def _iter_dep_ids(item: dict[str, Any]) -> list[str]:
    """Return the queue ids ``item`` depends on, deduplicated, stable order.

    Mirrors session-task's ``_iter_dep_ids``. Combines two encodings:

      * ``task:<id>`` scope tokens — canonical surface since 2026-05-08.
      * ``depends_on: [...]`` legacy field — older queue.json files; the
        session-task read-time migration usually translates these into
        task: scope tokens, but we honor either for back-compat.

    Both are unioned: either source blocks readiness. Without this, the
    SPA computed ``ready_now`` only off ``depends_on`` and rendered the
    READY badge on items whose dep was encoded as a ``task:`` scope token
    (Bug q-2026-05-17-87b5: false READY while q-2026-05-17-ad86 still
    running).
    """
    seen: set[str] = set()
    out: list[str] = []
    for tok in (item.get("scope") or []):
        target = _task_token_target(tok)
        if target and target not in seen:
            seen.add(target)
            out.append(target)
    for d in (item.get("depends_on") or []):
        if isinstance(d, str) and d and d not in seen:
            seen.add(d)
            out.append(d)
    return out


def _has_dep_cycle(items: list[dict[str, Any]], root_id: str) -> bool:
    """Detect a dependency cycle reachable from ``root_id``.

    Mirrors session-task's ``_has_dep_cycle`` (iterative DFS, lazy at read
    time). Used by ``_compute_ready_now`` so the SPA's READY badge flips
    False the moment a cycle is reachable, matching the dispatcher's
    spawn-gate behavior. Walks deps from BOTH ``task:<id>`` scope tokens
    and the legacy ``depends_on`` field (see ``_iter_dep_ids``).
    """
    by_id = {it.get("id"): it for it in items if isinstance(it.get("id"), str)}
    visited: set[str] = set()
    on_path: set[str] = set()
    walk: list[tuple[str, Any]] = [
        (root_id, iter(_iter_dep_ids(by_id.get(root_id, {}))))
    ]
    on_path.add(root_id)
    while walk:
        _node, child_iter = walk[-1]
        try:
            child = next(child_iter)
        except StopIteration:
            popped, _ = walk.pop()
            on_path.discard(popped)
            visited.add(popped)
            continue
        if not isinstance(child, str):
            continue
        if child in on_path:
            return True
        if child in visited:
            continue
        child_item = by_id.get(child)
        if child_item is None:
            visited.add(child)
            continue
        on_path.add(child)
        walk.append((child, iter(_iter_dep_ids(child_item))))
    return False


def _compute_ready_now(
    items: list[dict[str, Any]],
    item: dict[str, Any],
    locked_scopes: dict[str, Any] | None = None,
) -> bool:
    """Backend-authoritative ``ready_now`` for a queue item.

    Mirrors ``_item_is_ready`` in
    ``~/repos/claude-watch/tools/session-task/session-task`` byte-for-byte.
    Kept in lockstep so the SPA's READY badge agrees with the dispatcher's
    spawn-gate decision (Bug q-1b89: SPA was using FIFO-only ``group_head``
    which ignored ``depends_on``).

    Predicate:
      1. status == "pending"
      2. no operator scope lock (``queue lock``) overlaps the item's scope
      3. item is the head of its serialization group (oldest pending in
         the group, no running peers)
      4. every entry in ``depends_on`` resolves to an item with
         status == "done"; missing/abandoned/cycle = permanent block
    """
    if item.get("status") != "pending":
        return False
    # Manual scope lock (operator ``queue lock <scope>``). A pending item whose
    # scope overlaps a locked token is PARKED and NOT ready — mirrors the
    # first gate in session-task's ``_item_is_ready``. Must precede the
    # group-head / deps checks so a locked item never reports ready even when
    # it is otherwise spawnable.
    if _locked_tokens_blocking_item(item, locked_scopes):
        return False
    group_id = item.get("group_id")
    members = [
        it
        for it in items
        if it.get("group_id") == group_id
        and it.get("status") in ("pending", "running")
    ]
    if not members:
        return False
    if any(m.get("status") == "running" for m in members):
        return False

    # Group head: oldest pending by (priority asc, created_at asc). 1 =
    # highest priority, so a LOWER priority number sorts first -- this must
    # match the pending-section display sort below (`priority asc`), and
    # session-task's own `_sort_key` (the canonical implementation).
    def _sort_key(m: dict[str, Any]) -> tuple[int, str]:
        try:
            prio = int(m.get("priority", 5))
        except (TypeError, ValueError):
            prio = 5
        return (prio, str(m.get("created_at", "")))

    pending_members = [m for m in members if m.get("status") == "pending"]
    if not pending_members:
        return False
    head = sorted(pending_members, key=_sort_key)[0]
    if head.get("id") != item.get("id"):
        return False

    # Explicit dep edges. Reads from BOTH the legacy ``depends_on`` field
    # AND ``task:<id>`` scope tokens (the canonical encoding since
    # 2026-05-08). Either source blocks readiness — must match
    # session-task's ``_item_is_ready`` byte-for-byte.
    deps = _iter_dep_ids(item)
    if deps:
        if _has_dep_cycle(items, item.get("id", "")):
            return False
        items_by_id = {
            it.get("id"): it for it in items if isinstance(it.get("id"), str)
        }
        for dep_id in deps:
            dep = items_by_id.get(dep_id)
            if dep is None:
                return False
            if dep.get("status") != "done":
                return False
    return True


# ---------------------------------------------------------------------------
# Waiting-item classification (Blocked / Waiting on others / Scheduled)
# ---------------------------------------------------------------------------
# Only work stuck on OUR OWN pipeline is "blocked" (red, header count). A wait
# on a person/vendor, or on a far-future date, is healthy parking.
WAIT_CLASSES: tuple[str, ...] = ("blocked", "external", "scheduled")
# Wait kinds that mean "our own machinery has not finished".
_OWN_WAIT_KINDS = frozenset(
    {"workload", "ci", "train", "hostjob", "pr", "queue", "coordinator"}
)
# Waits whose resolution is a person replying.
_EXTERNAL_WAIT_KINDS = frozenset({"reply"})
# A deadline at least this far away means a scheduled recheck, not a stall.
SCHEDULED_DEADLINE_DAYS = 7
# event:<tag> refs, matched on the tag. Order: scheduled, own, else external.
_SCHEDULED_EVENT_RE = re.compile(
    r"(release|recheck|re-check|revisit|scheduled|reminder|\d{4}-\d{2}-\d{2})",
    re.IGNORECASE,
)
_OWN_EVENT_RE = re.compile(
    r"^(train|ci|workload|hostjob|queue|build|deploy|promote|torrent)",
    re.IGNORECASE,
)


def _wait_class(item: dict[str, Any], now: datetime | None = None) -> str:
    """Classify a waiting/blocked item: ``blocked`` | ``external`` | ``scheduled``.

    Precedence: explicit ``wait_class`` field (set via
    ``session-task queue wait --class``) > status ``blocked`` / coordinator
    ack > far-future deadline (scheduled) > wait kind > event tag pattern.
    Unknown event tags default to ``external`` (not alarming).
    """
    explicit = str(item.get("wait_class") or "").strip().lower()
    if explicit in WAIT_CLASSES:
        return explicit
    if item.get("status") != "waiting":
        return "blocked"
    w = item.get("wait_on") or {}
    kind = str(w.get("kind") or "").lower()
    ref = str(w.get("ref") or "")
    if kind == "coordinator":
        return "blocked"
    dl = _parse_iso(item.get("wait_deadline"))
    if dl is not None:
        ref_now = now or datetime.now(timezone.utc)
        if dl.tzinfo is None:
            dl = dl.replace(tzinfo=timezone.utc)
        if (dl - ref_now).total_seconds() >= SCHEDULED_DEADLINE_DAYS * 86400:
            return "scheduled"
    if kind in _OWN_WAIT_KINDS:
        return "blocked"
    if kind in _EXTERNAL_WAIT_KINDS:
        return "external"
    if kind == "event":
        if _SCHEDULED_EVENT_RE.search(ref):
            return "scheduled"
        if _OWN_EVENT_RE.search(ref):
            return "blocked"
        return "external"
    return "blocked"


def _waiting_reason(item: dict[str, Any]) -> str:
    """Human text for a `waiting` item (shown where a block reason would be)."""
    w = item.get("wait_on") or {}
    if w.get("kind") == "coordinator":
        msg = (
            "Agent finished; this completion is UNACKED. Ack with "
            "`session-task queue done <id>` or `session-task queue wait <id> "
            "--on <kind:ref>`."
        )
        tail = ((item.get("pending_completion") or {}).get("message_tail") or "").strip()
        if tail:
            msg += "\n\nAgent's final message:\n" + tail[-600:]
        return msg
    msg = f"Waiting on {w.get('kind')}:{w.get('ref')}"
    if item.get("wait_deadline"):
        msg += f" (deadline {item['wait_deadline']})"
    if item.get("wait_note"):
        msg += f"\n{item['wait_note']}"
    return msg


def _badge_label(item: dict[str, Any], status: str) -> str:
    """Badge text for the blocked-section card: 'blocked' or 'waiting on X'."""
    if status != "waiting":
        return "blocked"
    w = item.get("wait_on") or {}
    if w.get("kind") == "coordinator":
        return "agent finished - awaiting ack"
    ref = str(w.get("ref", ""))
    if len(ref) > 40:
        ref = ref[:37] + "..."
    return f"waiting on {w.get('kind')}:{ref}"


def _is_ci_item(item: dict[str, Any]) -> bool:
    return isinstance(item, dict) and item.get("kind") == "ci"


def _ci_view(item: dict[str, Any]) -> dict[str, Any]:
    """The renderable subset of a passive CI row (`item["ci"]`)."""
    ci = item.get("ci") if isinstance(item.get("ci"), dict) else {}
    out = {
        k: str(ci.get(k) or "")
        for k in ("provider", "repo", "run", "job", "status", "outcome",
                  "url", "branch", "sha", "parent", "last_synced", "pr_url")
    }
    prov = out["provider"].lower()
    out["provider_label"] = {
        "github": "GitHub Actions",
        "gitea": "Gitea Actions",
    }.get(prov, f"{out['provider']} CI" if out["provider"] else "CI")
    out["owner"] = str(item.get("owner") or "")
    out["reaper"] = str(item.get("created_by") or "ci-sync")
    # Only http(s) links are rendered as links (the row text is operator /
    # syncer supplied; never emit javascript: URLs into an href).
    for _k in ("url", "pr_url"):
        if out[_k] and not re.match(r"^https?://", out[_k], re.I):
            out[_k] = ""
    if not out["owner"]:
        out["owner"] = f"{out['reaper']} syncer ({out['provider'] or '?'})"
    return out


def _shape(
    item: dict[str, Any],
    now: datetime,
    agent_by_qid: dict[str, dict[str, Any]],
    items: list[dict[str, Any]] | None = None,
    bindings: dict[str, str] | None = None,
    owner_bindings: dict[str, str] | None = None,
    locked_scopes: dict[str, Any] | None = None,
    agent_stats_by_qid: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    status = item.get("status", "unknown")
    # Normalize to a non-empty string. A missing / null / non-string status is
    # itself an "unrecognised status" and must route to the fallback section
    # rather than silently comparing unequal to every branch below and
    # vanishing (that is the exact failure this file is being fixed for).
    if not isinstance(status, str) or not status.strip():
        status = "unknown"
    # Hostjob status reconciliation. A hostjob-bound item stuck `running` in
    # queue.json (the reaper's fail-soft done/abandon flip never landed, or a
    # later `hostjob clean` removed the terminal state dir) must render by its
    # AUTHORITATIVE status.json state — the same source `hostjob list` reads —
    # not the stale queue status. Otherwise finished hostjobs show forever in
    # the running column (Andrew, botchat #1527). We only ever DEMOTE a
    # `running` item to a terminal state; we never promote in the other
    # direction. `is_reconciled_hostjob` records that we overrode the queue
    # status so the front-end / consumers can tell. See
    # ``_hostjob_effective_terminal``.
    reconciled_hostjob_exit = ""
    is_reconciled_hostjob = False
    reconciled_errored_hostjob = False
    if status == "running":
        _hj_label = _extract_hostjob_label(item.get("scope") or [])
        if _hj_label:
            _hj_started = _parse_iso(
                item.get("registered_at") or item.get("started_at")
            )
            _hj_age = (now - _hj_started).total_seconds() if _hj_started else None
            _eff = _hostjob_effective_terminal(_hj_label, _hj_age)
            if _eff is not None:
                status = _eff["status"]
                is_reconciled_hostjob = True
                reconciled_errored_hostjob = bool(_eff.get("errored"))
                reconciled_hostjob_exit = _eff.get("exit_code", "")
    # Hostjob PROMOTE (mirror of the demote above, opposite direction). A
    # hostjob whose queue row is still ``pending`` -- a launch that lost the
    # scope-claiming ``queue register`` race, or one run with ``--no-queue`` --
    # can already have a LIVE worker. Left as-is it renders in the pending
    # backlog as a spawn-able item (nonsensical "force start"), is not tailed as
    # a hostjob, and its "abandon" wouldn't kill the worker. Consult the
    # authoritative status.json (same source as the demote / ``hostjob list``)
    # and, when the runner EXPLICITLY reports the worker running, render it
    # exactly like a registered running hostjob: RUNNING section, tailable, real
    # Stop button. We only ever promote on an explicit ``running``; a terminal
    # or absent status.json leaves the pending row for the reaper's own flip.
    _promoted_started_iso = ""
    if status == "pending":
        _hj_label = _extract_hostjob_label(item.get("scope") or [])
        if _hj_label:
            _hj_st = _read_hostjob_status(_hj_label)
            if _hj_st is not None and _hj_st.get("status") == "running":
                status = "running"
                is_reconciled_hostjob = True
                _ts = _hj_st.get("started_at")
                if isinstance(_ts, (int, float)):
                    _promoted_started_iso = datetime.fromtimestamp(
                        _ts, timezone.utc
                    ).isoformat()
    # Hostjob REVIVE. A hostjob whose queue row was closed (done / abandoned /
    # quarantined) while its worker is still alive -- e.g. a reconcile sweep
    # that could not see the runner state dir and inferred "finished" -- would
    # otherwise drop into the time-capped terminal sections and vanish while the
    # process keeps running. When the runner's status.json EXPLICITLY reports
    # ``running`` AND names THIS queue item as its owner (so an older row of a
    # re-used label is never revived), render the row as RUNNING and expose the
    # stored queue status in ``hostjob_queue_status`` so the UI can flag it.
    hostjob_queue_status = ""
    if status in ("done", "abandoned", "quarantined"):
        _hj_label = _extract_hostjob_label(item.get("scope") or [])
        if _hj_label:
            _hj_st = _read_hostjob_status(_hj_label)
            if (
                _hj_st is not None
                and _hj_st.get("status") == "running"
                and item.get("id")
                and _hj_st.get("queue_id") == item.get("id")
            ):
                hostjob_queue_status = status
                status = "running"
                is_reconciled_hostjob = True
                _ts = _hj_st.get("started_at")
                if isinstance(_ts, (int, float)):
                    _promoted_started_iso = datetime.fromtimestamp(
                        _ts, timezone.utc
                    ).isoformat()
    created = _parse_iso(item.get("created_at"))
    started = _parse_iso(
        item.get("registered_at") or item.get("started_at") or _promoted_started_iso
    )
    completed = _parse_iso(item.get("completed_at"))
    abandoned = _parse_iso(item.get("abandoned_at"))

    blocked_at = _parse_iso(item.get("blocked_at"))
    # `wedged_at` / `quarantined_at` are stamped by `session-task queue wedge`
    # and by the quarantining branch of `queue abandon`. Both are PRESERVED on
    # the row after recovery (unwedge / quarantine release) for post-mortem, so
    # they are only ever read while the item is actually in that status.
    wedged_at = _parse_iso(item.get("wedged_at"))
    quarantined_at = _parse_iso(item.get("quarantined_at"))

    # Pick the most-relevant "age anchor" for the visible age string.
    if status == "running" and started:
        age_anchor = started
        age_label = "running"
    elif status == "wedged" and wedged_at:
        age_anchor = wedged_at
        age_label = "wedged"
    elif status == "quarantined" and quarantined_at:
        age_anchor = quarantined_at
        age_label = "quarantined"
    elif status == "blocked" and blocked_at:
        age_anchor = blocked_at
        age_label = "blocked"
    elif status == "waiting" and _parse_iso(item.get("waiting_at")):
        age_anchor = _parse_iso(item.get("waiting_at"))
        age_label = "waiting"
    elif status == "pending" and created:
        age_anchor = created
        age_label = "pending"
    elif status == "done" and completed:
        age_anchor = completed
        age_label = "done"
    elif status == "abandoned" and abandoned:
        age_anchor = abandoned
        age_label = "abandoned"
    elif created:
        age_anchor = created
        age_label = "created"
    else:
        age_anchor = None
        age_label = ""

    age_secs = (now - age_anchor).total_seconds() if age_anchor else None

    summary = item.get("summary") or item.get("description") or "(no summary)"
    summary = summary[:200]

    # depends_on — list of queue ids this item is blocked on. Surfaces
    # BOTH encodings (see ``_iter_dep_ids``):
    #   * ``task:<id>`` scope tokens (canonical since 2026-05-08)
    #   * ``depends_on: [...]`` legacy field
    # Surfacing only the legacy field caused Bug q-2026-05-17-87b5 — the
    # template hid the dep-chain badge (and the ready-badge gate was
    # short-circuiting through the legacy field too).
    depends_on = _iter_dep_ids(item)

    # depends_on_status — per-edge resolution so the SPA can render
    # the dep chip with its target's current state ("done" deps fade,
    # "running" deps highlight, "missing" deps red-flag the chain).
    # ``items`` may be None during legacy callers that haven't been
    # ported to pass the full list — we degrade gracefully to bare ids.
    depends_on_status: list[dict[str, str]] = []
    if items is not None and depends_on:
        items_by_id = {
            it.get("id"): it for it in items if isinstance(it.get("id"), str)
        }
        for dep_id in depends_on:
            target = items_by_id.get(dep_id)
            depends_on_status.append(
                {
                    "id": dep_id,
                    "status": target.get("status", "missing")
                    if isinstance(target, dict)
                    else "missing",
                }
            )

    # Archive presence: the queue.json field `log_archive_path` is the
    # relative filename inside QUEUE_LOG_ARCHIVE_DIR. Two shapes today:
    #   * ``q-XXX.jsonl``         — subagent transcript (agent items)
    #   * ``q-XXX.workload.txt``  — workload stdout (workload items)
    # Surface it to the front-end as a boolean ``has_archive`` so the
    # View-log button can render conditionally without the template
    # needing to know paths. The actual fetch goes through
    # ``GET /api/queue/<id>/archive`` — we never expose the raw
    # filesystem path.
    raw_archive = item.get("log_archive_path")
    has_archive = False
    # The archived AGENT transcript (``.jsonl`` only — a workload's stdout
    # carries no model), for the model lookup at the bottom of this
    # function. Same path-traversal guard the /meta endpoint applies before
    # reading an archive: the filename is a bare basename or nothing.
    model_archive_path: Path | None = None
    if isinstance(raw_archive, str) and (
        raw_archive.endswith(".jsonl") or raw_archive.endswith(".workload.txt")
    ):
        archive_path = os.path.join(QUEUE_LOG_ARCHIVE_DIR, raw_archive)
        try:
            has_archive = os.path.isfile(archive_path)
        except OSError:
            has_archive = False
        if (
            has_archive
            and raw_archive.endswith(".jsonl")
            and "/" not in raw_archive
            and ".." not in raw_archive
        ):
            model_archive_path = Path(archive_path)

    # Manual scope-lock state. A pending item whose scope overlaps an
    # operator-declared locked scope (``session-task queue lock <scope>``) is
    # PARKED, not ready — the dispatcher's spawn-gate refuses it. We surface
    # that as a distinct LOCKED state so the card stops mislabeling it READY +
    # FORCE START (Andrew #4430/#4432). ``lock_blockers`` are the locked tokens
    # that overlap; ``lock_reason`` joins the operator's per-lock reasons;
    # ``unlock_commands`` are the copyable ``queue unlock`` commands (one per
    # blocking token) — consistent with the copy-not-click treatment the
    # WEDGED / QUARANTINED exits use for state transitions.
    lock_blockers = (
        _locked_tokens_blocking_item(item, locked_scopes)
        if status == "pending"
        else []
    )
    locked = bool(lock_blockers)
    lock_reasons: list[str] = []
    unlock_commands: list[str] = []
    for tok in lock_blockers:
        meta = (locked_scopes or {}).get(tok) or {}
        reason = ""
        if isinstance(meta, dict):
            reason = (meta.get("reason") or "").strip()
        if reason:
            lock_reasons.append(f"{tok}: {reason}")
        unlock_commands.append(f"session-task queue unlock {tok}")
    lock_reason = " · ".join(lock_reasons)

    shaped = {
        "id": item.get("id", ""),
        "summary": summary,
        # Full agent prompt — passed verbatim to `session-task queue add`
        # as the first positional. Surfaced on every card (collapsed by
        # default) so the "what was this agent told to do?" answer is
        # always one click away regardless of state.
        "description": item.get("description", "") or "",
        "scope": item.get("scope") or [],
        "group_id": item.get("group_id", ""),
        "group_head": bool(item.get("group_head")),
        # Backend-authoritative: True when this item is the head of its
        # group AND every depends_on edge resolves to a `done` item AND
        # no peer is running. Computed here (not read off queue.json)
        # because session-task only persists `group_head` — the
        # dependency check is read-time / lazy.
        "ready_now": _compute_ready_now(items, item, locked_scopes) if items is not None else False,
        "status": status,
        "priority": item.get("priority", ""),
        "created_by": item.get("created_by", ""),
        "abandon_reason": item.get("abandon_reason", ""),
        "block_reason": (
            item.get("block_reason", "") if status != "waiting"
            else _waiting_reason(item)
        ),
        "badge_label": _badge_label(item, status),
        # Wait classification (blocked|external|scheduled) + the plain
        # wait_on ref / note the card shows. Empty for non-wait rows.
        "wait_class": (
            _wait_class(item, now) if status in ("waiting", "blocked") else ""
        ),
        "wait_ref": (
            "{}:{}".format(
                (item.get("wait_on") or {}).get("kind", ""),
                (item.get("wait_on") or {}).get("ref", ""),
            )
            if status == "waiting"
            and (item.get("wait_on") or {}).get("kind") not in (None, "coordinator")
            else ""
        ),
        "wait_note": (item.get("wait_note") or "") if status == "waiting" else "",
        "wait_deadline_iso": (
            (item.get("wait_deadline") or "") if status == "waiting" else ""
        ),
        # Manual scope-lock (``queue lock``) state. ``locked`` gates the
        # LOCKED badge + suppresses the READY badge / demotes FORCE START in
        # the pending card. ``lock_blockers`` are the overlapping locked
        # tokens, ``lock_reason`` the operator's joined reasons, and
        # ``unlock_commands`` the copyable ``queue unlock`` commands. Empty /
        # False for any non-pending or non-locked item.
        "locked": locked,
        "lock_blockers": lock_blockers,
        "lock_reason": lock_reason,
        "unlock_commands": unlock_commands,
        # Why the item is wedged / quarantined. Both are operator- (or
        # reaper-) supplied free text and are the ONLY record of why the row
        # is parked in a scope-holding state, so they render on the card the
        # same way `blocker:` / `reason:` already do.
        "wedged_reason": item.get("wedged_reason", "") or "",
        "quarantine_reason": item.get("quarantine_reason", "") or "",
        # The status the item held when it was quarantined ("running" or
        # "wedged"). Surfaced so the operator can tell a quarantined healthy
        # runner from a quarantined wedge without opening the CLI.
        "quarantined_from": item.get("quarantined_from", "") or "",
        "depends_on": depends_on,
        "depends_on_status": depends_on_status,
        "created_at_iso": item.get("created_at", ""),
        "started_at_iso": (
            item.get("registered_at")
            or item.get("started_at")
            or _promoted_started_iso
        ),
        "completed_at_iso": item.get("completed_at", ""),
        "abandoned_at_iso": item.get("abandoned_at", ""),
        "blocked_at_iso": item.get("blocked_at", ""),
        "wedged_at_iso": item.get("wedged_at", "") or "",
        "quarantined_at_iso": item.get("quarantined_at", "") or "",
        "age": _humanize_age(age_secs),
        "age_label": age_label,
        "age_seconds": age_secs,
        # Epoch (unix seconds, or None) the visible age is measured FROM (the
        # age_anchor). Drives the client-side live-ticking relative-age token
        # (relative timestamps re-rendered on clock ticks, via UI): the
        # server-rendered `age` string stays the no-JS fallback; a 1s interval
        # rewrites it in place from (now - age_epoch). Mirrors _humanize_age.
        "age_epoch": age_anchor.timestamp() if age_anchor else None,
        "has_archive": has_archive,
        # True only for done cards synthesized from the completed-tasks
        # archive (no live queue.json entry). Live items are always False.
        "from_archive": False,
    }

    is_ci = _is_ci_item(item)
    shaped["kind"] = "ci" if is_ci else ""
    shaped["ci"] = _ci_view(item) if is_ci else None
    shaped["ci_parent"] = (shaped["ci"] or {}).get("parent", "") if is_ci else ""
    if is_ci and status == "running":
        # Passive external row: no agent, owner, heartbeat or subagent tree.
        # An empty owner keeps it out of the orphan tally (`alive is False`)
        # and off the orphan badge.
        shaped["owner"] = _classify_owner(item, now, agent_by_qid, owner_bindings)
        shaped["is_starting"] = False
        shaped["agent_stats"] = None
        shaped["subagents"] = []
    elif status == "running":
        owner = _classify_owner(item, now, agent_by_qid, owner_bindings)
        shaped["owner"] = owner
        # Surface STARTING as a top-level boolean for the template +
        # API consumers. STARTING items count as running for the
        # totals (queue.json says they're running), but render with
        # a distinct pill + suppress orphan badging during the window.
        shaped["is_starting"] = bool(owner.get("is_starting"))
        # Live per-agent counters (tool calls / tokens) joined by queue id from
        # the agent-stats snapshot. None when the feature is off, the file is
        # absent or STALE, or no live agent carries this queue id — the
        # template / refresh.js render nothing in all four cases.
        shaped["agent_stats"] = (agent_stats_by_qid or {}).get(
            item.get("id", "")
        )
        # Nested subagent tree -- for running items with a known owner
        # agent, resolve the owner's parent main-loop session, enumerate
        # the session's subagent transcripts, then build the REAL tree via
        # the authoritative agent_id -> queue_id bindings. See
        # ``_build_subagent_tree`` for the attribution rules (drop the
        # self-nested owner, nest genuine spawn descendants, render NOTHING
        # for agents we cannot attribute rather than guessing). The dir walk
        # is cheap (running items are few) and fail-soft.
        session_subagents: list[dict[str, Any]] = []
        parent_map: dict[str, str] = {}
        owner_agent_id = owner.get("agent_id") or ""
        if owner_agent_id:
            session_id = _session_id_for_subagent(owner_agent_id)
            if session_id:
                session_subagents = _list_session_subagents(session_id)
                # Real spawn hierarchy (child -> parent) reconstructed from
                # the transcripts' Agent/Task launch records. Distinguishes a
                # nested spawn-child from a co-bound peer (no spawn edge).
                parent_map = _session_subagent_parent_map(session_id)
        iid = item.get("id", "")
        # Bindings map is loaded once per render pass and threaded in; load
        # lazily here for legacy callers that don't pass it (e.g. the /meta
        # endpoint can pass None and we read the file directly).
        bmap = bindings if bindings is not None else _load_agent_queue_bindings()
        shaped["subagents"] = _build_subagent_tree(
            iid, owner_agent_id, session_subagents, bmap, parent_map
        )
    else:
        shaped["is_starting"] = False
        shaped["subagents"] = []
    # Workload label — derived from scope. Items created by `workload run`
    # have a scope entry of the form `workload:<label>`. Surface the bare
    # label so the front-end can render `data-log-mode="workload"` on
    # running items (the live-log endpoint dispatches on this).
    shaped["workload_label"] = _extract_workload_label(shaped["scope"])
    # Hostjob label — derived from scope. Items created by the `hostjob`
    # runner carry a scope entry `hostjob:<label>`. Surface the bare label
    # so the front-end / live-log endpoint can dispatch on it, mirroring
    # the workload path above.
    shaped["hostjob_label"] = _extract_hostjob_label(shaped["scope"])
    # WHETHER THIS ROW HAS A LOG THAT CAN BE TAILED RIGHT NOW, and which
    # kind. This is deliberately NARROWER than the `data-log-mode` the cards
    # carry: every running card is clickable (a starting item opens the modal
    # in a polling state and waits for its agent's first write), but an item
    # with nothing to read yet must NOT get a multitail pane — an empty pane
    # is worse than no pane, because it costs a slice of the viewport and one
    # of the browser's few concurrent connections to say nothing.
    #
    #   "hostjob"   tail <HOSTJOB_LOG_DIR>/<label>/log        (plain text)
    #   "workload"  tail <WORKLOAD_LOG_DIR>/<label>.output    (plain text)
    #   "live"      tail the owning agent's transcript JSONL
    #   ""          nothing to tail: a `starting` item whose agent has not
    #               written yet, an item whose owner we cannot identify, or
    #               any non-running status.
    #
    # Precedence matches `_tail`-dispatch in /api/queue/<qid>/stream
    # (hostjob before workload before agent) so the flag can never claim a
    # mode the stream endpoint would not actually serve.
    live_log_mode = ""
    if is_ci:
        # Open CI rows tail through the operator's log command; with none
        # configured there is nothing to read, so no pane.
        if status == "running" and CI_LOG_CMD:
            live_log_mode = "ci"
    elif status == "running":
        if shaped["hostjob_label"]:
            live_log_mode = "hostjob"
        elif shaped["workload_label"]:
            live_log_mode = "workload"
        elif (shaped.get("owner") or {}).get("agent_id"):
            # An owner record exists, so a transcript exists — including for
            # an ORPHANED item (alive == False). The agent is gone but what it
            # wrote is still the log for this item, and it is usually exactly
            # what the operator wants to read.
            live_log_mode = "live"
    shaped["live_log_mode"] = live_log_mode
    # WHICH MODEL ran this item — resolved from the transcript (archived for
    # finished items, live for running ones) by the same ``_resolve_item_model``
    # the /meta endpoint uses, so the list row and the detail modal can never
    # disagree. Surfaced on EVERY row (not just running ones) because the
    # operator's question — "what ran this?" — is asked of done and abandoned
    # work at least as often (Andrew's compact-mode screenshot: the row showed
    # id / priority / tokens / age / creator and no model anywhere).
    #
    #   ``model``       the raw id as recorded ("claude-opus-5"), for the
    #                   hover title.
    #   ``model_label`` the short chip text: the family shorthand ("opus",
    #                   "sonnet", ...) when the id is recognised, else the raw
    #                   id verbatim — we never invent a label we can't back up.
    #
    # BOTH are "" when no model is attributable: workload / hostjob items ran
    # no model at all, pending items have not run yet, and an agent item whose
    # transcript has been rotated away has no truthful answer. Absent is
    # rendered as ABSENT by both renderers (no chip) — never "unknown".
    _item_model = _resolve_item_model(item, shaped, model_archive_path)
    shaped["model"] = _item_model or ""
    shaped["model_label"] = (
        (_model_family(_item_model) or _item_model) if _item_model else ""
    )

    # Errored-hostjob recovery. An `abandoned` item that the hostjob reaper
    # flipped on a NON-ZERO worker exit is a FAILURE, not an operator
    # cancel — surface that distinctly so it (a) reads as errored in the UI
    # and (b) gets pinned ahead of genuine cancels in the abandoned bucket
    # (see `_build_state`). We gate on the `hostjob exit <N>` reason rather
    # than merely `hostjob_label` so an operator who manually cancels a
    # running hostjob (a real abandon, blank/other reason) still reads as
    # abandoned.
    shaped["is_errored_hostjob"] = False
    shaped["hostjob_exit_code"] = ""
    # Surface whether the status shown was reconciled from the hostjob's own
    # status.json (i.e. the queue said `running` but the job had finished).
    shaped["is_reconciled_hostjob"] = is_reconciled_hostjob
    # Non-empty when the stored queue status was overridden because the worker
    # is still alive (see "Hostjob REVIVE" above).
    shaped["hostjob_queue_status"] = hostjob_queue_status
    if status == "abandoned" and shaped["hostjob_label"]:
        m = _HOSTJOB_EXIT_RE.match((shaped["abandon_reason"] or "").strip())
        if m and m.group(1) != "0":
            shaped["is_errored_hostjob"] = True
            shaped["hostjob_exit_code"] = m.group(1)
    # A running item reconciled to a terminal state via status.json won't have
    # an `abandon_reason` to parse, so carry the exit-code / errored flag from
    # the reconciliation directly.
    if is_reconciled_hostjob:
        shaped["hostjob_exit_code"] = reconciled_hostjob_exit
        if reconciled_errored_hostjob:
            shaped["is_errored_hostjob"] = True
    return shaped


def _extract_workload_label(scope: list[Any]) -> str:
    """Return the workload label encoded in a queue item's scope, or "".

    `workload run <label>` creates a queue item with scope
    `["workload:<label>"]`. We only honor the first match — items aren't
    expected to be bound to more than one workload, and a multi-binding
    would be a bug elsewhere we don't want to silently paper over here.
    """
    if not isinstance(scope, list):
        return ""
    for s in scope:
        if isinstance(s, str) and s.startswith("workload:"):
            label = s[len("workload:") :]
            if _WORKLOAD_LABEL_RE.match(label):
                return label
    return ""


def _extract_hostjob_label(scope: list[Any]) -> str:
    """Return the hostjob label encoded in a queue item's scope, or "".

    Parallel to ``_extract_workload_label``: the ``hostjob`` runner
    (`examples/compose/bin/hostjob`) creates a queue item with scope
    ``["hostjob:<label>"]``. Only the first match is honored — an item
    bound to more than one hostjob would be a bug elsewhere we don't
    silently paper over here. Reuses the shared ``_WORKLOAD_LABEL_RE``
    path-traversal guard.
    """
    if not isinstance(scope, list):
        return ""
    for s in scope:
        if isinstance(s, str) and s.startswith("hostjob:"):
            label = s[len("hostjob:") :]
            if _WORKLOAD_LABEL_RE.match(label):
                return label
    return ""


def _read_hostjob_status(label: str) -> dict[str, Any] | None:
    """Read a hostjob's authoritative ``status.json`` (the same file
    ``hostjob list`` reads), or ``None`` when it is absent / unreadable /
    malformed. Fail-soft: never raises."""
    if not label:
        return None
    sp = Path(HOSTJOB_LOG_DIR) / label / "status.json"
    try:
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return None
    return st if isinstance(st, dict) else None


def _hostjob_broker_stop(label: str) -> dict[str, Any]:
    """SIGTERM/SIGKILL a hostjob worker by asking the host-side broker.

    THE point of this function: session-task ``queue abandon`` only flips the
    queue ROW -- it does NOT kill anything. A hostjob has no owning agent and no
    obligations gate, so an abandoned/stopped hostjob row would otherwise leave
    its worker running forever (Andrew #8650/#8667). The minisite runs in a
    container and cannot ``os.kill()`` a host pid (different PID namespace), so
    it POSTs to the ``hostjob broker`` -- a host-side singleton in the host PID
    namespace (the same broker the live-tail subscribes to over
    ``host.docker.internal``) -- which calls ``hostjob``'s own ``_stop_one``.

    Returns a small result dict ``{"reached", "ok", ...}``; NEVER raises. When
    the broker is unreachable we report ``reached=False`` and let the caller
    still flip the queue row -- an honest "row abandoned, worker MAY still be
    live" beats refusing the whole operation.
    """
    url = (
        HOSTJOB_BROKER_URL.rstrip("/")
        + "/stop/"
        + label
        + "?grace="
        + str(HOSTJOB_STOP_GRACE_SECONDS)
    )
    req = urllib.request.Request(url, method="POST", data=b"")
    try:
        resp = urllib.request.urlopen(req, timeout=HOSTJOB_STOP_GRACE_SECONDS + 5)
        raw = resp.read().decode("utf-8", "replace")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw}
        return {"reached": True, "ok": bool(body.get("ok")), "detail": body}
    except urllib.error.HTTPError as exc:
        try:
            detail = exc.read().decode("utf-8", "replace")
        except Exception:
            detail = ""
        return {
            "reached": True,
            "ok": False,
            "error": "broker HTTP %s" % exc.code,
            "detail": detail,
        }
    except Exception as exc:
        return {"reached": False, "ok": False, "error": repr(exc)}


def _hostjob_effective_terminal(
    label: str, running_age_seconds: float | None
) -> dict[str, Any] | None:
    """Consult a hostjob's own status.json to detect that a queue item still
    marked ``running`` has in fact FINISHED.

    The ``hostjob`` runner (`examples/compose/bin/hostjob`) records the
    authoritative lifecycle in ``<HOSTJOB_LOG_DIR>/<label>/status.json`` — the
    same file ``hostjob list`` reads to print ``done rc=N``. The reaper's flip
    of the bound queue item to done/abandon on worker exit is only fail-soft,
    so a dropped flip (or a later ``hostjob clean`` that removes the terminal
    state dir) leaves the queue row stuck ``running`` forever and the minisite
    renders it in the running column indefinitely. This helper recovers the
    real terminal state at render time, mirroring the errored-hostjob recovery.

    Returns ``None`` to KEEP the queue's ``running`` status — the job is still
    running, or we cannot safely tell. Otherwise returns the corrected effective
    status:

        {"status": "done", "exit_code": "0"}                        # rc == 0
        {"status": "abandoned", "errored": True, "exit_code": "N"}  # rc != 0 / crashed / unknown

    Cross-container note: the minisite runs in a DIFFERENT PID namespace than
    the host worker, so a recorded host pid is meaningless here — we deliberately
    do NOT probe pid liveness. We rely only on status.json's EXPLICIT terminal
    state, plus a cleaned (absent) state dir gated by the STARTING window so a
    just-launched job — whose status.json lands a beat after the queue row
    registers — is never mis-flipped. Fail-soft: any unexpected shape returns
    ``None`` (keep running) rather than fabricating a terminal state.
    """
    if not label:
        return None
    sp = Path(HOSTJOB_LOG_DIR) / label / "status.json"
    try:
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            st = json.load(f)
    except FileNotFoundError:
        # No status.json for this label. TWO very different causes we MUST
        # distinguish before fabricating a terminal state:
        #   (a) the job finished and `hostjob clean` removed its dir (clean
        #       REFUSES to remove a still-running job), or we're inside the
        #       launch race where the runner registers the queue row a beat
        #       before status.json lands; OR
        #   (b) the minisite simply CANNOT SEE the hostjob state surface at all
        #       -- the host ~/.cache/hostjob bind mount is missing / points at
        #       the wrong path (e.g. HOSTJOB_LOG_DIR unset so it defaults under
        #       $HOME to a dir that does not exist in this container), so EVERY
        #       hostjob's status.json reads absent regardless of whether the job
        #       is actually live.
        # Fabricating `done` in case (b) demotes EVERY genuinely-running hostjob
        # out of the running column into the time-capped done window, where it
        # effectively disappears -- exactly the "hostjob items don't appear in
        # the UI" deployment fault (main-loop items, never reconciled, still
        # show, which is why the failure looks hostjob-specific). So only infer
        # finished-and-cleaned when we have POSITIVE evidence the state surface
        # is visible AND populated: the base HOSTJOB_LOG_DIR exists and holds at
        # least one entry. Otherwise trust the queue's AUTHORITATIVE `running`
        # status and keep the item visible. Mirrors the work-queue-exporter's
        # `have_owner_signal` guard, which likewise stays silent when its input
        # dir is unreadable rather than flagging the whole queue on a mount fault.
        surface_visible = False
        try:
            with os.scandir(HOSTJOB_LOG_DIR) as _entries:
                surface_visible = any(True for _ in _entries)
        except OSError:
            surface_visible = False
        if (
            surface_visible
            and running_age_seconds is not None
            and running_age_seconds > STARTING_WINDOW_SECONDS
        ):
            return {"status": "done", "exit_code": ""}
        return None
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict):
        return None
    hj_status = st.get("status")
    if hj_status == "running":
        # The runner still considers the worker live — trust the reaper to flip
        # the queue item on exit. (We can't cross-namespace pid-check, so we do
        # not second-guess an explicit `running`.)
        return None
    # Terminal per the runner: done / crashed / stopped.
    rc = st.get("rc")
    try:
        rc_int: int | None = int(rc)
    except (TypeError, ValueError):
        rc_int = None
    if hj_status == "done" and rc_int == 0:
        return {"status": "done", "exit_code": "0"}
    # Non-zero rc, crashed, stopped, or an unrecoverable rc => a failure the
    # operator should see; render it like the errored-hostjob (abandoned) path.
    return {
        "status": "abandoned",
        "errored": True,
        "exit_code": "" if rc_int is None else str(rc_int),
    }


def _load_workload_script_capture(label: str) -> dict[str, Any] | None:
    """Return the workload's captured script content, or ``None``.

    The ``workload run`` CLI writes
    ``/tmp/claude-workloads/<label>.script.json`` at workload-START time
    when the command parses as ``<interpreter> <path>`` for a known
    scripting interpreter (bash/sh/python/ruby/node/perl/...). Capture-
    at-start is robust against later edits / deletes of the underlying
    script — the modal would otherwise show stale or empty content.

    Returns the parsed JSON dict, or ``None`` when:

      * the label fails the label-regex (path-traversal guard)
      * the sidecar file doesn't exist (older workloads, non-script
        commands, capture was refused for safety)
      * the file can't be parsed as JSON
      * the parsed shape isn't the expected dict

    Fail-soft — any error path returns ``None`` so the modal falls back
    to its existing behaviour (no "Script contents" row).
    """
    if not _WORKLOAD_LABEL_RE.match(label):
        return None
    path = Path(WORKLOAD_LOG_DIR) / f"{label}.script.json"
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    # Defensive shape check — we don't want a malformed sidecar to
    # crash the meta endpoint or the frontend. Only require the
    # always-present fields; optional/nullable fields are passed
    # through as-is.
    if not isinstance(data.get("path"), str):
        return None
    if not isinstance(data.get("interpreter"), str):
        return None
    if not isinstance(data.get("sha256"), str):
        return None
    return data


def _load_hostjob_command(label: str) -> dict[str, Any] | None:
    """Return a hostjob's launched command + cwd, or ``None``.

    The ``hostjob`` runner (``examples/compose/bin/hostjob``) writes
    ``<HOSTJOB_LOG_DIR>/<label>/status.json`` at launch (and updates it on
    finish) with the exact argv it exec'd::

        {"label": ..., "cmd": ["prog", "arg1", ...], "cwd": <str|null>, ...}

    We surface ``cmd`` (the authoritative argv) so the minisite detail view
    can show what a hostjob actually ran — the queue item's scope only
    carries the bare label, not the command. Returns::

        {"argv": ["prog", "arg1", ...],   # the raw argv list
         "display": "prog arg1 ...",       # shell-quoted one-liner
         "cwd": "<str>" | None}            # working dir, when recorded

    Fail-soft — any error (bad label, missing/malformed status.json,
    missing/empty ``cmd``) returns ``None`` so the modal simply omits the
    "command" row (mirrors ``_load_workload_script_capture``).
    """
    if not _WORKLOAD_LABEL_RE.match(label):
        return None
    path = Path(HOSTJOB_LOG_DIR) / label / "status.json"
    if not path.is_file():
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    cmd = data.get("cmd")
    # cmd must be a non-empty list of strings (the argv hostjob exec'd).
    if not isinstance(cmd, list) or not cmd:
        return None
    argv = [str(part) for part in cmd]
    cwd = data.get("cwd")
    return {
        "argv": argv,
        "display": " ".join(shlex.quote(part) for part in argv),
        "cwd": cwd if isinstance(cwd, str) and cwd else None,
    }


# ---------------------------------------------------------------------------
# FRONT-END BUILD VERSION — "the page you are looking at is older than me"
# ---------------------------------------------------------------------------
# This dashboard is built to be LEFT OPEN. It refreshes itself by polling
# ``/api/queue`` every 5s and morphing the result in, so a tab can sit on one
# screen for hours — which means a deploy never reaches it. The HTML, the JS and
# the CSS an open tab is running are the ones it fetched when it was opened, and
# nothing about the live-updating rows hints otherwise. A front-end fix can
# therefore be built, merged, deployed and verified on the server and still be
# absent from the one browser that matters, which is exactly how a shipped
# multitail feature was reported as "not working" (botchat #4947): the tab
# predated the deploy by half an hour and had never reloaded, so the code under
# discussion was not in it.
#
# The fix is to make staleness VISIBLE rather than to guess at it. Every render
# carries the version of the front-end build that produced it, the same value
# rides each ``/api/queue`` payload, and static/refresh.js compares the two on
# every tick: when they differ, the page says so and offers a reload. It does
# NOT reload by itself — a surprise reload would discard open panes, scroll
# position, dismissals and any confirm dialog mid-flight, and a viewer who is
# reading output deserves to choose the moment.
#
# The version is derived from the files the browser actually executes (the
# templates, the scripts and the stylesheet) — not from a git SHA, which would
# be unavailable in the container and would also change for commits that alter
# nothing a browser loads.
_ASSET_VERSION_GLOBS = ("templates/*.html", "static/*.js", "static/*.css")


def _asset_version() -> str:
    """Short id for the front-end build this process is serving.

    Derived from the size + mtime of every template / script / stylesheet, so
    it changes whenever any of them does and stays put when none do. Computed
    per call (a dozen ``stat`` calls, next to reading queue.json) rather than
    cached at import, so a deploy that swaps files under a running process is
    still detected.

    Fail-soft: an unreadable directory yields ``""``, and an empty version
    means "unknown", which the front end treats as "say nothing" rather than
    as a mismatch.
    """
    root = Path(__file__).resolve().parent
    parts: list[str] = []
    try:
        for pattern in _ASSET_VERSION_GLOBS:
            for path in sorted(root.glob(pattern)):
                st = path.stat()
                parts.append(f"{path.name}:{st.st_size}:{st.st_mtime_ns}")
    except OSError:
        return ""
    if not parts:
        return ""
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:12]


def _render_payload(
    done_limit: int | None = None, abandoned_limit: int | None = None
) -> dict[str, Any]:
    done_limit = RECENT_DONE_LIMIT if done_limit is None else done_limit
    abandoned_limit = (
        RECENT_ABANDONED_LIMIT if abandoned_limit is None else abandoned_limit
    )
    data, err = _cached_queue()
    items = data.get("items", []) if isinstance(data, dict) else []
    # Operator-declared manual scope locks (``session-task queue lock``),
    # stored at the top level of queue.json. Threaded into ``_shape`` so a
    # pending item whose scope overlaps a locked token renders LOCKED (parked)
    # instead of READY + FORCE START.
    locked_scopes = (
        data.get("locked_scopes") or {} if isinstance(data, dict) else {}
    )
    now = datetime.now(timezone.utc)
    agent_by_qid = _load_agent_state()
    # Authoritative agent_id -> queue_id bindings, loaded ONCE per render
    # pass (not per item) and threaded into _shape so the subagent-tree
    # builder doesn't re-stat the bindings file for every running item.
    bindings = _load_agent_queue_bindings()
    # queue_id -> agent_id (arm-hook), so _classify_owner can attribute an
    # owner to a just-spawned running item before active-agents publishes it.
    owner_bindings = _load_owner_bindings_by_qid()
    # Live per-agent tool-call / token counters (botchat #2967), loaded ONCE
    # per render pass (mtime-cached) and joined onto running rows by queue id.
    agent_stats_view = _load_agent_stats()
    agent_stats_by_qid = agent_stats_view["by_queue_id"]

    # Table-driven bucketing. EVERY shaped item lands in exactly one bucket:
    # a declared status goes to its section, anything else goes to the
    # always-rendered fallback. The previous if/elif chain had no else, so an
    # undeclared status was dropped on the floor — see the STATUS_SECTION
    # block at the top of this file for why that class of bug matters more
    # than the two instances that motivated the fix.
    buckets: dict[str, list[dict[str, Any]]] = {k: [] for k in SECTION_KEYS}
    unknown_statuses: set[str] = set()
    for it in items:
        # Pass the full items list so _shape can compute ready_now
        # (depends_on resolution requires the full graph) and decorate
        # depends_on_status per-edge.
        s = _shape(
            it, now, agent_by_qid, items=items, bindings=bindings,
            owner_bindings=owner_bindings, locked_scopes=locked_scopes,
            agent_stats_by_qid=agent_stats_by_qid,
        )
        st = s["status"]
        key = STATUS_SECTION.get(st)
        if key == "blocked":
            key = s["wait_class"] or "blocked"
        if key is None:
            key = SECTION_UNKNOWN_KEY
            unknown_statuses.add(st)
            _note_unknown_status(st)
        buckets[key].append(s)

    running = buckets["running"]
    wedged = buckets["wedged"]
    quarantined = buckets["quarantined"]
    pending = buckets["pending"]
    blocked = buckets["blocked"]
    external = buckets["external"]
    scheduled = buckets["scheduled"]
    done = buckets["done"]
    abandoned = buckets["abandoned"]
    other = buckets[SECTION_UNKNOWN_KEY]

    # Order:
    #   running   — oldest-running first (most concerning)
    #   pending   — group-heads first, then by priority asc, then by age desc
    #   done      — most-recently-completed first
    #   abandoned — most-recently-abandoned first
    running.sort(key=lambda a: (-(a["age_seconds"] or 0)))
    # Blocked order: most-recently-ADDED first (Andrew, 2026-08-05). With 45+
    # parked items the previous oldest-first order buried tonight's blockers
    # under items shelved weeks ago, making the section unreadable — the
    # recently-parked ones are the ones still in the operator's head.
    #
    # Key is `created_at` (when the item entered the queue), NOT `blocked_at`
    # (when it was parked) — the request was explicitly "date added", and the
    # two genuinely differ (an item can sit pending for minutes or days before
    # being blocked). Both fields are present on every queue item, so this is
    # the asked-for key, not a substitute. Note this is a deliberate departure
    # from `age_seconds`, which for a blocked item anchors on `blocked_at`
    # (see `_shape`) — sorting on it would silently sort by date-blocked.
    #
    # ISO-8601 string compare is safe here (session-task writes uniform
    # `+00:00`-suffixed timestamps) and matches how the done / abandoned
    # sections already sort. Items missing `created_at` sort last.
    blocked.sort(key=lambda a: a.get("created_at_iso") or "", reverse=True)
    external.sort(key=lambda a: a.get("created_at_iso") or "", reverse=True)
    # Scheduled: soonest deadline first (nearest recheck on top).
    scheduled.sort(key=lambda a: a.get("wait_deadline_iso") or "9999")
    # Wedged / quarantined: newest event first. Both are attention-required
    # states that still hold their scope, and the freshest one is the one the
    # operator is most likely reasoning about right now. Items missing the
    # stamp sort last, same convention as every other section here.
    wedged.sort(key=lambda a: a.get("wedged_at_iso") or "", reverse=True)
    quarantined.sort(
        key=lambda a: a.get("quarantined_at_iso") or "", reverse=True
    )
    # Fallback bucket: newest-added first. No status-specific stamp exists by
    # definition (we don't know what the status means), so `created_at` is the
    # only field guaranteed to be there.
    other.sort(key=lambda a: a.get("created_at_iso") or "", reverse=True)
    # Pending order:
    #   1. ready_now=True items first (operator can spawn now)
    #   2. then non-ready group-heads (FIFO leader, blocked by deps)
    #   3. then everything else
    #   4. tie-break by priority asc (1 = highest priority), then age desc
    pending.sort(
        key=lambda a: (
            0 if a["ready_now"] else (1 if a["group_head"] else 2),
            int(a["priority"]) if str(a["priority"]).isdigit() else 99,
            -(a["age_seconds"] or 0),
        )
    )
    done.sort(key=lambda a: a.get("completed_at_iso") or "", reverse=True)
    # Abandoned order: ERRORED hostjobs first (a non-zero hostjob exit is a
    # failure the operator needs to see — pin it ahead of genuine cancels so
    # the RECENT_ABANDONED_LIMIT cap can never hide it), then most-recently-
    # abandoned. Within each group, newest-first. (With reverse=True the
    # larger leading key sorts first, so errored => 1, cancel => 0.)
    abandoned.sort(
        key=lambda a: (
            1 if a.get("is_errored_hostjob") else 0,
            a.get("abandoned_at_iso") or "",
        ),
        reverse=True,
    )

    # Merge the DONE section with the persistent completed-tasks archive so
    # the view survives a queue.json reset (which wipes the live done tail —
    # the root cause of the empty "DONE 0/0" section) and reflects the FULL
    # completion history. Dedup by queue id: a queue.json done item WINS over
    # its archive echo (the live item carries richer state — scope, owner,
    # log_archive_path/View-log). The archive supplies everything ELSE, incl.
    # everything from before the reset.
    queue_ids = {
        it.get("id")
        for it in items
        if isinstance(it, dict) and isinstance(it.get("id"), str)
    }
    archive_only = [
        e for e in _load_completed_done_entries() if e["id"] not in queue_ids
    ]
    done_total = len(done) + len(archive_only)

    # Build the capped recent window by interleaving the (already sorted)
    # queue-done and archive-only streams by completion time, newest-first.
    # Only the archive rows that actually make the window are shaped — the
    # archive is large, so shaping every historical row would be wasteful.
    # The sort key is (iso, kind) — it never touches the payload objects, so
    # identical timestamps can't trigger a dict comparison.
    merged: list[tuple[str, int, Any]] = []
    for s in done:
        merged.append((s.get("completed_at_iso") or "", 0, s))
    for e in archive_only:
        merged.append((e.get("completed_at") or "", 1, e))
    merged.sort(key=lambda t: (t[0], t[1]), reverse=True)
    done_recent = [
        payload if kind == 0 else _shape_archived_done(payload, now)
        for _iso, kind, payload in merged[:done_limit]
    ]
    abandoned_recent = abandoned[:abandoned_limit]

    # Orphan tally drives the header pill. STARTING items (no agent
    # record yet, but inside the spawn-race window) are deliberately
    # excluded — they are "expected to have no owner for a few
    # seconds", not actually orphaned.
    orphan_count = sum(
        1 for r in running
        if r.get("owner", {}).get("alive") is False
        and not r.get("is_starting")
    )
    # Surface a starting tally so the topbar can show it next to
    # "running"/"pending" for visibility.
    starting_count = sum(1 for r in running if r.get("is_starting"))

    # Source filter universe — the distinct ``created_by`` values across
    # EVERY item in the queue (running + pending + blocked + done +
    # abandoned), NOT just the items in one visible section. ``created_by``
    # is the "source" of a queue item: who enqueued it (`main-loop`,
    # `workload`, or any future producer). The topbar source dropdown is
    # populated from this so it lists every real producer regardless of
    # which sections happen to be non-empty right now. Empty / missing
    # ``created_by`` is dropped (renders as the implicit "all" option).
    #
    # Derived from the GLOBAL item list (not a per-section facet): the old
    # dropdown showed nothing because no global distinct-source query
    # existed to feed it.
    sources = sorted(
        {
            (it.get("created_by") or "").strip()
            for it in items
            if isinstance(it, dict) and (it.get("created_by") or "").strip()
        }
    )

    return {
        "running": running,
        "wedged": wedged,
        "quarantined": quarantined,
        "blocked": blocked,
        "external": external,
        "scheduled": scheduled,
        "pending": pending,
        "done_recent": done_recent,
        "abandoned_recent": abandoned_recent,
        # Fallback bucket — every item whose status has no declared section.
        # Always present in the payload (empty list when there are none) so a
        # consumer can tell "nothing unrecognised" from "key missing".
        SECTION_UNKNOWN_KEY: other,
        # The distinct unrecognised statuses seen this render, for consumers
        # (and tests) that want the names without walking the rows.
        "unknown_statuses": sorted(unknown_statuses),
        "sources": sources,
        "totals": {
            "running": len(running),
            "wedged": len(wedged),
            "quarantined": len(quarantined),
            "blocked": len(blocked),
            "external": len(external),
            "scheduled": len(scheduled),
            "pending": len(pending),
            # Union of live queue.json done items + archive-only history.
            "done": done_total,
            "abandoned": len(abandoned),
            SECTION_UNKNOWN_KEY: len(other),
        },
        "orphan_count": orphan_count,
        "starting_count": starting_count,
        # Header agent-activity pill (botchat #2967). None = render no pill
        # (feature off / snapshot absent); ``stale`` True = "n/a" pill.
        "agent_stats": _agent_stats_header(agent_stats_view),
        "fetched_at": datetime.fromtimestamp(_cache.fetched_at, timezone.utc).isoformat()
        if _cache.fetched_at
        else "",
        "cache_age_seconds": int(time.time() - _cache.fetched_at)
        if _cache.fetched_at
        else None,
        "error": err,
        "user": request.headers.get("X-Auth-Request-Email", ""),
        "queue_path": QUEUE_PATH,
        "schema_version": data.get("schema_version") if isinstance(data, dict) else None,
        "recent_done_limit": done_limit,
        "recent_abandoned_limit": abandoned_limit,
        # Whitelabel branding — see QUEUE_SITE_* env vars above.
        "site_title": SITE_TITLE,
        "site_logo_url": SITE_LOGO_URL,
        "site_logo_default": SITE_LOGO_DEFAULT,
        "site_brand": SITE_BRAND,
        "site_favicon_url": SITE_FAVICON_URL,
        # Which front-end build produced this payload. The template stamps it
        # on <body>; refresh.js compares the two every tick and tells the
        # viewer when their open tab is older than the server. See
        # ``_asset_version``.
        "asset_version": _asset_version(),
    }


@app.route("/")
def index() -> str:
    return render_template("index.html", **_render_payload())


# Fields that change on every rebuild without the queue changing (clock-derived).
# They are left out of the ETag so an idle queue answers 304; the client ticks
# ages locally from ``age_epoch`` anyway.
_ETAG_VOLATILE_KEYS = frozenset(
    {"age", "age_seconds", "fetched_at", "cache_age_seconds"}
)

# Hard cap for ``?history=N`` so one request cannot ask for the whole archive.
HISTORY_MAX = 500


def _strip_volatile(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _strip_volatile(v)
            for k, v in obj.items()
            if k not in _ETAG_VOLATILE_KEYS
        }
    if isinstance(obj, list):
        return [_strip_volatile(v) for v in obj]
    return obj


def _build_api_body(
    done_limit: int | None = None, abandoned_limit: int | None = None
) -> tuple[bytes, str]:
    payload = _render_payload(done_limit, abandoned_limit)
    payload.pop("user", None)
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    stable = json.dumps(_strip_volatile(payload), sort_keys=True).encode("utf-8")
    etag = hashlib.sha1(stable).hexdigest()
    return body, etag


@app.route("/api/queue")
def api_queue() -> Any:
    """Queue snapshot.

    Default view = every non-terminal item plus the most recent
    ``RECENT_DONE_LIMIT`` done / ``RECENT_ABANDONED_LIMIT`` abandoned items.
    ``?history=N`` widens both terminal windows to N rows (max ``HISTORY_MAX``).

    The default body is built at most once per ``API_PAYLOAD_TTL_SECONDS`` and
    shared across clients; it carries an ETag so ``If-None-Match`` polls get
    ``304`` with no body.
    """
    raw_history = request.args.get("history")
    if raw_history is not None:
        try:
            n = max(0, min(int(raw_history), HISTORY_MAX))
        except ValueError:
            return jsonify({"error": "history must be an integer"}), 400
        body, etag = _build_api_body(n, n)
    else:
        _cached_queue()  # refresh/validate the parsed-file cache first
        now = time.time()
        if (
            _api_cache.gen != _cache.fetched_at
            or now - _api_cache.built_at >= API_PAYLOAD_TTL_SECONDS
            or not _api_cache.body
        ):
            _api_cache.body, _api_cache.etag = _build_api_body()
            _api_cache.gen = _cache.fetched_at
            _api_cache.built_at = now
        body, etag = _api_cache.body, _api_cache.etag
    resp = Response(body, mimetype="application/json")
    resp.set_etag(etag)
    resp.headers["Cache-Control"] = "no-cache"
    return resp.make_conditional(request)


@app.route("/api/agent-stats")
def api_agent_stats() -> Any:
    """Normalised agent-stats snapshot (see ``_load_agent_stats``).

    The queue page itself does NOT call this — the per-row cells and the
    header pill ride along in ``/api/queue`` so the existing 5s poll is the
    only timer. This endpoint is for debugging / other consumers: it exposes
    the join maps (``by_queue_id`` / ``by_agent_id``), the staleness verdict
    and the raw-ish totals.
    """
    view = _load_agent_stats()
    view["path"] = AGENT_STATS_PATH
    view["stale_after_seconds"] = AGENT_STATS_STALE_SECONDS
    return jsonify(view)


def _ids_by_status(*statuses: str) -> dict[str, str]:
    """Map id -> status for items currently in any of the given statuses.

    Bypasses the 5s read cache — we want the freshest state to refuse
    abandons on items that already transitioned (race).
    """
    data, err = _read_queue()
    if err is not None or not isinstance(data, dict):
        return {}
    wanted = set(statuses)
    out: dict[str, str] = {}
    for it in data.get("items", []) or []:
        if not isinstance(it, dict):
            continue
        st = it.get("status")
        if st in wanted:
            iid = it.get("id")
            if isinstance(iid, str):
                out[iid] = st
    return out


def _do_abandon(
    payload: Any,
    *,
    allowed_statuses: tuple[str, ...],
    action_label: str,
) -> Any:
    """Shared implementation for ``/api/queue/stop`` and ``/api/queue/abandon``.

    Both endpoints shell out to the vendored ``session-task queue abandon``
    — the only difference is which current statuses are accepted (a stop
    targets ``running`` items; an abandon targets ``pending``). The
    underlying queue.json mutation, group-head recompute, completed-tasks
    log, and ``queue-abandoned`` claude-event emit are byte-identical
    to the host-side CLI's behavior.

    For running items the owning agent dies on its next non-exempt tool
    call (queue id no longer ``running`` -> obligations-gate denies).
    For pending items there's no agent yet — abandon just removes it
    from the queue. No process kill is attempted in either case.

    Returns:
      200 ``{"ok": true, "id": ..., "reason": ..., "stdout": ...}``
      400 ``{"ok": false, "error": "..."}`` on validation failure
      404 ``{"ok": false, "error": "not <status>"}`` on stale-state race
      500 ``{"ok": false, "error": "...", "stderr": ...}`` on subprocess fail
    """
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "body must be a JSON object"}), 400

    qid = payload.get("id")
    if not isinstance(qid, str) or not _QUEUE_ID_RE.match(qid):
        return (
            jsonify({"ok": False, "error": "invalid or missing 'id'"}),
            400,
        )

    raw_reason = payload.get("reason", "")
    if raw_reason is None:
        raw_reason = ""
    if not isinstance(raw_reason, str):
        return (
            jsonify({"ok": False, "error": "'reason' must be a string"}),
            400,
        )
    reason = raw_reason.strip()[:_MAX_REASON_LEN]

    # Default reason carries identity of the requester for the audit log.
    user = request.headers.get("X-Auth-Request-Email", "ui")
    verb_past = f"{action_label}ed"  # "stopped" / "abandoned"
    if not reason:
        reason = f"{verb_past} via UI by {user}"
    else:
        reason = f"{reason} (via UI by {user})"

    # Resolve the target item's scope + raw status once so we can (a) detect a
    # hostjob-bound row and (b) actually KILL its host worker below. A hostjob
    # whose worker is live can legitimately sit in the queue as EITHER running
    # (registered) OR pending (lost the register race / ``--no-queue``), so a
    # hostjob row is a valid Stop/Abandon target in either state regardless of
    # which button (stop -> running, abandon -> pending) invoked us.
    hj_label = ""
    _raw_status = ""
    _qdata, _qerr = _read_queue()
    if _qerr is None and isinstance(_qdata, dict):
        for _it in _qdata.get("items", []) or []:
            if isinstance(_it, dict) and _it.get("id") == qid:
                hj_label = _extract_hostjob_label(_it.get("scope") or [])
                _raw_status = _it.get("status") or ""
                break

    # Refuse the call early if the item isn't in an allowed status.
    # Avoids spurious "abandon" of done items + cuts the subprocess on
    # bad input.
    eligible = _ids_by_status(*allowed_statuses)
    if hj_label and _raw_status in ("running", "pending"):
        eligible = {**eligible, qid: _raw_status}
    if qid not in eligible:
        allowed_str = "/".join(allowed_statuses) if allowed_statuses else "<none>"
        return (
            jsonify(
                {
                    "ok": False,
                    "error": f"not {allowed_str}",
                    "id": qid,
                    "eligible_now": sorted(eligible),
                }
            ),
            404,
        )

    # Kill the host worker BEFORE flipping the queue row. For a hostjob this is
    # the ONLY thing that actually stops the work -- the abandon below just
    # updates queue.json (no owning agent, no obligations gate to notice). Done
    # first so the worker is signalled even if the abandon step later fails; the
    # abandon works on a pending OR running row, so ordering is safe. Fail-soft:
    # ``_hostjob_broker_stop`` never raises, and an unreachable broker still
    # lets the abandon proceed (reported in the response).
    hostjob_stop = _hostjob_broker_stop(hj_label) if hj_label else None

    preflight = _session_task_preflight()
    if preflight is not None:
        return preflight

    try:
        proc = subprocess.run(
            [
                "python3",
                SESSION_TASK_BIN,
                "queue",
                "abandon",
                qid,
                "--reason",
                reason,
            ],
            capture_output=True,
            text=True,
            timeout=STOP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": f"session-task abandon timed out after {STOP_TIMEOUT_SECONDS}s",
                    "id": qid,
                }
            ),
            500,
        )
    except OSError as exc:
        return (
            jsonify(
                {"ok": False, "error": f"failed to invoke session-task: {exc}", "id": qid}
            ),
            500,
        )

    if proc.returncode != 0:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "session-task abandon failed",
                    "id": qid,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                }
            ),
            500,
        )

    # Bust the read cache so the very next /api/queue or page reload
    # reflects the abandon transition without the usual 5s lag.
    _cache.fetched_at = 0.0

    return jsonify(
        {
            "ok": True,
            "id": qid,
            "action": action_label,
            "reason": reason,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "kill_mechanism": "hostjob-stop+abandon" if hj_label else "abandon-only",
            "hostjob_label": hj_label,
            "hostjob_stop": hostjob_stop,
            "kill_note": (
                (
                    "Hostjob worker signalled via the host-side broker "
                    "(SIGTERM/grace/SIGKILL), then the queue row abandoned."
                    if (hostjob_stop or {}).get("ok")
                    else "Queue row abandoned, but the hostjob broker could "
                    "not confirm the worker was killed -- it may still be "
                    "running; check `hostjob list`."
                )
                if hj_label
                else (
                    "The owning agent (if any) will be denied on its next "
                    "non-exempt tool call by the obligations gate (queue id "
                    "no longer in 'running' status). No process kill is "
                    "attempted."
                )
            ),
        }
    )


@app.route("/api/queue/stop", methods=["POST"])
def api_queue_stop() -> Any:
    """Abandon a RUNNING queue item (Stop button on the front-end).

    Body: ``{"id": "q-XXXX", "reason": "..."}``. The id must match
    ``_QUEUE_ID_RE`` and currently be in ``running`` status. See
    ``_do_abandon`` for the shared implementation.
    """
    return _do_abandon(
        request.get_json(silent=True) or {},
        allowed_statuses=("running",),
        action_label="stop",
    )


@app.route("/api/queue/abandon", methods=["POST"])
def api_queue_abandon() -> Any:
    """Abandon a PENDING queue item (Abandon button on the front-end).

    Body: ``{"id": "q-XXXX", "reason": "..."}``. The id must match
    ``_QUEUE_ID_RE`` and currently be in ``pending`` status — i.e. it
    was queued but no agent has been spawned for it yet, so abandoning
    it loses no work. See ``_do_abandon`` for the shared implementation.
    """
    return _do_abandon(
        request.get_json(silent=True) or {},
        allowed_statuses=("pending",),
        action_label="abandon",
    )


@app.route("/api/queue/<queue_id>/force-start", methods=["POST"])
def api_queue_force_start(queue_id: str) -> Any:
    """Manually promote a PENDING queue item to running, bypassing scope-
    conflict serialization.

    Body: ``{"reason": "...", "co_run": <bool>, "new_scope": <bool|str>}``.
    Reason is required and is
    auditable — every successful force-start appends a row to
    ``~/.config/claude/queue-force-start.log`` (host) /
    ``$QUEUE_FORCE_START_LOG`` (container). The id must match
    ``_QUEUE_ID_RE`` and currently be in ``pending`` status.

    Returns:
      200 ``{"ok": true, "id": ..., "reason": ..., "stdout": ...}``
      400 on missing/empty reason or invalid id format
      404 if the item is not currently pending (race / wrong state)
      500 on subprocess failure
    """
    if not _QUEUE_ID_RE.match(queue_id):
        return (
            jsonify({"ok": False, "error": "invalid id format", "id": queue_id}),
            400,
        )

    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "body must be a JSON object"}), 400

    raw_reason = payload.get("reason", "")
    if raw_reason is None:
        raw_reason = ""
    if not isinstance(raw_reason, str):
        return (
            jsonify({"ok": False, "error": "'reason' must be a string"}),
            400,
        )
    reason = raw_reason.strip()[:_MAX_REASON_LEN]
    if not reason:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "'reason' is required for force-start",
                    "id": queue_id,
                }
            ),
            400,
        )

    # Append the requester identity for the audit log, mirroring the abandon
    # path. Upstream auth is via ``X-Auth-Request-Email`` from oauth2-proxy.
    user = request.headers.get("X-Auth-Request-Email", "ui")
    annotated_reason = f"{reason} (via UI by {user})"

    # Co-run (Andrew #4529): opt-in flag to force-start ALONGSIDE overlapping
    # same-scope RUNNING peers WITHOUT autostopping them (operator asserts the
    # scopes are safe to overlap). Accept either `co_run` or `no_interrupt` in
    # the JSON body; default False preserves the autostop-the-peer behavior.
    co_run = bool(payload.get("co_run") or payload.get("no_interrupt"))

    # Re-scope (Andrew #4713): opt-in flag from the modal checkbox "force
    # start with a new scope". When set, session-task reassigns the item a
    # DISTINCT scope so it no longer overlaps the running peer -- both run in
    # parallel and the peer is NOT autostopped (re-scope implies co-run).
    # Accept ``new_scope`` as a bool (auto-derive a distinct scope) or a
    # non-empty string (the operator-typed scope, passed verbatim).
    new_scope_val = payload.get("new_scope")
    rescope = bool(new_scope_val)
    new_scope_explicit = (
        new_scope_val.strip()
        if isinstance(new_scope_val, str) and new_scope_val.strip()
        else None
    )

    eligible = _ids_by_status("pending")
    if queue_id not in eligible:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "not pending",
                    "id": queue_id,
                    "eligible_now": sorted(eligible),
                }
            ),
            404,
        )

    preflight = _session_task_preflight()
    if preflight is not None:
        return preflight

    try:
        fs_argv = [
            "python3",
            SESSION_TASK_BIN,
            "queue",
            "force-start",
            queue_id,
            "--reason",
            annotated_reason,
        ]
        if co_run:
            fs_argv.append("--no-interrupt")
        if rescope:
            if new_scope_explicit is not None:
                fs_argv.extend(["--new-scope", new_scope_explicit])
            else:
                fs_argv.append("--new-scope")
        proc = subprocess.run(
            fs_argv,
            capture_output=True,
            text=True,
            timeout=STOP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": (
                        f"session-task force-start timed out after "
                        f"{STOP_TIMEOUT_SECONDS}s"
                    ),
                    "id": queue_id,
                }
            ),
            500,
        )
    except OSError as exc:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": f"failed to invoke session-task: {exc}",
                    "id": queue_id,
                }
            ),
            500,
        )

    if proc.returncode != 0:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "session-task force-start failed",
                    "id": queue_id,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                }
            ),
            500,
        )

    # Bust the read cache so the very next /api/queue or page reload
    # reflects the pending -> running transition without the usual 5s lag.
    _cache.fetched_at = 0.0

    return jsonify(
        {
            "ok": True,
            "id": queue_id,
            "action": "force-start",
            "co_run": co_run,
            "rescope": rescope,
            "reason": annotated_reason,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    )


@app.route("/api/queue/depend", methods=["POST"])
def api_queue_depend() -> Any:
    """Register a dependency edge between two queue items.

    Body: ``{"dragged_id": "q-XXXX", "target_id": "q-YYYY"}``.

    Semantics: ``dragged`` becomes blocked-on ``target`` — i.e. the
    drag-onto-target gesture means "this follow-up waits for the in-
    flight work". Adjacency-list storage; ``ready_now`` flips True only
    when every dep is in ``done`` state. Cross-group deps are allowed.

    Architecture (per the 2026-05-02 perf brief): WRITE is just a set
    add on the dragged item. NO transitive-closure cache, NO cascade
    work — read-time compute resolves ``ready_now`` lazily.

      200 — edge added (or already present, idempotent)
      400 — invalid id format, dragged == target, or non-pending state
      404 — either id doesn't exist
      500 — queue.json unreadable / session-task subprocess failure
    """
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload, dict):
        return jsonify({"ok": False, "error": "body must be a JSON object"}), 400

    dragged = payload.get("dragged_id")
    target = payload.get("target_id")

    if not isinstance(dragged, str) or not _QUEUE_ID_RE.match(dragged):
        return (
            jsonify({"ok": False, "error": "invalid or missing 'dragged_id'"}),
            400,
        )
    if not isinstance(target, str) or not _QUEUE_ID_RE.match(target):
        return (
            jsonify({"ok": False, "error": "invalid or missing 'target_id'"}),
            400,
        )
    if dragged == target:
        return (
            jsonify({"ok": False, "error": "an item cannot depend on itself"}),
            400,
        )

    # Existence + state check — bypass the cache for freshness. The
    # dragged item must be ``pending`` (running items are already in
    # flight; done/abandoned items can't acquire new dependencies). The
    # target may be ``pending`` or ``running`` — depending on a running
    # item is the common "wait for the in-flight work to finish" case.
    data, err = _read_queue()
    if err is not None:
        return (
            jsonify({"ok": False, "error": f"queue.json unreadable: {err}"}),
            500,
        )
    by_id: dict[str, dict[str, Any]] = {}
    for it in data.get("items", []) or []:
        if isinstance(it, dict):
            iid = it.get("id")
            if isinstance(iid, str):
                by_id[iid] = it

    if dragged not in by_id:
        return (
            jsonify({"ok": False, "error": "dragged_id not found", "id": dragged}),
            404,
        )
    if target not in by_id:
        return (
            jsonify({"ok": False, "error": "target_id not found", "id": target}),
            404,
        )

    dragged_status = by_id[dragged].get("status")
    target_status = by_id[target].get("status")
    if dragged_status != "pending":
        return (
            jsonify(
                {
                    "ok": False,
                    "error": f"dragged item must be pending (is {dragged_status!r})",
                    "id": dragged,
                }
            ),
            400,
        )
    if target_status not in ("pending", "running"):
        return (
            jsonify(
                {
                    "ok": False,
                    "error": (
                        f"target item must be pending or running "
                        f"(is {target_status!r})"
                    ),
                    "id": target,
                }
            ),
            400,
        )

    # Shell out to session-task — the canonical writer holds the
    # fcntl.flock on queue.json, so we never race with concurrent
    # writes from the host CLI or other endpoint hits.
    preflight = _session_task_preflight()
    if preflight is not None:
        return preflight

    try:
        proc = subprocess.run(
            [
                "python3",
                SESSION_TASK_BIN,
                "queue",
                "depend",
                dragged,
                "--add",
                target,
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=STOP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": (
                        f"session-task depend timed out after "
                        f"{STOP_TIMEOUT_SECONDS}s"
                    ),
                    "id": dragged,
                }
            ),
            500,
        )
    except OSError as exc:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": f"failed to invoke session-task: {exc}",
                    "id": dragged,
                }
            ),
            500,
        )

    if proc.returncode != 0:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "session-task depend failed",
                    "id": dragged,
                    "returncode": proc.returncode,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                }
            ),
            500,
        )

    try:
        cli_out = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError:
        cli_out = {"raw": proc.stdout}

    # Bust the read cache so the new edge surfaces on the next /api/queue.
    _cache.fetched_at = 0.0

    return jsonify(
        {
            "ok": True,
            "dragged_id": dragged,
            "target_id": target,
            "depends_on": cli_out.get("depends_on", []),
            "ready_now": cli_out.get("ready_now"),
            "dep_cycle": cli_out.get("dep_cycle", False),
        }
    )


@app.route("/api/queue/<queue_id>/depend", methods=["DELETE"])
def api_queue_depend_remove(queue_id: str) -> Any:
    """Remove a single dependency edge from a queue item.

    Body: ``{"target_id": "q-YYYY"}`` — removes ``target_id`` from
    ``queue_id.depends_on``.

    Companion to ``POST /api/queue/depend``. The UI surfaces the
    "x" affordance on dep badges so an operator can untangle a
    mis-dragged edge without opening a terminal.
    """
    if not _QUEUE_ID_RE.match(queue_id):
        return (
            jsonify({"ok": False, "error": "invalid id format", "id": queue_id}),
            400,
        )
    payload = request.get_json(silent=True) or {}
    target = payload.get("target_id") if isinstance(payload, dict) else None
    if not isinstance(target, str) or not _QUEUE_ID_RE.match(target):
        return (
            jsonify({"ok": False, "error": "invalid or missing 'target_id'"}),
            400,
        )

    preflight = _session_task_preflight()
    if preflight is not None:
        return preflight

    try:
        proc = subprocess.run(
            [
                "python3",
                SESSION_TASK_BIN,
                "queue",
                "depend",
                queue_id,
                "--remove",
                target,
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=STOP_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "session-task depend --remove timed out",
                    "id": queue_id,
                }
            ),
            500,
        )

    if proc.returncode != 0:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "session-task depend --remove failed",
                    "id": queue_id,
                    "stdout": proc.stdout,
                    "stderr": proc.stderr,
                }
            ),
            500,
        )

    try:
        cli_out = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except json.JSONDecodeError:
        cli_out = {}

    _cache.fetched_at = 0.0
    return jsonify(
        {
            "ok": True,
            "id": queue_id,
            "removed_target": target,
            "depends_on": cli_out.get("depends_on", []),
            "ready_now": cli_out.get("ready_now"),
        }
    )


# ---------------------------------------------------------------------------
# Live-log streaming (SSE)
# ---------------------------------------------------------------------------
#
# `GET /api/queue/<id>/stream` — Server-Sent Events stream of the agent
# transcript for the queue item's currently-running owner. Each new line
# appended to the agent JSONL is emitted as a single SSE `data:` event.
#
# Why SSE (not websockets):
#   - One-way (server -> client) tail-only stream: no client uplink needed.
#   - Plain HTTP, traverses oauth2-proxy + nginx without protocol upgrade
#     gymnastics.
#   - Works behind the existing gunicorn sync+threads worker model
#     (one connection ties up one thread; we only have 1-2 viewers).
#
# nginx default: `proxy_buffering on` would buffer the SSE stream. We set
# `X-Accel-Buffering: no` on the response which nginx honors as an
# explicit per-response disable. Operators running their own reverse
# proxy should also set `proxy_buffering off` (and `gzip off` if their
# vhost gzips `text/event-stream`) on the SSE location as a belt-and-
# suspenders measure — the `X-Accel-Buffering` header only fires the
# nginx-internal `proxy_buffering` disable; it does NOT defeat the gzip
# filter or any third-party output filter that aggregates writes.
#
# All Response() instances below pass `direct_passthrough=True` so that
# werkzeug emits each `yield`-ed string to the WSGI socket verbatim
# instead of buffering them through its iter-wrap. Without this, small
# SSE frames can sit in werkzeug's internal buffer until the generator
# yields enough bytes to trigger a flush.

# How long to wait between file polls when EOF is hit.
SSE_TAIL_POLL_SECONDS = float(os.environ.get("SSE_TAIL_POLL_SECONDS", "0.5"))
# How long to keep streaming with no new data before giving up. Defaults
# to 30 minutes — long enough for a dormant agent to wake up, short
# enough that abandoned tabs eventually free their thread.
SSE_TAIL_MAX_IDLE_SECONDS = float(os.environ.get("SSE_TAIL_MAX_IDLE_SECONDS", "1800"))
# Hard cap on the total stream lifetime (per connection). Browsers
# auto-reconnect EventSource on abrupt close, so this caps thread leaks
# from misbehaving clients while still letting a viewer watch a long
# agent run by reconnecting.
SSE_TAIL_MAX_LIFETIME_SECONDS = float(
    os.environ.get("SSE_TAIL_MAX_LIFETIME_SECONDS", "3600")
)
# How often to send an SSE comment as a keep-alive while we're waiting
# for new lines. Prevents intermediaries from closing the connection.
SSE_KEEPALIVE_SECONDS = float(os.environ.get("SSE_KEEPALIVE_SECONDS", "15"))
# Don't replay more than this many lines of historical context when a
# client first connects — for a long agent transcript we don't need to
# ship the entire log; we just want the recent tail + everything
# appended after.
SSE_TAIL_BACKFILL_LINES = int(os.environ.get("SSE_TAIL_BACKFILL_LINES", "200"))


def _find_agent_jsonl(agent_id: str) -> Path | None:
    """Locate the JSONL transcript for ``agent_id`` under AGENTS_JSONL_ROOT.

    Supports BOTH deployment shapes of ``AGENTS_JSONL_ROOT``:

      1. One-level (the-host-style) — mount lands inside a project slug::

            <root>/<session-uuid>/subagents/agent-<agent_id>.jsonl

         e.g. host ``~/.claude/projects/-home-hndrewaall:/agents-jsonl:ro``.

      2. Two-level (workbot / public ``examples/compose``-style) — mount
         lands at ``~/.claude/projects`` itself::

            <root>/<project-slug>/<session-uuid>/subagents/agent-<agent_id>.jsonl

         e.g. host ``${HOME}/.claude/projects:/agents-jsonl:ro``.

    The container's queue-minisite has no way to know which shape the
    operator wired up — both are legitimate bind-mount conventions and
    the public example compose uses (2). We try (1) first (matching the
    historical the-host resolver behavior), then fall back to (2). The
    one-level probe is just an ``is_file`` stat per session-dir so the
    fast path stays fast on the-host, and (2) only kicks in when (1)
    misses entirely.

    Returns the most-recently-modified match (handles agent_id reuse
    across sessions, though that's rare). Returns None if the agent_id
    is not safe (path traversal guard) or no file is found.
    """
    # Guard against path traversal — agent_ids are 17-char lowercase hex
    # in practice; allow a slightly broader alphanum/dash set to handle
    # the `acompact-XXX` variant and stay forward-compatible. Anything
    # else means the request is bogus and we refuse.
    if not re.match(r"^[a-z0-9-]{4,64}$", agent_id):
        return None
    root = Path(AGENTS_JSONL_ROOT)
    if not root.is_dir():
        return None
    needle = f"agent-{agent_id}.jsonl"
    best: tuple[float, Path] | None = None
    try:
        top_dirs = list(root.iterdir())
    except OSError:
        return None

    def _consider(candidate: Path) -> None:
        nonlocal best
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            return
        if best is None or mtime > best[0]:
            best = (mtime, candidate)

    # Shape (1): <root>/<session-uuid>/subagents/agent-<id>.jsonl.
    for entry in top_dirs:
        _consider(entry / "subagents" / needle)
    if best is not None:
        return best[1]

    # Shape (2): <root>/<project-slug>/<session-uuid>/subagents/agent-<id>.jsonl.
    # Only walked when shape (1) found nothing — keeps the fast path
    # fast on the-host deployment while still letting workbot's
    # ${HOME}/.claude/projects mount resolve.
    for project in top_dirs:
        if not project.is_dir():
            continue
        try:
            session_dirs = list(project.iterdir())
        except OSError:
            continue
        for session in session_dirs:
            _consider(session / "subagents" / needle)
    return best[1] if best else None


def _agent_transcripts(agent_id: str) -> list[Path]:
    """Every on-disk transcript for ``agent_id``, oldest-modified FIRST.

    ``_find_agent_jsonl`` returns only the most-recently-modified match,
    which is the right answer for "tail this agent's live log". It is the
    WRONG answer for "what was this agent asked to do", because ONE agent
    can own SEVERAL ``agent-<id>.jsonl`` files: when the parent main-loop
    session is cleared/restarted while a subagent is still running, the
    agent keeps writing under the NEW session id, so its transcript
    CONTINUES as a fresh file that starts MID-STREAM — no ``role: user``
    first message, and therefore no ``Queue item: q-XXXX`` spawn marker.
    The marker (and the spawn records that reconstruct the parent->child
    graph) live in the PRE-clear file.

    So this returns ALL matches across every session dir of the mount,
    sorted oldest-first, and callers that need the spawn prompt walk them
    in that order (the original spawn is in the oldest file).

    Same one-level vs two-level shape tolerance as ``_find_agent_jsonl``
    — see that docstring; shape (2) is only walked when shape (1) matched
    nothing, so the-host fast path stays fast. Returns ``[]`` on a
    bad id (path-traversal guard) or when nothing matches.
    """
    if not re.match(r"^[a-z0-9-]{4,64}$", agent_id):
        return []
    root = Path(AGENTS_JSONL_ROOT)
    if not root.is_dir():
        return []
    needle = f"agent-{agent_id}.jsonl"
    found: list[tuple[float, Path]] = []

    def _consider(candidate: Path) -> None:
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            return
        found.append((mtime, candidate))

    try:
        top_dirs = list(root.iterdir())
    except OSError:
        return []

    # Shape (1): <root>/<session-uuid>/subagents/agent-<id>.jsonl.
    for entry in top_dirs:
        _consider(entry / "subagents" / needle)
    if not found:
        # Shape (2): <root>/<project-slug>/<session-uuid>/subagents/...
        for project in top_dirs:
            if not project.is_dir():
                continue
            try:
                session_dirs = list(project.iterdir())
            except OSError:
                continue
            for session in session_dirs:
                _consider(session / "subagents" / needle)

    found.sort(key=lambda t: t[0])  # oldest first — the spawn prompt is there
    return [path for _mtime, path in found]


def _find_parent_session_jsonl(session_id: str) -> Path | None:
    """Locate the parent session JSONL under AGENTS_JSONL_ROOT.

    Same one-level vs two-level shape tolerance as ``_find_agent_jsonl``
    — see that function's docstring for the rationale. The parent
    transcript lives at the SESSION level (not under ``subagents/``):

      Shape (1): ``<root>/<session_id>.jsonl``
      Shape (2): ``<root>/<project-slug>/<session_id>.jsonl``

    Returns the most-recently-modified match, or ``None``.
    """
    if not re.match(r"^[A-Za-z0-9-]{4,64}$", session_id):
        return None
    root = Path(AGENTS_JSONL_ROOT)
    if not root.is_dir():
        return None
    needle = f"{session_id}.jsonl"
    best: tuple[float, Path] | None = None

    def _consider(candidate: Path) -> None:
        nonlocal best
        try:
            mtime = candidate.stat().st_mtime
        except OSError:
            return
        if best is None or mtime > best[0]:
            best = (mtime, candidate)

    # Shape (1): <root>/<session-uuid>.jsonl.
    _consider(root / needle)
    if best is not None:
        return best[1]

    # Shape (2): <root>/<project-slug>/<session-uuid>.jsonl.
    try:
        top_dirs = list(root.iterdir())
    except OSError:
        return None
    for project in top_dirs:
        if not project.is_dir():
            continue
        _consider(project / needle)
    return best[1] if best else None


# ---------------------------------------------------------------------------
# Nested subagent tree + per-subagent log streams.
# ---------------------------------------------------------------------------
#
# A main-loop session spawns subagents; each subagent transcript lives at
# ``<AGENTS_JSONL_ROOT>/[<project-slug>/]<session-uuid>/subagents/agent-<id>.jsonl``
# and its FIRST record carries ``sessionId`` (the parent main-loop session
# UUID) + ``agentId``. For a running queue item the minisite already resolves
# the OWNER agent via claude-watch's active-agents map (queue_id -> agent_id);
# that owner agent IS a subagent under some session's ``subagents/`` dir.
#
# To surface the FULL set of sibling subagents for that main-loop session we:
#   1. resolve the owner agent's transcript via _find_agent_jsonl,
#   2. read its first record to recover the parent ``sessionId``,
#   3. enumerate EVERY ``agent-*.jsonl`` in that same ``subagents/`` dir.
#
# DEPTH: the on-disk layout is FLAT per-session -- subagents spawned BY a
# subagent are NOT nested on disk; every descendant (child, grandchild, ...)
# of a main-loop session sits as a SIBLING ``agent-*.jsonl`` under that one
# session dir, each carrying the same parent ``sessionId``. The REAL spawn
# hierarchy is reconstructed from each transcript'''s Agent/Task launch records
# (the ``agentId: <child>`` marker) into a ``child -> parent`` map
# (``_session_subagent_parent_map``). ``_build_subagent_tree`` then walks that
# graph from the owner agent to ARBITRARY DEPTH, so grandchildren and beyond
# render nested under their real parent -- not flattened to one level.

# Session UUIDs are dashed alphanum (same guard _find_parent_session_jsonl
# uses). Path-traversal guard for the directory walk below.
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9-]{4,64}$")
# Subagent id format -- same shape _find_agent_jsonl enforces on agent ids.
_SUBAGENT_ID_RE = re.compile(r"^[a-z0-9-]{4,64}$")
# `agent-<id>.jsonl` filename -> bare id capture.
_SUBAGENT_FILE_RE = re.compile(r"^agent-([a-z0-9-]{4,64})\.jsonl$")
# Cap on how much of a subagent transcript we read just to derive a label.
_SUBAGENT_LABEL_MAX_CHARS = 80
# When an agent fires the Agent/Task tool in ``run_in_background`` mode, the
# tool_result records the spawned child's id as a line of the shape
# ``agentId: <id> (internal ID - do not mention to user...)``. We scan each
# session subagent transcript for this marker to reconstruct the REAL
# parent->child spawn edges (which agent spawned which) — the signal that
# distinguishes a NESTED spawn-child from a co-bound peer. See
# ``_session_subagent_parent_map`` + ``_build_subagent_tree``.
_LAUNCHED_AGENT_RE = re.compile(r"agentId:\s*([a-z0-9-]{4,64})")
# Bound on bytes read per transcript when scanning for launch markers, so a
# huge transcript can't blow up a render pass. Launch records sit in the
# tool_use/tool_result stream and are tiny; 4 MiB is generous headroom.
_PARENT_SCAN_MAX_BYTES = 4 * 1024 * 1024


def _session_id_for_subagent(agent_id: str) -> str | None:
    """Resolve ``agent_id`` to its parent main-loop ``sessionId``, or None.

    Locates the subagent transcript via ``_find_agent_jsonl`` (which handles
    both mount shapes + the path-traversal guard) and reads its first record's
    ``sessionId`` via ``_extract_agent_anchor_from_archive``. Fail-soft:
    returns None on any miss / parse failure.
    """
    path = _find_agent_jsonl(agent_id)
    if path is None:
        return None
    anchor = _extract_agent_anchor_from_archive(path)
    if anchor is None:
        return None
    session_id, _agent_id = anchor
    return session_id


def _first_user_text(path: Path) -> str:
    """Best-effort: pull the first USER-message text from a transcript.

    Scans the leading lines of the JSONL for the first ``type==user`` record
    whose ``message.content`` yields text, and returns it truncated to
    ``_SUBAGENT_LABEL_MAX_CHARS``. Returns "" on any miss / error. Cheap -- we
    only read a bounded number of lines, not the whole transcript.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for _ in range(50):
                line = f.readline()
                if not line:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(rec, dict) or rec.get("type") != "user":
                    continue
                msg = rec.get("message") or {}
                content = msg.get("content") if isinstance(msg, dict) else None
                text = ""
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    parts: list[str] = []
                    for c in content:
                        if isinstance(c, dict) and c.get("type") == "text":
                            t = c.get("text")
                            if isinstance(t, str):
                                parts.append(t)
                        elif isinstance(c, str):
                            parts.append(c)
                    text = " ".join(parts)
                text = " ".join(text.split())  # collapse whitespace
                if text:
                    return text[:_SUBAGENT_LABEL_MAX_CHARS]
    except OSError:
        return ""
    return ""


def _agent_first_user_text(agent_id: str, primary: Path) -> str:
    """First-user text for ``agent_id``, looking ACROSS its transcripts.

    ``primary`` is the transcript found in the session dir being rendered.
    Usually that file starts with the agent's spawn prompt and this is just
    ``_first_user_text(primary)``.

    It is NOT when the main-loop session was cleared/restarted while the
    agent was still running: the agent's transcript then CONTINUES as a new
    ``agent-<id>.jsonl`` under the NEW session id, beginning mid-stream with
    tool records — no ``role: user`` message, so no ``Queue item: q-XXXX``
    marker. Reading only that file loses the agent's attribution, which is
    exactly how three unrelated running items each rendered the other two
    items' owner agents as their children (2026-08-22).

    So when ``primary`` yields no marker we walk the agent's OTHER
    transcripts oldest-first (``_agent_transcripts``) and take the first one
    that DOES carry a marker. Falling back, in order: ``primary``'s own text
    (a label without a marker is still a good label), then the oldest
    non-empty text we saw. Returns "" when no transcript has a user message.
    """
    text = _first_user_text(primary)
    if _QUEUE_MARKER_RE.search(text):
        return text
    try:
        primary_key = primary.resolve()
    except OSError:
        primary_key = primary
    fallback = text
    for path in _agent_transcripts(agent_id):
        try:
            if path.resolve() == primary_key:
                continue
        except OSError:
            continue
        other = _first_user_text(path)
        if not other:
            continue
        if _QUEUE_MARKER_RE.search(other):
            return other
        if not fallback:
            fallback = other
    return fallback


def _session_subagent_dirs(session_id: str) -> list[Path]:
    """Resolve a session's ``subagents/`` dir(s) across both mount shapes.

    Returns the ``<root>/<session>/subagents`` dir when present, else every
    ``<root>/<project-slug>/<session>/subagents`` match (the two-level
    container layout). Path-traversal guarded; ``[]`` on bad id / no match.
    Shared by ``_list_session_subagents`` and ``_session_subagent_parent_map``
    so both walk identical directories.
    """
    if not _SESSION_ID_RE.match(session_id):
        return []
    root = Path(AGENTS_JSONL_ROOT)
    if not root.is_dir():
        return []
    candidates: list[Path] = []
    direct = root / session_id / "subagents"
    if direct.is_dir():
        candidates.append(direct)
    else:
        try:
            for project in root.iterdir():
                if not project.is_dir():
                    continue
                sub = project / session_id / "subagents"
                if sub.is_dir():
                    candidates.append(sub)
        except OSError:
            return []
    return candidates


def _session_subagent_parent_map(session_id: str) -> dict[str, str]:
    """Map ``child_agent_id -> parent_agent_id`` for a main-loop session.

    The on-disk layout is FLAT per session (every subagent transcript sits
    as a sibling under one ``subagents/`` dir, regardless of which agent
    spawned it). To recover the REAL spawn hierarchy we scan each
    transcript for the Agent/Task tool's launch records: when an agent fires
    ``Agent``/``Task`` in ``run_in_background`` mode the tool_result echoes
    the spawned child's id as ``agentId: <id> (internal ID ...)``. The agent
    whose transcript carries that record is the child's PARENT.

    This is the authoritative signal that tells a NESTED child apart from a
    co-bound peer: a nested child appears in this map (some session
    agent spawned it); a genuine retry was dispatched by the MAIN LOOP and so
    appears in NO subagent's transcript.

    Cheap + fail-soft: each transcript is read once (bounded by
    ``_PARENT_SCAN_MAX_BYTES``), with a per-line substring pre-filter before
    the JSON parse. Returns ``{}`` on any error / bad id. A child that two
    agents both claim keeps the FIRST writer seen (cycles are impossible on
    disk — a child is spawned by exactly one parent).
    """
    out: dict[str, str] = {}
    for sub_dir in _session_subagent_dirs(session_id):
        try:
            entries = list(sub_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            m = _SUBAGENT_FILE_RE.match(entry.name)
            if not m:
                continue
            parent_id = m.group(1)
            # Scan EVERY transcript this agent owns, not just the one in
            # this session dir: a spawn that happened before a main-loop
            # clear/restart is recorded in the PRE-clear file, so reading
            # only the post-clear continuation would lose the edge (and with
            # it the nesting) for every agent that outlived a clear.
            paths = _agent_transcripts(parent_id) or [entry]
            for path in paths:
                for child_id in _launched_children(path):
                    if child_id == parent_id:
                        continue  # never self-parent
                    out.setdefault(child_id, parent_id)
    return out


def _launched_children(transcript_path: Path) -> list[str]:
    """Extract the agent ids launched by the agent owning ``transcript_path``.

    Walks the transcript pairing each ``Agent``/``Task`` ``tool_use`` block
    with its matching ``tool_result`` (by ``tool_use_id``), and pulls the
    spawned child id from the result text (``agentId: <id>``). Only counts a
    launched id when it came from a result for a known Agent/Task tool_use,
    so an ``agentId:`` mention in arbitrary prose can't fabricate an edge.
    Bounded read; fail-soft (``[]`` on any error).
    """
    children: list[str] = []
    spawn_tool_use_ids: set[str] = set()
    try:
        with open(transcript_path, "r", encoding="utf-8", errors="replace") as f:
            read = 0
            for line in f:
                read += len(line)
                if read > _PARENT_SCAN_MAX_BYTES:
                    break
                # Cheap pre-filter: only lines that could carry a spawn or a
                # launch result are worth the JSON parse.
                if "tool_use" not in line and "agentId:" not in line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(rec, dict):
                    continue
                msg = rec.get("message")
                content = msg.get("content") if isinstance(msg, dict) else None
                if not isinstance(content, list):
                    continue
                for block in content:
                    if not isinstance(block, dict):
                        continue
                    btype = block.get("type")
                    if btype == "tool_use" and block.get("name") in (
                        "Agent",
                        "Task",
                    ):
                        bid = block.get("id")
                        if isinstance(bid, str):
                            spawn_tool_use_ids.add(bid)
                    elif btype == "tool_result":
                        tuid = block.get("tool_use_id")
                        if tuid not in spawn_tool_use_ids:
                            continue
                        mm = _LAUNCHED_AGENT_RE.search(
                            json.dumps(block.get("content"))
                        )
                        if mm:
                            children.append(mm.group(1))
    except OSError:
        return []
    return children


def _list_session_subagents(session_id: str) -> list[dict[str, Any]]:
    """Enumerate the subagents of a main-loop session.

    Given a parent ``session_id``, locate that session's ``subagents/`` dir
    under AGENTS_JSONL_ROOT (handling BOTH mount shapes exactly like
    ``_find_agent_jsonl``: ``<root>/<session>/subagents/`` first, then
    ``<root>/<project-slug>/<session>/subagents/``) and return one record per
    ``agent-*.jsonl`` file::

        {"subagent_id": <id>, "label": <short label>,
         "queue_id": <q-id from the spawn-prompt marker, or "">,
         "age_seconds": <now-mtime>, "age": <humanized>}

    Sorted most-recently-active first (mtime desc). Path-traversal guarded.
    Fail-soft: returns [] on any error / bad session id.
    """
    candidates = _session_subagent_dirs(session_id)
    if not candidates:
        return []

    now = time.time()
    # Dedup by subagent id, keeping the most-recently-modified transcript.
    best: dict[str, tuple[float, Path]] = {}
    for sub_dir in candidates:
        try:
            entries = list(sub_dir.iterdir())
        except OSError:
            continue
        for entry in entries:
            m = _SUBAGENT_FILE_RE.match(entry.name)
            if not m:
                continue
            sid = m.group(1)
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            prev = best.get(sid)
            if prev is None or mtime > prev[0]:
                best[sid] = (mtime, entry)

    out: list[dict[str, Any]] = []
    for sid, (mtime, path) in best.items():
        age_seconds = max(0.0, now - mtime)
        # Resolve the spawn prompt ACROSS the agent's transcripts, not just
        # the one in this session dir: after a main-loop clear/restart a
        # still-running agent continues into a NEW session file that starts
        # mid-stream (no user message, no marker), and its attribution lives
        # in the pre-clear file. See ``_agent_first_user_text``.
        first_user = _agent_first_user_text(sid, path)
        label = first_user or sid
        # Attribute the subagent to its owning queue item by parsing the
        # ``Queue item: q-XXXX`` marker the main loop seeds into every
        # spawn prompt (the same first-user text used for the label).
        # Empty string when the transcript predates / omits the marker, in
        # which case ``_build_subagent_tree`` renders NO node for it rather
        # than guessing (an unattributed agent is not evidence of kinship).
        m = _QUEUE_MARKER_RE.search(first_user)
        out.append(
            {
                "subagent_id": sid,
                "label": label,
                "queue_id": m.group(1) if m else "",
                "age_seconds": age_seconds,
                "age": _humanize_age(age_seconds),
                # Transcript mtime as unix seconds — anchor for the live-ticking
                # relative-age token (subagent-tree "age" re-renders on clock
                # ticks client-side).
                "age_epoch": mtime,
            }
        )
    out.sort(key=lambda r: r["age_seconds"])  # most-recently-active first
    return out


def _build_subagent_tree(
    item_id: str,
    owner_agent_id: str,
    session_subagents: list[dict[str, Any]],
    bindings: dict[str, str],
    parent_map: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Shape a running item's REAL subagent tree from authoritative bindings.

    ``session_subagents`` is the flat per-session list from
    ``_list_session_subagents`` (every ``agent-*.jsonl`` under the owner's
    parent main-loop session). ``bindings`` is ``agent_id -> queue_id`` from
    ``_load_agent_queue_bindings`` (the arm-hook source of truth).
    ``parent_map`` is ``child_agent_id -> parent_agent_id`` from
    ``_session_subagent_parent_map`` — the REAL spawn hierarchy reconstructed
    from the transcripts' Agent/Task launch records. ``None`` / ``{}`` means
    no hierarchy signal (legacy callers / pre-this-fix transcripts), in which
    case we degrade to a flat peer list (no spawn nesting available).

    The PRIOR tree kept every subagent bound to ``item_id`` (minus the owner)
    and labeled them ALL as ``kind="attempt"`` retry siblings. That was wrong
    on two counts. (1) For NESTED agents: when the owner agent (or one of its
    descendants) spawns a child agent, that child inherits the
    ``Queue item: q-XXXX`` line in its prompt, so it binds to the SAME
    ``item_id`` — and got mislabeled as "attempt 2", a false peer-retry of the
    owner. But it is the owner's CHILD, not a competing dispatch of the same
    work. (Observed: q-2026-06-19-7aa6 rendered owner ``a63d61`` + nested
    grandchild ``aaa255`` as ATTEMPT 1/2.) (2) For co-bound agents with NO
    spawn edge between them: labeling them "attempt N" (and later nesting the
    "older" under a "newer" live HEAD) inferred a retry/supersession
    relationship the data never recorded — they could just be DIFFERENT agents
    doing DIFFERENT work under the same q-id. (q-2026-06-23-1ae2: a464cd2cd527
    + a43122a0f2f9 had no parent->child edge — they are flat peers, not
    attempt 1/2.)

    The fix distinguishes spawn-children from co-bound peers using
    ``parent_map``:

      * **Authoritative attribution** — each subagent's owning queue id is
        ``bindings[agent_id]`` (falls back to the transcript-parsed marker
        ``queue_id`` only when the binding is missing, e.g. a transcript
        predating the arm-hook).
      * **Drop the self-nested owner** — the ``owner_agent_id`` agent IS
        this item's live dispatch; it is never emitted as a child node, but
        it IS the ROOT under which genuine nested children hang.
      * **Nested children → full spawn graph, ARBITRARY DEPTH** — every
        transcript that transitively descends from ``owner_agent_id`` in the
        spawn graph (reachable by walking ``parent_map`` parent links up to
        the owner) is a nested child. We BFS the owner'''s descendants and
        render each as ``kind="child"`` nested under its REAL parent, to full
        depth (grandchildren, great-grandchildren, ...). A descendant may bind
        to a DIFFERENT queue item than the owner (a subagent that re-seeded a
        fresh ``Queue item:`` line for its own child); it is STILL the owner'''s
        descendant on the spawn graph, so it nests here -- it is NOT severed
        and dropped. (That severing was the depth-1-only bug: the prior code
        kept only SAME-item agents as children, so the tree was pruned at the
        first descendant bound to a different item.)
      * **Co-bound peers (no spawn edge)** — a same-item agent that is NOT a
        descendant of the owner (no session agent spawned it). The binding
        data only records that these agent-ids were ASSOCIATED with this queue
        item; it does NOT encode a retry/supersession relationship, so we make
        NO such inference. They render as FLAT ``kind="peer"`` siblings,
        labeled neutrally (short id / first-prompt-line / timestamp) — never
        "attempt N", never nested under one another.
      * **Ancestors of the owner** — the agent that spawned the owner (and
        its own ancestors) is co-bound to this item for the same reason the
        owner is: the spawn prompt carried the ``Queue item:`` line down. It
        is NOT a subagent of the item, so it is excluded outright rather than
        rendered as a peer. (That was the duplicate: one agent showing as both
        the item's own row and one of its children, with two log streams.)
      * **Unrelated agents** — agents that are neither descendants of this
        owner nor same-item peers (e.g. another item'''s subtree) render under
        their own item'''s card; excluded here.

    Returns a list of node dicts. Each node carries the same display keys
    the template/refresh.js expect (``subagent_id``, ``label``, ``age``,
    ``age_seconds``, ``queue_id``) plus:

      * ``kind``     — ``"peer"`` (co-bound, no spawn edge to the owner) or
        ``"child"`` (genuine nested spawn descendant of the owner).
      * ``children`` — nested node list (always present, possibly empty) so
        the recursive template has a uniform shape to walk. Peers are flat
        (always ``[]``); only genuine spawn-children nest.

    NO-ATTRIBUTION CASE: when neither bindings nor transcript markers
    resolve for any sibling, the result is the owner's spawn descendants
    only — and an EMPTY list when there are none. We do NOT fall back to
    "every sibling in the session": those siblings are simply the other
    agents of the same main-loop session, and rendering them as this item's
    children invents a relationship the data never recorded (see the inline
    note at the top of the body for the incident this replaced).
    """
    pmap = parent_map or {}

    def _auth_qid(sa: dict[str, Any]) -> str:
        aid = sa.get("subagent_id", "")
        b = bindings.get(aid, "")
        if b:
            return b
        return sa.get("queue_id", "") or ""

    # NOTE: there is deliberately NO "no attribution anywhere" fallback. The
    # code here used to fall back to "every sibling in the session, minus the
    # owner" when neither bindings nor markers resolved, on the theory that a
    # rough tree beat an empty one. It does not: a session's subagents/ dir
    # holds EVERY agent of that main-loop session, so the fallback rendered
    # unrelated items' agents as this item's children. Three concurrently
    # running items each showed "Subagents (2)" listing the OTHER two items'
    # owner agents (2026-08-22) after the bindings file turned out to be
    # absent on that host AND a mid-flight session clear left every
    # transcript starting mid-stream with no spawn marker. The paths below
    # degrade honestly instead: with no attribution the peer filter matches
    # nothing, and only REAL spawn edges (``parent_map``, which is evidence,
    # not inference) still nest. An empty tree is the correct rendering of
    # "we cannot tell".

    # Authoritative path. The subagent tree is the REAL spawn graph rooted at
    # the owner agent, walked to ARBITRARY DEPTH. ``parent_map`` (pmap) is the
    # authoritative ``child -> parent`` edge set reconstructed from the
    # transcripts''' Agent/Task launch records, so a descendant N levels deep is
    # reachable by walking parent links up to the owner — REGARDLESS of which
    # queue item each descendant binds to.
    #
    # Two node classes:
    #
    #   * **Nested children** — every transcript that transitively descends
    #     from ``owner_agent_id`` in the spawn graph. These render as
    #     ``kind="child"`` nested under their REAL parent, to full depth. A
    #     descendant may carry a DIFFERENT ``Queue item: q-XXXX`` marker than
    #     the owner (a subagent that re-seeded a fresh queue line for its own
    #     child); it is still the owner'''s descendant on the spawn graph, so it
    #     MUST nest here rather than being severed and dropped. (This was the
    #     depth-1-only bug: the prior code filtered children to same-item
    #     agents only, pruning the graph wherever a descendant bound to a
    #     different item — so grandchildren/great-grandchildren vanished.)
    #   * **Co-bound peers (no spawn edge)** — agents bound to THIS item that
    #     are NOT descendants of the owner (no session agent spawned them). The
    #     binding only associates them with the q-id; it records no retry or
    #     supersession relationship, so we render them as FLAT ``kind="peer"``
    #     siblings, labeled neutrally — NOT "attempt N", NOT nested.
    #
    # Cycle-guarded (a child is spawned by exactly one parent on disk, so
    # cycles are impossible — but we guard defensively against a corrupt map).
    sa_by_id: dict[str, dict[str, Any]] = {
        sa.get("subagent_id", ""): sa for sa in session_subagents
    }

    # Inverse graph: parent -> [children], restricted to agents we actually
    # have a transcript for.
    children_of: dict[str, list[str]] = {}
    for child_id, parent_id in pmap.items():
        if child_id == parent_id:
            continue  # never self-edge
        if child_id not in sa_by_id:
            continue  # no transcript for this child; can't render a node
        children_of.setdefault(parent_id, []).append(child_id)

    # BFS the owner'''s descendants, building nested nodes as we go. ``visited``
    # both dedups and breaks any cycle. The owner itself is never emitted (it
    # IS the live dispatch of this item), but it anchors the tree.
    visited: set[str] = {owner_agent_id}
    descendant_ids: set[str] = set()
    roots: list[dict[str, Any]] = []
    node_for: dict[str, dict[str, Any]] = {}

    def _make_child_node(aid: str) -> dict[str, Any]:
        sa = sa_by_id.get(aid, {"subagent_id": aid, "label": aid})
        node = dict(sa)
        # Preserve the descendant'''s OWN owning-item attribution for display
        # (it may differ from item_id when a subagent re-seeded a queue line).
        node["queue_id"] = _auth_qid(sa) or item_id
        node["kind"] = "child"
        node["children"] = []
        return node

    # stack of (agent_id, parent_node_or_None). Parent None => top-level root.
    stack: list[tuple[str, dict[str, Any] | None]] = [(owner_agent_id, None)]
    while stack:
        cur, parent_node = stack.pop()
        for child_id in children_of.get(cur, []):
            if child_id in visited:
                continue
            visited.add(child_id)
            descendant_ids.add(child_id)
            node = _make_child_node(child_id)
            node_for[child_id] = node
            if parent_node is None:
                roots.append(node)
            else:
                parent_node["children"].append(node)
            stack.append((child_id, node))

    # Stable, chronological ordering at every level (most-recent first to
    # match _list_session_subagents).
    def _sort_children(nodes: list[dict[str, Any]]) -> None:
        nodes.sort(key=lambda n: n.get("age_seconds", 0.0))
        for n in nodes:
            _sort_children(n["children"])

    _sort_children(roots)

    # --- Co-bound subagents with NO spawn edge -> FLAT NEUTRAL PEERS. ---
    # A "peer" is a same-item agent that is NOT the owner and is NOT one of the
    # owner's spawn descendants. The binding data (agent_id -> queue_id) only
    # records that these agent-ids were ASSOCIATED with this queue item; it does
    # NOT encode any retry / supersession / ordering relationship between them.
    # Multiple agents under one queue id could just be DIFFERENT agents doing
    # DIFFERENT things (e.g. the main loop dispatched two independent agents
    # against the same scope, or rotated the q-id) -- there is NO basis to infer
    # one is a reiteration/supersession of another.
    #
    # So we render them as FLAT siblings (no nesting between them), labeled
    # NEUTRALLY by what actually distinguishes them -- short agent-id, first-
    # prompt-line/role (``label``), and timestamp (``age``). We do NOT label
    # them "attempt N", do NOT mark one a "live HEAD", and do NOT nest the
    # "older" ones under a "newer" one -- all of that was an unjustified
    # supersession inference (removed; see q-2026-06-23-7144). Genuine
    # parent->child spawn edges DO nest (handled above via ``parent_map`` ->
    # ``roots``, arbitrary depth) -- that is a real hierarchy and is kept.
    #
    # Most-recently-active first (matches the ``roots`` sort and
    # ``_list_session_subagents``).
    #
    # An ANCESTOR of the owner is not a peer of it — it is the agent that
    # spawned it (transitively). It is co-bound to this item for the same
    # reason the owner is (the child inherited the ``Queue item:`` line), so
    # the peer filter below would otherwise render THE SPAWNING AGENT as one
    # of this item's subagents. Owner resolution re-roots to the spawn root
    # precisely so this set is normally empty; the guard covers the case where
    # it could not (e.g. the ancestor has no active-agents record at all), and
    # it is the same evidence either way: a recorded spawn edge.
    ancestor_ids: set[str] = set()
    cur = owner_agent_id
    while True:
        parent = pmap.get(cur)
        if not parent or parent == owner_agent_id or parent in ancestor_ids:
            break
        ancestor_ids.add(parent)
        cur = parent

    peers = [
        sa
        for sa in session_subagents
        if _auth_qid(sa) == item_id
        and sa.get("subagent_id") != owner_agent_id
        and sa.get("subagent_id", "") not in descendant_ids
        and sa.get("subagent_id", "") not in ancestor_ids
    ]
    peers.sort(key=lambda sa: sa.get("age_seconds", 0.0))
    peer_nodes: list[dict[str, Any]] = []
    for sa in peers:
        node = dict(sa)
        node["queue_id"] = item_id
        node["kind"] = "peer"
        node["children"] = []  # flat -- no supersession nesting
        peer_nodes.append(node)

    # Co-bound peers first (flat, neutral), then the live dispatch's genuine
    # nested spawn-children.
    return peer_nodes + roots


def _format_sse(data: dict[str, Any], *, event_id: int | None = None) -> bytes:
    """Encode a dict as a single SSE event.

    When ``event_id`` is given, an ``id:`` line is prepended. The browser's
    native ``EventSource`` echoes the last seen ``id`` back as the
    ``Last-Event-ID`` header on auto-reconnect, which the stream endpoints
    honor as a resume cursor (the byte offset into the tailed file). Without
    an ``id:`` line a reconnect has no cursor and the server re-backfills the
    recent tail, producing duplicate log lines and a visible "reconnecting"
    flicker — the bug this resume mechanism fixes.

    Returns bytes so the surrounding Response can use
    ``direct_passthrough=True`` (which requires byte chunks per WSGI
    PEP-3333). Without this, gunicorn raises
    ``TypeError('...' is not a byte')`` on every yielded frame.
    """
    body = "data: " + json.dumps(data, separators=(",", ":")) + "\n\n"
    if event_id is not None:
        body = f"id: {event_id}\n" + body
    return body.encode("utf-8")


def _enable_socket_keepalive(environ: dict) -> None:
    """Enable SO_KEEPALIVE (and, where supported, tune the probe timers) on the
    client socket backing an SSE request.

    A long-lived live-tail can sit idle between log lines for minutes. The
    app already emits a ``: keep-alive`` comment every ``SSE_KEEPALIVE_SECONDS``
    to defeat proxy idle timeouts, but kernel TCP keepalive adds a second,
    lower layer of liveness: the OS probes the peer directly and tears down a
    genuinely dead connection promptly, so the worker's generator gets a clean
    ``GeneratorExit`` instead of hanging on a half-open socket (which would
    otherwise occupy a worker thread until the lifetime cap).

    Best-effort: gunicorn exposes the client socket on
    ``environ['gunicorn.socket']``; under another WSGI server (or in tests) the
    key/options may be missing, so every step is guarded.
    """
    import socket

    sock = environ.get("gunicorn.socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    except OSError:
        return
    # Linux-only timer knobs: start probing after 30s idle, every 10s, drop
    # after 3 missed probes (~60s to detect a dead peer). Each is optional.
    for opt_name, value in (
        ("TCP_KEEPIDLE", 30),
        ("TCP_KEEPINTVL", 10),
        ("TCP_KEEPCNT", 3),
    ):
        opt = getattr(socket, opt_name, None)
        if opt is None:
            continue
        try:
            sock.setsockopt(socket.IPPROTO_TCP, opt, value)
        except OSError:
            pass


def _format_sse_comment(text: str) -> bytes:
    """SSE comment line — used as a keep-alive ping. Browsers ignore it.

    Returns bytes for ``direct_passthrough=True`` compatibility (same
    rationale as ``_format_sse``).
    """
    return f": {text}\n\n".encode("utf-8")


def _parse_sse_since(req) -> int | None:
    """Resolve the SSE resume cursor for a stream request.

    Prefers an explicit ``?since=<offset>`` query parameter; otherwise falls
    back to the standard ``Last-Event-ID`` header the browser's native
    ``EventSource`` sends automatically on auto-reconnect. Returns a
    non-negative int byte offset, or ``None`` when neither is present / parses.
    """
    since = req.args.get("since", type=int)
    if since is None:
        last_event_id = req.headers.get("Last-Event-ID")
        if last_event_id:
            try:
                since = int(last_event_id)
            except (TypeError, ValueError):
                since = None
    if since is not None and since < 0:
        return None
    return since


def _collapse_transient_runs(
    segments: list[tuple[str, bool]],
) -> list[tuple[str, bool]]:
    """Collapse consecutive ``transient=True`` segments to their LAST frame.

    Used ONLY by the backfill code path — the live-tail keeps every
    transient frame on the wire so the front-end can render the in-place
    rewrite animation. For backfill the user has just opened the modal:
    showing 1000s of historical rsync progress frames is noise and
    starves the line budget. We want them to see the FINAL state of each
    transient run (the last `\\r`-terminated frame before a `\\n`
    graduates the line, or the bare trailing transient at EOF) plus all
    permanent lines.

    Input: ``[(text, transient)]`` from ``_split_cr_lf_segments``.
    Output: same shape, with runs of ``transient=True`` collapsed.

    Examples (``T``=transient, ``F``=permanent)::

        T T T F  ->  T F        (keep last transient before the LF graduates)
        T T T    ->  T          (bare trailing transient run at EOF)
        F T F    ->  F T F      (single transient untouched)
        F F      ->  F F        (no transients, no change)
    """
    if not segments:
        return segments
    out: list[tuple[str, bool]] = []
    last_transient: tuple[str, bool] | None = None
    for text, transient in segments:
        if transient:
            last_transient = (text, transient)
        else:
            if last_transient is not None:
                out.append(last_transient)
                last_transient = None
            out.append((text, transient))
    if last_transient is not None:
        out.append(last_transient)
    return out


def _split_cr_lf_segments(
    buf: str, *, flush_remainder: bool = False
) -> tuple[list[tuple[str, bool]], str]:
    """Split a text buffer on BOTH ``\\r`` and ``\\n`` terminators.

    Used by the workload tail/replay paths so single-line in-place
    progress updates (``rsync --info=progress2``, ``curl``, bare
    ``printf "\\r"`` loops) surface to the client as transient segments
    that the front-end can render as one updating row rather than
    thousands of stacked rows.

    Returns ``(segments, remainder)`` where each segment is
    ``(text, transient)``:
      * ``transient=True``  — segment ended with a ``\\r`` (progress
        update; the next segment should REPLACE this one in the UI).
      * ``transient=False`` — segment ended with a ``\\n`` (or
        ``\\r\\n`` — collapsed to a single ``\\n`` terminator); the
        segment "graduates" to permanent.

    ``remainder`` is the unterminated tail; the caller is expected to
    prepend it to the next chunk so terminators that straddle a chunk
    boundary (notably ``\\r\\n`` arriving across two reads) collapse
    correctly.

    ``flush_remainder=True`` emits any unterminated tail as a final
    ``transient=False`` segment — used at workload exit / archive EOF
    so the last line of a producer that didn't end with a newline is
    still surfaced. (We treat it as permanent because there will be no
    further segments to replace it.) ``remainder`` is empty in that case.
    """
    segments: list[tuple[str, bool]] = []
    i = 0
    start = 0
    n = len(buf)
    while i < n:
        ch = buf[i]
        if ch == "\n":
            segments.append((buf[start:i], False))
            i += 1
            start = i
        elif ch == "\r":
            # Lookahead for \r\n. If the buffer ends in a bare \r AND
            # we're not flushing, defer — the next chunk might start
            # with \n, in which case it would be a single \r\n terminator.
            if i + 1 < n:
                if buf[i + 1] == "\n":
                    segments.append((buf[start:i], False))
                    i += 2
                    start = i
                else:
                    segments.append((buf[start:i], True))
                    i += 1
                    start = i
            else:
                # Bare \r at end-of-buffer.
                if flush_remainder:
                    segments.append((buf[start:i], True))
                    i += 1
                    start = i
                else:
                    # Stop here; carry \r + everything after as remainder
                    # so the next read can fuse a possible \n.
                    break
        else:
            i += 1
    remainder = buf[start:]
    if flush_remainder and remainder:
        segments.append((remainder, False))
        remainder = ""
    return segments, remainder


def _pending_transient_frame(pending: str) -> str | None:
    """The in-place (transient) progress frame currently buffered in
    ``pending`` but not yet graduated by a terminator, or ``None``.

    The live-tail follow loop holds a trailing bare-``\r`` frame (or a
    long unterminated tail) in ``pending`` so a ``\r\n`` straddling the
    next read can fuse. But a pure-``\r`` progress producer (download
    bars: ``downloaded 7.3 MB\r`` rewriting in place, no newline) never
    emits a ``\n``, so without surfacing the buffered frame the live
    tail goes deaf after backfill. At EOF we speculatively surface this
    frame as a transient line; the front-end replaces it in place, and a
    later ``\r\n`` still fuses correctly because ``pending`` is left
    intact.
    """
    if not pending:
        return None
    body = pending[:-1] if pending.endswith("\r") else pending
    cut = max(body.rfind("\n"), body.rfind("\r"))
    return body[cut + 1:] if cut >= 0 else body


# ---------------------------------------------------------------------------
# PER-LINE TIMESTAMPS IN PLAIN-TEXT LOGS
# ---------------------------------------------------------------------------
# Workload wrappers pipe their payload through ``claude-watch workload stamp``,
# so each line of ``<label>.output`` begins with ``date -Iseconds`` and one
# space. We split that prefix back off HERE, server-side, and ship it as the
# frame's ``source_ts`` — so every consumer (the multitail panes, the
# single-item log modal, the archived-output view) gets the line's own time
# from one parser instead of three regexes.
#
# BACK-COMPAT IS THE POINT. Every log file written before stamping existed —
# and any hostjob log written before the runner began stamping its own lines
# (it now prefixes each line at write time, same shape) — has no prefix, and those lines must render exactly as they always
# did. So a line with no recognisable stamp keeps its text verbatim and gets
# NO ``source_ts`` key at all, which is the same thing the front end has always
# received. The two shapes mix freely inside one pane: a stamped line shows a
# time, an unstamped one shows nothing, and no time is ever invented for the
# second kind (the arrival time in a browser is not the log's time — see
# static/multitail.js).
#
# The pattern is deliberately NARROW: a full RFC3339 datetime with the ``T``
# separator AND an explicit offset (or ``Z``), followed by whitespace and a
# non-empty remainder. Prose rarely opens that way, so a log line that happens
# to start with a date (``2026-05-01 promoted 3 shows``) is left alone rather
# than being silently retitled as a timestamp.
_LINE_TS_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2}))[ \t]+"
)


def _split_line_ts(text: str) -> tuple[str, str]:
    """``(source_ts, remaining_text)`` for one plain-text log line.

    ``("", text)`` — text untouched — when the line carries no recognisable
    per-line stamp. When stamps are STACKED (a workload runner stamp in front
    of a producer's own stamp, e.g. a CI line relayed through a stamped
    workload) the OUTERMOST one is the line's time and every further leading
    stamp is stripped from the text too, so a pane never shows a second
    timestamp inside the body next to the timestamp column.
    """
    if not text:
        return "", text
    m = _LINE_TS_RE.match(text)
    if not m:
        return "", text
    ts = m.group(1)
    body = text[m.end():]
    while True:
        m2 = _LINE_TS_RE.match(body)
        if not m2 or not body[m2.end():]:
            break
        body = body[m2.end():]
    if not body:
        # A line whose whole content is a timestamp has no body to attach it
        # to; keep it as text so it is still visible.
        return "", text
    return ts, body


def _plain_line_event(text: str, transient: bool) -> dict[str, Any]:
    """One ``workload_line`` SSE frame for a plain-text log line.

    The single constructor for this frame shape (workload tail, hostjob tail,
    broker relay, archived output). ``source_ts`` is present only when the
    producer actually stamped the line.
    """
    ts, body = _split_line_ts(text)
    ev: dict[str, Any] = {
        "type": "event",
        "kind": "workload_line",
        "text": body,
        "transient": transient,
    }
    if ts:
        ev["source_ts"] = ts
    return ev


def _tail_jsonl(path: Path, since: int | None = None) -> Iterator[bytes]:
    """Generator yielding SSE events for a tailed agent JSONL.

    Opens the file in tail mode: backfill the last ``SSE_TAIL_BACKFILL_LINES``
    so the viewer has immediate context, then poll for new lines.
    Emits a comment every ``SSE_KEEPALIVE_SECONDS`` while idle so the
    EventSource stays open through proxies. Stops after
    ``SSE_TAIL_MAX_IDLE_SECONDS`` of no new data, or
    ``SSE_TAIL_MAX_LIFETIME_SECONDS`` total.

    Each yielded chunk is a complete SSE frame; the caller emits them
    verbatim into the response body.

    ``since`` is a resume cursor: the byte offset (the ``id:`` of the last
    frame the client already received). When it points inside the current
    file we seek there and skip the backfill entirely — so a reconnecting
    EventSource fetches only the delta appended since it dropped, instead of
    re-receiving the recent tail (which appeared as duplicate lines + a
    "reconnecting" flicker). Each data frame carries ``id: <offset>`` where
    ``<offset>`` is the file position immediately AFTER that line, so the
    next reconnect resumes from exactly the right place. ``since`` of ``None``
    (or one that no longer fits the file — truncation/rotation) falls back to
    the normal backfill-from-tail behavior.
    """
    started = time.monotonic()
    last_data_at = started
    last_keepalive_at = started

    yield _format_sse({
        "type": "meta",
        "kind": "stream-start",
        "path": str(path),
        "ts": time.time(),
    })

    try:
        f = open(path, "r", encoding="utf-8", errors="replace")
    except OSError as exc:
        yield _format_sse({"type": "error", "kind": "open-failed", "error": str(exc)})
        return

    try:
        # Decide whether this is a fresh open (backfill from the tail) or a
        # reconnect resume (seek to the client's cursor, no backfill).
        resume_offset: int | None = None
        if since is not None and since > 0:
            try:
                file_size = os.fstat(f.fileno()).st_size
            except OSError:
                file_size = None
            # Only honor the cursor if it still fits the file. A larger-than-
            # file cursor means the file was truncated/rotated under us; fall
            # back to a normal backfill so the viewer isn't left blank.
            if file_size is not None and since <= file_size:
                resume_offset = since

        if resume_offset is not None:
            f.seek(resume_offset)
            yield _format_sse({
                "type": "meta",
                "kind": "resumed",
                "since": resume_offset,
            })
        else:
            # Backfill: read the tail N lines and emit each with an ``id:``
            # carrying the EXACT byte offset at its end-of-line. We read the
            # raw bytes (not the text handle) so the cursor is a true file
            # offset — re-encoding decoded text would drift on any byte that
            # decoded to U+FFFD, and a drifted cursor would seek to the wrong
            # place on the next reconnect. The text handle ``f`` is only used
            # for the post-backfill tail loop (repositioned to EOF below).
            try:
                with open(path, "rb") as bf:
                    raw_lines = bf.readlines()
            except OSError as exc:
                yield _format_sse({"type": "error", "kind": "read-failed", "error": str(exc)})
                return
            head = raw_lines[:-SSE_TAIL_BACKFILL_LINES] if SSE_TAIL_BACKFILL_LINES else raw_lines
            backfill = raw_lines[-SSE_TAIL_BACKFILL_LINES:] if SSE_TAIL_BACKFILL_LINES else []
            # Running byte offset: bytes of every line BEFORE the window.
            offset = sum(len(b) for b in head)

            if backfill:
                yield _format_sse({
                    "type": "meta",
                    "kind": "backfill-begin",
                    "lines": len(backfill),
                })
                for raw in backfill:
                    offset += len(raw)  # exact: offset at END of this line
                    line = raw.decode("utf-8", "replace").rstrip("\n")
                    if line:
                        yield _format_sse(_parse_jsonl_line(line), event_id=offset)
                        last_data_at = time.monotonic()
                yield _format_sse({"type": "meta", "kind": "backfill-end"})
            # Position the text handle at true EOF so the tail loop reads only
            # newly-appended bytes. f.tell() there matches the byte ``offset``.
            f.seek(0, os.SEEK_END)

        # Tail loop.
        while True:
            line = f.readline()
            if line:
                # f.tell() after a readline() is the byte offset of the NEXT
                # line — exactly the resume cursor we want to hand the client.
                try:
                    cursor = f.tell()
                except OSError:
                    cursor = None
                line = line.rstrip("\n")
                if line:
                    yield _format_sse(_parse_jsonl_line(line), event_id=cursor)
                    last_data_at = time.monotonic()
                continue
            now = time.monotonic()
            if now - last_data_at > SSE_TAIL_MAX_IDLE_SECONDS:
                yield _format_sse({
                    "type": "meta",
                    "kind": "idle-timeout",
                    "idle_seconds": int(now - last_data_at),
                })
                return
            if now - started > SSE_TAIL_MAX_LIFETIME_SECONDS:
                yield _format_sse({
                    "type": "meta",
                    "kind": "lifetime-timeout",
                    "seconds": int(now - started),
                })
                return
            if now - last_keepalive_at > SSE_KEEPALIVE_SECONDS:
                yield _format_sse_comment(f"keep-alive {int(now - started)}s")
                last_keepalive_at = now
            time.sleep(SSE_TAIL_POLL_SECONDS)
    except GeneratorExit:
        # Client disconnected — nothing to clean up; the file handle
        # closes via the finally below.
        return
    finally:
        try:
            f.close()
        except OSError:
            pass


def _tail_workload_output(label: str) -> Iterator[bytes]:
    """Generator yielding SSE events for a tailed workload output file.

    Workload files are line-oriented plain text (NOT JSONL); each appended
    line becomes one ``{"type":"event","kind":"workload_line","text":...}``
    SSE frame. The companion ``<label>.exit`` file is written by the
    workload runner when the process exits — its presence (after we've
    drained the output file) terminates the stream with a single
    ``workload-end`` meta frame so the front-end can flip the status to
    ``done``.

    Same backfill / keepalive / timeout knobs as ``_tail_jsonl``.
    """
    started = time.monotonic()
    last_data_at = started
    last_keepalive_at = started

    out_path = Path(WORKLOAD_LOG_DIR) / f"{label}.output"
    exit_path = Path(WORKLOAD_LOG_DIR) / f"{label}.exit"

    yield _format_sse({
        "type": "meta",
        "kind": "stream-start",
        "mode": "workload",
        "path": str(out_path),
        "label": label,
        "ts": time.time(),
    })

    try:
        # newline="" disables Python's universal-newlines translation so
        # bare \r bytes survive into the buffer for _split_cr_lf_segments
        # to see. Without this, the default newline=None mode rewrites
        # both \r\n AND lone \r to \n during read(), erasing the very
        # signal we need to detect rsync-style progress frames.
        f = open(out_path, "r", encoding="utf-8", errors="replace", newline="")
    except OSError as exc:
        yield _format_sse({"type": "error", "kind": "open-failed", "error": str(exc)})
        return

    def _emit_end(reason: str) -> Iterator[bytes]:
        # Best-effort exit code surfacing — short read of the .exit file
        # if present. Non-fatal if read fails.
        exit_code: Any = None
        try:
            with open(exit_path, "r", encoding="utf-8", errors="replace") as ef:
                raw = ef.read().strip()
                if raw:
                    try:
                        exit_code = int(raw.split()[0])
                    except (ValueError, IndexError):
                        exit_code = raw[:32]
        except OSError:
            pass
        yield _format_sse({
            "type": "meta",
            "kind": "workload-end",
            "label": label,
            "reason": reason,
            "exit_code": exit_code,
        })

    # Read buffer carried across iterations so CR/LF terminators that
    # straddle a chunk boundary fuse correctly (notably \r\n split across
    # two reads). _split_cr_lf_segments returns (segments, remainder).
    pending = ""
    # Chunk size for the byte-level read loop. The producer writes line
    # at a time so anything in the 4–64 KB range is fine; 8 KB matches
    # typical pipe buffer sizes.
    READ_CHUNK = 8192

    try:
        # Backfill: read the whole file, split on \r AND \n, take tail N
        # segments. For an archived rsync-style log this means the user
        # sees the FINAL progress line + the trailing "done" rather than
        # 1000s of stacked progress rows.
        try:
            initial = f.read()
        except OSError as exc:
            yield _format_sse({"type": "error", "kind": "read-failed", "error": str(exc)})
            return
        # For backfill we flush any unterminated tail as a permanent
        # segment — the file at this point is whatever the producer has
        # written so far; if it's mid-line we'd rather surface it than
        # hide it. The tail loop below starts fresh from the live EOF.
        backfill_segments, _ = _split_cr_lf_segments(initial, flush_remainder=True)
        # Collapse consecutive transient (\r-terminated) frames to their
        # LAST member BEFORE applying the line-budget trim. Without this,
        # a long rsync (1000s of progress frames in the .output) eats the
        # entire 200-line budget with mid-flight progress percentages and
        # the actual context (stv-promote header, file completions,
        # earlier shows) falls off the top. q-2026-05-13-65b0. The live
        # tail path is UNCHANGED — every transient still streams so the
        # front-end can animate in-place rewrites.
        backfill_segments = _collapse_transient_runs(backfill_segments)
        if len(backfill_segments) > SSE_TAIL_BACKFILL_LINES:
            backfill_segments = backfill_segments[-SSE_TAIL_BACKFILL_LINES:]

        if backfill_segments:
            yield _format_sse({
                "type": "meta",
                "kind": "backfill-begin",
                "lines": len(backfill_segments),
            })
            for text, transient in backfill_segments:
                yield _format_sse(_plain_line_event(text, transient))
                last_data_at = time.monotonic()
            yield _format_sse({"type": "meta", "kind": "backfill-end"})

        # Track the last transient (\r-terminated) frame we yielded so we
        # can (a) suppress consecutive duplicates and (b) speculatively
        # surface a buffered \r progress frame at EOF without re-emitting
        # an unchanged one.
        last_transient: str | None = None
        # Tail loop. Terminate as soon as we observe the .exit file AND
        # have drained the output file at EOF — that ordering avoids
        # cutting off the last line of a workload that exits between
        # reads.
        while True:
            chunk = f.read(READ_CHUNK)
            if chunk:
                pending += chunk
                segments, pending = _split_cr_lf_segments(pending)
                for text, transient in segments:
                    if transient and text == last_transient:
                        continue
                    yield _format_sse(_plain_line_event(text, transient))
                    last_transient = text if transient else None
                    last_data_at = time.monotonic()
                continue
            # EOF — check if the workload has exited.
            if exit_path.exists():
                # One more read in case bytes were appended between the
                # last poll and the exit check.
                trailing = f.read()
                if trailing:
                    pending += trailing
                segments, _ = _split_cr_lf_segments(pending, flush_remainder=True)
                pending = ""
                for text, transient in segments:
                    if transient and text == last_transient:
                        continue
                    yield _format_sse(_plain_line_event(text, transient))
                    last_transient = text if transient else None
                yield from _emit_end("exit")
                return
            # No chunk and not yet terminal: speculatively surface the
            # buffered transient (\r) progress frame. A pure-\r producer
            # (download bars, no trailing \n) leaves its latest frame
            # stuck in `pending` forever otherwise, so the live tail goes
            # deaf after backfill while the file grows. We do NOT consume
            # `pending` — leaving it intact lets a future \r\n still fuse.
            # The `!= last_transient` guard makes this cheap + idempotent
            # (the front-end replaces the transient row in place), and an
            # UNCHANGED frame is skipped so a genuinely stalled producer
            # still idle-times-out (only CHANGED frames bump last_data_at).
            spec = _pending_transient_frame(pending)
            if spec is not None and spec != last_transient:
                yield _format_sse(_plain_line_event(spec, True))
                last_transient = spec
                last_data_at = time.monotonic()
            now = time.monotonic()
            if now - last_data_at > SSE_TAIL_MAX_IDLE_SECONDS:
                yield _format_sse({
                    "type": "meta",
                    "kind": "idle-timeout",
                    "idle_seconds": int(now - last_data_at),
                })
                return
            if now - started > SSE_TAIL_MAX_LIFETIME_SECONDS:
                yield _format_sse({
                    "type": "meta",
                    "kind": "lifetime-timeout",
                    "seconds": int(now - started),
                })
                return
            if now - last_keepalive_at > SSE_KEEPALIVE_SECONDS:
                yield _format_sse_comment(f"keep-alive {int(now - started)}s")
                last_keepalive_at = now
            time.sleep(SSE_TAIL_POLL_SECONDS)
    except GeneratorExit:
        return
    finally:
        try:
            f.close()
        except OSError:
            pass


def _hostjob_item_terminal(label: str, qid: str | None = None) -> bool:
    """Return True once the hostjob-bound queue item has left a running
    state (done / abandoned / blocked / vanished).

    hostjob has NO `.exit` sidecar like workload — the runner instead
    flips the queue item to done/abandoned on completion. So the live
    tail uses the queue item's terminal status as its end-of-stream
    signal. We re-read the queue (uncached) so a just-flipped status is
    observed promptly. Fail-soft: any read error returns False so the
    tail keeps following rather than cutting off a live log.

    A label can be re-run, leaving several queue rows with the same
    ``hostjob:<label>`` scope (older finished runs plus the live one).
    When ``qid`` names one of those rows, that row's own status decides.
    Otherwise the label is terminal only if no matching row is still
    running / pending, so a stale finished row never ends a live stream.
    """
    data, err = _read_queue()
    if err is not None or not isinstance(data, dict):
        return False
    matched = False
    for it in data.get("items", []) or []:
        if not isinstance(it, dict):
            continue
        if _extract_hostjob_label(it.get("scope") or []) != label:
            continue
        status = it.get("status")
        live = status in ("running", "pending")
        if qid and it.get("id") == qid:
            return not live
        matched = True
        if live and not qid:
            return False
    if qid and matched:
        # The requested row vanished but other runs of the label exist:
        # fall back to the label-wide view.
        return _hostjob_item_terminal(label)
    # No matching item in the queue (pruned / archived) -> terminal.
    return True


def _tail_hostjob_output(label: str, qid: str | None = None) -> Iterator[bytes]:
    """Generator yielding SSE events for a tailed hostjob output file.

    Mirrors ``_tail_workload_output`` (same line-oriented plain-text wire
    format, same backfill / keepalive / timeout knobs, same CR/LF
    transient handling) with two hostjob-specific differences:

      * Path shape: hostjob nests the log inside a per-label dir, so we
        tail ``<HOSTJOB_LOG_DIR>/<label>/log`` rather than the flat
        ``<label>.output``.
      * End-of-stream: hostjob writes NO ``.exit`` sidecar. The runner
        flips the bound queue item to done/abandoned on completion, so we
        poll that terminal status (``_hostjob_item_terminal``) as the
        stop signal.
    """
    started = time.monotonic()
    last_data_at = started
    last_keepalive_at = started

    out_path = _hostjob_log_path(label)

    yield _format_sse({
        "type": "meta",
        "kind": "stream-start",
        "mode": "hostjob",
        "path": str(out_path),
        "label": label,
        "ts": time.time(),
    })

    try:
        # newline="" — preserve bare \r so _split_cr_lf_segments sees
        # rsync-style progress frames (same rationale as the workload tail).
        f = open(out_path, "r", encoding="utf-8", errors="replace", newline="")
    except OSError as exc:
        yield _format_sse({"type": "error", "kind": "open-failed", "error": str(exc)})
        return

    def _emit_end(reason: str) -> Iterator[bytes]:
        # hostjob has no .exit file; the runner emits the exit_code on the
        # claude-event + flips the queue item. We surface a terminal frame
        # without an exit_code (None) — the front-end flips to done off the
        # queue status, same as it would for any terminal item.
        yield _format_sse({
            "type": "meta",
            "kind": "workload-end",
            "label": label,
            "reason": reason,
            "exit_code": None,
        })

    pending = ""
    READ_CHUNK = 8192

    try:
        try:
            initial = f.read()
        except OSError as exc:
            yield _format_sse({"type": "error", "kind": "read-failed", "error": str(exc)})
            return
        backfill_segments, _ = _split_cr_lf_segments(initial, flush_remainder=True)
        backfill_segments = _collapse_transient_runs(backfill_segments)
        if len(backfill_segments) > SSE_TAIL_BACKFILL_LINES:
            backfill_segments = backfill_segments[-SSE_TAIL_BACKFILL_LINES:]

        if backfill_segments:
            yield _format_sse({
                "type": "meta",
                "kind": "backfill-begin",
                "lines": len(backfill_segments),
            })
            for text, transient in backfill_segments:
                yield _format_sse(_plain_line_event(text, transient))
                last_data_at = time.monotonic()
            yield _format_sse({"type": "meta", "kind": "backfill-end"})

        # Track the last transient (\r-terminated) frame we yielded so we
        # can (a) suppress consecutive duplicates and (b) speculatively
        # surface a buffered \r progress frame at EOF without re-emitting
        # an unchanged one. Shared across the broker-live and file-fallback
        # paths so a switch between them does not re-emit an unchanged row.
        last_transient: str | None = None

        def _drain_pending_terminal() -> Iterator[bytes]:
            # Shared terminal drain: flush any buffered file tail through the
            # CR/LF splitter, emit the last lines, then the end frame. The
            # file is fully coherent once the host writer has closed it (the
            # job is terminal), so the trailing bytes are authoritative.
            nonlocal pending, last_transient
            try:
                trailing = f.read()
            except OSError:
                trailing = ""
            if trailing:
                pending += trailing
            segments, _ = _split_cr_lf_segments(pending, flush_remainder=True)
            pending = ""
            for text, transient in segments:
                if transient and text == last_transient:
                    continue
                yield _format_sse(_plain_line_event(text, transient))
                last_transient = text if transient else None
            yield from _emit_end("terminal")

        def _emit_segments_from(buf: str) -> Iterator[bytes]:
            # Push complete CR/LF segments out of `pending` (mutated in
            # place), applying the same transient de-dup the file path uses.
            nonlocal pending, last_transient, last_data_at
            pending = buf
            segments, pending = _split_cr_lf_segments(pending)
            for text, transient in segments:
                if transient and text == last_transient:
                    continue
                yield _format_sse(_plain_line_event(text, transient))
                last_transient = text if transient else None
                last_data_at = time.monotonic()

        def _relay_broker_live() -> Iterator[bytes]:
            # LIVE-delta path: subscribe to the host-side broker SSE and
            # relay each line into the same workload_line frames. The broker
            # transport is a plain loopback TCP socket reached over
            # `host.docker.internal`, so it is fully host<->guest coherent —
            # the VirtioFS coherence gap that freezes the bind-mount tail
            # does NOT apply here.
            #
            # CONTRACT (matches the broker's `_send_line`): the broker
            # forwards COMPLETE lines, terminator stripped. We re-run each
            # delivered line through `_split_cr_lf_segments` (re-appending a
            # \n so a permanent line graduates; a bare-\r progress line stays
            # transient) so CR/LF transient handling is IDENTICAL to the
            # file-backfill path.
            #
            # Yields frames on success. Raises on ANY broker error
            # (connection refused / timeout / malformed / mid-stream drop) so
            # the caller falls back to the file-poll loop and behavior is
            # never worse than the pre-broker code.
            url = HOSTJOB_BROKER_URL.rstrip("/") + "/tail/" + label
            # Short connect timeout so an absent broker fails FAST into the
            # file fallback rather than stalling the modal.
            resp = urllib.request.urlopen(url, timeout=3)
            try:
                while True:
                    # Terminal check first so a job that finished before/while
                    # we subscribed still closes the stream promptly. The
                    # final bytes live in the (coherent-on-close) file, so we
                    # drain the file tail, not the broker, at end-of-stream.
                    if _hostjob_item_terminal(label, qid):
                        yield from _drain_pending_terminal()
                        return
                    raw = resp.readline()
                    if raw:
                        line = raw.decode("utf-8", "replace")
                        if line.startswith("data:"):
                            payload = line[len("data:"):]
                            if payload.startswith(" "):
                                payload = payload[1:]
                            payload = payload.rstrip("\n")
                            if payload == "":
                                # SSE event boundary (blank line) — ignore.
                                continue
                            # Re-graduate via the CR/LF splitter: a normal
                            # line gets a \n so it is permanent; a bare-\r
                            # progress line stays transient.
                            graduated = (
                                payload if payload.endswith("\r")
                                else payload + "\n"
                            )
                            yield from _emit_segments_from(graduated)
                        # SSE comments (": keep-alive") + other lines: skip.
                        continue
                    # readline() returned b"" -> broker closed the stream.
                    # The common cause is the job FINISHING: the reaper stops
                    # feeding and the connection winds down right around the
                    # moment the queue item flips terminal. Give that flip a
                    # brief grace to propagate (the file is the source of
                    # truth) so a clean completion drains + ends WITHOUT a
                    # spurious broker-fallback frame. Only a stream that drops
                    # while the item is still genuinely running is treated as
                    # a broker error worth falling back to the file for.
                    for _ in range(20):  # ~2s grace
                        if _hostjob_item_terminal(label, qid):
                            yield from _drain_pending_terminal()
                            return
                        time.sleep(0.1)
                    raise OSError("broker stream closed before item terminal")
            finally:
                try:
                    resp.close()
                except Exception:
                    pass

        # Prefer the broker (coherent live transport). On ANY broker error,
        # fall back to the file-poll loop so behavior is never worse than the
        # pre-broker code. The fallback re-reads from the file handle's
        # current position, so no bytes are lost on the switch (the broker
        # only ever delivered lines that were ALSO appended to the file).
        try:
            yield from _relay_broker_live()
            return
        except GeneratorExit:
            return
        except Exception as exc:
            yield _format_sse({
                "type": "meta",
                "kind": "broker-fallback",
                "reason": str(exc),
            })

        # File-poll fallback (the pre-broker behavior, preserved verbatim).
        # Tail loop: terminate once the bound queue item reaches a terminal
        # status AND we've drained the log at EOF — that ordering avoids
        # cutting off the last line of a job that exits between reads.
        while True:
            chunk = f.read(READ_CHUNK)
            if chunk:
                pending += chunk
                segments, pending = _split_cr_lf_segments(pending)
                for text, transient in segments:
                    if transient and text == last_transient:
                        continue
                    yield _format_sse(_plain_line_event(text, transient))
                    last_transient = text if transient else None
                    last_data_at = time.monotonic()
                continue
            # EOF on this read. The hostjob log lives on the host and is
            # appended by a detached host process; when the minisite reads it
            # through a bind-mount (Docker Desktop virtiofs / gRPC-FUSE) the
            # client can cache the file size/EOF on the open handle, so a plain
            # follow-up f.read() keeps returning '' forever and the live tail
            # goes deaf right after backfill even though the job is producing
            # output (operator-reported). Re-seeking to the current offset
            # busts that cached attribute so the NEXT read observes appended
            # bytes — the canonical `tail -f`-on-a-network-fs technique. It is a
            # no-op (position unchanged) on a local filesystem, so the workload
            # tail's behavior on /tmp is unaffected. NOTE: this is the FALLBACK
            # path; the broker (above) is the primary live transport and does
            # not rely on this seek. Best-effort: a seek failure must never
            # kill the stream.
            try:
                f.seek(f.tell())
            except OSError:
                pass
            # Check if the bound queue item has gone terminal.
            if _hostjob_item_terminal(label, qid):
                yield from _drain_pending_terminal()
                return
            # No chunk and not yet terminal: speculatively surface the
            # buffered transient (\r) progress frame. A pure-\r producer
            # (download bars, no trailing \n) leaves its latest frame
            # stuck in `pending` forever otherwise, so the live tail goes
            # deaf after backfill while the file grows. We do NOT consume
            # `pending` — leaving it intact lets a future \r\n still fuse.
            # The `!= last_transient` guard makes this cheap + idempotent
            # (the front-end replaces the transient row in place), and an
            # UNCHANGED frame is skipped so a genuinely stalled producer
            # still idle-times-out (only CHANGED frames bump last_data_at).
            spec = _pending_transient_frame(pending)
            if spec is not None and spec != last_transient:
                yield _format_sse(_plain_line_event(spec, True))
                last_transient = spec
                last_data_at = time.monotonic()
            now = time.monotonic()
            if now - last_data_at > SSE_TAIL_MAX_IDLE_SECONDS:
                yield _format_sse({
                    "type": "meta",
                    "kind": "idle-timeout",
                    "idle_seconds": int(now - last_data_at),
                })
                return
            if now - started > SSE_TAIL_MAX_LIFETIME_SECONDS:
                yield _format_sse({
                    "type": "meta",
                    "kind": "lifetime-timeout",
                    "seconds": int(now - started),
                })
                return
            if now - last_keepalive_at > SSE_KEEPALIVE_SECONDS:
                yield _format_sse_comment(f"keep-alive {int(now - started)}s")
                last_keepalive_at = now
            time.sleep(SSE_TAIL_POLL_SECONDS)
    except GeneratorExit:
        return
    finally:
        try:
            f.close()
        except OSError:
            pass


_CI_ARG_SAFE_RE = re.compile(r"^[^\x00-\x1f\x7f]*$")


def _ci_log_argv(item: dict[str, Any]) -> list[str]:
    """Build the log command argv for a CI row from the operator template.

    No shell is involved. Every substituted value is rejected when it carries
    control characters or starts with ``-`` (a value that is a whole argv
    token must not be able to smuggle an option). Raises ValueError."""
    ci = _ci_view(item)
    values = {
        "provider": ci["provider"], "repo": ci["repo"], "run": ci["run"],
        "job": ci["job"], "sha": ci["sha"], "branch": ci["branch"],
        "log_ref": str((item.get("ci") or {}).get("log_ref") or ""),
        "qid": str(item.get("id") or ""),
    }
    for k, v in values.items():
        if not _CI_ARG_SAFE_RE.match(v) or v.startswith("-"):
            raise ValueError(f"unsafe value for {{{k}}}")
    tokens = shlex.split(CI_LOG_CMD)
    if not tokens:
        raise ValueError("empty log command")
    try:
        return [t.format_map(values) for t in tokens]
    except (KeyError, IndexError, ValueError) as exc:
        raise ValueError(f"bad log command template: {exc}") from exc


def _ci_run_log_cmd(argv: list[str]) -> tuple[int, str, str]:
    """Run the log command once. Returns (rc, stdout, stderr); stdout is the
    TAIL of at most CI_LOG_MAX_BYTES. rc -1 = could not run / timed out."""
    try:
        r = subprocess.run(
            argv, capture_output=True, timeout=CI_LOG_CMD_TIMEOUT,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return -1, "", str(exc)
    out = r.stdout[-CI_LOG_MAX_BYTES:] if CI_LOG_MAX_BYTES > 0 else r.stdout
    return (r.returncode, out.decode("utf-8", "replace"),
            r.stderr[-2000:].decode("utf-8", "replace"))


def _ci_item_open(qid: str) -> bool:
    """True while the CI row is still `running` (uncached read; fail-soft
    True so a transient read error never cuts a live tail)."""
    data, err = _read_queue()
    if err is not None or not isinstance(data, dict):
        return True
    for it in data.get("items", []) or []:
        if isinstance(it, dict) and it.get("id") == qid:
            return it.get("status") == "running"
    return False


# In-memory copy of each COMPLETED CI run's final output, per queue id. Once a
# run is final its log can never change, so a later pane open (or reconnect)
# is served from here without running the log command at all. Bounded by
# entry count; keyed so a re-run of the same row (new run id) misses.
CI_FINAL_CACHE_MAX = 32
_CI_FINAL_CACHE: "collections.OrderedDict[str, tuple[tuple, str, str]]" = collections.OrderedDict()
_CI_FINAL_LOCK = threading.Lock()


def _ci_final_key(item: dict[str, Any]) -> tuple:
    ci = _ci_view(item)
    return (ci["provider"], ci["repo"], ci["run"], ci["job"])


def _ci_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _ci_final_get(qid: str, key: tuple) -> tuple[str, str] | None:
    with _CI_FINAL_LOCK:
        ent = _CI_FINAL_CACHE.get(qid)
        if ent is None or ent[0] != key:
            return None
        _CI_FINAL_CACHE.move_to_end(qid)
        return ent[1], ent[2]


def _ci_final_put(qid: str, key: tuple, text: str, digest: str) -> None:
    with _CI_FINAL_LOCK:
        _CI_FINAL_CACHE[qid] = (key, text, digest)
        _CI_FINAL_CACHE.move_to_end(qid)
        while len(_CI_FINAL_CACHE) > CI_FINAL_CACHE_MAX:
            _CI_FINAL_CACHE.popitem(last=False)


def _split_ci_status(out: str) -> tuple[str, list[str]]:
    """Split ci-log output into (stable text, volatile status lines)."""
    lines = out.splitlines(keepends=True)
    for i, ln in enumerate(lines):
        if ln.rstrip("\r\n") == CI_LOG_STATUS_MARKER:
            return "".join(lines[:i]), [x.rstrip("\r\n") for x in lines[i + 1:]]
    return out, []


CI_JOB_HEADER_RE = re.compile(r"^===== job '(.*)' \(id \S+\) (\S+) =====\s*$")
# The volatile block is whole-job (a `job '...'` header then its steps); never
# cut it from the FRONT per frame, that drops the job header and the pane then
# cannot say which job the steps belong to.
CI_STATUS_MAX_LINES = 400


def _ci_job_headers(text: str) -> list[dict[str, str]]:
    """Finished-job headers in ci-log's stable text, in order, de-duplicated.

    Sent as structured data on every ci-status frame: the stream's first
    backfill is tail-limited, so the browser cannot rely on having SEEN the
    headers of a long run's earlier jobs."""
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for ln in text.splitlines():
        if not ln.startswith("====="):
            continue
        m = CI_JOB_HEADER_RE.match(ln)
        if m and m.group(1) not in seen:
            seen.add(m.group(1))
            out.append({"name": m.group(1), "state": m.group(2)})
    return out


def _tail_ci_output(item: dict[str, Any], have: str = "") -> Iterator[bytes]:
    """SSE generator for a passive CI row: poll the operator's log command and
    emit only what is new since the previous poll.

    Same wire format and knobs as the workload / hostjob tails (plain-text
    `workload_line` frames, backfill, keepalive, idle / lifetime caps), so the
    multitail pane needs no CI-specific rendering. Incremental rule: a poll's
    output that EXTENDS the previous output emits just the new complete lines;
    output that does not (the provider rewrote / rotated the log) emits a
    `log-reset` meta frame and the new tail. A trailing partial line is held
    back until it completes or the row closes. A failing command is reported
    as a retryable `open-failed` error (the pane backs off and retries until
    the log exists, like a missing workload log).

    A FINISHED run (every job done and logged) is final: its output is sent
    once, the stream ends, and the output is kept in memory so a re-open does
    not re-run the log command. ``have`` is the digest of final output the
    browser already holds (localStorage): on a match the lines are not
    re-sent; on a mismatch the client is told to drop what it hydrated."""
    qid = str(item.get("id") or "")
    started = time.monotonic()
    last_data_at = started
    last_keepalive_at = started

    if not CI_LOG_CMD:
        yield _format_sse({
            "type": "error", "kind": "no-log-source", "queue_id": qid,
            "error": "No CI log command is configured "
                     "(QUEUE_MINISITE_CI_LOG_CMD).",
        })
        return
    try:
        argv = _ci_log_argv(item)
    except ValueError as exc:
        yield _format_sse({
            "type": "error", "kind": "no-log-source", "queue_id": qid,
            "error": f"CI log command not runnable: {exc}",
        })
        return

    yield _format_sse({
        "type": "meta", "kind": "stream-start", "mode": "ci",
        "label": qid, "ts": time.time(), "run": _ci_view(item)["run"],
    })
    fkey = _ci_final_key(item)

    prev = ""        # full text of the previous poll (complete lines only)
    first = True
    try:
        while True:
            terminal = not _ci_item_open(qid)
            memo = _ci_final_get(qid, fkey)
            status_lines: list[str] = []
            if memo is not None:
                rc, out, err = 0, memo[0], ""
            else:
                rc, out, err = _ci_run_log_cmd(argv)
                if rc in (0, CI_LOG_PENDING_RC) and out:
                    out, status_lines = _split_ci_status(out)
            # rc 0 = every job finished and logged: the run is over even if
            # the syncer has not closed the row yet (shown as `final`).
            run_done = rc == 0
            if rc == CI_LOG_PENDING_RC:
                # Pending, not failed: an empty stable section is fine, the
                # ci-status frame below tells the reader what is going on.
                rc = 0
            if rc != 0:
                if first:
                    # One clean line: the LAST non-empty stderr line (never a
                    # traceback body).
                    lines_e = [ln for ln in err.strip().splitlines() if ln.strip()]
                    yield _format_sse({
                        "type": "error", "kind": "open-failed",
                        "error": f"CI log command failed (rc={rc}): "
                                 f"{(lines_e[-1] if lines_e else '')[-200:]}",
                    })
                    return
                # Later failures: keep what we have and try again.
                out = None
            if out is not None:
                final_now = terminal or run_done
                complete = out if final_now else out[: out.rfind("\n") + 1]
                if final_now and complete and not complete.endswith("\n"):
                    complete += "\n"
                digest = _ci_digest(complete) if final_now else ""
                if first and have:
                    if final_now and digest == have:
                        prev = complete
                        yield _format_sse({"type": "meta", "kind": "ci-cached",
                                           "digest": digest})
                    else:
                        # What the browser hydrated is not this output.
                        yield _format_sse({"type": "meta", "kind": "log-reset"})
                if complete != prev:
                    if complete.startswith(prev):
                        delta = complete[len(prev):]
                        reset = False
                    else:
                        delta = complete
                        reset = not first
                    lines = delta.splitlines()
                    if first and len(lines) > SSE_TAIL_BACKFILL_LINES:
                        lines = lines[-SSE_TAIL_BACKFILL_LINES:]
                    if reset:
                        yield _format_sse({"type": "meta", "kind": "log-reset"})
                    if first and lines:
                        yield _format_sse({"type": "meta",
                                           "kind": "backfill-begin",
                                           "lines": len(lines)})
                    for text in lines:
                        yield _format_sse(_plain_line_event(text, False))
                    if first and lines:
                        yield _format_sse({"type": "meta",
                                           "kind": "backfill-end"})
                    if lines:
                        last_data_at = time.monotonic()
                    prev = complete
                first = False
                yield _format_sse({
                    "type": "meta", "kind": "ci-status", "ts": time.time(),
                    "lines": ([] if (terminal or run_done)
                              else status_lines[:CI_STATUS_MAX_LINES]),
                    "jobs": _ci_job_headers(out or ""),
                    "final": final_now, "digest": digest,
                    "run": _ci_view(item)["run"],
                    "url": _ci_view(item)["url"],
                    "provider_label": _ci_view(item)["provider_label"],
                })
                last_data_at = time.monotonic()
                if run_done and not terminal and memo is None:
                    _ci_final_put(qid, fkey, complete, digest)
                if run_done:
                    # Final: nothing further can change. Stop polling.
                    yield _format_sse({
                        "type": "meta", "kind": "workload-end", "label": qid,
                        "reason": "terminal", "exit_code": None,
                    })
                    return
            if terminal:
                yield _format_sse({
                    "type": "meta", "kind": "workload-end", "label": qid,
                    "reason": "terminal", "exit_code": None,
                })
                return
            # Wait for the next poll, still honouring keepalive / caps.
            wait_until = time.monotonic() + CI_LOG_POLL_SECONDS
            while time.monotonic() < wait_until:
                now = time.monotonic()
                if now - last_data_at > SSE_TAIL_MAX_IDLE_SECONDS:
                    yield _format_sse({"type": "meta", "kind": "idle-timeout",
                                       "idle_seconds": int(now - last_data_at)})
                    return
                if now - started > SSE_TAIL_MAX_LIFETIME_SECONDS:
                    yield _format_sse({"type": "meta",
                                       "kind": "lifetime-timeout",
                                       "seconds": int(now - started)})
                    return
                if now - last_keepalive_at > SSE_KEEPALIVE_SECONDS:
                    yield _format_sse_comment(f"keep-alive {int(now - started)}s")
                    last_keepalive_at = now
                time.sleep(min(SSE_TAIL_POLL_SECONDS,
                               max(0.01, wait_until - now)))
    except GeneratorExit:
        return


def _parse_jsonl_line(line: str) -> dict[str, Any]:
    """Parse a single transcript JSONL line into a stream event payload.

    Pretty-printing (tool calls, tool results, text deltas) is the
    front-end's responsibility — we just hand it the parsed JSON record
    plus a small ``kind`` hint so the renderer can pick a template
    without re-parsing the structure. Falling back to ``raw`` keeps the
    stream useful even when the schema drifts.
    """
    try:
        rec = json.loads(line)
    except (ValueError, TypeError):
        return {"type": "raw", "line": line}
    kind = "unknown"
    if isinstance(rec, dict):
        rtype = rec.get("type")
        if rtype == "user":
            # Tool result if message.content is a list with tool_result;
            # image if it's an image block; otherwise plain user text.
            msg = rec.get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else None
            if isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_result" for c in content
            ):
                kind = "tool_result"
            elif isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "image" for c in content
            ):
                kind = "user_image"
            else:
                kind = "user"
        elif rtype == "assistant":
            msg = rec.get("message") or {}
            content = msg.get("content") if isinstance(msg, dict) else None
            # Pick the *first* content-block type as the kind hint. The
            # front-end always re-walks `message.content` to render every
            # block (text + tool_use + thinking can co-occur in one
            # record), so this is just a hint for default styling /
            # iconography. Order matters when an assistant turn mixes a
            # `thinking` block followed by a `tool_use` — we surface the
            # tool_use as the headline because that's the actionable bit.
            if isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "tool_use" for c in content
            ):
                kind = "tool_use"
            elif isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "thinking" for c in content
            ):
                kind = "thinking"
            elif isinstance(content, list) and any(
                isinstance(c, dict) and c.get("type") == "text" for c in content
            ):
                kind = "assistant_text"
            else:
                kind = "assistant"
        elif rtype == "attachment":
            kind = "attachment"
        elif rtype == "system":
            kind = "system"
        elif rtype == "progress":
            kind = "progress"
    return {"type": "event", "kind": kind, "rec": rec}


@app.route("/api/queue/<qid>/stream")
def api_queue_stream(qid: str) -> Any:
    """Server-Sent Events stream of the agent transcript for queue item ``qid``.

    Looks up the owning agent via claude-watch's active-agents JSON,
    then tails the matching ``agent-<id>.jsonl`` under AGENTS_JSONL_ROOT.

    Response: ``text/event-stream`` with ``X-Accel-Buffering: no`` so
    nginx flushes per-event. Browsers auto-reconnect on close.

    Errors are emitted as in-stream events (``type: error``) rather than
    HTTP 4xx/5xx so the front-end can surface them in the modal without
    blowing up the EventSource. The exception is the format guard on
    ``qid`` itself, where a 400 short-circuits before we open the
    stream.
    """
    if not _QUEUE_ID_RE.match(qid):
        return jsonify({"ok": False, "error": "invalid queue id format"}), 400

    # Resume cursor (?since= / Last-Event-ID) so a reconnecting EventSource
    # fetches only the delta instead of re-backfilling the recent tail.
    since = _parse_sse_since(request)
    # Kernel TCP keepalive on the long-lived stream socket (best-effort).
    _enable_socket_keepalive(request.environ)

    headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        # nginx-specific: disable response buffering so each event is
        # flushed end-to-end without waiting for an internal buffer to
        # fill. Equivalent to `proxy_buffering off` per-request.
        "X-Accel-Buffering": "no",
    }

    # Workload dispatch — items created by `workload run <label>` carry
    # scope `["workload:<label>"]` and have NO entry in the active-agents
    # map (workloads aren't subagents). For these we tail
    # /tmp/claude-workloads/<label>.output (bind-mounted at WORKLOAD_LOG_DIR)
    # using the dedicated SSE generator. q-fb55 (saoirse-logical-200x)
    # exposed this gap — without this branch the agent-based lookup falls
    # through to ``_no_agent`` and the user sees a placeholder error.
    queue_data, _qerr = _read_queue()
    workload_label = ""
    hostjob_label = ""
    item: dict[str, Any] | None = None
    if isinstance(queue_data, dict):
        for it in queue_data.get("items", []) or []:
            if isinstance(it, dict) and it.get("id") == qid:
                item = it
                scope = it.get("scope") or []
                workload_label = _extract_workload_label(scope)
                hostjob_label = _extract_hostjob_label(scope)
                break
    if item is not None and _is_ci_item(item):
        return Response(
            stream_with_context(_tail_ci_output(
                item, have=request.args.get("have", "")[:64])),
            headers=headers,
            direct_passthrough=True,
        )
    if workload_label:
        return Response(
            stream_with_context(_tail_workload_output(workload_label)),
            headers=headers,
            direct_passthrough=True,
        )
    # Hostjob dispatch — items created by the `hostjob` runner carry scope
    # `["hostjob:<label>"]` and (like workloads) have NO entry in the
    # active-agents map. Tail <HOSTJOB_LOG_DIR>/<label>/log instead of
    # falling through to the agent lookup + `_no_agent` placeholder.
    if hostjob_label:
        return Response(
            stream_with_context(_tail_hostjob_output(hostjob_label, qid)),
            headers=headers,
            direct_passthrough=True,
        )

    # Owner resolution goes through the SAME ladder the dashboard card uses
    # (active-agents by queue id -> register-time stamp on the queue row ->
    # arm-hook spawn binding). Keying only on the agent record's own
    # queue_id made every RESUMED agent unwatchable: that field is the
    # spawn-time marker and never follows a `queue register --agent-id`
    # rebind, so the pane showed "no active agent record" while the agent
    # was alive and writing its transcript.
    #
    # `_load_agent_state()` — not the bare dedup helper — because owner
    # attribution must come out of ONE resolver: a pane that tailed a
    # different agent than the card calls its owner is exactly how the same
    # transcript ended up streaming into two panes at once.
    agent_by_qid = _load_agent_state()
    agent_id, agent_id_source = _resolve_stream_agent_id(qid, item, agent_by_qid)

    if not agent_id:
        # No owner resolves on ANY rung — emit a one-shot error event then
        # close. Stream-shaped error keeps the client logic simple (it
        # always opens an EventSource).
        def _no_agent() -> Iterator[bytes]:
            yield _format_sse({
                "type": "error",
                "kind": "no-agent",
                "queue_id": qid,
                "error": (
                    "No agent could be resolved for this queue id: no "
                    "active-agents record, no owner stamped on the queue "
                    "item, and no spawn binding. The agent may have "
                    "already exited, or the active-agents.json state file "
                    "may be stale."
                ),
            })

        return Response(
            stream_with_context(_no_agent()),
            headers=headers,
            direct_passthrough=True,
        )

    jsonl_path = _find_agent_jsonl(agent_id)

    if jsonl_path is None:
        def _no_jsonl() -> Iterator[bytes]:
            yield _format_sse({
                "type": "error",
                "kind": "no-jsonl",
                "queue_id": qid,
                "agent_id": agent_id,
                "agent_id_source": agent_id_source,
                "error": (
                    f"Agent transcript not found for agent_id={agent_id!r} "
                    f"(resolved via {agent_id_source}). "
                    "The JSONL file may not yet exist or is outside the "
                    "configured AGENTS_JSONL_ROOT."
                ),
            })

        return Response(
            stream_with_context(_no_jsonl()),
            headers=headers,
            direct_passthrough=True,
        )

    return Response(
        stream_with_context(_tail_jsonl(jsonl_path, since=since)),
        headers=headers,
        direct_passthrough=True,
    )


# ---------------------------------------------------------------------------
# Per-subagent live log stream + meta (nested subagent tree).
# ---------------------------------------------------------------------------
#
# `GET /api/subagent/<subagent_id>/stream` tails the subagent's own
# `agent-<id>.jsonl` transcript directly -- no queue-id indirection. The wire
# format is IDENTICAL to `/api/queue/<id>/stream` (both use `_tail_jsonl`), so
# the front-end's existing SSE renderer works unchanged; the UI only points
# the EventSource at this URL instead. Used by the nested subagent tree under
# each running queue card.


@app.route("/api/subagent/<subagent_id>/stream")
def api_subagent_stream(subagent_id: str) -> Any:
    """Server-Sent Events tail of a subagent transcript by subagent id.

    Resolves ``agent-<subagent_id>.jsonl`` via ``_find_agent_jsonl`` (which
    handles both mount shapes + a path-traversal guard) and tails it with the
    same SSE framing as ``/api/queue/<id>/stream``. A malformed id short-
    circuits with a 400; a well-formed-but-unresolvable id emits a one-shot
    ``no-jsonl`` error SSE frame then closes (so the client's EventSource
    logic stays uniform).
    """
    if not _SUBAGENT_ID_RE.match(subagent_id):
        return jsonify({"ok": False, "error": "invalid subagent id format"}), 400

    # Resume cursor (?since= / Last-Event-ID) + kernel TCP keepalive, same as
    # the queue stream — the subagent tail is the identical wire format.
    since = _parse_sse_since(request)
    _enable_socket_keepalive(request.environ)

    headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }

    jsonl_path = _find_agent_jsonl(subagent_id)
    if jsonl_path is None:
        def _no_jsonl() -> Iterator[bytes]:
            yield _format_sse({
                "type": "error",
                "kind": "no-jsonl",
                "subagent_id": subagent_id,
                "error": (
                    f"Subagent transcript not found for "
                    f"subagent_id={subagent_id!r}. The JSONL file may not "
                    "yet exist or is outside the configured AGENTS_JSONL_ROOT."
                ),
            })

        return Response(
            stream_with_context(_no_jsonl()),
            headers=headers,
            direct_passthrough=True,
        )

    return Response(
        stream_with_context(_tail_jsonl(jsonl_path, since=since)),
        headers=headers,
        direct_passthrough=True,
    )


@app.route("/api/subagent/<subagent_id>/meta")
def api_subagent_meta(subagent_id: str) -> Any:
    """Return cheap metadata for a single subagent.

    Resolves the transcript, stats its mtime for an age, and reads the first
    record for the parent ``sessionId`` + a short label (first user-message
    text). 400 on bad id format, 404 when no transcript is found.
    """
    if not _SUBAGENT_ID_RE.match(subagent_id):
        return jsonify({"ok": False, "error": "invalid subagent id format"}), 400

    path = _find_agent_jsonl(subagent_id)
    if path is None:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "no transcript for this subagent id",
                    "subagent_id": subagent_id,
                }
            ),
            404,
        )

    try:
        mtime = path.stat().st_mtime
        age_seconds: float | None = max(0.0, time.time() - mtime)
    except OSError:
        age_seconds = None

    parent_session_id: str | None = None
    anchor = _extract_agent_anchor_from_archive(path)
    if anchor is not None:
        parent_session_id, _aid = anchor
    label = _first_user_text(path) or subagent_id

    return jsonify(
        {
            "ok": True,
            "subagent_id": subagent_id,
            "parent_session_id": parent_session_id,
            "label": label,
            "age": _humanize_age(age_seconds) if age_seconds is not None else "?",
            "age_seconds": age_seconds,
        }
    )


# ---------------------------------------------------------------------------
# Archive replay (SSE) — historical transcripts for done / abandoned items.
# ---------------------------------------------------------------------------
#
# `GET /api/queue/<id>/archive` — Server-Sent Events stream of an
# already-archived agent transcript. Reads the JSONL out of
# QUEUE_LOG_ARCHIVE_DIR (populated by session-task at queue-done /
# queue-abandon time), parses each line through the same `_parse_jsonl_line`
# the live tail uses, and emits SSE frames in the same envelope so the
# front-end's modal logic is reusable. The connection closes once we
# hit EOF — no tail loop, no keepalive comments.
#
# Why SSE-shaped (not just text/plain): the front-end already knows how
# to consume `data: {...}` frames and pretty-print events. Reusing the
# wire format keeps the JS tiny and the look-and-feel identical between
# live and archived modes.


def _replay_jsonl(path: Path) -> Iterator[bytes]:
    """Generator that streams an archived JSONL as SSE frames and stops at EOF.

    Reads the file line-by-line so we never load the whole transcript
    into memory (long agent runs can exceed several MB). Emits a
    ``stream-start`` meta frame, then one ``event`` frame per line, then
    an ``archive-end`` meta frame, then closes — no tailing, no
    backfill cap, no keepalive.
    """
    yield _format_sse({
        "type": "meta",
        "kind": "stream-start",
        "mode": "archive",
        "path": str(path),
        "ts": time.time(),
    })

    line_count = 0
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for raw in f:
                raw = raw.rstrip("\n")
                if not raw:
                    continue
                yield _format_sse(_parse_jsonl_line(raw))
                line_count += 1
    except OSError as exc:
        yield _format_sse({
            "type": "error",
            "kind": "read-failed",
            "error": str(exc),
        })
        return
    except GeneratorExit:
        return

    yield _format_sse({
        "type": "meta",
        "kind": "archive-end",
        "lines": line_count,
    })


def _replay_workload_output(path: Path) -> Iterator[bytes]:
    """Generator that streams an archived workload .output file as SSE frames.

    Workload files are plain line-oriented stdout/stderr — NOT JSONL.
    Each non-empty line becomes one ``workload_line`` SSE event, mirroring
    the live-stream wire format produced by ``_tail_workload_output``.
    The front-end log modal flips on ``meta.mode == "workload"`` /
    ``kind == "workload_line"`` and renders the same way for archived
    runs as it does for live tails.

    Bookends:
      * Open with a ``stream-start`` meta frame (``mode=archive-workload``
        so the client knows it's a finished archive, not a live tail).
      * Close with an ``archive-end`` meta frame — same ``kind`` the
        agent variant uses so the client's stream-close handler is
        shared.
    """
    yield _format_sse({
        "type": "meta",
        "kind": "stream-start",
        "mode": "archive-workload",
        "path": str(path),
        "ts": time.time(),
    })

    line_count = 0
    try:
        # newline="" disables universal-newlines translation so \r bytes
        # survive into the buffer for _split_cr_lf_segments. See the
        # matching note in _tail_workload_output.
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as f:
            data = f.read()
        # Replay an entire archive in one pass — splitting on \r AND \n
        # so producers that wrote in-place progress updates (rsync,
        # curl) surface their final state instead of replaying every
        # \r-terminated frame as a stacked permanent row.
        segments, _ = _split_cr_lf_segments(data, flush_remainder=True)
        # Collapse consecutive transient (\r-terminated) frames to their
        # LAST member — archived workloads see the final state of each
        # progress run, not every mid-flight frame. Same rationale as
        # the live backfill path in _tail_workload_output.
        segments = _collapse_transient_runs(segments)
        for text, transient in segments:
            yield _format_sse(_plain_line_event(text, transient))
            line_count += 1
    except OSError as exc:
        yield _format_sse({
            "type": "error",
            "kind": "read-failed",
            "error": str(exc),
        })
        return
    except GeneratorExit:
        return

    yield _format_sse({
        "type": "meta",
        "kind": "archive-end",
        "lines": line_count,
    })


def _archive_path_for(qid: str) -> tuple[Path, str] | None:
    """Resolve a queue id to its archive file path + kind, or None if missing.

    Cross-checks the queue.json record (must list ``log_archive_path``)
    AND the file's actual presence on disk. Both gates exist so the
    endpoint never returns content for an item the queue has no record
    of, AND never tries to open a stale path that's been GC'd.

    Returns ``(Path, kind)`` where ``kind`` is one of:
      * ``"jsonl"``     — agent transcript (filename ends ``.jsonl``)
      * ``"workload"``  — workload stdout (filename ends ``.workload.txt``)

    Returns None for unknown / missing / malformed records.
    """
    if not _QUEUE_ID_RE.match(qid):
        return None
    data, err = _read_queue()
    if err is not None or not isinstance(data, dict):
        return None
    item = next(
        (
            it for it in (data.get("items") or [])
            if isinstance(it, dict) and it.get("id") == qid
        ),
        None,
    )
    if item is None:
        return None
    raw = item.get("log_archive_path")
    if not isinstance(raw, str):
        return None
    # Strict: the stored value should be a bare filename, not a path.
    if "/" in raw or ".." in raw:
        return None
    if raw.endswith(".workload.txt"):
        kind = "workload"
    elif raw.endswith(".jsonl"):
        kind = "jsonl"
    else:
        return None
    p = Path(QUEUE_LOG_ARCHIVE_DIR) / raw
    if not p.is_file():
        return None
    return (p, kind)


@app.route("/api/queue/<qid>/archive")
def api_queue_archive(qid: str) -> Any:
    """Server-Sent Events replay of the archived transcript for queue item ``qid``.

    Returns 400 on bad-format ids and 404 when no archive exists for the
    item. Otherwise streams the archive as SSE and closes on EOF — same
    wire format as ``/stream`` so the front-end modal logic is shared.

    Two archive shapes:
      * Subagent JSONL transcript — replayed via ``_replay_jsonl``,
        emitting one ``event`` frame per parsed JSONL line.
      * Workload .output file (plain line-oriented stdout/stderr) —
        replayed via ``_replay_workload_output``, emitting one
        ``workload_line`` event per line. Same wire format as the
        live ``_tail_workload_output`` stream.
    """
    if not _QUEUE_ID_RE.match(qid):
        return jsonify({"ok": False, "error": "invalid queue id format"}), 400

    resolved = _archive_path_for(qid)
    if resolved is None:
        return (
            jsonify(
                {
                    "ok": False,
                    "error": "no archive for this queue id",
                    "id": qid,
                }
            ),
            404,
        )

    path, kind = resolved
    headers = {
        "Content-Type": "text/event-stream",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    }
    if kind == "workload":
        return Response(
            stream_with_context(_replay_workload_output(path)),
            headers=headers,
            direct_passthrough=True,
        )
    return Response(
        stream_with_context(_replay_jsonl(path)),
        headers=headers,
        direct_passthrough=True,
    )


# ---------------------------------------------------------------------------
# Per-queue-item metadata endpoint (top-of-modal summary lines).
# ---------------------------------------------------------------------------
#
# The home page lists every queue item with its summary, scope, age, etc.
# The live-log modal historically only echoed the row's `summary` and
# `description` data attributes — it omitted nearly everything else the
# Claude Code curses TUI surfaces about a subagent (return text, token
# usage, runtime, dep graph, status pill, completion time, etc.).
#
# `GET /api/queue/<qid>/meta` returns ALL of that in a single JSON blob
# so the front-end can render a per-modal "Summary" header without
# coupling to the home page's row dataset.
#
# Two data sources are joined:
#
#   1. queue.json — authoritative for queue-state fields (status, scope,
#      depends_on, timestamps, summary, description, abandon_reason,
#      block_reason, group_id, priority, created_by).
#
#   2. Parent-session JSONL (the harness writes a `queue-operation`
#      record of type `enqueue` with a `<task-notification>` XML
#      payload when a background subagent completes). That payload
#      carries the agent's full return text + token / tool-use /
#      duration counters. Resolved via the archived subagent JSONL's
#      `sessionId` + `agentId` fields. Best-effort: returns null when
#      the archive is gone or the parent JSONL has been rotated.

_TASK_NOTIF_RESULT_RE = re.compile(r"<result>(.*?)</result>", re.DOTALL)
_TASK_NOTIF_STATUS_RE = re.compile(r"<status>(.*?)</status>")
_TASK_NOTIF_SUMMARY_RE = re.compile(r"<summary>(.*?)</summary>")
_TASK_NOTIF_USAGE_RE = re.compile(r"<usage>(.*?)</usage>", re.DOTALL)
_TASK_NOTIF_TOKENS_RE = re.compile(r"<total_tokens>(\d+)</total_tokens>")
_TASK_NOTIF_TOOLS_RE = re.compile(r"<tool_uses>(\d+)</tool_uses>")
_TASK_NOTIF_DURATION_RE = re.compile(r"<duration_ms>(\d+)</duration_ms>")


def _extract_agent_anchor_from_archive(archive_path: Path) -> tuple[str, str] | None:
    """Read the FIRST record of an archived subagent JSONL to get (sessionId, agentId).

    The subagent transcript writes `sessionId` (parent session UUID) and
    `agentId` on every record, so the first line is enough. Cheap — we
    don't stream the whole file.

    Returns None on any parse failure / missing fields.
    """
    try:
        with open(archive_path, "r", encoding="utf-8", errors="replace") as f:
            first = f.readline()
    except OSError:
        return None
    if not first.strip():
        return None
    try:
        rec = json.loads(first)
    except (ValueError, TypeError):
        return None
    if not isinstance(rec, dict):
        return None
    session_id = rec.get("sessionId")
    agent_id = rec.get("agentId")
    if not (isinstance(session_id, str) and isinstance(agent_id, str)):
        return None
    return session_id, agent_id


# Which MODEL actually ran a queue item's work.
#
# The model is not carried in queue.json, nor in claude-watch's
# active-agents state — but every Claude Code transcript records it on
# each assistant record as `message.model` (e.g. "claude-opus-5"). That
# is the only source that reflects what REALLY served the tokens, as
# opposed to what a spawn was asked for, so it is the one we read.
#
# The scan is cheap: assistant records start within the first handful of
# lines (the transcript opens with the system/user prompt), we stop at
# the first hit, and a hard line cap bounds the worst case on a
# transcript that never produced an assistant turn.
_MODEL_SCAN_MAX_LINES = 400

# Claude Code stamps `"model": "<synthetic>"` on assistant records it
# fabricated itself (an interrupt notice, an API-error stub) rather than
# received from a model. Those are not a model that ran anything, and
# one can sort ahead of the real first response — skip them and keep
# scanning, so a transcript whose only synthetic record precedes 59 real
# ones still reports the model that did the work.
_SYNTHETIC_MODEL = "<synthetic>"

# Model-family shorthand. The raw id is always kept and surfaced as the
# hover title; this is only the compact label shown in the metadata row.
# Ordered longest-distinguishing-first is unnecessary here since the
# families are disjoint substrings of the id.
_MODEL_FAMILIES = ("opus", "sonnet", "haiku", "fable")


def _model_family(model_id: str | None) -> str | None:
    """Return the short family label ("opus"/"sonnet"/...) for a model id.

    None for an unrecognised id — the caller then shows the raw id
    verbatim rather than inventing a label for it. We never guess: an
    unknown model is displayed as whatever string the transcript held.
    """
    if not isinstance(model_id, str) or not model_id:
        return None
    lowered = model_id.lower()
    for fam in _MODEL_FAMILIES:
        if fam in lowered:
            return fam
    return None


# Resolved-model cache. The model now decorates EVERY list row, so a render
# pass can ask for it once per item (30 done rows + the running/abandoned
# ones) every refresh tick — without a cache that is a file scan per row per
# tick. Keyed on (path, mtime_ns, size) so an ARCHIVED transcript (immutable
# once written) is scanned exactly once, while a LIVE transcript — whose
# mtime moves on every write — is simply re-scanned; that scan stops at the
# first assistant record, and running rows are few.
#
# Only POSITIVE results are cached: a None means "no assistant turn in this
# transcript YET", which a live agent resolves seconds later.
_MODEL_CACHE: dict[str, str] = {}
_MODEL_CACHE_MAX = 4096


def _cached_transcript_model(path: Path) -> str | None:
    """``_extract_transcript_model`` memoised on the file's (mtime, size)."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = f"{path}:{st.st_mtime_ns}:{st.st_size}"
    hit = _MODEL_CACHE.get(key)
    if hit:
        return hit
    model = _extract_transcript_model(path)
    if model:
        # Crude but bounded: drop the whole table rather than track an LRU
        # for a few hundred bytes of display metadata.
        if len(_MODEL_CACHE) >= _MODEL_CACHE_MAX:
            _MODEL_CACHE.clear()
        _MODEL_CACHE[key] = model
    return model


def _extract_transcript_model(path: Path) -> str | None:
    """Return the model id recorded on the first assistant record of a JSONL.

    Reads `message.model` — present on every assistant record Claude Code
    writes. Stops at the first hit, and gives up after
    ``_MODEL_SCAN_MAX_LINES`` lines so a long transcript with no assistant
    turn (an agent that died before its first response) can't turn a
    metadata fetch into a full-file scan.

    Returns None on any failure — missing file, unreadable, malformed
    JSON, or no model recorded. The caller omits the row in that case;
    it never substitutes a default.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for lineno, raw in enumerate(f):
                if lineno >= _MODEL_SCAN_MAX_LINES:
                    return None
                # Cheap pre-filter — most lines are tool results with no
                # model key, and the per-line JSON parse is the slow part.
                if '"model"' not in raw:
                    continue
                try:
                    rec = json.loads(raw)
                except (ValueError, TypeError):
                    continue
                if not isinstance(rec, dict):
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                model = msg.get("model")
                if isinstance(model, str) and model and model != _SYNTHETIC_MODEL:
                    return model
    except OSError:
        return None
    return None


def _resolve_item_model(
    item: dict[str, Any],
    shaped: dict[str, Any],
    archive_path: Path | None,
) -> str | None:
    """Resolve which model ran this queue item, or None when unknowable.

    Three sources, in order of authority:

      1. A ``model`` string stamped on the queue record itself. Nothing
         writes this today; honouring it means tooling can record the
         model explicitly (for an item whose transcript has since been
         rotated away) without another change here.
      2. The archived transcript, for done / abandoned items.
      3. The owning agent's LIVE transcript, for running items — resolved
         from the owner's agent id the same way the log stream does.

    Returns None when none of the three yields anything: workload and
    hostjob items ran no model at all, and an agent item whose transcript
    is gone has no truthful answer. Callers must render that as absent,
    never as a default.
    """
    stamped = item.get("model")
    if isinstance(stamped, str) and stamped.strip():
        return stamped.strip()

    if archive_path is not None:
        model = _cached_transcript_model(archive_path)
        if model:
            return model

    owner = shaped.get("owner") or {}
    owner_agent_id = owner.get("agent_id") if isinstance(owner, dict) else None
    if isinstance(owner_agent_id, str) and owner_agent_id:
        live_path = _find_agent_jsonl(owner_agent_id)
        if live_path is not None:
            return _cached_transcript_model(live_path)
    return None


def _fetch_agent_completion(
    session_id: str, agent_id: str
) -> dict[str, Any] | None:
    """Scan the parent session JSONL for the background-agent completion record.

    When an `Agent` tool call runs in `run_in_background: true` mode the
    parent's tool_result is just an "Async agent launched" stub. The
    actual return value lands LATER as a synthetic record:

        {"type": "queue-operation", "operation": "enqueue", ..., "content": "<task-notification>...</task-notification>"}

    where the `<result>` element holds the agent's final text and the
    trailing `<usage>` block holds `<total_tokens>`, `<tool_uses>`, and
    `<duration_ms>`. We linear-scan the parent JSONL looking for the
    record whose `<task-id>` matches our `agent_id`.

    Foreground (synchronous) Agent tool calls don't produce this
    record — their return text is inlined into the parent's
    `tool_result` directly. Those agents return `None` here; the meta
    endpoint then falls back to "no agent return text recorded" (the
    JSONL transcript itself stays visible in the log stream).

    Returns a dict with `return_text`, `return_status`, `summary`,
    `usage_total_tokens`, `usage_tool_uses`, `usage_duration_ms`, or
    None on miss.
    """
    if not re.match(r"^[A-Za-z0-9-]{4,64}$", agent_id):
        return None
    parent_path = _find_parent_session_jsonl(session_id)
    if parent_path is None or not parent_path.is_file():
        return None
    needle = f"<task-id>{agent_id}</task-id>"
    try:
        with open(parent_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                # Cheap pre-filter — the per-line JSON parse is the slow
                # part, and only a handful of records match this agent.
                if needle not in line:
                    continue
                try:
                    rec = json.loads(line)
                except (ValueError, TypeError):
                    continue
                if not isinstance(rec, dict):
                    continue
                if rec.get("type") != "queue-operation":
                    continue
                if rec.get("operation") != "enqueue":
                    continue
                content = rec.get("content", "")
                if not isinstance(content, str) or needle not in content:
                    continue
                return _parse_task_notification(content)
    except OSError:
        return None
    return None


def _parse_task_notification(content: str) -> dict[str, Any]:
    """Extract the agent-return fields from a `<task-notification>` payload."""
    out: dict[str, Any] = {
        "return_text": None,
        "return_status": None,
        "result_summary": None,
        "usage_total_tokens": None,
        "usage_tool_uses": None,
        "usage_duration_ms": None,
    }
    m = _TASK_NOTIF_RESULT_RE.search(content)
    if m:
        # Unescape the only two XML entities the harness emits in
        # task-notification bodies (`&lt;` / `&gt;` / `&amp;`).
        text = m.group(1)
        text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
        out["return_text"] = text.strip()
    m = _TASK_NOTIF_STATUS_RE.search(content)
    if m:
        out["return_status"] = m.group(1).strip()
    m = _TASK_NOTIF_SUMMARY_RE.search(content)
    if m:
        out["result_summary"] = m.group(1).strip()
    usage_block = _TASK_NOTIF_USAGE_RE.search(content)
    usage_str = usage_block.group(1) if usage_block else content
    m = _TASK_NOTIF_TOKENS_RE.search(usage_str)
    if m:
        try:
            out["usage_total_tokens"] = int(m.group(1))
        except ValueError:
            pass
    m = _TASK_NOTIF_TOOLS_RE.search(usage_str)
    if m:
        try:
            out["usage_tool_uses"] = int(m.group(1))
        except ValueError:
            pass
    m = _TASK_NOTIF_DURATION_RE.search(usage_str)
    if m:
        try:
            out["usage_duration_ms"] = int(m.group(1))
        except ValueError:
            pass
    return out


def _dependents_of(items: list[dict[str, Any]], qid: str) -> list[str]:
    """Return the ids of items that depend on `qid`.

    Two encodings are accepted:
      * `depends_on: ["q-..."]` — legacy explicit field
      * `scope: ["task:q-..."]` — canonical encoding since 2026-05-08
        (`--depends-on` is parser sugar that appends a `task:` scope
        token; see CLAUDE.md "Cross-queue deps unified with scope").
    """
    task_token = "task:" + qid
    out: list[str] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        other = it.get("id")
        if not isinstance(other, str):
            continue
        deps = it.get("depends_on") or []
        if isinstance(deps, list) and qid in deps:
            out.append(other)
            continue
        scope = it.get("scope") or []
        if isinstance(scope, list) and any(
            isinstance(s, str) and s == task_token for s in scope
        ):
            out.append(other)
    return out


@app.route("/api/queue/<qid>/meta")
def api_queue_meta(qid: str) -> Any:
    """Return a JSON blob with full queue-item metadata + agent return-text.

    Feeds the per-modal Summary header in the front-end so the live-log
    modal shows the same top-level info the curses TUI does (status,
    scope, runtime, return text, token usage, dependents). Cheap — one
    queue.json read (cached) plus, for done items with an archived
    transcript, a single-pass scan of the parent session JSONL.
    """
    if not _QUEUE_ID_RE.match(qid):
        return jsonify({"ok": False, "error": "invalid queue id format"}), 400

    data, err = _cached_queue()
    if err is not None:
        return jsonify({"ok": False, "error": err}), 503
    items = data.get("items", []) if isinstance(data, dict) else []
    item = next(
        (it for it in items if isinstance(it, dict) and it.get("id") == qid),
        None,
    )
    if item is None:
        return jsonify({"ok": False, "error": "queue id not found"}), 404

    # Reuse the home-page shape for the queue-state fields so the
    # front-end gets consistent values (ready_now, depends_on_status,
    # has_archive, age, etc.). Then layer in the agent-return data.
    now = datetime.now(timezone.utc)
    agent_by_qid = _load_agent_state()
    shaped = _shape(item, now, agent_by_qid, items=items)

    # Runtime: started → completed (or now if still running). For
    # pending items there's no started_at yet → null.
    started = _parse_iso(item.get("registered_at") or item.get("started_at"))
    completed = _parse_iso(item.get("completed_at"))
    abandoned = _parse_iso(item.get("abandoned_at"))
    end_anchor = completed or abandoned or (now if shaped["status"] == "running" else None)
    runtime_seconds: float | None = None
    if started and end_anchor:
        runtime_seconds = max(0.0, (end_anchor - started).total_seconds())

    dependents = _dependents_of(items, qid)

    # Pull the per-agent return-value block. Only attempt when there's
    # an archive on disk — running items use the live SSE stream for
    # transcript content, and the return text doesn't exist until the
    # agent terminates.
    agent_info: dict[str, Any] | None = None
    archive_path: Path | None = None
    raw_archive = item.get("log_archive_path")
    if (
        isinstance(raw_archive, str)
        and raw_archive.endswith(".jsonl")
        and "/" not in raw_archive
        and ".." not in raw_archive
    ):
        candidate = Path(QUEUE_LOG_ARCHIVE_DIR) / raw_archive
        if candidate.is_file():
            archive_path = candidate
            anchor = _extract_agent_anchor_from_archive(archive_path)
            if anchor is not None:
                session_id, agent_id = anchor
                completion = _fetch_agent_completion(session_id, agent_id)
                agent_info = {
                    "agent_id": agent_id,
                    "parent_session_id": session_id,
                }
                if completion is not None:
                    agent_info.update(completion)

    # Which model actually ran this item — read from the transcript
    # (archived for finished items, live for running ones), so it
    # reports what served the work rather than what was requested.
    # None for workload / hostjob items (no model ran) and for agent
    # items whose transcript is gone; the front-end omits the row.
    model = _resolve_item_model(item, shaped, archive_path)

    # Captured script content for workload-bound items, when the
    # workload command parsed as `<interpreter> <path>` and the
    # `workload run` CLI was able to snapshot the script at start
    # time. Items without a workload label, items whose command
    # didn't match the interpreter pattern, and pre-feature workloads
    # all yield None — the front-end omits the section entirely in
    # that case.
    script_capture: dict[str, Any] | None = None
    if shaped["workload_label"]:
        script_capture = _load_workload_script_capture(shaped["workload_label"])

    # Hostjob command — items launched by the `hostjob` runner carry only
    # the bare label in scope, but the runner records the exact argv it
    # exec'd in `<label>/status.json`. Surface it so the detail view shows
    # what the hostjob actually ran (cmd/args + cwd). None for non-hostjob
    # items and any read failure — the front-end then omits the row.
    hostjob_command: dict[str, Any] | None = None
    if shaped["hostjob_label"]:
        hostjob_command = _load_hostjob_command(shaped["hostjob_label"])

    payload: dict[str, Any] = {
        "ok": True,
        "id": shaped["id"],
        "status": shaped["status"],
        "summary": shaped["summary"],
        "description": shaped["description"],
        "scope": shaped["scope"],
        "priority": shaped["priority"],
        "created_by": shaped["created_by"],
        "abandon_reason": shaped["abandon_reason"],
        # Operator-set free text from `session-task queue block <id>
        # --reason ...`. Surfaced here so the detail modal can show WHY a
        # blocked item is parked: the card paragraph that used to be its
        # only home is elided wholesale by compact density, which made the
        # reason invisible to anyone running compact (botchat #2413).
        # Empty string for every non-blocked item -> the front-end hides
        # the section.
        "block_reason": shaped["block_reason"],
        "badge_label": shaped["badge_label"],
        "wait_class": shaped["wait_class"],
        "wait_ref": shaped["wait_ref"],
        "wait_note": shaped["wait_note"],
        "created_at": shaped["created_at_iso"],
        "started_at": shaped["started_at_iso"],
        "completed_at": shaped["completed_at_iso"],
        "abandoned_at": shaped["abandoned_at_iso"],
        "blocked_at": shaped["blocked_at_iso"],
        "group_id": shaped["group_id"],
        "group_head": shaped["group_head"],
        "ready_now": shaped["ready_now"],
        "depends_on": shaped["depends_on"],
        "depends_on_status": shaped["depends_on_status"],
        "dependents": dependents,
        "has_archive": shaped["has_archive"],
        "is_starting": shaped["is_starting"],
        "subagents": shaped.get("subagents", []),
        "workload_label": shaped["workload_label"],
        "hostjob_label": shaped["hostjob_label"],
        "hostjob_command": hostjob_command,
        "age": shaped["age"],
        "age_label": shaped["age_label"],
        "runtime_seconds": runtime_seconds,
        # Raw model id as recorded in the transcript (e.g. "claude-opus-5"),
        # plus its family shorthand for the compact metadata row. Both null
        # when no model is attributable — never defaulted or guessed.
        "model": model,
        "model_label": _model_family(model),
        "agent": agent_info,
        "script_capture": script_capture,
    }
    if shaped.get("owner") is not None:
        payload["owner"] = shaped["owner"]
    return jsonify(payload)


@app.route("/healthz")
def healthz() -> Any:
    return jsonify({"ok": True, "ts": time.time()})


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=False)
