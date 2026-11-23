"""Control of QUEUED delegate_task children: list / steer / stop / edit before a pool slot frees.

A background call that finds ``delegation.max_concurrent_children`` busy is admitted QUEUED
(``async_delegation._dispatch_admitted``): its children are built (each already has its stable
``sa-<i>-<hex>`` id) but none runs until ``_promote_queued`` starts the unit. The live registry
(``delegate_tool_registry._active_subagents``) only learns a child when ``_run_single_child`` starts it, so
without this module a queued id was invisible to ``action='list'`` and refused by steer/stop.

Lifecycle of one entry: ``register_unit`` (before admission, so a unit promoted at once can never miss it) →
optional ``steer`` notes / ``edit`` of goal+context / ``stop`` → ``claim_start`` on the worker thread right before
the child would run. The claim is the only exit from ``queued`` and holds the same lock as every mutation, so a
note or edit is either in the first prompt or refused with the real state, never silently lost. A cancelled
child is never run: the claim returns a ``cancelled`` result entry and the unit completes normally, so the
parent always receives a completion. Process-local like the async registry it mirrors (a restart abandons
queued units through ``recover_abandoned_delegations``; notes go with them)."""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Optional

from tools.registry import tool_error

_lock = threading.Lock()
# subagent_id -> queued entry (see ``register_unit``)
_queued: dict[str, dict[str, Any]] = {}
# subagent_id -> {"state": "started"|"cancelled", "at": ts, ...}: why an id left the queue (bounded FIFO) so a late
# control call names the real state instead of "no live subagent".
_closed: dict[str, dict[str, Any]] = {}
_CLOSED_CAP = 400

_NOTES_HEADER = (
    "[LATER INSTRUCTIONS FROM YOUR PARENT: sent while this task waited in the queue, AFTER the brief below was "
    "written. Where they conflict with the brief, these instructions win.]"
)


def _fmt_ts(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(ts)) if isinstance(ts, (int, float)) else "an unknown time"


def _close_locked(sid: str, state: str, **extra: Any) -> None:
    _closed[sid] = {"state": state, "at": time.time(), **extra}
    while len(_closed) > _CLOSED_CAP:
        _closed.pop(next(iter(_closed)), None)


def register_unit(unit_id: str, children: list[tuple], parent_agent: Any) -> list[str]:
    """Record every child of one background unit as queued, BEFORE the unit is handed to the async registry.
    Returns the registered ids (children without a string ``_subagent_id`` are skipped)."""
    now = time.time()
    sids: list[str] = []
    with _lock:
        for i, task, child in children:
            sid = getattr(child, "_subagent_id", None)
            if not isinstance(sid, str) or not sid:
                continue
            _queued[sid] = {
                "subagent_id": sid, "task_index": i, "task": task, "agent": child, "delegation_id": unit_id,
                "unit_size": len(children), "queued_at": now, "notes": [],
                "owner_agent_session_id": (
                    str(getattr(child, "_parent_session_id", "") or "")
                    or str(getattr(parent_agent, "session_id", "") or "") or None),
            }
            sids.append(sid)
    return sids


def discard(sids: list[str]) -> None:
    """Drop entries of a unit that turned out NOT to queue (started at once, or refused)."""
    with _lock:
        for sid in sids:
            _queued.pop(sid, None)


def claim_start(child: Any, goal: str) -> tuple[bool, str]:
    """Called on the worker thread right before a child runs. ``(False, reason)`` when it was cancelled while
    queued (the caller must not run it); otherwise ``(True, first_prompt_goal)`` with any steer notes on top.
    A child that never queued (sync path, started at once) gets ``(True, goal)`` unchanged."""
    sid = getattr(child, "_subagent_id", None)
    with _lock:
        closed = _closed.get(sid) if isinstance(sid, str) else None
        if closed is not None and closed["state"] == "cancelled":
            return False, closed.get("reason") or "Cancelled by the parent before it started."
        entry = _queued.pop(sid, None) if isinstance(sid, str) else None
        if entry is None:
            return True, goal
        notes = list(entry["notes"])
        _close_locked(sid, "started")
    if not notes:
        return True, goal
    lines = [_NOTES_HEADER]
    lines += [f"{n}. (sent {_fmt_ts(note['at'])}) {note['text']}" for n, note in enumerate(notes, 1)]
    return True, "\n".join(lines) + "\n\n[ORIGINAL BRIEF]\n" + goal


def cancelled_entry(task_index: int, child: Any, reason: str) -> dict[str, Any]:
    """Result entry for a child cancelled while queued; releases what building it acquired."""
    from tools.delegate_tool_child_run import _close_child, _fabricated_entry
    _close_child(child, "Failed to close a child cancelled while queued")
    return _fabricated_entry(task_index, "cancelled", reason, child)


# ── model-facing control ────────────────────────────────────────────────────

def list_entries(parent_agent: Any) -> list[dict[str, Any]]:
    """``action='list'`` rows for this conversation's queued children (oldest first)."""
    from tools.async_delegation import queue_position
    from tools.delegate_tool_registry import _owns_subagent_record
    with _lock:
        entries = sorted(_queued.values(), key=lambda e: (e["queued_at"], e["task_index"]))
        rows = [(e, [n["text"] for n in e["notes"]], e["task"].get("goal"), e["task"].get("context")) for e in entries]
    # Ownership may resolve session lineage through the SessionDB: never under the queue lock.
    rows = [row for row in rows if _owns_subagent_record(row[0], parent_agent)]
    now = time.time()
    return [{
        "subagent_id": e["subagent_id"], "status": "queued", "queue_position": queue_position(e["delegation_id"]) or None,
        "goal": goal, "has_context": bool(context and str(context).strip()), "delegation_id": e["delegation_id"],
        "queued_at": _fmt_ts(e["queued_at"]), "queued_seconds": round(now - e["queued_at"], 1),
        "pending_steer_notes": notes,
        "live_transcript": getattr(e["agent"], "_live_transcript_path", None),
    } for e, notes, goal, context in rows]


def _state_error(action: str, sid: str, parent_agent: Any) -> Optional[str]:
    """The real state of an id that is NOT queued, as a tool error; None when there is nothing better to say than
    the live registry's own answer (it is running and the action is steer/stop, or the id is unknown)."""
    from tools.delegate_tool_registry import (
        _active_subagents, _active_subagents_lock, _owns_subagent_record, _recent_subagents,
    )
    with _active_subagents_lock:
        live = _active_subagents.get(sid)
        recent = _recent_subagents.get(sid)
    if live is not None and _owns_subagent_record(live, parent_agent):
        if action != "edit":
            return None
        return tool_error(
            f"Subagent '{sid}' is running (started {_fmt_ts(live.get('started_at'))}), so its goal/context can no "
            "longer be edited. Use action='steer' with subagent_id + message to redirect it mid-run.")
    if recent is not None and _owns_subagent_record({"owner_agent_session_id": recent.get("owner_agent_session_id")}, parent_agent):
        return tool_error(
            f"Subagent '{sid}' finished at {_fmt_ts(recent.get('finished_at'))}; there is nothing left to {action}. "
            "Its result arrives (or already arrived) as a normal completion message; dispatch a new task for "
            "follow-up work.")
    with _lock:
        closed = dict(_closed.get(sid) or {})
    if closed.get("state") == "cancelled":
        return tool_error(
            f"Subagent '{sid}' was cancelled at {_fmt_ts(closed.get('at'))} while queued; it never started and "
            "never will. Its cancelled completion is delivered as a normal message. Dispatch a new task if the "
            "work is still needed.")
    if closed.get("state") == "started" and live is None:
        verb = "edited (use action='steer' instead)" if action == "edit" else f"reached by '{action}' for a moment"
        return tool_error(
            f"Subagent '{sid}' left the queue at {_fmt_ts(closed.get('at'))} and is starting right now, so it "
            f"cannot be {verb}. Retry in a few seconds.")
    return None


def _owned_entry(sid: str, parent_agent: Any) -> Optional[dict[str, Any]]:
    """The queued entry if this conversation owns it. Ownership may hit the SessionDB, so it is checked OUTSIDE the
    lock; every mutation re-checks ``_queued.get(sid) is entry`` under the lock (a claim or stop in between wins)."""
    from tools.delegate_tool_registry import _owns_subagent_record
    with _lock:
        entry = _queued.get(sid)
    return entry if entry is not None and _owns_subagent_record(entry, parent_agent) else None


def _steer(sid: str, parent_agent: Any, *, message: Optional[str], **_: Any) -> Optional[dict[str, Any]]:
    text = (message or "").strip()
    entry = _owned_entry(sid, parent_agent)
    if entry is None:
        return None
    if not text:
        return {"error": "action='steer' requires a non-empty 'message' describing the course correction."}
    with _lock:
        if _queued.get(sid) is not entry:
            return None
        entry["notes"].append({"text": text, "at": time.time()})
        count = len(entry["notes"])
    return {"status": "queued_note_saved", "pending_steer_notes": count, "note": (
        "The subagent has not started yet (it is queued). This note is saved and goes at the TOP of its first "
        "prompt, marked as a later instruction from you that overrides its brief. Notes are kept in order.")}


def _stop(sid: str, parent_agent: Any, **_: Any) -> Optional[dict[str, Any]]:
    from tools.async_delegation import start_queued_now
    reason = f"Cancelled by the parent at {_fmt_ts(time.time())} while queued; it never started."
    entry = _owned_entry(sid, parent_agent)
    if entry is None:
        return None
    with _lock:
        if _queued.get(sid) is not entry:
            return None
        _queued.pop(sid, None)
        _close_locked(sid, "cancelled", reason=reason)
        unit_id = entry["delegation_id"]
        # Every child of the unit cancelled: nothing would run, so deliver the completion now instead of waiting
        # for a pool slot. Otherwise the unit's surviving siblings run and the entry rides their completion.
        whole_unit = not any(e["delegation_id"] == unit_id for e in _queued.values())
    if whole_unit:
        start_queued_now(unit_id)
    return {"status": "cancelled", "note": (
        "The queued subagent was removed and will never start. A completion with status=cancelled is delivered "
        + ("now" if whole_unit else "with the rest of its batch") + "; nothing is left waiting on it.")}


def _edit(sid: str, parent_agent: Any, *, goal: Optional[str], context: Optional[str], **_: Any) -> Optional[dict[str, Any]]:
    from tools.async_delegation import update_queued_goal
    new_goal = goal.strip() if isinstance(goal, str) and goal.strip() else None
    new_context = context if isinstance(context, str) and context.strip() else None
    entry = _owned_entry(sid, parent_agent)
    if entry is None:
        return None
    if new_goal is None and new_context is None:
        return {"error": "action='edit' needs 'new_goal' and/or 'new_context' (each replaces the old one in full)."}
    child, task = entry["agent"], entry["task"]
    # Built outside the lock (it reads the workspace's AGENTS.md); applied below only if still queued.
    prompt = _rebuilt_prompt(child, new_goal or str(task.get("goal") or ""), new_context) if new_context else None
    if new_context is not None and prompt is None:
        return {"error": f"Subagent '{sid}' cannot have its context edited (it has no rebuildable brief). "
                         "Stop it and dispatch a new task, or edit only its goal."}
    with _lock:
        if _queued.get(sid) is not entry:
            return None
        if prompt is not None:
            child.ephemeral_system_prompt = prompt  # never sent yet: the child has not made an API call
            task["context"] = new_context
        if new_goal is not None:
            task["goal"] = new_goal
        unit_id, index, current_goal = entry["delegation_id"], entry["task_index"], task["goal"]
    if new_goal is not None:
        update_queued_goal(unit_id, index, current_goal)
    changed = [k for k, v in (("goal", new_goal), ("context", new_context)) if v is not None]
    return {"status": "edited", "changed": changed, "goal": current_goal, "note": (
        "The queued subagent's brief was replaced; it starts with the new " + " and ".join(changed) + ". Any saved "
        "steer notes still go on top of its first prompt.")}


def _rebuilt_prompt(child: Any, goal: str, context: str) -> Optional[str]:
    """The child's system prompt rebuilt around a new context, with the same args it was built with."""
    from tools.delegate_tool_progress import _build_child_system_prompt
    args = getattr(child, "_delegate_prompt_args", None)
    if not isinstance(args, dict):
        return None
    schema = getattr(child, "_delegate_output_schema", None)
    if isinstance(schema, dict):
        from tools.delegation_output_schema import append_output_contract
        context = append_output_contract(context, schema)
    return _build_child_system_prompt(goal, context, **args)


_QUEUED_ACTIONS = {"steer": _steer, "stop": _stop, "edit": _edit}


def handle(action: str, sid: str, parent_agent: Any, *, message: Optional[str] = None, goal: Optional[str] = None,
           context: Optional[str] = None) -> Optional[str]:
    """Tool result for a steer/stop/edit aimed at a queued child, or at an id whose real state deserves a precise
    error; None hands the call to the live-registry path (a running child's steer/stop, or an unknown id)."""
    outcome = _QUEUED_ACTIONS[action](sid, parent_agent, message=message, goal=goal, context=context)
    if outcome is None:
        return _state_error(action, sid, parent_agent)
    if "error" in outcome:
        return tool_error(outcome["error"])
    return json.dumps({"action": action, "subagent_id": sid, **outcome}, ensure_ascii=False)


def _reset_for_tests() -> None:
    with _lock:
        _queued.clear()
        _closed.clear()
