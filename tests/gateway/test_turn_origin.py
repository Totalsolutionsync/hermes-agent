"""A turn Hermes starts itself carries ``turn_origin: system_notice``; a person's turn carries none.

A client that mirrors session replies (the Kynver bridge) routes a machine-triggered turn's reply to
its Updates tab instead of the person's main chat, so the marker must reach (a) the wake self-post's
request body, (b) the api_server response, and (c) the persisted user row of every self-injected turn.
"""
import json
from unittest.mock import MagicMock, patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.api_server import APIServerAdapter
from gateway.platforms.event import MessageEvent
from gateway.session import SessionSource
from gateway.turn_origin import (
    TURN_ORIGIN_BODY_FIELD, TURN_ORIGIN_HEADER, TURN_ORIGIN_SYSTEM_NOTICE, parse_turn_origin, turn_origin_metadata)


def _event(**kwargs):
    return MessageEvent(text="x", source=SessionSource(platform=Platform.TELEGRAM, chat_id="c"), **kwargs)


def test_only_self_started_events_are_system_notices():
    assert turn_origin_metadata(_event(internal=True)) == {"turn_origin": TURN_ORIGIN_SYSTEM_NOTICE}
    heartbeat = _event()
    heartbeat._heartbeat_session_id = "hb"
    assert turn_origin_metadata(heartbeat) == {"turn_origin": TURN_ORIGIN_SYSTEM_NOTICE}
    assert turn_origin_metadata(_event()) == {}


def test_parse_turn_origin_accepts_only_the_known_value():
    assert parse_turn_origin("system_notice") == "system_notice"
    for junk in (None, "", "user", "SYSTEM_NOTICE", 7, {"a": 1}):
        assert parse_turn_origin(junk) is None


def _agent():
    agent = MagicMock()
    agent.session_id = "session"
    agent._last_compaction_in_place = False
    agent.session_prompt_tokens = agent.session_completion_tokens = agent.session_total_tokens = 1
    agent.run_conversation.return_value = {"final_response": "ok", "completed": True, "messages": []}
    return agent


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [TURN_ORIGIN_SYSTEM_NOTICE, None])
async def test_run_agent_stamps_result_and_user_row_only_for_machine_turns(tmp_path, monkeypatch, origin):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = APIServerAdapter(PlatformConfig(enabled=True))
    agent = _agent()
    with patch.object(adapter, "_create_agent", return_value=agent):
        result, _ = await adapter._run_agent("[ASYNC DELEGATION BATCH COMPLETE]", [], session_id="session",
                                             turn_origin=origin)
    sent = agent.run_conversation.call_args.kwargs
    if origin:
        assert result["turn_origin"] == origin
        assert sent["persist_user_display_metadata"] == {"turn_origin": origin}
    else:
        assert "turn_origin" not in result
        assert "persist_user_display_metadata" not in sent


@pytest.mark.asyncio
@pytest.mark.parametrize("declared,session_header,expected", [
    (TURN_ORIGIN_SYSTEM_NOTICE, True, TURN_ORIGIN_SYSTEM_NOTICE),
    (None, True, None),                                   # Will-started turn: unchanged
    (TURN_ORIGIN_SYSTEM_NOTICE, False, None),             # no explicit session: the claim is ignored
    ("anything-else", True, None),
])
async def test_http_response_echoes_origin_only_for_trusted_machine_turns(
        tmp_path, monkeypatch, declared, session_header, expected):
    from aiohttp import web
    from aiohttp.test_utils import TestClient, TestServer

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={"key": "test-local-key"}))
    app = web.Application()
    app.router.add_post("/v1/chat/completions", adapter._handle_chat_completions)
    headers = {"Authorization": "Bearer test-local-key", **({"X-Hermes-Session-Id": "session"} if session_header else {})}
    body = {"messages": [{"role": "user", "content": "worker finished"}], "stream": False,
            **({TURN_ORIGIN_BODY_FIELD: declared} if declared else {})}
    with patch.object(adapter, "_create_agent", return_value=_agent()):
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/v1/chat/completions", headers=headers, json=body)
            payload = json.loads(await response.text())
    assert response.status == 200, payload
    assert response.headers.get(TURN_ORIGIN_HEADER) == expected
    assert (payload.get("hermes") or {}).get("turn_origin") == expected


@pytest.mark.asyncio
async def test_wake_self_post_declares_system_notice(monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestServer
    from gateway.wake import _self_post_chat_completion

    seen = {}

    async def handler(request):
        seen["body"] = await request.json()
        return web.json_response({"ok": True})

    app = web.Application()
    app.add_routes([web.post("/v1/chat/completions", handler)])
    async with TestServer(app) as server:
        adapter = MagicMock(_host="127.0.0.1", _port=server.port, _api_key="k", _model_name="hermes-agent")
        await _self_post_chat_completion(adapter, text="[ASYNC DELEGATION BATCH COMPLETE]", session_id="s")
    assert seen["body"][TURN_ORIGIN_BODY_FIELD] == TURN_ORIGIN_SYSTEM_NOTICE
