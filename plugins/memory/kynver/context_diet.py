"""Apply the Kynver context-diet ports (forge-compaction-thrash-fix-1111) and record their health.

Each part is a runtime port of a core behaviour (no core file is edited) with its own kill switch; set the key
to ``false`` in the process env or ``~/.hermes/.env`` and restart the gateway to turn one off:

- ``KYNVER_NOTICE_CAP``: worker-finished notices <= 1.5 KB, oversized repair/report-answer turns capped
  (``notice_cap``).
- ``KYNVER_TODO_COMPACT``: one line per to-do in ``todo_list`` results and the post-compaction list
  (``todo_compact``).
- ``KYNVER_SUMMARY_DIET``: 5,000-token summary body, no Detailed Session Log, code-built open-asks ledger
  (``summary_diet``).

Health: ``<HERMES_HOME>/kynver/state/context_diet_health.json`` and one INFO log line
("Kynver context diet: {...}").
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

NOTICE_CAP_KEY = "KYNVER_NOTICE_CAP"
TODO_COMPACT_KEY = "KYNVER_TODO_COMPACT"
SUMMARY_DIET_KEY = "KYNVER_SUMMARY_DIET"
HEALTH_FILE = "context_diet_health.json"


def _enabled(key: str) -> bool:
    raw = os.environ.get(key)
    if raw is None:
        try:
            from hermes_cli.config import load_env

            raw = (load_env() or {}).get(key)
        except Exception:
            raw = None
    return raw is None or raw.strip().lower() not in {"0", "false", "no", "off"}


def apply_context_diet(ctx=None) -> dict[str, Any]:
    from .notice_cap import apply_notice_cap, pre_gateway_dispatch_cap
    from .summary_diet import apply_summary_diet
    from .todo_compact import apply_todo_compact

    def notice() -> str:
        status = apply_notice_cap()
        register = getattr(ctx, "register_hook", None) if ctx is not None else None
        if callable(register):
            register("pre_gateway_dispatch", pre_gateway_dispatch_cap)
        return status

    parts: dict[str, Any] = {}
    for name, key, apply in (
        ("notice_cap", NOTICE_CAP_KEY, notice),
        ("todo_compact", TODO_COMPACT_KEY, lambda: apply_todo_compact(ctx)),
        ("summary_diet", SUMMARY_DIET_KEY, apply_summary_diet),
    ):
        if not _enabled(key):
            parts[name] = {"status": "disabled", "killSwitch": key}
            continue
        try:
            parts[name] = {"status": apply(), "killSwitch": key}
        except Exception as exc:  # never take the memory provider down
            logger.exception("Kynver context diet part %s failed", name)
            parts[name] = {"status": "error", "killSwitch": key, "error": str(exc)[:200]}
    report = {"checkedAt": time.time(), "parts": parts,
              "healthy": all(p["status"] in {"applied", "already", "disabled"} for p in parts.values())}
    try:
        from hermes_constants import get_hermes_home

        directory = get_hermes_home() / "kynver" / "state"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / HEALTH_FILE).write_text(json.dumps(report, indent=2), encoding="utf-8")
    except OSError:
        logger.debug("Could not write context diet health file", exc_info=True)
    logger.info("Kynver context diet: %s", {k: v["status"] for k, v in parts.items()})
    return report


def remove_context_diet() -> None:
    """Undo every port in this process (test isolation: the ports patch module globals)."""
    from .notice_cap import remove_notice_cap
    from .summary_diet import remove_summary_diet
    from .todo_compact import remove_todo_compact

    remove_notice_cap()
    remove_todo_compact()
    remove_summary_diet()
