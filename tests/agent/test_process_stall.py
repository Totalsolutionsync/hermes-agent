"""Whole-process stalls: detected, recorded, and never charged to a turn as idleness.

Regression for the 1 Dec 2026 gateway freeze: no thread in the gateway ran for 641 s. The turn
liveness watchdog (600 s default) would wake after such a freeze and abort a turn that never had a
chance to run, exactly as it would after host sleep, which it already discounts. The stall is
simulated by advancing both clocks (a process stall, unlike suspend, moves ``time.monotonic``).
"""
import json
import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from agent import process_stall
from agent.process_stall import ProcessStallMonitor

STALL_S = 641.0


class _Clock:
    def __init__(self):
        self.wall, self.mono = 1_000_000.0, 5_000.0

    def time(self):
        return self.wall

    def monotonic(self):
        return self.mono

    def advance(self, seconds):
        self.wall += seconds
        self.mono += seconds


@pytest.fixture
def clock(monkeypatch):
    from agent import activity_tracking, session_activity, turn_liveness

    clock = _Clock()
    timer = SimpleNamespace(time=clock.time, monotonic=clock.monotonic)
    for module in (activity_tracking, session_activity, turn_liveness):
        monkeypatch.setattr(module, "time", timer)
    monitor = ProcessStallMonitor(clock=clock.monotonic)
    monkeypatch.setattr(process_stall, "_MONITOR", monitor)
    return SimpleNamespace(clock=clock, monitor=monitor)


def test_observe_records_only_gaps_far_past_the_tick(clock):
    m, c = clock.monitor, clock.clock
    c.advance(1.0)
    assert m.observe(c.mono) is None  # on time
    c.advance(4.0)
    assert m.observe(c.mono) is None  # scheduler jitter under load is not a stall
    c.advance(31.0)
    assert m.observe(c.mono) == pytest.approx(30.0)
    assert m.stalled_seconds_total() == pytest.approx(30.0)


def test_stall_still_unobserved_by_the_monitor_already_counts(clock, monkeypatch):
    """After a freeze every thread wakes at once; a watchdog that runs before the monitor thread
    must still see the stall."""
    m, c = clock.monitor, clock.clock
    monkeypatch.setattr(m, "is_alive", lambda: True)
    c.advance(STALL_S)
    pending = m.stalled_seconds_total()
    assert pending == pytest.approx(STALL_S - 1.0)
    m.observe(c.mono)
    assert m.stalled_seconds_total() == pytest.approx(pending), "observing must not double count"


def _watchdog(agent, turn_liveness):
    abort = MagicMock(return_value=True)
    watchdog = turn_liveness.TurnLivenessWatchdog(
        agent, session_id="will-chat", timeout_s=600, poll_s=15,
        stop_event=threading.Event(), activity_lock=agent._liveness_activity_lock(),
        is_turn_active=lambda: True, commit_abort=abort, deactivate_turn=MagicMock(),
    )
    return watchdog, abort


@pytest.mark.parametrize("monitor_saw_it_first", [True, False])
def test_process_stall_is_not_a_stalled_turn(clock, monkeypatch, monitor_saw_it_first):
    from agent import activity_tracking, turn_liveness

    m, c = clock.monitor, clock.clock
    monkeypatch.setattr(m, "is_alive", lambda: True)
    agent = activity_tracking.ActivityTrackingMixin()
    agent._touch_activity("model call streaming")
    watchdog, abort = _watchdog(agent, turn_liveness)

    def poll():
        for _ in range(15):  # the monitor thread ticks every second
            c.advance(1)
            m.observe(c.mono)
        return watchdog._tick()

    poll()
    c.advance(STALL_S)  # nothing in the process ran
    if monitor_saw_it_first:
        m.observe(c.mono)
    watchdog._tick()
    abort.assert_not_called()

    # Genuine silence after the stall still aborts at the bound.
    resumed = c.mono
    while abort.call_count == 0 and c.mono - resumed < 2000:
        poll()
    abort.assert_called_once()
    assert 570 <= c.mono - resumed <= 600


def test_long_stall_is_logged_and_persisted_with_host_pressure(clock, tmp_path, caplog):
    m, c = clock.monitor, clock.clock
    m.attach_home(tmp_path)
    try:
        c.advance(STALL_S)
        with caplog.at_level(logging.WARNING, logger="agent.process_stall"):
            m.observe(c.mono)
        assert "Process stalled for 640s" in caplog.text
        records = json.loads(process_stall.stall_state_path(tmp_path).read_text())["stalls"]
        assert [r["kind"] for r in records] == ["process"] and records[0]["stalled_s"] == 640.0
        assert "host_pressure" in records[0]
        assert process_stall.stall_dump_path(tmp_path).exists(), "the GIL-free stack dump target"
    finally:
        m.stop()


def test_event_loop_stall_is_flagged_but_not_as_a_process_stall(clock, monkeypatch):
    import asyncio

    from tests.waiting import async_wait_until

    reported = []
    monkeypatch.setattr(clock.monitor, "report", lambda kind, s: reported.append((kind, s)))

    async def run():
        task = asyncio.create_task(process_stall.watch_event_loop_lag(interval_s=0.01, report_s=0.3))
        # A synchronous call on the loop thread; the process-stall ledger sees nothing.
        asyncio.get_running_loop().call_later(0.05, threading.Event().wait, 0.5)
        await async_wait_until(lambda: reported, what="event-loop stall reported")
        task.cancel()

    asyncio.run(run())
    assert reported[0][0] == "event_loop" and reported[0][1] >= 0.3
