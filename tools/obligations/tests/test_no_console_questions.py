#!/usr/bin/env python3
"""The baked ``no-console-questions`` row denies AskUserQuestion unconditionally.

Runs the real ``obligations-init`` + ``obligations`` CLIs against a tempdir
HOME. Even with a fresh operator-presence file present, the call stays denied
(no presence exemption), and the seed is idempotent.

Run::

    uv run --python 3.11 --with pytest \\
        pytest tools/obligations/tests/test_no_console_questions.py -v
"""
import json
import os
import subprocess
import sys
from pathlib import Path

OBLIGATIONS_DIR = Path(__file__).resolve().parent.parent
OBLIGATIONS_INIT = OBLIGATIONS_DIR / "obligations-init"
OBLIGATIONS = OBLIGATIONS_DIR / "obligations"


def _env(tmp_path):
    env = os.environ.copy()
    env["HOME"] = str(tmp_path)
    env["CLAUDE_OBLIGATIONS_MANIFEST_DIR"] = str(tmp_path / "none")
    env["PATH"] = str(OBLIGATIONS_DIR) + os.pathsep + env.get("PATH", "")
    return env


def _seed(env):
    r = subprocess.run(
        [sys.executable, str(OBLIGATIONS_INIT), "--only", "no_console_questions"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    assert r.returncode == 0, r.stderr


def _check(env, tool):
    r = subprocess.run(
        [sys.executable, str(OBLIGATIONS), "check", "--tool", tool,
         "--agent-type", "repl_main_thread", "--json"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    return r.returncode, r.stdout + r.stderr


def test_always_denied_even_with_presence_file(tmp_path):
    env = _env(tmp_path)
    _seed(env)
    # Operator-present carrier files must not exempt the call.
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "operator-present").write_text("now")
    rc, out = _check(env, "AskUserQuestion")
    assert rc != 0, out
    assert "Console questions are banned" in out
    assert "botchat-send" in out


def test_other_tools_unaffected(tmp_path):
    env = _env(tmp_path)
    _seed(env)
    rc, out = _check(env, "Read")
    assert rc == 0, out


def test_seed_is_idempotent(tmp_path):
    env = _env(tmp_path)
    _seed(env)
    _seed(env)
    r = subprocess.run(
        [sys.executable, str(OBLIGATIONS), "list", "--json"],
        capture_output=True, text=True, env=env, timeout=30,
    )
    rows = json.loads(r.stdout)["obligations"]
    ours = [o for o in rows if "no-console-questions" in str(o.get("deny_message"))]
    assert len(ours) == 1
