"""One line per to-do in the chat: ``todo_list`` results and the post-compaction "list was preserved" note.

Measured 11 Nov 2026 on Forge's Main chat: 43 ``todo_list`` results at ~12 KB each and 70 "[Your active
task list was preserved ...]" notes at ~6 KB each in 24 h. Core returns every item's full text twice (the
``todos`` array and the ``checklist``). In the chat each item is now one line (status mark, id, first 80
characters); ``todo_list(show="<id>")`` returns one item's full text, ``show="done"`` the finished ones and
``show="all"`` the old full payload.

History hydration (the gateway builds a fresh agent per message and replays the newest ``todo_list`` result
into the store) needs the full items, so the full payload is kept on disk, content-addressed by its hash
(``<HERMES_HOME>/kynver/state/todo_full/<hash>.json``), and ``AIAgent._latest_todo_response`` expands a
compact result back to it. If the file is gone, hydration is skipped (the store stays authoritative) rather
than restoring an older list.

Wiring: ``transform_tool_result`` hook (core runs it for inline tools too) + an in-place ``show`` property on
the Todo schema + wraps of ``TodoStore.format_for_injection`` and ``AIAgent._latest_todo_response``.
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

COMPACT_KEY = "kynver_compact_todo"
LINE_TEXT_CHARS = 80
SIDECAR_KEEP = 400
_PATCH_MARKER = "_kynver_todo_compact"
_MARKS = {"completed": "✓", "cancelled": "✗", "in_progress": "▶", "pending": "○"}
_ACTIVE = {"pending", "in_progress"}
SHOW_DESCRIPTION = ("Read one item's full text by id (the list shows the first 80 characters of each item); "
                    "'done' lists finished items, 'all' returns every item in full.")
SHOW_HINT = 'Each line: status, id, first 80 characters. Full text of one item: todo_list(show="<id>").'


def _clip(text: Any, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _depths(items: list[dict]) -> dict[str, int]:
    by_id = {item.get("id"): item for item in items}
    out: dict[str, int] = {}
    for item in items:
        depth, node, seen = 0, item, set()
        while node.get("parent") in by_id and node["parent"] not in seen and depth < 4:
            seen.add(node["parent"])
            node = by_id[node["parent"]]
            depth += 1
        out[item.get("id")] = depth
    return out


def item_line(item: dict, depth: int = 0) -> str:
    status = item.get("status", "pending")
    flag = ""
    if item.get("superseded") and status in _ACTIVE:  # kept whole: it says why not to act
        flag = f" — {' '.join(str(item['superseded']).split())} (do not act on it)"
    by = f" (by {item['by']})" if item.get("by") else ""
    return f"{'  ' * depth}{_MARKS.get(status, '?')} {item.get('id', '?')}: {_clip(item.get('content'), LINE_TEXT_CHARS)}{by}{flag}"


def render_lines(items: list[dict]) -> str:
    depths = _depths(items)
    return "\n".join(item_line(item, depths.get(item.get("id"), 0)) for item in items)


# --- sidecar: full payloads by hash -----------------------------------------------------------------------

def _sidecar_dir() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "kynver" / "state" / "todo_full"


def _store_full(full: str) -> str:
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()[:16]
    try:
        directory = _sidecar_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{digest}.json"
        if not path.exists():
            path.write_text(full, encoding="utf-8")
            files = sorted(directory.glob("*.json"), key=lambda p: p.stat().st_mtime)
            for old in files[:-SIDECAR_KEEP]:
                old.unlink(missing_ok=True)
        else:
            path.touch()
    except OSError:
        logger.debug("Could not store full todo payload", exc_info=True)
    return digest


def load_full(digest: str) -> Optional[str]:
    if not isinstance(digest, str) or not digest.isalnum():
        return None
    try:
        return (_sidecar_dir() / f"{digest}.json").read_text(encoding="utf-8")
    except OSError:
        return None


# --- the compact result -----------------------------------------------------------------------------------

def _touched_ids(args: Any) -> set[str]:
    todos = args.get("todos") if isinstance(args, dict) else None
    if isinstance(todos, str):
        try:
            todos = json.loads(todos)
        except ValueError:
            todos = None
    return {str(t.get("id")) for t in todos or [] if isinstance(t, dict) and t.get("id") is not None}


def compact_todo_result(result: Any, args: Any = None) -> Any:
    """The compact chat form of a core ``todo_list`` result (a JSON string); anything else unchanged."""
    if not isinstance(result, str) or '"todos"' not in result:
        return result
    try:
        data = json.loads(result)
    except ValueError:
        return result
    if not isinstance(data, dict) or not isinstance(data.get("todos"), list) or data.get("error"):
        return result
    items = [i for i in data["todos"] if isinstance(i, dict)]
    show = str((args or {}).get("show") or "").strip() if isinstance(args, dict) else ""
    if show.lower() == "all":
        return result
    if show and show.lower() != "done":
        match = next((i for i in items if str(i.get("id")) == show), None)
        if match is None:
            match = next((i for i in items if str(i.get("id")).endswith(show)), None)
        body = {"item": match, "revision": data.get("revision")} if match else {
            "error": f"No to-do with id {show!r}.", "revision": data.get("revision")}
        return json.dumps(body, ensure_ascii=False)
    touched = _touched_ids(args)
    if show.lower() == "done":
        shown = [i for i in items if i.get("status") not in _ACTIVE]
    else:
        shown = [i for i in items if i.get("status") in _ACTIVE or str(i.get("id")) in touched
                 or any(str(c.get("parent")) == str(i.get("id")) and c.get("status") in _ACTIVE for c in items)]
    finished_hidden = sum(1 for i in items if i not in shown and i.get("status") not in _ACTIVE)
    body: dict[str, Any] = {
        COMPACT_KEY: 1,
        "revision": data.get("revision"),
        "summary": data.get("summary"),
        "list": render_lines(shown),
        "how": SHOW_HINT,
        "full": _store_full(result),
    }
    if finished_hidden:
        body["finished_not_shown"] = f'{finished_hidden} finished item(s); todo_list(show="done") lists them.'
    if data.get("omitted_finished"):
        body["omitted_finished"] = data["omitted_finished"]
    sync = data.get("sync")
    if isinstance(sync, dict):
        body["sync"] = {k: (_clip(v, 240) if isinstance(v, str) else v) for k, v in sync.items()
                        if k in {"via", "note", "plan", "planTitle", "omitted_history", "degraded"}}
    if data.get("hint"):
        body["hint"] = data["hint"]
    return json.dumps(body, ensure_ascii=False)


def transform_todo_result(tool_name: str = "", args: Any = None, result: Any = None, **_: Any) -> Optional[str]:
    """``transform_tool_result`` hook: only ``todo_list`` (and the legacy ``todo`` alias)."""
    if tool_name not in {"todo_list", "todo"}:
        return None
    try:
        out = compact_todo_result(result, args)
    except Exception:
        logger.debug("todo compact failed; full result kept", exc_info=True)
        return None
    return out if isinstance(out, str) and out != result else None


def expand_compact(content: Any) -> Optional[str]:
    """Full payload for a compact result, '' when it is compact but the file is gone, None when not compact."""
    if not isinstance(content, str) or COMPACT_KEY not in content[:40]:
        return None
    try:
        data = json.loads(content)
    except ValueError:
        return None
    if not isinstance(data, dict) or not data.get(COMPACT_KEY):
        return None
    return load_full(str(data.get("full") or "")) or ""


# --- post-compaction "list was preserved" note --------------------------------------------------------------

def compact_injection(items: list[dict], header: str) -> Optional[str]:
    """Same selection as core ``format_for_injection`` (active items + parents of active ones), one line each."""
    if not items:
        return None
    children: dict[str, list[dict]] = {}
    for item in items:
        if item.get("parent"):
            children.setdefault(item["parent"], []).append(item)

    def render(item: dict, depth: int, out: list[str]) -> bool:
        kid_lines: list[str] = []
        active_kid = False
        for kid in children.get(item["id"], []):
            active_kid |= render(kid, depth + 1, kid_lines)
        keep = item.get("status") in _ACTIVE or active_kid
        if keep:
            out.append(item_line(item, depth))
            out.extend(kid_lines)
        return keep

    lines = [header]
    for item in items:
        if not item.get("parent"):
            render(item, 0, lines)
    if len(lines) == 1:
        return None
    lines.append(f"({SHOW_HINT})")
    return "\n".join(lines)


def make_compact_injection(original):
    def format_for_injection(self) -> Optional[str]:
        try:
            from tools.todo_tool import TODO_INJECTION_HEADER

            items = getattr(self, "_items", None)
            if not isinstance(items, list):
                return original(self)
            return compact_injection(items, TODO_INJECTION_HEADER)
        except Exception:
            logger.debug("compact todo injection failed; core text kept", exc_info=True)
            return original(self)

    setattr(format_for_injection, _PATCH_MARKER, True)
    format_for_injection.__wrapped__ = original
    return format_for_injection


def make_hydration(original):
    def _latest_todo_response(self, history):
        try:
            for idx in range(len(history) - 1, -1, -1):
                msg = history[idx]
                if not isinstance(msg, dict) or msg.get("role") != "tool":
                    continue
                content = msg.get("content")
                expanded = expand_compact(content)
                if expanded is None:
                    if isinstance(content, str) and '"todos"' in content:
                        break  # newest todo-shaped result is a full one: core handles it
                    continue
                if not self._tool_response_matches_todo_call(history, idx):
                    continue
                if not expanded:
                    return None  # compact but its full copy is gone: never restore an older list
                history = [*history[:idx], {**msg, "content": expanded}, *history[idx + 1:]]
                break
        except Exception:
            logger.debug("compact todo hydration failed; core path", exc_info=True)
        return original(self, history)

    setattr(_latest_todo_response, _PATCH_MARKER, True)
    _latest_todo_response.__wrapped__ = original
    return _latest_todo_response


def apply_todo_compact(ctx=None) -> str:
    """Install the hydration + injection wraps and the ``show`` schema property, then the result hook."""
    from tools import todo_tool

    try:
        from run_agent import AIAgent
    except Exception:
        return "unavailable"  # without the hydration wrap a compact result could not be restored
    statuses = []
    current = getattr(AIAgent, "_latest_todo_response", None)
    if current is None or not hasattr(AIAgent, "_tool_response_matches_todo_call"):
        return "unavailable"
    if not getattr(current, _PATCH_MARKER, False):
        AIAgent._latest_todo_response = make_hydration(current)
        statuses.append("applied")
    inject = getattr(todo_tool.TodoStore, "format_for_injection", None)
    if inject is not None and not getattr(inject, _PATCH_MARKER, False):
        todo_tool.TodoStore.format_for_injection = make_compact_injection(inject)
    props = todo_tool.TODO_SCHEMA.get("parameters", {}).get("properties", {})
    if isinstance(props, dict) and "show" not in props:
        props["show"] = {"type": "string", "description": SHOW_DESCRIPTION}
    if ctx is not None:  # a plugin reload empties the hook table before plugins re-register
        register = getattr(ctx, "register_hook", None)
        if not callable(register):
            return "unavailable"
        register("transform_tool_result", transform_todo_result)
    return "applied" if statuses else "already"


def remove_todo_compact() -> None:
    """Undo ``apply_todo_compact``'s wraps and schema property (tests; the hook goes with its plugin)."""
    from tools import todo_tool

    inject = todo_tool.TodoStore.__dict__.get("format_for_injection")
    if getattr(inject, _PATCH_MARKER, False):
        todo_tool.TodoStore.format_for_injection = inject.__wrapped__
    props = todo_tool.TODO_SCHEMA.get("parameters", {}).get("properties", {})
    if isinstance(props, dict) and props.get("show", {}).get("description") == SHOW_DESCRIPTION:
        props.pop("show")
    try:
        from run_agent import AIAgent
    except Exception:
        return
    current = AIAgent.__dict__.get("_latest_todo_response")
    if getattr(current, _PATCH_MARKER, False):
        AIAgent._latest_todo_response = current.__wrapped__
