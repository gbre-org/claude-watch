//! workload — launch long-running tasks in the `tasks` tmux session that
//! survive Claude Code /clear and compaction.
//!
//! Straight Rust port of the Python `workload` script. State lives under
//! `/var/run/claude/workload-state/` (state.json, <label>.output,
//! <label>.exit, <label>.sh, <label>.heartbeat, <label>.script.json,
//! <label>.pgid).
//! `/var/run` is a tmpfs (Debian symlink to `/run`) and
//! `/var/run/claude/` is provisioned at boot by
//! `/etc/tmpfiles.d/claude.conf` (`d /var/run/claude 0755 hndrewaall
//! hndrewaall -`) so the dir is uid-1000 writable and reset on reboot —
//! no systemd-tmpfiles cron sweep can prune live workload artifacts out
//! from under us (the failure mode that pushed us off `/tmp`, Andrew
//! 2026-05-18 02:52 UTC).
//!
//! Note the subdir name — `workload-state/`, NOT `workloads/`. The
//! runtime heartbeat sidecar already owns `/run/claude/workloads/`
//! (`<label>.heartbeat`), and since `/var/run -> /run` is a symlink the
//! two would have clobbered each other's `<label>.heartbeat` write back
//! when this dir also held a slow 15-min heartbeat file (retired
//! 2026-09-30). Keeping the subdirs distinct keeps that collision
//! impossible to re-introduce by accident.
//!
//! A backward-compat symlink `/tmp/claude-workloads -> /var/run/claude/workload-state`
//! is created lazily by `cmd_run` so legacy consumers (the docker
//! bind-mount into queue-minisite) keep working transparently. The
//! symlink is best-effort: failure to create it does not block workload
//! startup.
//!
//! On workload completion (natural or via `workload kill`), an event of
//! `tag=workload-done`, `source=workload` is emitted into
//! `~/claude-events/` so `claude-event-watch` surfaces the completion to
//! the main loop without needing a separate `workload wait` background
//! task. Idempotency: the wrapper script writes an exit-code marker file
//! BEFORE invoking the emitter; `cmd_kill` consults that marker and
//! skips its own emit if the wrapper already finished naturally.
//!
//! `workload kill` is TREE-WIDE: it snapshots the pane's descendants
//! from `/proc` first, then SIGTERMs (and after a grace period SIGKILLs)
//! both those pids AND the payload's process group — recorded in
//! `<label>.pgid` by the wrapper, since `setsid --wait` forks and the
//! wrapper is the only thing that can observe the resulting sid. It then
//! verifies nothing survived. Killing just the tmux pane left the
//! payload running: see `cmd_kill`.
//!
//! `task init --recreate --force` destroys the whole `tasks` session and
//! therefore has the SAME blind spot — a bare `tmux kill-session` only
//! hangs up the pane shells. It runs the same teardown, once per
//! workload pane, before it kills the session: `kill_workloads` ->
//! `kill_one_workload` -> `kill_workload_tree`. `cmd_kill` is the
//! single-label entry point to the same routine, so the two cannot
//! drift.
//!
//! `workload run` on a label whose previous run is STILL LIVE had the
//! same blind spot for the same reason (a bare `tmux kill-pane`), with
//! an extra hazard: the orphaned payload keeps appending to the very
//! `<label>.output` the new run is about to publish, and overwrites the
//! `<label>.pgid` the next kill will aim at. It now runs the same
//! teardown — see `cmd_run` and [`Teardown`] for the replace semantics
//! (the old run's completion is marked `reason="replaced"`, the new
//! run's queue binding happens only after the teardown returns, and a
//! survivor REFUSES the new run rather than doubling up on the label).

use crate::event_bus::{emit_workload_done, WorkloadDoneEvent};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::collections::{BTreeMap, BTreeSet, VecDeque};
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

const SESSION: &str = "tasks";

/// Where live workload artifacts (state.json + per-label .output / .exit /
/// .heartbeat / .sh / .script.json) live. Migrated off `/tmp` 2026-05-18
/// after Andrew flagged `/tmp` as sketchy — systemd-tmpfiles can prune
/// `/tmp/claude-workloads` mid-run, and the dir's traversal mode (1777)
/// leaks workload labels to other uids. `/var/run/claude/` is uid-1000
/// owned (provisioned at boot by `/etc/tmpfiles.d/claude.conf`, same dir
/// that already holds the main-loop `/run/claude/heartbeat` and the
/// runtime workload heartbeat under `/run/claude/workloads/`). `/var/run`
/// is a symlink to `/run` on Debian-style systems.
///
/// Subdir is `workload-state/` rather than `workloads/`: it once also
/// held a slow-cadence `<label>.heartbeat` file (retired 2026-09-30)
/// whose name collided with the runtime, progress-driven heartbeat at
/// `/run/claude/workloads/<label>.heartbeat`. The dirs stay distinct —
/// renaming either is a coordinated multi-repo deploy.
const WORKLOAD_DIR: &str = "/var/run/claude/workload-state";

/// Legacy artifact path. Kept as a symlink target so out-of-tree
/// consumers (the docker bind-mount into queue-minisite) keep working
/// without a coordinated multi-repo deploy.
const LEGACY_WORKLOAD_DIR: &str = "/tmp/claude-workloads";

/// Per-workload runtime heartbeat directory. Used by the daemon's
/// stuck-detection suppression path — see `policy::workload_heartbeat_fresh`.
///
/// **The runtime heartbeat is PROGRESS-driven, not timer-driven.** The
/// wrapper script writes an initial touch on startup (covers warm-up
/// before the wrapped command emits anything), then a sidecar polls the
/// workload's `.output` file size on a fixed interval
/// (`WORKLOAD_RUNTIME_HEARTBEAT_INTERVAL_SECS`, default 30s) and only
/// re-touches the heartbeat when the output grew since the last check.
/// If the wrapped command hangs (no new output), the heartbeat goes
/// stale — the daemon's `policy::workload_heartbeat_fresh` then STOPS
/// suppressing stuck-alerts, so the real stuck state surfaces.
///
/// The original PR #208 design touched the heartbeat unconditionally on
/// a timer, which falsely suppressed alerts whenever the wrapper was
/// alive but its child had hung. Andrew flagged that design flaw
/// 2026-05-16 04:16 UTC. The progress-based variant detects "wrapped
/// command is making progress" (proxied by stdout growth), not "the
/// wrapper's timer is running".
///
/// Distinct from the QUEUE heartbeat (`QUEUE_HEARTBEAT_INTERVAL_SECS`
/// below), which pats the bound queue item rather than a file and
/// answers a different question: this one says "the wrapped command is
/// making progress", that one says "the wrapper is still alive".
///
/// A third, slow-cadence file heartbeat (`<label>.heartbeat` under
/// `WORKLOAD_DIR`, 15-min timer, consumed by an out-of-tree cron
/// stale-check) was RETIRED 2026-09-30. Its only job was detecting "the
/// wrapper machinery died while the work was still nominally running",
/// which the queue heartbeat now detects six times faster (a 600s
/// staleness window versus a 1h one) and reports on the queue item
/// itself. Do not reintroduce it.
///
/// `/run/claude/` is a tmpfs (cleared on reboot, same mount as the
/// main-loop heartbeat at `/run/claude/heartbeat`) so leftover files
/// from a crashed wrapper don't outlive the host.
const RUNTIME_HEARTBEAT_DIR: &str = "/run/claude/workloads";

/// Default cadence (seconds) for the wrapper's QUEUE heartbeat sidecar —
/// the loop that pats the bound queue item's `last_heartbeat_at` via
/// `session-task queue heartbeat <qid>` for as long as the wrapped
/// command is running.
///
/// Why it exists: the work-queue exporter decides whether a `running`
/// item with NO agent record still has a live owner from that item's
/// `last_heartbeat_at`. Every `workload:`-scoped item is in that class (a
/// workload is owned by a process, never by an agent), so once the
/// timestamp ages past the exporter's staleness window the item is
/// published as orphaned and the orphan alert fires — on a workload that
/// is running perfectly well. Nothing in the wrapper used to pat it: the
/// two heartbeat files above are a cron watchdog and a daemon
/// progress-suppression signal, neither of which the queue item reads,
/// and the only queue-side pat lived in `workload babysit`, which an
/// AGENT has to be sitting in. A fire-and-forget `workload run` has no
/// babysitter, so its item went stale every time — and a workload whose
/// command is a single long-running binary cannot pat the qid from
/// inside its own loop either, because it has no loop.
///
/// Chosen well under the exporter's 600 s default staleness window so a
/// missed tick (a slow `session-task`, a machine under load) still leaves
/// three more chances before the item looks abandoned. Override per-run
/// with `WORKLOAD_QUEUE_HEARTBEAT_INTERVAL_SECS`; disable the sidecar
/// entirely with `WORKLOAD_QUEUE_HEARTBEAT=0`.
const QUEUE_HEARTBEAT_INTERVAL_SECS: u64 = 150;

/// Env override for the registry path, shared with `task_watch`'s
/// read-only mirror of the same file (`workload_state_path`). Both sides
/// MUST resolve it the same way: `task init --recreate --force` reads
/// the registry through the mirror to decide what it is about to kill
/// and then hands those labels to `kill_workloads`, which reads it
/// again. If only one side honoured the override the recreate would warn
/// about one set of workloads and tear down another.
const WORKLOAD_STATE_ENV: &str = "CLAUDE_WATCH_WORKLOAD_STATE";

fn state_file() -> PathBuf {
    if let Ok(p) = std::env::var(WORKLOAD_STATE_ENV) {
        if !p.is_empty() {
            return PathBuf::from(p);
        }
    }
    PathBuf::from(WORKLOAD_DIR).join("state.json")
}

/// Path to the GENERIC operator-configured host-exec env-injection config,
/// shared with the host-bash server + hostjob. `CW_HOST_EXEC_ENV` if set and
/// non-empty, else `~/.config/claude-container/host-exec-env`. May be a single
/// env-file or a directory of them. The generated workload wrapper sources it
/// best-effort so the user command inherits the operator's KEY=VALUE pairs; cw
/// references no specific tool.
fn host_exec_env_path() -> PathBuf {
    if let Ok(p) = std::env::var("CW_HOST_EXEC_ENV") {
        if !p.is_empty() {
            return PathBuf::from(p);
        }
    }
    let home = std::env::var("HOME").unwrap_or_else(|_| "/".to_string());
    PathBuf::from(home).join(".config/claude-container/host-exec-env")
}

fn output_file(label: &str) -> PathBuf {
    PathBuf::from(WORKLOAD_DIR).join(format!("{label}.output"))
}

fn exit_file(label: &str) -> PathBuf {
    PathBuf::from(WORKLOAD_DIR).join(format!("{label}.exit"))
}

fn script_file(label: &str) -> PathBuf {
    PathBuf::from(WORKLOAD_DIR).join(format!("{label}.sh"))
}

/// Per-workload runtime heartbeat file under `RUNTIME_HEARTBEAT_DIR`.
/// Initial touch on wrapper startup, then re-touched only when the
/// workload's `.output` file grows (i.e. the wrapped command emitted
/// new bytes since the last poll). Poll interval is
/// `WORKLOAD_RUNTIME_HEARTBEAT_INTERVAL_SECS` (default 30s). The
/// claude-watch daemon scans `RUNTIME_HEARTBEAT_DIR` for fresh-mtime
/// files to suppress prolonged-thinking + heartbeat-stale alerts ONLY
/// while a workload is actively making progress. A hung wrapped command
/// produces no stdout → heartbeat goes stale → suppression lifts →
/// real stuck state surfaces.
fn runtime_heartbeat_file(label: &str) -> PathBuf {
    PathBuf::from(RUNTIME_HEARTBEAT_DIR).join(format!("{label}.heartbeat"))
}

/// Per-workload process-group sidecar: `<label>.pgid` holds the pgid
/// (== sid == pid) of the `setsid` payload leader the wrapper script
/// launched.
///
/// **Why a sidecar and not a `WorkloadEntry` field.** The pgid only
/// becomes knowable INSIDE the pane, after `setsid` has forked — the
/// `workload run` process that writes `state.json` has already returned
/// by then, and `setsid --wait`'s own pid is useless (its child lives in
/// a different session). So the wrapper writes this file itself, atomically
/// (tmp + `mv -f`), and removes it on exit.
///
/// `workload kill` reads it to signal the whole process GROUP rather than
/// chasing a ppid chain that the first kill has already broken.
fn pgid_file(label: &str) -> PathBuf {
    PathBuf::from(WORKLOAD_DIR).join(format!("{label}.pgid"))
}

/// Parse a `.pgid` sidecar body. Pure. Rejects empty / non-numeric /
/// nonsensical values (`<= 1` would mean "signal pid 1 or every process
/// we may signal" — never a legitimate workload pgid).
pub fn parse_pgid(raw: &str) -> Option<i32> {
    match raw.trim().parse::<i32>() {
        Ok(v) if v > 1 => Some(v),
        _ => None,
    }
}

/// Read + parse the `.pgid` sidecar for `label`. `None` when the file is
/// absent (wrapper too old, wrapper already exited, or the workload never
/// got far enough to write it) — callers then fall back to the pane
/// descendant walk alone.
fn read_recorded_pgid(label: &str) -> Option<i32> {
    parse_pgid(&fs::read_to_string(pgid_file(label)).ok()?)
}

/// Per-workload "the killer already emitted this run's `workload-done`"
/// sentinel: `<label>.kill-emitted`.
///
/// **Why it exists.** A kill writes the `.exit` marker and emits
/// `workload-done` with `killed=true` BEFORE it tears the pane down, so
/// the completion carries the kill code even if the teardown itself goes
/// sideways. But the wrapper script is the pane's own process: the
/// instant the payload dies it returns from `setsid --wait`, writes its
/// own `.exit` and shells out to `workload emit-done` — and that can win
/// the race against the `tmux kill-pane` (or `tmux kill-session`) that
/// was supposed to stop it. Two `workload-done` events for one run reads
/// to the main loop as two separate completions.
///
/// The killer drops this sentinel; [`cmd_emit_done`] consumes it and
/// declines to emit a *non-kill* completion for that label. `cmd_run`
/// clears it when the label starts again, so a leftover can suppress at
/// most the wrapper emit of the run that was killed.
fn kill_emitted_file(label: &str) -> PathBuf {
    PathBuf::from(WORKLOAD_DIR).join(format!("{label}.kill-emitted"))
}

/// Drop the kill-emitted sentinel at `path`. Best-effort: a failed write
/// costs at most the pre-existing double-emit race, never the kill.
fn mark_kill_emitted_at(path: &Path) {
    if let Some(dir) = path.parent() {
        let _ = fs::create_dir_all(dir);
    }
    let _ = fs::write(path, b"1\n");
}

/// Consume the kill-emitted sentinel at `path`. `true` means it was
/// there — i.e. the killer already emitted this run's completion.
/// `remove_file` is the claim: exactly one caller can get `Ok(())`.
fn take_kill_emitted_at(path: &Path) -> bool {
    fs::remove_file(path).is_ok()
}

/// Default SIGTERM -> SIGKILL grace period for `workload kill`, in
/// seconds. Long enough for a driver script's own trap handler to stop
/// its children (ffmpeg flushing a muxer, rsync finishing a file), short
/// enough that an interactive `workload kill` still feels instant.
const KILL_GRACE_SECS_DEFAULT: f64 = 5.0;

/// Env override for the grace period (the `--grace` flag wins over it).
const KILL_GRACE_ENV: &str = "WORKLOAD_KILL_GRACE_SECS";

/// Upper bound on the grace period. A typo'd `--grace 100000` must not
/// wedge the caller for a day.
const KILL_GRACE_SECS_MAX: f64 = 600.0;

/// Resolve the grace period from (flag, env). Pure — the env read is the
/// caller's job so this stays unit-testable without mutating process
/// state from parallel tests.
fn resolve_kill_grace_from(explicit: Option<f64>, env_value: Option<&str>) -> Duration {
    let raw = explicit.or_else(|| env_value.and_then(|v| v.trim().parse::<f64>().ok()));
    let secs = match raw {
        Some(v) if v.is_finite() && v >= 0.0 => v.min(KILL_GRACE_SECS_MAX),
        // Negative / NaN / unparseable env garbage falls back to the
        // default rather than failing the kill — the kill is the
        // important part.
        _ => KILL_GRACE_SECS_DEFAULT,
    };
    Duration::from_secs_f64(secs)
}

/// `resolve_kill_grace_from` bound to the live environment. Public
/// because the recreate path (`task init --recreate --force`) resolves
/// the same grace budget for the teardown it runs before it destroys the
/// tmux session.
pub fn resolve_kill_grace(explicit: Option<f64>) -> Duration {
    resolve_kill_grace_from(explicit, std::env::var(KILL_GRACE_ENV).ok().as_deref())
}

/// Per-workload captured-script sidecar. Written by `cmd_run` at
/// workload start time when the command parses as `<interpreter>
/// <path>` for a known scripting interpreter (bash/sh/python/ruby/
/// node/perl/etc.). The file holds JSON serialised from
/// `ScriptCapture` and is read by queue-minisite's
/// `/api/queue/<id>/meta` endpoint to surface the script's contents in
/// the modal "Script contents" disclosure.
///
/// Capture-at-run-time is robust against `/tmp` cleanup, script
/// edits, or deletes that happen after the workload has started —
/// the modal would otherwise show stale or empty content (a real
/// failure mode observed 2026-05-13 when
/// `/tmp/promote-sweep-batch2.sh` was modified mid-session and the
/// modal had no way to show what had actually run).
fn script_capture_file(label: &str) -> PathBuf {
    PathBuf::from(WORKLOAD_DIR).join(format!("{label}.script.json"))
}

/// Maximum bytes of script content to embed in the capture. Anything
/// larger is truncated; `ScriptCapture::truncated` flips to `true`.
/// 1 MiB is well above any plausible shell/python script size while
/// still bounding the size of the per-workload sidecar.
const SCRIPT_CAPTURE_MAX_BYTES: u64 = 1024 * 1024;

/// Number of bytes from the head of the file to inspect for a NUL
/// byte when detecting binary content. Matches what `file(1)` /
/// `git diff` use for text-vs-binary heuristics.
const SCRIPT_CAPTURE_BINARY_PROBE_BYTES: usize = 512;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub struct ScriptCapture {
    /// Resolved absolute (or PATH-resolved) path of the script.
    pub path: String,
    /// Bare interpreter name (`bash`, `python3`, `node`, ...) as the
    /// front-end sees it. Tracks the FIRST positional arg, not its
    /// resolved absolute path, since that's what the user typed.
    pub interpreter: String,
    /// Total file size in bytes (before truncation).
    pub size_bytes: u64,
    /// True when `content` was clipped to `SCRIPT_CAPTURE_MAX_BYTES`.
    pub truncated: bool,
    /// True when the file was detected as binary (NUL byte in the
    /// first `SCRIPT_CAPTURE_BINARY_PROBE_BYTES`). When true,
    /// `content` is `None`.
    pub binary: bool,
    /// UTF-8 decoded body. `None` when the file is binary. Lossy
    /// decode (invalid bytes → U+FFFD) so we can still surface
    /// near-text content without crashing the renderer.
    pub content: Option<String>,
    /// SHA-256 of the FULL file content (not the truncated body),
    /// so a viewer can confirm the script identity even on a
    /// truncated/binary capture.
    pub sha256: String,
}

/// Recognise interpreter argv0s where the second positional arg is a
/// script path we want to capture.
///
/// Matching is on the bare basename so `/usr/bin/python3.11` and
/// `python3.11` both match. We intentionally keep this list short —
/// each entry is something Andrew or one of his tools actually feeds
/// to `workload run`. Adding more interpreters is a one-line change.
fn interpreter_basename(arg0: &str) -> Option<&'static str> {
    let base = Path::new(arg0)
        .file_name()
        .and_then(|n| n.to_str())
        .unwrap_or(arg0);
    match base {
        "bash" => Some("bash"),
        "sh" => Some("sh"),
        "zsh" => Some("zsh"),
        "dash" => Some("dash"),
        "python" | "python3" => Some("python3"),
        // Versioned pythons: python3.11, python3.12, ... Match by prefix.
        b if b.starts_with("python3.") => Some("python3"),
        b if b.starts_with("python2.") => Some("python2"),
        "ruby" => Some("ruby"),
        "node" | "nodejs" => Some("node"),
        "perl" => Some("perl"),
        _ => None,
    }
}

/// Resolve a relative script path against PATH so a command like
/// `bash myscript.sh` (where myscript.sh isn't in cwd but is on
/// PATH) still captures. Absolute paths and `./...` / `../...`
/// short-circuit to the literal value. Returns `None` if the file
/// can't be found anywhere.
fn resolve_script_path(raw: &str) -> Option<PathBuf> {
    let pb = PathBuf::from(raw);
    // Absolute or explicit relative-from-cwd: use as-is.
    if pb.is_absolute() || raw.starts_with("./") || raw.starts_with("../") {
        return if pb.is_file() { Some(pb) } else { None };
    }
    // Try cwd first (common case: `workload run foo -- bash script.sh`
    // launched from the dir containing script.sh).
    if pb.is_file() {
        return Some(pb);
    }
    // Fall back to PATH walk.
    let path = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path) {
        let candidate = dir.join(&pb);
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    None
}

/// Probe an open file body for a NUL byte in the first
/// `SCRIPT_CAPTURE_BINARY_PROBE_BYTES`. Matches `git`'s binary
/// detection (good-enough for refusing to embed a megabyte of
/// non-text in the modal).
fn looks_binary(bytes: &[u8]) -> bool {
    let probe_len = bytes.len().min(SCRIPT_CAPTURE_BINARY_PROBE_BYTES);
    bytes[..probe_len].contains(&0u8)
}

/// Inspect `cmd_args` and, if it looks like a script invocation
/// (`<interpreter> <single-file-path>`), read the file and return a
/// `ScriptCapture`. Returns `None` when:
///
///   * cmd_args doesn't match the `<interpreter> <path>` shape
///   * the interpreter isn't in the recognised list
///   * the resolved path is a symlink (refused for safety — don't
///     follow `/etc/shadow` etc.)
///   * the resolved path isn't a regular file
///   * any I/O error reading the file
///
/// The function is fail-soft: any error path returns None so the
/// workload itself still runs. Capture is a nice-to-have, not a
/// hard requirement.
///
/// Safety rails:
///   * Symlinks are refused via `symlink_metadata` + `is_symlink()`
///     check. We do NOT use `O_NOFOLLOW` at the syscall level because
///     `fs::read` follows symlinks by default — instead we stat first
///     with `symlink_metadata` and bail before reading.
///   * Files larger than `SCRIPT_CAPTURE_MAX_BYTES` are truncated.
///   * Binary content (NUL in first 512 bytes) skips the body but
///     keeps the metadata (size + sha256) so the user knows the
///     workload ran a binary.
pub fn try_capture_script(cmd_args: &[String]) -> Option<ScriptCapture> {
    if cmd_args.len() != 2 {
        return None;
    }
    let arg0 = cmd_args[0].as_str();
    let arg1 = cmd_args[1].as_str();
    let interpreter = interpreter_basename(arg0)?;

    // The second arg has to look like a path — refuse `-c`-style
    // inline-script invocations (`bash -c 'echo hi'`), and refuse
    // bare option flags.
    if arg1.starts_with('-') {
        return None;
    }

    let resolved = resolve_script_path(arg1)?;

    // Symlink refuse — use symlink_metadata so we don't traverse.
    let lmeta = fs::symlink_metadata(&resolved).ok()?;
    if lmeta.file_type().is_symlink() {
        return None;
    }
    if !lmeta.is_file() {
        return None;
    }

    let size_bytes = lmeta.len();
    let path_str = resolved.to_string_lossy().to_string();

    // Read with a size cap. Read full file to compute sha256, but
    // truncate the embedded body if oversize.
    let full = fs::read(&resolved).ok()?;
    let mut hasher = Sha256::new();
    hasher.update(&full);
    let sha256 = format!("{:x}", hasher.finalize());

    let binary = looks_binary(&full);
    let truncated = (full.len() as u64) > SCRIPT_CAPTURE_MAX_BYTES;

    let content = if binary {
        None
    } else {
        let body: &[u8] = if truncated {
            &full[..SCRIPT_CAPTURE_MAX_BYTES as usize]
        } else {
            &full
        };
        Some(String::from_utf8_lossy(body).into_owned())
    };

    Some(ScriptCapture {
        path: path_str,
        interpreter: interpreter.to_string(),
        size_bytes,
        truncated,
        binary,
        content,
        sha256,
    })
}

/// Persist a capture to the per-label sidecar so queue-minisite can
/// surface it later. Fail-soft: errors are silently swallowed (any
/// failure here means the modal omits the section, which is the
/// existing fall-through behaviour).
fn write_script_capture(label: &str, cap: &ScriptCapture) {
    let path = script_capture_file(label);
    if let Ok(json) = serde_json::to_string(cap) {
        let _ = fs::write(&path, json);
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct WorkloadEntry {
    #[serde(default)]
    pub pane_id: String,
    #[serde(default)]
    pub command: String,
    #[serde(default)]
    pub output: String,
    #[serde(default)]
    pub started_at: String,
    /// Queue id this workload is bound to (`workload run --queue-id
    /// q-X`). When set, the wrapper-side `emit_done` carries the qid
    /// into the `workload-done` event AND transitions the queue item
    /// to done/abandoned via `session-task` — first-class workload
    /// model (Andrew DM 2026-05-03 05:23 ET). Backward compatible:
    /// existing state.json entries without the field deserialize as
    /// None.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub queue_id: Option<String>,
}

pub type WorkloadState = BTreeMap<String, WorkloadEntry>;

pub fn load_state() -> WorkloadState {
    let path = state_file();
    let data = match fs::read_to_string(&path) {
        Ok(d) => d,
        Err(_) => return WorkloadState::new(),
    };
    serde_json::from_str(&data).unwrap_or_default()
}

pub fn save_state(state: &WorkloadState) -> std::io::Result<()> {
    let path = state_file();
    // The parent, not the const: under `WORKLOAD_STATE_ENV` the registry
    // does not live in `WORKLOAD_DIR` at all.
    if let Some(parent) = path.parent() {
        fs::create_dir_all(parent)?;
    }
    let json = serde_json::to_string_pretty(state).unwrap_or_else(|_| "{}".to_string());
    fs::write(path, json)
}

/// Best-effort: ensure `/tmp/claude-workloads -> /var/run/claude/workload-state`
/// exists so out-of-tree consumers (the docker bind-mount into
/// queue-minisite) keep finding workload artifacts at the legacy path.
/// The symlink is intentionally lazy —
/// created on first `workload run` after a reboot — so a fresh tmpfs
/// always lands us in a known state without depending on a separate
/// boot-time hook.
///
/// Skipped (no error) when:
///   * `legacy` already exists as a directory (real state from a
///     still-running legacy workload — do NOT clobber it, the operator
///     can clean it up manually once everything has migrated). The new
///     path is authoritative regardless.
///   * `legacy` already exists as a symlink (idempotent).
///   * Any I/O error (best-effort; legacy consumers will fail soft).
fn ensure_legacy_compat_symlink() {
    create_compat_symlink(Path::new(LEGACY_WORKLOAD_DIR), Path::new(WORKLOAD_DIR));
}

/// Inner helper extracted for testability. Idempotent + fail-soft.
fn create_compat_symlink(legacy: &Path, target: &Path) {
    // symlink_metadata so we don't traverse if it already points
    // somewhere — we want to know if the link exists, not what it
    // points to.
    match fs::symlink_metadata(legacy) {
        Ok(meta) => {
            if meta.file_type().is_symlink() {
                // Already a symlink — idempotent no-op. We don't
                // re-target even if the existing link points
                // somewhere else; that's the operator's call to fix.
                return;
            }
            // It's a real directory (or file) — leave it alone. The
            // operator can clean it up after the legacy consumers
            // have all migrated.
            return;
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => {
            // Fall through to create the symlink.
        }
        Err(_) => {
            // Permission / other I/O error — silently skip.
            return;
        }
    }
    let _ = std::os::unix::fs::symlink(target, legacy);
}

/// POSIX single-quote shell escape.
fn shell_quote(s: &str) -> String {
    let escaped = s.replace('\'', "'\\''");
    format!("'{escaped}'")
}

fn session_exists() -> bool {
    Command::new("tmux")
        .args(["has-session", "-t", SESSION])
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

fn pane_alive(pane_id: &str) -> bool {
    if pane_id.is_empty() {
        return false;
    }
    let out = Command::new("tmux")
        .args(["list-panes", "-t", SESSION, "-F", "#{pane_id}"])
        .output();
    match out {
        Ok(o) if o.status.success() => {
            let stdout = String::from_utf8_lossy(&o.stdout);
            stdout.lines().any(|l| l.trim() == pane_id)
        }
        _ => false,
    }
}

fn rebalance() {
    let _ = Command::new("tmux")
        .args(["select-layout", "-t", SESSION, "even-vertical"])
        .output();
}

// ---------------------------------------------------------------------------
// PRUNING FINISHED PANES (`workload prune`)
// ---------------------------------------------------------------------------
//
// A finished workload's pane lingers in the `tasks` session. tmux has no
// explicit pane cap, but every pane costs at least two rows (content +
// border) of the window, so a session that accumulates ~150 done panes runs
// out of room and `split-window` fails with "no space for new pane" -- which
// is how `workload run` itself used to die.
//
// Pruning closes ONLY the tmux pane. The registry entry in `state.json`, the
// `<label>.output` / `.exit` files and the queue history are left alone, so
// `workload log <label>` keeps working; a `<label>.pruned` marker lets
// `workload list` hide the entry by default (`--all` shows it).

/// Age used by the automatic prune `workload run` does when the session is
/// at its pane limit.
pub const AUTO_PRUNE_AGE_SECS: u64 = 600;

fn pruned_file(label: &str) -> PathBuf {
    PathBuf::from(WORKLOAD_DIR).join(format!("{label}.pruned"))
}

fn is_pruned(label: &str) -> bool {
    pruned_file(label).exists()
}

/// Parse `30m` / `2h` / `1d` / `90s` into seconds.
pub fn parse_age_secs(s: &str) -> Result<u64, String> {
    crate::session_event::parse_duration_secs(s.trim())
        .map_err(|_| format!("invalid age '{s}' (expected e.g. 30m, 2h, 1d)"))
}

/// Pane ids currently in the `tasks` session (empty on tmux error).
fn session_pane_ids() -> BTreeSet<String> {
    match Command::new("tmux")
        .args(["list-panes", "-t", SESSION, "-F", "#{pane_id}"])
        .output()
    {
        Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout)
            .lines()
            .map(|l| l.trim().to_string())
            .filter(|l| !l.is_empty())
            .collect(),
        _ => BTreeSet::new(),
    }
}

/// Unix mtime (seconds) of a label's `.exit` marker = when it finished.
fn finished_at_secs(label: &str) -> Option<u64> {
    let m = fs::metadata(exit_file(label)).ok()?.modified().ok()?;
    m.duration_since(std::time::UNIX_EPOCH)
        .ok()
        .map(|d| d.as_secs())
}

/// Pure: which workloads may be pruned. A workload qualifies only when its
/// pane is still in the session, it has an exit marker (so it is DONE; a
/// running workload has none), and it finished at least `min_age_secs` ago.
/// Returns `(label, pane_id)` pairs in label order.
pub fn select_prunable(
    state: &WorkloadState,
    alive_panes: &BTreeSet<String>,
    finished_at: impl Fn(&str) -> Option<u64>,
    now_secs: u64,
    min_age_secs: u64,
) -> Vec<(String, String)> {
    state
        .iter()
        .filter(|(_, e)| !e.pane_id.is_empty() && alive_panes.contains(&e.pane_id))
        .filter_map(|(label, e)| {
            let fin = finished_at(label)?;
            (now_secs.saturating_sub(fin) >= min_age_secs)
                .then(|| (label.clone(), e.pane_id.clone()))
        })
        .collect()
}

/// Close the given panes via `kill`, calling `mark` for each success.
/// Returns `(pruned, failed)` label lists.
pub fn prune_panes(
    targets: &[(String, String)],
    mut kill: impl FnMut(&str) -> bool,
    mut mark: impl FnMut(&str),
) -> (Vec<String>, Vec<String>) {
    let (mut ok, mut bad) = (Vec::new(), Vec::new());
    for (label, pane) in targets {
        if kill(pane) {
            mark(label);
            ok.push(label.clone());
        } else {
            bad.push(label.clone());
        }
    }
    (ok, bad)
}

fn now_epoch_secs() -> u64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn kill_pane_cli(pane: &str) -> bool {
    Command::new("tmux")
        .args(["kill-pane", "-t", pane])
        .output()
        .map(|o| o.status.success())
        .unwrap_or(false)
}

/// Prune finished panes older than `min_age_secs`. Returns the number
/// pruned (or that would be, on a dry run).
fn prune_now(min_age_secs: u64, dry_run: bool, quiet: bool) -> usize {
    let state = load_state();
    let alive = session_pane_ids();
    let targets = select_prunable(
        &state,
        &alive,
        finished_at_secs,
        now_epoch_secs(),
        min_age_secs,
    );
    if dry_run {
        for (label, pane) in &targets {
            println!("would prune {label} ({pane})");
        }
        return targets.len();
    }
    let (ok, bad) = prune_panes(&targets, kill_pane_cli, |l| {
        let _ = fs::write(pruned_file(l), b"");
    });
    if !ok.is_empty() {
        rebalance();
    }
    if !quiet {
        for l in &ok {
            println!("pruned {l}");
        }
        for l in &bad {
            eprintln!("failed to close pane for {l}");
        }
    }
    ok.len()
}

/// CLI: `workload prune [--older-than 6h] [-n]`
pub fn cmd_prune(older_than: &str, dry_run: bool) -> i32 {
    let age = match parse_age_secs(older_than) {
        Ok(a) => a,
        Err(e) => {
            eprintln!("{e}");
            return 2;
        }
    };
    if !session_exists() {
        eprintln!("No '{SESSION}' tmux session. Run: claude-watch task init");
        return 1;
    }
    let state = load_state();
    let alive = session_pane_ids();
    let total = alive.len();
    let running = state
        .iter()
        .filter(|(l, e)| alive.contains(&e.pane_id) && finished_at_secs(l).is_none())
        .count();
    let n = prune_now(age, dry_run, false);
    let verb = if dry_run { "would prune" } else { "pruned" };
    println!(
        "{verb} {n} finished pane(s) older than {older_than}; {running} running kept, \
         {total} pane(s) in session before. Output logs and queue history kept \
         (`workload log <label>` still works)."
    );
    0
}

/// Pure: is the session at/over ~90% of the pane capacity its window height
/// allows (each pane needs a content row plus a border row)?
pub fn near_pane_limit(panes: usize, window_height: usize) -> bool {
    if window_height == 0 {
        return false;
    }
    let capacity = (window_height + 1) / 2;
    panes * 10 >= capacity * 9
}

/// Pure: does a tmux `split-window` error mean the session is out of room?
pub fn is_pane_limit_error(stderr: &str) -> bool {
    let s = stderr.to_ascii_lowercase();
    s.contains("no space for new pane") || s.contains("too small")
}

fn session_near_pane_limit() -> bool {
    let out = Command::new("tmux")
        .args(["display-message", "-p", "-t", SESSION, "#{window_height}"])
        .output();
    let h = match out {
        Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout)
            .trim()
            .parse::<usize>()
            .unwrap_or(0),
        _ => 0,
    };
    near_pane_limit(session_pane_ids().len(), h)
}

/// Best-effort PATH walk for the `session-task` CLI. Used by
/// `transition_queue_item_for_workload` to mark the queue item
/// done/abandoned after a workload-bound (`--queue-id`) workload
/// exits. Honours an explicit override via the `SESSION_TASK_CLI`
/// env var (used by tests to point at a per-test stub).
fn find_session_task_cli() -> Option<PathBuf> {
    if let Ok(p) = std::env::var("SESSION_TASK_CLI") {
        let pb = PathBuf::from(p);
        if pb.exists() {
            return Some(pb);
        }
    }
    let path = std::env::var_os("PATH")?;
    for dir in std::env::split_paths(&path) {
        let candidate = dir.join("session-task");
        if candidate.is_file() {
            return Some(candidate);
        }
    }
    let home = std::env::var("HOME").ok()?;
    let candidate = PathBuf::from(home).join("bin/session-task");
    if candidate.is_file() {
        Some(candidate)
    } else {
        None
    }
}

/// Auto-create + register a queue item bound to this workload.
///
/// Workloads-are-first-class-queue-items default (Andrew DM 2026-05-04
/// 21:02 ET): if `workload run` wasn't given an explicit `--queue-id`,
/// we synthesise one so the workload appears in `session-task queue
/// list` alongside agent items. Scope is `workload:<label>` (label is
/// already unique within `/var/run/claude/workloads/state.json` — kill+run
/// of the same label is the only collision case, which is the same
/// constraint workloads have always had). `--force-enqueue` bypasses
/// scope-conflict checks: peer workloads with overlapping scope
/// (essentially: the same label re-run, which `cmd_run` itself
/// already kills before reaching this point) shouldn't block queue
/// registration.
///
/// Steps:
///   1. `session-task queue add --scope workload:<label> --summary <60-char snippet> --force-enqueue --json <desc>`
///      → parse `id` from JSON output
///   2. `session-task queue register <id> --silent` to mark running
///   3. return Ok(qid)
///
/// Any failure (CLI missing, non-zero exit, JSON parse) returns Err so
/// the caller can fail-soft and continue without a queue row.
///
/// Both invocations are bounded with a 10s timeout (registration is
/// normally <500ms; a wedged session-task must not stall the workload
/// startup path).
fn auto_create_and_register_queue_item(label: &str, command: &str) -> Result<String, String> {
    let cli =
        find_session_task_cli().ok_or_else(|| "session-task CLI not found on PATH".to_string())?;

    let scope = format!("workload:{label}");
    // Summary: first ~60 chars of the command for at-a-glance
    // identification in `queue list`. Description gets the full
    // command for forensic detail.
    let summary: String = command.chars().take(60).collect();
    let description = format!("workload:{label} — {command}");

    // Step 1: queue add (returns JSON with id)
    let add_args = vec![
        "queue".to_string(),
        "add".to_string(),
        description,
        "--scope".to_string(),
        scope,
        "--summary".to_string(),
        summary,
        "--force-enqueue".to_string(),
        "--json".to_string(),
        "--created-by".to_string(),
        "workload".to_string(),
    ];
    let add_output = run_session_task_with_timeout(&cli, &add_args, 10)
        .map_err(|e| format!("queue add: {e}"))?;
    if !add_output.status.success() {
        return Err(format!(
            "queue add exited non-zero (rc={:?}): stderr={}",
            add_output.status.code(),
            String::from_utf8_lossy(&add_output.stderr).trim()
        ));
    }
    let stdout = String::from_utf8_lossy(&add_output.stdout);
    let parsed: serde_json::Value = serde_json::from_str(stdout.trim())
        .map_err(|e| format!("queue add JSON parse: {e} (raw={})", stdout.trim()))?;
    let qid = parsed
        .get("id")
        .and_then(|v| v.as_str())
        .ok_or_else(|| format!("queue add JSON missing `id` field: {}", stdout.trim()))?
        .to_string();

    // Step 2: queue register (atomically claim as running). --silent
    // suppresses the pingme so we don't double-notify (the workload's
    // own start banner is enough). On failure we still return the qid
    // — `cmd_emit_done`'s done/abandon transition still cleans up an
    // unregistered row, and the visibility (the row exists in the list)
    // is the user-facing goal.
    let reg_args = vec![
        "queue".to_string(),
        "register".to_string(),
        qid.clone(),
        "--silent".to_string(),
    ];
    match run_session_task_with_timeout(&cli, &reg_args, 10) {
        Ok(out) if out.status.success() => Ok(qid),
        Ok(out) => {
            tracing::warn!(
                qid = %qid,
                label = %label,
                rc = ?out.status.code(),
                stderr = %String::from_utf8_lossy(&out.stderr).trim(),
                "queue register failed; workload continues with bound qid anyway"
            );
            Ok(qid)
        }
        Err(e) => {
            tracing::warn!(
                qid = %qid,
                label = %label,
                error = %e,
                "queue register errored; workload continues with bound qid anyway"
            );
            Ok(qid)
        }
    }
}

/// Inject the `workload:<label>` scope token onto a caller-supplied
/// queue item via `session-task queue update-scope`.
///
/// Motivation: when the main loop registers a queue item with a
/// non-workload scope (e.g. `resource:promote-4-shows`) and THEN
/// invokes `workload run LABEL -- CMD --queue-id <qid>`, the queue
/// item has no `workload:<label>` token. The work-queue-exporter uses
/// that token to locate the runtime heartbeat file under
/// `/run/claude/workloads/<label>.heartbeat`; without it,
/// `worktask_queue_progress_age_seconds` never gets emitted and the
/// `WorkQueueStuck` / `WorkQueueStuckSoft` alerts false-fire after 1h
/// on healthy long-running workloads.
///
/// This helper is the systemic fix: the workload runner KNOWS its
/// label and its qid at startup, so it can append the token itself.
/// q-2026-05-20-13b9 (scope `resource:promote-4-shows-then-reseed`
/// bound to workload `promote-3-shows`) was the trigger — the
/// progress_age series was never emitted, both stuck alerts false-fired.
///
/// Auto-created queue items already include the `workload:<label>`
/// scope by construction (see `auto_create_and_register_queue_item`),
/// so this helper only runs on the caller-supplied `--queue-id` path.
/// It is idempotent — re-running `workload run LABEL` with the same
/// qid is a no-op on the queue side (the token is added at most once).
///
/// Fail-soft: any CLI / timeout / non-zero exit logs a warning but
/// does NOT block the workload from starting. The exporter false-fire
/// is a monitoring degradation, not a correctness failure — better
/// to keep the workload running.
///
/// Bounded with a 10s timeout (same as the auto-create + register
/// path) so a wedged session-task can't stall workload startup.
fn inject_workload_scope_token(label: &str, qid: &str) {
    let cli = match find_session_task_cli() {
        Some(c) => c,
        None => {
            tracing::warn!(
                label = %label,
                qid = %qid,
                "session-task CLI not found; skipping workload scope-token injection \
                 (worktask_queue_progress_age_seconds will not be emitted)"
            );
            return;
        }
    };
    let token = format!("workload:{label}");
    let args = vec![
        "queue".to_string(),
        "update-scope".to_string(),
        qid.to_string(),
        token.clone(),
    ];
    match run_session_task_with_timeout(&cli, &args, 10) {
        Ok(out) if out.status.success() => {
            tracing::debug!(
                label = %label,
                qid = %qid,
                token = %token,
                "injected workload scope token onto queue item"
            );
        }
        Ok(out) => {
            tracing::warn!(
                label = %label,
                qid = %qid,
                token = %token,
                rc = ?out.status.code(),
                stderr = %String::from_utf8_lossy(&out.stderr).trim(),
                "queue update-scope failed; workload continues without scope-token injection"
            );
        }
        Err(e) => {
            tracing::warn!(
                label = %label,
                qid = %qid,
                token = %token,
                error = %e,
                "queue update-scope errored; workload continues without scope-token injection"
            );
        }
    }
}

/// Run `session-task` with a wall-clock timeout. Returns the full
/// `Output` (status + stdout + stderr). On timeout the child is killed
/// and we return ErrorKind::TimedOut.
fn run_session_task_with_timeout(
    cli: &Path,
    args: &[String],
    timeout_secs: u64,
) -> std::io::Result<std::process::Output> {
    use std::time::{Duration, Instant};
    let mut child = std::process::Command::new(cli)
        .args(args)
        .stdin(std::process::Stdio::null())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()?;

    let deadline = Instant::now() + Duration::from_secs(timeout_secs);
    loop {
        match child.try_wait()? {
            Some(_status) => {
                // wait_with_output consumes the child; child.wait_with_output
                // is the canonical way to harvest stdout/stderr after exit.
                return child.wait_with_output();
            }
            None => {
                if Instant::now() >= deadline {
                    let _ = child.kill();
                    return Err(std::io::Error::new(
                        std::io::ErrorKind::TimedOut,
                        format!("session-task timed out after {timeout_secs}s"),
                    ));
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        }
    }
}

fn read_exit_code(label: &str) -> Option<i32> {
    let path = exit_file(label);
    let s = fs::read_to_string(path).ok()?;
    s.trim().parse::<i32>().ok()
}

fn print_tail(path: &Path, n: usize) {
    if let Ok(data) = fs::read_to_string(path) {
        let lines: Vec<&str> = data.lines().collect();
        let start = lines.len().saturating_sub(n);
        for line in &lines[start..] {
            println!("{line}");
        }
    }
}

/// One row of a `/proc` snapshot: the process-hierarchy facts
/// `workload kill` reasons over.
///
/// `sid` is carried alongside `pgid` because the wrapper's payload is
/// launched under `setsid`, so the payload's process-group leader is
/// also a SESSION leader (`pid == pgid == sid`). That triple-equality is
/// the cheap sanity check that a recorded `.pgid` sidecar still refers
/// to *our* process group and not to a recycled pid (see
/// `recorded_pgid_is_plausible`).
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ProcRow {
    pub pid: i32,
    pub ppid: i32,
    pub pgid: i32,
    pub sid: i32,
}

/// Parse one `/proc/<pid>/stat` line into a `ProcRow`. Pure (no I/O) so
/// the field-offset arithmetic is unit-testable.
///
/// Layout is `pid (comm) state ppid pgrp session ...`. `comm` is
/// process-controlled and may contain spaces AND parentheses
/// (`sleep (evil) x`), so the split point is the LAST `)` in the line,
/// never the first — a naive `split_whitespace()` mis-indexes every
/// field for any process whose name has a space in it.
pub fn parse_proc_stat(content: &str) -> Option<ProcRow> {
    let open = content.find('(')?;
    let close = content.rfind(')')?;
    if close < open {
        return None;
    }
    let pid: i32 = content[..open].trim().parse().ok()?;
    let rest: Vec<&str> = content[close + 1..].split_whitespace().collect();
    // rest[0] = state, rest[1] = ppid, rest[2] = pgrp, rest[3] = session
    let ppid: i32 = rest.get(1)?.parse().ok()?;
    let pgid: i32 = rest.get(2)?.parse().ok()?;
    let sid: i32 = rest.get(3)?.parse().ok()?;
    Some(ProcRow {
        pid,
        ppid,
        pgid,
        sid,
    })
}

/// Snapshot every process visible in `/proc`.
///
/// Taken ONCE, up front, before any signal is sent: as soon as the first
/// process in the tree dies its children are reparented to pid 1, so a
/// ppid walk performed *after* the kill loses exactly the grandchildren
/// we are trying to reap. Snapshot first, then kill, then sweep the
/// snapshot — the ordering is the whole point.
pub fn snapshot_procs() -> Vec<ProcRow> {
    let dir = match fs::read_dir("/proc") {
        Ok(d) => d,
        Err(_) => return Vec::new(),
    };
    let mut rows = Vec::new();
    for entry in dir.flatten() {
        let name = entry.file_name();
        let name = name.to_string_lossy();
        if name.is_empty() || !name.chars().all(|c| c.is_ascii_digit()) {
            continue;
        }
        // Racy by nature: a process can exit between readdir and read.
        // A missing file just means it is already gone.
        if let Ok(content) = fs::read_to_string(format!("/proc/{name}/stat")) {
            if let Some(row) = parse_proc_stat(&content) {
                rows.push(row);
            }
        }
    }
    rows
}

/// Transitive children of `roots` (the roots themselves are NOT
/// included). Pure + cycle-safe. Order is breadth-first, which is also
/// parent-before-child — callers that want to signal bottom-up can
/// reverse it.
pub fn descendants_of(procs: &[ProcRow], roots: &[i32]) -> Vec<i32> {
    let mut by_parent: BTreeMap<i32, Vec<i32>> = BTreeMap::new();
    for row in procs {
        by_parent.entry(row.ppid).or_default().push(row.pid);
    }
    let mut seen: BTreeSet<i32> = roots.iter().copied().collect();
    let mut queue: VecDeque<i32> = roots.iter().copied().collect();
    let mut out = Vec::new();
    while let Some(pid) = queue.pop_front() {
        if let Some(children) = by_parent.get(&pid) {
            for child in children {
                if seen.insert(*child) {
                    out.push(*child);
                    queue.push_back(*child);
                }
            }
        }
    }
    out
}

/// Every pid in the snapshot belonging to one of `pgids`. Pure.
///
/// This is what catches a **double fork**: a process that detached from
/// the ppid chain but stayed in the process group is invisible to
/// `descendants_of` and visible here.
pub fn members_of_pgids(procs: &[ProcRow], pgids: &[i32]) -> Vec<i32> {
    let wanted: BTreeSet<i32> = pgids.iter().copied().collect();
    procs
        .iter()
        .filter(|r| wanted.contains(&r.pgid))
        .map(|r| r.pid)
        .collect()
}

/// Distinct process groups spanned by `pids`, minus `protected`. Pure.
///
/// Signalling the GROUP rather than the pids is what makes the teardown
/// race-free: anything the doomed tree forks between the snapshot and
/// the signal inherits its parent's pgid and dies with the group.
pub fn pgids_of(procs: &[ProcRow], pids: &[i32], protected: &BTreeSet<i32>) -> Vec<i32> {
    let wanted: BTreeSet<i32> = pids.iter().copied().collect();
    let mut out: BTreeSet<i32> = BTreeSet::new();
    for row in procs {
        if wanted.contains(&row.pid) && row.pgid > 1 && !protected.contains(&row.pgid) {
            out.insert(row.pgid);
        }
    }
    out.into_iter().collect()
}

/// Is a recorded `.pgid` sidecar still trustworthy?
///
/// The sidecar is written by the wrapper and removed on wrapper exit,
/// but a crashed wrapper can leave one behind and pids DO get recycled —
/// signalling a stale group would kill an innocent bystander's tree. The
/// wrapper's payload leader is created under `setsid`, so it satisfies
/// `pid == pgid == sid`; a recycled pid almost never does. Pure.
pub fn recorded_pgid_is_plausible(procs: &[ProcRow], pgid: i32) -> bool {
    if pgid <= 1 {
        return false;
    }
    procs
        .iter()
        .any(|r| r.pid == pgid && r.pgid == pgid && r.sid == pgid)
}

/// What `kill_tree` did, so the caller can report it and set an exit code.
#[derive(Debug, Default, Clone, PartialEq, Eq)]
pub struct KillTreeReport {
    /// Process groups that were signalled.
    pub pgids: Vec<i32>,
    /// Individual pids that were signalled (a superset of the group
    /// members known at snapshot time).
    pub pids: Vec<i32>,
    /// Targets confirmed gone after the SIGKILL sweep.
    pub killed: Vec<i32>,
    /// Targets STILL ALIVE after the SIGKILL sweep (unkillable D-state,
    /// or something we lacked permission to signal). Non-empty means
    /// `workload kill` reports failure.
    pub survived: Vec<i32>,
}

/// State character (field 3) of a `/proc/<pid>/stat` line. Pure.
pub fn parse_proc_state(content: &str) -> Option<char> {
    let close = content.rfind(')')?;
    content[close + 1..]
        .split_whitespace()
        .next()?
        .chars()
        .next()
}

/// Is this pid still RUNNING?
///
/// A zombie counts as dead: it holds no CPU, no files and no locks, it
/// is just a exit-status slot its parent has not read yet. Treating `Z`
/// as alive would make every killed direct child of the caller look like
/// a survivor and turn `workload kill` permanently red.
fn proc_alive(pid: i32) -> bool {
    if pid <= 0 {
        return false;
    }
    match fs::read_to_string(format!("/proc/{pid}/stat")) {
        // Unparseable but present: assume alive (fail safe — we would
        // rather re-signal than under-report a survivor).
        Ok(s) => parse_proc_state(&s).map(|st| st != 'Z').unwrap_or(true),
        Err(_) => false,
    }
}

/// TERM -> grace -> KILL a whole process tree, then VERIFY.
///
/// Contract (the thing the 2026-08-22 incident needed and the old
/// `kill_pane_tree` did not provide):
///
///   1. **Snapshot first.** `descendants_of` is computed BEFORE any
///      signal, because the first kill reparents everything below it.
///   2. **Signal the process GROUP**, not just the pids — that sweeps up
///      double-forked children and anything spawned mid-teardown.
///   3. **Grace, then SIGKILL.** A driver script gets a chance to shut
///      its own children down cleanly before we escalate.
///   4. **Re-snapshot before escalating**, so children spawned during
///      the grace window (a respawning driver loop — exactly the
///      incident's failure mode) land in the SIGKILL set.
///   5. **Verify and report.** Survivors are returned, not swallowed.
///
/// `protected` is a hard denylist of pids/pgids that must never be
/// signalled (this process, its group and session, the tmux pane shell
/// and its group, pid 1).
pub fn kill_tree(
    roots: &[i32],
    recorded_pgid: Option<i32>,
    protected: &BTreeSet<i32>,
    grace: Duration,
) -> KillTreeReport {
    use nix::sys::signal::{killpg, Signal};
    use nix::unistd::Pid;

    let procs = snapshot_procs();

    // --- Target set: ppid-chain descendants + process-group members ---
    let mut targets: BTreeSet<i32> = descendants_of(&procs, roots).into_iter().collect();
    if let Some(pg) = recorded_pgid {
        targets.extend(members_of_pgids(&procs, &[pg]));
    }
    // Roots that are themselves part of the workload (the payload's
    // session leader) must die too; the pane shell is passed as a root
    // for the descendant walk but is listed in `protected` because tmux
    // `kill-pane` owns its teardown.
    for root in roots {
        targets.insert(*root);
    }
    targets.retain(|p| *p > 1 && !protected.contains(p));

    let target_vec: Vec<i32> = targets.iter().copied().collect();
    let mut pgids: BTreeSet<i32> = pgids_of(&procs, &target_vec, protected)
        .into_iter()
        .collect();
    if let Some(pg) = recorded_pgid {
        if pg > 1 && !protected.contains(&pg) {
            pgids.insert(pg);
        }
    }

    // Everything else already sharing a doomed group is a target too —
    // that is how a double-forked child (ppid reparented to 1, group
    // kept) gets both signalled AND reported instead of silently
    // outliving the kill.
    let pgid_vec_pre: Vec<i32> = pgids.iter().copied().collect();
    for pid in members_of_pgids(&procs, &pgid_vec_pre) {
        if pid > 1 && !protected.contains(&pid) {
            targets.insert(pid);
        }
    }

    let signal_all = |pgids: &BTreeSet<i32>, pids: &BTreeSet<i32>, sig: Signal| {
        for pg in pgids {
            let _ = killpg(Pid::from_raw(*pg), sig);
        }
        // Bottom-up for the individual pids so a parent doesn't get a
        // chance to notice a child died and respawn it.
        for pid in pids.iter().rev() {
            let _ = nix::sys::signal::kill(Pid::from_raw(*pid), sig);
        }
    };

    signal_all(&pgids, &targets, Signal::SIGTERM);

    // --- Grace window: poll instead of sleeping the whole budget ---
    let deadline = std::time::Instant::now() + grace;
    while std::time::Instant::now() < deadline {
        if !targets.iter().any(|p| proc_alive(*p)) {
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }

    // --- Re-snapshot: a respawning driver may have forked new children
    // during the grace window. They inherit the doomed pgid (or hang off
    // a doomed pid), so pick them up before escalating.
    let procs2 = snapshot_procs();
    let pgid_vec: Vec<i32> = pgids.iter().copied().collect();
    for pid in members_of_pgids(&procs2, &pgid_vec) {
        if pid > 1 && !protected.contains(&pid) {
            targets.insert(pid);
        }
    }
    for pid in descendants_of(&procs2, &target_vec) {
        if pid > 1 && !protected.contains(&pid) {
            targets.insert(pid);
        }
    }

    signal_all(&pgids, &targets, Signal::SIGKILL);

    // SIGKILL delivery is immediate but reaping is not; give the kernel
    // a moment before declaring anything a survivor.
    for _ in 0..20 {
        if !targets.iter().any(|p| proc_alive(*p)) {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }

    let (survived, killed): (Vec<i32>, Vec<i32>) =
        targets.iter().copied().partition(|p| proc_alive(*p));

    KillTreeReport {
        pgids: pgids.into_iter().collect(),
        pids: targets.into_iter().collect(),
        killed,
        survived,
    }
}

/// Tear down everything the workload `label` (running in tmux pane
/// `pane_id`) spawned: the wrapper's sidecars, the `setsid` payload
/// group recorded in the `.pgid` sidecar, and every descendant of both.
///
/// Replaces the old `kill_pane_tree`, which walked only the pane shell's
/// DIRECT children and computed the remaining descendants AFTER killing
/// them — so the payload (launched via `setsid --wait`, hence in its own
/// session, and under `script(1)`, which puts the real command in a
/// SECOND session again) was reparented to pid 1 and survived. On
/// 2026-08-22 a killed render workload's driver script kept running and
/// eleven of its children had to be reaped by hand.
fn kill_workload_tree(label: &str, pane_id: &str, grace: Duration) -> KillTreeReport {
    let shell_pid: Option<i32> = Command::new("tmux")
        .args(["list-panes", "-t", pane_id, "-F", "#{pane_pid}"])
        .output()
        .ok()
        .filter(|o| o.status.success())
        .and_then(|o| {
            String::from_utf8_lossy(&o.stdout)
                .trim()
                .parse::<i32>()
                .ok()
        });

    kill_workload_tree_with(label, shell_pid, read_recorded_pgid(label), grace)
}

/// The signal-denylist half of a workload teardown: pids/pgids that must
/// NEVER be signalled — this process, its group, session and parent,
/// pid 1, and the tmux pane shell plus the group it may share with the
/// tmux session.
///
/// Extracted from `kill_workload_tree` so every teardown caller
/// (`workload kill` and `task init --recreate --force`) gets a byte-
/// identical denylist, and so a test can build the REAL one rather than
/// an approximation of it.
pub fn kill_protected_set(procs: &[ProcRow], pane_shell_pid: Option<i32>) -> BTreeSet<i32> {
    let self_pid = std::process::id() as i32;
    let self_row = procs.iter().find(|r| r.pid == self_pid).copied();

    let mut protected: BTreeSet<i32> = BTreeSet::new();
    protected.insert(0);
    protected.insert(1);
    protected.insert(self_pid);
    if let Some(row) = self_row {
        // Never signal our own group/session — that would kill the
        // caller (and, when invoked from the daemon, the daemon).
        protected.insert(row.pgid);
        protected.insert(row.sid);
        protected.insert(row.ppid);
    }
    if let Some(pid) = pane_shell_pid {
        // The pane shell is a descendant ROOT (we want its children) but
        // tmux `kill-pane` / `kill-session` owns its own teardown, and
        // its pgid may be shared with the tmux session — signalling that
        // group would take out unrelated panes.
        protected.insert(pid);
        if let Some(row) = procs.iter().find(|r| r.pid == pid) {
            protected.insert(row.pgid);
        }
    }
    protected
}

/// Tear down the process tree of workload `label` given an already-known
/// pane shell pid and an already-read `.pgid` sidecar value.
///
/// This is THE shared teardown routine. `workload kill` reaches it via
/// [`kill_workload_tree`] (which resolves the pane shell pid from tmux
/// and reads the sidecar off disk); `task init --recreate --force`
/// reaches it through the same path, once per workload pane it is about
/// to destroy, so a recreate can no longer leave a payload tree running
/// after the tmux session is gone. Taking the two inputs as parameters
/// also lets a behavioural test drive the real routine against a
/// tempdir-backed wrapper instead of the production workload-state dir.
///
/// `recorded_pgid` is the RAW sidecar value; staleness is checked here
/// (a recycled pid is only trusted while it is still a live session
/// leader) so no caller can forget to.
pub fn kill_workload_tree_with(
    label: &str,
    pane_shell_pid: Option<i32>,
    recorded_pgid: Option<i32>,
    grace: Duration,
) -> KillTreeReport {
    let procs = snapshot_procs();
    let protected = kill_protected_set(&procs, pane_shell_pid);

    let recorded = recorded_pgid.filter(|pg| {
        let ok = recorded_pgid_is_plausible(&procs, *pg);
        if !ok {
            eprintln!(
                "warning: recorded pgid {pg} for workload '{label}' is stale or not a \
                 session leader — falling back to the pane descendant walk"
            );
        }
        ok
    });

    let mut roots: Vec<i32> = Vec::new();
    if let Some(pid) = pane_shell_pid {
        roots.push(pid);
    }
    if let Some(pg) = recorded {
        roots.push(pg);
    }
    if roots.is_empty() {
        return KillTreeReport::default();
    }

    kill_tree(&roots, recorded, &protected, grace)
}

/// Build the wrapper bash script that runs the workload command in the
/// `tasks` tmux pane. Pure function (no I/O, no globals) so it can be
/// unit-tested. The wrapper:
///
///   * Traps INT/TERM (fatfinger-proof against accidental Ctrl-C in the
///     pane).
///   * Writes header / footer lines straight to `<label>.output` with no
///     timestamp prefix — they already carry their own absolute time in
///     their text (`Started: <iso>`, `DONE … at <iso>`), and the
///     `Command:` echo can itself be multi-line.
///   * Pipes the PAYLOAD's combined output through `claude-watch workload
///     stamp`, so every log line in `<label>.output` starts with
///     `date -Iseconds`. queue-minisite splits that prefix back off and
///     renders it as the log's own time. `stamp` prefixes at segment
///     START and never buffers a segment, which is what the old
///     `ts | tee` chain got wrong (see the next bullet); `WORKLOAD_STAMP=0`
///     opts out, and a binary whose `stamp` probe does not echo the probe
///     line back is not given the pipe at all.
///   * Runs the user's command under `script -q -f -e -c '...' /dev/null`
///     so it sees a PTY on stdout. WITHOUT this, progress-emitting tools
///     like `rsync --progress`, `curl`, `wget --progress`, `pv` either
///     suppress progress entirely (they detect non-tty) OR emit only
///     `\r`-separated frames that the old `ts | tee` chain buffered
///     until a final `\n` — so all the in-flight progress for one file
///     accumulated and only flushed when the file finished. Users saw
///     "rows updating between files, not during them" in the queue dashboard.
///     With a PTY, rsync emits `\r`-separated frames continuously AND
///     `script -f` flushes after every write; the bytes flow straight
///     through `tee` (no `\n`-buffered `ts` in front of it) into the
///     .output file, where queue-minisite's `_split_cr_lf_segments`
///     splitter (PR #133) picks them up as transient SSE frames in
///     real time. Opt out with `WORKLOAD_PTY=0` for the rare consumer
///     that genuinely needs a non-tty stdout (CI scripts that test
///     tty-aware branches).
///   * Echoes a header (`=== workload: <label> ===` etc.), runs the
///     command via `setsid --wait bash -c '<record pgid>; exec script ...'`,
///     captures the exit code, writes `<label>.exit`, and emits the
///     `workload-done` claude-event via the embedded `claude-watch
///     workload emit-done` subcommand.
///   * Records the payload's process-group id in `<label>.pgid` (written
///     by the setsid'd bash itself, since `setsid --wait` forks and the
///     wrapper therefore cannot see the new sid) and removes it again on
///     exit. `workload kill` needs it to signal the whole GROUP.
///
/// **Editing hazard — the EXIT trap.** Its body is one single-quoted
/// bash word and the interpolated paths inside it are themselves
/// single-quoted, so the quoting is only balanced as long as nothing
/// else in that body contains an apostrophe or a backtick. A comment
/// with a possessive in it turns the trap into a syntax error and every
/// workload exits 2. `wrapper_script_runtime_pets_and_cleans_runtime_heartbeat`
/// (which actually RUNS the generated wrapper) is the test that catches it.
fn build_wrapper_script(
    label: &str,
    command: &str,
    out_path: &Path,
    exit_path: &Path,
    runtime_heartbeat_path: &Path,
    pgid_path: &Path,
    exe_path: &str,
    queue_id: Option<&str>,
) -> String {
    let out_q = shell_quote(&out_path.to_string_lossy());
    let exit_q = shell_quote(&exit_path.to_string_lossy());
    let pgid_q = shell_quote(&pgid_path.to_string_lossy());
    let rt_hb_q = shell_quote(&runtime_heartbeat_path.to_string_lossy());
    let rt_hb_dir_q = shell_quote(
        &runtime_heartbeat_path
            .parent()
            .map(|p| p.to_string_lossy().to_string())
            .unwrap_or_default(),
    );
    let cmd_q = shell_quote(command);
    let label_q = shell_quote(label);
    let exe_q = shell_quote(exe_path);
    // GENERIC host-exec env injection path (see host_exec_env_path()). Resolved
    // here (respecting CW_HOST_EXEC_ENV, else the default under ~/.config) and
    // baked shell-quoted into the wrapper, which sources it best-effort so the
    // user command inherits whatever KEY=VALUE the operator configured. cw
    // references no specific tool.
    let hee_path_q = shell_quote(&host_exec_env_path().to_string_lossy());
    // Inner command strings passed as a single argument to `script -q
    // -f -c <STR>` (or to `bash -c <STR>` in the no-PTY fallback). The
    // inner string is what the PTY-wrapped shell will parse, so it
    // must itself be a valid bash command line. We compose it as
    // `bash -c '<user-cmd>'` so the original user command runs in its
    // own bash with no re-quoting needed; then we shell-quote the
    // whole thing ONCE more so the wrapper's `INNER_CMD=<...>`
    // assignment lands a clean literal.
    let inner_cmd_lb = format!("PYTHONUNBUFFERED=1 stdbuf -oL -eL bash -c {cmd_q}");
    let inner_cmd_raw = format!("bash -c {cmd_q}");
    let inner_cmd_lb_q = shell_quote(&inner_cmd_lb);
    let inner_cmd_raw_q = shell_quote(&inner_cmd_raw);
    // When the workload is bound to a queue item (auto-created in
    // `cmd_run` OR explicitly supplied via --queue-id), append the qid
    // to the emit-done call so the wrapper-side emit carries the qid
    // into the workload-done event AND triggers the queue done/abandon
    // transition. `cmd_run` refuses to start an unbound workload, so in
    // practice `queue_id` is always Some here; the None arm survives only
    // for direct unit-test renders of the template.
    let queue_id_emit_arg = match queue_id {
        Some(qid) => format!(" --queue-id {}", shell_quote(qid)),
        None => String::new(),
    };
    // QUEUE heartbeat sidecar (third heartbeat, and the only one the
    // WORK QUEUE itself reads). Pats `session-task queue heartbeat <qid>`
    // on a timer for as long as the wrapped command runs, so a
    // fire-and-forget `workload run` keeps its bound queue item's
    // `last_heartbeat_at` fresh without anybody sitting in `workload
    // babysit`. See QUEUE_HEARTBEAT_INTERVAL_SECS for the failure this
    // closes.
    //
    // Deliberately NOT `--pid`: `session-task queue heartbeat` leaves
    // `pid` alone by default, and stamping this sidecar's ephemeral shell
    // pid would re-create the same false "owner is gone" reading the
    // moment the shell was replaced. Liveness for a workload item is "the
    // wrapper is still running", which is exactly what the presence of
    // these pats means.
    //
    // Resolved at RENDER time (this process has the operator's PATH and
    // HOME; a tmux pane may not) and baked in shell-quoted, with a
    // runtime existence probe so a host without the CLI silently skips
    // the sidecar instead of spawning a loop that can never succeed.
    let queue_heartbeat_block = match queue_id {
        Some(qid) => {
            let cli = find_session_task_cli()
                .map(|p| p.to_string_lossy().to_string())
                .unwrap_or_else(|| "session-task".to_string());
            let cli_q = shell_quote(&cli);
            let qid_q = shell_quote(qid);
            format!(
                "QUEUE_HEARTBEAT_PID=\n\
                 if [ \"${{WORKLOAD_QUEUE_HEARTBEAT:-1}}\" != \"0\" ]; then\n\
                 if [ -x {cli_q} ] || command -v {cli_q} >/dev/null 2>&1; then\n\
                 WORKLOAD_QHB_CLI={cli_q} WORKLOAD_QHB_QID={qid_q} setsid bash -c 'while true; do\n\
                 sleep \"${{WORKLOAD_QUEUE_HEARTBEAT_INTERVAL_SECS:-{interval}}}\"\n\
                 \"$WORKLOAD_QHB_CLI\" queue heartbeat \"$WORKLOAD_QHB_QID\" >/dev/null 2>&1 || true\n\
                 done' </dev/null >/dev/null 2>&1 &\n\
                 QUEUE_HEARTBEAT_PID=$!\n\
                 fi\n\
                 fi",
                cli_q = cli_q,
                qid_q = qid_q,
                interval = QUEUE_HEARTBEAT_INTERVAL_SECS,
            )
        }
        // No bound queue item — unreachable from `cmd_run`, which
        // refuses to start unbound. The variable is still initialised so
        // the teardown lines below stay unconditional.
        None => "QUEUE_HEARTBEAT_PID=".to_string(),
    };
    // Per-line ISO8601 timestamp prefix. Two paths:
    //   1. `ts` from moreutils if installed — fast, native.
    //   2. Pure-bash fallback — a `while IFS= read -r line` loop calling
    //      `date -Is` per line. Slower (one fork per line) but no extra
    //      dependency. `IFS=` + `-r` preserves whitespace and backslashes
    //      verbatim.
    // The detection is in the wrapper itself so the same script works
    // on hosts with or without moreutils installed.
    format!(
        "#!/bin/bash\n\
         # Trap SIGINT/SIGTERM — fatfinger-proof against accidental Ctrl-C.\n\
         # Use `trap :` (no-op handler) NOT `trap ''` (SIG_IGN). SIG_IGN\n\
         # persists across exec into all child processes — including the\n\
         # heartbeat sidecar — so `kill -TERM` to that sidecar would be\n\
         # silently ignored. POSIX: signals inherited as SIG_IGN cannot\n\
         # be reset by the child via `trap`. A `:` handler exec-resets\n\
         # to SIG_DFL in children. Verified during q-2026-05-05-8aae\n\
         # bring-up — without this, the EXIT-trap kill of the heartbeat\n\
         # sidecar fires but the sidecar lives on with PPID=1.\n\
         trap : INT TERM\n\
         # GENERIC host-exec env injection: source the operator-configured\n\
         # KEY=VALUE env config (a file, or every file in a dir) with set -a\n\
         # so the exported vars reach the user command below. Best-effort:\n\
         # missing path is a silent no-op; a source error never aborts the\n\
         # workload (guarded with || true). cw knows no specific tool -- this\n\
         # is pure operator config (e.g. a shell-history capture bracket).\n\
         __hee={hee_path_q}\n\
         if [ -f \"$__hee\" ]; then\n\
           set -a; . \"$__hee\" 2>/dev/null || true; set +a\n\
         elif [ -d \"$__hee\" ]; then\n\
           for __f in \"$__hee\"/*; do\n\
             [ -f \"$__f\" ] || continue\n\
             set -a; . \"$__f\" 2>/dev/null || true; set +a\n\
           done\n\
         fi\n\
         # NON-INTERACTIVE PAGER DEFAULTS. The pane is a TTY, so any\n\
         # pager-invoking command (git log/diff, systemctl status, man,\n\
         # apt list) would open `less` and wait forever for a keypress,\n\
         # wedging the workload at `[running]`. Default the pager vars to\n\
         # non-interactive values; `${{VAR-default}}` (no colon) only fires\n\
         # when the var is UNSET, so a value the caller (or the host-exec\n\
         # env above) set -- even an empty one -- still wins.\n\
         export GIT_PAGER=\"${{GIT_PAGER-cat}}\" PAGER=\"${{PAGER-cat}}\" MANPAGER=\"${{MANPAGER-cat}}\" SYSTEMD_PAGER=\"${{SYSTEMD_PAGER-}}\" LESS=\"${{LESS--FRX}}\"\n\
                  # Send all wrapper-side output (headers, heartbeat-related noise,\n\
         # footer) straight to {out_q}. NOTE: we deliberately do NOT pipe\n\
         # through `ts | tee` here — `ts` reads line-by-line and would\n\
         # buffer the user command's `\\r`-separated progress frames\n\
         # (rsync --progress, curl, pv, wget --progress) until a `\\n`\n\
         # arrived, defeating the live-tail SSE path. The user command\n\
         # itself runs under `script -q -f` further down, which both\n\
         # gives it a PTY (so rsync etc. emit progress at all) and\n\
         # flushes after every write, and is piped through `workload\n\
         # stamp` for per-line timestamps (a prefixer that does NOT\n\
         # buffer a segment). Header / footer lines stay unprefixed: they\n\
         # already print their own absolute time, and the `Command:` echo\n\
         # can be multi-line.\n\
         exec >> {out_q} 2>&1\n\
         echo '=== workload: {label} ==='\n\
         echo 'Started: '$(date -Iseconds)\n\
         echo 'Command: {command_escaped}'\n\
         echo '---'\n\
         # Runtime heartbeat (progress-driven). Consumed by the\n\
         # claude-watch daemon's stuck-detection suppression path — see\n\
         # `policy::workload_heartbeat_fresh`. While ANY workload's file\n\
         # under {rt_hb_dir_q} has mtime within the daemon's\n\
         # `workload_heartbeat_max_age_secs` window (default 60s), the\n\
         # daemon SUPPRESSES heartbeat-stale + prolonged-thinking alerts\n\
         # on the assumption the main loop is legitimately waiting on an\n\
         # out-of-band long-running workload that is MAKING PROGRESS.\n\
         #\n\
         # PROGRESS = the workload's combined stdout+stderr (everything\n\
         # the wrapper has already redirected to {out_q} via the\n\
         # `exec >> {out_q} 2>&1` above) is GROWING. Polling the file\n\
         # size on a fixed interval (default 30s) is dirt-cheap, picks up\n\
         # both line- and progress-frame (`\\r`) writes the wrapped\n\
         # command makes, and naturally debounces (one heartbeat touch\n\
         # per interval at most, regardless of output rate).\n\
         #\n\
         # If the wrapped command hangs (no new bytes for N intervals)\n\
         # the heartbeat goes stale -> daemon suppression lifts -> the\n\
         # real stuck state surfaces. This is the intended behavior --\n\
         # the original PR #208 design was a dumb timer that touched the\n\
         # heartbeat unconditionally, giving false-confidence whenever\n\
         # the wrapper was alive but its child had hung.\n\
         #\n\
         # The initial touch BEFORE the poll loop covers warm-up: a\n\
         # daemon check that races the very-first second of the workload\n\
         # sees a fresh heartbeat even if the wrapped command hasn't\n\
         # emitted anything yet.\n\
         #\n\
         # Set WORKLOAD_RUNTIME_HEARTBEAT=0 to disable (e.g. for tests).\n\
         #\n\
         # Edge case (intentionally NOT papered over): a workload that\n\
         # legitimately runs silent for long stretches (e.g. a `sleep\n\
         # 600` in a script) will trip stuck-detection. That's a design\n\
         # fact, not a bug -- if the operator wants suppression during\n\
         # silent stretches the workload itself should emit periodic\n\
         # progress lines.\n\
         RUNTIME_HEARTBEAT_PID=\n\
         if [ \"${{WORKLOAD_RUNTIME_HEARTBEAT:-1}}\" != \"0\" ]; then\n\
             # Ensure the runtime heartbeat dir exists. `/run/claude/` is\n\
             # uid-1000 owned tmpfs in prod, but be defensive — if mkdir\n\
             # fails (e.g. running under a different uid in a test rig)\n\
             # silently skip the runtime heartbeat. Fail-soft: the\n\
             # workload still runs, only daemon suppression is degraded.\n\
             if mkdir -p {rt_hb_dir_q} 2>/dev/null; then\n\
                 # Initial touch + atomic mv mirrors the slow heartbeat\n\
                 # — a daemon check on the same tick reads a non-empty\n\
                 # file with a current mtime. Covers the warm-up window\n\
                 # before the wrapped command produces output.\n\
                 date -Iseconds > {rt_hb_q}.tmp 2>/dev/null && mv -f {rt_hb_q}.tmp {rt_hb_q} 2>/dev/null || true\n\
                 # Pass paths via env vars so the inner `bash -c '...'`\n\
                 # body doesn't have to nest single-quoted shell-escape\n\
                 # (same trick as the slow-heartbeat sidecar above).\n\
                 # `WORKLOAD_RT_HB_OUTPUT` is the workload's combined\n\
                 # stdout+stderr file; the sidecar polls its size and\n\
                 # only re-touches the heartbeat when it has grown.\n\
                 # `stat -c %s` is the cheap path; if the output file is\n\
                 # missing (e.g. racy startup) we treat size as 0 and\n\
                 # try again on the next tick.\n\
                 WORKLOAD_RT_HB_FILE={rt_hb_q} WORKLOAD_RT_HB_OUTPUT={out_q} setsid bash -c '\n\
                     prev_size=$(stat -c %s \"$WORKLOAD_RT_HB_OUTPUT\" 2>/dev/null || echo 0)\n\
                     while true; do\n\
                         sleep \"${{WORKLOAD_RUNTIME_HEARTBEAT_INTERVAL_SECS:-30}}\"\n\
                         cur_size=$(stat -c %s \"$WORKLOAD_RT_HB_OUTPUT\" 2>/dev/null || echo 0)\n\
                         if [ \"$cur_size\" != \"$prev_size\" ]; then\n\
                             date -Iseconds > \"$WORKLOAD_RT_HB_FILE.tmp\" 2>/dev/null && mv -f \"$WORKLOAD_RT_HB_FILE.tmp\" \"$WORKLOAD_RT_HB_FILE\" 2>/dev/null || true\n\
                             prev_size=$cur_size\n\
                         fi\n\
                     done\n\
                 ' </dev/null >/dev/null 2>&1 &\n\
                 RUNTIME_HEARTBEAT_PID=$!\n\
             fi\n\
         fi\n\
         # QUEUE heartbeat sidecar. Pats the BOUND QUEUE ITEM (not a file)\n\
         # every ${{WORKLOAD_QUEUE_HEARTBEAT_INTERVAL_SECS:-{queue_heartbeat_interval}}} seconds, so a\n\
         # fire-and-forget workload keeps its own `last_heartbeat_at` fresh\n\
         # with no agent babysitting it. Empty when the workload has no\n\
         # bound queue id. Sleeps FIRST: registration already stamped a\n\
         # fresh timestamp, and an immediate pat would race it.\n\
         #\n\
         # This is a LIVENESS signal, never a progress one -- it says the\n\
         # wrapper is still alive, which is exactly the question the\n\
         # orphan check asks. The progress heartbeat above stays\n\
         # output-growth-driven on purpose; pat it on a timer and a wedged\n\
         # silent workload would look healthy forever.\n\
         {queue_heartbeat_block}\n\
         # Reap EVERY heartbeat sidecar on any wrapper exit (normal, signal, or\n\
         # tmux kill-pane). Without this the sidecars leak and keep petting\n\
         # the watchdog after the workload has died — exactly the case we\n\
         # want to detect. EXIT pseudo-signal fires unconditionally. Kill the\n\
         # whole process group (negative pid) so any in-flight `sleep` dies\n\
         # alongside the loop subshell. Also delete the runtime heartbeat\n\
         # FILE so the daemon's stuck-detection sees no leftover freshness\n\
         # (a stale mtime would self-correct via the max-age threshold,\n\
         # but explicit cleanup keeps the dir tidy + makes the test\n\
         # assertion deterministic).\n\
         trap '\n\
           if [ -n \"$RUNTIME_HEARTBEAT_PID\" ]; then kill -TERM -\"$RUNTIME_HEARTBEAT_PID\" 2>/dev/null || kill \"$RUNTIME_HEARTBEAT_PID\" 2>/dev/null || true; fi\n\
           if [ -n \"$QUEUE_HEARTBEAT_PID\" ]; then kill -TERM -\"$QUEUE_HEARTBEAT_PID\" 2>/dev/null || kill \"$QUEUE_HEARTBEAT_PID\" 2>/dev/null || true; fi\n\
           rm -f {rt_hb_q} {rt_hb_q}.tmp 2>/dev/null || true\n\
           rm -f {pgid_q} {pgid_q}.tmp 2>/dev/null || true\n\
         ' EXIT\n\
         # Force line-buffered stdio for the workload command's stdout+stderr.\n\
         # Without this, programs whose stdout is a pipe (everything here, since\n\
         # we redirect through `>(ts | tee)`) flip to BLOCK buffering by\n\
         # default — `printf`/`puts` accumulate 4-8KB before flushing. The\n\
         # .output file then grows in chunks and the SSE tail through\n\
         # queue-minisite arrives in chunks at the browser.\n\
         #\n\
         # Two layers, since different runtimes use different buffers:\n\
         #   * `stdbuf -oL -eL` flips libc stdio to line-buffered via\n\
         #     `LD_PRELOAD=libstdbuf.so`. Covers C/C++ programs using\n\
         #     libc stdio (printf, fwrite, puts) — Bash builtins, most\n\
         #     coreutils, common CLI tools. LD_PRELOAD propagates to\n\
         #     children so a single wrap at the outer `bash` covers the\n\
         #     whole subtree.\n\
         #   * `PYTHONUNBUFFERED=1` (env, inherited by children). Python\n\
         #     uses its OWN io buffer, not libc stdio, so stdbuf is a\n\
         #     no-op for it; this env var is the Python-specific flip.\n\
         #     `PYTHONUNBUFFERED=1` is equivalent to `python -u`.\n\
         #\n\
         # Neither helps Rust/Go binaries that bypass libc (they use\n\
         # direct write() syscalls + their own buffers) or programs\n\
         # that explicitly call setvbuf() — but it's the right default\n\
         # for the common case (Python, shell, C tools).\n\
         # WORKLOAD_LINE_BUFFER=0 opts out of both.\n\
         #\n\
         # PTY wrap: run the user command inside `script -q -f -e -c '...'\n\
         # /dev/null` so it sees a real PTY on stdout. This is the only\n\
         # way to get `\\r`-separated progress frames (rsync --progress,\n\
         # curl, wget --progress, pv) into the .output file in real\n\
         # time — without a PTY, rsync silently suppresses progress and\n\
         # curl/pv switch to `\\n`-terminated summary output. `-q` quiets\n\
         # script's own start/done banner; `-f` flushes the PTY output\n\
         # after every write so bytes hit fd1 immediately; `-e`/`--return`\n\
         # makes `script` exit with the child's exit code so the\n\
         # wrapper's `EC=$?` captures the user command's real rc instead\n\
         # of always seeing 0 (without `-e`, script's own success masks\n\
         # `false`/`exit 7`/etc., which then mis-routes the queue\n\
         # transition to `done` rather than `abandoned`). The typescript\n\
         # argument is /dev/null — we don't want script's typescript\n\
         # file, we just want its PTY-to-stdout passthrough.\n\
         # WORKLOAD_PTY=0 opts out (e.g. for tests that want a non-tty\n\
         # stdout, or commands that misbehave under a PTY).\n\
         # Build the inner command string. `script -q -f -e -c <STR>` takes\n\
         # ONE string argument that gets passed to /bin/sh -c, so we need\n\
         # to assemble the line-buffer prefix + the user command into a\n\
         # single bash-parseable string. Rust assembles `INNER_CMD_LB`\n\
         # (with stdbuf wrap) and `INNER_CMD_RAW` (without) at template-\n\
         # render time; the wrapper picks one at runtime.\n\
         if [ \"${{WORKLOAD_LINE_BUFFER:-1}}\" != \"0\" ] && command -v stdbuf >/dev/null 2>&1; then\n\
             INNER_CMD={inner_cmd_lb_q}\n\
         else\n\
             INNER_CMD={inner_cmd_raw_q}\n\
         fi\n\
         # Record the payload's process-group id so `workload kill` can\n\
         # tear down the WHOLE tree instead of just this pane.\n\
         #\n\
         # `setsid --wait` FORKS, so the new session/pgid it creates is\n\
         # not knowable from this shell — `$!` would be setsid's own pid,\n\
         # whose child lives in a different session entirely. So we hand\n\
         # the inner bash the job: after setsid() it IS the session\n\
         # leader, so its own `$$` is simultaneously its pid, its pgid\n\
         # and its sid. It writes that id (tmp + atomic mv, same as the\n\
         # heartbeats, so a concurrent reader never sees a half-written\n\
         # file) and then `exec`s the real payload — exec preserves the\n\
         # pid, so the recorded id stays correct for the whole run.\n\
         #\n\
         # Note `script(1)` puts the wrapped command in a SECOND session\n\
         # of its own (it needs a controlling tty for the pty). The\n\
         # recorded pgid is `script`'s; the killer walks descendants from\n\
         # it to reach the inner session, which is why it records the\n\
         # leader pid rather than only the group.\n\
         #\n\
         # Paths go through the environment so the single-quoted inner\n\
         # body needs no nested shell-escaping (same trick as the\n\
         # heartbeat sidecars above).\n\
         export WORKLOAD_PGID_FILE={pgid_q}\n\
         export WORKLOAD_INNER_CMD=\"$INNER_CMD\"\n\
         WORKLOAD_RECORD_PGID='echo $$ > \"$WORKLOAD_PGID_FILE.tmp\" 2>/dev/null && mv -f \"$WORKLOAD_PGID_FILE.tmp\" \"$WORKLOAD_PGID_FILE\" 2>/dev/null || true'\n\
         # PAYLOAD COMMAND, assembled into a variable first so the stamping\n\
         # and non-stamping branches below run the SAME payload — the PTY\n\
         # choice and the timestamp choice are independent. The value is a\n\
         # literal string for the inner bash to parse, so the\n\
         # `$WORKLOAD_INNER_CMD` inside it must NOT be expanded here; it is\n\
         # not, because a parameter expansion is never rescanned for further\n\
         # expansions.\n\
         if [ \"${{WORKLOAD_PTY:-1}}\" != \"0\" ] && command -v script >/dev/null 2>&1; then\n\
             WORKLOAD_PAYLOAD='exec script -q -f -e -c \"$WORKLOAD_INNER_CMD\" /dev/null'\n\
         else\n\
             WORKLOAD_PAYLOAD='exec bash -c \"$WORKLOAD_INNER_CMD\"'\n\
         fi\n\
         # PER-LINE TIMESTAMPS. Pipe the payload's output through `claude-watch\n\
         # workload stamp`, which prefixes the first byte of every \\n / \\r\n\
         # segment with `date -Iseconds` and NEVER buffers a segment — the one\n\
         # property `ts | tee` lacked (it held progress frames until a newline\n\
         # arrived, which is why the wrapper writes straight to the file\n\
         # otherwise). queue-minisite splits that prefix back off and shows it\n\
         # as the log's OWN time; an older unstamped file still renders, just\n\
         # without a time column.\n\
         #\n\
         # The probe RUNS the filter on a known line and checks what comes\n\
         # back, rather than asking whether the binary exists: {exe_q} is\n\
         # always there, but an older build at that path has no `stamp`\n\
         # subcommand and an exit-0 no-op would swallow the workload's entire\n\
         # output. Only something that echoes the probe line back WITH a\n\
         # leading date earns the pipe. WORKLOAD_STAMP=0 opts out.\n\
         #\n\
         # EC comes from PIPESTATUS[0] in the stamped branch — the payload's\n\
         # own status, never the filter's. The queue transition (done vs\n\
         # abandoned) is decided by it.\n\
         WORKLOAD_STAMP_OK=0\n\
         if [ \"${{WORKLOAD_STAMP:-1}}\" != \"0\" ]; then\n\
             case \"$(printf 'probe\\n' | {exe_q} workload stamp 2>/dev/null)\" in\n\
                 [0-9][0-9][0-9][0-9]-*T*' probe') WORKLOAD_STAMP_OK=1 ;;\n\
             esac\n\
         fi\n\
         if [ \"$WORKLOAD_STAMP_OK\" = \"1\" ]; then\n\
             setsid --wait bash -c \"$WORKLOAD_RECORD_PGID; $WORKLOAD_PAYLOAD\" | {exe_q} workload stamp\n\
             EC=${{PIPESTATUS[0]}}\n\
         else\n\
             setsid --wait bash -c \"$WORKLOAD_RECORD_PGID; $WORKLOAD_PAYLOAD\"\n\
             EC=$?\n\
         fi\n\
         echo ''\n\
         echo \"=== DONE (exit $EC) at $(date -Iseconds) ===\"\n\
         echo $EC > {exit_q}\n\
         # Stop the heartbeat sidecars BEFORE emit-done so the .exit + stop happen tightly.\n\
         # The runtime heartbeat goes first so the daemon's next stuck-check\n\
         # immediately sees no fresh proof-of-life (no risk of a one-tick\n\
         # window where the workload is done but suppression still active).\n\
         if [ -n \"$RUNTIME_HEARTBEAT_PID\" ]; then kill -TERM -\"$RUNTIME_HEARTBEAT_PID\" 2>/dev/null || kill \"$RUNTIME_HEARTBEAT_PID\" 2>/dev/null || true; fi\n\
         rm -f {rt_hb_q} {rt_hb_q}.tmp 2>/dev/null || true\n\
         # Stop the queue pat before emit-done: that call transitions the\n\
         # item to done/abandoned, and a pat arriving afterwards is simply\n\
         # refused (heartbeat requires status=running), but leaving the\n\
         # loop alive through the 30s keepalive sleep below would keep a\n\
         # finished workload looking live to the orphan check.\n\
         if [ -n \"$QUEUE_HEARTBEAT_PID\" ]; then kill -TERM -\"$QUEUE_HEARTBEAT_PID\" 2>/dev/null || kill \"$QUEUE_HEARTBEAT_PID\" 2>/dev/null || true; fi\n\
         # Emit claude-event for the main loop. Default-open: any failure\n\
         # here is silently swallowed — the exit-file write above is the\n\
         # source of truth for `workload wait`.\n\
         {exe_q} workload emit-done --label {label_q} --exit-code \"$EC\" --log-path {out_q}{queue_id_emit_arg} >/dev/null 2>&1 || true\n\
         sleep 30\n",
        // The "Command: " line gets the unquoted version for readability;
        // escape single quotes for the heredoc context.
        command_escaped = command.replace('\'', "'\\''"),
        inner_cmd_lb_q = inner_cmd_lb_q,
        inner_cmd_raw_q = inner_cmd_raw_q,
        queue_heartbeat_block = queue_heartbeat_block,
        queue_heartbeat_interval = QUEUE_HEARTBEAT_INTERVAL_SECS,
    )
}

/// Exit code for "this command is a long silent sleep".
pub const SILENT_SLEEP_EXIT: i32 = 5;

/// Longest bare `sleep` `workload run` accepts. Matches the 900s floor of the
/// `WorkQueueStuckSoft` alert: anything longer and silent trips it.
pub const BARE_SLEEP_MAX_SECS: u64 = 900;

/// Longest wait `workload sleep` accepts.
pub const DECLARED_SLEEP_MAX_SECS: u64 = 24 * 3600;

/// How often `workload sleep` prints. Output growth is what re-touches the
/// runtime heartbeat, so this must stay well under [`BARE_SLEEP_MAX_SECS`].
const DECLARED_SLEEP_PAT_SECS: u64 = 300;

/// Seconds `sleep`'s arguments add up to (GNU syntax: `90`, `1.5h`, `1h 30m`,
/// `infinity`). `None` when any of them is not a literal duration.
fn literal_sleep_secs(args: &[&str]) -> Option<f64> {
    args.iter().try_fold(0.0, |total, a| {
        if *a == "infinity" || *a == "inf" {
            return Some(f64::INFINITY);
        }
        let (num, mult) = match a.chars().last()? {
            's' => (&a[..a.len() - 1], 1.0),
            'm' => (&a[..a.len() - 1], 60.0),
            'h' => (&a[..a.len() - 1], 3600.0),
            'd' => (&a[..a.len() - 1], 86_400.0),
            _ => (*a, 1.0),
        };
        num.parse::<f64>().ok().map(|n| total + n * mult)
    })
}

/// Pure: the longest literal `sleep` in a workload command, either the command
/// itself or a statement of a `sh -c` script. Not a shell parser: it catches
/// the plain spellings, not loops or computed durations.
fn bare_sleep_secs(cmd: &[String]) -> Option<f64> {
    fn statement(words: &[&str]) -> Option<f64> {
        let (first, rest) = words.split_first()?;
        if Path::new(first).file_name()? != "sleep" {
            return None;
        }
        literal_sleep_secs(rest)
    }
    let words: Vec<&str> = cmd.iter().map(String::as_str).collect();
    let shell = Path::new(words.first()?).file_name()?.to_str()?;
    if !matches!(shell, "sh" | "bash" | "zsh" | "dash") {
        return statement(&words);
    }
    let flag = words
        .iter()
        .position(|w| w.starts_with('-') && !w.starts_with("--") && w.ends_with('c'))?;
    words
        .get(flag + 1)?
        .split([';', '&', '|', '\n', '(', ')'])
        .filter_map(|s| statement(&s.split_whitespace().collect::<Vec<_>>()))
        .reduce(f64::max)
}

/// Unix time `workload sleep` should wake at. `until` takes RFC 3339,
/// `YYYY-MM-DD HH:MM` or `HH:MM` (local; the next occurrence).
fn sleep_deadline(
    for_: Option<&str>,
    until: Option<&str>,
    now: chrono::DateTime<chrono::Local>,
) -> Result<i64, String> {
    use chrono::{DateTime, NaiveDateTime, NaiveTime};
    let local = |n: NaiveDateTime| n.and_local_timezone(chrono::Local).earliest();
    let deadline = match (for_, until) {
        (Some(d), None) => now.timestamp().saturating_add(parse_age_secs(d)? as i64),
        (None, Some(u)) => {
            let at = DateTime::parse_from_rfc3339(u)
                .map(|t| t.timestamp())
                .ok()
                .or_else(|| {
                    let n = NaiveDateTime::parse_from_str(u, "%Y-%m-%d %H:%M").ok()?;
                    local(n).map(|t| t.timestamp())
                })
                .or_else(|| {
                    let t = NaiveTime::parse_from_str(u, "%H:%M").ok()?;
                    let mut n = now.date_naive().and_time(t);
                    if n <= now.naive_local() {
                        n += chrono::Duration::days(1);
                    }
                    local(n).map(|t| t.timestamp())
                });
            at.ok_or_else(|| format!("invalid --until '{u}' (RFC 3339 or HH:MM)"))?
        }
        _ => return Err("give exactly one of --for or --until".to_string()),
    };
    if deadline - now.timestamp() > DECLARED_SLEEP_MAX_SECS as i64 {
        return Err("refusing to wait more than 24h; use cron instead".to_string());
    }
    Ok(deadline)
}

/// CLI: `workload sleep (--for DUR | --until T) --reason TEXT [-- CMD...]`
///
/// A DECLARED wait: prints what it is waiting for every few minutes, which
/// keeps the workload's progress heartbeat fresh, then execs `CMD` if given.
pub fn cmd_sleep(for_: Option<&str>, until: Option<&str>, reason: &str, then: &[String]) -> i32 {
    let deadline = match sleep_deadline(for_, until, chrono::Local::now()) {
        Ok(d) => d,
        Err(e) => {
            eprintln!("workload sleep: {e}");
            return 2;
        }
    };
    if reason.trim().is_empty() {
        eprintln!("workload sleep: --reason must not be empty");
        return 2;
    }
    let wake = chrono::DateTime::from_timestamp(deadline, 0)
        .map(|t| t.with_timezone(&chrono::Local).to_rfc3339())
        .unwrap_or_default();
    loop {
        let left = deadline - chrono::Local::now().timestamp();
        if left <= 0 {
            break;
        }
        println!(
            "workload sleep: waiting ({reason}) until {wake}, {}m left",
            (left + 59) / 60
        );
        std::thread::sleep(Duration::from_secs(
            (left as u64).min(DECLARED_SLEEP_PAT_SECS),
        ));
    }
    println!("workload sleep: wait over ({reason})");
    let Some((program, args)) = then.split_first() else {
        return 0;
    };
    use std::os::unix::process::CommandExt;
    let err = Command::new(program).args(args).exec();
    eprintln!("workload sleep: cannot exec {program}: {err}");
    127
}

/// CLI: `workload run <label> [--queue-id q-X] -- <command...>`
///
/// **Every workload is a queue item. There is no opt-out.** When
/// `--queue-id` is omitted, `cmd_run` auto-creates a queue row via
/// `session-task queue add --force-enqueue` (scope `workload:<label>`,
/// summary derived from the command), atomically `register`s it, and
/// binds the resulting qid to the workload — so the workload appears in
/// `session-task queue list` alongside agent queue items, and on
/// workload exit the queue item transitions to `done` (rc==0) or
/// `abandoned` (rc!=0 / killed).
///
/// Two modes, and only two:
///   * `--queue-id q-X` — bind to an existing queue item (caller has
///     already added/registered it). Auto-create is skipped; the qid is
///     used as-is.
///   * omitted — auto-create a queue row tied to the workload.
///
/// **Binding is fail-HARD.** If `session-task` cannot be located, or
/// `queue add` / the JSON parse fails, `cmd_run` refuses to start the
/// workload and returns [`QUEUE_BINDING_REQUIRED_EXIT`]. A workload with
/// no queue row is invisible to every orphan / stall check that watches
/// the queue, which is precisely the state this rule exists to prevent —
/// so an unrunnable queue layer is a startup error, never a degraded
/// mode. The `session-task` lookup is pre-flighted BEFORE the
/// replace-teardown below, so the common "queue layer unavailable" case
/// fails without having disturbed a running workload.
///
/// The retired escape hatches — `--no-queue` and the
/// `WORKLOAD_QUEUE_AUTO_CREATE=0` environment knob — are both gone as of
/// 2026-09-30. `--no-queue` is still parsed purely so it can be rejected
/// with an explanation. Do not reintroduce either.
///
/// # Replacing a live run of the same label
///
/// Re-running a label whose previous run is still going REPLACES it, as
/// it always has. What changed (2026-08-22) is that the previous run is
/// now actually torn down — the same TREE-WIDE teardown `workload kill`
/// and `task init --recreate --force` use, not a bare `tmux kill-pane`
/// that hung up the pane shell and left the payload running as an
/// orphan, appending to the `.output` file the new run was about to
/// publish under and clobbering the `.pgid` sidecar the next kill would
/// aim at.
///
/// Three ordering rules keep the replaced run from masquerading as the
/// run that replaced it:
///
///   1. **The old run's completion is marked.** It gets its usual
///      exactly-once `workload-done` with `killed=true`, plus
///      `data.reason="replaced"` and `data.replaced_by=<the new run's
///      `started_at`>` — byte-identical to the `started_at` the new
///      registry entry gets, so the two correlate exactly. Without the
///      marker it is a `killed=true` event on the same label with the
///      same log path arriving moments before the new run starts, i.e.
///      indistinguishable from the new run dying instantly.
///   2. **The new run's queue binding happens AFTER the teardown
///      returns.** Auto-create + `register` used to run first, which
///      left a window where the item being abandoned by the teardown
///      was the item the new run had just claimed. When the caller
///      supplies the SAME `--queue-id` the dying run was bound to, that
///      item is CARRIED OVER instead: left `running` for the new run
///      and reported as `data.carried_over_queue_id`, never abandoned.
///   3. **Survivors refuse the new run.** If anything outlived the
///      SIGKILL sweep, `cmd_run` returns [`KILL_SURVIVORS_EXIT`] with
///      the pids named rather than starting a second payload on a label
///      the first one is still writing to.
///
/// The teardown uses the standard kill grace ([`KILL_GRACE_SECS_DEFAULT`],
/// env [`KILL_GRACE_ENV`]); `workload run` has no `--grace` flag of its
/// own.
pub fn cmd_run(label: &str, cmd_args: &[String], queue_id: Option<&str>) -> i32 {
    if cmd_args.is_empty() {
        eprintln!("No command specified");
        return 1;
    }

    // Before anything is torn down: a refused command must not cost the
    // previous run of this label.
    if bare_sleep_secs(cmd_args).is_some_and(|s| s > BARE_SLEEP_MAX_SECS as f64) {
        eprintln!(
            "Refusing to start workload '{label}': a silent sleep over {BARE_SLEEP_MAX_SECS}s \
             looks exactly like a hang and trips the stuck-work alert.\n\
             Declare the wait instead:\n  \
             workload run {label} -- workload sleep --for 3h --reason '<why>' [-- CMD...]"
        );
        return SILENT_SLEEP_EXIT;
    }

    // PRE-FLIGHT the queue layer. Queue binding is mandatory, so a
    // missing `session-task` means this run cannot legally happen — and
    // finding that out HERE, before the replace-teardown below, means we
    // refuse without having killed a healthy previous run of the label.
    if queue_id.is_none() && find_session_task_cli().is_none() {
        eprintln!(
            "Refusing to start workload '{label}': every workload must be bound to a \
             queue item, and the `session-task` CLI could not be found on PATH, at \
             $SESSION_TASK_CLI, or at ~/bin/session-task.\n\
             Install/repair session-task, or pass --queue-id q-XXXX to bind an item \
             that already exists."
        );
        return QUEUE_BINDING_REQUIRED_EXIT;
    }
    let command: String = cmd_args
        .iter()
        .map(|a| shell_quote(a))
        .collect::<Vec<_>>()
        .join(" ");

    if !session_exists() {
        eprintln!("No '{SESSION}' tmux session. Run: claude-watch task init");
        return 1;
    }

    if let Err(e) = fs::create_dir_all(WORKLOAD_DIR) {
        eprintln!("Failed to create {WORKLOAD_DIR}: {e}");
        return 1;
    }
    // Best-effort: maintain the legacy `/tmp/claude-workloads` path as
    // a symlink so out-of-tree consumers (the docker bind-mount) keep
    // working without a coordinated multi-repo deploy. Lazy +
    // idempotent — see helper docs.
    ensure_legacy_compat_symlink();

    let out_path = output_file(label);
    let exit_path = exit_file(label);
    let runtime_heartbeat_path = runtime_heartbeat_file(label);
    let pgid_path = pgid_file(label);
    let script_path = script_file(label);
    let script_capture_path = script_capture_file(label);

    // The new run's identity, minted BEFORE the teardown so the
    // replaced run's completion event can name the run that displaced
    // it (`data.replaced_by`) with the exact string the new registry
    // entry gets.
    let started_at = chrono::Local::now().format("%Y-%m-%dT%H:%M:%S").to_string();

    // --- Replace a live run of the same label -------------------------
    //
    // TREE-WIDE, like `workload kill` and the recreate teardown. This
    // used to be a bare `tmux kill-pane`, which hangs up the pane shell
    // and leaves the payload — which lives two sessions below it
    // (`setsid --wait`, then `script(1)`) — reparented to pid 1 and
    // still running, now racing the NEW run for the same `.output` and
    // `.pgid` sidecars, with no completion event ever emitted for it and
    // its queue item stranded in `running`.
    let mut state = load_state();
    if let Some(entry) = state.get(label).cloned() {
        if pane_alive(&entry.pane_id) {
            // Carry the queue item over instead of abandoning it when
            // the replacing run was handed the SAME qid: that item is
            // about to be the NEW run's, and abandoning it here would
            // abandon live work.
            let carry_over = match (queue_id, entry.queue_id.as_deref()) {
                (Some(new), Some(old)) => new == old,
                _ => false,
            };
            println!(
                "Replacing running workload '{label}' — tearing down the \
                 previous run's process tree first"
            );
            let outcome = kill_one_workload(
                label,
                &entry,
                resolve_kill_grace(None),
                &Teardown::replaced(started_at.clone(), carry_over),
            );
            let survivors = report_kill_outcome(&outcome);
            // Drop the label either way: its pane is gone, and the
            // registry tracks panes.
            state.remove(label);
            let _ = save_state(&state);
            if survivors {
                // Starting now would put two payloads on one label:
                // both appending to `<label>.output`, both overwriting
                // `<label>.pgid`, so the NEXT kill would target the
                // wrong process group. Refuse instead — the survivor
                // pids are named above.
                eprintln!(
                    "Refusing to start a new run of '{label}': the previous run's \
                     process tree survived SIGKILL. Reap the pids above, then re-run."
                );
                rebalance();
                return KILL_SURVIVORS_EXIT;
            }
        } else {
            state.remove(label);
            let _ = save_state(&state);
        }
    }

    // Clean up previous run's exit marker + output + runtime heartbeat.
    // The heartbeat MUST be removed up-front so the daemon's
    // stuck-suppression check can't get a false-positive on a stale
    // leftover from a prior run that pet it and then crashed.
    // Also remove any prior script-capture sidecar so a re-run that no
    // longer matches the interpreter pattern doesn't surface a stale
    // capture from the previous invocation.
    let _ = fs::remove_file(&exit_path);
    let _ = fs::remove_file(pruned_file(label));
    let _ = fs::remove_file(&out_path);
    let _ = fs::remove_file(&runtime_heartbeat_path);
    // Stale process-group sidecar from a previous run would point a
    // later `workload kill` at a recycled pid.
    let _ = fs::remove_file(&pgid_path);
    // Stale kill-emitted sentinel from a previous run that was killed
    // would swallow THIS run's completion event.
    let _ = fs::remove_file(kill_emitted_file(label));
    let _ = fs::remove_file(&script_capture_path);

    // Create `<label>.output` with a header line BEFORE anything that can
    // fail or be killed (queue binding, script write, pane creation). The
    // live-tail consumers (queue-minisite) must always find a log for a
    // queue item this command has registered; the wrapper later APPENDS
    // (`exec >>`) its own banner. Failures below write their reason here.
    let header_len = write_launch_header(&out_path, label, &command, &started_at);

    // Try to capture the script content NOW (before the workload
    // starts) so a later modify/delete of the script doesn't affect
    // what the modal shows. Fail-soft: no capture means the modal
    // omits the "Script contents" section.
    if let Some(cap) = try_capture_script(cmd_args) {
        write_script_capture(label, &cap);
    }
    // Sweep the retired slow-heartbeat artifacts (the 15-min watchdog
    // file and its single-emit sentinel) left behind by a pre-retirement
    // build of this binary, so nothing keeps scanning a directory full of
    // files that no longer have a writer.
    let _ = fs::remove_file(PathBuf::from(WORKLOAD_DIR).join(format!("{label}.heartbeat")));
    let _ = fs::remove_file(PathBuf::from(WORKLOAD_DIR).join(format!("{label}.heartbeat.alerted")));

    // Resolve effective queue id. Two cases, no opt-out:
    //   1. Caller-supplied --queue-id wins.
    //   2. Otherwise: auto-create + register a queue row, bind qid.
    //
    // FAIL-HARD on auto-create failure. This used to fall through to a
    // warning and run the workload anyway, on the theory that the queue
    // is a visibility layer rather than a prerequisite. It is not: an
    // unbound workload is invisible to every queue-side orphan and stall
    // check, so "degraded queue" silently means "unwatched job". Refuse
    // instead, loudly, with the underlying error attached.
    let caller_supplied_qid = queue_id.is_some();
    let mut effective_queue_id: Option<String> = queue_id.map(str::to_string);
    // Ignore HUP/TERM/INT from here until the launch is verified: a tool
    // call being torn down mid-launch must not strand a registered queue
    // item with no pane and no log. (SIGKILL cannot be shielded; the
    // `.output` header above keeps that case visible.)
    let _shield = SignalShield::new();
    if effective_queue_id.is_none() {
        match auto_create_and_register_queue_item(label, &command) {
            Ok(qid) => {
                println!("Bound workload '{label}' to queue item {qid}");
                effective_queue_id = Some(qid);
            }
            Err(e) => {
                append_launch_error(&out_path, &format!("queue auto-registration failed: {e}"));
                eprintln!(
                    "Refusing to start workload '{label}': queue auto-registration \
                     failed and every workload must be bound to a queue item.\n  \
                     {e}\n\
                     Fix the queue layer, or pass --queue-id q-XXXX to bind an item \
                     that already exists."
                );
                rebalance();
                return QUEUE_BINDING_REQUIRED_EXIT;
            }
        }
    }

    // When the caller supplied --queue-id (i.e. the queue item already
    // existed BEFORE this workload was launched, typically with a
    // non-workload scope like `resource:...`), inject `workload:<label>`
    // onto that item's scope. The work-queue-exporter reads this token
    // to locate the heartbeat file at `/run/claude/workloads/<label>.heartbeat`
    // and emit `worktask_queue_progress_age_seconds`. Without it the
    // exporter never finds the heartbeat → no progress_age series →
    // `WorkQueueStuck` + `WorkQueueStuckSoft` false-fire after 1h on
    // healthy long-running workloads (q-2026-05-20-13b9 trigger).
    //
    // Skipped on the auto-create path because that path's scope
    // already includes the token by construction.
    if caller_supplied_qid {
        if let Some(ref qid) = effective_queue_id {
            inject_workload_scope_token(label, qid);
        }
    }

    // Wrapper script — identical layout to Python version, plus a
    // claude-event emit step after the exit-code is written so the main
    // loop's `claude-event-watch` learns about the completion without
    // needing a separate `workload wait` background task.
    //
    // The emit invokes the claude-watch binary itself (this process's
    // current_exe path baked in at run time) via the hidden `workload
    // emit-done` subcommand. We embed the absolute path so the wrapper
    // doesn't depend on PATH discovery inside tmux.
    let exe_path = std::env::current_exe()
        .ok()
        .and_then(|p| p.to_str().map(str::to_string))
        .unwrap_or_else(|| "claude-watch".to_string());
    let script = build_wrapper_script(
        label,
        &command,
        &out_path,
        &exit_path,
        &runtime_heartbeat_path,
        &pgid_path,
        &exe_path,
        effective_queue_id.as_deref(),
    );

    // Only an item THIS invocation auto-created is ours to abandon on a
    // failed launch; a caller-supplied qid belongs to the caller.
    let auto_qid: Option<String> = if caller_supplied_qid {
        None
    } else {
        effective_queue_id.clone()
    };
    if let Err(e) = fs::write(&script_path, script) {
        eprintln!("Failed to write script: {e}");
        abort_launch(
            label,
            &out_path,
            auto_qid.as_deref(),
            &format!("failed to write wrapper script: {e}"),
        );
        return 1;
    }
    let _ = fs::set_permissions(&script_path, fs::Permissions::from_mode(0o700));

    // Create pane running the script. We invoke as `bash <path>`
    // rather than executing the script directly because the script
    // lives under `/var/run/claude/workload-state/` and `/run` is
    // mounted `noexec` on most Linux distros — direct `exec` of a
    // file on a noexec mount fails with EACCES even when the file
    // has the +x bit. Passing the path as a bash arg side-steps
    // that: bash reads-and-interprets the file, which only needs
    // read permission on the underlying inode. (The +x bit set via
    // `set_permissions` above is now belt-and-suspenders for any
    // operator who runs the script directly from a shell.)
    let script_path_str = script_path.to_string_lossy().to_string();
    if session_near_pane_limit() {
        let n = prune_now(AUTO_PRUNE_AGE_SECS, false, true);
        eprintln!(
            "workload: '{SESSION}' session near its pane limit; auto-pruned {n} finished pane(s)"
        );
    }
    let split = || {
        Command::new("tmux")
            .args([
                "split-window",
                "-t",
                SESSION,
                "-v",
                "-P",
                "-F",
                "#{pane_id}",
                "bash",
                &script_path_str,
            ])
            .output()
    };
    let mut out = split();
    if let Ok(o) = &out {
        if !o.status.success() && is_pane_limit_error(&String::from_utf8_lossy(&o.stderr)) {
            let n = prune_now(AUTO_PRUNE_AGE_SECS, false, true);
            eprintln!(
                "workload: pane limit hit creating pane; auto-pruned {n} finished pane(s), retrying once"
            );
            out = split();
        }
    }
    let pane_id = match out {
        Ok(o) if o.status.success() => String::from_utf8_lossy(&o.stdout).trim().to_string(),
        Ok(o) => {
            let msg = format!(
                "failed to create tmux pane: {}",
                String::from_utf8_lossy(&o.stderr).trim()
            );
            eprintln!("{msg}");
            abort_launch(label, &out_path, auto_qid.as_deref(), &msg);
            return 1;
        }
        Err(e) => {
            let msg = format!("failed to create tmux pane: {e}");
            eprintln!("{msg}");
            abort_launch(label, &out_path, auto_qid.as_deref(), &msg);
            return 1;
        }
    };

    // Verify the launch actually took (pane alive, or the wrapper already
    // ran and left output / an exit marker) within ~3s. A pane that
    // vanished with nothing written is a silent launch failure.
    if !wait_for_launch(
        &out_path,
        &exit_path,
        header_len,
        Duration::from_secs(3),
        Duration::from_millis(100),
        || pane_alive(&pane_id),
    ) {
        let msg = format!(
            "pane {pane_id} did not start the workload within 3s \
             (pane gone, no output, no exit marker)"
        );
        eprintln!("{msg}");
        abort_launch(label, &out_path, auto_qid.as_deref(), &msg);
        return LAUNCH_FAILED_EXIT;
    }

    rebalance();

    state.insert(
        label.to_string(),
        WorkloadEntry {
            pane_id: pane_id.clone(),
            command: command.clone(),
            output: out_path.to_string_lossy().to_string(),
            started_at,
            queue_id: effective_queue_id.clone(),
        },
    );
    let _ = save_state(&state);

    println!("Started workload '{label}' in pane {pane_id}");
    println!("Output: {}", out_path.display());
    println!(
        "Watch for the `workload-done` claude-event in the next \
         UserPromptSubmit context (fire-and-forget). Do NOT spawn \
         `workload wait` as a background task."
    );
    0
}

/// Exit code for a workload whose pane was created but never started the
/// payload (see [`wait_for_launch`]).
pub const LAUNCH_FAILED_EXIT: i32 = 76;

/// Write the `.output` header (label, command, start time) and return its
/// byte length, so [`wait_for_launch`] can tell the wrapper's later output
/// apart from it. Best effort: a write failure yields 0.
fn write_launch_header(out_path: &Path, label: &str, command: &str, started_at: &str) -> u64 {
    let header = format!(
        "[workload launch] label={label} started={started_at}\n\
         [workload launch] command={command}\n"
    );
    match fs::write(out_path, &header) {
        Ok(()) => header.len() as u64,
        Err(_) => 0,
    }
}

/// Append a launch-failure line to `.output` so a tail shows WHY.
fn append_launch_error(out_path: &Path, msg: &str) {
    use std::io::Write;
    if let Ok(mut f) = fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(out_path)
    {
        let _ = writeln!(f, "[workload launch FAILED] {msg}");
    }
}

/// True once the launch is observably live: pane alive, an exit marker
/// exists, or the log grew past the launch header. Polls until `timeout`.
fn wait_for_launch(
    out_path: &Path,
    exit_path: &Path,
    header_len: u64,
    timeout: Duration,
    interval: Duration,
    pane_is_alive: impl Fn() -> bool,
) -> bool {
    let start = std::time::Instant::now();
    loop {
        if pane_is_alive()
            || exit_path.exists()
            || fs::metadata(out_path)
                .map(|m| m.len() > header_len)
                .unwrap_or(false)
        {
            return true;
        }
        if start.elapsed() >= timeout {
            return false;
        }
        std::thread::sleep(interval);
    }
}

/// Record a failed launch in `.output` and abandon the auto-created queue
/// item (if any) so it is never left `running` with no pid.
fn abort_launch(label: &str, out_path: &Path, auto_qid: Option<&str>, msg: &str) {
    append_launch_error(out_path, msg);
    let Some(qid) = auto_qid else { return };
    let Some(cli) = find_session_task_cli() else {
        return;
    };
    let reason = format!(
        "workload {label} launch failed: {msg} (log={})",
        out_path.display()
    );
    let _ = run_session_task_with_timeout(
        &cli,
        &[
            "queue".to_string(),
            "abandon".to_string(),
            qid.to_string(),
            "--confirmed-dead".to_string(),
            "--force".to_string(),
            "--reason".to_string(),
            reason,
            "--silent".to_string(),
        ],
        10,
    );
}

/// RAII guard ignoring SIGHUP/SIGTERM/SIGINT for the launch window.
struct SignalShield {
    prev: Vec<(libc::c_int, libc::sighandler_t)>,
}

impl SignalShield {
    fn new() -> Self {
        let mut prev = Vec::new();
        for sig in [libc::SIGHUP, libc::SIGTERM, libc::SIGINT] {
            let old = unsafe { libc::signal(sig, libc::SIG_IGN) };
            prev.push((sig, old));
        }
        SignalShield { prev }
    }
}

impl Drop for SignalShield {
    fn drop(&mut self) {
        for (sig, old) in &self.prev {
            unsafe { libc::signal(*sig, *old) };
        }
    }
}

/// CLI: `workload list`
pub fn cmd_list(show_all: bool) -> i32 {
    let state = load_state();
    if state.is_empty() {
        println!("No workloads");
        return 0;
    }
    let mut hidden = 0usize;
    for (label, info) in &state {
        let pruned = is_pruned(label);
        if pruned && !show_all {
            hidden += 1;
            continue;
        }
        let alive = pane_alive(&info.pane_id);
        let exit_code = read_exit_code(label);
        let status = if alive {
            "running".to_string()
        } else if let Some(ec) = exit_code {
            if pruned {
                format!("done (exit {ec}, pruned)")
            } else {
                format!("done (exit {ec})")
            }
        } else {
            "dead".to_string()
        };
        println!(
            "  {:24}  {:6}  [{}]  started {}",
            label, info.pane_id, status, info.started_at
        );
        println!("    {}", info.command);
    }
    if hidden > 0 {
        println!("({hidden} pruned workload(s) hidden; `workload list --all` shows them)");
    }
    0
}

/// CLI: `workload wait <label> [--force-i-acknowledge-events-are-better]`
///
/// Disabled by default. Workloads emit a `workload-done` claude-event when
/// they exit; that event arrives in the main loop's next UserPromptSubmit
/// context via the claude-event hook chain, so blocking polling via
/// `workload wait` is fully redundant and ties up a Claude Code background
/// task slot. Returns exit code 2 with an explanatory error unless the
/// user has explicitly opted in via the long flag.
pub fn cmd_wait(label: &str, lines: usize, force_acknowledged: bool) -> i32 {
    if !force_acknowledged {
        eprintln!(
            "ERROR: `workload wait` is disabled by default.\n\
             \n\
             Workloads emit a `workload-done` claude-event when they exit.\n\
             That event surfaces in the main loop's next UserPromptSubmit\n\
             context, so blocking polling via `workload wait` is redundant\n\
             and only clutters the Claude Code background task list.\n\
             \n\
             Recommended pattern: fire-and-forget the workload\n\
             (`workload run <label> -- <cmd>`) and watch for the\n\
             `workload-done` claude-event on the next turn.\n\
             \n\
             If you genuinely need the blocking-poll behavior, opt in:\n\
             \n\
             \tworkload wait {label} --force-i-acknowledge-events-are-better\n\
             \n\
             See feedback_no-explicit-task-watchers.md for the full rule."
        );
        return 2;
    }

    let state = load_state();
    let info = match state.get(label) {
        Some(i) => i.clone(),
        None => {
            eprintln!("No workload '{label}'");
            return 1;
        }
    };

    let exit_path = exit_file(label);
    if exit_path.exists() {
        let ec = read_exit_code(label).unwrap_or(1);
        println!("Workload '{label}' already completed (exit {ec})");
        print_tail(Path::new(&info.output), lines);
        return ec;
    }

    println!("Waiting for workload '{label}' to complete...");

    loop {
        if exit_path.exists() {
            break;
        }
        if !pane_alive(&info.pane_id) {
            // Give a moment for the exit file to appear
            std::thread::sleep(Duration::from_secs(1));
            break;
        }
        std::thread::sleep(Duration::from_secs(5));
    }

    if exit_path.exists() {
        let ec = read_exit_code(label).unwrap_or(1);
        println!("\n=== Workload '{label}' completed (exit {ec}) ===");
        ec
    } else {
        println!("\n=== Workload '{label}' pane died without exit code ===");
        1
    }
}

/// Exit code returned by `workload babysit` when `--max-block` seconds
/// elapse with the workload still running. EX_TEMPFAIL (75) from
/// `sysexits.h` — a "transient failure, retry" signal. The caller
/// re-invokes babysit to keep waiting; this is the ONLY LLM-turn cost
/// of the whole wait (≈ once per `--max-block`). Deliberately distinct
/// from the workload's own exit code (propagated as-is on completion)
/// and from the error exits (1, 2) so the caller can tell "rerun me"
/// apart from "the workload finished" and "something is wrong."
const BABYSIT_TEMPFAIL_EXIT: i32 = 75;

/// Outcome of one `babysit` blocking window. Separated from the I/O
/// (clock, tmux, session-task) so the loop logic is unit-testable.
#[derive(Debug, Clone, PartialEq, Eq)]
enum BabysitOutcome {
    /// Workload reached `done (exit N)`; carries the workload's rc.
    Done(i32),
    /// `--max-block` elapsed with the workload still running; carries
    /// the elapsed wall-clock seconds for the operator-facing message.
    StillRunning(u64),
}

/// Pure-ish core of `workload babysit`, factored out of `cmd_babysit`
/// so it can be unit-tested without real tmux panes, real sleeps, or a
/// real `session-task` CLI.
///
/// Closures injected by the caller:
///   * `is_done`   — returns `Some(rc)` once the workload has completed
///     (in prod: `exit_file` exists → parse it / fall back to pane-dead),
///     else `None`.
///   * `heartbeat` — fires the queue heartbeat side effect (in prod:
///     `session-task queue heartbeat <qid>`). Return value is ignored —
///     heartbeat is best-effort.
///   * `now`       — monotonic seconds since loop start (tests inject a
///     deterministic fake clock; prod uses a real `Instant`).
///   * `sleep`     — advances the clock by `poll` seconds (tests
///     fast-forward the fake clock; prod actually sleeps).
///
/// Contract:
///   * Polls `is_done` every `poll` seconds. First `Some(rc)` → return
///     `Done(rc)` immediately.
///   * Fires `heartbeat` whenever the next `heartbeat`-second boundary
///     has been crossed (and once up-front at t=0 so a freshly-started
///     babysit immediately refreshes liveness).
///   * If `now()` reaches `max_block` with no completion → return
///     `StillRunning(elapsed)`.
///
/// `poll` is clamped to ≥1 so a degenerate `--poll 0` can't spin.
fn babysit_loop<D, H, N, S>(
    heartbeat_secs: u64,
    max_block_secs: u64,
    poll_secs: u64,
    mut is_done: D,
    mut heartbeat: H,
    mut now: N,
    mut sleep: S,
) -> BabysitOutcome
where
    D: FnMut() -> Option<i32>,
    H: FnMut(),
    N: FnMut() -> u64,
    S: FnMut(u64),
{
    let poll = poll_secs.max(1);
    // Up-front heartbeat: a freshly-started babysit refreshes liveness
    // immediately so a queue item that was registered a while ago (e.g.
    // before a long auto-create + spawn path) doesn't carry a stale
    // last_heartbeat_at into the first poll window.
    heartbeat();
    let mut next_heartbeat = now().saturating_add(heartbeat_secs.max(1));

    loop {
        // Check completion FIRST so a workload that finished during the
        // last sleep is reported on this iteration without one more nap.
        if let Some(rc) = is_done() {
            return BabysitOutcome::Done(rc);
        }
        let elapsed = now();
        if elapsed >= max_block_secs {
            return BabysitOutcome::StillRunning(elapsed);
        }
        if elapsed >= next_heartbeat {
            heartbeat();
            // Schedule the next boundary relative to the one we just
            // crossed (not to `elapsed`) so heartbeats stay on a fixed
            // cadence even if a poll tick lands late.
            next_heartbeat = next_heartbeat.saturating_add(heartbeat_secs.max(1));
        }
        sleep(poll);
    }
}

/// Detect workload completion for `babysit`. Returns `Some(rc)` once the
/// workload has finished:
///   * `<label>.exit` exists → parse the rc (fall back to 1 if the file
///     is present but unparseable — a finished-but-garbled marker still
///     means "done").
///   * else if the tmux pane has died WITHOUT an exit file → treat as a
///     crash with rc 1 (mirrors `cmd_wait`'s pane-died handling).
///   * else `None` (still running).
fn babysit_is_done(label: &str, pane_id: &str) -> Option<i32> {
    let exit_path = exit_file(label);
    if exit_path.exists() {
        return Some(read_exit_code(label).unwrap_or(1));
    }
    if !pane_alive(pane_id) {
        // Pane gone but no exit file — the wrapper died before writing
        // its marker. Report a crash so the caller stops waiting.
        return Some(1);
    }
    None
}

/// Fire `session-task queue heartbeat <qid>` (best-effort). Mirrors the
/// existing queue-transition shell-outs: bounded 10s timeout, honours
/// the `SESSION_TASK_CLI` override (tests point it at a stub), fail-soft
/// on any error (the heartbeat is liveness hygiene, not correctness —
/// the workload keeps running regardless). `pid` is intentionally NOT
/// passed: `session-task queue heartbeat` defaults to leaving `pid`
/// untouched, which is exactly right for a workload-bound item whose
/// liveness signal is its tmux pane, not a single OS PID.
fn babysit_heartbeat(qid: &str, label: &str) {
    let cli = match find_session_task_cli() {
        Some(c) => c,
        None => {
            tracing::warn!(
                qid = %qid,
                label = %label,
                "babysit: session-task CLI not found; skipping queue heartbeat"
            );
            return;
        }
    };
    let args = vec![
        "queue".to_string(),
        "heartbeat".to_string(),
        qid.to_string(),
    ];
    match run_session_task_with_timeout(&cli, &args, 10) {
        Ok(out) if out.status.success() => {
            tracing::debug!(qid = %qid, label = %label, "babysit: queue heartbeat refreshed");
        }
        Ok(out) => {
            tracing::warn!(
                qid = %qid,
                label = %label,
                rc = ?out.status.code(),
                stderr = %String::from_utf8_lossy(&out.stderr).trim(),
                "babysit: queue heartbeat exited non-zero (continuing)"
            );
        }
        Err(e) => {
            tracing::warn!(
                qid = %qid,
                label = %label,
                error = %e,
                "babysit: queue heartbeat errored (continuing)"
            );
        }
    }
}

/// CLI: `workload babysit <label> --qid <q-XXXX> [--heartbeat 60]
///       [--max-block 540] [--poll 15]`
///
/// In-process wait on a long workload that ALSO pats the bound queue
/// item's heartbeat, designed to be re-invoked by the caller on a
/// `--max-block` cadence rather than polled per-LLM-turn.
///
/// ## Why a single in-process wait + periodic heartbeat
///
/// Two failure modes this replaces (Andrew flagged 2026-06-03):
///   * **Tight-poll**: an agent loops `workload list` / `workload log`
///     across separate tool calls, each a fresh LLM turn burning
///     thousands of tokens. babysit collapses the whole wait into ONE
///     in-process loop — zero LLM turns until it returns.
///   * **One long blind block**: an agent blocks in a single multi-
///     minute bash call that never refreshes the queue heartbeat.
///     babysit pats `session-task queue heartbeat <qid>` every
///     `--heartbeat` seconds so the queue item's `last_heartbeat_at`
///     stays fresh.
///
/// ## Return contract
///   * **exit 0** + `babysit: done label=<L> workload_exit=<N>` when the
///     workload reaches `done (exit N)`. The workload's own rc is ALSO
///     propagated as the process exit code (clamped to 0..=255 — process
///     exit codes are a byte; a kill marker like -15 would otherwise wrap
///     to 241, so we map any negative/oversized rc to 1 while still
///     printing the true value in the status line for the caller to read).
///   * **exit 75** (EX_TEMPFAIL) + `babysit: still-running label=<L>
///     elapsed=<S>s — rerun to keep waiting` when `--max-block` elapses
///     with the workload still running. The caller re-invokes babysit.
///   * **exit 1** + stderr for an unknown label (matches the rest of the
///     `workload` CLI's "No workload 'X'" convention).
///   * **exit 2** + stderr for a malformed `--qid` (must look like
///     `q-...`). Distinct from 1 so the caller can tell "bad arg" from
///     "no such workload", and distinct from 75 so a config typo never
///     masquerades as "rerun me."
///
/// ## Heartbeat default has margin against the deployed alert rules
///
/// Investigated 2026-06-03. The relevant Prometheus rules and what they
/// key on (so the 60s default is demonstrably safe):
///   * `WorkQueueStuck` / `WorkQueueStuckSoft` key on
///     `worktask_queue_item_progress_age_seconds`, which is the mtime of
///     the workload's RUNTIME heartbeat file
///     (`/run/claude/workloads/<label>.heartbeat`). That file is petted
///     by the workload wrapper's OWN progress-driven sidecar whenever the
///     wrapped command's output grows — babysit does not touch it and
///     does not need to. StuckSoft needs progress >15m stale `for:15m`;
///     a live, output-producing workload never trips it.
///   * `WorkQueueOrphaned` keys on `worktask_queue_item_has_live_owner`.
///     For an item with no agent record — which every workload-bound item
///     is — the exporter falls back to the item's `last_heartbeat_at` and
///     publishes `has_live_owner=0` once it ages past its staleness
///     window (600s by default). So `last_heartbeat_at` IS load-bearing
///     for this alert, and a running workload does NOT silence it by
///     itself.
///
///     The 2026-06-03 note here used to say the opposite ("the exporter
///     stays silent on workload-bound items"). That is true of the
///     owner-UNKNOWN gauge, which exempts `workload:` scopes, but not of
///     the never-spawned-orphan branch of has_live_owner, which carries
///     no such exemption. Believing it is why fire-and-forget workloads
///     went on tripping the alert.
///
///     The wrapper now pats the bound item itself for the life of the
///     command (see `QUEUE_HEARTBEAT_INTERVAL_SECS`), so this no longer
///     depends on anyone sitting in babysit. babysit's own pat stays: it
///     costs one subprocess per minute, the two simply move the same
///     timestamp forward, and babysit is also usable against a workload
///     started before that wrapper change shipped.
///
///   babysit's `--heartbeat` default of 60s sits an order of magnitude
///   under every `for:` window above, so no tightening is warranted.
pub fn cmd_babysit(
    label: &str,
    qid: &str,
    heartbeat_secs: u64,
    max_block_secs: u64,
    poll_secs: u64,
) -> i32 {
    // Validate the qid shape up front (exit 2 — distinct from the
    // unknown-label exit 1). We only sanity-check the `q-` prefix rather
    // than the full date-suffix grammar; session-task is the authority
    // on whether the id actually exists, and the heartbeat is fail-soft
    // anyway — this guard just catches obvious arg-order mistakes (e.g.
    // passing the label where the qid belongs).
    if !qid.starts_with("q-") {
        eprintln!("babysit: --qid must look like 'q-XXXX' (got {qid:?})");
        return 2;
    }

    let state = load_state();
    let info = match state.get(label) {
        Some(i) => i.clone(),
        None => {
            eprintln!("No workload '{label}'");
            return 1;
        }
    };

    let start = std::time::Instant::now();
    let pane_id = info.pane_id.clone();
    let outcome = babysit_loop(
        heartbeat_secs,
        max_block_secs,
        poll_secs,
        || babysit_is_done(label, &pane_id),
        || babysit_heartbeat(qid, label),
        || start.elapsed().as_secs(),
        |secs| std::thread::sleep(Duration::from_secs(secs)),
    );

    match outcome {
        BabysitOutcome::Done(rc) => {
            println!("babysit: done label={label} workload_exit={rc}");
            // Process exit codes are a single byte (0..=255). Propagate
            // the workload's rc directly when it fits the success/normal
            // range; map negative (kill markers like -15) or oversized
            // values to 1 so they don't silently wrap (e.g. -15 -> 241)
            // and get misread as a transient/other condition. The TRUE
            // value is always in the status line above for the caller.
            if (0..=255).contains(&rc) {
                rc
            } else {
                1
            }
        }
        BabysitOutcome::StillRunning(elapsed) => {
            println!(
                "babysit: still-running label={label} elapsed={elapsed}s — rerun to keep waiting"
            );
            BABYSIT_TEMPFAIL_EXIT
        }
    }
}

/// CLI: `workload log <label>`
pub fn cmd_log(label: &str, lines: usize, follow: bool) -> i32 {
    let state = load_state();
    let info = match state.get(label) {
        Some(i) => i.clone(),
        None => {
            eprintln!("No workload '{label}'");
            return 1;
        }
    };
    let path = PathBuf::from(&info.output);
    if !path.exists() {
        eprintln!("No output file: {}", path.display());
        return 1;
    }
    if follow {
        // exec tail -f
        use std::os::unix::process::CommandExt;
        let err = Command::new("tail")
            .args(["-f", "-n", &lines.to_string()])
            .arg(&path)
            .exec();
        eprintln!("exec tail failed: {err}");
        1
    } else {
        print_tail(&path, lines);
        0
    }
}

// ---------------------------------------------------------------------------
// PER-LINE TIMESTAMPS (`workload stamp`)
// ---------------------------------------------------------------------------
//
// `workload stamp` is the filter the wrapper pipes the payload's combined
// stdout+stderr through so every line in `<label>.output` carries the wall
// clock time it was produced. Without it the file is undated prose and the
// queue dashboard's timestamp column has nothing to show for a workload tail
// (it will not borrow the browser's arrival time — see multitail.js).
//
// **Why not `ts` from moreutils.** That is what the wrapper used to do, and it
// is why this exists. `ts` reads a LINE at a time, so a producer that emits
// `\r`-separated progress frames (rsync --progress, curl, pv, wget) had its
// whole in-flight progress held until a `\n` finally arrived — the dashboard
// showed rows updating between files instead of during them. Any filter that
// buffers a segment before it can prefix it has that bug.
//
// So this one NEVER buffers a segment. It writes the timestamp when the FIRST
// byte of a new segment arrives and then passes bytes straight through, so a
// partial line — a progress frame, a `Continue? ` prompt with no newline — is
// on its way to the file the moment it is read, already dated. Both `\n` and
// `\r` open a new segment (exactly the boundary queue-minisite's CR/LF
// splitter uses), and an EMPTY segment gets no prefix, so a blank separator
// line stays blank rather than becoming a timestamp on its own. Every read
// chunk is flushed, so the file grows at the rate the producer writes.
//
// Format is `date -Iseconds` (local time, second resolution, offset kept) plus
// one space — the same shape the wrapper's own `Started:` / `DONE` lines
// already print, so the file reads consistently, and a form both
// `datetime.fromisoformat` and `new Date()` parse. Seconds, not millis: the
// column in a 10-line pane shows HH:MM:SS.
//
// Opt out with `WORKLOAD_STAMP=0` (the wrapper then runs the payload with its
// stdout going straight to the file, exactly as before).

/// Number of bytes read per pass. The producer writes a line (or a progress
/// frame) at a time; anything in the 4–64 KB range is equivalent.
const STAMP_READ_CHUNK: usize = 8192;

/// Copy `input` to `out`, prefixing the first byte of every non-empty
/// `\n`/`\r`-delimited segment with `now()`.
///
/// Pure (clock injected) so the segment logic is unit-testable. Never buffers
/// a segment: bytes are written in the largest slices the prefix insertions
/// allow, and every read pass ends in a flush.
pub fn stamp_stream<R: std::io::Read, W: std::io::Write>(
    mut input: R,
    out: &mut W,
    mut now: impl FnMut() -> String,
) -> std::io::Result<()> {
    let mut buf = [0u8; STAMP_READ_CHUNK];
    // True when the next byte would start a new segment — including at the
    // very beginning of the stream.
    let mut at_segment_start = true;
    loop {
        let n = match input.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => n,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        };
        // `copied` is the start of the not-yet-written run of this chunk. We
        // only break the run where a prefix has to be inserted.
        let mut copied = 0usize;
        for i in 0..n {
            let b = buf[i];
            if b == b'\n' || b == b'\r' {
                // A terminator both ends a segment and leaves the next byte at
                // a segment start. `\r\n` therefore inserts nothing between
                // the two bytes, and an empty line stays empty.
                at_segment_start = true;
                continue;
            }
            if at_segment_start {
                out.write_all(&buf[copied..i])?;
                out.write_all(now().as_bytes())?;
                copied = i;
                at_segment_start = false;
            }
        }
        out.write_all(&buf[copied..n])?;
        out.flush()?;
    }
    out.flush()
}

/// The timestamp prefix one segment gets: `date -Iseconds` + one space.
fn stamp_prefix_now() -> String {
    format!(
        "{} ",
        chrono::Local::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, false)
    )
}

/// CLI (hidden): `workload stamp` — stdin to stdout, one timestamp per line.
///
/// Exit 0 on clean EOF. A broken pipe is NOT an error (the reader went away,
/// which happens whenever a workload is killed); any other I/O error exits 1
/// after saying so on stderr. The wrapper reads the payload's own status out
/// of `PIPESTATUS[0]`, so this exit code never becomes a workload's exit code.
pub fn cmd_stamp() -> i32 {
    let stdin = std::io::stdin();
    let stdout = std::io::stdout();
    let mut out = stdout.lock();
    match stamp_stream(stdin.lock(), &mut out, stamp_prefix_now) {
        Ok(()) => 0,
        Err(e) if e.kind() == std::io::ErrorKind::BrokenPipe => 0,
        Err(e) => {
            eprintln!("workload stamp: {e}");
            1
        }
    }
}
/// Exit code for "the pane is gone but something it spawned is still
/// alive". Distinct from 1 (`no such workload`) so a caller can tell
/// "nothing to kill" from "the kill did not fully take".
pub const KILL_SURVIVORS_EXIT: i32 = 3;

/// Exit code for "this workload could not be bound to a queue item".
///
/// Queue binding is mandatory: every `workload run` ends up owning a
/// `q-XXXX` or it does not start. Distinct from 1 (generic startup
/// failure) so a caller — or a wrapper script — can tell a missing
/// `session-task`, a refused `queue add`, or a passed `--no-queue` from
/// "no command specified" / "no tmux session".
pub const QUEUE_BINDING_REQUIRED_EXIT: i32 = 4;

/// CLI: `workload kill <label> [--grace SECS]`
///
/// **Kill is TREE-WIDE.** It is not `tmux kill-pane`: the pane's wrapper
/// script, the `setsid` payload group recorded in `<label>.pgid`, and
/// every descendant of both get SIGTERM, then SIGKILL after `--grace`
/// seconds (default [`KILL_GRACE_SECS_DEFAULT`], env override
/// [`KILL_GRACE_ENV`]). Survivors are then VERIFIED and reported.
///
/// Killing only the pane was the 2026-08-22 incident: a render workload
/// was killed during a CPU-temperature alert, its driver script kept
/// running under the reparented payload session, and eleven render
/// drivers had to be `pkill`ed by hand.
///
/// Unchanged from before: the pane still closes, and the `workload-done`
/// event with `killed=true` is still emitted EXACTLY ONCE (skipped here
/// when the wrapper already wrote its `.exit` marker, because it emits
/// its own; and suppressed on the wrapper side via the kill-emitted
/// sentinel when the wrapper wakes up mid-teardown).
///
/// The per-workload work lives in [`kill_one_workload`], shared with the
/// `task init --recreate --force` path via [`kill_workloads`].
///
/// Exit codes: 0 = killed (or already dead), 1 = no such workload,
/// [`KILL_SURVIVORS_EXIT`] = something survived SIGKILL.
pub fn cmd_kill(label: &str, grace_secs: Option<f64>) -> i32 {
    let mut state = load_state();
    let info = match state.get(label) {
        Some(i) => i.clone(),
        None => {
            eprintln!("No workload '{label}'");
            return 1;
        }
    };

    let outcome = kill_one_workload(
        label,
        &info,
        resolve_kill_grace(grace_secs),
        &Teardown::plain(),
    );
    let rc = if report_kill_outcome(&outcome) {
        KILL_SURVIVORS_EXIT
    } else {
        0
    };

    state.remove(label);
    let _ = save_state(&state);
    rebalance();
    rc
}

/// What one workload teardown did, so every caller reports it the same
/// way and derives the same exit code.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct WorkloadKillOutcome {
    pub label: String,
    pub pane_id: String,
    /// The pane was still alive, so there was actually something to tear
    /// down. `false` = "already dead".
    pub was_alive: bool,
    /// This call synthesised the `workload-done` (`killed=true`) event.
    /// `false` when the wrapper had already written its `.exit` marker
    /// and therefore emits its own completion.
    pub emitted_done: bool,
    pub report: KillTreeReport,
}

impl WorkloadKillOutcome {
    /// Did anything outlive the SIGKILL sweep?
    pub fn has_survivors(&self) -> bool {
        !self.report.survived.is_empty()
    }
}

/// Why a run is being torn down, and what that means for the queue item
/// it was bound to.
///
/// Two teardown reasons exist, and they must not produce the same event:
///
///   * [`Teardown::plain`] — `workload kill`, or the teardown
///     `task init --recreate --force` runs before it destroys the
///     session. The run is over and nothing takes its place: the
///     completion is a plain `killed=true` and the queue item goes
///     terminal (`abandoned`).
///   * [`Teardown::replaced`] — `workload run` was invoked on a label
///     whose previous run is still live. That run also dies, but a NEW
///     run of the same label is about to start with the same log path
///     and the same registry key. Its completion therefore carries
///     `reason="replaced"` + `replaced_by=<the new run's started_at>`
///     so the main loop can never read it as the new run's completion.
///
/// `carry_over_queue_item` covers the one case where the queue item
/// must NOT be transitioned: `workload run --queue-id q-X` on a label
/// whose dying run was already bound to `q-X`. Abandoning it there
/// would abandon the item the replacing run is about to work under.
#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub struct Teardown {
    /// `None` = a plain kill. `Some(started_at)` = replaced by a new run
    /// of the same label starting at `started_at` (byte-identical to the
    /// `started_at` the new registry entry gets, so the two correlate).
    pub replaced_by: Option<String>,
    /// The replacing run re-binds the SAME queue item, so this teardown
    /// must leave it `running` and report it as
    /// `data.carried_over_queue_id` rather than `data.queue_id`.
    pub carry_over_queue_item: bool,
}

impl Teardown {
    /// `workload kill` / recreate: the run is over, its queue item is
    /// terminal.
    pub fn plain() -> Self {
        Teardown::default()
    }

    /// `workload run` reusing a live label. `carry_over_queue_item` is
    /// true iff the new run was handed the qid the dying run owns.
    pub fn replaced(started_at: impl Into<String>, carry_over_queue_item: bool) -> Self {
        Teardown {
            replaced_by: Some(started_at.into()),
            carry_over_queue_item,
        }
    }

    /// `"replaced"` for a replace, `None` otherwise — the `data.reason`
    /// wire value.
    fn reason(&self) -> Option<&'static str> {
        self.replaced_by.as_ref().map(|_| "replaced")
    }
}

/// Emit this run's `workload-done` with `killed=true` — exactly once.
///
/// Two guards, because the wrapper is a live racer, not a passive file:
///
///   * `exit_path` already present -> the wrapper finished on its own
///     (naturally or mid-teardown) and emits its own completion. We stay
///     out of the way and return `false`.
///   * otherwise we synthesise the `-15` exit marker (so a later
///     `workload wait` returns the kill code instead of blocking), drop
///     the kill-emitted sentinel so a wrapper that wakes up DURING the
///     teardown does not emit a second completion, and emit.
///
/// Routed through [`cmd_emit_done`] rather than a bare
/// `emit_workload_done` so a queue-bound workload also gets its queue
/// item transitioned to `abandoned` here — the wrapper would normally do
/// that itself, but it is about to be killed before its `emit-done` step
/// runs, and without this the item is stranded in `running` forever
/// (Andrew DM 2026-05-13: rc=-15 event arrived but the queue UI still
/// showed `running`).
///
/// `teardown` says whether this is a plain kill or a same-label
/// REPLACE; on a replace the emitted event carries the replace markers
/// and, when the queue item is being carried over to the replacing run,
/// the queue transition is skipped.
///
/// Paths are parameters so a test can drive the real routine against a
/// tempdir instead of the production workload-state dir.
fn ensure_kill_done_event(
    label: &str,
    exit_path: &Path,
    sentinel_path: &Path,
    log_path: &str,
    queue_id: Option<&str>,
    teardown: &Teardown,
) -> bool {
    if exit_path.exists() {
        return false;
    }
    let _ = fs::write(exit_path, "-15\n");
    mark_kill_emitted_at(sentinel_path);
    emit_done_with_sentinel(
        label,
        -15,
        log_path,
        true,
        queue_id,
        sentinel_path,
        teardown,
    );
    true
}

/// Tear ONE workload down: exactly-once completion event, then the
/// TREE-WIDE process kill, then the pane.
///
/// Shared by `workload kill` (one label) and `task init --recreate
/// --force` (every workload pane it is about to destroy) so the two can
/// never drift — same ordering, same grace, same verification, same
/// sidecar cleanup. Deliberately does NOT touch `state.json` and does
/// not re-layout the session: the callers do that once, at the end.
fn kill_one_workload(
    label: &str,
    info: &WorkloadEntry,
    grace: Duration,
    teardown: &Teardown,
) -> WorkloadKillOutcome {
    let mut outcome = WorkloadKillOutcome {
        label: label.to_string(),
        pane_id: info.pane_id.clone(),
        ..Default::default()
    };

    if pane_alive(&info.pane_id) {
        outcome.was_alive = true;
        outcome.emitted_done = ensure_kill_done_event(
            label,
            &exit_file(label),
            &kill_emitted_file(label),
            &info.output,
            info.queue_id.as_deref(),
            teardown,
        );
        outcome.report = kill_workload_tree(label, &info.pane_id, grace);
        let _ = Command::new("tmux")
            .args(["kill-pane", "-t", &info.pane_id])
            .output();
    }

    // The wrapper's EXIT trap removes this itself on a natural exit, but
    // a SIGKILLed wrapper never runs its trap.
    let _ = fs::remove_file(pgid_file(label));
    outcome
}

/// Print one teardown result the way `workload kill` always has.
/// Returns `true` when something survived SIGKILL, which the caller
/// turns into [`KILL_SURVIVORS_EXIT`].
///
/// Silence here would be the old bug all over again: the pane closes,
/// the status flips to KILLED, and something is still burning CPU.
pub fn report_kill_outcome(outcome: &WorkloadKillOutcome) -> bool {
    if !outcome.was_alive {
        println!("Workload '{}' already dead", outcome.label);
        return false;
    }

    let report = &outcome.report;
    println!(
        "Killed workload '{}' (pane {}) — {} process(es) in {} process group(s)",
        outcome.label,
        outcome.pane_id,
        report.killed.len(),
        report.pgids.len()
    );
    if !report.pgids.is_empty() {
        println!(
            "  process groups: {}",
            report
                .pgids
                .iter()
                .map(|p| p.to_string())
                .collect::<Vec<_>>()
                .join(", ")
        );
    }
    if outcome.has_survivors() {
        eprintln!(
            "WARNING: {} process(es) SURVIVED the kill: {}",
            report.survived.len(),
            report
                .survived
                .iter()
                .map(|p| p.to_string())
                .collect::<Vec<_>>()
                .join(", ")
        );
        eprintln!("  inspect with: ps -o pid,ppid,pgid,stat,args -p <pid>");
        return true;
    }
    false
}

/// Every label in `state` whose pane is in `alive_panes`. Pure, so the
/// set of workloads a recreate is about to destroy is unit-testable
/// without tmux. Ordering is `state`'s (a `BTreeMap`, i.e. sorted by
/// label) so both the warning line and the teardown order are
/// deterministic.
pub fn select_running_labels(state: &WorkloadState, alive_panes: &BTreeSet<String>) -> Vec<String> {
    state
        .iter()
        .filter(|(_, info)| !info.pane_id.is_empty() && alive_panes.contains(&info.pane_id))
        .map(|(label, _)| label.clone())
        .collect()
}

/// Tear down every workload in `labels`, then drop them all from the
/// registry in one write.
///
/// This is what `task init --recreate --force` calls BEFORE
/// `tmux kill-session`. A bare `kill-session` only hangs up the pane
/// shells; the payload of every running workload lives two sessions
/// below its pane (`setsid --wait`, then `script(1)`), so it outlived
/// the recreate as an orphan — still burning CPU, still appending to a
/// `.output` file nothing was watching any more, and with its queue item
/// stranded in `running` because no `workload-done` was ever emitted.
/// Same routine, same grace, same verification as `workload kill`.
///
/// Returns one outcome per label, in the order given, for the caller to
/// report. Unknown labels are named on stderr and skipped.
pub fn kill_workloads(labels: &[String], grace: Duration) -> Vec<WorkloadKillOutcome> {
    let mut state = load_state();
    let mut outcomes = Vec::with_capacity(labels.len());
    let mut touched = false;

    for label in labels {
        let info = match state.get(label) {
            Some(i) => i.clone(),
            None => {
                eprintln!("No workload '{label}' in the registry — nothing to tear down");
                continue;
            }
        };
        outcomes.push(kill_one_workload(label, &info, grace, &Teardown::plain()));
        state.remove(label);
        touched = true;
    }

    if touched {
        let _ = save_state(&state);
    }
    outcomes
}

/// CLI (hidden): `workload emit-done --label X --exit-code N --log-path P [--killed] [--queue-id q-X]`.
/// Invoked by the wrapper script after the workload exits. Keeps the
/// emit logic in Rust (testable, dep-free) instead of in bash.
///
/// When `queue_id` is set, the workload is treated as a FIRST-CLASS
/// queue item (Andrew DM 2026-05-03 05:23 ET). On exit:
///   * the `workload-done` event carries the qid in `data.queue_id`;
///   * the queue item is transitioned to `done` (rc==0 + not killed)
///     or `abandoned` (non-zero rc OR killed) via `session-task`.
///
/// No respawn-event or mandatory-obligation: workload completion IS
/// queue completion. The main loop sees the canonical `queue-done` /
/// `queue-abandoned` claude-event when `session-task` performs the
/// transition.
///
/// The queue-transition step is best-effort: failure (CLI not on
/// PATH, session-task non-zero) is logged at warn level and
/// swallowed. The `workload-done` event is emitted regardless.
/// Suppression knob: `WORKLOAD_QUEUE_TRANSITION=0` (env) skips the
/// queue call entirely (used by tests).
pub fn cmd_emit_done(
    label: &str,
    exit_code: i32,
    log_path: &str,
    killed: bool,
    queue_id: Option<&str>,
) -> i32 {
    emit_done_with_sentinel(
        label,
        exit_code,
        log_path,
        killed,
        queue_id,
        &kill_emitted_file(label),
        // The wrapper's own emit is never a replace: only a teardown
        // knows it is making room for another run.
        &Teardown::plain(),
    )
}

/// [`cmd_emit_done`] with the kill-emitted sentinel path and the
/// [`Teardown`] passed in, so a test can exercise the suppression (and
/// the replace markers) against a tempdir instead of the production
/// workload-state dir.
fn emit_done_with_sentinel(
    label: &str,
    exit_code: i32,
    log_path: &str,
    killed: bool,
    queue_id: Option<&str>,
    sentinel_path: &Path,
    teardown: &Teardown,
) -> i32 {
    // Exactly-once guard for the KILL race. The killer emits this run's
    // completion (with `killed=true`) before it tears the pane down; the
    // wrapper wakes up from `setsid --wait` the moment the payload dies
    // and can reach its own `emit-done` before the `tmux kill-pane` /
    // `kill-session` that was supposed to stop it. Without this the main
    // loop would see two completions for one run — and the second would
    // transition the queue item a second time. Only a NON-kill emit is
    // suppressed, and only when the sentinel is actually there.
    if !killed && take_kill_emitted_at(sentinel_path) {
        tracing::info!(
            label,
            "workload-done already emitted by the killer; skipping the wrapper emit"
        );
        return 0;
    }
    // A carried-over queue item belongs to the run that is REPLACING
    // this one. It must not be named as this run's item (a consumer
    // correlating on `data.queue_id` would read a live item as dead) and
    // it must not be transitioned.
    let carried = teardown.carry_over_queue_item.then_some(queue_id).flatten();
    emit_workload_done(&WorkloadDoneEvent {
        label,
        exit_code,
        killed,
        log_path,
        queue_id: if carried.is_some() { None } else { queue_id },
        reason: teardown.reason(),
        replaced_by: teardown.replaced_by.as_deref(),
        carried_over_queue_id: carried,
    });
    match (queue_id, carried) {
        (Some(qid), None) => {
            transition_queue_item_for_workload(qid, label, exit_code, killed, log_path, teardown);
        }
        (Some(qid), Some(_)) => {
            tracing::info!(
                label,
                queue_id = %qid,
                "queue item carried over to the replacing run; leaving it running"
            );
        }
        _ => {}
    }
    0
}

/// Mark the queue item bound to this workload as `done` (clean exit)
/// or `abandoned` (non-zero rc / killed). Best-effort; never fails the
/// caller. Suppression knob: `WORKLOAD_QUEUE_TRANSITION=0`. CLI
/// override: `SESSION_TASK_CLI` (used by tests to point at a stub).
///
/// Mapping rationale:
///   * rc==0 && !killed → `session-task queue done <qid>` (success)
///   * killed           → `session-task queue abandon <qid> --confirmed-dead --reason ...`
///   * other rc != 0    → `session-task queue abandon <qid> --confirmed-dead --reason ...`
///
/// `--confirmed-dead` is load-bearing. `session-task queue abandon` on an
/// item that still owns its scope normally QUARANTINES it (keeps the scope
/// locked) rather than going terminal, because callers usually abandon on an
/// inference — "no output", "stale mtime", "looks dead" — and those
/// inferences have been wrong in ways that produced duplicate work. This
/// reaper is one of the few callers that is not inferring: it has the
/// wrapped command's actual exit code, so the process demonstrably
/// terminated. That is positive evidence of death and it earns the terminal
/// transition. Do not copy this flag to a caller that only *suspects* death.
///
/// `session-task queue done` already emits the `queue-done` claude-
/// event; `queue abandon` emits `queue-abandoned`. Either way the main
/// loop sees the canonical lifecycle event without us inventing a new
/// tag. First-class workload model — Andrew DM 2026-05-03 05:23 ET.
fn transition_queue_item_for_workload(
    queue_id: &str,
    label: &str,
    exit_code: i32,
    killed: bool,
    log_path: &str,
    teardown: &Teardown,
) {
    if std::env::var("WORKLOAD_QUEUE_TRANSITION").ok().as_deref() == Some("0") {
        return;
    }
    let cli = match find_session_task_cli() {
        Some(p) => p,
        None => {
            tracing::warn!(
                queue_id = %queue_id,
                label = %label,
                "workload queue transition: session-task CLI not found, skipping"
            );
            return;
        }
    };

    let args: Vec<String> = if exit_code == 0 && !killed {
        vec![
            "queue".to_string(),
            "done".to_string(),
            queue_id.to_string(),
            "--silent".to_string(),
        ]
    } else {
        let reason = if let Some(replaced_by) = teardown.replaced_by.as_deref() {
            // Say WHY it died: a bare "killed" on a label that is
            // running again reads like the live run is the dead one.
            format!(
                "workload {label} replaced by a new run started {replaced_by} \
                 (previous run killed, rc={exit_code}, log={log_path})"
            )
        } else if killed {
            format!("workload {label} killed (rc={exit_code}, log={log_path})")
        } else {
            format!("workload {label} exited non-zero rc={exit_code} (log={log_path})")
        };
        vec![
            "queue".to_string(),
            "abandon".to_string(),
            queue_id.to_string(),
            // We observed the process exit (we have its rc), so this is a
            // confirmed death, not a guess. Skips the quarantine state.
            "--confirmed-dead".to_string(),
            "--reason".to_string(),
            reason,
            "--silent".to_string(),
        ]
    };

    let result = std::process::Command::new(&cli)
        .args(&args)
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .and_then(|mut child| {
            use std::time::{Duration, Instant};
            // 15s timeout — session-task queue done/abandon is
            // normally <500ms but file-locking under load can stretch.
            // A wedged CLI must not stall the wrapper.
            let deadline = Instant::now() + Duration::from_secs(15);
            loop {
                match child.try_wait() {
                    Ok(Some(status)) => return Ok(status),
                    Ok(None) => {
                        if Instant::now() >= deadline {
                            let _ = child.kill();
                            return Err(std::io::Error::new(
                                std::io::ErrorKind::TimedOut,
                                "session-task queue transition timed out (15s)",
                            ));
                        }
                        std::thread::sleep(Duration::from_millis(50));
                    }
                    Err(e) => return Err(e),
                }
            }
        });

    match result {
        Ok(status) if status.success() => {
            tracing::info!(
                queue_id = %queue_id,
                label = %label,
                exit_code = exit_code,
                killed = killed,
                "workload queue transition succeeded"
            );
        }
        Ok(status) => {
            tracing::warn!(
                queue_id = %queue_id,
                label = %label,
                rc = ?status.code(),
                "workload queue transition exited non-zero"
            );
        }
        Err(e) => {
            tracing::warn!(
                queue_id = %queue_id,
                label = %label,
                error = %e,
                "workload queue transition failed"
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bare_sleep_is_detected_in_plain_and_shell_spellings() {
        let secs =
            |c: &[&str]| bare_sleep_secs(&c.iter().map(|s| s.to_string()).collect::<Vec<_>>());
        assert_eq!(secs(&["sleep", "10800"]), Some(10800.0));
        assert_eq!(secs(&["/bin/sleep", "1h", "30m"]), Some(5400.0));
        assert_eq!(secs(&["sleep", "infinity"]), Some(f64::INFINITY));
        assert_eq!(secs(&["bash", "-c", "sleep 3h && fetch"]), Some(10800.0));
        assert_eq!(secs(&["zsh", "-lc", "sleep 5; sleep 2h"]), Some(7200.0));
        assert_eq!(secs(&["sleep", "$N"]), None);
        assert_eq!(secs(&["rsync", "sleep", "9999"]), None);
        assert_eq!(secs(&["bash", "-c", "echo sleep 9999"]), None);
    }

    #[test]
    fn long_bare_sleep_is_refused() {
        let cmd = ["sleep".to_string(), "3600".to_string()];
        assert_eq!(cmd_run("silent", &cmd, None), SILENT_SLEEP_EXIT);
    }

    #[test]
    fn declared_sleep_deadline() {
        let now = chrono::Local::now();
        let t = now.timestamp();
        assert_eq!(sleep_deadline(Some("2h"), None, now), Ok(t + 7200));
        let rfc = (now + chrono::Duration::hours(1)).to_rfc3339();
        assert_eq!(sleep_deadline(None, Some(&rfc), now), Ok(t + 3600));
        let hm = (now + chrono::Duration::hours(2))
            .format("%H:%M")
            .to_string();
        let got = sleep_deadline(None, Some(&hm), now).unwrap() - t;
        assert!((3540..=10_860).contains(&got), "{got}");
        assert!(sleep_deadline(Some("2d"), None, now).is_err());
        assert!(sleep_deadline(None, None, now).is_err());
        assert!(sleep_deadline(None, Some("later"), now).is_err());
    }

    // Serializes tests that mutate process-global env vars (CLAUDE_EVENT_QUEUE,
    // SESSION_TASK_CLI, WORKLOAD_QUEUE_TRANSITION). Without it, parallel test
    // execution interleaves env-var sets and the wrong tempdir / stub path is
    // observed by the function under test. Same pattern as `task_watch::tests`'
    // WORKLOAD_ENV_LOCK. Acquire BEFORE setting any env var; hold for the
    // entire body so the restore-on-drop window is exclusive.
    use std::sync::Mutex;
    static WORKLOAD_TEST_ENV_LOCK: Mutex<()> = Mutex::new(());

    #[test]
    fn shell_quote_plain() {
        assert_eq!(shell_quote("hello"), "'hello'");
    }

    #[test]
    fn shell_quote_with_apostrophe() {
        assert_eq!(shell_quote("it's"), "'it'\\''s'");
    }

    #[test]
    fn state_roundtrip() {
        let mut s = WorkloadState::new();
        s.insert(
            "foo".to_string(),
            WorkloadEntry {
                pane_id: "%3".to_string(),
                command: "sleep 10".to_string(),
                output: "/tmp/claude-workloads/foo.output".to_string(),
                started_at: "2026-01-01T00:00:00".to_string(),
                queue_id: None,
            },
        );
        let j = serde_json::to_string(&s).unwrap();
        let parsed: WorkloadState = serde_json::from_str(&j).unwrap();
        assert_eq!(parsed["foo"].pane_id, "%3");
        assert_eq!(parsed["foo"].command, "sleep 10");
        assert_eq!(parsed["foo"].queue_id, None);
    }

    #[test]
    fn state_roundtrip_with_queue_id() {
        // First-class workload model: when `workload run --queue-id`
        // is used, the qid is persisted in state.json so `cmd_kill`'s
        // synthesised event also carries it.
        let mut s = WorkloadState::new();
        s.insert(
            "scoped".to_string(),
            WorkloadEntry {
                pane_id: "%4".to_string(),
                command: "sleep 99".to_string(),
                output: "/tmp/claude-workloads/scoped.output".to_string(),
                started_at: "2026-05-03T05:00:00".to_string(),
                queue_id: Some("q-2026-05-03-test".to_string()),
            },
        );
        let j = serde_json::to_string(&s).unwrap();
        let parsed: WorkloadState = serde_json::from_str(&j).unwrap();
        assert_eq!(
            parsed["scoped"].queue_id.as_deref(),
            Some("q-2026-05-03-test")
        );
    }

    #[test]
    fn state_loads_legacy_entry_without_queue_id_field() {
        // Existing state.json files predate the queue_id field — must
        // deserialize cleanly with queue_id=None. (Path doesn't matter
        // here; we're testing JSON shape, not on-disk location.)
        let raw = r#"{"foo":{"pane_id":"%5","command":"x","output":"/tmp/x","started_at":"2026"}}"#;
        let parsed: WorkloadState = serde_json::from_str(raw).expect("legacy parse");
        assert_eq!(parsed["foo"].queue_id, None);
    }

    #[test]
    fn state_loads_missing_file_as_empty() {
        // load_state uses WORKLOAD_DIR which may not exist in CI — should return empty.
        let s = load_state();
        // Just verify no panic and is a BTreeMap
        let _ = s.len();
    }

    #[test]
    fn cmd_wait_without_force_flag_exits_with_code_2() {
        // Bare `workload wait <label>` must short-circuit BEFORE touching
        // any state — Andrew's rule (2026-05-01): the `workload-done`
        // claude-event is the canonical completion signal, polling is
        // redundant. The flag has to be hard to type accidentally.
        let rc = cmd_wait("nonexistent-label", 20, false);
        assert_eq!(
            rc, 2,
            "bare `workload wait` must exit 2 (opt-in required), got {rc}"
        );
    }

    #[test]
    fn cmd_wait_with_force_flag_proceeds_to_state_lookup() {
        // With the opt-in flag set, the gate is bypassed and we fall
        // through to the existing state-lookup code path. For a missing
        // label that yields exit code 1 ("No workload 'X'"), proving the
        // flag actually unblocked the function (versus the gate's exit 2).
        let rc = cmd_wait("definitely-not-a-real-workload-xyz", 20, true);
        assert_eq!(
            rc, 1,
            "opt-in `workload wait` should reach state lookup and exit 1 \
             for missing label, got {rc}"
        );
    }

    // ----- workload babysit -----

    /// Drive `babysit_loop` with a fake clock that advances by `poll`
    /// each `sleep`, a completion closure that flips to `Some(rc)` once
    /// the clock reaches `done_at`, and a heartbeat counter. Returns the
    /// outcome plus the recorded heartbeat timestamps.
    fn run_babysit_sim(
        heartbeat_secs: u64,
        max_block_secs: u64,
        poll_secs: u64,
        done_at: Option<u64>,
        done_rc: i32,
    ) -> (BabysitOutcome, Vec<u64>) {
        use std::cell::Cell;
        let clock = Cell::new(0u64);
        let heartbeats: std::cell::RefCell<Vec<u64>> = std::cell::RefCell::new(Vec::new());

        let outcome = babysit_loop(
            heartbeat_secs,
            max_block_secs,
            poll_secs,
            || match done_at {
                Some(t) if clock.get() >= t => Some(done_rc),
                _ => None,
            },
            || heartbeats.borrow_mut().push(clock.get()),
            || clock.get(),
            |secs| clock.set(clock.get() + secs),
        );
        (outcome, heartbeats.into_inner())
    }

    #[test]
    fn babysit_loop_returns_done_with_workload_rc() {
        // Workload finishes at t=30s; babysit must report Done(rc) and
        // stop (not run to max_block).
        let (outcome, _hb) = run_babysit_sim(60, 540, 15, Some(30), 0);
        assert_eq!(outcome, BabysitOutcome::Done(0));
    }

    #[test]
    fn babysit_loop_propagates_nonzero_workload_rc() {
        let (outcome, _hb) = run_babysit_sim(60, 540, 15, Some(45), 7);
        assert_eq!(outcome, BabysitOutcome::Done(7));
    }

    #[test]
    fn babysit_loop_times_out_to_still_running() {
        // Workload never finishes (done_at=None). After max_block the
        // loop must return StillRunning with elapsed >= max_block.
        let (outcome, _hb) = run_babysit_sim(60, 540, 15, None, 0);
        match outcome {
            BabysitOutcome::StillRunning(elapsed) => {
                assert!(
                    elapsed >= 540,
                    "elapsed should be >= max_block, got {elapsed}"
                );
            }
            other => panic!("expected StillRunning, got {other:?}"),
        }
    }

    #[test]
    fn babysit_loop_fires_heartbeats_on_cadence() {
        // 540s window, 60s heartbeat, 15s poll, never-finishing workload.
        // Expect an up-front heartbeat at t=0 plus one per 60s boundary
        // crossed before max_block: t=0,60,120,...,480 (t=540 hits the
        // max_block return before the heartbeat check). That's the
        // up-front pat + 8 boundary pats = 9 total.
        let (_outcome, hb) = run_babysit_sim(60, 540, 15, None, 0);
        assert_eq!(
            hb.first().copied(),
            Some(0),
            "must heartbeat up-front at t=0"
        );
        assert_eq!(
            hb.len(),
            9,
            "expected up-front + 8 boundary heartbeats, got {hb:?}"
        );
        // Every heartbeat after the first lands on a 60s multiple.
        for ts in &hb[1..] {
            assert_eq!(ts % 60, 0, "heartbeat {ts} not on a 60s boundary: {hb:?}");
        }
    }

    #[test]
    fn babysit_loop_heartbeats_at_least_once_even_on_fast_completion() {
        // Workload done almost immediately — the up-front heartbeat must
        // still fire so a long-registered queue item gets refreshed.
        let (outcome, hb) = run_babysit_sim(60, 540, 15, Some(0), 0);
        assert_eq!(outcome, BabysitOutcome::Done(0));
        assert_eq!(
            hb,
            vec![0],
            "up-front heartbeat must fire before completion check"
        );
    }

    #[test]
    fn babysit_loop_clamps_zero_poll() {
        // A degenerate --poll 0 must not spin forever: clamp to 1s so
        // the clock advances and max_block is eventually reached.
        let (outcome, _hb) = run_babysit_sim(60, 5, 0, None, 0);
        assert!(matches!(outcome, BabysitOutcome::StillRunning(_)));
    }

    #[test]
    fn cmd_babysit_rejects_bad_qid() {
        // A --qid that doesn't look like q-XXXX exits 2 (distinct from
        // the unknown-label exit 1) before any state lookup.
        let rc = cmd_babysit("any-label", "not-a-qid", 60, 540, 15);
        assert_eq!(rc, 2, "malformed qid must exit 2, got {rc}");
    }

    #[test]
    fn cmd_babysit_unknown_label_exits_1() {
        // Valid-looking qid but no such workload → exit 1, matching the
        // rest of the workload CLI's missing-label convention.
        let rc = cmd_babysit(
            "definitely-not-a-real-workload-xyz",
            "q-2026-06-03-test",
            60,
            540,
            15,
        );
        assert_eq!(rc, 1, "unknown label must exit 1, got {rc}");
    }

    /// Queue binding is MANDATORY — a workload that cannot be bound does
    /// not start. The escape hatches that used to let one run unbound
    /// (`--no-queue`, `WORKLOAD_QUEUE_AUTO_CREATE=0`) are gone, so the
    /// only remaining way to end up without a qid is an unreachable
    /// queue layer, and that is a startup ERROR rather than a degraded
    /// mode: an unbound workload is invisible to every queue-side orphan
    /// and stall check.
    ///
    /// The refusal is also pre-flighted ahead of everything with a side
    /// effect — no tmux session is required to reach it, which is what
    /// lets this be a unit test, and more importantly it means a host
    /// with no queue layer refuses BEFORE the same-label replace
    /// teardown could kill a running workload.
    #[test]
    fn cmd_run_refuses_to_start_when_queue_layer_is_unreachable() {
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_path = std::env::var("PATH").ok();
        let prev_home = std::env::var("HOME").ok();

        // Hide every place `find_session_task_cli` looks: the explicit
        // override, PATH, and ~/bin.
        unsafe {
            std::env::remove_var("SESSION_TASK_CLI");
            std::env::set_var("PATH", "");
            std::env::set_var("HOME", tmp.path());
        }
        let rc = cmd_run("no-queue-layer", &["true".to_string()], None);
        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_path {
                Some(v) => std::env::set_var("PATH", v),
                None => std::env::remove_var("PATH"),
            }
            match prev_home {
                Some(v) => std::env::set_var("HOME", v),
                None => std::env::remove_var("HOME"),
            }
        }

        assert_eq!(
            rc, QUEUE_BINDING_REQUIRED_EXIT,
            "an unbindable workload must refuse to start with \
             QUEUE_BINDING_REQUIRED_EXIT, not run unbound (got {rc})"
        );
    }

    #[test]
    fn launch_header_is_written_and_wait_for_launch_detects_dead_pane() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out = tmp.path().join("x.output");
        let exit = tmp.path().join("x.exit");
        let hl = write_launch_header(&out, "x", "'true'", "2026-01-01T00:00:00");
        let body = std::fs::read_to_string(&out).unwrap();
        assert!(body.contains("label=x") && body.contains("command='true'"));
        assert_eq!(hl, body.len() as u64);
        let short = Duration::from_millis(200);
        let tick = Duration::from_millis(20);
        // Pane gone, nothing past the header, no exit marker: failed launch.
        assert!(!wait_for_launch(&out, &exit, hl, short, tick, || false));
        // Pane alive.
        assert!(wait_for_launch(&out, &exit, hl, short, tick, || true));
        // Output grew (wrapper ran, pane already closed).
        append_launch_error(&out, "grew");
        assert!(wait_for_launch(&out, &exit, hl, short, tick, || false));
    }

    #[test]
    fn abort_launch_logs_reason_and_abandons_only_auto_created_item() {
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let rec = tmp.path().join("rec");
        let stub = tmp.path().join("st");
        std::fs::write(
            &stub,
            format!(
                "#!/bin/bash\nprintf '%s\\n' \"$@\" > {}\nexit 0\n",
                shell_quote(&rec.to_string_lossy())
            ),
        )
        .unwrap();
        let _ = std::fs::set_permissions(&stub, std::fs::Permissions::from_mode(0o755));
        unsafe { std::env::set_var("SESSION_TASK_CLI", &stub) };
        let out = tmp.path().join("y.output");
        abort_launch("y", &out, Some("q-test-0001"), "boom");
        let rec_before = std::fs::read_to_string(&rec).unwrap();
        // Caller-supplied item (None) is left alone.
        abort_launch("y", &out, None, "boom2");
        let rec_after = std::fs::read_to_string(&rec).unwrap();
        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }
        assert!(rec_before.contains("abandon") && rec_before.contains("q-test-0001"));
        assert!(rec_before.contains("--confirmed-dead"));
        assert_eq!(rec_before, rec_after);
        let log = std::fs::read_to_string(&out).unwrap();
        assert!(log.contains("[workload launch FAILED] boom"));
    }

    #[test]
    fn babysit_heartbeat_invokes_session_task_queue_heartbeat() {
        // Stub session-task as a recording bash script and verify
        // babysit_heartbeat shells out with `queue heartbeat <qid>`.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\nprintf '%s\\n' \"$@\" > {rec}\nexit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        babysit_heartbeat("q-2026-06-03-hb", "hb-label");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }

        assert!(
            recording.exists(),
            "stub session-task should have been invoked"
        );
        let recorded = std::fs::read_to_string(&recording).expect("read recording");
        assert!(
            recorded.contains("queue\nheartbeat\nq-2026-06-03-hb"),
            "expected `queue heartbeat <qid>` invocation in {recorded}"
        );
    }

    #[test]
    fn cmd_emit_done_writes_event_file() {
        // Point CLAUDE_EVENT_QUEUE at a tempdir; cmd_emit_done should
        // produce exactly one workload-done event with the right shape.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        // The shared guard (not a bare set_var) so we can't race
        // event_bus tests into leaking events to the live queue.
        let _env = crate::event_bus::test_support::EventQueueGuard::set(tmp.path());

        let rc = cmd_emit_done("test-task", 0, "/tmp/foo.output", false, None);
        assert_eq!(rc, 0);

        let entries: Vec<_> = std::fs::read_dir(tmp.path())
            .expect("read tempdir")
            .filter_map(Result::ok)
            .filter(|e| {
                e.file_name()
                    .to_string_lossy()
                    .ends_with("_workload-done.json")
            })
            .collect();
        assert_eq!(entries.len(), 1, "expected exactly one event");

        let body = std::fs::read_to_string(entries[0].path()).expect("read");
        let v: serde_json::Value = serde_json::from_str(&body).expect("json");
        assert_eq!(v["tag"], "workload-done");
        assert_eq!(v["data"]["label"], "test-task");
        assert_eq!(v["data"]["exit_code"], 0);
        assert_eq!(v["data"]["killed"], false);
        assert_eq!(v["data"]["log_path"], "/tmp/foo.output");
        // Without --queue-id, no queue_id field in event data.
        assert!(v["data"].get("queue_id").is_none());
    }

    #[test]
    fn cmd_emit_done_killed_marker() {
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(tmp.path());
        let rc = cmd_emit_done("killed-task", -15, "/tmp/k.output", true, None);
        assert_eq!(rc, 0);

        let entries: Vec<_> = std::fs::read_dir(tmp.path())
            .expect("read tempdir")
            .filter_map(Result::ok)
            .filter(|e| {
                e.file_name()
                    .to_string_lossy()
                    .ends_with("_workload-done.json")
            })
            .collect();
        assert_eq!(entries.len(), 1);
        let body = std::fs::read_to_string(entries[0].path()).expect("read");
        let v: serde_json::Value = serde_json::from_str(&body).expect("json");
        assert_eq!(v["data"]["killed"], true);
        assert_eq!(v["data"]["exit_code"], -15);
        assert!(v["message"]
            .as_str()
            .unwrap()
            .contains("workload killed-task killed"));
    }

    #[test]
    fn cmd_emit_done_with_queue_id_carries_qid_in_event() {
        // First-class workload model: --queue-id puts data.queue_id in
        // the event. Suppress the queue transition (no session-task on
        // PATH in CI) — that path is exercised in the stub-CLI test.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(tmp.path());
        let prev_t = std::env::var("WORKLOAD_QUEUE_TRANSITION").ok();
        unsafe {
            std::env::set_var("WORKLOAD_QUEUE_TRANSITION", "0");
        }

        let rc = cmd_emit_done(
            "qa-task",
            0,
            "/tmp/qa.output",
            false,
            Some("q-2026-05-03-test"),
        );
        assert_eq!(rc, 0);

        unsafe {
            match prev_t {
                Some(v) => std::env::set_var("WORKLOAD_QUEUE_TRANSITION", v),
                None => std::env::remove_var("WORKLOAD_QUEUE_TRANSITION"),
            }
        }

        let entries: Vec<_> = std::fs::read_dir(tmp.path())
            .expect("read tempdir")
            .filter_map(Result::ok)
            .filter(|e| {
                e.file_name()
                    .to_string_lossy()
                    .ends_with("_workload-done.json")
            })
            .collect();
        assert_eq!(entries.len(), 1, "expected one workload-done event");
        let body = std::fs::read_to_string(entries[0].path()).expect("read");
        let v: serde_json::Value = serde_json::from_str(&body).expect("json");
        assert_eq!(v["tag"], "workload-done");
        assert_eq!(v["data"]["queue_id"], "q-2026-05-03-test");
    }

    #[test]
    fn cmd_emit_done_calls_session_task_queue_done_on_clean_exit() {
        // Stub session-task as a recording bash script. Verify it was
        // invoked with `queue done <qid>` when exit_code=0 and
        // killed=false. SESSION_TASK_CLI overrides PATH lookup.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(tmp.path());
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_t = std::env::var("WORKLOAD_QUEUE_TRANSITION").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\nprintf '%s\\n' \"$@\" > {rec}\nexit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
            std::env::remove_var("WORKLOAD_QUEUE_TRANSITION");
        }

        let rc = cmd_emit_done(
            "stub-task",
            0,
            "/tmp/stub.output",
            false,
            Some("q-2026-05-03-stub"),
        );

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_t {
                Some(v) => std::env::set_var("WORKLOAD_QUEUE_TRANSITION", v),
                None => std::env::remove_var("WORKLOAD_QUEUE_TRANSITION"),
            }
        }

        assert_eq!(rc, 0);
        assert!(
            recording.exists(),
            "stub session-task should have been invoked"
        );
        let recorded = std::fs::read_to_string(&recording).expect("read recording");
        assert!(
            recorded.contains("queue\ndone\nq-2026-05-03-stub"),
            "expected `queue done <qid>` invocation in {recorded}"
        );
        assert!(
            recorded.contains("--silent"),
            "expected --silent flag in {recorded}"
        );
    }

    #[test]
    fn cmd_emit_done_calls_queue_abandon_on_failure() {
        // Stub session-task. Verify `queue abandon <qid> --reason ...`
        // when the workload exits non-zero. Reason should mention the
        // exit code so post-mortem inspection is straightforward.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(tmp.path());
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_t = std::env::var("WORKLOAD_QUEUE_TRANSITION").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\nprintf '%s\\n' \"$@\" > {rec}\nexit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
            std::env::remove_var("WORKLOAD_QUEUE_TRANSITION");
        }

        let rc = cmd_emit_done(
            "fail-task",
            7,
            "/tmp/fail.output",
            false,
            Some("q-2026-05-03-fail"),
        );

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_t {
                Some(v) => std::env::set_var("WORKLOAD_QUEUE_TRANSITION", v),
                None => std::env::remove_var("WORKLOAD_QUEUE_TRANSITION"),
            }
        }

        assert_eq!(rc, 0);
        assert!(recording.exists(), "stub should have been invoked");
        let recorded = std::fs::read_to_string(&recording).expect("read recording");
        assert!(
            recorded.contains("queue\nabandon\nq-2026-05-03-fail"),
            "expected `queue abandon <qid>` in {recorded}"
        );
        assert!(recorded.contains("--reason"));
        assert!(
            recorded.contains("rc=7"),
            "abandon reason must mention exit code: {recorded}"
        );
        // The reaper holds the wrapped command's exit code, so it is one of
        // the few callers with POSITIVE evidence the process died. Without
        // this flag `session-task` quarantines the item (keeps the scope
        // locked) instead of releasing it, and every finished-with-error
        // workload would leave its scope wedged.
        assert!(
            recorded.contains("--confirmed-dead"),
            "reaper abandon must pass --confirmed-dead: {recorded}"
        );
    }

    #[test]
    fn cmd_emit_done_calls_queue_abandon_on_kill() {
        // Killed workloads transition to abandoned with a reason
        // mentioning the kill — symmetric with non-zero exit handling.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(tmp.path());
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_t = std::env::var("WORKLOAD_QUEUE_TRANSITION").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\nprintf '%s\\n' \"$@\" > {rec}\nexit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
            std::env::remove_var("WORKLOAD_QUEUE_TRANSITION");
        }

        let rc = cmd_emit_done(
            "killed-task",
            -15,
            "/tmp/killed.output",
            true,
            Some("q-2026-05-03-killed"),
        );

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_t {
                Some(v) => std::env::set_var("WORKLOAD_QUEUE_TRANSITION", v),
                None => std::env::remove_var("WORKLOAD_QUEUE_TRANSITION"),
            }
        }

        assert_eq!(rc, 0);
        let recorded = std::fs::read_to_string(&recording).expect("read recording");
        assert!(
            recorded.contains("queue\nabandon\nq-2026-05-03-killed"),
            "killed → abandon expected: {recorded}"
        );
        assert!(
            recorded.contains("killed"),
            "reason must mention kill: {recorded}"
        );
    }

    #[test]
    fn cmd_emit_done_queue_transition_skipped_by_env() {
        // WORKLOAD_QUEUE_TRANSITION=0 must skip the session-task call
        // entirely (regression safety + test-harness escape hatch).
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(tmp.path());
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_t = std::env::var("WORKLOAD_QUEUE_TRANSITION").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\nprintf '%s\\n' \"$@\" > {rec}\nexit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
            std::env::set_var("WORKLOAD_QUEUE_TRANSITION", "0");
        }

        let rc = cmd_emit_done(
            "skip-task",
            0,
            "/tmp/skip.output",
            false,
            Some("q-2026-05-03-skip"),
        );

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_t {
                Some(v) => std::env::set_var("WORKLOAD_QUEUE_TRANSITION", v),
                None => std::env::remove_var("WORKLOAD_QUEUE_TRANSITION"),
            }
        }

        assert_eq!(rc, 0);
        assert!(
            !recording.exists(),
            "stub must NOT be invoked when WORKLOAD_QUEUE_TRANSITION=0"
        );
    }

    // ---------------------------------------------------------------
    // Auto-register tests (workloads-as-first-class-queue-items by
    // default — Andrew DM 2026-05-04 21:02 ET).
    //
    // These exercise `auto_create_and_register_queue_item` directly
    // (cmd_run is wedged behind the live `tasks` tmux session, which
    // we don't want to spin up in unit tests). The helper is the
    // single source of truth for the queue-add + register semantics
    // — testing it covers the auto-register path comprehensively.
    // ---------------------------------------------------------------

    /// Build a session-task stub that records argv to `recording` and
    /// emits a fake `queue add --json` payload on stdout when invoked
    /// with `queue add`. `register` invocations succeed silently.
    /// Returns the path to the stub.
    fn write_session_task_stub(
        tmp: &std::path::Path,
        recording: &std::path::Path,
        synth_qid: &str,
    ) -> PathBuf {
        let stub_path = tmp.join("session-task-stub");
        // Append all invocations to recording (one block per call,
        // separated by `---`) so multi-call tests can inspect both
        // the add AND the register call.
        let stub = format!(
            "#!/bin/bash\n\
             {{\n\
               printf '=== invocation ===\\n'\n\
               printf '%s\\n' \"$@\"\n\
             }} >> {rec}\n\
             # When invoked with `queue add`, emit JSON containing the\n\
             # synthesised qid on stdout. Otherwise (`queue register`,\n\
             # etc.) just exit cleanly.\n\
             if [[ \"$1\" == \"queue\" && \"$2\" == \"add\" ]]; then\n\
               printf '{{\"id\":\"%s\",\"group_id\":\"g-test\",\"position\":1,\"ready_now\":true,\"serialized_after\":[],\"depends_on\":[],\"dep_blockers\":[],\"scope\":[\"workload:stub\"],\"running_scope_conflicts\":[],\"spawn_instruction\":\"READY\"}}\\n' '{qid}'\n\
             fi\n\
             exit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
            qid = synth_qid,
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));
        stub_path
    }

    #[test]
    fn auto_create_calls_queue_add_with_workload_scope() {
        // Default-on auto-register: cmd_run with no --queue-id should
        // call `session-task queue add --scope workload:<label> --force-enqueue`.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = write_session_task_stub(tmp.path(), &recording, "q-test-auto-1");

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        let result = auto_create_and_register_queue_item("auto-test-1", "echo hello world");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }

        let qid = result.expect("auto-create should succeed");
        assert_eq!(qid, "q-test-auto-1");

        assert!(recording.exists(), "stub should have been invoked");
        let recorded = std::fs::read_to_string(&recording).expect("read");
        // First invocation: queue add with workload:<label> scope.
        assert!(
            recorded.contains("queue\nadd"),
            "expected queue add invocation: {recorded}"
        );
        assert!(
            recorded.contains("workload:auto-test-1"),
            "scope must be workload:<label>: {recorded}"
        );
        assert!(
            recorded.contains("--force-enqueue"),
            "must pass --force-enqueue to bypass scope conflicts: {recorded}"
        );
        assert!(
            recorded.contains("--json"),
            "queue add must request JSON output to parse qid: {recorded}"
        );
        // Summary should be derived from the command (first ~60 chars).
        assert!(
            recorded.contains("echo hello world"),
            "summary should contain command snippet: {recorded}"
        );
        // Created-by stamp identifies the source.
        assert!(
            recorded.contains("workload"),
            "created-by stamp expected: {recorded}"
        );
    }

    #[test]
    fn auto_create_calls_register_after_add() {
        // After `queue add` returns the qid, we MUST call `queue
        // register <qid> --silent` so the row is in `running` state
        // (matches the agent-spawn pattern). Without --silent the
        // pingme would double-fire alongside the workload's own start
        // banner.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = write_session_task_stub(tmp.path(), &recording, "q-test-reg-1");

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        let _ = auto_create_and_register_queue_item("reg-test", "true");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }

        let recorded = std::fs::read_to_string(&recording).expect("read");
        // Must contain a register invocation with the qid + --silent.
        assert!(
            recorded.contains("queue\nregister\nq-test-reg-1"),
            "expected `queue register <qid>`: {recorded}"
        );
        assert!(
            recorded.contains("--silent"),
            "register must use --silent: {recorded}"
        );
        // And the order: add comes BEFORE register (substring index check).
        let add_idx = recorded.find("queue\nadd").expect("add invocation");
        let reg_idx = recorded
            .find("queue\nregister")
            .expect("register invocation");
        assert!(
            add_idx < reg_idx,
            "add must precede register: add={add_idx}, register={reg_idx}"
        );
    }

    #[test]
    fn auto_create_returns_err_when_session_task_missing() {
        // CLI not on PATH → fail-soft contract: caller logs warning
        // and continues without a queue row. The helper itself returns
        // Err so the caller can decide what to do.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_path = std::env::var("PATH").ok();
        let prev_home = std::env::var("HOME").ok();

        // Point env vars at an empty tempdir so the find_session_task_cli
        // walk (PATH first, $HOME/bin/session-task fallback) finds nothing.
        let tmp = tempfile::tempdir().expect("tempdir");
        unsafe {
            std::env::remove_var("SESSION_TASK_CLI");
            std::env::set_var("PATH", tmp.path()); // empty dir
            std::env::set_var("HOME", tmp.path()); // no $HOME/bin/session-task
        }

        let result = auto_create_and_register_queue_item("missing-cli-test", "true");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_path {
                Some(v) => std::env::set_var("PATH", v),
                None => std::env::remove_var("PATH"),
            }
            match prev_home {
                Some(v) => std::env::set_var("HOME", v),
                None => std::env::remove_var("HOME"),
            }
        }

        assert!(
            result.is_err(),
            "helper must return Err when CLI missing: {:?}",
            result
        );
        let err = result.unwrap_err();
        assert!(
            err.contains("not found"),
            "error message should mention CLI not found: {err}"
        );
    }

    #[test]
    fn auto_create_returns_err_on_queue_add_failure() {
        // session-task queue add exits non-zero (e.g. malformed args,
        // DB lock contention) → helper returns Err. Important: we do
        // NOT proceed to `register` against an unknown qid.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let recording = tmp.path().join("session-task.recording");
        // Stub that fails on queue add.
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\n\
             printf '%s\\n' \"$@\" >> {rec}\n\
             if [[ \"$1\" == \"queue\" && \"$2\" == \"add\" ]]; then\n\
               printf 'simulated queue add failure\\n' >&2\n\
               exit 7\n\
             fi\n\
             exit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        let result = auto_create_and_register_queue_item("fail-add-test", "true");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }

        assert!(
            result.is_err(),
            "helper must return Err when queue add fails: {:?}",
            result
        );
        let err = result.unwrap_err();
        assert!(
            err.contains("queue add"),
            "error must mention queue add: {err}"
        );
        // Crucially, register should NOT have been called.
        let recorded = std::fs::read_to_string(&recording).expect("read");
        assert!(
            !recorded.contains("queue\nregister"),
            "register must NOT run after add failure: {recorded}"
        );
    }

    #[test]
    fn auto_create_returns_err_on_malformed_json() {
        // Stub returns success but emits non-JSON on stdout. Helper
        // must surface the parse error so the caller can fail-soft.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let stub_path = tmp.path().join("session-task-stub");
        let stub = "#!/bin/bash\n\
                    if [[ \"$1\" == \"queue\" && \"$2\" == \"add\" ]]; then\n\
                      printf 'this is not json\\n'\n\
                    fi\n\
                    exit 0\n";
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        let result = auto_create_and_register_queue_item("malformed-json-test", "true");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }

        assert!(result.is_err(), "malformed JSON must surface as Err");
        let err = result.unwrap_err();
        assert!(
            err.to_lowercase().contains("json"),
            "error should mention JSON: {err}"
        );
    }

    #[test]
    fn auto_create_register_failure_still_returns_qid() {
        // queue add succeeds (qid extracted); queue register fails.
        // The helper still returns Ok(qid) because:
        //   * The row exists in the queue (visible in `queue list`)
        //   * The done/abandon transition path can still clean it up
        //   * The user-facing visibility goal is met
        // Better to have a row in `pending` than no row at all.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let stub_path = tmp.path().join("session-task-stub");
        let stub = "#!/bin/bash\n\
                    if [[ \"$1\" == \"queue\" && \"$2\" == \"add\" ]]; then\n\
                      printf '{\"id\":\"q-soft-fail\",\"ready_now\":true}\\n'\n\
                      exit 0\n\
                    fi\n\
                    if [[ \"$1\" == \"queue\" && \"$2\" == \"register\" ]]; then\n\
                      printf 'simulated register failure\\n' >&2\n\
                      exit 5\n\
                    fi\n\
                    exit 0\n";
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        let result = auto_create_and_register_queue_item("register-fail-test", "true");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }

        let qid = result.expect("register failure should be soft (Ok-soft)");
        assert_eq!(qid, "q-soft-fail");
    }

    // ---------------------------------------------------------------
    // inject_workload_scope_token tests (q-2026-05-20-7482).
    //
    // The exporter at exporters/work-queue-exporter/work_queue_exporter.py
    // (~line 299) finds the heartbeat file via a `workload:<label>`
    // scope token on the queue item. When the queue item was created
    // BEFORE the workload started (the common main-loop pattern:
    // queue.add → queue.register → workload.run --queue-id), the
    // scope is whatever the main loop chose (typically `resource:` or
    // a repo: scope) and has no workload: token. `inject_workload_scope_token`
    // is the systemic fix — the workload runner knows label+qid at
    // startup and appends the token itself.
    // ---------------------------------------------------------------

    /// Build a recording session-task stub that:
    ///   * appends argv to `recording` (one block per call, separator `=== invocation ===`)
    ///   * exits 0 on every invocation
    fn write_inject_recording_stub(tmp: &std::path::Path, recording: &std::path::Path) -> PathBuf {
        let stub_path = tmp.join("session-task-inject-stub");
        let stub = format!(
            "#!/bin/bash\n\
             {{\n\
               printf '=== invocation ===\\n'\n\
               printf '%s\\n' \"$@\"\n\
             }} >> {rec}\n\
             exit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));
        stub_path
    }

    #[test]
    fn inject_workload_scope_token_calls_update_scope() {
        // Happy path: caller supplies qid → helper invokes
        // `session-task queue update-scope <qid> workload:<label>`.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = write_inject_recording_stub(tmp.path(), &recording);

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        inject_workload_scope_token("promote-3-shows", "q-2026-05-20-13b9");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }

        assert!(recording.exists(), "stub should have been invoked");
        let recorded = std::fs::read_to_string(&recording).expect("read");
        assert!(
            recorded.contains("queue\nupdate-scope\nq-2026-05-20-13b9"),
            "expected `queue update-scope <qid>` invocation: {recorded}"
        );
        assert!(
            recorded.contains("workload:promote-3-shows"),
            "must pass workload:<label> token: {recorded}"
        );
    }

    #[test]
    fn inject_workload_scope_token_is_fail_soft_on_missing_cli() {
        // CLI not on PATH → helper logs a warning and RETURNS (does
        // not panic). The workload must keep running even when the
        // queue layer is unreachable.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_path = std::env::var("PATH").ok();
        let prev_home = std::env::var("HOME").ok();

        let tmp = tempfile::tempdir().expect("tempdir");
        unsafe {
            std::env::remove_var("SESSION_TASK_CLI");
            std::env::set_var("PATH", tmp.path()); // empty
            std::env::set_var("HOME", tmp.path());
        }

        // Should not panic, should not stall.
        inject_workload_scope_token("missing-cli", "q-x");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_path {
                Some(v) => std::env::set_var("PATH", v),
                None => std::env::remove_var("PATH"),
            }
            match prev_home {
                Some(v) => std::env::set_var("HOME", v),
                None => std::env::remove_var("HOME"),
            }
        }
    }

    #[test]
    fn inject_workload_scope_token_is_fail_soft_on_nonzero_exit() {
        // session-task update-scope exits non-zero (e.g. item not
        // found) → helper logs a warning and RETURNS. Workload
        // startup must not block on queue-layer errors.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let stub_path = tmp.path().join("inject-fail-stub");
        let stub = "#!/bin/bash\nprintf 'simulated failure\\n' >&2\nexit 1\n";
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        // Should not panic, should return after the stub's exit 1.
        inject_workload_scope_token("fail-stub", "q-fail");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }
    }

    #[test]
    fn inject_workload_scope_token_is_idempotent() {
        // Two consecutive calls with the same qid+label must both
        // invoke `queue update-scope`; the subcommand itself is
        // idempotent (tested separately in session-task pytest
        // suite). The point of this test is that the Rust helper
        // doesn't dedupe or short-circuit on a re-run (re-running
        // `workload run LABEL --queue-id X` is the operator's
        // signal that they want the token to exist; we delegate
        // idempotency to update-scope rather than caching state
        // here).
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = write_inject_recording_stub(tmp.path(), &recording);

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
        }

        inject_workload_scope_token("idem", "q-idem");
        inject_workload_scope_token("idem", "q-idem");

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
        }

        let recorded = std::fs::read_to_string(&recording).expect("read");
        let invocations = recorded.matches("=== invocation ===").count();
        assert_eq!(
            invocations, 2,
            "both calls must invoke session-task (delegated idempotency): {recorded}"
        );
        // Both invocations should target the same qid + token.
        let qid_count = recorded.matches("q-idem").count();
        assert_eq!(
            qid_count, 2,
            "qid must appear in both invocations: {recorded}"
        );
        let token_count = recorded.matches("workload:idem").count();
        assert_eq!(
            token_count, 2,
            "token must appear in both invocations: {recorded}"
        );
    }

    #[test]
    fn run_session_task_with_timeout_kills_runaway_child() {
        // A wedged session-task must not stall the workload startup
        // path. The bounded timeout (here 1s) must fire and we must
        // get TimedOut back.
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let stub_path = tmp.path().join("hang-stub");
        let stub = "#!/bin/bash\nsleep 30\n";
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        let start = std::time::Instant::now();
        let res = run_session_task_with_timeout(
            &stub_path,
            &["queue".to_string(), "add".to_string()],
            1, // 1 second
        );
        let elapsed = start.elapsed();

        assert!(res.is_err(), "hang-stub must trip the timeout");
        let err = res.unwrap_err();
        assert_eq!(err.kind(), std::io::ErrorKind::TimedOut);
        // Loose upper bound: should be ~1s (50ms poll interval). 5s
        // gives us plenty of slack on a loaded test runner without
        // letting a regression that disables the timeout slip through.
        assert!(
            elapsed < std::time::Duration::from_secs(5),
            "timeout fired too late: {elapsed:?}"
        );
    }

    // ----- build_wrapper_script: PTY-wrap + raw-output tests ----------------

    #[test]
    fn wrapper_script_never_uses_a_line_buffering_prefixer() {
        // Wrapper-side output (headers, footer) goes straight to .output
        // (`exec >> OUT 2>&1`), and the payload's per-line timestamps come
        // from `workload stamp`, which prefixes at segment START and never
        // holds a segment. What must stay GONE is every prefixer that reads a
        // whole LINE first: the `ts | tee` chain block-buffered on `\n`,
        // swallowing `\r`-separated progress frames from rsync/curl/pv until a
        // final newline arrived — the bug behind q-2026-05-13-e6ab — and the
        // pure-bash `date -Is` read-loop fallback had the same problem.
        let script = build_wrapper_script(
            "demo",
            "echo hi",
            Path::new("/tmp/claude-workloads/demo.output"),
            Path::new("/tmp/claude-workloads/demo.exit"),
            Path::new("/tmp/claude-wl-rt/demo.heartbeat"),
            Path::new("/tmp/claude-workloads/demo.pgid"),
            "/usr/local/bin/claude-watch",
            None,
        );
        assert!(
            !script.contains("ts '%Y-%m-%dT%H:%M:%S%z '"),
            "wrapper must NOT pipe through `ts` (it `\\n`-buffers, killing \\r progress):\n{script}"
        );
        assert!(
            !script.contains("while IFS= read -r line"),
            "wrapper must NOT use the per-line bash fallback (same `\\n`-buffer problem):\n{script}"
        );
        assert!(
            script.contains("exec >> '/tmp/claude-workloads/demo.output' 2>&1"),
            "wrapper must redirect headers/footers straight into the .output path:\n{script}"
        );
    }

    #[test]
    fn wrapper_script_sources_host_exec_env_generically() {
        // The wrapper must best-effort source the operator-configured
        // host-exec env config so the user command inherits the operator's
        // KEY=VALUE pairs — and it must reference NO specific tool (generic).
        let script = build_wrapper_script(
            "hee",
            "echo hi",
            Path::new("/tmp/claude-workloads/hee.output"),
            Path::new("/tmp/claude-workloads/hee.exit"),
            Path::new("/tmp/claude-wl-rt/hee.heartbeat"),
            Path::new("/tmp/claude-workloads/hee.pgid"),
            "/usr/local/bin/claude-watch",
            None,
        );
        // Sources with `set -a` (export) and swallows errors (`|| true`).
        assert!(
            script.contains("set -a; . \"$__hee\"") && script.contains("|| true"),
            "wrapper must best-effort `set -a; source` the host-exec env:\n{script}"
        );
        // Handles both a file and a directory of files.
        assert!(
            script.contains("if [ -f \"$__hee\" ]") && script.contains("elif [ -d \"$__hee\" ]"),
            "wrapper must handle both a file and a dir of env files:\n{script}"
        );
        // Generic: the wrapper source references no specific capture tool.
        assert!(
            !script.to_lowercase().contains("atuin"),
            "wrapper must stay tool-agnostic (no atuin/tool specifics):\n{script}"
        );
    }

    // --- `workload stamp` -------------------------------------------------

    fn stamp_to_string(input: &str) -> String {
        let mut out: Vec<u8> = Vec::new();
        let mut n = 0;
        stamp_stream(input.as_bytes(), &mut out, || {
            n += 1;
            format!("T{n} ")
        })
        .expect("stamp");
        String::from_utf8(out).expect("utf8")
    }

    #[test]
    fn stamp_prefixes_every_newline_segment() {
        assert_eq!(stamp_to_string("a\nb\n"), "T1 a\nT2 b\n");
    }

    #[test]
    fn stamp_leaves_empty_lines_empty() {
        // A blank separator line must NOT become a line whose only content is
        // a timestamp — the .output would grow noise and the dashboard would
        // render a row with a time and nothing in it.
        assert_eq!(stamp_to_string("a\n\nb\n"), "T1 a\n\nT2 b\n");
    }

    #[test]
    fn stamp_treats_cr_as_a_segment_boundary_without_buffering() {
        // The whole reason this filter exists: `\r`-separated progress frames
        // (rsync --progress, curl, pv) each get their OWN timestamp, and
        // nothing waits for a trailing newline.
        assert_eq!(
            stamp_to_string("10%\r20%\rdone\n"),
            "T1 10%\rT2 20%\rT3 done\n"
        );
    }

    #[test]
    fn stamp_does_not_split_crlf() {
        // A PTY turns every `\n` into `\r\n`; a prefix inserted BETWEEN those
        // two bytes would produce a timestamp-only line for every real line.
        assert_eq!(stamp_to_string("a\r\nb\r\n"), "T1 a\r\nT2 b\r\n");
    }

    #[test]
    fn stamp_stamps_an_unterminated_tail() {
        // `Continue? ` with no newline still reaches the file, dated — it is
        // not held back waiting for a terminator.
        assert_eq!(stamp_to_string("Continue? "), "T1 Continue? ");
    }

    #[test]
    fn stamp_carries_segment_state_across_read_chunks() {
        // The filter reads in chunks; a segment that straddles a chunk
        // boundary must not get a second prefix mid-line. Drive it with a
        // reader that hands over one byte at a time.
        struct OneByteAtATime<'a> {
            data: &'a [u8],
            pos: usize,
        }
        impl std::io::Read for OneByteAtATime<'_> {
            fn read(&mut self, buf: &mut [u8]) -> std::io::Result<usize> {
                if self.pos >= self.data.len() || buf.is_empty() {
                    return Ok(0);
                }
                buf[0] = self.data[self.pos];
                self.pos += 1;
                Ok(1)
            }
        }
        let mut out: Vec<u8> = Vec::new();
        let mut n = 0;
        stamp_stream(
            OneByteAtATime {
                data: b"hello\nworld\n",
                pos: 0,
            },
            &mut out,
            || {
                n += 1;
                format!("T{n} ")
            },
        )
        .expect("stamp");
        assert_eq!(String::from_utf8(out).unwrap(), "T1 hello\nT2 world\n");
    }

    #[test]
    fn stamp_prefix_now_is_iso8601_seconds() {
        // The format the queue-minisite parser splits back off: `date
        // -Iseconds` plus exactly one space.
        let p = stamp_prefix_now();
        assert!(p.ends_with(' '), "prefix must end in one space: {p:?}");
        let body = p.trim_end();
        assert!(!body.contains(' '), "prefix must be one token: {p:?}");
        assert_eq!(
            body.len(),
            "2026-09-28T22:53:35-04:00".len(),
            "unexpected shape: {p:?}"
        );
        assert!(
            body.as_bytes()[4] == b'-' && body.as_bytes()[10] == b'T',
            "not ISO8601: {p:?}"
        );
        // Parseable back as an offset datetime.
        chrono::DateTime::parse_from_rfc3339(body).unwrap_or_else(|e| panic!("{body:?}: {e}"));
    }

    /// Runs the GENERATED wrapper with a stub `claude-watch` whose `workload
    /// stamp` behaves like the real one, and proves the piping is wired up:
    /// the payload's lines land in `.output` dated, the wrapper's own header
    /// stays undated, and `EC` is the PAYLOAD's exit code (PIPESTATUS[0]) and
    /// not the filter's.
    #[test]
    fn wrapper_script_stamps_payload_lines_and_keeps_payload_rc() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("st.output");
        let exit_path = tmp.path().join("st.exit");
        let script_path = tmp.path().join("st.sh");
        let fake_exe = tmp.path().join("fake-claude-watch");
        std::fs::write(
            &fake_exe,
            "#!/bin/bash\n\
             if [ \"$1\" = workload ] && [ \"$2\" = stamp ]; then\n\
               while IFS= read -r l; do printf '%s %s\\n' \"$(date -Iseconds)\" \"$l\"; done\n\
               exit 0\n\
             fi\n\
             exit 0\n",
        )
        .expect("write fake exe");
        std::fs::set_permissions(&fake_exe, std::fs::Permissions::from_mode(0o700)).expect("chmod");

        let script = build_wrapper_script(
            "st",
            "echo one; echo two; exit 7",
            &out_path,
            &exit_path,
            &tmp.path().join("st.runtime.heartbeat"),
            &tmp.path().join("st.pgid"),
            &fake_exe.to_string_lossy(),
            None,
        )
        .replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        let status = Command::new("bash")
            .arg(&script_path)
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .status()
            .expect("run wrapper");
        assert!(status.success(), "wrapper own rc: {status:?}");
        std::thread::sleep(Duration::from_millis(200));

        let body = std::fs::read_to_string(&out_path).expect("read .output");
        // Payload lines are dated.
        for want in ["one", "two"] {
            let line = body
                .lines()
                .find(|l| l.ends_with(want))
                .unwrap_or_else(|| panic!("no {want:?} line in:\n{body}"));
            assert!(
                line.len() > want.len() + 20 && line.as_bytes()[4] == b'-',
                "payload line must carry an ISO8601 prefix: {line:?}\n{body}"
            );
        }
        // The wrapper's own header is written straight to the file and stays
        // undated — it already carries `Started:` in its text.
        assert!(
            body.contains("\n=== workload: st ===\n") || body.starts_with("=== workload: st ==="),
            "header must stay verbatim:\n{body}"
        );
        // PIPESTATUS[0], not the filter's 0.
        assert!(
            body.contains("=== DONE (exit 7)"),
            "DONE line must carry the PAYLOAD rc:\n{body}"
        );
        let rc = std::fs::read_to_string(&exit_path).expect("read .exit");
        assert_eq!(rc.trim(), "7", ".exit must record the payload rc");
    }

    #[test]
    fn wrapper_script_falls_back_when_stamp_probe_fails() {
        // A binary that exits 0 but echoes nothing (an OLDER claude-watch,
        // whose `workload stamp` is an unknown subcommand) must NOT get the
        // pipe — piping into it would throw the workload's entire output away.
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("fb.output");
        let exit_path = tmp.path().join("fb.exit");
        let script_path = tmp.path().join("fb.sh");

        let script = build_wrapper_script(
            "fb",
            "echo kept",
            &out_path,
            &exit_path,
            &tmp.path().join("fb.runtime.heartbeat"),
            &tmp.path().join("fb.pgid"),
            "/bin/true",
            None,
        )
        .replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        Command::new("bash")
            .arg(&script_path)
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .status()
            .expect("run wrapper");
        std::thread::sleep(Duration::from_millis(200));
        let body = std::fs::read_to_string(&out_path).expect("read .output");
        assert!(
            body.contains("kept"),
            "payload output must survive a failed stamp probe:\n{body}"
        );
    }

    #[test]
    fn wrapper_script_honours_workload_stamp_opt_out() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("oo.output");
        let exit_path = tmp.path().join("oo.exit");
        let script_path = tmp.path().join("oo.sh");
        let fake_exe = tmp.path().join("fake-claude-watch");
        std::fs::write(
            &fake_exe,
            "#!/bin/bash\n\
             if [ \"$1\" = workload ] && [ \"$2\" = stamp ]; then\n\
               while IFS= read -r l; do printf '%s %s\\n' \"$(date -Iseconds)\" \"$l\"; done\n\
               exit 0\n\
             fi\n\
             exit 0\n",
        )
        .expect("write fake exe");
        std::fs::set_permissions(&fake_exe, std::fs::Permissions::from_mode(0o700)).expect("chmod");

        let script = build_wrapper_script(
            "oo",
            "echo plain",
            &out_path,
            &exit_path,
            &tmp.path().join("oo.runtime.heartbeat"),
            &tmp.path().join("oo.pgid"),
            &fake_exe.to_string_lossy(),
            None,
        )
        .replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        Command::new("bash")
            .arg(&script_path)
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .env("WORKLOAD_STAMP", "0")
            .status()
            .expect("run wrapper");
        std::thread::sleep(Duration::from_millis(200));
        let body = std::fs::read_to_string(&out_path).expect("read .output");
        // The `Command: echo plain` header echo also contains "plain", so match
        // the payload line exactly rather than by substring.
        assert!(
            body.lines().any(|l| l.trim_end() == "plain"),
            "WORKLOAD_STAMP=0 must leave the payload line verbatim:\n{body}"
        );
    }
    #[test]
    fn wrapper_script_wraps_user_command_in_pty() {
        // The user command runs under `script -q -f -e -c <STR> /dev/null`
        // so progress-emitting tools (rsync --progress, curl,
        // wget --progress, pv) see a TTY and emit `\r`-separated
        // progress frames continuously instead of suppressing them
        // entirely. `-q` quiets script's banner; `-f` flushes after
        // every write so bytes hit fd1 immediately; `-e` propagates
        // the child's exit code so the wrapper sees the real rc.
        let script = build_wrapper_script(
            "pty",
            "rsync --progress src dst",
            Path::new("/tmp/pty.output"),
            Path::new("/tmp/pty.exit"),
            Path::new("/tmp/claude-wl-rt/pty.heartbeat"),
            Path::new("/tmp/claude-workloads/demo.pgid"),
            "/usr/bin/claude-watch",
            None,
        );
        assert!(
            script.contains(r#"exec script -q -f -e -c "$WORKLOAD_INNER_CMD" /dev/null"#),
            "wrapper must wrap user command in `script -q -f -e -c` for PTY allocation \
             with exit-code propagation:\n{script}"
        );
        // The `script` invocation is `exec`ed from the setsid'd bash
        // that records the pgid — exec preserves the pid, so the
        // recorded id stays valid for the whole run. Both the stamped
        // and unstamped branches run the same $WORKLOAD_PAYLOAD.
        assert!(
            script.contains("WORKLOAD_PAYLOAD='exec script -q -f -e -c"),
            "PTY payload must be assembled into $WORKLOAD_PAYLOAD:\n{script}"
        );
        assert!(
            script.contains("setsid --wait bash -c \"$WORKLOAD_RECORD_PGID; $WORKLOAD_PAYLOAD\""),
            "payload must go through the pgid-recording setsid bash:\n{script}"
        );
        assert!(
            script.contains("WORKLOAD_PTY"),
            "wrapper must honor WORKLOAD_PTY=0 opt-out:\n{script}"
        );
        // The no-PTY fallback path (when `script` is missing, or
        // WORKLOAD_PTY=0) still runs the user command via setsid bash.
        assert!(
            script.contains("setsid --wait bash -c "),
            "wrapper must retain a non-PTY `setsid --wait bash -c` fallback:\n{script}"
        );
    }

    #[test]
    fn wrapper_script_no_unprefixed_tee_exec() {
        // Regression guard: the old wrapper had `exec > >(tee -a OUT) 2>&1`
        // (or `exec > >(ts | tee -a OUT) 2>&1`). The new wrapper writes
        // straight to the file via `exec >> OUT 2>&1` — no `tee`, no
        // `>( ... )` process substitution that would re-introduce
        // pipe-side buffering on the path between the user command
        // and the disk file.
        let script = build_wrapper_script(
            "guard",
            "true",
            Path::new("/tmp/g.output"),
            Path::new("/tmp/g.exit"),
            Path::new("/tmp/claude-wl-rt/guard.heartbeat"),
            Path::new("/tmp/claude-workloads/demo.pgid"),
            "/bin/claude-watch",
            None,
        );
        assert!(
            !script.contains("exec > >(tee -a"),
            "regressed to unprefixed tee:\n{script}"
        );
        assert!(
            !script.contains(">(tee -a"),
            "found `>(tee -a` — every wrapper-side write must go straight to the file (no process-sub pipe):\n{script}"
        );
        assert!(
            !script.contains("| tee -a"),
            "found a `| tee -a` chain — re-introduces pipe buffering between user cmd and .output:\n{script}"
        );
    }

    #[test]
    fn wrapper_script_preserves_headers_and_emit_done() {
        // The PTY change must NOT break the existing wrapper
        // structure: header lines, setsid invocation, exit-file write,
        // and the emit-done CLI call all stay.
        let script = build_wrapper_script(
            "wp",
            "true",
            Path::new("/tmp/wp.output"),
            Path::new("/tmp/wp.exit"),
            Path::new("/tmp/claude-wl-rt/wp.heartbeat"),
            Path::new("/tmp/claude-workloads/demo.pgid"),
            "/usr/bin/claude-watch",
            Some("q-2026-05-05-test"),
        );
        assert!(script.contains("=== workload: wp ==="));
        assert!(script.contains("setsid --wait"));
        assert!(script.contains("echo $EC > '/tmp/wp.exit'"));
        assert!(script.contains("workload emit-done --label 'wp'"));
        assert!(
            script.contains("--queue-id 'q-2026-05-05-test'"),
            "queue id must be plumbed into emit-done:\n{script}"
        );
        assert!(script.contains("=== DONE (exit $EC)"));
    }

    #[test]
    fn wrapper_script_line_buffers_via_stdbuf() {
        // Workload output reaching the .output file (and from there the
        // queue-minisite SSE tail and the browser) must arrive per-line,
        // not in 4-8KB stdio chunks. The wrapper must prepend `stdbuf
        // -oL -eL` to the inner `bash -c` so libc stdio in the workload's
        // child process tree line-buffers stdout/stderr.
        let script = build_wrapper_script(
            "lb",
            "echo hi",
            Path::new("/tmp/lb.output"),
            Path::new("/tmp/lb.exit"),
            Path::new("/tmp/claude-wl-rt/lb.heartbeat"),
            Path::new("/tmp/claude-workloads/demo.pgid"),
            "/usr/bin/claude-watch",
            None,
        );
        assert!(
            script.contains("stdbuf -oL -eL bash -c"),
            "wrapper must wrap the inner bash with `stdbuf -oL -eL` for libc-stdio programs:\n{script}"
        );
        assert!(
            script.contains("PYTHONUNBUFFERED=1"),
            "wrapper must set PYTHONUNBUFFERED=1 so Python children flush per-line:\n{script}"
        );
        assert!(
            script.contains("WORKLOAD_LINE_BUFFER"),
            "wrapper must honor the WORKLOAD_LINE_BUFFER opt-out env:\n{script}"
        );
        // The opt-out branch must still run the bare `setsid --wait bash -c`
        // (no `stdbuf` prefix) so tests can disable the wrapper.
        assert!(
            script.contains("setsid --wait bash -c "),
            "wrapper must retain a bare `setsid --wait bash -c` fallback:\n{script}"
        );
    }

    #[test]
    fn wrapper_script_no_queue_id_omits_arg() {
        // When the workload has no queue binding, the emit-done call
        // must NOT include `--queue-id` (legacy event shape).
        let script = build_wrapper_script(
            "wnq",
            "true",
            Path::new("/tmp/wnq.output"),
            Path::new("/tmp/wnq.exit"),
            Path::new("/tmp/claude-wl-rt/wnq.heartbeat"),
            Path::new("/tmp/claude-workloads/demo.pgid"),
            "/usr/bin/claude-watch",
            None,
        );
        assert!(
            !script.contains("--queue-id"),
            "no-queue workload must omit --queue-id from emit-done:\n{script}"
        );
    }

    /// End-to-end verification: actually execute the wrapper script and
    /// check that the .output file contains the user command's stdout
    /// AND the wrapper headers/footer. The old version of this test
    /// asserted ISO8601 prefixes on every line; the new wrapper writes
    /// raw output (no `ts` prefix) so we instead check that the body
    /// is non-empty, headers are present, and the user's echo output
    /// made it through.
    ///
    /// We run the wrapper directly (not through tmux). The wrapper
    /// includes a trailing `sleep 30` (so tmux pane stays alive a bit
    /// after exit) — we patch it to `sleep 0` before executing so the
    /// test runs in <1s.
    #[test]
    fn wrapper_script_runtime_emits_body_and_headers() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("rt.output");
        let exit_path = tmp.path().join("rt.exit");
        let script_path = tmp.path().join("rt.sh");

        // Use /bin/true as the "claude-watch" binary; the wrapper's
        // emit-done call becomes `/bin/true workload emit-done ...`
        // which exits 0 (true ignores its args) and the wrapper's
        // `|| true` swallows any anomaly.
        let rt_hb_path = tmp.path().join("rt.runtime.heartbeat");
        let script_full = build_wrapper_script(
            "rt",
            "echo first; echo second",
            &out_path,
            &exit_path,
            &rt_hb_path,
            &out_path.with_extension("pgid"),
            "/bin/true",
            None,
        );
        // Patch out the `sleep 30` keep-alive so the wrapper exits
        // promptly. The wrapper has exactly one `sleep 30\n` line.
        let script = script_full.replace("sleep 30\n", "sleep 0\n");
        assert_ne!(
            script, script_full,
            "expected `sleep 30` keep-alive in generated script"
        );

        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        let status = Command::new("bash")
            .arg(&script_path)
            .status()
            .expect("run wrapper");
        assert!(
            status.success(),
            "wrapper exited non-zero: {status:?}\nscript:\n{script}"
        );

        // The user command runs under `script -q -f`, which flushes
        // after every write — no buffering settle-time needed in
        // practice, but a small slack covers PTY teardown.
        std::thread::sleep(Duration::from_millis(200));

        let body =
            std::fs::read_to_string(&out_path).unwrap_or_else(|e| panic!("read {out_path:?}: {e}"));
        assert!(!body.is_empty(), "output file is empty; script:\n{script}");

        // No more ISO8601 prefix — verify the OPPOSITE: lines must NOT
        // be prefixed with a `YYYY-MM-DDTHH:MM:SS±HHMM ` timestamp.
        // (One header line `Started: <iso>` contains an ISO8601 but
        // not as a leading prefix — it's preceded by `Started: `.)
        let leading_ts_re =
            regex_lite::Regex::new(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:?\d{2} ")
                .expect("compile regex");
        for (i, line) in body.lines().enumerate() {
            if line.is_empty() {
                continue;
            }
            assert!(
                !leading_ts_re.is_match(line),
                "line {i} unexpectedly carries leading ISO8601 prefix: {line:?}\nfull body:\n{body}"
            );
        }

        assert!(
            body.contains("first") && body.contains("second"),
            "expected echoed text in output:\n{body}"
        );
        assert!(
            body.contains("=== workload: rt ==="),
            "expected workload header in output:\n{body}"
        );
        assert!(
            body.contains("=== DONE (exit 0)"),
            "expected DONE line in output:\n{body}"
        );
    }

    /// End-to-end verification of the PTY exit-code-propagation fix:
    /// when the inner command fails (`false`, `exit 7`, etc.), the
    /// wrapper's `EC=$?` must capture the real rc — NOT 0 from
    /// `script`'s own success. Without `script -e`, `script` swallows
    /// the child rc and the wrapper writes `=== DONE (exit 0) ===`
    /// even for a genuinely failed inner command, which then mis-
    /// routes the queue-bound workload to `done` instead of `abandon`
    /// (PR #138 contract).
    ///
    /// Three cases per failure mode:
    ///   * `false`          → `exit 1`
    ///   * `exit 7`         → `exit 7`
    ///   * `bash -c "exit 7"` → `exit 7` (extra layer; same rc)
    ///
    /// Plus the clean-exit baseline (`true` → `exit 0`) as a
    /// regression cover.
    #[test]
    fn wrapper_script_runtime_propagates_inner_exit_code() {
        // Requires `script` (util-linux) on PATH; the PTY branch is
        // where the bug lives. Without `script` the wrapper falls back
        // to bare `setsid --wait bash -c` which already propagates rc.
        if Command::new("sh")
            .args(["-c", "command -v script >/dev/null"])
            .status()
            .map(|s| !s.success())
            .unwrap_or(true)
        {
            eprintln!("script(1) not on PATH; skipping exit-code propagation test");
            return;
        }

        // (label, inner command, expected exit code)
        let cases: &[(&str, &str, i32)] = &[
            ("ecok", "true", 0),
            ("ecfalse", "false", 1),
            ("ecexit7", "exit 7", 7),
            ("ecbashexit7", "bash -c \"exit 7\"", 7),
        ];

        for (label, inner, expected_rc) in cases {
            let tmp = tempfile::tempdir().expect("tempdir");
            let out_path = tmp.path().join(format!("{label}.output"));
            let exit_path = tmp.path().join(format!("{label}.exit"));
            let rt_hb_path = tmp.path().join(format!("{label}.runtime.heartbeat"));
            let script_path = tmp.path().join(format!("{label}.sh"));

            let script_full = build_wrapper_script(
                label,
                inner,
                &out_path,
                &exit_path,
                &rt_hb_path,
                &out_path.with_extension("pgid"),
                "/bin/true",
                None,
            );
            let script = script_full.replace("sleep 30\n", "sleep 0\n");

            std::fs::write(&script_path, &script).expect("write script");
            std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
                .expect("chmod");

            let status = Command::new("bash")
                .arg(&script_path)
                .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
                .status()
                .expect("run wrapper");
            assert!(
                status.success(),
                "wrapper itself must exit 0 (bug isn't about the wrapper's own rc): \
                 case={label} inner={inner:?} status={status:?}"
            );

            // settle the .exit write
            std::thread::sleep(Duration::from_millis(200));

            let exit_body = std::fs::read_to_string(&exit_path)
                .unwrap_or_else(|e| panic!("read .exit for {label}: {e}"));
            let recorded_rc: i32 = exit_body
                .trim()
                .parse()
                .unwrap_or_else(|e| panic!("parse rc for {label}: {e} (body={exit_body:?})"));
            assert_eq!(
                recorded_rc, *expected_rc,
                "case={label} inner={inner:?}: .exit recorded {recorded_rc}, expected {expected_rc} \
                 (script(1) is masking the child rc — needs `-e/--return`)"
            );

            // The DONE line in the .output must also carry the real rc.
            let out_body = std::fs::read_to_string(&out_path).unwrap_or_default();
            let expected_done = format!("=== DONE (exit {expected_rc})");
            assert!(
                out_body.contains(&expected_done),
                "case={label} inner={inner:?}: expected {expected_done:?} in .output:\n{out_body}"
            );
        }
    }

    /// End-to-end verification that the rc propagated through the PTY
    /// flows into `cmd_emit_done`'s queue transition: a failed inner
    /// command must drive `queue abandon`, a clean exit must drive
    /// `queue done`. Stubs `session-task` and asserts the stub was
    /// invoked with the right subcommand.
    ///
    /// We can't drive the wrapper's `emit-done` shellout to invoke
    /// `cmd_emit_done` directly (the wrapper calls the claude-watch
    /// binary, which we don't have on PATH inside the test). Instead
    /// we read `EC` from the wrapper's `.exit` file and feed it into
    /// `cmd_emit_done` ourselves — which mirrors exactly what the
    /// real wrapper does (`{exe_q} workload emit-done --exit-code "$EC"
    /// ...`). The contract under test is: rc captured in `.exit`
    /// → matched queue transition.
    #[test]
    fn wrapper_script_runtime_drives_queue_abandon_on_failure() {
        if Command::new("sh")
            .args(["-c", "command -v script >/dev/null"])
            .status()
            .map(|s| !s.success())
            .unwrap_or(true)
        {
            eprintln!("script(1) not on PATH; skipping rc→queue transition test");
            return;
        }

        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(tmp.path());
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_t = std::env::var("WORKLOAD_QUEUE_TRANSITION").ok();

        // Stub session-task: record args, exit 0.
        let recording = tmp.path().join("session-task.recording");
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\nprintf '%s\\n' \"$@\" >> {rec}\nprintf -- '---\\n' >> {rec}\nexit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));

        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
            std::env::remove_var("WORKLOAD_QUEUE_TRANSITION");
        }

        let cases: &[(&str, &str, i32, &str, &str)] = &[
            // (label, inner, expected_rc, qid, expected_subcommand)
            ("rqfalse", "false", 1, "q-rqfalse-test", "abandon"),
            (
                "rqexit7",
                "bash -c \"exit 7\"",
                7,
                "q-rqexit7-test",
                "abandon",
            ),
            ("rqok", "true", 0, "q-rqok-test", "done"),
        ];

        for (label, inner, expected_rc, qid, _expected_sub) in cases {
            let out_path = tmp.path().join(format!("{label}.output"));
            let exit_path = tmp.path().join(format!("{label}.exit"));
            let rt_hb_path = tmp.path().join(format!("{label}.runtime.heartbeat"));
            let script_path = tmp.path().join(format!("{label}.sh"));

            let script_full = build_wrapper_script(
                label,
                inner,
                &out_path,
                &exit_path,
                &rt_hb_path,
                &out_path.with_extension("pgid"),
                "/bin/true",
                None,
            );
            let script = script_full.replace("sleep 30\n", "sleep 0\n");
            std::fs::write(&script_path, &script).expect("write script");
            std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
                .expect("chmod");

            let status = Command::new("bash")
                .arg(&script_path)
                .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
                .status()
                .expect("run wrapper");
            assert!(
                status.success(),
                "wrapper rc != 0 for case {label}: {status:?}"
            );

            std::thread::sleep(Duration::from_millis(150));

            // Read rc from .exit (this is the wrapper's source of truth)
            // and feed it into cmd_emit_done with the test qid — mirrors
            // the real emit-done invocation in the wrapper template.
            let exit_body = std::fs::read_to_string(&exit_path)
                .unwrap_or_else(|e| panic!("read .exit for {label}: {e}"));
            let captured_rc: i32 = exit_body
                .trim()
                .parse()
                .unwrap_or_else(|e| panic!("parse rc for {label}: {e}"));
            assert_eq!(
                captured_rc, *expected_rc,
                "wrapper .exit rc mismatch for {label}: got {captured_rc}, expected {expected_rc}"
            );

            let _ = cmd_emit_done(
                label,
                captured_rc,
                &out_path.to_string_lossy(),
                false,
                Some(qid),
            );
        }

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_t {
                Some(v) => std::env::set_var("WORKLOAD_QUEUE_TRANSITION", v),
                None => std::env::remove_var("WORKLOAD_QUEUE_TRANSITION"),
            }
        }

        let recorded = std::fs::read_to_string(&recording).expect("read recording");

        // Each case's queue transition is recorded in the stub. Split
        // on the `---\n` separator we wrote between invocations.
        for (_label, _inner, _expected_rc, qid, expected_sub) in cases {
            let needle_sub = format!("\n{expected_sub}\n{qid}\n");
            // Also accept the case where the subcommand is the first arg:
            // `queue\nabandon\n<qid>\n` — printf "%s\n" expands each arg
            // on its own line.
            let alt_needle = format!("queue\n{expected_sub}\n{qid}\n");
            assert!(
                recorded.contains(&needle_sub) || recorded.contains(&alt_needle),
                "expected `queue {expected_sub} {qid}` in stub recording:\n{recorded}"
            );
        }
    }

    /// End-to-end verification of the central bug fix: `\r`-separated
    /// progress frames must reach the .output file in real time, NOT
    /// be buffered until a `\n` arrives. The old `ts | tee` chain
    /// failed this; the new PTY-wrapped `script -q -f` path passes it.
    ///
    /// Producer: a bash loop that emits 5 `\rprog:N%` frames over ~1s
    /// with NO `\n` until the final `done\n`. We sample the .output
    /// file size midway through; with the bug, the file would still
    /// be empty (or contain only the wrapper header) because the user
    /// command's progress bytes are buffered behind ts/tee. With the
    /// fix, all 5 frames are already on disk when we sample.
    #[test]
    fn wrapper_script_runtime_streams_carriage_return_progress() {
        // Skip if `script` (util-linux) is unavailable — required for
        // the PTY wrap. Without it the wrapper falls back to non-PTY
        // mode and the test would race on platform default buffering.
        if Command::new("sh")
            .args(["-c", "command -v script >/dev/null"])
            .status()
            .map(|s| !s.success())
            .unwrap_or(true)
        {
            eprintln!("script(1) not on PATH; skipping \\r-progress runtime test");
            return;
        }

        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("cr.output");
        let exit_path = tmp.path().join("cr.exit");
        let rt_hb_path = tmp.path().join("cr.runtime.heartbeat");
        let script_path = tmp.path().join("cr.sh");

        // 5 frames, 200ms apart — total ~1s. Each frame is `\rprog:N%`
        // with NO `\n`. Final newline + done line graduates the row.
        let inner = "for i in 1 2 3 4 5; do printf '\\rprog: %d%%' $((i*20)); sleep 0.2; done; printf '\\ndone\\n'";

        let script_full = build_wrapper_script(
            "cr",
            inner,
            &out_path,
            &exit_path,
            &rt_hb_path,
            &out_path.with_extension("pgid"),
            "/bin/true",
            None,
        );
        let script = script_full.replace("sleep 30\n", "sleep 0\n");

        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        let mut child = Command::new("bash")
            .arg(&script_path)
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .spawn()
            .expect("spawn wrapper");

        // Sample at ~600ms in. By now the producer has emitted 3
        // of 5 frames (200ms, 400ms, 600ms). The .output file must
        // already contain at least the first 2 `\rprog:` frames if
        // the PTY+raw-tee chain is unbuffered. With the old bug
        // (ts | tee), it would contain ZERO progress bytes here —
        // they'd all flush at the final `\n` ~1s later.
        std::thread::sleep(Duration::from_millis(600));
        let mid_body = std::fs::read_to_string(&out_path).unwrap_or_default();

        let _ = child.wait();
        std::thread::sleep(Duration::from_millis(200));
        let final_body = std::fs::read_to_string(&out_path).unwrap_or_default();

        // Sanity: the run produced the expected final output.
        assert!(
            final_body.contains("done"),
            "expected final 'done' marker in .output:\n{final_body}"
        );

        // Count `\r` bytes in the mid-sample. The producer emits
        // exactly one `\r` per frame. With unbuffered streaming we
        // expect ≥2 `\r` by 600ms in.
        let mid_cr_count = mid_body.matches('\r').count();
        assert!(
            mid_cr_count >= 2,
            "mid-run .output contained {mid_cr_count} `\\r` bytes — expected ≥2 \
             (PTY+raw-tee streaming broken; old `ts | tee` chain would show 0). \
             full mid_body bytes (with `\\r` rendered):\n{mid_body:?}\n\
             final_body:\n{final_body:?}"
        );
    }

    /// End-to-end: a Python child process inside the wrapper must
    /// flush its stdout per-line (not in 4-8KB block-buffer chunks).
    /// Verifies the `stdbuf -oL -eL bash -c ...` wrap actually
    /// propagates through libc stdio to the workload's children.
    ///
    /// Strategy: emit 10 short lines from a Python child with `sleep 0.05`
    /// between each (total ~0.5s). With libc block-buffering the file
    /// would stay empty until Python exits and the buffer flushes; with
    /// line-buffering the file should reach its full size mid-flight.
    /// We sample the file size at half the runtime and assert it's
    /// already grown substantially.
    #[test]
    fn wrapper_script_runtime_line_buffers_python_child() {
        // Skip if python3 isn't on PATH — keeps the test friendly to
        // minimal CI images.
        if Command::new("sh")
            .args(["-c", "command -v python3 >/dev/null"])
            .status()
            .map(|s| !s.success())
            .unwrap_or(true)
        {
            eprintln!("python3 not on PATH; skipping line-buffer runtime test");
            return;
        }
        // Likewise stdbuf — without it the wrapper's opt-in branch
        // silently falls back to bare `bash -c` and the test would
        // race on the platform default (almost always block-buffered).
        if Command::new("sh")
            .args(["-c", "command -v stdbuf >/dev/null"])
            .status()
            .map(|s| !s.success())
            .unwrap_or(true)
        {
            eprintln!("stdbuf not on PATH; skipping line-buffer runtime test");
            return;
        }

        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("lb.output");
        let exit_path = tmp.path().join("lb.exit");
        let rt_hb_path = tmp.path().join("lb.runtime.heartbeat");
        let script_path = tmp.path().join("lb.sh");

        // 10 short lines, 100ms apart — total ~1s. Without stdbuf the
        // file stays empty until the python interpreter exits; with
        // stdbuf -oL we should see the file grow line-by-line.
        // Use a semicolon-joined one-liner so we don't have to fight
        // Python indentation through shell quoting.
        let inner = "python3 -c 'import time\n\
for i in range(10): print(\"py-line-\" + str(i)); time.sleep(0.1)\n'";

        let script_full = build_wrapper_script(
            "lb",
            inner,
            &out_path,
            &exit_path,
            &rt_hb_path,
            &out_path.with_extension("pgid"),
            "/bin/true",
            None,
        );
        let script = script_full.replace("sleep 30\n", "sleep 0\n");

        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        let mut child = Command::new("bash")
            .arg(&script_path)
            // Defeat the heartbeat sidecars — we don't want their writes
            // showing up in the .output sampling window.
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .spawn()
            .expect("spawn wrapper");

        // Sample the file size halfway through the python run (~500ms
        // in). If line-buffering is working, the file should already
        // have several lines worth of bytes by now.
        std::thread::sleep(Duration::from_millis(500));
        let mid_size = std::fs::metadata(&out_path).map(|m| m.len()).unwrap_or(0);

        let _ = child.wait();
        std::thread::sleep(Duration::from_millis(200));
        let final_size = std::fs::metadata(&out_path).map(|m| m.len()).unwrap_or(0);
        let body = std::fs::read_to_string(&out_path).unwrap_or_default();

        // Sanity: the run produced output.
        assert!(
            body.contains("py-line-9"),
            "expected python output in .output file:\n{body}"
        );
        assert!(final_size > 0, "final size should be > 0; body:\n{body}");

        // Core assertion: at the mid-point, the file should already
        // contain a substantial fraction of the final output. We allow
        // generous slack (≥25%) because timing on CI is noisy, but a
        // block-buffered run would have ~0 bytes (just the wrapper's
        // header lines, written before python starts).
        let mid_fraction = mid_size as f64 / final_size as f64;
        assert!(
            mid_fraction > 0.25,
            "mid-run file size was {mid_size}/{final_size} bytes \
             ({:.0}% of final) — expected >25% if line-buffering works; \
             a block-buffered python child would dump everything at once. \
             body:\n{body}",
            mid_fraction * 100.0,
        );
    }

    // ----- build_wrapper_script: QUEUE heartbeat sidecar tests -------------

    /// A workload bound to a queue item must pat that item for the life of
    /// the wrapped command. Without this the item's `last_heartbeat_at`
    /// only ever moved when an agent sat in `workload babysit`, so every
    /// fire-and-forget `workload run` aged into the exporter's
    /// never-spawned-orphan branch and the orphan alert fired on a healthy
    /// workload, repeatedly, for its whole life.
    #[test]
    fn wrapper_script_contains_queue_heartbeat_sidecar() {
        let script = build_wrapper_script(
            "qhb",
            "true",
            Path::new("/tmp/claude-workloads/qhb.output"),
            Path::new("/tmp/claude-workloads/qhb.exit"),
            Path::new("/run/claude/workloads/qhb.heartbeat"),
            Path::new("/tmp/claude-workloads/qhb.pgid"),
            "/usr/local/bin/claude-watch",
            Some("q-2026-01-01-abcd"),
        );
        assert!(
            script.contains("queue heartbeat \"$WORKLOAD_QHB_QID\""),
            "wrapper must pat the bound queue item:\n{script}"
        );
        assert!(
            script.contains("WORKLOAD_QHB_QID='q-2026-01-01-abcd'"),
            "wrapper must bake the bound qid into the sidecar env:\n{script}"
        );
        assert!(
            script.contains("WORKLOAD_QUEUE_HEARTBEAT:-1"),
            "queue heartbeat must be default-on (opt-out via =0):\n{script}"
        );
        assert!(
            script.contains(&format!(
                "WORKLOAD_QUEUE_HEARTBEAT_INTERVAL_SECS:-{QUEUE_HEARTBEAT_INTERVAL_SECS}"
            )),
            "sidecar interval must default to QUEUE_HEARTBEAT_INTERVAL_SECS:\n{script}"
        );
        assert!(
            script.contains("QUEUE_HEARTBEAT_PID=$!"),
            "wrapper must capture the queue sidecar pid:\n{script}"
        );
        assert!(
            script.contains("setsid bash -c 'while true"),
            "queue sidecar must run via setsid so it owns its own pgid:\n{script}"
        );
        // Reaped in the EXIT trap AND on the normal path before emit-done.
        assert!(
            script.contains(
                "if [ -n \"$QUEUE_HEARTBEAT_PID\" ]; then kill -TERM -\"$QUEUE_HEARTBEAT_PID\""
            ),
            "wrapper must reap QUEUE_HEARTBEAT_PID:\n{script}"
        );
        let post_exit_idx = script
            .find("=== DONE (exit $EC)")
            .expect("DONE line present");
        let post_exit = &script[post_exit_idx..];
        assert!(
            post_exit.contains("QUEUE_HEARTBEAT_PID") && post_exit.contains("kill"),
            "wrapper must stop the queue pat after the command exits, not only \
             on the EXIT trap:\n{post_exit}"
        );
        let emit_idx = post_exit
            .find("workload emit-done")
            .expect("emit-done present");
        let kill_idx = post_exit
            .find("kill -TERM -\"$QUEUE_HEARTBEAT_PID\"")
            .expect("queue kill present");
        assert!(
            kill_idx < emit_idx,
            "queue pat must stop BEFORE emit-done flips the item:\n{post_exit}"
        );
    }

    /// The pat must never stamp a pid. `session-task queue heartbeat`
    /// leaves `pid` alone unless asked, and pointing the item at this
    /// sidecar's ephemeral shell pid would re-create the very
    /// "owner is gone" reading the sidecar exists to prevent.
    #[test]
    fn wrapper_script_queue_heartbeat_never_stamps_pid() {
        let script = build_wrapper_script(
            "qhbpid",
            "true",
            Path::new("/tmp/qhbpid.output"),
            Path::new("/tmp/qhbpid.exit"),
            Path::new("/run/claude/workloads/qhbpid.heartbeat"),
            Path::new("/tmp/qhbpid.pgid"),
            "/bin/claude-watch",
            Some("q-2026-01-01-abcd"),
        );
        assert!(
            !script.contains("queue heartbeat \"$WORKLOAD_QHB_QID\" --pid"),
            "queue pat must not stamp a pid:\n{script}"
        );
    }

    /// No bound queue item -> no sidecar at all, but the teardown lines
    /// still reference an initialised variable (they are unconditional).
    #[test]
    fn wrapper_script_omits_queue_heartbeat_without_qid() {
        let script = build_wrapper_script(
            "noq",
            "true",
            Path::new("/tmp/noq.output"),
            Path::new("/tmp/noq.exit"),
            Path::new("/run/claude/workloads/noq.heartbeat"),
            Path::new("/tmp/noq.pgid"),
            "/bin/claude-watch",
            None,
        );
        assert!(
            !script.contains("queue heartbeat"),
            "unbound workload must not spawn a queue pat:\n{script}"
        );
        assert!(
            script.contains("QUEUE_HEARTBEAT_PID="),
            "teardown reads the var unconditionally, so it must be \
             initialised even with no qid:\n{script}"
        );
    }

    /// End-to-end proof on the exact shape that was false-alerting: a
    /// SILENT long-running command (no output at all, so the
    /// progress-driven runtime heartbeat never fires) bound to a queue
    /// item. Runs the generated wrapper for real against a stub
    /// `session-task` that logs every invocation, and asserts:
    ///   * the queue item gets patted repeatedly WHILE the command runs
    ///   * every pat is the bare `queue heartbeat <qid>` form (no --pid)
    ///   * the pats STOP once the wrapper exits (no leaked sidecar)
    #[test]
    fn wrapper_script_pats_queue_item_while_quiet_command_runs() {
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let calls_path = tmp.path().join("session-task.calls");
        let stub_path = tmp.path().join("session-task");
        std::fs::write(
            &stub_path,
            format!(
                "#!/bin/bash\necho \"$*\" >> {}\n",
                calls_path.to_string_lossy()
            ),
        )
        .expect("write stub");
        std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod stub");

        let out_path = tmp.path().join("qe2e.output");
        let exit_path = tmp.path().join("qe2e.exit");
        let rt_hb_path = tmp.path().join("runtime").join("qe2e.heartbeat");
        let script_path = tmp.path().join("qe2e.sh");

        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        std::env::set_var("SESSION_TASK_CLI", &stub_path);
        let script_full = build_wrapper_script(
            "qe2e",
            // Deliberately silent: no stdout, no stderr, nothing for the
            // output-growth heartbeat to notice. This is the single
            // long-running binary case.
            "sleep 3",
            &out_path,
            &exit_path,
            &rt_hb_path,
            &out_path.with_extension("pgid"),
            "/bin/true",
            Some("q-2026-01-01-abcd"),
        );
        match prev_cli {
            Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
            None => std::env::remove_var("SESSION_TASK_CLI"),
        }

        // Drop the trailing tmux keepalive so the test doesn't wait 30s.
        let script = script_full.replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod script");

        let status = Command::new("bash")
            // Other two heartbeats off: separate concerns, separate tests.
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .env("WORKLOAD_QUEUE_HEARTBEAT_INTERVAL_SECS", "1")
            .arg(&script_path)
            .status()
            .expect("run wrapper");
        assert!(
            status.success(),
            "wrapper exited non-zero: {status:?}\nscript:\n{script}"
        );

        let calls = std::fs::read_to_string(&calls_path).unwrap_or_default();
        let lines: Vec<&str> = calls.lines().filter(|l| !l.trim().is_empty()).collect();
        assert!(
            lines.len() >= 2,
            "expected repeated queue pats during a 3s silent command, got \
             {} ({calls:?})",
            lines.len()
        );
        for line in &lines {
            assert_eq!(
                *line, "queue heartbeat q-2026-01-01-abcd",
                "pat must be the bare heartbeat form with no pid stamp"
            );
        }

        // No leaked sidecar: the pat count must not grow after the
        // wrapper is gone. At a 1s interval, 2s of quiet is 2 missed
        // ticks -- a survivor would show up.
        let before = lines.len();
        std::thread::sleep(Duration::from_millis(2200));
        let after_calls = std::fs::read_to_string(&calls_path).unwrap_or_default();
        let after = after_calls.lines().filter(|l| !l.trim().is_empty()).count();
        assert_eq!(
            after, before,
            "queue heartbeat sidecar outlived the wrapper (pats kept \
             arriving): {after_calls:?}"
        );
    }

    /// Asserts the runtime heartbeat sidecar is wired into the wrapper as
    /// a PROGRESS-driven re-touch loop (not a dumb timer). The sidecar
    /// must:
    ///   * be gated by WORKLOAD_RUNTIME_HEARTBEAT (default-on, opt-out)
    ///   * poll on `WORKLOAD_RUNTIME_HEARTBEAT_INTERVAL_SECS` (default 30s)
    ///   * write to the per-label heartbeat path under
    ///     `/run/claude/workloads/`
    ///   * `mkdir -p` the parent dir (fresh tmpfs boot)
    ///   * `stat -c %s "$WORKLOAD_RT_HB_OUTPUT"` to read the workload's
    ///     output file size each tick and only re-touch the heartbeat
    ///     when the size has grown since the last poll
    ///   * receive the workload's `.output` file path via
    ///     `WORKLOAD_RT_HB_OUTPUT=<out_q>` (so the touch loop can stat
    ///     it without nested single-quoting)
    ///   * still touch the heartbeat ONCE on startup (warm-up coverage)
    ///   * be spawned via `setsid` for clean process-group kill on EXIT
    ///   * be reaped both in the EXIT trap and BEFORE `emit-done`
    ///   * have its heartbeat file removed on EXIT (no leftover freshness)
    #[test]
    fn wrapper_script_contains_runtime_heartbeat_sidecar() {
        let script = build_wrapper_script(
            "rt",
            "true",
            Path::new("/tmp/rt.output"),
            Path::new("/tmp/rt.exit"),
            Path::new("/run/claude/workloads/rt.heartbeat"),
            Path::new("/tmp/claude-workloads/demo.pgid"),
            "/usr/local/bin/claude-watch",
            None,
        );
        // Master env switch — default-on, opt-out via =0.
        assert!(
            script.contains("WORKLOAD_RUNTIME_HEARTBEAT:-1"),
            "wrapper must default WORKLOAD_RUNTIME_HEARTBEAT to 1:\n{script}"
        );
        // Default poll interval = 30s.
        assert!(
            script.contains("WORKLOAD_RUNTIME_HEARTBEAT_INTERVAL_SECS:-30"),
            "wrapper must default runtime heartbeat poll interval to 30s:\n{script}"
        );
        // Must reference the runtime heartbeat path (not just the
        // legacy 15-min one).
        assert!(
            script.contains("'/run/claude/workloads/rt.heartbeat'"),
            "wrapper must write to the per-label runtime heartbeat path:\n{script}"
        );
        // Must `mkdir -p` the parent dir so a fresh tmpfs boot works.
        assert!(
            script.contains("mkdir -p '/run/claude/workloads'"),
            "wrapper must mkdir -p the runtime heartbeat dir:\n{script}"
        );
        // Sidecar PID captured + reaped on EXIT.
        assert!(
            script.contains("RUNTIME_HEARTBEAT_PID=$!"),
            "wrapper must capture runtime sidecar pid:\n{script}"
        );
        assert!(
            script.contains("kill -TERM -\"$RUNTIME_HEARTBEAT_PID\""),
            "wrapper must kill the runtime sidecar's whole process group on EXIT trap:\n{script}"
        );
        // PROGRESS-DRIVEN design (the load-bearing change vs PR #208):
        //   1. The workload's combined-output file path is passed via
        //      WORKLOAD_RT_HB_OUTPUT so the touch loop can stat it.
        //   2. Each tick the loop stats the output size; only when it
        //      has grown does it re-touch the heartbeat file. A hung
        //      wrapped command produces no new bytes → no re-touch →
        //      the daemon's stuck-detection suppression lifts.
        //   3. There must be an initial touch BEFORE the loop, to cover
        //      the warm-up window before any output is produced.
        //   4. There must NOT be an unconditional per-tick re-touch —
        //      that's the bug we're fixing.
        let rt_sidecar_idx = script
            .find("WORKLOAD_RT_HB_FILE=")
            .expect("runtime sidecar spawn present");
        // Slice from sidecar start to the trailing `&` so we test only
        // the loop body, not the EXIT-trap touch logic later in the
        // script.
        let rt_sidecar_end = rt_sidecar_idx
            + script[rt_sidecar_idx..]
                .find("RUNTIME_HEARTBEAT_PID=$!")
                .expect("sidecar end marker present");
        let rt_sidecar_block = &script[rt_sidecar_idx..rt_sidecar_end];

        assert!(
            rt_sidecar_block.contains("WORKLOAD_RT_HB_OUTPUT="),
            "runtime sidecar must receive the workload output path via WORKLOAD_RT_HB_OUTPUT:\n{rt_sidecar_block}"
        );
        assert!(
            rt_sidecar_block.contains("setsid bash -c"),
            "runtime sidecar must run via setsid for clean process-group kill:\n{rt_sidecar_block}"
        );
        assert!(
            rt_sidecar_block.contains("stat -c %s \"$WORKLOAD_RT_HB_OUTPUT\""),
            "runtime sidecar must stat the workload's .output file size each tick (progress detection):\n{rt_sidecar_block}"
        );
        assert!(
            rt_sidecar_block.contains("prev_size") && rt_sidecar_block.contains("cur_size"),
            "runtime sidecar must compare previous + current output size to detect progress:\n{rt_sidecar_block}"
        );
        assert!(
            rt_sidecar_block.contains("if [ \"$cur_size\" != \"$prev_size\" ]"),
            "runtime sidecar must only re-touch heartbeat when output size changed:\n{rt_sidecar_block}"
        );
        // Initial touch BEFORE the sidecar spawn — covers warm-up
        // before the wrapped command produces any output. Search the
        // whole pre-sidecar region (don't tight-window, since the
        // template's comments can grow without breaking semantics).
        let pre_sidecar = &script[..rt_sidecar_idx];
        assert!(
            pre_sidecar.contains("date -Iseconds > '/run/claude/workloads/rt.heartbeat'.tmp"),
            "wrapper must do an initial heartbeat touch BEFORE the progress-poll sidecar starts"
        );
        // Runtime heartbeat FILE removed on EXIT so daemon sees no
        // leftover freshness from a crashed wrapper.
        assert!(
            script.contains("rm -f '/run/claude/workloads/rt.heartbeat'"),
            "wrapper EXIT trap must remove the runtime heartbeat file:\n{script}"
        );
        // The runtime heartbeat sidecar is killed BEFORE emit-done so
        // the daemon's next stuck-check sees no fresh proof-of-life.
        let post_exit_idx = script
            .find("=== DONE (exit $EC)")
            .expect("DONE line present");
        let post_exit = &script[post_exit_idx..];
        assert!(
            post_exit.contains("RUNTIME_HEARTBEAT_PID"),
            "wrapper must kill runtime sidecar after user command exits (not just EXIT trap):\n{post_exit}"
        );
    }

    /// Anti-regression: the runtime sidecar loop body must NOT contain
    /// an unconditional "touch the heartbeat on every tick" pattern.
    /// That was the PR #208 design flaw — wrapper alive + child hung =
    /// heartbeat stays fresh = real stuck state hidden.
    #[test]
    fn wrapper_script_runtime_sidecar_does_not_touch_unconditionally() {
        let script = build_wrapper_script(
            "rt2",
            "true",
            Path::new("/tmp/rt2.output"),
            Path::new("/tmp/rt2.exit"),
            Path::new("/run/claude/workloads/rt2.heartbeat"),
            Path::new("/tmp/claude-workloads/demo.pgid"),
            "/usr/local/bin/claude-watch",
            None,
        );
        let rt_idx = script
            .find("WORKLOAD_RT_HB_FILE=")
            .expect("runtime sidecar present");
        // The loop body starts after the `setsid bash -c '` opening and
        // ends at the closing `'`. Find the end of the loop body so we
        // don't false-positive on the initial touch above.
        let loop_start = rt_idx
            + script[rt_idx..]
                .find("while true; do")
                .expect("while true present");
        let loop_end = loop_start
            + script[loop_start..]
                .find("done\n")
                .expect("done marker present");
        let loop_body = &script[loop_start..loop_end];
        // The dumb-timer pattern was:
        //     sleep N
        //     date -Iseconds > $HB.tmp && mv -f $HB.tmp $HB
        // i.e. NO conditional / NO size-comparison between the sleep
        // and the touch. The fixed loop wraps the touch in
        // `if [ "$cur_size" != "$prev_size" ]; then ... fi`. Assert
        // the conditional is present.
        assert!(
            loop_body.contains("if [ \"$cur_size\" != \"$prev_size\" ]"),
            "runtime sidecar loop body must guard the heartbeat touch with a progress check; \
             unconditional per-tick touch is the regression we're guarding against:\n{loop_body}"
        );
    }

    /// End-to-end: run the wrapper with the runtime heartbeat ENABLED
    /// and a fast interval, verify the runtime heartbeat file is
    /// created (initial touch on startup), AND that the file is
    /// REMOVED on wrapper exit (cleanup contract — see the EXIT trap
    /// in `build_wrapper_script`). This catches shell-syntax bugs the
    /// contains-tests can't.
    #[test]
    fn wrapper_script_runtime_pets_and_cleans_runtime_heartbeat() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("rh2.output");
        let exit_path = tmp.path().join("rh2.exit");
        // Runtime heartbeat under a SUBDIR so the wrapper's
        // `mkdir -p` path is exercised end-to-end (the real prod
        // path is `/run/claude/workloads/`, but the wrapper must
        // create it if missing).
        let rt_hb_path = tmp.path().join("runtime").join("rh2.heartbeat");
        let script_path = tmp.path().join("rh2.sh");

        let script_full = build_wrapper_script(
            "rh2",
            "echo running; sleep 1",
            &out_path,
            &exit_path,
            &rt_hb_path,
            &out_path.with_extension("pgid"),
            "/bin/true",
            None,
        );
        // Patch out the trailing tmux-keepalive sleep so the test runs
        // in ~1s (the user command sleeps 1s by design — covers an
        // interval boundary).
        let script = script_full.replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        // Run with the slow heartbeat DISABLED (separate concern, has
        // its own test) and a 1-second runtime heartbeat interval; the
        // sidecar should pet at least once during the 1-second user
        // command.
        let status = Command::new("bash")
            .env("WORKLOAD_RUNTIME_HEARTBEAT_INTERVAL_SECS", "1")
            .arg(&script_path)
            .status()
            .expect("run wrapper");
        assert!(
            status.success(),
            "wrapper exited non-zero: {status:?}\nscript:\n{script}"
        );

        // Wrapper exit removes the runtime heartbeat file via the EXIT
        // trap. Cleanup IS the contract — a leftover file would falsely
        // suppress stuck-alerts after the workload finished.
        std::thread::sleep(Duration::from_millis(200));
        assert!(
            !rt_hb_path.exists(),
            "runtime heartbeat file must be removed on wrapper exit; \
             found leftover at {rt_hb_path:?}"
        );

        // The parent directory must exist (mkdir -p ran) so a daemon
        // scan from the same path won't ENOENT-fail.
        assert!(
            rt_hb_path.parent().expect("has parent").exists(),
            "wrapper must mkdir -p the runtime heartbeat dir"
        );

        // Exit file must also exist with the user-command rc.
        let ec = std::fs::read_to_string(&exit_path).expect("read exit");
        assert_eq!(ec.trim(), "0", "expected exit 0; got {ec:?}");
    }

    /// The wrapper must default pager env vars to non-interactive values
    /// (so `git log` etc. never block on `less` in the TTY pane) while
    /// letting caller-set values win. Runs the real wrapper.
    #[test]
    fn wrapper_script_sets_noninteractive_pager_env() {
        let run = |label: &str, cmd: &str, envs: &[(&str, &str)]| -> String {
            let tmp = tempfile::tempdir().expect("tempdir");
            let out_path = tmp.path().join(format!("{label}.output"));
            let exit_path = tmp.path().join(format!("{label}.exit"));
            let script_path = tmp.path().join(format!("{label}.sh"));
            let script = build_wrapper_script(
                label,
                cmd,
                &out_path,
                &exit_path,
                &tmp.path().join(format!("{label}.heartbeat")),
                &out_path.with_extension("pgid"),
                "/bin/true",
                None,
            )
            .replace("sleep 30\n", "sleep 0\n");
            std::fs::write(&script_path, &script).expect("write script");
            let mut c = Command::new("bash");
            c.arg(&script_path);
            for k in ["GIT_PAGER", "PAGER", "MANPAGER", "SYSTEMD_PAGER", "LESS"] {
                c.env_remove(k);
            }
            c.env("CW_HOST_EXEC_ENV", tmp.path().join("none"));
            for (k, v) in envs {
                c.env(k, v);
            }
            let st = c.status().expect("run wrapper");
            assert!(st.success(), "wrapper failed: {st:?}\n{script}");
            std::fs::read_to_string(&out_path).unwrap_or_default()
        };
        let probe =
            r#"echo "PG=[$GIT_PAGER] P=[$PAGER] MP=[$MANPAGER] SP=[$SYSTEMD_PAGER] L=[$LESS]""#;
        let out = run("pg1", probe, &[]);
        assert!(
            out.contains("PG=[cat] P=[cat] MP=[cat] SP=[] L=[-FRX]"),
            "defaults missing:\n{out}"
        );
        let out = run("pg2", probe, &[("GIT_PAGER", "less"), ("LESS", "-R")]);
        assert!(
            out.contains("PG=[less] P=[cat]") && out.contains("L=[-R]"),
            "explicit values must win:\n{out}"
        );
    }

    /// End-to-end: `git log` under the wrapper terminates (no pager hang).
    #[test]
    fn wrapper_script_git_log_does_not_hang_on_pager() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let repo = tmp.path().join("repo");
        std::fs::create_dir(&repo).unwrap();
        let g = |args: &[&str]| {
            let st = Command::new("git")
                .args(["-c", "user.name=t", "-c", "user.email=t@t"])
                .args(args)
                .current_dir(&repo)
                // Scrub git env leaked by an enclosing hook (pre-commit).
                .env_remove("GIT_DIR")
                .env_remove("GIT_INDEX_FILE")
                .env_remove("GIT_WORK_TREE")
                .status()
                .expect("git");
            assert!(st.success());
        };
        g(&["init", "-q"]);
        g(&["commit", "-q", "--allow-empty", "-m", "one"]);
        let out_path = tmp.path().join("gl.output");
        let exit_path = tmp.path().join("gl.exit");
        let script_path = tmp.path().join("gl.sh");
        let cmd = format!(
            "cd {} && git log --oneline",
            shell_quote(&repo.to_string_lossy())
        );
        let script = build_wrapper_script(
            "gl",
            &cmd,
            &out_path,
            &exit_path,
            &tmp.path().join("gl.heartbeat"),
            &out_path.with_extension("pgid"),
            "/bin/true",
            None,
        )
        .replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        let mut child = Command::new("bash")
            .arg(&script_path)
            .env_remove("GIT_PAGER")
            .env_remove("PAGER")
            .env_remove("GIT_DIR")
            .env_remove("GIT_INDEX_FILE")
            .env_remove("GIT_WORK_TREE")
            .env("CW_HOST_EXEC_ENV", tmp.path().join("none"))
            .spawn()
            .expect("spawn");
        let start = std::time::Instant::now();
        loop {
            if let Some(st) = child.try_wait().expect("wait") {
                assert!(st.success());
                break;
            }
            if start.elapsed() > Duration::from_secs(30) {
                let _ = child.kill();
                panic!("git log hung under wrapper (pager not disabled)");
            }
            std::thread::sleep(Duration::from_millis(100));
        }
        let out = std::fs::read_to_string(&out_path).unwrap_or_default();
        assert!(out.contains("one"), "git log output missing:\n{out}");
    }

    /// End-to-end: a workload that emits MANY progress lines triggers
    /// many heartbeat re-touches. The happy-path proof that the
    /// progress-driven sidecar fires when the wrapped command IS
    /// making progress.
    ///
    /// Strategy: run a wrapped command that emits one line per second
    /// for 5 seconds. After it exits, capture the heartbeat mtime
    /// AND compare it to the wrapper-start time. The heartbeat must
    /// have advanced by at least 3 seconds past wrapper-start (one
    /// touch per output line, debounced to one touch per poll
    /// interval). We snapshot via the wrapped command itself
    /// (writing `stat -c %Y` to a side file BEFORE the wrapper's EXIT
    /// trap can remove the heartbeat).
    #[test]
    fn wrapper_script_runtime_heartbeat_refreshes_when_output_grows() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("prog.output");
        let exit_path = tmp.path().join("prog.exit");
        let rt_hb_path = tmp.path().join("runtime").join("prog.heartbeat");
        let script_path = tmp.path().join("prog.sh");
        let start_mtime_path = tmp.path().join("start.mtime");
        let final_mtime_path = tmp.path().join("final.mtime");
        // The wrapped command snapshots the heartbeat mtime up-front
        // (a baseline from the wrapper's initial touch), then emits 5
        // lines on a 1s cadence (5x the poll interval), then captures
        // the heartbeat mtime again. The progress-driven sidecar must
        // have re-touched at least once -> final_mtime > start_mtime.
        let user_cmd = format!(
            "stat -c %Y {hb_s} > {start}; \
             echo line1; sleep 1; \
             echo line2; sleep 1; \
             echo line3; sleep 1; \
             echo line4; sleep 1; \
             echo line5; sleep 1; \
             stat -c %Y {hb_f} > {final}",
            hb_s = rt_hb_path.display(),
            hb_f = rt_hb_path.display(),
            start = start_mtime_path.display(),
            final = final_mtime_path.display(),
        );

        let script_full = build_wrapper_script(
            "prog",
            &user_cmd,
            &out_path,
            &exit_path,
            &rt_hb_path,
            &out_path.with_extension("pgid"),
            "/bin/true",
            None,
        );
        let script = script_full.replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        // Slow heartbeat OFF; runtime heartbeat poll = 1s. PTY OFF
        // for hermetic behavior on CI (no PTY echo / EOL conversion
        // noise from `script`).
        let status = Command::new("bash")
            .env("WORKLOAD_RUNTIME_HEARTBEAT_INTERVAL_SECS", "1")
            .env("WORKLOAD_PTY", "0")
            .arg(&script_path)
            .status()
            .expect("run wrapper");
        assert!(
            status.success(),
            "wrapper exited non-zero: {status:?}\nscript:\n{script}"
        );

        let start = std::fs::read_to_string(&start_mtime_path)
            .expect("read start.mtime")
            .trim()
            .parse::<i64>()
            .expect("start mtime int");
        let final_mt = std::fs::read_to_string(&final_mtime_path)
            .expect("read final.mtime")
            .trim()
            .parse::<i64>()
            .expect("final mtime int");
        let delta = final_mt - start;
        assert!(
            delta >= 2,
            "runtime heartbeat mtime must advance by >=2s across 5x 1s output lines: \
             start={start} final={final_mt} delta={delta}s\n\
             (delta < 2 means the sidecar is not re-touching on progress)"
        );
    }

    /// End-to-end: a workload that emits NOTHING after startup leaves
    /// the heartbeat mtime stuck. Load-bearing proof that the
    /// progress-driven sidecar does NOT give false-confidence when
    /// the wrapped command hangs (the PR #208 regression case).
    ///
    /// Strategy: the wrapped command captures the heartbeat mtime
    /// immediately on entry (baseline), then `sleep 5` silently (5x
    /// the 1s poll interval, no output writes at all), then captures
    /// again. The progress-driven sidecar sees zero growth across all
    /// polls -> the second mtime equals the first.
    ///
    /// This test is hermetic in a way the earlier `exec >/dev/null;
    /// sleep` variant was not: there's no inner bash output, no
    /// flushable libstdbuf buffer, no race between snap_a and the
    /// sidecar's first poll. The only growth in `.output` after
    /// snap_a is the wrapper's `=== DONE ===` footer, which lands
    /// AFTER snap_b has already captured the heartbeat mtime.
    #[test]
    fn wrapper_script_runtime_heartbeat_does_not_refresh_when_silent() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("hung.output");
        let exit_path = tmp.path().join("hung.exit");
        let rt_hb_path = tmp.path().join("runtime").join("hung.heartbeat");
        let script_path = tmp.path().join("hung.sh");
        let start_mtime_path = tmp.path().join("start.mtime");
        let final_mtime_path = tmp.path().join("final.mtime");
        // Capture heartbeat mtime on entry, sleep 5s silently,
        // capture again. `stat -c %Y > file` writes to a SIDE file,
        // not stdout, so the .output file genuinely doesn't grow
        // between the two snapshots.
        let user_cmd = format!(
            "stat -c %Y {hb_s} > {start}; \
             sleep 5; \
             stat -c %Y {hb_f} > {final}",
            hb_s = rt_hb_path.display(),
            hb_f = rt_hb_path.display(),
            start = start_mtime_path.display(),
            final = final_mtime_path.display(),
        );

        let script_full = build_wrapper_script(
            "hung",
            &user_cmd,
            &out_path,
            &exit_path,
            &rt_hb_path,
            &out_path.with_extension("pgid"),
            "/bin/true",
            None,
        );
        let script = script_full.replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");

        // Slow heartbeat OFF; runtime heartbeat poll = 1s. PTY OFF
        // for hermetic behavior.
        let status = Command::new("bash")
            .env("WORKLOAD_RUNTIME_HEARTBEAT_INTERVAL_SECS", "1")
            .env("WORKLOAD_PTY", "0")
            .arg(&script_path)
            .status()
            .expect("run wrapper");
        assert!(
            status.success(),
            "wrapper exited non-zero: {status:?}\nscript:\n{script}"
        );

        let start = std::fs::read_to_string(&start_mtime_path)
            .expect("read start.mtime")
            .trim()
            .parse::<i64>()
            .expect("start mtime int");
        let final_mt = std::fs::read_to_string(&final_mtime_path)
            .expect("read final.mtime")
            .trim()
            .parse::<i64>()
            .expect("final mtime int");
        let out_body = std::fs::read_to_string(&out_path).unwrap_or_default();
        assert_eq!(
            start,
            final_mt,
            "runtime heartbeat mtime must NOT advance during a 5s silent stretch: \
             start={start} final={final_mt} delta={delta}s\n\
             .output body:\n{out_body}\n\
             (if final > start: sidecar is still touching on a timer — the PR #208 regression)",
            delta = final_mt - start,
        );
    }

    /// REGRESSION GUARD for the retired slow heartbeat.
    ///
    /// A 15-minute timer sidecar used to write `<label>.heartbeat` next
    /// to the `.output` file, purely so an out-of-tree cron could notice
    /// a wrapper that had died with work still nominally running. The
    /// queue heartbeat detects that same failure against the bound queue
    /// item, six times faster, so the file sidecar was deleted
    /// 2026-09-30 along with its cron consumer. If it comes back, this
    /// fails: a resurrected writer with no reader is pure dead weight,
    /// and its mere existence reads as evidence the mechanism is live.
    #[test]
    fn wrapper_script_has_no_timer_driven_file_heartbeat() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("nohb.output");
        let exit_path = tmp.path().join("nohb.exit");
        let rt_hb_path = tmp.path().join("nohb.runtime.heartbeat");
        let script_path = tmp.path().join("nohb.sh");
        let legacy_hb_path = tmp.path().join("nohb.heartbeat");

        let script_full = build_wrapper_script(
            "nohb",
            "echo running",
            &out_path,
            &exit_path,
            &rt_hb_path,
            &out_path.with_extension("pgid"),
            "/bin/true",
            Some("q-2026-09-30-nohb"),
        );
        // Static: neither the env knobs nor the sidecar variable survive.
        for gone in [
            "WORKLOAD_HEARTBEAT:-1",
            "WORKLOAD_HEARTBEAT_INTERVAL_SECS",
            "WORKLOAD_HB_FILE",
        ] {
            assert!(
                !script_full.contains(gone),
                "retired slow-heartbeat token {gone:?} is back in the wrapper:\n{script_full}"
            );
        }
        // `$HEARTBEAT_PID` must be gone, but the two surviving sidecars
        // ($RUNTIME_HEARTBEAT_PID / $QUEUE_HEARTBEAT_PID) end in the same
        // characters, so match the whole variable reference.
        assert!(
            !script_full.contains("\"$HEARTBEAT_PID\""),
            "retired slow-heartbeat sidecar PID is back in the wrapper:\n{script_full}"
        );

        // Dynamic: RUNNING the wrapper must not create the file either.
        let script = script_full.replace("sleep 30\n", "sleep 0\n");
        std::fs::write(&script_path, &script).expect("write script");
        std::fs::set_permissions(&script_path, std::fs::Permissions::from_mode(0o700))
            .expect("chmod");
        let status = Command::new("bash")
            .env("WORKLOAD_QUEUE_HEARTBEAT", "0")
            .arg(&script_path)
            .status()
            .expect("run wrapper");
        assert!(
            status.success(),
            "wrapper exited non-zero: {status:?}\nscript:\n{script}"
        );
        assert!(
            !legacy_hb_path.exists(),
            "wrapper recreated the retired slow-heartbeat file at {legacy_hb_path:?}"
        );
        let ec = std::fs::read_to_string(&exit_path).expect("read exit");
        assert_eq!(ec.trim(), "0", "expected exit 0; got {ec:?}");
    }

    // ----- script-capture tests -----

    #[test]
    fn capture_bash_script_happy_path() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("hello.sh");
        std::fs::write(&script, "#!/bin/bash\necho hi\necho there\n").expect("write");

        let args = vec!["bash".to_string(), script.to_string_lossy().to_string()];
        let cap = try_capture_script(&args).expect("capture");
        assert_eq!(cap.interpreter, "bash");
        assert_eq!(cap.path, script.to_string_lossy());
        assert!(!cap.truncated);
        assert!(!cap.binary);
        assert_eq!(
            cap.content.as_deref(),
            Some("#!/bin/bash\necho hi\necho there\n")
        );
        assert_eq!(cap.size_bytes, 31);
        // sha256 of the file content
        let expected = {
            let mut h = Sha256::new();
            h.update(b"#!/bin/bash\necho hi\necho there\n");
            format!("{:x}", h.finalize())
        };
        assert_eq!(cap.sha256, expected);
    }

    #[test]
    fn capture_python_versioned_interpreter() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("script.py");
        std::fs::write(&script, "print('hi')\n").expect("write");

        let args = vec![
            "python3.11".to_string(),
            script.to_string_lossy().to_string(),
        ];
        let cap = try_capture_script(&args).expect("capture");
        assert_eq!(cap.interpreter, "python3");
        assert_eq!(cap.content.as_deref(), Some("print('hi')\n"));
    }

    #[test]
    fn capture_absolute_interpreter_path_basename_match() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("foo.sh");
        std::fs::write(&script, "exit 0\n").expect("write");

        let args = vec![
            "/usr/bin/bash".to_string(),
            script.to_string_lossy().to_string(),
        ];
        let cap = try_capture_script(&args).expect("capture");
        assert_eq!(cap.interpreter, "bash");
    }

    #[test]
    fn capture_refuses_symlink() {
        let dir = tempfile::tempdir().expect("tempdir");
        let target = dir.path().join("real.sh");
        std::fs::write(&target, "echo hi\n").expect("write target");
        let symlink = dir.path().join("link.sh");
        std::os::unix::fs::symlink(&target, &symlink).expect("symlink");

        let args = vec!["bash".to_string(), symlink.to_string_lossy().to_string()];
        let cap = try_capture_script(&args);
        assert!(
            cap.is_none(),
            "symlink must be refused (don't follow into /etc/shadow etc.)"
        );
    }

    #[test]
    fn capture_refuses_nonexistent_path() {
        let dir = tempfile::tempdir().expect("tempdir");
        let missing = dir.path().join("does-not-exist.sh");
        let args = vec!["bash".to_string(), missing.to_string_lossy().to_string()];
        assert!(try_capture_script(&args).is_none());
    }

    #[test]
    fn capture_refuses_dash_c_inline_script() {
        // `bash -c 'echo hi'` is NOT a script invocation — refuse.
        let args = vec!["bash".to_string(), "-c".to_string(), "echo hi".to_string()];
        assert!(try_capture_script(&args).is_none());
    }

    #[test]
    fn capture_refuses_unknown_interpreter() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("thing");
        std::fs::write(&script, "hello\n").expect("write");
        let args = vec!["ls".to_string(), script.to_string_lossy().to_string()];
        assert!(try_capture_script(&args).is_none());
    }

    #[test]
    fn capture_refuses_too_many_args() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("foo.sh");
        std::fs::write(&script, "echo $1\n").expect("write");
        // `bash foo.sh arg1` — three positional args, not a single-file
        // invocation we're confident about. Could enable later but for
        // now the explicit test guards the "exactly 2 args" rule.
        let args = vec![
            "bash".to_string(),
            script.to_string_lossy().to_string(),
            "arg1".to_string(),
        ];
        assert!(try_capture_script(&args).is_none());
    }

    #[test]
    fn capture_truncates_oversized_file() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("big.sh");
        // Build a file just over the cap.
        let body = "a".repeat(SCRIPT_CAPTURE_MAX_BYTES as usize + 100);
        std::fs::write(&script, &body).expect("write");

        let args = vec!["bash".to_string(), script.to_string_lossy().to_string()];
        let cap = try_capture_script(&args).expect("capture");
        assert!(cap.truncated);
        assert_eq!(cap.size_bytes, body.len() as u64);
        let content = cap.content.as_deref().expect("content");
        assert_eq!(content.len(), SCRIPT_CAPTURE_MAX_BYTES as usize);
        // sha256 is over the FULL body, not the truncated slice.
        let expected = {
            let mut h = Sha256::new();
            h.update(body.as_bytes());
            format!("{:x}", h.finalize())
        };
        assert_eq!(cap.sha256, expected);
    }

    #[test]
    fn capture_detects_binary_content() {
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("blob");
        // NUL byte inside the first 512 bytes → binary.
        let mut body: Vec<u8> = b"#!/bin/bash\n".to_vec();
        body.push(0);
        body.extend_from_slice(b"echo hi\n");
        std::fs::write(&script, &body).expect("write");

        let args = vec!["bash".to_string(), script.to_string_lossy().to_string()];
        let cap = try_capture_script(&args).expect("capture");
        assert!(cap.binary, "NUL byte in head should flag binary");
        assert!(
            cap.content.is_none(),
            "binary content must omit body, keep metadata"
        );
        assert_eq!(cap.size_bytes, body.len() as u64);
        assert!(!cap.sha256.is_empty());
    }

    #[test]
    fn capture_does_not_crash_on_missing_dir() {
        // Resolving a relative-with-cwd path that isn't on PATH must
        // simply return None, not panic.
        let args = vec![
            "bash".to_string(),
            "definitely-not-on-path-xyz.sh".to_string(),
        ];
        assert!(try_capture_script(&args).is_none());
    }

    #[test]
    fn capture_resolves_path_lookup() {
        // Place a script in a tmpdir, prepend to PATH, invoke with bare
        // basename. We want resolve_script_path to find it via PATH.
        let _guard = WORKLOAD_TEST_ENV_LOCK
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let dir = tempfile::tempdir().expect("tempdir");
        let script = dir.path().join("only-on-path.sh");
        std::fs::write(&script, "echo hi\n").expect("write");

        // Save and override PATH so the test is hermetic.
        let prev_path = std::env::var_os("PATH");
        let new_path = match &prev_path {
            Some(p) => {
                let mut v = std::ffi::OsString::new();
                v.push(dir.path());
                v.push(":");
                v.push(p);
                v
            }
            None => dir.path().as_os_str().to_os_string(),
        };
        // SAFETY: WORKLOAD_TEST_ENV_LOCK held across the read/write.
        unsafe {
            std::env::set_var("PATH", &new_path);
        }

        let args = vec!["bash".to_string(), "only-on-path.sh".to_string()];
        let cap = try_capture_script(&args);

        // Restore PATH before any assert (so a failing assert doesn't
        // leave the test process with a polluted PATH).
        unsafe {
            match prev_path {
                Some(p) => std::env::set_var("PATH", p),
                None => std::env::remove_var("PATH"),
            }
        }

        let cap = cap.expect("PATH lookup should resolve");
        assert_eq!(cap.interpreter, "bash");
        assert_eq!(cap.content.as_deref(), Some("echo hi\n"));
    }

    #[test]
    fn capture_serde_roundtrip() {
        let cap = ScriptCapture {
            path: "/tmp/foo.sh".to_string(),
            interpreter: "bash".to_string(),
            size_bytes: 42,
            truncated: false,
            binary: false,
            content: Some("echo hi\n".to_string()),
            sha256: "abc123".to_string(),
        };
        let j = serde_json::to_string(&cap).expect("serialize");
        let back: ScriptCapture = serde_json::from_str(&j).expect("deserialize");
        assert_eq!(cap, back);
    }

    // ----- legacy compat symlink helper -------------------------------------

    /// Fresh-tempdir case: the legacy path doesn't exist yet, so we
    /// create the symlink pointing at the real WORKLOAD_DIR.
    #[test]
    fn create_compat_symlink_links_when_missing() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let target = tmp.path().join("workload-state");
        std::fs::create_dir(&target).expect("mkdir target");
        let legacy = tmp.path().join("legacy");
        // Pre-condition: legacy doesn't exist.
        assert!(
            !legacy.exists(),
            "legacy path must not exist before the test"
        );
        create_compat_symlink(&legacy, &target);
        // Post-condition: legacy IS a symlink to target.
        let meta = std::fs::symlink_metadata(&legacy).expect("symlink metadata after create");
        assert!(meta.file_type().is_symlink(), "legacy must be a symlink");
        let resolved = std::fs::read_link(&legacy).expect("read_link");
        assert_eq!(resolved, target, "symlink target mismatch");
    }

    /// Idempotency case: helper runs twice in a row, no error, no panic.
    /// The pre-existing symlink stays as-is.
    #[test]
    fn create_compat_symlink_is_idempotent() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let target = tmp.path().join("workload-state");
        std::fs::create_dir(&target).expect("mkdir target");
        let legacy = tmp.path().join("legacy");
        create_compat_symlink(&legacy, &target);
        // Second invocation should be a no-op.
        create_compat_symlink(&legacy, &target);
        let meta =
            std::fs::symlink_metadata(&legacy).expect("symlink metadata after second create");
        assert!(
            meta.file_type().is_symlink(),
            "legacy must still be a symlink"
        );
    }

    /// Real-directory case: legacy already exists as a directory (a
    /// still-running legacy workload pre-migration). Helper must NOT
    /// touch it — the operator owns cleanup.
    #[test]
    fn create_compat_symlink_skips_existing_dir() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let target = tmp.path().join("workload-state");
        std::fs::create_dir(&target).expect("mkdir target");
        let legacy = tmp.path().join("legacy");
        std::fs::create_dir(&legacy).expect("mkdir legacy as real dir");
        // Drop a file inside so we can verify nothing got clobbered.
        let canary = legacy.join("canary");
        std::fs::write(&canary, b"untouched").expect("write canary");
        create_compat_symlink(&legacy, &target);
        // Post-condition: legacy is still a dir (NOT a symlink), canary
        // still exists.
        let meta = std::fs::symlink_metadata(&legacy).expect("symlink metadata after create");
        assert!(
            !meta.file_type().is_symlink(),
            "real legacy dir must NOT be replaced with a symlink"
        );
        assert!(meta.is_dir(), "legacy must still be a directory");
        assert!(canary.exists(), "canary inside legacy must survive");
    }

    // ----- kill: pgid bookkeeping -------------------------------------------

    #[test]
    fn pgid_file_lives_beside_the_other_workload_artifacts() {
        let p = pgid_file("furiosity-render");
        assert_eq!(p, PathBuf::from(WORKLOAD_DIR).join("furiosity-render.pgid"));
    }

    #[test]
    fn parse_pgid_accepts_a_plain_id_with_trailing_newline() {
        assert_eq!(parse_pgid("12345\n"), Some(12345));
        assert_eq!(parse_pgid("  12345  "), Some(12345));
    }

    #[test]
    fn parse_pgid_rejects_empty_garbage_and_degenerate_ids() {
        // Empty / partial write / non-numeric: no pgid, fall back to the
        // descendant walk rather than signalling something arbitrary.
        assert_eq!(parse_pgid(""), None);
        assert_eq!(parse_pgid("\n"), None);
        assert_eq!(parse_pgid("not-a-pid"), None);
        assert_eq!(parse_pgid("12 34"), None);
        // 0 = "every process in MY group", -1 = "every process we may
        // signal", 1 = init. Each of these would be catastrophic.
        assert_eq!(parse_pgid("0"), None);
        assert_eq!(parse_pgid("1"), None);
        assert_eq!(parse_pgid("-1"), None);
    }

    #[test]
    fn parse_proc_stat_reads_ppid_pgid_and_sid() {
        let row =
            parse_proc_stat("4242 (bash) S 4000 4242 4242 34816 4242 4194304 ...").expect("parse");
        assert_eq!(
            row,
            ProcRow {
                pid: 4242,
                ppid: 4000,
                pgid: 4242,
                sid: 4242
            }
        );
    }

    #[test]
    fn parse_proc_stat_survives_a_comm_containing_spaces_and_parens() {
        // `comm` is process-controlled. Splitting on the FIRST `)` (or
        // on whitespace) mis-indexes every field after it, which would
        // hand the killer someone else's pgid.
        let row = parse_proc_stat("77 (my (weird) proc) S 5 66 9 0 -1 0").expect("parse");
        assert_eq!(
            row,
            ProcRow {
                pid: 77,
                ppid: 5,
                pgid: 66,
                sid: 9
            }
        );
    }

    #[test]
    fn parse_proc_state_reads_the_state_char() {
        assert_eq!(
            parse_proc_state("4242 (bash) S 4000 4242 4242 0"),
            Some('S')
        );
        // A killed child of the caller sits in Z until it is waited on —
        // it must not read as a survivor.
        assert_eq!(
            parse_proc_state("4242 (my (weird) proc) Z 1 1 1 0"),
            Some('Z')
        );
        assert_eq!(parse_proc_state("garbage"), None);
    }

    #[test]
    fn parse_proc_stat_rejects_truncated_lines() {
        assert!(parse_proc_stat("").is_none());
        assert!(parse_proc_stat("4242 (bash)").is_none());
        assert!(parse_proc_stat("4242 (bash) S 4000").is_none());
        assert!(parse_proc_stat("not-a-pid (bash) S 1 1 1").is_none());
    }

    /// Snapshot fixture:
    ///
    /// ```text
    /// 100 pane shell   (pgid 100)
    ///  └─ 200 setsid   (pgid 100)
    ///      └─ 300 payload leader (pgid 300, sid 300)   <- recorded
    ///          └─ 400 driver (pgid 300)
    ///              └─ 500 ffmpeg (pgid 300)
    /// 600 double-forked ffmpeg, ppid 1 but STILL pgid 300
    /// 900 innocent bystander (pgid 900)
    /// ```
    fn fixture_procs() -> Vec<ProcRow> {
        vec![
            ProcRow {
                pid: 1,
                ppid: 0,
                pgid: 1,
                sid: 1,
            },
            ProcRow {
                pid: 100,
                ppid: 50,
                pgid: 100,
                sid: 50,
            },
            ProcRow {
                pid: 200,
                ppid: 100,
                pgid: 100,
                sid: 50,
            },
            ProcRow {
                pid: 300,
                ppid: 200,
                pgid: 300,
                sid: 300,
            },
            ProcRow {
                pid: 400,
                ppid: 300,
                pgid: 300,
                sid: 300,
            },
            ProcRow {
                pid: 500,
                ppid: 400,
                pgid: 300,
                sid: 300,
            },
            ProcRow {
                pid: 600,
                ppid: 1,
                pgid: 300,
                sid: 300,
            },
            ProcRow {
                pid: 900,
                ppid: 1,
                pgid: 900,
                sid: 900,
            },
        ]
    }

    #[test]
    fn descendants_of_walks_the_whole_chain_not_just_direct_children() {
        let procs = fixture_procs();
        let mut d = descendants_of(&procs, &[100]);
        d.sort_unstable();
        // 600 double-forked out of the ppid chain, so it is NOT here —
        // that is what `members_of_pgids` is for.
        assert_eq!(d, vec![200, 300, 400, 500]);
        // Roots are not included in their own descendant list.
        assert!(!d.contains(&100));
    }

    #[test]
    fn descendants_of_is_cycle_safe_and_handles_missing_roots() {
        // A ppid loop cannot happen on a sane kernel, but a snapshot is
        // racy and this must terminate regardless.
        let procs = vec![
            ProcRow {
                pid: 10,
                ppid: 11,
                pgid: 10,
                sid: 10,
            },
            ProcRow {
                pid: 11,
                ppid: 10,
                pgid: 10,
                sid: 10,
            },
        ];
        let d = descendants_of(&procs, &[10]);
        assert_eq!(d, vec![11]);
        assert!(descendants_of(&procs, &[9999]).is_empty());
        assert!(descendants_of(&[], &[10]).is_empty());
    }

    #[test]
    fn members_of_pgids_catches_the_double_forked_orphan() {
        let procs = fixture_procs();
        let mut m = members_of_pgids(&procs, &[300]);
        m.sort_unstable();
        // 600 reparented to init but kept the group — invisible to a
        // ppid walk, visible here. This is the process that outlived
        // the old `workload kill`.
        assert_eq!(m, vec![300, 400, 500, 600]);
        assert!(members_of_pgids(&procs, &[]).is_empty());
    }

    #[test]
    fn pgids_of_collects_groups_and_honours_the_protected_denylist() {
        let procs = fixture_procs();
        let protected: BTreeSet<i32> = [100].into_iter().collect();
        // 200 is in the pane shell's group (protected — it may be shared
        // with the tmux session); 400 is in the payload group.
        let pgids = pgids_of(&procs, &[200, 400], &protected);
        assert_eq!(pgids, vec![300]);
        // Nothing protected ever comes back, even when asked directly.
        assert!(pgids_of(&procs, &[100], &protected).is_empty());
        // pgid 1 is never a target.
        assert!(pgids_of(&procs, &[1], &BTreeSet::new()).is_empty());
    }

    #[test]
    fn recorded_pgid_is_plausible_only_for_a_live_session_leader() {
        let procs = fixture_procs();
        // The payload leader: pid == pgid == sid (created under setsid).
        assert!(recorded_pgid_is_plausible(&procs, 300));
        // A recycled pid that happens to exist but leads nothing.
        assert!(!recorded_pgid_is_plausible(&procs, 400));
        // Not in the snapshot at all (wrapper died, pid gone).
        assert!(!recorded_pgid_is_plausible(&procs, 12345));
        // Degenerate ids.
        assert!(!recorded_pgid_is_plausible(&procs, 1));
        assert!(!recorded_pgid_is_plausible(&procs, 0));
        assert!(!recorded_pgid_is_plausible(&procs, -300));
    }

    #[test]
    fn resolve_kill_grace_prefers_flag_then_env_then_default() {
        assert_eq!(
            resolve_kill_grace_from(None, None),
            Duration::from_secs_f64(KILL_GRACE_SECS_DEFAULT)
        );
        assert_eq!(
            resolve_kill_grace_from(None, Some("2.5")),
            Duration::from_secs_f64(2.5)
        );
        // The flag wins over the env.
        assert_eq!(
            resolve_kill_grace_from(Some(1.0), Some("30")),
            Duration::from_secs_f64(1.0)
        );
        // 0 is legitimate: "escalate to SIGKILL immediately".
        assert_eq!(resolve_kill_grace_from(Some(0.0), None), Duration::ZERO);
    }

    #[test]
    fn resolve_kill_grace_clamps_and_falls_back_on_garbage() {
        // A typo must not wedge the caller for a day.
        assert_eq!(
            resolve_kill_grace_from(Some(100_000.0), None),
            Duration::from_secs_f64(KILL_GRACE_SECS_MAX)
        );
        for bad in ["", "abc", "-1", "NaN"] {
            assert_eq!(
                resolve_kill_grace_from(None, Some(bad)),
                Duration::from_secs_f64(KILL_GRACE_SECS_DEFAULT),
                "env value {bad:?} should fall back to the default"
            );
        }
        assert_eq!(
            resolve_kill_grace_from(Some(-5.0), None),
            Duration::from_secs_f64(KILL_GRACE_SECS_DEFAULT)
        );
    }

    #[test]
    fn wrapper_script_records_and_cleans_the_pgid_sidecar() {
        let script = build_wrapper_script(
            "pg",
            "echo hi",
            Path::new("/tmp/claude-workloads/pg.output"),
            Path::new("/tmp/claude-workloads/pg.exit"),
            Path::new("/tmp/claude-wl-rt/pg.heartbeat"),
            Path::new("/tmp/claude-workloads/pg.pgid"),
            "/usr/bin/claude-watch",
            None,
        );
        assert!(
            script.contains("export WORKLOAD_PGID_FILE='/tmp/claude-workloads/pg.pgid'"),
            "wrapper must export the pgid sidecar path:\n{script}"
        );
        assert!(
            script.contains(r#"echo $$ > "$WORKLOAD_PGID_FILE.tmp""#)
                && script.contains(r#"mv -f "$WORKLOAD_PGID_FILE.tmp" "$WORKLOAD_PGID_FILE""#),
            "pgid must be written atomically (tmp + mv) so a racing \
             `workload kill` never reads a half-written file:\n{script}"
        );
        assert!(
            script.contains(
                "rm -f '/tmp/claude-workloads/pg.pgid' '/tmp/claude-workloads/pg.pgid'.tmp"
            ),
            "the EXIT trap must remove the sidecar — a stale one names a \
             pid the kernel may have recycled:\n{script}"
        );
    }

    // ----- kill: behavioural ------------------------------------------------

    /// Read this process's own `/proc/self/stat`-derived row, for the
    /// protected denylist in the behavioural tests below. Without it a
    /// test would happily SIGKILL its own runner.
    fn self_protected() -> BTreeSet<i32> {
        // The production denylist with no pane shell in play — using the
        // real builder rather than a copy of it keeps the tests honest
        // about what a teardown actually refuses to signal.
        kill_protected_set(&snapshot_procs(), None)
    }

    /// Poll until `f` is true or `budget` elapses. Returns whether it
    /// became true — never `sleep`s a fixed budget, so the tests stay
    /// fast on a healthy box and still tolerate a loaded CI runner.
    fn wait_until(budget: Duration, mut f: impl FnMut() -> bool) -> bool {
        let deadline = std::time::Instant::now() + budget;
        loop {
            if f() {
                return true;
            }
            if std::time::Instant::now() >= deadline {
                return false;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    fn read_pid_file(p: &Path) -> Option<i32> {
        parse_pgid(&std::fs::read_to_string(p).ok()?)
    }

    /// THE regression test for the 2026-08-22 incident.
    ///
    /// Launches a real wrapper whose payload is a shell that spawns a
    /// `sleep` grandchild AND a double-forked (ppid 1) great-grandchild,
    /// then tears the workload down the way `workload kill` does and
    /// asserts NOTHING is left running.
    ///
    /// Under the old `kill_pane_tree` the payload lived in a session of
    /// its own (`setsid --wait`, then `script(1)`'s own session), the
    /// descendant walk ran AFTER the first kill had already reparented
    /// everything, and both sleepers survived — the shape of the real
    /// failure, where a killed render workload's driver kept spawning
    /// work until eleven processes were reaped by hand.
    #[test]
    fn kill_tree_reaps_grandchildren_and_double_forked_orphans() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let out_path = tmp.path().join("kt.output");
        let exit_path = tmp.path().join("kt.exit");
        let rt_hb_path = tmp.path().join("kt.runtime.heartbeat");
        let pgid_path = tmp.path().join("kt.pgid");
        let script_path = tmp.path().join("kt.sh");

        let drv_pid_f = tmp.path().join("drv.pid");
        let child_pid_f = tmp.path().join("child.pid");
        let orphan_pid_f = tmp.path().join("orphan.pid");

        // The payload: a driver shell (grandchild of the wrapper), a
        // plain background sleep under it, and a sleep double-forked out
        // of the ppid chain (subshell exits immediately, so it is
        // reparented to pid 1 while KEEPING the process group).
        let command = format!(
            "echo $$ > {drv}; sleep 600 & echo $! > {child}; \
             ( sleep 600 & echo $! > {orphan} ) ; sleep 600",
            drv = drv_pid_f.display(),
            child = child_pid_f.display(),
            orphan = orphan_pid_f.display(),
        );

        let script = build_wrapper_script(
            "kt",
            &command,
            &out_path,
            &exit_path,
            &rt_hb_path,
            &pgid_path,
            "/bin/true",
            None,
        );
        std::fs::write(&script_path, &script).expect("write script");

        let mut wrapper = Command::new("bash")
            .arg(&script_path)
            // Heartbeat sidecars are orthogonal here and would only add
            // noise to the survivor report.
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .spawn()
            .expect("spawn wrapper");
        let wrapper_pid = wrapper.id() as i32;

        // Wait for the whole tree to exist before killing anything —
        // otherwise the test could pass by killing a process that had
        // not spawned its children yet.
        let ready = wait_until(Duration::from_secs(20), || {
            read_pid_file(&pgid_path).is_some()
                && read_pid_file(&drv_pid_f).is_some()
                && read_pid_file(&child_pid_f).is_some()
                && read_pid_file(&orphan_pid_f).is_some()
        });
        let recorded = read_pid_file(&pgid_path);
        let drv = read_pid_file(&drv_pid_f);
        let child = read_pid_file(&child_pid_f);
        let orphan = read_pid_file(&orphan_pid_f);

        if !ready {
            // Never leave the tree running if the setup failed.
            let _ = kill_tree(
                &[wrapper_pid],
                recorded,
                &self_protected(),
                Duration::from_millis(200),
            );
            let _ = wrapper.wait();
            panic!(
                "workload tree never fully started: pgid={recorded:?} drv={drv:?} \
                 child={child:?} orphan={orphan:?}\noutput:\n{}",
                std::fs::read_to_string(&out_path).unwrap_or_default()
            );
        }

        let recorded = recorded.expect("pgid recorded");
        let child = child.expect("child pid");
        let orphan = orphan.expect("orphan pid");
        let drv = drv.expect("driver pid");

        // The recorded id must be the payload's SESSION LEADER, which is
        // what makes the `killpg` safe (and what the staleness check in
        // `kill_workload_tree` relies on).
        let procs = snapshot_procs();
        assert!(
            recorded_pgid_is_plausible(&procs, recorded),
            "recorded pgid {recorded} is not a live session leader"
        );
        // Sanity: the double-forked sleeper really did leave the ppid
        // chain but stayed in the group, so the test is exercising the
        // pgid sweep and not just the descendant walk.
        let orphan_row = procs.iter().find(|r| r.pid == orphan).copied();
        assert!(
            orphan_row.is_some(),
            "double-forked sleeper {orphan} vanished before the kill"
        );

        let report = kill_tree(
            &[wrapper_pid, recorded],
            Some(recorded),
            &self_protected(),
            Duration::from_millis(500),
        );
        let _ = wrapper.wait();

        for (name, pid) in [
            ("wrapper", wrapper_pid),
            ("payload leader", recorded),
            ("driver", drv),
            ("grandchild sleep", child),
            ("double-forked sleep", orphan),
        ] {
            let gone = wait_until(Duration::from_secs(5), || !proc_alive(pid));
            assert!(
                gone,
                "{name} (pid {pid}) survived the kill; report: {report:?}"
            );
        }
        assert!(
            report.survived.is_empty(),
            "kill_tree reported survivors: {report:?}"
        );
        assert!(
            report.pgids.contains(&recorded),
            "the payload process group must have been signalled: {report:?}"
        );
        // The report must NAME what it reaped — "silence is not success"
        // is exactly how the incident stayed invisible.
        assert!(
            report.killed.contains(&child)
                && report.killed.contains(&orphan)
                && report.killed.contains(&drv),
            "every member of the tree must be accounted for as killed: {report:?}"
        );
    }

    // ----- recreate: shared teardown ----------------------------------------

    /// RAII guard pointing `WORKLOAD_STATE_ENV` at a test registry and
    /// restoring the previous value on drop (including on panic). Holds
    /// a process-global mutex for its whole lifetime so a threaded
    /// `cargo test` run can never interleave one test's set/restore
    /// window with another's read — without it a test could fall
    /// through to the LIVE registry. (nextest is immune, one process per
    /// test, but plain `cargo test` is a supported runner too.)
    struct WorkloadStateGuard {
        prev: Option<std::ffi::OsString>,
        _lock: std::sync::MutexGuard<'static, ()>,
    }

    impl WorkloadStateGuard {
        fn set(path: &Path) -> Self {
            static LOCK: std::sync::OnceLock<std::sync::Mutex<()>> = std::sync::OnceLock::new();
            let lock = LOCK
                .get_or_init(|| std::sync::Mutex::new(()))
                .lock()
                .unwrap_or_else(|e| e.into_inner());
            let prev = std::env::var_os(WORKLOAD_STATE_ENV);
            // SAFETY: process-global env mutation, serialized by the
            // lock held for the guard's whole lifetime.
            unsafe {
                std::env::set_var(WORKLOAD_STATE_ENV, path);
            }
            WorkloadStateGuard { prev, _lock: lock }
        }
    }

    impl Drop for WorkloadStateGuard {
        fn drop(&mut self) {
            // SAFETY: the lock field drops after this body, so we still
            // hold it while restoring.
            unsafe {
                match self.prev.take() {
                    Some(v) => std::env::set_var(WORKLOAD_STATE_ENV, v),
                    None => std::env::remove_var(WORKLOAD_STATE_ENV),
                }
            }
        }
    }

    /// The registry bookkeeping the recreate depends on: every label it
    /// was handed leaves the registry in ONE write, an unknown label is
    /// skipped rather than aborting the batch, and a bystander workload
    /// (not named for teardown) is left alone.
    ///
    /// Pane ids are deliberately ones no tmux server has, so every entry
    /// reads as already-dead — this exercises the batch's bookkeeping,
    /// not the signalling (that is
    /// `recreate_teardown_reaps_the_whole_tree_and_emits_one_kill_event`).
    #[test]
    fn kill_workloads_prunes_every_named_label_in_one_write() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let registry = tmp.path().join("state.json");
        let _guard = WorkloadStateGuard::set(&registry);

        let mut state = WorkloadState::new();
        state.insert("cw-test-recreate-a".to_string(), entry("%no-such-pane-a"));
        state.insert("cw-test-recreate-b".to_string(), entry("%no-such-pane-b"));
        state.insert("cw-test-bystander".to_string(), entry("%no-such-pane-c"));
        save_state(&state).expect("seed registry");

        let outcomes = kill_workloads(
            &[
                "cw-test-recreate-a".to_string(),
                "cw-test-recreate-b".to_string(),
                "cw-test-not-in-registry".to_string(),
            ],
            Duration::from_millis(10),
        );

        assert_eq!(
            outcomes.len(),
            2,
            "an unknown label is skipped, not turned into a phantom teardown"
        );
        for outcome in &outcomes {
            assert!(!outcome.was_alive, "no pane, nothing to tear down");
            assert!(!outcome.emitted_done, "a dead pane emits no kill event");
            assert!(!outcome.has_survivors());
        }

        let after = load_state();
        assert_eq!(
            after.keys().cloned().collect::<Vec<_>>(),
            vec!["cw-test-bystander".to_string()],
            "only the labels handed to the teardown leave the registry"
        );
    }

    fn entry(pane: &str) -> WorkloadEntry {
        WorkloadEntry {
            pane_id: pane.to_string(),
            ..Default::default()
        }
    }

    fn alive(panes: &[&str]) -> BTreeSet<String> {
        panes.iter().map(|p| p.to_string()).collect()
    }

    // ---- workload prune ------------------------------------------------

    fn prune_state() -> WorkloadState {
        let mut st = WorkloadState::new();
        for (l, p) in [
            ("old-done", "%1"),
            ("new-done", "%2"),
            ("running", "%3"),
            ("gone", "%9"),
        ] {
            st.insert(l.to_string(), entry(p));
        }
        st
    }

    #[test]
    fn select_prunable_takes_only_old_done_panes_in_session() {
        let fin = |l: &str| match l {
            "old-done" => Some(1_000),
            "new-done" => Some(9_900),
            "gone" => Some(1_000),
            _ => None, // running: no exit marker
        };
        let got = select_prunable(
            &prune_state(),
            &alive(&["%1", "%2", "%3"]),
            fin,
            10_000,
            3_600,
        );
        assert_eq!(got, vec![("old-done".to_string(), "%1".to_string())]);
    }

    #[test]
    fn select_prunable_never_touches_running_even_when_age_zero() {
        let got = select_prunable(&prune_state(), &alive(&["%3"]), |_| None, 10_000, 0);
        assert!(got.is_empty());
    }

    #[test]
    fn prune_panes_marks_only_successfully_killed() {
        let targets = vec![
            ("a".to_string(), "%1".to_string()),
            ("b".to_string(), "%2".to_string()),
        ];
        let mut killed = Vec::new();
        let mut marked = Vec::new();
        let (ok, bad) = prune_panes(
            &targets,
            |p| {
                killed.push(p.to_string());
                p == "%1"
            },
            |l| marked.push(l.to_string()),
        );
        assert_eq!(ok, vec!["a"]);
        assert_eq!(bad, vec!["b"]);
        assert_eq!(marked, vec!["a"]);
        assert_eq!(killed, vec!["%1", "%2"]);
    }

    #[test]
    fn parse_age_accepts_m_h_d_and_rejects_junk() {
        assert_eq!(parse_age_secs("30m"), Ok(1800));
        assert_eq!(parse_age_secs("2h"), Ok(7200));
        assert_eq!(parse_age_secs("1d"), Ok(86_400));
        assert!(parse_age_secs("soon").is_err());
        assert!(parse_age_secs("").is_err());
    }

    #[test]
    fn pane_limit_detection() {
        assert!(is_pane_limit_error("no space for new pane"));
        assert!(is_pane_limit_error("create pane failed: pane too small"));
        assert!(!is_pane_limit_error("can't find session: tasks"));
        // height 100 -> capacity 50; 90% = 45
        assert!(!near_pane_limit(44, 100));
        assert!(near_pane_limit(45, 100));
        assert!(!near_pane_limit(500, 0));
    }

    /// The recreate path must tear down exactly the workloads whose pane
    /// is still in the session — no more (a stale registry entry is not
    /// a running workload) and no fewer.
    #[test]
    fn select_running_labels_takes_only_workloads_with_a_live_pane() {
        let mut state = WorkloadState::new();
        state.insert("render".to_string(), entry("%7"));
        state.insert("promote".to_string(), entry("%9"));
        state.insert("stale".to_string(), entry("%3"));

        assert_eq!(
            select_running_labels(&state, &alive(&["%7", "%9"])),
            vec!["promote".to_string(), "render".to_string()],
            "labels must be the live-pane intersection, in sorted order"
        );
    }

    /// A registry entry with no pane id can never be matched against a
    /// live pane — and must not be matched against an empty-string pane
    /// either, which is what a naive `contains` on a defaulted field
    /// would do.
    #[test]
    fn select_running_labels_ignores_entries_without_a_pane_id() {
        let mut state = WorkloadState::new();
        state.insert("no-pane".to_string(), entry(""));
        state.insert("render".to_string(), entry("%7"));

        let mut alive_set = alive(&["%7"]);
        alive_set.insert(String::new());

        assert_eq!(
            select_running_labels(&state, &alive_set),
            vec!["render".to_string()]
        );
    }

    #[test]
    fn select_running_labels_is_empty_when_the_session_has_no_workload_panes() {
        let mut state = WorkloadState::new();
        state.insert("render".to_string(), entry("%7"));
        assert!(select_running_labels(&state, &alive(&["%0"])).is_empty());
    }

    #[test]
    fn kill_emitted_sentinel_lives_beside_the_other_workload_artifacts() {
        assert_eq!(
            kill_emitted_file("furiosity-render"),
            PathBuf::from(WORKLOAD_DIR).join("furiosity-render.kill-emitted")
        );
    }

    /// The sentinel is a CLAIM: whoever removes it wins. A second reader
    /// must see nothing, or the suppression would apply to a later run's
    /// completion too.
    #[test]
    fn taking_the_kill_emitted_sentinel_is_a_one_shot_claim() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let sentinel = tmp.path().join("kt.kill-emitted");

        assert!(
            !take_kill_emitted_at(&sentinel),
            "an absent sentinel must not read as a claim"
        );
        mark_kill_emitted_at(&sentinel);
        assert!(take_kill_emitted_at(&sentinel), "first taker wins");
        assert!(
            !take_kill_emitted_at(&sentinel),
            "the sentinel must be consumed by the first taker"
        );
        assert!(!sentinel.exists());
    }

    /// The kill half of the exactly-once contract: one `workload-done`
    /// with `killed=true`, an exit marker a later `workload wait` can
    /// read, and the sentinel that stops the wrapper emitting a second
    /// completion.
    #[test]
    fn kill_done_event_emits_once_with_killed_true() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let exit_path = tmp.path().join("kt.exit");
        let sentinel = tmp.path().join("kt.kill-emitted");
        let _guard = crate::event_bus::test_support::EventQueueGuard::set(&events);

        assert!(ensure_kill_done_event(
            "kt",
            &exit_path,
            &sentinel,
            "/tmp/kt.output",
            None,
            &Teardown::plain()
        ));

        assert_eq!(
            std::fs::read_to_string(&exit_path).expect("exit marker written"),
            "-15\n"
        );
        assert!(
            sentinel.exists(),
            "sentinel must be dropped for the wrapper"
        );

        let ev = one_done_event(&events);
        assert_eq!(ev["data"]["killed"], true);
        assert_eq!(ev["data"]["exit_code"], -15);
        assert_eq!(ev["data"]["label"], "kt");
    }

    /// A wrapper that already wrote its `.exit` marker emits its own
    /// completion. The killer must stay out of the way — and must NOT
    /// leave a sentinel behind, which would swallow that completion.
    #[test]
    fn kill_done_event_defers_to_a_wrapper_that_already_exited() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let exit_path = tmp.path().join("kt.exit");
        let sentinel = tmp.path().join("kt.kill-emitted");
        std::fs::write(&exit_path, "0\n").expect("pre-existing exit marker");
        let _guard = crate::event_bus::test_support::EventQueueGuard::set(&events);

        assert!(!ensure_kill_done_event(
            "kt",
            &exit_path,
            &sentinel,
            "/tmp/kt.output",
            None,
            &Teardown::plain()
        ));

        assert!(!sentinel.exists(), "no sentinel when we did not emit");
        assert_eq!(done_events(&events).len(), 0);
        assert_eq!(
            std::fs::read_to_string(&exit_path).expect("read"),
            "0\n",
            "the wrapper's own exit code must not be overwritten"
        );
    }

    /// Tearing the same workload down twice (a retried recreate, a
    /// `workload kill` racing the batch) must still be one completion.
    #[test]
    fn kill_done_event_is_idempotent_within_one_run() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let exit_path = tmp.path().join("kt.exit");
        let sentinel = tmp.path().join("kt.kill-emitted");
        let _guard = crate::event_bus::test_support::EventQueueGuard::set(&events);

        assert!(ensure_kill_done_event(
            "kt",
            &exit_path,
            &sentinel,
            "/tmp/kt.output",
            None,
            &Teardown::plain()
        ));
        assert!(!ensure_kill_done_event(
            "kt",
            &exit_path,
            &sentinel,
            "/tmp/kt.output",
            None,
            &Teardown::plain()
        ));
        assert_eq!(done_events(&events).len(), 1);
    }

    /// THE race the sentinel exists for: the wrapper wakes up from
    /// `setsid --wait` mid-teardown and reaches its own `emit-done`
    /// before the pane is destroyed. Its completion must be swallowed —
    /// the killer already emitted one for this run.
    #[test]
    fn a_wrapper_emit_after_the_kill_is_suppressed() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let exit_path = tmp.path().join("kt.exit");
        let sentinel = tmp.path().join("kt.kill-emitted");
        let _guard = crate::event_bus::test_support::EventQueueGuard::set(&events);

        ensure_kill_done_event(
            "kt",
            &exit_path,
            &sentinel,
            "/tmp/kt.output",
            None,
            &Teardown::plain(),
        );
        // The wrapper's own emit, with the payload's real signal rc.
        emit_done_with_sentinel(
            "kt",
            143,
            "/tmp/kt.output",
            false,
            None,
            &sentinel,
            &Teardown::plain(),
        );

        let ev = one_done_event(&events);
        assert_eq!(
            ev["data"]["killed"], true,
            "the surviving completion must be the killer's"
        );
        assert!(
            !sentinel.exists(),
            "the wrapper must consume the sentinel, not leave it for the next run"
        );
    }

    /// The suppression is scoped to the race it was built for: a normal
    /// completion with no sentinel present emits, and a KILL emit is
    /// never suppressed by a stray sentinel.
    #[test]
    fn emit_done_is_only_suppressed_by_a_sentinel_on_a_non_kill_emit() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let sentinel = tmp.path().join("kt.kill-emitted");
        let _guard = crate::event_bus::test_support::EventQueueGuard::set(&events);

        // No sentinel: a natural completion emits as always.
        emit_done_with_sentinel(
            "kt",
            0,
            "/tmp/kt.output",
            false,
            None,
            &sentinel,
            &Teardown::plain(),
        );
        assert_eq!(done_events(&events).len(), 1);

        // Sentinel present but this IS a kill emit: not suppressed.
        mark_kill_emitted_at(&sentinel);
        emit_done_with_sentinel(
            "kt",
            -15,
            "/tmp/kt.output",
            true,
            None,
            &sentinel,
            &Teardown::plain(),
        );
        assert_eq!(done_events(&events).len(), 2);
        assert!(
            sentinel.exists(),
            "a kill emit must not consume the sentinel"
        );
    }

    /// The denylist must cover the caller AND, when a pane shell is
    /// known, the pane shell and the group it may share with the tmux
    /// session.
    #[test]
    fn kill_protected_set_covers_the_caller_and_the_pane_shell() {
        let procs = snapshot_procs();
        let self_pid = std::process::id() as i32;
        let self_row = procs
            .iter()
            .find(|r| r.pid == self_pid)
            .copied()
            .expect("self in snapshot");

        let bare = kill_protected_set(&procs, None);
        for guarded in [0, 1, self_pid, self_row.pgid, self_row.sid, self_row.ppid] {
            assert!(bare.contains(&guarded), "{guarded} must never be signalled");
        }

        // A pane shell (stand-in: our own parent) adds itself and its
        // group; tmux owns that teardown.
        let shell = self_row.ppid;
        let with_shell = kill_protected_set(&procs, Some(shell));
        assert!(with_shell.contains(&shell));
        if let Some(row) = procs.iter().find(|r| r.pid == shell) {
            assert!(with_shell.contains(&row.pgid));
        }
    }

    /// No pane shell and no recorded pgid = nothing identifiable to
    /// kill. The teardown must report an empty set rather than fall
    /// through to a signal set built from nothing.
    #[test]
    fn kill_workload_tree_with_no_roots_is_a_no_op() {
        let report = kill_workload_tree_with("kt", None, None, Duration::from_millis(10));
        assert_eq!(report, KillTreeReport::default());
    }

    /// A stale `.pgid` sidecar (recycled pid that is no longer a session
    /// leader) must be dropped, not signalled.
    #[test]
    fn kill_workload_tree_with_ignores_an_implausible_recorded_pgid() {
        // Our own pid: alive, but not a session leader, so it fails the
        // pid == pgid == sid check. With no pane shell either, that
        // leaves no roots at all.
        let self_pid = std::process::id() as i32;
        let procs = snapshot_procs();
        let row = procs
            .iter()
            .find(|r| r.pid == self_pid)
            .copied()
            .expect("self in snapshot");
        assert!(
            row.pgid != self_pid || row.sid != self_pid,
            "test precondition: the test process must not be a session leader"
        );

        let report = kill_workload_tree_with("kt", None, Some(self_pid), Duration::from_millis(10));
        assert_eq!(report, KillTreeReport::default());
        assert!(proc_alive(self_pid), "we must still be here");
    }

    fn done_events(dir: &Path) -> Vec<serde_json::Value> {
        let rd = match std::fs::read_dir(dir) {
            Ok(rd) => rd,
            Err(_) => return Vec::new(),
        };
        let mut out = Vec::new();
        for e in rd.filter_map(Result::ok) {
            if !e
                .file_name()
                .to_string_lossy()
                .ends_with("_workload-done.json")
            {
                continue;
            }
            let body = std::fs::read_to_string(e.path()).expect("read event");
            out.push(serde_json::from_str(&body).expect("event is valid JSON"));
        }
        out
    }

    fn one_done_event(dir: &Path) -> serde_json::Value {
        let mut evs = done_events(dir);
        assert_eq!(
            evs.len(),
            1,
            "expected exactly one workload-done event, got {}",
            evs.len()
        );
        evs.remove(0)
    }

    /// THE regression test for the recreate blind spot, mirroring
    /// `kill_tree_reaps_grandchildren_and_double_forked_orphans` one
    /// layer up: it drives the SHARED teardown
    /// (`ensure_kill_done_event` + `kill_workload_tree_with`) that
    /// `task init --recreate --force` now runs for every workload pane
    /// it is about to destroy, against a REAL generated wrapper.
    ///
    /// Before this, recreate ran a bare `tmux kill-session`: the pane
    /// shells were hung up and everything below them — the payload's
    /// `setsid` session, its `script(1)` session, the grandchildren and
    /// anything double-forked out of the ppid chain — was reparented to
    /// pid 1 and kept running, with no `workload-done` ever emitted, so
    /// the queue item stayed `running` forever.
    ///
    /// Deliberately tempdir-only: no production workload-state dir, no
    /// tmux, no live `workload run`.
    #[test]
    fn recreate_teardown_reaps_the_whole_tree_and_emits_one_kill_event() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let out_path = tmp.path().join("rt.output");
        let exit_path = tmp.path().join("rt.exit");
        let rt_hb_path = tmp.path().join("rt.runtime.heartbeat");
        let pgid_path = tmp.path().join("rt.pgid");
        let sentinel_path = tmp.path().join("rt.kill-emitted");
        let script_path = tmp.path().join("rt.sh");

        let drv_pid_f = tmp.path().join("drv.pid");
        let child_pid_f = tmp.path().join("child.pid");
        let orphan_pid_f = tmp.path().join("orphan.pid");

        let command = format!(
            "echo $$ > {drv}; sleep 600 & echo $! > {child}; \
             ( sleep 600 & echo $! > {orphan} ) ; sleep 600",
            drv = drv_pid_f.display(),
            child = child_pid_f.display(),
            orphan = orphan_pid_f.display(),
        );

        let script = build_wrapper_script(
            "rt",
            &command,
            &out_path,
            &exit_path,
            &rt_hb_path,
            &pgid_path,
            "/bin/true",
            None,
        );
        std::fs::write(&script_path, &script).expect("write script");

        let mut wrapper = Command::new("bash")
            .arg(&script_path)
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .spawn()
            .expect("spawn wrapper");
        let wrapper_pid = wrapper.id() as i32;

        let ready = wait_until(Duration::from_secs(20), || {
            read_pid_file(&pgid_path).is_some()
                && read_pid_file(&drv_pid_f).is_some()
                && read_pid_file(&child_pid_f).is_some()
                && read_pid_file(&orphan_pid_f).is_some()
        });
        let recorded = read_pid_file(&pgid_path);
        let drv = read_pid_file(&drv_pid_f);
        let child = read_pid_file(&child_pid_f);
        let orphan = read_pid_file(&orphan_pid_f);

        if !ready {
            // Never leave the tree running if the setup failed.
            let _ = kill_tree(
                &[wrapper_pid],
                recorded,
                &self_protected(),
                Duration::from_millis(200),
            );
            let _ = wrapper.wait();
            panic!(
                "workload tree never fully started: pgid={recorded:?} drv={drv:?} \
                 child={child:?} orphan={orphan:?}\noutput:\n{}",
                std::fs::read_to_string(&out_path).unwrap_or_default()
            );
        }

        let recorded = recorded.expect("pgid recorded");
        let drv = drv.expect("driver pid");
        let child = child.expect("child pid");
        let orphan = orphan.expect("orphan pid");

        // --- exactly what the recreate path does, in order --------------
        let guard = crate::event_bus::test_support::EventQueueGuard::set(&events);
        let emitted = ensure_kill_done_event(
            "rt",
            &exit_path,
            &sentinel_path,
            &out_path.to_string_lossy(),
            None,
            &Teardown::plain(),
        );
        // `wrapper_pid` stands in for the tmux pane shell: it is a
        // protected ROOT (tmux owns the pane teardown) whose descendants
        // are the target set.
        let report = kill_workload_tree_with(
            "rt",
            Some(wrapper_pid),
            Some(recorded),
            Duration::from_millis(500),
        );
        // ...and then the session goes away, taking the pane shell with
        // it. `tmux kill-session` is not available here, so signal the
        // stand-in directly.
        let _ = nix::sys::signal::kill(
            nix::unistd::Pid::from_raw(wrapper_pid),
            nix::sys::signal::Signal::SIGKILL,
        );
        let _ = wrapper.wait();

        assert!(emitted, "the recreate must synthesise the completion event");
        for (name, pid) in [
            ("payload leader", recorded),
            ("driver", drv),
            ("grandchild sleep", child),
            ("double-forked sleep", orphan),
            ("wrapper", wrapper_pid),
        ] {
            let gone = wait_until(Duration::from_secs(5), || !proc_alive(pid));
            assert!(
                gone,
                "{name} (pid {pid}) survived the recreate teardown; report: {report:?}"
            );
        }
        assert!(
            report.survived.is_empty(),
            "recreate teardown reported survivors: {report:?}"
        );
        assert!(
            report.pgids.contains(&recorded),
            "the payload process group must have been signalled: {report:?}"
        );
        assert!(
            report.killed.contains(&drv)
                && report.killed.contains(&child)
                && report.killed.contains(&orphan),
            "every member of the tree must be accounted for as killed: {report:?}"
        );

        // One completion, carrying killed=true — the thing a bare
        // `tmux kill-session` never emitted at all.
        let ev = one_done_event(&events);
        assert_eq!(ev["data"]["killed"], true);
        assert_eq!(ev["data"]["label"], "rt");
        drop(guard);
    }

    // ----- `workload run` replacing a live same-label run --------------------

    /// The plain teardowns (`workload kill`, recreate) must stay exactly
    /// what they were: no reason, no `replaced_by`, no carry-over.
    #[test]
    fn plain_teardown_carries_no_replace_marker() {
        let t = Teardown::plain();
        assert_eq!(t.reason(), None);
        assert_eq!(t.replaced_by, None);
        assert!(!t.carry_over_queue_item);

        let r = Teardown::replaced("2026-08-22T11:04:07", false);
        assert_eq!(r.reason(), Some("replaced"));
        assert_eq!(r.replaced_by.as_deref(), Some("2026-08-22T11:04:07"));
        assert!(!r.carry_over_queue_item);
    }

    /// A replaced run's completion must be TELLABLE from the completion
    /// of the run that replaced it: same label, same log path,
    /// `killed=true`, emitted moments before the new run starts. The
    /// markers (`reason=replaced`, `replaced_by=<the new run's
    /// started_at>`) are what stop the main loop from reading it as the
    /// new run finishing instantly.
    ///
    /// The dying run's own queue item still goes terminal here — it is
    /// a different item from whatever the new run binds to — and the
    /// abandon reason must say REPLACED, not just "killed", because the
    /// label is running again by the time anyone reads it.
    #[test]
    fn replace_teardown_marks_the_event_and_abandons_the_old_runs_item() {
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(&events);
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_t = std::env::var("WORKLOAD_QUEUE_TRANSITION").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\nprintf '%s\\n' \"$@\" > {rec}\nexit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));
        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
            std::env::remove_var("WORKLOAD_QUEUE_TRANSITION");
        }

        let exit_path = tmp.path().join("rep.exit");
        let sentinel_path = tmp.path().join("rep.kill-emitted");
        let emitted = ensure_kill_done_event(
            "rep",
            &exit_path,
            &sentinel_path,
            "/tmp/claude-workloads/rep.output",
            Some("q-2026-08-22-old0"),
            &Teardown::replaced("2026-08-22T11:04:07", false),
        );

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_t {
                Some(v) => std::env::set_var("WORKLOAD_QUEUE_TRANSITION", v),
                None => std::env::remove_var("WORKLOAD_QUEUE_TRANSITION"),
            }
        }

        assert!(emitted, "the replaced run's completion must be synthesised");
        let ev = one_done_event(&events);
        assert_eq!(ev["data"]["killed"], true);
        assert_eq!(ev["data"]["exit_code"], -15);
        assert_eq!(ev["data"]["reason"], "replaced");
        assert_eq!(ev["data"]["replaced_by"], "2026-08-22T11:04:07");
        assert_eq!(ev["data"]["queue_id"], "q-2026-08-22-old0");

        let recorded = std::fs::read_to_string(&recording).expect("stub was invoked");
        assert!(
            recorded.contains("queue\nabandon\nq-2026-08-22-old0"),
            "the dying run's own item must go terminal: {recorded}"
        );
        assert!(
            recorded.contains("replaced by a new run started 2026-08-22T11:04:07"),
            "the abandon reason must say it was replaced, not just killed: {recorded}"
        );
    }

    /// `workload run --queue-id q-X` on a label whose live run is
    /// ALREADY bound to `q-X`: the item belongs to the replacing run, so
    /// the teardown must leave it `running` and must not present it as
    /// the dead run's item. Abandoning it here would abandon the work
    /// that is about to start.
    #[test]
    fn replace_teardown_carries_a_shared_queue_item_over_untouched() {
        let _lock = WORKLOAD_TEST_ENV_LOCK.lock().unwrap();
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let _env = crate::event_bus::test_support::EventQueueGuard::set(&events);
        let prev_cli = std::env::var("SESSION_TASK_CLI").ok();
        let prev_t = std::env::var("WORKLOAD_QUEUE_TRANSITION").ok();

        let recording = tmp.path().join("session-task.recording");
        let stub_path = tmp.path().join("session-task-stub");
        let stub = format!(
            "#!/bin/bash\nprintf '%s\\n' \"$@\" > {rec}\nexit 0\n",
            rec = shell_quote(&recording.to_string_lossy()),
        );
        std::fs::write(&stub_path, stub).expect("write stub");
        let _ = std::fs::set_permissions(&stub_path, std::fs::Permissions::from_mode(0o755));
        unsafe {
            std::env::set_var("SESSION_TASK_CLI", &stub_path);
            std::env::remove_var("WORKLOAD_QUEUE_TRANSITION");
        }

        let exit_path = tmp.path().join("carry.exit");
        let sentinel_path = tmp.path().join("carry.kill-emitted");
        let emitted = ensure_kill_done_event(
            "carry",
            &exit_path,
            &sentinel_path,
            "/tmp/claude-workloads/carry.output",
            Some("q-2026-08-22-same"),
            &Teardown::replaced("2026-08-22T11:04:07", true),
        );

        unsafe {
            match prev_cli {
                Some(v) => std::env::set_var("SESSION_TASK_CLI", v),
                None => std::env::remove_var("SESSION_TASK_CLI"),
            }
            match prev_t {
                Some(v) => std::env::set_var("WORKLOAD_QUEUE_TRANSITION", v),
                None => std::env::remove_var("WORKLOAD_QUEUE_TRANSITION"),
            }
        }

        assert!(emitted);
        assert!(
            !recording.exists(),
            "a carried-over item must NOT be transitioned: {}",
            std::fs::read_to_string(&recording).unwrap_or_default()
        );
        let ev = one_done_event(&events);
        assert_eq!(ev["data"]["reason"], "replaced");
        assert_eq!(ev["data"]["carried_over_queue_id"], "q-2026-08-22-same");
        assert!(
            ev["data"].get("queue_id").is_none(),
            "the item is the NEW run's; naming it as this run's invites \
             a consumer to read live work as dead: {ev}"
        );
    }

    /// THE regression test for the `workload run` replace blind spot,
    /// mirroring `kill_tree_reaps_grandchildren_and_double_forked_orphans`
    /// and `recreate_teardown_reaps_the_whole_tree_and_emits_one_kill_event`.
    ///
    /// `workload run <label>` on a label whose previous run was still
    /// live used to be a bare `tmux kill-pane`: the pane shell was hung
    /// up and the payload — two sessions below it (`setsid --wait`, then
    /// `script(1)`) — was reparented to pid 1 and kept running, racing
    /// the NEW run for the same `.output` and `.pgid` sidecars, with no
    /// `workload-done` ever emitted for it.
    ///
    /// Drives the REAL routines `cmd_run` now calls, in its order,
    /// against a real generated wrapper: teardown, then the sidecar
    /// reset, then the new run. Tempdir-only: no production
    /// workload-state dir, no tmux, no live `workload run`.
    #[test]
    fn replace_teardown_reaps_the_whole_tree_and_lets_the_new_run_start_clean() {
        let tmp = tempfile::tempdir().expect("tempdir");
        let events = tmp.path().join("events");
        let out_path = tmp.path().join("rp.output");
        let exit_path = tmp.path().join("rp.exit");
        let rt_hb_path = tmp.path().join("rp.runtime.heartbeat");
        let pgid_path = tmp.path().join("rp.pgid");
        let sentinel_path = tmp.path().join("rp.kill-emitted");
        let script_path = tmp.path().join("rp.sh");

        let drv_pid_f = tmp.path().join("drv.pid");
        let child_pid_f = tmp.path().join("child.pid");
        let orphan_pid_f = tmp.path().join("orphan.pid");

        let command = format!(
            "echo $$ > {drv}; sleep 600 & echo $! > {child}; \
             ( sleep 600 & echo $! > {orphan} ) ; sleep 600",
            drv = drv_pid_f.display(),
            child = child_pid_f.display(),
            orphan = orphan_pid_f.display(),
        );

        let script = build_wrapper_script(
            "rp",
            &command,
            &out_path,
            &exit_path,
            &rt_hb_path,
            &pgid_path,
            "/bin/true",
            None,
        );
        std::fs::write(&script_path, &script).expect("write script");

        let mut wrapper = Command::new("bash")
            .arg(&script_path)
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .spawn()
            .expect("spawn wrapper");
        let wrapper_pid = wrapper.id() as i32;

        let ready = wait_until(Duration::from_secs(20), || {
            read_pid_file(&pgid_path).is_some()
                && read_pid_file(&drv_pid_f).is_some()
                && read_pid_file(&child_pid_f).is_some()
                && read_pid_file(&orphan_pid_f).is_some()
        });
        let recorded = read_pid_file(&pgid_path);
        let drv = read_pid_file(&drv_pid_f);
        let child = read_pid_file(&child_pid_f);
        let orphan = read_pid_file(&orphan_pid_f);

        if !ready {
            // Never leave the tree running if the setup failed.
            let _ = kill_tree(
                &[wrapper_pid],
                recorded,
                &self_protected(),
                Duration::from_millis(200),
            );
            let _ = wrapper.wait();
            panic!(
                "workload tree never fully started: pgid={recorded:?} drv={drv:?} \
                 child={child:?} orphan={orphan:?}\noutput:\n{}",
                std::fs::read_to_string(&out_path).unwrap_or_default()
            );
        }

        let recorded = recorded.expect("pgid recorded");
        let drv = drv.expect("driver pid");
        let child = child.expect("child pid");
        let orphan = orphan.expect("orphan pid");

        // --- exactly what the replace path does, in order ---------------
        let guard = crate::event_bus::test_support::EventQueueGuard::set(&events);
        let replaced_by = "2026-08-22T11:04:07";
        let emitted = ensure_kill_done_event(
            "rp",
            &exit_path,
            &sentinel_path,
            &out_path.to_string_lossy(),
            None,
            &Teardown::replaced(replaced_by, false),
        );
        // `wrapper_pid` stands in for the tmux pane shell: a protected
        // ROOT (tmux owns the pane teardown) whose descendants are the
        // target set.
        let report = kill_workload_tree_with(
            "rp",
            Some(wrapper_pid),
            Some(recorded),
            Duration::from_millis(500),
        );
        // ...and then `tmux kill-pane` takes the pane shell itself,
        // which is not available here — signal the stand-in directly.
        let _ = nix::sys::signal::kill(
            nix::unistd::Pid::from_raw(wrapper_pid),
            nix::sys::signal::Signal::SIGKILL,
        );
        let _ = wrapper.wait();

        assert!(
            emitted,
            "the replace must synthesise the old run's completion"
        );
        for (name, pid) in [
            ("payload leader", recorded),
            ("driver", drv),
            ("grandchild sleep", child),
            ("double-forked sleep", orphan),
            ("wrapper", wrapper_pid),
        ] {
            let gone = wait_until(Duration::from_secs(5), || !proc_alive(pid));
            assert!(
                gone,
                "{name} (pid {pid}) survived the replace teardown; report: {report:?}"
            );
        }
        assert!(
            report.survived.is_empty(),
            "replace teardown reported survivors: {report:?}"
        );
        assert!(
            report.pgids.contains(&recorded),
            "the payload process group must have been signalled: {report:?}"
        );
        assert!(
            report.killed.contains(&drv)
                && report.killed.contains(&child)
                && report.killed.contains(&orphan),
            "every member of the old tree must be accounted for as killed: {report:?}"
        );

        // Exactly ONE completion for the replaced run, and it says
        // REPLACED — the new run is about to publish under the same
        // label and log path, so a bare killed=true would be
        // indistinguishable from the new run dying on the spot.
        let ev = one_done_event(&events);
        assert_eq!(ev["data"]["killed"], true);
        assert_eq!(ev["data"]["label"], "rp");
        assert_eq!(ev["data"]["reason"], "replaced");
        assert_eq!(ev["data"]["replaced_by"], replaced_by);

        // --- the new run: same label, clean sidecars, healthy ----------
        for p in [&exit_path, &out_path, &pgid_path, &sentinel_path] {
            let _ = std::fs::remove_file(p);
        }
        let new_script_path = tmp.path().join("rp-new.sh");
        let new_script = build_wrapper_script(
            "rp",
            "echo replaced-run-ok",
            &out_path,
            &exit_path,
            &rt_hb_path,
            &pgid_path,
            "/bin/true",
            None,
        );
        std::fs::write(&new_script_path, &new_script).expect("write new script");
        let mut new_wrapper = Command::new("bash")
            .arg(&new_script_path)
            .env("WORKLOAD_RUNTIME_HEARTBEAT", "0")
            .spawn()
            .expect("spawn the replacing wrapper");
        let new_wrapper_pid = new_wrapper.id() as i32;
        // The wrapper lingers on a `sleep 30` after its payload so the
        // pane stays readable; wait on the ARTIFACTS, not on the
        // process, then reap it.
        let finished = wait_until(Duration::from_secs(30), || {
            std::fs::read_to_string(&exit_path)
                .map(|c| !c.trim().is_empty())
                .unwrap_or(false)
        });
        let exit_marker = std::fs::read_to_string(&exit_path).unwrap_or_default();
        let new_out = std::fs::read_to_string(&out_path).unwrap_or_default();
        let _ = kill_tree(
            &[new_wrapper_pid],
            read_pid_file(&pgid_path),
            &self_protected(),
            Duration::from_millis(200),
        );
        let _ = new_wrapper.wait();

        assert!(
            finished,
            "the new run never wrote an exit marker; output:\n{new_out}"
        );
        assert_eq!(
            exit_marker.trim(),
            "0",
            "the new run must write its OWN exit marker, not inherit the -15"
        );
        assert!(
            new_out.contains("replaced-run-ok"),
            "the new run's output must be its own: {new_out}"
        );

        // The replaced run's kill-emitted sentinel must not swallow the
        // NEW run's completion — that would be the replace masquerading
        // as the new run in the other direction: no event at all.
        assert!(
            !sentinel_path.exists(),
            "the replace reset must clear the kill-emitted sentinel"
        );
        emit_done_with_sentinel(
            "rp",
            0,
            &out_path.to_string_lossy(),
            false,
            None,
            &sentinel_path,
            &Teardown::plain(),
        );
        let evs = done_events(&events);
        assert_eq!(
            evs.len(),
            2,
            "the new run's completion must be emitted, not suppressed: {evs:?}"
        );
        // readdir order is not time order — find the new run's event.
        let fresh = evs
            .iter()
            .find(|e| e["data"]["killed"] == false)
            .unwrap_or_else(|| panic!("no killed=false completion among {evs:?}"));
        assert!(
            fresh["data"].get("reason").is_none(),
            "the new run's completion is not a replace: {fresh}"
        );
        drop(guard);
    }

    /// `kill_tree` must never signal the caller: a protected pgid stays
    /// untouched even when a target sits inside it.
    #[test]
    fn kill_tree_never_signals_a_protected_group() {
        // A bystander in OUR OWN process group. If the protection
        // failed, this (and the test runner) would die.
        let mut bystander = Command::new("sleep")
            .arg("600")
            .spawn()
            .expect("spawn bystander");
        let bystander_pid = bystander.id() as i32;

        let protected = self_protected();
        let procs = snapshot_procs();
        let row = procs
            .iter()
            .find(|r| r.pid == bystander_pid)
            .copied()
            .expect("bystander in snapshot");
        assert!(
            protected.contains(&row.pgid),
            "test precondition: the bystander should share our protected group"
        );

        // Roots empty of anything real: nothing to kill, and crucially
        // the protected group must not be signalled.
        let report = kill_tree(&[], None, &protected, Duration::from_millis(50));
        assert!(
            !report.pgids.contains(&row.pgid),
            "protected group {} was targeted: {report:?}",
            row.pgid
        );
        assert!(
            proc_alive(bystander_pid),
            "bystander in a protected group was killed"
        );

        let _ = nix::sys::signal::kill(
            nix::unistd::Pid::from_raw(bystander_pid),
            nix::sys::signal::Signal::SIGKILL,
        );
        let _ = bystander.wait();
    }
}
