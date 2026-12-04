"""`queue history-prune`: Postgres item_history retention.

PG-backed cases need a throwaway DB (SESSION_TASK_TEST_PG_DSN, see
test_queue_pg_backend.py); the JSON-backend + arg cases always run."""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_queue_pg_backend import Env, SEED, _skip, SESSION_TASK  # noqa: E402


def test_json_backend_is_noop():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path(tmp) / ".config" / "session"
        cfg.mkdir(parents=True)
        (cfg / "queue.json").write_text(
            json.dumps({"schema_version": 2, "locked_scopes": {}, "items": []}))
        e = os.environ.copy()
        for k in list(e):
            if k.startswith("SESSION_TASK_"):
                del e[k]
        e.update(HOME=tmp, PINGME_SESSION_TASK="0", CLAUDE_EVENT_SESSION_TASK="0")
        r = subprocess.run([sys.executable, str(SESSION_TASK), "queue",
                            "history-prune", "--older-than", "90d"],
                           capture_output=True, text=True, env=e, timeout=60)
        assert r.returncode == 0, r.stderr
        assert "nothing to prune" in r.stdout
        r = subprocess.run([sys.executable, str(SESSION_TASK), "queue",
                            "history-prune", "--older-than", "bogus"],
                           capture_output=True, text=True, env=e, timeout=60)
        assert r.returncode == 1


def test_pg_prune_dry_run_delete_idempotent_keeps_live_latest():
    if _skip():
        return
    t = Env()
    try:
        t.seed(SEED)
        # age every history row 200 days; add extra rows so we can see what
        # survives: an old + a recent row for the live item, an orphan.
        t.sql("UPDATE item_history SET at = now() - interval '200 days'")
        t.sql("INSERT INTO item_history (item_id, op, doc, at) VALUES "
              "('q-seed','x','{}', now() - interval '199 days'),"
              "('q-seed','x','{}', now() - interval '1 day'),"
              "('q-gone','x','{}', now() - interval '300 days')")
        before = int(t.sql("SELECT count(*) FROM item_history")[0][0])
        live_ids = {i for (i,) in t.sql(
            "SELECT DISTINCT h.item_id FROM item_history h "
            "JOIN queue_items q ON q.id = h.item_id")}
        assert "q-seed" in live_ids

        r = t.run("queue", "history-prune", "--older-than", "90d", "--dry-run",
                  "--json")
        assert r.returncode == 0, r.stderr
        j = json.loads(r.stdout)
        assert j["dry_run"] and j["deleted"] == 0 and j["eligible"] > 0
        assert int(t.sql("SELECT count(*) FROM item_history")[0][0]) == before

        r = t.run("queue", "history-prune", "--older-than", "90d", "--batch",
                  "2", "--json")
        assert r.returncode == 0, r.stderr
        j = json.loads(r.stdout)
        assert j["deleted"] == j["eligible"] > 0
        left = t.sql("SELECT item_id, op FROM item_history")
        assert ("q-gone", "x") not in left          # orphan history gone
        assert ("q-seed", "x") in left              # recent live row kept
        for iid in live_ids:                        # newest row per live item
            assert any(i == iid for i, _ in left), iid

        r = t.run("queue", "history-prune", "--older-than", "90d", "--json")
        assert json.loads(r.stdout)["deleted"] == 0  # idempotent
    finally:
        t.close()
