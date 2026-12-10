#!/usr/bin/env python3
"""merge-train repos: `repo:<r>` scope is rewritten at add-time to a per-item
`worktree:<r>/<qid>` token so parallel agents never serialize on the repo.

Run:
    uv run --python 3.11 --with pytest \
        pytest tools/session-task/tests/test_queue_train_worktree_scope.py -v
"""
import json
import os
import subprocess
import sys
from pathlib import Path

SESSION_TASK = Path(__file__).resolve().parent.parent / "session-task"


def _env(tmp):
    env = dict(os.environ)
    env["HOME"] = str(tmp)
    env.pop("SESSION_TASK_REPOS_DIR", None)
    env.pop("SESSION_TASK_NO_TRAIN_WORKTREE_SCOPE", None)
    Path(tmp, ".config/session").mkdir(parents=True, exist_ok=True)
    wf = Path(tmp, "repos/trainrepo/.gitea/workflows")
    wf.mkdir(parents=True)
    (wf / "merge-train.yml").write_text("name: merge-train\n")
    Path(tmp, "repos/plainrepo").mkdir(parents=True)
    return env


def _add(env, scope):
    r = subprocess.run(
        [sys.executable, str(SESSION_TASK), "queue", "add", "t", "--summary",
         "t", "--json", "--scope", scope],
        capture_output=True, text=True, env=env, timeout=30)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout), r.stderr


def test_train_repo_scopes_do_not_serialize(tmp_path):
    env = _env(tmp_path)
    a, err = _add(env, "repo:trainrepo")
    assert a["scope"] == [f"worktree:trainrepo/{a['id']}"]
    assert "rewritten" in err
    # register a so it is RUNNING, then add b: must still be ready
    r = subprocess.run([sys.executable, str(SESSION_TASK), "queue",
                        "register", a["id"]], capture_output=True, text=True,
                       env=env, timeout=30)
    b, _ = _add(env, "repo:trainrepo")
    assert a["ready_now"] and b["ready_now"]
    assert a["group_id"] != b["group_id"]
    assert b["scope"] == [f"worktree:trainrepo/{b['id']}"]


def test_train_prefix_token_rewritten(tmp_path):
    env = _env(tmp_path)
    a, _ = _add(env, "train:trainrepo/topic")
    assert a["scope"] == [f"worktree:trainrepo/{a['id']}"]


def test_non_train_repo_still_serializes(tmp_path):
    env = _env(tmp_path)
    a, _ = _add(env, "repo:plainrepo")
    assert a["scope"] == ["repo:plainrepo"]
    subprocess.run([sys.executable, str(SESSION_TASK), "queue", "register",
                    a["id"]], capture_output=True, text=True, env=env,
                   timeout=30)
    b, _ = _add(env, "repo:plainrepo")
    assert a["ready_now"] and not b["ready_now"]
    assert b["serialized_after"] == [a["id"]]


def test_opt_out_env(tmp_path):
    env = _env(tmp_path)
    env["SESSION_TASK_NO_TRAIN_WORKTREE_SCOPE"] = "1"
    a, _ = _add(env, "repo:trainrepo")
    assert a["scope"] == ["repo:trainrepo"]


def test_orig_scope_recorded(tmp_path):
    env = _env(tmp_path)
    a, _ = _add(env, "repo:trainrepo")
    r = subprocess.run([sys.executable, str(SESSION_TASK), "queue", "show",
                        a["id"]], capture_output=True, text=True,
                       env=env, timeout=30)
    assert "orig_scope" in r.stdout and "repo:trainrepo" in r.stdout, r.stdout + r.stderr
