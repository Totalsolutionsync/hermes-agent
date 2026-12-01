"""``/api/status`` reports recent whole-process / event-loop stalls (1 Dec 2026 gateway freeze).

The freeze left no trace a monitor could read; the ``stalls`` rollup is the diagnostic check that
flags a gateway which stopped running for 60 s or more within the last day, even after it recovered.
"""
import asyncio
from datetime import UTC, datetime, timedelta

from agent.process_stall import ProcessStallMonitor
from gateway.stall_status import collect_stall_status


def test_status_flags_a_recent_stall_and_ignores_old_ones(tmp_path):
    monitor = ProcessStallMonitor(clock=lambda: 0.0)
    monitor._home = tmp_path  # records only; no stack-dump arming in this test
    assert collect_stall_status(tmp_path)["status"] == "ok"
    monitor.report("process", 641.0)
    status = collect_stall_status(tmp_path)
    assert status["status"] == "stalled" and status["count_24h"] == 1
    assert status["last"]["kind"] == "process" and status["longest_24h_s"] == 641.0
    assert "stack_dump" not in status["last"], "unauthenticated payload: no file paths"
    later = datetime.now(UTC) + timedelta(hours=25)
    assert collect_stall_status(tmp_path, now=later)["status"] == "ok"


def test_status_endpoint_rollup_includes_stalls(tmp_path):
    from hermes_cli.web_routers.status import _advisory_pressure

    monitor = ProcessStallMonitor(clock=lambda: 0.0)
    monitor._home = tmp_path
    monitor.report("event_loop", 75.0)
    status: dict = {}
    asyncio.run(_advisory_pressure(status, tmp_path))
    assert status["stalls"]["status"] == "stalled"
    assert status["stalls"]["last"]["kind"] == "event_loop"
