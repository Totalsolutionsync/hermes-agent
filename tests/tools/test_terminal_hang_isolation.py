"""One session's hung terminal command must not stall another session (1 Dec 2026 gateway freeze).

Session A runs a command that ignores SIGTERM and leaves a grandchild holding the stdout pipe open
(the shape that blocks a naive ``readline()`` wait). Session B holds a real durable turn lease on
the same SessionDB, renewed by the shared periodic scheduler, and an unrelated heartbeat ticks on
the same scheduler. Contract: A is killed (whole process group) within its timeout plus a small
grace and reports the timeout; B's lease renewals and the heartbeat keep running throughout, B is
never interrupted, and the process-stall ledger sees no stall.

What this does NOT prove: an external stall of the whole process (GIL held by a C call, SIGSTOP,
host memory thrash) cannot be reproduced honestly in a unit test; tests/agent/
test_turn_facade_lease_stall.py and tests/agent/test_process_stall.py cover how the lease and the
idle watchdogs behave after one.
"""
import os
import signal
import threading
import time
from types import SimpleNamespace

import pytest

from agent import periodic_scheduler, process_stall
from agent.turn_facade_lease import LEASE_TTL_SECONDS, DurableTurnLease
from tests.waiting import wait_until

TIMEOUT_S = 2
GRACE_S = 5.0  # TERM -> 1 s -> KILL -> 2 s group wait, plus a loaded runner


def _hung_command(pid_file):
    # Ignores TERM, and a backgrounded grandchild keeps the pipe's write end open after bash dies.
    return (f"trap '' TERM; (trap '' TERM; sleep 300) & echo $$ > {pid_file}; "
            "echo started; while :; do sleep 1; done")


@pytest.mark.platforms("linux", "macos")
def test_hung_terminal_command_is_killed_on_time_while_another_session_keeps_its_lease(tmp_path):
    import hermes_state
    from tools.environments.local import LocalEnvironment

    db = hermes_state.SessionDB(tmp_path / "state.db")
    db.create_session("session-b", source="api_server")
    assert db.try_acquire_session_turn_lease("session-b", "b-holder", ttl_seconds=LEASE_TTL_SECONDS)
    renewals = []
    real_refresh = db.refresh_session_turn_lease

    def counting_refresh(*args, **kwargs):
        renewed = real_refresh(*args, **kwargs)
        renewals.append(time.monotonic())
        return renewed

    db.refresh_session_turn_lease = counting_refresh
    interrupts = []
    agent_b = SimpleNamespace(session_id="session-b", interrupt=lambda m, **k: interrupts.append(m),
                              _session_turn_lease_refresh_interval=0.1)
    lease_b = DurableTurnLease(agent_b, db, "session-b", "b-holder",
                               expires_at=db.session_turn_lease_expires_at("session-b", "b-holder"))
    lease_b.refresh_interval = 0.1
    lease_b.turn_active = True
    heartbeats = []
    monitor = process_stall.ensure_started()
    stalled_before = monitor.stalled_seconds_total()
    handles = [periodic_scheduler.schedule(lease_b.refresh_tick, 0.1),
               periodic_scheduler.schedule(lambda: heartbeats.append(time.monotonic()), 0.1)]

    env = LocalEnvironment(cwd=str(tmp_path))
    pid_file = tmp_path / "bash.pid"
    result = {}

    def session_a():
        started = time.monotonic()
        result.update(env.execute(_hung_command(pid_file), timeout=TIMEOUT_S))
        result["elapsed"] = time.monotonic() - started

    a = threading.Thread(target=session_a, name="session-a-terminal")
    try:
        a.start()
        wait_until(pid_file.exists, what="session A's command started")
        during_start = len(renewals), len(heartbeats)
        a.join(TIMEOUT_S + GRACE_S + 10)
        assert not a.is_alive(), "session A's terminal wait never returned"
        assert result["elapsed"] <= TIMEOUT_S + GRACE_S, result["elapsed"]
        assert result["returncode"] == 124 and result.get("hermes_timed_out") is True
        assert "timed out" in result["output"]
        pgid = int(pid_file.read_text().strip())
        with pytest.raises(ProcessLookupError):
            os.killpg(pgid, 0)  # windows-footgun: ok — POSIX-only test (platforms marker)

        # Session B and the heartbeat kept running the whole time A was hung.
        assert len(renewals) - during_start[0] >= 5, renewals
        assert len(heartbeats) - during_start[1] >= 5, heartbeats
        assert interrupts == [] and lease_b.is_turn_active()
        assert db.session_turn_lease_expires_at("session-b", "b-holder") is not None
        assert monitor.stalled_seconds_total() == stalled_before
    finally:
        for handle in handles:
            handle.cancel(wait=1.0)
        if pid_file.exists():
            try:
                os.killpg(int(pid_file.read_text().strip()), signal.SIGKILL)  # windows-footgun: ok — POSIX-only test
            except (ProcessLookupError, ValueError):
                pass
        env.cleanup()
        db.close()
