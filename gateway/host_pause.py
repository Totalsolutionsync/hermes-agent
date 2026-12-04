"""Notice when the whole computer was paused, say so once, and push delayed replies out.

On 3 Dec 2026 the WSL VM was suspended for ~6,600 s. Nothing was hung: every component stopped
together, so no log line, no heartbeat and no "still working" signal existed for that span, and the
reply to a chat message only went out when the VM woke. A dedicated thread ticks every few seconds;
a wall-clock gap between ticks far above the tick interval means the process itself was frozen
(slow chores cannot cause it: they run on other threads). On such a gap the detector logs
``host_pause gap=Ns``, posts one plain-English note to Kynver Updates, and runs the resume hook
(re-check in-flight turns, deliver replies that were waiting on stale sockets).
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

logger = logging.getLogger(__name__)

HOST_PAUSE_THRESHOLD_S = 120.0
HOST_PAUSE_TICK_S = 10.0
_POST_SCRIPT = Path.home() / ".hermes" / "scripts" / "kynver-tab-post.sh"


def pause_note(gap_s: float) -> str:
    """The plain-English Updates note; whole minutes, never less than 1."""
    minutes = max(1, round(gap_s / 60))
    return (f"This computer was paused for {minutes} min; replies were delayed, nothing lost.")


def post_updates_note(text: str, key: str) -> None:
    """Post to Kynver Updates through the shared box-post script; best-effort, never raises."""
    if os.environ.get("HERMES_HOST_PAUSE_NO_POST") == "1" or not _POST_SCRIPT.exists():
        return
    try:
        subprocess.run(["bash", str(_POST_SCRIPT), key, text, "--updates"], timeout=30,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    except Exception as exc:
        logger.debug("host_pause post failed: %s", exc)


class HostPauseDetector:
    """``check()`` is one tick; ``start(stop_event)`` runs it on a daemon thread."""

    def __init__(
        self,
        on_resume: Optional[Callable[[float], None]] = None,
        post: Callable[[str, str], None] = post_updates_note,
        *,
        threshold: float = HOST_PAUSE_THRESHOLD_S,
        interval: float = HOST_PAUSE_TICK_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._on_resume, self._post = on_resume, post
        self._threshold, self._interval, self._clock = threshold, interval, clock
        self._last = clock()

    def check(self) -> float:
        """Run one heartbeat; returns the gap in seconds when it was a pause, else 0.0."""
        now = self._clock()
        gap, self._last = now - self._last, now
        if gap <= self._threshold:
            return 0.0
        logger.warning("host_pause gap=%ds", int(gap))
        try:
            self._post(f"host-pause-{int(now)}", pause_note(gap))
        except Exception:
            logger.debug("host_pause note failed", exc_info=True)
        if self._on_resume is not None:
            try:
                self._on_resume(gap)
            except Exception:
                logger.warning("host_pause resume hook failed", exc_info=True)
        return gap

    def start(self, stop_event: threading.Event) -> threading.Thread:
        def loop() -> None:
            while not stop_event.wait(self._interval):
                self.check()

        thread = threading.Thread(target=loop, name="host-pause-detector", daemon=True)
        thread.start()
        return thread
