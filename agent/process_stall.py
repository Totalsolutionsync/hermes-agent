"""Process-stall monitor: notices when no Python thread in this process could run.

One daemon thread wakes every ``TICK_S`` and measures the gap since its previous wake. A gap far
past the tick means the whole process was stopped: the GIL held by a C call that never releases
it, a SIGSTOP or debugger attach, or a host starved of CPU or memory. No in-process timer can fire
during such a stall. On 1 Dec 2026 the gateway wrote no log line for 641 s while one session ran a
``terminal`` command; the 420 s tool deadline and the 592 s wait bound fired together at resume,
and the out-of-loop liveness watchdog (a thread) never fired at all. So this module:

* keeps a cumulative count of stalled seconds that ``AwakeIdleMeter`` subtracts, so idle
  watchdogs never charge a turn for time nothing in the process could run (they already ignore
  host sleep the same way);
* logs and records each stall of ``REPORT_STALL_S`` or more with the host's pressure readings,
  surfaced by ``/api/status`` (``gateway.stall_status``);
* when given a dump file, re-arms ``faulthandler.dump_traceback_later``: its watchdog is a C
  thread that needs no GIL, so a stall that outlives it writes every thread's stack, naming the
  frozen frame, which no Python-level probe can do.

Host suspend is not a stall here: ``time.monotonic`` pauses across suspend, and the meter credits
suspend from the wall/monotonic drift already.
"""

from __future__ import annotations

import faulthandler
import logging
import os
import threading
import time
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Callable, Optional

logger = logging.getLogger(__name__)

TICK_S = 1.0
# A gap this far past the tick counts as a stall: scheduler jitter under load stays well below it.
STALL_MIN_S = 5.0
REPORT_STALL_S = 60.0
_FAULTHANDLER_REARM_S = 10.0
_RECORDS_MAX = 20
_STATE_RELATIVE = ("state", "process-stalls.json")
_DUMP_RELATIVE = ("logs", "process-stall-stacks.log")


def stall_state_path(home: Path) -> Path:
    return home.joinpath(*_STATE_RELATIVE)


def stall_dump_path(home: Path) -> Path:
    return home.joinpath(*_DUMP_RELATIVE)


def read_host_pressure() -> Optional[dict[str, Any]]:
    """Linux PSI ``avg60`` (percent of the last minute some / all tasks waited) plus load average;
    None where unavailable. Tells "the host was thrashing" from "this process held the GIL"."""
    pressure: dict[str, Any] = {}
    for resource in ("cpu", "memory", "io"):
        try:
            text = Path("/proc/pressure", resource).read_text(encoding="ascii")
        except OSError:
            continue
        for line in text.splitlines():
            kind, _, fields = line.partition(" ")
            values = dict(f.split("=", 1) for f in fields.split() if "=" in f)
            if "avg60" in values:
                pressure[f"{resource}_{kind}_avg60"] = float(values["avg60"])
    try:
        pressure["loadavg_1m"] = round(os.getloadavg()[0], 2)
    except (AttributeError, OSError):
        pass
    return pressure or None


class ProcessStallMonitor:
    """The stall ledger plus the thread that feeds it. ``observe`` is the whole detection rule and
    takes the clock reading as an argument, so it is testable without a real stall."""

    def __init__(
        self, *, tick_s: float = TICK_S, stall_min_s: float = STALL_MIN_S,
        report_s: float = REPORT_STALL_S, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._tick_s, self._stall_min_s, self._report_s = tick_s, stall_min_s, report_s
        self._clock = clock
        self._lock = threading.Lock()
        self._last_tick = clock()
        self._observed_s = 0.0
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._home: Optional[Path] = None
        self._dump_fh: Optional[IO[str]] = None
        self._next_rearm = 0.0

    # --- detection -------------------------------------------------------------------------
    def observe(self, now: float) -> Optional[float]:
        """Fold the gap since the previous observation into the ledger; the stall seconds, or None."""
        with self._lock:
            stalled = now - self._last_tick - self._tick_s
            self._last_tick = now
            if stalled < self._stall_min_s:
                stalled = None
            else:
                self._observed_s += stalled
        self._rearm_faulthandler(now)
        if stalled is not None and stalled >= self._report_s:
            self.report("process", stalled)
        return stalled

    def stalled_seconds_total(self) -> float:
        """Cumulative seconds this process could not run since the monitor started. Includes a
        stall still in progress (or just ended, before the monitor thread has woken to observe
        it), so a watchdog that wakes first after a freeze still sees it. Non-decreasing: take
        deltas between two readings."""
        now = self._clock()
        with self._lock:
            pending = now - self._last_tick - self._tick_s
            total = self._observed_s
        if self.is_alive() and pending >= self._stall_min_s:
            total += pending
        return total

    # --- reporting -------------------------------------------------------------------------
    def report(self, kind: str, stalled_s: float) -> None:
        """Log one stall of ``kind`` (``process`` or ``event_loop``) and persist it for status."""
        pressure = read_host_pressure()
        dump = str(stall_dump_path(self._home)) if self._dump_fh is not None and self._home else None
        logger.warning(
            "%s stalled for %.0fs: %s host_pressure=%s%s",
            "Process" if kind == "process" else "Event loop", stalled_s,
            "no thread in this process ran (GIL held by a C call, process stopped, or host starved);"
            if kind == "process" else "the loop thread was blocked while other threads ran;",
            pressure, f" thread stacks: {dump}" if dump else "",
        )
        if self._home is None:
            return
        record = {"kind": kind, "stalled_s": round(stalled_s, 1), "at": datetime.now(UTC).isoformat(),
                  "pid": os.getpid(), "host_pressure": pressure, "stack_dump": dump}
        try:
            from utils import atomic_json_write

            path = stall_state_path(self._home)
            records = read_stall_records(path)
            records.append(record)
            atomic_json_write(path, {"stalls": records[-_RECORDS_MAX:]}, indent=None)
        except Exception:
            logger.debug("could not persist the stall record", exc_info=True)

    def _rearm_faulthandler(self, now: float) -> None:
        if self._dump_fh is None or now < self._next_rearm:
            return
        self._next_rearm = now + _FAULTHANDLER_REARM_S
        try:
            faulthandler.dump_traceback_later(self._report_s, repeat=False, file=self._dump_fh, exit=False)
        except Exception:
            logger.debug("faulthandler stall dump re-arm failed", exc_info=True)

    # --- lifecycle -------------------------------------------------------------------------
    def attach_home(self, home: Path) -> None:
        """Persist stall records under ``home`` and arm the GIL-independent stack dump there."""
        if self._home is not None:
            return
        try:
            dump = stall_dump_path(home)
            dump.parent.mkdir(parents=True, exist_ok=True)
            self._dump_fh = open(dump, "a", encoding="utf-8")  # windows-footgun: ok (append log writer)
        except OSError:
            logger.debug("stall stack dump file unavailable", exc_info=True)
        self._home = home
        self._next_rearm = 0.0
        self._rearm_faulthandler(self._clock())

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._last_tick = self._clock()
            # Process-wide on purpose: it reads no profile scope; records go to an explicit home.
            self._thread = threading.Thread(  # health: allow HX012 -- process-level monitor, no scoped reads
                target=self._run, name="hermes-process-stall-monitor", daemon=True)
            self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(self._tick_s):
            self.observe(self._clock())

    def is_alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(2.0)
        if self._dump_fh is not None:
            faulthandler.cancel_dump_traceback_later()
            self._dump_fh.close()
            self._dump_fh = None


def read_stall_records(path: Path) -> list[dict[str, Any]]:
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return []
    records = data.get("stalls") if isinstance(data, dict) else None
    return [r for r in records if isinstance(r, dict)] if isinstance(records, list) else []


_MONITOR = ProcessStallMonitor()


def ensure_started(home: Optional[Path] = None) -> ProcessStallMonitor:
    """Start the process-wide monitor (idempotent); ``home`` also enables records + stack dumps."""
    _MONITOR.start()
    if home is not None:
        _MONITOR.attach_home(home)
    return _MONITOR


def stalled_seconds_total() -> float:
    return _MONITOR.stalled_seconds_total()


async def watch_event_loop_lag(*, interval_s: float = TICK_S, report_s: float = REPORT_STALL_S) -> None:
    """Flag event-loop stalls of ``report_s`` or more that were NOT whole-process stalls (those
    the monitor reports itself): a sync call on the loop thread while other threads ran."""
    import asyncio

    loop = asyncio.get_running_loop()
    while True:
        started, stalled_before = loop.time(), stalled_seconds_total()
        await asyncio.sleep(interval_s)
        lag = loop.time() - started - interval_s
        if lag >= report_s and stalled_seconds_total() - stalled_before < lag / 2:
            _MONITOR.report("event_loop", lag)
