"""delegate_task control of QUEUED children (background pool full): list / steer / stop / edit.

A queued call's children are built (stable ``sa-<i>-<hex>`` ids) but not running. These tests drive the real
dispatch path (``delegate_task`` -> ``_dispatch_background`` -> async registry queue -> promotion -> ``run_child``)
with a pool of one slot; only child construction and the child's run are stubbed. The stubbed run records the goal
it was started with, which is exactly the child's first user message (``_ChildRun.await_child`` sends ``goal``).
"""

import json
import threading
import time
from unittest.mock import MagicMock

import pytest

from tools import async_delegation as ad
from tools import delegate_tool_queue_control as qc
from tools import delegate_tool_registry as reg
from tools.process_registry import process_registry


@pytest.fixture(autouse=True)
def _clean_state():
    def reset():
        ad._reset_for_tests()
        qc._reset_for_tests()
        with reg._active_subagents_lock:
            reg._active_subagents.clear()
            reg._recent_subagents.clear()
        while not process_registry.completion_queue.empty():
            process_registry.completion_queue.get_nowait()
    reset()
    yield
    deadline = time.monotonic() + 2.0
    while ad.active_count() and time.monotonic() < deadline:
        time.sleep(0.02)
    reset()


def _drain_for(delegation_id, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process_registry.completion_queue.empty():
            time.sleep(0.02)
            continue
        evt = process_registry.completion_queue.get_nowait()
        if evt.get("delegation_id") == delegation_id and not evt.get("task_failure_notice"):
            return evt
    return None


def _wait_until(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


class _Child:
    """Plain stand-in for a built child AIAgent (string id, rebuildable brief, close tracking)."""

    _n = 0

    def __init__(self, goal, context):
        _Child._n += 1
        self._subagent_id = f"sa-0-{_Child._n:08x}"
        self._delegate_role = "leaf"
        self._delegate_prompt_args = {"workspace_path": None, "role": "leaf", "max_spawn_depth": 2, "child_depth": 1}
        from tools.delegate_tool_progress import _build_child_system_prompt
        self.ephemeral_system_prompt = _build_child_system_prompt(goal, context, **self._delegate_prompt_args)
        self.model = "m"
        self.closed = False

    def close(self):
        self.closed = True

    def steer(self, text):
        return True


@pytest.fixture
def env(monkeypatch):
    """One-slot pool; children block on ``gates[goal]`` (default: a shared gate) and log their first prompt."""
    import tools.delegate_tool as dt
    import tools.delegate_tool_config as dcfg

    parent = MagicMock()
    parent._delegate_depth = 0
    parent.session_id = "sess-owner"
    parent._interrupt_requested = False
    parent._active_children = []
    parent._active_children_lock = None
    started: list[str] = []
    children: dict[str, _Child] = {}
    gate = threading.Event()

    def build(**kw):
        child = _Child(kw["goal"], kw.get("context"))
        children[kw["goal"]] = child
        return child

    def run_child(task_index, goal, child=None, parent_agent=None, **kw):
        started.append(goal)
        reg._register_subagent({  # what the real _run_single_child does first
            "subagent_id": child._subagent_id, "goal": goal, "started_at": time.time(), "status": "running",
            "agent": child, "owner_agent_session_id": "sess-owner"})
        try:
            gate.wait(timeout=30)
        finally:
            reg._unregister_subagent(child._subagent_id, agent=child)
        return {"task_index": task_index, "status": "completed", "summary": f"done: {goal}", "api_calls": 1,
                "duration_seconds": 0.1, "model": "m", "exit_reason": "completed"}

    creds = {"model": "m", "provider": None, "base_url": None, "api_key": None, "api_mode": None,
             "command": None, "args": None}
    monkeypatch.setattr(dt, "_build_child_agent", build)
    monkeypatch.setattr(dt, "_run_single_child", run_child)
    monkeypatch.setattr(dt, "_resolve_delegation_credentials", lambda *a, **k: creds)
    monkeypatch.setattr(dcfg, "_get_max_async_children", lambda: 1)
    monkeypatch.setattr(dt, "_get_max_async_children", lambda: 1, raising=False)

    def call(**kw):
        return json.loads(dt.delegate_task(parent_agent=parent, **kw))

    def spawn(goal, **kw):
        return call(goal=goal, background=True, **kw)

    return {"call": call, "spawn": spawn, "started": started, "children": children, "gate": gate, "parent": parent}


def _queued(env, goal="queued job", **kw):
    first = env["spawn"]("running job")
    assert _wait_until(lambda: env["started"] == ["running job"])
    out = env["spawn"](goal, **kw)
    assert out.get("queued") is True, out
    return first, out


def test_list_shows_queued_children_with_position_goal_and_ids(env):
    first, out = _queued(env)
    sid = out["subagent_ids"][0]
    listed = env["call"](action="list")
    by_id = {e["subagent_id"]: e for e in listed["subagents"]}
    assert set(by_id) == {first["subagent_ids"][0], sid}
    q = by_id[sid]
    assert q["status"] == "queued" and q["queue_position"] == 1 and q["goal"] == "queued job"
    assert q["delegation_id"] == out["delegation_id"] and q["queued_at"].endswith("UTC") and q["queued_seconds"] >= 0
    assert by_id[first["subagent_ids"][0]]["status"] == "running"

    # The id is stable from queued to running: the same id is listed as running once a slot frees.
    env["gate"].set()
    assert _drain_for(first["delegation_id"])["status"] == "completed"
    assert _drain_for(out["delegation_id"])["status"] == "completed"
    assert "queued job" in env["started"]


def test_steer_on_queued_child_goes_on_top_of_its_first_prompt_in_order(env):
    _first, out = _queued(env, goal="send the legal email")
    sid = out["subagent_ids"][0]
    r1 = env["call"](action="steer", subagent_id=sid, message="cc the judge")
    r2 = env["call"](action="steer", subagent_id=sid, message="mark it urgent")
    assert r1["status"] == r2["status"] == "queued_note_saved" and r2["pending_steer_notes"] == 2
    listed = {e["subagent_id"]: e for e in env["call"](action="list")["subagents"]}
    assert listed[sid]["pending_steer_notes"] == ["cc the judge", "mark it urgent"]

    env["gate"].set()
    assert _drain_for(out["delegation_id"]) is not None
    prompt = env["started"][1]
    assert prompt.startswith("[LATER INSTRUCTIONS FROM YOUR PARENT")
    assert "these instructions win" in prompt  # the notes beat the brief
    assert prompt.index("cc the judge") < prompt.index("mark it urgent") < prompt.index("[ORIGINAL BRIEF]")
    assert prompt.rstrip().endswith("send the legal email")


def test_stop_on_queued_child_never_starts_it_and_delivers_cancelled_now(env):
    first, out = _queued(env, goal="redundant photo recount")
    sid = out["subagent_ids"][0]
    res = env["call"](action="stop", subagent_id=sid)
    assert res["status"] == "cancelled"
    # Delivered while the pool is STILL full: nothing waits for a slot to learn it was cancelled.
    evt = _drain_for(out["delegation_id"], timeout=5)
    assert evt is not None and evt["status"] == "cancelled"
    assert evt["results"][0]["status"] == "cancelled" and "never started" in evt["results"][0]["error"]
    assert env["children"]["redundant photo recount"].closed is True
    assert all(e["subagent_id"] != sid for e in env["call"](action="list")["subagents"])

    env["gate"].set()
    assert _drain_for(first["delegation_id"])["status"] == "completed"
    # The freed slot promotes queued units inside that finalize; the cancelled unit was already settled.
    assert ad.active_count() == 0 or _wait_until(lambda: ad.active_count() == 0)
    assert "redundant photo recount" not in env["started"]


def test_stop_one_of_a_queued_batch_runs_the_rest_and_reports_the_cancelled_entry(env):
    env["spawn"]("running job")
    assert _wait_until(lambda: env["started"] == ["running job"])
    out = env["call"](tasks=[{"goal": "keep this task"}, {"goal": "drop this task"}], background=True)
    assert out.get("queued") is True, {k: out.get(k) for k in ("status", "error", "note")}
    drop_sid = env["children"]["drop this task"]._subagent_id
    assert env["call"](action="stop", subagent_id=drop_sid)["status"] == "cancelled"
    env["gate"].set()
    evt = _drain_for(out["delegation_id"])
    statuses = {r["task_index"]: r["status"] for r in evt["results"]}
    assert statuses == {0: "completed", 1: "cancelled"}
    assert "drop this task" not in env["started"] and "keep this task" in env["started"]


def test_edit_replaces_the_goal_and_context_the_queued_child_starts_with(env):
    _first, out = _queued(env, goal="old goal", context="old background")
    sid = out["subagent_ids"][0]
    res = env["call"](action="edit", subagent_id=sid, new_goal="new goal", new_context="new background")
    assert res["status"] == "edited" and res["changed"] == ["goal", "context"]
    child = env["children"]["old goal"]
    assert "new background" in child.ephemeral_system_prompt and "old background" not in child.ephemeral_system_prompt
    listed = {e["subagent_id"]: e for e in env["call"](action="list")["subagents"]}
    assert listed[sid]["goal"] == "new goal"

    env["gate"].set()
    evt = _drain_for(out["delegation_id"])
    assert env["started"][1] == "new goal"
    assert evt["goals"] == ["new goal"]


def test_edit_and_steer_errors_name_the_real_state(env):
    first, out = _queued(env)
    running_sid, queued_sid = first["subagent_ids"][0], out["subagent_ids"][0]

    err = env["call"](action="edit", subagent_id=running_sid, new_goal="x")
    assert "is running" in err["error"] and "action='steer'" in err["error"]
    assert "needs 'new_goal'" in env["call"](action="edit", subagent_id=queued_sid)["error"]

    env["call"](action="stop", subagent_id=queued_sid)
    for action in ("steer", "stop", "edit"):
        err = env["call"](action=action, subagent_id=queued_sid, message="m", new_goal="g")
        assert "was cancelled at" in err["error"] and "UTC" in err["error"], action

    env["gate"].set()
    assert _drain_for(first["delegation_id"]) is not None
    assert _wait_until(lambda: running_sid in reg._recent_subagents)
    for action in ("steer", "stop", "edit"):
        err = env["call"](action=action, subagent_id=running_sid, message="m", new_goal="g")
        assert "finished at" in err["error"] and "UTC" in err["error"], action

    assert "No live subagent 'sa-9-nope' (running or queued)" in env["call"](action="steer", subagent_id="sa-9-nope", message="m")["error"]
