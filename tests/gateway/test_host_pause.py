"""A frozen host (VM suspend) shows up as a long gap between ticks: log it, post one note, run resume."""
import logging
import threading

import gateway.run as gateway_run
from gateway.host_pause import HostPauseDetector, pause_note


def _detector(times, posts, resumes):
    it = iter(times)
    return HostPauseDetector(resumes.append, lambda k, t: posts.append((k, t)), clock=lambda: next(it))


def test_gap_over_threshold_logs_posts_once_and_resumes(caplog):
    posts, resumes = [], []
    d = _detector([0, 10, 10 + 6600], posts, resumes)  # init, normal tick, then the 6,600 s freeze
    with caplog.at_level(logging.WARNING):
        assert d.check() == 0.0
        assert d.check() == 6600
    assert "host_pause gap=6600s" in caplog.text
    assert len(posts) == 1 and resumes == [6600]
    assert posts[0][1] == "This computer was paused for 110 min; replies were delayed, nothing lost."


def test_normal_and_slightly_late_ticks_do_nothing():
    posts, resumes = [], []
    d = _detector([0, 10, 125 - 1, 130], posts, resumes)  # 114 s gap is below 120
    assert [d.check() for _ in range(3)] == [0.0, 0.0, 0.0] and not posts and not resumes


def test_failing_post_or_resume_does_not_break_detector():
    def boom(*a):
        raise RuntimeError("x")
    it = iter([0, 500, 1000])
    d = HostPauseDetector(boom, boom, clock=lambda: next(it))
    assert d.check() == 500 and d.check() == 500


def test_note_wording_minimum_one_minute():
    assert "1 min" in pause_note(30)


def test_resume_hook_drains_queue_and_redelivers_every_adapter(monkeypatch, caplog):
    """run.py wiring: resume drains queued sends and replays failed deliveries for default + profile adapters."""
    import asyncio
    import threading

    drained, replayed = [], []
    monkeypatch.setattr(gateway_run, "_drain_restart_safe_cron_deliveries",
                        lambda a, l, r: drained.append(True))

    class _Runner:
        adapters = {"telegram": object()}
        _profile_adapters = {"work": {"api_server": object()}}
        _running_agents = {"s1": object()}

        def _active_api_run_count(self):
            return 2

        async def _redeliver_failed_obligations_for_platform(self, platform, profile=None):
            replayed.append((platform, profile))
            return 0

    loop = asyncio.new_event_loop()
    t = threading.Thread(target=loop.run_forever, daemon=True)
    t.start()
    try:
        runner = _Runner()
        with caplog.at_level(logging.WARNING):
            gateway_run._recover_after_host_pause(6600, adapters=runner.adapters, loop=loop, runner=runner)
    finally:
        loop.call_soon_threadsafe(loop.stop)
        t.join(5)
    assert drained == [True]
    assert sorted(replayed, key=str) == sorted([("telegram", None), ("api_server", "work")], key=str)
    assert "in_flight_turns=1 api_runs=2" in caplog.text


def test_housekeeping_starts_detector_thread(monkeypatch, caplog):
    """A real gateway stop event starts the detector from housekeeping and logs the start line."""
    from gateway import host_pause

    stop, started = threading.Event(), []
    monkeypatch.setattr(host_pause.HostPauseDetector, "start", lambda self, ev: started.append(ev))
    monkeypatch.setattr("gateway.run_delivery_queue_watch.wait_for_next_tick",
                        lambda stop_event, *a, **kw: stop_event.set())
    with caplog.at_level(logging.INFO):
        gateway_run._start_gateway_housekeeping(stop, interval=0)
    assert started == [stop]
    assert "Host pause detector started" in caplog.text
