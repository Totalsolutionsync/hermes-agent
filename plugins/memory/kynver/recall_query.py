"""The search text for automatic memory recall, built from the owner's own words.

Auto-recall used to search on the whole user turn. On 12 Dec 2026, 31 of 77 logged
``retrieval_miss`` rows over 7 days were not questions at all: a reply-quote header
(``[Replying to assistant message from ...: "**Forge: the last 10 updates** ..."]``),
a harness/wake notice (``[Kynver report answers]``, ``[ASYNC DELEGATION ...``, a pasted
tool result), test traffic (``[BUG SWEEP 1212] ...``) or an ack. Each one was counted as
a memory miss and pushed L1 memory health to "degraded".

Plain string handling only (budget-first rule): no model call, nothing added to the prompt.

``recall_query(message)`` returns ``RecallQuery(text, skip, test)``:
  * ``skip`` set  -> do not search and do not log a miss (``system_notice`` / ``ack`` / ``empty``)
  * ``text``      -> the owner's words, with the reply quote, ``<memory-context>`` blocks,
                     attachment notes and Kynver relay framing removed; a very short reply
                     ("why?", "do that one") gets the quoted message's opening words as topic
  * ``test``      -> the turn is labelled test traffic; misses are tagged ``testTraffic``
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .context import is_acknowledgement
from .quality_feedback import _CRON_PREFIX, _MEMORY_CONTEXT_RE, _OUT_OF_BAND_RE, is_system_message, is_test_turn

SKIP_SYSTEM_NOTICE = "system_notice"
SKIP_ACK = "ack"
SKIP_EMPTY = "empty"

# Below this many words the reply alone has no topic, so the quoted message supplies one.
SHORT_REPLY_WORDS = 4
QUOTE_TOPIC_WORDS = 24
MAX_QUERY_CHARS = 600

# Harness-written turns that is_system_message() does not know yet (wake notices,
# report-answer relays, worker/reminder pings, pasted tool output).
_EXTRA_NOTICE_RE = re.compile(
    r"^\s*(?:"
    r"\[(?:Kynver report answers|worker (?:finished|failed|done|stopped)|Reminder|REMINDER|Background process"
    r"|Scheduled reminder|Cron|CRON|Wake|WAKE|Subagent|SUBAGENT|Task (?:finished|complete))\b"
    r"|Result of [a-z][a-z0-9_]*:"
    r"|[a-z][a-z0-9]*(?:_[a-z0-9]+)+: [A-Z]"  # a tool's own description, e.g. "estimator_create_x: Create ..."
    r")",
)
# QA probes typed by workers, not the owner: "[BUG SWEEP 1212] ...", "Chat QA A (worker ...", "ORDER TEST 1 of 2".
_TEST_TRAFFIC_RE = re.compile(
    r"^\s*(?:\[BUG SWEEP\b|Chat QA\b|ORDER TEST\b|\[?QA PROBE\b|\[PARITY\b)", re.IGNORECASE
)
# Leading reply header, with or without a closing quote (Telegram/web wrappers truncate the quote).
_REPLY_HEADER_RE = re.compile(
    r'^\s*\[Replying to(?: [^\n":]*?)?(?: from [^\n"]*?)?: "(?P<quote>.*?)"\]\s*(?=\n|$)\s*'
    r'|^\s*\[Replying to(?: [^\n":]*?)?(?: from [^\n"]*?)?: "(?P<open>.*)$',
    re.DOTALL,
)
# Attachment notes anywhere in the line: "[Image attached at: /path...]", '[Attached picture "x.jpg" (...)]'.
_ATTACHMENT_INLINE_RE = re.compile(
    r"\[(?:Image|File|Document|Video|Audio|Attachment|Attached|Screenshot|Voice)\b[^\]\n]*\]?", re.IGNORECASE
)
_LOCAL_PATH_RE = re.compile(r"(?:/home|/mnt|/tmp|[A-Za-z]:\\)\S*")
_MARKDOWN_RE = re.compile(r"[*_`#>|]+")
_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'’-]*")


@dataclass(frozen=True)
class RecallQuery:
    text: str = ""
    skip: str = ""
    test: bool = False


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(text or "")


def _split_reply(text: str) -> tuple[str, str]:
    """``(own words, quoted text)``; a reply header whose quote never closes is all quote."""
    m = _REPLY_HEADER_RE.match(text)
    if not m:
        return text, ""
    if m.group("quote") is not None:
        return text[m.end():], m.group("quote")
    return "", m.group("open") or ""


def _strip_framing(text: str) -> str:
    try:  # Kynver relay hints, report-answer framing, line-level attachment markers
        from agent.relay_text import owner_words

        text = owner_words(text)
    except Exception:
        pass
    text = _ATTACHMENT_INLINE_RE.sub(" ", text)
    text = _LOCAL_PATH_RE.sub(" ", text)
    return " ".join(text.split())


def _quote_topic(quote: str) -> str:
    """Opening words of the quoted message, minus markdown and boilerplate headers."""
    text = _MARKDOWN_RE.sub(" ", _strip_framing(quote))
    return " ".join(_words(text)[:QUOTE_TOPIC_WORDS])


def recall_query(message: str) -> RecallQuery:
    text = message or ""
    oob = _OUT_OF_BAND_RE.match(text)
    if oob:
        text = oob.group(1)
    text = _MEMORY_CONTEXT_RE.sub(" ", text).strip()
    if not text:
        return RecallQuery(skip=SKIP_EMPTY)
    if text.startswith(_CRON_PREFIX):
        # A cron job's prompt is its task: keep recalling on it exactly as before. Its misses
        # are already dropped by _record_miss (platform/system check), its hits still count.
        return RecallQuery(text=text)
    if is_system_message(text) or _EXTRA_NOTICE_RE.match(text):
        return RecallQuery(skip=SKIP_SYSTEM_NOTICE)
    test = bool(_TEST_TRAFFIC_RE.match(text) or is_test_turn(text))

    own, quote = _split_reply(text)
    own = _strip_framing(own)
    if own and (is_system_message(own) or _EXTRA_NOTICE_RE.match(own)):
        return RecallQuery(skip=SKIP_SYSTEM_NOTICE)
    if own and is_acknowledgement(own):
        return RecallQuery(skip=SKIP_ACK, test=test)
    if not _words(own):  # wrapper, notice framing or attachment only: nothing the owner asked
        return RecallQuery(skip=SKIP_EMPTY, test=test)
    if len(_words(own)) < SHORT_REPLY_WORDS and quote:
        topic = _quote_topic(quote)
        own = f"{topic} {own}".strip() if topic else own
    return RecallQuery(text=own[:MAX_QUERY_CHARS], test=test)
