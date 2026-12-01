"""A process stall must not cost an in-flight turn its session lease.

Regression for the 1 Dec 2026 gateway freeze: every thread in the gateway stopped for ~11 min
while one session ran a ``terminal`` command. When the process resumed, the lease refresher of
EVERY active turn woke with its authority spent and hard-interrupted its turn ("Session turn lease
refresh stayed locked through its lifetime") although nothing had claimed the rows, so a chat
turn in an unrelated session ended with a 67-char reply.

Real SessionDB; the stall is the wall clock jumping past the row expiry between two ticks (what
the refresher observes after a freeze). Ownership after the stall is decided by the holder-fenced
renewal alone: still ours -> renewed and the turn continues; claimed by a successor -> interrupt.
"""
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from agent.turn_facade_lease import LEASE_TTL_SECONDS, DurableTurnLease

STALL_S = 641.0  # the measured freeze: 12:04:08 -> 12:14:49


class _Clock:
    """Wall clock shared by the store's expiry stamps and the lease's deadline arithmetic."""

    def __init__(self, at: float):
        self.at = at

    def time(self) -> float:
        return self.at


@pytest.fixture
def stalled(tmp_path, monkeypatch):
    import time as real_time

    import hermes_state
    import hermes_state_compression
    import hermes_state_messages
    from agent import turn_facade_lease

    clock = _Clock(1_000_000.0)
    fake_time = SimpleNamespace(time=clock.time, monotonic=real_time.monotonic, sleep=real_time.sleep)
    for module in (turn_facade_lease, hermes_state_compression, hermes_state_messages):
        monkeypatch.setattr(module, "time", fake_time)

    db = hermes_state.SessionDB(tmp_path / "state.db")
    db.create_session("will-chat", source="api_server")
    holder = "pid=1:turn=will-chat:t1:platform=api_server"
    assert db.try_acquire_session_turn_lease("will-chat", holder, ttl_seconds=LEASE_TTL_SECONDS)
    interrupts: list[str] = []
    agent = SimpleNamespace(
        session_id="will-chat",
        interrupt=lambda message, **kwargs: interrupts.append(message),
    )
    lease = DurableTurnLease(
        agent, db, "will-chat", holder, expires_at=db.session_turn_lease_expires_at("will-chat", holder),
    )
    lease.turn_active = True
    # The process froze right after a renewal and woke long after the row's expiry.
    clock.at += STALL_S
    yield SimpleNamespace(db=db, lease=lease, holder=holder, interrupts=interrupts, clock=clock)
    db.close()


def test_late_tick_after_a_process_stall_renews_a_lease_nobody_claimed(stalled):
    assert stalled.lease.refresh_tick() is None, "the refresher must keep running"
    assert stalled.interrupts == [], "a stall alone is not a lost lease"
    assert stalled.lease.interrupt_message is None and not stalled.lease.stop.is_set()
    committed = stalled.db.session_turn_lease_expires_at("will-chat", stalled.holder)
    assert committed is not None and committed > stalled.clock.time(), "the row must be renewed"
    assert stalled.lease._authority_deadline <= committed


def test_late_tick_still_interrupts_when_a_successor_claimed_the_row(stalled):
    # While this process was frozen another process saw the expired row and took it.
    assert stalled.db.try_acquire_session_turn_lease("will-chat", "pid=2:turn=other", ttl_seconds=LEASE_TTL_SECONDS)
    assert stalled.lease.refresh_tick() is False
    assert stalled.interrupts == ["Session turn lease lost; stopping to protect the transcript."]


def test_late_tick_interrupts_when_ownership_cannot_be_checked(stalled, tmp_path):
    conn = sqlite3.connect(tmp_path / "state.db", timeout=0)
    conn.execute("BEGIN IMMEDIATE")
    try:
        assert stalled.lease.refresh_tick() is False
    finally:
        conn.rollback()
        conn.close()
    assert stalled.interrupts == ["Session turn lease could not be refreshed; stopping to protect the transcript."]


def test_two_sessions_both_survive_one_process_stall(stalled):
    """Both turns in the incident lost their lease; with the fix each renews independently."""
    other_holder = "pid=1:turn=cron:t2:platform=cron"
    stalled.db.create_session("cron-job", source="cron")
    stalled.clock.at -= STALL_S
    assert stalled.db.try_acquire_session_turn_lease("cron-job", other_holder, ttl_seconds=LEASE_TTL_SECONDS)
    other_interrupts: list[str] = []
    other = DurableTurnLease(
        SimpleNamespace(session_id="cron-job", interrupt=lambda m, **k: other_interrupts.append(m)),
        stalled.db, "cron-job", other_holder,
        expires_at=stalled.db.session_turn_lease_expires_at("cron-job", other_holder),
    )
    other.turn_active = True
    stalled.clock.at += STALL_S

    results = {}
    threads = [
        threading.Thread(target=lambda: results.__setitem__("will", stalled.lease.refresh_tick())),
        threading.Thread(target=lambda: results.__setitem__("cron", other.refresh_tick())),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == {"will": None, "cron": None}
    assert stalled.interrupts == [] and other_interrupts == []
