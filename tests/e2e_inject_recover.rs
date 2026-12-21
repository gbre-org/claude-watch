//! E2e: `claude-watch inject` against a pane wedged by a leftover `/mcp` panel
//! or by residue on the input line must recover and deliver, not refuse.
//!
//! A real tmux pane runs a small fake TUI (input box, optional `/mcp` detail
//! dialog) and the built binary is run against it. Each fixture has its OWN
//! tmux server (private `TMUX_TMPDIR`, `$TMUX` unset), so neither the test nor
//! the binary can see, type into or kill a pane of the session running it.

use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::{Duration, Instant};

static TEST_COUNTER: AtomicU32 = AtomicU32::new(0);

/// argv: result file, initial input line, menu ("1"/"0").
const FAKE_TUI: &str = r#"
import os, sys, tty
out, line, menu = sys.argv[1], sys.argv[2], sys.argv[3] == "1"
def log(s):
    with open(out, "a") as f:
        f.write(s + "\n")
def draw():
    w = sys.stdout.write
    w("\x1b[2J\x1b[H")
    if menu:
        w("  Some-server MCP Server\r\n\r\n  Status: failed\r\n")
        w("  Couldn't reconnect to some-server\r\n\r\n")
        w("  \u276f Reconnect\r\n    Disable in this project\r\n    Back\r\n\r\n")
        w("  Enter to select \u00b7 Esc to go back\r\n")
    else:
        rule = "\u2500" * 40
        w(rule + "\r\n\u276f " + line + "\x1b7\r\n" + rule + "\r\n")
        w("  -- INSERT -- ? for shortcuts\r\n\x1b8")
    sys.stdout.flush()
fd = sys.stdin.fileno()
tty.setraw(fd)
draw()
buf = b""
while True:
    buf += os.read(fd, 1024)
    text = buf.decode(errors="ignore")
    buf = b""
    i = 0
    while i < len(text):
        c = text[i]
        i += 1
        if c == "\x1b":
            if menu:
                log("key:Escape"); menu = False
        elif menu:
            log("menu-key:%r" % c)
        elif c == "\r":
            log("submit:" + line); line = ""
        elif c == "\x15":
            line = ""
        elif c == "\x7f":
            line = line[:-1]
        elif c >= " ":
            line += c
    draw()
"#;

/// A command that can only reach the tmux server under `dir`. The inherited
/// pane variables are removed so nothing can name the caller's own pane.
fn isolated(program: &str, dir: &Path) -> Command {
    let mut cmd = Command::new(program);
    cmd.env("TMUX_TMPDIR", dir)
        .env_remove("TMUX")
        .env_remove("TMUX_PANE")
        .env_remove("CLAUDE_WATCH_PANE")
        .env_remove("CW_WATCHER_HEALTH_PANE");
    cmd
}

struct Fixture {
    session: String,
    dir: PathBuf,
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = isolated("tmux", &self.dir).args(["kill-server"]).output();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

impl Fixture {
    fn start(line: &str, menu: bool) -> Option<Self> {
        for (cmd, arg) in [("tmux", "-V"), ("python3", "--version")] {
            if Command::new(cmd).arg(arg).output().is_err() {
                eprintln!("skipping: {cmd} not available");
                return None;
            }
        }
        let n = TEST_COUNTER.fetch_add(1, Ordering::SeqCst);
        let session = format!("cw-recover-{}-{}", std::process::id(), n);
        let dir = std::env::temp_dir().join(&session);
        std::fs::create_dir_all(dir.join("events")).unwrap();
        std::fs::write(dir.join("tui.py"), FAKE_TUI).unwrap();
        let shell = format!(
            "python3 '{}' '{}' '{}' {}",
            dir.join("tui.py").display(),
            dir.join("result").display(),
            line,
            if menu { 1 } else { 0 }
        );
        let ok = isolated("tmux", &dir)
            .args([
                "-f",
                "/dev/null",
                "new-session",
                "-d",
                "-s",
                &session,
                "-x",
                "100",
                "-y",
                "30",
            ])
            .arg(shell)
            .status()
            .map(|s| s.success())
            .unwrap_or(false);
        if !ok {
            eprintln!("skipping: could not start tmux session");
            return None;
        }
        let fx = Fixture { session, dir };
        let start = Instant::now();
        while !fx.screen().contains('\u{276f}') && start.elapsed() < Duration::from_secs(10) {
            std::thread::sleep(Duration::from_millis(100));
        }
        Some(fx)
    }

    fn screen(&self) -> String {
        let out = isolated("tmux", &self.dir)
            .args(["capture-pane", "-p", "-t", &format!("{}:0.0", self.session)])
            .output()
            .unwrap();
        String::from_utf8_lossy(&out.stdout).into_owned()
    }

    fn inject(&self, text: &str, input_idle_secs: &str) -> i32 {
        // Guard: the binary must only ever see this fixture's private server.
        let sessions = isolated("tmux", &self.dir)
            .args(["list-sessions", "-F", "#S"])
            .output()
            .unwrap();
        assert_eq!(
            String::from_utf8_lossy(&sessions.stdout).trim(),
            self.session,
            "tmux is not isolated; refusing to run inject"
        );
        isolated(env!("CARGO_BIN_EXE_claude-watch"), &self.dir)
            .args([
                "inject",
                "--pane",
                &format!("{}:0.0", self.session),
                "--submit",
                text,
            ])
            .env("HOME", &self.dir)
            // Never contend on (or hold) the live session's inject lock.
            .env("CW_INJECT_LOCK", self.dir.join("inject.lock"))
            .env("CLAUDE_EVENT_QUEUE", self.dir.join("events"))
            .env("CLAUDE_WATCH_RECOVER_DIR", self.dir.join("recover"))
            .env("CLAUDE_WATCH_RECOVER_MENU_IDLE_SECS", "0")
            .env("CLAUDE_WATCH_RECOVER_INPUT_IDLE_SECS", input_idle_secs)
            .status()
            .unwrap()
            .code()
            .unwrap_or(-1)
    }

    fn result(&self) -> String {
        std::fs::read_to_string(self.dir.join("result")).unwrap_or_default()
    }

    fn events(&self) -> String {
        std::fs::read_dir(self.dir.join("events"))
            .unwrap()
            .filter_map(|e| std::fs::read_to_string(e.ok()?.path()).ok())
            .collect()
    }
}

const PAYLOAD: &str = "watchers are down, restart them";

#[test]
fn open_mcp_menu_is_closed_and_the_inject_delivered() {
    let Some(fx) = Fixture::start("", true) else {
        return;
    };
    assert_eq!(fx.inject(PAYLOAD, "600"), 0, "screen:\n{}", fx.screen());
    let log = fx.result();
    assert!(log.contains("key:Escape"), "{log}");
    assert!(log.contains(&format!("submit:{PAYLOAD}\n")), "{log}");
    assert!(!log.contains("menu-key:"), "typed into the menu: {log}");
    assert!(fx.events().contains("claude-watch-pane-recovery"));
}

#[test]
fn idle_residue_is_cleared_and_the_inject_retried() {
    let Some(fx) = Fixture::start("check the old status", false) else {
        return;
    };
    assert_eq!(fx.inject(PAYLOAD, "0"), 0, "screen:\n{}", fx.screen());
    assert!(
        fx.result().contains(&format!("submit:{PAYLOAD}\n")),
        "{}",
        fx.result()
    );
    assert!(fx.events().contains("check the old status"));
}

#[test]
fn fresh_human_text_is_never_eaten() {
    let Some(fx) = Fixture::start("half a thought", false) else {
        return;
    };
    assert_eq!(fx.inject(PAYLOAD, "600"), 4, "screen:\n{}", fx.screen());
    assert!(fx.screen().contains("half a thought"), "{}", fx.screen());
    assert!(!fx.result().contains("submit:"), "{}", fx.result());
}
