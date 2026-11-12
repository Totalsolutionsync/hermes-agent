"""Kynver context diet (forge-compaction-thrash-fix-1111): Forge's Main chat compacted ~100 times a day.

Each test drives the real core entry point after ``apply_context_diet()``:
- worker-finished notices (``format_process_notification``) stay <= 1.5 KB and name a file holding the rest;
- oversized "[Automatic repair]" / "[Kynver report answers]" turns are capped, owner answers kept verbatim;
- ``todo_list`` results and the post-compaction list render one line per item, hydration still restores
  full items;
- the compaction summary drops "Detailed Session Log", keeps the body under 5,000 tokens and carries a
  code-built ledger of unanswered user messages across compactions, word for word.

Red check: with KYNVER_NOTICE_CAP / KYNVER_TODO_COMPACT / KYNVER_SUMMARY_DIET=false the ports are not applied
and these tests fail on core behaviour.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import agent.context_compressor as cc
import tools.process_registry_notifications as prn
from tools import todo_tool
from plugins.memory.kynver import context_diet, notice_cap, summary_diet, todo_compact

@pytest.fixture
def diet(tmp_path, monkeypatch):
    """Apply the ports into an isolated HERMES_HOME; undo them afterwards."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    context_diet.remove_context_diet()  # start from core behaviour whatever ran before
    ctx = MagicMock()
    report = context_diet.apply_context_diet(ctx)
    yield {"report": report, "ctx": ctx, "home": tmp_path}
    context_diet.remove_context_diet()


# --- worker-finished notices ------------------------------------------------------------------------------

FOR_WILL = ("## For Will\nThe Flock v7 report is ready: 3 ideas to approve or skip.\n"
            "One decision: pick the episode order in the report: https://www.kynver.com/reports/86c5f434-dc87-492b-ab22-05fcac47acaf\n")


def _big_result() -> str:
    log = "\n".join(f"- step {i}: ran terminal(ls -la /tmp/x{i}) and read 4000 bytes of output" for i in range(220))
    return (f"KYNVER_REPORT: https://www.kynver.com/reports/86c5f434-dc87-492b-ab22-05fcac47acaf\n\n"
            f"# flock-yakima-review-fable-1111\nSTATUS: done.\n{log}\n"
            f"Wrote /home/pizop/forge-work/workers/flock-yakima-review-fable-1111/REPORT.md\n\n{FOR_WILL}")


def _batch_event(summary: str) -> dict:
    return {"type": "async_delegation", "delegation_id": "deleg_163d0241", "is_batch": True,
            "dispatched_at": 1_700_000_000, "completed_at": 1_700_003_600, "role": "leaf",
            "model": "claude-opus-5-5", "goals": ["Review the Flock Yakima series and publish v7"],
            "results": [{"task_index": 0, "status": "completed", "summary": summary, "duration_seconds": 3540,
                         "live_transcript": "/home/pizop/.hermes/cache/delegation/live/deleg_163d0241/task-0.log"}]}


def test_worker_notice_is_capped_and_keeps_what_forge_acts_on(diet):
    assert diet["report"]["parts"]["notice_cap"]["status"] == "applied"
    evt = _batch_event(_big_result())
    text = prn.format_process_notification(evt)
    assert len(text) <= notice_cap.NOTICE_CAP_CHARS, len(text)
    assert text.startswith("[ASYNC DELEGATION BATCH COMPLETE — deleg_163d0241]")
    assert "status=completed" in text and "Review the Flock Yakima series" in text
    assert "For Will: The Flock v7 report is ready" in text
    assert "Report: https://www.kynver.com/reports/86c5f434-dc87-492b-ab22-05fcac47acaf" in text
    assert "REPORT.md: /home/pizop/forge-work/workers/flock-yakima-review-fable-1111/REPORT.md" in text
    assert "task-0.log" in text
    full_path = next(line.split(": ", 1)[1] for line in text.splitlines() if line.startswith("Full notice: "))
    saved = Path(full_path).read_text(encoding="utf-8")
    assert "step 219" in saved and len(saved) > 10_000  # nothing lost: the whole notice is on disk


def test_worker_notice_without_for_will_keeps_first_600_chars(diet):
    summary = "Result head: " + "x" * 9000
    text = prn.format_process_notification(_batch_event(summary))
    assert len(text) <= notice_cap.NOTICE_CAP_CHARS
    assert "Result head: " + "x" * 400 in text


def test_small_notice_and_many_task_batch(diet):
    small = _batch_event("All done, nothing to report.")
    assert prn.format_process_notification(small) == prn._format_async_delegation.__wrapped__(small)
    evt = _batch_event("")
    evt["goals"] = [f"task {i}" for i in range(12)]
    evt["results"] = [{"task_index": i, "status": "completed", "summary": "r" * 3000} for i in range(12)]
    assert len(prn.format_process_notification(evt)) <= notice_cap.NOTICE_CAP_CHARS


def test_automatic_repair_turn_keeps_instruction_and_800_chars(diet):
    reply = "Q" * 5000
    text = ('[Automatic repair] Your reply to Kynver Ai at 2026-11-11 21:08 UTC failed: took too long (relay_cap).\n'
            'Evidence: code turn_stale; what they saw: "The reply didn\'t finish. Try again."; ran 1132 s.\n'
            f'They asked: "{reply}"\n'
            "Find the cause and fix what you can. Then write them one short update.")
    out = notice_cap.cap_kynver_turn_text(text)
    assert len(out) <= notice_cap.NOTICE_CAP_CHARS
    assert out.startswith("[Automatic repair] Your reply to Kynver Ai")
    assert "Find the cause and fix what you can." in out and "Q" * 800 in out and "Q" * 801 not in out
    hook = notice_cap.pre_gateway_dispatch_cap(event=MagicMock(text=text))
    assert hook == {"action": "rewrite", "text": out}
    assert notice_cap.pre_gateway_dispatch_cap(event=MagicMock(text="hi")) is None
    registered = [c.args[0] for c in diet["ctx"].register_hook.call_args_list]
    assert "pre_gateway_dispatch" in registered and "transform_tool_result" in registered


def test_report_answers_keep_answers_verbatim_and_drop_echoed_body(diet):
    answer = "None of these — I like b the most " + "but polish it " * 40
    text = ("[Kynver report answers] The owner sent 1 item on your report in Kynver.\n"
            "- Review round: Kynver Ai finished reviewing “Audit” v2 and sent 1 item (review 4723).\n"
            f"  1. [answer] “Which design?”: {answer} (commentId 06d6 askId one-list-pick)\n\n"
            "Act on each one now: an approval is the go-ahead.\n\n"
            "Report body follows:\n" + "body text " * 400)
    out = notice_cap.cap_kynver_turn_text(text)
    assert answer in out and "Act on each one now" in out and "body text body text" not in out


# --- to-do output -----------------------------------------------------------------------------------------

def _items(n=45) -> list[dict]:
    items = [{"id": "list-forge", "content": "FORGE'S TO-DOS (Forge and its workers; nothing for Will)",
              "status": "in_progress"}]
    for i in range(n - 1):
        items.append({"id": f"hermes-todo:h7b597f63999e{i:02d}:forge-item-{i}-1107",
                      "content": f"Item {i}: " + "land the PR, run the GhostFrame gate, phone check at 390x844 " * 2,
                      "status": "pending" if i % 3 else "in_progress", "parent": "list-forge" if i < 5 else None})
    return [{k: v for k, v in item.items() if v is not None} for item in items]


def test_todo_result_renders_one_line_per_item_and_shows_full_text_on_request(diet):
    full = todo_tool._todo_payload(_items(), 7)
    out = todo_compact.transform_todo_result(tool_name="todo_list", args={}, result=full)
    data = json.loads(out)
    lines = data["list"].splitlines()
    assert len(lines) == 45 and "todos" not in data
    assert all(len(line.split(": ", 1)[1]) <= todo_compact.LINE_TEXT_CHARS for line in lines)
    assert len(out) < len(full) / 2, (len(out), len(full))
    print(f"todo_list 45 items: core {len(full)} chars -> compact {len(out)} chars")
    one = json.loads(todo_compact.transform_todo_result(
        tool_name="todo_list", args={"show": "hermes-todo:h7b597f63999e03:forge-item-3-1107"}, result=full))
    assert one["item"]["content"] == _items()[4]["content"]  # full text, not cut
    assert todo_compact.transform_todo_result(tool_name="todo_list", args={"show": "all"}, result=full) is None
    assert todo_compact.transform_todo_result(tool_name="terminal", args={}, result=full) is None
    assert "show" in todo_tool.TODO_SCHEMA["parameters"]["properties"]


def test_compact_todo_result_still_hydrates_full_items(diet):
    from run_agent import AIAgent

    items = _items()
    full = todo_tool._todo_payload(items, 7)
    compact = todo_compact.transform_todo_result(tool_name="todo_list", args={}, result=full)
    history = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "todo_list", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": compact},
    ]
    agent = AIAgent.__new__(AIAgent)
    todos, revision = agent._latest_todo_response(history)
    assert revision == 7 and todos[3]["content"] == items[3]["content"]
    for f in (diet["home"] / "kynver" / "state" / "todo_full").glob("*.json"):
        f.unlink()
    assert agent._latest_todo_response(history) is None  # never falls back to an older list


def test_preserved_list_after_compaction_is_one_line_per_item(diet):
    store = todo_tool.TodoStore()
    store.write(_items())
    text = store.format_for_injection()
    lines = text.splitlines()
    assert lines[0] == todo_tool.TODO_INJECTION_HEADER
    assert len([line for line in lines[1:] if line.lstrip().startswith(("▶", "○"))]) == 45
    core = todo_tool.TodoStore.format_for_injection.__wrapped__(store)
    assert all(len(line.split(": ", 1)[1]) <= todo_compact.LINE_TEXT_CHARS for line in lines[1:-1])
    assert len(text) < len(core) * 0.7, (len(text), len(core))
    print(f"preserved list 45 items: core {len(core)} chars -> compact {len(text)} chars")


# --- summary budget + open asks ---------------------------------------------------------------------------

Q1 = "Can you also check why the Frame upload failed last night?\nIt said 'quota' — is that the API or the channel?"
Q2 = "And what's the status of the Yakima review?"


def _compressor():
    with patch("agent.context_compressor.get_model_context_length", return_value=200000):
        c = cc.ContextCompressor(model="main-model", provider="main-provider", quiet_mode=True,
                                 base_url="https://main.example/v1", api_key="sk-x")
    c.context_length = 200000
    return c


def _llm_returning(text):
    ok = MagicMock()
    ok.choices = [MagicMock()]
    ok.choices[0].message.content = text
    return ok


def _llm_summary(n_actions: int) -> str:
    actions = "\n".join(f"{i}. PATCH file_{i}.py — fixed the thing number {i} in detail [tool: patch]"
                        for i in range(1, n_actions + 1))
    session_log = "\n".join(f"- 10:{i:02d} ran step {i} with a long explanation of everything" for i in range(200))
    return (f"## Historical Task Snapshot\nNone\n\n## Goal\nKeep Forge working.\n\n"
            f"## Completed Actions\n{actions}\n\n## Active State\nAll good.\n\n"
            f"## Detailed Session Log (oldest first)\n{session_log}\n\n## Critical Context\nNothing.\n")


def test_open_asks_q1_survives_two_compactions_word_for_word(diet):
    assert diet["report"]["parts"]["summary_diet"]["status"] == "applied"
    c = _compressor()
    region1 = [
        {"role": "user", "content": Q1},
        {"role": "user", "content": Q2},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "t1", "type": "function", "function": {"name": "terminal", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "t1", "content": "review: done"},
        {"role": "assistant", "content": "The Yakima review is done; the report is live."},
        {"role": "user", "content": "[ASYNC DELEGATION BATCH COMPLETE — deleg_1]\nworker finished"},
        {"role": "assistant", "content": "Noted the worker result."},
    ]
    with patch("agent.context_compressor.call_llm", return_value=_llm_returning(_llm_summary(300))):
        first = c._generate_summary(region1)
    assert summary_diet.OPEN_ASKS_HEADING in first
    assert "> " + Q1.replace("\n", "\n> ") in first  # verbatim
    assert Q2 not in first.split(summary_diet.OPEN_ASKS_HEADING)[1]
    assert "Detailed Session Log" not in first

    region2 = [
        {"role": "user", "content": "Thanks. Post the Flock link in Main please."},
        {"role": "assistant", "content": "Posted the Flock link in Main."},
        {"role": "user", "content": "[Kynver report answers] The owner sent 1 item on your report in Kynver."},
        {"role": "assistant", "content": "Answered the report item."},
    ]
    with patch("agent.context_compressor.call_llm", return_value=_llm_returning(_llm_summary(40))) as llm:
        second = c._generate_summary(region2)
    prompt = llm.call_args.kwargs["messages"][0]["content"] if llm.call_args.kwargs.get("messages") else str(llm.call_args)
    assert "Detailed Session Log" not in prompt
    ledger = second.split(summary_diet.OPEN_ASKS_HEADING)[1]
    assert "> " + Q1.replace("\n", "\n> ") in ledger  # still there, word for word
    assert Q2 not in ledger and "Post the Flock link" not in ledger
    asks = summary_diet.parse_open_asks(second)
    assert [a["text"] for a in asks] == [Q1]

    region3 = [
        {"role": "user", "content": "Any news?"},
        {"role": "assistant", "content": f"Yes — {asks[0]['id']}: the Frame upload hit the channel's daily quota."},
    ]
    with patch("agent.context_compressor.call_llm", return_value=_llm_returning(_llm_summary(5))):
        third = c._generate_summary(region3)
    assert summary_diet.OPEN_ASKS_HEADING not in third  # tagged reply closed Q1; "Any news?" was answered


def test_summary_body_is_capped_at_5000_tokens(diet):
    c = _compressor()
    assert c._compute_summary_budget([{"role": "user", "content": "x" * 400_000}]) <= summary_diet.LLM_SUMMARY_TOKENS
    with patch("agent.context_compressor.call_llm", return_value=_llm_returning(_llm_summary(900))):
        out = c._generate_summary([{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}])
    body = out[out.find("\n## Historical Task Snapshot") + 1:]
    assert len(body) <= summary_diet.SUMMARY_BODY_CHARS + 600, len(body)
    assert "900. PATCH file_900.py" in body  # newest actions kept
    assert "1. PATCH file_1.py —" not in body  # oldest dropped first
    assert "Detailed Session Log" not in body


def test_unanswered_question_before_answered_one_stays_open():
    msgs = [{"role": "user", "content": Q1}, {"role": "user", "content": Q2},
            {"role": "assistant", "content": "Yakima is done."}]
    asks, dropped = summary_diet.update_open_asks([], msgs)
    assert [a["text"] for a in asks] == [Q1] and dropped == 0
    rendered = summary_diet.render_open_asks(asks)
    assert summary_diet.parse_open_asks(rendered)[0]["text"] == Q1
    # A reply to a worker notice does not answer the user.
    asks2, _ = summary_diet.update_open_asks(asks, [
        {"role": "user", "content": "[ASYNC DELEGATION BATCH COMPLETE — d]\nx"},
        {"role": "assistant", "content": "ok"}])
    assert [a["text"] for a in asks2] == [Q1]


def test_recent_message_window_is_capped(diet, monkeypatch):
    c = _compressor()
    c.context_length = 1_000_000
    c.threshold_tokens = 100_000
    assert c.tail_token_budget == summary_diet.TAIL_CAP_TOKENS  # core default here: 25,000
