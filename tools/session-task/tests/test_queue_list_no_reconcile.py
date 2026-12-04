"""`queue list --no-reconcile`: read-only listing for hook/evaluator paths.
A hostjob row whose runner reports terminal is healed (written) by plain
`queue list`; with --no-reconcile the store must stay byte-identical."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SESSION_TASK = Path(__file__).resolve().parent.parent / "session-task"


def _run(home, *argv):
    e = os.environ.copy()
    for k in list(e):
        if k.startswith("SESSION_TASK_"):
            del e[k]
    e.update(HOME=str(home), PINGME_SESSION_TASK="0",
             CLAUDE_EVENT_SESSION_TASK="0")
    return subprocess.run([sys.executable, str(SESSION_TASK), "queue", *argv],
                          capture_output=True, text=True, env=e, timeout=60)


def test_no_reconcile_lists_and_does_not_write():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / ".config" / "session"
        cfg.mkdir(parents=True)
        qf = cfg / "queue.json"
        qf.write_text(json.dumps({
            "schema_version": 2, "locked_scopes": {}, "items": [
                {"id": "q-w", "description": "d", "scope": ["repo:x"],
                 "group_id": "g", "group_head": True, "status": "waiting",
                 "priority": 5, "created_at": "2026-01-01T00:00:00+00:00",
                 "pending_completion": {"agent_id": "a"}}]}))
        before = qf.read_bytes()
        r = _run(tmp, "list", "--json", "--no-reconcile", "--ci")
        assert r.returncode == 0, r.stderr
        items = json.loads(r.stdout)
        assert [i["id"] for i in items] == ["q-w"]
        assert items[0]["pending_completion"] == {"agent_id": "a"}
        assert qf.read_bytes() == before
