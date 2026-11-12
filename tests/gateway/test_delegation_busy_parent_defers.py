"""A worker result that arrives while its api_server parent is mid-turn waits; it is never dropped.

Live symptom (Nov 2026): ``Async delegation delivery persist failed ... active turn lease`` on a busy
chat, then ``exhausted its 8 delivery attempts; marking terminally dropped``. Each refusal by the
parent's turn lease was settled as a RELEASE (spends a delivery attempt), so a chat that was busy at
8 delivery moments lost the worker's result. A lease refusal is "not yet": the claim must be DEFERRED
(attempt refunded) and the result saved once the turn ends.

Real SQLite ledger, real SessionDB turn lease, real admission path; only the adapter is a stub.
"""

import sqlite3
from types import SimpleNamespace

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner, _profile_runtime_scope
from hermes_state import SessionDB
from tools import async_delegation as ad

PARENT = "run_busy_parent"


@pytest.mark.asyncio
async def test_busy_parent_turn_defers_result_until_lease_frees(tmp_path, private_db_probe_cleanup):
    with _profile_runtime_scope(tmp_path):
        db = SessionDB(db_path=tmp_path / "api_state.db")
        try:
            db.create_session(PARENT, source="api_server")
            runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
            runner.adapters[Platform.API_SERVER] = SimpleNamespace(
                supports_async_delivery=False, _ensure_session_db=lambda: db,
            )
            event = {
                "type": "async_delegation", "delegation_id": "deleg_busy_parent",
                "session_key": PARENT, "origin_session_id": PARENT,
                "dispatched_at": 1.0, "status": "completed", "summary": "worker result",
            }
            ad._persist_dispatch(event)
            ad._persist_completion(event, {"status": "completed", "summary": event["summary"]})

            assert db.acquire_session_turn_lease(PARENT, "client-turn", wait_seconds=0)
            # More busy moments than the attempt budget: every one must be refunded, none dropped.
            for _ in range(ad._MAX_DELIVERY_ATTEMPTS + 2):
                assert await runner._deliver_completion_notification("worker result", event) is False
                row = ad.get_durable_delegation(event["delegation_id"])
                assert row is not None
                assert row["delivery_state"] == "pending"
                assert row["delivery_attempts"] == 0
            assert db.get_messages(PARENT) == []

            db.release_session_turn_lease(PARENT, "client-turn")
            assert await runner._deliver_completion_notification("worker result", event) is True
            row = ad.get_durable_delegation(event["delegation_id"])
            assert row is not None and row["delivery_state"] == "delivered"
            saved = db.get_messages(PARENT)
            assert len(saved) == 1 and "worker result" in str(saved[0]["content"])
        finally:
            db.close()


@pytest.mark.asyncio
async def test_other_persist_failures_still_spend_an_attempt(tmp_path, private_db_probe_cleanup):
    """Only the busy-turn refusal is refunded; a real storage error keeps the bounded retry budget."""
    with _profile_runtime_scope(tmp_path):
        db = SessionDB(db_path=tmp_path / "api_state.db")
        try:
            db.create_session(PARENT, source="api_server")

            def broken(*_args, **_kwargs):
                raise sqlite3.OperationalError("disk I/O error")

            db.append_delegation_delivery = broken
            runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "sessions"))
            runner.adapters[Platform.API_SERVER] = SimpleNamespace(
                supports_async_delivery=False, _ensure_session_db=lambda: db,
            )
            event = {
                "type": "async_delegation", "delegation_id": "deleg_broken_store",
                "session_key": PARENT, "origin_session_id": PARENT,
                "dispatched_at": 1.0, "status": "completed", "summary": "worker result",
            }
            ad._persist_dispatch(event)
            ad._persist_completion(event, {"status": "completed", "summary": event["summary"]})
            assert await runner._deliver_completion_notification("worker result", event) is False
            row = ad.get_durable_delegation(event["delegation_id"])
            assert row is not None
            assert (row["delivery_state"], row["delivery_attempts"]) == ("pending", 1)
        finally:
            db.close()
