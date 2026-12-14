//! Configuration structs and TOML loading.

use serde::Deserialize;

#[derive(Debug, Deserialize, Clone)]
pub struct Config {
    pub general: GeneralConfig,
    #[serde(default)]
    pub tmux: TmuxConfig,
    pub claude: ClaudeConfig,
    pub dead_process: DeadProcessConfig,
    pub fresh_clear: FreshClearConfig,
    /// Ack-age liveness thresholds. Renamed from `[heartbeat]` 2026-08-22
    /// (liveness is the age of the last event ack, not a touched file); the
    /// old section name is still accepted via the serde alias.
    #[serde(default, alias = "heartbeat")]
    pub ack: AckConfig,
    pub alerts: AlertsConfig,
    pub foreground_monitor: ForegroundMonitorConfig,
    pub watcher_monitor: WatcherMonitorConfig,
    pub context_monitor: ContextMonitorConfig,
    #[serde(default)]
    pub auto_update: AutoUpdateConfig,
    /// Relaunch the main loop when its tmux session or Claude process is gone
    /// entirely (nothing left for `[dead_process]` to inspect). Default off.
    #[serde(default)]
    pub dead_session: DeadSessionConfig,
    #[serde(default)]
    pub reauth: ReauthConfig,
    /// Auto-demote the main loop's model when the account runs out of usage
    /// credits for the one it is on. A sibling of `[reauth]`'s reactive half —
    /// same shape (pane text, corroborated off-screen, bounded injection,
    /// alert), different failure. See `CreditExhaustionConfig`.
    #[serde(default)]
    pub credit_exhaustion: CreditExhaustionConfig,
    #[serde(default)]
    pub task_watch: TaskWatchConfig,
    #[serde(default)]
    pub hybrid: HybridConfig,
    #[serde(default)]
    pub suppression: SuppressionConfig,
    #[serde(default)]
    pub api_retry: ApiRetryConfig,
    /// Auto-respawn-on-hang. Default off; opt in via config to allow
    /// claude-watch to kill + relaunch the dashboard when multiple
    /// independent signals indicate Claude Code is wedged. See
    /// `crate::respawn` for the design.
    #[serde(default)]
    pub auto_respawn_on_hang: crate::respawn::AutoRespawnConfig,
    /// Stuck-detection suppression knobs. Default-on, sensible defaults
    /// so existing configs work without edits. See `StuckDetectionConfig`.
    #[serde(default)]
    pub stuck_detection: StuckDetectionConfig,
    /// Native in-tree emission of `queue-stuck` / `queue-orphaned`
    /// claude-events from the `queue-check` subcommand. Default OFF — the
    /// capability ships in every build but stays silent unless explicitly
    /// enabled. See `QueueCheckConfig`.
    #[serde(default)]
    pub queue_check: QueueCheckConfig,
    /// Daemon-emitted cadence events (`keepalive` / `memory-reminder`).
    /// Default ON. See `CadenceConfig`.
    #[serde(default)]
    pub cadence: CadenceConfig,
    /// Detect malformed (non-namespaced) tool-call blocks rendered as plain
    /// assistant text and inject a short corrective nudge. Default ON with
    /// conservative defaults. See `MalformedToolCallConfig`.
    #[serde(default)]
    pub malformed_tool_call: MalformedToolCallConfig,
    /// AFK auto-reject of a stale interactive `AskUserQuestion` prompt.
    /// Phase 1 (this): DETECT a pending interactive question that has
    /// blocked the main loop for longer than `stale_seconds` and EMIT AN
    /// ALARM (claude-event + pingme). No Escape / inject / auto-reject yet
    /// (`reject_enabled` defaults false). Default ON with a 240s threshold.
    /// See `AskQuestionMonitorConfig`.
    #[serde(default)]
    pub ask_question_monitor: AskQuestionMonitorConfig,
    /// Detection + auto-DENY of a stale TOOL-PERMISSION prompt ("Do you want
    /// to proceed?"). Alerts at `alert_seconds`, sends Escape at
    /// `auto_deny_seconds`. Default ON. Can only ever decline a tool call —
    /// never approve one. See `PermissionPromptMonitorConfig`.
    #[serde(default)]
    pub permission_prompt_monitor: PermissionPromptMonitorConfig,
    /// Idle auto-compaction: reset the main loop's context via `self-clear`
    /// when the session is genuinely idle (operator away, queue empty, N
    /// consecutive idle keepalives). OPT-IN — `enabled` defaults FALSE, so a
    /// fresh/default config never auto-compacts. See
    /// `crate::idle_autocompact::IdleAutocompactConfig`.
    #[serde(default)]
    pub idle_autocompact: crate::idle_autocompact::IdleAutocompactConfig,
    /// Policy-driven auto-ANSWER ("Yes") of a narrow class of harmless Bash
    /// permission prompts. Default OFF. See `crate::autoresolve`.
    #[serde(default)]
    pub autoresolve: crate::autoresolve::AutoResolveConfig,
    /// cw-clear Claude Code mod (`mods/cw-clear`): when enabled AND the mod's
    /// heartbeat is fresh, `self-clear` triggers `/cw-clear` instead of the
    /// tmux `/clear` + resume injection. Default OFF. Read by the
    /// `self-clear` tool; see `CwClearModConfig`.
    #[serde(default)]
    #[allow(dead_code)] // consumed by the self-clear tool via config.toml, not the daemon
    pub cw_clear_mod: CwClearModConfig,
}

/// `[cw_clear_mod]`: opt-in use of the cw-clear mod by `self-clear`.
///
/// `heartbeat_file` / `resume_file` must equal the mod's `stateFile` /
/// `resumeFile` options. Empty strings mean the tool's runtime-dir defaults
/// (`claude-cw-clear-heartbeat.json` / `claude-cw-clear-resume.txt` under
/// `$XDG_RUNTIME_DIR`). A heartbeat older than `heartbeat_max_age_secs`, a
/// missing one, or one with `ready != true` makes `self-clear` use the tmux
/// path instead.
#[derive(Debug, Deserialize, Clone, PartialEq)]
pub struct CwClearModConfig {
    /// Default ON (mod mode): `self-clear` still only uses the mod while its
    /// heartbeat is fresh and ready, and falls back to tmux otherwise.
    #[serde(default = "default_true")]
    pub enabled: bool,
    #[serde(default)]
    pub heartbeat_file: String,
    #[serde(default)]
    pub resume_file: String,
    #[serde(default = "default_cw_clear_heartbeat_max_age_secs")]
    pub heartbeat_max_age_secs: u64,
}

fn default_true() -> bool {
    true
}

fn default_cw_clear_heartbeat_max_age_secs() -> u64 {
    60
}

impl Default for CwClearModConfig {
    fn default() -> Self {
        Self {
            enabled: true,
            heartbeat_file: String::new(),
            resume_file: String::new(),
            heartbeat_max_age_secs: default_cw_clear_heartbeat_max_age_secs(),
        }
    }
}

#[derive(Debug, Deserialize, Clone)]
pub struct GeneralConfig {
    pub check_interval: u64,
    pub state_file: String,
    pub log_file: String,
    pub legacy_log_file: String,
    /// Global post-interrupt cooldown (seconds). After ANY interrupt fires
    /// (prolonged-thinking, watcher-down, context-warning), suppress all
    /// new interrupts for this many seconds. Prevents cascading interrupts
    /// where e.g. a watcher-down interrupt fires mid-thought, resets the
    /// thinking timer, and a prolonged-thinking interrupt fires immediately
    /// on the newly-started thought. 0 disables the gate.
    #[serde(default = "default_post_interrupt_cooldown_secs")]
    pub post_interrupt_cooldown_secs: u64,
    /// When true (default), the watcher-down inject path is EXEMPT from
    /// the global post-interrupt cooldown ceiling. A down watcher is a
    /// hard-liveness failure (the `*-wait` / `claude-event-watch` family
    /// is silent), so it must be allowed to fire even when another
    /// interrupt fired recently. Set false to subject watcher-down to the
    /// same global ceiling as every other fire path.
    #[serde(default = "default_global_cooldown_exempt_watcher_down")]
    pub global_cooldown_exempt_watcher_down: bool,
    /// Minimum dwell (seconds) between ARMING an obligation (writing a
    /// pending alert + emitting an event, the first detection cycle) and
    /// ESCALATING to a tmux interrupt. The two-phase escalation (BUG 1 fix)
    /// gives the obligation gate a chance to bite first. `0` disables the
    /// precedence gate entirely — restoring the legacy arm+interrupt
    /// same-cycle behavior.
    #[serde(default = "default_obligation_dwell_secs")]
    pub obligation_dwell_secs: u64,
    /// Exponential base for the global interrupt cooldown backoff. The
    /// effective cooldown is `post_interrupt_cooldown_secs *
    /// global_cooldown_backoff_base ^ global_interrupt_streak`, capped at
    /// `global_cooldown_max_secs`. `1` (or `0`) = flat cooldown (the exact
    /// legacy behavior).
    #[serde(default = "default_global_cooldown_backoff_base")]
    pub global_cooldown_backoff_base: u64,
    /// Cap (seconds) for the exponential global cooldown so a long interrupt
    /// streak can't suppress all interrupts indefinitely.
    #[serde(default = "default_global_cooldown_max_secs")]
    pub global_cooldown_max_secs: u64,
}

fn default_post_interrupt_cooldown_secs() -> u64 {
    // 5-min global interrupt ceiling (raised 60 -> 300, 2026-06-11). The
    // outer bound across ALL fire paths; per-type cooldowns are the inner
    // lower-bound.
    300
}

fn default_global_cooldown_exempt_watcher_down() -> bool {
    true
}

fn default_obligation_dwell_secs() -> u64 {
    90
}

fn default_global_cooldown_backoff_base() -> u64 {
    2
}

fn default_global_cooldown_max_secs() -> u64 {
    1800
}

#[derive(Debug, Default, Deserialize, Clone)]
pub struct TmuxConfig {
    /// Known dashboard pane for Claude Code (e.g. "dashboard:0.2").
    /// Empty string = auto-detect via find_claude_pane().
    #[serde(default)]
    pub dashboard_pane: String,
    /// Tmux session name where Claude Code runs (e.g. "dashboard").
    /// Empty string = auto-detect via find_claude_pane().
    #[serde(default)]
    pub dashboard_session: String,
    /// Settle delay (milliseconds) inserted between the ESC -> NORMAL-mode
    /// transition and the dd/i/text sequence inside `inject_text`. Default:
    /// 0 (disabled — fast path). Tune up only if a particular environment
    /// shows follow-up keystrokes being garbled or eaten because Claude
    /// Code's pane hasn't finished processing the Escape before the next
    /// keys arrive. Most setups don't need this — the ESC loop's
    /// per-iteration `is_insert_mode()` check already confirms each
    /// Escape was processed before the next is sent (and PR #46 adds
    /// explicit INSERT-mode verification after the `i` keystroke).
    #[serde(default)]
    pub post_escape_settle_ms: u64,

    /// FleetView "return to main" keystrokes, sent FIRST on every inject —
    /// BEFORE the Escape->NORMAL coercion loop, the `dd` line-clear, and the
    /// typed payload — so the injected text always lands on the MAIN
    /// conversation and never on a background agent that happens to be
    /// SELECTED in Claude Code's FleetView.
    ///
    /// Background (Andrew #270 / #288 / #291): claude-watch injects via tmux
    /// send-keys into the correct CC pane, but Claude Code's OWN TUI routes
    /// typed input to whichever agent is currently focused in its FleetView.
    /// When a background agent is selected (the `●` marker is on an agent row
    /// rather than `main`), an inject lands on that agent instead of the main
    /// loop. Claude Code shows a status-bar hint `← for agents`
    /// (`leftArrowOpensAgents`, default on) — LEFT arrow moves focus INTO the
    /// fleet — so the inverse direction returns focus toward `main`. The exact
    /// key for the live CC version must be confirmed against a real TUI in the
    /// FleetView repro state; this knob exists so the operator can set it
    /// WITHOUT a recompile after that live confirmation.
    ///
    /// Each entry is a tmux `send-keys` key name (e.g. `"Right"`, `"Up"`,
    /// `"Escape"`). They are sent in order, with a short settle between each.
    /// Blank/whitespace entries are ignored. The whole step is IDEMPOTENT and
    /// SAFE on an already-on-main pane: these are arrow/Escape keys that, on
    /// an empty main prompt line, only move the (absent) cursor or no-op.
    ///
    /// Default: EMPTY = no-op (behavior identical to before this knob — zero
    /// regression risk). Candidate values to try during live FleetView
    /// testing: `["Right"]`, `["Right","Right","Right"]` (walk the selection
    /// back to the `main` boundary), or whatever key the live TUI confirms
    /// returns the `●` selection to `main`.
    #[serde(default)]
    pub focus_main_keys: Vec<String>,
}

#[derive(Debug, Deserialize, Clone)]
pub struct ClaudeConfig {
    pub max_context_tokens: u64,
    pub relaunch_script: String,
    /// Handle the Bypass-Permissions launch dialog on every relaunch.
    ///
    /// Claude Code renders a full-screen consent dialog when it starts with
    /// `--dangerously-skip-permissions` and the acceptance is not persisted in
    /// settings. Every relaunch this daemon performs passes that flag. The
    /// dialog's cancel row renders the same `❯` glyph the idle-prompt detector
    /// keys on, so an unhandled dialog looks like a ready prompt: the resume
    /// prompt gets typed into it, the default-selected "No, exit" submits, and
    /// Claude exits (operator-observed on Claude Code 2.1.251, 2026-08-29).
    ///
    /// When true (default) the relaunch paths (a) pre-accept the dialog by
    /// setting the acceptance key in the Claude Code settings file, and (b)
    /// still watch the pane for the dialog after the relaunch and select
    /// "Yes, I accept" if it shows up anyway. Set to false to leave the dialog
    /// entirely to a human.
    #[serde(default = "default_handle_bypass_dialog")]
    pub handle_bypass_dialog: bool,
    /// Whether the relaunch paths may WRITE the acceptance key into the Claude
    /// Code settings file (the same key the dialog itself writes when a human
    /// accepts it). The write is surgical (one inserted line, no reflow),
    /// atomic, idempotent, and never clobbers a settings file it cannot parse
    /// — see `bypass_consent`. Set to false to keep claude-watch out of the
    /// settings file entirely and rely only on the pane-side acceptance.
    #[serde(default = "default_pre_accept_bypass_dialog")]
    pub pre_accept_bypass_dialog: bool,
    /// Seconds to wait for the Bypass-Permissions dialog to appear after a
    /// relaunch, and (separately) for Claude to reach a real idle prompt after
    /// the dialog is accepted. The appear-wait exits early the moment the pane
    /// shows a genuine idle prompt, so on the overwhelmingly common no-dialog
    /// path this costs one capture, not the full budget.
    #[serde(default = "default_bypass_dialog_wait_secs")]
    pub bypass_dialog_wait_secs: u64,
    /// Extra Claude Code plugin directories to load on EVERY claude-watch
    /// built launch (host restart and auto-update relaunch). Each existing
    /// entry becomes `--plugin-dir <path>` (shell-quoted); a nonexistent entry
    /// is skipped with a warning. Default empty = launch argv unchanged.
    #[serde(default)]
    pub plugin_dirs: Vec<String>,
    /// Also load the claude-watch mods that ship with this build
    /// (`mods/cw-clear`, `mods/cw-autoresolve`) on every launch it builds.
    /// Default ON (mod mode): the daemon prefers a mod while its heartbeat is
    /// fresh and falls back to tmux otherwise. The mods directory is
    /// `$CLAUDE_WATCH_MODS_DIR`, else next to the binary (`../../mods` for a
    /// cargo `target/<profile>` layout, `../mods`, `../share/claude-watch/mods`),
    /// else the source tree this binary was built from. Entries already in
    /// `plugin_dirs` are not duplicated. `false` loads only `plugin_dirs`.
    #[serde(default = "default_true")]
    pub bundled_mods: bool,
}

/// Names of the mod directories under the bundled `mods/` directory.
pub const BUNDLED_MODS: &[&str] = &["cw-clear", "cw-autoresolve"];

impl ClaudeConfig {
    /// `plugin_dirs` plus the bundled mods that exist on disk (see
    /// `bundled_mods`), without duplicates.
    pub fn effective_plugin_dirs(&self) -> Vec<String> {
        let mut out = self.plugin_dirs.clone();
        if !self.bundled_mods {
            return out;
        }
        let Some(root) = bundled_mods_root() else {
            return out;
        };
        for name in BUNDLED_MODS {
            let d = root.join(name);
            if !d.join(".claude-plugin").is_dir() {
                continue;
            }
            let canon = |p: &std::path::Path| std::fs::canonicalize(p).unwrap_or(p.to_path_buf());
            let want = canon(&d);
            if out.iter().any(|e| canon(std::path::Path::new(e)) == want) {
                continue;
            }
            out.push(d.display().to_string());
        }
        out
    }
}

fn bundled_mods_root() -> Option<std::path::PathBuf> {
    use std::path::PathBuf;
    let mut cands: Vec<PathBuf> = Vec::new();
    if let Ok(p) = std::env::var("CLAUDE_WATCH_MODS_DIR") {
        if !p.trim().is_empty() {
            cands.push(PathBuf::from(p.trim()));
        }
    }
    if let Ok(exe) = std::env::current_exe() {
        if let Some(dir) = exe.parent() {
            cands.push(dir.join("../../mods"));
            cands.push(dir.join("../mods"));
            cands.push(dir.join("../share/claude-watch/mods"));
        }
    }
    cands.push(PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("mods"));
    cands
        .into_iter()
        .find(|c| c.join("cw-autoresolve").join(".claude-plugin").is_dir())
        .and_then(|c| std::fs::canonicalize(&c).ok())
}

fn default_handle_bypass_dialog() -> bool {
    true
}

fn default_pre_accept_bypass_dialog() -> bool {
    true
}

fn default_bypass_dialog_wait_secs() -> u64 {
    60
}

#[derive(Debug, Deserialize, Clone)]
pub struct DeadProcessConfig {
    pub checks_required: u32,
    pub restart_cooldown: u64,
    /// After this many dead checks without a shell prompt, check if Claude Code's
    /// idle prompt is visible and inject "resume" to kick-start a fresh session.
    /// This handles the case where dashboard --fresh launches Claude Code externally
    /// (not via claude-watch restart), so pending_resume_inject is never set.
    #[serde(default = "default_fresh_inject_checks")]
    pub fresh_inject_checks: u32,
    /// When true, suppress the `restart_claude` action (and the
    /// `claude-crashed` alert it fires) when the main loop is actively
    /// turning — a tool call ran within `active_window_secs`. The
    /// `tokens == 0 && bashes == 0` predicate is point-in-time and can
    /// briefly satisfy during a tmux pane swap, status-parser miss, or
    /// the gap between two tool calls; restarting Claude in those moments
    /// kills an active session. The shell-prompt confirmation is the
    /// other safety belt and remains required, but a recent tool call is
    /// equally strong evidence the process is alive. Default: true.
    #[serde(default = "default_suppress_when_active")]
    pub suppress_when_active: bool,
    /// Window (seconds) of recent tool-call activity that counts as
    /// "actively turning" for `suppress_when_active`. If `bashes > 0` was
    /// last observed within this many seconds, the restart is suppressed.
    /// Default: 60 — wider than the watcher-down window because a
    /// dead-process false positive is more destructive (kills a live
    /// Claude Code session) than a missed inject.
    #[serde(default = "default_dead_process_active_window_secs")]
    pub active_window_secs: u64,
}

fn default_fresh_inject_checks() -> u32 {
    5 // ~60s at 12s intervals
}

fn default_dead_process_active_window_secs() -> u64 {
    60
}

#[derive(Debug, Deserialize, Clone)]
pub struct FreshClearConfig {
    pub min_tokens: u64,
    pub max_tokens: u64,
    pub detections_required: u32,
    pub cooldown: u64,
    /// When true, suppress the `fresh-clear-stuck` alert and inject when
    /// the main loop is actively turning. The token range
    /// `[min_tokens, max_tokens)` overlaps with normal mid-turn token
    /// counts (a small turn that has just received a few thousand tokens
    /// from a tool call), and `bashes == 0` is point-in-time and can be
    /// transiently true between two tool calls. Without this gate the
    /// alert fires while Claude is mid-turn and injects "resume" into
    /// active work. Default: true.
    #[serde(default = "default_suppress_when_active")]
    pub suppress_when_active: bool,
    /// Window (seconds) of recent tool-call activity that counts as
    /// "actively turning" for `suppress_when_active`. If `bashes > 0`
    /// was last observed within this many seconds, the inject is
    /// suppressed. Default: 60 — wider than the watcher-down window
    /// because a fresh-clear false positive injects "resume" mid-turn,
    /// which derails the active task.
    #[serde(default = "default_fresh_clear_active_window_secs")]
    pub active_window_secs: u64,
    /// Window (seconds) after a DETECTED context clear during which a pane
    /// sitting idle BELOW `min_tokens` still gets a resume inject.
    ///
    /// Why this exists: `[min_tokens, max_tokens)` cannot see the state a
    /// pane is actually in right after a `/clear`. Claude Code reports
    /// **0 tokens** at the post-clear prompt and only publishes a token
    /// count once the first turn completes — at which point the always-
    /// loaded preamble has already pushed it far ABOVE `max_tokens` in a
    /// single step. So the window is jumped clean over and no resume is
    /// ever injected. The `bashes == 0` requirement compounds it:
    /// background shells survive a `/clear`, so a session with any
    /// long-running background command reads as busy forever.
    ///
    /// This gate keys on a clear the daemon actually OBSERVED plus pane
    /// idleness instead, and deliberately ignores the background-shell
    /// count. `0` disables it. Default: 300 (5 min).
    #[serde(default = "default_post_clear_window_secs")]
    pub post_clear_window_secs: u64,
    /// Grace window (seconds) AFTER a `self-clear` tool finishes delivering its
    /// own resume/handoff prompt during which the daemon suppresses BOTH the
    /// fresh-external-session inject and the post-clear resume inject.
    ///
    /// Why this exists: `self-clear` (daemon-, operator-, or skill-driven) holds
    /// an flock for its `/clear`->resume handoff, and `inject_to_agent` /
    /// `interrupt_and_wait` defer while that lock is HELD. But the lock releases
    /// the instant the resume prompt is submitted+verified — while the fresh
    /// session is still bootstrapping (status bar reads 0 tokens, pane idle) for
    /// many more seconds. In that post-release window the daemon's fresh-session
    /// gate (which has been accumulating dead_checks the whole time) fires its
    /// GENERIC "You are a fresh session ..." prompt and CLOBBERS the handoff the
    /// self-clearer just delivered (operator-reported #4799, 2026-08-18). The
    /// `self-clear` tool stamps a completion marker (see
    /// `tmux::self_clear_handoff_recent`); this window keys off that marker to
    /// bridge the bootstrap gap. `0` disables it. Default: 120s.
    #[serde(default = "default_self_clear_handoff_grace_secs")]
    pub self_clear_handoff_grace_secs: u64,
}

fn default_suppress_when_active() -> bool {
    true
}

fn default_post_clear_window_secs() -> u64 {
    300
}

fn default_self_clear_handoff_grace_secs() -> u64 {
    120
}

fn default_fresh_clear_active_window_secs() -> u64 {
    60
}

/// Ack-age liveness thresholds (`[ack]`, formerly `[heartbeat]`).
///
/// The ONE liveness signal in the system is the age of the last ack of ANY
/// claude-event: `event-ack` stamps `<state-dir>/last-ack-timestamp` on every
/// ack (`event-ack ack-batch` is the per-batch reflex the main loop runs).
/// When that timestamp is older than [`AckConfig::stale_minutes`] the daemon
/// treats the loop as wedged. There is no second signal — the host heartbeat
/// FILE and its `touch` ritual were retired 2026-08-22.
#[derive(Debug, Deserialize, Clone)]
pub struct AckConfig {
    /// Minutes without ANY event ack before the loop is considered wedged.
    /// Must be comfortably more than 2x [`crate::cadence::KEEPALIVE_INTERVAL_SECS`]
    /// so a single missed keepalive can never trip it. Default 15 (min)
    /// against a 5-minute keepalive.
    #[serde(default = "default_ack_stale_minutes")]
    pub stale_minutes: u64,
    /// Directory holding `last-ack-timestamp`. Empty (the default) resolves
    /// at read time to `$CLAUDE_EVENT_STATE_DIR`, else `~/.config/claude-events`
    /// — exactly how `event-ack` resolves it, so the writer and the reader
    /// cannot drift. Deliberately NOT inside the event QUEUE dir: state in
    /// `~/claude-events/` gets miscounted as an unconsumed event.
    #[serde(default)]
    pub state_dir: String,
}

impl Default for AckConfig {
    fn default() -> Self {
        Self {
            stale_minutes: default_ack_stale_minutes(),
            state_dir: String::new(),
        }
    }
}

impl AckConfig {
    /// Absolute path of the directory holding `last-ack-timestamp`.
    ///
    /// Resolution order — identical to `event-ack`'s, so the writer and the
    /// reader can never point at different directories:
    ///   1. `[ack] state_dir`, when non-empty;
    ///   2. `$CLAUDE_EVENT_STATE_DIR`, when set and non-empty;
    ///   3. `$HOME/.config/claude-events`.
    pub fn resolve_state_dir(&self) -> String {
        let configured = self.state_dir.trim();
        if !configured.is_empty() {
            return configured.to_string();
        }
        if let Ok(env_dir) = std::env::var("CLAUDE_EVENT_STATE_DIR") {
            if !env_dir.trim().is_empty() {
                return env_dir;
            }
        }
        let home = std::env::var("HOME").unwrap_or_else(|_| "/tmp".to_string());
        format!("{}/.config/claude-events", home)
    }
}

fn default_ack_stale_minutes() -> u64 {
    15
}

/// Basename of the liveness file `event-ack` stamps on every ack.
pub const LAST_ACK_FILE: &str = "last-ack-timestamp";

#[derive(Debug, Deserialize, Clone)]
#[allow(dead_code)]
pub struct AlertsConfig {
    pub initial_cooldown: u64,
    pub escalation_tiers: Vec<u64>,
    pub max_pingme_alerts: u32,
    pub resume_prompt: String,
    /// Prompt injected on the ack-stale path specifically (as opposed to the
    /// generic `resume_prompt`). The last-ack timestamp is the LIVENESS
    /// signal: the main loop stamps it by acking each event batch, so when it
    /// goes stale the recovery action is to ack, NOT to run a generic
    /// /cleanup. The generic `resume_prompt` never mentions acking, so
    /// injecting it left liveness stale even after the inject landed and the
    /// loop resumed working (2026-06-19: the signal sat stale ~85 min while
    /// the loop was demonstrably active). This prompt is a plain-text
    /// DIRECTIVE — the loop reads it and emits its own well-formed tool call.
    /// It deliberately does NOT contain a raw `<invoke>`/`<parameter>`
    /// payload: injecting raw tool-call tags as pane text is the
    /// malformed-tool-call failure mode the daemon guards against elsewhere;
    /// such text renders as prose and is silently dropped.
    ///
    /// Renamed from `heartbeat_stale_prompt` 2026-08-22; the old key is still
    /// accepted via the serde alias.
    #[serde(default = "default_ack_stale_prompt", alias = "heartbeat_stale_prompt")]
    pub ack_stale_prompt: String,
    /// Prompt injected on the POST-CLEAR resume path specifically (as opposed
    /// to the generic `resume_prompt`).
    ///
    /// That gate exists for one situation: a context clear was observed and
    /// the pane has been sitting idle at an empty prompt ever since, so the
    /// loop needs a nudge to pick its work back up. It is explicitly designed
    /// to fire WITH background shells alive — surviving background shells are
    /// the reason the other resume gates can't cover this case.
    ///
    /// The generic `resume_prompt` describes a stuck daemon-detected state
    /// ("no background tasks running and not thinking") and asks for a watcher
    /// cleanup. On this path both halves are wrong: the daemon's own log line
    /// for the inject records the live background-shell count, and a cleanup
    /// is not the recovery. Injecting it told the loop, in writing, something
    /// the daemon knew to be false (2026-08-20), so this path gets its own
    /// wording.
    #[serde(default = "default_post_clear_resume_prompt")]
    pub post_clear_resume_prompt: String,
}

#[derive(Debug, Deserialize, Clone)]
#[allow(dead_code)]
pub struct ForegroundMonitorConfig {
    pub enabled: bool,
    pub threshold_seconds: u64,
    pub check_interval: u64,
    #[serde(default = "default_interrupt_enabled")]
    pub interrupt_enabled: bool,
    #[serde(default = "default_interrupt_message")]
    pub interrupt_message: String,
    /// Maximum backoff for thinking interrupts in seconds (default: 960 = 16 min)
    #[serde(default = "default_max_thinking_backoff")]
    pub max_thinking_backoff: u64,
    /// Multiplier applied to the thinking-interrupt threshold on each
    /// successive interrupt. With base=300 and multiplier=3 the sequence
    /// is 300, 900, 2700 (capped at max_thinking_backoff). Default 2 preserves
    /// the original doubling behaviour.
    #[serde(default = "default_thinking_backoff_multiplier")]
    pub thinking_backoff_multiplier: u64,
    /// Token-progress guard for prolonged-thinking fires (v2, sliding
    /// re-arm). Claude Code 2.1.17x keeps the assistant turn open (live
    /// thinking widget rendered) while background shells are pending, so
    /// a pure pane scrape sees continuous "Thinking" through idle waits.
    /// On every ongoing-thinking check, if the status-bar token count has
    /// grown by at least this floor since the episode baseline, the
    /// thinking timer re-arms (timer + baseline slide forward to now), so
    /// the timer only accumulates over genuinely growth-free time and the
    /// interrupt fires only after `threshold_seconds` of Thinking WITHOUT
    /// token progress -- a parked or wedged turn. Note the count measures
    /// CONTEXT tokens: tool results and injected system reminders grow it
    /// even when the assistant emits nothing, which keeps an idle-but-
    /// alive open turn re-arming indefinitely (the v1 at-fire-time delta
    /// check was defeated by exactly that ambient growth). 0 disables the
    /// guard (legacy pure-timer behavior). When the count is unavailable
    /// at episode start, the baseline is captured late at the first
    /// parseable check; if it never parses, the fire fails open.
    #[serde(default = "default_min_tokens_delta")]
    pub min_tokens_delta: u64,
    /// Ack-freshness gate (v3) for prolonged-thinking fires. Complements the
    /// token-progress guard above: an ultra-quiet but alive session
    /// (event-driven loops handling only periodic events) can grow context
    /// tokens SLOWER than `min_tokens_delta` per backoff window, so the v2
    /// re-arm never engages and a parked-open idle turn still fires. The
    /// last-ack timestamp is a direct liveness signal: a wedged session stops
    /// acking BY DESIGN, and the daemon's separate ack-stale detection
    /// already escalates that case. At prolonged-thinking fire time, if the
    /// last ack is younger than this many seconds the fire is suppressed and
    /// the thinking timer RE-ARMS (timer + token baseline slide to now, same
    /// as the v2 re-arm); if it is stale the fire proceeds. Fail-open: state
    /// missing/unreadable or stamped in the future allows the fire. 0
    /// disables the gate. Default 600 — two keepalive intervals, so one
    /// missed ack doesn't mask a wedge.
    ///
    /// Renamed from `heartbeat_fresh_secs` 2026-08-22; the old key is still
    /// accepted via the serde alias.
    #[serde(default = "default_ack_fresh_secs", alias = "heartbeat_fresh_secs")]
    pub ack_fresh_secs: u64,
}

fn default_interrupt_enabled() -> bool {
    true
}

/// Default ack-stale recovery prompt. Single-line (the tmux inject pipeline
/// assumes single-line). Liveness is the age of the last ack of ANY event, so
/// the prompt's only instruction is to ack every pending key individually
/// (the batch reflex was disabled 2026-09-11), no file to touch. Marked `[CLAUDE-WATCH]` so
/// the loop recognises it as a daemon interrupt, and asks for a watcher
/// sanity-check so a genuinely-wedged event pipeline still gets surfaced.
fn default_ack_stale_prompt() -> String {
    "[CLAUDE-WATCH] No claude-event has been acked for longer than the stale window — from here the loop looks wedged. Run `event-ack ack \"<key>\" --action \"<what you did>\"` for EVERY pending key NOW (ack-batch is permanently disabled; each per-key ack stamps the liveness timestamp). Then check why events weren't reaching you (watcher-ctl status; is claude-event-watch up?). If this fired incorrectly, DM the operator with the details.".to_string()
}

/// Default post-clear resume prompt. Single-line (the tmux inject pipeline
/// assumes single-line). Says what the daemon actually observed — a context
/// clear followed by an idle prompt — and asks the loop to pick its recorded
/// resume action back up. Deliberately makes NO claim about background tasks
/// (this gate fires with background shells alive by design) and does NOT ask
/// for a watcher cleanup, and it tells the loop what to check if the premise
/// is wrong, so a misfire is reported rather than acted on.
fn default_post_clear_resume_prompt() -> String {
    "[CLAUDE-WATCH] A context clear was observed and the pane has been idle at an empty prompt since — nothing has picked the work back up. Resume from your recorded resume action (session-task) and continue; do NOT run a watcher cleanup on account of this message. If your context was NOT cleared (the conversation above is intact), this fired incorrectly: ignore it, finish what you were doing, and DM the operator with the details.".to_string()
}

fn default_interrupt_message() -> String {
    "The foreground command was backgrounded by claude-watch because it exceeded the timeout. Use run_in_background for long commands.".to_string()
}

fn default_max_thinking_backoff() -> u64 {
    960 // 16 minutes
}

fn default_thinking_backoff_multiplier() -> u64 {
    2
}

fn default_min_tokens_delta() -> u64 {
    2000
}

fn default_ack_fresh_secs() -> u64 {
    600
}

#[derive(Debug, Deserialize, Clone)]
#[allow(dead_code)]
pub struct WatcherMonitorConfig {
    pub enabled: bool,
    pub watchers_config: String,
    /// Optional OVERRIDE watchers.conf path (the user-dir layer). Entries
    /// here override same-named entries in `watchers_config` field-by-field
    /// (blank = inherit; keyed `name|mode=monitor` form supported) and new
    /// names are appended. Intended for operator-local config that is not
    /// baked into the image (bind-mounted into the container; may be a
    /// symlink into a config repo). Missing file is silently ignored. When
    /// unset, falls back to the CLI's resolution: `$WATCHERS_CONFIG_EXTRA`,
    /// else `$XDG_CONFIG_HOME/watchmen/watchers.override.conf`.
    #[serde(default)]
    pub watchers_config_extra: Option<String>,
    pub expected_watchmen: u32,
    /// Consecutive missing checks before injecting a restart prompt (default: 6 = ~60s)
    #[serde(default = "default_watcher_inject_threshold")]
    pub inject_threshold: u32,
    /// Cooldown in seconds between watcher-missing injections (default: 150).
    /// History: tightened 300 -> 60 on 2026-04-28 (a down watcher is a hard
    /// liveness failure, so re-inject quickly rather than wait 5 minutes).
    /// Raised 60 -> 150 on 2026-06-18: 60s re-nagged the main loop far too
    /// often for an already-surfaced watcher-down/stuck interruption, so the
    /// re-injection cadence is now ~2.5min. This throttles the RE-FIRE of an
    /// already-injected interruption, NOT the initial detection latency
    /// (`inject_threshold` is unchanged) — the daemon still NOTICES a down
    /// watcher just as fast; it just re-nags less often while it stays down.
    #[serde(default = "default_watcher_inject_cooldown")]
    pub inject_cooldown: u64,
    /// When true, suppress the tmux-INJECT (interrupt + prompt) part of
    /// the watcher-down alert when the main loop is actively turning
    /// (a tool call is running, or one ran within `active_window_secs`).
    /// The structured claude-event STILL fires so Andrew is notified
    /// out-of-band — only the in-pane preemption is skipped. Heartbeat-
    /// stale and other alert paths are unaffected. Default: true.
    #[serde(default = "default_suppress_inject_when_active")]
    pub suppress_inject_when_active: bool,
    /// Window (seconds) of recent tool-call activity that counts as
    /// "actively turning" for the purposes of `suppress_inject_when_active`.
    /// If `bashes > 0` was last observed within this many seconds, the
    /// watcher-down INJECT is suppressed. Default: 30.
    #[serde(default = "default_active_window_secs")]
    pub active_window_secs: u64,
    /// Per-watcher CAP (seconds) on the active-turn suppression of the
    /// watcher-down inject. `suppress_inject_when_active` drops the in-pane
    /// preemption while the main loop is actively turning, on the theory the
    /// out-of-band claude-event still reaches the operator. But during a
    /// long sustained active-turn stretch that suppression can persist
    /// indefinitely — a real incident (2026-08-12): `botchat-wait` (the
    /// operator comms channel) stayed down ~6 min with the inject suppressed
    /// the whole time, so the operator's messages never reached the session
    /// and he had to escalate manually.
    ///
    /// Once a watcher has been CONTINUOUSLY down (`WatcherState.down_since`)
    /// at least this many seconds, the active-turn suppression is OVERRIDDEN
    /// and the inject is FORCED even mid-turn — a comms watcher down this long
    /// outweighs not interrupting an active turn. This is a PER-WATCHER bound,
    /// deliberately INDEPENDENT of the shared `[suppression]` window backstop
    /// (`max_suppression_window_secs`), which is tuned very high (86400) to
    /// tolerate the chronically-flapping surface-and-exit event consumer and
    /// therefore no longer bounds the honest watcher-down case. The forced
    /// inject is still throttled by `inject_cooldown`, so a genuinely-dead
    /// watcher re-injects at most once per cooldown window (no storm). 0
    /// disables the cap (legacy: rely solely on the shared window backstop).
    /// Default: 180 (3 min).
    #[serde(default = "default_watcher_max_suppress_secs")]
    pub max_suppress_secs: u64,
    /// Grace period (seconds) after `last_seen_running` during which a
    /// missing watcher is NOT counted toward `consecutive_missing`. Short-
    /// lived watchers (e.g. a `*-wait` watcher that exits when an event
    /// arrives) have a natural gap between exit and the main loop's
    /// restart, so we
    /// avoid firing spurious "watcher missing" alerts every time a message
    /// arrives. Default: 90 seconds. Lowered to 0 in e2e tests so a freshly
    /// killed watcher fires within the inject_threshold window.
    #[serde(default = "default_watcher_grace_secs")]
    pub grace_secs: u64,
    /// Quiet path (PR #48): emit a `watcher-down` claude-event after this
    /// many consecutive missing checks. Set lower than `inject_threshold`
    /// so the quiet path runs first; the heavyweight tmux-inject is the
    /// fallback. Default: 3 (~30s at 10s interval).
    #[serde(default = "default_watcher_event_threshold")]
    pub event_threshold: u32,
    /// Grace period (seconds) after a `watcher-down` event has been emitted
    /// during which the tmux-inject path is suppressed. If the watcher is
    /// still down after this many seconds, fall through to the inject path
    /// as a fallback. Default: 60.
    #[serde(default = "default_watcher_event_grace_secs")]
    pub event_grace_secs: u64,
    /// Path to the `claude-event` CLI used by the quiet path. Defaults to
    /// `claude-event` (resolved via $PATH). Override for tests or non-standard
    /// installs.
    #[serde(default = "default_watcher_event_command")]
    pub event_command: String,
    /// The watcher name that consumes claude-events. If THIS watcher goes
    /// down, the quiet path is useless (no consumer) and we fall straight
    /// through to the tmux-inject path. Default: "claude-event-watch".
    #[serde(default = "default_watcher_event_consumer_name")]
    pub event_consumer_watcher_name: String,
    /// Grace window (seconds) for the `watcher-status --unhealthy-only`
    /// health predicate (the one the obligations gate consults on every
    /// tool call). A watcher that has been DOWN for FEWER than this many
    /// seconds is NOT reported as unhealthy by `--unhealthy-only`, so the
    /// `watchers_healthy` obligation does not trip.
    ///
    /// Rationale: the one-shot waiters (`signal-wait-dm`, `signal-wait-group`,
    /// `claude-event-watch`) legitimately print-and-exit for a brief instant
    /// every time they surface an event; the main loop restarts them
    /// immediately afterward. During that instant a naive instantaneous
    /// health check reads DOWN and trips the gate. With a constant event
    /// stream the gate would be DOWN almost continuously, cancelling whole
    /// batches of unrelated tool calls. Only a SUSTAINED outage (DOWN longer
    /// than this window) is a real failure worth gating on.
    ///
    /// The DOWN-since timestamp is tracked in the daemon state file
    /// (`general.state_file`) and is per-watcher; a watcher returning to
    /// health (DOWN -> ok) resets its timer so a later brief blip gets a
    /// fresh grace window. DUPLICATE is NOT graced — duplicate
    /// pollers/supervisors are a persistent state-cleanliness bug, not a
    /// transient print-and-exit, so they surface immediately.
    ///
    /// Default: 30 seconds. Set to 0 to disable the grace window entirely
    /// (every instantaneous DOWN trips the gate, the pre-grace behaviour).
    #[serde(default = "default_watcher_health_grace_secs")]
    pub health_grace_secs: u64,
    /// Clean-exit grace (seconds) for block-print-exit watchers. A watcher
    /// that follows the fire-and-exit contract (blocks, prints its pending
    /// batch, then `exit 0`) writes a `<name>.exit` marker immediately before
    /// that deliberate exit. When such a marker is FRESHER than the watcher's
    /// pidfile (proof the CURRENTLY-recorded instance exited cleanly, not a
    /// previous one) AND younger than this window, the daemon treats the
    /// watcher as "cleanly exited, restart pending on a live main loop" and
    /// does NOT count a miss -- eliminating the `WATCHER(S) DOWN` flapping that
    /// occurred whenever the (alive but busy) main loop took longer than
    /// `grace_secs` to restart the watcher after a delivery.
    ///
    /// Genuine-down detection is preserved: a CRASH writes no fresh marker, so
    /// the marker stays OLDER than the freshly-rewritten pidfile and DOWN fires
    /// normally; a DEAD SESSION's marker ages past this window (and the
    /// heartbeat-stale / dead_process monitors independently catch a dead
    /// session), so a watcher that stays down is still surfaced.
    ///
    /// Default: 600s (10 min), aligned with the heartbeat-stale window so a
    /// genuinely dead session is caught by heartbeat-stale at ~the same time.
    /// Set to 0 to disable (pure `grace_secs`-only behaviour).
    #[serde(default = "default_watcher_clean_exit_grace_secs")]
    pub clean_exit_grace_secs: u64,
    /// ARMING grace (seconds) for `mode=monitor` watchers. `watcher-ctl run
    /// <name>` does not exec a monitor-mode watcher: it prints the Monitor-tool
    /// command for the main loop to arm and records the request in
    /// `<pid_dir>/<name>.monitor-intent`. Between that print and the Monitor
    /// actually going live (its pidfile showing a live pid) the watcher has no
    /// process, so a naive liveness check reads DOWN -- which trips the
    /// `watchers_healthy` obligation gate and the daemon's WATCHER(S) DOWN
    /// path in the very gap where the loop is doing the right thing. For
    /// this many seconds after a FRESH intent (one not superseded by a
    /// runtime file written since), `watcher-ctl status` / the daemon's
    /// watcher_monitor treat the watcher as `ARMING` (healthy-pending): not
    /// DOWN, not counted as a miss. A live pidfile flips it to `ok`; past
    /// the window with no live pid it is `DOWN` again (re-ARM footer).
    ///
    /// Override per process with `$CLAUDE_WATCH_MONITOR_ARMING_GRACE_SECS`
    /// (the one-shot `watcher-status` CLI honours it; tests use it). Default:
    /// 120s. 0 disables (an un-armed monitor reads DOWN immediately).
    #[serde(default = "default_watcher_monitor_arming_grace_secs")]
    pub monitor_arming_grace_secs: u64,
}

/// Code default for `[watcher_monitor].monitor_arming_grace_secs`.
pub const DEFAULT_MONITOR_ARMING_GRACE_SECS: u64 = 120;

fn default_watcher_monitor_arming_grace_secs() -> u64 {
    DEFAULT_MONITOR_ARMING_GRACE_SECS
}

fn default_watcher_inject_threshold() -> u32 {
    6
}

fn default_watcher_inject_cooldown() -> u64 {
    // KNOB #3 (watcher-down injection cadence), 2026-06-24: 150 -> 300.
    // Mirrors config.toml. Once a watcher-down inject has fired, re-nagging
    // the loop more often than ~5min was the most disruptive part of the
    // storm; this throttles RE-FIRE, not initial detection (inject_threshold).
    300
}

fn default_watcher_grace_secs() -> u64 {
    // KNOB #1 (grace before WATCHER(S) DOWN alert), 2026-06-24: 90 -> 180.
    // Mirrors config.toml. The block-print-exit watcher cycle (debounce up to
    // ~120s + read + restart) must not begin accruing consecutive_missing, so
    // a missing watcher is uncounted for its first 180s after last_seen_running.
    180
}

fn default_suppress_inject_when_active() -> bool {
    true
}

fn default_active_window_secs() -> u64 {
    30
}

fn default_watcher_max_suppress_secs() -> u64 {
    // 3 min. An actively-turning main loop may legitimately defer a
    // watcher-down inject briefly (the out-of-band claude-event still fires),
    // but a comms watcher (e.g. botchat-wait) continuously down longer than
    // this MUST surface even mid-turn — Andrew: "make it not work for more
    // than 3 min at a time". Independent of the shared [suppression] window
    // backstop, which is tuned very high to tolerate the flapping consumer.
    180
}

fn default_watcher_event_threshold() -> u32 {
    3
}

fn default_watcher_event_grace_secs() -> u64 {
    60
}

fn default_watcher_event_command() -> String {
    "claude-event".to_string()
}

fn default_watcher_event_consumer_name() -> String {
    "claude-event-watch".to_string()
}

fn default_watcher_health_grace_secs() -> u64 {
    // KNOB #1 (grace), 2026-06-24: 30 -> 180. Mirrors config.toml. The
    // obligations health gate (`watcher-status --unhealthy-only`) must not trip
    // on the brief print-and-exit blip during the read/restart cycle, which was
    // cancelling whole batches of unrelated tool calls. Only a SUSTAINED outage
    // (> 3min) is a real failure worth gating on.
    180
}

fn default_watcher_clean_exit_grace_secs() -> u64 {
    // KNOB #5 (clean-exit grace for block-print-exit watchers). A watcher that
    // delivered its batch and exited 0 leaves a `<name>.exit` marker; while
    // that marker is fresher than the pidfile and younger than this window the
    // daemon does not count a miss (restart is pending on the live main loop).
    // 600s absorbs a busy-but-alive loop's restart latency and aligns with the
    // heartbeat-stale window so a genuinely dead session is still caught.
    600
}

/// Recovery for "the whole main-loop session vanished" (the tmux server was
/// killed, the pane was destroyed, or a bare shell squats on the session name).
/// `[dead_process]` only fires while a pane with the Claude status bar still
/// exists; when the session itself is gone the status read is `None` and
/// nothing relaunched Claude (incident 2026-12-14: a stray `pkill -f x` from a
/// sub-agent killed the tmux server and the console container's
/// `new-session -A` then created an empty session of the same name).
#[derive(Debug, Deserialize, Clone)]
pub struct DeadSessionConfig {
    /// Default false: opt in per host.
    #[serde(default)]
    pub enabled: bool,
    /// Seconds the main loop must be continuously gone before relaunching.
    /// Must exceed a planned restart (self-clear, auto-update, `dashboard`
    /// re-create) so those are never raced. Default: 120.
    #[serde(default = "default_dead_session_grace_secs")]
    pub grace_secs: u64,
    /// Minimum seconds between two recoveries. Default: 600.
    #[serde(default = "default_dead_session_cooldown_secs")]
    pub cooldown_secs: u64,
}

fn default_dead_session_grace_secs() -> u64 {
    120
}

fn default_dead_session_cooldown_secs() -> u64 {
    600
}

impl Default for DeadSessionConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            grace_secs: default_dead_session_grace_secs(),
            cooldown_secs: default_dead_session_cooldown_secs(),
        }
    }
}

#[derive(Debug, Deserialize, Clone)]
pub struct AutoUpdateConfig {
    #[serde(default)]
    pub enabled: bool,
    /// Minute of hour (0-59) to check for updates (default: 10)
    #[serde(default = "default_check_minute")]
    pub check_minute: u32,
    /// Minimum hours between update attempts (default: 1)
    #[serde(default = "default_cooldown_hours")]
    pub cooldown_hours: u64,
    /// Resume prompt injected after update restart
    #[serde(default = "default_update_resume_prompt")]
    pub resume_prompt: String,
    /// Command + argv used to RELAUNCH Claude after an auto-update, INSTEAD
    /// of the interactive `/exit` + shell-inject flow.
    ///
    /// Default: `[]` (empty) — the HOST / non-containerized deployment (GB)
    /// keeps the proven `/exit` → wait-for-exit → shell-inject relaunch path
    /// unchanged.
    ///
    /// Container deployments set this to `["cwsr", "--no-upgrade"]` so the
    /// relaunch goes through `cwsr`'s clean `tmux respawn-pane -k` (the same
    /// mechanism the crash-recovery fallback in `run_auto_update` already
    /// uses). This AVOIDS the in-container `/exit` WEDGE: Claude Code 2.1.x
    /// renders a "Background work is running" confirmation on the interactive
    /// `/exit` flow whenever background tasks are running (our sessions always
    /// have backgrounded watchers), and the subsequent shell-injected
    /// `bash <relaunch_script>` one-liner is fragile (tmpfs-wiped script,
    /// dangling `~/.local/bin/claude` during a `claude install` download
    /// window) — historically cascading into "Claude Code crashed —
    /// auto-restarting" alert storms and eventual container recreates. cwsr
    /// respawns the pane directly (no `/exit`, no dialog, no shell-inject) and
    /// reconstructs the correct claude argv from the entrypoint env vars.
    #[serde(default = "default_auto_update_relaunch_command")]
    pub relaunch_command: Vec<String>,
}

impl Default for AutoUpdateConfig {
    fn default() -> Self {
        Self {
            enabled: false,
            check_minute: default_check_minute(),
            cooldown_hours: default_cooldown_hours(),
            resume_prompt: default_update_resume_prompt(),
            relaunch_command: default_auto_update_relaunch_command(),
        }
    }
}

#[derive(Debug, Deserialize, Clone)]
pub struct ReauthConfig {
    #[serde(default = "default_reauth_enabled")]
    pub enabled: bool,
    /// Interval between repeated reauth alerts in seconds (default: 10800 = 3 hours)
    #[serde(default = "default_reauth_alert_interval")]
    pub alert_interval_seconds: u64,

    /// Drive `self-login` automatically when Claude Code prints its in-TUI
    /// "Please run /login · API Error: 401 OAuth access token has expired"
    /// banner AND the credential store agrees the access token is dead.
    ///
    /// A sibling of `expiry_auto_self_login`, kept separate because the two
    /// interrupt different things. The proactive knob interrupts a WORKING
    /// session days before anything breaks, which is a judgement call; this
    /// one acts on a session that has ALREADY stopped being able to make API
    /// calls, where the only alternative is a human typing `/login`. Default
    /// on. The same retry / attempt / abandon bounds apply. When off, the
    /// banner still raises the high-priority reauth alert — it is never
    /// silent.
    #[serde(default = "default_auth_error_auto_self_login")]
    pub auth_error_auto_self_login: bool,

    // --- Proactive expiry (the `[reauth]` section's second, forward-looking
    // half). The fields above react to credentials that are ALREADY dead; the
    // ones below act on Claude Code's warning that they are about to be.
    /// Watch for the proactive "your login expires in N days" warning at all.
    /// Turning this off leaves the reactive 401 path untouched.
    #[serde(default = "default_expiry_watch_enabled")]
    pub expiry_watch_enabled: bool,

    /// Drive `self-login` automatically when the warning is corroborated,
    /// instead of only alerting.
    ///
    /// AUTO-FIRE IS INTRUSIVE BY NATURE, AND IT CANNOT FINISH ON ITS OWN.
    /// `/login` opens a modal that swallows the session's keystrokes, and the
    /// only thing that closes it is an authorization code a PERSON has to
    /// fetch from a signed-in browser and hand back via `self-login code
    /// <CODE>`. Nothing in this crate can obtain that code, so what this
    /// setting buys is the URL arriving BEFORE the credentials lapse rather
    /// than after — the operator still completes the login. Until they do the
    /// loop is stopped, and `self_login_abandon_seconds` is what bounds that.
    #[serde(default = "default_expiry_auto_self_login")]
    pub expiry_auto_self_login: bool,

    /// Auto-fire only once the warning is down to this many days. Claude Code
    /// itself starts SHOWING the warning three days out but only starts
    /// nagging about it inside one day, and one day is the right side of that
    /// line to interrupt a working session on.
    #[serde(default = "default_expiry_auto_days")]
    pub expiry_auto_days: u32,

    /// Hard-cap lead time, in hours (default: 48; 0 disables). Fire the
    /// login flow once the credential store's `refreshTokenExpiresAt` is this
    /// close, instead of waiting for Claude Code's own on-screen warning (which
    /// only nags inside the last day, leaving no room for the operator to be
    /// asleep). Only a refresh token whose expiry has NOT moved for
    /// `expiry_hardcap_stable_hours` qualifies: a short-lived rolling token
    /// re-stamps its expiry constantly and would otherwise look "close" forever.
    #[serde(default = "default_expiry_lead_hours")]
    pub expiry_lead_hours: u32,

    /// Inside the lead window, wait for the main pane to be idle (a quiet
    /// moment) before opening the modal. Once the expiry is this many hours
    /// away or closer (default: 26, i.e. still more than a day of margin) fire
    /// regardless of idleness. Must stay above 24 to honour the minimum lead.
    #[serde(default = "default_expiry_force_hours")]
    pub expiry_force_hours: u32,

    /// How long `refreshTokenExpiresAt` must sit unchanged before it is
    /// believed to be a hard cap rather than a rolling expiry (default: 12).
    #[serde(default = "default_expiry_hardcap_stable_hours")]
    pub expiry_hardcap_stable_hours: u32,

    /// Minimum gap between auto-fire attempts (default: 3600 = 1 hour). The
    /// warning persists for days, so without this a poller re-fires every
    /// cycle.
    #[serde(default = "default_self_login_retry_seconds")]
    pub self_login_retry_seconds: u64,

    /// Give up after this many auto-fire attempts in one expiry window
    /// (default: 6). Resets when the credentials are renewed. Failing loudly
    /// is right; failing every hour forever is not.
    #[serde(default = "default_self_login_max_attempts")]
    pub self_login_max_attempts: u32,

    /// Escape out of an unconsumed login dialog after this many seconds
    /// (default: 1800 = 30 minutes), handing the session back. This is the
    /// answer to "auto-fire ran at 3am and nobody pasted the code": the OAuth
    /// link has a short life of its own, so parking the loop in a modal until
    /// morning buys nothing and costs everything. 0 disables the watchdog and
    /// leaves the dialog up indefinitely.
    #[serde(default = "default_self_login_abandon_seconds")]
    pub self_login_abandon_seconds: u64,

    /// Let the credential store TRIGGER the expiry path on its own, rather
    /// than only corroborating a warning seen on the pane.
    ///
    /// Off by default, and the reason is measured rather than theoretical. A
    /// refresh token can be short-lived and rolling — on one live host, under
    /// five hours, renewed silently long before it lapses. Against a
    /// three-day warning window that credential classifies as "expiring in 1
    /// day" permanently, so a store-driven trigger would fire forever on a
    /// session that is in no trouble at all. The pane warning does not have
    /// that failure mode: Claude Code renders it a bounded number of times,
    /// not continuously.
    ///
    /// Turn it on where the refresh token's lifetime is known to be long
    /// relative to the warning window. The cost of leaving it off is the one
    /// stated above the `expiry_watch_enabled` docs: the transient form of
    /// the warning can be missed between polls.
    #[serde(default)]
    pub expiry_from_credentials: bool,

    /// Path to Claude Code's OAuth credential store, which is what the pane
    /// warning is corroborated against. Empty = `$HOME/.claude/.credentials.json`.
    #[serde(default)]
    pub credentials_file: String,

    /// Command used to drive the login flow. Overridable so a deployment that
    /// installs the script elsewhere does not have to patch the binary.
    #[serde(default = "default_self_login_command")]
    pub self_login_command: String,
}

impl Default for ReauthConfig {
    fn default() -> Self {
        Self {
            enabled: default_reauth_enabled(),
            alert_interval_seconds: default_reauth_alert_interval(),
            auth_error_auto_self_login: default_auth_error_auto_self_login(),
            expiry_watch_enabled: default_expiry_watch_enabled(),
            expiry_auto_self_login: default_expiry_auto_self_login(),
            expiry_auto_days: default_expiry_auto_days(),
            expiry_lead_hours: default_expiry_lead_hours(),
            expiry_force_hours: default_expiry_force_hours(),
            expiry_hardcap_stable_hours: default_expiry_hardcap_stable_hours(),
            self_login_retry_seconds: default_self_login_retry_seconds(),
            self_login_max_attempts: default_self_login_max_attempts(),
            self_login_abandon_seconds: default_self_login_abandon_seconds(),
            expiry_from_credentials: false,
            credentials_file: String::new(),
            self_login_command: default_self_login_command(),
        }
    }
}

/// Auto-demote the main loop's model when the account is out of usage credits
/// for the model it is running.
///
/// Built as a sibling of `[reauth]`'s reactive 401 path, because it is the same
/// shape of problem: a sentence on a live pane, believable only when something
/// off-screen agrees, acted on by one bounded injection, and never silent.
/// What differs is the failure — credentials are fine here, the process is
/// fine, the TUI is intact, and the session simply cannot produce a turn.
#[derive(Debug, Deserialize, Clone)]
pub struct CreditExhaustionConfig {
    /// Watch for the exhaustion message at all. Off leaves everything else
    /// untouched.
    #[serde(default = "default_credit_enabled")]
    pub enabled: bool,

    /// Inject `/model <target_model>`, instead of only alerting.
    ///
    /// Default on, matching `auth_error_auto_self_login`, and for the same
    /// reason: this acts on a session that has ALREADY stopped being able to
    /// do anything, where the only alternative is a human noticing and typing
    /// the command. Off keeps the detection and the alert.
    #[serde(default = "default_credit_auto_demote")]
    pub auto_demote: bool,

    /// The model to demote TO — a model id `/model` accepts.
    ///
    /// Configurable because the right fallback is a deployment's own call, and
    /// because this is the ONE place the target is written down: the injection
    /// path takes it from here rather than hardcoding a literal.
    #[serde(default = "default_credit_target_model")]
    pub target_model: String,

    /// How many distinct credit-exhaustion turn failures the transcript must
    /// hold before the demotion fires. **2 by default: the failure has to
    /// REPEAT.** One failed turn can be a transient 429 that the next attempt
    /// sails through; a second one across consecutive turns is the account
    /// being out of credits. Values below 1 are treated as 1.
    #[serde(default = "default_credit_min_failures")]
    pub min_failures: u32,

    /// How recent a transcript failure has to be to count, in seconds.
    ///
    /// This is what stops an exhaustion that was ALREADY handled — its records
    /// still sitting in the transcript tail, its message still on the scrolled
    /// pane — from triggering a second demotion. Default 900 (15 minutes).
    #[serde(default = "default_credit_window_seconds")]
    pub recent_window_seconds: i64,

    /// Minimum gap between demotion attempts, in seconds (default 300). The
    /// message persists on the pane, so without this a ten-second poll
    /// re-injects `/model` all day.
    #[serde(default = "default_credit_retry_seconds")]
    pub retry_seconds: u64,

    /// Attempts allowed in one exhaustion window (default 2). The window
    /// closes — and the budget resets — only when the exhaustion stops being
    /// observed. Resetting the budget is NOT a promotion: see
    /// `policy::decide_credit_action`.
    #[serde(default = "default_credit_max_attempts")]
    pub max_attempts: u32,

    /// How long an injected `/model` is given to take effect before another
    /// attempt may be considered, in seconds (default 60). `/model` can open a
    /// picker, and a second injection while the first is still on screen types
    /// into that picker.
    #[serde(default = "default_credit_settle_seconds")]
    pub settle_seconds: u64,

    /// Interval between repeated alerts, in seconds. Same default as
    /// `[reauth]`'s (10800 = 3 hours).
    #[serde(default = "default_reauth_alert_interval")]
    pub alert_interval_seconds: u64,

    /// Answer Claude Code's `/model` confirmation dialog, which is what makes
    /// the demotion actually take effect.
    ///
    /// Typing `/model <id>` opens a "Switch model?" confirmation and WAITS on
    /// it; with nothing answering, the session stays on the model that ran out
    /// (operator-observed, 2026-09-20). Default on. Off keeps the injection
    /// and leaves the dialog for a human — in which case the notification says
    /// the switch is unconfirmed, because it is.
    #[serde(default = "default_credit_answer_switch_dialog")]
    pub answer_switch_dialog: bool,

    /// Seconds allowed for the confirmation dialog to appear, and again for it
    /// to be answered and go away (default 20 each). A budget, not a timer:
    /// the daemon stops pressing keys when it expires and reports the switch
    /// as unconfirmed rather than assuming it worked.
    #[serde(default = "default_credit_switch_dialog_wait_secs")]
    pub switch_dialog_wait_secs: u64,

    /// Claude Code's transcript root, which the pane message is corroborated
    /// against. Empty = `$HOME/.claude/projects`. Mirrors
    /// `ReauthConfig::credentials_file`: an unreadable tree is UNKNOWN, not a
    /// negative — the daemon alerts and says the sighting stands alone, and it
    /// never demotes on UNKNOWN.
    #[serde(default)]
    pub transcripts_dir: String,
}

impl Default for CreditExhaustionConfig {
    fn default() -> Self {
        Self {
            enabled: default_credit_enabled(),
            auto_demote: default_credit_auto_demote(),
            target_model: default_credit_target_model(),
            min_failures: default_credit_min_failures(),
            recent_window_seconds: default_credit_window_seconds(),
            retry_seconds: default_credit_retry_seconds(),
            max_attempts: default_credit_max_attempts(),
            settle_seconds: default_credit_settle_seconds(),
            alert_interval_seconds: default_reauth_alert_interval(),
            answer_switch_dialog: default_credit_answer_switch_dialog(),
            switch_dialog_wait_secs: default_credit_switch_dialog_wait_secs(),
            transcripts_dir: String::new(),
        }
    }
}

fn default_credit_enabled() -> bool {
    true
}

fn default_credit_auto_demote() -> bool {
    true
}

fn default_credit_target_model() -> String {
    "claude-opus-5[1m]".to_string()
}

fn default_credit_answer_switch_dialog() -> bool {
    true
}

fn default_credit_switch_dialog_wait_secs() -> u64 {
    20
}

fn default_credit_min_failures() -> u32 {
    2
}

fn default_credit_window_seconds() -> i64 {
    900 // 15 minutes
}

fn default_credit_retry_seconds() -> u64 {
    300
}

fn default_credit_max_attempts() -> u32 {
    2
}

fn default_credit_settle_seconds() -> u64 {
    60
}

fn default_reauth_enabled() -> bool {
    true
}

fn default_reauth_alert_interval() -> u64 {
    10800 // 3 hours
}

fn default_auth_error_auto_self_login() -> bool {
    true
}

fn default_expiry_watch_enabled() -> bool {
    true
}

fn default_expiry_auto_self_login() -> bool {
    true
}

fn default_expiry_auto_days() -> u32 {
    1
}

fn default_expiry_lead_hours() -> u32 {
    48
}

fn default_expiry_force_hours() -> u32 {
    26
}

fn default_expiry_hardcap_stable_hours() -> u32 {
    12
}

fn default_self_login_retry_seconds() -> u64 {
    3600 // 1 hour
}

fn default_self_login_max_attempts() -> u32 {
    6
}

fn default_self_login_abandon_seconds() -> u64 {
    1800 // 30 minutes
}

fn default_self_login_command() -> String {
    "self-login".to_string()
}

#[derive(Debug, Deserialize, Clone)]
pub struct TaskWatchConfig {
    #[serde(default = "default_tw_enabled")]
    pub enabled: bool,
    #[serde(default = "default_tw_session")]
    pub session: String,
    #[serde(default = "default_tw_poll_interval")]
    pub poll_interval: u64,
    #[serde(default = "default_tw_done_delay")]
    pub done_delay: u64,
    #[serde(default = "default_tw_agent_done_delay")]
    pub agent_done_delay: u64,
    #[serde(default = "default_tw_max_panes")]
    pub max_panes: usize,
    #[serde(default)]
    pub show_all: bool,
    /// Override tasks directory for testing (bypasses find_tasks_dir discovery).
    #[serde(skip)]
    pub tasks_dir_override: Option<std::path::PathBuf>,
}

impl Default for TaskWatchConfig {
    fn default() -> Self {
        Self {
            enabled: default_tw_enabled(),
            session: default_tw_session(),
            poll_interval: default_tw_poll_interval(),
            done_delay: default_tw_done_delay(),
            agent_done_delay: default_tw_agent_done_delay(),
            max_panes: default_tw_max_panes(),
            show_all: false,
            tasks_dir_override: None,
        }
    }
}

fn default_tw_enabled() -> bool {
    false
}

fn default_tw_session() -> String {
    "tasks".to_string()
}

fn default_tw_poll_interval() -> u64 {
    5
}

fn default_tw_done_delay() -> u64 {
    10
}

fn default_tw_agent_done_delay() -> u64 {
    120
}

fn default_tw_max_panes() -> usize {
    20
}

fn default_check_minute() -> u32 {
    10
}

fn default_cooldown_hours() -> u64 {
    1
}

fn default_auto_update_relaunch_command() -> Vec<String> {
    // Empty by default: the HOST (non-containerized, GB) deployment keeps the
    // proven interactive `/exit` + shell-inject relaunch path. Container
    // deployments set this to `["cwsr", "--no-upgrade"]` in their config.toml
    // to relaunch via `tmux respawn-pane -k` and dodge the `/exit` wedge.
    Vec::new()
}

fn default_update_resume_prompt() -> String {
    // Post-restart injection: bare "resume" wasn't enough — after a
    // claude-watch auto-update restart, any subagent that was running
    // at /exit time is orphaned (its tmux pane is gone, its
    // `claude-watch active-agents` entry is stale), but its queue item
    // is still marked running and its PR (if any) is still open. The
    // main loop has to discover those orphans before resuming normal
    // dispatch, or in-flight PR-shipping work sits unmerged until
    // something external (WorkQueueOrphaned alert, Andrew) flags it.
    //
    // This prompt directs the main loop to: (1) run its normal
    // session-resume entry, (2) audit `session-task queue list` for
    // running items, (3) for each orphaned repo-scope item recover
    // via PR-state probe (green CI → merge agent; no PR → abandon),
    // (4) leave workload:* items alone (they survive restarts by
    // design), then (5) resume normal dispatch. Single line so
    // tmux-inject's vim-mode dd/i pipeline handles it atomically.
    //
    // 2026-06-02: leads with an explicit "You have ALREADY been
    // restarted — do NOT restart again" preamble. The bare word
    // "resume" / "post-restart recovery" read ambiguously to the main
    // loop: it could not tell whether claude-watch was telling it a
    // restart had ALREADY happened (continue) or ASKING it to restart
    // (act). The injection only ever fires AFTER the restart completes,
    // so the preamble states that unambiguously. Note `session-resume
    // restart` is a CLI command name (the recovery entry point), not an
    // instruction to perform another restart.
    //
    // 2026-05-15: q-6477 PR #203 sat green-and-unmerged for ~30 min
    // post-restart until WorkQueueOrphaned fired; this prompt makes
    // that recovery deterministic instead of alert-driven.
    "You have ALREADY been restarted — this message was injected by claude-watch AFTER the restart completed, so do NOT restart again. Begin post-restart recovery: run `session-resume restart`, then for each `session-task queue list` running item whose agent is missing from `claude-watch active-agents` and scope is repo:* (NOT workload:* — workloads survive restart): probe PR state — open PR + green CI → spawn a merge-and-redeploy recovery agent (pass PR # + queue id); open PR + CI in-progress → spawn a CI-watch recovery agent; no PR → `session-task queue abandon <id> --confirmed-dead --reason 'agent orphaned across restart'` (--confirmed-dead because the restart demonstrably killed in-process agents; a bare abandon quarantines instead, holding the scope). Then resume normal dispatch.".to_string()
}

#[derive(Debug, Deserialize, Clone)]
pub struct ContextMonitorConfig {
    pub enabled: bool,
    /// Token percentage threshold (legacy fallback, ignored if threshold_margin is set)
    #[serde(default = "default_threshold_percent")]
    pub threshold_percent: u64,
    /// Fixed token margin from max_context_tokens at which to trigger (e.g., 30000 = trigger at max - 30K)
    /// When set, overrides threshold_percent.
    #[serde(default)]
    pub threshold_margin: Option<u64>,
    /// Compact remaining % at which to trigger (primary trigger)
    pub compact_trigger_percent: u32,
    /// Grace period before forced self-clear (seconds)
    pub grace_period: u64,
    /// Minimum interval between context clear triggers (seconds)
    pub cooldown: u64,
    /// Detect "Context limit reached" / "Request rejected (429)" banners in the
    /// pane and run `self-clear` immediately, without waiting for the agent to
    /// cooperate. This is the recovery path for when the agent is too wedged
    /// to run any tool call (and so the normal compact-prep checklist can't
    /// fire). Defaults to enabled.
    #[serde(default = "default_wedged_detection_enabled")]
    pub wedged_detection_enabled: bool,
    /// Number of consecutive check cycles a wedged pattern must be observed
    /// before claude-watch runs `self-clear`. Avoids tripping on stale chat
    /// history references to the strings. At a 10s general interval, the
    /// default of 3 corresponds to ~30s of sustained wedge.
    #[serde(default = "default_wedged_consecutive")]
    pub wedged_consecutive: u32,
    /// Cooldown in seconds between wedged-triggered self-clears. Prevents
    /// rapid retriggering if /clear takes a moment to land.
    #[serde(default = "default_wedged_cooldown")]
    pub wedged_cooldown: u64,
    /// Hard arm-to-fire deadline (seconds) for the two-phase context-low
    /// obligation. The normal escalation gate ALSO requires zero live
    /// subagents, on the theory that interrupting would kill healthy
    /// in-flight work. That theory inverts at the context wall: a main loop
    /// that is about to hit (or has hit) the hard context limit cannot make
    /// progress OR usefully supervise its subagents, and on a busy dispatcher
    /// the subagent count is essentially never zero — so the obligation stays
    /// ARMED forever and the auto-clear never fires. Once the obligation has
    /// been armed this long, escalate regardless of the subagent count.
    /// `0` disables the deadline (legacy behaviour: wait indefinitely for a
    /// quiet moment). Default: 300 (5 min).
    #[serde(default = "default_context_max_armed_secs")]
    pub max_armed_secs: u64,
    /// Detect DEGENERATE OUTPUT — the model stuck in a long-context degenerate
    /// generation loop, spewing the same short token/line over and over (the
    /// "court court court…" filler pattern). This is a corruption signal that no
    /// banner detector and no context-percentage heuristic catches, so it is its
    /// own `WedgedReason` flowing through the same immediate-self-clear recovery
    /// as the context-limit / rate-limit wedges. Defaults to enabled — it is the
    /// single most reliable corruption signal (repeated filler is unambiguous).
    /// See `tmux::check_lines_for_degenerate_output`.
    #[serde(default = "default_degen_detection_enabled")]
    pub degen_detection_enabled: bool,
    /// Minimum number of CONSECUTIVE identical short lines (or consecutive
    /// repeats of one short token within a line) required before the pane is
    /// classified as degenerate. Default 6: high enough that no legitimate output
    /// (a duplicated log line, a short repeated status) trips it, low enough that
    /// a genuine spew loop is caught within a few lines. Combined with
    /// `wedged_consecutive` cycles of gating in the recovery path, a false fire
    /// requires the SAME degenerate frame to persist across multiple polls.
    #[serde(default = "default_degen_min_repeats")]
    pub degen_min_repeats: u32,
    /// Maximum character length of a repeated LINE that still counts toward the
    /// degenerate signature. Filler spew is short; legitimately-repeated
    /// substantive content (a wrapped paragraph, a stack frame) is long and is
    /// deliberately exempted. Default 80.
    #[serde(default = "default_degen_max_line_len")]
    pub degen_max_line_len: u32,
    /// Maximum character length of a repeated TOKEN that still counts toward the
    /// intra-line degenerate signature (`court court court…`). Default 24.
    #[serde(default = "default_degen_max_token_len")]
    pub degen_max_token_len: u32,
}

fn default_context_max_armed_secs() -> u64 {
    300
}

fn default_degen_detection_enabled() -> bool {
    true
}

fn default_degen_min_repeats() -> u32 {
    6
}

fn default_degen_max_line_len() -> u32 {
    80
}

fn default_degen_max_token_len() -> u32 {
    24
}

fn default_wedged_detection_enabled() -> bool {
    true
}

fn default_wedged_consecutive() -> u32 {
    3
}

fn default_wedged_cooldown() -> u64 {
    300 // 5 minutes
}

fn default_threshold_percent() -> u64 {
    75
}

/// Detection + corrective-nudge tuning for the malformed-tool-call guardrail.
///
/// Incident (2026-06-17): the managed Claude Code session repeatedly emitted
/// MALFORMED tool calls — a stray literal text prefix followed by raw,
/// NON-namespaced `<invoke ...>` / `<parameter ...>` tags instead of a
/// well-formed namespaced tool call. The harness did not execute the call;
/// it rendered as plain assistant text, so the INTENDED action (almost always
/// a `watcher-ctl run claude-event-watch`, a `signal-send`, or a heartbeat
/// `touch`) silently never ran. Sustained, this stranded one-shot watchers
/// DOWN, drove the heartbeat stale, and produced hours of
/// failure / heartbeat-stale / watcher-down alert storms.
///
/// Enforcement is ESCALATING. A malformed tool call renders as assistant TEXT
/// and never reaches a PreToolUse hook, so claude-watch CANNOT pre-empt the
/// (non-)execution — there is no true pre-execution block available at this
/// layer (see the module docs / PR description for the enforcement ceiling).
/// The strongest feasible enforcement is therefore a relentless, escalating
/// tmux-inject that halts forward progress until a clean call is observed:
///
///   * Phase 1 (soft nudge) — after `consecutive` observations, inject the
///     short corrective `nudge`, cooldown-gated by `cooldown`.
///   * Phase 2 (hard block) — if the malform PERSISTS for `escalate_after`
///     additional nudges without clearing, switch to the forceful
///     `hard_block_nudge` and DROP the cooldown: re-interrupt and re-inject on
///     EVERY check cycle until a clean turn is observed. This is the closest
///     claude-watch's architecture gets to "halt forward progress" — the loop
///     cannot make headway on a wedged malform because every cycle interrupts.
///
/// Remediation steer: a ONE-OFF malform is fine to fix by re-emitting the same
/// action cleanly (phase-1 nudge). But a RECURRING malform means the render
/// state is stuck — blindly re-emitting the same action in that state just
/// reproduces it. So the phase-1 nudge mentions, and the phase-2 hard block
/// directs, `/clear` to RESET the rendering state rather than retry forever.
///
/// `override_marker` is a manual false-positive escape hatch (mirrors the
/// AskUserQuestion-allowed marker): when the file exists, detection is
/// suppressed. The structural (AST) detector + code-fence exclusion already
/// guard against prose/doc false positives; the marker covers the residual
/// case where an operator is deliberately driving a turn about the tags.
#[derive(Debug, Deserialize, Clone)]
pub struct MalformedToolCallConfig {
    /// Master switch. Default true (opt-out).
    #[serde(default = "default_malformed_enabled")]
    pub enabled: bool,
    /// Number of consecutive check cycles the malformed signature must be
    /// observed before injecting the corrective nudge. Conservative default
    /// of 2 (at a 10s general interval, ~20s of sustained malformation) so a
    /// single transient render — or a one-off pane that merely quotes the
    /// tag strings — does not trip it.
    #[serde(default = "default_malformed_consecutive")]
    pub consecutive: u32,
    /// Cooldown in seconds between PHASE-1 (soft) corrective nudges. Prevents
    /// spamming the pane while the model recovers on its own. The PHASE-2 hard
    /// block deliberately ignores this cooldown. Default 180s (3 min).
    #[serde(default = "default_malformed_cooldown")]
    pub cooldown: u64,
    /// Number of soft nudges that may fire (without the malform ever clearing)
    /// before claude-watch ESCALATES to the phase-2 hard block. Default 2: two
    /// polite nudges, then relentless per-cycle enforcement. Set to 0 to start
    /// in hard-block mode immediately; set very high to keep it nudge-only.
    #[serde(default = "default_malformed_escalate_after")]
    pub escalate_after: u32,
    /// Path to a marker file that, when present, fully disables malformed
    /// detection (manual false-positive override). Empty disables the marker
    /// check. Mirrors the AskUserQuestion-allowed marker pattern.
    #[serde(default = "default_malformed_override_marker")]
    pub override_marker: String,
    /// The PHASE-1 corrective text injected into the pane. Single-line by
    /// design (the inject_text vim-mode pipeline expects one literal
    /// send_keys -l call).
    #[serde(default = "default_malformed_nudge")]
    pub nudge: String,
    /// The PHASE-2 (hard-block) corrective text. Firmer, and re-injected every
    /// cycle until the malform clears.
    #[serde(default = "default_malformed_hard_block_nudge")]
    pub hard_block_nudge: String,
}

impl Default for MalformedToolCallConfig {
    fn default() -> Self {
        Self {
            enabled: default_malformed_enabled(),
            consecutive: default_malformed_consecutive(),
            cooldown: default_malformed_cooldown(),
            escalate_after: default_malformed_escalate_after(),
            override_marker: default_malformed_override_marker(),
            nudge: default_malformed_nudge(),
            hard_block_nudge: default_malformed_hard_block_nudge(),
        }
    }
}

fn default_malformed_enabled() -> bool {
    true
}

fn default_malformed_consecutive() -> u32 {
    2
}

fn default_malformed_cooldown() -> u64 {
    180
}

fn default_malformed_escalate_after() -> u32 {
    2
}

fn default_malformed_override_marker() -> String {
    "/var/run/claude/malformed-detection-disabled".to_string()
}

fn default_malformed_nudge() -> String {
    "claude-watch: your last tool call was MALFORMED (raw non-namespaced invoke/parameter tags rendered as text, so it did NOT run). A one-off: re-emit that exact action as a single well-formed tool call with NO stray text before the tag, then verify each watcher is up (watcher-ctl status) and re-run your per-key `event-ack ack \"<key>\" --action \"...\"` if it was an event-ack turn. But if malformed calls KEEP recurring, the render state is poisoned and retrying will just reproduce them — run /clear to reset it instead of re-emitting the same call.".to_string()
}

fn default_malformed_hard_block_nudge() -> String {
    "claude-watch HARD BLOCK: you are STILL emitting malformed (raw non-namespaced invoke/parameter) tool calls — re-emitting the same way keeps reproducing them because the render state is stuck. STOP retrying: run /clear NOW to reset the rendering state, then re-issue the single intended action as ONE well-formed tool call. claude-watch will keep interrupting every cycle until a clean call is observed.".to_string()
}

/// Hybrid hooks + daemon-fallback tuning.
///
/// When enabled, the daemon defers its heavy-handed injections (tmux
/// `/clear`, `claude update`) for a grace window after a Claude Code hook
/// fires the corresponding reminder. This lets the conversational
/// reminder (low-friction) succeed most of the time, falling back to the
/// daemon only when Claude ignores or can't act on the hint.
#[derive(Debug, Deserialize, Clone)]
pub struct HybridConfig {
    /// Master switch. Default: true (the feature is opt-out).
    #[serde(default = "default_hybrid_enabled")]
    pub enabled: bool,
    /// Seconds to wait after a `context_high` hook fire before falling back
    /// to tmux-injecting `/clear`. Default: 300 (5 min).
    #[serde(default = "default_context_fallback_secs")]
    pub context_fallback_secs: u64,
    /// Seconds to wait after a `version_update` hook fire before falling
    /// back to running `claude update`. Default: 900 (15 min) — Claude
    /// often needs a few turns to hit a stopping point before restarting.
    #[serde(default = "default_version_fallback_secs")]
    pub version_fallback_secs: u64,
    /// Hard ceiling (seconds) on how long the context fallback may keep
    /// deferring to the hook, measured from the FIRST cycle on which the
    /// context threshold was crossed — not from the last hook fire.
    ///
    /// `context_fallback_secs` is a grace window measured against the most
    /// recent `context_high` hook fire, and that hook re-fires on every turn
    /// while context stays high. So on a loop that keeps taking turns the
    /// grace window is refreshed faster than it can expire and the daemon
    /// defers FOREVER — observed deferring continuously from 92.8% context
    /// all the way to the hard limit. This ceiling is anchored to the
    /// threshold crossing instead, so a loop that keeps working but never
    /// actually clears still gets the fallback. `0` disables the ceiling
    /// (legacy behaviour). Default: 600 (10 min).
    #[serde(default = "default_context_fallback_max_secs")]
    pub context_fallback_max_secs: u64,
}

impl Default for HybridConfig {
    fn default() -> Self {
        Self {
            enabled: default_hybrid_enabled(),
            context_fallback_secs: default_context_fallback_secs(),
            version_fallback_secs: default_version_fallback_secs(),
            context_fallback_max_secs: default_context_fallback_max_secs(),
        }
    }
}

fn default_context_fallback_max_secs() -> u64 {
    600
}

fn default_hybrid_enabled() -> bool {
    true
}
fn default_context_fallback_secs() -> u64 {
    300
}
fn default_version_fallback_secs() -> u64 {
    900
}

/// Cross-gate suppression-escalation tuning. The watcher-down, fresh-/clear,
/// and dead-process suppression gates each defer their inject when the main
/// loop is "actively turning". That's correct in the common case but creates
/// a starvation hazard: a long-running dispatcher window (e.g. 30+ minutes
/// of back-to-back agents) can hold the gate open indefinitely, swallowing
/// genuine watcher-down / context-clear / dead-process conditions for the
/// duration. The two knobs here cap the suppression run.
///
/// When EITHER limit is reached on the next gate-fire, the fire force-injects
/// regardless of `actively_turning`. Counters are shared across all three
/// gates (a single counter on `State`) so a busy mix of fires across paths
/// still hits the cap.
///
/// This was added 2026-04-28 (q-2026-04-28-2449) after `claude-event-watch`
/// was suppressed for 33 minutes during a sustained dispatcher window;
/// alertmanager fired ClaudeEventStale before the gate ever reopened.
#[derive(Debug, Deserialize, Clone)]
pub struct SuppressionConfig {
    /// After this many consecutive suppressed fires (across all three
    /// gates), the next fire force-injects regardless of `actively_turning`.
    /// Default: 3 — three suppressed fires at the watcher-down 30s window
    /// is ~3 minutes of confirmed-busy + already-failed-to-inject before
    /// we override.
    #[serde(default = "default_max_consecutive_suppressions")]
    pub max_consecutive_suppressions: u32,
    /// Wall-clock backstop (seconds) since the FIRST suppression in the
    /// current run. If `now - first_suppression_at` exceeds this, the
    /// next gate fire force-injects. Catches the slow-drip case where
    /// suppressions land less often than the consecutive-counter cap
    /// would suggest (e.g. a check that satisfies the gate every other
    /// cycle).
    /// Default: 600 (10 min). The 33-min real-world incident this is
    /// designed to fix would have triggered at the 10-min mark.
    #[serde(default = "default_max_suppression_window_secs")]
    pub max_suppression_window_secs: u64,
}

impl Default for SuppressionConfig {
    fn default() -> Self {
        Self {
            max_consecutive_suppressions: default_max_consecutive_suppressions(),
            max_suppression_window_secs: default_max_suppression_window_secs(),
        }
    }
}

fn default_max_consecutive_suppressions() -> u32 {
    3
}

fn default_max_suppression_window_secs() -> u64 {
    600
}

/// Upstream-API retry detection.
///
/// When Anthropic's API returns 529 (overloaded) or transient 5xx errors,
/// Claude Code retries with exponential backoff and prints lines like
/// "Retrying in 24s · attempt 3/10". During the retry window the daemon's
/// normal interrupt sites (prolonged-thinking, watcher-down, context-warning,
/// wedged-clear) MUST suppress fires — every inject during retry resets the
/// retry state machine and the loop never recovers.
///
/// Detection in `tmux::check_lines_for_api_retry()` requires both a retry
/// marker ("Retrying in Ns" / "attempt N/M") AND an upstream-API error cue
/// ("API Error: 5xx", "Overloaded", etc.) in the LAST ~25 pane lines, so
/// chat-history references to the strings don't trip it.
#[derive(Debug, Deserialize, Clone)]
pub struct ApiRetryConfig {
    /// Master switch. Default: true (the feature is opt-out).
    #[serde(default = "default_api_retry_enabled")]
    pub enabled: bool,
    /// Number of consecutive check cycles a retry pattern must be observed
    /// before suppression activates. Single-cycle blips would otherwise
    /// suppress legitimate interrupts on a flicker. Default: 1 (suppress
    /// immediately on first detection — the cost of a missed interrupt is
    /// negligible compared to the cost of resetting the retry loop).
    #[serde(default = "default_api_retry_consecutive")]
    pub consecutive: u32,
    /// Maximum seconds api_retrying state may persist before claude-watch
    /// stops suppressing and resumes normal monitoring. Guards against
    /// "stuck retry" where Claude Code hangs in the retry banner forever
    /// (e.g. a network split kills outgoing requests so the retry loop
    /// can't make progress and we still need to alert/recover). Default:
    /// 1800 (30 min).
    #[serde(default = "default_api_retry_max_stuck_secs")]
    pub max_stuck_secs: u64,
}

impl Default for ApiRetryConfig {
    fn default() -> Self {
        Self {
            enabled: default_api_retry_enabled(),
            consecutive: default_api_retry_consecutive(),
            max_stuck_secs: default_api_retry_max_stuck_secs(),
        }
    }
}

fn default_api_retry_enabled() -> bool {
    true
}

fn default_api_retry_consecutive() -> u32 {
    1
}

fn default_api_retry_max_stuck_secs() -> u64 {
    1800 // 30 minutes
}

/// Stuck-detection suppression for active long-running workloads.
///
/// When a `workload run` invocation is active, its wrapper script
/// writes + touches `<workload_heartbeat_dir>/<label>.heartbeat` every
/// 30s as a fast-cadence proof-of-life. Before firing a "stuck" alert
/// (heartbeat-stale, prolonged-thinking) the daemon scans the dir;
/// if any heartbeat file has mtime within `workload_heartbeat_max_age_secs`,
/// the alert is SUPPRESSED — there's an out-of-band workload providing
/// liveness that the main loop's idleness can't explain on its own.
///
/// This is the only heartbeat FILE the wrapper still writes. A second
/// one under `/var/run/claude/workload-state/` used to be pet on a
/// 15-minute timer for an out-of-tree cron stale-check; both were
/// retired 2026-09-30 in favour of the wrapper's queue heartbeat, which
/// detects the same "wrapper machinery dead, work still nominally
/// running" failure against the bound queue item and on a far shorter
/// window. `/var/run/claude/workload-state/` still holds the workload's
/// other artifacts (`.output`, `.exit`, `.pgid`) and is symlinked from
/// the legacy `/tmp/claude-workloads` for out-of-tree consumers.
#[derive(Debug, Deserialize, Clone)]
pub struct StuckDetectionConfig {
    /// Master switch. Default: true. Set to false to disable workload-
    /// heartbeat suppression and revert to the old behaviour (every
    /// stuck-state fire regardless of in-flight workloads).
    #[serde(default = "default_stuck_detection_enabled")]
    pub enabled: bool,
    /// Directory scanned for `<label>.heartbeat` files. Defaults to
    /// `/run/claude/workloads` — same `tmpfs` mount as the main-loop
    /// heartbeat at `/run/claude/heartbeat`, uid 1000 writable.
    #[serde(default = "default_workload_heartbeat_dir")]
    pub workload_heartbeat_dir: String,
    /// Maximum age (seconds) of a workload heartbeat to count as
    /// "fresh" (proof-of-life). Default: 60. Must be >= the wrapper's
    /// touch interval (default 30s) plus headroom for missed ticks.
    /// Set to 0 to require an exact-now match (mostly useful for
    /// tests).
    #[serde(default = "default_workload_heartbeat_max_age_secs")]
    pub workload_heartbeat_max_age_secs: u64,
}

impl Default for StuckDetectionConfig {
    fn default() -> Self {
        Self {
            enabled: default_stuck_detection_enabled(),
            workload_heartbeat_dir: default_workload_heartbeat_dir(),
            workload_heartbeat_max_age_secs: default_workload_heartbeat_max_age_secs(),
        }
    }
}

fn default_stuck_detection_enabled() -> bool {
    true
}

fn default_workload_heartbeat_dir() -> String {
    "/run/claude/workloads".to_string()
}

fn default_workload_heartbeat_max_age_secs() -> u64 {
    60
}

/// Config for the `claude-watch queue-check` subcommand — the in-tree
/// equivalent of the out-of-tree Prometheus `WorkQueueStuckSoft` /
/// `WorkQueueOrphaned` alert rules. The subcommand always RUNS detection
/// (so `--dry-run` / `--force-emit` work everywhere); this gate only
/// controls whether it writes claude-event files in normal cron mode.
#[derive(Debug, Deserialize, Clone)]
pub struct QueueCheckConfig {
    /// Emit `queue-stuck` / `queue-orphaned` claude-events when the
    /// `queue-check` subcommand detects a stuck or orphaned queue item.
    /// **Default: false** — ships in every build but off locally unless
    /// explicitly enabled. `--force-emit` overrides this for one-shot
    /// testing; `--dry-run` prints without emitting regardless.
    #[serde(default = "default_queue_check_emit_events")]
    pub emit_events: bool,
    /// Heartbeat-staleness threshold (minutes) for the `stuck` condition:
    /// a `running` item whose `last_heartbeat_at` is older than this is
    /// flagged stuck. Default 15 (mirrors the deployed StuckSoft
    /// `for:15m`). The `--stale-heartbeat-min` CLI flag overrides per-run.
    #[serde(default = "default_queue_check_stale_heartbeat_min")]
    pub stale_heartbeat_min: u64,
    /// Grace window (seconds) before a `running` item that has NO
    /// active-agent binding is flagged ORPHANED (the never-spawned case).
    /// A `running` item whose `registered_at` is older than this AND for
    /// which `active-agents.json` carries no matching agent record is
    /// treated as never-spawned / agent-died-without-a-transcript. Default
    /// 150s covers normal agent-spawn latency (the active-agents cron runs
    /// every 60s; 150s ≈ two-and-a-half ticks of headroom). The
    /// `--no-binding-grace-secs` CLI flag overrides per-run. Workload /
    /// hostjob-scoped items are exempt (their liveness is a progress
    /// heartbeat, not an agent transcript).
    #[serde(default = "default_queue_check_no_binding_grace_secs")]
    pub no_binding_grace_secs: u64,
    /// Grace window (seconds) before a GENUINELY-DEAD `running` item (its
    /// bound agent completed or is gone — NOT merely quiet / parked in a long
    /// tool call) is written to the hard-gate pending file that BLOCKS the
    /// main loop until the item is resolved. Much longer than
    /// `no_binding_grace_secs`: the hard gate is load-bearing, so it must fire
    /// only well past transient active-agents snapshot staleness. Default
    /// 600s (10 min). `--hard-gate-grace-secs` overrides per-run.
    #[serde(default = "default_queue_check_hard_gate_grace_secs")]
    pub hard_gate_grace_secs: u64,
    /// Minimum interval (seconds) between operator escalations (pushover +
    /// tmux-inject) for the SAME orphaned item, so a persistent orphan does
    /// not re-alert every cron tick. Default 1800s (30 min).
    #[serde(default = "default_queue_check_orphan_escalate_cooldown_secs")]
    pub orphan_escalate_cooldown_secs: u64,
    /// Master switch for the orphaned-running HARD GATE (mechanism 1). When
    /// false, the daemon writes an EMPTY hard-gate pending file each tick so
    /// the obligations gate is inert (never blocks), and skips escalation +
    /// auto-abandon. Default true.
    #[serde(default = "default_queue_check_hard_gate_enabled")]
    pub hard_gate_enabled: bool,
    /// Grace (seconds) before a confirmed-dead orphaned `running` item is
    /// AUTO-ABANDONED (`session-task queue abandon --confirmed-dead`) as a
    /// release valve for an otherwise-indefinite hard-gate block while the
    /// operator is AFK. 0 disables (default) -- the operator resolves via the
    /// pushover alert. When set, must be well above `hard_gate_grace_secs`.
    #[serde(default = "default_queue_check_orphan_auto_abandon_secs")]
    pub orphan_auto_abandon_secs: u64,
    /// Passive CI rows: minutes since the row's `last_synced` stamp after
    /// which an OPEN row is reported (`queue-ci-stale`, reason `stale-sync`)
    /// -- the external syncer stopped updating it. Default 15.
    #[serde(default = "default_queue_check_ci_stale_sync_min")]
    pub ci_stale_sync_min: u64,
    /// Passive CI rows: minutes an OPEN row may stay open before it is
    /// reported (`queue-ci-stale`, reason `max-run`). Default 240.
    #[serde(default = "default_queue_check_ci_max_run_min")]
    pub ci_max_run_min: u64,
}

impl Default for QueueCheckConfig {
    fn default() -> Self {
        Self {
            emit_events: default_queue_check_emit_events(),
            stale_heartbeat_min: default_queue_check_stale_heartbeat_min(),
            no_binding_grace_secs: default_queue_check_no_binding_grace_secs(),
            hard_gate_grace_secs: default_queue_check_hard_gate_grace_secs(),
            orphan_escalate_cooldown_secs: default_queue_check_orphan_escalate_cooldown_secs(),
            hard_gate_enabled: default_queue_check_hard_gate_enabled(),
            orphan_auto_abandon_secs: default_queue_check_orphan_auto_abandon_secs(),
            ci_stale_sync_min: default_queue_check_ci_stale_sync_min(),
            ci_max_run_min: default_queue_check_ci_max_run_min(),
        }
    }
}

fn default_queue_check_emit_events() -> bool {
    false
}

fn default_queue_check_stale_heartbeat_min() -> u64 {
    15
}

fn default_queue_check_no_binding_grace_secs() -> u64 {
    150
}

fn default_queue_check_hard_gate_grace_secs() -> u64 {
    600
}

fn default_queue_check_orphan_escalate_cooldown_secs() -> u64 {
    1800
}

fn default_queue_check_hard_gate_enabled() -> bool {
    true
}

fn default_queue_check_orphan_auto_abandon_secs() -> u64 {
    0
}

fn default_queue_check_ci_stale_sync_min() -> u64 {
    15
}

fn default_queue_check_ci_max_run_min() -> u64 {
    240
}

/// Config for the daemon's cadence events. The daemon emits two
/// claude-events on its own monotonic clock: `keepalive` (a quiet-period
/// poke, emitted ONLY when nothing has been acked for
/// `keepalive_interval_secs`) and `memory-reminder` (the action checklist).
/// This replaces the out-of-tree self-rescheduling reminder background task.
/// The daemon NEVER stamps the liveness timestamp itself — that stays the
/// main loop's job so wedge detection still works (see `crate::cadence`).
#[derive(Debug, Deserialize, Clone)]
pub struct CadenceConfig {
    /// Emit the cadence events. Default true — the whole point of the
    /// feature. Set false to silence (e.g. during the staged cutover, or
    /// on a host that sources these another way).
    #[serde(default = "default_cadence_enabled")]
    pub enabled: bool,
    /// Quiet window before a `keepalive` event is emitted, in seconds. The
    /// daemon ticks on this interval but emits ONLY when the last ack is at
    /// least this old, so an acking loop never sees one. Defaults to
    /// [`crate::cadence::KEEPALIVE_INTERVAL_SECS`] (the single source of
    /// truth for the value).
    ///
    /// Renamed from `heartbeat_tick_interval_secs` 2026-08-22; the old key is
    /// still accepted via the serde alias.
    #[serde(
        default = "default_keepalive_interval_secs",
        alias = "heartbeat_tick_interval_secs"
    )]
    pub keepalive_interval_secs: u64,
    /// Seconds between `memory-reminder` events. Defaults to
    /// [`crate::cadence::MEMORY_REMINDER_INTERVAL_SECS`] (the single source
    /// of truth for the value).
    #[serde(default = "default_memory_reminder_interval_secs")]
    pub memory_reminder_interval_secs: u64,
    /// Seconds between `memory-reminder` events while the operator is AWAY
    /// (idle backoff). `0` (the default) disables the backoff — the base
    /// [`Self::memory_reminder_interval_secs`] is always used. When set > 0
    /// AND the operator-presence carrier is stale (operator away), the daemon
    /// uses the LONGER of this and the base interval, cutting the idle-only
    /// memory-reminder wake cascade; it snaps back to the base the moment
    /// presence returns, so active responsiveness is never affected. See
    /// [`crate::cadence::effective_memory_interval_secs`] and
    /// [`crate::cadence::MEMORY_REMINDER_IDLE_INTERVAL_SECS`].
    #[serde(default = "default_memory_reminder_idle_interval_secs")]
    pub memory_reminder_idle_interval_secs: u64,
}

impl Default for CadenceConfig {
    fn default() -> Self {
        Self {
            enabled: default_cadence_enabled(),
            keepalive_interval_secs: default_keepalive_interval_secs(),
            memory_reminder_interval_secs: default_memory_reminder_interval_secs(),
            memory_reminder_idle_interval_secs: default_memory_reminder_idle_interval_secs(),
        }
    }
}

fn default_cadence_enabled() -> bool {
    true
}

fn default_keepalive_interval_secs() -> u64 {
    crate::cadence::KEEPALIVE_INTERVAL_SECS
}

fn default_memory_reminder_interval_secs() -> u64 {
    crate::cadence::MEMORY_REMINDER_INTERVAL_SECS
}

/// Idle-backoff memory-reminder interval default: `0` = disabled (always use
/// the base interval). Deployments opt in by setting a value > 0 (the
/// container config sets [`crate::cadence::MEMORY_REMINDER_IDLE_INTERVAL_SECS`]).
fn default_memory_reminder_idle_interval_secs() -> u64 {
    0
}

/// AFK auto-reject of a stale interactive `AskUserQuestion` prompt.
///
/// Motivating incident: an unanswered `AskUserQuestion` froze the main
/// loop. A pending interactive question reads as `ClaudeActivity::Idle`
/// (the menu still renders a `\u{276f}` selection cursor, so the bare
/// idle-prompt scan classifies it as idle, NOT Thinking) — so the
/// prolonged-thinking detector never fired, and the loop sat blocked
/// until the heartbeat-stale alarm finally tripped at 389 minutes.
///
/// This monitor gives a FAST, specific "AskUserQuestion pending > N min"
/// alarm. It runs a thinking-timer-style lifecycle: start a timer when an
/// interactive prompt is first observed Idle, fire an alarm once when the
/// elapsed time crosses `stale_seconds`, and reset when the prompt clears.
///
/// **Phase 1 (this struct as shipped): detect + alarm ONLY.**
/// `reject_enabled` defaults FALSE — claude-watch sends NO Escape and
/// injects NOTHING; it only emits a `claude-event` + pingme. Phase 2 will
/// gate an Escape-based auto-reject on `reject_enabled`; Phase 3 will then
/// inject `explanation` after the reject. This zero-session-risk increment
/// composes with the already-live presence-gate (which blocks the question
/// outright when the operator is known-away) and the heartbeat-stale alarm
/// (the eventual last-resort backstop).
#[derive(Debug, Deserialize, Clone)]
// `explanation` is unused until Phase 3 (it carries the post-reject inject
// text); `reject_enabled` is consumed only in a log field in Phase 1. Allow
// dead_code so the warning-free release build (RUSTFLAGS=-D warnings) passes
// while the action paths are still gated off. Remove when Phase 2/3 lands.
#[allow(dead_code)]
pub struct AskQuestionMonitorConfig {
    /// Master switch. Default: true — detection + alarm are on by default;
    /// the *action* (reject) stays gated behind `reject_enabled`.
    #[serde(default = "default_ask_question_enabled")]
    pub enabled: bool,
    /// Seconds an interactive `AskUserQuestion` prompt may sit pending
    /// (main loop blocked, reads as Idle) before the alarm fires. Default
    /// 240 (4 min) — fast relative to the ~15-min heartbeat-stale window.
    #[serde(default = "default_ask_question_stale_seconds")]
    pub stale_seconds: u64,
    /// Phase 2/3 gate: when true, claude-watch will auto-REJECT the stale
    /// question (Escape) and inject `explanation`. **Default FALSE** —
    /// Phase 1 ships detect+alarm only; the reject path is not yet wired.
    #[serde(default = "default_ask_question_reject_enabled")]
    pub reject_enabled: bool,
    /// Phase 3 payload: the "use your judgement" text injected AFTER an
    /// auto-reject so the loop proceeds autonomously and safely. Unused in
    /// Phase 1 (no inject happens) — carried now so the config schema is
    /// stable across the phased rollout.
    #[serde(default = "default_ask_question_explanation")]
    pub explanation: String,
}

impl Default for AskQuestionMonitorConfig {
    fn default() -> Self {
        Self {
            enabled: default_ask_question_enabled(),
            stale_seconds: default_ask_question_stale_seconds(),
            reject_enabled: default_ask_question_reject_enabled(),
            explanation: default_ask_question_explanation(),
        }
    }
}

fn default_ask_question_enabled() -> bool {
    true
}

fn default_ask_question_stale_seconds() -> u64 {
    240
}

fn default_ask_question_reject_enabled() -> bool {
    // Phase 1: detect + alarm only. The auto-reject action stays OFF until
    // Phase 2 wires the Escape path and it is explicitly opted into.
    false
}

fn default_ask_question_explanation() -> String {
    "claude-watch auto-rejected this prompt because it blocked the main      loop while the operator was away. Do NOT ask again — use your      judgement and proceed autonomously with the safest reasonable      default, noting the assumption you made."
        .to_string()
}

/// Detection + auto-DENY of a stale TOOL-PERMISSION prompt ("Do you want to
/// proceed?"), the dialog Claude Code raises when a tool call needs approval.
///
/// Motivating incident: a subagent's Bash call tripped a guarded-command
/// check, the permission dialog opened in the main-loop pane, and nobody was
/// at the keyboard. It sat there for four and a half hours. Nothing in the
/// daemon could tell that state apart from a dead agent — the transcript is
/// frozen and the tool call is in-flight in both cases — so the loop
/// misdiagnosed it as an API death and respawned the agent; when a human
/// finally dismissed the dialog, the original woke up and dispatched a stale
/// duplicate of work that had already been redone.
///
/// This monitor closes that gap in two steps: NAME the state (a claude-event
/// carrying the dialog text, so the loop knows a tool call is blocked rather
/// than guessing), then, if still unanswered, DECLINE it so the work fails
/// fast and visibly instead of hanging.
///
/// **It can only ever decline.** The single keystroke it is able to send is
/// `Escape` (`tmux::PERMISSION_PROMPT_DENY_KEY`); there is no code path, and
/// no config value, that approves a tool call.
#[derive(Debug, Deserialize, Clone)]
pub struct PermissionPromptMonitorConfig {
    /// Master switch for detection + alerting. Default true. With this off
    /// the daemon neither alerts nor denies (a stale dialog then surfaces
    /// only via the slower, less specific `ask-question-stale` alarm).
    #[serde(default = "default_permission_prompt_enabled")]
    pub enabled: bool,
    /// Grace period, in seconds, before the `permission-prompt` claude-event
    /// fires. Default 120 — long enough that an operator typing an answer is
    /// never alerted on, short enough that an unattended block is named in
    /// minutes rather than hours.
    #[serde(default = "default_permission_prompt_alert_seconds")]
    pub alert_seconds: u64,
    /// Gate for the auto-DENY action. Default true. Set false to keep the
    /// monitor in alert-only mode (detection + claude-event, no keystroke).
    #[serde(default = "default_permission_prompt_auto_deny_enabled")]
    pub auto_deny_enabled: bool,
    /// TOTAL seconds a permission dialog may sit unanswered before Escape is
    /// sent. Measured from first observation of the dialog, not from the
    /// alert, so it is the whole budget: default 300 = alert at 2 min, deny
    /// at 5.
    #[serde(default = "default_permission_prompt_auto_deny_seconds")]
    pub auto_deny_seconds: u64,
    /// Seconds between the two confirming captures taken immediately before
    /// the deny keystroke. The dialog must be byte-identical across both or
    /// the deny is abandoned for this cycle — that is what makes a transient
    /// mid-render frame unable to trigger a keystroke. Default 3.
    #[serde(default = "default_permission_prompt_confirm_secs")]
    pub confirm_secs: u64,
    /// How many times Escape may be sent for one dialog before the daemon
    /// gives up and escalates to a `permission-prompt-deny-failed` alert.
    /// Default 2. Bounded on purpose: a dialog that survives two Escapes is
    /// not a dialog this daemon understands, and hammering keys at it is how
    /// a recovery path becomes the incident.
    #[serde(default = "default_permission_prompt_max_deny_attempts")]
    pub max_deny_attempts: u32,
    /// Lines of pane context captured ABOVE the question line (the tool name
    /// and command preview) for the alert payload. Default 16.
    #[serde(default = "default_permission_prompt_context_lines")]
    pub context_lines: usize,
}

impl Default for PermissionPromptMonitorConfig {
    fn default() -> Self {
        Self {
            enabled: default_permission_prompt_enabled(),
            alert_seconds: default_permission_prompt_alert_seconds(),
            auto_deny_enabled: default_permission_prompt_auto_deny_enabled(),
            auto_deny_seconds: default_permission_prompt_auto_deny_seconds(),
            confirm_secs: default_permission_prompt_confirm_secs(),
            max_deny_attempts: default_permission_prompt_max_deny_attempts(),
            context_lines: default_permission_prompt_context_lines(),
        }
    }
}

fn default_permission_prompt_enabled() -> bool {
    true
}

fn default_permission_prompt_alert_seconds() -> u64 {
    120
}

fn default_permission_prompt_auto_deny_enabled() -> bool {
    true
}

fn default_permission_prompt_auto_deny_seconds() -> u64 {
    300
}

fn default_permission_prompt_confirm_secs() -> u64 {
    3
}

fn default_permission_prompt_max_deny_attempts() -> u32 {
    2
}

fn default_permission_prompt_context_lines() -> usize {
    16
}

/// Load config from well-known paths or CLAUDE_WATCH_CONFIG env var.
/// Exits the process on failure — suitable for the daemon, not for
/// best-effort subcommands. Use `try_load_config` for those.
pub fn load_config() -> Config {
    match try_load_config() {
        Ok(cfg) => cfg,
        Err(e) => {
            eprintln!("FATAL: {}", e);
            std::process::exit(1);
        }
    }
}

/// Recursively deep-merge `overlay` on top of `base` as TOML values.
/// For two tables, keys from `overlay` win per-field, recursing into
/// nested tables; keys present only in `base` are preserved. For any
/// non-table value (or a type mismatch), `overlay` replaces `base`
/// wholesale. This is the field-level layering primitive behind
/// `try_load_config` — a partial `~/.config/claude-watch/config.toml`
/// overrides only the fields it sets, falling back to the base layer
/// (env / `/etc` / cwd) for everything else.
fn merge_toml(base: &mut toml::Value, overlay: toml::Value) {
    match (base, overlay) {
        (toml::Value::Table(base_tbl), toml::Value::Table(overlay_tbl)) => {
            for (k, v) in overlay_tbl {
                match base_tbl.get_mut(&k) {
                    Some(existing) => merge_toml(existing, v),
                    None => {
                        base_tbl.insert(k, v);
                    }
                }
            }
        }
        (base_slot, overlay_val) => {
            *base_slot = overlay_val;
        }
    }
}

/// Non-exiting config loader. Returns an Err with a human-readable
/// reason if no valid config file is found. The hybrid `hook-fire`
/// subcommand uses this to fail gracefully — a Claude Code session
/// must not break just because the host hasn't set up a config file.
///
/// LAYERED merge (2026-06-11): instead of strict first-hit-wins, the
/// loader builds a base layer from the FIRST existing path in
/// [`$CLAUDE_WATCH_CONFIG`, `./config.toml`, `/etc/claude-watch/config.toml`]
/// and then overlays the user config at `~/.config/claude-watch/config.toml`
/// on top, merging
/// per-field. This makes a bind-mounted `~/.config/claude-watch`
/// override actually take effect even when the baked image config (set
/// via `$CLAUDE_WATCH_CONFIG`) always exists and would previously win
/// outright. Backward compatible: when only one file exists the result
/// is identical to parsing that single file.
pub fn try_load_config() -> Result<Config, String> {
    let home = std::env::var("HOME").unwrap_or_else(|_| "/home/user".to_string());
    let user_path = format!("{}/.config/claude-watch/config.toml", home);
    // Highest-precedence, operator-editable RUNTIME override. Path from
    // $CLAUDE_WATCH_RUNTIME_CONFIG (empty/unset => no runtime layer). The
    // container points this at a bind-mounted file under
    // ~/.config/claude-container/ — a SEPARATE file, NOT an overlay over the
    // config dir ~/.config/claude-watch (overlaying that historically
    // root-broke the config dir). Editing it + the daemon's mtime auto-reload
    // (see `config_layers_mtime`) changes cadence live, with no image rebuild.
    let runtime_path = std::env::var("CLAUDE_WATCH_RUNTIME_CONFIG").unwrap_or_default();

    // Base layer: first existing of $CLAUDE_WATCH_CONFIG, then
    // ./config.toml, then the well-known container path
    // /etc/claude-watch/config.toml. The user-config path is layered ON
    // TOP of this (per-field override).
    //
    // The /etc/claude-watch/config.toml fallback is defense-in-depth for
    // cron jobs (e.g. `queue-check`): cron runs in a clean environment,
    // so if $CLAUDE_WATCH_CONFIG isn't propagated into cron's env the
    // loader would otherwise find no config and fall back to defaults
    // (emit_events=false, fail-closed) — silently swallowing
    // queue-stuck/queue-orphaned events. Default-searching the baked
    // config path means the daemon finds the deployed config even without
    // the env var. Precedence: $CLAUDE_WATCH_CONFIG and ./config.toml are
    // still tried first, so this only kicks in when neither is present.
    let base_paths = [
        std::env::var("CLAUDE_WATCH_CONFIG").unwrap_or_default(),
        "config.toml".to_string(),
        "/etc/claude-watch/config.toml".to_string(),
    ];

    // Read + ~-expand a path into a parsed toml::Value, or None if absent.
    let read_layer = |path: &str| -> Option<Result<toml::Value, String>> {
        if path.is_empty() {
            return None;
        }
        match std::fs::read_to_string(path) {
            Ok(content) => {
                let expanded = content.replace("~/", &format!("{}/", home));
                Some(
                    toml::from_str::<toml::Value>(&expanded)
                        .map_err(|e| format!("Failed to parse config {}: {}", path, e)),
                )
            }
            Err(_) => None,
        }
    };

    // Build the base layer (first existing base path wins for the base).
    let mut merged: Option<toml::Value> = None;
    let mut loaded_from: Vec<String> = Vec::new();
    for path in &base_paths {
        if let Some(res) = read_layer(path) {
            merged = Some(res?);
            loaded_from.push(path.clone());
            break;
        }
    }

    // Overlay the user config on top (per-field override), if present.
    if let Some(res) = read_layer(&user_path) {
        let overlay = res?;
        match merged.as_mut() {
            Some(base) => merge_toml(base, overlay),
            None => merged = Some(overlay),
        }
        loaded_from.push(user_path.clone());
    }

    // Overlay the RUNTIME override LAST (highest precedence). This is the
    // bind-mounted, operator-editable file ($CLAUDE_WATCH_RUNTIME_CONFIG); it
    // lets an operator retune cadence (and any other field) WITHOUT rebuilding
    // the image — pair it with the daemon's config-mtime auto-reload so edits
    // take effect live. Empty/absent path => no-op (read_layer returns None).
    if let Some(res) = read_layer(&runtime_path) {
        let overlay = res?;
        match merged.as_mut() {
            Some(base) => merge_toml(base, overlay),
            None => merged = Some(overlay),
        }
        loaded_from.push(runtime_path.clone());
    }

    if let Some(value) = merged.as_ref() {
        warn_retired_keys(value, &loaded_from);
    }

    match merged {
        Some(value) => match value.try_into::<Config>() {
            Ok(config) => {
                tracing::info!(paths = ?loaded_from, "loaded config (layered)");
                Ok(config)
            }
            Err(e) => Err(format!(
                "Failed to build config from layers {:?}: {}",
                loaded_from, e
            )),
        },
        None => {
            let mut tried = base_paths.to_vec();
            tried.push(user_path);
            Err(format!("no config file found. Tried: {:?}", tried))
        }
    }
}

/// Keys that were REMOVED (not renamed) and are now silently ignored by
/// serde. Serde has no hook for "unknown key" here — the loader deliberately
/// does not `deny_unknown_fields`, because a strict parse would hard-fail a
/// deployment on a leftover key. So a leftover retired key is invisible, and
/// an operator can sit for weeks believing a value still does something.
/// Naming them out loud at load time is the whole mechanism.
///
/// Renamed keys are NOT listed here: those still work through their serde
/// aliases, so warning about them would be noise.
const RETIRED_CONFIG_KEYS: &[(&str, &str, &str)] = &[(
    "claude",
    "heartbeat_file",
    "the host heartbeat file was retired 2026-08-22 — liveness is now the age \
     of the last event ack (`[ack] stale_minutes`), stamped by `event-ack \
     ack`. Delete the key; nothing touches that file any more",
)];

/// Warn (once per load) about retired keys still present in the merged config.
fn warn_retired_keys(value: &toml::Value, loaded_from: &[String]) {
    for (section, key, why) in RETIRED_CONFIG_KEYS {
        let present = value.get(section).and_then(|t| t.get(key)).is_some();
        if present {
            tracing::warn!(
                section = section,
                key = key,
                paths = ?loaded_from,
                "IGNORED retired config key [{}] {}: {}",
                section,
                key,
                why
            );
            eprintln!(
                "claude-watch: WARNING: ignoring retired config key [{}] {} — {}",
                section, key, why
            );
        }
    }
}

/// All config-layer file paths the loader consults, lowest precedence first,
/// with unset/empty entries dropped. The daemon samples these files' mtimes
/// (see [`config_layers_mtime`]) to auto-reload on operator edits — the same
/// precedence order [`try_load_config`] layers.
pub fn config_layer_paths() -> Vec<String> {
    let home = std::env::var("HOME").unwrap_or_else(|_| "/home/user".to_string());
    let mut paths = vec![
        std::env::var("CLAUDE_WATCH_CONFIG").unwrap_or_default(),
        "config.toml".to_string(),
        "/etc/claude-watch/config.toml".to_string(),
        format!("{}/.config/claude-watch/config.toml", home),
        std::env::var("CLAUDE_WATCH_RUNTIME_CONFIG").unwrap_or_default(),
    ];
    paths.retain(|p| !p.is_empty());
    paths
}

/// Newest modification time across all existing config-layer files, or `None`
/// if none exist yet. The daemon samples this each loop pass; when it advances
/// (an operator edited a bind-mounted config / runtime-override file) the
/// daemon reloads config WITHOUT a manual SIGHUP, so cadence (and any other)
/// tunables take effect live — no image rebuild, no redeploy.
pub fn config_layers_mtime() -> Option<std::time::SystemTime> {
    config_layer_paths()
        .iter()
        .filter_map(|p| std::fs::metadata(p).ok())
        .filter_map(|m| m.modified().ok())
        .max()
}

/// Parse config from a TOML string. Useful for testing.
#[cfg(test)]
pub fn parse_config(toml_str: &str) -> Result<Config, toml::de::Error> {
    toml::from_str(toml_str)
}

#[cfg(test)]
mod tests {
    fn claude_cfg(extra: &str) -> ClaudeConfig {
        toml::from_str(&format!(
            "max_context_tokens = 1000\nrelaunch_script = \"/x\"\n{extra}"
        ))
        .unwrap()
    }

    #[test]
    fn bundled_mods_are_loaded_by_default_and_not_duplicated() {
        let c = claude_cfg("");
        assert!(c.bundled_mods);
        let dirs = c.effective_plugin_dirs();
        for name in BUNDLED_MODS {
            assert!(
                dirs.iter().any(|d| d.ends_with(&format!("/mods/{name}"))),
                "{name} missing from {dirs:?}"
            );
        }
        // An explicit entry for the same directory is not repeated.
        let explicit = dirs[0].clone();
        let c = claude_cfg(&format!("plugin_dirs = [\"{explicit}\"]"));
        let again = c.effective_plugin_dirs();
        assert_eq!(again.iter().filter(|d| **d == explicit).count(), 1);
        assert_eq!(again.len(), dirs.len());
        // Opt out: only what the operator listed.
        let c = claude_cfg("bundled_mods = false\nplugin_dirs = [\"/a\"]");
        assert_eq!(c.effective_plugin_dirs(), vec!["/a".to_string()]);
    }

    #[test]
    fn cw_clear_mod_defaults_on_and_parses() {
        let d = CwClearModConfig::default();
        assert!(d.enabled);
        let off: CwClearModConfig = toml::from_str("enabled = false").unwrap();
        assert!(!off.enabled);
        assert_eq!(d.heartbeat_max_age_secs, 60);
        let c: CwClearModConfig =
            toml::from_str("enabled = true\nheartbeat_max_age_secs = 30").unwrap();
        assert!(c.enabled);
        assert_eq!(c.heartbeat_max_age_secs, 30);
        let empty: CwClearModConfig = toml::from_str("").unwrap();
        assert_eq!(empty, d);
    }

    use super::*;

    const SAMPLE_CONFIG: &str = r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]
dashboard_pane = "dashboard:0.0"
dashboard_session = "dashboard"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 120
check_interval = 10
interrupt_enabled = true
interrupt_message = "Test interrupt message"

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300

[auto_update]
enabled = false
check_minute = 10
cooldown_hours = 1
resume_prompt = "resume"

[reauth]
enabled = true
alert_interval_seconds = 10800

[task_watch]
enabled = true
session = "tasks"
poll_interval = 5
done_delay = 10
agent_done_delay = 120
max_panes = 20
show_all = false
"#;

    #[test]
    fn test_tmux_config_defaults_when_omitted() {
        // Config without [tmux] section should parse with empty defaults
        let config_no_tmux = r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 120
check_interval = 10

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#;
        let config = parse_config(config_no_tmux).expect("should parse without [tmux] section");
        assert_eq!(config.tmux.dashboard_pane, "");
        assert_eq!(config.tmux.dashboard_session, "");
        // focus_main_keys defaults to EMPTY (the FleetView return-to-main step
        // is a no-op unless the operator sets it).
        assert!(config.tmux.focus_main_keys.is_empty());
    }

    #[test]
    fn test_tmux_focus_main_keys_parsed() {
        // A [tmux] focus_main_keys array deserializes into the config field
        // that BOTH run_daemon and the one-shot `claude-watch inject` CLI path
        // read before calling tmux::set_focus_main_keys. Guards the wiring the
        // CLI inject handler now relies on (previously daemon-only).
        let cfg_str = r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]
focus_main_keys = ["Right", "Right"]

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 120
check_interval = 10

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#;
        let config = parse_config(cfg_str).expect("should parse with focus_main_keys");
        assert_eq!(config.tmux.focus_main_keys, vec!["Right", "Right"]);
    }

    #[test]
    fn test_tmux_config_partial_override() {
        // Config with only dashboard_session set (dashboard_pane defaults to empty)
        let config_partial_tmux = r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]
dashboard_session = "my-session"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 120
check_interval = 10

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#;
        let config =
            parse_config(config_partial_tmux).expect("should parse with partial [tmux] section");
        assert_eq!(config.tmux.dashboard_pane, "");
        assert_eq!(config.tmux.dashboard_session, "my-session");
    }

    #[test]
    fn test_tmux_config_empty_section() {
        // Config with empty [tmux] section should use defaults
        let config_empty_tmux = r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 120
check_interval = 10

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#;
        let config =
            parse_config(config_empty_tmux).expect("should parse with empty [tmux] section");
        assert_eq!(config.tmux.dashboard_pane, "");
        assert_eq!(config.tmux.dashboard_session, "");
        // New knob (added 2026-04-25; combined-PR default lowered 500 -> 0,
        // 2026-04-28 PR #43+#46): should default to 0ms (fast-path) when
        // omitted. PR #46 adds explicit INSERT-mode verification after the
        // `i` keystroke, so the prior 500ms cushion is no longer needed.
        assert_eq!(config.tmux.post_escape_settle_ms, 0);
    }

    #[test]
    fn test_post_escape_settle_ms_default_when_tmux_section_missing() {
        // No [tmux] section at all -> TmuxConfig::default() -> 0ms (fast-path).
        let cfg = r#"
[general]
check_interval = 10
state_file = "/tmp/s.json"
log_file = "/tmp/s.jsonl"
legacy_log_file = "/tmp/s.log"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/hb"
relaunch_script = "/tmp/rel.sh"

[dead_process]
checks_required = 3
restart_cooldown = 60

[fresh_clear]
min_tokens = 1000
max_tokens = 5000
detections_required = 2
cooldown = 60

[heartbeat]
stale_minutes = 10

[alerts]
initial_cooldown = 60
escalation_tiers = [60]
max_pingme_alerts = 3
resume_prompt = "r"

[foreground_monitor]
enabled = false
threshold_seconds = 180
check_interval = 3

[watcher_monitor]
enabled = false
watchers_config = "/tmp/w.conf"
expected_watchmen = 0

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#;
        let config = parse_config(cfg).expect("should parse without [tmux] section");
        assert_eq!(config.tmux.post_escape_settle_ms, 0);
    }

    #[test]
    fn test_post_escape_settle_ms_explicit_override() {
        // Explicit override in [tmux] should win over the 500ms default.
        let cfg = r#"
[general]
check_interval = 10
state_file = "/tmp/s.json"
log_file = "/tmp/s.jsonl"
legacy_log_file = "/tmp/s.log"

[tmux]
post_escape_settle_ms = 1500

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/hb"
relaunch_script = "/tmp/rel.sh"

[dead_process]
checks_required = 3
restart_cooldown = 60

[fresh_clear]
min_tokens = 1000
max_tokens = 5000
detections_required = 2
cooldown = 60

[heartbeat]
stale_minutes = 10

[alerts]
initial_cooldown = 60
escalation_tiers = [60]
max_pingme_alerts = 3
resume_prompt = "r"

[foreground_monitor]
enabled = false
threshold_seconds = 180
check_interval = 3

[watcher_monitor]
enabled = false
watchers_config = "/tmp/w.conf"
expected_watchmen = 0

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#;
        let config = parse_config(cfg).expect("should parse with override");
        assert_eq!(config.tmux.post_escape_settle_ms, 1500);
        // Other tmux defaults should still apply (untouched in the override).
        assert_eq!(config.tmux.dashboard_pane, "");
        assert_eq!(config.tmux.dashboard_session, "");
    }

    #[test]
    fn test_parse_valid_config() {
        let config = parse_config(SAMPLE_CONFIG).expect("should parse valid config");
        assert_eq!(config.general.check_interval, 10);
        // Default applied when not present in TOML. Bumped 60 -> 300
        // (2026-06-11): 5-min global interrupt ceiling.
        assert_eq!(config.general.post_interrupt_cooldown_secs, 300);
        // New field: thinking_backoff_multiplier default is 2 (legacy doubling).
        assert_eq!(config.foreground_monitor.thinking_backoff_multiplier, 2);
        // Token-progress guard default (no min_tokens_delta key in SAMPLE_CONFIG).
        assert_eq!(config.foreground_monitor.min_tokens_delta, 2000);
        // Ack-freshness gate default (no ack_fresh_secs key in SAMPLE_CONFIG).
        assert_eq!(config.foreground_monitor.ack_fresh_secs, 600);
        assert_eq!(config.tmux.dashboard_pane, "dashboard:0.0");
        assert_eq!(config.claude.max_context_tokens, 200000);
        assert_eq!(config.dead_process.checks_required, 3);
        assert_eq!(config.fresh_clear.min_tokens, 1000);
        assert_eq!(config.ack.stale_minutes, 15);
        assert_eq!(config.alerts.escalation_tiers.len(), 5);
        assert!(config.foreground_monitor.enabled);
        assert!(config.watcher_monitor.enabled);
        // Quiet-path defaults (no event_* keys in SAMPLE_CONFIG -> defaults).
        assert_eq!(config.watcher_monitor.event_threshold, 3);
        assert_eq!(config.watcher_monitor.event_grace_secs, 60);
        assert_eq!(config.watcher_monitor.event_command, "claude-event");
        assert_eq!(
            config.watcher_monitor.event_consumer_watcher_name,
            "claude-event-watch"
        );
        // Health-grace default (no health_grace_secs key in SAMPLE_CONFIG).
        // KNOB #1 (2026-06-24): default raised 30 -> 180.
        assert_eq!(config.watcher_monitor.health_grace_secs, 180);
        // Monitor-mode ARMING grace default (no key in SAMPLE_CONFIG).
        assert_eq!(config.watcher_monitor.monitor_arming_grace_secs, 120);
        assert_eq!(DEFAULT_MONITOR_ARMING_GRACE_SECS, 120);
        assert!(config.reauth.enabled);
        assert_eq!(config.reauth.alert_interval_seconds, 10800);
        assert!(config.task_watch.enabled);
        assert_eq!(config.task_watch.session, "tasks");
        assert_eq!(config.task_watch.poll_interval, 5);
        assert_eq!(config.task_watch.done_delay, 10);
        assert_eq!(config.task_watch.agent_done_delay, 120);
        assert_eq!(config.task_watch.max_panes, 20);
        assert!(!config.task_watch.show_all);
    }

    /// The proactive-expiry knobs must all default without appearing in the
    /// file. `[reauth]` predates them, so every existing deployment's config
    /// is missing them and would fail to load if any were required.
    #[test]
    fn test_reauth_expiry_defaults_apply_to_a_config_that_predates_them() {
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert!(config.reauth.expiry_watch_enabled);
        assert!(config.reauth.expiry_auto_self_login);
        assert!(config.reauth.auth_error_auto_self_login);
        assert_eq!(config.reauth.expiry_auto_days, 1);
        assert_eq!(config.reauth.self_login_retry_seconds, 3600);
        assert_eq!(config.reauth.self_login_max_attempts, 6);
        assert_eq!(config.reauth.expiry_lead_hours, 48);
        assert_eq!(config.reauth.expiry_force_hours, 26);
        assert_eq!(config.reauth.expiry_hardcap_stable_hours, 12);
        assert_eq!(config.reauth.self_login_abandon_seconds, 1800);
        assert!(!config.reauth.expiry_from_credentials);
        assert_eq!(config.reauth.credentials_file, "");
        assert_eq!(config.reauth.self_login_command, "self-login");
    }

    /// `[credit_exhaustion]` is newer than every deployed config file, so the
    /// whole section must default in when absent — including the target model,
    /// which is the one value the injection path cannot make up.
    #[test]
    fn test_credit_exhaustion_defaults_apply_when_the_section_is_absent() {
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert!(
            !SAMPLE_CONFIG.contains("[credit_exhaustion]"),
            "the sample config must NOT carry the section; this test asserts the defaults"
        );
        assert!(config.credit_exhaustion.enabled);
        assert!(config.credit_exhaustion.auto_demote);
        assert_eq!(config.credit_exhaustion.target_model, "claude-opus-5[1m]");
        // The repeat requirement: two failures, not one.
        assert_eq!(config.credit_exhaustion.min_failures, 2);
        assert_eq!(config.credit_exhaustion.recent_window_seconds, 900);
        assert_eq!(config.credit_exhaustion.retry_seconds, 300);
        assert_eq!(config.credit_exhaustion.max_attempts, 2);
        assert_eq!(config.credit_exhaustion.settle_seconds, 60);
        assert_eq!(config.credit_exhaustion.alert_interval_seconds, 10800);
        // Answering the `/model` confirmation is part of the demotion, so it
        // defaults ON: without it the injection is typed and nothing happens.
        assert!(config.credit_exhaustion.answer_switch_dialog);
        assert_eq!(config.credit_exhaustion.switch_dialog_wait_secs, 20);
        assert_eq!(config.credit_exhaustion.transcripts_dir, "");
    }

    /// The target model must be overridable without touching the binary, and
    /// auto-demote must be switchable off while keeping the detection and the
    /// alert — "tell me, I'll type it" is a supported mode.
    #[test]
    fn test_credit_exhaustion_knobs_are_overridable() {
        let toml = format!(
            "{SAMPLE_CONFIG}\n\
             [credit_exhaustion]\n\
             auto_demote = false\n\
             target_model = \"sonnet-4-5\"\n\
             min_failures = 4\n\
             max_attempts = 1\n\
             answer_switch_dialog = false\n\
             switch_dialog_wait_secs = 45\n\
             transcripts_dir = \"/srv/transcripts\"\n"
        );
        let config = parse_config(&toml).unwrap();
        assert!(config.credit_exhaustion.enabled, "detection stays on");
        assert!(!config.credit_exhaustion.auto_demote);
        assert_eq!(config.credit_exhaustion.target_model, "sonnet-4-5");
        assert_eq!(config.credit_exhaustion.min_failures, 4);
        assert_eq!(config.credit_exhaustion.max_attempts, 1);
        assert_eq!(config.credit_exhaustion.transcripts_dir, "/srv/transcripts");
        assert!(!config.credit_exhaustion.answer_switch_dialog);
        assert_eq!(config.credit_exhaustion.switch_dialog_wait_secs, 45);
        // Untouched knobs keep their defaults.
        assert_eq!(config.credit_exhaustion.retry_seconds, 300);
    }

    /// Auto-fire must be switchable off WITHOUT losing the reactive path or
    /// the warning itself — "tell me, I'll handle it" is a supported mode.
    #[test]
    fn test_reauth_expiry_knobs_are_overridable() {
        let toml = SAMPLE_CONFIG.replace(
            "[reauth]\nenabled = true\nalert_interval_seconds = 10800\n",
            "[reauth]\n\
             enabled = true\n\
             alert_interval_seconds = 10800\n\
             expiry_auto_self_login = false\n\
             auth_error_auto_self_login = false\n\
             expiry_auto_days = 2\n\
             self_login_abandon_seconds = 0\n\
             self_login_command = \"/usr/local/bin/self-login\"\n",
        );
        assert!(
            toml.contains("expiry_auto_days"),
            "the [reauth] block moved; this test would have silently asserted defaults"
        );
        let config = parse_config(&toml).unwrap();
        assert!(config.reauth.enabled);
        assert!(config.reauth.expiry_watch_enabled);
        assert!(!config.reauth.expiry_auto_self_login);
        assert!(!config.reauth.auth_error_auto_self_login);
        assert_eq!(config.reauth.expiry_auto_days, 2);
        assert_eq!(config.reauth.self_login_abandon_seconds, 0);
        assert_eq!(
            config.reauth.self_login_command,
            "/usr/local/bin/self-login"
        );
    }

    #[test]
    fn test_ask_question_monitor_defaults() {
        // No [ask_question_monitor] in SAMPLE_CONFIG -> Phase-1 defaults.
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert!(config.ask_question_monitor.enabled);
        assert_eq!(config.ask_question_monitor.stale_seconds, 240);
        // Phase 1: the reject ACTION is OFF by default.
        assert!(!config.ask_question_monitor.reject_enabled);
        assert!(!config.ask_question_monitor.explanation.is_empty());
    }

    #[test]
    fn test_ask_question_monitor_override() {
        let cfg_str = format!(
            "{}\n[ask_question_monitor]\nenabled = false\nstale_seconds = 120\nreject_enabled = true\nexplanation = \"custom\"\n",
            SAMPLE_CONFIG
        );
        let config = parse_config(&cfg_str).unwrap();
        assert!(!config.ask_question_monitor.enabled);
        assert_eq!(config.ask_question_monitor.stale_seconds, 120);
        assert!(config.ask_question_monitor.reject_enabled);
        assert_eq!(config.ask_question_monitor.explanation, "custom");
    }

    #[test]
    fn test_permission_prompt_monitor_defaults() {
        // No [permission_prompt_monitor] in SAMPLE_CONFIG -> shipped defaults:
        // alert at 2 min, deny at 5, two attempts.
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert!(config.permission_prompt_monitor.enabled);
        assert_eq!(config.permission_prompt_monitor.alert_seconds, 120);
        assert!(config.permission_prompt_monitor.auto_deny_enabled);
        assert_eq!(config.permission_prompt_monitor.auto_deny_seconds, 300);
        assert_eq!(config.permission_prompt_monitor.confirm_secs, 3);
        assert_eq!(config.permission_prompt_monitor.max_deny_attempts, 2);
        assert_eq!(config.permission_prompt_monitor.context_lines, 16);
        // The alert must come strictly BEFORE the deny, or the loop would
        // learn about a blocked tool call only by being told it was denied.
        assert!(
            config.permission_prompt_monitor.alert_seconds
                < config.permission_prompt_monitor.auto_deny_seconds
        );
    }

    #[test]
    fn test_permission_prompt_monitor_override() {
        let cfg_str = format!(
            "{}\n[permission_prompt_monitor]\nenabled = true\nalert_seconds = 60\n\
             auto_deny_enabled = false\nauto_deny_seconds = 900\nconfirm_secs = 5\n\
             max_deny_attempts = 1\ncontext_lines = 30\n",
            SAMPLE_CONFIG
        );
        let config = parse_config(&cfg_str).unwrap();
        assert!(config.permission_prompt_monitor.enabled);
        assert_eq!(config.permission_prompt_monitor.alert_seconds, 60);
        // Alert-only mode: detection + claude-event, never a keystroke.
        assert!(!config.permission_prompt_monitor.auto_deny_enabled);
        assert_eq!(config.permission_prompt_monitor.auto_deny_seconds, 900);
        assert_eq!(config.permission_prompt_monitor.confirm_secs, 5);
        assert_eq!(config.permission_prompt_monitor.max_deny_attempts, 1);
        assert_eq!(config.permission_prompt_monitor.context_lines, 30);
    }

    #[test]
    fn test_stuck_detection_defaults() {
        // No [stuck_detection] in SAMPLE_CONFIG → all defaults applied.
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert!(config.stuck_detection.enabled);
        assert_eq!(
            config.stuck_detection.workload_heartbeat_dir,
            "/run/claude/workloads"
        );
        assert_eq!(config.stuck_detection.workload_heartbeat_max_age_secs, 60);
    }

    #[test]
    fn test_stuck_detection_override() {
        let cfg_str = format!(
            "{}\n[stuck_detection]\nenabled = false\nworkload_heartbeat_dir = \"/tmp/wl-hb\"\nworkload_heartbeat_max_age_secs = 120\n",
            SAMPLE_CONFIG
        );
        let config = parse_config(&cfg_str).unwrap();
        assert!(!config.stuck_detection.enabled);
        assert_eq!(config.stuck_detection.workload_heartbeat_dir, "/tmp/wl-hb");
        assert_eq!(config.stuck_detection.workload_heartbeat_max_age_secs, 120);
    }

    #[test]
    fn test_parse_minimal_values() {
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert_eq!(config.alerts.max_pingme_alerts, 3);
        assert_eq!(config.alerts.resume_prompt, "Resume your work.");
        assert!(!config.auto_update.enabled);
        assert_eq!(config.auto_update.check_minute, 10);
        assert_eq!(config.auto_update.cooldown_hours, 1);
        assert_eq!(config.auto_update.resume_prompt, "resume");
        // Default relaunch_command is EMPTY: the host/GB deployment keeps the
        // interactive `/exit` relaunch. Containers opt into cwsr respawn via
        // config.
        assert!(
            config.auto_update.relaunch_command.is_empty(),
            "default auto_update.relaunch_command must be empty (host /exit path)"
        );
        assert!(config.reauth.enabled);
        assert_eq!(config.reauth.alert_interval_seconds, 10800);
        // Hybrid defaults (no [hybrid] in SAMPLE_CONFIG -> defaults applied)
        assert!(config.hybrid.enabled);
        assert_eq!(config.hybrid.context_fallback_secs, 300);
        assert_eq!(config.hybrid.version_fallback_secs, 900);
    }

    #[test]
    fn test_ack_stale_prompt_defaults_when_absent() {
        // SAMPLE_CONFIG has no `ack_stale_prompt` in [alerts] — the field must
        // default (backward compat: existing configs in the field never set
        // it) rather than fail to parse.
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        let p = &config.alerts.ack_stale_prompt;
        assert!(!p.is_empty(), "ack_stale_prompt should default non-empty");
    }

    #[test]
    fn test_post_clear_resume_prompt_defaults_when_absent() {
        // Same backward-compat contract as ack_stale_prompt: configs
        // already deployed in the field don't carry the key.
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert!(
            !config.alerts.post_clear_resume_prompt.is_empty(),
            "post_clear_resume_prompt should default non-empty"
        );
    }

    #[test]
    fn test_default_post_clear_resume_prompt_makes_no_background_task_claim() {
        // 2026-08-20: the post-clear gate injected the generic stuck-state
        // resume_prompt, which asserts "no background tasks running and not
        // thinking" and asks for /cleanup. The gate is designed to fire WITH
        // background shells alive, and the daemon's own log line for the
        // inject records the live count — so that wording states something
        // already measured to be false, and points recovery at the wrong
        // thing. Pin both properties out of the default.
        let p = default_post_clear_resume_prompt();
        assert!(
            !p.contains("no background tasks"),
            "post-clear prompt must not claim background tasks are idle — the \
             gate exists for the case where they are still running; got: {p:?}"
        );
        assert!(
            !p.contains("/cleanup"),
            "post-clear prompt must not direct a watcher cleanup; got: {p:?}"
        );
        assert!(
            !p.contains('\n'),
            "post-clear prompt must be single-line for the tmux inject \
             pipeline; got: {p:?}"
        );
        assert!(
            p.contains("[CLAUDE-WATCH]"),
            "post-clear prompt must be tagged as a daemon interrupt; got: {p:?}"
        );
    }

    #[test]
    fn test_default_ack_stale_prompt_names_the_one_ack_command() {
        // The whole point of the ack-stale recovery inject is to restore
        // liveness by ACKING. A generic /cleanup directive (the old
        // `resume_prompt`) left liveness stale even after the inject landed
        // (2026-06-19 incident). Pin that the default prompt names the exact
        // one-command reflex — and that the retired heartbeat-file `touch`
        // ritual has not crept back in.
        let p = default_ack_stale_prompt();
        assert!(
            p.contains("event-ack ack "),
            "ack-stale prompt must name the per-key ack command; got: {p:?}"
        );
        assert!(
            !p.contains("event-ack ack-batch"),
            "ack-stale prompt must NOT tell the loop to RUN the disabled ack-batch command; got: {p:?}"
        );
        assert!(
            !p.contains("touch") && !p.to_lowercase().contains("heartbeat file"),
            "ack-stale prompt must not resurrect the retired heartbeat-file \
             touch ritual; got: {p:?}"
        );
    }

    #[test]
    fn test_default_ack_stale_prompt_is_single_line() {
        // The tmux inject pipeline (inject_text) assumes a single-line
        // payload; a newline would split the submission.
        let p = default_ack_stale_prompt();
        assert!(
            !p.contains('\n'),
            "heartbeat-stale prompt must be single-line (tmux inject assumes single-line); got: {p:?}"
        );
    }

    #[test]
    fn test_default_ack_stale_prompt_has_no_raw_tool_call_tags() {
        // The prompt is a plain-text DIRECTIVE the loop reads to emit its OWN
        // well-formed tool call. It must NOT itself contain raw `<invoke>` /
        // `<parameter>` tags: injecting those as pane text is the
        // malformed-tool-call failure mode the daemon guards against — such
        // text renders as prose and is silently dropped (never runs).
        let p = default_ack_stale_prompt();
        assert!(
            !p.contains("<invoke") && !p.contains("<parameter"),
            "heartbeat-stale prompt must not embed raw tool-call tags; got: {p:?}"
        );
    }

    #[test]
    fn test_default_ack_stale_prompt_retired_heartbeat_ack() {
        // heartbeat-ack was RETIRED 2026-08-21 (#649 ack-driven redesign):
        // ANY ack refreshes liveness, so there is no distinct "heartbeat ack"
        // step anymore. The default prompt must point at `event-ack`, not the
        // retired wrapper.
        let p = default_ack_stale_prompt();
        assert!(
            !p.contains("heartbeat-ack"),
            "ack-stale prompt must not reference the retired heartbeat-ack wrapper; got: {p:?}"
        );
        assert!(
            p.contains("event-ack"),
            "ack-stale prompt must point at event-ack; got: {p:?}"
        );
    }

    #[test]
    fn test_ack_stale_prompt_override_parses() {
        // An explicit override in [alerts] is honored. Inject the key into the
        // existing [alerts] section (appending to the end of SAMPLE_CONFIG
        // would land it under a later section, not [alerts]).
        let cfg_str = SAMPLE_CONFIG.replace(
            "resume_prompt = \"Resume your work.\"",
            "resume_prompt = \"Resume your work.\"\nack_stale_prompt = \"custom recovery: event-ack ack-batch\"",
        );
        let config = parse_config(&cfg_str).unwrap();
        assert_eq!(
            config.alerts.ack_stale_prompt,
            "custom recovery: event-ack ack-batch"
        );
    }

    #[test]
    fn test_legacy_heartbeat_stale_prompt_key_still_parses() {
        // Compat: a config still carrying the pre-2026-08-22 key name must
        // keep working through the serde alias — a rename must not silently
        // drop an operator's customised recovery prompt back to the default.
        let cfg_str = SAMPLE_CONFIG.replace(
            "resume_prompt = \"Resume your work.\"",
            "resume_prompt = \"Resume your work.\"\nheartbeat_stale_prompt = \"legacy key wins\"",
        );
        let config = parse_config(&cfg_str).unwrap();
        assert_eq!(config.alerts.ack_stale_prompt, "legacy key wins");
    }

    #[test]
    fn test_legacy_heartbeat_section_still_parses_as_ack() {
        // Compat: `[heartbeat] stale_minutes` is the pre-rename spelling of
        // `[ack] stale_minutes`. SAMPLE_CONFIG still uses it, so this asserts
        // the ALIAS specifically rather than the default.
        let cfg_str = SAMPLE_CONFIG.replace(
            "[heartbeat]\nstale_minutes = 15",
            "[heartbeat]\nstale_minutes = 42",
        );
        let config = parse_config(&cfg_str).unwrap();
        assert_eq!(
            config.ack.stale_minutes, 42,
            "[heartbeat] must still populate [ack]"
        );
    }

    #[test]
    fn test_ack_section_parses_and_wins_over_default() {
        // The NEW spelling. Rewrite the fixture's legacy section header rather
        // than appending a second one — an alias and its target are the SAME
        // serde field, so having both present is a duplicate, not an override.
        let cfg_str = SAMPLE_CONFIG.replace(
            "[heartbeat]\nstale_minutes = 15",
            "[ack]\nstale_minutes = 7",
        );
        let config = parse_config(&cfg_str).unwrap();
        assert_eq!(config.ack.stale_minutes, 7);
    }

    #[test]
    fn test_ack_stale_minutes_default_exceeds_two_keepalive_intervals() {
        // The stale window must be comfortably wider than the keepalive quiet
        // window, or a SINGLE missed/undelivered keepalive reads as a wedge.
        // This is the invariant that makes the one-signal design safe, so pin
        // it rather than leaving it to two independently-edited literals.
        let stale_secs = default_ack_stale_minutes() * 60;
        let keepalive = default_keepalive_interval_secs();
        assert!(
            stale_secs >= 2 * keepalive,
            "ack.stale_minutes ({stale_secs}s) must be >= 2x the keepalive \
             interval ({keepalive}s)"
        );
    }

    #[test]
    fn test_legacy_cadence_interval_key_still_parses() {
        // Compat: `heartbeat_tick_interval_secs` is the pre-rename spelling.
        let cfg_str = format!(
            "{}\n[cadence]\nenabled = true\nheartbeat_tick_interval_secs = 111\n",
            SAMPLE_CONFIG
        );
        let config = parse_config(&cfg_str).unwrap();
        assert_eq!(config.cadence.keepalive_interval_secs, 111);
    }

    #[test]
    fn test_retired_heartbeat_file_key_is_ignored_not_fatal() {
        // `[claude] heartbeat_file` was REMOVED (not renamed) 2026-08-22.
        // A config still carrying it must parse — a leftover key must never
        // hard-fail a deployment — and the loader warns about it separately
        // (see `warn_retired_keys` / RETIRED_CONFIG_KEYS).
        assert!(
            SAMPLE_CONFIG.contains("heartbeat_file"),
            "fixture should still carry the retired key for this test to mean \
             anything"
        );
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert_eq!(config.claude.max_context_tokens, 200000);
    }

    #[test]
    fn test_retired_config_keys_are_named_for_the_warning() {
        // The warning is the ONLY signal an operator gets that a key stopped
        // doing anything, so pin that heartbeat_file is registered and that
        // the explanation points at what replaced it.
        let entry = RETIRED_CONFIG_KEYS
            .iter()
            .find(|(section, key, _)| *section == "claude" && *key == "heartbeat_file")
            .expect("claude.heartbeat_file must be registered as retired");
        assert!(
            entry.2.contains("event-ack"),
            "retired-key explanation must point at the replacement; got: {:?}",
            entry.2
        );
    }

    #[test]
    fn test_hybrid_config_override() {
        let cfg_str = r#"
[general]
check_interval = 10
state_file = "/tmp/s.json"
log_file = "/tmp/s.jsonl"
legacy_log_file = "/tmp/s.log"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/hb"
relaunch_script = "/tmp/rel.sh"

[dead_process]
checks_required = 3
restart_cooldown = 60

[fresh_clear]
min_tokens = 2000
max_tokens = 5000
detections_required = 2
cooldown = 60

[heartbeat]
stale_minutes = 10

[alerts]
initial_cooldown = 60
escalation_tiers = [60]
max_pingme_alerts = 3
resume_prompt = "r"

[foreground_monitor]
enabled = false
threshold_seconds = 180
check_interval = 3

[watcher_monitor]
enabled = false
watchers_config = "/tmp/w.conf"
expected_watchmen = 0

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300

[hybrid]
enabled = false
context_fallback_secs = 60
version_fallback_secs = 120
"#;
        let cfg = parse_config(cfg_str).unwrap();
        assert!(!cfg.hybrid.enabled);
        assert_eq!(cfg.hybrid.context_fallback_secs, 60);
        assert_eq!(cfg.hybrid.version_fallback_secs, 120);
    }

    #[test]
    fn test_parse_config_without_auto_update_section() {
        // Config without [auto_update] should still parse with defaults
        let config_without_auto_update = r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]
dashboard_pane = "dashboard:0.0"
dashboard_session = "dashboard"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 120
check_interval = 10

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#;
        let config = parse_config(config_without_auto_update)
            .expect("should parse without [auto_update] section");
        // Defaults should be applied
        assert!(!config.auto_update.enabled);
        assert_eq!(config.auto_update.check_minute, 10);
        assert_eq!(config.auto_update.cooldown_hours, 1);
        // Default post-restart prompt instructs orphan-recovery (not bare
        // "resume" — see default_update_resume_prompt()). Pin a stable
        // anchor substring rather than the full text so updates to the
        // procedure prose don't churn this assertion; the dedicated
        // test_default_update_resume_prompt_includes_orphan_recovery
        // test below pins the full shape.
        assert!(
            config
                .auto_update
                .resume_prompt
                .contains("post-restart recovery"),
            "default resume_prompt should begin the post-restart recovery checklist, got: {}",
            config.auto_update.resume_prompt
        );
        // reauth defaults should also be applied
        assert!(config.reauth.enabled);
        assert_eq!(config.reauth.alert_interval_seconds, 10800);
        // No [auto_update] section => relaunch_command defaults empty (host
        // /exit path); containers opt in via their config.toml.
        assert!(config.auto_update.relaunch_command.is_empty());
    }

    #[test]
    fn test_dead_session_defaults_off() {
        let d = DeadSessionConfig::default();
        assert!(!d.enabled);
        assert_eq!(d.grace_secs, 120);
        assert_eq!(d.cooldown_secs, 600);
        let parsed: DeadSessionConfig = toml::from_str("enabled = true").unwrap();
        assert!(parsed.enabled);
        assert_eq!(parsed.grace_secs, 120);
    }

    #[test]
    fn test_auto_update_relaunch_command_override() {
        // A container config that sets relaunch_command must parse it so the
        // daemon relaunches via cwsr's clean respawn instead of `/exit`.
        // SAMPLE_CONFIG already has an [auto_update] block; splice
        // relaunch_command into it rather than append a duplicate section.
        let cfg_str = SAMPLE_CONFIG.replace(
            "resume_prompt = \"resume\"",
            "resume_prompt = \"resume\"\nrelaunch_command = [\"cwsr\", \"--no-upgrade\"]",
        );
        let config = parse_config(&cfg_str).unwrap();
        assert_eq!(
            config.auto_update.relaunch_command,
            vec!["cwsr".to_string(), "--no-upgrade".to_string()],
            "container relaunch_command must round-trip"
        );
    }

    #[test]
    fn test_default_update_resume_prompt_includes_orphan_recovery() {
        // The post-restart resume prompt must include the orphan-recovery
        // procedure: session-resume entry + queue audit + repo/workload
        // discrimination + PR-state probe + abandon-on-no-PR. Anchors
        // pinned individually so a wording tweak doesn't require
        // rewriting the test, but a regression that drops a step is
        // caught.
        //
        // 2026-05-15 q-6477 regression test: bare "resume" left
        // orphaned PR-shipping agents stranded post-restart until an
        // external alert flagged them. This prompt makes recovery
        // deterministic. If you're tempted to revert to "resume", read
        // memory/feedback_post-restart-orphan-recovery.md first.
        let prompt = default_update_resume_prompt();
        // Anti-ambiguity guard (2026-06-02): the prompt must state
        // explicitly that the restart has ALREADY happened and the loop
        // must NOT restart again. The bare "resume" / "post-restart
        // recovery" wording confused the main loop about whether it was
        // being told a restart completed vs asked to restart.
        assert!(
            prompt.contains("ALREADY been restarted"),
            "must state the restart already happened (anti-ambiguity)"
        );
        assert!(
            prompt.contains("do NOT restart again"),
            "must tell the loop not to restart again (anti-ambiguity)"
        );
        assert!(
            prompt.contains("session-resume restart"),
            "must invoke session-resume restart"
        );
        assert!(
            prompt.contains("session-task queue list"),
            "must audit running queue items"
        );
        assert!(
            prompt.contains("claude-watch active-agents"),
            "must probe agent liveness via claude-watch active-agents"
        );
        assert!(
            prompt.contains("repo:*") && prompt.contains("workload:*"),
            "must discriminate repo:* vs workload:* scopes"
        );
        assert!(
            prompt.contains("PR") && (prompt.contains("CI") || prompt.contains("green")),
            "must mention PR state + CI for recovery probe"
        );
        assert!(
            prompt.contains("session-task queue abandon"),
            "must abandon orphaned items with no PR"
        );
        // Single-line invariant: tmux inject_text's vim-mode pipeline
        // sends the payload as one literal send_keys -l call. Embedded
        // newlines would either land as a multi-line typed message
        // (Claude Code interprets Enter as submit) or get eaten. Keep
        // the prompt single-line.
        assert!(
            !prompt.contains('\n'),
            "resume_prompt must be single-line (tmux inject pipeline assumes single-line); got newlines in: {:?}",
            prompt
        );
        // Single-character sanity: never accidentally land back at
        // bare "resume" (the pre-fix regression target).
        assert_ne!(
            prompt, "resume",
            "regression guard: bare \"resume\" was the q-6477 failure mode"
        );
    }

    #[test]
    fn test_parse_config_suppression_defaults() {
        // [suppression] section is optional; defaults must apply when
        // it's absent. Pin the documented defaults so future drift
        // requires updating tests + docs together.
        let config_no_suppression = r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]
dashboard_pane = "dashboard:0.0"
dashboard_session = "dashboard"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 120
check_interval = 10

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#;
        let config = parse_config(config_no_suppression)
            .expect("should parse without [suppression] section");
        assert_eq!(config.suppression.max_consecutive_suppressions, 3);
        assert_eq!(config.suppression.max_suppression_window_secs, 600);
    }

    #[test]
    fn test_parse_config_suppression_overrides() {
        // Explicit [suppression] values must override the defaults.
        let config_custom = r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]
dashboard_pane = "dashboard:0.0"
dashboard_session = "dashboard"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 120
check_interval = 10

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300

[suppression]
max_consecutive_suppressions = 5
max_suppression_window_secs = 1200
"#;
        let config = parse_config(config_custom).expect("should parse with [suppression] section");
        assert_eq!(config.suppression.max_consecutive_suppressions, 5);
        assert_eq!(config.suppression.max_suppression_window_secs, 1200);
    }

    #[test]
    fn test_parse_config_min_tokens_delta_override() {
        // An explicit min_tokens_delta in [foreground_monitor] must override
        // the 2000 default; 0 (guard disabled) must round-trip too.
        let base = |value: u64| {
            format!(
                r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]
dashboard_pane = "dashboard:0.0"
dashboard_session = "dashboard"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 480
check_interval = 3
min_tokens_delta = {value}

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#
            )
        };
        let config = parse_config(&base(5000)).expect("should parse min_tokens_delta override");
        assert_eq!(config.foreground_monitor.min_tokens_delta, 5000);
        let config = parse_config(&base(0)).expect("should parse min_tokens_delta = 0");
        assert_eq!(config.foreground_monitor.min_tokens_delta, 0);
    }

    #[test]
    fn test_parse_config_ack_fresh_secs_override() {
        // An explicit ack_fresh_secs in [foreground_monitor] must
        // override the 600 default; 0 (gate disabled) must round-trip too.
        let base = |value: u64| {
            format!(
                r#"
[general]
check_interval = 10
state_file = "/tmp/test-state.json"
log_file = "/tmp/test.jsonl"
legacy_log_file = "/tmp/test.log"

[tmux]
dashboard_pane = "dashboard:0.0"
dashboard_session = "dashboard"

[claude]
max_context_tokens = 200000
heartbeat_file = "/tmp/heartbeat"
relaunch_script = "/tmp/relaunch.sh"

[dead_process]
checks_required = 3
restart_cooldown = 300

[fresh_clear]
min_tokens = 1000
max_tokens = 50000
detections_required = 2
cooldown = 120

[heartbeat]
stale_minutes = 15

[alerts]
initial_cooldown = 60
escalation_tiers = [60, 120, 300, 600, 3600]
max_pingme_alerts = 3
resume_prompt = "Resume your work."

[foreground_monitor]
enabled = true
threshold_seconds = 480
check_interval = 3
heartbeat_fresh_secs = {value}

[watcher_monitor]
enabled = true
watchers_config = "/tmp/watchers.conf"
expected_watchmen = 3

[context_monitor]
enabled = true
threshold_percent = 75
compact_trigger_percent = 5
grace_period = 120
cooldown = 300
"#
            )
        };
        // NB: the fixture still writes the LEGACY key name, so this also
        // pins the serde alias — an operator's tuned value must survive the
        // rename rather than silently reverting to the default.
        let config = parse_config(&base(1200)).expect("should parse ack_fresh_secs override");
        assert_eq!(config.foreground_monitor.ack_fresh_secs, 1200);
        let config = parse_config(&base(0)).expect("should parse ack_fresh_secs = 0");
        assert_eq!(config.foreground_monitor.ack_fresh_secs, 0);
    }

    #[test]
    fn test_parse_invalid_config() {
        let result = parse_config("not valid toml [[[");
        assert!(result.is_err());
    }

    #[test]
    fn test_post_interrupt_cooldown_default_is_300() {
        // Default bumped 60 -> 300 (2026-06-11): 5-min global ceiling.
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert_eq!(config.general.post_interrupt_cooldown_secs, 300);
    }

    #[test]
    fn test_global_cooldown_exempt_watcher_down_defaults_true() {
        // Watcher-down stays exempt from the global ceiling by default.
        let config = parse_config(SAMPLE_CONFIG).unwrap();
        assert!(config.general.global_cooldown_exempt_watcher_down);
    }

    #[test]
    fn test_global_cooldown_exempt_watcher_down_override_false() {
        let cfg_str = SAMPLE_CONFIG.replace(
            "legacy_log_file = \"/tmp/test.log\"",
            "legacy_log_file = \"/tmp/test.log\"\nglobal_cooldown_exempt_watcher_down = false",
        );
        let config = parse_config(&cfg_str).unwrap();
        assert!(!config.general.global_cooldown_exempt_watcher_down);
    }

    #[test]
    fn test_merge_toml_overlay_wins_per_field() {
        // Layered merge: overlay overrides only the fields it sets,
        // preserving base fields and recursing into nested tables.
        let mut base: toml::Value = toml::from_str(
            "[general]\ncheck_interval = 10\npost_interrupt_cooldown_secs = 60\n             [tmux]\ndashboard_session = \"base\"\n",
        )
        .unwrap();
        let overlay: toml::Value =
            toml::from_str("[general]\npost_interrupt_cooldown_secs = 999\n").unwrap();
        merge_toml(&mut base, overlay);
        let general = base.get("general").unwrap();
        // overridden field wins
        assert_eq!(
            general
                .get("post_interrupt_cooldown_secs")
                .unwrap()
                .as_integer(),
            Some(999)
        );
        // base-only field in the same table is preserved
        assert_eq!(
            general.get("check_interval").unwrap().as_integer(),
            Some(10)
        );
        // base-only TABLE is preserved
        assert_eq!(
            base.get("tmux")
                .unwrap()
                .get("dashboard_session")
                .unwrap()
                .as_str(),
            Some("base")
        );
    }

    #[test]
    fn test_parse_missing_section() {
        let partial = r#"
[general]
check_interval = 10
state_file = "/tmp/s"
log_file = "/tmp/l"
legacy_log_file = "/tmp/ll"
"#;
        let result = parse_config(partial);
        assert!(result.is_err(), "missing sections should fail");
    }

    #[test]
    fn test_malformed_nudges_steer_to_clear_on_recurrence() {
        // Guidance change: a one-off malform → re-emit cleanly is still fine,
        // but RECURRING malforms must point at /clear (which resets the stuck
        // render state) instead of blindly retrying the same call. The phase-1
        // nudge mentions /clear on recurrence; the phase-2 hard block directs
        // it outright.
        let nudge = default_malformed_nudge();
        assert!(
            nudge.contains("/clear"),
            "phase-1 nudge must mention /clear for recurring malforms: {nudge}"
        );
        assert!(
            nudge.to_lowercase().contains("recur"),
            "phase-1 nudge must scope the /clear steer to RECURRING malforms \
             (one-off re-emit stays fine): {nudge}"
        );
        // The one-off re-emit path is still present for a first occurrence.
        assert!(
            nudge.contains("re-emit"),
            "phase-1 nudge must still offer clean re-emit for a one-off: {nudge}"
        );

        let hard = default_malformed_hard_block_nudge();
        assert!(
            hard.contains("/clear"),
            "phase-2 hard block must direct /clear (render reset), not blind retry: {hard}"
        );

        // Single-line invariant: the inject_text vim-mode pipeline expects one
        // literal send_keys -l call, so neither corrective text may contain a
        // newline.
        assert!(!nudge.contains('\n'), "phase-1 nudge must stay single-line");
        assert!(
            !hard.contains('\n'),
            "phase-2 hard block must stay single-line"
        );
    }

    #[test]
    fn test_runtime_override_layer_wins_for_cadence() {
        // The runtime-override layer is the operator-editable, bind-mounted
        // file that makes cadence retunable WITHOUT an image rebuild. Model the
        // layering here: a baked base (memory-reminder = 3600, like the
        // in-container config #612 bakes) with a runtime overlay dropping it to
        // 600 must merge to 600 and still parse into a full Config. Uses
        // merge_toml directly so the test is pure (no env/filesystem). Appends
        // a [cadence] table to SAMPLE_CONFIG (which omits one, relying on the
        // struct default) to stand in for the baked base layer.
        let base_toml = format!(
            "{}\n[cadence]\nenabled = true\nmemory_reminder_interval_secs = 3600\n",
            SAMPLE_CONFIG
        );
        let mut base: toml::Value = toml::from_str(&base_toml).unwrap();
        // Sanity: the base really carries the baked 3600 value.
        assert_eq!(
            base.get("cadence")
                .and_then(|c| c.get("memory_reminder_interval_secs"))
                .and_then(|v| v.as_integer()),
            Some(3600)
        );
        let overlay: toml::Value =
            toml::from_str("[cadence]\nmemory_reminder_interval_secs = 600\n").unwrap();
        merge_toml(&mut base, overlay);
        let config: Config = base.try_into().unwrap();
        // Runtime overlay wins.
        assert_eq!(config.cadence.memory_reminder_interval_secs, 600);
        // A field the overlay did NOT set falls back to the code default
        // (keepalive interval), proving the merge is per-field, not wholesale.
        assert_eq!(
            config.cadence.keepalive_interval_secs,
            crate::cadence::KEEPALIVE_INTERVAL_SECS
        );
    }
}
