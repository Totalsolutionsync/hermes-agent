"""Core carries no quiet-skip patch: the Kynver plugin (cron_quiet_skips) owns that behaviour.

Until 12 Nov 2026 a local core patch blanked the 1st/2nd box-load skip alert. Plugin PR #4806 ported it, and
the plugin deliberately stands down ("native") while core still has the patch. If core grows the patch again,
the plugin would never wrap and the two copies would double-count; if core stops delivering the alert text
for a skip, the plugin has nothing to blank. This pins both facts.
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent))

from cron import incidents
import cron.scheduler as sched


def test_core_has_no_transient_skip_helper():
    assert not hasattr(sched, "_is_transient_infra_skip")
    assert not hasattr(sched, "_TRANSIENT_INFRA_SKIP_RE")


def test_core_delivers_a_box_load_skip_alert_so_the_plugin_can_quiet_it(monkeypatch, tmp_path):
    monkeypatch.setattr(incidents, "EXECUTIONS_FILE", tmp_path / "cron" / "executions.db")
    job = {"id": "j1", "name": "recurring", "schedule": {"kind": "cron"}, "failure_streak": 0}
    content, *_ = sched._compose_run_delivery(
        job, success=False, error="cron admission missing for job j1", final_response="", output_file=None)
    assert content.strip(), "core must hand the alert text to the plugin wrapper, not blank it"
