"""Whole-item context budgeting for the Kynver memory provider.

Budgets are expressed as approximate tokens (UTF-8 bytes / 4).  A memory is
either rendered in full or left out; its body is never shortened to make it fit.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import datetime, timezone, UTC
from typing import Any, Iterable


DEFAULT_PREFETCH_TOKEN_BUDGET = 2_000
DEFAULT_SEARCH_TOKEN_BUDGET = 4_000
DEFAULT_RELEVANCE_SCORE_FLOOR = 0.01
DEFAULT_MAX_INDEX_ITEMS = 8
DEFAULT_STANDING_RULES_TOKEN_BUDGET = 1_500
# Block diet (memory-recall-block-diet-1111): a note longer than this goes in the INDEX as a handle unless it is the
# top hit with a strong score; a snapshot older than SNAPSHOT_MAX_AGE_HOURS is index-only with its age.
DEFAULT_LONG_NOTE_CHARS = 1_200
DEFAULT_LONG_NOTE_STRONG_SCORE = 0.5
DEFAULT_SNAPSHOT_MAX_AGE_HOURS = 12
INDEX_TITLE_CHARS = 140
AMBIENT_HEADER = (
    "## Kynver AgentOS Context\n"
    "Recalled memory. Notes marked unverified or flagged are leads to check, not facts."
)


@dataclass(frozen=True)
class KynverContextSettings:
    prefetch_token_budget: int = DEFAULT_PREFETCH_TOKEN_BUDGET
    search_token_budget: int = DEFAULT_SEARCH_TOKEN_BUDGET
    relevance_score_floor: float = DEFAULT_RELEVANCE_SCORE_FLOOR
    max_index_items: int = DEFAULT_MAX_INDEX_ITEMS
    standing_rules_token_budget: int = DEFAULT_STANDING_RULES_TOKEN_BUDGET


@dataclass(frozen=True)
class WholeItemFit:
    included: list[dict[str, Any]]
    omitted: list[dict[str, str]]
    markdown: str
    estimated_tokens: int


def _bounded_int(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _bounded_float(value: Any, default: float, *, minimum: float, maximum: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def load_context_settings() -> KynverContextSettings:
    """Read behavioral knobs from top-level ``kynver`` in config.yaml."""
    try:
        from hermes_cli.config import load_config_readonly

        config = load_config_readonly() or {}
    except Exception:
        config = {}
    kynver = config.get("kynver") if isinstance(config, dict) else {}
    if not isinstance(kynver, dict):
        kynver = {}
    return KynverContextSettings(
        prefetch_token_budget=_bounded_int(
            kynver.get("prefetch_token_budget"),
            DEFAULT_PREFETCH_TOKEN_BUDGET,
            minimum=128,
            maximum=32_000,
        ),
        search_token_budget=_bounded_int(
            kynver.get("search_token_budget"),
            DEFAULT_SEARCH_TOKEN_BUDGET,
            minimum=128,
            maximum=64_000,
        ),
        relevance_score_floor=_bounded_float(
            kynver.get("relevance_score_floor"),
            DEFAULT_RELEVANCE_SCORE_FLOOR,
            minimum=0.0,
            maximum=1.0,
        ),
        max_index_items=_bounded_int(
            kynver.get("max_index_items"),
            DEFAULT_MAX_INDEX_ITEMS,
            minimum=0,
            maximum=50,
        ),
        standing_rules_token_budget=_bounded_int(
            kynver.get("standing_rules_token_budget"),
            DEFAULT_STANDING_RULES_TOKEN_BUDGET,
            minimum=0,
            maximum=8_000,
        ),
    )


def estimate_tokens(text: str) -> int:
    """Cheap deterministic estimate used only for context admission."""
    return (len(text.encode("utf-8")) + 3) // 4


def item_key(item: dict[str, Any]) -> str:
    for key in ("key", "slug", "id", "sourceId"):
        value = item.get(key)
        if value:
            return str(value).strip()
    return ""


def item_text(item: dict[str, Any]) -> str:
    # contentPreview is intentionally absent: a server preview is an index, not
    # authoritative recalled content.
    for key in ("content", "text", "memory", "summary", "description", "title"):
        value = item.get(key)
        if value:
            return str(value).strip()
    return ""


def item_fingerprint(item: dict[str, Any]) -> str:
    return hashlib.sha256(item_text(item).encode("utf-8")).hexdigest()


def relevance_score(item: dict[str, Any]) -> float | None:
    for key in ("rrfScore", "score", "similarity"):
        value = item.get(key)
        if isinstance(value, (int, float)):
            return float(value)
    return None


def relevant_items(items: Iterable[dict[str, Any]], score_floor: float) -> list[dict[str, Any]]:
    selected = []
    for item in items:
        score = relevance_score(item)
        if score is not None and score < score_floor and not bool(item.get("queryMatched")):
            continue
        selected.append(item)
    return selected


def first_sentence(text: str, limit: int = INDEX_TITLE_CHARS) -> str:
    """The note's first sentence (or its first `limit` chars at a word boundary): a handle, never the rule body."""
    flat = " ".join(str(text or "").split())
    match = re.match(r"(.+?[.!?])(?:\s|$)", flat)
    head = match.group(1) if match else flat
    if len(head) <= limit:
        return head
    cut = head[:limit].rsplit(" ", 1)[0]
    return f"{cut}…"


def _title(item: dict[str, Any]) -> str:
    for key in ("title", "summary"):
        value = item.get(key)
        if value:
            return " ".join(str(value).split())
    return first_sentence(item_text(item))


def _index_entry(item: dict[str, Any]) -> dict[str, str]:
    key = item_key(item) or "unknown"
    entry = {
        "key": key,
        "title": _title(item),
        "expand": f'kynver_memory_search(key="{key}")',
    }
    why = item.get("_indexReason")
    if why:
        entry["why"] = str(why)
    return entry


# ─── Ambient plan: gate, long-note handles, snapshot age ─────────────────────

_SNAPSHOT_KEY = re.compile(r"handoff|snapshot|live-work|state-of-play|status-now", re.IGNORECASE)


def _metadata(item: dict[str, Any]) -> dict[str, Any]:
    meta = item.get("metadata")
    return meta if isinstance(meta, dict) else {}


def is_snapshot(item: dict[str, Any]) -> bool:
    """A state snapshot (handoff / live work / volatile state): true when written, history hours later."""
    meta = _metadata(item)
    if meta.get("volatile") is True or meta.get("memoryType") == "active_state" or item.get("volatile") is True:
        return True
    return bool(_SNAPSHOT_KEY.search(item_key(item)))


def item_age_hours(item: dict[str, Any], now: datetime) -> float | None:
    meta = _metadata(item)
    write_ops = meta.get("writeOps") if isinstance(meta.get("writeOps"), dict) else {}
    # Kynver search hits carry no row timestamps; the write time is metadata.writeOps.at / occurredAt.
    for raw in (item.get("updatedAt"), item.get("createdAt"), item.get("date"), write_ops.get("at"), meta.get("occurredAt")):
        if not raw:
            continue
        try:
            when = datetime.fromisoformat(str(raw).replace("Z", "+00:00").replace(" ", "T"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        return max(0.0, (now - when).total_seconds() / 3600)
    return None


def plan_ambient_items(
    items: Iterable[dict[str, Any]],
    *,
    gate: float,
    now: datetime | None = None,
    long_note_chars: int = DEFAULT_LONG_NOTE_CHARS,
    strong_score: float = DEFAULT_LONG_NOTE_STRONG_SCORE,
    snapshot_max_age_hours: float = DEFAULT_SNAPSHOT_MAX_AGE_HOURS,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split ranked recall hits into (rendered whole, INDEX-only handles) for the ambient block.

    Below `gate` a note is dropped (a query-matched note always passes). A note longer than `long_note_chars` is
    rendered whole only as the top hit with a score of `strong_score` or more; otherwise it is an INDEX handle
    (title or first sentence + kynver_memory_search(key=...)), never cut mid-text. A snapshot older than
    `snapshot_max_age_hours` is an INDEX handle with its age. Explicit search is unaffected.
    """
    now = now or datetime.now(UTC)
    whole: list[dict[str, Any]] = []
    index: list[dict[str, Any]] = []
    rank = 0
    for item in relevant_items(items, gate):
        text = display_text(item)
        if not text:
            continue
        score = relevance_score(item) or 0.0
        age = item_age_hours(item, now) if is_snapshot(item) else None
        if age is not None and age > snapshot_max_age_hours:
            index.append({**item, "_indexReason": f"snapshot from {int(age)} h ago"})
        elif len(text) > long_note_chars and not (rank == 0 and score >= strong_score):
            index.append({**item, "_indexReason": f"long note, {len(text):,} chars"})
        else:
            whole.append(item)
        rank += 1
    return whole, index


# A message made only of acknowledgement words needs no recalled notes (11 Nov: "Yes go ahead" got a full block).
_ACK_WORDS = frozenset(
    """yes yep yeah yup ok okay k sure fine great good perfect nice cool awesome thanks thank you ty thx please
    go ahead do it that this both all to the one first second third option approve approved agreed agree right correct
    exactly sounds looks works work makes sense got i see continue keep going next ship lol no not yet done forge
    morning night hi hello hey 1 2 3 4 a b c for me""".split()
)


def is_acknowledgement(text: str, max_words: int = 6) -> bool:
    words = re.findall(r"[a-z0-9']+", str(text or "").lower())
    if not words:
        return bool(str(text or "").strip())  # emoji-only reply
    return len(words) <= max_words and all(w.strip("'") in _ACK_WORDS for w in words)


_UNTRUSTED_STATES = ("unverified", "stale_verification")
_FIXED_TAG = "[FIXED by"
_REPLACED_TAG = "[REPLACED by"


def limitation_view(item: dict[str, Any]) -> dict[str, Any]:
    view = item.get("limitation")
    return view if isinstance(view, dict) else {}


def contradiction_view(item: dict[str, Any]) -> dict[str, Any]:
    """Kynver's view of a note a newer one replaced (or is flagged against)."""
    view = item.get("contradiction")
    return view if isinstance(view, dict) else {}


def staleness_flag(item: dict[str, Any]) -> str:
    """Mark a recalled current-state fact Kynver could not verify, so it is rechecked, not trusted.

    Kynver's read-time gate tags volatile memories (outages, PR/deploy state) with a
    verificationState and laneWarning; dropping them makes a stale state read as truth.
    Limitation (blocker) claims carry their own view: a fixed one must never read as a
    live blocker, an unverified one must be rechecked.
    """
    replaced = contradiction_view(item)
    if replaced.get("status") == "replaced":
        return f" (replaced by {replaced.get('replacedBy') or 'a newer note'}: history only, not current)"
    if replaced.get("status") == "needs_review" and replaced.get("side") == "older":
        return " (a newer note may contradict this one: prefer the newer note)"
    status = str(limitation_view(item).get("status") or "")
    if status == "fixed":
        return " (fixed limitation: history only, not a current blocker)"
    if status == "unverified":
        return " (unverified blocker with no linked fix: recheck before relying on it)"
    slim_note = item.get("note")
    if isinstance(slim_note, str) and slim_note.strip() and not replaced:
        # Slim (`view=notes`) search items carry the server's banner as a short `note`.
        return f" ({slim_note.strip()})"
    if str(item.get("verificationState") or "") not in _UNTRUSTED_STATES:
        return ""
    when = str(item.get("updatedAt") or item.get("createdAt") or "")[:10]
    noted = f" noted {when}" if when else ""
    return f" (current-state fact{noted}, unverified: recheck before acting on it)"


def display_text(item: dict[str, Any]) -> str:
    """Recalled text, led by a REPLACED / FIXED banner for a retired note even if the server omitted it."""
    text = item_text(item)
    replaced = contradiction_view(item)
    if replaced.get("status") == "replaced" and not text.startswith(_REPLACED_TAG):
        banner = str(replaced.get("banner") or "").strip() or f"REPLACED by {replaced.get('replacedBy') or 'a newer note'}. Out of date; do not use as current."
        return f"[{banner}] {text}"
    view = limitation_view(item)
    if view.get("status") != "fixed" or text.startswith(_FIXED_TAG):
        return text
    banner = str(view.get("banner") or "").strip()
    if not banner:
        when = str(view.get("fixedAt") or "")[:10]
        banner = f"FIXED by {view.get('fixedBy') or 'a linked fix'}{f' on {when}' if when else ''}: this limitation no longer applies."
    return f"[{banner}] {text}"


def fit_whole_items(
    items: Iterable[dict[str, Any]],
    *,
    token_budget: int,
    max_index_items: int,
    header: str = "## Kynver AgentOS Context\nAuthoritative runtime memory for Hermes Forge.",
    index_items: Iterable[dict[str, Any]] = (),
) -> WholeItemFit:
    """Render ranked items whole; skip an item when its complete line will not fit.

    `index_items` (from plan_ambient_items) go to the INDEX first, as handles, ahead of items that did not fit.
    """
    included: list[dict[str, Any]] = []
    omitted_items: list[dict[str, Any]] = []
    lines = [header]
    used = estimate_tokens(header)

    for item in items:
        text = display_text(item)
        if not text:
            omitted_items.append(item)
            continue
        key = item_key(item)
        suffix = f" [{key}]" if key else ""
        line = f"- {text}{suffix}{staleness_flag(item)}"
        cost = estimate_tokens("\n" + line)
        if used + cost <= token_budget:
            lines.append(line)
            used += cost
            included.append(item)
        else:
            omitted_items.append(item)

    candidate_index = [_index_entry(item) for item in [*index_items, *omitted_items][:max_index_items]]
    omitted: list[dict[str, str]] = []
    if candidate_index:
        index_lines = ["", "## INDEX — full memories available on demand"]
        # Index entries are small metadata handles. Respect the same budget by
        # adding only complete lines; never evict or cut an included memory.
        for line in index_lines:
            cost = estimate_tokens("\n" + line)
            if used + cost > token_budget:
                return WholeItemFit(
                    included=included,
                    omitted=omitted,
                    markdown="\n".join(lines) if included else "",
                    estimated_tokens=used,
                )
            lines.append(line)
            used += cost
        for row in candidate_index:
            title = f" — {row['title']}" if row["title"] else ""
            why = f" ({row['why']})" if row.get("why") else ""
            line = f"- `{row['key']}`{title}{why}; expand with `{row['expand']}`"
            cost = estimate_tokens("\n" + line)
            if used + cost > token_budget:
                break
            lines.append(line)
            used += cost
            omitted.append(row)

    markdown = "\n".join(lines) if included or omitted else ""
    return WholeItemFit(included=included, omitted=omitted, markdown=markdown, estimated_tokens=used)
