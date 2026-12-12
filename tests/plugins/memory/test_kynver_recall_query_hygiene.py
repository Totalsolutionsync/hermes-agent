"""memory-recall-query-hygiene: auto-recall searches on the owner's words, and notices,
acks and reply-quote headers never become retrieval misses.

Every query below is a real ``retrieval_miss`` queryText logged 5-12 Dec 2026 (L1 memory
health "degraded", score 0, on 94 used / 30 missed).
"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from plugins.memory.kynver import KynverMemoryProvider
from plugins.memory.kynver.recall_query import (
    SKIP_ACK,
    SKIP_EMPTY,
    SKIP_SYSTEM_NOTICE,
    recall_query,
)

FORGE_REPLY = (
    '[Replying to assistant message from 2026-12-12 16:17 UTC: "**Forge: the last 10 updates** '
    "**What happened** - Memory health repair merged (#6571) - Keyboard fix landed\"]\n\n"
)


def test_reply_quote_header_is_not_the_query():
    q = recall_query(FORGE_REPLY + "Why is the keyboard still dropping on my phone when I type?")
    assert q.text == "Why is the keyboard still dropping on my phone when I type?"
    assert "Forge" not in q.text and "Replying" not in q.text


def test_unterminated_reply_quote_alone_is_skipped():
    # The 12 Dec 17:23Z miss (cmxkoochc000602rvwh74c1sb): the wrapper was all that was searched.
    q = recall_query('[Replying to assistant message from 2026-12-12 16:17 UTC: "**Forge: the last 10 updates** **What happened** - ')
    assert q.skip == SKIP_EMPTY
    assert "Replying" not in q.text


def test_short_reply_uses_quoted_topic_plus_reply():
    q = recall_query(FORGE_REPLY + "why?")
    assert q.text.endswith("why?")
    assert "Forge the last 10 updates" in q.text
    assert "**" not in q.text and "Replying" not in q.text


@pytest.mark.parametrize("ack", ["ok", "thanks", "yes please", "Ok thanks!", "👍"])
def test_acks_skip(ack):
    assert recall_query(ack).skip == SKIP_ACK


def test_ack_reply_to_quote_skips():
    assert recall_query(FORGE_REPLY + "yes please").skip == SKIP_ACK


@pytest.mark.parametrize(
    "notice",
    [
        "[Kynver report answers] The owner sent 1 item on your report in Kynver. - Review round: Kynver Ai finished",
        "[ASYNC DELEGATION BATCH COMPLETE] 3 tasks finished",
        "[worker finished] memory-recall-hygiene-1212: done",
        "[Reminder] check the deploy",
        'Result of estimator_job: {"ok":false,"error":"lines.upsert.0.name: Invalid input"}',
        "estimator_create_replacement: Create a full roof replacement estimate from measurements.",
        "[System: background process proc_1 exited]",
    ],
)
def test_system_notices_skip(notice):
    assert recall_query(notice).skip == SKIP_SYSTEM_NOTICE


def test_memory_context_and_attachment_notes_are_stripped():
    q = recall_query(
        "<memory-context>## Kynver memory\n- old note about roofs</memory-context>\n"
        "Highlighting is still an issue also to copy a section "
        "[Image attached at: /home/pizop/.hermes/cache/documents/native-img_1.jpg]"
    )
    assert q.text == "Highlighting is still an issue also to copy a section"


def test_attached_picture_note_is_stripped():
    q = recall_query('What is this authentic an required [Attached picture "20261211_123200.jpg" (image/jpeg)]')
    assert q.text == "What is this authentic an required"


def test_bug_sweep_is_tagged_test_traffic():
    q = recall_query("[BUG SWEEP 1212] chat — short test: reply with just the word HERON-12.")
    assert q.test and not q.skip


def test_real_question_passes_through_unchanged():
    msg = "What did we find out about public leader boards for memeory ar there any we can go get on?"
    assert recall_query(msg).text == msg


def test_out_of_band_wrapper_keeps_owner_words():
    msg = "[OUT-OF-BAND USER MESSAGE — from the user]\nWhat is the tecta report status?\n[/OUT-OF-BAND USER MESSAGE]"
    assert recall_query(msg).text == "What is the tecta report status?"


# ---- provider wiring -------------------------------------------------------


class _Provider(KynverMemoryProvider):
    _feedback_allowed = True  # type: ignore[assignment]
    _memory_disabled = False  # type: ignore[assignment]


def _provider():
    p = _Provider.__new__(_Provider)
    p._platform = "telegram"
    p._feedback = MagicMock()
    p._session_id = "s1"
    p._turn_number = 1
    return p


@pytest.mark.parametrize(
    "query",
    [
        '[Replying to assistant message from 2026-12-12 16:17 UTC: "**Forge: the last 10 updates** **What happened** - ',
        "[Kynver report answers] The owner sent 1 item on your report in Kynver.",
        "thanks",
    ],
)
def test_non_questions_never_record_a_miss(query):
    p = _provider()
    p._record_miss(query, "empty")
    p._feedback.record.assert_not_called()


def test_real_question_still_records_a_miss():
    p = _provider()
    p._record_miss("Have we finished catching up with our architecture and security reports for tecta?", "empty")
    p._feedback.record.assert_called_once()
    assert p._feedback.record.call_args.kwargs["metadata"].get("testTraffic") is None


def test_bug_sweep_miss_is_marked_test_traffic():
    p = _provider()
    p._record_miss("[BUG SWEEP 1212] Code test: reply with ONLY a fenced python code block", "empty")
    assert p._feedback.record.call_args.kwargs["metadata"]["testTraffic"] is True


def test_prefetch_searches_owner_words_not_the_wrapper():
    p = _provider()

    seen = []

    class Guard:
        def fresh(self, q):
            seen.append(q)
            return {"items": []}

    p._prefetch_guard = Guard()
    p._seen_memory_fingerprints = {}
    p._record_retrieval = MagicMock()
    p._prefetch_recall(FORGE_REPLY + "Why is the keyboard still dropping on my phone when I type?")
    assert seen == ["Why is the keyboard still dropping on my phone when I type?"]


def test_prefetch_skips_notice_without_search():
    p = _provider()

    p._prefetch_guard = MagicMock()
    assert p._prefetch_recall("[Kynver report answers] The owner sent 1 item on your report.") == ""
    p._prefetch_guard.fresh.assert_not_called()
    assert p._recall_skips == {"system_notice": 1}


def test_cron_prompt_is_still_searched():
    # Cron jobs keep auto-recall: their prompt is the task (their misses were already dropped).
    cron = "[IMPORTANT: You are running as a scheduled cron job. DELIVERY: ...]\n\nSummarise the tecta security reports."
    q = recall_query(cron)
    assert not q.skip and q.text == cron
