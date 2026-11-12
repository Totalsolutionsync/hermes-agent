"""Ambient memory block diet (memory-recall-block-diet-1111, 12 Nov 2026).

Forge's Main chat got a memory block on 252 of 252 turns (median 3.1 KB, max 7.9 KB), long notes went in whole,
a 3.4 KB handoff snapshot was injected 29 times in a day, and the header called everything authoritative.
"""
from datetime import datetime, timedelta, timezone, UTC

from plugins.memory.kynver.context import (
    AMBIENT_HEADER,
    DEFAULT_LONG_NOTE_CHARS,
    estimate_tokens,
    fit_whole_items,
    plan_ambient_items,
)

NOW = datetime(2026, 11, 12, 16, 0, tzinfo=UTC)


def _item(key, text, score=0.8, **extra):
    return {"slug": key, "content": text, "rrfScore": score, **extra}


def test_header_is_honest_about_unverified_notes():
    fit = fit_whole_items([_item("a", "Will prefers short replies.")], token_budget=2000, max_index_items=8, header=AMBIENT_HEADER)
    assert "Authoritative" not in fit.markdown
    assert "leads to check, not facts" in fit.markdown


def test_gate_drops_low_scores_and_returns_nothing_when_nothing_passes():
    whole, index = plan_ambient_items([_item("a", "x", 0.004), _item("b", "y", 0.003)], gate=0.01, now=NOW)
    assert whole == [] and index == []
    whole, index = plan_ambient_items([_item("a", "x", 0.5), _item("b", "y", 0.003)], gate=0.01, now=NOW)
    assert [i["slug"] for i in whole] == ["a"] and index == []


def test_query_matched_note_passes_the_gate():
    whole, _ = plan_ambient_items([_item("a", "x", 0.001, queryMatched=True)], gate=0.01, now=NOW)
    assert [i["slug"] for i in whole] == ["a"]


def test_long_note_is_a_handle_unless_it_is_a_strong_top_hit():
    long_text = "Handoff: Fable plans, Opus builds. " + "Live work line. " * 120
    assert len(long_text) > DEFAULT_LONG_NOTE_CHARS
    whole, index = plan_ambient_items([_item("short", "A short rule.", 0.9), _item("long", long_text, 0.8)], gate=0.01, now=NOW)
    assert [i["slug"] for i in whole] == ["short"]
    assert [i["slug"] for i in index] == ["long"]
    whole, index = plan_ambient_items([_item("long", long_text, 0.9), _item("short", "A short rule.", 0.5)], gate=0.01, now=NOW, strong_score=0.6)
    assert [i["slug"] for i in whole] == ["long", "short"]
    whole, index = plan_ambient_items([_item("long", long_text, 0.3)], gate=0.01, now=NOW, strong_score=0.6)
    assert whole == [] and [i["slug"] for i in index] == ["long"]


def test_old_snapshot_is_index_only_with_its_age():
    made = (NOW - timedelta(hours=14)).isoformat()
    snap = _item("forge-handoff-opus-to-fable-1111", "Handoff at 01:20: live work list.", 0.9, metadata={"volatile": True}, createdAt=made)
    whole, index = plan_ambient_items([snap], gate=0.01, now=NOW)
    assert whole == []
    assert index[0]["slug"] == "forge-handoff-opus-to-fable-1111"
    fit = fit_whole_items(whole, token_budget=2000, max_index_items=8, header=AMBIENT_HEADER, index_items=index)
    assert "snapshot from 14 h ago" in fit.markdown
    assert 'kynver_memory_search(key="forge-handoff-opus-to-fable-1111")' in fit.markdown


def test_fresh_snapshot_is_still_served_whole():
    snap = _item("worker:x", "Running now.", 0.9, metadata={"volatile": True}, createdAt=(NOW - timedelta(hours=2)).isoformat())
    whole, index = plan_ambient_items([snap], gate=0.01, now=NOW)
    assert [i["slug"] for i in whole] == ["worker:x"] and index == []


def test_index_entry_has_title_or_first_sentence():
    long_text = "WSL compaction is automatic; never ask Will. " + "Detail. " * 300
    fit = fit_whole_items([], token_budget=2000, max_index_items=8, header=AMBIENT_HEADER, index_items=[_item("wsl", long_text)])
    assert "WSL compaction is automatic; never ask Will." in fit.markdown
    assert "Detail. Detail." not in fit.markdown


def test_size_budget_for_a_fixture_turn():
    """A five-note turn with one long note and one old snapshot stays under 450 tokens."""
    made = (NOW - timedelta(hours=30)).isoformat()
    items = [
        _item("rule-a", "Never post file paths to Will; link the Kynver report.", 0.9),
        _item("long-b", "Long runbook. " + "Step. " * 400, 0.7),
        _item("snap-c", "Handoff snapshot. " + "Live item. " * 60, 0.6, metadata={"volatile": True}, createdAt=made),
        _item("fact-d", "GhostFrame runs heavy checks.", 0.5),
        _item("junk-e", "Unrelated.", 0.002),
    ]
    whole, index = plan_ambient_items(items, gate=0.01, now=NOW)
    fit = fit_whole_items(whole, token_budget=2000, max_index_items=8, header=AMBIENT_HEADER, index_items=index)
    assert fit.estimated_tokens <= 450, fit.markdown
    assert estimate_tokens(fit.markdown) <= 450


def test_slim_view_note_with_replaced_banner_keeps_the_warning():
    from plugins.memory.kynver.context import display_text, staleness_flag

    slim = {"slug": "old-rule", "memoryType": "decision", "date": "2026-11-01 10:00", "content": "Use Vercel.", "note": "REPLACED by new-rule: out of date"}
    line = f"- {display_text(slim)}{staleness_flag(slim)}"
    assert "REPLACED by new-rule" in line


def test_acknowledgements_get_no_block_but_questions_do():
    from plugins.memory.kynver.context import is_acknowledgement

    for text in ["yes", "Yes do it", "thanks!", "ok go ahead", "option 2", "👍", "sounds good", "approved"]:
        assert is_acknowledgement(text), text
    for text in [
        "what time and where is the first shoot today?",
        "Yes go ahead and remember to use cloud workers when you can",
        "did we finish the workbench tab for Qwen",
        "what runs on Forge's own box",
    ]:
        assert not is_acknowledgement(text), text


def test_snapshot_age_comes_from_the_hit_metadata_write_time():
    """Kynver search hits have no createdAt; the write time is metadata.writeOps.at (or occurredAt)."""
    made = (NOW - timedelta(hours=20)).isoformat()
    snap = _item("forge-handoff-x", "Handoff.", 0.9, metadata={"volatile": True, "writeOps": {"at": made}})
    whole, index = plan_ambient_items([snap], gate=0.01, now=NOW)
    assert whole == [] and index[0]["_indexReason"] == "snapshot from 20 h ago"
    occurred = _item("worker:y", "Running.", 0.9, metadata={"memoryType": "active_state", "occurredAt": made})
    assert plan_ambient_items([occurred], gate=0.01, now=NOW)[0] == []
