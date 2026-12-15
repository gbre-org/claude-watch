#!/usr/bin/env python3
"""Manage resume actions, completed-task history, and the session-task queue.

Three distinct layers of task coordination:

  1. session-task set/clear -- single "top-of-mind" slot for the NEXT resume
     action. There is only one at a time. Lives in resume-action.json.

  2. session-task queue ... -- a cross-session work queue with scope-based
     serialization groups. Any number of items. Items in the same scope group
     run one-at-a-time (priority + FIFO). Items in disjoint groups run in
     parallel. Lives in queue.json (with fcntl.flock on every RMW).

  3. TaskCreate / TaskList / TaskUpdate (harness primitive, not in this tool)
     -- tracks background PROCESSES (unix agents/watchers/scans).

Completed items from both layers 1 and 2 are logged to completed-tasks.jsonl.

Usage:
    session-task set "description"
    session-task get | show | clear | append "..."
    session-task complete "description"
    session-task history [-n N]

    session-task queue add "desc" --scope file:~/foo --scope repo:bar \\
        [--summary "~10 word headline"] [--priority N] [--context JSON] \\
        [--created-by WHO] [--depends-on q-AAA,q-BBB]
        # --priority: 1 = highest priority, lower number = higher
        # precedence; default 5.
    session-task queue list [--ready] [--all] [--group g-X] [--json]
    session-task queue show <id>
    session-task queue scope <id>
    session-task queue groups [--json]
    session-task queue ready [--json]
    session-task queue done <id>
    session-task queue abandon <id> [--reason TEXT] [--confirmed-dead [--force]]
                                    # running/wedged -> QUARANTINED (scope
                                    # stays locked); pending/blocked ->
                                    # abandoned. --confirmed-dead skips
                                    # quarantine, for callers with an actual
                                    # exit code.
    session-task queue release <id> [--reason TEXT] [--force] [--json]
                                    # quarantined -> abandoned; frees the
                                    # scope. THE unwedge command.
    session-task queue resurrect <old-id> [--reason TEXT] [--summary TEXT]
                                          [--keep-old] [--from-transcript PATH]
                                          [--created-by WHO] [--json]
    session-task queue pop [--id ID]
    session-task queue register <id> [--pid N]   # claim item for spawn (gated)
    session-task queue heartbeat <id> [--pid N]  # refresh liveness on running item
    session-task queue wedge <id> --reason TEXT  # flag a stuck running item
    session-task queue unwedge <id>              # mark wedged item recovered
    session-task queue block <id> --reason TEXT  # park a running item on an
                                                 # external blocker (human
                                                 # decision, third-party API,
                                                 # branch-protection, etc.)
    session-task queue unblock <id>              # blocked -> running (or
                                                 # pending if a peer holds
                                                 # the scope; always lifts
                                                 # the block, never refuses)
    session-task queue wait <id> --on KIND:REF [--deadline 2h] [--note TEXT]
                                 [--done-on-success]
                                                 # PREFERRED way to park an
                                                 # item on something external
                                                 # (pr:/ci:/workload:/hostjob:/
                                                 # reply:/event:/train:). No
                                                 # agent owner needed, never
                                                 # orphaned; also ACKS a
                                                 # finished agent's completion
    session-task queue unwait <id>               # waiting -> pending (manual)
    session-task queue sweep [--json] [-n]       # cron: reopen/close waiting
                                                 # items when their event
                                                 # arrives; flag overdue waits
    session-task queue agent-finished --agent-id ID [--message-stdin]
                                                 # SubagentStop hook entry:
                                                 # records a PENDING COMPLETION
                                                 # (item -> waiting on the
                                                 # coordinator); ack it with
                                                 # `queue done` or `queue wait`
    session-task queue spawn-check <id> [--json] # "am I clear to spawn?" check
    session-task queue force-start <id> --reason TEXT [--no-interrupt]
                                                       # MANUAL OVERRIDE: promote
                                                       # blocked-pending to running.
                                                       # Autostops overlapping
                                                       # RUNNING peers by default;
                                                       # --no-interrupt (alias
                                                       # --co-run) CO-RUNS alongside
                                                       # same-scope peers WITHOUT
                                                       # abandoning them.
    session-task queue promote <id>
    session-task queue set-summary <id> "text"   # edit one-line summary
    session-task queue update <id> [--description TEXT | --desc-file FILE]
                                   [--summary TEXT] [--scope TOK ...] [--force]
                                   # edit a NOT-YET-SPAWNED item's task spec in
                                   # place (description/summary/scope) instead
                                   # of abandon+re-add; refuses if a LIVE agent
                                   # is bound (override with --force)
    session-task queue set-block-reason <id> --reason TEXT  # update the
                                                 # block_reason on an already-
                                                 # blocked item, in place
                                                 # (preserves blocked_at)
    session-task queue depend <id> [--add q-AAA[,q-BBB]] [--remove q-CCC]
                                   [--clear] [--json]
    session-task queue prune [--older-than DURATION] [-n/--dry-run]
    session-task queue rotate [--queue-logs-max-age DAYS]
                              [--queue-logs-max-count N] [--completed-max-mb MB]
                              [--completed-retain N] [-n/--dry-run] [--json]
    session-task queue banner
    session-task queue lock <scope> [--reason "..."]   # park items overlapping
                                                       # <scope> until unlocked
    session-task queue unlock <scope>                  # release the lock
    session-task queue locks                           # list currently locked
                                                       # scopes
    session-task queue migrate --from FILE [--yes]

Scope tokens (2026-05-08): scope is a list of `<type>:<value>` tokens that
serve as the single substrate for serialization, group-merge, locks, AND
explicit cross-queue dependencies. Token types:
    file:<path>       prefix-match (`**` suffix is readability sugar)
    repo:<name>       exact-match -- claims the WHOLE repo; overlaps any
                      `path:<name>/...` token in the same repo.
    path:<repo>/<subdir>
                      finer-grained claim WITHIN a repo (added 2026-05-11
                      to fix over-serialization when work in disjoint
                      subtrees of the same repo collides on `repo:`).
                      Prefix-match within the same repo: `path:X/a` and
                      `path:X/a/b` overlap, siblings `path:X/a` vs
                      `path:X/b` do NOT. Cross-repo `path:X/a` vs
                      `path:Y/a` never overlap. `repo:X` overlaps EVERY
                      `path:X/...` (the broad claim still wins).
    resource:<name>   exact-match
    book:<name>       exact-match
    agent-proto:<name> exact-match
    task:<queue-id>   inert dep marker -- carries the semantic "this item
                      is blocked until queue id <queue-id> is done", BUT
                      it does NOT serialize via group-merge or
                      running-conflict (so two items both depending on
                      q-A don't accidentally serialize each other). The
                      lock machinery still operates on it as a regular
                      token, so `queue lock task:<id>` parks every
                      pending item depending on <id>.
    *                 universal -- overlaps everything; use sparingly.

`--depends-on q-A` is parser sugar for appending `task:q-A` to scope --
the canonical surface is the scope token, not a separate field. Legacy
`depends_on` fields on disk are migrated to task: scope tokens on read.

Spawn gating (2026-04-17):
    Before spawning an agent, the main loop MUST go through the queue:
        1. `session-task queue add "desc" --scope <toks>` -> get id + ready_now
        2. If ready_now=false, DO NOT spawn. Wait for blockers to clear.
        3. `session-task queue spawn-check <id>` -> ok|conflict
        4. `session-task queue register <id>` -> atomically claim (running)
        5. Spawn the agent.
        6. On completion: `session-task queue done <id>` (or abandon).
    `queue register` refuses if the item isn't pending+ready, or if any
    other running item has overlapping scope (cross-group conflict).
    This is the one enforcement point. Bypassing it == operating outside
    the queue, which Andrew has flagged as a rule violation.

Abandoning a live scope (quarantine):
    `queue abandon` on a running/wedged item does NOT free its scope. It
    moves the item to `quarantined`, which still blocks a spawn on that
    scope, because "the agent looks dead" is an inference and inferences
    have been wrong (an agent presumed dead ran another ~48 minutes while
    a replacement redid its work; a duplicate reached a user). End a
    quarantine with `queue done` (the agent finished), `queue resurrect`
    (respawn a replacement -- scope carries over, so a genuinely dead
    agent costs no extra step) or `queue release` (you assert it's gone).
    See the "Quarantine" comment block below for the full rationale.
"""

import argparse
import contextlib
import io
import fcntl
import gzip
import json
import os
import re
import secrets
import shutil
import shlex
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

TASK_FILE = Path.home() / ".config" / "session" / "resume-action.json"
COMPLETED_FILE = Path.home() / ".config" / "session" / "completed-tasks.jsonl"
# Dedicated (never-renamed) advisory lock for completed-tasks.jsonl. Both the
# append path (`log_completed`) and the size/time roller (`cmd_queue_rotate`)
# take fcntl.flock(LOCK_EX) on it so a roll -- which reads the whole file then
# atomically rewrites the retained tail -- can never drop an append that lands
# in its read->rewrite window. Mirrors the queue.json lock decoupling in #580.
COMPLETED_LOCK_FILE = COMPLETED_FILE.with_suffix(".jsonl.lock")
# Dated, gz-compressed archive segments of completed-tasks.jsonl live here.
# The roller moves everything OLDER than the retained recent tail into a
# `completed-tasks-<UTC-timestamp>.jsonl.gz` segment in this dir. Overridable
# so container deploys / tests can relocate it; default sits alongside the
# live file.
COMPLETED_ARCHIVE_DIR = Path(
    os.environ.get(
        "COMPLETED_ARCHIVE_DIR",
        str(Path.home() / ".config" / "session" / "completed-archive"),
    )
)
QUEUE_FILE = Path.home() / ".config" / "session" / "queue.json"
# Dedicated lock file (never renamed) + last-good snapshot. See
# `_queue_open_locked` / `_queue_write_and_unlock` for the atomic-write +
# corruption-recovery design. Motivated by the 2026-08-16 3.9MB queue.json
# corruption: concurrent host + container writers whose advisory flock locks
# were incoherent across the macOS/Docker bind-mount produced a byte-
# interleaved [valid-doc][trailing-fragment] file that json.loads rejected,
# and the old code SILENTLY reset the queue to empty -- losing all in-flight
# items (3759 in that incident).
QUEUE_LOCK_FILE = QUEUE_FILE.with_suffix(".json.lock")
QUEUE_BAK_FILE = QUEUE_FILE.with_suffix(".json.bak")
QUEUE_SCHEMA_VERSION = 2

# --- hostjob reconciliation ------------------------------------------------
# The `hostjob` detached runner (examples/compose/bin/hostjob) creates a
# first-class queue row (scope `hostjob:<label>`, created-by `hostjob`) and,
# on worker exit, its reaper flips that row done/abandon + emits a
# `hostjob-done` claude-event. That flip is FAIL-SOFT: if `session-task` isn't
# on the reaper's PATH, errors, or times out — or if a later `hostjob clean`
# removes the terminal state dir before the flip lands — the row leaks stuck
# `running` forever. The q-site minisite already compensates by reconciling at
# RENDER time against the runner's authoritative `<HOSTJOB_LOG_DIR>/<label>/
# status.json`; the CLI did NOT, so `queue list` showed the raw (stale) truth
# while the web view looked clean — the exact web/CLI divergence Andrew hit
# (botchat #2029, earlier #1527). We close the gap by reconciling the SHARED
# store (queue.json) so BOTH views agree and the leak self-heals. See
# `_reconcile_hostjob_rows`.
#
# A SECOND leak class the same sweep now reaps: a hostjob worker that exits
# NONZERO makes the reaper run `queue abandon --reason "hostjob exit N"`.
# Because `abandon` on a scope-owning row is deliberately NON-terminal
# (it lands in `quarantined` to hold the scope until death is PROVEN), that
# row then pins its `hostjob:<label>` scope forever until a human `queue
# release`s it — the exit-quarantine GC leak. `_reconcile_hostjob_rows` now
# also flips such `quarantined` rows to terminal `abandoned` (scope freed)
# once status.json is positive proof the worker is gone.
#
# HOSTJOB_LOG_DIR mirrors the runner's STATE_ROOT (default ~/.cache/hostjob);
# overridable so the minisite / tests can point elsewhere.
HOSTJOB_LOG_DIR = Path(
    os.environ.get(
        "HOSTJOB_LOG_DIR",
        str(Path.home() / ".cache" / "hostjob"),
    )
)
# A hostjob queue row registers a beat BEFORE the runner writes status.json,
# so an absent state dir within this window means "just launched", not
# "finished-and-cleaned". Beyond it, an absent dir => the job reached a
# terminal state and was cleaned (clean REFUSES to remove a running job).
# Mirrors the minisite's STARTING_WINDOW_SECONDS default (60s).
HOSTJOB_STARTING_WINDOW_SECONDS = float(
    os.environ.get("HOSTJOB_STARTING_WINDOW_SECONDS", "60")
)

# Queue item lifecycle states:
#   pending    -- created but not yet claimed by a running agent
#   running    -- claimed (via `register`) and actively being worked
#   wedged     -- was running but the owning agent is stuck (context-limit /
#                 prolonged-thinking / heartbeat-stale). Still owns its scope
#                 (peers cannot spawn into the same scope) but is flagged
#                 distinctly in CLI/exporter/UI so the operator can see the
#                 wedge without scrolling logs. Set via `queue wedge <id>
#                 --reason ...`. Cleared via `queue unwedge <id>` (back to
#                 running) or `queue abandon <id>` (operator gives up).
#   blocked    -- the agent has done all the work it can autonomously and is
#                 waiting on an EXTERNAL blocker (human greenlight,
#                 third-party API, branch-protection toggle, etc.). NOT the
#                 same as wedged (which is for items the system can't progress
#                 through code/state-machine issues). Still owns its scope
#                 so peers can't grab it. Distinguished from running in the
#                 exporter so the WorkQueueOrphaned alert (which fires on
#                 "running without live agent") does NOT fire on blocked
#                 items -- by design, blocked items have no live agent.
#                 Set via `queue block <id> --reason ...`. Cleared via
#                 `queue unblock <id>` (back to running, or pending if a
#                 peer now holds the scope), `queue done <id>`
#                 (work was actually complete) or `queue abandon <id>`.
#   quarantined -- `queue abandon` was called on an item that OWNED ITS
#                 SCOPE (running/wedged) without positive evidence that the
#                 owning process is gone. NOT terminal, and it KEEPS the
#                 scope lock. See the "Quarantine" block below for the full
#                 rationale. Cleared via `queue done <id>` (the agent came
#                 back and finished — the strongest possible proof it was
#                 alive), `queue release <id>` (operator asserts it's gone)
#                 or `queue resurrect <id>` (respawn a replacement).
#   done       -- terminal: completed successfully
#   abandoned  -- terminal: gave up (with optional reason)
#
# --------------------------------------------------------------------------
# Quarantine: why `abandon` on a live-scope item is NOT terminal
# --------------------------------------------------------------------------
#
# `queue abandon` used to free the scope immediately. The caller decides to
# abandon on an INFERENCE about liveness — "no output file", "stale mtime",
# "no child process", "it's been quiet too long" — none of which observe the
# process exiting. Silence is not death.
#
# Incident: an agent was declared dead and abandoned. It was in fact still
# running and worked for another ~48 minutes. Because abandon freed the
# scope, a replacement was spawned for the same work; both agents finished
# and both wrote. Most of the outputs happened to dedupe on an exact-match
# key, but one pair disagreed on that key and a user-visible duplicate
# escaped. The scope lock existed precisely to prevent that, and an
# inference dissolved it.
#
# So: an abandon of a scope-owning item moves it to `quarantined`, which
# still holds the scope (it is in RUNNING_STATUSES and SERIALIZING_STATUSES)
# but is rendered distinctly everywhere so a human can tell "presumed dead"
# from "known alive". Three ways out, in descending order of evidential
# strength:
#
#   1. `queue done <id>` -- the agent itself reported completion. This is
#      proof it was alive, and it is exactly the case the incident missed.
#   2. `queue resurrect <id>` -- the operator wants a replacement. Resurrect
#      abandons the old row (terminal) and creates a new one carrying the
#      same scope, so the respawn path for a genuinely-dead agent needs no
#      extra step and no manual unwedging.
#   3. `queue release <id>` -- an explicit operator assertion that the
#      process is gone. Terminal `abandoned`.
#
# `queue abandon --confirmed-dead` skips quarantine outright, for callers
# that hold POSITIVE evidence of exit rather than an inference. The workload
# reaper is the canonical one: it reads the wrapped command's exit code, so
# it knows the process terminated. Do NOT pass it because an agent "looks"
# dead.
#
# Both `release` and `--confirmed-dead` consult claude-watch's active-agents
# state, but only in the direction that is sound: a LIVE agent record
# REFUSES the release (positive evidence of life). The ABSENCE of a record
# authorizes nothing — that absence is the same weak inference that caused
# the incident. `--force` overrides the refusal for an operator who knows
# better than the state file.
#
# Deliberately NOT implemented: a quarantine auto-expiry timer. A timer is
# another inference that the agent is dead, and inference is the bug — a TTL
# that fires while the agent is alive reproduces the incident exactly, just
# later. The unwedge story does not need one: `resurrect` is the same
# command the respawn path already uses, and `release` is one line. Both are
# printed on the abandon output and in `queue list`.
#
# Three distinct status sets, each scoping a DIFFERENT question. Conflating
# them is the historical source of the "blocked item holds its scope" class
# of bugs (#371 fixed RUNNING_STATUSES but left ACTIVE_STATUSES wrong; the
# group-formation / connectivity sense was still bridging through blocked
# items -- see SERIALIZING_STATUSES below).
#
#   RUNNING_STATUSES = items that OWN A SLOT (a peer cannot spawn into the
#   same scope while one of these is live). `running` + `wedged` +
#   `quarantined`: a wedge is transient and the agent still holds the scope;
#   a quarantined item MIGHT still hold it (that is the entire point — we do
#   not know, so we do not release). `blocked` is EXCLUDED --
#   `queue block` RELEASES the scope lock (blocked items are exempt from the
#   orphaned-running alert), so a blocked item must not own a slot.
#
#   SERIALIZING_STATUSES = items that PARTICIPATE IN SCOPE SERIALIZATION:
#   they form groups (connected components over overlapping scope) and gate
#   readiness. `pending` + `running` + `wedged` + `quarantined`. `blocked` is EXCLUDED here
#   too -- a blocked item must NOT connect (bridge) otherwise-independent
#   scopes into one serialization group, and must NOT make a same-group peer
#   not-ready. This is the set that group formation (`_group_ids_overlapping`,
#   `_recompute_groups`) and head selection (`_group_head`) consult, matching
#   the proven-correct web UI `_compute_ready_now` (which gates on
#   ("pending","running") membership only). A blocked item acts like a
#   done/abandoned item for serialization: parked, holding nothing.
#
#   ACTIVE_STATUSES = the "in-flight, non-terminal" set used for OPERATOR
#   VISIBILITY (`queue list` / `queue groups` default views) and the
#   "can still edit deps" gate (`queue depend`). `blocked` IS included here
#   -- a parked item is still something the operator wants to see and can
#   still be unblocked / re-deped. Visibility != scope-holding.
ACTIVE_STATUSES = (
    "pending", "running", "wedged", "blocked", "waiting", "quarantined",
)
SERIALIZING_STATUSES = ("pending", "running", "wedged", "quarantined")
RUNNING_STATUSES = ("running", "wedged", "quarantined")

# Terminal (non-recoverable) statuses. `quarantined` is deliberately NOT
# here: it is a holding state, not an outcome.
TERMINAL_STATUSES = ("done", "abandoned")

# Agent-transcript archive directory. At queue-done / queue-abandon time the
# spawning subagent's JSONL transcript (if locatable) is copied here so it
# remains visible after /tmp cleanup, session restart, or claude-watch state
# rotation. Surfaced in queue viewer UIs as a "View log" button on Done
# entries (archive-mode replay through the same SSE viewer used for live
# tails).
QUEUE_LOG_ARCHIVE_DIR = Path(
    os.environ.get(
        "QUEUE_LOG_ARCHIVE_DIR",
        str(Path.home() / ".config" / "session" / "queue-logs"),
    )
)

# --- session-store rotation tunables ---------------------------------------
# `session-task queue rotate` (wired to run periodically from the baked cron —
# see container/cron.d/cw-default) bounds the two unbounded growers under
# ~/.config/session/:
#
#   1. queue-logs/    -- one archived transcript per completed queue item
#      (`<qid>.jsonl` / `<qid>.workload.txt`). Grew to ~2500 entries with no
#      pruner. Rotation deletes entries older than MAX_AGE_DAYS, then enforces
#      a hard MAX_COUNT floor (deleting the oldest by mtime beyond the cap).
#      Recent transcripts stay in place so the q-site "View log" affordance
#      keeps working for recent Done cards.
#
#   2. completed-tasks.jsonl -- append-only queue/resume history. Grew multi-MB
#      with no roller. Rotation rolls it when it exceeds MAX_BYTES: the most
#      recent RETAIN lines stay in the live file, everything older is moved to
#      a dated gz segment under COMPLETED_ARCHIVE_DIR. Keeping the recent tail
#      in the LIVE file is deliberate -- the q-site DONE view (#581) reads the
#      live file, so retaining recent history there means rotation never hides
#      recent done items from that view.
#
# All defaults are conservative and every knob is overridable via env var
# (and per-invocation CLI flag). Env parsing is fail-soft: a malformed value
# falls back to the default rather than crashing the maintenance tick.
def _env_num(name, default, cast):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    try:
        val = cast(raw)
    except (TypeError, ValueError):
        return default
    return val if val >= 0 else default


# queue-logs: keep entries younger than this many days...
ROTATE_QUEUE_LOGS_MAX_AGE_DAYS = _env_num(
    "ROTATE_QUEUE_LOGS_MAX_AGE_DAYS", 30.0, float
)
# ...and cap the total number of entries kept (oldest-by-mtime pruned first).
ROTATE_QUEUE_LOGS_MAX_COUNT = _env_num(
    "ROTATE_QUEUE_LOGS_MAX_COUNT", 500, int
)
# completed-tasks.jsonl: roll once the live file exceeds this many bytes.
ROTATE_COMPLETED_MAX_BYTES = _env_num(
    "ROTATE_COMPLETED_MAX_BYTES", 5 * 1024 * 1024, int
)
# ...retaining this many of the most-recent lines in the live file post-roll.
ROTATE_COMPLETED_RETAIN = _env_num(
    "ROTATE_COMPLETED_RETAIN", 2000, int
)
# Cap on how many dated gz archive segments to keep (oldest pruned first).
ROTATE_COMPLETED_ARCHIVE_MAX = _env_num(
    "ROTATE_COMPLETED_ARCHIVE_MAX", 20, int
)

# claude-watch active-agents JSON — maps queue_id -> agent_id (and liveness).
# Source-of-truth for the queue-id-to-agent-id join used by downstream tools
# and the archive-on-done helper. Default is the standard claude-watch state
# file location; container deploys override.
CLAUDE_AGENTS_STATE = Path(
    os.environ.get(
        "CLAUDE_AGENTS_STATE",
        "/var/lib/claude-watch/active-agents.json",
    )
)

# Fallback: when CLAUDE_AGENTS_STATE is missing / unreadable / empty AND the
# `claude-watch` binary is on PATH, invoke `claude-watch active-agents --json`
# inline to produce the same shape. The state-file path is just a perf
# optimization (a cron writes it every minute on canonical homelab deploys)
# so the JSONL FS walk doesn't repeat on every read; the binary fallback is
# the bootstrap / container deploy path where the cron doesn't exist.
#
# Empty string ("") or "0" disables the fallback entirely (skip archive in
# that case, matching the historical behavior). Default is the bare command
# name so the binary is resolved off PATH. Tests override to a shim that
# can return a deterministic JSON blob.
CLAUDE_AGENTS_STATE_FALLBACK_BIN = os.environ.get(
    "CLAUDE_AGENTS_STATE_FALLBACK_BIN",
    "claude-watch",
)

# Root of `~/.claude/projects/<host-token>/` (per-session subagent transcript
# trees). The archive-on-done helper walks `<root>/<session-uuid>/subagents/
# agent-<id>.jsonl`. Container deploys override.
CLAUDE_AGENTS_JSONL_ROOT = Path(
    os.environ.get(
        "CLAUDE_AGENTS_JSONL_ROOT",
        str(Path.home() / ".claude" / "projects"),
    )
)

# Directory where `workload run` writes per-label stdout/stderr capture
# files (`<label>.output`, `<label>.exit`). When a workload-bound queue
# item transitions to done/abandoned, the archive helper copies the
# `.output` file into QUEUE_LOG_ARCHIVE_DIR so it survives /tmp cleanup
# the same way agent JSONL transcripts do. Override for tests / non-
# default deploys; default mirrors the workload-runner constant
# (`/tmp/claude-workloads`).
WORKLOAD_OUTPUT_DIR = Path(
    os.environ.get(
        "WORKLOAD_OUTPUT_DIR",
        "/tmp/claude-workloads",
    )
)

# Strict allow-list for workload labels: alnum + `-` + `_`, 1-64 chars.
# Mirrors the workload-runner's own validation so the archive helper
# never opens an attacker-controlled path off a malformed scope token.
_WORKLOAD_LABEL_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# Placeholder used when a queue item is added without --summary (soft-required
# as of 2026-04-19). Pingme notifications display this verbatim so the operator
# immediately notices the missing headline.
DEFAULT_SUMMARY = "(no summary)"

# Audit log for `queue force-start` overrides. Every successful force-start
# appends a JSONL row recording who/when/why and which scope-conflict
# blockers were overridden. The override is rare and intentionally noisy in
# its bookkeeping — the log is what makes the bypass auditable after the
# fact. Container deploys can override via env var.
QUEUE_FORCE_START_LOG = Path(
    os.environ.get(
        "QUEUE_FORCE_START_LOG",
        str(Path.home() / ".config" / "claude" / "queue-force-start.log"),
    )
)

# Per-force-start recovery bundle directory. When `queue force-start q-X`
# autostops one or more overlapping running peers, the bundle keyed on q-X
# captures everything the new agent needs to triage what was abandoned:
# the original prompts, transcript paths, queue summaries, and per-repo
# git status/diff snapshots. The spawning agent reads this file to decide
# whether to resume, integrate, stash, or abandon the leftovers.
# Container deploys override via env var.
FORCE_START_BUNDLE_DIR = Path(
    os.environ.get(
        "FORCE_START_BUNDLE_DIR",
        str(Path.home() / ".config" / "session-task" / "force-start-bundles"),
    )
)

# Directory that `repo:<name>` scope tokens are validated against at
# `queue add` time (added 2026-07-16). Andrew flagged (botchat #2043) that
# the main loop kept INVENTING repo scope names that matched no real repo
# dir (`repo:platform-2421-classify`, `repo:botchat-ui`, ...), so two agents
# meant to serialize on the same repo used different scope names and DIDN'T
# serialize -- contributing to a merge/conflict mess. A `repo:<name>` token
# must now name an actual directory living in this repos dir.
#
# Default `~/repos` (the standard homelab / container repos root). Override
# via `SESSION_TASK_REPOS_DIR` for non-default deploys and for the tests
# (which set HOME=tmpdir). Validation FAILS OPEN when this dir doesn't exist
# or isn't a directory -- so a stripped-down deploy without a repos root, or
# a test tmpdir with no `repos/` subdir, never gets spuriously blocked. Only
# the `repo:` prefix is validated; every other scope namespace (`hostjob:`,
# `resource:`, `path:`, free-form tokens, ...) stays unrestricted.
SESSION_TASK_REPOS_DIR = Path(
    os.environ.get(
        "SESSION_TASK_REPOS_DIR",
        str(Path.home() / "repos"),
    )
)


# ---------------------------------------------------------------------------
# Layer 1: resume-action.json (single "top-of-mind" slot)
# ---------------------------------------------------------------------------


def load():
    """Load current resume action, or None."""
    if not TASK_FILE.exists():
        return None
    try:
        data = json.loads(TASK_FILE.read_text())
        if not data:
            return None
        return data
    except (json.JSONDecodeError, OSError):
        return None


def save(data):
    """Save resume action."""
    TASK_FILE.parent.mkdir(parents=True, exist_ok=True)
    TASK_FILE.write_text(json.dumps(data, indent=2) + "\n")


def _resolve_free_text(positional, file_arg, *, pos_name, file_flag,
                       required=True):
    """Resolve free text given either inline or via FILE|- (stdin).

    Bash expands backticks / $(...) inside a double-quoted argument before the
    CLI starts, so long free text should come from a file or a QUOTED heredoc
    on stdin (``--desc-file - <<'EOF'``). Mutually exclusive with the inline
    form; the result is stripped and must be non-empty. Callers invoke this
    BEFORE taking any lock so a failure never mutates state. Exits 1 on error.
    Returns None only when ``required`` is False and neither form was given.
    """
    have_pos = positional is not None
    have_file = file_arg is not None
    if have_pos and have_file:
        print(f"ERROR: {pos_name} and {file_flag} are mutually exclusive",
              file=sys.stderr)
        sys.exit(1)
    if not have_pos and not have_file:
        if not required:
            return None
        print(f"ERROR: give {pos_name} or {file_flag} FILE|- "
              f"(heredoc: {file_flag} - <<'EOF' ... EOF)", file=sys.stderr)
        sys.exit(1)
    if have_pos:
        if positional.strip() == "-":
            # A lone "-" looks like the stdin convention but the positional
            # form never reads stdin; storing the literal "-" silently wipes
            # the real text (e.g. the resume note). Fail loudly instead.
            print(f"ERROR: {pos_name} is a lone '-' (the positional form does "
                  f"not read stdin); use {file_flag} - <<'EOF' ... EOF",
                  file=sys.stderr)
            sys.exit(1)
        text = positional
    else:
        try:
            if file_arg == "-":
                text = sys.stdin.read()
            else:
                with open(file_arg, "r") as fh:
                    text = fh.read()
        except OSError as e:
            print(f"ERROR: cannot read {file_flag} {file_arg!r}: {e}",
                  file=sys.stderr)
            sys.exit(1)
    text = text.strip()
    if not text:
        print(f"ERROR: {pos_name} / {file_flag} is empty", file=sys.stderr)
        sys.exit(1)
    return text


def cmd_set(args):
    args.description = _resolve_free_text(
        args.description, getattr(args, "desc_file", None),
        pos_name="description", file_flag="--desc-file")
    data = {
        "task": args.description,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    if args.context:
        try:
            data["context"] = json.loads(args.context)
        except json.JSONDecodeError:
            print(f"ERROR: --context must be valid JSON: {args.context}", file=sys.stderr)
            sys.exit(1)
    save(data)
    print(f"Resume action set: {args.description}")


def cmd_append(args):
    current = load()
    if not current:
        print("No current resume action. Use 'set' first.", file=sys.stderr)
        sys.exit(1)
    current["task"] += "\n" + args.text
    current["updated_at"] = datetime.now(timezone.utc).isoformat()
    save(current)
    print("Appended to resume action.")


def cmd_get(args):
    current = load()
    if not current:
        sys.exit(1)  # silent for scripting
    print(json.dumps(current, indent=2))


def cmd_show(args):
    current = load()
    if not current:
        print("No pending resume action.")
        return
    print("=" * 60)
    print("PENDING RESUME ACTION")
    print("=" * 60)
    print(f"Task: {current['task']}")
    if current.get("context"):
        print(f"Context: {json.dumps(current['context'], indent=2)}")
    print(f"Set at: {current['created_at']}")
    if current.get("updated_at"):
        print(f"Updated: {current['updated_at']}")
    print("=" * 60)


def _completed_lock():
    """Acquire fcntl.flock(LOCK_EX) on the completed-tasks sidecar lock.

    Returns the open lock handle; caller MUST release via
    ``_completed_unlock``. Serializes the append path against the roller so a
    size/time roll never drops a concurrent append landing in its
    read->rewrite window. The lock file is dedicated + never renamed, mirroring
    the queue.json lock design (#580).
    """
    COMPLETED_FILE.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(COMPLETED_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
    fh = os.fdopen(fd, "r+")
    fcntl.flock(fh, fcntl.LOCK_EX)
    return fh


def _completed_unlock(fh):
    try:
        fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        fh.close()


def log_completed(description, extra=None):
    COMPLETED_FILE.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "task": description,
        "completed_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra:
        entry.update(extra)
    fh = _completed_lock()
    try:
        with open(COMPLETED_FILE, "a") as f:
            f.write(json.dumps(entry) + "\n")
    finally:
        _completed_unlock(fh)


def cmd_complete(args):
    args.description = _resolve_free_text(
        args.description, getattr(args, "desc_file", None),
        pos_name="description", file_flag="--desc-file")
    log_completed(args.description)
    print(f"Logged completed task: {args.description}")


def _classify_entry(entry):
    """Return ('resume' | 'queue-done' | 'queue-abandoned' | 'queue-merge' | 'other', tag_str).

    Uses structured fields (source, event) when present, and falls back to
    parsing the task-string prefix for legacy rows written before the queue
    layer was added.
    """
    source = entry.get("source")
    event = entry.get("event")
    task = entry.get("task", "") or ""
    if source == "queue":
        if event == "merge":
            qid = entry.get("new_group_id") or entry.get("group_id") or "?"
            return "queue-merge", f"[queue MERGE {qid}]"
        if event == "abandon" or "abandoned" in task[:40]:
            qid = entry.get("id") or "?"
            gid = entry.get("group_id") or "?"
            return "queue-abandoned", f"[queue {qid} {gid} ABANDONED]"
        qid = entry.get("id") or "?"
        gid = entry.get("group_id") or "?"
        return "queue-done", f"[queue {qid} {gid}]"
    # Legacy: inspect task prefix
    if task.startswith("[queue "):
        # Best-effort: pull id if present (format: "[queue q-YYYY-MM-DD-xxxx] ...")
        m = re.match(r"^\[queue (q-\S+?)(?:\s+abandoned)?\]", task)
        if m and "abandoned" in task[: 60]:
            return "queue-abandoned", f"[queue {m.group(1)} ABANDONED]"
        if m:
            return "queue-done", f"[queue {m.group(1)}]"
        return "queue-done", "[queue]"
    if task.startswith("[resume action]"):
        return "resume", "[resume-action]"
    return "other", "[other]"


def _entry_display_task(entry, kind):
    """Strip the layer-prefix from the task string (we render our own tag)."""
    task = entry.get("task", "?") or "?"
    for prefix in ("[resume action] ", "[resume action]"):
        if task.startswith(prefix):
            return task[len(prefix):]
    m = re.match(r"^\[queue [^\]]+\]\s*", task)
    if m:
        return task[m.end():]
    return task


def _entry_timestamp(entry):
    """Return the most authoritative timestamp for an entry as a datetime, or None."""
    ts_str = entry.get("completed_at") or entry.get("abandoned_at") or entry.get("created_at")
    if not ts_str:
        return None
    try:
        return datetime.fromisoformat(ts_str)
    except ValueError:
        return None


def _load_queue_items_silent():
    """Load queue.json items without taking a write lock, for scope lookup.

    Returns dict id -> item, or empty dict on any failure.
    """
    if _queue_backend() == "postgres":
        return _pg_load_items_silent()
    try:
        raw, _exc = _read_text_retry(QUEUE_FILE)
        if raw is None or not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except json.JSONDecodeError:
            # Best-effort: salvage the leading valid document (recovers items
            # written before a trailing concurrent-write fragment).
            data = _salvage_leading_json(raw)
            if data is None:
                return {}
        out = {}
        for it in data.get("items", []):
            if isinstance(it, dict) and "id" in it:
                out[it["id"]] = it
        return out
    except OSError:
        return {}


def _scope_for_queue_entry(entry, queue_items):
    """Best-effort scope lookup for a queue history entry.

    Uses the queue.json file if the item is still present, else returns None.
    """
    qid = entry.get("id")
    if not qid:
        return None
    it = queue_items.get(qid)
    if not it:
        return None
    return it.get("scope") or None


def _render_history_entries(entries, include_scope=True, width_total=None):
    """Pretty-print a list of entries with source tags. Returns list of lines."""
    if not entries:
        return ["(no entries)"]
    queue_items = _load_queue_items_silent() if include_scope else {}
    lines = []
    for entry in entries:
        try:
            kind, tag = _classify_entry(entry)
        except Exception:
            lines.append("  (corrupt entry)")
            continue
        ts = entry.get("completed_at") or entry.get("abandoned_at") or "?"
        if "T" in ts:
            ts = ts.split("T")[0] + " " + ts.split("T")[1][:8]
        desc = _entry_display_task(entry, kind)
        # Truncate description for one-line display
        if len(desc) > 140:
            desc = desc[:137] + "..."
        lines.append(f"  [{ts}] {tag} {desc}")
        if include_scope and kind.startswith("queue") and kind != "queue-merge":
            scope = _scope_for_queue_entry(entry, queue_items)
            if scope:
                scope_str = ",".join(scope)
                if len(scope_str) > 80:
                    scope_str = scope_str[:77] + "..."
                lines.append(f"        scope: {scope_str}")
    return lines


def _filter_entries(entries, since=None, layer=None):
    """Filter a list of parsed history entries by time window and/or layer."""
    cutoff = None
    if since:
        cutoff = datetime.now(timezone.utc) - _parse_duration(since)
    out = []
    for entry in entries:
        if cutoff is not None:
            ts = _entry_timestamp(entry)
            if ts is None or ts < cutoff:
                continue
        if layer and layer != "all":
            kind, _ = _classify_entry(entry)
            if layer == "resume" and kind != "resume":
                continue
            if layer == "queue" and not kind.startswith("queue"):
                continue
        out.append(entry)
    return out


def _load_all_history_entries():
    """Load and parse completed-tasks.jsonl. Returns list of dicts (oldest first)."""
    if not COMPLETED_FILE.exists():
        return []
    out = []
    for line in COMPLETED_FILE.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            out.append({"_corrupt": True, "task": "(corrupt)"})
    return out


def cmd_history(args):
    n = args.count
    entries = _load_all_history_entries()
    if not entries:
        print("No completed tasks.")
        return

    # Apply --since / --layer filters BEFORE tail limit
    entries = _filter_entries(entries, since=getattr(args, "since", None),
                              layer=getattr(args, "layer", None))
    if not entries:
        print("No completed tasks (after filters).")
        return

    # Tail last N
    recent = entries[-n:] if len(entries) > n else entries

    # Header describes what filters were in effect so the user knows what
    # they're looking at.
    filter_bits = []
    if getattr(args, "since", None):
        filter_bits.append(f"since={args.since}")
    if getattr(args, "layer", None) and args.layer != "all":
        filter_bits.append(f"layer={args.layer}")
    filter_suffix = f" ({', '.join(filter_bits)})" if filter_bits else ""

    print(f"Last {len(recent)} completed tasks{filter_suffix}:")
    include_scope = not getattr(args, "no_scope", False)
    for line in _render_history_entries(recent, include_scope=include_scope):
        print(line)


def cmd_clear(args):
    if TASK_FILE.exists():
        current = load()
        if current:
            log_completed(f"[resume action] {current['task'][:200]}")
        TASK_FILE.unlink()
        print("Resume action cleared and logged as completed.")
    else:
        print("No resume action to clear.")


def for_session_resume():
    current = load()
    if not current:
        return ""
    lines = [
        "",
        "!" * 60,
        "!! RESUME ACTION — DO THIS IMMEDIATELY AFTER WATCHERS ARE UP",
        "!" * 60,
        "",
        f"Task: {current['task']}",
    ]
    if current.get("context"):
        lines.append(f"Context: {json.dumps(current['context'])}")
    lines.append(f"(set at {current['created_at']})")
    lines.append("")
    lines.append("After completing this, run: session-task clear")
    lines.append("!" * 60)
    lines.append("")
    return "\n".join(lines)


def for_session_resume_history(n_resume=5, n_queue=5, since="7d"):
    """Task-history block for session-resume, split into two panels.

    - Resume-action completions (the narrative thread)  : last n_resume in window
    - Queue completions (what finished since last review): last n_queue in window

    Everything older than `since` is excluded. This prevents a flurry of
    queue sweeps from drowning out the last few resume-action narratives.
    """
    entries = _load_all_history_entries()
    if not entries:
        return "No completed tasks recorded yet."

    try:
        windowed = _filter_entries(entries, since=since, layer="all")
    except ValueError:
        windowed = entries

    resume_entries = [e for e in windowed if _classify_entry(e)[0] == "resume"]
    queue_entries = [e for e in windowed if _classify_entry(e)[0].startswith("queue")]

    resume_tail = resume_entries[-n_resume:]
    queue_tail = queue_entries[-n_queue:]

    parts = []
    parts.append(f"### Resume-action trail (last {len(resume_tail)} in {since})")
    if resume_tail:
        parts.extend(_render_history_entries(resume_tail, include_scope=False))
    else:
        parts.append("  (none)")
    parts.append("")
    parts.append(f"### Queue completions (last {len(queue_tail)} in {since})")
    if queue_tail:
        parts.extend(_render_history_entries(queue_tail, include_scope=True))
    else:
        parts.append("  (none)")

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Layer 2: queue.json (scope-based serialization groups)
# ---------------------------------------------------------------------------


def _queue_empty():
    return {
        "schema_version": QUEUE_SCHEMA_VERSION,
        "items": [],
        "locked_scopes": {},
    }


def _atomic_write_text(path, text):
    """Write `text` to `path` atomically: temp file on the same filesystem,
    fsync, then os.replace (an atomic rename). A reader -- or a racing writer
    in a filesystem domain where our advisory flock is NOT honored, e.g. across
    a macOS/Docker bind-mount -- can never observe a half-written or byte-
    interleaved file; it sees either the complete old contents or the complete
    new contents. This is the core fix for the 2026-08-16 queue.json corruption.
    """
    path = Path(path)
    fd, tmp = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w") as tf:
            tf.write(text)
            tf.flush()
            os.fsync(tf.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _salvage_leading_json(raw):
    """Return the leading valid JSON object in `raw` (ignoring any trailing
    bytes), or None. Recovers the common concurrent-write corruption where a
    complete document is followed by an orphaned tail from another writer."""
    try:
        obj, _end = json.JSONDecoder().raw_decode(raw.lstrip())
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(obj, dict) and isinstance(obj.get("items"), list):
        return obj
    return None


def _quarantine_corrupt(raw):
    """Preserve corrupt bytes to a timestamped queue.json.corrupt.<ts> file
    (timestamped so repeated corruptions don't clobber each other). Returns the
    path written, or None on failure."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = QUEUE_FILE.parent / f"queue.json.corrupt.{ts}"
    try:
        dest.write_text(raw)
        return dest
    except OSError:
        try:
            fallback = QUEUE_FILE.with_suffix(".json.corrupt")
            fallback.write_text(raw)
            return fallback
        except OSError:
            return None


class QueueUnrecoverable(Exception):
    """queue.json is unreadable/corrupt and no snapshot could restore it.

    Raised instead of silently resetting to EMPTY: the caller must fail loudly
    (non-zero exit) and NOT write, so every on-disk byte is preserved for
    manual recovery. Carries the recovery-info dict for the alert."""

    def __init__(self, info):
        super().__init__(info.get("reason", "queue unrecoverable"))
        self.info = info


# Transient-read retry budget. A read can see ENOENT / an empty or torn file
# for a moment when another writer in a different lock domain (macOS host vs.
# the Linux container over a bind mount, where flock is NOT coherent) is mid
# os.replace. Treat those as transient: retry with backoff before concluding
# anything. Total worst-case wait ~2s.
_QUEUE_READ_RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.3, 0.5, 0.8)


def _read_retry_delays():
    """Retry delays, honoring SESSION_TASK_READ_RETRY_SLEEP.

    When that env var is a non-negative number of seconds, every retry sleeps
    that fixed amount instead (the retry COUNT is unchanged, so tests keep
    exercising the full retry path but near-instantly). Unset/invalid keeps the
    production backoff.
    """
    raw = os.environ.get("SESSION_TASK_READ_RETRY_SLEEP")
    if raw not in (None, ""):
        try:
            v = float(raw)
            if v >= 0:
                return (v,) * len(_QUEUE_READ_RETRY_DELAYS)
        except ValueError:
            pass
    return _QUEUE_READ_RETRY_DELAYS
QUEUE_SNAPSHOT_KEEP = 20
QUEUE_SNAPSHOT_MIN_INTERVAL_S = 30.0


def _snapshot_dir():
    return QUEUE_FILE.parent / "queue-snapshots"


def _parse_queue_doc(raw):
    """Parse `raw` to a valid queue dict, or None."""
    try:
        obj = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    if isinstance(obj, dict) and isinstance(obj.get("items"), list):
        return obj
    return None


def _read_text_retry(path):
    """Read `path`, retrying transient failures (ENOENT, other OSError).

    Returns (text, None) on success, (None, exc) if it stayed unreadable after
    the full retry budget (a persistently absent file yields FileNotFoundError).
    """
    last = None
    for delay in (0.0,) + _read_retry_delays():
        if delay:
            time.sleep(delay)
        try:
            return Path(path).read_text(), None
        except OSError as exc:
            last = exc
    return None, last


def _snapshot_candidates():
    """Paths of recovery snapshots, newest first: .bak then rolling snaps."""
    out = [QUEUE_BAK_FILE]
    try:
        snaps = sorted(_snapshot_dir().glob("queue.*.json"), reverse=True)
    except OSError:
        snaps = []
    return out + snaps


def _read_bak():
    """Return the newest valid snapshot (.bak first, then rolling) or None."""
    for p in _snapshot_candidates():
        try:
            raw = p.read_text()
        except OSError:
            continue
        doc = _parse_queue_doc(raw)
        if doc is not None:
            return doc
    return None


def _has_any_snapshot():
    for p in _snapshot_candidates():
        try:
            if p.exists():
                return True
        except OSError:
            pass
    return False


def _maybe_rolling_snapshot(text):
    """Keep the last N timestamped snapshots, at most one per interval.
    Best-effort; never fails the queue op."""
    try:
        d = _snapshot_dir()
        d.mkdir(parents=True, exist_ok=True)
        existing = sorted(d.glob("queue.*.json"))
        if existing:
            age = time.time() - existing[-1].stat().st_mtime
            if age < QUEUE_SNAPSHOT_MIN_INTERVAL_S:
                return
        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        _atomic_write_text(d / f"queue.{ts}.json", text)
        existing = sorted(d.glob("queue.*.json"))
        for old in existing[:-QUEUE_SNAPSHOT_KEEP]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError as exc:
        print(f"[session-task] queue rolling snapshot failed: {exc}",
              file=sys.stderr)


def _read_queue_with_recovery():
    """Read + parse queue.json with layered recovery. NEVER resets to empty
    over existing state.

    Returns (data_dict, recovery_info); recovery_info is None on a clean parse.
    Order:
      0. transient read failures (ENOENT, EIO, empty/torn content) are retried
         with backoff -- they are normal when a writer in another lock domain
         is mid-replace, and are NOT corruption;
      1. salvage the leading valid document from corrupt bytes,
      2. newest valid snapshot (.bak, then rolling queue-snapshots/),
      3. if the file was never created and no snapshot exists: a fresh empty
         store (legitimate first run, no alert);
      4. otherwise raise QueueUnrecoverable (fail loud, write nothing).
    Garbage bytes are always quarantined first.
    """
    raw, exc = _read_text_retry(QUEUE_FILE)
    if raw is not None and not raw.strip():
        # Empty file: torn/truncated by a foreign writer if any snapshot
        # exists; otherwise a fresh store. Re-read once more before judging.
        time.sleep(_read_retry_delays()[3])
        raw, exc = _read_text_retry(QUEUE_FILE)
        if raw is not None and not raw.strip():
            if not _has_any_snapshot():
                return _queue_empty(), None
            bak = _read_bak()
            if bak is not None:
                return bak, {
                    "mode": "bak", "reason": "queue.json empty/truncated",
                    "recovered_items": len(bak.get("items", [])),
                    "quarantine": None, "corrupt_bytes": 0,
                }
            raise QueueUnrecoverable({
                "mode": "unrecoverable",
                "reason": "queue.json empty and no valid snapshot",
                "recovered_items": 0, "quarantine": None, "corrupt_bytes": 0,
            })
    if raw is None:
        if isinstance(exc, FileNotFoundError):
            if not _has_any_snapshot():
                return _queue_empty(), None  # genuine first run
            bak = _read_bak()
            if bak is not None:
                return bak, {
                    "mode": "bak",
                    "reason": f"queue.json missing after retries: {exc}",
                    "recovered_items": len(bak.get("items", [])),
                    "quarantine": None, "corrupt_bytes": 0,
                }
        raise QueueUnrecoverable({
            "mode": "unrecoverable", "reason": f"unreadable: {exc}",
            "recovered_items": 0, "quarantine": None, "corrupt_bytes": 0,
        })
    doc = _parse_queue_doc(raw)
    if doc is not None:
        return doc, None
    try:
        json.loads(raw)
        reason = "not a queue document (missing items list)"
    except json.JSONDecodeError as jexc:
        reason = str(jexc)
    quarantine = _quarantine_corrupt(raw)
    q = str(quarantine) if quarantine else None
    salvaged = _salvage_leading_json(raw)
    if salvaged is not None:
        return salvaged, {
            "mode": "salvage-leading", "reason": reason,
            "recovered_items": len(salvaged.get("items", [])),
            "quarantine": q, "corrupt_bytes": len(raw),
        }
    bak = _read_bak()
    if bak is not None:
        return bak, {
            "mode": "bak", "reason": reason,
            "recovered_items": len(bak.get("items", [])),
            "quarantine": q, "corrupt_bytes": len(raw),
        }
    raise QueueUnrecoverable({
        "mode": "unrecoverable", "reason": reason, "recovered_items": 0,
        "quarantine": q, "corrupt_bytes": len(raw),
    })


def _alert_queue_recovery(info):
    """Emit a LOUD alert (stderr + urgent/high claude-event) whenever queue.json
    trouble triggered a recovery or a refusal. NEVER silent."""
    mode = info.get("mode")
    n = info.get("recovered_items", 0)
    q = info.get("quarantine") or "(none)"
    if mode == "unrecoverable":
        tag = "queue-corrupt-unrecoverable"
        priority = "urgent"
        msg = (f"queue.json UNRECOVERABLE ({info.get('reason', '')}); no valid "
               f"snapshot. REFUSING to write -- all on-disk state left intact "
               f"(quarantine: {q}). Restore from {QUEUE_BAK_FILE} or "
               f"{_snapshot_dir()}/ then re-run.")
    elif mode == "bak":
        tag = "queue-corrupt-recovered-bak"
        priority = "high"
        msg = (f"queue.json bad/missing ({info.get('reason', '')}) -- recovered "
               f"{n} item(s) from the newest valid snapshot. Quarantine: {q}.")
    else:
        tag = "queue-corrupt-recovered-salvage"
        priority = "high"
        msg = (f"queue.json CORRUPT -- salvaged {n} item(s) from the leading "
               f"valid document (trailing fragment discarded). Corrupt bytes "
               f"quarantined at {q}.")
    print(f"[session-task] {msg}", file=sys.stderr)
    try:
        _claude_event_notify(tag, msg, {
            "recovered_items": n,
            "quarantine": info.get("quarantine") or "",
            "corrupt_bytes": info.get("corrupt_bytes", 0),
            "reason": info.get("reason", ""),
        }, priority=priority)
    except Exception:  # noqa: BLE001 -- alerting must never break the queue op
        pass


# --- PostgreSQL backend (opt-in; default stays the JSON file) ---------------
# Why: the JSON store is shared between a macOS host and a Linux container over
# a bind mount where flock is not coherent and renames/reads race (2026-08-16
# interleave, 2026-11-24 ENOENT). Postgres gives one lock domain over TCP for
# every writer. Selected by env SESSION_TASK_QUEUE_BACKEND or the file
# <queue dir>/backend containing "postgres"; DSN from SESSION_TASK_PG_DSN
# (wins, e.g. a container pointed at botchat-db:5432) or <queue dir>/pg-dsn
# (0600, never in the repo). Host "auto" in the DSN resolves to
# host.docker.internal inside a container, 127.0.0.1 on the host.
#
# Storage is ONE ROW PER ITEM (see pgqueue.py): a command loads the live
# (non-terminal) set -- or the whole table for the history-scanning commands --
# mutates the same in-memory document the JSON backend uses, and save() writes
# back ONLY the rows that changed (+ an append-only item_history row each) in a
# short transaction. Concurrency: writers take a transaction-scoped advisory
# lock held only for that short load/mutate/save window (tens of ms; never
# across a whole-queue rewrite); pure readers take no lock.
#
# queue.json is kept as a read-only MIRROR for the direct file readers
# (queue-minisite read path, work-queue-exporter, indexer connector, container
# eval scripts): after each committing write a detached `queue pg-mirror`
# process (debounced, single-flight) re-exports it OFF the hot path. Freshness
# guarantee: queue.json reflects every committed write within
# SESSION_TASK_MIRROR_DEBOUNCE (default 0.5 s) + export time (~1 s on a 17 MB
# queue). Readers that need fresh data call session-task, not the file.
# NEVER falls back to an empty queue: any PG problem exits 75 with an alert.
PG_MIRROR_DEBOUNCE = 0.5
_PG_ACTIVE_CONN = None


def _queue_backend():
    b = os.environ.get("SESSION_TASK_QUEUE_BACKEND")
    if not b:
        try:
            b = (QUEUE_FILE.parent / "backend").read_text().strip()
        except OSError:
            b = ""
    return "postgres" if b.lower() in ("postgres", "pg", "postgresql") else "json"


def _pg_dsn():
    dsn = os.environ.get("SESSION_TASK_PG_DSN")
    if not dsn:
        try:
            dsn = (QUEUE_FILE.parent / "pg-dsn").read_text().strip()
        except OSError:
            dsn = ""
    if not dsn:
        raise RuntimeError("no SESSION_TASK_PG_DSN / pg-dsn file")
    if "@auto:" in dsn or "@auto/" in dsn:
        host = ("host.docker.internal" if os.path.exists("/.dockerenv")
                else "127.0.0.1")
        dsn = dsn.replace("@auto", "@" + host, 1)
    if os.environ.get("SESSION_TASK_PG_TEST_SCHEMA_FROM_HOME") and \
            "search_path=" not in dsn:
        # Test-suite isolation: one schema per test HOME in a throwaway DB.
        import hashlib
        tag = hashlib.sha1(str(QUEUE_FILE.parent).encode()).hexdigest()[:12]
        dsn += ("&" if "?" in dsn else "?") + f"search_path=t_{tag}"
    return dsn


def _pgwire():
    d = os.path.dirname(os.path.realpath(__file__))
    if d not in sys.path:
        sys.path.insert(0, d)
    import pgwire
    return pgwire


def _pgq():
    d = os.path.dirname(os.path.realpath(__file__))
    if d not in sys.path:
        sys.path.insert(0, d)
    import pgqueue
    return pgqueue


def _pg_fail(reason):
    """Fail loud: alert + exit 75. NEVER an empty-queue fallback."""
    _alert_queue_recovery({
        "mode": "unrecoverable", "reason": f"postgres backend: {reason}",
        "recovered_items": 0, "quarantine": None, "corrupt_bytes": 0,
    })
    print("[session-task] queue backend is postgres and unusable; refusing to "
          "fall back to an empty/stale queue. Last mirror: "
          f"{QUEUE_FILE} (read-only cache).", file=sys.stderr)
    sys.exit(75)


def _pg_connect():
    pw = _pgwire()
    last = None
    for delay in (0.0, 0.3, 1.0):
        if delay:
            time.sleep(delay)
        try:
            return pw.PgConnection(_pg_dsn(), timeout=5.0)
        except (pw.PgError, OSError, RuntimeError, ValueError) as exc:
            last = exc
    _pg_fail(f"connect failed: {last}")


def _pg_ci_key(it):
    if isinstance(it, dict) and it.get("kind") == CI_KIND:
        return "|".join(_ci_row_key(it))
    return None


class _PgLock:
    """Lock handle for the PG backend: an open transaction (holding the
    short-lived advisory lock for write modes) plus the load baseline. Has
    fileno()/close() so legacy `fcntl.flock(fh, LOCK_UN)` call sites stay
    harmless."""

    def __init__(self, conn, snap):
        self.conn = conn
        self.snap = snap
        self._null = os.open(os.devnull, os.O_RDONLY)

    def fileno(self):
        return self._null

    def close(self):
        global _PG_ACTIVE_CONN
        if self.conn is not None:
            _PG_ACTIVE_CONN = None
            try:
                self.conn.query("ROLLBACK")
            except Exception:  # noqa: BLE001
                pass
            self.conn.close()
            self.conn = None
        if self._null is not None:
            os.close(self._null)
            self._null = None


def _pg_id_taken(candidate):
    """True if a terminal row we did not load already owns this id."""
    conn = _PG_ACTIVE_CONN
    if conn is None:
        return False
    try:
        return bool(conn.query(
            f"SELECT 1 FROM queue_items WHERE id = {_pgwire().quote_literal(candidate)}"))
    except Exception:  # noqa: BLE001
        return False


def _pg_test_autoimport(conn, pw, pgq):
    """Test-suite hook (SESSION_TASK_PG_TEST_AUTOIMPORT=1): treat queue.json
    as the source of truth whenever it differs from what the mirror last
    wrote, so tests that seed/edit the file keep working on this backend."""
    import hashlib
    try:
        raw = QUEUE_FILE.read_bytes()
    except OSError:
        raw = b""
    sha = hashlib.sha1(raw).hexdigest()
    rows = conn.query("SELECT value#>>'{}' FROM queue_meta WHERE key = "
                      "'mirror_sha'") if pgq.initialized(conn) else []
    if rows and rows[0][0] == sha:
        return
    doc = _parse_queue_doc(raw.decode("utf-8", "replace")) if raw.strip() else None
    if doc is None:
        doc = _queue_empty()
    pgq.import_doc(conn, pw, doc, _pg_ci_key, replace=True)
    conn.query("INSERT INTO queue_meta (key, value) VALUES ('mirror_sha', "
               f"to_jsonb({pw.quote_literal(sha)}::text)) ON CONFLICT (key) DO "
               "UPDATE SET value = EXCLUDED.value")


def _pg_open_locked(mode="rw", live=False, want_ids=(), dependents_of=(),
                    want_ci_keys=()):
    global _PG_ACTIVE_CONN
    conn = _pg_connect()
    pw = _pgwire()
    pgq = _pgq()
    try:
        autoimport = bool(os.environ.get("SESSION_TASK_PG_TEST_AUTOIMPORT"))
        # Readers take no lock, so give them ONE snapshot across the several
        # statements a load issues; writers are serialized by the advisory
        # lock and read committed state under it.
        iso = ("ISOLATION LEVEL REPEATABLE READ"
               if mode == "r" and not autoimport else "")
        conn.query(f"BEGIN {iso}; SET LOCAL idle_in_transaction_session_"
                   "timeout = '120s'; SET LOCAL lock_timeout = '60s'")
        if mode != "r" or autoimport:
            conn.query("SELECT " + pgq.lock_key_sql())
        if autoimport:
            pgq.ensure_schema(conn)
            _pg_test_autoimport(conn, pw, pgq)
        elif not pgq.initialized(conn):
            conn.close()
            _pg_fail("queue is not initialised in postgres (run `session-task "
                     "queue pg-migrate` first); refusing to create an empty "
                     "queue")
        if pgq.schema_version(conn) > pgq.LATEST_SCHEMA:
            conn.close()
            _pg_fail("database schema is newer than this session-task")
        data, snap = pgq.load(
            conn, "live" if live else "full", want_ids=want_ids,
            dependents_of=dependents_of, want_ci_keys=want_ci_keys)
    except (pw.PgError, OSError, ValueError, pgq.SchemaTooNew) as exc:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass
        _pg_fail(f"read failed: {exc}")
    lh = _PgLock(conn, snap)
    _PG_ACTIVE_CONN = conn
    return lh, data


def _pg_write_and_unlock(lh, data):
    pw = _pgwire()
    pgq = _pgq()
    data["schema_version"] = QUEUE_SCHEMA_VERSION
    cmd = " ".join(a for a in sys.argv[1:3] if not a.startswith("-"))
    inline = bool(os.environ.get("SESSION_TASK_PG_TEST_AUTOIMPORT"))
    try:
        _ver, writes = pgq.save(lh.conn, pw, data, lh.snap, _pg_ci_key, cmd,
                                commit=not inline)
        if inline:
            # Test-only: refresh the mirror + its fingerprint INSIDE the lock
            # so the next writer's "was queue.json edited behind my back?"
            # check can never observe a committed-but-unmirrored state.
            _pg_mirror_inline(lh.conn, pw, pgq)
            lh.conn.query("COMMIT")
    except (pw.PgError, OSError, ValueError) as exc:
        lh.close()
        _pg_fail(f"write failed (change NOT applied): {exc}")
    lh.close()
    if writes and not inline:
        _pg_mirror_after_commit()


# -- queue.json mirror (read-only cache for direct file readers) -------------

def _pg_mirror_paths():
    d = QUEUE_FILE.parent
    return d / "queue.json.mirror.lock", d / "queue.json.mirror.dirty"


def _pg_mirror_export():
    """Write queue.json from the database (consistent snapshot)."""
    import hashlib
    pw = _pgwire()
    pgq = _pgq()
    conn = pw.PgConnection(_pg_dsn(), timeout=5.0)
    try:
        text, ver, n_items = pgq.export_text(conn, {
            "exported_at": _fmt_ts(),
            "note": "read-only mirror of the postgres queue"})
        QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(QUEUE_FILE, text)
        if os.environ.get("SESSION_TASK_PG_TEST_AUTOIMPORT"):
            sha = hashlib.sha1(text.encode()).hexdigest()
            conn.query("INSERT INTO queue_meta (key, value) VALUES "
                       f"('mirror_sha', to_jsonb({pw.quote_literal(sha)}::text))"
                       " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")
    finally:
        conn.close()
    return ver, n_items


def _pg_mirror_inline(conn, pw, pgq):
    import hashlib
    text, _ver, _n = pgq.export_text(conn, {
        "exported_at": _fmt_ts(), "note": "test mirror"}, own_txn=False)
    QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(QUEUE_FILE, text)
    sha = hashlib.sha1(text.encode()).hexdigest()
    conn.query("INSERT INTO queue_meta (key, value) VALUES "
               f"('mirror_sha', to_jsonb({pw.quote_literal(sha)}::text))"
               " ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value")


def _pg_mirror_after_commit():
    mode = os.environ.get("SESSION_TASK_MIRROR", "async")
    if mode == "off":
        return
    try:
        if mode == "sync":
            _pg_mirror_export()
            return
        lock_path, dirty = _pg_mirror_paths()
        dirty.parent.mkdir(parents=True, exist_ok=True)
        dirty.touch()
        subprocess.Popen(
            [sys.executable, os.path.realpath(__file__), "queue", "pg-mirror"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, start_new_session=True,
            close_fds=True)
    except Exception as exc:  # noqa: BLE001 - mirror must never fail a write
        print(f"[session-task] queue.json mirror not refreshed: {exc}",
              file=sys.stderr)


def cmd_queue_pg_mirror(args):
    """Refresh queue.json from Postgres. Single-flight: if another mirror
    process holds the lock it only leaves a `dirty` marker (the holder
    re-checks it after releasing), so a burst of writes coalesces into one
    export per debounce window. `--once` exports immediately and exits."""
    lock_path, dirty = _pg_mirror_paths()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if args.once:
        ver, n = _pg_mirror_export()
        print(f"mirrored version {ver} ({n} items) to {QUEUE_FILE}")
        return
    debounce = float(os.environ.get("SESSION_TASK_MIRROR_DEBOUNCE",
                                    PG_MIRROR_DEBOUNCE))
    while True:
        fh = open(lock_path, "a+")
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return  # the holder will see our dirty marker
        try:
            while dirty.exists():
                time.sleep(debounce)
                try:
                    dirty.unlink()
                except FileNotFoundError:
                    pass
                try:
                    _pg_mirror_export()
                except Exception as exc:  # noqa: BLE001
                    print(f"[session-task] mirror export failed: {exc}",
                          file=sys.stderr)
                    dirty.touch()
                    return
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        if not dirty.exists():
            return


def _pg_load_items_silent():
    pw = _pgwire()
    try:
        conn = pw.PgConnection(_pg_dsn(), timeout=2.0)
    except Exception:  # noqa: BLE001
        return {}
    try:
        rows = conn.query("SELECT id, to_jsonb(scope)::text FROM queue_items")
    except Exception:  # noqa: BLE001
        return {}
    finally:
        conn.close()
    return {i: {"id": i, "scope": json.loads(s) if s else []}
            for i, s in rows}


def cmd_queue_pg_migrate(args):
    """Idempotent JSON -> Postgres migration (row per item). Backs up
    queue.json first and never modifies it. Applies schema migrations, then
    imports; if the database already holds a queue it is a no-op unless
    --force (which REPLACES the database contents from the JSON file)."""
    pw = _pgwire()
    pgq = _pgq()
    raw, exc = _read_text_retry(QUEUE_FILE)
    if raw is None:
        print(f"cannot read {QUEUE_FILE}: {exc}", file=sys.stderr)
        sys.exit(1)
    doc = _parse_queue_doc(raw)
    if doc is None:
        print("queue.json is not a valid queue doc; refusing", file=sys.stderr)
        sys.exit(1)
    n = len(doc.get("items", []))
    if args.dry_run:
        print(f"would migrate {n} item(s) from {QUEUE_FILE}")
        return
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = QUEUE_FILE.parent / f"queue.json.pre-pg-migrate.{ts}"
    backup.write_text(raw)
    conn = pw.PgConnection(_pg_dsn(), timeout=5.0)
    try:
        conn.query("BEGIN")
        conn.query("SELECT " + pgq.lock_key_sql())
        pgq.ensure_schema(conn)
        if pgq.initialized(conn) and not args.force:
            cnt = conn.query("SELECT count(*) FROM queue_items")[0][0]
            conn.query("ROLLBACK")
            print(f"postgres queue already initialised ({cnt} items); "
                  "idempotent no-op (use --force to REPLACE it from JSON)")
            return
        imported, dupes = pgq.import_doc(conn, pw, doc, _pg_ci_key,
                                         replace=True)
        conn.query("COMMIT")
    except (pw.PgError, pgq.SchemaTooNew) as exc:
        try:
            conn.query("ROLLBACK")
        except Exception:  # noqa: BLE001
            pass
        print(f"migration failed: {exc}", file=sys.stderr)
        sys.exit(1)
    finally:
        conn.close()
    print(f"migrated {imported} item(s) ({dupes} duplicate id(s) kept in item_history); "
          f"backup at {backup}. Verify, then flip the switch with: "
          f"echo postgres > {QUEUE_FILE.parent / 'backend'}")


def cmd_queue_pg_export_json(args):
    """Write the PG queue back to queue.json in the plain legacy shape
    (rollback path; no `mirror` stamp)."""
    pw = _pgwire()
    conn = _pg_connect()
    try:
        data, ver = _pgq().export_doc(conn)
    finally:
        conn.close()
    _atomic_write_text(QUEUE_FILE, json.dumps(data, indent=2) + "\n")
    print(f"exported version {ver} ({len(data.get('items', []))} items) "
          f"to {QUEUE_FILE}")


def _pg_status_lines(conn):
    pgq = _pgq()
    ver = pgq.schema_version(conn)
    lines = [f"schema_version={ver}/{pgq.LATEST_SCHEMA}"]
    if ver < 1:
        lines.append("state=absent (schema not migrated yet)")
        return lines
    by = conn.query("SELECT status, count(*) FROM queue_items GROUP BY 1 "
                    "ORDER BY 1")
    lines.append("items_by_status=" + ",".join(f"{s or '?'}:{c}" for s, c in by))
    meta = dict(conn.query("SELECT key, value#>>'{}' FROM queue_meta"))
    lines.append(f"initialized={'initialized' in meta} "
                 f"version={meta.get('version')}")
    lines.append("history_rows=" +
                 conn.query("SELECT count(*) FROM item_history")[0][0])
    return lines


def _pg_probe():
    """Read-only Postgres probe for `pg-status --postgres`. Never alerts, never
    retries with sleeps, never writes. Returns (ok, lines)."""
    try:
        pw = _pgwire()
        conn = pw.PgConnection(_pg_dsn(), timeout=5.0)
    except Exception as exc:  # noqa: BLE001 - report any probe failure
        return False, [f"postgres: UNREACHABLE ({exc})"]
    lines = ["postgres: reachable"]
    try:
        lines.append("server_version=" + conn.query("SELECT version()")[0][0])
        lines += _pg_status_lines(conn)
    except Exception as exc:  # noqa: BLE001
        return False, lines + [f"postgres: query failed ({exc})"]
    finally:
        conn.close()
    return True, lines


def _history_prune_pg(conn, cutoff_iso, dry_run, batch=5000):
    """Delete item_history rows older than cutoff. The newest history row of
    every item that still exists in queue_items is always kept, so a live item
    never loses its latest after-image. Batched; idempotent."""
    keep = ("hid NOT IN (SELECT max(h2.hid) FROM item_history h2 "
            "JOIN queue_items qi ON qi.id = h2.item_id GROUP BY h2.item_id)")
    where = f"at < '{cutoff_iso}'::timestamptz AND {keep}"
    total = int(conn.query("SELECT count(*) FROM item_history")[0][0])
    n = int(conn.query(f"SELECT count(*) FROM item_history WHERE {where}")[0][0])
    if dry_run:
        return total, n, 0
    deleted = 0
    while True:
        got = int(conn.query(
            "WITH d AS (DELETE FROM item_history WHERE hid IN ("
            f"SELECT hid FROM item_history WHERE {where} ORDER BY hid "
            f"LIMIT {int(batch)}) RETURNING 1) SELECT count(*) FROM d")[0][0])
        deleted += got
        if got < batch:
            break
    return total, n, deleted


def cmd_queue_history_prune(args):
    """Retention for the Postgres `item_history` table (append-only, one row
    per change). JSON backend has no such table: reports and exits 0."""
    try:
        age = _parse_duration(args.older_than)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)
    if _queue_backend() != "postgres":
        print("backend=json: no item_history table; nothing to prune")
        return
    cutoff = (datetime.now(timezone.utc) - age).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = _pg_connect()
    try:
        total, eligible, deleted = _history_prune_pg(
            conn, cutoff, args.dry_run, batch=args.batch)
    finally:
        conn.close()
    if args.json:
        print(json.dumps({"cutoff": cutoff, "dry_run": bool(args.dry_run),
                          "history_rows": total, "eligible": eligible,
                          "deleted": deleted}))
    elif args.dry_run:
        print(f"would prune {eligible} of {total} item_history rows "
              f"older than {cutoff}")
    else:
        print(f"pruned {deleted} of {total} item_history rows "
              f"older than {cutoff}")


def cmd_queue_pg_status(args):
    backend = _queue_backend()
    if getattr(args, "postgres", False):
        ok, lines = _pg_probe()
        print(f"backend={backend} (probing postgres; nothing changed)")
        for ln in lines:
            print(ln)
        sys.exit(0 if ok else 1)
    if backend != "postgres":
        try:
            snaps = len(list(_snapshot_dir().glob("queue.*.json")))
        except OSError:
            snaps = 0
        bak = QUEUE_BAK_FILE.exists()
        print(f"backend=json snapshots={snaps} bak={'yes' if bak else 'no'} "
              f"(postgres not in use; probe with: queue pg-status --postgres)")
        return
    conn = _pg_connect()
    try:
        lines = _pg_status_lines(conn)
    finally:
        conn.close()
    try:
        age = max(0, int(time.time() - QUEUE_FILE.stat().st_mtime))
        lines.append(f"mirror_age_s={age}")
    except OSError:
        lines.append("mirror=absent")
    print(f"backend={backend}")
    for ln in lines:
        print(ln)


def _queue_open_locked(mode, live=False, want_ids=(), dependents_of=(),
                       want_ci_keys=()):
    """Acquire the queue write lock and read queue.json with corruption recovery.

    Returns (lock_handle, data). The lock is fcntl.flock(LOCK_EX) held on a
    DEDICATED, never-renamed lock file (queue.json.lock) -- decoupled from the
    data file so queue.json can be rewritten atomically (temp + os.replace)
    without the rename invalidating an in-progress writer's lock (which would
    reintroduce lost updates among same-domain writers). Caller MUST release via
    _queue_write_and_unlock (writes + unlocks) or _queue_unlock_readonly
    (unlocks only). `mode` is informational -- we always take LOCK_EX.
    """
    QUEUE_FILE.parent.mkdir(parents=True, exist_ok=True)
    if _queue_backend() == "postgres":
        lock_fh, data = _pg_open_locked(
            mode, live=live, want_ids=want_ids, dependents_of=dependents_of,
            want_ci_keys=want_ci_keys)
        recovery = None
    else:
        lock_fd = os.open(str(QUEUE_LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o600)
        lock_fh = os.fdopen(lock_fd, "r+")
        fcntl.flock(lock_fh, fcntl.LOCK_EX)
        # Read under the lock so same-domain writers serialize.
        try:
            data, recovery = _read_queue_with_recovery()
        except QueueUnrecoverable as qexc:
            # Fail loud, write NOTHING: release the lock and exit non-zero so
            # no caller can persist an empty store over recoverable bytes.
            _alert_queue_recovery(qexc.info)
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
            lock_fh.close()
            sys.exit(75)
    if recovery is not None:
        _alert_queue_recovery(recovery)
    # Normalize
    if not isinstance(data, dict) or "items" not in data:
        data = _queue_empty()
    data.setdefault("schema_version", QUEUE_SCHEMA_VERSION)
    data.setdefault("items", [])
    # locked_scopes is a dict: {<token>: {"reason": "...", "locked_at": "iso"}}
    # Persists in queue.json so it survives /clear and process restarts.
    locked = data.get("locked_scopes")
    if not isinstance(locked, dict):
        locked = {}
    # Defensive: drop any obviously-malformed entries.
    cleaned: dict[str, dict] = {}
    for k, v in locked.items():
        if not isinstance(k, str) or not k:
            continue
        if isinstance(v, dict):
            cleaned[k] = {
                "reason": str(v.get("reason") or ""),
                "locked_at": str(v.get("locked_at") or ""),
            }
        else:
            # Tolerate legacy bare-string entries.
            cleaned[k] = {"reason": str(v) if v else "", "locked_at": ""}
    data["locked_scopes"] = cleaned

    # Read-time migration (2026-05-08): legacy items carrying a `depends_on`
    # list are translated into `task:<id>` scope tokens. Both representations
    # are unioned in `_iter_dep_ids` so behavior is identical regardless of
    # which form a record is stored in -- but going forward we materialize
    # deps as scope tokens so locks, depends_on, and serialization scope all
    # speak the same language. The legacy field is preserved on read and
    # only stripped when the item is rewritten via `_queue_write_and_unlock`.
    for it in data.get("items", []):
        if not isinstance(it, dict):
            continue
        legacy = it.get("depends_on")
        if not legacy or not isinstance(legacy, list):
            continue
        scope = list(it.get("scope") or [])
        existing_targets = {
            _task_token_target(t) for t in scope if _is_task_token(t)
        }
        added = False
        for d in legacy:
            if not isinstance(d, str) or not d:
                continue
            if d in existing_targets:
                continue
            scope.append(f"task:{d}")
            existing_targets.add(d)
            added = True
        if added:
            it["scope"] = scope
        # Drop the legacy field once the migration runs -- we keep the same
        # info as scope tokens. The next write persists it.
        it.pop("depends_on", None)
    return lock_fh, data


def _queue_write_and_unlock(fh, data):
    """Atomically persist queue.json, snapshot to .bak, and release the lock.

    The temp+rename write guarantees a reader or racing (cross-domain) writer
    never observes a torn or byte-interleaved file -- the root cause of the
    3.9MB corruption. The .bak snapshot is the last-good full write, used as a
    recovery source by `_read_queue_with_recovery` if queue.json is later found
    corrupt. `fh` is the flock lock handle returned by `_queue_open_locked`.
    """
    if isinstance(fh, _PgLock):
        return _pg_write_and_unlock(fh, data)
    data["schema_version"] = QUEUE_SCHEMA_VERSION
    text = json.dumps(data, indent=2) + "\n"
    _atomic_write_text(QUEUE_FILE, text)
    # Best-effort last-good snapshot; never fail the queue op on a .bak error.
    try:
        _atomic_write_text(QUEUE_BAK_FILE, text)
    except OSError as exc:
        print(f"[session-task] queue .bak snapshot failed: {exc}",
              file=sys.stderr)
    _maybe_rolling_snapshot(text)
    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()


def _live_open(mode, args=None, ids=(), ci=False):
    """`_queue_open_locked` for commands that only need the live (non-terminal)
    queue plus the item(s) they name: on the Postgres backend this loads a few
    dozen rows instead of the whole history. JSON ignores the hint."""
    wid = [i for i in ids if i]
    if args is not None and isinstance(getattr(args, "id", None), str):
        wid.append(args.id)
    keys = []
    if ci and args is not None and all(
            getattr(args, n, None) for n in ("provider", "repo", "run")):
        keys.append("|".join(_ci_key(args.provider, args.repo, args.run,
                                     getattr(args, "job", None) or "")))
    return _queue_open_locked(mode, live=True, want_ids=wid,
                              want_ci_keys=keys)


def _queue_unlock_readonly(fh):
    if isinstance(fh, _PgLock):
        return fh.close()
    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()


def _new_id():
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    while True:
        cand = f"q-{day}-{secrets.token_hex(2)}"
        # Postgres live-set loads do not hold terminal rows in memory: ask
        # the database so a fresh id can never collide with an old one.
        if not _pg_id_taken(cand):
            return cand


def _new_group_id():
    return f"g-{secrets.token_hex(4)}"


# --- scope tokens --------------------------------------------------------

_TYPED_TOKEN_RE = re.compile(r"^(repo|resource|book|agent-proto):")
# `branch:<repo>@<branch>` scope tokens (worktree-derived scope, phase 0).
# A branch-qualified claim is strictly narrower than `repo:<repo>`. The split
# is on the FIRST `@` (repo dir names never contain `@`; branch names may
# contain `/`). Overlap: same repo+branch overlaps itself, different
# branches/repos are disjoint, and `repo:R` / `path:R/..` overlap every
# `branch:R@*` (a whole-repo or path claim does not say which branch).
# Phase 0 ships the token type only: nothing in the CLI emits it yet.
_BRANCH_TOKEN_PREFIX = "branch:"
# `path:<repo>/<subdir>` scope tokens (added 2026-05-11 to fix
# over-serialization within large repos -- e.g. an example-monorepo's
# monitoring/ vs queue-minisite/ subtrees both tagging `repo:example-monorepo`
# even though their files are disjoint). Semantics: a `path:` token is a
# finer-grained claim WITHIN a repo. The first segment is the repo name;
# everything after is a path within that repo.
#  - Two `path:X/...` tokens overlap iff one path is a prefix of the other
#    (segment-wise) -- siblings are disjoint.
#  - `repo:X` overlaps every `path:X/...` (the broad claim still wins).
#  - `path:X/...` and `path:Y/...` never overlap (different repo).
_PATH_TOKEN_PREFIX = "path:"
# `task:<queue-id>` scope tokens (added 2026-05-08 to unify --depends-on with
# scope). Semantics: an item carrying `task:<id>` in its scope is blocked
# until queue id <id> reaches a terminal state (done). The token is INERT
# for normal scope-conflict / scope-overlap purposes -- it does NOT
# serialize peers. Two items both carrying `task:q-A` are NOT in scope
# conflict; the readiness gate (in _item_is_ready) consults the queue to
# resolve the dep separately. This way `--depends-on q-A` is just
# parser-level sugar for `--scope task:q-A`, and `queue lock task:q-A`
# Just Works without a second code path.
_TASK_TOKEN_PREFIX = "task:"


def _is_task_token(tok):
    return isinstance(tok, str) and tok.startswith(_TASK_TOKEN_PREFIX)


def _task_token_target(tok):
    """Return the queue id referenced by a `task:<id>` token, or None."""
    if not _is_task_token(tok):
        return None
    return tok[len(_TASK_TOKEN_PREFIX):]


_BRANCH_BAD_CHARS_RE = re.compile(r"[\x00-\x20\x7f~^:?*\[\\]")


def _parse_branch_token(tok):
    """Return (repo, branch) for a valid `branch:<repo>@<branch>`, else None."""
    if not isinstance(tok, str) or not tok.startswith(_BRANCH_TOKEN_PREFIX):
        return None
    body = tok[len(_BRANCH_TOKEN_PREFIX):]
    repo, sep, branch = body.partition("@")
    if not sep or not repo or not branch:
        return None
    if "/" in repo or _BRANCH_BAD_CHARS_RE.search(repo):
        return None
    if (_BRANCH_BAD_CHARS_RE.search(branch) or "@{" in branch
            or ".." in branch or branch.startswith(("/", "-"))
            or branch.endswith(("/", ".", ".lock")) or "//" in branch):
        return None
    return (repo, branch)


def _is_branch_token(tok):
    return _parse_branch_token(tok) is not None


def _normalize_token(tok):
    """Normalize a single scope token.

    - Expand leading ~ in file: tokens.
    - Strip a trailing /** on file: tokens (it's redundant with prefix match,
      kept purely as readability sugar in prompts).
    - Leave '*' alone.
    - Typed tokens (repo:/resource:/book:/agent-proto:) are exact-match.
    - `path:<repo>/<subdir>` tokens (since 2026-05-11) normalize the suffix:
      collapse repeated slashes, strip leading/trailing slashes, and reject
      empty / repo-only forms (`path:X` must use `repo:X` instead). The
      stored form is always `path:<repo>/<a>/<b>/...` with single-slash
      separators and no trailing slash.
    - `task:<id>` tokens (since 2026-05-08) are exact-match and inert for
      scope-conflict purposes; their semantics live in _item_is_ready.
    """
    if not tok or not isinstance(tok, str):
        raise ValueError(f"Scope token must be non-empty string: {tok!r}")
    if tok == "*":
        return "*"
    if tok.startswith("file:"):
        path = tok[len("file:"):]
        # Strip trailing /** or ** (explicit recursive intent -- same semantic)
        if path.endswith("/**"):
            path = path[:-3]
        elif path.endswith("**"):
            path = path[:-2]
        # Expand ~
        if path.startswith("~"):
            path = os.path.expanduser(path)
        # Keep trailing slash intent: directories prefix-match like file:/foo/
        # matches file:/foo/bar. We do NOT force or strip trailing slash --
        # prefix match handles both file:/foo and file:/foo/.
        return f"file:{path}"
    if tok.startswith(_PATH_TOKEN_PREFIX):
        body = tok[len(_PATH_TOKEN_PREFIX):]
        # Collapse repeated separators and strip leading/trailing /.
        segments = [s for s in body.split("/") if s]
        if len(segments) < 2:
            # `path:` is meant for sub-repo claims. A bare `path:X` would be
            # indistinguishable from `repo:X` and would muddle the overlap
            # rules -- force callers to use `repo:X` for the whole-repo claim.
            raise ValueError(
                f"path: tokens require a repo AND a subpath "
                f"(use repo:<name> for the whole repo): {tok!r}"
            )
        return f"{_PATH_TOKEN_PREFIX}{'/'.join(segments)}"
    if tok.startswith(_BRANCH_TOKEN_PREFIX):
        parsed = _parse_branch_token(tok)
        if parsed is None:
            raise ValueError(
                f"branch: tokens must look like branch:<repo>@<branch> with a "
                f"non-empty repo (no '/' or '@') and a git-valid branch "
                f"(no spaces, control chars, '@{{', '..', '~^:?*[\\'): {tok!r}"
            )
        return tok
    if _TYPED_TOKEN_RE.match(tok):
        return tok
    if _is_task_token(tok):
        return tok
    # Unknown / untyped token: accept as-is (exact match).
    return tok


def _list_valid_repos():
    """Return the sorted list of directory names under SESSION_TASK_REPOS_DIR.

    Returns None (distinct from an empty list) when the repos dir does not
    exist or isn't a directory -- callers treat None as "can't validate,
    fail open". Hidden dirs (leading '.') are excluded; they're never repo
    working trees a `repo:` scope would name.
    """
    root = SESSION_TASK_REPOS_DIR
    try:
        if not root.is_dir():
            return None
        return sorted(
            p.name
            for p in root.iterdir()
            if p.is_dir() and not p.name.startswith(".")
        )
    except OSError:
        # Unreadable / permission error -> fail open (return None).
        return None


_WORKTREE_TOKEN_PREFIX = "worktree:"


def _is_train_repo(name):
    """True when ``SESSION_TASK_REPOS_DIR/<name>`` is a merge-train repo.

    Mechanical rule: its working copy carries
    ``.gitea/workflows/merge-train.yml``. Agents on such repos each work in
    their own git worktree and push their own ``train/*`` branch; the train
    batches the landings, so repo-level serialization is pointless
    (Andrew 2026-12-10). Opt-out: ``SESSION_TASK_NO_TRAIN_WORKTREE_SCOPE=1``.
    """
    if os.environ.get("SESSION_TASK_NO_TRAIN_WORKTREE_SCOPE", "").strip() not in ("", "0"):
        return False
    if not name or "/" in name or name.startswith("."):
        return False
    try:
        return (SESSION_TASK_REPOS_DIR / name / ".gitea" / "workflows"
                / "merge-train.yml").is_file()
    except OSError:
        return False


def _rewrite_train_repo_scope(scope, qid):
    """Rewrite ``repo:<r>`` / ``train:<r>/...`` tokens on merge-train repos to
    a per-item ``worktree:<r>/<qid>`` token (exact-match, so it never overlaps
    another item). Returns ``(new_scope, original_scope_or_None)``; the second
    value is the pre-rewrite scope (kept on the item as ``orig_scope`` for
    display/filtering) when anything changed. Non-train repos untouched."""
    out, changed, seen = [], False, set()
    for tok in scope:
        repo = None
        if isinstance(tok, str):
            if tok.startswith("repo:"):
                repo = tok[len("repo:"):].strip()
            elif tok.startswith("train:"):
                repo = tok[len("train:"):].split("/", 1)[0].split("@", 1)[0].strip()
        if repo and _is_train_repo(repo):
            new = f"{_WORKTREE_TOKEN_PREFIX}{repo}/{qid}"
            changed = True
            if new not in seen:
                seen.add(new)
                out.append(new)
            continue
        out.append(tok)
    return (out, list(scope)) if changed else (list(scope), None)



def _validate_repo_scope_tokens(tokens):
    """Validate that every `repo:<name>` token names a real repos-dir dir.

    Only the `repo:` prefix is checked; all other scope namespaces
    (`resource:`, `path:`, `hostjob:`, `slack-mcp-*`, free-form, ...) pass
    through untouched.

    Fail-open cases (no error raised):
      * SESSION_TASK_REPOS_DIR missing / not a dir / unreadable
        (`_list_valid_repos()` is None) -- e.g. a stripped-down deploy or a
        test tmpdir with no `repos/` subtree.
      * `SESSION_TASK_REPOS_NO_VALIDATE` env var set to a non-empty,
        non-"0" value (deliberate escape hatch for genuine edge cases:
        a repo not yet cloned, a scratch scope, etc.).

    Raises ValueError with an actionable message (naming the bad token, the
    repos dir, and the valid repo list) on the first invalid `repo:` token.
    """
    bypass = os.environ.get("SESSION_TASK_REPOS_NO_VALIDATE", "").strip()
    if bypass not in ("", "0"):
        return
    valid = _list_valid_repos()
    if valid is None:
        return  # can't validate -> fail open
    valid_set = set(valid)
    for tok in tokens or []:
        if not isinstance(tok, str) or not tok.startswith("repo:"):
            continue
        name = tok[len("repo:"):].strip()
        if not name:
            # An empty repo:<> token is malformed regardless of the dir list.
            raise ValueError(
                f"scope {tok!r} invalid: empty repo name "
                f"(use repo:<name> where <name> is a directory in "
                f"{SESSION_TASK_REPOS_DIR})"
            )
        if name not in valid_set:
            listing = ", ".join(valid) if valid else "(none)"
            raise ValueError(
                f"scope {tok!r} invalid: no directory {name!r} in "
                f"{SESSION_TASK_REPOS_DIR}. Valid repos: {listing}. "
                f"(If this is a genuine edge case -- e.g. a repo not yet "
                f"cloned -- set SESSION_TASK_REPOS_NO_VALIDATE=1 to bypass, "
                f"or point SESSION_TASK_REPOS_DIR at the right root.)"
            )


# ---------------------------------------------------------------------------
# Add-time scope/target heuristic (botchat #2346, 2026-07-24)
# ---------------------------------------------------------------------------
#
# Andrew flagged a distinct failure from the invented-scope-name bug the
# repo-dir validator (`_validate_repo_scope_tokens`) already catches: a task
# whose DESCRIPTION clearly names one repo but whose `--scope` claims a
# DIFFERENT (real) repo. The concrete case: a task editing
# `<org>/platform-html-to-pdf` was scoped `repo:platform` (the monorepo)
# -- both are real dirs, so the dir validator passed it -- but the scope is the
# WRONG repo, over-serializing/racing independent per-repo work.
#
# This heuristic runs at `queue add` time: when the description/summary names a
# SINGLE, unambiguous target repo (via an `<org>/<repo>` / `~/repos/<repo>`
# path, a `<repo> #<num>` PR reference, or a bare known-repo-dir name) and the
# `--scope` does NOT include a matching `repo:<that>` (nor a `path:<that>/...`
# nor `*`), we emit a loud stderr WARNING. It NEVER hard-rejects (Andrew:
# "prefer warn-loudly over hard-reject at add-time if the heuristic could
# misfire") -- the enforcing gate is spawn-time. It is deliberately
# conservative: it only fires on a clear single target, and defers entirely
# when the text is ambiguous (0 or >1 candidate repos).
#
# Three further guards keep it from firing on CORRECT input -- the failure mode
# that matters most for a warning, because a warning that cries wolf gets
# tuned out and then the real one is missed too:
#
#   * an `<org>/<repo>` reference must START a token, so an absolute path under
#     a home directory that happens to share a name with a configured org is
#     not read as a forge reference;
#   * a repo named only inside a PROHIBITION ("do not reference <repo> paths")
#     is not the work target;
#   * and the warning never fires when a repo the scope claims is mentioned in
#     the task text at all -- any mention corroborates the scope.
#
# The spawn-time gate (`tools/hooks/pre-agent-queue-gate-hook`) grew the same
# three guards for the same shapes. They stay as separate implementations on
# purpose: the two heuristics take different input (short prose vs a whole agent
# prompt) and confirm candidates differently (this one requires the name to be a
# real dir under the repos root and therefore also trusts a bare distinctive
# name; the gate trusts only prefixed forms and never touches the filesystem).

# Git-forge orgs whose repos get referred to as `<org>/<repo>` in task text.
# CONFIGURABLE, never hardcoded to a particular user's employer/client: set
# `CLAUDE_REPO_ORGS` to a comma/whitespace-separated list (e.g.
# `CLAUDE_REPO_ORGS="acme-sf,acme-labs"`). The upstream project's own org is
# always recognised so a default install still resolves `<owner>/<repo>`.
DEFAULT_REPO_ORGS = ("hndrewaall",)
_ORG_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _repo_orgs():
    """Configured `<org>/<repo>` prefixes, defaults included.

    Implausible tokens are ignored rather than fatal -- a typo'd env var must
    never break `queue add`.
    """
    orgs = set(DEFAULT_REPO_ORGS)
    for tok in re.split(r"[,\s]+", os.environ.get("CLAUDE_REPO_ORGS", "")):
        tok = tok.strip()
        if tok and _ORG_TOKEN_RE.match(tok):
            orgs.add(tok)
    return sorted(orgs)


# An `<org>/<repo>` reference only counts when it STARTS a token -- optionally
# behind a forge host (`github.com/<org>/<repo>`, `git@host:<org>/<repo>`).
# Without this, a configured org name that is ALSO a home-directory name turns
# every absolute path under it into an apparent repo reference: a path like
# `/home/<org>/<leaf>/settings.json` yielded the target `<leaf>` whenever that
# leaf happened to collide with a real repo dir name, and the heuristic warned
# that a correctly-scoped task was mis-scoped. A path separator immediately
# before the org is exactly the signal that this is a directory, not a forge
# reference. (The same fix landed in the spawn-time gate; see
# `tools/hooks/pre-agent-queue-gate-hook`.)
_ORG_REF_BOUNDARY = r"""(?:^|[\s(\[{<>,;"'`*|@])"""
_FORGE_HOST = r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.)+[A-Za-z]{2,}"
_ORG_REF_PREFIX = _ORG_REF_BOUNDARY + r"(?:(?:https?://)?" + _FORGE_HOST + r"[:/])?"

# A repo named in a clause that FORBIDS touching it is not the work target. The
# common shape is a no-leakage instruction on an otherwise correctly-scoped
# task ("do not reference <other-repo> paths in the PR body"): the heuristic
# read the FORBIDDEN repo as the target and told the operator to re-scope onto
# a repo the task never touches. Cues are prohibition/exclusion phrases that
# take an object; bare "no" / "not" are deliberately NOT cues -- they are far
# too common in ordinary task text to disqualify a whole clause.
_PROHIBITION_CUE_RE = re.compile(
    r"(?:\bdo\s+not\b|\bdon'?t\b|\bnever\b|\bmust\s+not\b|\bmay\s+not\b"
    r"|\bshould\s+not\b|\bcannot\b|\bcan'?t\b|\bwithout\b|\bavoid\b"
    r"|\bexcept\b|\bexclud\w*|\bother\s+than\b|\brather\s+than\b"
    r"|\binstead\s+of\b|\bunrelated\b|\bforbidden\b|\bprohibited\b"
    r"|\boff-limits\b|\bnothing\s+in\b|\bstay\s+out\s+of\b"
    r"|\bnot\s+touch\b|\bleakage\b)",
    re.IGNORECASE,
)

# Prohibition cues scope to a CLAUSE, not to a whole task description. The
# spawn-time gate can work line-by-line because agent prompts arrive already
# line-broken; a `queue add` description is typically one short line holding
# several clauses ("fix the gate; do not reference <other-repo> paths"), so
# splitting only on newlines would let one prohibition silence the real target.
# Separators: a newline, a semicolon, or sentence-terminal punctuation followed
# by whitespace. `.` is only a boundary when whitespace follows it, so an
# interior dot in a repo name (`some-repo.bak.v13`) never splits a segment.
_CLAUSE_SEP_RE = re.compile(r"(\r?\n+|;|(?<=[.!?])[ \t]+)")


def _segment_prose(text):
    """Split prose into (segments, carry) for the prohibition filter.

    ``carry[i]`` is True when segment ``i`` merely CONTINUES segment ``i-1``
    across a line wrap, in which case a cue in ``i-1`` governs ``i`` too (a
    prohibition that wraps mid-phrase still covers the repo it forbids). A
    semicolon or a sentence boundary does NOT carry: "do not touch <a>; work in
    <b>" must leave `<b>` detectable.
    """
    parts = _CLAUSE_SEP_RE.split(text or "")
    segments = parts[0::2]
    separators = parts[1::2]
    carry = [False]
    for sep in separators:
        carry.append("\n" in sep)
    return segments, carry


def _text_names_repo(text, repo):
    """True when `repo` occurs as a whole word ANYWHERE in `text`.

    Deliberately looser than target DETECTION: any mention counts, including
    one inside a prohibition, and the "distinctive name" filter that guards
    bare-mention detection does not apply. This is the corroboration test for
    the mismatch warning, whose job is to find a reason NOT to fire.
    """
    return bool(
        re.search(
            r"(?<![A-Za-z0-9._-])" + re.escape(repo) + r"(?![A-Za-z0-9._-])",
            text or "",
        )
    )


def _build_repo_path_mention_res():
    """Path-shaped mentions: `<org>/<repo>`, `~/repos/<repo>`,
    `/Users/.../repos/<repo>`, `repo:<name>`. Captures the trailing repo
    segment. We intentionally match a small set of known org/path prefixes
    rather than any `a/b` (which would false-positive on prose like "and/or"),
    and the `<org>/<repo>` form must additionally START a token so a home
    directory that shares a name with a configured org is not read as a forge
    reference.
    """
    res = [
        re.compile(
            _ORG_REF_PREFIX + re.escape(org) + r"/([A-Za-z0-9._-]+)", re.MULTILINE
        )
        for org in _repo_orgs()
    ]
    res.append(
        re.compile(r"(?:~|/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/repos/([A-Za-z0-9._-]+)")
    )
    res.append(re.compile(r"repo:([A-Za-z0-9._-]+)"))
    return res


_REPO_PATH_MENTION_RES = _build_repo_path_mention_res()


def _repo_scope_names(scope):
    """Return the set of repo names claimed by `repo:` / `path:` scope tokens.

    `repo:X` -> X; `path:X/...` -> X. Used to check whether the scope already
    covers a heuristically-detected target repo.
    """
    names = set()
    for tok in scope or []:
        if not isinstance(tok, str):
            continue
        if tok.startswith("repo:"):
            n = tok[len("repo:"):].strip()
            if n:
                names.add(n)
        elif _is_path_token(tok):
            n = _path_token_repo(tok)
            if n:
                names.add(n)
        elif _is_branch_token(tok):
            names.add(_parse_branch_token(tok)[0])
        elif tok.startswith(_WORKTREE_TOKEN_PREFIX):
            n = tok[len(_WORKTREE_TOKEN_PREFIX):].split("/", 1)[0].strip()
            if n:
                names.add(n)
    return names


def _detect_target_repos(text, valid_repos):
    """Detect repo dirs unambiguously named in free-text task description.

    Returns the set of `valid_repos` names the text refers to. Only names that
    are ACTUAL repo dirs (in `valid_repos`) count -- so a bare word that merely
    looks like a repo but names no real dir is ignored (keeps the heuristic
    from false-positiving on generic prose). Two detection modes:

      1. Path/org-prefixed mentions (`<org>/<repo>`, `~/repos/<repo>`,
         `repo:<repo>`) -- strong signal, matched anywhere in the text.
      2. Bare whole-word occurrence of a known repo dir name -- but ONLY for
         "distinctive" names (contain a '-' or '_', or are >= 8 chars). A
         short generic name like `config` or `p4` is too collision-prone with
         ordinary prose to treat a bare mention as a target.

    Both modes run per CLAUSE, and a clause carrying a prohibition cue ("do not
    reference <repo> paths") contributes no targets: a repo named only in order
    to be ruled OUT is not what the task operates on.

    `valid_repos` is the list from `_list_valid_repos()` (None when the repos
    dir is absent -> caller treats that as "can't detect", no warning).
    """
    if not text or not valid_repos:
        return set()
    valid_set = set(valid_repos)
    found = set()

    segments, carry = _segment_prose(text)
    forbids = [bool(_PROHIBITION_CUE_RE.search(seg)) for seg in segments]

    for i, segment in enumerate(segments):
        if forbids[i] or (carry[i] and i > 0 and forbids[i - 1]):
            continue

        # Mode 1: path/org-prefixed + explicit repo: mentions. Strip trailing
        # sentence punctuation (repo names may contain interior dots -- e.g.
        # claude-watch.bak.v13 -- but never a trailing period).
        for rx in _REPO_PATH_MENTION_RES:
            for m in rx.finditer(segment):
                name = m.group(1).rstrip(".,;:!?)]}'\"")
                if name in valid_set:
                    found.add(name)

        # Mode 2: bare whole-word mentions of distinctive repo dir names.
        for name in valid_set:
            if len(name) < 8 and "-" not in name and "_" not in name:
                # Too short/generic to trust a bare mention.
                continue
            if re.search(
                rf"(?<![A-Za-z0-9._-]){re.escape(name)}(?![A-Za-z0-9._-])", segment
            ):
                found.add(name)

    return found


def _longest_repo_name(names):
    """Pick the most-specific repo among a set (longest name wins).

    When a monorepo-style name is a PREFIX of a more-specific sibling that is
    ALSO present in the text (e.g. both `platform` and `platform-html-to-pdf`
    matched), the longer/more-specific name is the intended target. Returns
    None unless collapsing yields exactly one target.
    """
    names = set(names)
    if not names:
        return None
    if len(names) == 1:
        return next(iter(names))
    # Collapse names that are a prefix (segment-wise) of another present name.
    # `platform` is subsumed by `platform-html-to-pdf`; keep only maximal ones.
    maximal = set(names)
    for a in names:
        for b in names:
            if a != b and b.startswith(a + "-"):
                maximal.discard(a)
                break
    if len(maximal) == 1:
        return next(iter(maximal))
    return None


def _scope_target_mismatch_warning(scope, description, summary):
    """Return a warning string if the text names one repo the scope misses.

    Heuristic + non-brittle (botchat #2346): warns ONLY when
      * the repos dir is available (else we can't tell real dirs from prose),
      * NO repo the scope claims is mentioned anywhere in the task text -- any
        mention is corroboration that the scope is right and the extractor is
        wrong (see below),
      * the description/summary names exactly ONE unambiguous target repo dir,
        counting only clauses that are not prohibitions,
      * `*` is NOT in scope (a universal claim covers everything), and
      * no `repo:<target>` / `path:<target>/...` token is in scope.

    The corroboration veto is narrower here than in the spawn-time gate: a
    DISTINCTIVE scoped-repo mention already surfaces as a second target and
    collapses to "ambiguous -> silent" on its own. What it adds is the SHORT,
    generic scoped-repo name (`config`) that bare-mention detection distrusts:
    such a name is not trustworthy enough to be a target, but it is plenty
    good enough to be evidence against warning.

    Description and summary are scanned SEPARATELY rather than concatenated, so
    a prohibition ending one of them cannot swallow the start of the other.

    Returns None (no warning) on ANY ambiguity -- 0 targets, >1 irreducible
    targets, missing repos dir. Never raises; purely advisory.
    """
    try:
        if any(t == "*" for t in (scope or [])):
            return None
        valid = _list_valid_repos()
        if not valid:
            return None
        claimed = _repo_scope_names(scope)
        parts = [p for p in (description, summary) if p]
        # Corroboration veto. A warning that fires on correct input teaches
        # operators to ignore it, which costs more than the occasional miss --
        # spawn time still enforces. If the text mentions the repo the scope
        # claims, in a path, a URL, or even inside a prohibition, then the
        # scope is at worst ambiguous, never clearly wrong.
        if any(_text_names_repo(p, c) for p in parts for c in claimed):
            return None
        targets = set()
        for part in parts:
            targets |= _detect_target_repos(part, valid)
        target = _longest_repo_name(targets)
        if not target:
            return None
        # Covered (no warning) when a claimed repo is EXACTLY the target or
        # MORE specific than it (C == T, or C is a `T-...` sub-repo -- e.g.
        # scope repo:platform-typesense covers a bare "platform" mention).
        # A claimed repo that is LESS specific than the target (e.g. scope
        # repo:platform vs target platform-html-to-pdf) is exactly the
        # over-broad case we DO warn about, so it is not coverage.
        if any(c == target or c.startswith(target + "-") for c in claimed):
            return None
        claimed_desc = ", ".join(sorted(f"repo:{c}" for c in claimed)) or "(no repo: scope)"
        return (
            f"scope/target mismatch: the task text names repo {target!r} "
            f"but --scope claims {claimed_desc}. If this task operates on "
            f"{target!r}, use `--scope repo:{target}` so it serializes with "
            f"other {target!r} work (and doesn't over-serialize/race a "
            f"different repo). If the scope is intentional, ignore this warning "
            f"or pass an explicit `repo:{target}` alongside."
        )
    except Exception:
        # Purely advisory -- never let a heuristic bug break `queue add`.
        return None


def _is_path_token(tok):
    return isinstance(tok, str) and tok.startswith(_PATH_TOKEN_PREFIX)


def _path_token_segments(tok):
    """Return the segment list of a normalized `path:<repo>/<a>/<b>` token.

    First element is the repo; remainder is the within-repo path. Caller is
    expected to pass an already-normalized token (so segments are non-empty
    and >= 2 long).
    """
    body = tok[len(_PATH_TOKEN_PREFIX):]
    return body.split("/")


def _path_token_repo(tok):
    """Return the repo name embedded in a `path:` token."""
    return _path_token_segments(tok)[0]


def _tokens_overlap(a, b):
    """Return True if two normalized scope tokens overlap.

    - '*' overlaps everything (including task: tokens).
    - Two file: tokens overlap if one is a prefix of the other.
    - Two `path:` tokens overlap iff they share the same repo AND one
      within-repo path is a (segment-wise) prefix of the other. Siblings
      (`path:X/a` vs `path:X/b`) are disjoint.
    - `repo:X` overlaps every `path:X/...` -- the broad whole-repo claim
      still wins over any narrower sub-claim. Cross-repo is never an
      overlap (`repo:X` vs `path:Y/...` is disjoint).
    - `task:<id>` tokens overlap only with the same exact `task:<id>` token
      (and '*'). They never overlap regular scope tokens. Lock machinery
      uses this so `queue lock task:q-XXXX` parks any pending item that
      lists `task:q-XXXX` in its scope.
    - `branch:R@B` overlaps only the identical token, `repo:R`, and
      `path:R/...`; other branches/repos are disjoint.
    - Typed/other tokens overlap only if equal.

    NOTE: `task:` tokens are EXEMPT from group-merge and running-scope
    conflict checks. Those callers (`_group_ids_overlapping`,
    `_running_scope_conflicts`, `_group_scope`) filter task tokens out
    BEFORE calling this helper -- see `_serializing_scope`. Item readiness
    (the actual "wait for q-A" gate) is computed in `_item_is_ready` by
    consulting the queue, not by overlap.
    """
    if a == "*" or b == "*":
        return True
    a_is_file = a.startswith("file:")
    b_is_file = b.startswith("file:")
    if a_is_file and b_is_file:
        pa = a[len("file:"):]
        pb = b[len("file:"):]
        # Directory-style prefix: we treat file:/foo and file:/foo/ as the same.
        # Add trailing slash for correct prefix match so file:/foo doesn't
        # accidentally match file:/foobar.
        def with_sep(p):
            return p if p.endswith("/") else p + "/"
        if pa == pb:
            return True
        wa = with_sep(pa)
        wb = with_sep(pb)
        # Either is a directory-prefix of the other, OR one is an exact file
        # that lives under the other's directory.
        return wa.startswith(wb) or wb.startswith(wa)
    a_is_path = _is_path_token(a)
    b_is_path = _is_path_token(b)
    if a_is_path and b_is_path:
        # Same repo + segment-wise prefix => overlap. Siblings disjoint.
        sa = _path_token_segments(a)
        sb = _path_token_segments(b)
        if sa[0] != sb[0]:
            return False
        # Compare the within-repo segments (everything after the repo name).
        ra = sa[1:]
        rb = sb[1:]
        # One must be a (possibly equal) segment-wise prefix of the other.
        # Since both are normalized non-empty and the repo matched, this is
        # the standard prefix check.
        if len(ra) <= len(rb):
            return rb[: len(ra)] == ra
        return ra[: len(rb)] == rb
    # `branch:R@B`: same token overlaps itself; `repo:R` and `path:R/..`
    # overlap every branch of R; everything else (other branch, other repo,
    # other namespace) is disjoint. A malformed branch token falls through to
    # exact-match below.
    pa_b = _parse_branch_token(a)
    pb_b = _parse_branch_token(b)
    if pa_b or pb_b:
        if pa_b and pb_b:
            return pa_b == pb_b
        br, other = (pa_b, b) if pa_b else (pb_b, a)
        if other.startswith("repo:"):
            return other[len("repo:"):] == br[0]
        if _is_path_token(other):
            return _path_token_repo(other) == br[0]
        return False
    # `repo:X` overlaps any `path:X/...`: the broad whole-repo claim wins.
    a_is_repo = a.startswith("repo:")
    b_is_repo = b.startswith("repo:")
    if a_is_repo and b_is_path:
        return a[len("repo:"):] == _path_token_repo(b)
    if b_is_repo and a_is_path:
        return b[len("repo:"):] == _path_token_repo(a)
    # Mixed types or two non-file/non-path tokens: exact match only.
    return a == b


def _serializing_scope(scope):
    """Return scope tokens that participate in serialization / group-merge.

    Filters out `task:<id>` tokens, which are inert dep markers (their
    semantics live in `_item_is_ready` and locks, not in scope conflicts).
    Used by `_group_ids_overlapping`, `_running_scope_conflicts`, and
    `_group_scope` so a `--depends-on` cross-group dep does NOT fold the
    dependent into the depended-on item's group.
    """
    return [t for t in (scope or []) if not _is_task_token(t)]


def _scope_sets_overlap(set_a, set_b):
    """True if any token from set_a overlaps any token from set_b."""
    for ta in set_a:
        for tb in set_b:
            if _tokens_overlap(ta, tb):
                return True
    return False


def _union_scopes(*sets):
    """Union of token sets, with simple dedupe."""
    merged = []
    seen = set()
    for s in sets:
        for t in s:
            if t not in seen:
                seen.add(t)
                merged.append(t)
    return merged


def _active_items(items):
    # NOTE: "active" here means "participates in scope serialization", NOT
    # "non-terminal for display". Only `_group_ids_overlapping` (group
    # formation) calls this, so it uses SERIALIZING_STATUSES -- a blocked
    # item must not bridge scopes into an existing group. (Display surfaces
    # that want blocked included filter on ACTIVE_STATUSES directly.)
    return [it for it in items if it.get("status") in SERIALIZING_STATUSES]


def _group_members(items, group_id):
    return [it for it in items if it.get("group_id") == group_id]


def _group_scope(items, group_id):
    members = _group_members(items, group_id)
    # task: tokens are inert for serialization purposes -- they get exposed
    # via item-level scope but are stripped from the aggregated group scope.
    return _serializing_scope(
        _union_scopes(*(m.get("scope", []) for m in members))
    )


def _group_ids_overlapping(items, new_scope):
    """Return list of group_ids whose aggregated scope overlaps new_scope.

    Only considers groups with at least one pending/running member.
    `task:<id>` tokens are inert here (they're cross-group dep markers,
    not serialization keys).
    """
    new_serializing = _serializing_scope(new_scope)
    if not new_serializing:
        # Item carries only inert (e.g. task:) tokens -- it never merges
        # into an existing group on serialization grounds.
        return []
    active = _active_items(items)
    by_group = {}
    for it in active:
        by_group.setdefault(it["group_id"], []).append(it)
    overlapping = []
    for gid, members in by_group.items():
        gscope = _serializing_scope(
            _union_scopes(*(m.get("scope", []) for m in members))
        )
        if _scope_sets_overlap(gscope, new_serializing):
            overlapping.append(gid)
    return overlapping


def _running_scope_conflicts(items, candidate_scope, *, exclude_id=None,
                             exclude_group=None):
    """Return list of running OR wedged items whose scope overlaps candidate_scope.

    Used for spawn-gating: if ANY running/wedged item overlaps the
    candidate's scope (even across groups -- which should be rare given
    the merge semantics but can happen for untracked/unregistered
    in-flight work), spawning is a conflict.

    Wedged items still own their scope -- the agent is stuck but hasn't
    released the slot. Letting a peer claim the same scope while the
    wedge is unresolved would defeat the queue's serialization guarantee.

    `exclude_id` skips a specific item (e.g. the candidate itself once
    it's been marked running). `exclude_group` skips an entire group (used
    when the caller already knows group-level invariant holds).
    """
    # task: tokens are inert for running-conflict purposes (they're
    # cross-group dep hints, not serialization keys). Strip them from
    # both sides before overlap check so two items both carrying
    # `task:q-A` don't falsely report a conflict.
    candidate_serializing = _serializing_scope(candidate_scope)
    out = []
    for it in items:
        if it.get("status") not in RUNNING_STATUSES:
            continue
        if exclude_id and it.get("id") == exclude_id:
            continue
        if exclude_group and it.get("group_id") == exclude_group:
            continue
        if _scope_sets_overlap(
            _serializing_scope(it.get("scope", [])), candidate_serializing
        ):
            out.append(it)
    return out


def _sort_key(item):
    # Spawn/readiness ordering within a group is PRIORITY-FIRST: 1 = highest
    # priority, so a LOWER priority number sorts earlier (becomes the group
    # head and goes ready first). created_at (insertion order) is only the
    # FIFO tiebreak among equal priorities. This is what lets a
    # higher-priority (numerically lower) item added LATER overtake an
    # earlier lower-priority (numerically higher) same-scope peer without
    # abandon+re-add (see `queue reprioritize` / `queue promote`).
    return (int(item.get("priority", 5)), item.get("created_at", ""))


def _group_head(items, group_id):
    """Return the current head (running/wedged if any, else next pending).

    Wedged items count as "in flight" for head-of-group purposes so a
    peer pending item in the same group cannot be promoted while the
    wedge is unresolved.

    `blocked` items are EXCLUDED from head candidacy entirely: per design
    `queue block` releases the scope lock, so a blocked item must never be
    the group head (which would pin the scope and starve a pending peer).
    This mirrors the proven-correct web UI `_compute_ready_now`, which
    computes the head from ("pending","running") membership only. Concretely:
    an in-flight (running/wedged) member is the head if present; otherwise
    the oldest *pending* member is the head -- a lone blocked member yields
    no head, freeing its pending peers to become ready.
    """
    members = [it for it in _group_members(items, group_id) if it.get("status") in SERIALIZING_STATUSES]
    if not members:
        return None
    running = [it for it in members if it.get("status") in RUNNING_STATUSES]
    if running:
        return sorted(running, key=_sort_key)[0]
    # FIFO fallback: head is the oldest *pending* member. Exclude blocked
    # (and any non-pending residue) so a blocked item never re-selects as
    # head via the fallback and pins the scope against its pending peers.
    pending = [it for it in members if it.get("status") == "pending"]
    if not pending:
        return None
    return sorted(pending, key=_sort_key)[0]


def _locked_tokens_blocking_item(item, locked_scopes):
    """Return the list of locked-scope tokens that overlap this item's scope.

    Empty list if `locked_scopes` is empty/None or no token overlaps.
    A "lock" is just a string token in the locked-scopes set; an item is
    blocked when ANY of its scope tokens overlaps ANY locked token (using
    the same overlap semantics as scope-conflict detection).
    """
    if not locked_scopes:
        return []
    item_scope = item.get("scope") or []
    blockers = []
    for tok in locked_scopes.keys():
        for it_tok in item_scope:
            if _tokens_overlap(it_tok, tok):
                blockers.append(tok)
                break
    return blockers


def _item_is_ready(items, item, locked_scopes=None):
    if item.get("status") != "pending":
        return False
    # Manual lock (added 2026-05-08): operator-declared "park this scope
    # until I say so" gate. Any pending item whose scope overlaps a locked
    # token is held in pending+blocked-by-lock state and is NOT ready.
    # Stored in queue.json under "locked_scopes" so it survives /clear.
    if _locked_tokens_blocking_item(item, locked_scopes):
        return False
    head = _group_head(items, item["group_id"])
    if head is None:
        return False
    if head["id"] != item["id"]:
        return False
    # Head must not be running OR wedged (anything in flight blocks).
    members = _group_members(items, item["group_id"])
    if any(m.get("status") in RUNNING_STATUSES for m in members):
        return False
    # Explicit interjob deps (added 2026-05-02; unified with scope tokens
    # 2026-05-08): every dep id must resolve to an item with status=done.
    # Targets that are missing, abandoned, or part of a dependency cycle
    # are treated as permanent blockers (the item stays not-ready until a
    # human edits the deps). Lazy read-time compute path -- no
    # transitive-closure cache.
    #
    # As of 2026-05-08, deps live BOTH on `depends_on` (legacy field, still
    # honored for back-compat in case any caller stamped one directly) AND
    # as `task:<id>` scope tokens (the new canonical surface, materialized
    # by `--depends-on` / `queue depend` and the read-time migration in
    # `_queue_open_locked`). They union here -- either source blocks.
    deps = list(_iter_dep_ids(item))
    if deps:
        if _has_dep_cycle(items, item["id"]):
            return False
        items_by_id = {it.get("id"): it for it in items if it.get("id")}
        for dep_id in deps:
            dep = items_by_id.get(dep_id)
            if dep is None:
                # Dangling dep — treat as a permanent blocker. Operator must
                # remove it explicitly via `queue depend ... --remove`.
                return False
            if dep.get("status") != "done":
                return False
    return True


def _iter_dep_ids(item):
    """Yield the queue ids this item depends on, deduplicated.

    Combines two sources:
      * `task:<id>` scope tokens (canonical 2026-05-08+).
      * Legacy `depends_on` list (older queue.json files; the read-time
        migration in `_queue_open_locked` translates these into task:
        scope tokens, so this branch is mostly defensive).

    Order is stable: `task:` tokens in scope order first, then any legacy
    `depends_on` entries that aren't already covered by a task: token.
    """
    seen: set[str] = set()
    for tok in (item.get("scope") or []):
        target = _task_token_target(tok)
        if target and target not in seen:
            seen.add(target)
            yield target
    for d in (item.get("depends_on") or []):
        if isinstance(d, str) and d and d not in seen:
            seen.add(d)
            yield d


def _has_dep_cycle(items, root_id):
    """Detect a dependency cycle reachable from root_id.

    Lazy DFS, computed at read time only when an item has any deps. We do
    NOT block writes on cycle detection (per the architecture brief —
    "Don't block writes on cycle check") to keep `queue depend` cheap;
    instead, ready_now flips False the moment a cycle becomes reachable.

    Bounded by the active item count (the call site walks a single
    item's dep graph), so worst case O(N) per ready_now call where N is
    the queue size. For the typical ≤50-item queue this is trivially
    fast.
    """
    by_id = {it.get("id"): it for it in items if it.get("id")}
    visited = set()
    on_path = set()

    root_item = by_id.get(root_id, {})
    walk = [(root_id, iter(list(_iter_dep_ids(root_item))))]
    on_path.add(root_id)
    while walk:
        _node, it_children = walk[-1]
        try:
            child = next(it_children)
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
            # Dangling — not a cycle (just a dead edge). The caller's
            # ready check will treat it as a permanent blocker.
            visited.add(child)
            continue
        on_path.add(child)
        walk.append((child, iter(list(_iter_dep_ids(child_item)))))
    return False


def _reaches(items, src_id, dst_id):
    """Return True if src_id transitively depends on dst_id.

    Plain forward-reachability DFS over the dep graph (the same edges
    ``_iter_dep_ids`` exposes). Used by ``cmd_queue_depend`` to name the
    offending dep when a cycle-creating edit is refused: an added edge
    ``item -> d`` closes a loop iff ``d`` already reaches ``item``.
    O(N) over the queue, same budget as ``_has_dep_cycle``.
    """
    if src_id == dst_id:
        return True
    by_id = {it.get("id"): it for it in items if it.get("id")}
    seen = set()
    stack = [src_id]
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        node_item = by_id.get(node)
        if node_item is None:
            continue
        for child in _iter_dep_ids(node_item):
            if child == dst_id:
                return True
            if child not in seen:
                stack.append(child)
    return False


def _gc_groups(items):
    """Remove any reference to groups that have no pending/running members.

    (Groups are derived from group_id on items, so nothing to remove except
    logging completed done/abandoned members as they age out. Items with
    status done/abandoned older than the prune threshold can be kicked by
    `queue prune`.)
    """
    return items


def _recompute_groups(items):
    """Re-derive group_id assignments from actual serializing connectivity.

    Groups are the serialization unit: a group must reflect a connected
    component of items whose scopes overlap AND that actually serialize
    (`SERIALIZING_STATUSES` = pending/running/wedged). A `blocked` (or
    terminal) item must NOT bridge two otherwise-independent scope
    components into one group -- that is exactly the bug where a multi-scope
    blocked item parked on an external blocker (e.g. a Drive push lock)
    bridged a running agent in scope A and a pending task in scope B, so the
    scope-B task could not spawn even though nothing was using its clone.

    Algorithm:
      1. Connectors = items in SERIALIZING_STATUSES. Union-find over them,
         joining two connectors whose serializing scopes overlap. Each
         resulting component becomes one group; its group_id is reused from
         the component's members (most common existing id) for stability,
         else a fresh id.
      2. Non-connectors (blocked / done / abandoned) do NOT bridge. Each
         attaches to a connector component ONLY IF its serializing scope
         overlaps EXACTLY ONE component (it then shares that group_id, which
         is harmless -- it owns no slot and is not the head). If it overlaps
         zero or MORE THAN ONE component, it is left in / given its OWN
         standalone group so it can never act as a bridge.

    Idempotent: running it on an already-correct layout is a no-op (modulo
    group_id label stability, which is preserved by the reuse heuristic).
    Mutates `items` in place (sets each item's "group_id").
    """
    if not items:
        return

    connectors = [it for it in items if it.get("status") in SERIALIZING_STATUSES]

    # --- 1. Union-find over connectors by serializing-scope overlap. ---
    parent = {it["id"]: it["id"] for it in connectors}

    def find(x):
        root = x
        while parent[root] != root:
            root = parent[root]
        # path-compress
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    conn_serializing = {
        it["id"]: _serializing_scope(it.get("scope", [])) for it in connectors
    }
    for i in range(len(connectors)):
        si = conn_serializing[connectors[i]["id"]]
        if not si:
            continue
        for j in range(i + 1, len(connectors)):
            sj = conn_serializing[connectors[j]["id"]]
            if sj and _scope_sets_overlap(si, sj):
                union(connectors[i]["id"], connectors[j]["id"])

    # Component root -> list of connector items.
    comp_members = {}
    for it in connectors:
        comp_members.setdefault(find(it["id"]), []).append(it)

    # Assign a stable group_id per component: reuse the most common existing
    # group_id among the component's members (deterministic tiebreak on the
    # id string), else mint a fresh one.
    comp_gid = {}
    used_gids = set()
    for root, members in comp_members.items():
        counts = {}
        for m in members:
            g = m.get("group_id")
            if g:
                counts[g] = counts.get(g, 0) + 1
        if counts:
            # most frequent, tiebreak by smallest gid string for determinism
            gid = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]
            # avoid collision if another component already claimed this gid
            if gid in used_gids:
                gid = _new_group_id()
        else:
            gid = _new_group_id()
        comp_gid[root] = gid
        used_gids.add(gid)
        for m in members:
            m["group_id"] = gid

    # Component root -> aggregated serializing scope (for non-connector match).
    comp_scope = {}
    for root, members in comp_members.items():
        comp_scope[root] = _serializing_scope(
            _union_scopes(*(m.get("scope", []) for m in members))
        )

    # --- 2. Attach non-connectors without ever bridging components. ---
    for it in items:
        if it.get("status") in SERIALIZING_STATUSES:
            continue
        s = _serializing_scope(it.get("scope", []))
        overlapping_roots = []
        if s:
            for root, gscope in comp_scope.items():
                if gscope and _scope_sets_overlap(s, gscope):
                    overlapping_roots.append(root)
        if len(overlapping_roots) == 1:
            # Safe to co-locate: shares the single overlapping component's
            # group_id. It owns no slot and is never the head, so this only
            # affects display grouping -- it cannot bridge anything.
            it["group_id"] = comp_gid[overlapping_roots[0]]
        else:
            # Zero overlap, or overlaps MULTIPLE components (would bridge):
            # keep a standalone group so this item connects nothing.
            cur = it.get("group_id")
            if (not cur) or (cur in used_gids):
                cur = _new_group_id()
            it["group_id"] = cur
            used_gids.add(cur)


def _recompute_group_heads(items):
    """Ensure invariant: at most one running per group, head flag is accurate.

    First re-derives group membership from actual serializing connectivity
    (`_recompute_groups`) so a blocked/terminal item that previously bridged
    two scope components is split back out before heads are assigned. Then
    assigns the head flag per group.
    """
    _recompute_groups(items)
    by_group = {}
    for it in items:
        by_group.setdefault(it.get("group_id"), []).append(it)
    for gid, members in by_group.items():
        # Pass only this group's members: _group_head filters by group_id
        # anyway, and handing it the full list made this O(groups x items).
        head = _group_head(members, gid)
        for m in members:
            m["group_head"] = (head is not None and m["id"] == head["id"])


# --- queue subcommands ---------------------------------------------------


def _fmt_ts():
    return datetime.now(timezone.utc).isoformat()


def _pingme_notify(title, message, priority="normal", silent=False):
    """Fire a queue Pushover notification via the ``queue-notify`` CLI.

    Called from queue lifecycle hooks (register / done / abandon / etc.).
    Queue notifications go through a DEDICATED Pushover application token
    (distinct from ``pingme``'s general-purpose token) and deliver quietly
    (``sound=vibrate``). ``queue-notify`` reuses pingme's Pushover *user*
    key, so notifications still land on the same recipient. See
    ``tools/session-task/queue-notify`` for the credential lookup; the
    dedicated token lives in local config (``~/.config/queue-notify/env``),
    never in this (public) repo.

    Failures MUST NOT block the underlying queue state transition, so every
    error path here is swallowed to stderr and returns None.

    Suppression:
        * ``silent=True`` (from ``--silent`` on the CLI) skips the call.
        * ``PINGME_SESSION_TASK=0`` env var skips all session-task queue
          notifications (useful for batch scripts / noisy flows).
        * ``queue-notify`` not on PATH -> silent no-op (not an error).
        * ``queue-notify`` itself applies a TRANSITION PUSH POLICY and
          drops non-push-worthy transitions (by default ``started`` and
          ``done``, which are bookkeeping and burned ~31% of the Pushover
          account's monthly message allowance in Aug 2026). This function
          still invokes it for EVERY transition -- the per-event
          invocation contract is unchanged -- and the matching
          ``_claude_event_notify`` emit is likewise unchanged, so only the
          phone push is dropped. Re-enable via
          ``QUEUE_NOTIFY_PUSH_TRANSITIONS`` (see ``queue-notify``).

    The function name is retained (rather than renamed to ``_queue_notify``)
    to avoid churning the ~dozen lifecycle call sites; the keyword/signature
    is identical to the prior pingme-based version.
    """
    if silent:
        return None
    if os.environ.get("PINGME_SESSION_TASK") == "0":
        return None
    notifier = shutil.which("queue-notify")
    if not notifier:
        return None
    if priority not in ("low", "normal", "high", "emergency"):
        priority = "normal"
    cmd = [notifier, "-p", priority, message, title]
    try:
        subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001 -- never block the queue op
        print(f"[queue-notify] notification failed "
              f"({exc.__class__.__name__}): {exc}",
              file=sys.stderr)
        return None
    return cmd


def _claude_event_notify(tag, message, data, priority="low", silent=False):
    """Emit a claude-event for a queue lifecycle transition.

    Wraps the ``claude-event`` CLI. Events land in ``~/claude-events/`` and
    are picked up by ``claude-event-watch``, letting the main loop react to
    queue transitions (e.g. spawn the next-in-group item when a blocker
    clears).

    MUST NEVER block or fail the underlying queue op. All errors are caught
    and logged to stderr as a warning. A broken ``claude-event`` is a
    warning, not a crash.

    Suppression mirrors pingme:
        * ``silent=True`` (from ``--silent`` on the CLI) skips the call.
        * ``CLAUDE_EVENT_SESSION_TASK=0`` env var skips all emits
          (useful for batch scripts / test harnesses).
        * ``claude-event`` not on PATH -> silent no-op (not an error).
    """
    if silent:
        return None
    if os.environ.get("CLAUDE_EVENT_SESSION_TASK") == "0":
        return None
    emitter = shutil.which("claude-event")
    if not emitter:
        return None
    if priority not in ("low", "normal", "high", "urgent"):
        priority = "low"
    cmd = [
        emitter,
        message,
        "--source", "queue",
        "--tag", tag,
        "--priority", priority,
    ]
    # Flatten data dict into repeated --data KEY=VAL args. Nested structures
    # (scope list) get JSON-serialised so the consumer can round-trip them.
    for k, v in (data or {}).items():
        if isinstance(v, (list, dict)):
            v = json.dumps(v, separators=(",", ":"))
        cmd.extend(["--data", f"{k}={v}"])
    try:
        subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001 -- never block the queue op
        print(
            f"[claude-event] emit failed ({exc.__class__.__name__}): {exc}",
            file=sys.stderr,
        )
        return None
    return cmd


FORCE_START_GRACE_SECS_DEFAULT = 60


def _force_start_grace_secs():
    """Dispatch grace window (seconds) baked into the force-start obligation.

    Default ``FORCE_START_GRACE_SECS_DEFAULT`` (60s). Override via the env
    var ``OBLIGATIONS_FORCE_START_GRACE_SECS``; ``0`` disables the grace
    (the gate denies the main loop immediately -- what tests asserting the
    pre-dispatch DENY want). Garbage / negative values fall back to the
    default rather than silently disabling the window.
    """
    raw = os.environ.get("OBLIGATIONS_FORCE_START_GRACE_SECS", "").strip()
    if not raw:
        return FORCE_START_GRACE_SECS_DEFAULT
    try:
        val = int(raw)
    except ValueError:
        return FORCE_START_GRACE_SECS_DEFAULT
    return val if val >= 0 else FORCE_START_GRACE_SECS_DEFAULT


def _obligations_register_force_start(queue_id, summary, reason, ttl_secs=900,
                                       bundle_path=None, autostopped_count=0,
                                       co_run=False):
    """Register a `force_started_unspawned` obligation on the queue id.

    Wired by `cmd_queue_force_start` after a successful pending->running
    promotion. The obligation gates `*` (every tool) FOR THE MAIN LOOP
    until it actually spawns an Agent for the queue item -- the predicate
    clears the moment claude-watch's active-agents JSON shows a live
    record for the qid (or a fresh pending-spawn record is written by the
    pre-agent-queue-gate-hook). The Agent tool itself is in
    `UNIVERSAL_RECOVERY_EXEMPT_PATTERNS` so the spawning Agent call is
    never blocked by the gate it satisfies.

    Scoping + grace (2026-08-20 regression fix):
      * The predicate is registered WRAPPED as
        ``all_of [is_main_loop, force_started_unspawned]`` so it gates
        ONLY the main loop. The obligations gate evaluates every row on
        every PreToolUse -- including tool calls issued by subagents
        that are already running -- and a bare ``force_started_unspawned``
        row denied three concurrently-running subagents in the seconds
        between the main loop's ``force-start`` and its ``Agent`` call
        (they fell back to audited bypasses). A subagent can neither
        cause nor cure an unspawned force-start, so it must never be
        gated by one.
      * The leaf carries ``grace_secs`` (default 60, env
        ``OBLIGATIONS_FORCE_START_GRACE_SECS``; ``0`` disables): the main
        loop is NOT denied inside that window after the force-start, so
        `force-start` -> `queue register` -> `Agent` never trips over its
        own gate. After the grace the main loop IS denied until an agent
        is observed, so a force-started item can never sit `running`
        with no agent.

    MUST NEVER block or fail the underlying queue op. All errors are
    caught and logged to stderr as a warning. Suppression mirrors
    pingme / claude-event:
      * `OBLIGATIONS_FORCE_START=0` env var skips the call entirely
        (test harnesses, scripted batch runs).
      * `obligations` not on PATH -> silent no-op (not an error).

    The TTL defaults to 15 min (900s). If the main loop genuinely can't
    dispatch within that window the obligation auto-expires rather than
    deadlocking forever; this matches Andrew's "short" guidance in the
    spec. Bump or pass a larger value if that proves too tight in
    practice.

    ``bundle_path`` (when present) is woven into the deny banner so the
    main loop sees the recovery context location at gate-fire time. The
    spawned Agent is expected to read that file as its FIRST action so
    it can triage the autostopped peers' uncommitted work.
    """
    if os.environ.get("OBLIGATIONS_FORCE_START") == "0":
        return None
    cli = shutil.which("obligations")
    if not cli:
        return None
    bundle_hint = ""
    if bundle_path:
        if co_run:
            bundle_hint = (
                f" CO-RUN force-start: no peers autostopped (co-running "
                f"alongside any same-scope running peers). Recovery bundle "
                f"at {bundle_path}."
            )
        elif autostopped_count:
            bundle_hint = (
                f" Autostopped {autostopped_count} running peer(s); "
                f"the recovery bundle at {bundle_path} contains their "
                f"prompts, transcript paths, and uncommitted git state — "
                f"the spawning Agent must read it and triage."
            )
        else:
            bundle_hint = (
                f" Recovery bundle at {bundle_path} (no peers autostopped)."
            )
    deny_msg = (
        f"FORCE-START: q={queue_id} ({summary}) was force-started but no "
        f"Agent has been spawned for it yet. Dispatch the agent before "
        f"running any other tool. Reason: {reason}.{bundle_hint}"
    )
    leaf_params = {"queue_id": queue_id}
    grace_secs = _force_start_grace_secs()
    if grace_secs > 0:
        leaf_params["grace_secs"] = grace_secs
    # Main-loop-only scope guard: `is_main_loop` as the FIRST all_of child
    # short-circuits the whole row to "inactive" for subagent callers.
    params = json.dumps({
        "predicates": [
            {"kind": "is_main_loop", "params": {}},
            {"kind": "force_started_unspawned", "params": leaf_params},
        ],
    })
    cmd = [
        cli,
        "add",
        "--tool-pattern", "*",
        "--predicate", "all_of",
        "--params", params,
        "--ttl", str(int(ttl_secs)),
        "--deny-msg", deny_msg,
        "--enforcement", "gate",
        "--created-by", f"force-start:{queue_id}",
    ]
    try:
        subprocess.run(
            cmd,
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:  # noqa: BLE001 -- never block the queue op
        print(
            f"[obligations] force-start register failed "
            f"({exc.__class__.__name__}): {exc}",
            file=sys.stderr,
        )
        return None
    return cmd


def _item_summary(item):
    """Read the one-line summary of a queue item, defaulting to placeholder.

    Legacy items (written before 2026-04-19) have no ``summary`` field; they
    surface as ``DEFAULT_SUMMARY`` until edited via ``queue set-summary``.
    """
    s = (item.get("summary") or "").strip()
    return s if s else DEFAULT_SUMMARY


def _elapsed_minutes(started_at_iso):
    """Return integer minutes elapsed since an ISO-8601 timestamp, or None."""
    sec = _elapsed_seconds(started_at_iso)
    if sec is None:
        return None
    return sec // 60


def _elapsed_seconds(started_at_iso):
    """Return integer seconds elapsed since an ISO-8601 timestamp, or None.

    Used by the claude-event emitter so the consumer can render minute-level
    precision for short tasks (<60s) that would otherwise log as "0m".
    """
    if not started_at_iso:
        return None
    try:
        started = datetime.fromisoformat(started_at_iso)
    except (TypeError, ValueError):
        return None
    now = datetime.now(timezone.utc)
    if started.tzinfo is None:
        # Treat naive as UTC rather than crashing -- queue writes utc iso.
        started = started.replace(tzinfo=timezone.utc)
    delta = now - started
    return max(0, int(delta.total_seconds()))


def _load_active_agents_state():
    """Load the active-agents JSON via state-file with binary-fallback.

    Returns a parsed dict ({"agents": [...]}) or None when both paths
    fail. Two layers:

      1. ``CLAUDE_AGENTS_STATE`` — atomic file maintained by a cron that
         runs ``claude-watch active-agents --json --write-state``. Read
         first because it's cheap (one open + json.load) and always
         current within ~60s on canonical homelab deploys.

      2. Binary fallback (``CLAUDE_AGENTS_STATE_FALLBACK_BIN``) — when
         the state file is missing / unreadable / empty AND the
         ``claude-watch`` binary is on PATH, shell out to
         ``claude-watch active-agents --json`` and parse the result.
         This is the bootstrap / container-deploy path where no cron
         exists. Idempotent: walks the JSONL trees in
         ``~/.claude/projects/<host>/<session>/subagents/`` and prints
         the same JSON shape the cron would publish.

    The fallback is opt-out: set ``CLAUDE_AGENTS_STATE_FALLBACK_BIN=""``
    (or ``"0"``) to disable, which matches the pre-fallback behavior
    (skip archive when the state file is missing).

    Failures inside the fallback are non-fatal — a missing binary,
    non-zero exit, or invalid JSON yields None so callers degrade to
    the historical "no agent record" stderr warning and skip the
    archive.
    """
    state = None
    try:
        with open(CLAUDE_AGENTS_STATE, "r") as f:
            state = json.load(f)
    except (OSError, json.JSONDecodeError):
        state = None
    if isinstance(state, dict) and state.get("agents"):
        return state

    # State file missing / empty / unreadable — try the binary fallback.
    fallback_bin = CLAUDE_AGENTS_STATE_FALLBACK_BIN
    if not fallback_bin or fallback_bin in ("0", "false", "False"):
        return state if isinstance(state, dict) else None

    # Resolve once. shutil.which() avoids a misleading FileNotFoundError
    # traceback for the common "no claude-watch on PATH" case.
    resolved = shutil.which(fallback_bin)
    if resolved is None:
        return state if isinstance(state, dict) else None

    try:
        # 10s cap — the FS walk is typically <500ms even on busy hosts.
        # capture both streams so a verbose stderr from the binary
        # doesn't bleed into our own stderr (callers print their own
        # diagnostic).
        r = subprocess.run(
            [resolved, "active-agents", "--json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return state if isinstance(state, dict) else None
    if r.returncode != 0:
        return state if isinstance(state, dict) else None

    try:
        live = json.loads(r.stdout)
    except (ValueError, TypeError):
        return state if isinstance(state, dict) else None
    if not isinstance(live, dict):
        return state if isinstance(state, dict) else None
    return live


def _agent_id_for_queue(queue_id):
    """Look up the spawned agent_id for a queue item via claude-watch state.

    Returns the agent_id string, or None if no record is locatable for
    ``queue_id``. Uses ``_load_active_agents_state`` (state-file with
    binary fallback) so container deploys without the cron-written
    state file still get a current agent map by invoking
    ``claude-watch active-agents --json`` inline.

    Dedup rule when the same queue_id appears on multiple records
    mirrors ``claude_agents.agents_by_queue_id``: live > stale; among
    same liveness, smaller jsonl_age_seconds wins.
    """
    state = _load_active_agents_state()
    if not isinstance(state, dict):
        return None
    best = None
    for rec in state.get("agents", []) or []:
        if not isinstance(rec, dict):
            continue
        if rec.get("queue_id") != queue_id:
            continue
        if best is None:
            best = rec
            continue
        b_alive = bool(best.get("alive"))
        r_alive = bool(rec.get("alive"))
        if r_alive and not b_alive:
            best = rec
            continue
        if r_alive == b_alive:
            b_age = best.get("jsonl_age_seconds")
            r_age = rec.get("jsonl_age_seconds")
            if r_age is not None and (b_age is None or r_age < b_age):
                best = rec
    if best is None:
        return None
    aid = best.get("agent_id")
    return aid if isinstance(aid, str) and aid else None


def _live_agent_for_queue(queue_id):
    """Return the agent_id of a LIVE spawned agent bound to ``queue_id``, else None.

    Distinct from ``_agent_id_for_queue`` (which returns the best-ranked
    record even when the agent is dead/stale): here we report an agent id
    ONLY when the active-agents state marks it ``alive``. Used by
    ``queue update`` to decide whether editing an item's task spec would be
    futile — a LIVE agent is already executing against the old description,
    so rewriting it in place is meaningless. A pending item (no binding) or a
    registered-but-not-yet-spawned item (no live agent record) returns None
    and is a valid update target.

    Fails soft: a missing/unreadable state file yields None (treated as "no
    live agent"), matching the rest of the archive/resurrect machinery. The
    guard is therefore advisory when claude-watch state is unavailable; the
    honest signal (a live agent) is what triggers the refusal.
    """
    state = _load_active_agents_state()
    if not isinstance(state, dict):
        return None
    for rec in state.get("agents", []) or []:
        if not isinstance(rec, dict):
            continue
        if rec.get("queue_id") != queue_id:
            continue
        if bool(rec.get("alive")):
            aid = rec.get("agent_id")
            if isinstance(aid, str) and aid:
                return aid
    return None


def _find_agent_jsonl(agent_id):
    """Locate the most-recent JSONL transcript for ``agent_id``.

    Layout::
        <CLAUDE_AGENTS_JSONL_ROOT>/<session-uuid>/subagents/agent-<id>.jsonl

    Returns a ``Path`` or None. Path-traversal-safe: agent_id is matched
    against a strict regex before any filesystem walk. Multiple project
    roots (e.g. one per cwd token) are supported by setting
    ``CLAUDE_AGENTS_JSONL_ROOT`` to the parent — we walk one level deep
    looking for ``subagents/`` containers.
    """
    if not isinstance(agent_id, str):
        return None
    if not re.match(r"^[a-z0-9-]{4,64}$", agent_id):
        return None
    root = CLAUDE_AGENTS_JSONL_ROOT
    if not root.is_dir():
        return None
    needle = f"agent-{agent_id}.jsonl"
    best = None  # (mtime, path)
    # Two-level walk: <root>/<host-token>/<session>/subagents/<file>, OR
    # <root>/<session>/subagents/<file> (the-host deploy mounts the
    # host-token level directly so the session is one level down). Try
    # both shapes — first hit wins per session-uuid, then we rank by mtime.
    candidates_dirs = [root]
    try:
        for child in root.iterdir():
            if child.is_dir():
                candidates_dirs.append(child)
    except OSError:
        return None
    seen = set()
    for d in candidates_dirs:
        try:
            sessions = list(d.iterdir())
        except OSError:
            continue
        for sess in sessions:
            candidate = sess / "subagents" / needle
            if candidate in seen:
                continue
            seen.add(candidate)
            try:
                mt = candidate.stat().st_mtime
            except OSError:
                continue
            if best is None or mt > best[0]:
                best = (mt, candidate)
    return best[1] if best else None


def _find_transcripts_for_queue_marker(queue_id, *, freshness_secs=24 * 60 * 60):
    """Locate JSONL transcripts whose contents reference ``Queue item: <queue_id>``.

    Walks the same two-level layouts as ``_find_agent_jsonl``:

        <CLAUDE_AGENTS_JSONL_ROOT>/<session-uuid>/subagents/agent-<id>.jsonl
        <CLAUDE_AGENTS_JSONL_ROOT>/<host-token>/<session-uuid>/subagents/agent-<id>.jsonl

    Mirrors the multi-dir resolver approach used by claude-watch's Rust
    ``find_active_subagents_dirs`` (src/active_agents.rs): when the parent
    Claude process crashes + resumes, surviving subagents write
    continuation frames into a fresh session-uuid dir under a new project
    slug. The original `Queue item: q-XXXX` marker lives ONLY in the
    pre-restart transcript; the continuation file's first frame is a
    `tool_result` (exit-code reply from the dead parent). Resurrect needs
    the ORIGINAL spawn prompt, not the degraded continuation, so we walk
    every recent subagents dir and grep for the marker.

    Returns a list of ``Path`` objects whose contents contain the literal
    marker, sorted by mtime ASCENDING (oldest first). The oldest is the
    original spawn; later mtimes are post-restart continuations. Callers
    that want the original prompt should consume `[0]`.

    ``freshness_secs`` caps how far back to scan (default 24h, matching
    ``DEFAULT_SUBAGENTS_DIR_FRESHNESS_SECS`` in src/active_agents.rs).
    A file is included iff its mtime is within the window OR the queue id
    is rare enough that operator override should still surface it; in
    practice we apply the window because stale transcripts on the-host
    deploy easily exceed 100MB+ and grepping all history is wasteful.
    """
    if not isinstance(queue_id, str) or not queue_id:
        return []
    if not re.match(r"^q-[a-z0-9-]{4,64}$", queue_id):
        return []
    root = CLAUDE_AGENTS_JSONL_ROOT
    if not root.is_dir():
        return []
    needle = f"Queue item: {queue_id}"
    now = datetime.now(timezone.utc).timestamp()
    hits = []  # (mtime, path)
    # Same two-level walk as _find_agent_jsonl.
    candidate_roots = [root]
    try:
        for child in root.iterdir():
            if child.is_dir():
                candidate_roots.append(child)
    except OSError:
        return []
    seen = set()
    for d in candidate_roots:
        try:
            sessions = list(d.iterdir())
        except OSError:
            continue
        for sess in sessions:
            sub = sess / "subagents"
            if not sub.is_dir():
                continue
            try:
                files = list(sub.iterdir())
            except OSError:
                continue
            for f in files:
                if not f.name.startswith("agent-") or not f.name.endswith(".jsonl"):
                    continue
                if f in seen:
                    continue
                seen.add(f)
                try:
                    st = f.stat()
                except OSError:
                    continue
                age = now - st.st_mtime
                if age > freshness_secs:
                    continue
                # Substring scan: faster than json-parse-every-line. The
                # marker is short and unique enough that false positives
                # in raw JSONL content are vanishingly unlikely.
                try:
                    with open(f, "r", encoding="utf-8", errors="replace") as fh:
                        for line in fh:
                            if needle in line:
                                hits.append((st.st_mtime, f))
                                break
                except OSError:
                    continue
    # Oldest first. The pre-restart transcript carries the marker; any
    # later continuation re-citing the marker in a follow-up user message
    # would still sort behind it.
    hits.sort(key=lambda t: t[0])
    return [p for _, p in hits]


def _registering_subagent_agent_id(queue_id, *, freshness_secs=600):
    """Best-effort resolve the agent_id of the subagent invoking ``register``.

    Owner-attribution fix (#3615/#3617). The spawn-time
    ``post-tool-agent-arm-hook`` (PostToolUse:Agent) binds
    ``agent_id -> queue_id`` only for the ORIGINAL spawn marker. When an
    agent is RESUMED onto a ROTATED queue id (e.g. a d6cb -> e8cd rebind)
    via a mid-flight ``session-task queue register``, no PostToolUse:Agent
    hook re-fires, so the new item never gets an owner and the dashboard
    reports "owner unknown" though the agent is actively running it. This
    resolves the invoking subagent so ``register`` can stamp the item's
    true owner.

    Mechanism (same transcript layout as ``_find_agent_jsonl`` /
    ``_find_transcripts_for_queue_marker``): Claude Code flushes the
    assistant tool_use frame -- which literally contains the
    ``session-task queue register <queue_id>`` command string -- into the
    subagent's JSONL transcript BEFORE the Bash tool executes. So at
    register time the freshly-modified subagent transcript already
    references this brand-new queue id, and the ONLY subagent transcript
    referencing it is the current agent's (the main loop that created the
    id runs in the top-level session, NOT under a ``subagents/`` dir). We
    scan recently-modified subagent transcripts newest-first and return the
    agent_id of the first one whose contents mention the id.

    Returns None (a SAFE no-op for the caller) when:
      * invoked from the MAIN LOOP -- its transcript is not under a
        ``subagents/`` dir, so nothing matches -> no stamp;
      * a genuine FIRST spawn -- the agent does not exist yet at register
        time, so no transcript references the id -> no stamp (the arm-hook
        will bind it after the Agent tool returns);
      * the transcript root is missing / unreadable.

    Cost is bounded by ``freshness_secs`` (only transcripts touched within
    that window are content-scanned; the invoking agent's transcript was
    touched ~now, so newest-first ordering makes it the first hit). Never
    raises -- fail-soft to None so a resolver hiccup can never wedge a
    register.
    """
    if not isinstance(queue_id, str) or not re.match(
        r"^q-[a-z0-9-]{4,64}$", queue_id
    ):
        return None
    root = CLAUDE_AGENTS_JSONL_ROOT
    try:
        if not root.is_dir():
            return None
    except OSError:
        return None
    now = datetime.now(timezone.utc).timestamp()
    name_re = re.compile(r"^agent-([a-z0-9-]{4,64})\.jsonl$")
    # Same two-level walk as _find_transcripts_for_queue_marker:
    #   <root>/<session-uuid>/subagents/agent-<id>.jsonl
    #   <root>/<host-token>/<session-uuid>/subagents/agent-<id>.jsonl
    candidate_roots = [root]
    try:
        for child in root.iterdir():
            if child.is_dir():
                candidate_roots.append(child)
    except OSError:
        return None
    entries = []  # (mtime, agent_id, path)
    seen = set()
    for d in candidate_roots:
        try:
            sessions = list(d.iterdir())
        except OSError:
            continue
        for sess in sessions:
            sub = sess / "subagents"
            try:
                if not sub.is_dir():
                    continue
                files = list(sub.iterdir())
            except OSError:
                continue
            for f in files:
                if f in seen:
                    continue
                seen.add(f)
                m = name_re.match(f.name)
                if not m:
                    continue
                try:
                    st = f.stat()
                except OSError:
                    continue
                if now - st.st_mtime > freshness_secs:
                    continue
                entries.append((st.st_mtime, m.group(1), f))
    # Newest-first: the invoking agent's transcript was just written, so it
    # sorts first and short-circuits the scan on the common path.
    entries.sort(key=lambda e: e[0], reverse=True)
    # Read only the TAIL of each candidate. The reference we care about (the
    # register tool_use frame, plus any recent inbox/agent-msg read that
    # cited the rotated id) is always among the most-recent writes, so a
    # bounded tail suffices AND keeps this off the critical path even when a
    # transcript is huge (the-host transcripts routinely exceed 100MB, per
    # _find_transcripts_for_queue_marker). needle is ASCII, so a mid-char
    # seek can't corrupt a match within the window.
    tail_bytes = 512 * 1024
    for _mt, aid, f in entries:
        try:
            size = f.stat().st_size
            with open(f, "rb") as fh:
                if size > tail_bytes:
                    fh.seek(size - tail_bytes)
                chunk = fh.read()
            if queue_id in chunk.decode("utf-8", errors="replace"):
                return aid
        except OSError:
            continue
    return None


# Secret shapes scrubbed from archived transcripts / workload output. An agent
# that runs `cat config` or `docker inspect` pastes live credentials into its
# transcript, and the archive is a long-lived copy of that. Two precise shapes
# only (a false positive silently corrupts a record): URL userinfo passwords,
# and NAME=value where NAME ends in a secret-ish word and the value is a long
# unbroken token. The stop class excludes backslash so JSON-escaped newlines
# (\\n) in transcript lines terminate the value.
_ARCHIVE_REDACTIONS = (
    (re.compile(r"(://[^:/@\s\\\"']+:)[^@\s\\\"'/]{6,}(@)"), r"\1<REDACTED>\2"),
    (re.compile(
        r"(?i)(\b[A-Z0-9_]*(?:PASSWORD|PASSWD|SECRET|API_?KEY|TOKEN)[A-Z0-9_]*=)"
        r"[A-Za-z0-9_\-./+]{16,}"), r"\1<REDACTED>"),
)


def _redact_archive_text(text):
    for pat, repl in _ARCHIVE_REDACTIONS:
        text = pat.sub(repl, text)
    return text


def _copy_archive_redacted(src, dest):
    """copyfile() replacement for archives: scrub secret shapes while copying.

    Writes to a temp file beside ``dest`` and renames, so a crash never leaves
    a half-written archive that the idempotency check would then trust.
    """
    with open(src, "r", encoding="utf-8", errors="surrogateescape") as fh:
        text = fh.read()
    tmp = Path(str(dest) + ".tmp")
    with open(tmp, "w", encoding="utf-8", errors="surrogateescape") as out:
        out.write(_redact_archive_text(text))
    os.replace(tmp, dest)


def _archive_agent_transcript(item, *, reason="done"):
    """Best-effort archive of the spawning subagent's JSONL transcript.

    Called from cmd_queue_done / cmd_queue_abandon BEFORE the queue write
    is finalized, so the resulting ``log_archive_path`` field is persisted
    into queue.json alongside the status transition. Failures are non-
    fatal: missing claude-watch state, missing JSONL, or copy errors all
    log to stderr and return None — the lifecycle transition completes
    regardless. We never raise from inside here.

    Idempotent: if the archive file already exists for this queue id we
    leave it alone (the first archive wins) and return its relative
    path. Subsequent calls are a no-op.

    Returns the relative-to-archive-dir filename (e.g. "q-XXXX.jsonl") on
    success, or None on failure. The caller stores this on the item as
    ``log_archive_path`` so a queue viewer UI can detect that an archive
    exists and offer a "View log" affordance.
    """
    qid = item.get("id")
    if not isinstance(qid, str) or not qid:
        return None

    if not re.match(r"^q-[a-z0-9-]{4,64}$", qid):
        return None

    archive_name = f"{qid}.jsonl"
    dest = QUEUE_LOG_ARCHIVE_DIR / archive_name

    # Idempotent: never overwrite. The first archive (typically created
    # at done-time) wins; a later abandon would otherwise clobber the
    # canonical transcript with a partial copy if the agent dirtied the
    # file between transitions.
    if dest.exists():
        return archive_name

    aid = _agent_id_for_queue(qid)
    if aid is None:
        print(
            f"[archive] no agent record for {qid}; skipping transcript archive ({reason})",
            file=sys.stderr,
        )
        return None

    src = _find_agent_jsonl(aid)
    if src is None:
        print(
            f"[archive] no transcript file found for {qid} agent={aid}; "
            f"checked {CLAUDE_AGENTS_JSONL_ROOT} ({reason})",
            file=sys.stderr,
        )
        return None

    try:
        QUEUE_LOG_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"[archive] failed to create {QUEUE_LOG_ARCHIVE_DIR}: {exc}",
            file=sys.stderr,
        )
        return None

    try:
        _copy_archive_redacted(src, dest)
    except OSError as exc:
        print(
            f"[archive] copy failed {src} -> {dest}: {exc}",
            file=sys.stderr,
        )
        return None

    print(
        f"[archive] {qid} -> {archive_name} (from agent={aid}, reason={reason})",
        file=sys.stderr,
    )
    return archive_name


def _extract_workload_label(scope):
    """Return the bare workload label encoded in a scope list, or None.

    `workload run <label>` creates a queue item with scope
    `["workload:<label>"]`. Mirrors the canonical extractor in
    queue-minisite/app.py — kept inline here so this script stays
    stdlib-only and the two implementations agree on the regex gate.

    Returns the bare label string (e.g. ``"saoirse-logical-200x"``) or
    None if the scope contains no `workload:` token, the token is
    malformed, or the value isn't a list. We honor only the FIRST match
    — multi-binding would be a bug elsewhere we don't paper over here.
    """
    if not isinstance(scope, list):
        return None
    for s in scope:
        if not isinstance(s, str):
            continue
        if not s.startswith("workload:"):
            continue
        label = s[len("workload:"):]
        if _WORKLOAD_LABEL_RE.match(label):
            return label
    return None


def _archive_workload_output(item, *, reason="done"):
    """Best-effort archive of a workload-bound queue item's stdout file.

    Workload-driven queue items (created by `workload run <label>`) carry
    scope `["workload:<label>"]` and have NO entry in the active-agents
    map (workloads aren't subagents). Their stdout/stderr lands in
    ``WORKLOAD_OUTPUT_DIR/<label>.output`` (default
    ``/tmp/claude-workloads/<label>.output``) which is on tmpfs and gets
    cleaned up. To make historical workload logs survive /tmp cleanup +
    session restart the same way subagent JSONL transcripts do, this
    helper copies that file into ``QUEUE_LOG_ARCHIVE_DIR`` at queue-done
    / queue-abandon time.

    Lifecycle / safety contract — mirrors ``_archive_agent_transcript``:

    * Best-effort. Missing source file or copy errors log to stderr and
      return None — the lifecycle transition completes regardless.
    * Idempotent on dest existence: if the archive already exists for
      this queue id we leave it alone (first archive wins) and return
      its relative path.
    * Path-traversal-safe. Both the queue id and the workload label are
      regex-gated before any filesystem walk.

    Returns the relative-to-archive-dir filename
    (``"<qid>.workload.txt"``) on success, or None on failure /
    not-applicable. The caller stores this on the item as
    ``log_archive_path`` (same field used by the agent variant — the
    suffix differentiates the on-disk format for downstream readers).
    """
    qid = item.get("id")
    if not isinstance(qid, str) or not qid:
        return None

    if not re.match(r"^q-[a-z0-9-]{4,64}$", qid):
        return None

    label = _extract_workload_label(item.get("scope") or [])
    if label is None:
        # Not a workload item — nothing to archive here. Caller will
        # have separately tried the agent-transcript variant.
        return None

    archive_name = f"{qid}.workload.txt"
    dest = QUEUE_LOG_ARCHIVE_DIR / archive_name

    # Idempotent: never overwrite. Same rule as the agent variant.
    if dest.exists():
        return archive_name

    src = WORKLOAD_OUTPUT_DIR / f"{label}.output"
    if not src.is_file():
        print(
            f"[archive] no workload output file for {qid} label={label}; "
            f"checked {src} ({reason})",
            file=sys.stderr,
        )
        return None

    try:
        QUEUE_LOG_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(
            f"[archive] failed to create {QUEUE_LOG_ARCHIVE_DIR}: {exc}",
            file=sys.stderr,
        )
        return None

    try:
        _copy_archive_redacted(src, dest)
    except OSError as exc:
        print(
            f"[archive] copy failed {src} -> {dest}: {exc}",
            file=sys.stderr,
        )
        return None

    print(
        f"[archive] {qid} -> {archive_name} (from workload={label}, reason={reason})",
        file=sys.stderr,
    )
    return archive_name


def _archive_for_item(item, *, reason="done"):
    """Dispatch to the appropriate archive helper for ``item``.

    Workload-bound items (scope contains ``workload:<label>``) get the
    workload-output archive. Everything else falls through to the agent
    transcript archive. The two are mutually exclusive — workload items
    have no active-agent record by construction.

    Returns the archive filename (relative to ``QUEUE_LOG_ARCHIVE_DIR``)
    or None. Best-effort: failures inside the helpers are non-fatal and
    surface only as stderr warnings. Caller stamps ``log_archive_path``
    on the item with whatever we return.
    """
    if _extract_workload_label(item.get("scope") or []) is not None:
        return _archive_workload_output(item, reason=reason)
    return _archive_agent_transcript(item, reason=reason)


# ---------------------------------------------------------------------------
# Force-start autostop + recovery bundle (added 2026-05-02)
# ---------------------------------------------------------------------------
#
# When `queue force-start q-X` flips a blocked-pending item to running, any
# OTHER running item whose scope overlaps q-X's scope is now (per Andrew's
# 2026-05-02 21:10 UTC directive) auto-abandoned and its recovery context
# captured for the new agent to triage. The interrupter (the new agent)
# decides resume/integrate/stash/abandon — we do NOT auto-stash. We just
# bundle up the breadcrumbs so the next operator has the full picture.


def _extract_repo_paths_from_scope(scope_tokens):
    """Map scope tokens to local git-repo working-tree paths (best effort).

    Scope tokens we know how to map:
        ``repo:NAME``    -> ``~/repos/NAME`` (if present and a git repo)
        ``file:PATH``    -> nearest enclosing git repo root for PATH

    Tokens that don't resolve are silently dropped — the recovery bundle
    is always best-effort.
    """
    home = Path.home()
    repos_root = home / "repos"
    out = []
    seen = set()

    def _git_root(path):
        # Walk up looking for a `.git` directory. Capped at 8 levels to
        # avoid pathological filesystems eating cycles.
        p = Path(path)
        for _ in range(8):
            if (p / ".git").exists():
                return p
            if p.parent == p:
                return None
            p = p.parent
        return None

    for token in scope_tokens or []:
        if not isinstance(token, str):
            continue
        if token.startswith("repo:"):
            name = token[len("repo:"):].strip()
            if not name:
                continue
            cand = repos_root / name
            if (cand / ".git").exists() or cand.is_dir():
                if str(cand) in seen:
                    continue
                seen.add(str(cand))
                out.append(cand)
        elif token.startswith("file:"):
            raw = token[len("file:"):].strip()
            if not raw:
                continue
            # Expand ~ if present (scope tokens can include user-home paths).
            try:
                p = Path(os.path.expanduser(raw))
            except Exception:
                continue
            if not p.exists():
                # The path itself may be gone; still try to walk up the
                # parent chain to find a repo root.
                p = p.parent
            root = _git_root(p)
            if root is None:
                continue
            if str(root) in seen:
                continue
            seen.add(str(root))
            out.append(root)
        # `resource:` tokens are abstract (e.g. resource:hardware) — no
        # local working tree to snapshot. Skipped.

    return out


def _git_status_and_diff(repo_path, *, max_diff_chars=200_000):
    """Capture porcelain status + unified diff for a git repo, best-effort.

    Returns a dict ``{"path": str, "status": str, "diff": str,
    "diff_truncated": bool}`` or None on hard failure (not a repo).

    The diff is capped at ``max_diff_chars`` so a runaway uncommitted
    binary blob can't blow up the bundle file. ``diff_truncated`` flags
    truncation.
    """
    repo_path = Path(repo_path)
    git_dir = repo_path / ".git"
    if not git_dir.exists():
        return None

    def _run_git(*argv):
        try:
            r = subprocess.run(
                ["git", "-C", str(repo_path), *argv],
                capture_output=True,
                text=True,
                timeout=15,
            )
            if r.returncode != 0:
                return ""
            return r.stdout
        except Exception:
            return ""

    status = _run_git("status", "--porcelain=v1", "--untracked-files=normal")
    diff = _run_git("diff", "--no-color")
    truncated = False
    if len(diff) > max_diff_chars:
        diff = diff[:max_diff_chars]
        truncated = True

    return {
        "path": str(repo_path),
        "status": status,
        "diff": diff,
        "diff_truncated": truncated,
    }


def _agent_jsonl_path_for_queue(queue_id):
    """Resolve the live ``agent-<id>.jsonl`` path for a running queue item.

    Returns ``Path`` or None. This is the live (in-progress) transcript
    of the agent that owns the queue id, distinct from the archived copy
    at QUEUE_LOG_ARCHIVE_DIR/<qid>.jsonl that lands at done/abandon time.
    """
    aid = _agent_id_for_queue(queue_id)
    if aid is None:
        return None
    return _find_agent_jsonl(aid)


def _read_first_user_prompt_from_jsonl(jsonl_path, *, max_chars=20_000):
    """Pull the FIRST user message out of an agent's JSONL transcript.

    The first non-sidechain user record is the original Agent-tool prompt
    (the prompt the main loop dispatched the subagent with). We walk
    forward until we find a record where ``message.role == "user"`` and
    ``message.content`` is a string (or a list of content blocks we can
    flatten to text). Returns the text, capped at ``max_chars``, or None
    if the file is missing / unreadable / has no user message.
    """
    if jsonl_path is None:
        return None
    try:
        with open(jsonl_path, "r") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                if msg.get("role") != "user":
                    continue
                content = msg.get("content")
                text = None
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    pieces = []
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            t = blk.get("text")
                            if isinstance(t, str):
                                pieces.append(t)
                    if pieces:
                        text = "\n".join(pieces)
                if text is None:
                    continue
                truncated = False
                if len(text) > max_chars:
                    text = text[:max_chars]
                    truncated = True
                return {"text": text, "truncated": truncated}
    except OSError:
        return None
    return None


def _capture_recovery_for_item(item):
    """Build the recovery dict for one autostopped peer queue item.

    Captures: queue id/group/desc/summary/scope, the agent's live JSONL
    path, the original prompt (best-effort extracted), the
    /tmp/claude-1000/.../tasks/<aid>.output path (if any), and per-repo
    git status + diff for every repo we can resolve from the item's
    scope tokens. None of these are required — every field defaults to
    None or [] on failure so the bundle is always serialisable.
    """
    qid = item.get("id")
    aid = _agent_id_for_queue(qid) if qid else None

    jsonl_path = _find_agent_jsonl(aid) if aid else None
    prompt = _read_first_user_prompt_from_jsonl(jsonl_path) if jsonl_path else None

    # Best-effort guess at the .output path — the harness writes one per
    # task at /tmp/claude-1000/-home-<user>/<session-uuid>/tasks/<aid>.output
    # but the agent_id we resolve here uses claude-watch's `a*` form. The
    # task-id is the same string post-prefix. We surface the directory we
    # think it lives in rather than asserting — the new agent can ls it.
    task_output_path = None
    if aid:
        candidates = []
        try:
            user = os.environ.get("USER", "hndrewaall")
            uid = os.environ.get("UID") or os.getuid()
            roots = [
                Path(f"/tmp/claude-{uid}/-home-{user}"),
            ]
            for r in roots:
                if not r.is_dir():
                    continue
                # Look for <session>/tasks/<aid>.output and tasks/<aid>.output
                for sess in [r] + list(r.iterdir()):
                    if not sess.is_dir():
                        continue
                    cand = sess / "tasks" / f"{aid}.output"
                    if cand.exists():
                        candidates.append(cand)
        except Exception:
            candidates = []
        if candidates:
            # Most-recent wins
            candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            task_output_path = str(candidates[0])

    repos = _extract_repo_paths_from_scope(item.get("scope", []))
    repo_snapshots = []
    for r in repos:
        snap = _git_status_and_diff(r)
        if snap is not None:
            repo_snapshots.append(snap)

    return {
        "queue_id": qid,
        "group_id": item.get("group_id"),
        "scope": list(item.get("scope", [])),
        "summary": _item_summary(item),
        "description": item.get("description", ""),
        "agent_id": aid,
        "agent_jsonl_path": str(jsonl_path) if jsonl_path else None,
        "task_output_path": task_output_path,
        "original_prompt": prompt,
        "repo_snapshots": repo_snapshots,
        "started_at": item.get("started_at"),
        "registered_at": item.get("registered_at"),
        "created_by": item.get("created_by", ""),
    }


def _agent_kill_best_effort(agent_id):
    """Try to kill the agent process tree for ``agent_id`` via claude-watch.

    Returns a dict describing the outcome (success, missing tool, no live
    process, error). Never raises. Agents between API calls (no live
    bash child) silently no-op — the obligations gate + abandoned queue
    row are sufficient to neutralise them on their next tool call.
    """
    if not isinstance(agent_id, str) or not agent_id:
        return {"ok": False, "reason": "no agent_id"}
    cli = shutil.which("claude-watch") or shutil.which("agent-ctl")
    if not cli:
        return {"ok": False, "reason": "claude-watch CLI not on PATH"}
    try:
        r = subprocess.run(
            [cli, "agent", "kill", agent_id],
            capture_output=True,
            text=True,
            timeout=15,
        )
        return {
            "ok": r.returncode == 0,
            "exit_code": r.returncode,
            "stdout": r.stdout[-500:],
            "stderr": r.stderr[-500:],
        }
    except Exception as exc:  # noqa: BLE001 -- best-effort
        return {"ok": False, "reason": f"exception: {exc.__class__.__name__}: {exc}"}


def _autostop_overlapping_peers(items, target, *, raw_reason):
    """Mark every running scope-overlapping peer of ``target`` as abandoned.

    Mutates ``items`` in place: each conflicting peer's status flips to
    ``abandoned`` with a clear ``abandon_reason`` explaining the override.
    Recovery bundles are captured BEFORE the mutation so we still have
    access to the running-state agent_id. Returns a list of bundle dicts
    (one per autostopped peer); callers persist them into the q-X bundle
    file and emit them in the claude-event.

    Best-effort agent kill is attempted for each abandoned peer. Failures
    are recorded inside the bundle (``agent_kill_outcome``) but never
    block the queue write — the abandon row + the obligations gate are
    sufficient to halt the agent on its next tool call regardless.

    Same atomic semantics as the surrounding flock — the caller (cmd_queue
    _force_start) holds the queue lock for this entire window.
    """
    target_id = target.get("id")
    target_scope = target.get("scope", [])
    abandoned_at = _fmt_ts()
    bundles = []
    for peer in items:
        if peer is target:
            continue
        if peer.get("id") == target_id:
            continue
        if peer.get("status") not in RUNNING_STATUSES:
            continue
        if not _scope_sets_overlap(
            _serializing_scope(peer.get("scope", [])),
            _serializing_scope(target_scope),
        ):
            continue

        # Capture BEFORE mutating: _agent_id_for_queue uses claude-watch's
        # active-agents.json which is keyed on queue_id, so the lookup
        # works either way, but we want to snapshot the running state for
        # downstream debugging.
        bundle = _capture_recovery_for_item(peer)

        # Best-effort kill (recorded in the bundle, never fatal).
        if bundle.get("agent_id"):
            bundle["agent_kill_outcome"] = _agent_kill_best_effort(
                bundle["agent_id"],
            )
        else:
            bundle["agent_kill_outcome"] = {
                "ok": False,
                "reason": "no agent_id resolved from active-agents.json",
            }

        # Mutate the peer record. Mirror the abandon-reason convention
        # used by cmd_queue_abandon so anything reading abandoned_reason
        # gets a uniform shape.
        peer["status"] = "abandoned"
        peer["abandoned_at"] = abandoned_at
        peer["abandon_reason"] = (
            f"autostopped by force-start of {target_id}: {raw_reason}"
        )
        peer["group_head"] = False
        peer["autostopped_by_force_start"] = target_id

        # Archive the spawning subagent's transcript (or workload output,
        # for workload-bound items) inside the queue lock window so the
        # archive lands BEFORE the queue.json write that transitions the
        # row to abandoned. _archive_for_item dispatches by scope and is
        # idempotent + best-effort.
        archive_path = _archive_for_item(peer, reason="autostop-force-start")
        if archive_path:
            peer["log_archive_path"] = archive_path

        bundle["abandoned_at"] = abandoned_at
        bundle["abandon_reason"] = peer["abandon_reason"]
        bundle["log_archive_path"] = peer.get("log_archive_path")

        bundles.append(bundle)

    return bundles


def _write_force_start_bundle(target_id, target_summary, raw_reason,
                              autostop_bundles):
    """Persist the per-force-start recovery bundle file.

    Path: ``FORCE_START_BUNDLE_DIR / <target_id>.json``. Idempotent: if
    the file already exists (rare — same q-X being force-started twice)
    we overwrite. The new agent's prompt should reference this path.

    Returns the path string on success, None on failure. Best-effort:
    failures log to stderr but never block the force-start.
    """
    if not isinstance(target_id, str) or not target_id:
        return None
    payload = {
        "schema_version": 1,
        "force_started_queue_id": target_id,
        "force_started_summary": target_summary,
        "force_started_reason": raw_reason,
        "force_started_at": _fmt_ts(),
        "autostopped_peers": autostop_bundles,
    }
    try:
        FORCE_START_BUNDLE_DIR.mkdir(parents=True, exist_ok=True)
        dest = FORCE_START_BUNDLE_DIR / f"{target_id}.json"
        # Atomic write via tmp+rename so a partial bundle never leaves a
        # corrupted file behind.
        tmp = dest.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, indent=2) + "\n")
        os.replace(tmp, dest)
        return str(dest)
    except OSError as exc:
        print(
            f"[force-start] failed to write recovery bundle for {target_id}: {exc}",
            file=sys.stderr,
        )
        return None


def cmd_queue_add(args):
    # Resolve free text FIRST (before validation/lock) so a bad file/stdin
    # never mutates the queue. See _resolve_free_text.
    args.description = _resolve_free_text(
        args.description, getattr(args, "desc_file", None),
        pos_name="description", file_flag="--desc-file")
    args.summary = _resolve_free_text(
        args.summary, getattr(args, "summary_file", None),
        pos_name="--summary", file_flag="--summary-file", required=False)
    scope_raw = args.scope or []
    if not scope_raw:
        print("ERROR: at least one --scope required (e.g. --scope '*')", file=sys.stderr)
        sys.exit(1)
    # Split each --scope value on commas so callers can pass either
    #   --scope foo --scope bar
    # or
    #   --scope foo,bar
    # interchangeably. Whitespace around tokens is stripped (in case anyone
    # writes `--scope foo, bar`). Empty fragments (e.g. trailing comma) are
    # dropped. Andrew flagged 2026-04-27 after q-3dfa silently failed to
    # serialize behind q-8106 because the comma-joined scope was stored as a
    # single opaque token, making exact-match conflict detection miss it.
    scope_split = []
    seen_split = set()
    for raw in scope_raw:
        for piece in raw.split(","):
            piece = piece.strip()
            if not piece:
                continue
            if piece in seen_split:
                continue
            seen_split.add(piece)
            scope_split.append(piece)
    if not scope_split:
        print("ERROR: at least one --scope required (e.g. --scope '*')", file=sys.stderr)
        sys.exit(1)
    try:
        scope = [_normalize_token(t) for t in scope_split]
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    # ------------------------------------------------------------------
    # Validate `repo:<name>` scope tokens against the configured repos dir.
    # Andrew (botchat #2043): the main loop kept INVENTING repo scope names
    # matching no real repo dir, so agents meant to serialize on the same
    # repo used different scope names and DIDN'T serialize. A `repo:<name>`
    # token must name an actual directory in SESSION_TASK_REPOS_DIR (default
    # ~/repos). Only the `repo:` prefix is validated; fail-open when the
    # repos dir is absent; bypass via SESSION_TASK_REPOS_NO_VALIDATE=1.
    # ------------------------------------------------------------------
    try:
        _validate_repo_scope_tokens(scope)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    # ------------------------------------------------------------------
    # Hard-fail: manual queueing of a `workload:<label>` scope.
    #
    # The `workload run <label>` runner auto-creates a queue item with
    # scope `["workload:<label>"]` itself (see workload.rs
    # `auto_create_and_register_queue_item`). When a caller ALSO queues
    # a `workload:<label>` item manually before invoking `workload run`,
    # the labels can drift (workload:promote-ready-oa-pitt vs
    # workload:promote-oa-pitt) and two parallel queue rows end up
    # tracking the same tmux pane. Andrew flagged the double-row on
    # the queue minisite 2026-05-19 (sig_ts 1779225355734):
    # "can you update tooling so it's hard if not impossible to do
    # the manual queueing when you shouldnt".
    #
    # Refuse with exit 3 + ALL CAPS stderr banner (mirrors the existing
    # SPAWN-CHECK FAILED + REGISTER REFUSED bands). Bypass:
    #   * `--force-enqueue` flag — the workload runner itself already
    #     passes this on its auto-add call, so the runner path is
    #     unaffected; legacy CLI users invoking `queue add` manually
    #     for a workload: scope must pass it deliberately.
    #   * `QUEUE_GATE_BYPASS=1` env var — same emergency-bypass shape
    #     as the pre-agent-queue-gate hook.
    # ------------------------------------------------------------------
    workload_scopes = [t for t in scope if t.startswith("workload:")]
    if workload_scopes:
        force_bypass = bool(getattr(args, "force_enqueue", False))
        env_bypass = (
            os.environ.get("QUEUE_GATE_BYPASS", "").strip() not in ("", "0")
        )
        if not (force_bypass or env_bypass):
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(
                "!! QUEUE ADD REFUSED: MANUAL `workload:` SCOPE NOT ALLOWED.",
                file=sys.stderr,
            )
            print(
                "!! DO NOT MANUALLY QUEUE WORKLOAD SCOPES.",
                file=sys.stderr,
            )
            print(
                "!! USE `workload run <label> -- <cmd>` WHICH AUTO-CREATES",
                file=sys.stderr,
            )
            print(
                "!! THE QUEUE ITEM WITH THE CORRECT SCOPE + REGISTERS IT.",
                file=sys.stderr,
            )
            print("!!", file=sys.stderr)
            print(
                "!! Manual `workload:<label>` adds drift from the label",
                file=sys.stderr,
            )
            print(
                "!! the workload runner ACTUALLY uses, producing two",
                file=sys.stderr,
            )
            print(
                "!! parallel queue rows tracking one tmux pane.",
                file=sys.stderr,
            )
            print("!!", file=sys.stderr)
            print(
                f"!! OFFENDING TOKEN(S): {','.join(workload_scopes)}",
                file=sys.stderr,
            )
            print("!!", file=sys.stderr)
            print(
                "!! Emergency bypass (audited): `--force-enqueue` flag,",
                file=sys.stderr,
            )
            print(
                "!! or set `QUEUE_GATE_BYPASS=1` in the environment.",
                file=sys.stderr,
            )
            print(bar, file=sys.stderr)
            sys.exit(3)

    context = None
    if args.context:
        try:
            context = json.loads(args.context)
        except json.JSONDecodeError:
            print(f"ERROR: --context must be valid JSON: {args.context}", file=sys.stderr)
            sys.exit(1)

    # Soft-required one-line summary. Andrew 2026-04-19: "update queue
    # notifications to include one line summary. might have to require one
    # as input for task enqueuing ... like 10ish words long". We still accept
    # items without --summary (to avoid breaking legacy scripts / migration),
    # but we warn loudly to stderr so the caller notices. Pingme notifications
    # for items without a summary will read "(no summary)".
    summary = (args.summary or "").strip() or DEFAULT_SUMMARY
    if summary == DEFAULT_SUMMARY:
        print(
            "warning: no --summary provided; pingme notifications will say "
            "'(no summary)'. Pass --summary \"~10 word headline\" next time.",
            file=sys.stderr,
        )

    # ------------------------------------------------------------------
    # Add-time scope/target-repo heuristic (botchat #2346). WARN (never
    # reject) when the description/summary unambiguously names one repo the
    # --scope doesn't cover. Catches the `<org>/platform-html-to-pdf`-named
    # task scoped `repo:platform` case; stays silent on ambiguous text.
    # The enforcing gate is spawn-time (pre-agent-queue-gate-hook).
    # ------------------------------------------------------------------
    mismatch_warning = _scope_target_mismatch_warning(scope, args.description, summary)
    if mismatch_warning:
        print(f"warning: {mismatch_warning}", file=sys.stderr)

    # ------------------------------------------------------------------
    # Soft-serialize on running scope conflict: if any currently-running
    # item has overlapping scope, the new item is STILL enqueued — but
    # marked not-ready and recorded with the running peer(s) in
    # serialized_after, so the main loop will not spawn an agent for it
    # until the running peer finishes.
    #
    # History: Andrew 2026-04-17 asked for a "loud failure with all caps
    # and explicit instructions not to run" on add-time scope overlap.
    # That landed as a hard-fail (exit 3, "QUEUE ADD REFUSED" banner).
    # 2026-05-19 Andrew flagged the banner as misleading: enqueuing
    # behind active scope is normal serialization, not a refusal — the
    # only behavior we need to gate is the SPAWN, which the existing
    # ready_now=false + spawn-check exit-2 machinery already covers.
    # The banner now states the enqueue succeeded and tells the main
    # loop to wait for the running peer before spawning.
    # ------------------------------------------------------------------
    _dep_pieces = [p.strip() for raw in (getattr(args, "depends_on", None) or [])
                   for p in str(raw).split(",") if p.strip()]
    _dep_pieces += [_task_token_target(t) for t in scope
                    if _task_token_target(t)]
    # Live-set load: only terminal rows named as deps are fetched. `ci:` refs
    # resolve against CI rows of any state, so those take the full load.
    fh, data = _queue_open_locked(
        "rw", live=not any(p.startswith("ci:") for p in _dep_pieces),
        want_ids=_dep_pieces)
    try:
        items = data["items"]

        # Parse --depends-on (comma-separated) and validate the targets
        # exist NOW. Each dep is materialized as a `task:<id>` scope token
        # (added 2026-05-08). The legacy `depends_on` field is no longer
        # written; the read-time migration in `_queue_open_locked`
        # translates pre-existing entries on next load.
        deps_raw = getattr(args, "depends_on", None) or []
        deps_split: list[str] = []
        seen_dep = set()
        for raw in deps_raw:
            for piece in str(raw).split(","):
                piece = piece.strip()
                if not piece:
                    continue
                if piece in seen_dep:
                    continue
                seen_dep.add(piece)
                deps_split.append(piece)
        # Pull any task: tokens already supplied via --scope into the same
        # bucket so they share validation + dedupe with --depends-on. We
        # leave them in the scope list either way; dedupe below ensures we
        # don't double-stamp.
        scope_task_targets: list[str] = []
        for tok in scope:
            tgt = _task_token_target(tok)
            if tgt and tgt not in seen_dep:
                seen_dep.add(tgt)
                scope_task_targets.append(tgt)
        # `ci:<provider>:<repo>#<run>[:<job>]` -> the CI row's queue id.
        deps_split = _ci_resolve_refs(items, deps_split)
        all_dep_targets = deps_split + scope_task_targets
        if all_dep_targets:
            existing_ids_now = {it["id"] for it in items}
            unknown = [d for d in all_dep_targets if d not in existing_ids_now]
            if unknown:
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
                print(
                    f"ERROR: --depends-on references unknown queue id(s): "
                    f"{','.join(unknown)}",
                    file=sys.stderr,
                )
                sys.exit(1)

        # Materialize --depends-on as task: scope tokens. Append rather
        # than prepend so user-supplied --scope ordering is preserved as
        # the head of the list. Skip targets already present as task:
        # tokens (so --scope task:q-A --depends-on q-A is a no-op union).
        existing_task_targets = {
            _task_token_target(t) for t in scope if _is_task_token(t)
        }
        for d in deps_split:
            if d not in existing_task_targets:
                scope.append(f"task:{d}")
                existing_task_targets.add(d)

        # Recompute deps_split from scope so downstream display reflects
        # the canonical dep set (--depends-on entries plus any task:
        # tokens that came in via --scope).
        deps_split = [
            _task_token_target(t) for t in scope if _is_task_token(t)
        ]

        new_id = _new_id()
        # Ensure unique id even if secrets collides (vanishingly rare).
        existing_ids = {it["id"] for it in items}
        while new_id in existing_ids:
            new_id = _new_id()

        # Merge-train repos: every agent has its own git worktree + train/*
        # branch, so rewrite repo:<r> to a per-item worktree:<r>/<qid> scope
        # (never overlaps) and remember the original for display/filtering.
        scope, orig_scope = _rewrite_train_repo_scope(scope, new_id)
        if orig_scope:
            print(f"note: merge-train repo scope rewritten {orig_scope} -> "
                  f"{scope} (parallel worktree; no repo-level serialization)",
                  file=sys.stderr)

        running_conflicts = _running_scope_conflicts(items, scope)
        # Note: --force-enqueue is preserved as a no-op for back-compat
        # with callers that still pass it. The default path now also
        # enqueues, so the flag no longer changes behavior; it remains
        # accepted (and documented) to avoid breaking legacy scripts.

        overlapping = _group_ids_overlapping(items, scope)

        if len(overlapping) == 0:
            group_id = _new_group_id()
        elif len(overlapping) == 1:
            group_id = overlapping[0]
        else:
            # Merge all overlapping groups into a brand-new group.
            group_id = _new_group_id()
            for it in items:
                if it.get("group_id") in overlapping:
                    it["group_id"] = group_id
            log_completed(
                f"[queue merge] {len(overlapping)} groups merged into {group_id}",
                extra={
                    "source": "queue",
                    "event": "merge",
                    "merged_groups": overlapping,
                    "new_group_id": group_id,
                },
            )

        item = {
            "id": new_id,
            "description": args.description,
            "summary": summary,
            "scope": scope,
            "group_id": group_id,
            "group_head": False,
            "status": "pending",
            "priority": int(args.priority),
            "created_at": _fmt_ts(),
            "created_by": args.created_by or "main-loop",
        }
        if orig_scope:
            item["orig_scope"] = orig_scope
        if context is not None:
            item["context"] = context
        if getattr(args, "remote_host", None):
            item["hostjob_host"] = args.remote_host
        items.append(item)

        _recompute_group_heads(items)
        # A dep that already closed unsuccessfully blocks the new item now.
        _ci_block_failed_dependents(items)

        # Determine ready_now + serialized_after
        group_members_sorted = sorted(
            [it for it in _group_members(items, group_id) if it.get("status") == "pending"],
            key=_sort_key,
        )
        position = next((i + 1 for i, it in enumerate(group_members_sorted) if it["id"] == new_id), -1)
        locked_scopes = data.get("locked_scopes") or {}
        ready_now = _item_is_ready(items, item, locked_scopes=locked_scopes)
        lock_blockers = _locked_tokens_blocking_item(item, locked_scopes)
        serialized_after = [it["id"] for it in group_members_sorted if it["id"] != new_id and _sort_key(it) < _sort_key(item)]
        # Also consider in-flight (running or wedged) items in same group
        running_in_group = [it["id"] for it in _group_members(items, group_id) if it.get("status") in RUNNING_STATUSES]
        serialized_after = running_in_group + serialized_after

        _queue_write_and_unlock(fh, data)
    except Exception:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass
        raise

    # Surface unmet dependencies separately from scope-serialized blockers
    # so the main loop / UI can distinguish "wait for queue head" from
    # "wait for explicit dep". depends_on is the operator-declared edge.
    dep_blockers: list[str] = []
    if deps_split:
        items_by_id_now = {it["id"]: it for it in items}
        for d in deps_split:
            tgt = items_by_id_now.get(d)
            if tgt is None or tgt.get("status") != "done":
                dep_blockers.append(d)

    # Build spawn_instruction string for the main loop to read literally.
    if ready_now:
        spawn_instruction = f"READY: register-and-spawn (session-task queue register {new_id})"
    else:
        parts: list[str] = []
        if lock_blockers:
            parts.append("locks: " + ",".join(lock_blockers))
        if dep_blockers:
            parts.append("deps: " + ",".join(dep_blockers))
        if serialized_after:
            parts.append("queue: " + ",".join(serialized_after))
        if parts:
            spawn_instruction = "BLOCKED: do not spawn, wait for " + " | ".join(parts)
        else:
            spawn_instruction = "BLOCKED: do not spawn (no head visible)"

    # Print result. running_conflicts is populated whenever the new scope
    # overlapped a running peer; it no longer implies any error condition
    # (the item was enqueued and is correctly serialized behind the peer).
    running_conflict_info = [
        {"id": c["id"], "group_id": c.get("group_id"), "scope": c.get("scope", [])}
        for c in running_conflicts
    ]

    if args.json:
        print(json.dumps({
            "id": new_id,
            "group_id": group_id,
            "position": position,
            "ready_now": ready_now,
            "serialized_after": serialized_after,
            "depends_on": deps_split,
            "dep_blockers": dep_blockers,
            "lock_blockers": lock_blockers,
            "scope": scope,
            "running_scope_conflicts": running_conflict_info,
            "spawn_instruction": spawn_instruction,
        }, indent=2))
    else:
        print(f"added: {new_id}")
        print(f"assigned: group={group_id}, position={position}, ready_now={'true' if ready_now else 'false'}, serialized_after={serialized_after}")
        if deps_split:
            print(f"depends_on: {deps_split} (unmet: {dep_blockers})")
        if lock_blockers:
            print(f"lock_blockers: {lock_blockers}")
        print(f"spawn_instruction: {spawn_instruction}")

    # Soft-serialize banner: emit to stderr regardless of --json mode so
    # JSON callers still get the informational note about why this item
    # is queued behind a running peer. Stays out of the stdout JSON.
    if running_conflicts:
        _print_add_conflict_banner(new_id, scope, running_conflicts)

    # NOTE: queue-added claude-event emit removed 2026-04-27 (Andrew DM:
    # "Remove queue added event, too noisy"). queue add is task creation,
    # not a state transition. The main loop already holds the return value
    # from queue add — surfacing it again as an event was double-handling.
    # State-transition emits (queue-done, queue-abandoned) remain in their
    # respective code paths. queue-running removed from register (noise —
    # the caller just triggered it); force-start still emits queue-running.


def _print_add_conflict_banner(new_id, new_scope, running_conflicts):
    """Informational stderr banner for queue-add soft-serialize.

    Emitted when a queue add carries scope that overlaps a currently-
    running peer. The new item HAS been enqueued (this is not a refusal)
    and is recorded as serialized behind the running peer; the main loop
    must simply wait to spawn an agent for it until the peer finishes.

    History: prior versions hard-failed this path with an ALL CAPS
    "QUEUE ADD REFUSED" banner + exit 3, and pointed callers at
    --force-enqueue as an escape hatch. Andrew flagged the wording as
    misleading (2026-05-19): enqueuing behind active scope is normal
    serialization. The spawn-gating already lives in ready_now=false +
    spawn-check exit 2; the loud "refused" framing was overkill.
    """
    print("", file=sys.stderr)
    bar = "-" * 72
    print(bar, file=sys.stderr)
    print(
        f"queued (serialized): {new_id} enqueued behind running peer(s) "
        f"with overlapping scope.",
        file=sys.stderr,
    )
    print(
        "main loop: DO NOT spawn an agent for this item yet. It will be "
        "promoted to ready",
        file=sys.stderr,
    )
    print(
        "when the running peer(s) reach done/abandoned. Use "
        "`session-task queue spawn-check`",
        file=sys.stderr,
    )
    print("or re-check `ready_now` before spawning.", file=sys.stderr)
    print("", file=sys.stderr)
    print(f"  new scope: {','.join(new_scope)}", file=sys.stderr)
    print("  running peer(s):", file=sys.stderr)
    for c in running_conflicts:
        print(
            f"    - {c['id']} (group {c.get('group_id')}): "
            f"{','.join(c.get('scope', []))}",
            file=sys.stderr,
        )
    print(bar, file=sys.stderr)


def _extract_hostjob_label(scope):
    """Return the hostjob label from an item's scope, or None.

    Hostjob rows carry a scope entry ``hostjob:<label>``. Only the first
    match is honored. Mirrors the minisite's ``_extract_hostjob_label``.
    """
    for s in scope or []:
        if isinstance(s, str) and s.startswith("hostjob:"):
            return s[len("hostjob:"):]
    return None


def _hostjob_effective_terminal(label, running_age_seconds):
    """Consult a hostjob's own status.json to detect a queue row still marked
    ``running`` that has in fact FINISHED. Returns the corrected terminal
    transition dict, or None to KEEP ``running``.

        {"status": "done", "reason": None}                # rc == 0
        {"status": "abandoned", "reason": "hostjob ..."}  # rc != 0 / crashed / cleaned

    This is the CLI-side twin of the minisite's ``_hostjob_effective_terminal``
    (queue-minisite/app.py). Same authoritative source (the runner's
    ``<HOSTJOB_LOG_DIR>/<label>/status.json``, which ``hostjob list`` also
    reads), same safety posture: we ONLY read status.json's EXPLICIT terminal
    state (never probe pid liveness — the CLI may run in a different PID
    namespace than the host worker), and an ABSENT state dir only reconciles
    once the row is older than the starting window (so a just-launched job
    whose status.json lands a beat after the row registers is never
    mis-flipped). Fail-soft: any unexpected shape returns None (keep running).
    """
    if not label:
        return None
    sp = HOSTJOB_LOG_DIR / label / "status.json"
    try:
        with open(sp, "r", encoding="utf-8", errors="replace") as f:
            st = json.load(f)
    except FileNotFoundError:
        # No state dir. Either finished + `hostjob clean`'d (clean REFUSES a
        # running job, so an absent dir past the starting window means it
        # reached terminal), or we're inside the launch race. Gate on the
        # window to exclude the race. rc is unrecoverable => present as a
        # plain `done` (no evidence of failure to justify abandoned).
        #
        # Only infer "cleaned" when the runner's state directory is actually
        # VISIBLE and non-empty. Where the CLI runs in a different filesystem
        # view than the host runner (e.g. inside a container) the directory
        # is absent or empty, so a missing status.json says nothing about the
        # job; flipping would mark LIVE jobs finished. Mirrors the minisite's
        # `surface_visible` guard.
        surface_visible = False
        try:
            with os.scandir(HOSTJOB_LOG_DIR) as _entries:
                surface_visible = any(True for _ in _entries)
        except OSError:
            surface_visible = False
        if (
            surface_visible
            and running_age_seconds is not None
            and running_age_seconds > HOSTJOB_STARTING_WINDOW_SECONDS
        ):
            return {"status": "done", "reason": None}
        return None
    except (OSError, ValueError):
        return None
    if not isinstance(st, dict):
        return None
    hj_status = st.get("status")
    if hj_status == "running":
        # The runner still considers the worker live — trust the reaper to
        # flip on exit. (No cross-namespace pid check.)
        return None
    # Terminal per the runner: done / crashed / stopped.
    rc = st.get("rc")
    try:
        rc_int = int(rc)
    except (TypeError, ValueError):
        rc_int = None
    if hj_status == "done" and rc_int == 0:
        return {"status": "done", "reason": None}
    exit_str = "unknown" if rc_int is None else str(rc_int)
    return {
        "status": "abandoned",
        "reason": "hostjob %s (status=%s exit=%s)" % (label, hj_status, exit_str),
    }


def _hostjob_runner_owns_live(label, qid):
    """True iff the runner's status.json explicitly says ``running`` and names
    ``qid`` as its queue item. Fail-soft: any problem returns False."""
    if not label or not qid:
        return False
    try:
        with open(HOSTJOB_LOG_DIR / label / "status.json", "r",
                  encoding="utf-8", errors="replace") as f:
            st = json.load(f)
    except (OSError, ValueError):
        return False
    return (
        isinstance(st, dict)
        and st.get("status") == "running"
        and st.get("queue_id") == qid
    )


# REMOTE-origin hostjob rows (``hostjob_host`` set) have their runner state
# dir on the remote host, invisible here, so a missing local status.json is
# NOT evidence of death. They are only GC'd when the row has had no sign of
# life (heartbeat / registration) for this long. The remote reaper's own
# done/abandon flip is the normal close path; this is the leak backstop.
HOSTJOB_REMOTE_STALE_SECONDS = int(
    os.environ.get("HOSTJOB_REMOTE_STALE_SECONDS", str(24 * 3600))
)


# A REMOTE hostjob that has shown NO sign of life this long after its row
# started is a failed launch: the reaper never connected the log sink (so no
# pushed log exists) and never heartbeat. Without this the row sat `running`
# for HOSTJOB_REMOTE_STALE_SECONDS (24h) with nobody told. The runner beats
# ~30s after launch and the sink creates its log at connect, so 120s of
# silence on BOTH channels means the reaper/worker never came up.
HOSTJOB_LAUNCH_GRACE_SECONDS = float(
    os.environ.get("HOSTJOB_LAUNCH_GRACE_SECONDS", "120")
)

# Events decided inside `_reconcile_hostjob_rows` (which runs under the queue
# lock) are queued here and emitted by `_flush_hostjob_events()` AFTER the
# lock is released, so a slow emitter never holds the queue.
_HOSTJOB_PENDING_EVENTS = []


def _parse_iso(value):
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t


def _remote_hostjob_launch_failed(it, label, now):
    """Terminal transition for a remote hostjob row that never came alive,
    else None. "Alive" evidence is either (a) a pushed log for THIS run
    (`<HOSTJOB_PUSHED_LOG_DIR>/<label>/log` modified at/after the row
    started; the sink creates it on connect, before the worker prints) or
    (b) a heartbeat later than the registration stamp."""
    started = _parse_iso(
        it.get("registered_at") or it.get("started_at") or it.get("created_at"))
    if started is None:
        return None
    age = (now - started).total_seconds()
    if age <= HOSTJOB_LAUNCH_GRACE_SECONDS:
        return None
    beat = _parse_iso(it.get("last_heartbeat_at"))
    if beat is not None and (beat - started).total_seconds() > 2:
        return None
    try:
        mtime = (HOSTJOB_PUSHED_LOG_DIR / label / "log").stat().st_mtime
        if mtime >= started.timestamp() - 2:
            return None
    except OSError:
        pass
    return {
        "status": "abandoned",
        "tag": "hostjob-launch-failed",
        "reason": "no log and no heartbeat from %s "
        "after %ds" % (it.get("hostjob_host") or "remote host", int(age)),
    }


def _queue_hostjob_event(tag, it, label, reason):
    """Queue an ACTIONABLE hostjob event for emission after unlock."""
    _HOSTJOB_PENDING_EVENTS.append({
        "tag": tag, "id": it.get("id"), "label": label, "reason": reason,
        "host": it.get("hostjob_host") or "", "scope": it.get("scope", []),
        "summary": _item_summary(it),
    })


def _flush_hostjob_events():
    """Emit queued hostjob events (call after the queue lock is released)."""
    events = list(_HOSTJOB_PENDING_EVENTS)
    del _HOSTJOB_PENDING_EVENTS[:]
    for ev in events:
        _emit_hostjob_event(ev["tag"], ev)


def _emit_hostjob_event(tag, ev):
    qid, label = ev["id"], ev["label"]
    verb = {
        "hostjob-launch-failed": "LAUNCH FAILED",
        "hostjob-telemetry-broken": "TELEMETRY BROKEN",
        "hostjob-lost": "LOST (no heartbeat)",
        "hostjob-failed": "FAILED",
    }.get(tag, tag)
    if tag == "hostjob-telemetry-broken":
        action = (
            f"hostjob {label} ({qid}): {ev['reason']}. Row NOT abandoned "
            f"(never kill on queue-side silence). Fix the pipe: the queue "
            f"host's ssh forced-command must allow `queue heartbeat` and "
            f"`queue hostjob-log-sink`; for a long-lived job started by an "
            f"older reaper, backfill the log with `tail -n +1 -F "
            f"~/.cache/hostjob/{label}/log | ssh <queue-host> session-task "
            f"queue hostjob-log-sink {label}` on the runner host. Do not "
            f"restart the worker."
        )
    else:
        action = (
            f"hostjob {label} ({qid}) {verb}: {ev['reason']}. Row already "
            f"abandoned and its scope freed. Check the log "
            f"(`hostjob poll {label}` on the runner host / the q-site), fix "
            f"the cause, and relaunch with `hostjob run {label} -- <cmd>`."
        )
    _claude_event_notify(
        tag=tag,
        message=f"hostjob {label} {verb} ({qid}): {ev['reason']}",
        data={
            "action": action, "tier": "actionable", "queue_id": qid,
            "label": label, "host": ev["host"], "reason": ev["reason"],
            "scope": ev["scope"], "summary": ev["summary"],
            "ack_command": f"event-ack ack <key> --action 'hostjob {label}: <relaunched|dropped>'",
        },
        priority="high",
    )


def _remote_hostjob_stale_terminal(it, now):
    """For a remote-origin hostjob row return a terminal transition dict when
    it has had no heartbeat/registration for HOSTJOB_REMOTE_STALE_SECONDS,
    else None (keep open)."""
    last = (
        it.get("last_heartbeat_at")
        or it.get("registered_at")
        or it.get("started_at")
        or it.get("quarantined_at")
        or it.get("created_at")
    )
    if not last:
        return None
    try:
        age = (now - datetime.fromisoformat(last)).total_seconds()
    except (TypeError, ValueError):
        return None
    if age <= HOSTJOB_REMOTE_STALE_SECONDS:
        return None
    return {
        "status": "abandoned",
        "tag": "hostjob-lost",
        "reason": "remote hostjob %s: no heartbeat for %dh (stale GC)"
        % (it.get("hostjob_host"), int(age // 3600)),
    }


# Silence at the queue host (no pushed log, no heartbeat) is NOT proof the
# remote worker is dead: the telemetry pipe (ssh forced-command allow-list,
# an older reaper, a broken sink) can be down while the worker is healthy.
# So a silent remote row is only ABANDONED when the runner host itself says
# the worker is gone. The host is asked through an operator-configured probe
# command (HOSTJOB_HOST_PROBE_CMD, shlex-split; env HOSTJOB_PROBE_LABEL /
# _QID / _HOST): exit 0 = worker alive, exit 1 = worker gone, anything else
# (not configured, ssh failure, timeout) = unknown.
HOSTJOB_PROBE_TIMEOUT_SECONDS = float(
    os.environ.get("HOSTJOB_PROBE_TIMEOUT_SECONDS", "15")
)


def _probe_remote_hostjob(it, label):
    """Return "alive", "gone" or "unknown" (fail-soft, never raises)."""
    cmd = os.environ.get("HOSTJOB_HOST_PROBE_CMD", "").strip()
    if not cmd:
        return "unknown"
    try:
        env = dict(os.environ)
        env["HOSTJOB_PROBE_LABEL"] = label
        env["HOSTJOB_PROBE_QID"] = str(it.get("id") or "")
        env["HOSTJOB_PROBE_HOST"] = str(it.get("hostjob_host") or "")
        r = subprocess.run(
            shlex.split(cmd), stdin=subprocess.DEVNULL,
            capture_output=True, timeout=HOSTJOB_PROBE_TIMEOUT_SECONDS,
            env=env)
    except Exception:  # noqa: BLE001 -- unreachable host == unknown
        return "unknown"
    return {0: "alive", 1: "gone"}.get(r.returncode, "unknown")


def _remote_hostjob_decide(it, label, status, now):
    """Decide what to do with a SILENT remote hostjob row.

    Returns None (nothing to do / already handled) or a dict:
      {"status": "abandoned", "tag", "reason"}    host confirmed worker gone
      {"quarantine": True, "tag", "reason"}       host unreachable: hold scope
      {"alive_silent": True, "tag", "reason"}     worker alive, telemetry down
    """
    verdict = None
    if status == "running":
        verdict = _remote_hostjob_launch_failed(it, label, now)
    if verdict is None:
        verdict = _remote_hostjob_stale_terminal(it, now)
    if verdict is None:
        return None
    reason = verdict["reason"]
    probe = _probe_remote_hostjob(it, label)
    if probe == "gone":
        verdict["reason"] = (
            ("hostjob launch failed: " if verdict["tag"] == "hostjob-launch-failed" else "")
            + reason + " (host confirms worker gone)")
        return verdict
    if status != "running":
        return None  # quarantined: only a confirmed-gone verdict may act
    if probe == "alive":
        if it.get("telemetry_broken_at"):
            return None  # already alerted once
        return {
            "alive_silent": True, "tag": "hostjob-telemetry-broken",
            "reason": "worker is ALIVE on the host but its heartbeat/log "
            "never reaches the queue (" + reason + ")",
        }
    return {
        "quarantine": True, "tag": "hostjob-telemetry-broken",
        "reason": reason + "; host could not be probed, so the row is "
        "quarantined (scope held), not abandoned",
    }


def _reconcile_hostjob_rows(items):
    """Heal leaked hostjob rows whose runner reports the worker is dead.

    Handles TWO leak classes, both scoped to ``hostjob:<label>`` rows only
    (repo:/service: rows never carry that scope, so `_extract_hostjob_label`
    already excludes them — this sweep NEVER touches a non-hostjob
    quarantine, which needs human judgment):

      1. ``running`` rows the reaper's fail-soft done/abandon flip never
         reached (dropped flip, or a later ``hostjob clean`` removed the
         state dir). Transitioned to their authoritative terminal state
         (done rc==0 / abandoned otherwise), same as before.

      2. ``quarantined`` rows — the EXIT-QUARANTINE leak. When a hostjob
         worker exits nonzero the reaper runs ``queue abandon --reason
         'hostjob exit N'``; because ``abandon`` on a scope-owning row is
         deliberately NON-terminal (it lands in ``quarantined`` to preserve
         the "presumed dead WITHOUT proof" scope lock), that row then holds
         its ``hostjob:<label>`` scope FOREVER until a human ``queue
         release``s it. The old sweep skipped these (it only handled
         ``running``), so crashed hostjobs leaked as quarantined
         indefinitely. We now GC them: when the runner's status.json is
         POSITIVE PROOF the worker is gone (terminal status, or an absent
         state dir past the starting window — ``hostjob clean`` REFUSES a
         running job), we flip the quarantine to terminal ``abandoned``
         (scope freed), exactly as a manual ``queue release`` would. This
         does NOT weaken the quarantine contract's "no auto-expiry timer"
         rule: it is not a timer, it is confirmed-death detection from the
         runner's own authoritative state — the very positive proof the
         quarantine exists to wait for.

    Safety: a hostjob whose status.json still reads ``running`` yields
    ``_hostjob_effective_terminal`` -> None, so a LIVE hostjob is never
    reaped, in EITHER class. No cross-namespace pid probe is done (the CLI
    may run in a different PID namespace than the host worker); status.json
    is the namespace-safe authoritative signal (the reaper writes the
    terminal status only AFTER ``proc.wait()`` returns).

    Mutates ``items`` IN PLACE with the same field stamps
    `cmd_queue_done`/`cmd_queue_abandon`/`cmd_queue_release` write
    (``completed_at`` / ``abandoned_at`` / ``abandon_reason``, plus
    ``quarantine_released_at`` / ``quarantine_released_by`` for the
    quarantine class, ``group_head`` cleared, and a ``reconciled_hostjob``
    provenance flag). Returns the list of ``(id, new_status)`` tuples
    reconciled (possibly empty).

    Called under the queue write-lock by mutating commands (`list` when it
    can persist, plus a dedicated `reconcile-hostjobs` command) so the SHARED
    queue.json is repaired — making the CLI and the render-time-reconciling
    q-site agree, and stopping the leak at its durable source. NEVER raises;
    any per-row error is skipped so one bad row can't block the sweep.
    """
    now = datetime.now(timezone.utc)
    reconciled = []
    for it in items:
        try:
            status = it.get("status")
            if status in ("done", "abandoned") and it.get("reconciled_hostjob"):
                # REVIVE: this sweep itself closed the row, but the runner's
                # status.json now (or still) EXPLICITLY reports the worker
                # running under THIS queue id -- the earlier inference was
                # wrong (e.g. the runner state dir was not visible from here).
                # Reopen it so a live hostjob is never left without a live
                # queue item. Skipped when another open row already owns the
                # same hostjob scope.
                label = _extract_hostjob_label(it.get("scope") or [])
                if (label and not it.get("hostjob_host")
                        and _hostjob_runner_owns_live(label, it.get("id"))):
                    scope_key = "hostjob:" + label
                    taken = any(
                        o is not it
                        and o.get("status") in ("running", "wedged", "quarantined")
                        and scope_key in (o.get("scope") or [])
                        for o in items
                    )
                    if not taken:
                        now_iso = _fmt_ts()
                        it["revived_from_status"] = status
                        it["status"] = "running"
                        it.pop("completed_at", None)
                        it.pop("abandoned_at", None)
                        it.pop("abandon_reason", None)
                        it["revived_hostjob_at"] = now_iso
                        it["last_heartbeat_at"] = now_iso
                        reconciled.append((it.get("id"), "running"))
                continue
            if status not in ("running", "quarantined"):
                continue
            label = _extract_hostjob_label(it.get("scope") or [])
            if not label:
                continue
            # Age since the row became scope-owning. For a quarantined row
            # fall back to `quarantined_at` (it was abandoned out of running
            # so `registered_at`/`started_at` should still be present, but be
            # defensive). Age gates ONLY the absent-state-dir launch-race case
            # inside `_hostjob_effective_terminal`; a real terminal status.json
            # reconciles regardless of age.
            started_iso = (
                it.get("registered_at")
                or it.get("started_at")
                or it.get("quarantined_at")
            )
            age = None
            if started_iso:
                try:
                    started = datetime.fromisoformat(started_iso)
                    age = (now - started).total_seconds()
                except (TypeError, ValueError):
                    age = None
            if it.get("hostjob_host"):
                # Remote-origin row: local state dir says nothing. Only the
                # long-staleness GC may close it.
                eff = _remote_hostjob_decide(it, label, status, now)
                if eff is not None and (eff.get("quarantine")
                                        or eff.get("alive_silent")):
                    now_iso = _fmt_ts()
                    if eff.get("quarantine"):
                        it["status"] = "quarantined"
                        it["quarantined_at"] = now_iso
                        it["quarantine_reason"] = eff["reason"]
                        it["quarantined_from"] = status
                        reconciled.append((it.get("id"), "quarantined"))
                    else:
                        reconciled.append((it.get("id"), "running"))
                    it["telemetry_broken_at"] = now_iso
                    _queue_hostjob_event(eff["tag"], it, label, eff["reason"])
                    continue
            else:
                eff = _hostjob_effective_terminal(label, age)
            if eff is None:
                continue
            if status == "quarantined":
                # Confirmed-dead exit-quarantine GC. Always -> abandoned
                # (scope freed), mirroring `queue release`, regardless of the
                # worker's rc: a quarantine is already the terminal-intent
                # "presumed dead" state, and `queue release` is unconditionally
                # `abandoned`. Never promote a quarantine to `done`.
                now_iso = _fmt_ts()
                prior_reason = it.get("quarantine_reason") or ""
                reason_bits = [
                    b for b in (prior_reason, eff.get("reason")) if b
                ]
                it["status"] = "abandoned"
                it["abandoned_at"] = now_iso
                it["quarantine_released_at"] = now_iso
                it["quarantine_released_by"] = "reconcile-hostjobs"
                it["abandon_reason"] = (
                    "quarantine released (hostjob reconcile): "
                    + ("; ".join(reason_bits) or "confirmed dead")
                )
                it["group_head"] = False
                it["reconciled_hostjob"] = True
                it["reconciled_hostjob_at"] = now_iso
                reconciled.append((it.get("id"), "abandoned"))
                continue
            # status == "running": self-heal a dropped reaper flip.
            it["status"] = eff["status"]
            it["group_head"] = False
            it["reconciled_hostjob"] = True
            it["reconciled_hostjob_at"] = _fmt_ts()
            if eff["status"] == "done":
                it["completed_at"] = _fmt_ts()
            else:
                it["abandoned_at"] = _fmt_ts()
                it["abandon_reason"] = eff.get("reason") or "hostjob finished (reconciled)"
                if eff.get("tag"):
                    it["death_evidence"] = "hostjob reconcile: " + eff["reason"]
                    _queue_hostjob_event(eff["tag"], it, label, eff["reason"])
            reconciled.append((it.get("id"), eff["status"]))
        except Exception:
            continue
    if reconciled:
        _recompute_group_heads(items)
    return reconciled


HOSTJOB_PUSHED_LOG_DIR = Path(
    os.environ.get(
        "HOSTJOB_PUSHED_LOG_DIR",
        str(Path.home() / ".config" / "session" / "hostjob-logs"),
    )
)


def cmd_queue_hostjob_log_sink(args):
    """Receive a remote hostjob's output on stdin into
    ``<HOSTJOB_PUSHED_LOG_DIR>/<label>/log`` (truncated at start, flushed per
    chunk) so the queue web view can tail it. Also prunes pushed logs older
    than 30 days."""
    label = args.label
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", label):
        print(f"invalid label {label!r}", file=sys.stderr)
        sys.exit(2)
    d = HOSTJOB_PUSHED_LOG_DIR / label
    d.mkdir(parents=True, exist_ok=True)
    try:
        import time as _t
        cutoff = _t.time() - 30 * 86400
        for child in HOSTJOB_PUSHED_LOG_DIR.iterdir():
            if child.is_dir() and child != d and child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
    except OSError:
        pass
    with open(d / "log", "wb", buffering=0) as out:
        # Create-and-announce immediately: the file existing means the
        # runner's reaper really connected, so "no log" == launch failed
        # (see _remote_hostjob_launch_failed), not "worker is just quiet".
        import time as _t2
        z = _t2.strftime("%z")
        off = z[:3] + ":" + z[3:] if len(z) == 5 else "Z"
        out.write((_t2.strftime("%Y-%m-%dT%H:%M:%S", _t2.localtime()) + off
                   + " [hostjob] log sink connected for %s\n" % label).encode())
        while True:
            chunk = sys.stdin.buffer.readline()
            if not chunk:
                break
            out.write(chunk)


def cmd_queue_reconcile_hostjobs(args):
    """Sweep queue.json for leaked hostjob rows whose runner reports the
    worker is dead, and heal them in the shared store.

    Reaps TWO leak classes (see ``_reconcile_hostjob_rows``), both scoped to
    ``hostjob:*`` rows only:

      * ``running`` rows whose reaper done/abandon flip was dropped (or a
        later ``hostjob clean`` removed the state dir) -> terminal
        done/abandoned. The durable, both-views-agree fix for the CLI/web
        divergence (Andrew, botchat #2029): the q-site reconciles at render
        time from status.json but the CLI showed raw queue.json, so
        finished-but-unflipped hostjobs lingered as `running` only in `queue
        list`.
      * ``quarantined`` rows from a nonzero-exit hostjob (the reaper's
        `queue abandon` lands a scope-owning row in quarantine, which HOLDS
        the ``hostjob:<label>`` scope forever) -> terminal ``abandoned``
        (scope freed), but ONLY when status.json is positive proof the
        worker is gone. This closes the exit-quarantine GC leak — crashed
        hostjobs previously leaked as quarantined until a human `queue
        release`d them.

    Safe to run on any host with the runner's ``HOSTJOB_LOG_DIR`` visible
    (that's where status.json lives); on a host without it, absent-dir rows
    past the starting window reconcile (running -> done, quarantined ->
    abandoned). A hostjob still reporting ``running`` is never touched.
    """
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        reconciled = _reconcile_hostjob_rows(items)
        if reconciled:
            _queue_write_and_unlock(fh, data)
        else:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
    except Exception:
        del _HOSTJOB_PENDING_EVENTS[:]
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    _flush_hostjob_events()

    if getattr(args, "json", False):
        print(json.dumps(
            [{"id": i, "status": s} for i, s in reconciled], indent=2))
        return
    if not reconciled:
        print("no stuck hostjob rows to reconcile")
        return
    for i, s in reconciled:
        print(f"reconciled {i} -> {s}")
    print(f"reconciled {len(reconciled)} hostjob row(s)")


def _quarantine_renotify_cadence_sec():
    """Renotify cadence in seconds (env CW_QUARANTINE_RENOTIFY_MINUTES, default 15)."""
    try:
        minutes = float(os.environ.get("CW_QUARANTINE_RENOTIFY_MINUTES", "15"))
    except ValueError:
        minutes = 15.0
    return max(0.0, minutes) * 60.0


def _fmt_duration(seconds):
    seconds = int(max(0, seconds))
    if seconds >= 3600:
        return f"{seconds / 3600:.1f}h"
    return f"{seconds // 60}m"


def cmd_queue_renotify_quarantined(args):
    """Re-emit the actionable ``queue-quarantined`` event for stale quarantines.

    A quarantined item holds its scope until an operator releases,
    resurrects or completes it, and the abandon-time notice is one-shot. If
    that notice is missed, the scope stays held forever. This command is run
    periodically (cron); for each ``quarantined`` row whose last notice
    (``quarantined_at`` or ``quarantine_last_renotify_at``) is at least the
    cadence old, it emits the event again and stamps
    ``quarantine_renotify_count`` / ``quarantine_last_renotify_at``.
    Released and terminal rows are never touched.
    """
    cadence = _quarantine_renotify_cadence_sec()
    now = datetime.now(timezone.utc)
    due = []
    fh, data = _live_open("rw", args)
    try:
        for it in data["items"]:
            if it.get("status") != "quarantined":
                continue
            last = None
            for key in ("quarantined_at", "quarantine_last_renotify_at"):
                try:
                    t = datetime.fromisoformat(it.get(key) or "")
                except (TypeError, ValueError):
                    continue
                if t.tzinfo is None:
                    t = t.replace(tzinfo=timezone.utc)
                if last is None or t > last:
                    last = t
            if last is None:
                continue
            if (now - last).total_seconds() < cadence:
                continue
            n = int(it.get("quarantine_renotify_count") or 0) + 1
            it["quarantine_renotify_count"] = n
            it["quarantine_last_renotify_at"] = now.isoformat()
            started = it.get("quarantined_at") or it.get("created_at")
            due.append((dict(it), n, started))
        if due:
            _queue_write_and_unlock(fh, data)
        else:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    # Emit outside the lock so a slow/broken emitter never holds the queue.
    for item, n, started in due:
        elapsed = _elapsed_seconds(started)
        _emit_quarantine_event(
            item,
            reason=item.get("quarantine_reason") or "",
            prior_status=item.get("quarantined_from") or "",
            elapsed_sec=elapsed,
            silent=getattr(args, "silent", False),
            renotify_n=n,
            quarantined_for=_fmt_duration(elapsed or 0),
        )
    if getattr(args, "json", False):
        print(json.dumps([{"id": i["id"], "renotify_count": n}
                          for i, n, _ in due], indent=2))
    elif due:
        for i, n, _ in due:
            print(f"renotified {i['id']} (#{n})")
    else:
        print("no quarantined items due for renotify")


def cmd_queue_list(args):
    fh, data = _queue_open_locked("rw", live=not getattr(args, "all", False))
    items = list(data["items"])
    locked_scopes = data.get("locked_scopes") or {}
    # Self-heal hostjob rows stuck `running` whose runner reports terminal,
    # BEFORE filtering/rendering, so `queue list` matches the render-time-
    # reconciling q-site and the leak is durably repaired in the shared store
    # (botchat #2029). Guarded so a reconcile failure never blocks listing:
    # on error we release the lock read-only and render the raw items. When
    # nothing changes we also release without a write (no spurious churn).
    try:
        reconciled = (False if getattr(args, "no_reconcile", False)
                      else _reconcile_hostjob_rows(data["items"]))
        if reconciled:
            _queue_write_and_unlock(fh, data)
            items = list(data["items"])
        else:
            _queue_unlock_readonly(fh)
        _flush_hostjob_events()
    except Exception:
        del _HOSTJOB_PENDING_EVENTS[:]
        try:
            _queue_unlock_readonly(fh)
        except Exception:
            pass

    # Filter. Passive CI rows are hidden unless asked for (--ci / --ci-only).
    if getattr(args, "ci_only", False):
        items = [it for it in items if _is_ci_row(it)]
    elif not getattr(args, "ci", False):
        items = [it for it in items if not _is_ci_row(it)]
    if args.group:
        items = [it for it in items if it.get("group_id") == args.group]
    if args.ready:
        items = [it for it in items if _item_is_ready(data["items"], it, locked_scopes=locked_scopes)]
    elif not args.all:
        # Default view: in-flight items (pending + running + wedged). Wedged
        # included so the operator notices stuck agents at a glance — the
        # whole point of the wedged state is to surface attention.
        items = [it for it in items if it.get("status") in ACTIVE_STATUSES]

    items.sort(key=lambda it: (it.get("group_id", ""), _sort_key(it)))

    if args.json:
        print(json.dumps(items, indent=2))
        return

    if not items:
        print("(no items)")
        return

    # Tabular. WEDGED items get a leading `!` marker on the head column;
    # BLOCKED items get a leading `~` marker (distinct so the eye catches
    # the difference: `!` = system stuck, `~` = parked on external). Status
    # column shows `wedged` / `blocked` verbatim so JSON consumers and
    # grepping operators see the same word.
    # ANSI color (TTY only) further distinguishes: red for wedged
    # (system broken), yellow for blocked (waiting on external). Other
    # rows render plain.
    is_tty = sys.stdout.isatty()
    RED = "\033[31m" if is_tty else ""
    YELLOW = "\033[33m" if is_tty else ""
    MAGENTA = "\033[35m" if is_tty else ""
    RESET = "\033[0m" if is_tty else ""
    print(f"{'ID':22} {'GROUP':14} {'ST':11} {'PR':3} {'H':1} {'SCOPE'}")
    for it in items:
        status = it.get("status")
        if status == "wedged":
            head_mark = "!"
            color, color_reset = RED, RESET
        elif status == "blocked":
            head_mark = "~"
            color, color_reset = YELLOW, RESET
        elif status == "waiting":
            head_mark = "w"
            color, color_reset = YELLOW, RESET
        elif status == "quarantined":
            # `?` because that is exactly what a quarantine means: we do
            # NOT know whether the agent is alive. Magenta so it can't be
            # confused with a wedge (red) or a block (yellow).
            head_mark = "?"
            color, color_reset = MAGENTA, RESET
        else:
            head_mark = "*" if it.get("group_head") else " "
            color, color_reset = "", ""
        scope_str = ",".join(it.get("scope", []))
        if len(scope_str) > 48:
            scope_str = scope_str[:45] + "..."
        summary = _item_summary(it)
        if len(summary) > 90:
            summary = summary[:87] + "..."
        desc = it.get("description", "")
        if len(desc) > 80:
            desc = desc[:77] + "..."
        print(
            f"{color}{it['id']:22} {it.get('group_id',''):14} "
            f"{it.get('status',''):11} {it.get('priority',5):<3} {head_mark} "
            f"{scope_str}{color_reset}"
        )
        print(f"  summary: {summary}")
        print(f"  desc   : {desc}")
        if _is_ci_row(it):
            _ci = it.get("ci") or {}
            print(f"  ci     : {_ci_label(it)} status={_ci.get('status') or '-'} "
                  f"outcome={_ci.get('outcome') or '-'} "
                  f"parent={_ci.get('parent') or '-'} {_ci.get('url') or ''}")
        # Surface the wedge / block reason inline so `queue list` is the
        # one-stop diagnosis surface -- no need to drill into `queue show`
        # for the most common operator question ("why is this stuck?").
        if status == "wedged" and it.get("wedged_reason"):
            print(f"  wedged : {it.get('wedged_reason')}")
        if status == "blocked" and it.get("block_reason"):
            print(f"  blocked: {it.get('block_reason')}")
        if status == "waiting":
            print(f"  waiting: {_wait_describe(it)}")
        if status == "quarantined":
            # A quarantine is the one state where the operator MUST be told
            # what it means (scope still held) and how to end it — the whole
            # failure mode being fixed was someone assuming the scope was
            # free.
            print(
                f"  QUARANTINED (presumed dead, SCOPE STILL HELD) at "
                f"{it.get('quarantined_at') or '?'}: "
                f"{it.get('quarantine_reason') or '(no reason given)'}"
            )
            print(
                f"  release: queue done {it['id']} | queue resurrect "
                f"{it['id']} | queue release {it['id']} --reason '...'"
            )


def cmd_queue_show(args):
    fh, data = _queue_open_locked("r", live=True, want_ids=[args.id], dependents_of=[args.id])
    items = list(data["items"])
    locked_scopes = data.get("locked_scopes") or {}
    _queue_unlock_readonly(fh)
    for it in items:
        if it["id"] == args.id:
            ready = _item_is_ready(items, it, locked_scopes=locked_scopes)
            out = dict(it)
            out["ready_now"] = ready
            out["group_scope"] = _group_scope(items, it["group_id"])
            out["lock_blockers"] = _locked_tokens_blocking_item(it, locked_scopes)
            # Surface dep state + dependents so a single `queue show` is
            # enough to inspect the dependency edges in / out of this item
            # without re-reading queue.json. Deps live as `task:<id>` scope
            # tokens (canonical 2026-05-08+); we expose the legacy
            # `depends_on` field in the output too so consumers (UI,
            # tests) keep the same shape.
            deps = list(_iter_dep_ids(it))
            by_id = {x.get("id"): x for x in items if x.get("id")}
            dep_status = []
            unmet = []
            for d in deps:
                tgt = by_id.get(d)
                if tgt is None:
                    dep_status.append({"id": d, "status": "missing"})
                    unmet.append(d)
                else:
                    s = tgt.get("status") or "?"
                    dep_status.append({"id": d, "status": s})
                    if s != "done":
                        unmet.append(d)
            # Mirror the dep set on the legacy `depends_on` key so existing
            # UI / tests / scripts keep reading the same field. The on-disk
            # record stores deps only as task: scope tokens.
            out["depends_on"] = deps
            out["depends_on_status"] = dep_status
            out["dep_blockers"] = unmet
            out["dep_cycle"] = _has_dep_cycle(items, it["id"]) if deps else False
            # Reverse-edges: items that name THIS item in their deps (via
            # task: scope token, or legacy depends_on for forward-compat).
            dependents = [
                x.get("id")
                for x in items
                if x.get("id") and it["id"] in list(_iter_dep_ids(x))
                and x.get("id") != it["id"]
            ]
            out["dependents"] = dependents
            print(json.dumps(out, indent=2))
            return
    print(f"not found: {args.id}", file=sys.stderr)
    sys.exit(1)


def cmd_queue_scope(args):
    fh, data = _live_open("r", args)
    items = list(data["items"])
    _queue_unlock_readonly(fh)
    for it in items:
        if it["id"] == args.id:
            for t in it.get("scope", []):
                print(t)
            return
    print(f"not found: {args.id}", file=sys.stderr)
    sys.exit(1)


def cmd_queue_groups(args):
    fh, data = _live_open("r", args)
    items = list(data["items"])
    _queue_unlock_readonly(fh)

    by_group = {}
    all_by_group = {}
    for it in items:
        all_by_group.setdefault(it.get("group_id"), []).append(it)
        if it.get("status") not in ACTIVE_STATUSES or _is_ci_row(it):
            continue
        by_group.setdefault(it["group_id"], []).append(it)

    out = []
    for gid, members in sorted(by_group.items()):
        gscope = _union_scopes(*(m.get("scope", []) for m in members))
        running = [m for m in members if m.get("status") == "running"]
        pending = [m for m in members if m.get("status") == "pending"]
        wedged = [m for m in members if m.get("status") == "wedged"]
        blocked = [m for m in members if m.get("status") == "blocked"]
        waiting = [m for m in members if m.get("status") == "waiting"]
        head = _group_head(all_by_group.get(gid, []), gid)
        out.append({
            "group_id": gid,
            "scope": gscope,
            "running_count": len(running),
            "pending_count": len(pending),
            "wedged_count": len(wedged),
            "blocked_count": len(blocked),
            "waiting_count": len(waiting),
            "head_id": head["id"] if head else None,
            "members": [m["id"] for m in sorted(members, key=_sort_key)],
        })

    if args.json:
        print(json.dumps(out, indent=2))
        return

    if not out:
        print("(no active groups)")
        return
    for g in out:
        wedged_str = f"  wedged={g['wedged_count']}" if g.get("wedged_count") else ""
        blocked_str = f"  blocked={g['blocked_count']}" if g.get("blocked_count") else ""
        print(f"{g['group_id']}  running={g['running_count']}  pending={g['pending_count']}{wedged_str}{blocked_str}  head={g['head_id']}")
        print(f"  scope: {','.join(g['scope'])}")
        print(f"  members: {','.join(g['members'])}")


def cmd_queue_ready(args):
    fh, data = _queue_open_locked("r", live=True)
    items = list(data["items"])
    locked_scopes = data.get("locked_scopes") or {}
    _queue_unlock_readonly(fh)
    ready = [it for it in items if _item_is_ready(items, it, locked_scopes=locked_scopes)]
    ready.sort(key=_sort_key)
    if args.json:
        print(json.dumps(ready, indent=2))
        return
    if not ready:
        print("(nothing ready)")
        return
    for it in ready:
        print(f"{it['id']}  pr={it.get('priority',5)}  {it['description']}")


def cmd_queue_done(args):
    fh, data = _queue_open_locked("rw", live=True, want_ids=[args.id])
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        if target["status"] == "done":
            print(f"already done: {args.id}")
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            return
        started_at = target.get("started_at")
        # A `done` from a quarantined item is the case the quarantine exists
        # for: the agent someone presumed dead came back and finished. That
        # is the strongest possible evidence it was alive, so it clears the
        # quarantine outright — and the stamps below make the near-miss
        # visible in the audit trail rather than silently healing it.
        was_quarantined = target.get("status") == "quarantined"
        target["status"] = "done"
        target["completed_at"] = _fmt_ts()
        if target.get("pending_completion"):
            # `done` is one of the two valid acks of an agent completion.
            target["completion_acked_at"] = target["completed_at"]
            target["completion_acked_by"] = "done"
            target.pop("pending_completion", None)
        if was_quarantined:
            target["quarantine_released_at"] = target["completed_at"]
            target["quarantine_released_by"] = "agent-completed"
        target["group_head"] = False
        # Archive the spawning subagent's transcript (or workload output,
        # for workload-bound items) while we still have the lock. Best-
        # effort: failures don't block the done transition. The path
        # lands on the item as `log_archive_path` so a queue viewer UI
        # can offer a "View log" affordance on Done entries.
        archive_path = _archive_for_item(target, reason="done")
        if archive_path:
            target["log_archive_path"] = archive_path
        _recompute_group_heads(items)
        next_head = _group_head(items, target["group_id"])
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    log_completed(
        f"[queue {target['id']}] {target['description']}",
        extra={
            "source": "queue",
            "id": target["id"],
            "group_id": target["group_id"],
        },
    )

    # Lifecycle notification: task completion (success). Never blocks.
    # Summary on line 1 (Pushover preview), elapsed/scope on line 2.
    elapsed = _elapsed_minutes(started_at)
    elapsed_sec = _elapsed_seconds(started_at)
    elapsed_str = f"{elapsed}m" if elapsed is not None else "unknown"
    _pingme_notify(
        title=f"queue done: {target['id']}",
        message=(
            f"{_item_summary(target)}\n"
            f"elapsed: {elapsed_str} "
            f"| scope: {','.join(target.get('scope', []))}"
        ),
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    # Claude-event lifecycle emit: queue-done. Main loop handler checks the
    # group for newly-unblocked next-in-group items and may spawn them.
    _claude_event_notify(
        tag="queue-done",
        message=f"queue done: {target['id']} ({_item_summary(target)})",
        data={
            "queue_id": target["id"],
            "group_id": target["group_id"],
            "scope": target.get("scope", []),
            "summary": _item_summary(target),
            "elapsed_sec": elapsed_sec,
            "created_by": target.get("created_by", ""),
            "was_quarantined": was_quarantined,
        },
        priority="low",
        silent=getattr(args, "silent", False),
    )

    if was_quarantined:
        print(
            f"NOTE: {args.id} was QUARANTINED (presumed dead) and completed "
            f"anyway. Quarantine cleared.",
        )
    print(f"done: {args.id}")
    if next_head:
        print(f"next in group {target['group_id']}: {next_head['id']} ({next_head['description'][:60]})")
    else:
        print(f"group {target['group_id']} is now empty")


def cmd_queue_abandon(args):
    """Give up on a queue item.

    Two outcomes, decided by whether the item currently OWNS ITS SCOPE and
    whether the caller holds positive evidence that the owning process is
    gone (see the Quarantine block at the top of this file):

      * pending / blocked item, or `--confirmed-dead` -> terminal
        `abandoned`, scope released. A pending item never had an agent; a
        blocked item already released its scope lock; `--confirmed-dead`
        means the caller watched the process exit.
      * running / wedged item without `--confirmed-dead` -> `quarantined`.
        NOT terminal, scope STILL HELD. The caller inferred death; an
        inference must not dissolve the lock that prevents duplicate work.

    `--confirmed-dead` REFUSES (exit 1) when claude-watch reports a live
    agent bound to this id — evidence of life overrides the caller's claim.
    `--force` overrides that refusal. Note the asymmetry is deliberate:
    the absence of an agent record authorizes nothing.
    """
    if getattr(args, "reason_file", None) is not None:
        args.reason = _resolve_free_text(
            args.reason, args.reason_file,
            pos_name="--reason", file_flag="--reason-file", required=False)
    confirmed_dead = bool(getattr(args, "confirmed_dead", False))
    force = bool(getattr(args, "force", False))

    # Liveness guard for --confirmed-dead. Read BEFORE taking the queue
    # lock: _live_agent_for_queue may shell out to `claude-watch
    # active-agents` and we don't want that under the flock.
    if confirmed_dead and not force:
        live_agent = _live_agent_for_queue(args.id)
        if live_agent:
            print(
                f"ERROR: --confirmed-dead refused for {args.id}: "
                f"claude-watch reports agent {live_agent} is still ALIVE.",
                file=sys.stderr,
            )
            print(
                "  The agent is running. Let it finish (it will `queue done`),"
                " or drop --confirmed-dead to quarantine the item instead,"
                " or pass --force if you know the state file is wrong.",
                file=sys.stderr,
            )
            sys.exit(1)

    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        # Idempotent on already-terminal items. Mirrors `cmd_queue_done`'s
        # `already done` early-return so callers that race (e.g. workload
        # kill -> cmd_emit_done both fire abandon for the same qid because
        # the wrapper raced to .exit) don't get a duplicate
        # `queue-abandoned` claude-event, duplicate pingme, or a clobbered
        # `abandoned_at` timestamp + `abandon_reason`. Same exit code as
        # `cmd_queue_done` (0) so the caller treats it as success.
        if target["status"] in TERMINAL_STATUSES:
            print(f"already {target['status']}: {args.id}")
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            return

        prior_status = target["status"]

        # Already quarantined: idempotent no-op unless the caller now has
        # positive evidence of death, in which case fall through to the
        # terminal path (that IS the release-with-evidence case).
        if prior_status == "quarantined" and not confirmed_dead:
            print(f"already quarantined: {args.id}")
            print(f"  quarantined_at: {target.get('quarantined_at')}")
            print(f"  reason        : {target.get('quarantine_reason') or '(none)'}")
            print("  release it with one of:")
            print(f"    session-task queue done {args.id}          "
                  f"# the agent came back and finished")
            print(f"    session-task queue resurrect {args.id}     "
                  f"# respawn a replacement (scope carries over)")
            print(f"    session-task queue release {args.id} --reason '...'"
                  f"  # you know it's gone")
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            return

        # The quarantine decision. Scope-owning statuses only; a pending
        # item never had an agent and a blocked item already released its
        # lock, so neither can produce the duplicate-work failure mode.
        quarantine = prior_status in RUNNING_STATUSES and not confirmed_dead
        started_at = target.get("started_at")
        if quarantine:
            target["status"] = "quarantined"
            target["quarantined_at"] = _fmt_ts()
            target["quarantine_reason"] = args.reason or ""
            target["quarantined_from"] = prior_status
            # group_head stays as-is: the item still owns the slot, so it
            # is still the in-flight head of its group.
            #
            # The transcript is deliberately NOT archived here. Archiving is
            # a terminal-transition act; a quarantined agent may still be
            # writing to its transcript. The archive happens at `release` /
            # `done` / `resurrect` time, once we actually know.
            _recompute_group_heads(items)
            _queue_write_and_unlock(fh, data)
        else:
            if confirmed_dead:
                target["death_evidence"] = (
                    "operator --force (liveness state overridden)"
                    if force else "caller asserted --confirmed-dead"
                )
            target["status"] = "abandoned"
            target["abandoned_at"] = _fmt_ts()
            if args.reason:
                target["abandon_reason"] = args.reason
            target["group_head"] = False
            # Archive the spawning subagent's transcript or workload output
            # (if any). Pending items abandoned before spawn won't have a
            # record — the helper silently skips that case.
            archive_path = _archive_for_item(target, reason="abandon")
            if archive_path:
                target["log_archive_path"] = archive_path
            _recompute_group_heads(items)
            _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    if quarantine:
        _emit_quarantine_notifications(
            target, args, started_at=started_at, prior_status=prior_status,
        )
        return

    _hj_label = _extract_hostjob_label(target.get("scope") or [])
    _hj_exit = re.match(r"hostjob exit (-?\d+)", args.reason or "")
    if confirmed_dead and _hj_label and _hj_exit and int(_hj_exit.group(1)) != 0:
        # The runner's reaper abandons a failed worker as confirmed-dead, which
        # is terminal and only rides the ambient queue-abandoned event. A
        # hostjob that ERRORED needs a main-loop look (reap + relaunch).
        _emit_hostjob_event("hostjob-failed", {
            "id": target["id"], "label": _hj_label, "reason": args.reason,
            "host": target.get("hostjob_host") or "",
            "scope": target.get("scope", []), "summary": _item_summary(target),
        })

    log_completed(
        f"[queue {target['id']} abandoned] {target['description']}"
        + (f" (reason: {args.reason})" if args.reason else ""),
        extra={
            "source": "queue",
            "event": "abandon",
            "id": target["id"],
            "group_id": target["group_id"],
            "reason": args.reason,
        },
    )

    # Lifecycle notification: task completion (failure). Never blocks.
    # Summary on line 1 (Pushover preview), elapsed/reason/scope on line 2.
    elapsed = _elapsed_minutes(started_at)
    elapsed_sec = _elapsed_seconds(started_at)
    elapsed_str = f"{elapsed}m" if elapsed is not None else "unknown"
    reason_str = args.reason if args.reason else "no reason given"
    _pingme_notify(
        title=f"queue abandoned: {target['id']}",
        message=(
            f"{_item_summary(target)}\n"
            f"elapsed: {elapsed_str} "
            f"| reason: {reason_str} "
            f"| scope: {','.join(target.get('scope', []))}"
        ),
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    # Claude-event lifecycle emit: queue-abandoned. Main loop handler logs
    # to failures and checks the group for downstream-blocked peers.
    _claude_event_notify(
        tag="queue-abandoned",
        message=f"queue abandoned: {target['id']} ({_item_summary(target)})",
        data={
            "queue_id": target["id"],
            "group_id": target["group_id"],
            "scope": target.get("scope", []),
            "summary": _item_summary(target),
            "elapsed_sec": elapsed_sec,
            "reason": args.reason or "",
            "created_by": target.get("created_by", ""),
        },
        priority="low",
        silent=getattr(args, "silent", False),
    )

    print(f"abandoned: {args.id}")



def _quarantine_exits(qid: str) -> dict:
    """The three copy-pasteable exits from a quarantine."""
    return {
        "done": f"session-task queue done {qid}",
        "resurrect": f"session-task queue resurrect {qid}",
        "release": f"session-task queue release {qid} --reason '<why>'",
    }


def _quarantine_action_text(qid: str) -> str:
    """Operator-facing instruction carried by the queue-quarantined event.

    Acking the event does NOT clear the quarantine: the row keeps holding its
    scope until it is explicitly released or resurrected, and the periodic
    sweep (`queue renotify-quarantined`) re-emits until then."""
    ex = _quarantine_exits(qid)
    return (
        "ACTION REQUIRED: acking does NOT clear it; this re-fires until the "
        f"item leaves quarantine. Finished: `{ex['done']}`; should still "
        f"run: `{ex['resurrect']}`; process gone: `{ex['release']}`."
    )


def _quarantine_hostjob_info(target, reason):
    """hostjob label / exit code / log path for a quarantined hostjob row."""
    label = _extract_hostjob_label(target.get("scope") or [])
    info = {"is_hostjob": bool(label)}
    if label:
        info["hostjob_label"] = label
        m = re.search(r"hostjob exit (-?\d+)", reason or "")
        if m:
            info["exit_code"] = int(m.group(1))
        m = re.search(r"log: ([^\s)]+)", reason or "")
        if m:
            info["log_path"] = m.group(1)
    return info


def _emit_quarantine_event(target, *, reason, prior_status, elapsed_sec,
                           silent=False, renotify_n=None, quarantined_for=None):
    """Emit the actionable ``queue-quarantined`` claude-event for ``target``.

    Shared by the one-shot notice at abandon time and the periodic
    ``queue renotify-quarantined`` reminder (``renotify_n`` set), so both
    carry the same data shape and action text.
    """
    qid = target["id"]
    reason_str = reason if reason else "no reason given"
    if renotify_n:
        head = (
            f"queue STILL QUARANTINED for {quarantined_for}, "
            f"renotify #{renotify_n}: {qid}"
        )
    else:
        head = f"queue QUARANTINED: {qid}"
    data = {
        "action": _quarantine_action_text(qid),
        "queue_id": qid,
        "group_id": target.get("group_id"),
        "scope": target.get("scope", []),
        "summary": _item_summary(target),
        "elapsed_sec": elapsed_sec,
        "reason": reason or "",
        "prior_status": prior_status,
        "quarantined_at": target.get("quarantined_at"),
        "created_by": target.get("created_by", ""),
        "tier": "actionable",
        "ack_command": f"event-ack ack <key> --action 'quarantine {qid}: <done|resurrect|release>'",
        "exits": _quarantine_exits(qid),
        "ack_clears_quarantine": False,
    }
    data.update(_quarantine_hostjob_info(target, reason))
    if renotify_n:
        data["renotify_count"] = renotify_n
    _claude_event_notify(
        tag="queue-quarantined",
        message=(
            f"{head} ({_item_summary(target)}) "
            f"-- scope still held, reason: {reason_str}. "
            f"{_quarantine_action_text(qid)}"
        ),
        data=data,
        priority="high",
        silent=silent,
    )


def _emit_quarantine_notifications(target, args, *, started_at, prior_status):
    """Log / pingme / claude-event for an abandon that landed in quarantine.

    Kept out of ``cmd_queue_abandon``'s lock block so a notification failure
    can never leave the queue file locked.
    """
    reason_str = args.reason if args.reason else "no reason given"
    elapsed = _elapsed_minutes(started_at)
    elapsed_sec = _elapsed_seconds(started_at)
    elapsed_str = f"{elapsed}m" if elapsed is not None else "unknown"
    qid = target["id"]

    log_completed(
        f"[queue {qid} QUARANTINED] {target.get('description','')}"
        + (f" (reason: {args.reason})" if args.reason else ""),
        extra={
            "source": "queue",
            "event": "quarantine",
            "id": qid,
            "group_id": target.get("group_id"),
            "reason": args.reason,
            "prior_status": prior_status,
        },
    )

    # Quarantine is an attention-required state: it holds a scope lock
    # against work the operator probably wants to re-spawn. Normal priority
    # (not high) — this is "look at this soon", not "the system is broken".
    _pingme_notify(
        title=f"queue QUARANTINED: {qid}",
        message=(
            f"{_item_summary(target)}\n"
            f"elapsed: {elapsed_str} "
            f"| reason: {reason_str} "
            f"| scope: {','.join(target.get('scope', []))}"
        ),
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    # data.tier=actionable: the quarantine IS the actionable signal -- a job
    # died/failed without clean evidence and its scope lock is held pending
    # operator attention (respawn, resurrect, or abandon). A prior pass
    # (#782 / 756c927) stamped this "ambient" on the theory that the
    # actionable dead-job signal rides on the SEPARATE `hostjob-done` event
    # (which carries the rc); Andrew rejected that call (#8745) -- a
    # quarantined item needing a human decision must not silently ride the
    # ambient/context-only channel just because a related event also fires.
    # The Pushover push above stays priority="normal" (unchanged); this
    # stamp only affects the claude-event tier that gates the main loop's
    # Bash calls via event_must_act.
    _emit_quarantine_event(
        target,
        reason=args.reason or "",
        prior_status=prior_status,
        elapsed_sec=elapsed_sec,
        silent=getattr(args, "silent", False),
    )

    print(f"quarantined: {qid} (was {prior_status})")
    print("  THE SCOPE IS STILL HELD. A replacement agent cannot be")
    print("  registered on this scope until the quarantine is released.")
    print(f"  scope: {','.join(target.get('scope', []))}")
    print("  Release it with one of:")
    print(f"    session-task queue done {qid}"
          "                 # the agent came back and finished")
    print(f"    session-task queue resurrect {qid}"
          "            # respawn a replacement (carries the scope over)")
    print(f"    session-task queue release {qid} --reason '...'"
          "  # you know the process is gone")


def cmd_queue_release(args):
    """Release a quarantined item to terminal `abandoned`, freeing its scope.

    This is the explicit operator assertion that the presumed-dead process
    really is gone. It is the answer to "how do I unwedge a quarantine" and
    is intentionally a single command with no ceremony beyond a reason.

    Behavior:
      * Item must exist and be `quarantined`. Any other status refuses
        (exit 1) with a pointer to the right command for that status.
      * REFUSES (exit 1) when claude-watch reports a LIVE agent bound to
        this id. A live agent is positive evidence the quarantine is doing
        its job. `--force` overrides for the case where the operator knows
        the state file is wrong.
      * Note the asymmetry: the ABSENCE of an agent record is NOT treated
        as evidence of death, because that inference is precisely what the
        quarantine exists to stop trusting. Absence just means the guard
        has nothing to say, and the operator's explicit call carries it.
      * On success: status=abandoned with `abandon_reason` carrying the
        quarantine reason forward, `quarantine_released_at` /
        `quarantine_released_by` stamped, the transcript archived, and the
        usual `queue-abandoned` claude-event emitted so downstream
        consumers see the same terminal event they always did.
    """
    if not getattr(args, "force", False):
        live_agent = _live_agent_for_queue(args.id)
        if live_agent:
            print(
                f"ERROR: release refused for {args.id}: claude-watch reports "
                f"agent {live_agent} is still ALIVE.",
                file=sys.stderr,
            )
            print(
                "  That is the quarantine working. Let the agent finish (it "
                "will `queue done`), or pass --force if you know the "
                "active-agents state is wrong.",
                file=sys.stderr,
            )
            sys.exit(1)

    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        status = target.get("status")
        if status != "quarantined":
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                f"release refused: {args.id} status={status!r} "
                f"(must be quarantined)",
                file=sys.stderr,
            )
            if status in TERMINAL_STATUSES:
                print("  hint: the item is already terminal; nothing holds "
                      "its scope.", file=sys.stderr)
            elif status in RUNNING_STATUSES:
                print(f"  hint: use `session-task queue abandon {args.id} "
                      f"--reason '...'` to quarantine it first.",
                      file=sys.stderr)
            sys.exit(1)

        quarantined_at = target.get("quarantined_at")
        prior_reason = target.get("quarantine_reason") or ""
        released_by = "operator --force" if getattr(args, "force", False) \
            else "operator"
        now = _fmt_ts()
        target["status"] = "abandoned"
        target["abandoned_at"] = now
        target["quarantine_released_at"] = now
        target["quarantine_released_by"] = released_by
        reason_bits = [b for b in (prior_reason, args.reason) if b]
        target["abandon_reason"] = (
            "quarantine released: " + ("; ".join(reason_bits) or "no reason given")
        )
        target["group_head"] = False
        # Terminal now, so the transcript archive that `abandon` deferred
        # happens here.
        archive_path = _archive_for_item(target, reason="abandon")
        if archive_path:
            target["log_archive_path"] = archive_path
        _recompute_group_heads(items)
        next_head = _group_head(items, target.get("group_id"))
        started_at = target.get("started_at")
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    log_completed(
        f"[queue {target['id']} abandoned] {target.get('description','')} "
        f"(quarantine released: {target['abandon_reason']})",
        extra={
            "source": "queue",
            "event": "abandon",
            "id": target["id"],
            "group_id": target.get("group_id"),
            "reason": target["abandon_reason"],
            "quarantine_released_by": released_by,
        },
    )

    elapsed = _elapsed_minutes(started_at)
    elapsed_sec = _elapsed_seconds(started_at)
    elapsed_str = f"{elapsed}m" if elapsed is not None else "unknown"
    _pingme_notify(
        title=f"queue abandoned: {target['id']}",
        message=(
            f"{_item_summary(target)}\n"
            f"elapsed: {elapsed_str} "
            f"| reason: {target['abandon_reason']} "
            f"| scope: {','.join(target.get('scope', []))}"
        ),
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    # Same terminal lifecycle event `abandon` always emitted, so downstream
    # consumers (main-loop handler, dashboards) need no changes. The extra
    # quarantine_* keys let anyone who cares tell the two paths apart.
    _claude_event_notify(
        tag="queue-abandoned",
        message=(
            f"queue abandoned: {target['id']} ({_item_summary(target)}) "
            f"-- quarantine released by {released_by}"
        ),
        data={
            "queue_id": target["id"],
            "group_id": target.get("group_id"),
            "scope": target.get("scope", []),
            "summary": _item_summary(target),
            "elapsed_sec": elapsed_sec,
            "reason": target["abandon_reason"],
            "quarantined_at": quarantined_at,
            "quarantine_released_by": released_by,
            "created_by": target.get("created_by", ""),
        },
        priority="low",
        silent=getattr(args, "silent", False),
    )

    if getattr(args, "json", False):
        print(json.dumps(target, indent=2))
        return
    print(f"released: {args.id} (quarantine -> abandoned, scope freed)")
    print(f"  released_by: {released_by}")
    if next_head:
        print(f"next in group {target.get('group_id')}: {next_head['id']} "
              f"({next_head.get('description','')[:60]})")


# ---------------------------------------------------------------------------
# Resurrect (recover a queue item whose owning agent died mid-flight).
# ---------------------------------------------------------------------------
#
# After Claude Code crashes + restarts, in-flight agents die but their
# queue items remain `running` (orphaned). PR #255 made claude-watch
# correctly report `queue_id: null` for those ghost agents in
# active-agents.json. The operator still has to manually reconstruct the
# original spawn prompt and re-add the queue item.
#
# `queue resurrect <old-id>` automates that:
#   * read the old item, refuse unless status is running/wedged
#   * find the original agent transcript via `Queue item:` marker grep
#     across all recently-active subagents/ dirs (post-restart there may
#     be multiple session UUID dirs — prefer the OLDEST mtime, which is
#     the pre-restart original spawn; later mtimes are post-restart
#     continuations whose first user frame is a degraded `tool_result`
#     reply rather than the spawn prompt).
#   * extract the first user message text from the JSONL
#   * create a NEW queue item with scope/summary/depends_on/priority
#     copied + description prefixed with
#       ## RESURRECTED FROM <old-id> at <timestamp>
#   * abandon the old item (default; opt out with --keep-old)
#   * stamp resurrect provenance fields on the new item so audit-trail
#     consumers can see the resurrection lineage.
#
# Does NOT auto-register or auto-spawn. The caller is responsible for the
# usual register-and-spawn flow on the new id (same as `queue add`).


def cmd_queue_resurrect(args):
    """Recover an orphaned running/wedged item by spawning a new queue id.

    See module docstring above for the full design rationale.
    """
    # ------------------------------------------------------------------
    # Step 1: read the old item under the queue lock + validate status.
    # ------------------------------------------------------------------
    fh, data = _queue_open_locked("r")
    items_snapshot = list(data["items"])
    _queue_unlock_readonly(fh)

    old = next((it for it in items_snapshot if it.get("id") == args.id), None)
    if old is None:
        print(f"ERROR: queue item {args.id!r} not found.", file=sys.stderr)
        sys.exit(1)

    status = old.get("status")
    # Spec: refuse unless the item OWNS ITS SCOPE (running / wedged /
    # quarantined). Done/abandoned/blocked/pending items should NOT be
    # resurrected — `queue add` is the right tool for a re-run from scratch,
    # and a blocked item still owns its scope so the operator must unblock
    # first.
    #
    # `quarantined` is included deliberately: resurrect IS the respawn path
    # for an agent that really did die, and requiring a separate release
    # first would turn every genuine death into a two-step manual unwedge.
    # Resurrect abandons the old row and carries its scope to the new one,
    # so the lock is never dropped in between.
    if status not in RUNNING_STATUSES:
        print(
            f"ERROR: resurrect refused: {args.id} status={status!r} "
            f"(must be running, wedged or quarantined).",
            file=sys.stderr,
        )
        print(
            f"  hint: use `session-task queue add` to re-run a "
            f"done/abandoned/pending item from scratch.",
            file=sys.stderr,
        )
        sys.exit(1)

    # ------------------------------------------------------------------
    # Step 2: resolve the transcript path. Operator override beats the
    # marker-grep search, so a stale-marker / corrupted-transcript case
    # has an escape hatch.
    # ------------------------------------------------------------------
    src_path = None
    src_source = None  # for diagnostic output
    if args.from_transcript:
        candidate = Path(args.from_transcript).expanduser()
        if not candidate.is_file():
            print(
                f"ERROR: --from-transcript path does not exist or is not a "
                f"file: {candidate}",
                file=sys.stderr,
            )
            sys.exit(1)
        src_path = candidate
        src_source = "override"
    else:
        hits = _find_transcripts_for_queue_marker(args.id)
        if not hits:
            print(
                f"ERROR: no transcript found containing the marker "
                f"`Queue item: {args.id}` under {CLAUDE_AGENTS_JSONL_ROOT} "
                f"(searched freshness-window 24h).",
                file=sys.stderr,
            )
            print(
                f"  hint: pass --from-transcript /path/to/agent-XXXX.jsonl "
                f"to override the auto-search, or use `session-task queue "
                f"add` to recreate the item from scratch.",
                file=sys.stderr,
            )
            sys.exit(1)
        # Oldest first; the pre-restart transcript has the spawn prompt.
        src_path = hits[0]
        src_source = (
            f"oldest of {len(hits)} marker matches" if len(hits) > 1 else "marker match"
        )

    # ------------------------------------------------------------------
    # Step 3: extract the prompt. We want the FIRST user message that
    # contains the `Queue item:` marker — post-restart continuation
    # transcripts have a degraded first frame (tool_result for the dead
    # parent), so plain "first user message" can yield the wrong text.
    # Fall back to the bare first user message if no marker-bearing one
    # exists (i.e. the operator overrode --from-transcript to a file
    # without the marker).
    # ------------------------------------------------------------------
    extracted = _read_first_user_prompt_with_marker(src_path, args.id)
    if extracted is None or not extracted.get("text"):
        # Last-ditch fallback: plain first user message. Useful when the
        # operator points --from-transcript at a hand-written prompt or a
        # transcript predating the queue-marker convention.
        extracted = _read_first_user_prompt_from_jsonl(src_path)
    if extracted is None or not extracted.get("text"):
        print(
            f"ERROR: could not extract a usable user prompt from "
            f"{src_path}. The file may be empty, corrupted, or contain "
            f"only assistant frames.",
            file=sys.stderr,
        )
        print(
            f"  hint: pass --from-transcript /path/to/known-good.jsonl "
            f"to override, or use `session-task queue add` to type the "
            f"prompt by hand.",
            file=sys.stderr,
        )
        sys.exit(1)
    original_prompt = extracted["text"]

    # ------------------------------------------------------------------
    # Step 4: build the new description. The resurrected prompt becomes
    # the new item's `description` (the field the main loop hands to the
    # Agent tool at spawn time), prefixed with the resurrect-provenance
    # header so the spawned agent immediately understands the context.
    # The header includes the new queue id placeholder filled in below
    # AFTER we know it; for now just stash the body and assemble after.
    # ------------------------------------------------------------------
    ts_iso = _fmt_ts()
    resurrect_reason = (args.reason or "").strip() or "orphaned-after-restart"

    # ------------------------------------------------------------------
    # Step 5: under the queue lock, abandon the old item (default) and
    # create the new item. Same atomic-RMW discipline as `queue add` +
    # `queue abandon`. Single lock-acquire so an external observer never
    # sees a state where the old is abandoned but the new doesn't exist
    # (or vice versa).
    # ------------------------------------------------------------------
    summary = (
        (args.summary or "").strip()
        or (old.get("summary") or "").strip()
        or DEFAULT_SUMMARY
    )

    fh, data = _queue_open_locked("rw")
    try:
        items = data["items"]
        # Re-fetch under lock: status may have changed since the snapshot.
        old_live = next((it for it in items if it.get("id") == args.id), None)
        if old_live is None:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                f"ERROR: queue item {args.id!r} disappeared between read "
                f"and write. Retry.",
                file=sys.stderr,
            )
            sys.exit(1)
        if old_live.get("status") not in RUNNING_STATUSES:
            cur = old_live.get("status")
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                f"ERROR: queue item {args.id} status changed to {cur!r} "
                f"after the initial read. Re-run resurrect if you still "
                f"want to recover it.",
                file=sys.stderr,
            )
            sys.exit(1)

        # Copy fields from the old item. Scope is carried verbatim — the
        # resurrected agent runs on the same serialization slot as the
        # dead one. Group_id is allocated fresh by reusing the existing
        # add-flow group-merge logic so any overlapping groups merge in.
        scope = list(old_live.get("scope", []))
        priority = int(old_live.get("priority", 5))

        # Carry depends_on forward as task: scope tokens (the canonical
        # storage as of 2026-05-08). They're already in scope, but we
        # surface the list explicitly in the resurrect output so the
        # operator can see what dep edges are inherited.
        carried_deps = [
            _task_token_target(t) for t in scope if _is_task_token(t)
        ]
        carried_deps = [d for d in carried_deps if d]

        # Validate deps still exist (one of them might have been pruned
        # in the meantime). Unknown deps would otherwise stall the new
        # item indefinitely on a phantom edge.
        existing_ids_now = {it.get("id") for it in items}
        unknown_deps = [d for d in carried_deps if d not in existing_ids_now]
        if unknown_deps:
            print(
                f"warning: inherited deps reference unknown queue id(s): "
                f"{','.join(unknown_deps)}. Stripping from scope.",
                file=sys.stderr,
            )
            scope = [
                t for t in scope
                if not (_is_task_token(t) and _task_token_target(t) in unknown_deps)
            ]
            carried_deps = [d for d in carried_deps if d not in unknown_deps]

        # Group allocation — same logic as cmd_queue_add. Resurrected
        # items inherit the original's scope and naturally land in the
        # same group, which is the desired behavior (the dead agent's
        # serialization slot stays serialized).
        overlapping = _group_ids_overlapping(items, scope)
        if len(overlapping) == 0:
            group_id = _new_group_id()
        elif len(overlapping) == 1:
            group_id = overlapping[0]
        else:
            group_id = _new_group_id()
            for it in items:
                if it.get("group_id") in overlapping:
                    it["group_id"] = group_id

        # New id with collision guard.
        new_id = _new_id()
        while new_id in existing_ids_now:
            new_id = _new_id()

        # Assemble the resurrected description. The header includes both
        # the old id (provenance) and the new id (so an agent reading
        # this transcript later can re-cite its own Queue item).
        header = (
            f"## RESURRECTED FROM {args.id} at {ts_iso}\n"
            f"## new queue id: {new_id}\n"
            f"## reason: {resurrect_reason}\n"
            f"## source transcript: {src_path} ({src_source})\n"
            f"\n"
        )
        new_description = header + original_prompt

        new_item = {
            "id": new_id,
            "description": new_description,
            "summary": summary,
            "scope": scope,
            "group_id": group_id,
            "group_head": False,
            "status": "pending",
            "priority": priority,
            "created_at": ts_iso,
            "created_by": (args.created_by or "resurrect").strip() or "resurrect",
            # Resurrection provenance — not consumed by the queue model
            # itself but surfaces in `queue show` for audit.
            "resurrected_from": args.id,
            "resurrected_at": ts_iso,
            "resurrected_reason": resurrect_reason,
            "resurrect_source_transcript": str(src_path),
            "resurrect_truncated": bool(extracted.get("truncated", False)),
        }
        # Carry context forward if the old item had any (e.g. auto-resume
        # opt-outs). Operator can re-override after the fact via context-
        # bearing tools.
        if isinstance(old_live.get("context"), dict):
            new_item["context"] = dict(old_live["context"])

        items.append(new_item)

        # Abandon the old item unless --keep-old. We do this in-process
        # rather than calling cmd_queue_abandon to avoid re-acquiring the
        # lock and to keep the audit / pingme emit consistent with the
        # resurrect lifecycle.
        old_abandoned = False
        if not args.keep_old:
            if old_live.get("status") == "quarantined":
                # Resurrecting is the operator choosing "respawn it", which
                # is also a decision that the old agent is not coming back.
                # Record how the quarantine ended.
                old_live["quarantine_released_at"] = ts_iso
                old_live["quarantine_released_by"] = f"resurrect ({new_id})"
            old_live["status"] = "abandoned"
            old_live["abandoned_at"] = ts_iso
            old_live["abandon_reason"] = (
                f"resurrected as {new_id}: {resurrect_reason}"
            )
            old_live["group_head"] = False
            old_live["resurrected_as"] = new_id
            # Archive the dead agent's transcript so the operator can
            # still inspect what the failed agent did. Best-effort — the
            # helper silently no-ops if it can't find a record.
            archive_path = _archive_for_item(old_live, reason="abandon")
            if archive_path:
                old_live["log_archive_path"] = archive_path
            old_abandoned = True

        _recompute_group_heads(items)

        # Compute ready_now / serialized_after for the NEW item using
        # the same machinery as cmd_queue_add so the caller knows whether
        # to register-and-spawn immediately or wait.
        locked_scopes = data.get("locked_scopes") or {}
        ready_now = _item_is_ready(items, new_item, locked_scopes=locked_scopes)
        lock_blockers = _locked_tokens_blocking_item(new_item, locked_scopes)
        group_members_sorted = sorted(
            [
                it for it in _group_members(items, group_id)
                if it.get("status") == "pending"
            ],
            key=_sort_key,
        )
        position = next(
            (i + 1 for i, it in enumerate(group_members_sorted) if it["id"] == new_id),
            -1,
        )
        serialized_after = [
            it["id"] for it in group_members_sorted
            if it["id"] != new_id and _sort_key(it) < _sort_key(new_item)
        ]
        running_in_group = [
            it["id"] for it in _group_members(items, group_id)
            if it.get("status") in RUNNING_STATUSES
        ]
        serialized_after = running_in_group + serialized_after

        _queue_write_and_unlock(fh, data)
    except Exception:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass
        raise

    # ------------------------------------------------------------------
    # Step 6: audit log + lifecycle notifications. Best-effort — we
    # never block the resurrect on a notify failure.
    # ------------------------------------------------------------------
    log_completed(
        f"[queue {new_id} resurrected from {args.id}] {summary}",
        extra={
            "source": "queue",
            "event": "resurrect",
            "id": new_id,
            "from_id": args.id,
            "old_abandoned": old_abandoned,
            "reason": resurrect_reason,
            "source_transcript": str(src_path),
        },
    )

    if old_abandoned:
        # Mirror cmd_queue_abandon's claude-event so downstream consumers
        # (work-queue-exporter, queue-minisite) see a normal transition.
        _claude_event_notify(
            tag="queue-abandoned",
            message=(
                f"queue abandoned: {args.id} (resurrected as {new_id})"
            ),
            data={
                "queue_id": args.id,
                "group_id": old.get("group_id"),
                "scope": old.get("scope", []),
                "summary": _item_summary(old),
                "reason": f"resurrected as {new_id}",
                "resurrected_as": new_id,
                "created_by": old.get("created_by", ""),
            },
            priority="low",
            silent=getattr(args, "silent", False),
        )

    # Build spawn_instruction the same way cmd_queue_add does.
    if ready_now:
        spawn_instruction = (
            f"READY: register-and-spawn (session-task queue register {new_id})"
        )
    else:
        parts = []
        if lock_blockers:
            parts.append("locks: " + ",".join(lock_blockers))
        if serialized_after:
            parts.append("queue: " + ",".join(serialized_after))
        if parts:
            spawn_instruction = (
                "BLOCKED: do not spawn, wait for " + " | ".join(parts)
            )
        else:
            spawn_instruction = "BLOCKED: do not spawn (no head visible)"

    if args.json:
        print(json.dumps({
            "id": new_id,
            "resurrected_from": args.id,
            "old_abandoned": old_abandoned,
            "group_id": group_id,
            "position": position,
            "ready_now": ready_now,
            "serialized_after": serialized_after,
            "lock_blockers": lock_blockers,
            "scope": scope,
            "summary": summary,
            "priority": priority,
            "depends_on": carried_deps,
            "source_transcript": str(src_path),
            "source": src_source,
            "truncated": bool(extracted.get("truncated", False)),
            "spawn_instruction": spawn_instruction,
        }, indent=2))
    else:
        print(f"resurrected: {new_id} (from {args.id})")
        print(f"  source : {src_path} ({src_source})")
        print(f"  summary: {summary}")
        print(f"  scope  : {','.join(scope)}")
        print(f"  group  : {group_id}, position={position}, ready_now="
              f"{'true' if ready_now else 'false'}")
        if old_abandoned:
            print(f"  old    : {args.id} abandoned")
        else:
            print(f"  old    : {args.id} kept ({status})")
        if carried_deps:
            print(f"  deps   : {','.join(carried_deps)}")
        if lock_blockers:
            print(f"  lock_blockers: {','.join(lock_blockers)}")
        print(f"  next   : {spawn_instruction}")


def _read_first_user_prompt_with_marker(jsonl_path, queue_id, *, max_chars=20_000):
    """Pull the first user message containing ``Queue item: <queue_id>``.

    Mirrors ``_read_first_user_prompt_from_jsonl`` but additionally
    requires the marker. Post-restart continuation transcripts have a
    degraded first frame (a tool_result reply or an Exit-code 137 user
    message) that doesn't re-cite the queue id — taking that as "the
    prompt" would resurrect with the wrong text. Returns the same shape
    as the bare helper (``{"text": ..., "truncated": bool}``) or None if
    no marker-bearing user message is found.
    """
    if jsonl_path is None:
        return None
    needle = f"Queue item: {queue_id}"
    try:
        with open(jsonl_path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                msg = rec.get("message")
                if not isinstance(msg, dict):
                    continue
                if msg.get("role") != "user":
                    continue
                content = msg.get("content")
                text = None
                if isinstance(content, str):
                    text = content
                elif isinstance(content, list):
                    pieces = []
                    for blk in content:
                        if isinstance(blk, dict) and blk.get("type") == "text":
                            t = blk.get("text")
                            if isinstance(t, str):
                                pieces.append(t)
                    if pieces:
                        text = "\n".join(pieces)
                if text is None:
                    continue
                if needle not in text:
                    continue
                truncated = False
                if len(text) > max_chars:
                    text = text[:max_chars]
                    truncated = True
                return {"text": text, "truncated": truncated}
    except OSError:
        return None
    return None


def cmd_queue_pop(args):
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        locked_scopes = data.get("locked_scopes") or {}
        target = None
        if args.id:
            target = next((it for it in items if it["id"] == args.id), None)
            if target is None:
                print(f"not found: {args.id}", file=sys.stderr)
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
                sys.exit(1)
            if not _item_is_ready(items, target, locked_scopes=locked_scopes):
                print(f"not ready: {args.id}", file=sys.stderr)
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
                sys.exit(1)
        else:
            ready = [it for it in items if _item_is_ready(items, it, locked_scopes=locked_scopes)]
            ready.sort(key=_sort_key)
            if not ready:
                print("(nothing ready)")
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
                sys.exit(1)
            target = ready[0]

        # Belt-and-suspenders spawn-gating: even though _item_is_ready has
        # already checked group-head status, also refuse to pop if any OTHER
        # running item has overlapping scope. This catches the case where an
        # item got registered through a raced add, or there's an untracked
        # in-flight agent on the same scope (rare but possible). Mirrors the
        # `queue register` invariant so `pop` and `register` behave the same.
        ok, reasons, conflicts = _spawn_check(items, target, locked_scopes=locked_scopes)
        if not ok:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(f"!! POP REFUSED: {target['id']} IS NOT CLEAR TO SPAWN.",
                  file=sys.stderr)
            print("!! DO NOT SPAWN ANY AGENT FOR THIS WORK.", file=sys.stderr)
            print("!! RUN THE CONFLICTING WORK FIRST OR WAIT FOR IT TO FINISH.",
                  file=sys.stderr)
            print("!! REASONS:", file=sys.stderr)
            for r in reasons:
                print(f"!!   - {r}", file=sys.stderr)
            if conflicts:
                print("!! RUNNING SCOPE OVERLAPS:", file=sys.stderr)
                for c in conflicts:
                    print(
                        f"!!   - {c['id']} (group {c.get('group_id')}): "
                        f"{','.join(c.get('scope', []))}",
                        file=sys.stderr,
                    )
            print(bar, file=sys.stderr)
            sys.exit(2)

        target["status"] = "running"
        target["started_at"] = _fmt_ts()
        _recompute_group_heads(items)
        popped = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    print(json.dumps(popped, indent=2))


def _spawn_check(items, item, locked_scopes=None):
    """Return (ok, reasons, conflicts) tuple for spawn-gating.

    ok (bool):
        True iff it is safe to spawn an agent for this queue item right now.

    reasons (list[str]):
        Human-readable rejection reasons if not ok.

    conflicts (list[dict]):
        Running items whose scope overlaps this item's scope (excluding
        the item itself if it's already running).

    locked_scopes (dict|None):
        Operator-declared lock set (from queue.json `locked_scopes`).
        If a pending item's scope overlaps any locked token, the spawn
        is refused with a `lock` reason — distinct from in-flight peers.
    """
    reasons = []
    conflicts = _running_scope_conflicts(
        items, item.get("scope", []), exclude_id=item.get("id"),
    )

    # Manual lock check (added 2026-05-08): a locked scope is an explicit
    # "park this work" gate. Even if the item is otherwise ready, a lock
    # forbids spawning. Covers both pending (where _item_is_ready also
    # returns False) and running edge cases (no-op there since register
    # already happened — kept here so callers can use spawn-check on
    # in-flight items defensively).
    lock_blockers = _locked_tokens_blocking_item(item, locked_scopes)
    if lock_blockers:
        reasons.append(
            "scope is locked: " + ",".join(lock_blockers)
        )

    status = item.get("status")
    if status not in ("pending", "running"):
        reasons.append(f"item status is {status!r} (must be pending or running)")
    elif status == "pending":
        if not _item_is_ready(items, item, locked_scopes=locked_scopes):
            # Distinguish lock-blocked from group-head-blocked so the
            # operator's banner reads cleanly. Lock blockers have already
            # been captured above; only add the head reason if the item
            # would otherwise be the head.
            if not lock_blockers:
                reasons.append(
                    "item is not ready (blocked behind another item in its group "
                    f"{item.get('group_id')!r})"
                )

    # Any cross-group running conflict is a hard reject. Same-group conflicts
    # would be a group-invariant violation (only one running per group).
    cross = [c for c in conflicts if c.get("group_id") != item.get("group_id")]
    if cross:
        reasons.append(
            "scope overlaps {n} running item(s) in other group(s): {ids}".format(
                n=len(cross),
                ids=", ".join(f"{c['id']}({c.get('group_id')})" for c in cross),
            )
        )

    same_group_running = [
        c for c in conflicts if c.get("group_id") == item.get("group_id")
    ]
    if same_group_running and item.get("status") == "pending":
        # Should be caught by _item_is_ready above, but be explicit.
        reasons.append(
            "same-group running peer(s) exist: "
            + ", ".join(c["id"] for c in same_group_running)
        )

    # Quarantined blockers get their own line. Without it the operator reads
    # "overlaps running item(s)", goes looking for a live agent, finds none,
    # and concludes the queue is stale — which is how the scope lock gets
    # talked away. Name the state and name the exit.
    quarantined = [c for c in conflicts if c.get("status") == "quarantined"]
    if quarantined:
        reasons.append(
            "blocked by QUARANTINED item(s) {ids}: an earlier abandon "
            "presumed the agent dead WITHOUT proof, so the scope is still "
            "held. Resolve with `queue resurrect <id>` (respawn) or "
            "`queue release <id> --reason ...` (you know it's gone) -- "
            "do NOT spawn a second agent on this scope.".format(
                ids=", ".join(c["id"] for c in quarantined),
            )
        )

    return (len(reasons) == 0, reasons, conflicts)


def cmd_queue_spawn_check(args):
    fh, data = _queue_open_locked("r", live=True, want_ids=[args.id])
    items = list(data["items"])
    locked_scopes = data.get("locked_scopes") or {}
    _queue_unlock_readonly(fh)

    target = next((it for it in items if it["id"] == args.id), None)
    if target is None:
        print("", file=sys.stderr)
        bar = "!" * 72
        print(bar, file=sys.stderr)
        print(f"!! SPAWN-CHECK REFUSED: QUEUE ITEM {args.id!r} NOT FOUND.",
              file=sys.stderr)
        print("!! DO NOT SPAWN ANY AGENT. THE QUEUE HAS NO RECORD OF THIS WORK.",
              file=sys.stderr)
        print(bar, file=sys.stderr)
        sys.exit(2)

    ok, reasons, conflicts = _spawn_check(items, target, locked_scopes=locked_scopes)
    conflict_info = [
        {"id": c["id"], "group_id": c.get("group_id"),
         "status": c.get("status"), "scope": c.get("scope", [])}
        for c in conflicts
    ]

    if args.json:
        print(json.dumps({
            "id": target["id"],
            "status": target.get("status"),
            "group_id": target.get("group_id"),
            "scope": target.get("scope", []),
            "ok": ok,
            "reasons": reasons,
            "conflicts": conflict_info,
            "spawn_instruction": (
                f"READY: register-and-spawn (session-task queue register {target['id']})"
                if ok
                else "BLOCKED: do not spawn, resolve the conflicts listed above"
            ),
        }, indent=2))
        sys.exit(0 if ok else 2)

    if ok:
        print(f"ok: {target['id']}")
        print(f"  status: {target.get('status')}")
        print(f"  group : {target.get('group_id')}")
        print(f"  scope : {','.join(target.get('scope', []))}")
        print(f"  next  : session-task queue register {target['id']}")
        sys.exit(0)

    # HARD-FAIL path: ALL CAPS stderr so the main loop cannot miss it.
    print("", file=sys.stderr)
    bar = "!" * 72
    print(bar, file=sys.stderr)
    print(f"!! SPAWN-CHECK FAILED: {target['id']} IS NOT CLEAR TO SPAWN.",
          file=sys.stderr)
    print("!! DO NOT SPAWN ANY AGENT FOR THIS WORK.", file=sys.stderr)
    print("!! RUN THE CONFLICTING WORK FIRST OR WAIT FOR IT TO FINISH.",
          file=sys.stderr)
    print("!!", file=sys.stderr)
    print(f"!! ITEM  : {target['id']} (status={target.get('status')}, "
          f"group={target.get('group_id')})", file=sys.stderr)
    print(f"!! SCOPE : {','.join(target.get('scope', []))}", file=sys.stderr)
    print("!! REASONS:", file=sys.stderr)
    for r in reasons:
        print(f"!!   - {r}", file=sys.stderr)
    if conflicts:
        print("!! RUNNING SCOPE OVERLAPS:", file=sys.stderr)
        for c in conflicts:
            print(
                f"!!   - {c['id']} (group {c.get('group_id')}, "
                f"status {c.get('status')}): {','.join(c.get('scope', []))}",
                file=sys.stderr,
            )
    print(bar, file=sys.stderr)

    sys.exit(2)


ONE_ITEM_PER_AGENT_MSG = "one queue item per agent \u2014 spawn a new agent"


def _agent_other_nonterminal_item(items, agent_id, exclude_id):
    """Return another item owned by ``agent_id`` that is not yet terminal.

    "One queue item per agent" (Andrew, 2026-11-09: bundling two items on
    one agent made the dashboard tail the same agent twice). Terminal =
    done / abandoned; everything else (pending-spawn, running, wedged,
    blocked, quarantined) still counts as owning the agent.
    """
    for it in items:
        if it.get("id") == exclude_id:
            continue
        if it.get("agent_id") != agent_id:
            continue
        if it.get("status") in ("done", "abandoned"):
            continue
        return it
    return None


def _refuse_second_item_for_agent(fh, other, agent_id, target_id):
    """Print the refusal, release the queue lock and exit non-zero."""
    print(
        f"REFUSED: agent {agent_id} already owns {other['id']} "
        f"(status={other.get('status')}); cannot also own {target_id}.\n"
        f"  {ONE_ITEM_PER_AGENT_MSG}.\n"
        f"  (finish/abandon {other['id']} first if this is a legitimate "
        f"resume onto a new item)",
        file=sys.stderr,
    )
    fcntl.flock(fh, fcntl.LOCK_UN)
    fh.close()
    sys.exit(1)


def cmd_queue_register(args):
    """Atomically claim a pending item as running (spawn-gating entry point).

    Refuses if:
      * item does not exist
      * item is not pending (already running/done/abandoned)
      * item is not the ready head of its group (blocked on a peer)
      * any OTHER running item's scope overlaps this item's scope
        (cross-group conflict -- indicates an unregistered in-flight agent
        the main loop is responsible for)

    This is the single source of truth for "is this agent allowed to spawn
    right now". The main loop MUST call register before invoking the Agent
    tool; an unregistered spawn is an operating-rules violation.
    """
    fh, data = _queue_open_locked("rw", live=True, want_ids=[args.id])
    try:
        items = data["items"]
        locked_scopes = data.get("locked_scopes") or {}
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(f"!! REGISTER REFUSED: QUEUE ITEM {args.id!r} NOT FOUND.",
                  file=sys.stderr)
            print("!! DO NOT SPAWN ANY AGENT. THE QUEUE HAS NO RECORD OF THIS WORK.",
                  file=sys.stderr)
            print(bar, file=sys.stderr)
            sys.exit(2)

        if target.get("status") == "running":
            # Idempotent-ish: re-registering something that's already running
            # is fine if --if-absent, but default refuses so the caller
            # notices double-register.
            if args.if_absent:
                print(f"already running: {args.id}")
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
                return
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(f"!! REGISTER REFUSED: {args.id} IS ALREADY RUNNING.",
                  file=sys.stderr)
            print("!! DOUBLE-SPAWN DETECTED. DO NOT SPAWN ANOTHER AGENT.",
                  file=sys.stderr)
            print("!! IF THE ORIGINAL AGENT DIED, MARK IT ABANDONED FIRST:",
                  file=sys.stderr)
            print(f"!!   session-task queue abandon {args.id} --reason '...'",
                  file=sys.stderr)
            print("!! OR USE --if-absent TO NO-OP WHEN THE ITEM IS ALREADY RUNNING.",
                  file=sys.stderr)
            print(bar, file=sys.stderr)
            sys.exit(2)

        if target.get("status") == "wedged":
            # A wedged item still owns its scope. Re-registering would
            # blow past the wedge without resolving it. Operator must
            # explicitly unwedge (back to running) or abandon first.
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(f"!! REGISTER REFUSED: {args.id} IS WEDGED.", file=sys.stderr)
            print("!! THE OWNING AGENT IS STUCK BUT STILL HOLDS THE SCOPE.",
                  file=sys.stderr)
            print("!! UNWEDGE OR ABANDON BEFORE REGISTERING A REPLACEMENT:",
                  file=sys.stderr)
            print(f"!!   session-task queue unwedge {args.id}", file=sys.stderr)
            print(f"!!   session-task queue abandon {args.id} --reason '...'",
                  file=sys.stderr)
            wr = target.get("wedged_reason")
            if wr:
                print(f"!! WEDGED REASON: {wr}", file=sys.stderr)
            print(bar, file=sys.stderr)
            sys.exit(2)

        if target.get("status") == "quarantined":
            # A quarantined item was abandoned on an INFERENCE that its
            # agent died. It still owns its scope precisely because that
            # inference might be wrong. Re-registering it in place would
            # re-create the double-spawn the quarantine exists to prevent.
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(f"!! REGISTER REFUSED: {args.id} IS QUARANTINED.",
                  file=sys.stderr)
            print("!! IT WAS ABANDONED ON A GUESS THAT ITS AGENT DIED, AND IT",
                  file=sys.stderr)
            print("!! STILL HOLDS THE SCOPE. THE AGENT MAY STILL BE WORKING.",
                  file=sys.stderr)
            print("!! RESOLVE THE QUARANTINE FIRST:", file=sys.stderr)
            print(f"!!   session-task queue resurrect {args.id}"
                  "        # respawn a replacement (scope carries over)",
                  file=sys.stderr)
            print(f"!!   session-task queue release {args.id} --reason '...'"
                  "  # you know the process is gone",
                  file=sys.stderr)
            qr = target.get("quarantine_reason")
            if qr:
                print(f"!! QUARANTINE REASON: {qr}", file=sys.stderr)
            print(f"!! QUARANTINED AT   : {target.get('quarantined_at')}",
                  file=sys.stderr)
            print(bar, file=sys.stderr)
            sys.exit(2)

        if target.get("status") == "blocked":
            # A blocked item is parked on an external blocker. It has
            # RELEASED its scope lock (a peer in the same scope may spawn),
            # but it is still THIS item -- re-registering it in place would
            # lose the block_reason audit trail and race the external action
            # in flight. The operator must explicitly unblock (back to
            # running if the scope is free, else pending -- serialized
            # behind whichever peer now holds it) or move it to a terminal
            # state first.
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(f"!! REGISTER REFUSED: {args.id} IS BLOCKED.", file=sys.stderr)
            print("!! THE ITEM IS PARKED ON AN EXTERNAL BLOCKER AND STILL OWNS THE SCOPE.",
                  file=sys.stderr)
            print("!! UNBLOCK OR ABANDON BEFORE REGISTERING A REPLACEMENT:",
                  file=sys.stderr)
            print(f"!!   session-task queue unblock {args.id}", file=sys.stderr)
            print(f"!!   session-task queue abandon {args.id} --reason '...'",
                  file=sys.stderr)
            br = target.get("block_reason")
            if br:
                print(f"!! BLOCK REASON: {br}", file=sys.stderr)
            print(bar, file=sys.stderr)
            sys.exit(2)

        ok, reasons, conflicts = _spawn_check(items, target, locked_scopes=locked_scopes)
        if not ok:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(f"!! REGISTER REFUSED: {args.id} IS NOT CLEAR TO SPAWN.",
                  file=sys.stderr)
            print("!! DO NOT SPAWN ANY AGENT FOR THIS WORK.", file=sys.stderr)
            print("!! RUN THE CONFLICTING WORK FIRST OR WAIT FOR IT TO FINISH.",
                  file=sys.stderr)
            print("!!", file=sys.stderr)
            print(f"!! ITEM  : {args.id} (status={target.get('status')}, "
                  f"group={target.get('group_id')})", file=sys.stderr)
            print(f"!! SCOPE : {','.join(target.get('scope', []))}",
                  file=sys.stderr)
            print("!! REASONS:", file=sys.stderr)
            for r in reasons:
                print(f"!!   - {r}", file=sys.stderr)
            if conflicts:
                print("!! RUNNING SCOPE OVERLAPS:", file=sys.stderr)
                for c in conflicts:
                    print(
                        f"!!   - {c['id']} (group {c.get('group_id')}): "
                        f"{','.join(c.get('scope', []))}",
                        file=sys.stderr,
                    )
            print(bar, file=sys.stderr)
            sys.exit(2)

        _explicit_aid = getattr(args, "agent_id", None)
        _explicit_aid = (_explicit_aid.strip()
                         if isinstance(_explicit_aid, str) else None)
        if _explicit_aid:
            _other = _agent_other_nonterminal_item(items, _explicit_aid, args.id)
            if _other is not None:
                _refuse_second_item_for_agent(fh, _other, _explicit_aid, args.id)

        target["status"] = "running"
        target["started_at"] = _fmt_ts()
        target["registered_at"] = target["started_at"]
        # Liveness telemetry (added 2026-05-01, revised same day).
        #
        # `pid` is OPTIONAL and defaults to None (deferred PID stamping). Why:
        # `register` is overwhelmingly invoked from a shell wrapper inside the
        # main loop, and that shell is ephemeral — `os.getpid()` returns the
        # bash subshell PID, which exits within seconds, so any /proc-based
        # liveness check immediately sees a dead PID and fires a false-
        # positive WorkQueueOrphaned alert (the bug fixed here). Pass
        # `--pid N` explicitly when the caller actually has a long-lived PID
        # to stamp (e.g. a wrapper that fork+execs the agent and knows the
        # child PID). Subagents typically don't either — they live inside an
        # LLM context, not a single OS process — so they should heartbeat
        # against `last_heartbeat_at` instead of trying to claim a PID.
        #
        # `last_heartbeat_at` is initialized to started_at. The exporter
        # treats pid=None items as "trusted alive" while their heartbeat age
        # is within HEARTBEAT_GRACE_SECONDS (default 300s); subagents call
        # `queue heartbeat <id>` periodically to refresh that timestamp.
        # Once heartbeat age exceeds the grace window, the exporter flips
        # has_live_owner to 0 and WorkQueueOrphaned fires.
        if args.pid is not None:
            try:
                target["pid"] = int(args.pid)
            except (TypeError, ValueError):
                # Bad explicit --pid value — leave unstamped rather than
                # silently fall back to the caller's ephemeral PID.
                target["pid"] = None
        else:
            target["pid"] = None
        target["last_heartbeat_at"] = target["started_at"]
        if args.note:
            target.setdefault("register_notes", []).append({
                "at": target["started_at"],
                "note": args.note,
            })
        # Owner attribution for resumed/rebound items (#3615/#3617). The
        # spawn-time arm-hook binds an agent_id only for the ORIGINAL spawn
        # marker; an agent RESUMED onto a rotated id via a mid-flight
        # register otherwise leaves the new item ownerless ("owner unknown"
        # on the dashboard though it is actively running). Stamp the
        # invoking subagent's agent_id so the item carries its true owner.
        # SAFE no-op for main-loop registers: resolution yields None (the
        # main-loop transcript is not under a subagents/ dir), and we NEVER
        # clobber an existing binding with null -- an unresolved owner
        # leaves any prior agent_id intact.
        resolved_aid = getattr(args, "agent_id", None)
        resolved_aid = resolved_aid.strip() if isinstance(resolved_aid, str) else None
        if not resolved_aid:
            resolved_aid = _registering_subagent_agent_id(args.id)
            # Heuristic (transcript-scan) resolution never fails the register:
            # if that agent already owns another live item, skip the stamp.
            if resolved_aid and _agent_other_nonterminal_item(
                    items, resolved_aid, args.id) is not None:
                print(f"warning: not stamping {resolved_aid} on {args.id}: "
                      f"it already owns another live item "
                      f"({ONE_ITEM_PER_AGENT_MSG})", file=sys.stderr)
                resolved_aid = None
        if resolved_aid and target.get("agent_id") != resolved_aid:
            target["agent_id"] = resolved_aid
            target["agent_id_source"] = "register"
            target["agent_id_stamped_at"] = target["started_at"]
        _recompute_group_heads(items)
        registered = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    # Lifecycle notification: task start. Never blocks the register op.
    # Summary goes on the first line so it's the Pushover preview text;
    # scope/priority follow as secondary context.
    _pingme_notify(
        title=f"queue started: {registered['id']}",
        message=(
            f"{_item_summary(registered)}\n"
            f"scope: {','.join(registered.get('scope', []))} "
            f"| priority: {registered.get('priority', 5)}"
        ),
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    if args.json:
        print(json.dumps(registered, indent=2))
    else:
        print(f"registered: {args.id} (now running)")
        print(f"  group : {registered.get('group_id')}")
        print(f"  scope : {','.join(registered.get('scope', []))}")
        print("  next  : spawn the agent. call `queue done` when it finishes.")


def cmd_queue_assign(args):
    """Stamp the owning agent_id on an IN-FLIGHT item (owner retrofit).

    Motivation: an item can be legitimately in flight and yet carry no
    owner. The spawn-time arm-hook binds `agent_id -> queue_id` only for
    the ORIGINAL spawn marker, so an agent RESUMED onto a rotated queue id
    leaves the new item ownerless -- "owner unknown" on the dashboard and
    invisible to the orphan alert, though the work is actively running.

    `register` cannot be the retrofit path for that case:

      * `register --agent-id --if-absent` SHORT-CIRCUITS at the
        `already running` branch and stamps nothing (verified live), so
        the flag silently does nothing on exactly the items that need it.
      * `register` WITHOUT `--if-absent` on a running item is refused by
        design -- a register against a running item is the double-spawn
        signal, and weakening it to allow an owner edit would blunt the
        one guard that catches a real double spawn.

    So owner attribution gets its own verb. `assign` touches ONLY the
    three owner fields; it does not change status, does not re-acquire a
    scope lock, does not bump `last_heartbeat_at` (an owner stamp is not
    evidence of liveness), and fires no lifecycle notification.

    Accepted statuses: running / wedged / blocked -- the in-flight states
    where an agent genuinely exists to be named. Everything else is
    refused with a message naming the status:

      * pending      -- nothing has been spawned; stamping an owner would
                        invent one.
      * done / abandoned / quarantined -- the item is over (or was
                        declared over on an inference the agent died);
                        stamping an owner rewrites history rather than
                        fixing attribution on live work.
    """
    new_aid = (getattr(args, "agent", None) or "").strip()
    if not new_aid:
        print("ERROR: --agent must be a non-empty agent id", file=sys.stderr)
        sys.exit(1)

    ASSIGNABLE = ("running", "wedged", "blocked")
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        status = target.get("status")
        if status not in ASSIGNABLE:
            print(
                f"assign refused: {args.id} status={status!r} "
                f"(must be one of {', '.join(ASSIGNABLE)})",
                file=sys.stderr,
            )
            if status in ("done", "abandoned", "quarantined"):
                print(
                    "  the item is terminal -- owner attribution only applies "
                    "to work still in flight.",
                    file=sys.stderr,
                )
            elif status == "pending":
                print(
                    "  the item has not been spawned yet -- register it "
                    "(`session-task queue register <id> --agent-id <id>`) "
                    "instead of assigning an owner to a pending item.",
                    file=sys.stderr,
                )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)

        _other = _agent_other_nonterminal_item(items, new_aid, args.id)
        if _other is not None:
            _refuse_second_item_for_agent(fh, _other, new_aid, args.id)

        old_aid = target.get("agent_id")
        old_source = target.get("agent_id_source")
        target["agent_id"] = new_aid
        target["agent_id_source"] = "assign"
        target["agent_id_stamped_at"] = _fmt_ts()
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    if args.json:
        print(json.dumps(updated, indent=2))
    else:
        print(f"assigned: {args.id} (status={updated.get('status')})")
        print(f"  old owner : {old_aid or '(none)'}"
              f"{f' [{old_source}]' if old_source else ''}")
        print(f"  new owner : {new_aid} [assign]")
        print(f"  stamped   : {updated.get('agent_id_stamped_at')}")


def cmd_queue_force_start(args):
    """Atomically promote a pending item to running, bypassing scope blockers.

    This is the manual override for the spawn-gate's serialization rules.
    Use ONLY when an operator has consciously decided to override scope-
    conflict serialization — e.g. because the running blocker is wedged,
    or because the work genuinely is independent and the scope tokens
    were mis-set.

    Refuses if:
      * --reason is missing or empty (force-start is auditable; an
        unattributed override defeats the audit log).
      * the item does not exist.
      * the item is not in status=pending (already running, done, or
        abandoned items can't be force-started).

    On success:
      * status flips to running, started_at + registered_at + heartbeat
        are stamped (same as `register`).
      * `force_started_at` (epoch seconds, unix int) and
        `force_started_reason` are written to the queue record so the
        item carries its own provenance.
      * `force_started_blockers_overridden` is the list of running
        items whose scope overlapped this one (the conflicts that the
        normal register path would have refused on).
      * an audit row is appended to QUEUE_FORCE_START_LOG.
      * a `queue-running` claude-event is emitted with
        force_started=true so downstream consumers can distinguish the
        override path from a normal register.

    Same atomic flock-on-queue.json discipline as register/done.
    """
    raw_reason = (args.reason or "").strip()
    if not raw_reason:
        print(
            "ERROR: --reason is required for force-start (override is auditable).",
            file=sys.stderr,
        )
        sys.exit(1)

    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                f"ERROR: queue item {args.id!r} not found.",
                file=sys.stderr,
            )
            sys.exit(1)

        status = target.get("status")
        if status != "pending":
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                f"ERROR: force-start refused: {args.id} status={status!r} "
                f"(must be pending; running/done/abandoned items cannot be "
                f"force-started).",
                file=sys.stderr,
            )
            sys.exit(1)

        # Capture the blockers we are overriding so the audit log + queue
        # record carry the provenance. We do NOT bail on overlaps — that's
        # the entire point of force-start.
        scope = target.get("scope", [])
        gid = target.get("group_id")
        cross_blockers = _running_scope_conflicts(
            items, scope, exclude_id=target.get("id"),
        )
        # Same-group not-yet-running peers (the FIFO blockers within this
        # group) — they don't strictly "conflict" via overlapping scope
        # but they do block readiness. Captured for the audit log.
        same_group_pending_peers = [
            it for it in items
            if it.get("group_id") == gid
            and it.get("id") != target.get("id")
            and it.get("status") == "pending"
        ]

        blockers_overridden = []
        for c in cross_blockers:
            blockers_overridden.append({
                "id": c["id"],
                "group_id": c.get("group_id"),
                "status": c.get("status"),
                "scope": c.get("scope", []),
                "reason": "running scope overlap",
            })
        for p in same_group_pending_peers:
            blockers_overridden.append({
                "id": p["id"],
                "group_id": p.get("group_id"),
                "status": p.get("status"),
                "scope": p.get("scope", []),
                "reason": "same-group pending peer (FIFO blocker)",
            })

        # Autostop overlapping running peers (Andrew 2026-05-02 21:10 UTC):
        # any RUNNING item whose scope OVERLAPS the force-started item is
        # auto-abandoned, its recovery context captured, and (best-effort)
        # its agent process killed. The interrupter (the new agent) will
        # decide what to do with the leftovers — we never auto-stash.
        # Capture happens BEFORE `target` flips to running so the autostop
        # routine doesn't accidentally include `target` in its scope-
        # overlap walk (the running-status filter would catch it anyway,
        # but we belt-and-suspenders by running this first).
        # Co-run mode (Andrew #4529): when --no-interrupt/--co-run is set the
        # operator has judged the overlapping scopes safe to run concurrently,
        # so we DO NOT autostop the overlapping running peers -- the newly
        # force-started item CO-RUNS alongside them. Default (flag absent)
        # preserves the original behavior: autostop every scope-overlapping
        # running peer. Either way the overlapping peers are captured in
        # `blockers_overridden` above for the audit trail.
        # Re-scope mode (Andrew #4713): the operator opted (via the modal
        # checkbox "force start with a new scope") to force-start WITHOUT
        # disturbing the running peer. Before we decide on autostop, reassign
        # this item a DISTINCT scope so it no longer overlaps ANY running
        # peer. `cross_blockers`/`blockers_overridden` above were computed on
        # the ORIGINAL scope so the audit trail still records the peer we are
        # co-running alongside; the peer itself is left running (re-scope
        # implies co-run). Bare `--new-scope` auto-derives the distinct scope
        # by suffixing each serializing token with ':forced-<shortid>' (task:
        # dep tokens preserved); an explicit value sets the scope verbatim
        # (the operator-typed-scope alternative).
        new_scope_arg = getattr(args, "new_scope", None)
        rescoped = new_scope_arg is not None
        if rescoped:
            if new_scope_arg == "__AUTO__":
                shortid = secrets.token_hex(3)
                serializing = _serializing_scope(scope)
                task_tokens = [t for t in scope if _is_task_token(t)]
                if serializing:
                    resuffixed = [f"{t}:forced-{shortid}" for t in serializing]
                else:
                    # No serializing tokens to derive from (empty or
                    # task-only scope): mint a standalone distinct token.
                    resuffixed = [f"forced:{target['id']}-{shortid}"]
                new_scope = resuffixed + task_tokens
            else:
                # Explicit operator-typed scope: split on whitespace/commas.
                new_scope = [t for t in re.split(r"[\s,]+", new_scope_arg) if t]
                if not new_scope:
                    new_scope = [f"forced:{target['id']}-{secrets.token_hex(3)}"]
            target["scope"] = new_scope

        co_run = getattr(args, "no_interrupt", False) or rescoped
        if co_run:
            autostop_bundles = []
        else:
            autostop_bundles = _autostop_overlapping_peers(
                items, target, raw_reason=raw_reason,
            )

        now_iso = _fmt_ts()
        target["status"] = "running"
        target["started_at"] = now_iso
        target["registered_at"] = now_iso
        target["last_heartbeat_at"] = now_iso
        target["pid"] = None  # ephemeral-shell PID is not useful here
        target["force_started_at"] = int(datetime.now(timezone.utc).timestamp())
        target["force_started_reason"] = raw_reason
        target["force_started_blockers_overridden"] = blockers_overridden
        target["force_started_autostopped_peers"] = [
            b["queue_id"] for b in autostop_bundles
        ]
        target["force_started_co_run"] = co_run
        target["force_started_rescoped"] = rescoped
        if rescoped:
            # `scope` still references the ORIGINAL list (target["scope"] was
            # rebound to a fresh list above), so this captures the pre-rescope
            # scope for provenance / audit / possible manual revert.
            target["force_started_original_scope"] = scope
            target["force_started_rescoped_to"] = target["scope"]

        _recompute_group_heads(items)
        promoted = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    # Audit log: append a JSONL row. Best-effort — never block the
    # promotion on a log write failure.
    try:
        QUEUE_FORCE_START_LOG.parent.mkdir(parents=True, exist_ok=True)
        audit_row = {
            "timestamp": promoted["force_started_at"],
            "timestamp_iso": now_iso,
            "queue_id": promoted["id"],
            "reason": raw_reason,
            "scope": promoted.get("scope", []),
            "group_id": promoted.get("group_id"),
            "summary": _item_summary(promoted),
            "blockers_overridden": blockers_overridden,
            "autostopped_peers": [b["queue_id"] for b in autostop_bundles],
            "co_run": co_run,
            "rescoped": rescoped,
            "original_scope": (scope if rescoped else None),
            "rescoped_to": (promoted.get("scope", []) if rescoped else None),
        }
        with open(QUEUE_FORCE_START_LOG, "a") as logf:
            logf.write(json.dumps(audit_row) + "\n")
    except OSError as exc:
        print(
            f"WARNING: failed to append to {QUEUE_FORCE_START_LOG}: {exc}",
            file=sys.stderr,
        )

    # Recovery bundle: persist a per-force-start JSON file containing the
    # full recovery context (prompts, transcript paths, git status/diff,
    # queue summaries) for every autostopped peer. The new agent reads
    # this to decide resume/integrate/stash/abandon for each leftover.
    # The file is always written, even when there are zero autostopped
    # peers — the empty-list case is a useful "you're force-starting in
    # the clear" signal for downstream consumers.
    bundle_path = _write_force_start_bundle(
        target_id=promoted["id"],
        target_summary=_item_summary(promoted),
        raw_reason=raw_reason,
        autostop_bundles=autostop_bundles,
    )

    # Lifecycle pingme — same shape as register, with the override called
    # out so it's visually distinct in the notification stream.
    _pingme_notify(
        title=f"queue force-started: {promoted['id']}",
        message=(
            f"{_item_summary(promoted)}\n"
            f"scope: {','.join(promoted.get('scope', []))} "
            f"| priority: {promoted.get('priority', 5)}\n"
            f"force-started, blockers overridden: {len(blockers_overridden)}\n"
            f"reason: {raw_reason}"
        ),
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    # Claude-event emit: queue-running with force_started=true so consumers
    # can branch on the override path (alerting, exporter labels, etc.).
    _claude_event_notify(
        tag="queue-running",
        message=(
            f"queue running (force-started): {promoted['id']} "
            f"({_item_summary(promoted)})"
        ),
        data={
            "queue_id": promoted["id"],
            "group_id": promoted.get("group_id"),
            "scope": promoted.get("scope", []),
            "summary": _item_summary(promoted),
            "created_by": promoted.get("created_by", ""),
            "force_started": True,
            "force_started_reason": raw_reason,
            "co_run": co_run,
            "force_started_blockers_overridden": [
                b["id"] for b in blockers_overridden
            ],
        },
        priority="low",
        silent=getattr(args, "silent", False),
    )

    # Claude-event emit: dedicated `force-start` tag so `claude-event-watch`
    # surfaces force-starts distinctly to the main loop. The companion
    # obligation (next call) provides the hard gate; this event is the
    # signal-via-bus layer requested by Andrew (2026-05-02 19:54 ET):
    # "force starting should both emit an event AND add a hard obligation
    # to spawn." Routed in claude-event-routing.md.
    #
    # Recovery bundle path is included so the main loop can paste it into
    # the spawned Agent's prompt verbatim — the Agent reads the file to
    # see what was autostopped and triages.
    #
    # data.tier=ambient: the actual HARD enforcement that a spawn happens
    # is the SEPARATE `force_started_unspawned` obligation registered right
    # after this call (`_obligations_register_force_start`), not this
    # claude-event's tier. This event is informational only -- surfacing
    # the force-start distinctly on the bus -- so it should not also flood
    # pending-actions as actionable (same pattern as queue-quarantined
    # above). Without this stamp the event fell through to the fail-LOUD
    # UNCLASSIFIED->actionable default.
    _claude_event_notify(
        tag="force-start",
        message=(
            f"queue force-started{' (CO-RUN)' if co_run else ''}: "
            f"{promoted['id']} "
            f"({_item_summary(promoted)}) -- main loop must dispatch "
            f"Agent before any other tool call"
            + (
                f" | autostopped {len(autostop_bundles)} running peer(s); "
                f"recovery bundle: {bundle_path}"
                if autostop_bundles else ""
            )
            + (
                f" | CO-RUNNING alongside {len(blockers_overridden)} "
                f"same-scope peer(s) (left running, not autostopped)"
                if co_run and blockers_overridden else ""
            )
        ),
        data={
            "queue_id": promoted["id"],
            "group_id": promoted.get("group_id"),
            "scope": promoted.get("scope", []),
            "summary": _item_summary(promoted),
            "created_by": promoted.get("created_by", ""),
            "force_started_reason": raw_reason,
            "co_run": co_run,
            "autostopped_peers": [b["queue_id"] for b in autostop_bundles],
            "recovery_bundle_path": bundle_path,
            "tier": "ambient",
        },
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    # Obligations gate: hard-deny every non-exempt MAIN-LOOP tool call
    # (subagents are scope-guarded out; 60s dispatch grace first) until
    # an Agent has been spawned for this queue id. The Agent tool is in
    # UNIVERSAL_RECOVERY_EXEMPT_PATTERNS so the spawning call is never
    # blocked by its own gate. TTL 15min so a wedged main loop doesn't
    # deadlock forever.
    _obligations_register_force_start(
        queue_id=promoted["id"],
        summary=_item_summary(promoted),
        reason=raw_reason,
        bundle_path=bundle_path,
        autostopped_count=len(autostop_bundles),
        co_run=co_run,
    )

    if args.json:
        # Surface the recovery bundle path in JSON output too — UIs
        # (queue-minisite Force-Start button) want to thread the path
        # through to the next agent's prompt without re-running force-
        # start to fish it out.
        promoted_out = dict(promoted)
        promoted_out["force_started_recovery_bundle_path"] = bundle_path
        promoted_out["force_started_autostopped_peers"] = [
            b["queue_id"] for b in autostop_bundles
        ]
        print(json.dumps(promoted_out, indent=2))
    else:
        _mode = " (CO-RUN: same-scope peers left running)" if co_run else ""
        print(f"force-started: {args.id} (now running){_mode}")
        print(f"  group   : {promoted.get('group_id')}")
        print(f"  scope   : {','.join(promoted.get('scope', []))}")
        print(f"  reason  : {raw_reason}")
        if blockers_overridden:
            _bo_label = (
                "co-running alongside (NOT autostopped)"
                if co_run else "blockers overridden"
            )
            print(f"  {_bo_label}: {len(blockers_overridden)}")
            for b in blockers_overridden:
                print(
                    f"    - {b['id']} ({b['reason']}; "
                    f"scope={','.join(b.get('scope', []))})"
                )
        else:
            print("  blockers overridden: none "
                  "(item was already ready — force-start was a no-op gate skip)")
        if autostop_bundles:
            print(f"  autostopped running peers: {len(autostop_bundles)}")
            for b in autostop_bundles:
                kill_outcome = b.get("agent_kill_outcome") or {}
                kill_str = (
                    "killed" if kill_outcome.get("ok")
                    else f"kill skipped ({kill_outcome.get('reason') or kill_outcome.get('exit_code')})"
                )
                print(
                    f"    - {b['queue_id']} (agent={b.get('agent_id') or 'n/a'}, "
                    f"{kill_str}; scope={','.join(b.get('scope', []))})"
                )
            if bundle_path:
                print(f"  recovery bundle: {bundle_path}")
                print(
                    "  NOTE: pass this path to the spawned Agent so it can "
                    "triage (resume/integrate/stash/abandon)."
                )
        elif bundle_path:
            print(f"  recovery bundle: {bundle_path} (no peers autostopped)")


def cmd_queue_heartbeat(args):
    """Refresh the liveness timestamp (and optionally PID) on a running item.

    Counterpart to the `last_heartbeat_at` field stamped by `register`.
    Designed to be called periodically by long-running subagents so the
    work-queue-exporter can distinguish "still active" from "abandoned"
    without false-positive orphan alerts.

    Behavior:
      * Item must exist and be in status=running. Anything else exits 1.
      * Default: bumps `last_heartbeat_at` to now and DOES NOT touch `pid`.
        This is the safe path for subagents calling from an ephemeral shell
        — `os.getpid()` would just stamp a soon-dead bash PID and trigger
        the very false-positive this CLI exists to prevent.
      * `--pid <N>` to stamp an explicit owning PID (caller asserts they
        have a real long-lived PID to point at). Bad values are rejected
        rather than falling back to the caller's PID.
      * `--keep-pid` is retained as a no-op alias for backward compatibility
        with the previous default (which DID stamp the caller PID); new
        callers can omit it.

    No pingme / claude-event emissions -- heartbeats are high-frequency by
    design and we don't want to spam the lifecycle bus. The exporter polls
    queue.json every scrape and surfaces both fields as gauges.
    """
    fh, data = _queue_open_locked("rw", live=True, want_ids=[args.id])
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        if target.get("status") != "running":
            print(
                f"heartbeat refused: {args.id} status={target.get('status')!r} "
                f"(must be running)",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        now = _fmt_ts()
        target["last_heartbeat_at"] = now
        # Only update `pid` when the caller has explicitly asserted a value.
        # Default (and `--keep-pid`) leave the existing pid alone — never
        # stamp the ephemeral caller-shell PID, which would defeat the
        # purpose of the CLI. Sentinel `--pid 0` CLEARS the pid (back to
        # null) — useful for migrating existing items that were stamped
        # with the now-known-bad ephemeral-shell-PID default before the
        # 2026-05-01 fix.
        if args.pid is not None and not args.keep_pid:
            try:
                pid_int = int(args.pid)
                if pid_int == 0:
                    target["pid"] = None
                else:
                    target["pid"] = pid_int
            except (TypeError, ValueError):
                # Leave existing pid untouched on bad input rather than
                # silently corrupting it.
                pass
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    if args.json:
        print(json.dumps(updated, indent=2))
    else:
        print(
            f"heartbeat: {args.id} pid={updated.get('pid')} "
            f"last_heartbeat_at={updated.get('last_heartbeat_at')}"
        )


def cmd_queue_wedge(args):
    """Flip a running queue item to status=wedged with a reason.

    Wedged is a transient "in-flight but stuck" state. The item still
    owns its scope (peers cannot grab it via spawn-gating) but is
    flagged distinctly in CLI/exporter/UI so the operator can see the
    wedge at a glance instead of the row sitting indistinguishable from
    a healthy long-runner.

    Two ways to recover:
      * `queue unwedge <id>`  -- back to running (the agent recovered)
      * `queue abandon <id>`  -- operator gives up

    Behavior:
      * Item must exist and be in status=running. Any other status (pending,
        wedged, done, abandoned) refuses.
      * `--reason TEXT` is REQUIRED -- a wedge without a reason defeats
        the operator-attention purpose. Common reasons:
          - "context_limit"       (claude-watch wedged-pane fired)
          - "prolonged-thinking"  (foreground monitor fired)
          - "heartbeat-stale"     (last_heartbeat_at older than threshold)
          - "operator-flag"       (manual: anything else)
      * Stamps `wedged_at` (ISO timestamp), `wedged_reason`. Preserves
        `started_at`, `last_heartbeat_at`, `pid` for post-mortem.
      * Emits a `queue-wedged` claude-event so the main loop / dashboard
        can surface a banner alert.
      * Pingme notification fires by default (this is an attention-
        required event); --silent suppresses it.
    """
    raw_reason = (args.reason or "").strip()
    if not raw_reason:
        print(
            "ERROR: --reason is required for wedge "
            "(common values: context_limit, prolonged-thinking, "
            "heartbeat-stale, operator-flag).",
            file=sys.stderr,
        )
        sys.exit(1)

    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        status = target.get("status")
        if status != "running":
            print(
                f"wedge refused: {args.id} status={status!r} (must be running)",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)

        target["status"] = "wedged"
        target["wedged_at"] = _fmt_ts()
        target["wedged_reason"] = raw_reason
        # group_head stays as-is -- a wedged item is still the in-flight
        # head of its group. _recompute_group_heads will confirm.
        _recompute_group_heads(items)
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    log_completed(
        f"[queue {target['id']} WEDGED] {target.get('description','')} "
        f"(reason: {raw_reason})",
        extra={
            "source": "queue",
            "event": "wedge",
            "id": target["id"],
            "group_id": target.get("group_id"),
            "reason": raw_reason,
        },
    )

    # Pingme: wedge IS an attention-required event. High priority so the
    # banner cuts through other notifications.
    _pingme_notify(
        title=f"queue WEDGED: {target['id']}",
        message=(
            f"{_item_summary(target)}\n"
            f"reason: {raw_reason} | "
            f"scope: {','.join(target.get('scope', []))}"
        ),
        priority="high",
        silent=getattr(args, "silent", False),
    )

    # Claude-event emit: queue-wedged. Main loop dashboard / status banner
    # picks this up and surfaces the wedge prominently. Includes
    # queue_id + reason so consumers can format their own banner without
    # round-tripping queue.json.
    _claude_event_notify(
        tag="queue-wedged",
        message=(
            f"queue WEDGED: {target['id']} ({_item_summary(target)}) "
            f"-- reason: {raw_reason}"
        ),
        data={
            "queue_id": target["id"],
            "group_id": target.get("group_id"),
            "scope": target.get("scope", []),
            "summary": _item_summary(target),
            "wedged_reason": raw_reason,
            "wedged_at": target["wedged_at"],
        },
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    if args.json:
        print(json.dumps(updated, indent=2))
    else:
        print(
            f"wedged: {args.id} reason={raw_reason!r} "
            f"wedged_at={target['wedged_at']}"
        )


def cmd_queue_unwedge(args):
    """Flip a wedged queue item back to status=running.

    Used when the operator (or claude-watch's recovery path) sees the
    agent has recovered from the wedge -- e.g. after a self-clear, after
    Andrew manually pinged the agent and it resumed, or after the
    underlying API issue cleared.

    Behavior:
      * Item must exist and be in status=wedged. Any other status refuses.
      * Flips status=running. Refreshes `last_heartbeat_at` so the
        exporter doesn't immediately re-flag the item as stale.
      * Records `unwedged_at` (ISO timestamp). Preserves `wedged_at` /
        `wedged_reason` on the row for post-mortem -- they are the
        history, not current state.
      * Emits a `queue-unwedged` claude-event so dashboards can clear
        the wedge banner.
      * Pingme is opt-out via --silent (default fires; you want to
        confirm the recovery landed).
    """
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        status = target.get("status")
        if status != "wedged":
            print(
                f"unwedge refused: {args.id} status={status!r} (must be wedged)",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)

        prior_reason = target.get("wedged_reason") or "(unspecified)"
        now = _fmt_ts()
        target["status"] = "running"
        target["unwedged_at"] = now
        # Bump heartbeat so the exporter doesn't immediately flag the
        # item as stale right after recovery.
        target["last_heartbeat_at"] = now
        # Intentionally preserve wedged_at + wedged_reason on the row --
        # they are now the audit trail, not current state.
        _recompute_group_heads(items)
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    log_completed(
        f"[queue {target['id']} UNWEDGED] {target.get('description','')}",
        extra={
            "source": "queue",
            "event": "unwedge",
            "id": target["id"],
            "group_id": target.get("group_id"),
            "prior_reason": prior_reason,
        },
    )

    _pingme_notify(
        title=f"queue unwedged: {target['id']}",
        message=(
            f"{_item_summary(target)}\n"
            f"prior reason: {prior_reason} | "
            f"scope: {','.join(target.get('scope', []))}"
        ),
        priority="low",
        silent=getattr(args, "silent", False),
    )

    _claude_event_notify(
        tag="queue-unwedged",
        message=f"queue unwedged: {target['id']} ({_item_summary(target)})",
        data={
            "queue_id": target["id"],
            "group_id": target.get("group_id"),
            "scope": target.get("scope", []),
            "summary": _item_summary(target),
            "prior_reason": prior_reason,
            "unwedged_at": now,
        },
        priority="low",
        silent=getattr(args, "silent", False),
    )

    if args.json:
        print(json.dumps(updated, indent=2))
    else:
        print(
            f"unwedged: {args.id} prior_reason={prior_reason!r} "
            f"unwedged_at={now}"
        )


def cmd_queue_block(args):
    """Flip a running queue item to status=blocked with a reason.

    Blocked is a "parked on external blocker" state. The agent has done
    all the work it can autonomously and is waiting on something the
    queue/agent system cannot resolve: a human greenlight, a third-party
    API window, a branch-protection toggle, etc.

    Distinct from `wedged`:
      * `wedged`  -- the system can't progress (stuck agent, context
                     limit, prolonged thinking). Implies action.
      * `blocked` -- the system did its part; an EXTERNAL party needs to
                     do something. No live agent expected.

    Distinct from `running`:
      * `running` -- agent actively working, expected to have a live
                     transcript. The WorkQueueOrphaned alert fires when
                     a running item has no live owner.
      * `blocked` -- no live agent expected by design. Exporter labels
                     this state separately so orphan-detection skips it.

    Accepts BOTH pending and running as the pre-state:
      * pending -> blocked -- a freshly-added item that is already parked
                     on an external blocker. Common enough that forcing a
                     register (-> running) -> block two-step is pure
                     ceremony (register would briefly acquire the scope
                     lock only for block to release it again). A pending
                     item never held the lock, so nothing to release.
      * running -> blocked -- an agent that did its autonomous work and is
                     now parked; releases the scope lock it held.

    Recovery:
      * `queue unblock <id>` -- blocked -> running (blocker cleared), or
                                -> pending if a peer now holds the scope
                                (serialized; runs when the scope frees)
      * `queue done <id>`    -- blocked -> done (work was actually
                                complete, just needed acknowledgement)
      * `queue abandon <id>` -- blocked -> abandoned (operator gives up)

    Behavior:
      * Item must exist and be in status=pending OR status=running. Any
        other status (wedged, blocked, done, abandoned) refuses. Pick a
        coherent state machine: pending/running -> blocked is supported;
        wedged must first `unwedge` (back to running) before blocking.
      * `--reason TEXT` is REQUIRED -- a block without a reason defeats
        the operator-attention purpose. Common reasons:
          - "awaiting human greenlight"
          - "awaiting branch-protection toggle"
          - "third-party API rate-limited until $WHEN"
          - "awaiting hardware install"
      * Stamps `blocked_at` (ISO timestamp), `block_reason`. Preserves
        `started_at`, `last_heartbeat_at`, `pid` for post-mortem.
      * Emits a `queue-blocked` claude-event so dashboards / banners can
        surface the block prominently.
      * Pingme notification fires by default; --silent suppresses it.
    """
    if getattr(args, "reason_file", None) is not None:
        args.reason = _resolve_free_text(
            args.reason, args.reason_file,
            pos_name="--reason", file_flag="--reason-file", required=False)
    raw_reason = (args.reason or "").strip()
    if not raw_reason:
        print(
            "ERROR: --reason is required for block "
            "(common values: 'awaiting human greenlight', "
            "'awaiting branch-protection toggle', "
            "'third-party API rate-limited').",
            file=sys.stderr,
        )
        sys.exit(1)

    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        status = target.get("status")
        if status not in ("pending", "running"):
            print(
                f"block refused: {args.id} status={status!r} "
                f"(must be pending or running)",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)

        target["status"] = "blocked"
        target["blocked_at"] = _fmt_ts()
        target["block_reason"] = raw_reason
        # Blocked RELEASES the scope lock: it no longer serializes, is no
        # longer head-eligible, and must not bridge scopes. _recompute_groups
        # (invoked by _recompute_group_heads) re-splits any component this
        # item was bridging and clears its head flag. A pending item never
        # acquired the lock (register does that), so this is a no-op for it;
        # a running item's lock is released here -- either way unblock
        # re-acquires the scope exactly like a fresh register.
        _recompute_group_heads(items)
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    log_completed(
        f"[queue {target['id']} BLOCKED] {target.get('description','')} "
        f"(reason: {raw_reason})",
        extra={
            "source": "queue",
            "event": "block",
            "id": target["id"],
            "group_id": target.get("group_id"),
            "reason": raw_reason,
        },
    )

    # Pingme: block IS an attention-required event (an external party
    # needs to do something). Normal priority -- distinct from a wedge
    # which is "system broken, fix me NOW".
    _pingme_notify(
        title=f"queue BLOCKED: {target['id']}",
        message=(
            f"{_item_summary(target)}\n"
            f"reason: {raw_reason} | "
            f"scope: {','.join(target.get('scope', []))}"
        ),
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    # Claude-event emit: queue-blocked. Dashboards / status banner can
    # surface the block; the main loop can route the event to the
    # appropriate "ping the operator" handler.
    #
    # data.tier=ambient: a `block` is the SYSTEM correctly parking work on
    # an external blocker (see the block-vs-wedge distinction in this
    # module's docstring) -- routine, not "system broken, fix me now". It
    # was previously unclassified (no CLASSIFICATIONS row) and so fell
    # through to the fail-LOUD actionable default, firing the
    # event_must_act gate on every recurring re-nudge for a DO-NOT-MERGE /
    # awaiting-blocker item. Stamping the tier here (rung 2 in
    # event-classify's precedence) is the producer-side fix; a local
    # operator override in tier-overrides.json already did this by hand.
    _claude_event_notify(
        tag="queue-blocked",
        message=(
            f"queue BLOCKED: {target['id']} ({_item_summary(target)}) "
            f"-- reason: {raw_reason}"
        ),
        data={
            "queue_id": target["id"],
            "group_id": target.get("group_id"),
            "scope": target.get("scope", []),
            "summary": _item_summary(target),
            "block_reason": raw_reason,
            "blocked_at": target["blocked_at"],
            "tier": "ambient",
        },
        priority="normal",
        silent=getattr(args, "silent", False),
    )

    if args.json:
        print(json.dumps(updated, indent=2))
    else:
        print(
            f"blocked: {args.id} reason={raw_reason!r} "
            f"blocked_at={target['blocked_at']}"
        )


# ---------------------------------------------------------------------------
# `waiting` state: an item whose agent is finished/absent but whose WORK is
# parked on something external (PR checks, a merge, a workload, a reply...).
#
# Design goal: a `running` row with no owner must never exist, not even
# briefly, AND no completion may be handled behind the coordinator's back.
#   1. `queue agent-finished` (run by the SubagentStop hook the instant an
#      agent exits) moves the agent's still-running items to `waiting` on
#      `coordinator:ack` and records a PENDING COMPLETION on the item. It
#      NEVER closes anything: whether the work is done is the coordinator's
#      call.
#   2. The pending completion must be ACKED explicitly -- `queue done <id>`
#      or `queue wait <id> --on <kind:ref>` (or `abandon`); nothing else
#      counts. Until then the `unacked_agent_completion` obligation gate
#      refuses the coordinator's tool calls (container/bin/
#      eval-unacked-agent-completion), naming the item and both commands.
#   3. Only the FOLLOW-THROUGH is automatic: `queue sweep` (cron) reopens or
#      closes a waiting item when the named event arrives, and flags waits
#      past their deadline (`queue-wait-overdue`).
# The WorkQueueOrphaned alert stays as a can't-happen backstop.
# ---------------------------------------------------------------------------

WAIT_KINDS = (
    "pr", "ci", "workload", "hostjob", "reply", "event", "train",
    "coordinator",
)
# Optional explicit classification shown on the dashboard: blocked = stuck on
# our own work, external = waiting on a person/vendor, scheduled = a future
# date/recheck. Unset -> the dashboard infers it from the wait kind.
WAIT_CLASSES = ("blocked", "external", "scheduled")
WAIT_DEFAULT_DEADLINE = timedelta(hours=4)
WAIT_COORDINATOR_DEADLINE = timedelta(minutes=15)
WAIT_EVENT_LOOKBACK_SECONDS = 120
WAITABLE_STATUSES = ("pending", "running", "wedged", "blocked", "waiting")
COMPLETION_MESSAGE_TAIL = 2000


def _parse_wait_on(spec):
    """'kind:ref' -> (kind, ref). Raises ValueError on a bad spec."""
    kind, sep, ref = (spec or "").partition(":")
    kind = kind.strip().lower()
    ref = ref.strip()
    if not sep or kind not in WAIT_KINDS or not ref:
        raise ValueError(
            f"bad --on {spec!r}: expected <kind>:<ref> with kind in "
            f"{', '.join(WAIT_KINDS)} (e.g. pr:https://host/o/r/pull/7, "
            "ci:repo@abc123, workload:my-label, reply:botchat:7849, "
            "event:some-tag, hostjob:label, train:topic)"
        )
    return kind, ref


def _parse_deadline(s):
    """'90s|30m|2h|1d' -> timedelta."""
    m = re.match(r"^(\d+)([smhd])$", (s or "").strip())
    if not m:
        raise ValueError(f"bad --deadline {s!r} (use Ns/Nm/Nh/Nd)")
    n, unit = int(m.group(1)), m.group(2)
    return timedelta(seconds=n * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit])


def _parse_ts_safe(ts):
    if not ts:
        return None
    try:
        d = datetime.fromisoformat(ts)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _wait_describe(it):
    w = it.get("wait_on") or {}
    if w.get("kind") == "coordinator":
        out = ("agent finished -- AWAITING YOUR ACK (`queue done` or "
               "`queue wait --on ...`)")
    else:
        out = f"on {w.get('kind')}:{w.get('ref')}"
    if it.get("wait_deadline"):
        out += f" (deadline {it['wait_deadline']})"
    if it.get("wait_note"):
        out += f" -- {it['wait_note']}"
    return out


def _apply_wait(target, kind, ref, deadline, note, done_on_success, by,
                wait_class=None):
    """Mutate `target` into status=waiting. Caller holds the queue lock and
    recomputes group heads. The agent binding moves to `last_agent_id`: a
    waiting item has no owner, and keeping `agent_id` would trip the
    one-item-per-agent check for a dead agent's successor. A real (non-
    coordinator) wait ACKS any pending completion."""
    now = datetime.now(timezone.utc)
    prior = target.get("status")
    if target.get("agent_id"):
        target["last_agent_id"] = target.pop("agent_id")
    if kind != "coordinator" and target.get("pending_completion"):
        target["completion_acked_at"] = now.isoformat()
        target["completion_acked_by"] = f"wait:{kind}:{ref}"
        target.pop("pending_completion", None)
    target["status"] = "waiting"
    target["waiting_at"] = now.isoformat()
    target["waiting_from"] = prior
    target["wait_on"] = {"kind": kind, "ref": ref}
    target["wait_deadline"] = (now + deadline).isoformat()
    target["wait_note"] = note or ""
    target["wait_done_on_success"] = bool(done_on_success)
    target["wait_set_by"] = by
    if wait_class:
        target["wait_class"] = wait_class
    else:
        target.pop("wait_class", None)
    target.pop("wait_overdue_notified_at", None)
    target["group_head"] = False


def _wake_fields(target, how):
    """waiting -> pending bookkeeping (caller holds lock)."""
    target["status"] = "pending"
    target["wait_resolved_at"] = _fmt_ts()
    target["wait_resolved_by"] = how
    target["last_wait_on"] = target.pop("wait_on", None)
    for k in ("wait_deadline", "wait_overdue_notified_at", "wait_class"):
        target.pop(k, None)


def cmd_queue_wait(args):
    """Park an item on something external: status=waiting.

    This is THE way to leave work whose owner is done/absent but whose
    outcome is still pending -- CI for a PR, a merge-queue landing, a
    workload, a reply from the operator, a hostjob. It is also how a
    finished agent's pending completion is ACKED when the work is not yet
    delivered (the other ack is `queue done`).

    A waiting item has no agent owner, releases its scope, is NOT an orphan,
    and is shown as "waiting on <thing>" everywhere (queue list, dashboard).

    `--on KIND:REF` kinds: pr:<url>, ci:<repo>@<sha|run>, workload:<label>,
    hostjob:<label>, reply:<channel>:<msg-id>, event:<tag>, train:<ref>.
    (`coordinator:` is reserved for `agent-finished`.)

    `queue sweep` resolves it when the matching claude-event arrives: the item
    returns to `pending` (re-spawn / re-register it), or goes straight to
    `done` with --done-on-success when the event reports success. Past
    --deadline (default 4h) the sweep raises a `queue-wait-overdue` event
    and the exporter's WorkQueueWaitOverdue alert -- never the orphan alert.

    Allowed from pending/running/wedged/blocked/waiting (re-waiting replaces
    the previous wait). Replaces `heartbeat --pid <bg pid>` as the way to
    keep a running item with no live agent honest.
    """
    try:
        kind, ref = _parse_wait_on(args.on)
        if kind == "coordinator":
            raise ValueError("kind 'coordinator' is reserved for "
                             "`queue agent-finished`")
        deadline = (_parse_deadline(args.deadline) if args.deadline
                    else WAIT_DEFAULT_DEADLINE)
        wait_class = (getattr(args, "wait_class", None) or "").strip().lower()
        if wait_class and wait_class not in WAIT_CLASSES:
            raise ValueError(
                f"bad --class {wait_class!r} (use {'|'.join(WAIT_CLASSES)})")
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        sys.exit(1)
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        if target.get("status") not in WAITABLE_STATUSES:
            print(
                f"wait refused: {args.id} status={target.get('status')!r} "
                f"(must be one of {', '.join(WAITABLE_STATUSES)})",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        _apply_wait(target, kind, ref, deadline, args.note,
                    args.done_on_success, by="cli",
                    wait_class=wait_class or None)
        _recompute_group_heads(items)
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    log_completed(
        f"[queue {args.id} WAITING] {target.get('description','')} "
        f"({_wait_describe(updated)})",
        extra={"source": "queue", "event": "wait", "id": args.id,
               "wait_on": updated["wait_on"]},
    )
    if args.json:
        print(json.dumps(updated, indent=2))
    else:
        print(f"waiting: {args.id} {_wait_describe(updated)}")


def cmd_queue_unwait(args):
    """waiting -> pending (manual wake; `sweep` does this from events).
    Refused while an agent completion is unacked: ack it with `queue done`
    or `queue wait --on ...` first."""
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        problem = None
        if target is None:
            problem = "not found"
        elif target.get("status") != "waiting":
            problem = f"status={target.get('status')!r} (must be waiting)"
        elif target.get("pending_completion"):
            problem = ("an agent completion is UNACKED: run `queue done` or "
                       "`queue wait --on <kind:ref>` first")
        if problem:
            print(f"unwait refused: {args.id} {problem}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        _wake_fields(target, "manual")
        _recompute_group_heads(items)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    print(f"unwaited: {args.id} -> pending")


def _event_dirs():
    qdir = Path(os.environ.get("CLAUDE_EVENT_QUEUE")
                or os.environ.get("CRON_EVENT_QUEUE")
                or Path.home() / "claude-events")
    ldir = Path(os.environ.get("CLAUDE_EVENT_LOG_DIR")
                or Path.home() / ".config" / "claude-events")
    return qdir, ldir


def _event_ts(ev):
    iso = ev.get("timestamp_iso")
    if iso:
        d = _parse_ts_safe(iso)
        if d:
            return d
    t = ev.get("timestamp")
    if isinstance(t, (int, float)):
        return datetime.fromtimestamp(t, timezone.utc)
    return None


def _load_recent_events(since, tail_lines=5000):
    """Events newer than `since`: pending queue files + the consumed log tail
    (the watcher moves events into the log, so both must be read)."""
    qdir, ldir = _event_dirs()
    out = []

    def keep(ev):
        if not isinstance(ev, dict):
            return
        ts = _event_ts(ev)
        if ts is None or ts >= since:
            out.append(ev)

    try:
        for f in sorted(qdir.glob("*.json")):
            if f.name.startswith("."):
                continue
            try:
                keep(json.loads(f.read_text()))
            except (OSError, ValueError):
                continue
    except OSError:
        pass
    try:
        lines = (ldir / "consumed.jsonl").read_text().splitlines()[-tail_lines:]
        for ln in lines:
            try:
                keep(json.loads(ln))
            except ValueError:
                continue
    except OSError:
        pass
    return out


CI_SHA_MIN_PREFIX = 7


def _ci_repo_key(name):
    """Normalise a repo name: drop an optional owner/ prefix, lowercase."""
    return str(name or "").strip().rsplit("/", 1)[-1].lower()


def _ci_ref_matches(ref, data, raw):
    """True when a `ci:<repo>@<sha|run>` ref names the CI event `data`.

    The repo compares owner-optionally (`org/repo` == `repo`). The sha
    prefix-matches in EITHER direction (>= CI_SHA_MIN_PREFIX hex chars), so
    a short ref matches a full 40-char sha in the event and vice versa. A
    short all-digit ident is a run number/id and matches exactly, never as
    a substring. Events without structured fields fall back to a substring
    search of the raw event.
    """
    repo, sep, ident = ref.rpartition("@")
    if not sep:
        repo, ident = "", ref
    repo_k, ident = _ci_repo_key(repo), ident.strip().lower()
    ev_repo = _ci_repo_key(data.get("repo"))
    if repo_k and ev_repo and repo_k != ev_repo:
        return False
    if not ident:
        return False
    runs = {str(data.get(k)) for k in ("run_number", "run_id")
            if data.get(k) not in (None, "")}
    if ident in runs:
        return True
    is_hex = re.fullmatch(r"[0-9a-f]+", ident) is not None
    if is_hex and len(ident) >= CI_SHA_MIN_PREFIX:
        ev_sha = str(data.get("sha") or "").strip().lower()
        if ev_sha:
            return ev_sha.startswith(ident) or (
                len(ev_sha) >= CI_SHA_MIN_PREFIX and ident.startswith(ev_sha))
        return ident[:CI_SHA_MIN_PREFIX] in raw.lower()
    if not data.get("sha") and not runs:
        return ref.lower() in raw.lower()
    return False


TRAIN_TAGS = ("train-landed", "train-dropped", "train-conflict")
_TRAIN_BRANCH_RE = re.compile(r"train/[A-Za-z0-9._/-]*[A-Za-z0-9_]")


def _train_event_fields(tag, ev):
    """(repo_key, [branches]) for a train-* event.

    The producer emits the message only (no structured data): `<repo>: landed
    N branch(es) ... -> <sha>: train/a, train/b. One post-merge ...` or
    `<repo>: train/a DROPPED ...` / `<repo>: train/a conflicts with ...`.
    Structured `data.repo` / `data.branch(es)` win when present. A landed
    batch lists several branches; dropped/conflict name exactly one, right
    after the repo prefix (later text is free-form and never matched).
    """
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
    msg = str(ev.get("message") or "")
    head, sep, rest = msg.partition(": ")
    repo = data.get("repo") or (head if sep and " " not in head.strip() else "")
    branches = []
    for k in ("branches", "branch"):
        v = data.get(k)
        if isinstance(v, str):
            v = [v]
        if isinstance(v, (list, tuple)):
            branches += [str(b) for b in v if b]
    if not branches:
        found = _TRAIN_BRANCH_RE.findall(rest if sep else msg)
        branches = found if tag == "train-landed" else found[:1]
    return _ci_repo_key(repo), [b.strip().lower() for b in branches]


def _train_branch_key(b):
    b = str(b or "").strip().lower()
    return b[len("train/"):] if b.startswith("train/") else b


def _train_ref_matches(ref, tag, ev):
    """(matched, success) for `train:<repo>@<branch>` against one event.

    The repo compares owner-optionally; the branch may be given with or
    without the `train/` prefix and is matched exactly against the event's
    branch list. landed -> success; dropped/conflict -> matched failure
    (wakes the item rather than closing it).
    """
    if tag not in TRAIN_TAGS:
        return False, False
    repo, sep, branch = ref.rpartition("@")
    if not sep:
        repo, branch = "", ref
    want = _train_branch_key(branch)
    if not want:
        return False, False
    ev_repo, branches = _train_event_fields(tag, ev)
    repo_k = _ci_repo_key(repo)
    if repo_k and ev_repo and repo_k != ev_repo:
        return False, False
    if want not in {_train_branch_key(b) for b in branches}:
        return False, False
    return True, tag == "train-landed"


def _wait_match(wait_on, ev):
    """(matched, success) for one event against one wait. Pure."""
    kind, ref = wait_on.get("kind"), wait_on.get("ref", "")
    tag = str(ev.get("tag", ""))
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
    raw = json.dumps(ev, sort_keys=True)
    low = str(ev.get("message", "")).lower()
    failed_words = ("fail", "error", "killed", "cancel", "closed")
    rc = data.get("exit_code", data.get("rc"))
    rc_ok = rc in (None, 0, "0")
    if kind == "workload":
        if tag != "workload-done" or data.get("label") != ref:
            return False, False
        return True, rc_ok and data.get("killed") not in (True, "True", "true")
    if kind == "hostjob":
        if "hostjob" not in tag or ref not in raw:
            return False, False
        return True, rc_ok and not any(w in low for w in failed_words)
    if kind == "ci":
        if not tag.startswith("ci-run") or not tag.endswith("finished"):
            return False, False
        if not _ci_ref_matches(ref, data, raw):
            return False, False
        concl = str(data.get("conclusion") or data.get("status") or "").lower()
        ok = (concl in ("success", "passed", "pass", "ok")) if concl else (
            rc_ok and not any(w in low for w in failed_words))
        return True, ok
    if kind == "pr":
        if tag != "pr-status-change":
            return False, False
        num = ref.rstrip("/").rsplit("/", 1)[-1]
        if ref not in raw and f"pr #{num}" not in low:
            return False, False
        if "merged" in low:
            return True, True
        if "ci failure" in low or "closed" in low:
            return True, False
        return False, False
    if kind == "train":
        return _train_ref_matches(ref, tag, ev)
    if kind == "event":
        return tag == ref, True
    if kind == "reply":
        _, _, msgid = ref.partition(":")
        return (bool(msgid) and msgid in raw
                and not tag.startswith("queue-")), True
    return False, False


def cmd_queue_sweep(args):
    """Resolve `waiting` items from claude-events and flag overdue waits.

    Meant for cron (every couple of minutes). For each waiting item, looks
    for a matching event (pending queue dir + consumed log) newer than the
    wait. A match wakes the item to `pending` -- or closes it as `done` when
    it was set with --done-on-success and the event reports success. Items
    past their deadline get ONE `queue-wait-overdue` event (and the
    exporter's WorkQueueWaitOverdue alert). `coordinator` waits (unacked
    agent completions) never auto-resolve; they only age toward overdue.
    -n/--dry-run reports without writing.
    """
    now = datetime.now(timezone.utc)
    fh, data = _live_open("rw", args)
    woke, closed, overdue = [], [], []
    try:
        items = data["items"]
        waiting = [it for it in items if it.get("status") == "waiting"]
        events = []
        if waiting:
            oldest = min(
                (_parse_ts_safe(it.get("waiting_at")) or now) for it in waiting
            ) - timedelta(seconds=WAIT_EVENT_LOOKBACK_SECONDS)
            events = _load_recent_events(oldest)
        for it in waiting:
            w = it.get("wait_on") or {}
            since = (_parse_ts_safe(it.get("waiting_at")) or now) - timedelta(
                seconds=WAIT_EVENT_LOOKBACK_SECONDS)
            hit = None
            if w.get("kind") != "coordinator":
                for ev in events:
                    ets = _event_ts(ev)
                    if ets is not None and ets < since:
                        continue
                    matched, ok = _wait_match(w, ev)
                    if matched:
                        hit = (ev, ok)
                        if ok:
                            break
            if hit:
                ev, ok = hit
                rec = {"id": it["id"], "wait_on": w, "success": ok,
                       "event_tag": ev.get("tag"),
                       "summary": _item_summary(it)}
                if ok and it.get("wait_done_on_success"):
                    closed.append(rec)
                else:
                    woke.append(rec)
                    if not args.dry_run:
                        _wake_fields(it, f"event:{ev.get('tag')}")
                continue
            dl = _parse_ts_safe(it.get("wait_deadline"))
            if dl and now > dl and not it.get("wait_overdue_notified_at"):
                overdue.append({"id": it["id"], "wait_on": w,
                                "summary": _item_summary(it),
                                "deadline": it.get("wait_deadline")})
                if not args.dry_run:
                    it["wait_overdue_notified_at"] = now.isoformat()
        if args.dry_run:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        else:
            _recompute_group_heads(items)
            _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    if not args.dry_run:
        for rec in closed:
            with contextlib.redirect_stdout(io.StringIO()):
                cmd_queue_done(argparse.Namespace(id=rec["id"]))
        for rec in woke:
            w = rec["wait_on"]
            _claude_event_notify(
                tag="queue-wait-resolved",
                message=(
                    f"queue wait resolved: {rec['id']} ({rec['summary']}) "
                    f"{w.get('kind')}:{w.get('ref')} -> "
                    f"{'success' if rec['success'] else 'FAILURE'}; item is "
                    f"pending again -- act on it (re-spawn, or "
                    f"`session-task queue done {rec['id']}`)"
                ),
                data={"queue_id": rec["id"], "wait_on": w,
                      "success": rec["success"],
                      # a failed/closed wait needs action; success is a
                      # routine reopen the coordinator will see in the queue
                      **({"tier": "ambient"} if rec["success"] else {})},
                priority="low" if rec["success"] else "normal",
            )
        for rec in overdue:
            w = rec["wait_on"]
            _claude_event_notify(
                tag="queue-wait-overdue",
                message=(
                    f"queue WAIT OVERDUE: {rec['id']} ({rec['summary']}) was "
                    f"waiting on {w.get('kind')}:{w.get('ref')} past "
                    f"{rec['deadline']}. Decide: `session-task queue done "
                    f"{rec['id']}`, `queue wait {rec['id']} --on ... "
                    f"--deadline ...` (extend), or `queue abandon "
                    f"{rec['id']}`."
                ),
                data={"queue_id": rec["id"], "wait_on": w,
                      "deadline": rec["deadline"]},
                priority="normal",
            )
    if args.json:
        print(json.dumps({"woke": woke, "closed": closed,
                          "overdue": overdue}, indent=2))
    else:
        print(f"sweep: woke={len(woke)} closed={len(closed)} "
              f"overdue={len(overdue)}" + (" (dry-run)" if args.dry_run else ""))


def cmd_queue_agent_finished(args):
    """An agent has ended: no item may stay `running` on it, and the
    coordinator must explicitly deal with the completion.

    Run by the SubagentStop hook the instant the agent exits. Items owned by
    --agent-id (row `agent_id`, or the spawn binding) that are still
    running/wedged are moved to status=waiting on `coordinator:ack` and get a
    PENDING COMPLETION record (agent id, time, tail of its final message --
    pass the message on stdin with --message-stdin). NOTHING is closed or
    resolved for the coordinator: it must ack with `queue done <id>` or
    `queue wait <id> --on <kind:ref>` (or `abandon`). Until it does, the
    `unacked_agent_completion` obligation gate refuses the coordinator's
    tool calls. Idempotent: items already done/waiting/blocked/abandoned (the
    agent already moved them) are skipped.
    """
    aid = args.agent_id
    message = sys.stdin.read() if args.message_stdin else ""
    bound = set()
    try:
        bp = Path(os.environ.get(
            "CLAUDE_AGENT_QUEUE_BINDINGS_PATH",
            str(Path.home() / ".config/claude/agent-queue-bindings.json")))
        rec = (json.loads(bp.read_text()).get("bindings") or {}).get(aid)
        if isinstance(rec, dict) and rec.get("queue_id"):
            bound.add(rec["queue_id"])
    except (OSError, ValueError, AttributeError):
        pass
    fh, data = _live_open("rw", args)
    moved = []
    try:
        items = data["items"]
        now = _fmt_ts()
        for it in items:
            if it.get("status") not in ("running", "wedged"):
                continue
            if it.get("agent_id") != aid and it.get("id") not in bound:
                continue
            _apply_wait(it, "coordinator", "ack", WAIT_COORDINATOR_DEADLINE,
                        f"agent {aid} exited with the item still running",
                        False, by=f"agent:{aid}")
            it["pending_completion"] = {
                "agent_id": aid,
                "at": now,
                "message_tail": message.strip()[-COMPLETION_MESSAGE_TAIL:],
            }
            moved.append((it["id"], _item_summary(it)))
        if moved:
            _recompute_group_heads(items)
            _queue_write_and_unlock(fh, data)
        else:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    for qid, summ in moved:
        _claude_event_notify(
            tag="queue-agent-finished",
            message=(
                f"agent {aid} finished; {qid} ({summ}) has an UNACKED "
                f"completion and the coordinator is gated until you ack it: "
                f"`session-task queue done {qid}` (work delivered) or "
                f"`session-task queue wait {qid} --on <pr:|ci:|workload:|"
                f"reply:|event:|hostjob:|train:KIND:REF> [--done-on-success]` "
                f"(still waiting on something)."
            ),
            data={"queue_id": qid, "agent_id": aid, "tier": "actionable",
                  "options": ["done", "wait --on"]},
            priority="normal",
        )
    print(f"agent-finished: {aid} pending-completions={len(moved)} "
          + ",".join(q for q, _ in moved))


def cmd_queue_unblock(args):
    """Flip a blocked queue item back to status=running, or to status=pending
    (serialized) if a peer now holds its scope.

    Used when the external blocker clears -- Andrew greenlit, the
    branch-protection toggle landed, the third-party API window opened,
    etc. The agent (or a fresh agent registered against this id) can
    resume work.

    `unblock` ALWAYS lifts the block -- unblocking (clearing the external
    parked-on-blocker state) and running (actually executing) are different
    things, and conflating them is exactly the bug this fixes. Behavior:
      * Item must exist and be in status=blocked. Any other status
        refuses (exit 1) -- that's the only genuine error case left.
      * While blocked the item held no scope, so a peer may have started
        running in an overlapping scope since. Re-checks that via
        `_running_scope_conflicts`, mirroring `register`'s serialization
        guarantee, but the OUTCOME differs from register:
          - No conflict (or `--force`) -> status=running. Re-acquires the
            scope lock, refreshes `last_heartbeat_at` so the exporter
            doesn't immediately re-flag the item as stale.
          - Conflict, no `--force` -> status=pending. The block is still
            lifted (no refusal, no exit 3, no `--force` required) -- the
            item just can't re-acquire the scope RIGHT NOW because a
            running/wedged peer holds it. It rejoins the normal pending
            queue and becomes eligible the instant that peer's scope
            frees, via the SAME `_item_is_ready` / spawn-check gating any
            other pending item goes through (`_recompute_group_heads`
            re-attaches it to the peer's group so the existing group-head
            logic serializes it -- no bespoke tracking needed). This is
            the fix: unblock used to HARD-REFUSE (exit 3, "cannot
            re-acquire its scope ... or pass --force") in this case, which
            wrongly conflated "can't run this instant" with "can't
            unblock". A blocked item must always be unblockable; whether
            it then runs immediately or waits is a separate, ordinary
            scheduling question.
      * `--force` still means what it always did: force status=running
        even with a conflict, for when concurrent execution is known safe.
      * Records `unblocked_at` (ISO timestamp). Preserves `blocked_at` /
        `block_reason` on the row for post-mortem -- they are now the
        audit trail, not current state.
      * Emits a `queue-unblocked` claude-event so dashboards can clear
        the block banner.
      * Pingme is opt-out via --silent (default fires; you want to
        confirm the recovery landed).
    """
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        status = target.get("status")
        if status != "blocked":
            print(
                f"unblock refused: {args.id} status={status!r} (must be blocked)",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)

        # Check whether another running/wedged item now holds an overlapping
        # scope (a peer may have spawned while this item was blocked and
        # holding nothing). Unlike `register`, this NEVER refuses the
        # unblock -- it only decides whether the item lands in running
        # (scope free, or --force) or pending (serialized behind the peer;
        # the normal spawn-gating path takes it from there).
        reacquire_conflicts = []
        if not getattr(args, "force", False):
            reacquire_conflicts = _running_scope_conflicts(
                items, target.get("scope", []), exclude_id=target.get("id"),
            )

        prior_reason = target.get("block_reason") or "(unspecified)"
        now = _fmt_ts()
        target["unblocked_at"] = now
        serialized_ids = None
        if reacquire_conflicts:
            # Lift the block, but don't re-acquire the scope out from under
            # the peer that now holds it. Land in pending -- the group-head /
            # `_item_is_ready` machinery that already gates every pending
            # item will let this one run once the scope frees.
            target["status"] = "pending"
            serialized_ids = ", ".join(
                f"{c['id']}({c.get('group_id')})" for c in reacquire_conflicts
            )
        else:
            target["status"] = "running"
            target["last_heartbeat_at"] = now
        # Intentionally preserve blocked_at + block_reason on the row --
        # they are now the audit trail, not current state.
        _recompute_group_heads(items)
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    log_completed(
        f"[queue {target['id']} UNBLOCKED -> {target['status'].upper()}] "
        f"{target.get('description','')}",
        extra={
            "source": "queue",
            "event": "unblock",
            "id": target["id"],
            "group_id": target.get("group_id"),
            "prior_reason": prior_reason,
            "new_status": target["status"],
            "serialized_behind": serialized_ids,
        },
    )

    _pingme_notify(
        title=f"queue unblocked: {target['id']}",
        message=(
            f"{_item_summary(target)}\n"
            f"prior reason: {prior_reason} | "
            f"scope: {','.join(target.get('scope', []))}"
            + (
                f"\nserialized behind: {serialized_ids}"
                if serialized_ids
                else ""
            )
        ),
        priority="low",
        silent=getattr(args, "silent", False),
    )

    # data.tier=ambient: recovery notice for a routine block clearing --
    # same rationale as queue-blocked above (sibling transition).
    _claude_event_notify(
        tag="queue-unblocked",
        message=f"queue unblocked: {target['id']} ({_item_summary(target)})",
        data={
            "queue_id": target["id"],
            "group_id": target.get("group_id"),
            "scope": target.get("scope", []),
            "summary": _item_summary(target),
            "prior_reason": prior_reason,
            "unblocked_at": now,
            "new_status": target["status"],
            "serialized_behind": serialized_ids,
            "tier": "ambient",
        },
        priority="low",
        silent=getattr(args, "silent", False),
    )

    if args.json:
        print(json.dumps(updated, indent=2))
    elif serialized_ids:
        print(
            f"unblocked -> pending (serialized behind {serialized_ids}): "
            f"{args.id} prior_reason={prior_reason!r} unblocked_at={now}"
        )
    else:
        print(
            f"unblocked: {args.id} prior_reason={prior_reason!r} "
            f"unblocked_at={now}"
        )


def cmd_queue_update_scope(args):
    """Add (or remove) scope tokens on an existing queue item, idempotently.

    Primary motivation: `workload run LABEL -- CMD` needs to inject the
    `workload:LABEL` scope token onto the queue item that the caller has
    pre-registered (and whose qid was passed via `--queue-id`). Without
    that token, the work-queue-exporter has no way to map the queue
    item to its heartbeat file under `/run/claude/workloads/`, so
    `worktask_queue_progress_age_seconds` never gets emitted and the
    `WorkQueueStuck` / `WorkQueueStuckSoft` alerts false-fire on healthy
    long-running workloads (q-2026-05-20-13b9 was the trigger — a
    `resource:` scoped queue item bound to a workload via --queue-id
    never gained its `workload:` token).

    Semantics:
      * Tokens are passed as positional args; multiple tokens add/remove
        in one atomic write.
      * Default mode = add. `--remove` removes the listed tokens.
      * Add is idempotent: tokens already on the item are silently
        skipped (no duplicate, no error).
      * Remove is idempotent: tokens not on the item are silently
        skipped (no error).
      * The item's existing scope is preserved — this is a delta op,
        not a replace.
      * No `workload:` HARD-DENY check (unlike `queue add`). The whole
        point of this subcommand is the inverse — to LET the workload
        runner inject its own scope token onto a pre-registered item.

    Exit codes:
      * 0 — write succeeded (or no-op because all tokens were already
        present / already absent).
      * 1 — item not found, or no tokens supplied.

    See feedback note on q-2026-05-20-7482 for the systemic context.
    """
    raw_tokens = list(args.tokens or [])
    # Allow comma-joined forms for symmetry with `queue add --scope a,b`.
    expanded = []
    seen = set()
    for raw in raw_tokens:
        for piece in raw.split(","):
            piece = piece.strip()
            if not piece:
                continue
            if piece in seen:
                continue
            seen.add(piece)
            expanded.append(piece)
    if not expanded:
        print("ERROR: at least one token required", file=sys.stderr)
        sys.exit(1)
    try:
        tokens = [_normalize_token(t) for t in expanded]
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(1)

    # Validate `repo:<name>` tokens against the configured repos dir when
    # ADDING scope (not when removing -- you must be able to strip a stale
    # invalid token). Same fail-open / bypass semantics as `queue add`.
    if not getattr(args, "remove", False):
        try:
            _validate_repo_scope_tokens(tokens)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)

    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        existing = list(target.get("scope") or [])
        existing_set = set(existing)
        added = []
        removed = []
        if args.remove:
            new_scope = [t for t in existing if t not in set(tokens)]
            removed = [t for t in tokens if t in existing_set]
        else:
            new_scope = list(existing)
            for t in tokens:
                if t in existing_set:
                    continue
                new_scope.append(t)
                existing_set.add(t)
                added.append(t)
        if new_scope != existing:
            target["scope"] = new_scope
            target["scope_updated_at"] = _fmt_ts()
            _queue_write_and_unlock(fh, data)
        else:
            # No-op: release the lock without rewriting the file.
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    if args.json:
        print(json.dumps({
            "id": args.id,
            "scope": new_scope,
            "added": added,
            "removed": removed,
        }, indent=2))
        return
    if args.remove:
        if removed:
            print(f"removed from {args.id}: {','.join(removed)}")
        else:
            print(f"no-op: tokens not present on {args.id}")
    else:
        if added:
            print(f"added to {args.id}: {','.join(added)}")
        else:
            print(f"no-op: tokens already present on {args.id}")


def cmd_queue_set_summary(args):
    """Add / replace the one-line summary on an existing queue item.

    Useful for:
      * legacy items added before 2026-04-19 (no summary field)
      * typo fixes on items already running
      * clarifying a summary after a scope widening

    Does NOT fire a pingme notification -- this is a pure metadata edit.
    The updated summary WILL appear in the next register/done/abandon pingme
    for this item.
    """
    new_summary = (args.summary or "").strip()
    if not new_summary:
        print("ERROR: summary must be non-empty", file=sys.stderr)
        sys.exit(1)
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        old_summary = target.get("summary") or DEFAULT_SUMMARY
        target["summary"] = new_summary
        target["summary_updated_at"] = _fmt_ts()
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    print(f"summary updated: {args.id}")
    print(f"  old: {old_summary}")
    print(f"  new: {new_summary}")


def cmd_queue_update(args):
    """Edit a NOT-YET-SPAWNED item's task spec (description/summary/scope) in place.

    Motivation (Andrew #2980): when requirements are clarified mid-flight,
    the main loop was forced to `abandon` + re-`add` just to correct a task's
    description/prompt -- which destroys the item's identity, audit trail,
    dependency edges, and queue position. This gives a direct,
    identity-preserving edit: `queue update <id> [--description ... |
    --desc-file FILE] [--summary ...] [--scope ... --scope ...]`.

    A superset of `set-summary` (summary only) and complementary to
    `update-scope` (delta add/remove of scope tokens): `update` REPLACES the
    description/summary and, when `--scope` is given, REPLACES the whole scope
    list (like `queue add`). For incremental scope token add/remove keep using
    `update-scope`.

    GUARD -- refuse editing the spec of an item with a LIVE spawned agent:
      * If a live agent is bound to the item (per claude-watch active-agents
        state), editing its task spec is meaningless -- the agent is already
        executing against the old description. Refuse (exit 2) unless
        `--force` is passed (audited; the operator asserts they know the
        agent will re-read the item, or is about to abandon it).
      * done / abandoned items always refuse (exit 1) -- nothing to correct on
        a finished item; there's no --force override for a terminal state.
      * Valid targets: pending, registered-but-not-yet-spawned (status running
        or wedged/blocked with NO live agent bound). The honest "already
        spawned" signal is the live-agent binding, NOT status=running: the
        main loop registers (-> running) BEFORE invoking the Agent tool, so a
        just-registered item legitimately has no live agent yet.

    Behavior:
      * At least one of --description/--desc-file/--summary/--scope required.
      * --description and --desc-file are mutually exclusive; --desc-file "-"
        reads the new description from stdin.
      * --summary must be non-empty when provided (mirrors set-summary).
      * --scope replaces the scope list: normalized + deduped + repo-scope
        validated exactly like `queue add` (bypass repo validation with
        SESSION_TASK_REPOS_NO_VALIDATE=1). Group heads are recomputed so
        readiness reflects the new scope; for group-aware incremental token
        edits prefer `update-scope`.
      * Pure metadata edit: no pingme, no claude-event (matches set-summary /
        reprioritize). Records `spec_updated_at` for audit. The updated
        description/summary WILL appear in the next register/done/abandon
        pingme for this item.
    """
    have_desc = getattr(args, "description", None) is not None
    have_desc_file = getattr(args, "desc_file", None) is not None
    have_summary = getattr(args, "summary", None) is not None
    have_scope = bool(getattr(args, "scope", None))

    if have_desc and have_desc_file:
        print(
            "ERROR: --description and --desc-file are mutually exclusive",
            file=sys.stderr,
        )
        sys.exit(1)
    if not (have_desc or have_desc_file or have_summary or have_scope):
        print(
            "ERROR: nothing to update; pass at least one of "
            "--description/--desc-file/--summary/--scope",
            file=sys.stderr,
        )
        sys.exit(1)

    # Resolve the new description text up front (before taking the lock).
    new_description = None
    if have_desc:
        new_description = args.description
    elif have_desc_file:
        try:
            if args.desc_file == "-":
                new_description = sys.stdin.read()
            else:
                with open(args.desc_file, "r") as f:
                    new_description = f.read()
        except OSError as e:
            print(f"ERROR: cannot read --desc-file {args.desc_file!r}: {e}",
                  file=sys.stderr)
            sys.exit(1)
    if new_description is not None:
        new_description = new_description.strip()
        if not new_description:
            print("ERROR: description must be non-empty", file=sys.stderr)
            sys.exit(1)

    new_summary = None
    if have_summary:
        new_summary = (args.summary or "").strip()
        if not new_summary:
            print("ERROR: --summary must be non-empty", file=sys.stderr)
            sys.exit(1)

    # Normalize + validate a replacement scope list (same pipeline as add).
    new_scope = None
    if have_scope:
        scope_split = []
        seen_split = set()
        for raw in args.scope:
            for piece in raw.split(","):
                piece = piece.strip()
                if not piece:
                    continue
                if piece in seen_split:
                    continue
                seen_split.add(piece)
                scope_split.append(piece)
        if not scope_split:
            print("ERROR: --scope, when given, must name at least one token",
                  file=sys.stderr)
            sys.exit(1)
        try:
            new_scope = [_normalize_token(t) for t in scope_split]
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)
        try:
            _validate_repo_scope_tokens(new_scope)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)

    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)

        status = target.get("status")
        if status in ("done", "abandoned"):
            print(
                f"update refused: {args.id} status={status!r} -- nothing to "
                f"correct on a finished item (no --force override for a "
                f"terminal state).",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)

        # GUARD: a LIVE spawned agent means the edit is futile.
        live_agent = _live_agent_for_queue(args.id)
        if live_agent and not getattr(args, "force", False):
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print("", file=sys.stderr)
            bar = "!" * 72
            print(bar, file=sys.stderr)
            print(
                f"!! UPDATE REFUSED: {args.id} HAS A LIVE SPAWNED AGENT "
                f"(agent={live_agent}).",
                file=sys.stderr,
            )
            print(
                "!! Editing the task spec of a running agent is meaningless -- "
                "the agent",
                file=sys.stderr,
            )
            print(
                "!! is already executing against the current description.",
                file=sys.stderr,
            )
            print("!!", file=sys.stderr)
            print(
                "!! To correct the spec: abandon the item, then re-add "
                "(or re-register)", file=sys.stderr,
            )
            print(
                f"!!   session-task queue abandon {args.id} --reason 'spec "
                f"changed mid-flight'", file=sys.stderr,
            )
            print("!!", file=sys.stderr)
            print(
                "!! Override (audited) -- only if you KNOW the agent will "
                "re-read the item", file=sys.stderr,
            )
            print(
                "!! or you are about to abandon it: pass --force.",
                file=sys.stderr,
            )
            print(bar, file=sys.stderr)
            sys.exit(2)

        changes = {}
        if new_description is not None:
            old_desc = target.get("description")
            if new_description != old_desc:
                changes["description"] = {"old": old_desc, "new": new_description}
                target["description"] = new_description
        if new_summary is not None:
            old_sum = target.get("summary") or DEFAULT_SUMMARY
            if new_summary != old_sum:
                changes["summary"] = {"old": old_sum, "new": new_summary}
                target["summary"] = new_summary
        if new_scope is not None:
            old_scope = list(target.get("scope") or [])
            if new_scope != old_scope:
                changes["scope"] = {"old": old_scope, "new": new_scope}
                target["scope"] = new_scope

        if not changes:
            # All requested edits were identical to current values.
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(f"no-op: {args.id} already matches the requested spec")
            return

        target["spec_updated_at"] = _fmt_ts()
        if new_scope is not None:
            # Scope changed -> readiness ordering may shift; recompute heads.
            _recompute_group_heads(items)
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    log_completed(
        f"[queue {args.id} SPEC-UPDATED] fields={','.join(sorted(changes))}"
        + (f" (--force over live agent {live_agent})" if live_agent else ""),
        extra={
            "source": "queue",
            "event": "update",
            "id": args.id,
            "group_id": target.get("group_id"),
            "fields": sorted(changes),
            "forced_over_live_agent": bool(live_agent),
        },
    )

    if getattr(args, "json", False):
        print(json.dumps({"id": args.id, "changes": changes, "item": updated},
                         indent=2))
        return
    print(f"updated: {args.id}")
    for field in ("description", "summary", "scope"):
        if field in changes:
            print(f"  {field}:")
            print(f"    old: {changes[field]['old']}")
            print(f"    new: {changes[field]['new']}")
    if live_agent:
        print(f"  (--force applied over live agent {live_agent})")


def cmd_queue_set_block_reason(args):
    """Update the block_reason on an ALREADY-blocked item, in place.

    Motivation: `queue block <id> --reason ...` only transitions a
    *pending* or *running* item to blocked and REFUSES an already-blocked
    item (the state machine allows pending/running -> blocked). So once an
    item is blocked, the block_reason was frozen -- when the real-world
    situation
    evolved (e.g. "awaiting build #140" after #140 already landed and
    produced its verdict), the only way to refresh the reason was
    abandon + re-add, which destroys the item's identity + audit trail.

    This subcommand mirrors `set-summary`: a pure in-place metadata edit
    that refreshes `block_reason` WITHOUT changing status and WITHOUT
    touching `blocked_at` (the original block timestamp is preserved as
    audit). It records `block_reason_updated_at` so the refresh itself is
    auditable, and keeps the prior reason available in the plain-text /
    --json output.

    Behavior:
      * Item must exist and be in status=blocked. Any other status
        (running, pending, wedged, done, abandoned) REFUSES (exit 1).
        Use `queue block <id> --reason ...` to take a *running* item to
        blocked; this command only EDITS the reason of an item that is
        already blocked.
      * `--reason TEXT` is REQUIRED and must be non-empty (an empty
        reason defeats the operator-attention purpose, same as `block`).
      * Preserves `blocked_at`. Does NOT flip status, does NOT touch
        heartbeat/pid. Idempotent in the sense that re-setting the same
        text just refreshes `block_reason_updated_at`.
      * Pure metadata edit: no pingme, no claude-event by default
        (matches `set-summary`). The refreshed reason WILL appear in the
        next unblock/done/abandon notification for this item.
    """
    new_reason = (args.reason or "").strip()
    if not new_reason:
        print(
            "ERROR: --reason is required for set-block-reason "
            "(an empty reason defeats the operator-attention purpose).",
            file=sys.stderr,
        )
        sys.exit(1)

    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        status = target.get("status")
        if status != "blocked":
            print(
                f"set-block-reason refused: {args.id} status={status!r} "
                f"(must be blocked -- use `queue block <id> --reason ...` to "
                f"block a running item first)",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)

        old_reason = target.get("block_reason") or "(unspecified)"
        target["block_reason"] = new_reason
        target["block_reason_updated_at"] = _fmt_ts()
        # Intentionally DO NOT touch blocked_at or status -- this is a pure
        # in-place reason edit; the original block timestamp is the audit.
        updated = dict(target)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise

    log_completed(
        f"[queue {target['id']} BLOCK-REASON-UPDATED] "
        f"{target.get('description','')} (reason: {new_reason})",
        extra={
            "source": "queue",
            "event": "set-block-reason",
            "id": target["id"],
            "group_id": target.get("group_id"),
            "old_reason": old_reason,
            "reason": new_reason,
        },
    )

    if getattr(args, "json", False):
        print(json.dumps(updated, indent=2))
    else:
        print(f"block_reason updated: {args.id}")
        print(f"  old: {old_reason}")
        print(f"  new: {new_reason}")
        print(f"  blocked_at (preserved): {target.get('blocked_at')}")


def cmd_queue_depend(args):
    """Edit explicit interjob dependencies on an existing queue item.

    `session-task queue depend <id> [--add q-AAA] [--remove q-BBB] [--clear]`

    Storage (since 2026-05-08): each dep is stored as a `task:<id>` scope
    token on the dragged item. The legacy `depends_on` field is no longer
    written; the read-time migration in `_queue_open_locked` translates
    pre-existing entries on next load. `ready_now` flips True only when
    every dep is `done`. Cross-group deps are allowed.

    Architecture (per Andrew's perf brief): WRITE is just a set
    add/remove on the dragged item. NO transitive-closure cache, NO
    cascade work. Cycles are detected lazily on READ via
    ``_has_dep_cycle`` AND prevented at write time (see below).

    --add / --remove accept comma-separated id lists. --clear wipes ALL
    task: scope tokens (regular scope tokens are preserved).

    Safe-edit semantics (the "don't silently re-gate live/terminal work"
    rules — 2026-06-17):

      * Cycle prevention. Before committing, the new edge set is applied
        speculatively and ``_has_dep_cycle`` is run on the dragged item.
        If the edit would introduce a NEW cycle (one not already present
        before the edit), the write is REFUSED (exit 3) and nothing is
        persisted. This is stricter than the old "detect lazily on read,
        warn after the fact" posture: an operator asking for a cyclic
        edge almost always made a mistake, and silently accepting it
        wedges ready_now=false forever. (A pre-existing cycle reachable
        only through OTHER items is not the edit's fault, so removes /
        clears that don't ADD an edge are never blocked by this guard —
        they're how you BREAK a cycle.)

      * done / abandoned items refuse ALL edits (exit 1). The item is
        terminal; re-gating it is meaningless and editing its dep set
        only corrupts the audit trail.

      * running / wedged items: ADDS are refused by default (exit 1)
        and require --force. Rationale: a running item is already past
        the ready_now gate — an agent is actively working it. Refusing
        by default surfaces the likely mistake. --force lets an operator
        who really means it (e.g. correcting a mis-modeled graph
        mid-flight) record the edge anyway.

        DEMOTION (2026-06-22): when a --force add (or a remove that
        leaves an unmet dep) DOES re-gate a running/wedged item — i.e.
        the post-edit dep set has an unmet dep — the item is no longer
        logically running: its work is gated on a dep that isn't done.
        It is therefore DEMOTED to `blocked` (mirroring `queue block`),
        with an auto `block_reason` naming the unmet dep(s). This avoids
        the old "lying" RUNNING+ORPHAN state: previously the status
        stayed `running` while ready_now went false and the agent
        binding went stale, so the exporter's WorkQueueOrphaned alert
        (status="running" + no-live-owner) fired on it. `blocked` is
        the honest state — exempt from the orphan alert, no live owner
        expected — and `queue unblock <id>` resumes it once the dep
        clears. (A force-add that does NOT introduce an unmet dep — e.g.
        the dep is already `done` — leaves the item running, as before.)

        blocked items: ADDS still require --force; a force-add that
        leaves an unmet dep keeps the item blocked (already the honest
        state). REMOVES / --clear on any of these states are always
        allowed (loosening a gate is always safe).

      * pending items: any edit is allowed (adds re-gate ready_now as
        intended; this is the normal case the verbs exist for).
    """
    add_raw = list(getattr(args, "add", None) or [])
    remove_raw = list(getattr(args, "remove", None) or [])
    do_clear = bool(getattr(args, "clear", False))

    if not (add_raw or remove_raw or do_clear):
        print(
            "ERROR: pass at least one of --add, --remove, --clear",
            file=sys.stderr,
        )
        sys.exit(1)

    def _flatten(raw):
        out: list[str] = []
        seen = set()
        for piece_raw in raw:
            for p in str(piece_raw).split(","):
                p = p.strip()
                if not p or p in seen:
                    continue
                seen.add(p)
                out.append(p)
        return out

    to_add = _flatten(add_raw)
    to_remove = _flatten(remove_raw)

    if args.id in to_add:
        print(
            f"ERROR: an item cannot depend on itself ({args.id})",
            file=sys.stderr,
        )
        sys.exit(1)

    fh, data = _queue_open_locked("rw")
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(f"not found: {args.id}", file=sys.stderr)
            sys.exit(1)
        status = target.get("status")
        force = bool(getattr(args, "force", False))
        if status not in ACTIVE_STATUSES:
            # done / abandoned: terminal. Editing the dep set is moot and
            # only muddies the audit trail. Refuse outright.
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                f"ERROR: cannot edit deps on {status} item (terminal state)",
                file=sys.stderr,
            )
            sys.exit(1)
        if status != "pending" and to_add and not force:
            # running / wedged / blocked: ADDING a dep cannot actually
            # re-gate the item (ready_now is only consulted for pending
            # items at spawn time), so a new "depends on X" edge on an
            # already-running item is a lie about state. Refuse the ADD
            # unless --force. Removes / clears are still allowed below
            # (loosening a gate is always safe).
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                f"ERROR: cannot --add deps on {status} item without --force "
                f"(adding a dep does not pause an already-running item; "
                f"the edge would misrepresent state). Removes/--clear are "
                f"allowed; pass --force only if you really mean to record "
                f"the edge on a live item.",
                file=sys.stderr,
            )
            sys.exit(1)

        to_add = _ci_resolve_refs(items, to_add)
        existing_ids = {it["id"] for it in items}
        unknown = [d for d in to_add if d not in existing_ids]
        if unknown:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                "ERROR: --add references unknown queue id(s): "
                + ",".join(unknown),
                file=sys.stderr,
            )
            sys.exit(1)

        before = list(_iter_dep_ids(target))
        # Split the target's scope into task: tokens vs everything else
        # so we can rebuild the task-token slice without disturbing the
        # rest. --clear wipes only task: tokens; regular scope is left
        # intact.
        non_task_scope = [
            t for t in (target.get("scope") or []) if not _is_task_token(t)
        ]
        if do_clear:
            after_deps: list[str] = []
        else:
            after_deps = list(before)

        # Removes first, then adds — so `--add x --remove x` is a no-op
        # rather than a delete (callers passing both for the same id is
        # almost certainly a mistake but we don't bake in surprises).
        if to_remove:
            after_deps = [d for d in after_deps if d not in set(to_remove)]
        for a in to_add:
            if a not in after_deps:
                after_deps.append(a)

        # Cycle PREVENTION (2026-06-17): refuse an edit that would
        # introduce a NEW cycle. We compute the cycle state both before
        # and after the speculative edit so we only blame edits that
        # actually create a cycle — a pre-existing cycle reachable only
        # via OTHER items must not block a remove/clear meant to break it.
        cycle_before = _has_dep_cycle(items, args.id)
        spec_scope = non_task_scope + [f"task:{d}" for d in after_deps]
        saved_scope = target.get("scope")
        target["scope"] = spec_scope
        try:
            cycle_after = _has_dep_cycle(items, args.id)
        finally:
            target["scope"] = saved_scope
        if cycle_after and not cycle_before:
            # The edit created the cycle. Identify which added dep(s)
            # close a loop back to this item so the message is actionable.
            offenders = [
                d for d in to_add
                if d in after_deps and _reaches(items, d, args.id)
            ]
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            print(
                "ERROR: refusing dep edit — it would create a dependency "
                "cycle"
                + (f" via {','.join(offenders)}" if offenders else "")
                + f" (item {args.id} would transitively depend on itself).",
                file=sys.stderr,
            )
            sys.exit(3)

        # Rewrite scope: regular tokens first (preserves user ordering),
        # then task: tokens in dep order. Drop the legacy field if a
        # migration left it lingering.
        target["scope"] = non_task_scope + [f"task:{d}" for d in after_deps]
        target.pop("depends_on", None)
        target["depends_on_updated_at"] = _fmt_ts()

        # Demote a re-gated live item (2026-06-22). A running / wedged item
        # that GAINS an unmet dependency (via --force --add, or a remove
        # that left an unmet dep behind) is no longer logically running:
        # its work is gated on a dep that isn't done. Leaving it `running`
        # produces a "lying" RUNNING+ORPHAN state in the exporter — ready_now
        # is false but status stays running with a now-stale/dead agent
        # binding, so the WorkQueueOrphaned alert (which filters
        # status="running" + no-live-owner) fires on it. A running item with
        # an unmet dep IS logically blocked, so flip it to `blocked` here —
        # mirroring `queue block`, which the exporter labels separately and
        # exempts from the orphan alert. The agent binding goes stale
        # naturally; `blocked` expects no live owner by design.
        by_id_lock = {x.get("id"): x for x in items if x.get("id")}
        unmet_after = [
            d for d in after_deps
            if (by_id_lock.get(d) is None)
            or (by_id_lock[d].get("status") != "done")
        ]
        demoted = False
        if status in RUNNING_STATUSES and unmet_after:
            target["status"] = "blocked"
            target["blocked_at"] = _fmt_ts()
            target["block_reason"] = (
                "auto-blocked: gained unmet dependency via `queue depend` "
                f"(unmet: {','.join(unmet_after)})"
            )
            demoted = True
            # group_head bookkeeping mirrors cmd_queue_block: a blocked item
            # is still the in-flight head of its group.
            _recompute_group_heads(items)
        _ci_block_failed_dependents(items)

        _queue_write_and_unlock(fh, data)
    except Exception:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass
        raise

    # Re-read to compute ready_now under the new edge set.
    fh2, data2 = _queue_open_locked("r")
    items2 = list(data2["items"])
    locked_scopes2 = data2.get("locked_scopes") or {}
    _queue_unlock_readonly(fh2)
    fresh = next((it for it in items2 if it["id"] == args.id), None)
    fresh_deps = list(_iter_dep_ids(fresh)) if fresh else list(after_deps)
    ready = _item_is_ready(items2, fresh, locked_scopes=locked_scopes2) if fresh else False
    cycle = (
        _has_dep_cycle(items2, args.id)
        if (fresh and fresh_deps)
        else False
    )
    # Compute `unmet` (a.k.a. dep_blockers) the same way `queue show` does
    # so the dep-edit output mirrors the rest of the CLI's contract: a dep
    # is "unmet" unless its target exists AND is `done`.
    by_id2 = {x.get("id"): x for x in items2 if x.get("id")}
    unmet = [
        d for d in fresh_deps
        if (by_id2.get(d) is None) or (by_id2[d].get("status") != "done")
    ]
    # Surface a demotion (running/wedged -> blocked) when a re-gating add
    # parked the live item on a now-unmet dep. Read the persisted status
    # for the authoritative post-edit value, but gate `was_demoted` on the
    # PRE-edit status being a live (running/wedged) state — an item that was
    # ALREADY blocked and stayed blocked was not demoted by this edit.
    fresh_status = fresh.get("status") if fresh else None
    was_demoted = (
        status in RUNNING_STATUSES
        and fresh_status == "blocked"
    )

    if getattr(args, "json", False):
        print(json.dumps(
            {
                "id": args.id,
                "depends_on": fresh_deps,
                "added": to_add,
                "removed": to_remove,
                "cleared": do_clear,
                "ready_now": ready,
                "unmet": unmet,
                # `dep_blockers` is the field name `queue add` / `queue show`
                # use; alias it so consumers reading either name work.
                "dep_blockers": unmet,
                "dep_cycle": cycle,
                "status": fresh_status,
                "demoted_to_blocked": was_demoted,
            },
            indent=2,
        ))
    else:
        print(f"deps updated: {args.id}")
        print(f"  before : {before}")
        print(f"  after  : {fresh_deps}")
        print(f"  unmet  : {unmet}")
        print(f"  ready_now: {'true' if ready else 'false'}")
        if was_demoted:
            print(
                f"  demoted: running -> blocked (gained unmet dependency; "
                f"releasing the stale agent binding so the exporter renders "
                f"it BLOCKED, not RUNNING+ORPHAN). `queue unblock {args.id}` "
                f"once the dep clears."
            )
        if cycle:
            # Should be unreachable for edits this verb makes (cycle
            # creation is now refused at write time), but a PRE-EXISTING
            # cycle reachable via other items can still surface here.
            print(
                "  WARNING: a dependency cycle is reachable from this item "
                "(pre-existing — not created by this edit); ready_now will "
                "stay false until the cycle is broken.",
                file=sys.stderr,
            )


def cmd_queue_promote(args):
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        if target.get("status") != "pending":
            print(f"can only promote pending items (status={target.get('status')})", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        # Drop priority low enough to be above everyone else in the group.
        # 1 = highest priority, so "above everyone" means numerically BELOW
        # the group's current minimum (and below the item's own value).
        members = _group_members(items, target["group_id"])
        min_p = min((int(m.get("priority", 5)) for m in members), default=5)
        target["priority"] = min(min_p - 1, int(target.get("priority", 5)) - 1)
        target["promoted_at"] = _fmt_ts()
        # Leave created_at alone -- the priority bump alone reorders the group
        # head (spawn ordering is priority-first via _group_head/_sort_key,
        # with created_at only the tiebreak). Rewriting created_at would
        # destroy the audit trail for no ordering benefit.
        _recompute_group_heads(items)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    print(f"promoted: {args.id} (priority={target['priority']})")


def cmd_queue_reprioritize(args):
    """Set a pending item's priority to an EXPLICIT value, in place.

    Motivation: previously the only way to reorder a same-scope (same-group)
    contender was `abandon` + re-`add` (which destroys the item's identity +
    audit trail) or `promote` (which only bumps to group head). This gives the
    operator a direct, identity-preserving knob: `queue reprioritize <id>
    --priority N`.

    Because spawn-readiness ordering within a group is priority-first
    (`_group_head` -> `_sort_key`: 1 = highest priority, LOWER priority
    number wins, created_at is the tiebreak), lowering an item's priority
    number below its group's current head makes it the next ready-to-spawn
    item WITHOUT abandon+re-add. Raising the number de-prioritizes it behind
    same-group peers.

    Behavior:
      * Item must exist and be in status=pending. Reprioritizing a
        running/wedged/blocked/done/abandoned item is REFUSED (exit 1) -- the
        spawn ordering only consults priority for *pending* heads, so a
        priority edit on an in-flight item would be silently inert.
      * `--priority N` is REQUIRED (any int; 1 = highest priority, lower
        number = higher precedence; 5 is the system default). Recomputes
        group heads so `ready_now` reflects the new ordering immediately.
      * Pure metadata edit: no pingme, no claude-event (matches set-summary /
        promote). Records `priority_updated_at` for audit; keeps the prior
        priority in the output.
    """
    new_priority = int(args.priority)
    fh, data = _live_open("rw", args)
    try:
        items = data["items"]
        target = next((it for it in items if it["id"] == args.id), None)
        if target is None:
            print(f"not found: {args.id}", file=sys.stderr)
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        if target.get("status") != "pending":
            print(
                "can only reprioritize pending items "
                f"(status={target.get('status')}); priority only affects "
                "spawn ordering among pending same-group peers.",
                file=sys.stderr,
            )
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            sys.exit(1)
        old_priority = int(target.get("priority", 5))
        target["priority"] = new_priority
        target["priority_updated_at"] = _fmt_ts()
        _recompute_group_heads(items)
        # Recompute ready_now under the new ordering so callers can decide
        # whether the bump made this item spawnable.
        locked_scopes = data.get("locked_scopes") or {}
        ready_now = _item_is_ready(items, target, locked_scopes=locked_scopes)
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    if getattr(args, "json", False):
        print(json.dumps({
            "id": args.id,
            "old_priority": old_priority,
            "priority": new_priority,
            "ready_now": ready_now,
        }, indent=2))
    else:
        print(f"reprioritized: {args.id}")
        print(f"  old priority: {old_priority}")
        print(f"  new priority: {new_priority}")
        print(f"  ready_now: {'true' if ready_now else 'false'}")


_DURATION_RE = re.compile(r"^(\d+)([dhm])$")


def _parse_duration(s):
    m = _DURATION_RE.match(s)
    if not m:
        raise ValueError(f"bad duration: {s} (use Nd/Nh/Nm)")
    n, unit = int(m.group(1)), m.group(2)
    if unit == "d":
        return timedelta(days=n)
    if unit == "h":
        return timedelta(hours=n)
    return timedelta(minutes=n)


# ---------------------------------------------------------------------------
# Session-store rotation (`session-task queue rotate`)
# ---------------------------------------------------------------------------
#
# Bounds the two unbounded growers under ~/.config/session/. Runs periodically
# from the baked cron (container/cron.d/cw-default job-name `session-rotate`;
# cron.d/cw-host optional row). Idempotent, safe to run any time: it no-ops
# when nothing is over threshold. Every mutation is atomic (temp + os.replace,
# gz via temp + rename) and the completed-tasks roll holds the same flock the
# append path takes, so a concurrent `queue done`/`complete` can't be lost.


def _rotate_queue_logs(max_age_days, max_count, dry_run=False):
    """Prune queue-logs/ transcript archives by age then count.

    Deletes entries (files OR dirs) with an mtime older than ``max_age_days``,
    then, if still over ``max_count``, deletes the oldest-by-mtime entries down
    to the cap. Recent transcripts are always kept so the q-site "View log"
    affordance keeps working on recent Done cards. Never raises: per-entry
    errors are collected and reported. Returns a summary dict.
    """
    result = {
        "dir": str(QUEUE_LOG_ARCHIVE_DIR),
        "scanned": 0,
        "pruned_age": [],
        "pruned_count": [],
        "errors": [],
    }
    if not QUEUE_LOG_ARCHIVE_DIR.is_dir():
        return result

    # Skip the completed-tasks archive if it happens to be nested here; the
    # roller owns those. (Default dirs are siblings, so this is defensive.)
    try:
        archive_real = COMPLETED_ARCHIVE_DIR.resolve()
    except OSError:
        archive_real = None

    entries = []
    for child in QUEUE_LOG_ARCHIVE_DIR.iterdir():
        try:
            if archive_real is not None and child.resolve() == archive_real:
                continue
            mtime = child.stat().st_mtime
        except OSError as exc:
            result["errors"].append(f"stat {child.name}: {exc}")
            continue
        entries.append((mtime, child))
    result["scanned"] = len(entries)

    def _remove(child):
        try:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child)
            else:
                child.unlink()
            return True
        except OSError as exc:
            result["errors"].append(f"remove {child.name}: {exc}")
            return False

    now = datetime.now(timezone.utc).timestamp()
    survivors = []
    if max_age_days and max_age_days > 0:
        cutoff = now - (max_age_days * 86400.0)
        for mtime, child in entries:
            if mtime < cutoff:
                if dry_run or _remove(child):
                    result["pruned_age"].append(child.name)
            else:
                survivors.append((mtime, child))
    else:
        survivors = list(entries)

    # Count cap on whatever survived the age pass. Oldest-by-mtime go first.
    if max_count and max_count > 0 and len(survivors) > max_count:
        survivors.sort(key=lambda t: t[0])  # oldest first
        overflow = len(survivors) - max_count
        for _mtime, child in survivors[:overflow]:
            if dry_run or _remove(child):
                result["pruned_count"].append(child.name)

    return result


def _prune_completed_archives(max_archives, dry_run=False):
    """Cap the number of dated gz segments in COMPLETED_ARCHIVE_DIR.

    Keeps the ``max_archives`` newest ``completed-tasks-*.jsonl.gz`` segments,
    deleting older ones. Best-effort; returns list of pruned filenames.
    """
    pruned = []
    if not COMPLETED_ARCHIVE_DIR.is_dir() or not max_archives or max_archives <= 0:
        return pruned
    segs = sorted(COMPLETED_ARCHIVE_DIR.glob("completed-tasks-*.jsonl.gz"))
    # Lexical sort == chronological (UTC timestamp names sort correctly).
    overflow = len(segs) - max_archives
    if overflow <= 0:
        return pruned
    for seg in segs[:overflow]:
        if dry_run:
            pruned.append(seg.name)
            continue
        try:
            seg.unlink()
            pruned.append(seg.name)
        except OSError:
            pass
    return pruned


def _rotate_completed_tasks(max_bytes, retain, archive_max, dry_run=False):
    """Roll completed-tasks.jsonl when it exceeds ``max_bytes``.

    Keeps the most-recent ``retain`` lines in the live file; moves everything
    older into a dated ``completed-tasks-<UTC>.jsonl.gz`` segment under
    COMPLETED_ARCHIVE_DIR. Retaining the recent tail in the LIVE file is what
    keeps the q-site DONE view (#581, reads the live file) showing recent done
    items across a roll.

    Safety:
      * Holds the completed-tasks flock for the whole read->write, serializing
        against `log_completed`'s append so no row is lost mid-roll.
      * The gz segment is written to a temp file and os.replace'd into place
        BEFORE the live file is truncated, so a crash never loses the archived
        rows (worst case: the segment exists and the live file still has them
        too -- a benign superset, never a gap).
      * The live-file rewrite is atomic (temp + os.replace via
        `_atomic_write_text`).

    Returns a summary dict.
    """
    result = {
        "file": str(COMPLETED_FILE),
        "rolled": False,
        "reason": None,
        "size_before": 0,
        "size_after": 0,
        "archived_lines": 0,
        "retained_lines": 0,
        "archive": None,
        "pruned_archives": [],
    }
    if not COMPLETED_FILE.exists():
        result["reason"] = "no completed-tasks.jsonl"
        return result

    fh = _completed_lock()
    try:
        try:
            size = COMPLETED_FILE.stat().st_size
        except OSError as exc:
            result["reason"] = f"stat failed: {exc}"
            return result
        result["size_before"] = size
        if max_bytes and size <= max_bytes:
            result["reason"] = f"under threshold ({size} <= {max_bytes} bytes)"
            return result

        try:
            raw = COMPLETED_FILE.read_text()
        except OSError as exc:
            result["reason"] = f"read failed: {exc}"
            return result
        lines = raw.splitlines()
        # Preserve exactly; blank lines are dropped on rewrite (they carry no
        # entry and the parser skips them anyway).
        lines = [ln for ln in lines if ln.strip()]

        if retain < 0:
            retain = 0
        if len(lines) <= retain:
            result["reason"] = (
                f"only {len(lines)} lines, <= retain={retain}; nothing to archive"
            )
            return result

        split = len(lines) - retain
        old_lines = lines[:split]
        keep_lines = lines[split:]

        ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        seg_name = f"completed-tasks-{ts}.jsonl.gz"
        seg_path = COMPLETED_ARCHIVE_DIR / seg_name

        if dry_run:
            result.update(
                rolled=True,
                reason="dry-run",
                archived_lines=len(old_lines),
                retained_lines=len(keep_lines),
                archive=seg_name,
            )
            result["pruned_archives"] = _prune_completed_archives(
                archive_max, dry_run=True
            )
            return result

        # 1. Write the gz segment atomically (temp in the archive dir, then
        #    os.replace). Written BEFORE truncating the live file.
        try:
            COMPLETED_ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            result["reason"] = f"archive mkdir failed: {exc}"
            return result
        payload = ("\n".join(old_lines) + "\n").encode("utf-8")
        fd, tmp = tempfile.mkstemp(
            prefix=seg_name + ".", suffix=".tmp", dir=str(COMPLETED_ARCHIVE_DIR)
        )
        try:
            with os.fdopen(fd, "wb") as rawf:
                with gzip.GzipFile(fileobj=rawf, mode="wb", mtime=0) as gz:
                    gz.write(payload)
                rawf.flush()
                os.fsync(rawf.fileno())
            os.replace(tmp, seg_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

        # 2. Now atomically rewrite the live file with just the retained tail.
        _atomic_write_text(COMPLETED_FILE, "\n".join(keep_lines) + "\n")

        result.update(
            rolled=True,
            reason="rolled",
            archived_lines=len(old_lines),
            retained_lines=len(keep_lines),
            archive=seg_name,
        )
        try:
            result["size_after"] = COMPLETED_FILE.stat().st_size
        except OSError:
            pass
        result["pruned_archives"] = _prune_completed_archives(archive_max)
        return result
    finally:
        _completed_unlock(fh)


def cmd_queue_rotate(args):
    """Rotate/archive the unbounded session-store growers (queue-logs +
    completed-tasks.jsonl). Idempotent; safe to run periodically from cron."""
    max_age = (
        args.queue_logs_max_age
        if args.queue_logs_max_age is not None
        else ROTATE_QUEUE_LOGS_MAX_AGE_DAYS
    )
    max_count = (
        args.queue_logs_max_count
        if args.queue_logs_max_count is not None
        else ROTATE_QUEUE_LOGS_MAX_COUNT
    )
    max_bytes = (
        int(args.completed_max_mb * 1024 * 1024)
        if args.completed_max_mb is not None
        else ROTATE_COMPLETED_MAX_BYTES
    )
    retain = (
        args.completed_retain
        if args.completed_retain is not None
        else ROTATE_COMPLETED_RETAIN
    )
    archive_max = ROTATE_COMPLETED_ARCHIVE_MAX

    logs = _rotate_queue_logs(max_age, max_count, dry_run=args.dry_run)
    completed = _rotate_completed_tasks(
        max_bytes, retain, archive_max, dry_run=args.dry_run
    )

    summary = {"dry_run": bool(args.dry_run), "queue_logs": logs, "completed": completed}
    if args.json:
        print(json.dumps(summary, indent=2))
        return

    prefix = "[dry-run] " if args.dry_run else ""
    n_age = len(logs["pruned_age"])
    n_count = len(logs["pruned_count"])
    print(
        f"{prefix}queue-logs: scanned {logs['scanned']}, "
        f"pruned {n_age} (age) + {n_count} (count cap)"
    )
    for err in logs["errors"]:
        print(f"  ! {err}", file=sys.stderr)
    if completed["rolled"]:
        print(
            f"{prefix}completed-tasks: rolled "
            f"({completed['size_before']} bytes) -> archived "
            f"{completed['archived_lines']} lines to {completed['archive']}, "
            f"retained {completed['retained_lines']} in live file"
        )
        if completed["pruned_archives"]:
            print(
                f"{prefix}  pruned {len(completed['pruned_archives'])} "
                f"old archive segment(s)"
            )
    else:
        print(f"completed-tasks: no roll ({completed['reason']})")


def cmd_queue_prune(args):
    cutoff = None
    if args.older_than:
        try:
            cutoff = datetime.now(timezone.utc) - _parse_duration(args.older_than)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            sys.exit(1)

    fh, data = _queue_open_locked("rw")
    try:
        items = data["items"]
        to_remove = []
        for it in items:
            if it.get("status") not in ("done", "abandoned"):
                continue
            if cutoff is None:
                to_remove.append(it)
                continue
            ts_str = it.get("completed_at") or it.get("abandoned_at")
            if not ts_str:
                continue
            try:
                ts = datetime.fromisoformat(ts_str)
            except ValueError:
                continue
            if ts < cutoff:
                to_remove.append(it)
        if args.dry_run:
            print(f"would prune {len(to_remove)} items")
            for it in to_remove:
                print(f"  {it['id']}  {it.get('status')}  {it.get('description','')[:60]}")
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            return
        keep = [it for it in items if it not in to_remove]
        data["items"] = keep
        _queue_write_and_unlock(fh, data)
    except Exception:
        fcntl.flock(fh, fcntl.LOCK_UN)
        fh.close()
        raise
    print(f"pruned {len(to_remove)} items")


def _running_item_has_no_owner(it, agent_qids):
    """True when a `running` item has nothing that could name its owner.

    Owner inputs: a register/assign-time `agent_id`, an explicit `pid`, a
    `workload:`/`hostjob:` scope token (system jobs owned by a process), or
    an active-agents record keyed on the item id (`agent_qids`).
    """
    if it.get("agent_id") or it.get("pid") is not None:
        return False
    if _is_ci_row(it):
        # Passive CI rows are owned by their syncer (`owner` stamp), never by
        # an agent; mirrors cron-queue-check's kind == "ci" exemption.
        return False
    for tok in it.get("scope") or []:
        if isinstance(tok, str) and tok.startswith(("workload:", "hostjob:")):
            return False
    return it.get("id") not in agent_qids


def cmd_queue_banner(args):
    fh, data = _live_open("r", args)
    items = list(data["items"])
    locked_scopes = data.get("locked_scopes") or {}
    _queue_unlock_readonly(fh)
    ready = [it for it in items if _item_is_ready(items, it, locked_scopes=locked_scopes)]
    ready.sort(key=_sort_key)
    pending = [it for it in items if it.get("status") == "pending"]
    running = [it for it in items if it.get("status") == "running"
               and not _is_ci_row(it)]
    wedged = [it for it in items if it.get("status") == "wedged"]
    blocked = [it for it in items if it.get("status") == "blocked"]

    if not ready and not pending and not running and not wedged and not blocked:
        return  # silent when empty -- banner only when something to show

    lines = [
        "",
        "#" * 60,
        "## SESSION-TASK QUEUE — TOP READY ITEMS",
        "#" * 60,
    ]
    # Wedged items lead the banner -- they're the highest-priority operator
    # signal: "you have a stuck agent, attention required".
    if wedged:
        lines.append(f"  !! WEDGED: {len(wedged)} item(s) need operator attention")
        for it in wedged[:5]:
            wr = it.get("wedged_reason") or "no reason"
            lines.append(
                f"     - [{it['id']}] {it.get('description','')[:70]}  ({wr[:40]})"
            )
        lines.append("")
    # Blocked items: parked on an external blocker. Lower urgency than
    # wedged (system isn't broken) but still surfaces in the banner so the
    # operator remembers what's waiting on their decision.
    if blocked:
        lines.append(f"  ~~ BLOCKED: {len(blocked)} item(s) parked on external blocker")
        for it in blocked[:5]:
            br = it.get("block_reason") or "no reason"
            lines.append(
                f"     - [{it['id']}] {it.get('description','')[:70]}  ({br[:40]})"
            )
        lines.append("")
    if ready:
        for it in ready[:5]:
            lines.append(
                f"  * [{it['id']}] pr={it.get('priority',5)} {it['description'][:80]}"
            )
            lines.append(
                f"        scope: {','.join(it.get('scope', []))[:90]}"
            )
    else:
        lines.append("  (no items are READY -- everything is blocked on a running peer or unblocked below)")

    waiting = [it for it in pending if not _item_is_ready(items, it, locked_scopes=locked_scopes)]
    if waiting:
        lines.append("")
        lines.append(f"  Waiting behind a group peer: {len(waiting)} item(s)")
    if running:
        lines.append(f"  In progress (running): {len(running)} item(s)")
        agent_qids = set()
        try:
            st = _load_active_agents_state() or {}
            for rec in st.get("agents") or []:
                if isinstance(rec, dict) and rec.get("queue_id"):
                    agent_qids.add(rec["queue_id"])
        except Exception:
            pass
        ownerless = [it for it in running
                     if _running_item_has_no_owner(it, agent_qids)]
        if ownerless:
            # Post-clear / post-wedge: a `running` row nobody owns usually
            # means the Agent was never fired. Name them, do not just count.
            lines.append(
                f"  !! NO OWNER: {len(ownerless)} running item(s) with no agent "
                "attributed -- fire the Agent, `queue assign <id> --agent <aid>`, "
                "or `queue abandon <id>`")
            for it in ownerless[:8]:
                age = _elapsed_seconds(it.get("registered_at")
                                       or it.get("started_at")
                                       or it.get("created_at"))
                age_s = f"{age // 60}m" if age is not None else "?"
                lines.append(
                    f"     - [{it['id']}] {it.get('description','')[:60]}  (running {age_s})"
                )
    if locked_scopes:
        lines.append(f"  Locked scopes: {len(locked_scopes)} (see `session-task queue locks`)")

    lines.append("#" * 60)
    lines.append("")
    print("\n".join(lines))


# --- migration -----------------------------------------------------------


def _infer_scope_from_text(text):
    """Heuristic scope inference for legacy /tmp/claude-queued-tasks.txt."""
    t = text.lower()
    scope = []

    # agent-proto: mentions
    proto_map = {
        "security-patcher": "agent-proto:security-patcher",
        "security-scanner": "agent-proto:security-scanner",
    }
    for needle, tok in proto_map.items():
        if needle in t and tok not in scope:
            scope.append(tok)

    # repo: mentions
    if "~/repos/example-monorepo" in t or "example-monorepo" in t or "monitoring/docker-compose" in t:
        scope.append("repo:example-monorepo")
    if ".claude/agents" in t or "agents/security-" in t:
        scope.append("repo:claude-config")

    # Dedupe
    seen = set()
    out = []
    for s in scope:
        if s not in seen:
            seen.add(s)
            out.append(s)

    if not out:
        out = ["*"]
    return out


def _parse_legacy_queue(text):
    """Parse /tmp/claude-queued-tasks.txt into a list of (description, scope)."""
    # Items start with "QUEUED" or "QUEUED N" (possibly with trailing punctuation)
    blocks = re.split(r"(?m)^QUEUED[^\n]*\n", text)
    headers = re.findall(r"(?m)^QUEUED[^\n]*", text)
    # Re-zip header + body
    items = []
    for header, body in zip(headers, blocks[1:]):
        # Trim body
        body = body.strip()
        # Use first line after header (or header itself if body is empty) as short desc
        first_line = body.splitlines()[0].strip() if body else header.strip()
        desc = f"{header.strip()} -- {first_line[:160]}"
        full = header + "\n" + body
        scope = _infer_scope_from_text(full)
        items.append((desc, scope, body))
    return items


# ---------------------------------------------------------------------------
# Manual scope locks (added 2026-05-08)
#
# A "lock" is an operator-declared scope token that pauses any pending
# queue item whose scope overlaps it. Use case: queue a follow-up task
# that depends on a real-world condition (a hardware install, a manual
# config change, an out-of-band review) and don't want it to spawn until
# the operator says go. Distinct from `--depends-on` (which waits on
# another queue item) and from in-flight scope conflicts (which clear
# automatically when the running item finishes).
#
# Workflow:
#     session-task queue lock <scope> --reason "wait for hardware"
#     session-task queue add "..." --scope <scope> --summary "..."
#     # ... real-world condition met ...
#     session-task queue unlock <scope>
#
# Stored in queue.json under `locked_scopes`, so the lock survives
# /clear, restart, compaction, and process death.
# ---------------------------------------------------------------------------


def cmd_queue_lock(args):
    """Add <scope> to the locked-scopes set."""
    scope = _normalize_token(args.scope)
    reason = (args.reason or "").strip()
    fh, data = _live_open("rw", args)
    try:
        locked = data.get("locked_scopes") or {}
        was_locked = scope in locked
        prev_reason = locked.get(scope, {}).get("reason", "") if was_locked else ""
        prev_locked_at = locked.get(scope, {}).get("locked_at", "") if was_locked else ""
        if was_locked:
            # Idempotent: keep the original locked_at; refresh reason only if
            # a new one was passed (otherwise leave prior reason untouched).
            new_reason = reason or prev_reason
            locked[scope] = {
                "reason": new_reason,
                "locked_at": prev_locked_at or _fmt_ts(),
            }
        else:
            locked[scope] = {"reason": reason, "locked_at": _fmt_ts()}
        data["locked_scopes"] = locked
        _queue_write_and_unlock(fh, data)
    except Exception:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass
        raise

    if args.json:
        print(json.dumps({
            "scope": scope,
            "reason": locked[scope]["reason"],
            "locked_at": locked[scope]["locked_at"],
            "already_locked": was_locked,
        }, indent=2))
        return

    if was_locked:
        print(f"already locked: {scope} (locked_at={locked[scope]['locked_at']})")
        if reason and reason != prev_reason:
            print(f"  reason updated: {reason!r}")
    else:
        print(f"locked: {scope}")
        if reason:
            print(f"  reason: {reason}")
        print(f"  locked_at: {locked[scope]['locked_at']}")


def cmd_queue_unlock(args):
    """Remove <scope> from the locked-scopes set.

    No-op (exit 0) if the scope wasn't locked. Items previously
    blocked-only-by-the-lock become ready immediately on the next
    readiness evaluation.
    """
    scope = _normalize_token(args.scope)
    fh, data = _live_open("rw", args)
    try:
        locked = data.get("locked_scopes") or {}
        was_locked = scope in locked
        prev = locked.pop(scope, None)
        data["locked_scopes"] = locked
        _queue_write_and_unlock(fh, data)
    except Exception:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass
        raise

    if args.json:
        print(json.dumps({
            "scope": scope,
            "was_locked": was_locked,
            "previous_reason": (prev or {}).get("reason", "") if prev else "",
            "previous_locked_at": (prev or {}).get("locked_at", "") if prev else "",
        }, indent=2))
        return

    if was_locked:
        print(f"unlocked: {scope}")
    else:
        print(f"not locked: {scope} (no-op)")


def cmd_queue_locks(args):
    """List currently locked scopes."""
    fh, data = _live_open("r", args)
    locked = dict(data.get("locked_scopes") or {})
    items = list(data["items"])
    _queue_unlock_readonly(fh)

    rows = []
    for scope, meta in sorted(locked.items()):
        # Count pending items currently parked behind this lock.
        held = 0
        for it in items:
            if it.get("status") != "pending":
                continue
            if scope in _locked_tokens_blocking_item(it, {scope: meta}):
                held += 1
        rows.append({
            "scope": scope,
            "reason": (meta or {}).get("reason", ""),
            "locked_at": (meta or {}).get("locked_at", ""),
            "items_held": held,
        })

    if args.json:
        print(json.dumps(rows, indent=2))
        return

    if not rows:
        print("(no locked scopes)")
        return

    print(f"{'SCOPE':40} {'LOCKED_AT':32} {'HELD':4} REASON")
    for r in rows:
        scope_str = r["scope"]
        if len(scope_str) > 39:
            scope_str = scope_str[:36] + "..."
        print(
            f"{scope_str:40} {r['locked_at']:32} {r['items_held']:<4} "
            f"{r['reason']}"
        )


def cmd_queue_migrate(args):
    src = Path(args.from_file).expanduser()
    if not src.exists():
        print(f"ERROR: source does not exist: {src}", file=sys.stderr)
        sys.exit(1)
    text = src.read_text()
    parsed = _parse_legacy_queue(text)
    if not parsed:
        print("No items parsed. Nothing to migrate.")
        return
    print(f"Parsed {len(parsed)} items from {src}")
    for i, (desc, scope, body) in enumerate(parsed, 1):
        print(f"  {i}. scope={scope}")
        print(f"      {desc[:100]}")
    if not args.yes:
        print("Re-run with --yes to commit.")
        return

    # Actually add each as a queue item.
    # Use moderate priority 5 and --created-by migrate
    added = []
    for desc, scope, body in parsed:
        ns = argparse.Namespace(
            description=desc,
            scope=scope,
            priority=5,
            context=json.dumps({"legacy_body": body}),
            created_by="migrate",
            json=True,
        )
        # Inline version of cmd_queue_add so we can collect IDs.
        try:
            norm_scope = [_normalize_token(t) for t in scope]
        except ValueError as e:
            print(f"ERROR on item: {e}", file=sys.stderr)
            continue
        try:
            context = json.loads(ns.context) if ns.context else None
        except json.JSONDecodeError:
            context = None

        fh, data = _queue_open_locked("rw")
        try:
            items = data["items"]
            overlapping = _group_ids_overlapping(items, norm_scope)
            if len(overlapping) == 0:
                group_id = _new_group_id()
            elif len(overlapping) == 1:
                group_id = overlapping[0]
            else:
                group_id = _new_group_id()
                for it in items:
                    if it.get("group_id") in overlapping:
                        it["group_id"] = group_id
                log_completed(
                    f"[queue merge] {len(overlapping)} groups merged into {group_id}",
                    extra={"source": "queue", "event": "merge",
                           "merged_groups": overlapping, "new_group_id": group_id},
                )
            new_id = _new_id()
            existing_ids = {it["id"] for it in items}
            while new_id in existing_ids:
                new_id = _new_id()
            item = {
                "id": new_id,
                "description": desc,
                "summary": DEFAULT_SUMMARY,
                "scope": norm_scope,
                "group_id": group_id,
                "group_head": False,
                "status": "pending",
                "priority": 5,
                "created_at": _fmt_ts(),
                "created_by": "migrate",
            }
            if context is not None:
                item["context"] = context
            items.append(item)
            _recompute_group_heads(items)
            _queue_write_and_unlock(fh, data)
            added.append(new_id)
        except Exception:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            raise

    print(f"Migrated {len(added)} items: {added}")


# ---------------------------------------------------------------------------
# Arg parsing + dispatch
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Passive CI rows (`kind: "ci"`).
#
# A CI row mirrors one external CI run (or one job of a run) into the queue so
# the minisite / multitail show CI progress next to agent work, and so an item
# can `--depends-on` a run. The rows are PASSIVE: an external syncer
# creates and updates them through `queue ci upsert` / `queue ci
# close`; nothing in the queue ever "runs" them. Consequently:
#
#   * they hold NO scope (scope is always `[]`), so they never serialize
#     against, nor appear in the group of, another item -- `ready_now` of
#     every other item is unaffected by their existence;
#   * they have no owner, agent, pid or heartbeat, so every owner/heartbeat
#     based check (queue-stuck, queue-orphaned, stale-ready, the unacked
#     agent-completion gate, block-abuse, the work-queue exporter) must skip
#     them. The default `queue list` / `list --ready` hide them; the Rust
#     `queue-check` / `stale-ready-check` read `queue list --all --json` and so
#     never see them either. `queue list --ci` / `--ci-only` and `queue ci
#     list` show them.
#   * their liveness is the syncer's `last_synced` stamp instead: `queue ci
#     check` emits `queue-ci-stale` (once per row per reason) when a row has
#     not been synced for a while or has been open longer than a max run
#     duration -- the "alert me if the reaper stops reaping" signal.
#
# Lifecycle / status mapping (so every existing consumer keeps working):
#
#   open        status=running                      (ci.outcome unset)
#   success     status=done                         ci.outcome=success
#   failure /   status=abandoned                    ci.outcome=failure|cancelled|skipped
#   cancelled /
#   skipped
#
# Dependencies: `status == done` already means "dep satisfied", and a CI row
# is only ever `done` on success, so the ordinary readiness rule gives the
# required outcome-aware semantics for free: an item depending on a CI row is
# ready ONLY on success. The part that needs code is the failure side: a
# dependent of a non-successful CI row is moved to `blocked` (reason naming
# the run) and a `queue-dep-failed` event is emitted, so it neither runs nor
# waits forever (`_ci_block_failed_dependents`).
# ---------------------------------------------------------------------------

CI_KIND = "ci"
CI_OUTCOMES = ("success", "failure", "cancelled", "skipped")
CI_DEFAULT_STALE_SYNC_MIN = 15
CI_DEFAULT_MAX_RUN_MIN = 240
CI_CREATED_BY = "ci-sync"

# `ci:<provider>:<repo>#<run>[:<job>]` -- a dependency target by run reference.
_CI_REF_RE = re.compile(
    r"^ci:(?P<provider>[^:#\s]+):(?P<repo>[^#\s]+)#(?P<run>[^:\s]+)"
    r"(?::(?P<job>.+))?$"
)

# Events produced while mutating under the queue lock; flushed by main() after
# the lock is released (same pattern as _HOSTJOB_PENDING_EVENTS).
_CI_PENDING_EVENTS = []


def _is_ci_row(it):
    return isinstance(it, dict) and it.get("kind") == CI_KIND


def _ci_key(provider, repo, run, job=""):
    return (
        (provider or "").strip().lower(),
        (repo or "").strip().lower(),
        str(run if run is not None else "").strip(),
        (job or "").strip(),
    )


def _ci_row_key(it):
    ci = it.get("ci") or {}
    return _ci_key(ci.get("provider"), ci.get("repo"), ci.get("run"),
                   ci.get("job"))


def _ci_find(items, key):
    for it in items:
        if _is_ci_row(it) and _ci_row_key(it) == key:
            return it
    return None


def _ci_label(it):
    """`provider repo#run[ job]` -- how a run is named in text."""
    ci = it.get("ci") or {}
    job = f" {ci['job']}" if ci.get("job") else ""
    return f"{ci.get('provider', '?')} {ci.get('repo', '?')}#{ci.get('run', '?')}{job}"


def _ci_is_open(it):
    return _is_ci_row(it) and it.get("status") == "running"


def _ci_new_row(key, *, created_by=CI_CREATED_BY):
    provider, repo, run, job = key
    now = _fmt_ts()
    row = {
        "id": _new_id(),
        "kind": CI_KIND,
        "description": "",
        "summary": "",
        "scope": [],
        "group_id": _new_group_id(),
        "group_head": False,
        "status": "running",
        "priority": 5,
        "created_at": now,
        "started_at": now,
        "created_by": created_by or CI_CREATED_BY,
        "ci": {
            "provider": provider,
            "repo": repo,
            "run": run,
            "job": job,
            "status": "queued",
            "outcome": "",
            "url": "",
            "branch": "",
            "sha": "",
            "parent": "",
            "log_ref": "",
            "last_synced": now,
        },
    }
    _ci_refresh_text(row)
    return row


def _ci_owner_label(row):
    """`<syncer> syncer (<provider>)` -- who creates, updates and reaps a CI row."""
    ci = row.get("ci") or {}
    who = row.get("created_by") or CI_CREATED_BY
    return f"{who} syncer ({ci.get('provider') or '?'})"


def _ci_refresh_text(row):
    label = _ci_label(row)
    ci = row.get("ci") or {}
    row["description"] = f"CI {label}"
    bits = [f"CI {label}"]
    if ci.get("branch"):
        bits.append(f"({ci['branch']})")
    if row.get("status") != "running" and ci.get("outcome"):
        bits.append(f"-> {ci['outcome']}")
    elif ci.get("status"):
        bits.append(f"[{ci['status']}]")
    row["summary"] = " ".join(bits)[:200]


def _ci_resolve_refs(items, tokens):
    """Replace `ci:<provider>:<repo>#<run>[:<job>]` dependency targets with the
    queue id of the matching CI row, creating an open placeholder row when the
    syncer has not reported that run yet (so a dependency can be declared
    before the first upsert). Non-ci tokens pass through untouched. Returns
    the new token list; mutates `items` only when a placeholder is created."""
    out = []
    for tok in tokens:
        m = _CI_REF_RE.match(tok) if isinstance(tok, str) else None
        if not m:
            out.append(tok)
            continue
        key = _ci_key(m.group("provider"), m.group("repo"), m.group("run"),
                      m.group("job") or "")
        row = _ci_find(items, key)
        if row is None:
            row = _ci_new_row(key)
            row["ci"]["placeholder"] = True
            items.append(row)
        out.append(row["id"])
    return out


def _ci_block_failed_dependents(items):
    """Move every PENDING item that depends on a CI row which closed without
    `success` to `blocked`, with a reason naming the failed run. Returns the
    list of blocked items; queues one `queue-dep-failed` event per item on
    `_CI_PENDING_EVENTS` (flushed after the lock drops).

    Idempotent: a blocked item is no longer pending so it is never re-blocked,
    and only the operator's `queue unblock` returns it to pending (after which
    it must be re-pointed, `queue depend --remove <ci-id>`, or the run
    re-opened and succeed)."""
    by_id = {it.get("id"): it for it in items if it.get("id")}
    blocked = []
    for it in items:
        if it.get("status") != "pending" or _is_ci_row(it):
            continue
        failed = None
        for dep_id in _iter_dep_ids(it):
            dep = by_id.get(dep_id)
            if (_is_ci_row(dep) and dep.get("status") == "abandoned"
                    and (dep.get("ci") or {}).get("outcome") != "success"):
                failed = dep
                break
        if failed is None:
            continue
        ci = failed.get("ci") or {}
        outcome = ci.get("outcome") or "failure"
        url = f" {ci['url']}" if ci.get("url") else ""
        reason = (
            f"CI dependency {failed['id']} ({_ci_label(failed)}) finished "
            f"{outcome}{url}; refusing to run. Re-run CI then "
            f"`session-task queue ci upsert --reopen ...`, or drop the edge "
            f"with `session-task queue depend {it['id']} --remove "
            f"{failed['id']}`, then `queue unblock {it['id']}`."
        )
        it["status"] = "blocked"
        it["blocked_at"] = _fmt_ts()
        it["block_reason"] = reason
        it["blocked_by_ci"] = failed["id"]
        blocked.append(it)
        _CI_PENDING_EVENTS.append({
            "tag": "queue-dep-failed",
            "message": (
                f"queue dependency FAILED: {it['id']} ({_item_summary(it)}) "
                f"blocked -- CI {_ci_label(failed)} finished {outcome}"
            ),
            "data": {
                "queue_id": it["id"],
                "ci_queue_id": failed["id"],
                "ci_provider": ci.get("provider", ""),
                "ci_repo": ci.get("repo", ""),
                "ci_run": ci.get("run", ""),
                "ci_job": ci.get("job", ""),
                "outcome": outcome,
                "url": ci.get("url", ""),
                "summary": _item_summary(it),
                "block_reason": reason,
            },
            "priority": "normal",
        })
    if blocked:
        _recompute_group_heads(items)
    return blocked


def _flush_ci_events():
    events = list(_CI_PENDING_EVENTS)
    del _CI_PENDING_EVENTS[:]
    for ev in events:
        _claude_event_notify(
            ev["tag"], ev["message"], ev["data"],
            priority=ev.get("priority", "low"),
        )


def _ci_row_view(it):
    """Flat JSON view of a CI row for `queue ci list/upsert --json`."""
    ci = it.get("ci") or {}
    out = {
        "id": it.get("id"),
        "status": it.get("status"),
        "outcome": ci.get("outcome", ""),
        "provider": ci.get("provider", ""),
        "repo": ci.get("repo", ""),
        "run": ci.get("run", ""),
        "job": ci.get("job", ""),
        "ci_status": ci.get("status", ""),
        "url": ci.get("url", ""),
        "branch": ci.get("branch", ""),
        "sha": ci.get("sha", ""),
        "parent": ci.get("parent", ""),
        "last_synced": ci.get("last_synced", ""),
        "created_at": it.get("created_at", ""),
        "completed_at": it.get("completed_at") or it.get("abandoned_at") or "",
    }
    return out


def _ci_select(items, args):
    """Find the target row for close: --id, or provider+repo+run[+job]."""
    if getattr(args, "id", None):
        row = next((it for it in items if it.get("id") == args.id), None)
        if row is not None and not _is_ci_row(row):
            print(f"ERROR: {args.id} is not a CI row", file=sys.stderr)
            sys.exit(2)
        return row, None
    if not (args.provider and args.repo and args.run):
        print("ERROR: pass --id, or --provider, --repo and --run",
              file=sys.stderr)
        sys.exit(2)
    key = _ci_key(args.provider, args.repo, args.run, args.job or "")
    return _ci_find(items, key), key


def cmd_queue_ci_upsert(args):
    """Create or update the CI row for one run (or run+job). Idempotent.

    Stamps `ci.last_synced` on EVERY call -- that stamp is the syncer's
    liveness signal (see `queue ci check`) -- so a syncer should upsert each
    open run on every poll, even when nothing changed. Prints the queue id
    (one line) so it can be fed to `--depends-on`; `--json` prints the row.
    A row that is already closed is left alone (its outcome is final) unless
    `--reopen` is passed."""
    for name in ("provider", "repo", "run"):
        if not str(getattr(args, name, "") or "").strip():
            print(f"ERROR: --{name} is required", file=sys.stderr)
            sys.exit(2)
    key = _ci_key(args.provider, args.repo, args.run, args.job or "")
    fh, data = _live_open("rw", args, ci=True)
    created = False
    note = ""
    try:
        items = data["items"]
        row = _ci_find(items, key)
        if row is None:
            row = _ci_new_row(key, created_by=args.created_by)
            items.append(row)
            created = True
        ci = row["ci"]
        closed = row.get("status") in TERMINAL_STATUSES
        if closed and not args.reopen:
            note = (f"{row['id']} already closed "
                    f"({ci.get('outcome') or row.get('status')}); not updated "
                    f"(use --reopen to re-run it)")
        else:
            if closed and args.reopen:
                row["status"] = "running"
                for k in ("completed_at", "abandoned_at", "abandon_reason"):
                    row.pop(k, None)
                ci["outcome"] = ""
                ci.pop("alerts", None)
                row["reopened_at"] = _fmt_ts()
            if args.status:
                ci["status"] = args.status
            for field, val in (("url", args.url), ("branch", args.branch),
                               ("sha", args.sha), ("parent", args.parent),
                               ("log_ref", args.log_ref)):
                if val is not None and val != "":
                    ci[field] = val
            ci.pop("placeholder", None)
            if getattr(args, "pr_url", None):
                ci["pr_url"] = args.pr_url
            # The syncer owns and reaps this row: stamp it (every upsert, so
            # older rows backfill) so `queue show`, the owner resolvers and the
            # minisite never report a CI row as ownerless.
            row["owner"] = _ci_owner_label(row)
            ci["last_synced"] = _fmt_ts()
            _ci_refresh_text(row)
        # A late-created row could already be a failed dependency target only
        # via --reopen paths; sweep so dependents of a re-failed run block.
        _ci_block_failed_dependents(items)
        _queue_write_and_unlock(fh, data)
    except BaseException:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass
        raise
    if note:
        print(note, file=sys.stderr)
    if args.json:
        view = _ci_row_view(row)
        view["created"] = created
        print(json.dumps(view, indent=2))
    else:
        print(row["id"])
        print(f"{'created' if created else 'updated'}: {row['id']} "
              f"{_ci_label(row)}", file=sys.stderr)


def cmd_queue_ci_close(args):
    """Close a CI row with a final outcome (success|failure|cancelled|skipped).

    success -> status=done; any other outcome -> status=abandoned (with
    ci.outcome recording which). Dependents of a non-success row are moved to
    `blocked` and a `queue-dep-failed` event is emitted per dependent. A row
    that was never upserted is created already-closed (the syncer may first
    see a run after it finished). Closing an already-closed row with the SAME
    outcome is a no-op; with a different outcome it is refused (exit 3) --
    re-open with `queue ci upsert --reopen` first."""
    outcome = args.outcome
    fh, data = _live_open("rw", args, ci=True)
    try:
        items = data["items"]
        row, key = _ci_select(items, args)
        if row is None:
            if key is None:
                fcntl.flock(fh, fcntl.LOCK_UN)
                fh.close()
                print(f"not found: {args.id}", file=sys.stderr)
                sys.exit(1)
            row = _ci_new_row(key)
            items.append(row)
        ci = row["ci"]
        if row.get("status") in TERMINAL_STATUSES:
            same = (ci.get("outcome") or "") == outcome
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
            if same:
                print(row["id"])
                print(f"already closed: {row['id']} ({outcome})",
                      file=sys.stderr)
                return
            print(f"ERROR: {row['id']} already closed as "
                  f"{ci.get('outcome') or row.get('status')!r}; "
                  f"re-open it with `queue ci upsert --reopen` first",
                  file=sys.stderr)
            sys.exit(3)
        now = _fmt_ts()
        ci["outcome"] = outcome
        ci["last_synced"] = now
        ci.pop("placeholder", None)
        if args.url:
            ci["url"] = args.url
        if args.status:
            ci["status"] = args.status
        else:
            ci["status"] = outcome
        if outcome == "success":
            row["status"] = "done"
            row["completed_at"] = now
        else:
            row["status"] = "abandoned"
            row["abandoned_at"] = now
            row["abandon_reason"] = (
                f"ci {outcome}" + (f": {args.reason}" if args.reason else "")
            )
        row["group_head"] = False
        _ci_refresh_text(row)
        dependents = [
            it for it in items
            if it.get("id") != row["id"]
            and row["id"] in list(_iter_dep_ids(it))
        ]
        blocked = _ci_block_failed_dependents(items)
        if outcome == "success" and dependents:
            _CI_PENDING_EVENTS.append({
                "tag": "queue-done",
                "message": f"queue done: {row['id']} ({_item_summary(row)})",
                "data": {
                    "queue_id": row["id"],
                    "group_id": row.get("group_id"),
                    "scope": [],
                    "summary": _item_summary(row),
                    "ci": "true",
                    "dependents": [d["id"] for d in dependents],
                },
                "priority": "low",
            })
        _queue_write_and_unlock(fh, data)
    except SystemExit:
        raise
    except BaseException:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass
        raise
    if args.json:
        view = _ci_row_view(row)
        view["blocked_dependents"] = [b["id"] for b in blocked]
        print(json.dumps(view, indent=2))
    else:
        print(row["id"])
        extra = (f"; blocked dependents: {','.join(b['id'] for b in blocked)}"
                 if blocked else "")
        print(f"closed: {row['id']} {_ci_label(row)} -> {outcome}{extra}",
              file=sys.stderr)


def cmd_queue_ci_list(args):
    fh, data = _queue_open_locked("r")
    items = list(data["items"])
    _queue_unlock_readonly(fh)
    rows = [it for it in items if _is_ci_row(it)]
    if not args.all:
        rows = [it for it in rows if it.get("status") == "running"]
    if args.parent:
        rows = [it for it in rows
                if (it.get("ci") or {}).get("parent") == args.parent]
    if args.provider:
        rows = [it for it in rows
                if (it.get("ci") or {}).get("provider", "").lower()
                == args.provider.strip().lower()]
    rows.sort(key=lambda it: it.get("created_at", ""))
    if args.json:
        print(json.dumps([_ci_row_view(it) for it in rows], indent=2))
        return
    if not rows:
        print("(no ci rows)")
        return
    print(f"{'ID':22} {'ST':10} {'OUTCOME':10} {'PARENT':22} RUN")
    for it in rows:
        ci = it.get("ci") or {}
        print(f"{it['id']:22} {it.get('status', ''):10} "
              f"{ci.get('outcome') or '-':10} {ci.get('parent') or '-':22} "
              f"{_ci_label(it)}  synced {ci.get('last_synced', '?')}")


def _ci_check_thresholds(args):
    stale_sync = args.stale_sync_min
    if stale_sync is None:
        stale_sync = _env_num("SESSION_TASK_CI_STALE_SYNC_MIN",
                              CI_DEFAULT_STALE_SYNC_MIN, float)
    max_run = args.max_run_min
    if max_run is None:
        max_run = _env_num("SESSION_TASK_CI_MAX_RUN_MIN",
                           CI_DEFAULT_MAX_RUN_MIN, float)
    return float(stale_sync), float(max_run)


def cmd_queue_ci_check(args):
    """Alert when the CI syncer stops reaping.

    CI rows have no agent heartbeat, so this is their liveness check. For each
    OPEN CI row emit a `queue-ci-stale` claude-event when
      * `ci.last_synced` is older than --stale-sync-min  (reason `stale-sync`:
        the syncer stopped updating it -- it died, or lost the run), or
      * the row has been open longer than --max-run-min   (reason `max-run`:
        it was never closed, or the run is hung).
    Each (row, reason) fires ONCE: the emit is recorded in `ci.alerts` under
    the lock so the next tick stays quiet. Re-opening a row clears its
    record. Prints one line per alert. `--dry-run` prints and records
    nothing. Defaults: env SESSION_TASK_CI_STALE_SYNC_MIN (15) and
    SESSION_TASK_CI_MAX_RUN_MIN (240); `claude-watch queue-check` passes its
    `[queue_check] ci_stale_sync_min` / `ci_max_run_min` config values."""
    stale_sync_min, max_run_min = _ci_check_thresholds(args)
    now = datetime.now(timezone.utc)
    fh, data = _live_open("rw", args)
    alerts = []
    try:
        items = data["items"]
        for row in items:
            if not _ci_is_open(row):
                continue
            ci = row.setdefault("ci", {})
            done_alerts = ci.get("alerts") or {}
            synced = _parse_iso(ci.get("last_synced")) or _parse_iso(
                row.get("created_at"))
            opened = _parse_iso(row.get("created_at"))
            reasons = []
            if (synced is not None and "stale-sync" not in done_alerts
                    and (now - synced).total_seconds() > stale_sync_min * 60):
                reasons.append(("stale-sync", (now - synced).total_seconds()))
            if (opened is not None and "max-run" not in done_alerts
                    and (now - opened).total_seconds() > max_run_min * 60):
                reasons.append(("max-run", (now - opened).total_seconds()))
            for reason, age in reasons:
                alerts.append((row, reason, age))
                if not args.dry_run:
                    done_alerts[reason] = _fmt_ts()
                    ci["alerts"] = done_alerts
        if args.dry_run:
            _queue_unlock_readonly(fh)
        else:
            _queue_write_and_unlock(fh, data)
    except BaseException:
        try:
            fcntl.flock(fh, fcntl.LOCK_UN)
            fh.close()
        except Exception:
            pass
        raise
    for row, reason, age in alerts:
        ci = row.get("ci") or {}
        mins = int(age // 60)
        if reason == "stale-sync":
            msg = (f"CI row {row['id']} ({_ci_label(row)}) has not been "
                   f"synced for {mins}m (limit {int(stale_sync_min)}m): the "
                   f"CI syncer may have stopped reaping")
        else:
            msg = (f"CI row {row['id']} ({_ci_label(row)}) has been open "
                   f"{mins}m (max {int(max_run_min)}m): never closed, or the "
                   f"run is hung")
        print(f"{reason}: {msg}")
        if args.dry_run:
            continue
        _claude_event_notify(
            "queue-ci-stale", f"queue CI stale: {msg}",
            {
                "queue_id": row["id"],
                "reason": reason,
                "age_min": mins,
                "ci_provider": ci.get("provider", ""),
                "ci_repo": ci.get("repo", ""),
                "ci_run": ci.get("run", ""),
                "ci_job": ci.get("job", ""),
                "url": ci.get("url", ""),
                "last_synced": ci.get("last_synced", ""),
                "parent": ci.get("parent", ""),
                "action": (
                    "The syncer should close this row (`session-task queue ci "
                    "close ...`); if it is gone, close or abandon the row by "
                    "hand: `session-task queue ci close --id <id> --outcome "
                    "cancelled`."
                ),
            },
            priority="normal",
        )


def build_parser():
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = parser.add_subparsers(dest="command")

    # Layer 1 (single-slot resume action)
    p_set = sub.add_parser("set", help="Set a resume action")
    p_set.add_argument("description", nargs="?",
                       help="What to do on resume (or use --desc-file)")
    p_set.add_argument("--desc-file", metavar="FILE|-",
                       help="Read the text from FILE, or stdin with '-' "
                            "(use a QUOTED heredoc: --desc-file - <<'EOF')")
    p_set.add_argument("--context", "-c", help="JSON context/state")

    p_append = sub.add_parser("append", help="Append to existing action")
    p_append.add_argument("text", help="Text to append")

    sub.add_parser("get", help="Print as JSON (silent if empty)")
    sub.add_parser("show", help="Pretty-print current action")
    sub.add_parser("clear", help="Mark done and remove")
    sub.add_parser("banner", help="Output for session-resume (internal)")

    p_complete = sub.add_parser("complete", help="Log a completed task")
    p_complete.add_argument("description", nargs="?",
                            help="What was completed (or use --desc-file)")
    p_complete.add_argument("--desc-file", metavar="FILE|-",
                            help="Read the text from FILE, or stdin with '-' "
                                 "(use a QUOTED heredoc: --desc-file - <<'EOF')")

    p_history = sub.add_parser("history", help="Show last N completed tasks")
    p_history.add_argument("-n", "--count", type=int, default=10)
    p_history.add_argument(
        "--since",
        help="Filter to entries newer than this duration (e.g. 1h, 24h, 7d)",
    )
    p_history.add_argument(
        "--layer",
        choices=["resume", "queue", "all"],
        default="all",
        help="Filter by layer (resume=single-slot, queue=queue items, all=both)",
    )
    p_history.add_argument(
        "--no-scope", action="store_true",
        help="Do not append scope line under queue entries",
    )
    p_history_raw = sub.add_parser(
        "history-raw", help="Raw output for session-resume (internal)"
    )
    p_history_raw.add_argument(
        "--since", default="7d",
        help="Time window for history-raw (default: 7d)",
    )
    p_history_raw.add_argument(
        "--n-resume", type=int, default=5,
        help="Max resume-action entries to show (default: 5)",
    )
    p_history_raw.add_argument(
        "--n-queue", type=int, default=5,
        help="Max queue completion entries to show (default: 5)",
    )

    # Layer 2 (queue)
    p_queue = sub.add_parser("queue", help="Task queue with scope-based groups")
    qsub = p_queue.add_subparsers(dest="qcmd")

    q_add = qsub.add_parser(
        "add", help="Add item",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        description=(
            "PREFERRED form for any free text (safe against backticks, "
            "$(...), $VARS):\n\n"
            "  session-task queue add --scope repo:X --summary 'short headline' "
            "--desc-file - <<'EOF'\n"
            "  Any text, including `cmd` and $(cmd) and $VARS, stored literally.\n"
            "  EOF\n\n"
            "Never put free text in a double-quoted argument: bash expands "
            "backticks and $(...) BEFORE this CLI starts (and RUNS them). "
            "Use a quoted heredoc ('EOF'), a single-quoted string, or a file."
        ),
    )
    q_add.add_argument(
        "description", nargs="?",
        help="Inline description (or use --desc-file; exactly one required)",
    )
    q_add.add_argument(
        "--desc-file", metavar="FILE|-",
        help="Read the description from FILE, or stdin with '-' (heredoc)",
    )
    q_add.add_argument(
        "--summary-file", metavar="FILE|-",
        help="Read the summary from FILE, or stdin with '-' "
             "(exclusive with --summary; only one of the file flags may be '-')",
    )
    q_add.add_argument(
        "--scope",
        action="append",
        required=True,
        help=(
            "Scope token(s) for serialization. Repeatable; comma-separated "
            "values also accepted. Token types: "
            "file:<path> (prefix-match), "
            "repo:<name> (whole-repo claim -- overlaps any path:<name>/... "
            "in the same repo; <name> MUST be a directory in the repos dir "
            "$SESSION_TASK_REPOS_DIR (default ~/repos) or the add is "
            "rejected -- set SESSION_TASK_REPOS_NO_VALIDATE=1 to bypass), "
            "path:<repo>/<subdir> (sub-repo claim; siblings disjoint, "
            "prefix-match within the same repo), "
            "resource:<name>, book:<name>, agent-proto:<name>, "
            "task:<queue-id> (inert dep marker -- see --depends-on), "
            "'*' (universal -- use sparingly)."
        ),
    )
    q_add.add_argument(
        "--summary",
        help=(
            "One-line (~10 word) human-readable headline. Surfaces verbatim "
            "in pingme queue-started/done/abandoned notifications. "
            "Soft-required: omitting it prints a stderr warning and the "
            "pingme message reads '(no summary)'. Use `queue set-summary "
            "<id> \"text\"` to add one after the fact."
        ),
    )
    q_add.add_argument(
        "--priority", type=int, default=5,
        help=(
            "Spawn-ordering priority (int). 1 = highest priority; lower "
            "number = higher precedence. Default 5. Used to break ties "
            "among same-scope pending items (FIFO by created_at otherwise)."
        ),
    )
    q_add.add_argument("--context")
    q_add.add_argument("--created-by")
    q_add.add_argument(
        "--remote-host",
        default=None,
        help=(
            "Marks the row as created on behalf of a REMOTE host (its "
            "runner state lives there, not here). Stored as "
            "`hostjob_host`; the hostjob reconciler then never infers death "
            "from a missing local state dir for this row. Used by "
            "`hostjob` when it registers through a remote queue transport."
        ),
    )
    q_add.add_argument(
        "--depends-on",
        action="append",
        default=[],
        help=(
            "Queue id(s) this new item is blocked on. Sugar for adding "
            "`task:<id>` scope tokens (the canonical surface as of "
            "2026-05-08): each dep is materialized as a `task:<id>` token "
            "in scope. Each dep must be a known queue id at add time; "
            "ready_now flips True only when every dep is 'done'. The "
            "lock machinery operates on the same tokens, so "
            "`queue lock task:<id>` parks every pending item depending "
            "on <id>. Comma-separated values and repeated flags both work."
        ),
    )
    q_add.add_argument("--json", action="store_true")
    q_add.add_argument(
        "--force-enqueue",
        action="store_true",
        help=(
            "Bypass the hard-fail `workload:<label>` manual-queueing refusal "
            "(audited). The `workload run` runner passes this flag on its "
            "auto-add path so workload-driven queueing keeps working. Manual "
            "`queue add --scope workload:<label>` calls otherwise exit 3 -- "
            "use `workload run <label>` instead so the queue scope matches "
            "the tmux pane label. Also accepted (no-op) for back-compat with "
            "callers that still pass it from the pre-2026-05-19 era when it "
            "bypassed an add-time scope-conflict hard-fail (now soft-serialize)."
        ),
    )

    q_list = qsub.add_parser("list", help="List items (default: pending+running+wedged)")
    q_list.add_argument("--ready", action="store_true")
    q_list.add_argument("--all", action="store_true")
    q_list.add_argument("--group")
    q_list.add_argument(
        "--ci", action="store_true",
        help="Also show passive CI rows (hidden by default).")
    q_list.add_argument(
        "--ci-only", action="store_true", help="Show ONLY passive CI rows.")
    q_list.add_argument("--json", action="store_true")
    q_list.add_argument(
        "--no-reconcile", action="store_true",
        help="Read-only: skip the hostjob self-heal write. For hook/evaluator "
             "read paths that must never mutate the queue.")

    q_ci = qsub.add_parser(
        "ci",
        help="Passive external CI rows: upsert / close / list / check",
        description=(
            "Passive CI rows mirror an external CI run into the queue. They "
            "hold no scope, never serialize other items, are hidden from the "
            "default `queue list`, and are exempt from every owner/heartbeat "
            "check. An item `--depends-on` a CI row (queue id, or "
            "`ci:<provider>:<repo>#<run>[:<job>]`) becomes ready ONLY when "
            "the row closes with outcome `success`; on failure/cancelled/"
            "skipped the dependent is moved to blocked and a "
            "`queue-dep-failed` event is emitted. `queue ci check` emits "
            "`queue-ci-stale` when a row stops being synced."
        ),
    )
    ci_sub = q_ci.add_subparsers(dest="cicmd")
    ci_up = ci_sub.add_parser(
        "upsert", help="Create/update the row for a run (idempotent); prints its id")
    ci_up.add_argument("--provider", required=True,
                       help="Opaque provider name (caller-defined).")
    ci_up.add_argument("--repo", required=True)
    ci_up.add_argument("--run", required=True, help="Run id/number")
    ci_up.add_argument("--job", default="", help="Job name (omit for a run-level row)")
    ci_up.add_argument("--status", default=None,
                       help="Free-form provider status (queued, in_progress, ...)")
    ci_up.add_argument("--url")
    ci_up.add_argument("--branch")
    ci_up.add_argument("--sha")
    ci_up.add_argument("--parent", help="Queue id of the item that pushed the branch")
    ci_up.add_argument("--pr-url", default=None, dest="pr_url",
                       help="URL of the pull request the run belongs to (shown on the card)")
    ci_up.add_argument("--log-ref", default=None, dest="log_ref",
                       help="Opaque token passed to the operator's log command as {log_ref}")
    ci_up.add_argument("--created-by", default=CI_CREATED_BY)
    ci_up.add_argument("--reopen", action="store_true",
                       help="Re-open a closed row (clears its outcome)")
    ci_up.add_argument("--json", action="store_true")
    ci_cl = ci_sub.add_parser(
        "close", help="Close a row with a final outcome (idempotent)")
    ci_cl.add_argument("--id", help="CI row queue id (alternative to provider/repo/run)")
    ci_cl.add_argument("--provider")
    ci_cl.add_argument("--repo")
    ci_cl.add_argument("--run")
    ci_cl.add_argument("--job", default="")
    ci_cl.add_argument("--outcome", required=True, choices=list(CI_OUTCOMES))
    ci_cl.add_argument("--url")
    ci_cl.add_argument("--status", default=None)
    ci_cl.add_argument("--reason", default="")
    ci_cl.add_argument("--json", action="store_true")
    ci_ls = ci_sub.add_parser("list", help="List CI rows (open by default)")
    ci_ls.add_argument("--all", action="store_true", help="Include closed rows")
    ci_ls.add_argument("--parent")
    ci_ls.add_argument("--provider")
    ci_ls.add_argument("--json", action="store_true")
    ci_ck = ci_sub.add_parser(
        "check", help="Emit queue-ci-stale for rows not synced / open too long")
    ci_ck.add_argument("--stale-sync-min", type=float, default=None,
                       help=f"default env SESSION_TASK_CI_STALE_SYNC_MIN or {CI_DEFAULT_STALE_SYNC_MIN}")
    ci_ck.add_argument("--max-run-min", type=float, default=None,
                       help=f"default env SESSION_TASK_CI_MAX_RUN_MIN or {CI_DEFAULT_MAX_RUN_MIN}")
    ci_ck.add_argument("--dry-run", action="store_true")

    q_reconcile_hj = qsub.add_parser(
        "reconcile-hostjobs",
        help=(
            "Heal leaked hostjob rows whose runner reports the worker is dead "
            "(scoped to hostjob:* only). Reaps (a) `running` rows whose reaper "
            "done/abandon flip was dropped or whose state dir `hostjob clean` "
            "removed, and (b) `quarantined` rows from a nonzero-exit hostjob "
            "that hold their hostjob:<label> scope forever -> terminal "
            "`abandoned` (scope freed), but ONLY when status.json proves the "
            "worker is gone. Reconciles the shared queue.json against the "
            "runner's status.json so `queue list` and the q-site agree. Also "
            "runs automatically at the start of every `queue list`."
        ),
    )
    q_reconcile_hj.add_argument("--json", action="store_true")

    q_hj_sink = qsub.add_parser(
        "hostjob-log-sink",
        help="Receive a remote hostjob's output on stdin into the pushed-log dir.",
    )
    q_hj_sink.add_argument("label")

    q_renotify_q = qsub.add_parser(
        "renotify-quarantined",
        help=(
            "Re-emit the actionable queue-quarantined event for items that "
            "have stayed quarantined past the cadence (default 15 minutes, "
            "env CW_QUARANTINE_RENOTIFY_MINUTES). Run periodically from cron "
            "so a missed one-shot notice cannot leave a scope held forever."
        ),
    )
    q_renotify_q.add_argument("--json", action="store_true")
    q_renotify_q.add_argument("--silent", action="store_true")

    q_show = qsub.add_parser("show", help="Show item details")
    q_show.add_argument("id")

    q_scope = qsub.add_parser("scope", help="Print an item's scope")
    q_scope.add_argument("id")

    q_groups = qsub.add_parser("groups", help="List active groups")
    q_groups.add_argument("--json", action="store_true")

    q_ready = qsub.add_parser("ready", help="Items ready to start")
    q_ready.add_argument("--json", action="store_true")

    q_done = qsub.add_parser("done", help="Mark item done")
    q_done.add_argument("id")
    q_done.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme lifecycle notification for this operation.",
    )

    q_abandon = qsub.add_parser(
        "abandon",
        help=(
            "Give up on an item. A pending/blocked item goes terminal "
            "(abandoned). A running/wedged item goes to QUARANTINED and "
            "KEEPS its scope, because 'the agent looks dead' is a guess -- "
            "release it with `queue done` / `queue resurrect` / "
            "`queue release`."
        ),
        description=(
            "Give up on a queue item.\n\n"
            "Outcome depends on whether the item currently owns its scope:\n"
            "  pending / blocked        -> terminal `abandoned` (no agent "
            "could be running)\n"
            "  running / wedged         -> `quarantined`: NOT terminal, and "
            "the scope stays\n"
            "                              LOCKED so no replacement agent "
            "can be spawned on it.\n\n"
            "Why: abandoning is normally decided by inference -- no output "
            "file, stale\n"
            "mtime, 'no child process'. None of those observe the process "
            "exiting. An\n"
            "agent once presumed dead kept working for another ~48 minutes "
            "while a\n"
            "replacement redid the same work; both wrote, and a duplicate "
            "reached a user.\n"
            "A guess must not dissolve the lock that prevents that.\n\n"
            "Ending a quarantine (all three are one command, none needs a "
            "maintainer):\n"
            "  session-task queue done <id>       the agent came back and "
            "finished\n"
            "  session-task queue resurrect <id>  respawn a replacement; "
            "scope carries over,\n"
            "                                     so a genuinely dead agent "
            "needs no extra step\n"
            "  session-task queue release <id>    you assert the process is "
            "gone (terminal)\n\n"
            "Pass --confirmed-dead ONLY with positive evidence of exit (an "
            "exit code, a\n"
            "reaped process). It skips quarantine entirely. 'It looks dead' "
            "is not evidence."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    q_abandon.add_argument("id")
    q_abandon.add_argument("--reason")
    q_abandon.add_argument(
        "--reason-file", metavar="FILE|-",
        help="Read the reason from FILE, or stdin with '-' (quoted heredoc)",
    )
    q_abandon.add_argument(
        "--confirmed-dead", action="store_true",
        help=(
            "Skip quarantine and go straight to terminal `abandoned`. For "
            "callers holding POSITIVE evidence the process exited (an exit "
            "code, a reaped child) -- not for 'it looks dead'. Refuses if "
            "claude-watch reports a live agent for this id (override with "
            "--force)."
        ),
    )
    q_abandon.add_argument(
        "--force", action="store_true",
        help=(
            "With --confirmed-dead: proceed even though claude-watch "
            "reports a live agent bound to this id. Use only when you know "
            "the active-agents state is wrong."
        ),
    )
    q_abandon.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme lifecycle notification for this operation.",
    )

    q_release = qsub.add_parser(
        "release",
        help=(
            "Release a QUARANTINED item to terminal `abandoned`, freeing "
            "its scope. The operator's explicit 'the process really is "
            "gone' -- this is how you unwedge a quarantine."
        ),
        description=(
            "Release a quarantined queue item: status -> abandoned, scope "
            "freed.\n\n"
            "`queue abandon` on a running/wedged item quarantines it "
            "instead of freeing\n"
            "the scope, because the caller was inferring death rather than "
            "observing it.\n"
            "`release` is the explicit operator assertion that ends that "
            "state.\n\n"
            "It REFUSES when claude-watch reports a live agent bound to the "
            "id -- that is\n"
            "positive evidence of life and it beats your assertion. "
            "--force overrides.\n"
            "The reverse does NOT hold: the absence of an agent record "
            "authorizes nothing,\n"
            "because that inference is exactly what the quarantine exists "
            "to stop trusting.\n\n"
            "If you want the work redone rather than dropped, use "
            "`queue resurrect <id>`\n"
            "instead -- it carries the scope to a fresh item without ever "
            "unlocking it."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    q_release.add_argument("id")
    q_release.add_argument(
        "--reason",
        help="Why you believe the process is gone. Appended to the "
             "quarantine reason on the terminal row.",
    )
    q_release.add_argument(
        "--force", action="store_true",
        help="Release even though claude-watch reports a live agent for "
             "this id.",
    )
    q_release.add_argument(
        "--json", action="store_true",
        help="Print the updated item as JSON.",
    )
    q_release.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme lifecycle notification for this operation.",
    )

    q_resurrect = qsub.add_parser(
        "resurrect",
        help=(
            "Recover an orphaned running/wedged/quarantined item by extracting its "
            "original spawn prompt from the dead agent's JSONL transcript "
            "and creating a NEW queue item with the same scope/summary/"
            "priority/depends_on. Abandons the old item (default; "
            "--keep-old opts out). Does NOT auto-register or auto-spawn."
        ),
    )
    q_resurrect.add_argument("id", help="Queue id of the running/wedged item to resurrect.")
    q_resurrect.add_argument(
        "--reason",
        help=(
            "Optional one-line audit reason (defaults to "
            "'orphaned-after-restart'). Appears in the abandon_reason of "
            "the old item + the new item's resurrected_reason field."
        ),
    )
    q_resurrect.add_argument(
        "--summary",
        help=(
            "Override the new item's --summary. Defaults to the old "
            "item's summary."
        ),
    )
    q_resurrect.add_argument(
        "--keep-old",
        action="store_true",
        help=(
            "Do NOT abandon the old item. Use ONLY when the old item "
            "still owns scope you want preserved (e.g. for post-mortem "
            "inspection while the new one runs side-by-side — this WILL "
            "block the new item on the old's scope serialization)."
        ),
    )
    q_resurrect.add_argument(
        "--from-transcript",
        metavar="PATH",
        help=(
            "Override the auto-search for the source transcript. Useful "
            "when the `Queue item:` marker grep yields no results (e.g. "
            "the transcript was moved or compressed) or when the operator "
            "wants to point at a hand-edited prompt file."
        ),
    )
    q_resurrect.add_argument("--created-by", help="Override created_by on the new item (default: 'resurrect').")
    q_resurrect.add_argument("--json", action="store_true")
    q_resurrect.add_argument(
        "--silent", action="store_true",
        help="Suppress the claude-event lifecycle emit for the old-item abandon.",
    )

    q_pop = qsub.add_parser("pop", help="Atomically take next ready item")
    q_pop.add_argument("--id")

    q_register = qsub.add_parser(
        "register",
        help=("Atomically claim an item as running before spawning an agent. "
              "Refuses if another running item has overlapping scope."),
    )
    q_register.add_argument("id")
    q_register.add_argument("--if-absent", action="store_true",
                            help="Do not fail if the item is already running.")
    q_register.add_argument("--note",
                            help="Freeform note (e.g. spawned agent id) recorded on the item.")
    q_register.add_argument(
        "--agent-id",
        default=None,
        help=(
            "Explicitly stamp the owning subagent's agent_id on the item "
            "(owner attribution for resumed/rebound items, #3615/#3617). "
            "When omitted, register best-effort resolves the invoking "
            "subagent from its live JSONL transcript; a main-loop register "
            "resolves to nothing and leaves the owner unset. Never clobbers "
            "an existing agent_id with an empty value."
        ),
    )
    q_register.add_argument("--json", action="store_true")
    q_register.add_argument(
        "--pid",
        type=int,
        default=None,
        help=(
            "Owning process PID to stamp on the item. DEFAULT: unset — pid is "
            "deferred and the work-queue-exporter trusts the item alive while "
            "its `last_heartbeat_at` is within HEARTBEAT_GRACE_SECONDS (5min). "
            "Pass an explicit PID only when you have a long-lived process to "
            "point at; the caller's own PID is usually an ephemeral shell and "
            "stamping it triggers a false-positive WorkQueueOrphaned alert "
            "(the bug fixed 2026-05-01)."
        ),
    )
    q_register.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme lifecycle notification for this operation.",
    )

    q_assign = qsub.add_parser(
        "assign",
        help=(
            "Stamp the owning agent_id on an IN-FLIGHT item (running / "
            "wedged / blocked). Owner retrofit for an agent RESUMED onto a "
            "rotated queue id, which `register` cannot do: --if-absent "
            "short-circuits at `already running` and stamps nothing, and a "
            "bare register on a running item is the double-spawn guard."
        ),
    )
    q_assign.add_argument("id")
    q_assign.add_argument(
        "--agent", "--agent-id",
        dest="agent",
        required=True,
        metavar="AGENT_ID",
        help=(
            "The owning subagent's agent_id. Stamped as `agent_id` with "
            "`agent_id_source: \"assign\"` and `agent_id_stamped_at`. "
            "(`--agent-id` is accepted as an alias for symmetry with "
            "`queue register --agent-id`.)"
        ),
    )
    q_assign.add_argument("--json", action="store_true")

    q_heartbeat = qsub.add_parser(
        "heartbeat",
        help=(
            "Refresh last_heartbeat_at on a running item; optionally update the "
            "owning PID. Subagents call this periodically so a wedged-but-alive "
            "owner is distinguishable from a healthy long-runner."
        ),
    )
    q_heartbeat.add_argument("id")
    q_heartbeat.add_argument(
        "--pid",
        type=int,
        default=None,
        help=(
            "Stamp an explicit owning PID. OMIT to leave pid unchanged "
            "(the safe default — the caller's own PID is usually an "
            "ephemeral shell and stamping it triggers false-positive "
            "WorkQueueOrphaned alerts). Sentinel `--pid 0` CLEARS the "
            "pid (back to null) so the exporter falls through to "
            "heartbeat-grace evaluation — useful for migrating items "
            "stamped with a now-known-bad ephemeral PID."
        ),
    )
    q_heartbeat.add_argument(
        "--keep-pid",
        action="store_true",
        help=(
            "Backward-compat no-op: leave pid untouched. As of 2026-05-01 "
            "this is the default; flag retained so existing scripts keep "
            "working without semantic change."
        ),
    )
    q_heartbeat.add_argument("--json", action="store_true")

    q_wedge = qsub.add_parser(
        "wedge",
        help=(
            "Flip a running item to status=wedged with a reason. The item "
            "still owns its scope but is flagged distinctly so the operator "
            "notices the stuck agent. Recover via `unwedge` or `abandon`."
        ),
    )
    q_wedge.add_argument("id")
    q_wedge.add_argument(
        "--reason",
        required=True,
        help=(
            "Why is the agent wedged? Common values: context_limit, "
            "prolonged-thinking, heartbeat-stale, operator-flag. Recorded "
            "on the item as `wedged_reason` and surfaced in CLI/exporter/UI."
        ),
    )
    q_wedge.add_argument("--json", action="store_true")
    q_wedge.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme + claude-event notifications for this operation.",
    )

    q_unwedge = qsub.add_parser(
        "unwedge",
        help=(
            "Flip a wedged item back to status=running. Use when the agent "
            "has recovered (self-clear succeeded, API issue cleared, manual "
            "ping unblocked it). Preserves wedged_at/wedged_reason as audit."
        ),
    )
    q_unwedge.add_argument("id")
    q_unwedge.add_argument("--json", action="store_true")
    q_unwedge.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme + claude-event notifications for this operation.",
    )

    q_block = qsub.add_parser(
        "block",
        help=(
            "Flip a running item to status=blocked with a reason. Use when "
            "the agent has done all autonomous work and is parked on an "
            "EXTERNAL blocker (human greenlight, branch-protection toggle, "
            "third-party API window, etc.). Distinct from `wedged` (system "
            "stuck) -- blocked means the system did its part and waits on "
            "someone else. The exporter labels this state separately so the "
            "WorkQueueOrphaned alert (which fires on running-without-owner) "
            "does NOT fire on blocked items. Recover via `unblock`, `done`, "
            "or `abandon`."
        ),
    )
    q_block.add_argument("id")
    q_block.add_argument(
        "--reason-file", metavar="FILE|-",
        help="Read the reason from FILE, or stdin with '-' (quoted heredoc)",
    )
    q_block.add_argument(
        "--reason",
        help=(
            "Why is the agent blocked? Common values: 'awaiting human "
            "greenlight', 'awaiting branch-protection toggle', "
            "'third-party API rate-limited until $WHEN'. Recorded on the "
            "item as `block_reason` and surfaced in CLI/exporter/UI."
        ),
    )
    q_block.add_argument("--json", action="store_true")
    q_block.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme + claude-event notifications for this operation.",
    )

    q_wait = qsub.add_parser(
        "wait",
        help=(
            "PREFERRED over `heartbeat --pid`/`block` for work parked on "
            "something external: status=waiting on KIND:REF. No agent owner "
            "needed, never orphaned, auto-reopened/closed by `queue sweep` "
            "when the matching claude-event arrives, flagged overdue past "
            "--deadline. Also ACKS a finished agent's pending completion."
        ),
    )
    q_wait.add_argument("id")
    q_wait.add_argument(
        "--on", required=True, metavar="KIND:REF",
        help=(
            "pr:<url> | ci:<repo>@<sha|run> | workload:<label> | "
            "hostjob:<label> | reply:<channel>:<msg-id> | event:<tag> | "
            "train:<ref>"
        ),
    )
    q_wait.add_argument("--deadline", metavar="DUR",
                        help="Ns/Nm/Nh/Nd (default 4h)")
    q_wait.add_argument("--note", default="")
    q_wait.add_argument(
        "--class", dest="wait_class", metavar="CLASS",
        choices=WAIT_CLASSES,
        help="dashboard section: blocked (stuck on our own work) | external "
             "(waiting on a person/vendor) | scheduled (future date/recheck). "
             "Default: inferred from the --on kind.")
    q_wait.add_argument(
        "--done-on-success", action="store_true",
        help="close the item as done (instead of reopening it to pending) "
             "when the awaited event reports success")
    q_wait.add_argument("--json", action="store_true")

    q_unwait = qsub.add_parser(
        "unwait", help="waiting -> pending (manual wake; refused while an "
                       "agent completion is unacked)")
    q_unwait.add_argument("id")

    q_sweep = qsub.add_parser(
        "sweep",
        help=(
            "Cron entry: reopen waiting items to pending (or close as done "
            "for --done-on-success) when their awaited claude-event arrives; "
            "emit queue-wait-overdue for waits past their deadline."
        ),
    )
    q_sweep.add_argument("-n", "--dry-run", action="store_true")
    q_sweep.add_argument("--json", action="store_true")

    q_afin = qsub.add_parser(
        "agent-finished",
        help=(
            "SubagentStop hook entry: record a PENDING COMPLETION for the "
            "finished agent's still-running items (-> waiting on the "
            "coordinator; message tail read with --message-stdin). Never "
            "closes anything; the coordinator must ack with `queue done` or "
            "`queue wait --on ...`, enforced by the unacked_agent_completion "
            "obligation gate."
        ),
    )
    q_afin.add_argument("--agent-id", required=True)
    q_afin.add_argument("--message-stdin", action="store_true")

    q_unblock = qsub.add_parser(
        "unblock",
        help=(
            "Flip a blocked item back to status=running (scope free) or "
            "status=pending (a running/wedged peer holds the scope -- "
            "serialized, becomes eligible once that peer clears). ALWAYS "
            "lifts the block; never refuses on scope overlap. Use when the "
            "external blocker clears (operator greenlit, branch-protection "
            "toggle landed, API window opened). Preserves blocked_at + "
            "block_reason as audit trail."
        ),
    )
    q_unblock.add_argument("id")
    q_unblock.add_argument("--json", action="store_true")
    q_unblock.add_argument(
        "--force", action="store_true",
        help=(
            "Force status=running even if another running/wedged item "
            "now holds an overlapping scope, instead of the default "
            "status=pending (serialized behind that peer). Pass --force "
            "only if you know the conflicting work is safe to run "
            "concurrently."
        ),
    )
    q_unblock.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme + claude-event notifications for this operation.",
    )

    q_spawn = qsub.add_parser(
        "spawn-check",
        help=("Check whether it is safe to spawn an agent for this item. "
              "Exit 0 = ok, 1 = conflict, 2 = not found."),
    )
    q_spawn.add_argument("id")
    q_spawn.add_argument("--json", action="store_true")

    q_force_start = qsub.add_parser(
        "force-start",
        help=(
            "Manually promote a pending item to running, bypassing scope-"
            "conflict serialization. AUDITABLE: --reason is required and the "
            "override is appended to ~/.config/claude/queue-force-start.log."
        ),
    )
    q_force_start.add_argument("id")
    q_force_start.add_argument(
        "--reason",
        required=True,
        help=(
            "Why are you overriding scope serialization? Recorded on the item "
            "as `force_started_reason` and appended to the audit log."
        ),
    )
    q_force_start.add_argument("--json", action="store_true")
    q_force_start.add_argument(
        "--no-interrupt", "--co-run",
        dest="no_interrupt", action="store_true",
        help=(
            "CO-RUN mode: force-start ALONGSIDE any same-scope RUNNING peer "
            "WITHOUT autostopping/abandoning it. Default force-start autostops "
            "every scope-overlapping running peer (the interrupt behavior); "
            "pass this ONLY when you have judged the overlapping scopes are "
            "actually safe to run concurrently. Opt-in: the operator asserts "
            "the overlap is safe. The overlapped peers are still recorded in "
            "force_started_blockers_overridden for the audit trail."
        ),
    )
    q_force_start.add_argument(
        "--new-scope", dest="new_scope", nargs="?", const="__AUTO__",
        default=None, metavar="SCOPE",
        help=(
            "RE-SCOPE mode (Andrew #4713): before promoting, reassign this "
            "item a NEW DISTINCT scope so it no longer overlaps ANY running "
            "peer -- both run in parallel and NO peer is autostopped. Bare "
            "`--new-scope` auto-derives a distinct scope by suffixing each "
            "existing serializing token with ':forced-<shortid>' (task: dep "
            "tokens are preserved). Pass an explicit value (e.g. `--new-scope "
            "repo:foo` or a comma/space-separated token list) to set the scope "
            "verbatim instead. Implies --no-interrupt. Original scope is "
            "recorded as force_started_original_scope; the new scope as "
            "force_started_rescoped_to (+ the audit log)."
        ),
    )
    q_force_start.add_argument(
        "--silent", action="store_true",
        help="Suppress the pingme lifecycle notification for this operation.",
    )

    q_promote = qsub.add_parser(
        "promote",
        aliases=["bump"],
        help=(
            "Convenience: lower a pending item's priority number just below "
            "its group's current head (1 = highest priority) so it becomes "
            "the next ready-to-spawn item (without abandon+re-add). For an "
            "explicit target priority use `queue reprioritize <id> "
            "--priority N`."
        ),
    )
    q_promote.add_argument("id")

    q_reprioritize = qsub.add_parser(
        "reprioritize",
        help=(
            "Set a PENDING item's priority to an explicit value, in place "
            "(no abandon+re-add). 1 = highest priority: a LOWER priority "
            "number wins earlier spawn ordering among same-group peers "
            "(created_at is the tiebreak); 5 is the default. Lowering it "
            "below the group head's number makes it ready first; raising "
            "it de-prioritizes it. Refused on non-pending items (priority "
            "only affects pending spawn ordering)."
        ),
    )
    q_reprioritize.add_argument("id")
    q_reprioritize.add_argument(
        "--priority", type=int, required=True,
        help=(
            "New priority (int). 1 = highest priority, lower number = "
            "higher precedence; default elsewhere is 5."
        ),
    )
    q_reprioritize.add_argument("--json", action="store_true")

    q_setsum = qsub.add_parser(
        "set-summary",
        help=("Add / replace the one-line summary on an existing item. "
              "Useful for legacy items missing a summary or for typo fixes."),
    )
    q_setsum.add_argument("id")
    q_setsum.add_argument("summary", help="New summary text (~10 words)")

    q_update = qsub.add_parser(
        "update",
        help=(
            "Edit a NOT-YET-SPAWNED item's task spec in place "
            "(description/summary/scope) instead of abandon+re-add. Refuses "
            "(exit 2) if a LIVE spawned agent is bound to the item unless "
            "--force; refuses (exit 1) on done/abandoned items."
        ),
    )
    q_update.add_argument("id")
    q_update.add_argument(
        "--description",
        help=(
            "New description / prompt text (replaces the existing one). "
            "Mutually exclusive with --desc-file."
        ),
    )
    q_update.add_argument(
        "--desc-file",
        help=(
            "Read the new description from FILE (or '-' for stdin). Handy for "
            "multi-line prompts that are awkward to pass on the command line. "
            "Mutually exclusive with --description."
        ),
    )
    q_update.add_argument(
        "--summary",
        help="New one-line (~10 word) summary. Must be non-empty when given.",
    )
    q_update.add_argument(
        "--scope",
        action="append",
        help=(
            "Replacement scope token(s) (repeatable; comma-separated values "
            "also accepted). REPLACES the whole scope list, normalized + "
            "deduped + repo-scope-validated like `queue add`. For incremental "
            "add/remove of individual tokens use `update-scope` instead."
        ),
    )
    q_update.add_argument(
        "--force",
        action="store_true",
        help=(
            "Override the live-spawned-agent guard (audited). Only if you KNOW "
            "the agent will re-read the item or you are about to abandon it."
        ),
    )
    q_update.add_argument("--json", action="store_true")

    q_setbr = qsub.add_parser(
        "set-block-reason",
        help=(
            "Update the block_reason on an ALREADY-blocked item, in place. "
            "Item must be status=blocked; preserves blocked_at (and status). "
            "Use this to refresh a stale block reason as the situation "
            "evolves without abandon+re-add (which loses item identity). To "
            "block a running item use `queue block <id> --reason ...`."
        ),
    )
    q_setbr.add_argument("id")
    q_setbr.add_argument(
        "--reason",
        required=True,
        help=(
            "New block_reason text. REQUIRED and non-empty. Replaces the "
            "existing block_reason on the item; records "
            "`block_reason_updated_at`; preserves the original `blocked_at`."
        ),
    )
    q_setbr.add_argument("--json", action="store_true")

    q_updscope = qsub.add_parser(
        "update-scope",
        help=(
            "Add (default) or remove (--remove) scope tokens on an existing "
            "item. Idempotent. Primary use: `workload run` injecting the "
            "`workload:<label>` token onto a pre-registered queue item so "
            "the work-queue-exporter can locate its heartbeat file."
        ),
    )
    q_updscope.add_argument("id")
    q_updscope.add_argument(
        "tokens",
        nargs="+",
        help=(
            "Scope token(s) to add. Comma-joined forms accepted "
            "(`workload:foo,resource:bar`). Tokens already on the item are "
            "silently skipped (no duplicate). With --remove, tokens are "
            "removed instead; tokens not present are silently skipped."
        ),
    )
    q_updscope.add_argument(
        "--remove",
        action="store_true",
        help="Remove the listed tokens instead of adding.",
    )
    q_updscope.add_argument("--json", action="store_true")

    q_depend = qsub.add_parser(
        "depend",
        help=(
            "Edit explicit interjob dependencies on a queue item. "
            "Stored (since 2026-05-08) as `task:<id>` scope tokens; "
            "ready_now flips True only when every dep is in 'done' state. "
            "Cross-group deps allowed. --clear strips only task: tokens "
            "(regular scope is preserved). Cycle-creating edits are "
            "REFUSED; ADDs on a running/wedged/blocked item require "
            "--force; done/abandoned items refuse all edits."
        ),
    )
    q_depend.add_argument("id")
    q_depend.add_argument(
        "--add",
        action="append",
        default=[],
        help=(
            "Queue id(s) to add as dependencies. Comma-separated values "
            "and repeated --add flags both work."
        ),
    )
    q_depend.add_argument(
        "--remove",
        action="append",
        default=[],
        help=(
            "Queue id(s) to remove from depends_on. Comma-separated values "
            "and repeated --remove flags both work."
        ),
    )
    q_depend.add_argument(
        "--clear",
        action="store_true",
        help="Remove ALL deps from this item (applied before --add).",
    )
    q_depend.add_argument(
        "--force",
        action="store_true",
        help=(
            "Allow --add on a running/wedged/blocked item. By default an "
            "ADD on a non-pending item is refused (a new dep cannot pause "
            "already-running work, so the edge would misrepresent state). "
            "Removes / --clear never need --force. done/abandoned items "
            "refuse all edits regardless of --force."
        ),
    )
    q_depend.add_argument("--json", action="store_true")

    q_prune = qsub.add_parser("prune", help="Remove done/abandoned items")
    q_prune.add_argument("--older-than", help="e.g. 7d, 24h, 30m")
    q_prune.add_argument("-n", "--dry-run", action="store_true")

    q_rotate = qsub.add_parser(
        "rotate",
        help=(
            "Rotate/archive the unbounded session-store growers: prune old "
            "queue-logs/ transcripts (age + count cap) and roll "
            "completed-tasks.jsonl (size threshold -> dated gz segment, "
            "recent tail retained in the live file for the q-site DONE view). "
            "Idempotent; wired to run periodically from the baked cron."
        ),
    )
    q_rotate.add_argument(
        "--queue-logs-max-age", type=float, default=None, metavar="DAYS",
        help=f"Prune queue-logs entries older than this (default {ROTATE_QUEUE_LOGS_MAX_AGE_DAYS}d).",
    )
    q_rotate.add_argument(
        "--queue-logs-max-count", type=int, default=None, metavar="N",
        help=f"Cap queue-logs entries kept (default {ROTATE_QUEUE_LOGS_MAX_COUNT}).",
    )
    q_rotate.add_argument(
        "--completed-max-mb", type=float, default=None, metavar="MB",
        help=(
            "Roll completed-tasks.jsonl once it exceeds this many MB "
            f"(default {ROTATE_COMPLETED_MAX_BYTES // (1024 * 1024)})."
        ),
    )
    q_rotate.add_argument(
        "--completed-retain", type=int, default=None, metavar="N",
        help=(
            "Recent lines to keep in the live completed-tasks.jsonl post-roll "
            f"(default {ROTATE_COMPLETED_RETAIN})."
        ),
    )
    q_rotate.add_argument("-n", "--dry-run", action="store_true")
    q_rotate.add_argument("--json", action="store_true")

    qsub.add_parser("banner", help="Top-5 ready items banner")

    q_pgm = qsub.add_parser(
        "pg-migrate",
        help="One-time idempotent queue.json -> Postgres migration (backs up "
             "queue.json; does not flip the backend).")
    q_pgm.add_argument("--dry-run", action="store_true")
    q_pgm.add_argument("--force", action="store_true",
                       help="REPLACE the Postgres queue contents from queue.json")
    q_pgmirror = qsub.add_parser(
        "pg-mirror",
        help="(internal) refresh the read-only queue.json mirror from "
             "Postgres; single-flight + debounced. --once exports now.")
    q_pgmirror.add_argument("--once", action="store_true")
    qsub.add_parser("pg-export-json",
                    help="Rollback: write the Postgres queue back to queue.json")
    q_hp = qsub.add_parser(
        "history-prune",
        help="Postgres backend: delete item_history rows older than "
             "--older-than (keeps each live item's newest row); idempotent")
    q_hp.add_argument("--older-than", default="90d",
                      help="age threshold, Nd/Nh/Nm (default 90d)")
    q_hp.add_argument("--dry-run", "-n", action="store_true")
    q_hp.add_argument("--batch", type=int, default=5000,
                      help="rows deleted per statement (default 5000)")
    q_hp.add_argument("--json", action="store_true")
    q_pgs = qsub.add_parser("pg-status", help="Show queue backend state "
                            "(JSON: backend=json, exit 0; Postgres only when "
                            "it is the backend or with --postgres)")
    q_pgs.add_argument("--postgres", action="store_true",
                       help="Read-only probe of the Postgres DSN (reachability, "
                            "schema, row count, version); no alert, no writes")

    # Manual scope locks (added 2026-05-08).
    q_lock = qsub.add_parser(
        "lock",
        help=(
            "Park any pending item whose scope overlaps <scope> until the "
            "scope is unlocked. Use to enqueue work that depends on a "
            "real-world condition (hardware install, manual config, etc.)."
        ),
    )
    q_lock.add_argument("scope", help="Scope token to lock (same syntax as --scope on `queue add`)")
    q_lock.add_argument(
        "--reason",
        help="Free-form note describing why the scope is locked. Surfaces in `queue locks`.",
    )
    q_lock.add_argument("--json", action="store_true")

    q_unlock = qsub.add_parser(
        "unlock",
        help=(
            "Remove <scope> from the locked-scopes set. Items previously "
            "blocked-only-by-the-lock become ready immediately. No-op (exit 0) "
            "if the scope was not locked."
        ),
    )
    q_unlock.add_argument("scope", help="Scope token to unlock")
    q_unlock.add_argument("--json", action="store_true")

    q_locks = qsub.add_parser(
        "locks",
        help="List currently locked scopes with reason, lock timestamp, and held-item count.",
    )
    q_locks.add_argument("--json", action="store_true")

    q_mig = qsub.add_parser("migrate", help="Parse legacy /tmp/claude-queued-tasks.txt")
    q_mig.add_argument("--from", dest="from_file", required=True)
    q_mig.add_argument("--yes", action="store_true")

    return parser


def main():
    parser = build_parser()
    args = parser.parse_args()

    if args.command == "set":
        return cmd_set(args)
    if args.command == "append":
        return cmd_append(args)
    if args.command == "get":
        return cmd_get(args)
    if args.command == "show":
        return cmd_show(args)
    if args.command == "clear":
        return cmd_clear(args)
    if args.command == "banner":
        banner = for_session_resume()
        if banner:
            print(banner)
        return
    if args.command == "complete":
        return cmd_complete(args)
    if args.command == "history":
        return cmd_history(args)
    if args.command == "history-raw":
        print(for_session_resume_history(
            n_resume=args.n_resume,
            n_queue=args.n_queue,
            since=args.since,
        ))
        return
    if args.command == "queue":
        qmap = {
            "add": cmd_queue_add,
            "list": cmd_queue_list,
            "reconcile-hostjobs": cmd_queue_reconcile_hostjobs,
            "hostjob-log-sink": cmd_queue_hostjob_log_sink,
            "renotify-quarantined": cmd_queue_renotify_quarantined,
            "show": cmd_queue_show,
            "scope": cmd_queue_scope,
            "groups": cmd_queue_groups,
            "ready": cmd_queue_ready,
            "done": cmd_queue_done,
            "abandon": cmd_queue_abandon,
            "release": cmd_queue_release,
            "resurrect": cmd_queue_resurrect,
            "pop": cmd_queue_pop,
            "register": cmd_queue_register,
            "heartbeat": cmd_queue_heartbeat,
            "assign": cmd_queue_assign,
            "wedge": cmd_queue_wedge,
            "unwedge": cmd_queue_unwedge,
            "block": cmd_queue_block,
            "unblock": cmd_queue_unblock,
            "wait": cmd_queue_wait,
            "unwait": cmd_queue_unwait,
            "sweep": cmd_queue_sweep,
            "agent-finished": cmd_queue_agent_finished,
            "spawn-check": cmd_queue_spawn_check,
            "force-start": cmd_queue_force_start,
            "promote": cmd_queue_promote,
            "bump": cmd_queue_promote,
            "reprioritize": cmd_queue_reprioritize,
            "set-summary": cmd_queue_set_summary,
            "update": cmd_queue_update,
            "set-block-reason": cmd_queue_set_block_reason,
            "update-scope": cmd_queue_update_scope,
            "depend": cmd_queue_depend,
            "prune": cmd_queue_prune,
            "rotate": cmd_queue_rotate,
            "banner": cmd_queue_banner,
            "pg-migrate": cmd_queue_pg_migrate,
            "pg-mirror": cmd_queue_pg_mirror,
            "pg-export-json": cmd_queue_pg_export_json,
            "pg-status": cmd_queue_pg_status,
            "history-prune": cmd_queue_history_prune,
            "lock": cmd_queue_lock,
            "unlock": cmd_queue_unlock,
            "locks": cmd_queue_locks,
            "migrate": cmd_queue_migrate,
        }
        if args.qcmd == "ci":
            cimap = {"upsert": cmd_queue_ci_upsert, "close": cmd_queue_ci_close,
                     "list": cmd_queue_ci_list, "check": cmd_queue_ci_check}
            cfn = cimap.get(getattr(args, "cicmd", None))
            if cfn is None:
                parser.parse_args(["queue", "ci", "--help"])
                sys.exit(1)
            try:
                return cfn(args)
            finally:
                _flush_ci_events()
        fn = qmap.get(args.qcmd)
        if fn is None:
            parser.parse_args(["queue", "--help"])
            sys.exit(1)
        try:
            return fn(args)
        finally:
            _flush_ci_events()

    parser.print_help()
    sys.exit(1)


if __name__ == "__main__":
    main()
