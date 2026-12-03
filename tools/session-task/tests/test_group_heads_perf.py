"""_recompute_group_heads must be linear in queue size, not groups x items."""

import importlib.machinery
import importlib.util
import time
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "session-task"


def _load():
    loader = importlib.machinery.SourceFileLoader("session_task_heads", str(SRC))
    spec = importlib.util.spec_from_loader("session_task_heads", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


st = _load()


def _item(i, status, scope):
    ts = f"2026-01-01T00:00:{i % 60:02d}"
    return {
        "id": f"q-{i}", "status": status, "scope": scope,
        "group_id": None, "created_at": ts, "enqueued_at": ts, "task": "t",
    }


def _mixed():
    return [
        _item(1, "running", ["repo:a"]),
        _item(2, "pending", ["repo:a"]),
        _item(3, "pending", ["repo:b"]),
        _item(4, "blocked", ["repo:b"]),
        _item(5, "done", ["repo:c"]),
        _item(6, "pending", ["repo:d"]),
        _item(7, "wedged", ["repo:e"]),
        _item(8, "pending", ["repo:e"]),
    ]


def _old_recompute(items):
    """Reference implementation: pass the FULL item list to _group_head."""
    st._recompute_groups(items)
    by_group = {}
    for it in items:
        by_group.setdefault(it.get("group_id"), []).append(it)
    for gid, members in by_group.items():
        head = st._group_head(items, gid)
        for m in members:
            m["group_head"] = (head is not None and m["id"] == head["id"])


def test_group_heads_equivalent_to_full_scan():
    a, b = _mixed(), _mixed()
    st._recompute_group_heads(a)
    _old_recompute(b)
    assert [(i["id"], i["group_head"]) for i in a] == \
           [(i["id"], i["group_head"]) for i in b]
    assert any(i["group_head"] for i in a)


def test_group_heads_scale_with_many_terminal_groups():
    items = [_item(i, "done", [f"repo:t{i}"]) for i in range(10, 5010)]
    items += _mixed()
    start = time.monotonic()
    st._recompute_group_heads(items)
    elapsed = time.monotonic() - start
    assert elapsed < 1.5, f"recompute took {elapsed:.2f}s"
    live = {i["id"]: i["group_head"] for i in items if i["id"] in ("q-1", "q-2")}
    assert live == {"q-1": True, "q-2": False}
