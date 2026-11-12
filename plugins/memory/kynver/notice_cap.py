"""Keep chat-injected notices small: worker-finished notices, automatic-repair and report-answer turns.

Measured 11 Nov 2026 on Forge's Main chat: 129 "[ASYNC DELEGATION BATCH COMPLETE ...]" notices in 24 h at
about 11 KB each refilled the 100k-token window within minutes of every compaction. A notice now keeps only
what Forge needs to act (who, status, the ``## For Will`` block or the first 600 characters of the result,
report links, REPORT.md paths, transcript paths) under ``NOTICE_CAP_CHARS``. The whole original notice is
written to ``<HERMES_HOME>/cache/delegation/notices/<id>.txt`` and the capped notice names that file, so
nothing is lost: Forge opens the file when it needs more.

Core builds the notice in ``tools.process_registry_notifications._format_async_delegation`` and offers no
hook, so this module wraps that function at plugin load (a runtime port, no core file is edited).
``format_process_notification`` looks the name up at call time, so every caller (gateway, CLI, TUI, bot DM)
gets the capped text.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

NOTICE_CAP_CHARS = 1500
RESULT_EXCERPT_CHARS = 600
REPAIR_REPLY_EXCERPT_CHARS = 800
_PATCH_MARKER = "_kynver_notice_cap"
_DONE = {"completed", "done", "success", "ok"}

_FOR_WILL_RE = re.compile(r"(?ms)^#{1,3}\s*For Will\s*\n(.*?)(?=^#{1,3}\s|\Z)")
_REPORT_LINK_RE = re.compile(r"https?://(?:www\.)?kynver\.com/reports/[0-9A-Za-z-]{6,}")
_KYNVER_REPORT_RE = re.compile(r"KYNVER_REPORT:\s*(\S+)")
_REPORT_MD_RE = re.compile(r"(?:~|/)[\w./~-]*/REPORT\.md\b")


def _notices_dir() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home() / "cache" / "delegation" / "notices"


def _save_full(deleg_id: str, text: str) -> Optional[str]:
    safe = re.sub(r"[^A-Za-z0-9_.-]", "_", deleg_id or "unknown")[:80]
    try:
        directory = _notices_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{safe}.txt"
        path.write_text(text, encoding="utf-8")
        return str(path)
    except OSError:
        logger.debug("Could not save full delegation notice", exc_info=True)
        return None


def _excerpt(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _unique(values) -> list[str]:
    return list(dict.fromkeys(v for v in values if v))


def _result_excerpt(summary: str, limit: int) -> str:
    """The ``## For Will`` block when the worker wrote one, else the head of the result."""
    match = _FOR_WILL_RE.search(summary or "")
    if match and match.group(1).strip():
        return "For Will: " + _excerpt(match.group(1), limit)
    return _excerpt(summary, limit)


def _links(text: str) -> tuple[list[str], list[str]]:
    reports = _unique([*_REPORT_LINK_RE.findall(text or ""), *_KYNVER_REPORT_RE.findall(text or "")])
    report_mds = _unique(_REPORT_MD_RE.findall(text or ""))
    return reports[:3], report_mds[:2]


def _task_entries(evt: dict) -> list[dict[str, Any]]:
    results = evt.get("results")
    if isinstance(results, list) and results:
        return [r for r in results if isinstance(r, dict)]
    return [evt]


def cap_delegation_notice(full: str, evt: dict, *, cap: int = NOTICE_CAP_CHARS,
                          saved_path: Optional[str] = None) -> str:
    """A capped version of ``full`` (the notice core built for ``evt``); ``full`` itself when it fits."""
    if not isinstance(full, str) or len(full) <= cap:
        return full
    title = full.splitlines()[0] if full else "[ASYNC DELEGATION COMPLETE]"
    goals = evt.get("goals") or []
    tasks = _task_entries(evt)
    n = len(goals) or len(tasks)
    head = [title, "A background worker you dispatched has finished (short form; the full notice is in the file below)."]
    footer: list[str] = []
    if saved_path:
        footer.append(f"Full notice: {saved_path}")
    if evt.get("error") and not evt.get("results"):
        head.append("Batch error: " + _excerpt(str(evt.get("error")), 300))
        for index, path in list((evt.get("task_transcripts") or {}).items())[:3]:
            footer.append(f"Task {index} transcript: {path}")
    fixed = len("\n".join(head + footer)) + 2
    per_task = max(120, min(RESULT_EXCERPT_CHARS, (cap - fixed) // max(1, len(tasks)) - 220))
    blocks: list[str] = []
    for r in sorted(tasks, key=lambda x: x.get("task_index", 0) if isinstance(x.get("task_index"), int) else 0):
        idx = r.get("task_index", 0) if isinstance(r.get("task_index"), int) else 0
        goal = goals[idx] if idx < len(goals) else (r.get("goal") or evt.get("goal") or "")
        status = r.get("status") or evt.get("status") or "?"
        summary = str(r.get("summary") or "")
        error = str(r.get("error") or "")
        icon = "✓" if status in _DONE else "✗"
        lines = [f"{icon} Task {idx + 1}/{n or 1}: {_excerpt(' '.join(str(goal).split()), 120)} (status={status}"
                 + (f", {r['duration_seconds']}s" if r.get("duration_seconds") is not None else "") + ")"]
        if error and status not in _DONE:
            lines.append("Error: " + _excerpt(error.replace("\n", " "), 200))
        if summary:
            lines.append(_result_excerpt(summary, per_task))
        reports, report_mds = _links(summary + "\n" + error)
        lines += [f"Report: {link}" for link in reports]
        lines += [f"REPORT.md: {path}" for path in report_mds]
        if r.get("live_transcript"):
            lines.append(f"Transcript: {r['live_transcript']}")
        blocks.append("\n".join(lines))
    text = "\n".join(head + [""] + blocks + [""] + footer).strip()
    if len(text) > cap:
        # Many tasks: keep every task's first line + links, drop excerpts from the end until it fits.
        keep = "\n".join(footer)
        budget = cap - len(keep) - 2
        body = "\n".join(head + [""] + blocks)
        text = (body[: max(0, budget - 1)].rstrip() + "…\n" + keep).strip()
    return text


def make_capped_formatter(original):
    def _format_async_delegation(evt: dict) -> str:
        full = original(evt)
        try:
            if not isinstance(full, str) or len(full) <= NOTICE_CAP_CHARS:
                return full
            saved = _save_full(str(evt.get("delegation_id") or "unknown"), full)
            return cap_delegation_notice(full, evt, saved_path=saved)
        except Exception:  # never lose a notice over the cap
            logger.debug("Delegation notice cap failed; sending the full notice", exc_info=True)
            return full

    setattr(_format_async_delegation, _PATCH_MARKER, True)
    _format_async_delegation.__wrapped__ = original
    return _format_async_delegation


def apply_notice_cap() -> str:
    import tools.process_registry_notifications as notifications

    current = getattr(notifications, "_format_async_delegation", None)
    if current is None:
        return "unavailable"
    if getattr(current, _PATCH_MARKER, False):
        return "already"
    notifications._format_async_delegation = make_capped_formatter(current)
    return "applied"


def remove_notice_cap() -> None:
    """Undo ``apply_notice_cap`` (tests; a kill switch needs a restart instead)."""
    import tools.process_registry_notifications as notifications

    current = getattr(notifications, "_format_async_delegation", None)
    if getattr(current, _PATCH_MARKER, False):
        notifications._format_async_delegation = current.__wrapped__


# ---------------------------------------------------------------------------------------------------------
# Kynver-started turns: "[Automatic repair] ..." and "[Kynver report answers] ..." (pre_gateway_dispatch)
# ---------------------------------------------------------------------------------------------------------

REPAIR_HEAD = "[Automatic repair]"
ANSWERS_HEAD = "[Kynver report answers]"
_QUOTED_REPLY_RE = re.compile(r'(?s)^(They asked|Your reply|The reply|What you sent|Failed reply):\s*"(.*?)"\s*$',
                              re.MULTILINE)


def cap_repair_text(text: str, *, cap: int = NOTICE_CAP_CHARS) -> str:
    """Keep the repair instruction lines; any quoted message/reply keeps its first 800 characters."""
    if not text.startswith(REPAIR_HEAD) or len(text) <= cap:
        return text

    def _cut(match: re.Match) -> str:
        quoted = match.group(2)
        if len(quoted) <= REPAIR_REPLY_EXCERPT_CHARS:
            return match.group(0)
        return f'{match.group(1)}: "{quoted[:REPAIR_REPLY_EXCERPT_CHARS].rstrip()}…" (cut to {REPAIR_REPLY_EXCERPT_CHARS} characters)'

    out = _QUOTED_REPLY_RE.sub(_cut, text)
    if len(out) <= cap:
        return out
    # Unknown shape: keep the first line and the closing instruction paragraph, cut the middle.
    lines = out.splitlines()
    first, last = lines[0], "\n".join(lines[-2:])
    middle = "\n".join(lines[1:-2])
    room = max(0, cap - len(first) - len(last) - 40)
    return f"{first}\n{middle[:room].rstrip()}… (cut)\n{last}"


def cap_answers_text(text: str, *, cap: int = NOTICE_CAP_CHARS) -> str:
    """Answers only: header, review lines and every answer item verbatim, plus the act-now line.

    Owner answers are never cut; only other paragraphs (an echoed report body) are dropped."""
    if not text.startswith(ANSWERS_HEAD) or len(text) <= cap:
        return text
    paragraphs = re.split(r"\n\s*\n", text)
    kept: list[str] = []
    dropped = 0
    for index, para in enumerate(paragraphs):
        stripped = para.lstrip()
        if (index == 0 or stripped.startswith(("- Review round", "- ", "Act on each one now"))
                or re.match(r"^\s*\d+\. \[", para)):
            kept.append(para)
        else:
            dropped += len(para)
    if dropped:
        kept.append(f"({dropped} characters of repeated report text dropped; open the report for the rest.)")
    return "\n\n".join(kept)


def cap_kynver_turn_text(text: Any) -> Any:
    if not isinstance(text, str):
        return text
    if text.startswith(REPAIR_HEAD):
        return cap_repair_text(text)
    if text.startswith(ANSWERS_HEAD):
        return cap_answers_text(text)
    return text


def pre_gateway_dispatch_cap(event=None, **_: Any):
    """``pre_gateway_dispatch`` hook: rewrite an oversized Kynver-started turn, else allow."""
    try:
        text = getattr(event, "text", None)
        capped = cap_kynver_turn_text(text)
        if isinstance(text, str) and capped != text:
            logger.info("Kynver turn capped: %d -> %d chars", len(text), len(capped))
            return {"action": "rewrite", "text": capped}
    except Exception:
        logger.debug("Kynver turn cap failed", exc_info=True)
    return None
