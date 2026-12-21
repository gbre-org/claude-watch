//! Recover a pane that would otherwise refuse every inject.
//!
//! An inject is refused when the input line is not exclusively its payload. Two
//! things leave the pane like that with nobody coming to fix it: a `/mcp` panel
//! left open (e.g. a slow reconnect redrew its failure dialog after the caller
//! thought it had closed it), and residue on the input line. Refusing forever
//! wedges the session, so this module closes the panel (Escape, only while the
//! panel is on screen) and clears the residue (Ctrl-U).
//!
//! What may be touched, and when:
//! - ONLY the `/mcp` panel is escaped. Escape on a permission prompt or a
//!   question dialog would cancel the turn behind it.
//! - The panel must have sat unchanged for [`menu_idle_secs`], so a person
//!   browsing it, or a tool driving it, is left alone.
//! - Text claude-watch typed is cleared at once. Any other text must have sat
//!   unchanged for [`input_idle_secs`] (never eat a half-typed message); the
//!   cleared text is carried in the event so it can be restored.
//!
//! "Unchanged for N seconds" is tracked in small marker files, because the
//! callers are short-lived processes.

use crate::{event_bus, tmux};
use serde_json::{json, Value};
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};
use tracing::{info, warn};

pub const EVENT_TAG: &str = "claude-watch-pane-recovery";

const MENU_IDLE_SECS: u64 = 90;
const INPUT_IDLE_SECS: u64 = 600;
/// A marker not refreshed for this long describes an earlier episode.
const MARKER_GAP_SECS: u64 = 300;
const FAILURE_EVENT_COOLDOWN_SECS: u64 = 600;
const MAX_ESCAPES: u32 = 8;
const MAX_CLEARS: u32 = 10;
/// Lines from the bottom of the screen in which the panel footer must sit.
const FOOTER_LINES: usize = 6;
const PAYLOAD_HISTORY: usize = 8;
const OWN_PREFIXES: [&str; 3] = ["[CLAUDE-WATCH]", "[self-mcp-reconnect", "/mcp"];

fn env_secs(name: &str, default: u64) -> u64 {
    std::env::var(name)
        .ok()
        .and_then(|v| v.trim().parse().ok())
        .unwrap_or(default)
}

fn menu_idle_secs() -> u64 {
    env_secs("CLAUDE_WATCH_RECOVER_MENU_IDLE_SECS", MENU_IDLE_SECS)
}

fn input_idle_secs() -> u64 {
    env_secs("CLAUDE_WATCH_RECOVER_INPUT_IDLE_SECS", INPUT_IDLE_SECS)
}

/// Where the markers live: `$CLAUDE_WATCH_RECOVER_DIR`, else next to the
/// daemon's state file.
pub fn state_dir(state_file: Option<&str>) -> PathBuf {
    if let Ok(d) = std::env::var("CLAUDE_WATCH_RECOVER_DIR") {
        if !d.is_empty() {
            return PathBuf::from(d);
        }
    }
    let base = state_file
        .and_then(|f| Path::new(f).parent())
        .filter(|p| !p.as_os_str().is_empty())
        .map(Path::to_path_buf)
        .unwrap_or_else(|| {
            let home = std::env::var("HOME").unwrap_or_else(|_| "/tmp".to_string());
            PathBuf::from(home).join(".local/state/claude-watch")
        });
    base.join("inject-recovery")
}

/// Pure: the `/mcp` panel (server list or a server's detail dialog) is up.
pub fn mcp_panel_visible(plain: &str) -> bool {
    let lines: Vec<&str> = plain.lines().filter(|l| !l.trim().is_empty()).collect();
    let tail = &lines[lines.len().saturating_sub(FOOTER_LINES)..];
    let footer = tail.iter().any(|l| {
        let l = l.to_lowercase();
        [
            "enter to select",
            "enter to confirm",
            "esc to close",
            "esc to cancel",
            "esc to go back",
            "esc to back",
        ]
        .iter()
        .any(|f| l.contains(f))
    });
    if !footer || plain.to_lowercase().contains("do you want") {
        return false;
    }
    lines.iter().any(|l| {
        let low = l.trim().to_lowercase();
        // The title ("Manage MCP servers" / "<Name> MCP Server", a short line,
        // not a sentence) or the detail dialog's "Reconnect" action row.
        let title = (low.ends_with("mcp servers") || low.ends_with("mcp server"))
            && low.split_whitespace().count() <= 5;
        let action = low.trim_start_matches(|c: char| !c.is_ascii_alphabetic());
        title || action == "reconnect"
    })
}

/// Pure: the panel's identity for the unchanged-for-N-seconds test (the bottom
/// of the screen; spinners and counters above it do not matter).
fn panel_signature(plain: &str) -> String {
    let lines: Vec<&str> = plain.lines().filter(|l| !l.trim().is_empty()).collect();
    lines[lines.len().saturating_sub(8)..].join("\n")
}

/// Pure: real text on the main input box, from a styled (`-e`) capture. `None`
/// when no input box is on screen; `Some("")` when it is empty or shows only
/// faint ghost text or the placeholder hint. The box is a column-0 `❯` row
/// right under a rule line, which no dialog's selection row is.
pub fn input_text(styled: &str) -> Option<String> {
    let lines: Vec<&str> = styled.lines().collect();
    for i in (1..lines.len()).rev() {
        if !strip_sgr(lines[i]).starts_with('\u{276f}')
            || !strip_sgr(lines[i - 1]).starts_with("───")
        {
            continue;
        }
        let row = tmux::prompt_line_styled(lines[i])?;
        if row.all_faint || !tmux::prompt_has_unsubmitted_text(Some(row.text.as_str())) {
            return Some(String::new());
        }
        return Some(row.text);
    }
    None
}

fn strip_sgr(line: &str) -> String {
    let mut out = String::new();
    let mut chars = line.chars();
    while let Some(c) = chars.next() {
        if c != '\u{1b}' {
            out.push(c);
            continue;
        }
        for n in chars.by_ref() {
            if n != '[' && ('\u{40}'..='\u{7e}').contains(&n) {
                break;
            }
        }
    }
    out
}

/// Pure: did claude-watch (or a tool driving it) type this residue?
pub fn is_own_text(residue: &str, typed: &[String]) -> bool {
    OWN_PREFIXES.iter().any(|p| residue.starts_with(p))
        || typed.iter().any(|t| {
            let t = t.trim();
            t == residue || (residue.chars().count() >= 8 && t.starts_with(residue))
        })
}

fn now_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or(0)
}

fn marker(dir: &Path, pane: &str, kind: &str) -> PathBuf {
    let safe: String = pane
        .chars()
        .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
        .collect();
    dir.join(format!("{safe}.{kind}.json"))
}

fn read_json(path: &Path) -> Option<Value> {
    serde_json::from_str(&std::fs::read_to_string(path).ok()?).ok()
}

fn write_json(dir: &Path, path: &Path, value: &Value) {
    if std::fs::create_dir_all(dir)
        .and_then(|_| std::fs::write(path, value.to_string()))
        .is_err()
    {
        warn!(path = %path.display(), "pane recovery: could not write marker");
    }
}

/// Seconds `signature` has been on screen unchanged, recording this sighting.
pub fn observe(dir: &Path, pane: &str, kind: &str, signature: &str, now: u64) -> u64 {
    let path = marker(dir, pane, kind);
    let since = read_json(&path)
        .filter(|v| v["sig"] == signature)
        .filter(|v| now.saturating_sub(v["last"].as_u64().unwrap_or(0)) <= MARKER_GAP_SECS)
        .and_then(|v| v["since"].as_u64())
        .unwrap_or(now);
    write_json(
        dir,
        &path,
        &json!({"sig": signature, "since": since, "last": now}),
    );
    now.saturating_sub(since)
}

fn forget(dir: &Path, pane: &str, kind: &str) {
    let _ = std::fs::remove_file(marker(dir, pane, kind));
}

fn typed_history(dir: &Path, pane: &str) -> Vec<String> {
    read_json(&marker(dir, pane, "typed"))
        .and_then(|v| serde_json::from_value(v).ok())
        .unwrap_or_default()
}

/// Remember what is about to be typed, so leftovers are recognised as ours.
pub fn record_payload(dir: &Path, pane: &str, payload: &str) {
    let mut typed = typed_history(dir, pane);
    typed.retain(|t| t != payload);
    typed.push(payload.to_string());
    let skip = typed.len().saturating_sub(PAYLOAD_HISTORY);
    write_json(dir, &marker(dir, pane, "typed"), &json!(typed[skip..]));
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Recovery {
    /// Nothing on the pane this module handles.
    NotNeeded,
    /// Something is in the way but has not been idle long enough to touch.
    Deferred,
    Recovered,
    Failed(String),
}

async fn panel_on(pane: &str) -> Option<String> {
    tmux::capture_pane(pane)
        .await
        .filter(|s| mcp_panel_visible(s))
}

/// Is the `/mcp` panel up? Typing into it would press its items.
pub async fn menu_blocks(pane: &str) -> bool {
    panel_on(pane).await.is_some()
}

async fn residue_on(pane: &str) -> Option<String> {
    let styled = tmux::capture_pane_styled(pane).await?;
    input_text(&styled).filter(|t| !t.is_empty())
}

/// Close an idle `/mcp` panel, then clear eligible input residue. Emits an
/// event when it acted (high priority when it could not finish).
pub async fn recover(pane: &str, dir: &Path) -> Recovery {
    let mut actions: Vec<String> = Vec::new();
    let mut cleared: Option<String> = None;

    if let Some(screen) = panel_on(pane).await {
        let idle = observe(dir, pane, "menu", &panel_signature(&screen), now_secs());
        if idle < menu_idle_secs() {
            return Recovery::Deferred;
        }
        let mut escapes = 0;
        while panel_on(pane).await.is_some() && escapes < MAX_ESCAPES {
            tmux::send_keys(pane, &["Escape"]).await;
            tokio::time::sleep(Duration::from_millis(600)).await;
            escapes += 1;
        }
        if panel_on(pane).await.is_some() {
            return failed(pane, dir, "the /mcp panel did not close on Escape");
        }
        actions.push(format!("closed the /mcp panel ({escapes} Escape)"));
    }
    forget(dir, pane, "menu");

    if let Some(text) = residue_on(pane).await {
        if !is_own_text(&text, &typed_history(dir, pane))
            && observe(dir, pane, "input", &text, now_secs()) < input_idle_secs()
        {
            if !actions.is_empty() {
                report(pane, &actions, None);
            }
            return Recovery::Deferred;
        }
        tmux::ensure_insert_mode(pane).await;
        for _ in 0..MAX_CLEARS {
            tmux::send_keys(pane, &["C-e"]).await;
            tmux::send_keys(pane, &["C-u"]).await;
            tokio::time::sleep(Duration::from_millis(300)).await;
            if residue_on(pane).await.is_none() {
                break;
            }
        }
        if residue_on(pane).await.is_some() {
            return failed(pane, dir, "the input line did not clear on Ctrl-U");
        }
        actions.push("cleared the input line".to_string());
        cleared = Some(text);
    }
    forget(dir, pane, "input");

    if actions.is_empty() {
        return Recovery::NotNeeded;
    }
    report(pane, &actions, cleared);
    Recovery::Recovered
}

fn report(pane: &str, actions: &[String], cleared: Option<String>) {
    let message = format!(
        "claude-watch recovered stuck pane {pane}: {}",
        actions.join(", ")
    );
    info!(pane = %pane, %message);
    emit(
        &message,
        "normal",
        json!({"pane": pane, "ok": true, "cleared_text": cleared}),
    );
}

fn failed(pane: &str, dir: &Path, reason: &str) -> Recovery {
    let message = format!("claude-watch could NOT recover stuck pane {pane}: {reason}");
    warn!(pane = %pane, %message);
    let path = marker(dir, pane, "failed");
    let last = read_json(&path).and_then(|v| v.as_u64()).unwrap_or(0);
    if now_secs().saturating_sub(last) >= FAILURE_EVENT_COOLDOWN_SECS {
        write_json(dir, &path, &json!(now_secs()));
        emit(&message, "high", json!({"pane": pane, "ok": false}));
    }
    Recovery::Failed(reason.to_string())
}

fn emit(message: &str, priority: &str, data: Value) {
    event_bus::emit_cadence(&event_bus::CadenceEvent {
        tag: EVENT_TAG,
        source: "claude-watch",
        message,
        priority,
        data,
    });
}

#[cfg(test)]
mod tests {
    use super::*;

    const DIALOG: &str = "  Personal-mbp MCP Server\n\n  Status: ✘ failed\n\
        \x20 ✘ Couldn't reconnect to personal-mbp\n\n  ❯ Reconnect\n    Disable\n    Back\n\n\
        \x20 Enter to select · Esc to go back\n";

    #[test]
    fn recognises_the_mcp_panel_only() {
        assert!(mcp_panel_visible(DIALOG));
        assert!(mcp_panel_visible(
            "  Manage MCP servers\n  ❯ a · ✘ failed\n  Enter to confirm · Esc to cancel\n"
        ));
        assert!(!mcp_panel_visible(
            " Tool use (MCP)\n Do you want to proceed?\n ❯ 1. Yes\n Esc to cancel\n"
        ));
        assert!(!mcp_panel_visible(
            "The MCP server said: Esc to cancel\n────\n❯ \n────\n  ? for shortcuts\n\n\n\n\n\n"
                .replace("Esc to cancel", "hello")
                .as_str()
        ));
    }

    #[test]
    fn input_text_ignores_ghost_dialog_rows_and_placeholder() {
        let boxed = |row: &str| format!("────\n{row}\n────\n  status\n");
        assert_eq!(
            input_text(&boxed("❯ half typed")),
            Some("half typed".into())
        );
        assert_eq!(
            input_text(&boxed("❯ \x1b[2mcheck status\x1b[0m")),
            Some(String::new())
        );
        assert_eq!(input_text(&boxed("❯ Try \"edit x\"")), Some(String::new()));
        assert_eq!(input_text(DIALOG), None);
        assert_eq!(input_text(" Pick one\n❯ 1. Yes\n"), None);
    }

    #[test]
    fn own_text_is_told_apart_from_a_persons() {
        let typed = vec!["check the watcher status now".to_string()];
        assert!(is_own_text("check the watcher", &typed));
        assert!(is_own_text("[CLAUDE-WATCH] WATCHER DOWN", &typed));
        assert!(!is_own_text("check", &typed));
        assert!(!is_own_text("half a thought", &typed));
    }

    #[test]
    fn observe_counts_only_an_unchanged_uninterrupted_sighting() {
        let tmp = tempfile::tempdir().unwrap();
        let d = tmp.path();
        assert_eq!(observe(d, "%0", "input", "a", 1000), 0);
        assert_eq!(observe(d, "%0", "input", "a", 1100), 100);
        assert_eq!(observe(d, "%0", "input", "ab", 1200), 0);
        assert_eq!(
            observe(d, "%0", "input", "ab", 1200 + MARKER_GAP_SECS + 1),
            0
        );
    }
}
