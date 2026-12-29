//! claude-watch: persistent daemon that monitors Claude Code health via tmux.
//!
//! Replaces the Python cron-based predecessor with a continuously-running
//! Rust daemon. Observes tmux pane state, Claude Code status bar, heartbeat
//! files, and watcher processes to detect and recover from stuck states.
//!
//! Features:
//!   - Dead process detection (Claude Code crashed -> restart)
//!   - Fresh /clear detection (inject resume prompt)
//!   - Heartbeat stale detection (zombie -> alert + inject)
//!   - Token-stall detection (tokens unchanged + bashes declining)
//!   - Foreground blocking detection (too long in foreground ops)
//!   - Individual watcher health monitoring
//!   - Exponential backoff on alerts
//!   - State persistence across restarts
//!   - Structured JSON logging
//!
//! Usage:
//!   claude-watch          # run the daemon (default)
//!   claude-watch status   # show Claude Code status and exit

mod active_agents;
mod agent;
mod alert;
mod autoresolve;
mod autoresolve_mod;
mod bypass_consent;
mod cadence;
mod cmd;
mod config;
mod credentials;
mod event_bus;
mod hook_fire;
mod idle_autocompact;
mod inject_dispatch;
mod inject_intent;
mod inject_lock;
mod inject_menu;
mod inject_probe;
mod inject_recover;
mod logging;
mod metrics;
mod obligation_arm;
mod policy;
mod proc_util;
mod queue_check;
mod reminders;
mod respawn;
mod session_event;
mod stale_ready;
mod state;
mod status;
mod task_filters;
mod task_watch;
mod thinking_verbs;
mod tmux;
mod token_usage;
mod watcher;
mod workload;

use clap::{Parser, Subcommand};
use std::path::Path;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::Duration;
use tokio::signal::unix::{signal, SignalKind};
use tokio::time::sleep;
use tracing::info;

use config::load_config;
use logging::{write_jsonl_log, write_legacy_log};
use state::{load_state, save_state};

#[derive(Parser)]
#[command(name = "claude-watch", about = "Monitor Claude Code health via tmux")]
struct Cli {
    #[command(subcommand)]
    command: Option<Commands>,
}

#[derive(Subcommand)]
enum Commands {
    /// Show Claude Code status and exit
    Status {
        /// Output as JSON
        #[arg(long)]
        json: bool,

        /// Print just the token count
        #[arg(long)]
        tokens: bool,

        /// Print just the bash/background task count
        #[arg(long)]
        bashes: bool,
    },
    /// Trigger a version update immediately (bypass schedule)
    Update {
        /// Force update even if versions match
        #[arg(long)]
        force: bool,
    },
    /// Log session lifecycle events and show statistics
    Event {
        #[command(subcommand)]
        action: EventAction,
    },
    /// List and kill Claude Code subagents
    Agent {
        #[command(subcommand)]
        action: AgentAction,
    },
    /// Enumerate live agents (subagent PIDs + running workload labels)
    ///
    /// Read-only, fact-only output for downstream tools that want to
    /// cross-reference live processes against their own task queues. The
    /// JSON shape is `{"subagents": [pid, ...], "workloads": [label, ...]}`.
    /// claude-watch does NOT consume queue.json, scope tokens, or any
    /// caller-side schema; consumers join the data on their side.
    #[command(name = "active-agents")]
    ActiveAgents {
        /// Output as JSON (default: human-readable)
        #[arg(long)]
        json: bool,
        /// Max JSONL-mtime age (seconds) for an agent to count as alive.
        /// Subagents share the parent Claude PID, so per-subagent /proc
        /// liveness is impossible — we infer "still working" from the
        /// transcript being actively appended. Default: 120s.
        #[arg(long, default_value_t = active_agents::DEFAULT_AGENT_ALIVE_MAX_AGE_SECS)]
        max_age_seconds: u64,
        /// If set, also write the JSON output atomically to this path.
        /// Intended for cron-driven publishing to a bind-mountable
        /// location (e.g. /var/lib/claude-watch/active-agents.json) so
        /// other processes can read it without shelling out.
        #[arg(long, value_name = "PATH")]
        write_state: Option<String>,
    },
    /// Manage task-watch (background task tmux panes)
    Task {
        #[command(subcommand)]
        action: TaskAction,
    },
    /// Manage watchers (supervision, enable/disable, restart)
    Watcher {
        #[command(subcommand)]
        action: WatcherAction,
    },
    /// Launch long-running workloads in the tasks tmux session
    Workload {
        #[command(subcommand)]
        action: WorkloadAction,
    },
    /// Write Prometheus textfile metrics from claude-watch state
    Metrics,
    /// Emit a `queue-stale-ready` claude-event when one or more
    /// `session-task` queue items have been ready+pending past a
    /// threshold (default 6 minutes). Single-emit per queue id; aggregates
    /// multiple qualifying items into one event per tick.
    ///
    /// Designed for cron (every 5 minutes). Reads queue state via the
    /// `session-task` CLI; persists the per-qid emit ledger at
    /// `<state-dir>/stale-ready-state.json`. Default state dir is
    /// `/var/lib/claude-watch` to align with the in-container
    /// `active-agents.json` writer; override with --state-dir or the
    /// `CLAUDE_WATCH_STATE_DIR` env var.
    #[command(name = "stale-ready-check")]
    StaleReadyCheck {
        /// Stale-ready threshold in minutes. Items must be pending +
        /// ready for at least this long to qualify.
        #[arg(long, default_value_t = stale_ready::DEFAULT_THRESHOLD_MIN)]
        threshold_min: u64,
        /// Directory holding the per-emitter state file
        /// (`stale-ready-state.json`). Falls back to
        /// `CLAUDE_WATCH_STATE_DIR` env var, then `/var/lib/claude-watch`.
        #[arg(long, value_name = "PATH")]
        state_dir: Option<String>,
        /// Print the event JSON to stdout WITHOUT emitting a file or
        /// updating the state ledger. For inspection / testing.
        #[arg(long)]
        dry_run: bool,
    },
    /// Emit `queue-stuck` / `queue-orphaned` claude-events when one or
    /// more `session-task` queue items are STUCK (wedged, or a running
    /// item whose heartbeat is stale) or ORPHANED (a running item whose
    /// explicitly-claimed owning PID is no longer alive).
    ///
    /// This is the IN-TREE equivalent of the out-of-tree Prometheus
    /// `WorkQueueStuckSoft` / `WorkQueueOrphaned` alert rules, so stuck/
    /// orphan detection no longer depends on an external Prometheus +
    /// alertmanager. Designed for cron (every few minutes). Single-emit
    /// per (qid, condition); persists the dedup ledger at
    /// `<state-dir>/queue-check-state.json`.
    ///
    /// **Emission is gated behind `[queue_check] emit_events` in
    /// config.toml, default FALSE** — the capability ships in every build
    /// but stays silent unless explicitly enabled. `--force-emit`
    /// overrides the config for one-shot testing; `--dry-run` prints the
    /// event JSON without emitting or touching the ledger.
    #[command(name = "queue-check")]
    QueueCheck {
        /// Heartbeat-staleness threshold (minutes) for the `stuck`
        /// condition. Overrides `[queue_check] stale_heartbeat_min`.
        #[arg(long)]
        stale_heartbeat_min: Option<u64>,
        /// Grace window (seconds) before a `running` item with NO
        /// active-agent binding is flagged orphaned (the never-spawned
        /// case). Overrides `[queue_check] no_binding_grace_secs`.
        #[arg(long)]
        no_binding_grace_secs: Option<u64>,
        /// Minutes without a sync after which an open passive CI row is
        /// reported `queue-ci-stale`. Overrides `[queue_check]
        /// ci_stale_sync_min`.
        #[arg(long)]
        ci_stale_sync_min: Option<u64>,
        /// Minutes an open passive CI row may stay open before it is
        /// reported `queue-ci-stale`. Overrides `[queue_check]
        /// ci_max_run_min`.
        #[arg(long)]
        ci_max_run_min: Option<u64>,
        /// Directory holding the per-emitter state file
        /// (`queue-check-state.json`). Falls back to
        /// `CLAUDE_WATCH_STATE_DIR` env var, then `/var/lib/claude-watch`.
        #[arg(long, value_name = "PATH")]
        state_dir: Option<String>,
        /// Emit events regardless of the `[queue_check] emit_events`
        /// config toggle. For one-shot testing / manual runs.
        #[arg(long)]
        force_emit: bool,
        /// Print the event JSON to stdout WITHOUT emitting a file or
        /// updating the dedup ledger. For inspection / testing.
        #[arg(long)]
        dry_run: bool,
    },
    /// Fire a hybrid-model hook reminder (invoked by Claude Code hooks).
    ///
    /// Writes a marker to `~/.cache/claude-watch/reminders/<type>.json` so
    /// the daemon knows to defer its fallback injection, and emits a hook
    /// JSON response on stdout that injects reminder text into the
    /// conversation.
    #[command(name = "hook-fire")]
    HookFire {
        /// Reminder type: context_high | version_update | pre_compact
        kind: String,
        /// Override the hookEventName echoed in the JSON response. Defaults
        /// to a sensible per-type value (Stop / SessionStart / PreCompact).
        #[arg(long)]
        hook_event: Option<String>,
    },
    /// Probe out-of-process inject into a panel-mode Claude Code agent
    /// (Linux pidfd_getfd). Confirms the inject works; does NOT replace
    /// daemon-driven interruption logic. See `docs/sse-protocol.md` for
    /// the empirical re-probe write-up.
    #[command(name = "inject-probe")]
    InjectProbe {
        /// Target agent PID (a `claude --input-format stream-json ...`
        /// process spawned by an IDE extension or SDK caller).
        #[arg(long)]
        pid: u32,
        /// Plain UTF-8 message text. Will be wrapped in a stream-json
        /// `{"type":"user","message":...}` line before injection.
        #[arg(long)]
        text: String,
        /// Emit machine-readable JSON outcome on stdout.
        #[arg(long)]
        json: bool,
    },
    /// Type text into a Claude Code (vim-mode) tmux pane and submit it,
    /// verifying the submission actually landed.
    ///
    /// This is the ONE centralized tmux send-keys / submit choreography.
    /// Shell tooling (cw-watcher-health-check, mcp-reconnect, self-clear)
    /// MUST shell out to this subcommand instead of hand-rolling
    /// `tmux send-keys` sequences — drifted copies of that logic (one of
    /// which injected alert text WITHOUT submitting it) are the bug this
    /// subcommand exists to retire.
    ///
    /// DEFAULT (no `--escape`): NON-CANCELLING. Enter INSERT with an
    /// idempotent `i`, type, submit with a bare Enter from INSERT. No
    /// Escape is ever sent, so an in-flight turn is not interrupted and a
    /// modal on the pane is not cancelled. There is no `dd` line-clear on
    /// this path (it would need the turn-cancelling Escape), so BEFORE
    /// pressing Enter the prompt line is checked to hold our payload and
    /// nothing else. If it holds anything more, the typed payload is
    /// retracted with backspaces and the inject is REFUSED (exit 4) rather
    /// than submitting a splice of two payloads.
    ///
    /// With `--escape`: the historical CANCELLING choreography —
    /// Escape→NORMAL coercion, dd line-clear, `i` INSERT verify-and-retry,
    /// literal type, then Tab→Escape→Enter to submit (or a bare Enter for
    /// `--slash-command`). The `dd` clears the line, so the exclusivity
    /// check does not apply there.
    ///
    /// Exit codes:
    ///   0  typed (`--no-submit`), or the submission was verified.
    ///   3  submit keystrokes were sent but the payload was still on the
    ///      input line after the verify window — the submit did not land.
    ///   4  REFUSED: after typing, the prompt line held more than our
    ///      payload. The payload was retracted and nothing was submitted.
    ///      Retry when the line is clear.
    ///   5  the submit landed and opened a menu, and an answer to it
    ///      (`--answer N`, or the automatic `/model` confirmation) was
    ///      attempted but did not land — the menu is still waiting.
    ///
    /// MENUS: after submitting a slash command (or any payload, with
    /// `--answer`), the pane is watched briefly for a `❯`-selected numbered
    /// menu. An allowlisted one (the `/model` switch confirmation) or the
    /// one `--answer` names is answered; any other is left alone and
    /// REPORTED (stderr, and the `menu` field of `--json`) with exit 0, since
    /// callers like `/login` and `/mcp` open menus on purpose.
    Inject {
        /// Text to type (and, unless --no-submit, submit).
        #[arg(long, value_name = "TEXT")]
        submit: String,

        /// Target tmux pane (e.g. `claude-container:0.0`). Defaults to
        /// $CW_WATCHER_HEALTH_PANE, then $CLAUDE_WATCH_PANE, then the
        /// `[tmux] dashboard_pane` config value, then auto-detection via
        /// the claude-pane scan, then `claude-container:0.0`.
        #[arg(long, value_name = "PANE")]
        pane: Option<String>,

        /// Type the text but do NOT submit it (no Tab/Escape/Enter). Always
        /// exits 0 — there is no submission to verify.
        #[arg(long)]
        no_submit: bool,

        /// Submit as a slash command: bare Enter from INSERT mode instead of
        /// the Tab→Escape→Enter regular-text sequence. Slash commands do NOT
        /// submit via Escape→NORMAL→Enter (documented self-clear `/clear` bug).
        #[arg(long)]
        slash_command: bool,

        /// CANCELLING inject: lead with the Escape→NORMAL blast and `dd`
        /// line-clear before typing. OFF BY DEFAULT (Andrew, 2026-08-18) —
        /// that Escape is what CANCELS an in-flight turn, and it also cancels
        /// any modal standing on the pane (which is why the login flow could
        /// not use this subcommand at all). Opt in only when the caller
        /// genuinely needs the turn seized AND the prompt line wiped before
        /// typing: self-clear's `/clear`, mcp-reconnect's `/mcp`.
        #[arg(long, visible_alias = "cancel")]
        escape: bool,

        /// DEPRECATED no-op, kept so older callers keep parsing. Not
        /// cancelling the turn is the DEFAULT now; pass `--escape` for the
        /// opposite. Accepted because container scripts and the host binary
        /// deploy independently, so a rollout can briefly run an updated
        /// binary against a script that still passes this flag.
        #[arg(long)]
        no_cancel: bool,

        /// Answer the selection menu the submit opens by choosing option N
        /// (the number shown in the menu). The cursor is moved there with
        /// verified Up/Down presses and confirmed with Enter; a digit is
        /// never typed. Without this flag only allowlisted menus are
        /// answered (today: the `/model` "Switch model?" confirmation, when
        /// the payload is a `/model` command); any other menu is reported
        /// and left alone.
        #[arg(long, value_name = "N", value_parser = clap::value_parser!(u32).range(1..=99))]
        answer: Option<u32>,

        /// How long to watch the pane for a menu after submitting. Defaults
        /// to 10s for `/model` (ends early once the dialog shows or the
        /// switch applies) and 3s for other slash commands; regular text is
        /// only watched when `--answer` is given. `0` disables the watch.
        #[arg(long, value_name = "SECS")]
        menu_wait: Option<u64>,

        /// Report allowlisted menus (the `/model` confirmation) instead of
        /// answering them.
        #[arg(long)]
        no_auto_answer: bool,

        /// Emit machine-readable JSON outcome on stdout.
        #[arg(long)]
        json: bool,
    },
    /// Scrape the Claude Code OAuth login URL out of the tmux pane.
    ///
    /// Companion to `inject`: `inject --slash-command /login` puts the login
    /// dialog on screen, `login-url` reads the resulting
    /// `https://claude.ai/oauth/authorize?...` link back OUT of it. The URL is
    /// reassembled across tmux's hard line wraps by the same
    /// `tmux::extract_login_url` the daemon's reactive reauth path uses, so
    /// there is exactly ONE copy of that parser.
    ///
    /// Exit codes: 0 = URL printed on stdout. 4 = no URL found (already logged
    /// in, dialog not rendered yet, or the pane is wedged). A missing URL is
    /// ALWAYS an error — callers must never treat it as success.
    LoginUrl {
        /// Target tmux pane. Same resolution order as `inject`.
        #[arg(long, value_name = "PANE")]
        pane: Option<String>,

        /// Poll for up to N seconds for the URL to appear. The dialog is not
        /// rendered the instant `/login` is submitted, so a single-shot read
        /// races it. 0 = single shot (default).
        #[arg(long, default_value_t = 0, value_name = "SECS")]
        wait: u64,

        /// Reject this URL if it is the one found (it is a STALE URL left on
        /// screen by an earlier login). Repeatable. Lets a caller snapshot the
        /// pane before injecting `/login` and refuse to report the old link as
        /// if it were the new one.
        #[arg(long, value_name = "URL")]
        not: Vec<String>,

        /// Emit machine-readable JSON outcome on stdout.
        #[arg(long)]
        json: bool,
    },
    /// Report whether the Claude Code login is about to expire — read only.
    ///
    /// Shows both halves of the signal the daemon's proactive re-login path
    /// acts on: Claude Code's on-screen "Your login expires in N days"
    /// warning, and the OAuth credential store it is corroborated against.
    /// Neither is sufficient alone — the on-screen text is also just a
    /// sentence that can appear in conversation, and the store closes the gap
    /// left by the warning's transient form, which is on screen for about
    /// fifteen seconds at a time.
    ///
    /// This command NEVER injects, types, or opens a dialog. It is the safe
    /// way to see what the daemon is seeing.
    ///
    /// Exit codes: 0 = nothing expiring. 3 = expiring inside the warning
    /// window. 4 = already expired (the REACTIVE reauth path's territory).
    LoginExpiry {
        /// Target tmux pane. Same resolution order as `inject`.
        #[arg(long, value_name = "PANE")]
        pane: Option<String>,

        /// Override the credential store path (default:
        /// `$HOME/.claude/.credentials.json`).
        #[arg(long, value_name = "PATH")]
        credentials_file: Option<String>,

        /// Emit machine-readable JSON outcome on stdout.
        #[arg(long)]
        json: bool,
    },
    /// Backend of the `cw-autoresolve` Claude Code mod (`mods/cw-autoresolve`).
    ///
    /// `decide` reads a JSON request `{command, agent_id?, warning?}` on stdin
    /// and prints `{"answer":"allow"|"deny"|"abstain",...}`: the same rules
    /// file, audit log, kill switch and rate limit as the tmux autoresolve
    /// path. `heartbeat` stamps the mod's liveness file. Both exit 0 when they
    /// ran; a decide failure answers `abstain` so the engine's own verdict
    /// (and the tmux fallback) stands.
    #[command(name = "autoresolve-mod")]
    AutoresolveMod {
        #[command(subcommand)]
        action: AutoresolveModAction,
    },
}

#[derive(Subcommand)]
enum AutoresolveModAction {
    /// Decide one Bash command (JSON on stdin, JSON on stdout).
    Decide,
    /// Write the mod heartbeat file.
    Heartbeat {
        /// Mod instance id (changes when the mod reloads).
        #[arg(long, default_value = "")]
        instance: String,
        /// Event that triggered the heartbeat (`tick`, `session.start`, `session.end`).
        #[arg(long, default_value = "tick")]
        event: String,
        /// The mod's hooks are registered and answering.
        #[arg(long)]
        ready: bool,
    },
}

#[derive(Subcommand)]
enum WorkloadAction {
    /// Start a workload in tmux
    ///
    /// The pane is a TTY, so pagers are neutralised: GIT_PAGER=cat
    /// PAGER=cat MANPAGER=cat SYSTEMD_PAGER= LESS=-FRX are exported
    /// unless already set in the caller's environment (explicit values,
    /// even empty, win). Otherwise `git log` etc. would hang in `less`.
    Run {
        /// Short label for the workload
        label: String,
        /// Optional queue id this workload is bound to (`q-XXXX`).
        ///
        /// First-class workload model (Andrew DM 2026-05-03 05:23 ET):
        /// when set, the `workload-done` event carries the queue id
        /// AND on workload exit the queue item is transitioned to
        /// `done` (clean rc=0) or `abandoned` (non-zero rc / killed)
        /// via `session-task`. Workload completion IS queue
        /// completion — no separate respawn dance. Resolves the
        /// q-2026-05-03-1e7d orphaned-workload bug.
        ///
        /// When --queue-id is omitted, `workload run` auto-creates a
        /// queue row (scope `workload:<label>`) and binds the workload
        /// to it. Queue binding is MANDATORY: there is no opt-out, and
        /// a workload that cannot be bound refuses to start.
        #[arg(long = "queue-id")]
        queue_id: Option<String>,
        /// RETIRED. Queue binding is mandatory — every workload must be
        /// bound to a queue item. Accepted only so the flag can be
        /// rejected with an explanation instead of clap's generic
        /// "unexpected argument".
        #[arg(long = "no-queue", hide = true)]
        no_queue: bool,
        /// Command to run (after --)
        #[arg(trailing_var_arg = true, allow_hyphen_values = true, num_args = 0..)]
        cmd: Vec<String>,
    },
    /// Show workloads (pruned ones hidden unless --all)
    #[command(alias = "ls")]
    List {
        /// Include workloads whose finished pane was pruned
        #[arg(short, long)]
        all: bool,
    },
    /// Close tmux panes of FINISHED workloads (never running ones)
    ///
    /// Keeps state, `.output` logs and queue history, so `workload log
    /// <label>` still works for pruned workloads. `workload run` also
    /// auto-prunes (panes done >10m) when the session hits its pane limit.
    Prune {
        /// Only prune workloads finished at least this long ago (30m, 2h, 1d)
        #[arg(long, default_value = "6h")]
        older_than: String,
        /// List what would be pruned without closing anything
        #[arg(short = 'n', long)]
        dry_run: bool,
    },
    /// Block until workload completes, print final output.
    ///
    /// DISABLED BY DEFAULT — workloads emit a `workload-done` claude-event
    /// on exit which surfaces in the next UserPromptSubmit context, so
    /// blocking polling is redundant. Pass
    /// `--force-i-acknowledge-events-are-better` to override.
    Wait {
        /// Workload label
        label: String,
        /// Number of output lines to show (default: 20)
        #[arg(short = 'n', long, default_value_t = 20)]
        lines: usize,
        /// Acknowledge that the `workload-done` claude-event is the
        /// preferred completion signal and you specifically want to block
        /// anyway. Required — without this flag `wait` exits non-zero.
        #[arg(long = "force-i-acknowledge-events-are-better")]
        force_i_acknowledge_events_are_better: bool,
    },
    /// Block IN-PROCESS until a workload finishes, refreshing the bound
    /// queue item's heartbeat on a timer — then return.
    ///
    /// Purpose: let an agent (or the main loop) wait on a long workload
    /// WITHOUT either (a) tight-polling via separate `workload
    /// list`/`log` calls — each a fresh LLM turn that burns thousands of
    /// tokens — or (b) blocking in one long bash call that never
    /// refreshes the queue heartbeat (so WorkQueueStuckSoft /
    /// WorkQueueOrphaned eventually fire).
    ///
    /// `babysit` waits in-process (no LLM turns) and pats the queue
    /// heartbeat (`session-task queue heartbeat <qid>`) every
    /// `--heartbeat` seconds. It returns exit 0 the moment the workload
    /// reaches `done (exit N)`, or exit 75 (EX_TEMPFAIL) after
    /// `--max-block` seconds with the workload still running — the
    /// caller then re-invokes babysit to keep waiting. `--max-block`
    /// defaults to 540s, comfortably under the Bash tool's 600s hard
    /// cap, so a single babysit call never gets killed mid-wait.
    Babysit {
        /// Workload label to wait on
        label: String,
        /// Queue id (`q-XXXX`) whose heartbeat to refresh on the timer.
        #[arg(long = "qid")]
        qid: String,
        /// Seconds between `session-task queue heartbeat` refreshes
        /// (default 60). The deployed alert thresholds give this ample
        /// margin — see the babysit doc comment in `workload.rs`.
        #[arg(long = "heartbeat", default_value_t = 60)]
        heartbeat: u64,
        /// Seconds to block before returning exit 75 so the caller can
        /// re-invoke (default 540, under the 600s Bash-tool cap).
        #[arg(long = "max-block", default_value_t = 540)]
        max_block: u64,
        /// Seconds between in-process completion polls (default 15).
        #[arg(long = "poll", default_value_t = 15)]
        poll: u64,
    },
    /// Show/tail workload output
    Log {
        /// Workload label
        label: String,
        /// Follow output (tail -f)
        #[arg(short, long)]
        follow: bool,
        /// Number of lines (default: 20)
        #[arg(short = 'n', long, default_value_t = 20)]
        lines: usize,
    },
    /// Kill a running workload AND everything it spawned
    ///
    /// Not just the tmux pane: the pane's wrapper, the workload's
    /// `setsid` process group, and every descendant of both get
    /// SIGTERM, then SIGKILL after the grace period. Survivors are
    /// verified afterwards and reported; exit 3 means something
    /// outlived SIGKILL.
    Kill {
        /// Workload label
        label: String,
        /// Seconds to wait between SIGTERM and SIGKILL (default 5;
        /// env: WORKLOAD_KILL_GRACE_SECS)
        #[arg(long, value_name = "SECS")]
        grace: Option<f64>,
    },
    /// Internal: emit a workload-done claude-event. Called by the
    /// wrapper script after the workload exits. Hidden from `--help`.
    #[command(hide = true, name = "emit-done")]
    EmitDone {
        /// Workload label
        #[arg(long)]
        label: String,
        /// Exit code from the wrapper (negative = kill marker)
        #[arg(long)]
        exit_code: i32,
        /// Path to the workload's output log
        #[arg(long)]
        log_path: String,
        /// Set if this exit was synthesised by `workload kill`
        #[arg(long)]
        killed: bool,
        /// Queue id this workload was bound to. Baked into the
        /// wrapper script by `cmd_run` when `workload run --queue-id`
        /// was passed; empty / absent for legacy / unbound runs.
        #[arg(long = "queue-id")]
        queue_id: Option<String>,
    },
    /// Internal: stdin-to-stdout filter that prefixes every output line
    /// with `date -Iseconds`. The wrapper pipes the workload payload
    /// through it so `<label>.output` carries per-line timestamps that
    /// the queue dashboard can render. Hidden from `--help`.
    #[command(hide = true, name = "stamp")]
    Stamp,
    /// Wait on purpose, inside a workload, without looking hung
    ///
    /// Prints what it is waiting for every 5 minutes (which keeps the
    /// workload's progress heartbeat fresh), then runs the command after
    /// `--`, if any. `workload run` refuses a bare `sleep` over 900s.
    ///
    ///   workload run fetch -- workload sleep --for 3h --reason 'quota reset' -- ./fetch
    Sleep {
        /// How long to wait (e.g. 45m, 3h); max 24h
        #[arg(long = "for", value_name = "DUR", conflicts_with = "until")]
        for_: Option<String>,
        /// When to wake: RFC 3339 or local HH:MM
        #[arg(long, value_name = "TIME", required_unless_present = "for_")]
        until: Option<String>,
        /// What is being waited for
        #[arg(long)]
        reason: String,
        /// Command to run after the wait (after --)
        #[arg(last = true)]
        cmd: Vec<String>,
    },
}

#[derive(Subcommand)]
enum EventAction {
    /// Log a session event (boot, compaction, restart, exit, checklist, compact-prep)
    Log {
        /// Event type
        #[arg(value_parser = ["boot", "compaction", "restart", "exit", "checklist", "compact-prep"])]
        event_type: String,
        /// Optional context note
        #[arg(long, short)]
        note: Option<String>,
        /// Override token count (default: auto-detect from tmux)
        #[arg(long)]
        tokens: Option<u64>,
    },
    /// Show summary of session events
    Stats {
        /// Time window (e.g. 1h, 2d, 30m)
        #[arg(long)]
        since: Option<String>,
    },
    /// Show compaction frequency and interval analysis
    CompactionStats {
        /// Time window (e.g. 1h, 2d, 30m)
        #[arg(long)]
        since: Option<String>,
        /// Check if daily stats DM is due (exit 0 = due, exit 1 = not due)
        #[arg(long)]
        check: bool,
    },
    /// Show recent completed tasks from session-task
    History {
        /// Time window (e.g. 1h, 2d, 30m)
        #[arg(long)]
        since: Option<String>,
        /// Number of tasks to show
        #[arg(short, long, default_value = "10")]
        count: usize,
    },
}

#[derive(Subcommand)]
enum TaskAction {
    /// Create/reinit the tasks tmux session
    Init {
        /// Show all tasks including persistent watchers
        #[arg(long, short)]
        all: bool,
        /// Detach after creating (for systemd)
        #[arg(long)]
        detach: bool,
        /// Destroy and recreate session (kills workload panes)
        #[arg(long)]
        recreate: bool,
        /// Allow --recreate even with running workloads
        #[arg(long)]
        force: bool,
        /// SIGTERM -> SIGKILL grace, in seconds, for the workload
        /// teardown `--recreate --force` runs before destroying the
        /// session. Same budget (and same env override,
        /// WORKLOAD_KILL_GRACE_SECS) as `workload kill --grace`.
        #[arg(long)]
        grace: Option<f64>,
    },
    /// List tracked tasks
    #[command(alias = "ls")]
    List {
        /// Output as JSON
        #[arg(long)]
        json: bool,
    },
    /// Add a tail -f pane for a task
    Add {
        /// Task ID
        id: String,
        /// Display label for the pane
        #[arg(long, short)]
        label: Option<String>,
    },
    /// Kill a task pane
    Remove {
        /// Task ID
        id: String,
        /// Show what would be removed
        #[arg(long, short = 'n')]
        dry_run: bool,
    },
    /// Garbage-collect dead/orphaned panes
    Gc,
    /// Read-only attach to the tasks session (fatfinger-proof)
    Monitor {
        /// Use tmux -CC (iTerm2 control mode)
        #[arg(long)]
        cc: bool,
    },
    /// Read-write multi-client attach
    Attach {
        /// Use tmux -CC (iTerm2 control mode)
        #[arg(long)]
        cc: bool,
    },
    /// Prefix each stdin line with [HH:MM:SS]
    #[command(name = "timestamp-lines")]
    TimestampLines,
    /// Pretty-print agent JSONL from stdin
    #[command(name = "format-jsonl")]
    FormatJsonl,
    /// Compat shim: the daemon loop runs in-process in claude-watch now.
    /// Accepts and ignores --all / --poll-interval / --done-delay / --min-display.
    #[command(hide = true)]
    Daemon {
        #[arg(long, short)]
        all: bool,
        #[arg(long)]
        poll_interval: Option<u64>,
        #[arg(long)]
        done_delay: Option<u64>,
        #[arg(long)]
        min_display: Option<u64>,
    },
}

#[derive(Subcommand)]
enum AgentAction {
    /// List agents and their processes
    ///
    /// Reports every agent whose transcript is live or recently written,
    /// across all recently-active sessions, and names the session each
    /// row came from. Exits 2 (without printing a table) when no session
    /// can be resolved — a listing that cannot be trusted is worse than
    /// no listing.
    #[command(alias = "ls")]
    List {
        /// Also show watcher processes and long-idle agents
        #[arg(long, short)]
        all: bool,
    },
    /// Kill a specific agent (by ID, ID prefix, or PID)
    Kill {
        /// Agent ID (or prefix) or PID
        target: String,
        /// Show what would be killed
        #[arg(short, long)]
        dry_run: bool,
    },
    /// Kill all agent processes (not watchers)
    KillAll {
        /// Show what would be killed
        #[arg(short, long)]
        dry_run: bool,
    },
}

#[derive(Subcommand)]
enum WatcherAction {
    /// Run a watcher by name (exec start_cmd, wait for exit).
    ///
    /// For a `mode=monitor` watcher this does NOT exec anything: it prints
    /// the exact Monitor-tool invocation the main loop must arm (command,
    /// `persistent: true`) and records the intent, then exits 0.
    Run {
        /// Watcher name
        name: String,
    },
    /// List configured watchers (effective values after the user-dir
    /// override layer is applied; the SOURCE column + `layers:` footer say
    /// which file set what)
    #[command(alias = "ls")]
    List {
        /// Output as JSON
        #[arg(long)]
        json: bool,
    },
    /// Show running status of watchers.
    ///
    /// By default only ENABLED watchers are listed (the ones that are
    /// supposed to be running). Disabled (`off`) watchers are intentionally
    /// not running and are hidden to keep the view focused. Pass `--all` to
    /// include the disabled rows (the full historical listing).
    Status {
        /// Output as JSON (always includes disabled watchers regardless of --all).
        #[arg(long)]
        json: bool,
        /// Only emit output if at least one enabled watcher is DOWN.
        /// Stays completely silent (exit 0) when everything is healthy.
        /// Designed for the PostToolUse hook that surfaces watcher health
        /// after every tool call without spamming on healthy state.
        #[arg(long)]
        unhealthy_only: bool,
        /// Show ALL watchers, including disabled (`off`) ones. Without this
        /// flag the listing shows only enabled watchers.
        #[arg(long)]
        all: bool,
    },
    /// Stop ONE watcher: kill its processes (and their children) and clear
    /// its liveness records (`<name>.pid`, a pending monitor arm intent, and
    /// a `<name>.lock` whose recorded pid is dead).
    ///
    /// The per-watcher counterpart to `restart`, which stops EVERY enabled
    /// watcher. Idempotent: stopping something that is not running still
    /// cleans up whatever records are lying around, and exits 0. Config is
    /// untouched — use `disable` to stop it coming back.
    Stop {
        /// Watcher name
        name: String,
    },
    /// Enable a watcher (config flip only — main loop must spawn it).
    ///
    /// Per the cardinal rule, watchers can ONLY be started by Claude Code's
    /// main loop in its own process tree. `enable` therefore does NOT spawn
    /// the start_cmd; it only flips `enabled=true` in watchers.conf.
    /// Run `watcher-ctl run <name>` (as a main-loop background task)
    /// afterwards to actually start the watcher — `watcher-restart` will
    /// NOT (it only stops watchers).
    Enable {
        /// Watcher name
        name: String,
    },
    /// Disable a watcher (toggle + kill)
    Disable {
        /// Watcher name
        name: String,
    },
    /// Kill all enabled watcher processes and clean PID files
    Restart,
}

/// Aggregated facts rendered by `claude-watch status`.
///
/// Two clearly-labeled sections:
///   * `Claude Code:` — pane + tokens + active agents/tasks/watchers/bashes
///   * `claude-watch:` — self version + daemon service state
///
/// All fields are pure data; rendering is the responsibility of
/// [`format_status_human`] / [`status_json_value`] so the I/O entry point
/// (`run_status`) stays thin.
#[derive(Debug, Default)]
struct StatusReport {
    /// tmux pane id Claude Code is running in (`""` if pane discovery failed).
    pane: String,
    /// Token usage (0 when pane discovery failed).
    tokens: u64,
    /// Token budget from claude.max_context_tokens.
    max_tokens: u64,
    /// Open-bash count from the status bar (0 when discovery failed).
    bashes: u64,
    /// Auto-compact percentage remaining, when the status bar reported it.
    compact_remaining: Option<u32>,
    /// Claude Code version actually running (from /proc/PID/exe).
    cc_version_running: Option<String>,
    /// Claude Code version installed (from ~/.local/bin/claude symlink).
    cc_version_installed: Option<String>,
    /// Live subagent PIDs (children of the Claude PID, watchers/own-cmds excluded).
    active_agents: usize,
    /// Currently-running workload labels (tmux pane alive in `tasks` session).
    running_workloads: usize,
    /// Number of enabled watchers that are live (`WatcherStatus::is_live`:
    /// UP in either delivery mode, or monitor-mode ARMING).
    healthy_watchers: u32,
    /// Number of enabled watchers (`status != "off"`). Equal to total minus
    /// disabled rows.
    enabled_watchers: u32,
    /// Number of monitor-mode watchers whose Monitor task is live
    /// (`WatcherStatus::is_monitor_live`: live pid, ARMING excluded).
    live_monitors: u32,
    /// claude-watch's own crate version (compile-time CARGO_PKG_VERSION).
    claude_watch_version: &'static str,
    /// `Some(true)` if `claude-watch.service` reports `active`, `Some(false)`
    /// for any other state, `None` if `systemctl` is not available or the
    /// query failed.
    daemon_active: Option<bool>,
}

/// Pure: render a `StatusReport` as the human-readable two-section block.
///
/// Output shape (illustrative — exact whitespace tested below):
///
/// ```text
/// Claude Code:
///   Pane:           dashboard:0.0
///   Tokens:         467,176 / 1,000,000 (47%)
///   Compact:        42% remaining
///   Active agents:  1
///   Running tasks:  0
///   Live watchers:  4/4
///   Live monitors:  4
///   Open bashes:    2
///
/// claude-watch:
///   Version:        0.1.0
///   Service:        active
/// ```
///
/// Fields are omitted when not applicable (e.g. `Compact:` only renders when
/// the status bar surfaced a percentage; `Pane:` is dropped if pane discovery
/// failed). The two-section split makes it impossible to confuse Claude Code's
/// version with claude-watch's own — the previous output mixed both into a
/// single `Version:` line.
fn format_status_human(r: &StatusReport) -> String {
    let mut out = String::new();
    out.push_str("Claude Code:\n");
    if !r.pane.is_empty() {
        out.push_str(&format!("  Pane:           {}\n", r.pane));
    }
    if r.tokens > 0 || !r.pane.is_empty() {
        let pct = if r.max_tokens > 0 {
            r.tokens as f64 / r.max_tokens as f64 * 100.0
        } else {
            0.0
        };
        out.push_str(&format!(
            "  Tokens:         {} / {} ({:.0}%)\n",
            format_number(r.tokens),
            format_number(r.max_tokens),
            pct
        ));
    }
    if let Some(cr) = r.compact_remaining {
        out.push_str(&format!("  Compact:        {}% remaining\n", cr));
    }
    out.push_str(&format!("  Active agents:  {}\n", r.active_agents));
    out.push_str(&format!("  Running tasks:  {}\n", r.running_workloads));
    out.push_str(&format!(
        "  Live watchers:  {}/{}\n",
        r.healthy_watchers, r.enabled_watchers
    ));
    out.push_str(&format!("  Live monitors:  {}\n", r.live_monitors));
    out.push_str(&format!("  Open bashes:    {}\n", r.bashes));

    out.push_str("\nclaude-watch:\n");
    let cw_ver = r.claude_watch_version;
    let cc_running = r.cc_version_running.as_deref().unwrap_or("?");
    let cc_installed = r.cc_version_installed.as_deref().unwrap_or("?");
    // claude-watch self-version line stands alone (no "up to date" check —
    // we have no remote version source for ourselves).
    out.push_str(&format!("  Version:        {}\n", cw_ver));
    if let Some(active) = r.daemon_active {
        out.push_str(&format!(
            "  Service:        {}\n",
            if active { "active" } else { "inactive" }
        ));
    }
    // Claude Code version goes in the Claude Code section as a separate line
    // — but we put it here at the bottom of the bookkeeping so the visual
    // priority (tokens / agents / watchers / bashes) stays at the top.
    out.push_str(&format!(
        "\nClaude Code version: {} (installed: {})\n",
        cc_running, cc_installed
    ));
    if cc_running != "?" && cc_installed != "?" && cc_running != cc_installed {
        out.push_str(&format!(
            "  (running != installed — restart Claude Code to pick up {})\n",
            cc_installed
        ));
    }
    out
}

/// Build the JSON object for `claude-watch status --json`.
///
/// Backward-compat: every key from the pre-refactor shape (`pane`, `tokens`,
/// `bashes`, `compact_remaining`, `version`, `latest`) is preserved with the
/// same semantics. New keys are additive:
///   * `claude_watch_version` — claude-watch's own crate version
///   * `daemon_active` — bool when known, otherwise field is omitted
///   * `active_agents` — count of live subagent PIDs
///   * `running_workloads` — count of running workload labels
///   * `live_watchers`, `enabled_watchers` — healthy / total counts
///   * `live_monitors` — monitor-mode watchers with a live Monitor task
///
/// A consumer that grepped for the old keys keeps working.
fn status_json_value(r: &StatusReport) -> serde_json::Value {
    let mut map = serde_json::Map::new();
    if !r.pane.is_empty() {
        map.insert(
            "pane".to_string(),
            serde_json::Value::String(r.pane.clone()),
        );
    }
    if r.tokens > 0 || !r.pane.is_empty() {
        map.insert(
            "tokens".to_string(),
            serde_json::Value::Number(r.tokens.into()),
        );
    }
    if r.bashes > 0 || !r.pane.is_empty() {
        map.insert(
            "bashes".to_string(),
            serde_json::Value::Number(r.bashes.into()),
        );
    }
    if let Some(cr) = r.compact_remaining {
        map.insert(
            "compact_remaining".to_string(),
            serde_json::Value::Number(cr.into()),
        );
    }
    if let Some(ref v) = r.cc_version_running {
        map.insert("version".to_string(), serde_json::Value::String(v.clone()));
    }
    if let Some(ref v) = r.cc_version_installed {
        map.insert("latest".to_string(), serde_json::Value::String(v.clone()));
    }
    map.insert(
        "claude_watch_version".to_string(),
        serde_json::Value::String(r.claude_watch_version.to_string()),
    );
    if let Some(active) = r.daemon_active {
        map.insert("daemon_active".to_string(), serde_json::Value::Bool(active));
    }
    map.insert(
        "active_agents".to_string(),
        serde_json::Value::Number(r.active_agents.into()),
    );
    map.insert(
        "running_workloads".to_string(),
        serde_json::Value::Number(r.running_workloads.into()),
    );
    map.insert(
        "live_watchers".to_string(),
        serde_json::Value::Number(r.healthy_watchers.into()),
    );
    map.insert(
        "enabled_watchers".to_string(),
        serde_json::Value::Number(r.enabled_watchers.into()),
    );
    map.insert(
        "live_monitors".to_string(),
        serde_json::Value::Number(r.live_monitors.into()),
    );
    serde_json::Value::Object(map)
}

/// Query `systemctl is-active claude-watch.service`. Returns:
///   * `Some(true)` when the service is `active`
///   * `Some(false)` when systemctl ran but reported anything else
///     (`inactive`, `failed`, `activating`, ...)
///   * `None` when systemctl is not available or the call timed out
///
/// We deliberately don't surface the granular state: the status output is
/// for human eyeballs + the JSON consumer only cares about active/not-active.
async fn check_daemon_active() -> Option<bool> {
    let (out, _) = cmd::run_cmd_any(&["systemctl", "is-active", "claude-watch.service"], 5).await;
    let trimmed = out.trim();
    if trimmed.is_empty() {
        None
    } else {
        Some(trimmed == "active")
    }
}

async fn run_status(json: bool, tokens_only: bool, bashes_only: bool) {
    let config = load_config();
    let max_tokens = config.claude.max_context_tokens;
    let cs = status::get_claude_status().await;

    // If no pane found, try version info only
    let cs = match cs {
        Some(cs) => cs,
        None => {
            let version_info = tokio::task::spawn_blocking(status::get_version_info)
                .await
                .unwrap_or_default();

            if version_info.running.is_none() && version_info.installed.is_none() {
                eprintln!("Could not find claude tmux pane or process.");
                std::process::exit(1);
            }

            // Minimal status with version info only
            status::ClaudeStatus {
                pane: String::new(),
                tokens: 0,
                bashes: 0,
                active_ui: false,
                compact_remaining: None,
                version: version_info.running,
                latest: version_info.installed,
            }
        }
    };

    // Short-mode shortcuts: skip the agent/watcher fan-out (cheap-path).
    if tokens_only && !json {
        // A Rewind picker hides the status bar, so the count parses as 0. The
        // deferred-clear child reads 0 as "Claude cleared on its own" and
        // exits -- the 2026-10-19 wedge. Report unknown instead.
        let picker_up =
            cs.tokens == 0 && !cs.pane.is_empty() && tmux::rewind_picker_on_pane(&cs.pane).await;
        if picker_up {
            println!("?");
        } else if cs.tokens > 0 || !cs.pane.is_empty() {
            println!("{}", cs.tokens);
        } else {
            println!("?");
        }
        return;
    }

    if bashes_only && !json {
        if cs.bashes > 0 || !cs.pane.is_empty() {
            println!("{}", cs.bashes);
        } else {
            println!("?");
        }
        return;
    }

    // Fan out the three I/O calls in parallel — all are independent and
    // each is bounded by its own pgrep/tmux/systemctl call. Total wall
    // clock stays close to the slowest single call instead of summing.
    let watcher_cfg = watcher::config_path();
    let watcher_cfg_extra = watcher::config_path_extra();
    let (agents, watchers, daemon_active) = tokio::join!(
        tokio::task::spawn_blocking(active_agents::collect),
        watcher::watcher_status(&watcher_cfg, watcher_cfg_extra.as_deref()),
        check_daemon_active(),
    );
    let agents = agents.unwrap_or(active_agents::ActiveAgents {
        subagents: Vec::new(),
        workloads: Vec::new(),
        agents: Vec::new(),
    });

    // Same reduction the `claude_code_live_watchers` gauge uses
    // (`collect_live_counts` in metrics.rs) — monitor-aware, one predicate.
    let (healthy_watchers, enabled_watchers) = watcher::count_live_and_enabled(&watchers);
    // Same reduction as the `claude_code_live_monitors` gauge.
    let live_monitors = watcher::count_live_monitors(&watchers);

    let report = StatusReport {
        pane: cs.pane.clone(),
        tokens: cs.tokens,
        max_tokens,
        bashes: cs.bashes,
        compact_remaining: cs.compact_remaining,
        cc_version_running: cs.version.clone(),
        cc_version_installed: cs.latest.clone(),
        active_agents: agents.subagents.len(),
        running_workloads: agents.workloads.len(),
        healthy_watchers,
        enabled_watchers,
        live_monitors,
        claude_watch_version: env!("CARGO_PKG_VERSION"),
        daemon_active,
    };

    if json {
        let value = status_json_value(&report);
        println!("{}", serde_json::to_string_pretty(&value).unwrap());
        return;
    }

    print!("{}", format_status_human(&report));
}

/// Format a number with comma separators.
fn format_number(n: u64) -> String {
    let s = n.to_string();
    let mut result = String::new();
    for (i, c) in s.chars().rev().enumerate() {
        if i > 0 && i % 3 == 0 {
            result.push(',');
        }
        result.push(c);
    }
    result.chars().rev().collect()
}

/// Trigger file path for signaling the daemon to run an update.
const UPDATE_TRIGGER_FILE: &str = "/tmp/claude-watch-update-trigger";

async fn run_update(force: bool) {
    // Write a trigger file for the daemon to pick up.
    // The daemon runs the actual update sequence (it survives Claude Code's exit).
    let content = if force { "force" } else { "" };
    match std::fs::write(UPDATE_TRIGGER_FILE, content) {
        Ok(_) => {
            println!(
                "Update trigger written. The daemon will pick it up within ~10s and perform the restart.{}",
                if force { " (forced)" } else { "" }
            );
        }
        Err(e) => {
            eprintln!("Failed to write trigger file: {}", e);
            std::process::exit(1);
        }
    }
}

async fn run_daemon() {
    // Set up tracing (stderr for human-readable, jsonl file handled separately)
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| tracing_subscriber::EnvFilter::new("info")),
        )
        .with_target(false)
        .init();

    info!("claude-watch starting");

    let config = load_config();
    let mut state = load_state(&config.general.state_file);
    // Reconcile the persisted per-watcher health map against the CURRENT
    // watcher config before anything reads it. `watcher_health` is only ever
    // grown by the monitor loop (which skips absent/disabled watchers), so a
    // retired or switched-off watcher would otherwise keep an `enabled: true`
    // entry with an ever-climbing `consecutive_missing` forever — permanently
    // inflating `claude_watchers_missing` and the watcher hang signal. Done
    // here (not only in the monitor) so the map is honest even when the watcher
    // monitor is disabled; the monitor repeats the pass each cycle so a config
    // edit is picked up without a restart.
    {
        let mut entries = status::parse_watchers_config(&config.watcher_monitor.watchers_config);
        if let Some(ref extra) = config.watcher_monitor.watchers_config_extra {
            entries.extend(status::parse_watchers_config(extra));
        }
        let outcome = state::reconcile_watcher_health(&mut state, &entries);
        if outcome.changed() {
            info!(
                removed = ?outcome.removed,
                disabled = ?outcome.disabled,
                re_enabled = ?outcome.re_enabled,
                "reconciled watcher_health against watcher config on load"
            );
        }
    }
    // Anchor for the "time since last clear" metric fallback: record when THIS
    // daemon process started, so the (separate, short-lived) `claude-watch
    // metrics` scraper can render a real duration even before any /clear is
    // observed (e.g. right after a deploy/recreate). Overwritten each start.
    state.daemon_start_epoch = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .ok()
        .map(|d| d.as_secs_f64());

    // Wire the post-escape settle delay into the tmux module's process-global
    // atomic. Default is 0 (no extra wait — fast path); see TmuxConfig for
    // when to tune it up.
    tmux::set_post_escape_settle_ms(config.tmux.post_escape_settle_ms);

    // Wire the FleetView focus-to-main key sequence into the tmux module's
    // process-global. Default is EMPTY (no-op); set [tmux].focus_main_keys to
    // the key(s) that return the FleetView selection to `main` so injects never
    // land on a selected background agent (Andrew #270/#288/#291).
    tmux::set_focus_main_keys(config.tmux.focus_main_keys.clone());

    // Ensure log directory exists
    for path in [&config.general.log_file, &config.general.legacy_log_file] {
        if let Some(parent) = Path::new(path).parent() {
            let _ = std::fs::create_dir_all(parent);
        }
    }

    write_jsonl_log(
        &config.general.log_file,
        "daemon_start",
        serde_json::json!({
            "version": env!("CARGO_PKG_VERSION"),
            "check_interval": config.general.check_interval,
        }),
    );
    write_legacy_log(
        &config.general.legacy_log_file,
        &format!(
            "daemon started (v{}, interval={}s)",
            env!("CARGO_PKG_VERSION"),
            config.general.check_interval
        ),
    );

    // Signal handling
    let shutdown = Arc::new(AtomicBool::new(false));
    let reload = Arc::new(AtomicBool::new(false));

    // SIGTERM / SIGINT -> graceful shutdown
    let shutdown_flag = shutdown.clone();
    tokio::spawn(async move {
        let mut sigterm = signal(SignalKind::terminate()).expect("failed to register SIGTERM");
        let mut sigint = signal(SignalKind::interrupt()).expect("failed to register SIGINT");
        tokio::select! {
            _ = sigterm.recv() => {
                info!("received SIGTERM, shutting down");
            }
            _ = sigint.recv() => {
                info!("received SIGINT, shutting down");
            }
        }
        shutdown_flag.store(true, Ordering::Relaxed);
    });

    // SIGHUP -> reload config
    let reload_flag = reload.clone();
    tokio::spawn(async move {
        let mut sighup = signal(SignalKind::hangup()).expect("failed to register SIGHUP");
        loop {
            sighup.recv().await;
            info!("received SIGHUP, will reload config on next cycle");
            reload_flag.store(true, Ordering::Relaxed);
        }
    });

    // Spawn task-watch loop if enabled
    if config.task_watch.enabled {
        let tw_config = config.task_watch.clone();
        let tw_shutdown = shutdown.clone();
        tokio::spawn(async move {
            task_watch::run_task_watch_loop(tw_config, tw_shutdown).await;
        });
        info!("task-watch loop spawned");
    }

    // Main loop
    //
    // The loop sleeps for the foreground_monitor.check_interval (or general.check_interval
    // if foreground monitoring is disabled). Full check cycles run at general.check_interval,
    // while lightweight foreground checks run on every iteration.
    let mut current_config = config;
    let general_interval = Duration::from_secs(current_config.general.check_interval);
    let fg_interval = if current_config.foreground_monitor.enabled {
        Duration::from_secs(current_config.foreground_monitor.check_interval)
    } else {
        general_interval
    };
    let loop_interval = fg_interval.min(general_interval);
    info!(
        loop_interval_ms = loop_interval.as_millis() as u64,
        general_interval_ms = general_interval.as_millis() as u64,
        fg_interval_ms = fg_interval.as_millis() as u64,
        "main loop intervals"
    );
    let mut last_full_check = std::time::Instant::now() - general_interval; // run immediately

    // Cadence emitter: the daemon sources the `keepalive` and
    // `memory-reminder` cadence signals, replacing the out-of-tree
    // self-rescheduling reminder background task. Both ride the event queue.
    // NOTE: the daemon deliberately does NOT stamp the liveness timestamp
    // itself — that remains the main loop's job (via `event-ack ack-batch`) so
    // a wedged loop still goes stale and trips wedge detection. See
    // `crate::cadence`.
    let mut cadence_tracker = cadence::CadenceTracker::with_intervals(
        Duration::from_secs(current_config.cadence.keepalive_interval_secs),
        Duration::from_secs(current_config.cadence.memory_reminder_interval_secs),
    );

    // Auto-reload on config-file edits — no SIGHUP required. Sample the newest
    // mtime across all config layers (baked base + bind-mounted runtime
    // override) each loop pass; when it advances, an operator edited a config
    // file on the host, so trip the SAME reload flag SIGHUP uses. This is what
    // makes cadence (and any other) tunables editable LIVE: change the
    // bind-mounted ~/.config/claude-container/claude-watch.override.toml on the
    // host and the daemon picks it up within one loop interval, no image
    // rebuild. Seeded to the current newest mtime so startup does not reload.
    let mut last_config_mtime = config::config_layers_mtime();

    loop {
        if shutdown.load(Ordering::Relaxed) {
            break;
        }

        // Auto-reload when an operator edits a config file (no SIGHUP needed).
        // Reuses the SIGHUP reload path below; a strictly-newer mtime (or a
        // newly-created runtime-override file) trips it exactly once per edit.
        let current_config_mtime = config::config_layers_mtime();
        if current_config_mtime > last_config_mtime {
            last_config_mtime = current_config_mtime;
            info!("config file change detected on disk, will reload config");
            reload.store(true, Ordering::Relaxed);
        }

        // Reload config if SIGHUP received
        if reload.load(Ordering::Relaxed) {
            reload.store(false, Ordering::Relaxed);
            info!("reloading config");
            current_config = load_config();
            // Refresh the post-escape settle delay in case the operator
            // tuned it via config.toml + SIGHUP.
            tmux::set_post_escape_settle_ms(current_config.tmux.post_escape_settle_ms);
            // Refresh the FleetView focus-to-main keys in case the operator
            // tuned them via config.toml + SIGHUP (e.g. after confirming the
            // correct key against a live FleetView).
            tmux::set_focus_main_keys(current_config.tmux.focus_main_keys.clone());
            // Adopt any retuned cadence intervals WITHOUT resetting the
            // timers. This MUST NOT rebuild the tracker: a fresh tracker has
            // no last-fired instants, and a never-fired timer is armed to
            // fire on the next loop pass, so every config save would emit a
            // full set of cadence events. That is what produced seven
            // `memory-reminder` events in 52 seconds on 2026-08-22 (an agent
            // saved the config file ~7 times) against a 30-minute interval.
            // Preserving last-fired also makes a SHORTENED interval take
            // effect against the real last emission rather than against the
            // reload. Only a genuine process start fires on construction.
            cadence_tracker.apply_intervals(
                Duration::from_secs(current_config.cadence.keepalive_interval_secs),
                Duration::from_secs(current_config.cadence.memory_reminder_interval_secs),
            );
            write_jsonl_log(
                &current_config.general.log_file,
                "config_reload",
                serde_json::json!({}),
            );
        }

        // Daemon-side Pushover for obligations overrides (Andrew #8375).
        //
        // An audited override created IN-CONTAINER cannot notify Andrew itself:
        // the override CLI's `pingme` is host-only and absent in the container,
        // so its in-process notify is a silent no-op there. The override DOES
        // emit an `obligations-bypass` claude-event into the bind-mounted queue
        // this host daemon can read, so the daemon fires the Pushover here --
        // "the backend/daemon should always do it". Runs every loop pass (a
        // cheap dir scan) so it beats `claude-event-watch`'s
        // debounce-then-delete on the same queue; the per-override-id ledger
        // keeps it one-shot.
        {
            let queue = event_bus::queue_dir();
            let ledger = std::path::PathBuf::from(current_config.ack.resolve_state_dir())
                .join("obligations-bypass-pushover.json");
            for ov in event_bus::drain_obligations_bypass(&queue, &ledger) {
                let dur = match ov.duration_secs {
                    Some(d) if d >= 3600 => format!("{:.1}h", d as f64 / 3600.0),
                    Some(d) if d >= 60 => format!("{:.1}m", d as f64 / 60.0),
                    Some(d) => format!("{}s", d),
                    None => "?".to_string(),
                };
                let by = if ov.created_by.is_empty() {
                    String::new()
                } else {
                    format!(" [by {}]", ov.created_by)
                };
                let msg = format!(
                    "claude-watch: obligations override created ({}, {}): {}{}",
                    ov.override_id, dur, ov.reason, by
                );
                // Never silent-low: a bypass is something Andrew wants to see.
                let prio = match ov.priority.as_str() {
                    "" | "low" => "high",
                    p => p,
                };
                alert::send_pingme_with_priority(&msg, prio).await;
                info!(
                    override_id = %ov.override_id,
                    priority = prio,
                    "obligations override -- daemon pushover fired"
                );
            }
        }

        let now = std::time::Instant::now();

        // Cadence signals (keepalive / memory-reminder).
        //
        // keepalive: a POKE FOR QUIET PERIODS, not a schedule. The tracker
        // ticks every `[cadence] keepalive_interval_secs`, but the event is
        // emitted ONLY when the last ack is at least that old. ANY ack (the
        // main loop acks every pending key with `event-ack ack` as it
        // handles a batch) proves the loop is alive, so a loop that is busy handling
        // real events never sees a keepalive at all — which is the entire
        // point of the 2026-08-22 redesign: ONE liveness signal, poked only
        // when it has gone quiet. The daemon still never stamps the ack
        // timestamp itself; that would defeat wedge detection.
        //
        // memory-reminder: non-urgent context hygiene, delivered as an AMBIENT
        // claude-event (surfaced on the next UserPromptSubmit).
        if current_config.cadence.enabled {
            // Idle backoff for the memory-reminder cadence. keepalive is left
            // alone (its 210s cadence is tuned to stay warm under the prompt-
            // cache TTL — see PR #794 / crate::cadence). The memory-reminder,
            // by contrast, is non-liveness context hygiene whose cost lever is
            // wake COUNT; when the operator is away we stretch it to the
            // configured idle interval so overnight-idle reminder cascades
            // (git status across every repo, log updates) stop firing on a
            // 30-min beat with nothing changed and nobody waiting. It snaps
            // back to the base interval the instant presence returns — and
            // `apply_intervals` preserves the last-fired instant, so switching
            // regimes never replays a startup burst. A no-op when the idle
            // interval is 0 (the field default) or the operator is present.
            let effective_memory_secs = cadence::effective_memory_interval_secs(
                current_config.cadence.memory_reminder_interval_secs,
                current_config.cadence.memory_reminder_idle_interval_secs,
                metrics::operator_is_away(),
            );
            cadence_tracker.apply_intervals(
                Duration::from_secs(current_config.cadence.keepalive_interval_secs),
                Duration::from_secs(effective_memory_secs),
            );
            let due = cadence_tracker.due(now);
            if !due.is_empty() {
                tracing::debug!(
                    keepalive = due.keepalive,
                    memory_reminder = due.memory_reminder,
                    "cadence signal(s) due"
                );
            }
            if due.keepalive {
                let quiet_secs = current_config.cadence.keepalive_interval_secs;
                let last_ack_age =
                    policy::last_ack_timestamp_age(&current_config.ack.resolve_state_dir());

                // Emit only when the bus has been quiet for the whole window.
                // `None` (no ack state at all: fresh boot, or a deployment
                // without event-must-act) emits — that host has no other way
                // to establish liveness, and the first ack starts the clock.
                let should_emit = match last_ack_age {
                    Some(age) if age >= quiet_secs => {
                        tracing::debug!(
                            last_ack_age_secs = age,
                            quiet_secs,
                            "acks quiet: emitting keepalive"
                        );
                        true
                    }
                    Some(age) => {
                        tracing::debug!(
                            last_ack_age_secs = age,
                            quiet_secs,
                            "acks flowing: suppressing keepalive"
                        );
                        false
                    }
                    None => {
                        tracing::debug!("no last-ack stamp yet: emitting keepalive");
                        true
                    }
                };

                if should_emit {
                    event_bus::emit_cadence(&event_bus::CadenceEvent {
                        tag: cadence::KEEPALIVE_TAG,
                        source: cadence::CADENCE_SOURCE,
                        message: "keepalive: no event acked recently — \
                                  ack every pending key with `event-ack ack \"<key>\" --action \"<what you did>\"` to prove liveness",
                        priority: "low",
                        data: event_bus::keepalive_data(quiet_secs, last_ack_age),
                    });
                    // Advance the keepalive timer ONLY on a real emit. `due`
                    // deliberately does not, so a due-but-suppressed tick
                    // (acks still flowing) leaves the clock alone and the next
                    // idle window emits promptly rather than a full interval
                    // later — which is what doubled the effective cadence and
                    // let idle keepalive turns miss the prompt cache.
                    cadence_tracker.record_keepalive_emitted(now);

                    // Idle auto-compaction (opt-in; `enabled` defaults false).
                    //
                    // An EMITTED keepalive already proves the bus has been
                    // quiet for the whole window (no acks == no real work
                    // handled). That is one necessary idle signal; the full
                    // trigger also requires the operator AWAY, the queue
                    // EMPTY, and N consecutive such idle keepalives. When all
                    // hold, reset the (large, ever-growing) context so idle
                    // wakes stop paying cache_read freight. The decision is a
                    // pure function (`idle_autocompact::decide`); the daemon
                    // gathers the inputs (presence, queue probe, cooldown)
                    // here. Cheap when disabled: `decide` short-circuits on
                    // `enabled=false` BEFORE any queue I/O, so a default
                    // config does zero extra work.
                    let ia_cfg = &current_config.idle_autocompact;
                    if ia_cfg.enabled {
                        // Queue probe only when the feature is on (avoids the
                        // session-task shell-out on every idle keepalive for
                        // the default-disabled majority). `None` (unreadable
                        // queue) is treated as NOT empty — fail-safe: never
                        // clear on an unknown queue state.
                        let queue_empty = idle_autocompact::queue_is_empty(10).unwrap_or(false);
                        let in_cooldown = state
                            .last_idle_autocompact
                            .as_deref()
                            .and_then(policy::elapsed_since)
                            .is_some_and(|e| e < ia_cfg.cooldown_secs as f64);
                        let decision = idle_autocompact::decide(idle_autocompact::IdleInputs {
                            enabled: true,
                            operator_away: metrics::operator_is_away(),
                            queue_empty,
                            prior_streak: state.idle_autocompact_streak,
                            after_keepalives: ia_cfg.after_keepalives,
                            in_cooldown,
                        });
                        match decision {
                            idle_autocompact::IdleAutocompactDecision::Fire => {
                                // Save state, then clear. If the save fails the
                                // helper does NOT clear (a clear wipes anything
                                // not in the resume prompt). On a successful
                                // fire, reset the streak so the next clear
                                // needs a fresh full accumulation (anti-loop),
                                // and stamp the cooldown anchor.
                                if policy::fire_idle_autocompact(&current_config, &mut state) {
                                    state.idle_autocompact_streak = 0;
                                }
                            }
                            idle_autocompact::IdleAutocompactDecision::Accumulate {
                                new_streak,
                            } => {
                                state.idle_autocompact_streak = new_streak;
                            }
                            idle_autocompact::IdleAutocompactDecision::NotIdle => {
                                state.idle_autocompact_streak = 0;
                            }
                            idle_autocompact::IdleAutocompactDecision::Disabled => {}
                        }
                    } else if state.idle_autocompact_streak != 0 {
                        // Feature toggled off since the last emit — drop any
                        // carried streak so a later re-enable starts clean.
                        state.idle_autocompact_streak = 0;
                    }
                }
            }
            if due.memory_reminder {
                // Memory-reminder is non-urgent context hygiene, so it is
                // delivered as an AMBIENT claude-event on the queue (surfaced
                // on the next UserPromptSubmit) rather than as a
                // mid-generation tmux-inject interruption. Mirrors the
                // keepalive delivery path above; the checklist body
                // rides in the event `message`, and event-classify routes
                // claude-watch/memory-reminder to the ambient tier.
                event_bus::emit_cadence(&event_bus::CadenceEvent {
                    tag: cadence::MEMORY_REMINDER_TAG,
                    source: cadence::CADENCE_SOURCE,
                    message: cadence::MEMORY_REMINDER_CHECKLIST,
                    priority: "low",
                    data: serde_json::json!({
                        "interval_secs":
                            current_config.cadence.memory_reminder_interval_secs,
                    }),
                });
            }
        }

        // Answer a `/model` confirmation that an `inject` queued behind a busy
        // turn (see `inject_intent`). No-op unless an unexpired intent file
        // exists.
        service_inject_intents(&current_config).await;
        // Close an abandoned `/mcp` panel (see `inject_recover`).
        service_stuck_menu(&current_config, &state.last_known_pane).await;

        // Full check cycle at general.check_interval
        if now.duration_since(last_full_check) >= general_interval {
            policy::check_cycle(&current_config, &mut state).await;
            last_full_check = now;
        } else if current_config.foreground_monitor.enabled {
            // Lightweight foreground-only check between full cycles
            let pane = state.last_known_pane.clone();
            let tokens = state.last_known_tokens;
            let bashes = state.last_known_bashes;
            tracing::debug!("foreground-only check (between full cycles)");
            policy::check_foreground(&current_config, &mut state, &pane, tokens, bashes).await;
        }

        sleep(loop_interval).await;
    }

    // Graceful shutdown
    info!("claude-watch shutting down");
    write_jsonl_log(
        &current_config.general.log_file,
        "daemon_stop",
        serde_json::json!({}),
    );
    write_legacy_log(&current_config.general.legacy_log_file, "daemon stopped");
    save_state(&current_config.general.state_file, &state);
}

async fn run_event(action: EventAction) {
    match action {
        EventAction::Log {
            event_type,
            note,
            tokens,
        } => {
            let events_file = session_event::events_file_path();
            match session_event::log_event(&event_type, note.as_deref(), tokens, &events_file).await
            {
                Ok(entry) => {
                    let token_str = entry
                        .tokens
                        .map(|t| format!("  [{} tokens]", session_event::format_number(t)))
                        .unwrap_or_default();
                    let note_str = entry
                        .note
                        .as_ref()
                        .map(|n| format!(" ({})", n))
                        .unwrap_or_default();
                    println!(
                        "Logged: {} at {}{}{}",
                        entry.event, entry.timestamp, note_str, token_str
                    );
                }
                Err(e) => {
                    eprintln!("Error: {}", e);
                    std::process::exit(1);
                }
            }
        }
        EventAction::Stats { since } => {
            let since_secs = since
                .as_deref()
                .map(session_event::parse_duration_secs)
                .transpose()
                .unwrap_or_else(|e| {
                    eprintln!("Error: {}", e);
                    std::process::exit(1);
                });
            let events_file = session_event::events_file_path();
            let events = session_event::read_events(&events_file, since_secs);
            print!("{}", session_event::format_stats(&events));
        }
        EventAction::CompactionStats { since, check } => {
            if check {
                let due = session_event::check_compaction_stats_due();
                match due {
                    session_event::CompactionStatsDue::Due(hours) => {
                        println!("DUE ({}h since last post)", hours);
                        std::process::exit(0);
                    }
                    session_event::CompactionStatsDue::NotDue(hours) => {
                        println!(
                            "Not due ({}h since last post, next in ~{}h)",
                            hours,
                            24 - hours
                        );
                        std::process::exit(1);
                    }
                    session_event::CompactionStatsDue::NeverPosted => {
                        println!("DUE (never posted)");
                        std::process::exit(0);
                    }
                    session_event::CompactionStatsDue::Error(e) => {
                        eprintln!("Error: {}", e);
                        std::process::exit(2);
                    }
                }
            }
            let since_secs = since
                .as_deref()
                .map(session_event::parse_duration_secs)
                .transpose()
                .unwrap_or_else(|e| {
                    eprintln!("Error: {}", e);
                    std::process::exit(1);
                });
            let events_file = session_event::events_file_path();
            let events = session_event::read_events(&events_file, since_secs);
            print!("{}", session_event::format_compaction_stats(&events));
        }
        EventAction::History { since: _, count } => {
            let tasks_file = session_event::completed_tasks_path();
            let tasks = session_event::read_completed_tasks(&tasks_file, count);
            print!("{}", session_event::format_history(&tasks));
        }
    }
}

async fn run_task(action: TaskAction) -> i32 {
    let config = load_config();
    let session = &config.task_watch.session;
    match action {
        TaskAction::Init {
            all,
            detach,
            recreate,
            force,
            grace,
        } => task_watch::cmd_task_init(session, all, detach, recreate, force, grace).await,
        TaskAction::List { json } => {
            task_watch::cmd_task_list(session, json).await;
            0
        }
        TaskAction::Add { id, label } => {
            task_watch::cmd_task_add(session, &id, label.as_deref()).await
        }
        TaskAction::Remove { id, dry_run } => {
            task_watch::cmd_task_remove(session, &id, dry_run).await
        }
        TaskAction::Gc => task_watch::cmd_task_gc(session).await,
        TaskAction::Monitor { cc } => task_watch::cmd_task_monitor(session, true, cc).await,
        TaskAction::Attach { cc } => task_watch::cmd_task_monitor(session, false, cc).await,
        TaskAction::TimestampLines => task_filters::cmd_timestamp_lines(),
        TaskAction::FormatJsonl => task_filters::cmd_format_jsonl(),
        TaskAction::Daemon { .. } => {
            // Compat shim for old callers (e.g. the init pane 0 command).
            // The real daemon loop runs inside claude-watch as a tokio task
            // when `[task_watch] enabled = true` in the config.
            println!("task-watch daemon handled by claude-watch");
            // Sleep indefinitely so this behaves like the Python daemon
            // would from a process-lifetime perspective.
            loop {
                tokio::time::sleep(std::time::Duration::from_secs(3600)).await;
            }
        }
    }
}

async fn run_watcher(action: WatcherAction) {
    let cfg = watcher::config_path();
    let extra = watcher::config_path_extra();
    let extra_ref = extra.as_deref();
    let exit_code = match action {
        WatcherAction::Run { name } => watcher::cmd_run(&cfg, extra_ref, &name).await,
        WatcherAction::List { json } => {
            watcher::cmd_list(&cfg, extra_ref, json);
            0
        }
        WatcherAction::Status {
            json,
            unhealthy_only,
            all,
        } => {
            watcher::cmd_status(&cfg, extra_ref, json, unhealthy_only, all).await;
            0
        }
        WatcherAction::Stop { name } => watcher::cmd_stop(&cfg, extra_ref, &name).await,
        WatcherAction::Enable { name } => watcher::cmd_toggle(&cfg, extra_ref, &name, true).await,
        WatcherAction::Disable { name } => watcher::cmd_toggle(&cfg, extra_ref, &name, false).await,
        WatcherAction::Restart => {
            watcher::cmd_restart(&cfg, extra_ref).await;
            0
        }
    };
    if exit_code != 0 {
        std::process::exit(exit_code);
    }
}

fn run_workload(action: WorkloadAction) -> i32 {
    match action {
        WorkloadAction::Run {
            label,
            queue_id,
            no_queue,
            mut cmd,
        } => {
            // Strip leading '--' from command remainder (shell passes it through)
            if cmd.first().map(|s| s.as_str()) == Some("--") {
                cmd.remove(0);
            }
            if no_queue {
                eprintln!(
                    "--no-queue has been removed: every workload must be bound to a \
                     queue item.\n\
                     Drop the flag to auto-create one, or pass --queue-id q-XXXX to \
                     bind an existing item."
                );
                return workload::QUEUE_BINDING_REQUIRED_EXIT;
            }
            workload::cmd_run(&label, &cmd, queue_id.as_deref())
        }
        WorkloadAction::List { all } => workload::cmd_list(all),
        WorkloadAction::Prune {
            older_than,
            dry_run,
        } => workload::cmd_prune(&older_than, dry_run),
        WorkloadAction::Wait {
            label,
            lines,
            force_i_acknowledge_events_are_better,
        } => workload::cmd_wait(&label, lines, force_i_acknowledge_events_are_better),
        WorkloadAction::Babysit {
            label,
            qid,
            heartbeat,
            max_block,
            poll,
        } => workload::cmd_babysit(&label, &qid, heartbeat, max_block, poll),
        WorkloadAction::Log {
            label,
            follow,
            lines,
        } => workload::cmd_log(&label, lines, follow),
        WorkloadAction::Kill { label, grace } => workload::cmd_kill(&label, grace),
        WorkloadAction::Stamp => workload::cmd_stamp(),
        WorkloadAction::Sleep {
            for_,
            until,
            reason,
            cmd,
        } => workload::cmd_sleep(for_.as_deref(), until.as_deref(), &reason, &cmd),
        WorkloadAction::EmitDone {
            label,
            exit_code,
            log_path,
            killed,
            queue_id,
        } => workload::cmd_emit_done(&label, exit_code, &log_path, killed, queue_id.as_deref()),
    }
}

fn run_agent(action: AgentAction) {
    let exit_code = match action {
        AgentAction::List { all } => agent::cmd_list(all),
        AgentAction::Kill { target, dry_run } => agent::cmd_kill(&target, dry_run),
        AgentAction::KillAll { dry_run } => agent::cmd_kill_all(dry_run),
    };
    if exit_code != 0 {
        std::process::exit(exit_code);
    }
}

/// Multicall dispatch: detect argv[0] symlink name and rewrite args to the
/// appropriate subcommand. This is like busybox — `agent-ctl list` becomes
/// `claude-watch agent list`, `session-event boot` becomes
/// `claude-watch event log boot`, etc.
fn multicall_rewrite_args() -> Vec<String> {
    let args: Vec<String> = std::env::args().collect();
    let binary_name = args
        .first()
        .and_then(|a| Path::new(a).file_name())
        .and_then(|n| n.to_str())
        .unwrap_or("claude-watch");

    match binary_name {
        "agent-ctl" => {
            // agent-ctl <args...> → claude-watch agent <args...>
            let mut new_args = vec!["claude-watch".to_string(), "agent".to_string()];
            new_args.extend_from_slice(&args[1..]);
            new_args
        }
        "task-watch-ctl" | "task-watch" => {
            // task-watch <args...> → claude-watch task <args...>
            let mut new_args = vec!["claude-watch".to_string(), "task".to_string()];
            new_args.extend_from_slice(&args[1..]);
            new_args
        }
        "watcher-ctl" => {
            // watcher-ctl <args...> → claude-watch watcher <args...>
            let mut new_args = vec!["claude-watch".to_string(), "watcher".to_string()];
            new_args.extend_from_slice(&args[1..]);
            new_args
        }
        "watcher-status" => {
            // watcher-status → claude-watch watcher status
            let mut new_args = vec![
                "claude-watch".to_string(),
                "watcher".to_string(),
                "status".to_string(),
            ];
            new_args.extend_from_slice(&args[1..]);
            new_args
        }
        "workload" => {
            // workload <args...> → claude-watch workload <args...>
            let mut new_args = vec!["claude-watch".to_string(), "workload".to_string()];
            new_args.extend_from_slice(&args[1..]);
            new_args
        }
        "claude-watch-metrics" => {
            // claude-watch-metrics → claude-watch metrics
            let mut new_args = vec!["claude-watch".to_string(), "metrics".to_string()];
            new_args.extend_from_slice(&args[1..]);
            new_args
        }
        "watcher-restart" => {
            // watcher-restart → claude-watch watcher restart
            let mut new_args = vec![
                "claude-watch".to_string(),
                "watcher".to_string(),
                "restart".to_string(),
            ];
            new_args.extend_from_slice(&args[1..]);
            new_args
        }
        "session-event" => {
            // Backward compat: if first arg is a known event type, insert "log"
            // session-event boot --note X → claude-watch event log boot --note X
            // session-event stats → claude-watch event stats
            let mut new_args = vec!["claude-watch".to_string(), "event".to_string()];
            let first_arg = args.get(1).map(|s| s.as_str());
            match first_arg {
                Some("boot" | "compaction" | "restart" | "exit" | "checklist" | "compact-prep") => {
                    new_args.push("log".to_string());
                    new_args.extend_from_slice(&args[1..]);
                }
                _ => {
                    new_args.extend_from_slice(&args[1..]);
                }
            }
            new_args
        }
        _ => args,
    }
}

/// Resolve the target pane for `claude-watch inject`, in precedence order:
/// explicit `--pane` flag > $CW_WATCHER_HEALTH_PANE > $CLAUDE_WATCH_PANE >
/// `[tmux] dashboard_pane` config (when non-empty) > auto-detection via the
/// claude-pane scan > the `claude-container:0.0` fallback the shell callers
/// historically defaulted to.
async fn resolve_inject_pane(flag: Option<&str>) -> String {
    if let Some(p) = flag {
        if !p.is_empty() {
            return p.to_string();
        }
    }
    for var in ["CW_WATCHER_HEALTH_PANE", "CLAUDE_WATCH_PANE"] {
        if let Ok(v) = std::env::var(var) {
            if !v.is_empty() {
                return v;
            }
        }
    }
    if let Ok(cfg) = config::try_load_config() {
        if !cfg.tmux.dashboard_pane.is_empty() {
            // Resolve the configured (positional) pane to its IMMUTABLE
            // `#{pane_id}` via `find_dashboard_pane`, so an inject targets the
            // SAME physical main-loop pane even after tmux renumbers pane
            // indices (e.g. an agent-view pane opened in the same window). A
            // bare positional spec is an index that can drift onto an agent
            // pane; the pane_id never does. Fall back to the literal config
            // string only if resolution fails (session/pane gone).
            if let Some(p) = tmux::find_dashboard_pane(&cfg.tmux).await {
                return p;
            }
            return cfg.tmux.dashboard_pane.clone();
        }
    }
    if let Some(p) = status::find_claude_pane().await {
        return p;
    }
    "claude-container:0.0".to_string()
}

/// Daemon-side half of the deferred-menu fix: answer the `/model` confirmation
/// an `inject` expected, if one is live and the dialog is on its pane. Cheap
/// when idle (one directory read). Skipped while another injector holds the
/// inject lock, so it never types over an inject's own menu handling.
async fn service_inject_intents(config: &config::Config) {
    let Some(dir) = inject_intent::intent_dir_for(&config.general.state_file) else {
        return;
    };
    if !dir.is_dir() {
        return;
    }
    let Some(_guard) = inject_lock::InjectLock::try_acquire("daemon-intent") else {
        return;
    };
    let results = inject_intent::sweep(
        &dir,
        inject_intent::now_epoch(),
        |pane| async move { tmux::capture_pane(&pane).await },
        |pane, keys| async move {
            tmux::send_model_switch_answer(&pane, keys).await;
            sleep(Duration::from_secs(1)).await;
        },
    )
    .await;
    for (intent, action) in results {
        match action {
            inject_intent::SweepAction::Waiting => {}
            inject_intent::SweepAction::Unreadable => tracing::warn!(
                pane = %intent.pane,
                "deferred /model confirmation is up but its selection is unreadable; \
                 NOT guessing a keystroke"
            ),
            other => {
                info!(pane = %intent.pane, action = ?other, "deferred /model confirmation handled");
                write_jsonl_log(
                    &config.general.log_file,
                    "inject_intent_menu",
                    serde_json::json!({
                        "pane": intent.pane,
                        "kind": intent.kind,
                        "attempts": intent.attempts,
                        "action": format!("{other:?}"),
                    }),
                );
            }
        }
    }
}

/// A non-cancelling submit that recovers a blocked pane and retries ONCE.
async fn inject_with_recovery(pane: &str, text: &str, slash_command: bool) -> tmux::InjectOutcome {
    let state_file = config::try_load_config().ok().map(|c| c.general.state_file);
    let dir = inject_recover::state_dir(state_file.as_deref());
    inject_recover::record_payload(&dir, pane, text);

    let mut retried = false;
    // Never type into the panel: the payload's characters would press items.
    if inject_recover::menu_blocks(pane).await {
        if inject_recover::recover(pane, &dir).await != inject_recover::Recovery::Recovered {
            return tmux::InjectOutcome::PromptDirty;
        }
        retried = true;
    }
    let outcome = tmux::inject_and_verify(pane, text, true, slash_command, false).await;
    if retried
        || outcome != tmux::InjectOutcome::PromptDirty
        || inject_recover::recover(pane, &dir).await != inject_recover::Recovery::Recovered
    {
        return outcome;
    }
    tmux::inject_and_verify(pane, text, true, slash_command, false).await
}

/// Daemon-side recovery: close a `/mcp` panel that has sat unchanged past the
/// idle threshold, even when nobody is trying to inject.
async fn service_stuck_menu(config: &config::Config, pane: &str) {
    if pane.is_empty() || !inject_recover::menu_blocks(pane).await {
        return;
    }
    let Some(_guard) = inject_lock::InjectLock::try_acquire("daemon-recover") else {
        return;
    };
    let dir = inject_recover::state_dir(Some(&config.general.state_file));
    inject_recover::recover(pane, &dir).await;
}

/// Handler for `claude-watch inject`. Returns a process exit code:
///   0 = typed (no-submit) OR submission verified
///   3 = submit keystrokes sent but the payload was still on the prompt line
///       after the verify window (submission likely did NOT land)
///   4 = REFUSED because the prompt line held more than our payload after
///       typing. The payload was retracted; nothing was submitted.
///   5 = the submit opened a menu and the attempted answer did not land.
async fn run_inject(
    text: &str,
    pane_flag: Option<&str>,
    no_submit: bool,
    slash_command: bool,
    escape: bool,
    menu_policy: &inject_menu::MenuPolicy,
    json: bool,
) -> i32 {
    // Wire the FleetView focus-to-main key sequence into the tmux module's
    // process-global BEFORE injecting. `run_daemon` does this at startup, but a
    // one-shot `claude-watch inject` (cwsr, mcp-reconnect, self-clear, etc.)
    // never initialized `FOCUS_MAIN_KEYS` — so `send_focus_main_keys` inside
    // `inject_and_verify` was a silent no-op for every CLI caller, and an inject
    // could land on a selected FleetView background agent instead of `main`
    // (Andrew #270/#288/#291; latent gap surfaced by the #545 self-clear work).
    // Graceful: if no config resolves, the global stays EMPTY (no-op) as before.
    if let Ok(cfg) = config::try_load_config() {
        tmux::set_focus_main_keys(cfg.tmux.focus_main_keys.clone());
    }
    let pane = resolve_inject_pane(pane_flag).await;
    let submit = !no_submit;
    // A payload that starts with `/` IS a slash command. Requiring a separate
    // flag meant a forgotten `--slash-command` silently skipped both the
    // bare-Enter submit and the post-submit menu watch (a `/model` dialog
    // then sat open until a human pressed Enter). The explicit flag still
    // works; it is now redundant for a leading-slash payload.
    let slash_command = inject_menu::effective_slash_command(slash_command, text);

    // Where a deferred-menu intent is recorded for the daemon (see
    // `inject_intent`). Only for an allowlisted auto-answer: an explicit
    // `--answer`, or `--no-auto-answer`, means the caller is driving.
    let intent_dir = if submit
        && menu_policy.answer.is_none()
        && menu_policy.auto_answer
        && inject_menu::is_model_command(text)
    {
        config::try_load_config()
            .ok()
            .and_then(|c| inject_intent::intent_dir_for(&c.general.state_file))
    } else {
        None
    };

    // SERIALIZE against every other injector — the daemon's own in-process
    // alerts and any other `claude-watch inject` process. Without this, two
    // injectors type into the SAME prompt line concurrently and, because the
    // default non-cancelling choreography has no `dd` line-clear, their
    // payloads INTERLEAVE: on 2026-08-19 a `/config theme=light` landed
    // spliced into the middle of the word "6min" in a WATCHER DOWN banner, and
    // both injects still reported success. Held across type+submit+verify, and
    // released when the guard drops. See `inject_lock` for the full autopsy.
    let _inject_guard = inject_lock::InjectLock::acquire("cli").await;

    // Record BEFORE submitting, so the daemon cannot miss a dialog that
    // appears the instant the command runs.
    if let Some(dir) = &intent_dir {
        let intent = inject_intent::Intent::model_switch(&pane, text, inject_intent::now_epoch());
        if let Err(e) = inject_intent::record(dir, &intent) {
            eprintln!("[claude-watch inject] could not record the deferred-menu intent: {e}");
        }
    }

    // The non-cancelling submit path can be wedged by a leftover `/mcp` panel
    // or residue on the input line; recover (see `inject_recover`) and retry
    // once rather than refusing forever. `--escape` wipes the line itself.
    let outcome = if submit && !escape {
        inject_with_recovery(&pane, text, slash_command).await
    } else {
        tmux::inject_and_verify(&pane, text, submit, slash_command, escape).await
    };

    let (mut code, mut status) = match outcome {
        tmux::InjectOutcome::Typed => (0, "typed"),
        tmux::InjectOutcome::Submitted => (0, "submitted"),
        tmux::InjectOutcome::SubmitUnverified => (3, "submit_unverified"),
        tmux::InjectOutcome::PromptDirty => (4, "prompt_dirty"),
    };

    // A submitted slash command can open a menu (`/model` asks "Switch
    // model?") and wait. Deal with it while still holding the inject lock, so
    // no other injector types into the menu meanwhile. Runs after an
    // unverified submit too: Enter WAS pressed, and a menu replacing the input
    // box is one reason the verify could not read the prompt line.
    let menu = if matches!(
        outcome,
        tmux::InjectOutcome::Submitted | tmux::InjectOutcome::SubmitUnverified
    ) {
        inject_menu::settle_menu(&pane, text, menu_policy).await
    } else {
        inject_menu::MenuOutcome::None
    };
    // Settle the intent. "The pane looks idle and shows no menu yet" proves
    // nothing: at a turn boundary the confirmation can still be drawn after
    // this process exits (the input box is always visible, so idle fires
    // early). Clear only on positive evidence the job is finished: the menu
    // was answered here, the pane shows this command's own "Set model to"
    // line (no dialog was needed), or nothing was submitted. Otherwise the
    // intent stays and the daemon sweep clears it (answer, evidence, or TTL).
    if let Some(dir) = &intent_dir {
        let submitted = matches!(
            outcome,
            tmux::InjectOutcome::Submitted | tmux::InjectOutcome::SubmitUnverified
        );
        let frame = tmux::capture_pane(&pane).await;
        if !inject_intent::keep_after_inject(
            submitted,
            matches!(menu, inject_menu::MenuOutcome::None),
            matches!(menu, inject_menu::MenuOutcome::AnswerFailed { .. }),
            frame.as_deref(),
            text,
        ) {
            inject_intent::clear(dir, &pane);
        }
    }
    match &menu {
        inject_menu::MenuOutcome::Answered { .. } if code == 3 => {
            // The menu closing on our answer proves the submit landed.
            code = 0;
            status = "submitted";
        }
        inject_menu::MenuOutcome::AnswerFailed { .. } => {
            code = 5;
            status = "menu_answer_failed";
        }
        _ => {}
    }

    // `submitted` reports what ACTUALLY happened, not what was asked for. It
    // used to echo the `--no-submit` request flag, so a REFUSED inject
    // advertised `"submitted":true` next to `"status":"prompt_dirty"` — which
    // reads as "it submitted anyway", i.e. exactly the bug this change exists
    // to fix, wearing a nicer name. (A reviewer did read it that way.) Values
    // for the three pre-existing statuses are unchanged — `typed` => false,
    // `submitted` and `submit_unverified` => true, since both did press Enter
    // — so only the new refusal, where Enter is never sent, flips to false.
    // `status` remains the authoritative field.
    let submitted = matches!(
        outcome,
        tmux::InjectOutcome::Submitted | tmux::InjectOutcome::SubmitUnverified
    );

    if json {
        println!(
            "{}",
            serde_json::json!({
                "pane": pane,
                "status": status,
                "submitted": submitted,
                "slash_command": slash_command,
                "escape": escape,
                "menu": menu.to_json(),
            })
        );
    } else if code == 0 || code == 5 {
        if code == 0 {
            eprintln!("[claude-watch inject] {} on pane {}", status, pane);
        }
        match &menu {
            inject_menu::MenuOutcome::None => {}
            inject_menu::MenuOutcome::Answered { menu, answer, auto } => eprintln!(
                "[claude-watch inject] menu {} answered with option {}{}",
                menu.summary(),
                answer,
                if *auto {
                    " (allowlisted auto-answer)"
                } else {
                    ""
                }
            ),
            inject_menu::MenuOutcome::Unanswered { menu } => eprintln!(
                "[claude-watch inject] NOTE: the submit opened a menu that was NOT answered \
                 (not allowlisted, no --answer): {}. It is waiting on pane {}; re-run with \
                 --answer N to choose, or answer it by hand.",
                menu.summary(),
                pane
            ),
            inject_menu::MenuOutcome::AnswerFailed {
                menu,
                answer,
                reason,
                ..
            } => eprintln!(
                "[claude-watch inject] MENU NOT ANSWERED on pane {}: option {} of {}: {}. \
                 The menu is still waiting.",
                pane,
                answer,
                menu.summary(),
                reason
            ),
        }
    } else if code == 4 {
        eprintln!(
            "[claude-watch inject] REFUSED on pane {}: the prompt line held more than our \
             payload (residue from a half-typed line, or a peer injector), or a /mcp panel is \
             open. NOTHING was submitted. Recovery runs once the panel or text has sat idle \
             long enough; retry later.",
            pane
        );
    } else {
        eprintln!(
            "[claude-watch inject] WARNING: submit may not have landed (payload still on prompt line) on pane {}",
            pane
        );
    }

    code
}

/// Handler for `claude-watch login-url`. Returns a process exit code:
///   0 = a fresh OAuth URL was found and printed
///   4 = no URL found within the wait window (or only a rejected/stale one)
///
/// Deliberately LOUD on failure: "no URL" can mean the session is already
/// authenticated, the dialog never rendered, or the pane is wedged, and every
/// one of those is something the caller must surface rather than swallow.
async fn run_login_url(pane_flag: Option<&str>, wait: u64, not: &[String], json: bool) -> i32 {
    let pane = resolve_inject_pane(pane_flag).await;
    let deadline = std::time::Instant::now() + Duration::from_secs(wait);
    let mut saw_stale = false;

    loop {
        // Visible pane only, never scrollback: an OAuth URL that has scrolled
        // out of view is by definition not the dialog we just opened, and
        // treating a scrolled-back link as current is how a stale URL gets
        // reported as a fresh one.
        if let Some(out) = tmux::capture_pane(&pane).await {
            if let Some(url) = tmux::extract_login_url(&out) {
                if not.iter().any(|n| n == &url) {
                    saw_stale = true;
                } else {
                    if json {
                        println!(
                            "{{\"pane\":{},\"url\":{},\"found\":true}}",
                            serde_json::to_string(&pane).unwrap_or_else(|_| "\"\"".to_string()),
                            serde_json::to_string(&url).unwrap_or_else(|_| "\"\"".to_string()),
                        );
                    } else {
                        println!("{}", url);
                    }
                    return 0;
                }
            }
        }
        if std::time::Instant::now() >= deadline {
            break;
        }
        sleep(Duration::from_millis(1000)).await;
    }

    let reason = if saw_stale {
        "only a rejected (stale) login URL was on screen"
    } else {
        "no claude.ai/oauth/authorize URL on the pane"
    };
    if json {
        println!(
            "{{\"pane\":{},\"url\":null,\"found\":false,\"reason\":{}}}",
            serde_json::to_string(&pane).unwrap_or_else(|_| "\"\"".to_string()),
            serde_json::to_string(reason).unwrap_or_else(|_| "\"\"".to_string()),
        );
    } else {
        eprintln!("[claude-watch login-url] {} (pane {})", reason, pane);
    }
    4
}

/// Read-only report on how much login is left. Injects nothing.
async fn run_login_expiry(
    pane_flag: Option<&str>,
    credentials_file: Option<&str>,
    json: bool,
) -> i32 {
    use credentials::CredentialExpiry;

    let pane = resolve_inject_pane(pane_flag).await;
    let pane_days = tmux::login_expiry_warning(&pane).await;

    let path = match credentials_file {
        Some(p) => std::path::PathBuf::from(p),
        None => credentials::default_path(),
    };
    let creds = credentials::read(&path);
    // The OTHER half of the store: the short-lived access token, which is
    // what the reactive 401 banner is corroborated against. Reported
    // alongside so "why did / didn't the banner path fire" is answerable
    // from this one command.
    let access = credentials::read_access_token(&path);

    let (state_str, days, code) = match creds {
        CredentialExpiry::Expiring { days_left } => ("expiring", Some(days_left), 3),
        CredentialExpiry::Expired => ("expired", None, 4),
        CredentialExpiry::Healthy => ("healthy", None, 0),
        // An unreadable store is UNKNOWN, never "fine". If the pane is
        // warning, that warning stands on its own and this still reports it.
        CredentialExpiry::Unknown if pane_days.is_some() => ("unknown", pane_days, 3),
        CredentialExpiry::Unknown => ("unknown", None, 0),
    };

    if json {
        println!(
            "{{\"pane\":{},\"pane_warning_days\":{},\"credentials\":{},\"credentials_file\":{},\"days_left\":{},\"access_token\":{}}}",
            serde_json::to_string(&pane).unwrap_or_else(|_| "\"\"".to_string()),
            pane_days
                .map(|d| d.to_string())
                .unwrap_or_else(|| "null".to_string()),
            serde_json::to_string(state_str).unwrap_or_else(|_| "\"\"".to_string()),
            serde_json::to_string(&path.display().to_string())
                .unwrap_or_else(|_| "\"\"".to_string()),
            days.map(|d| d.to_string())
                .unwrap_or_else(|| "null".to_string()),
            serde_json::to_string(access.as_str()).unwrap_or_else(|_| "\"\"".to_string()),
        );
        return code;
    }

    println!("pane:            {pane}");
    match pane_days {
        Some(d) => println!("on-screen:       \"Your login expires in {d} day(s)\""),
        None => println!("on-screen:       no expiry warning on the pane"),
    }
    println!("credentials:     {state_str} ({})", path.display());
    println!(
        "access token:    {} (the reactive 401 banner fires only on expired/missing)",
        access.as_str()
    );
    match (state_str, days) {
        ("expiring", Some(d)) if pane_days.is_none() => {
            println!("=> the credential store says {d} day(s), with no warning on the pane.");
            println!("   The store only VETOES by default, it does not trigger: a short-lived");
            println!("   rolling refresh token reads as \"1 day\" for its whole healthy life.");
            println!("   Compare refreshTokenExpiresAt across a few minutes before setting");
            println!("   expiry_from_credentials = true.");
        }
        ("expiring", Some(d)) => println!("=> login expires in {d} day(s)"),
        ("expired", _) => println!("=> login has ALREADY expired (reactive reauth territory)"),
        ("unknown", Some(d)) => println!(
            "=> the pane says {d} day(s), and the credential store could not be read \
             to confirm it"
        ),
        ("unknown", None) => println!(
            "=> UNKNOWN: the credential store could not be read, and there is no \
             warning on the pane. This is not the same as \"fine\"."
        ),
        _ => println!("=> login is not expiring"),
    }
    code
}

#[tokio::main]
async fn main() {
    // Restore default SIGPIPE handling so piping to `head` etc. exits
    // cleanly instead of panicking on println! with a broken pipe.
    // Safe: we only call this once at startup before any async work.
    // See https://github.com/rust-lang/rust/issues/46016
    unsafe {
        libc::signal(libc::SIGPIPE, libc::SIG_DFL);
    }

    let args = multicall_rewrite_args();
    let cli = Cli::parse_from(args);

    match cli.command {
        Some(Commands::Status {
            json,
            tokens,
            bashes,
        }) => {
            run_status(json, tokens, bashes).await;
        }
        Some(Commands::Update { force }) => {
            run_update(force).await;
        }
        Some(Commands::Event { action }) => {
            run_event(action).await;
        }
        Some(Commands::Agent { action }) => {
            run_agent(action);
        }
        Some(Commands::ActiveAgents {
            json,
            max_age_seconds,
            write_state,
        }) => {
            let code =
                active_agents::cmd_active_agents(json, max_age_seconds, write_state.as_deref());
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::Task { action }) => {
            let code = run_task(action).await;
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::Watcher { action }) => {
            run_watcher(action).await;
        }
        Some(Commands::Workload { action }) => {
            let code = run_workload(action);
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::Metrics) => {
            let code = metrics::cmd_metrics().await;
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::StaleReadyCheck {
            threshold_min,
            state_dir,
            dry_run,
        }) => {
            let code =
                stale_ready::cmd_stale_ready_check(threshold_min, state_dir.as_deref(), dry_run);
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::QueueCheck {
            stale_heartbeat_min,
            no_binding_grace_secs,
            ci_stale_sync_min,
            ci_max_run_min,
            state_dir,
            force_emit,
            dry_run,
        }) => {
            // Resolve thresholds: explicit CLI flag wins, else the
            // `[queue_check]` config value, else the built-in default.
            // config load is best-effort (the subcommand must still run on
            // a host without a config file). Load once for both knobs.
            let cfg = config::try_load_config().ok();
            let stale_min = stale_heartbeat_min.unwrap_or_else(|| {
                cfg.as_ref()
                    .map(|c| c.queue_check.stale_heartbeat_min)
                    .unwrap_or(queue_check::DEFAULT_STALE_HEARTBEAT_MIN)
            });
            let grace_secs = no_binding_grace_secs.unwrap_or_else(|| {
                cfg.as_ref()
                    .map(|c| c.queue_check.no_binding_grace_secs)
                    .unwrap_or(queue_check::DEFAULT_NO_BINDING_GRACE_SECS)
            });
            let ci_sync_min = ci_stale_sync_min.unwrap_or_else(|| {
                cfg.as_ref()
                    .map(|c| c.queue_check.ci_stale_sync_min)
                    .unwrap_or(queue_check::DEFAULT_CI_STALE_SYNC_MIN)
            });
            let ci_run_min = ci_max_run_min.unwrap_or_else(|| {
                cfg.as_ref()
                    .map(|c| c.queue_check.ci_max_run_min)
                    .unwrap_or(queue_check::DEFAULT_CI_MAX_RUN_MIN)
            });
            let code = queue_check::cmd_queue_check(
                stale_min,
                grace_secs,
                ci_sync_min,
                ci_run_min,
                state_dir.as_deref(),
                force_emit,
                dry_run,
            );
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::HookFire { kind, hook_event }) => {
            let code = hook_fire::cmd_hook_fire(&kind, hook_event.as_deref()).await;
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::InjectProbe { pid, text, json }) => {
            let code = inject_probe::cmd_inject_probe(pid, &text, json);
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::LoginUrl {
            pane,
            wait,
            not,
            json,
        }) => {
            let code = run_login_url(pane.as_deref(), wait, &not, json).await;
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::AutoresolveMod { action }) => match action {
            AutoresolveModAction::Decide => {
                use std::io::Read;
                let mut input = String::new();
                let _ = std::io::stdin().read_to_string(&mut input);
                println!("{}", autoresolve_mod::run_decide(&input));
            }
            AutoresolveModAction::Heartbeat {
                instance,
                event,
                ready,
            } => {
                if let Err(e) = autoresolve_mod::run_heartbeat(&instance, &event, ready) {
                    eprintln!("autoresolve-mod heartbeat: {e}");
                    std::process::exit(1);
                }
            }
        },
        Some(Commands::LoginExpiry {
            pane,
            credentials_file,
            json,
        }) => {
            let code = run_login_expiry(pane.as_deref(), credentials_file.as_deref(), json).await;
            if code != 0 {
                std::process::exit(code);
            }
        }
        Some(Commands::Inject {
            submit,
            pane,
            no_submit,
            slash_command,
            escape,
            // Deprecated no-op: non-cancelling is the default now. Bound and
            // dropped on purpose so an older caller still passing it parses.
            no_cancel: _,
            answer,
            menu_wait,
            no_auto_answer,
            json,
        }) => {
            let menu_policy = inject_menu::MenuPolicy {
                answer,
                wait_secs: menu_wait,
                auto_answer: !no_auto_answer,
            };
            let code = run_inject(
                &submit,
                pane.as_deref(),
                no_submit,
                slash_command,
                escape,
                &menu_policy,
                json,
            )
            .await;
            if code != 0 {
                std::process::exit(code);
            }
        }
        None => {
            run_daemon().await;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn base_report() -> StatusReport {
        StatusReport {
            pane: "dashboard:0.0".to_string(),
            tokens: 467_176,
            max_tokens: 1_000_000,
            bashes: 2,
            compact_remaining: None,
            cc_version_running: Some("2.1.126".to_string()),
            cc_version_installed: Some("2.1.126".to_string()),
            active_agents: 1,
            running_workloads: 0,
            healthy_watchers: 4,
            enabled_watchers: 4,
            live_monitors: 4,
            claude_watch_version: "0.1.0",
            daemon_active: Some(true),
        }
    }

    /// Pull the `Inject` variant's flags out of a parsed argv, or panic.
    fn parse_inject(args: &[&str]) -> (bool, bool, bool) {
        let cli = Cli::parse_from(args);
        match cli.command {
            Some(Commands::Inject {
                escape,
                no_cancel,
                slash_command,
                ..
            }) => (escape, no_cancel, slash_command),
            other => panic!("expected Inject, got {:?}", other.is_some()),
        }
    }

    /// THE contract of the 2026-08-18 flip: a bare `claude-watch inject`
    /// sends NO Escape. The Escape blast cancels an in-flight turn and
    /// cancels any modal on the pane, so it must never be what a caller
    /// gets by forgetting a flag.
    #[test]
    fn inject_does_not_escape_by_default() {
        let (escape, _, _) = parse_inject(&["claude-watch", "inject", "--submit", "hello"]);
        assert!(
            !escape,
            "`claude-watch inject` must NOT lead with an Escape unless --escape is passed"
        );
    }

    #[test]
    fn inject_escape_is_opt_in_under_both_names() {
        let (escape, _, _) =
            parse_inject(&["claude-watch", "inject", "--submit", "hello", "--escape"]);
        assert!(escape, "--escape must select the cancelling choreography");
        let (aliased, _, _) =
            parse_inject(&["claude-watch", "inject", "--submit", "hello", "--cancel"]);
        assert!(aliased, "--cancel must remain a visible alias for --escape");
    }

    /// `--no-cancel` is now the default, but older container scripts still
    /// pass it and the binary deploys independently of them. It must PARSE
    /// (not error) and must not turn the Escape blast back on.
    #[test]
    fn inject_accepts_deprecated_no_cancel_as_a_noop() {
        let (escape, no_cancel, _) =
            parse_inject(&["claude-watch", "inject", "--submit", "hi", "--no-cancel"]);
        assert!(no_cancel, "--no-cancel must still parse");
        assert!(!escape, "--no-cancel must not imply --escape");
    }

    #[test]
    fn format_status_human_two_section_headers() {
        let out = format_status_human(&base_report());
        // The whole point of the refactor: two clearly-labeled sections.
        // If either header disappears, the output collapses back into the
        // ambiguous pre-refactor form.
        assert!(out.starts_with("Claude Code:\n"), "out:\n{}", out);
        assert!(out.contains("\nclaude-watch:\n"), "out:\n{}", out);
    }

    #[test]
    fn format_status_human_includes_all_runtime_counts() {
        let out = format_status_human(&base_report());
        // Each labeled count must be present and attributed to Claude Code.
        // These four lines are the new active-agents-derived data the
        // pre-refactor output completely lacked.
        assert!(out.contains("Active agents:  1"), "out:\n{}", out);
        assert!(out.contains("Running tasks:  0"), "out:\n{}", out);
        assert!(out.contains("Live watchers:  4/4"), "out:\n{}", out);
        assert!(out.contains("Live monitors:  4"), "out:\n{}", out);
        assert!(out.contains("Open bashes:    2"), "out:\n{}", out);
    }

    #[test]
    fn format_status_human_separates_versions() {
        // The bug we're fixing: pre-refactor output had a single `Version:`
        // line that mixed Claude Code's version with no marker for the
        // claude-watch version. Now the claude-watch section gets its own
        // `Version:` and Claude Code gets a dedicated line elsewhere.
        let out = format_status_human(&base_report());
        // claude-watch version under its section header.
        let cw_idx = out.find("claude-watch:\n").expect("claude-watch section");
        let after_cw = &out[cw_idx..];
        assert!(
            after_cw.contains("Version:        0.1.0"),
            "claude-watch section must show 0.1.0; out:\n{}",
            out
        );
        // Claude Code version is on its own line, clearly attributed.
        assert!(
            out.contains("Claude Code version: 2.1.126"),
            "Claude Code version must be attributed; out:\n{}",
            out
        );
    }

    #[test]
    fn format_status_human_service_active_inactive() {
        let mut r = base_report();
        r.daemon_active = Some(true);
        assert!(format_status_human(&r).contains("Service:        active"));
        r.daemon_active = Some(false);
        assert!(format_status_human(&r).contains("Service:        inactive"));
        // None means systemctl wasn't queryable — drop the line entirely
        // rather than print a misleading "unknown".
        r.daemon_active = None;
        assert!(!format_status_human(&r).contains("Service:"));
    }

    #[test]
    fn format_status_human_omits_pane_when_empty() {
        let mut r = base_report();
        r.pane = String::new();
        let out = format_status_human(&r);
        assert!(
            !out.contains("Pane:"),
            "pane line should be omitted; out:\n{}",
            out
        );
    }

    #[test]
    fn format_status_human_compact_only_when_present() {
        let mut r = base_report();
        assert!(!format_status_human(&r).contains("Compact:"));
        r.compact_remaining = Some(42);
        assert!(format_status_human(&r).contains("Compact:        42% remaining"));
    }

    #[test]
    fn format_status_human_tokens_pct_calculation() {
        let r = base_report();
        // 467176 / 1000000 = 46.7176%, rounds to 47%.
        let out = format_status_human(&r);
        assert!(
            out.contains("Tokens:         467,176 / 1,000,000 (47%)"),
            "out:\n{}",
            out
        );
    }

    #[test]
    fn format_status_human_running_vs_installed_mismatch() {
        let mut r = base_report();
        r.cc_version_running = Some("2.1.125".to_string());
        r.cc_version_installed = Some("2.1.126".to_string());
        let out = format_status_human(&r);
        assert!(out.contains("Claude Code version: 2.1.125 (installed: 2.1.126)"));
        // The mismatch hint nudges the user to restart Claude Code.
        assert!(out.contains("running != installed"), "out:\n{}", out);
    }

    #[test]
    fn format_status_human_versions_match_no_warning() {
        let r = base_report();
        let out = format_status_human(&r);
        assert!(!out.contains("running != installed"));
    }

    #[test]
    fn status_json_value_preserves_pre_refactor_keys() {
        // Backward compat: every key the old shape produced must still be
        // present with the same name. Adding new keys is fine; renaming or
        // dropping any of these breaks downstream cron shims that grep for
        // specific fields.
        let r = base_report();
        let v = status_json_value(&r);
        assert_eq!(v["pane"], serde_json::json!("dashboard:0.0"));
        assert_eq!(v["tokens"], serde_json::json!(467_176));
        assert_eq!(v["bashes"], serde_json::json!(2));
        assert_eq!(v["version"], serde_json::json!("2.1.126"));
        assert_eq!(v["latest"], serde_json::json!("2.1.126"));
    }

    #[test]
    fn status_json_value_adds_new_count_keys() {
        let r = base_report();
        let v = status_json_value(&r);
        assert_eq!(v["claude_watch_version"], serde_json::json!("0.1.0"));
        assert_eq!(v["daemon_active"], serde_json::json!(true));
        assert_eq!(v["active_agents"], serde_json::json!(1));
        assert_eq!(v["running_workloads"], serde_json::json!(0));
        assert_eq!(v["live_watchers"], serde_json::json!(4));
        assert_eq!(v["enabled_watchers"], serde_json::json!(4));
        assert_eq!(v["live_monitors"], serde_json::json!(4));
    }

    #[test]
    fn status_json_value_omits_daemon_active_when_unknown() {
        let mut r = base_report();
        r.daemon_active = None;
        let v = status_json_value(&r);
        assert!(
            !v.as_object().unwrap().contains_key("daemon_active"),
            "daemon_active must be omitted (not null) when systemctl is unavailable"
        );
    }

    #[test]
    fn status_json_value_omits_pane_when_empty() {
        let mut r = base_report();
        r.pane = String::new();
        r.tokens = 0;
        r.bashes = 0;
        let v = status_json_value(&r);
        let obj = v.as_object().unwrap();
        // pane / tokens / bashes all skipped when there's no Claude pane
        // and no positive count — matches the pre-refactor behavior.
        assert!(!obj.contains_key("pane"));
        assert!(!obj.contains_key("tokens"));
        assert!(!obj.contains_key("bashes"));
    }

    #[test]
    fn format_status_human_unhealthy_watchers_visible_in_count() {
        let mut r = base_report();
        r.healthy_watchers = 3;
        r.enabled_watchers = 4;
        let out = format_status_human(&r);
        assert!(out.contains("Live watchers:  3/4"), "out:\n{}", out);
    }
}
