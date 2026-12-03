"""Row-per-item Postgres queue backend tests.

Need a THROWAWAY database: set SESSION_TASK_TEST_PG_DSN (e.g.
postgresql://u:p@127.0.0.1:5433/session_queue_test). Skipped otherwise. Every
test works in its own schema (``?search_path=t_pgb_<n>``) which is dropped
first, so the database itself is never wiped -- but NEVER point this at the
live queue database.
"""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

TOOL = Path(__file__).resolve().parent.parent
SESSION_TASK = TOOL / "session-task"
BASE_DSN = os.environ.get("SESSION_TASK_TEST_PG_DSN")
_counter = [0]


def _skip():
    if not BASE_DSN:
        try:
            import pytest
            pytest.skip("SESSION_TASK_TEST_PG_DSN not set")
        except ImportError:
            pass
        return True
    return False


class Env:
    """One schema + one HOME per test."""

    def __init__(self):
        _counter[0] += 1
        self.schema = f"t_pgb_{os.getpid()}_{_counter[0]}"
        self.dsn = BASE_DSN + ("&" if "?" in BASE_DSN else "?") + \
            f"search_path={self.schema}"
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.cfg = self.home / ".config" / "session"
        self.cfg.mkdir(parents=True)
        self.queue_json = self.cfg / "queue.json"
        self.drop()

    def drop(self):
        sys.path.insert(0, str(TOOL))
        import pgwire
        c = pgwire.PgConnection(BASE_DSN)
        c.query(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        c.close()

    def env(self, **extra):
        e = os.environ.copy()
        for k in list(e):
            if k.startswith("SESSION_TASK_"):
                del e[k]
        e.update(HOME=str(self.home), PINGME_SESSION_TASK="0",
                 CLAUDE_EVENT_SESSION_TASK="0",
                 SESSION_TASK_QUEUE_BACKEND="postgres",
                 SESSION_TASK_PG_DSN=self.dsn, SESSION_TASK_MIRROR="sync")
        e.update(extra)
        return e

    def run(self, *argv, timeout=60, **env):
        return subprocess.run([sys.executable, str(SESSION_TASK)] + list(argv),
                              capture_output=True, text=True,
                              env=self.env(**env), timeout=timeout)

    def sql(self, q):
        sys.path.insert(0, str(TOOL))
        import pgwire
        c = pgwire.PgConnection(self.dsn)
        try:
            return c.query(q)
        finally:
            c.close()

    def seed(self, items):
        self.queue_json.write_text(json.dumps({
            "schema_version": 2, "locked_scopes": {}, "items": items}))
        r = self.run("queue", "pg-migrate")
        assert r.returncode == 0, r.stderr
        return r

    def close(self):
        self.drop()
        self.tmp.cleanup()


SEED = [
    {"id": "q-old-done", "description": "old", "scope": ["repo:s"],
     "group_id": "g-old", "group_head": False, "status": "done",
     "priority": 5, "created_at": "2026-01-01T00:00:00+00:00",
     "completed_at": "2026-01-01T01:00:00+00:00", "weird_field": {"a": [1, 2]},
     "owner": None},
    {"id": "q-seed", "description": "seed", "scope": ["repo:s"],
     "group_id": "g-s", "group_head": True, "status": "pending",
     "priority": 5, "created_at": "2026-01-02T00:00:00+00:00",
     "future_field": "kept", "pid": "not-an-int"},
]


def test_pgwire_scram_roundtrip_and_big_read():
    if _skip():
        return
    sys.path.insert(0, str(TOOL))
    import pgwire
    c = pgwire.PgConnection(BASE_DSN)
    assert c.query("SELECT 1, NULL, 'a''b'") == [("1", None, "a'b")]
    try:
        c.query("SELEC nope")
    except pgwire.PgError:
        pass
    else:
        raise AssertionError("expected PgError")
    assert c.query("SELECT 2") == [("2",)]  # connection usable after error
    # 6 MB single value: used to be quadratic (bytes += chunk)
    t = time.time()
    rows = c.query("SELECT repeat('x', 6000000)")
    assert len(rows[0][0]) == 6000000
    assert time.time() - t < 2.0
    c.close()


def test_schema_is_row_per_item_and_migrate_idempotent():
    if _skip():
        return
    e = Env()
    try:
        r = e.seed(SEED)
        assert "migrated 2 item(s)" in r.stdout, r.stdout
        assert list(e.cfg.glob("queue.json.pre-pg-migrate.*"))
        assert e.sql("SELECT count(*) FROM queue_items") == [("2",)]
        assert e.sql("SELECT max(version) FROM schema_migrations") == [("1",)]
        # typed columns carry the indexable fields
        assert e.sql("SELECT status, group_id, scope::text FROM queue_items "
                     "WHERE id='q-seed'") == [("pending", "g-s", "{repo:s}")]
        r = e.run("queue", "pg-migrate")
        assert r.returncode == 0 and "no-op" in r.stdout, r.stdout
        assert e.sql("SELECT count(*) FROM queue_items") == [("2",)]
        # indexes exist for the hot predicates
        idx = {x[0] for x in e.sql(
            "SELECT indexname FROM pg_indexes WHERE schemaname = "
            f"'{e.schema}'")}
        assert {"queue_items_live_idx", "queue_items_group_idx",
                "queue_items_status_idx", "queue_items_scope_idx"} <= idx
    finally:
        e.close()


def test_roundtrip_is_lossless_incl_odd_fields():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED)
        # mirror is rewritten by the next write; export reads the DB itself
        r = e.run("queue", "pg-export-json")
        assert r.returncode == 0, r.stderr
        doc = json.loads(e.queue_json.read_text())
        got = {i["id"]: i for i in doc["items"]}
        for want in SEED:
            assert got[want["id"]] == want, (got[want["id"]], want)
        assert [i["id"] for i in doc["items"]] == ["q-old-done", "q-seed"]
    finally:
        e.close()


def test_add_touches_only_new_row_and_appends_history():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED)
        before = dict(e.sql("SELECT id, rev FROM queue_items"))
        r = e.run("queue", "add", "pg task", "--scope", "repo:other",
                  "--json")
        assert r.returncode == 0, r.stderr
        new_id = json.loads(r.stdout)["id"]
        after = dict(e.sql("SELECT id, rev FROM queue_items"))
        assert set(after) == set(before) | {new_id}
        for k, v in before.items():
            assert after[k] == v, f"{k} was rewritten"
        assert e.sql("SELECT op, cmd FROM item_history WHERE item_id = "
                     f"'{new_id}'") == [("insert", "queue add")]
        mirror = json.loads(e.queue_json.read_text())
        assert len(mirror["items"]) == 3
        assert mirror["mirror"]["pg_version"] >= 2
    finally:
        e.close()


def test_hot_path_ops_and_terminal_dependency_resolution():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED)
        # depend on a TERMINAL row that the live-set load does not hold
        r = e.run("queue", "add", "after old", "--scope", "repo:z",
                  "--depends-on", "q-old-done", "--json")
        assert r.returncode == 0, r.stderr
        j = json.loads(r.stdout)
        assert j["ready_now"] is True and j["dep_blockers"] == [], j
        qid = j["id"]
        r = e.run("queue", "register", qid, "--pid", str(os.getpid()))
        assert r.returncode == 0, r.stderr
        r = e.run("queue", "heartbeat", qid)
        assert r.returncode == 0, r.stderr
        r = e.run("queue", "show", "q-old-done")  # terminal row by id
        assert r.returncode == 0, r.stderr
        shown = json.loads(r.stdout)
        assert shown["dependents"] == [qid], shown["dependents"]
        r = e.run("queue", "done", qid)
        assert r.returncode == 0, r.stderr
        assert e.sql(f"SELECT status FROM queue_items WHERE id = '{qid}'") \
            == [("done",)]
        ops = [x[0] for x in e.sql(
            f"SELECT op || ':' || status FROM item_history WHERE item_id = "
            f"'{qid}' ORDER BY hid")]
        assert ops == ["insert:pending", "update:running", "update:running",
                       "update:done"], ops
        r = e.run("queue", "add", "bad dep", "--scope", "repo:q",
                  "--depends-on", "q-nope")
        assert r.returncode == 1 and "unknown queue id" in r.stderr
    finally:
        e.close()


def test_id_never_collides_with_unloaded_terminal_row():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED)
        # exhaust: plant terminal rows for MANY of today's ids via the hook
        sys.path.insert(0, str(TOOL))
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader(
            "st_mod", str(SESSION_TASK))
        spec = importlib.util.spec_from_loader("st_mod", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        taken = []

        class C:
            def query(self, sql):
                taken.append(sql)
                return [("1",)] if len(taken) < 4 else []

        mod._PG_ACTIVE_CONN = C()
        nid = mod._new_id()
        assert nid.startswith("q-") and len(taken) == 4  # retried 3 times
    finally:
        e.close()


def test_unreachable_pg_fails_loud_never_empty():
    if _skip():
        return
    e = Env()
    try:
        e.queue_json.write_text('{"items":[{"id":"q-keep"}]}')
        r = e.run("queue", "list", "--json",
                  SESSION_TASK_PG_DSN="postgresql://x:y@127.0.0.1:1/z")
        assert r.returncode == 75, (r.returncode, r.stderr)
        assert "refusing" in r.stderr
        assert "q-keep" in e.queue_json.read_text()  # untouched
    finally:
        e.close()


def test_uninitialised_database_fails_loud_not_created():
    if _skip():
        return
    e = Env()
    try:
        r = e.run("queue", "add", "x", "--scope", "repo:a")
        assert r.returncode == 75, r.stderr
        assert "pg-migrate" in r.stderr
    finally:
        e.close()


def test_schema_too_new_is_refused():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED)
        e.sql("INSERT INTO schema_migrations (version, name) VALUES "
              "(99, 'from the future')")
        r = e.run("queue", "list", "--json")
        assert r.returncode == 75, (r.returncode, r.stderr)
        assert "newer" in r.stderr
        r = e.run("queue", "pg-migrate")
        assert r.returncode == 1 and "newer" in r.stderr
    finally:
        e.close()


def test_concurrent_writers_no_lost_updates_and_short_ops():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED)
        n, errs, lat = 12, [], []

        def w(i):
            t = time.time()
            r = e.run("queue", "add", f"t{i}", "--scope", f"repo:r{i}",
                      "--json")
            lat.append(time.time() - t)
            if r.returncode != 0:
                errs.append((i, r.stderr))
        ts = [threading.Thread(target=w, args=(i,)) for i in range(n)]
        [t.start() for t in ts]
        [t.join(120) for t in ts]
        assert not errs, errs
        r = e.run("queue", "list", "--json")
        ids = {i["id"] for i in json.loads(r.stdout)}
        assert len(ids) == n + 1, len(ids)  # q-seed + n adds (live set)
        assert max(lat) < 10, lat
    finally:
        e.close()


def test_kill9_mid_command_is_atomic():
    if _skip():
        return
    import random
    import signal
    e = Env()
    try:
        e.seed(SEED)
        for i in range(10):
            p = subprocess.Popen(
                [sys.executable, str(SESSION_TASK), "queue", "add", f"k{i}",
                 "--scope", f"repo:k{i}", "--json"], env=e.env(),
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(random.uniform(0, 0.2))
            p.send_signal(signal.SIGKILL)
            p.wait()
        # a killed holder must not wedge the lock (server drops the session)
        r = e.run("queue", "list", "--json", timeout=90)
        assert r.returncode == 0, r.stderr
        assert any(i["id"] == "q-seed" for i in json.loads(r.stdout))
        # every item has a history row iff it has a row (atomic txn)
        assert e.sql("SELECT count(*) FROM queue_items i WHERE NOT EXISTS "
                     "(SELECT 1 FROM item_history h WHERE h.item_id = i.id)"
                     " AND i.id <> ALL(ARRAY['q-old-done','q-seed'])") \
            == [("0",)]
    finally:
        e.close()


def test_export_json_rollback_has_no_mirror_stamp():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED)
        e.run("queue", "add", "z", "--scope", "repo:z", "--json")
        e.queue_json.write_text("stale")
        r = e.run("queue", "pg-export-json")
        assert r.returncode == 0, r.stderr
        doc = json.loads(e.queue_json.read_text())
        assert len(doc["items"]) == 3 and "mirror" not in doc
    finally:
        e.close()


def test_async_mirror_is_off_the_hot_path_and_converges():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED)
        e.queue_json.write_text("stale")
        r = e.run("queue", "add", "m", "--scope", "repo:m", "--json",
                  SESSION_TASK_MIRROR="async",
                  SESSION_TASK_MIRROR_DEBOUNCE="0.2")
        assert r.returncode == 0, r.stderr
        deadline = time.time() + 20
        while time.time() < deadline:
            txt = e.queue_json.read_text()
            if txt != "stale":
                break
            time.sleep(0.1)
        doc = json.loads(e.queue_json.read_text())
        assert len(doc["items"]) == 3, doc
    finally:
        e.close()


def test_legacy_depends_on_field_survives_in_extra():
    if _skip():
        return
    e = Env()
    try:
        e.seed(SEED + [{"id": "q-legacy", "description": "l",
                        "scope": ["repo:l"], "group_id": "g-l",
                        "status": "pending", "priority": 5,
                        "depends_on": ["q-old-done"]}])
        r = e.run("queue", "show", "q-old-done")
        assert json.loads(r.stdout)["dependents"] == ["q-legacy"]
    finally:
        e.close()
