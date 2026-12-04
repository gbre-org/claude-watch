# session-task

Cross-session work-queue + single-slot resume action CLI for Claude Code main-loop coordination.

This is the **canonical implementation**. Other repos that previously shipped a copy of this
script now contain a thin wrapper that exec's the binary installed from here.

## What it does

Three layers of task coordination:

1. **Layer 1 — `set / get / clear`** — single "top-of-mind" slot for the next resume action
   after `/clear`. Lives in `~/.config/session/resume-action.json`.

2. **Layer 2 — `queue ...`** — cross-session work queue with scope-based serialization
   groups. Items in the same scope group run one-at-a-time (priority + FIFO). Disjoint
   scope groups run in parallel. Lives in `~/.config/session/queue.json`, guarded by
   `fcntl.flock` on every read-modify-write.

   **Priority: 1 = highest priority.** A lower `--priority` number always outranks a
   higher one; `created_at` (FIFO) only tie-breaks items at the same priority. Default
   is 5. `queue promote`/`queue reprioritize` lower an item's number to move it earlier
   — see `docs/queue.md` for the full contract.

3. **Layer 3** — process tracking — handled by `claude-watch active-agents` and
   `claude-watch task` (not this CLI).

## Spawn-gating workflow

Before invoking `Agent`:

```bash
# 1. Add to the queue. Always succeeds; if scope conflicts with a running peer
#    the new item is soft-serialized behind it (ready_now=false,
#    serialized_after records the peer) and the caller is told to wait.
session-task queue add --scope repo:foo --summary '~10 word' --desc-file - <<'EOF'
do the thing
EOF

# 2. If add returned ready_now=true, atomically claim it as running. If
#    ready_now=false, do NOT spawn an agent yet -- the main loop will pick
#    it up when the running peer finishes.
session-task queue register q-2026-05-01-XXXX

# 3. Spawn the Agent with `Queue item: q-2026-05-01-XXXX` in the prompt.

# 4. On completion, mark done (or abandon).
session-task queue done q-2026-05-01-XXXX
```

`session-task queue spawn-check <id>` is a read-only re-check (exit 0 = clear, exit 2 = blocked
or not found).

### Owner attribution (`queue assign`)

A running item should name the agent that owns it (`agent_id`), so the
dashboard and the owner-unknown alert can tell "actively worked" from
"registered and forgotten". Two paths stamp it automatically: the
spawn-time arm hook (original spawn) and `queue register --agent-id`
(the first register of an item).

Neither covers an agent **resumed onto a rotated queue id** — no fresh
spawn hook fires, and `register` cannot retrofit the stamp:

* `register --agent-id --if-absent` short-circuits at `already running`
  and stamps nothing.
* `register` without `--if-absent` refuses a running item on purpose —
  a register against a running item is the double-spawn signal, and
  relaxing it to permit an owner edit would blunt that guard.

So owner attribution has its own verb:

```bash
session-task queue assign q-2026-05-01-XXXX --agent <agent_id>
```

It writes ONLY `agent_id`, `agent_id_source: "assign"` and
`agent_id_stamped_at` — no status change, no scope re-acquisition, and
deliberately no `last_heartbeat_at` bump (an owner stamp is not evidence
of liveness). Accepted on `running` / `wedged` / `blocked`; refused on
`pending` (nothing was spawned, so an owner would be invented) and on
`done` / `abandoned` / `quarantined` (the item is over).

### One queue item per agent (no bundling)

An agent may own exactly one live queue item. `queue assign` and
`queue register --agent-id` REFUSE (non-zero exit) to stamp an agent id that
already owns another item that is not `done`/`abandoned`; the error names the
existing item and says "one queue item per agent — spawn a new agent".
Re-stamping the same item to the same agent is idempotent, and an agent whose
old item is terminal can be moved onto a new one (the legitimate resume case).
Owner resolution by transcript scan (no explicit id) skips the stamp with a
warning instead of failing. The Agent-spawn gate hook
(`tools/hooks/pre-agent-queue-gate-hook`) additionally DENIES a prompt carrying
more than one distinct `Queue item: q-...` id. There is deliberately no bypass
flag for the stamping refusal. Known gap: routing a second item's work to a
live agent via `SendMessage` is not detectable and is not enforced.

**Note on `--force-enqueue`**: dual purpose as of 2026-05-19 (rev 2):

  * **Bypass for the workload-scope hard-fail**. `queue add` REFUSES (exit 3,
    `QUEUE ADD REFUSED` banner) when any `--scope` token starts with `workload:`,
    because `workload run <label>` already auto-creates its own queue item with
    the matching scope. Manual `queue add --scope workload:<label>` calls
    produced two parallel queue rows tracking one tmux pane (label drift, e.g.
    `workload:promote-ready-foo` vs the runner's `workload:promote-foo`).
    `--force-enqueue` bypasses the refusal (the workload runner itself passes
    this on its auto-add path). `QUEUE_GATE_BYPASS=1` env var also bypasses.
  * **No-op for legacy non-workload calls**. Pre-2026-05-19 the default
    `queue add` hard-failed (exit 3) on scope overlap with a running peer, and
    `--force-enqueue` was needed to enqueue anyway. That default now
    soft-serializes, so the flag is a no-op for non-workload scopes.

**`repo:<name>` scope validation** (2026-07-16): `queue add` and
`queue update-scope` (add mode) REJECT (exit 1) a `repo:<name>` token whose
`<name>` is not a directory in the configured repos dir. This stops the
"invented scope name" failure mode where two agents meant to serialize on the
same repo used different fabricated scope names (`repo:botchat-ui`,
`repo:botchat-renderer`, ...) and silently failed to serialize.

  * Repos dir is `$SESSION_TASK_REPOS_DIR` (default `~/repos`).
  * **Only** the `repo:` prefix is validated — `resource:`, `path:`,
    `hostjob:`, `file:`, `task:`, `*`, and all free-form tokens are
    unrestricted.
  * **Fail-open**: when the repos dir doesn't exist / isn't a directory, no
    validation happens (allows stripped-down deploys and tmpdir test envs).
  * Reject message names the bad token, the repos dir, and the valid repo
    list, e.g. `scope 'repo:foo' invalid: no directory 'foo' in
    /home/you/repos. Valid repos: bar, baz. (...)`.
  * **Bypass** genuine edge cases (a repo not yet cloned, a scratch scope)
    with `SESSION_TASK_REPOS_NO_VALIDATE=1`, or repoint
    `SESSION_TASK_REPOS_DIR`.

**Scope/target-repo mismatch heuristic** (2026-07-24, botchat #2346):
distinct from the dir-validation above, this catches a task whose `--scope`
names a REAL repo dir but a *different* one from the repo the task text clearly
operates on (the canonical case: a task editing `<org>/platform-html-to-pdf`
scoped `repo:platform` — both real dirs, but the scope over-serializes/races
independent per-repo work). At `queue add` time, when the description/summary
names exactly ONE unambiguous target repo dir (via an `<org>/<repo>` /
`~/repos/<repo>` / `repo:<name>` mention, or a bare *distinctive* repo dir name)
that the scope doesn't cover, `queue add` emits a loud stderr **warning** and
still enqueues (rc 0).

  * **Warn, never reject** — the heuristic prefers a false-negative to a
    false-positive; the *enforcing* half is the spawn-time gate below.
  * Stays silent on ambiguity: 0 targets, >1 irreducible targets, `*` in
    scope, a short/generic bare name (`config`), or a missing repos dir.
  * Stays silent on three shapes that are *correct* input, because a warning
    that fires on correct input gets tuned out:
    - an `<org>/<repo>` reference must **start a token** (optionally behind a
      forge host), so an absolute path under a home directory that happens to
      share a name with a configured org — `/home/<org>/<leaf>/...` — is not
      read as a forge reference;
    - a repo named only inside a **prohibition** (`... ; do not reference
      <other-repo> paths in the PR body`) is not the work target. Cues scope to
      a *clause*, so a prohibition never silences a target in a sibling clause;
      it does carry across a bare line wrap;
    - **corroboration** — if a repo the scope claims appears anywhere in the
      task text, even inside a prohibition, the warning is suppressed. This
      also covers the short/generic scoped name (`config`) that bare-mention
      detection distrusts as a target but which is fine as evidence.
  * Description and summary are scanned separately, so a prohibition ending one
    cannot swallow the start of the other.
  * Coverage: a scoped repo that is the target or *more specific* than it
    (`repo:platform-typesense` covers a bare `platform` mention) suppresses
    the warning; a scoped repo *less specific* than the target
    (`repo:platform` vs target `platform-html-to-pdf`) is the mismatch.
  * The `<org>/<repo>` prefixes are **configuration, not code**: set
    `CLAUDE_REPO_ORGS` to a comma/whitespace-separated list of the git-forge
    orgs this deploy works in (e.g. `CLAUDE_REPO_ORGS="acme-sf,acme-labs"`).
    The upstream project's own org is always recognised; unrecognised
    `<org>/<repo>` text simply isn't treated as a target (heuristic and gate
    both default open). The same variable configures the spawn-time gate.

The spawn-time enforcement lives in the `pre-agent-queue-gate-hook`
(`tools/hooks/`): it extracts the Agent prompt's target repo (same prefixed
forms) and **DENIES** the spawn on a clear mismatch with the queue item's repo
scope, defaulting open on any ambiguity. It carries its own copy of the three
guards above. They are deliberately *not* factored into a shared module: each
tool ships as a single self-contained script symlinked onto `PATH` (see
`TOOL_LINKS` in the `Makefile`), and the two heuristics differ in input (short
prose vs a whole agent prompt), in how they confirm a candidate (this one
requires a real dir under the repos root and therefore also trusts a bare
distinctive name; the gate trusts only prefixed forms and never touches the
filesystem), and in consequence (advise vs deny).

## Passive CI rows

`session-task queue ci upsert|close|list|check` maintains read-only mirror rows
for external CI runs (`kind: ci`): no scope, hidden from the default
`queue list` (`--ci` / `--ci-only` show them), outcome-aware `--depends-on`
(ready only on `success`; otherwise the dependent is blocked and a
`queue-dep-failed` event fires), and a staleness check that emits
`queue-ci-stale`. Full reference: `docs/queue.md` section "Passive external CI rows".

## Free text: use a quoted heredoc, never a double-quoted argument

Bash expands a backtick or `$(...)` inside a double-quoted argument BEFORE the
CLI starts, and RUNS the substituted command, so the stored text is mangled
(or worse). Feed free text through a file or a QUOTED heredoc; it is stored
byte-for-byte:

```sh
session-task queue add --scope repo:foo --summary 'headline' --desc-file - <<'EOF'
Any text, including `cmd`, $(cmd) and $VARS, stored literally.
EOF
```

File flags (each takes `FILE` or `-` for stdin; the inline form is still
accepted, and giving both or neither is an error that never touches state):

| Command | Flag |
|---|---|
| `queue add` | `--desc-file` (replaces the positional), `--summary-file` |
| `queue update` | `--desc-file` |
| `set`, `complete` | `--desc-file` (replaces the positional) |
| `queue block`, `queue abandon` | `--reason-file` |
| `agent-msg send` | `-F/--file` |
| `event-ack ack` | `--action-file` |
| the botchat send CLI | `-F` (already existed) |

Use a heredoc on stdin, not a pipe from a subshell. The
`shell_substitution_in_free_text` obligation (seeded by `obligations-init`)
DENIES a Bash command that passes an expanding backtick / `$(...)` (or an
UNQUOTED heredoc) to those commands, and shows the heredoc form. It fails open
on unparseable commands; single-quoted text and quoted-heredoc bodies are fine.

## Files

- `~/.config/session/queue.json` — queue state (Layer 2)
- `~/.config/session/resume-action.json` — single resume slot (Layer 1)
- `~/.config/session/completed-tasks.jsonl` — completion log (both layers)
- `~/.config/session/queue-logs/` — per-completed-item transcript archives
- `~/.config/session/completed-archive/` — dated gz segments of rolled
  `completed-tasks.jsonl` history (see "Rotation / archival" below)

The schema is **stable**: `{"schema_version": 2, "items": [...]}`. Items have:
`id, description, summary, scope, group_id, group_head, status, priority, created_at,
created_by`, plus optional `started_at, registered_at, completed_at, abandoned_at,
abandon_reason, pid, last_heartbeat_at, context, agent_id, agent_id_source,
agent_id_stamped_at`.

## Push notifications (`queue-notify`)

Every queue lifecycle transition does two independent things:

1. Emits a **claude-event** (`queue-started`, `queue-done`, `queue-abandoned`,
   `queue-blocked`, …) into `~/claude-events/`, which is how the main loop, the
   queue minisite and the exporter learn about the transition.
2. Shells out to **`queue-notify`** (`tools/session-task/queue-notify`), the
   dedicated Pushover path, for a phone push.

Those two are **decoupled**, and only the second one is filtered.

### Transition push policy

`queue-notify` pushes a transition only if it is in the *push set*. The default
set is every known lifecycle transition **except `started` and `done`**:

```
abandoned  blocked  force-started  quarantined  unblocked  unwedged  wedged
```

**Why:** `started` and `done` are pure bookkeeping — one fires on every
`queue register`, one on every `queue done` — and neither asks the operator for
anything or reports a failure. In Aug 2026 those two transitions alone produced
roughly 3,000 Pushover messages in three weeks, about 31% of the account's
monthly message allowance, spent entirely on "a thing started" / "a thing
finished" notices nobody acts on. The remaining transitions all either need a
human decision (blocked, wedged, quarantined, force-started) or report an
outcome that isn't the happy path (abandoned), so they keep their push.

Two properties are deliberate:

- **claude-events are untouched.** `queue-started` / `queue-done` still fire
  exactly as before, with the same tag, data and timing. Nothing downstream of
  the event stream changes; only the phone push is dropped. If you want to see
  starts and completions, the queue minisite and `claude-event-tail` still have
  every one of them.
- **The filter fails open.** Only transition kinds `queue-notify` explicitly
  knows about can be suppressed. A hand-written title, or a transition kind
  added to `session-task` later, always pushes — silence is never the default
  for something unrecognised.

`--silent` and `PINGME_SESSION_TASK=0` are unchanged and still suppress both
the push and the claude-event at the `session-task` end.

### Re-enabling without a code change

`QUEUE_NOTIFY_PUSH_TRANSITIONS` overrides the push set. Comma and/or whitespace
separated, case-insensitive, and a leading `queue ` on an entry is tolerated:

```bash
QUEUE_NOTIFY_PUSH_TRANSITIONS=all             # push every transition (pre-policy behaviour)
QUEUE_NOTIFY_PUSH_TRANSITIONS=none            # push no known transition
QUEUE_NOTIFY_PUSH_TRANSITIONS=wedged,blocked  # exactly these two
QUEUE_NOTIFY_PUSH_TRANSITIONS=default,done    # the default set, plus `done`
```

`default` expands to the built-in set, so re-enabling one transition doesn't
mean re-listing the rest. A suppressed transition exits **0** — not pushing is
a policy decision, not a delivery failure, and `session-task` must not treat it
as one.

Other `queue-notify` env knobs (debounce/batch, spool path, dry-run sink) are
documented in that file's module docstring.

## Implementation note

This is a Python 3 script (no third-party runtime deps). It was previously vendored in the
private dotfiles repo and lives here so deployments from this public repo (e.g. work
laptops) can pick it up directly.

The Rust daemon `claude-watch` itself does NOT consume `queue.json`. It is intentionally
schema-agnostic: `claude-watch active-agents` exposes live process facts and lets
`session-task` own the queue model. Keeping the queue model in Python avoided rewriting
~2400 lines of carefully-tuned scope-overlap and lock semantics that already work.

## Postgres backend (opt-in, row per item)

The default store is `queue.json`. A Postgres backend exists for deployments
where several hosts/containers write the queue (one lock domain over TCP
instead of a flock on a bind mount). It is **off unless selected**.

**Selecting it.** `SESSION_TASK_QUEUE_BACKEND=postgres` (env wins), or the file
`<queue dir>/backend` containing `postgres`. The DSN comes from
`SESSION_TASK_PG_DSN` (env wins) or the 0600 file `<queue dir>/pg-dsn`
(`postgresql://user:pass@host:port/db`; never commit it). Host `auto` means
`host.docker.internal` inside a container and `127.0.0.1` on the host. A
container that cannot resolve the host alias is pointed at the database by
setting `SESSION_TASK_PG_DSN` in its own environment (for example
`postgresql://user:pass@db-container:5432/db` on the shared docker network).

**Layout.** One row per item in `queue_items` (typed, indexed columns for
`status`, `group_id`, `group_head`, `priority`, `scope text[]`, owner/agent
fields, the main timestamps, `wait_on`, `ci`; every other field, and any value
whose type does not fit its column, lives in the `extra jsonb` column, so no
field is ever lost), an append-only `item_history` (one after-image per
change, with the command that made it), `queue_meta` (locked scopes, a
monotonic version) and `schema_migrations`. Schema changes are numbered
migrations applied idempotently (`queue pg-migrate`); a database newer than
the tool is refused rather than guessed at.

**Write path.** A command loads the *live* queue (every non-terminal item)
plus the terminal rows it names or depends on, runs the same logic as the JSON
backend, then upserts only the rows that changed, deletes only the removed
ones, and appends history, inside one short transaction. Commands that scan
history (`list --all`, `prune`, `resurrect`, `depend`, `migrate`, `ci list`)
load the whole table. Writers serialize on a transaction-scoped advisory lock
held only for that load/mutate/save window (milliseconds); pure readers
(`show`, `ready`, `spawn-check`, ...) take no lock. A killed process loses its
transaction, never half-applies it.

**Fail loud.** Any database problem exits 75 with a `queue-corrupt-unrecoverable`
alert. There is no fallback to an empty or stale queue.

**`queue.json` mirror.** Direct file readers (queue-minisite's read path,
work-queue-exporter, indexer connectors, container eval scripts) keep reading
`queue.json`. After each committing write a detached, single-flight
`queue pg-mirror` process re-exports it from the database, **off the hot
path**. Freshness guarantee: the file reflects every committed write within
`SESSION_TASK_MIRROR_DEBOUNCE` seconds (default 0.5) plus the export time
(well under 1 s for a 17 MB queue); during a burst of writes it is refreshed once per
window, never later than one window after the last write. Anything that needs
fresh state must call `session-task` itself. `SESSION_TASK_MIRROR=sync`
exports inline, `off` disables it. The mirror carries a `mirror` stamp
(`pg_version`, `exported_at`); `queue pg-status` prints the file's age.

**Commands.** `queue pg-migrate [--dry-run] [--force]` imports `queue.json`
(backs it up first; a no-op if the database is already initialised, `--force`
REPLACES the database from the file). `queue pg-export-json` writes the
database back as a plain legacy `queue.json` (rollback). `queue pg-status
[--postgres]` shows schema version, items by status, history rows and mirror
age; `--postgres` is a read-only probe that works while the backend is JSON.

**History retention.** `item_history` is append-only and grows with every
change. `queue history-prune [--older-than 90d] [--dry-run] [--batch N]
[--json]` deletes history rows older than the threshold (units `Nd`/`Nh`/`Nm`,
default `90d`) in batched statements, always keeping the newest row of every
item that still exists in `queue_items`. Idempotent (a second run deletes
nothing); `--dry-run` only counts. On the JSON backend it reports that there is
no history table and exits 0. It does not touch `queue_items`, so it needs no
queue lock. Run it periodically (e.g. daily) from the host scheduler.

**Read-only listing.** `queue list --no-reconcile` skips the hostjob self-heal
write, for hook/evaluator read paths. The container evaluators
`eval-unacked-agent-completion` and `eval-orphaned-running-hard-gate` call
`session-task queue list --json --no-reconcile` so they see committed state on
either backend (the `queue.json` mirror lags up to ~1.5 s on Postgres); they
fall back to reading `queue.json` when `session-task` is not on PATH, exits
non-zero, times out (4 s), or `$CLAUDE_QUEUE_FILE` is set.

**Cutover** (from JSON; the queue must be quiescent, i.e. stop writers or do it
in a quiet window):

1. Put the DSN in `<queue dir>/pg-dsn` (0600) and, for any container that
   runs `session-task`, set `SESSION_TASK_PG_DSN` in its environment.
2. `session-task queue pg-migrate` (idempotent; leaves `queue.json` untouched).
3. Compare counts: `session-task queue pg-status` against `queue.json`.
4. `echo postgres > <queue dir>/backend`, then smoke-test `queue list --ready`,
   `queue add` + `queue abandon`.

**Rollback.** `session-task queue pg-export-json && rm <queue dir>/backend`
(and unset `SESSION_TASK_QUEUE_BACKEND` / the container's DSN). Do the export
first if any write happened on Postgres; the mirror is only a cache.

**A containerised writer** (for example a web UI that shells out to
`session-task` for Stop / force-start actions) shares the same queue directory,
so it reads the same `backend` file; give it its own route to the database with
environment only, in its compose service:

```yaml
environment:
  SESSION_TASK_PG_DSN: postgresql://user:pass@db-container:5432/dbname
```

(the container must share a docker network with the database; `SESSION_TASK_PG_DSN`
wins over the `pg-dsn` file, so the host alias `auto` is never consulted, and
the backend itself is still chosen by the shared `backend` file, so one flip
moves the host and the container together). Give the container its DSN BEFORE
flipping the `backend` file; a container with the postgres backend selected but
no reachable DSN fails loud (exit 75) rather than writing JSON.

Run the backend tests against a THROWAWAY database (never the live queue DB):
`SESSION_TASK_TEST_PG_DSN=postgresql://u:p@host:5433/scratchdb
SESSION_TASK_TEST_BACKEND=postgres pytest tests/` runs the entire suite on
Postgres (one schema per test; postgres tests skip cleanly when no database is
reachable).

## Launcher and bytecode cache

`session-task` is a small launcher; the implementation is
`session_task_impl.py`. A script's own source is re-compiled on every run
(~65 ms for 12k lines), a module's bytecode is cached in `__pycache__`, so the
launcher loads the implementation through the import machinery and executes it
in its own namespace. Behaviour is unchanged (`__name__`, `__file__`, tests
that load the file and patch globals). A read-only checkout simply compiles on
each run, as before.

## Tests

```bash
cd tools/session-task
uv run --python 3.11 --with pytest pytest tests/ -v
```

382 cases, ~2min. All tests are self-contained — each runs against a
tempdir `$HOME` so the live `~/.config/session/queue.json` is never
touched. CI runs the same suite via `make test-session-task`.

### Archive-on-done behavior

`session-task queue done <id>` / `queue abandon <id>` copy the
spawning subagent's JSONL transcript (or workload `.output` file, for
workload-bound items) into `~/.config/session/queue-logs/<id>.jsonl`
and stamp `log_archive_path` on the item. The queue-minisite UI
surfaces a "View log" affordance on historical entries via that field.

The lookup chain for the spawning agent is:

1. **State file** — `$CLAUDE_AGENTS_STATE` (default
   `/var/lib/claude-watch/active-agents.json`). Maintained by a cron
   that runs `claude-watch active-agents --json --write-state` every
   minute on canonical homelab deploys. Cheap (one open + json.load)
   and current within ~60s.

2. **Binary fallback** — when the state file is missing / unreadable
   / empty AND `$CLAUDE_AGENTS_STATE_FALLBACK_BIN` resolves on PATH
   (default `claude-watch`), shell out to `<bin> active-agents
   --json` and parse the result inline. This is the container-deploy
   path where no cron exists — the in-container claude-watch binary
   walks the bind-mounted `~/.claude/projects/` tree on demand.

Both paths are best-effort: failures (missing binary, malformed JSON,
non-zero exit, subprocess timeout) yield a `[archive] no agent
record` stderr warning and skip the archive step. The lifecycle
transition (done / abandon) always completes regardless.

Set `CLAUDE_AGENTS_STATE_FALLBACK_BIN=""` to disable the fallback.

### Rotation / archival (`queue rotate`)

Both `queue-logs/` and `completed-tasks.jsonl` grow **unbounded** — nothing
pruned them (queue-logs reached ~2500 entries; completed-tasks grew multi-MB,
which made the 2026-08-16 queue.json corruption incident bigger). `session-task
queue rotate` bounds both:

```bash
session-task queue rotate                 # apply defaults
session-task queue rotate --dry-run --json # preview, mutate nothing
```

1. **queue-logs prune** — deletes transcript archives (files OR dirs) older
   than `--queue-logs-max-age` days (default 30), then enforces a hard
   `--queue-logs-max-count` floor (default 500), deleting the oldest-by-mtime
   beyond it. Recent transcripts stay so the q-site "View log" affordance keeps
   working on recent Done cards.

2. **completed-tasks roll** — once the live file exceeds `--completed-max-mb`
   (default 5 MB), the oldest rows move into a dated
   `completed-archive/completed-tasks-<UTC>.jsonl.gz` segment and the most
   recent `--completed-retain` lines (default 2000) stay in the **live** file.
   Old gz segments are themselves capped (default 20; `ROTATE_COMPLETED_ARCHIVE_MAX`).

**q-site DONE-view coordination (#581):** the DONE view reads the live
`completed-tasks.jsonl`. Rotation deliberately keeps the recent tail *in that
live file*, so a roll never hides recent done items from the view — no minisite
change is required. Deep history lives in the gz segments.

**Safety** (reuses the #580 atomic-write/lock patterns): the completed-tasks
roll holds the same `fcntl.flock` the append path (`log_completed`) takes, so a
concurrent `queue done`/`complete` is never lost mid-roll. The gz segment is
written (temp + `os.replace`) **before** the live file is truncated, so a crash
leaves a benign superset, never a gap; the live rewrite is atomic
(`_atomic_write_text`).

Every threshold is overridable via env var (`ROTATE_QUEUE_LOGS_MAX_AGE_DAYS`,
`ROTATE_QUEUE_LOGS_MAX_COUNT`, `ROTATE_COMPLETED_MAX_BYTES`,
`ROTATE_COMPLETED_RETAIN`, `ROTATE_COMPLETED_ARCHIVE_MAX`; malformed values
fall back to defaults) as well as per-invocation CLI flag.

**Scheduling:** wired as a daily cron-producer, NOT a watcher (per the repo's
watcher-vs-producer guidance) — job-name `session-rotate` in
`container/cron.d/cw-default` (04:17 daily), toggle via
`cw-cron-toggle disable|enable session-rotate`. A commented equivalent row
ships in `cron.d/cw-host` for host/systemd deploys, tagged
`# optional: session-rotate`; enable it at install time with
`scripts/install-host-cron.sh --enable session-rotate` (or
`CW_HOST_CRON_ENABLE=session-rotate`) — no template edit needed.

## Quarantined items: persistent alerts and the three exits

`queue abandon` on a running/wedged item does not free its scope; it moves the
item to `quarantined` (the process may still be alive). A quarantined item
holds its scope until an operator closes it, so it must never sit silently:

- Entering quarantine emits a `queue-quarantined` claude-event
  (priority `high`, `data.tier=actionable`) with the id, summary, scope,
  reason and age. The `data` also carries `exits` (the three exit commands),
  `ack_command`, `ack_clears_quarantine=false`, and for `hostjob:` rows
  `is_hostjob`, `hostjob_label`, `exit_code` and `log_path`.
- `session-task queue renotify-quarantined` (cron, every 5 minutes) re-emits
  the event for every item still quarantined, once per cadence
  (`CW_QUARANTINE_RENOTIFY_MINUTES`, default 15). Acking an event does not
  silence it: the next sweep fires again until the item leaves quarantine.
- The three exits:
  - `session-task queue done <id>` - the work finished
  - `session-task queue resurrect <id>` - respawn a replacement
  - `session-task queue release <id> --reason '...'` - the process is gone

hostjob rows: the hostjob reaper has just waited on the worker, so a job that
exited (any rc) is proven finished. It closes the row with
`queue done` (rc 0) or `queue abandon --confirmed-dead --reason "hostjob exit
N (log: ...)"` (rc != 0), never a plain abandon, so ordinary CI failures no
longer quarantine. Only a hostjob whose reaper vanished without recording an
exit reaches quarantine, and then it alerts like any other. If the remote
(ssh) queue is unreachable at exit, the row stays `running` and
`queue reconcile-hostjobs` closes it from the recorded status.
