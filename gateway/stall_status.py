"""Stall rollup for ``/api/status``: did the gateway stop running recently, and how long for.

Read side of ``agent.process_stall``: the monitor records every whole-process or event-loop stall
of 60 s or more to ``<HERMES_HOME>/state/process-stalls.json``. ``/api/status`` is unauthenticated,
so only the kind, duration, time and host pressure numbers go out, never the stack dump path.
``status`` is ``stalled`` while a stall happened within the last 24 h, so an availability sweep
(or Kynver's diagnostic check) can flag a gateway that froze even though it is answering now.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from agent.process_stall import read_stall_records, stall_state_path
from gateway.memory_status import _parse_iso

_RECENT = timedelta(hours=24)


def collect_stall_status(home: Path, *, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    recent = []
    for record in read_stall_records(stall_state_path(home)):
        at = _parse_iso(record.get("at"))
        if at is not None and now - at <= _RECENT:
            recent.append({
                "kind": record.get("kind"), "stalled_s": record.get("stalled_s"), "at": at.isoformat(),
                "host_pressure": record.get("host_pressure"),
            })
    return {
        "status": "stalled" if recent else "ok",
        "count_24h": len(recent),
        "longest_24h_s": max((r["stalled_s"] or 0 for r in recent), default=0),
        "last": recent[-1] if recent else None,
    }
