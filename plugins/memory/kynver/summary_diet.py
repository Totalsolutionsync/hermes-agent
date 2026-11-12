"""Compaction summary budget + a code-built ledger of the user's open asks.

Measured 11 Nov 2026 on Forge's Main chat: summaries averaged 37 KB (~9,000 tokens), "Completed Actions" and
"Detailed Session Log" grew with every generation (443 summaries of summaries since 31 Oct), and the summary
kept only the single newest unanswered user message, so an older unanswered question was dropped.

At plugin load this module adjusts ``agent.context_compressor`` without editing it (runtime port):

- The summariser's own target is capped at ``LLM_SUMMARY_TOKENS`` (core ``_SUMMARY_TOKENS_CEILING`` 10,000)
  and the whole summary body at ``SUMMARY_BODY_TOKENS`` (5,000 tokens, ~4 chars each): oldest list items of
  the growing sections are dropped first (they stay findable with session_search).
- "Detailed Session Log" is no longer asked for and is stripped from earlier summaries.
- The iterative prompt keeps the 10 newest completed actions instead of appending forever.
- Mechanical sections get smaller budgets (anchor index, verbatim user messages).
- ``## Open asks from the user (verbatim)`` is built by code, never by the summariser: every real user message
  that has not had a direct reply, copied word for word, newest last, carried forward from the previous
  summary until answered (or 72 h old / more than ``OPEN_ASKS_MAX``).

"Direct reply": an assistant message with text and no tool calls that ends the turn a real user message
started. It closes that message only, so if question 1 and question 2 arrive together and the reply answers
the turn of question 2, question 1 stays open. A reply that names an ask's tag (``ask:1a2b3c4d``) closes it.
"""

from __future__ import annotations

import hashlib
import logging
import re
import time
from typing import Any, Iterable, Optional

logger = logging.getLogger(__name__)

SUMMARY_BODY_TOKENS = 5_000
CHARS_PER_TOKEN = 4
SUMMARY_BODY_CHARS = SUMMARY_BODY_TOKENS * CHARS_PER_TOKEN
LLM_SUMMARY_TOKENS = 3_000
ANCHOR_BUDGET_CHARS = 1_500
USER_MESSAGES_BUDGET_CHARS = 3_000
USER_MESSAGE_MAX_CHARS = 1_200
OPEN_ASKS_HEADING = "## Open asks from the user (verbatim)"
OPEN_ASKS_MAX = 8
OPEN_ASK_MAX_CHARS = 1_500
OPEN_ASK_TTL_S = 72 * 3600
COMPLETED_ACTIONS_KEEP = 10
# Recent-message window kept verbatim after a compaction (lean mode). Core: 2.5% of the window clamped to
# 10k-25k (25k on a 1M model; 1.5x soft ceiling). Telemetry 11 Nov: Forge's Main chat kept a median 33k-token
# tail, the biggest part of its ~63k floor. KYNVER_TAIL_TOKENS overrides (0 = core default).
TAIL_CAP_TOKENS = 12_000
SESSION_LOG_HEADING_RE = re.compile(r"^## Detailed Session Log\b.*$", re.MULTILINE)
_PATCH_MARKER = "_kynver_summary_diet"
_TRIM_NOTE = "(older items dropped to keep the summary small; session_search finds them)"
# Sections that grow with every generation, trimmed oldest-first in this order.
TRIMMABLE = ("## Completed Actions", "## Detailed Session Log", "## Resolved Questions", "## Critical Context",
             "## Relevant Files", "## Errors & Fixes", "## Key Decisions", "## Constraints & Preferences",
             "## Active State", "## Blocked")
_KYNVER_TURN_PREFIXES = ("[Kynver report answers]", "[Automatic repair]", "[Automatic update]", "[System",
                         "[IMPORTANT", "[ASYNC DELEGATION", "[CONTEXT COMPACTION", "[Your active task list")
_MEMORY_BLOCK_RE = re.compile(r"(?s)<memory-context>.*?</memory-context>")
_ASK_HEAD_RE = re.compile(r"^### (ask:[0-9a-f]{8}) · first seen (\d{4}-\d\d-\d\d \d\d:\d\d)\s*$")
_ASK_TAG_RE = re.compile(r"\bask:([0-9a-f]{8})\b")


# --- sections --------------------------------------------------------------------------------------------

def split_sections(text: str) -> tuple[str, list[tuple[str, str]]]:
    """(preamble, [(heading line, body)]) split on ``## `` headings (``###`` stays inside its section)."""
    parts = re.split(r"(?m)^(## .*)$", text or "")
    return parts[0], [(parts[i].rstrip(), parts[i + 1]) for i in range(1, len(parts) - 1, 2)]


def join_sections(preamble: str, sections: list[tuple[str, str]]) -> str:
    return preamble + "".join(f"{head}{body}" for head, body in sections)


def strip_section(text: str, heading_prefix: str) -> str:
    preamble, sections = split_sections(text)
    return join_sections(preamble, [(h, b) for h, b in sections if not h.startswith(heading_prefix)])


def strip_session_log(text: str) -> str:
    return strip_section(text, "## Detailed Session Log")


def _items(body: str) -> tuple[str, list[str], str]:
    """Split a section body into (lead text, list items, trailing text); an item keeps its continuation lines."""
    lines = body.split("\n")
    lead: list[str] = []
    items: list[list[str]] = []
    for line in lines:
        if re.match(r"^\s{0,2}(?:[-*•]|\d+[.)])\s+", line) and not line.startswith("    "):
            items.append([line])
        elif items:
            items[-1].append(line)
        else:
            lead.append(line)
    return "\n".join(lead), ["\n".join(i).rstrip("\n") for i in items], ""


def _trim_section(body: str, over: int, keep_min: int) -> tuple[str, int]:
    lead, items, _ = _items(body.replace("\n" + _TRIM_NOTE, "").replace(_TRIM_NOTE + "\n", ""))
    if len(items) <= keep_min:
        return body, 0
    dropped = 0
    while len(items) > keep_min and dropped < over:
        dropped += len(items[0]) + 1
        items.pop(0)
    new = "\n".join(x for x in [lead.rstrip("\n"), _TRIM_NOTE, *items] if x) + "\n\n"
    if not new.startswith("\n"):
        new = "\n" + new
    return new, max(0, len(body) - len(new))


def cap_summary_body(text: str, max_chars: int) -> str:
    """Drop the oldest list items of the growing sections until ``text`` fits; last resort cuts the tail."""
    if len(text) <= max_chars:
        return text
    preamble, sections = split_sections(text)
    for keep_min in (COMPLETED_ACTIONS_KEEP, 5, 2):
        for prefix in TRIMMABLE:
            over = len(join_sections(preamble, sections)) - max_chars
            if over <= 0:
                return join_sections(preamble, sections)
            for i, (head, body) in enumerate(sections):
                if head.startswith(prefix):
                    sections[i] = (head, _trim_section(body, over, keep_min)[0])
    out = join_sections(preamble, sections)
    if len(out) > max_chars:
        out = out[: max_chars - 80].rstrip() + "\n…(summary cut to its budget; session_search finds the rest)\n"
    return out


# --- open asks ledger ------------------------------------------------------------------------------------

def _content_text(content: Any) -> str:
    if isinstance(content, list):
        return "\n".join(str(p.get("text") or "") if isinstance(p, dict) else str(p) for p in content)
    return content if isinstance(content, str) else "" if content is None else str(content)


def real_user_text(msg: dict) -> Optional[str]:
    """The user's own words in a user-role row, or None for scaffolding, notices and Kynver-started turns."""
    if not isinstance(msg, dict) or msg.get("role") != "user":
        return None
    text = _content_text(msg.get("content"))
    try:
        from tools.todo_tool import TODO_INJECTION_HEADER

        cut = text.find(TODO_INJECTION_HEADER)
        if cut != -1:
            text = text[:cut]
    except Exception:
        pass
    text = _MEMORY_BLOCK_RE.sub("", text).strip()
    if not text:
        return None
    try:
        from agent.context_compressor import _synthetic_user_row, _typed_user_text

        text = _typed_user_text(text).strip()
        if _synthetic_user_row(text):
            return None
    except Exception:
        pass
    if text.startswith(_KYNVER_TURN_PREFIXES) or msg.get("_compressed_summary"):
        return None
    return text or None


def _is_direct_reply(msg: dict) -> bool:
    return (isinstance(msg, dict) and msg.get("role") == "assistant" and not msg.get("tool_calls")
            and bool(_content_text(msg.get("content")).strip()))


def ask_id(text: str) -> str:
    return "ask:" + hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]


def parse_open_asks(summary: Optional[str]) -> list[dict]:
    """Asks carried by an earlier summary's ledger (word for word), oldest first."""
    if not summary or OPEN_ASKS_HEADING not in summary:
        return []
    _, sections = split_sections(summary)
    body = next((b for h, b in sections if h.startswith(OPEN_ASKS_HEADING)), "")
    asks: list[dict] = []
    current: Optional[dict] = None
    for line in body.split("\n"):
        head = _ASK_HEAD_RE.match(line)
        if head:
            current = {"id": head.group(1), "seen": head.group(2), "lines": []}
            asks.append(current)
        elif current is not None and (line.startswith("> ") or line == ">"):
            current["lines"].append(line[2:] if line.startswith("> ") else "")
        elif current is not None and line.strip():
            current = None  # the ledger's footnote or another block ends the quote
    return [{"id": a["id"], "seen": a["seen"], "text": "\n".join(a["lines"])} for a in asks if a["lines"]]


def _seen_epoch(seen: str) -> float:
    try:
        return time.mktime(time.strptime(seen, "%Y-%m-%d %H:%M"))
    except (ValueError, TypeError):
        return time.time()


def update_open_asks(previous: list[dict], messages: Iterable[dict], *, add_from: Optional[Iterable[dict]] = None,
                     now: Optional[float] = None) -> tuple[list[dict], int]:
    """Walk ``messages`` in order: real user rows open an ask (only rows also in ``add_from`` when given),
    a direct reply closes the ask whose turn it ends, a tag ``ask:xxxxxxxx`` in any assistant text closes
    that ask. Returns (open asks oldest first, number expired or over the cap)."""
    now = time.time() if now is None else now
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(now))
    add_ids = None if add_from is None else {id(m) for m in add_from}
    open_asks: dict[str, dict] = {a["id"]: dict(a) for a in previous}
    turn_ask: Optional[str] = None
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "user":
            text = real_user_text(msg)
            if text is None:
                turn_ask = None  # a notice/cron/Kynver turn: its reply answers that, not the user
                continue
            key = ask_id(text)
            turn_ask = key
            if add_ids is None or id(msg) in add_ids:
                if key not in open_asks:
                    open_asks[key] = {"id": key, "seen": stamp, "text": text}
            continue
        if role == "assistant":
            for tag in _ASK_TAG_RE.findall(_content_text(msg.get("content"))):
                open_asks.pop("ask:" + tag, None)
            if _is_direct_reply(msg):
                if turn_ask:
                    open_asks.pop(turn_ask, None)
                turn_ask = None
    asks = [a for a in open_asks.values() if now - _seen_epoch(a["seen"]) <= OPEN_ASK_TTL_S]
    dropped = len(open_asks) - len(asks)
    if len(asks) > OPEN_ASKS_MAX:
        dropped += len(asks) - OPEN_ASKS_MAX
        asks = asks[-OPEN_ASKS_MAX:]
    return asks, dropped


def render_open_asks(asks: list[dict], dropped: int = 0) -> str:
    if not asks and not dropped:
        return ""
    lines = ["", "", OPEN_ASKS_HEADING,
             "(Built by code from the transcript, not by the summariser. These user messages have had no direct "
             "reply yet. This overrides the note above that summary items were already addressed: answer each, "
             "oldest first, or say plainly why not. When one reply answers several, name each tag (ask:xxxxxxxx) "
             "in it so they close.)"]
    for ask in asks:
        text = ask["text"]
        if len(text) > OPEN_ASK_MAX_CHARS:
            text = text[:OPEN_ASK_MAX_CHARS].rstrip() + " …(cut; session_search finds the full message)"
        lines.append(f"### {ask['id']} · first seen {ask['seen']}")
        lines += ["> " + line if line else ">" for line in text.split("\n")]
    if dropped:
        lines.append(f"({dropped} older open ask(s) dropped: over {OPEN_ASK_TTL_S // 3600} h old or over "
                     f"{OPEN_ASKS_MAX}; session_search finds them.)")
    return "\n".join(lines)


def _tail_after(all_messages: Optional[list], turns: list) -> list:
    """Messages after the compacted region in the full list ``compress`` got (identity, then equality)."""
    if not all_messages or not turns:
        return []
    last = turns[-1]
    for i in range(len(all_messages) - 1, -1, -1):
        if all_messages[i] is last:
            return list(all_messages[i + 1:])
    for i in range(len(all_messages) - 1, -1, -1):
        if all_messages[i] == last:
            return list(all_messages[i + 1:])
    return []


def build_open_asks_section(previous_summary: Optional[str], turns: list[dict],
                            all_messages: Optional[list] = None, now: Optional[float] = None) -> str:
    """The ledger for a new summary: carried asks + the region's, closed by replies in the region or after it.
    Asks still in the visible tail are not added (the model sees them verbatim)."""
    carried = parse_open_asks(previous_summary)
    for msg in turns:  # the region may start with an earlier summary row carrying a ledger
        text = _content_text(msg.get("content")) if isinstance(msg, dict) else ""
        if OPEN_ASKS_HEADING in text:
            known = {a["id"] for a in carried}
            carried += [a for a in parse_open_asks(text) if a["id"] not in known]
    tail = _tail_after(all_messages, turns)
    asks, dropped = update_open_asks(carried, [*turns, *tail], add_from=turns, now=now)
    return render_open_asks(asks, dropped)


# --- wiring ----------------------------------------------------------------------------------------------

def _patch_method(cls, name: str, factory) -> bool:
    current = getattr(cls, name, None)
    if current is None:
        return False
    if not getattr(current, _PATCH_MARKER, False):
        wrapped = factory(current)
        setattr(wrapped, _PATCH_MARKER, True)
        wrapped.__wrapped__ = current
        setattr(cls, name, wrapped)
    return True


def _compress_factory(original):
    def compress(self, messages, *args, **kwargs):
        self._kynver_compress_messages = messages
        try:
            return original(self, messages, *args, **kwargs)
        finally:
            self._kynver_compress_messages = None
    return compress


def _budget_factory(original):
    def _compute_summary_budget(self, turns_to_summarize):
        return min(original(self, turns_to_summarize), LLM_SUMMARY_TOKENS)
    return _compute_summary_budget


def _prompt_factory(original):
    def _build_summary_prompt(self, *args, **kwargs):
        previous = getattr(self, "_previous_summary", None)
        if previous:
            self._previous_summary = strip_section(strip_session_log(previous), OPEN_ASKS_HEADING)
        try:
            prompt = original(self, *args, **kwargs)
        finally:
            if previous:
                self._previous_summary = previous
        return (prompt
                .replace("ADD new completed actions to the numbered list (continue numbering).",
                         f"Keep only the {COMPLETED_ACTIONS_KEEP} most recent completed actions in the numbered list "
                         "(drop older ones; session_search recovers them).")
                .replace("[Numbered list of concrete actions taken",
                         f"[Numbered list of the {COMPLETED_ACTIONS_KEEP} most recent concrete actions taken"))
    return _build_summary_prompt


def _augment_factory(original):
    def _augment_summary_lean(self, summary, turns_to_summarize):
        if getattr(self, "tail_mode", "lean") != "lean":
            return original(self, summary, turns_to_summarize)
        previous = getattr(self, "_previous_summary", None)
        body = strip_section(strip_session_log(summary), OPEN_ASKS_HEADING)
        try:
            ledger = build_open_asks_section(previous, list(turns_to_summarize),
                                             getattr(self, "_kynver_compress_messages", None))
        except Exception:
            logger.warning("Open-asks ledger failed; summary keeps core sections only", exc_info=True)
            ledger = ""
        augmented = original(self, body, turns_to_summarize)
        mechanical = len(augmented) - len(body) + len(ledger)
        llm_part, tail = augmented[: len(body)], augmented[len(body):]
        llm_part = cap_summary_body(llm_part, max(SUMMARY_BODY_CHARS - mechanical, SUMMARY_BODY_CHARS // 2))
        return llm_part.rstrip("\n") + tail + ledger
    return _augment_summary_lean


_CC_GLOBALS = ("_SUMMARY_TOKENS_CEILING", "_LEAN_SESSION_LOG_SECTION", "_LEAN_ANCHOR_BUDGET_CHARS",
               "_LEAN_USER_MESSAGES_BUDGET_CHARS", "_LEAN_USER_MESSAGE_MAX_CHARS", "LEAN_TAIL_CAP_TOKENS")


def tail_cap_tokens() -> int:
    import os

    raw = os.environ.get("KYNVER_TAIL_TOKENS")
    if raw is None:
        try:
            from hermes_cli.config import load_env

            raw = (load_env() or {}).get("KYNVER_TAIL_TOKENS")
        except Exception:
            raw = None
    try:
        return int(raw) if raw is not None else TAIL_CAP_TOKENS
    except ValueError:
        return TAIL_CAP_TOKENS
_CC_METHODS = ("compress", "_compute_summary_budget", "_build_summary_prompt", "_augment_summary_lean")
_ORIGINAL_GLOBALS: dict[str, Any] = {}


def remove_summary_diet() -> None:
    """Undo ``apply_summary_diet`` (tests; a kill switch needs a restart instead)."""
    import agent.context_compressor as cc

    for name, value in _ORIGINAL_GLOBALS.items():
        setattr(cc, name, value)
    _ORIGINAL_GLOBALS.clear()
    for name in _CC_METHODS:
        current = cc.ContextCompressor.__dict__.get(name)
        if getattr(current, _PATCH_MARKER, False):
            setattr(cc.ContextCompressor, name, current.__wrapped__)


def apply_summary_diet() -> str:
    import agent.context_compressor as cc

    for name in _CC_GLOBALS:
        if hasattr(cc, name):
            _ORIGINAL_GLOBALS.setdefault(name, getattr(cc, name))

    cls = getattr(cc, "ContextCompressor", None)
    if cls is None or not hasattr(cc, "_LEAN_SESSION_LOG_SECTION"):
        return "unavailable"
    already = getattr(getattr(cls, "_augment_summary_lean", None), _PATCH_MARKER, False)
    cc._SUMMARY_TOKENS_CEILING = min(getattr(cc, "_SUMMARY_TOKENS_CEILING", LLM_SUMMARY_TOKENS), LLM_SUMMARY_TOKENS)
    cc._LEAN_SESSION_LOG_SECTION = ""
    cc._LEAN_ANCHOR_BUDGET_CHARS = min(getattr(cc, "_LEAN_ANCHOR_BUDGET_CHARS", ANCHOR_BUDGET_CHARS), ANCHOR_BUDGET_CHARS)
    cc._LEAN_USER_MESSAGES_BUDGET_CHARS = min(getattr(cc, "_LEAN_USER_MESSAGES_BUDGET_CHARS", USER_MESSAGES_BUDGET_CHARS),
                                              USER_MESSAGES_BUDGET_CHARS)
    cc._LEAN_USER_MESSAGE_MAX_CHARS = min(getattr(cc, "_LEAN_USER_MESSAGE_MAX_CHARS", USER_MESSAGE_MAX_CHARS),
                                          USER_MESSAGE_MAX_CHARS)
    tail_cap = tail_cap_tokens()
    if tail_cap > 0 and hasattr(cc, "LEAN_TAIL_CAP_TOKENS"):
        cc.LEAN_TAIL_CAP_TOKENS = min(_ORIGINAL_GLOBALS.get("LEAN_TAIL_CAP_TOKENS", cc.LEAN_TAIL_CAP_TOKENS), tail_cap)
    ok = all([
        _patch_method(cls, "compress", _compress_factory),
        _patch_method(cls, "_compute_summary_budget", _budget_factory),
        _patch_method(cls, "_build_summary_prompt", _prompt_factory),
        _patch_method(cls, "_augment_summary_lean", _augment_factory),
    ])
    if not ok:
        return "unavailable"
    return "already" if already else "applied"
