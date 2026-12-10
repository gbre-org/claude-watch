#!/usr/bin/env python3
"""Waiting items split into Blocked / Waiting on others / Scheduled.

Only waits on our own pipeline (workload/ci/train/hostjob/pr, status
`blocked`, unacked agent completion) are "blocked" and feed the header
blocked count. `reply:*` and unknown events are "external"; far-future
deadlines and recheck/release events are "scheduled". An explicit
`wait_class` field overrides the heuristic. Run::

    python3 queue-minisite/test_wait_class.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _item(item_id: str, status: str, **extra) -> dict:
    d = {
        "id": item_id, "summary": f"summary {item_id}", "description": "",
        "scope": [], "status": status, "priority": 5,
        "created_by": "main-loop", "created_at": "2026-06-01T00:00:00+00:00",
    }
    d.update(extra)
    return d


def _wait(item_id, kind, ref, days=0.1, **extra):
    dl = (datetime.now(timezone.utc) + timedelta(days=days)).isoformat()
    return _item(item_id, "waiting", waiting_at="2026-06-02T00:00:00+00:00",
                 wait_on={"kind": kind, "ref": ref}, wait_deadline=dl, **extra)


class WaitClassTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="qmin-waitclass-")
        cls.queue_actual = Path(cls.tmp) / ".config/session/queue.json"
        os.environ["QUEUE_JSON"] = str(cls.queue_actual)
        os.environ["AGENT_STATE_JSON"] = str(Path(cls.tmp) / "no-agents.json")
        os.environ["AGENTS_JSONL_ROOT"] = str(Path(cls.tmp) / "no-jsonl")
        os.environ["QUEUE_LOG_ARCHIVE_DIR"] = str(Path(cls.tmp) / "no-archive")
        os.environ["WORKLOAD_LOG_DIR"] = str(Path(cls.tmp) / "no-workloads")
        sys.path.insert(0, str(HERE))
        for mod in list(sys.modules):
            if mod in ("app", "claude_agents"):
                del sys.modules[mod]
        import app as appmod  # noqa: E402

        cls.appmod = appmod
        cls.client = appmod.app.test_client()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _write(self, items):
        self.queue_actual.parent.mkdir(parents=True, exist_ok=True)
        self.queue_actual.write_text(json.dumps(
            {"schema_version": 3, "items": items, "locked_scopes": {}}))
        self.appmod._cache.fetched_at = 0.0

    def _cls(self, item):
        return self.appmod._wait_class(item)

    def test_classifier_kinds(self):
        for kind, ref in (("workload", "w"), ("ci", "r@abc"), ("train", "t"),
                          ("hostjob", "h"), ("pr", "https://h/o/r/pull/1")):
            self.assertEqual(self._cls(_wait("q", kind, ref)), "blocked", kind)
        self.assertEqual(self._cls(_wait("q", "reply", "botchat:1")), "external")
        self.assertEqual(self._cls(_item("q", "blocked")), "blocked")

    def test_classifier_events(self):
        self.assertEqual(self._cls(_wait("q", "event", "apple-review")), "external")
        self.assertEqual(self._cls(_wait("q", "event", "train-landed")), "blocked")
        self.assertEqual(
            self._cls(_wait("q", "event", "devils-4k-release")), "scheduled")
        self.assertEqual(
            self._cls(_wait("q", "event", "recheck-2027-04-20")), "scheduled")

    def test_far_deadline_is_scheduled(self):
        self.assertEqual(self._cls(_wait("q", "event", "x", days=30)), "scheduled")
        self.assertEqual(self._cls(_wait("q", "workload", "w", days=30)), "scheduled")
        self.assertEqual(self._cls(_wait("q", "workload", "w", days=1)), "blocked")

    def test_coordinator_is_blocked(self):
        it = _wait("q", "coordinator", "ack", days=30)
        self.assertEqual(self._cls(it), "blocked")

    def test_explicit_class_overrides(self):
        self.assertEqual(
            self._cls(_wait("q", "workload", "w", wait_class="external")), "external")
        self.assertEqual(
            self._cls(_wait("q", "reply", "b:1", wait_class="blocked")), "blocked")
        # Junk value falls back to the heuristic.
        self.assertEqual(
            self._cls(_wait("q", "reply", "b:1", wait_class="nonsense")), "external")

    def test_payload_sections_totals_and_cards(self):
        self._write([
            _wait("q-own", "workload", "label"),
            _item("q-hard", "blocked", block_reason="human"),
            _wait("q-ext", "reply", "botchat:9", wait_note="asked Andrew"),
            _wait("q-sch", "event", "devils-4k-release", days=130,
                  wait_note="check 2027-04-20"),
        ])
        p = self.client.get("/api/queue").get_json()
        self.assertEqual(sorted(i["id"] for i in p["blocked"]), ["q-hard", "q-own"])
        self.assertEqual([i["id"] for i in p["external"]], ["q-ext"])
        self.assertEqual([i["id"] for i in p["scheduled"]], ["q-sch"])
        self.assertEqual(p["totals"]["blocked"], 2)
        self.assertEqual(p["totals"]["external"], 1)
        self.assertEqual(p["totals"]["scheduled"], 1)
        ext = p["external"][0]
        self.assertEqual(ext["wait_ref"], "reply:botchat:9")
        self.assertEqual(ext["wait_note"], "asked Andrew")
        html = self.client.get("/").get_data(as_text=True)
        self.assertIn('id="section-external"', html)
        self.assertIn('id="section-scheduled"', html)
        self.assertIn("Waiting on others", html)
        self.assertIn("reply:botchat:9", html)
        self.assertIn("devils-4k-release", html)
        # Header: red blocked pill counts only our own work.
        self.assertIn("2 blocked", html)

    def test_no_external_means_no_sections(self):
        self._write([_wait("q-own", "ci", "r@abc")])
        html = self.client.get("/").get_data(as_text=True)
        self.assertNotIn('id="section-external"', html)
        self.assertNotIn('id="section-scheduled"', html)


if __name__ == "__main__":
    unittest.main()
