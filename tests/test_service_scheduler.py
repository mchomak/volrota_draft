import signal
import threading
import time
from unittest.mock import patch

from volrota_sync.scheduler import run_scheduler, serve


def test_short_interval_runs_sequentially_after_each_completion():
    stop = threading.Event()
    events = []

    def job():
        events.append(('start', time.monotonic()))
        time.sleep(0.03)
        events.append(('end', time.monotonic()))
        if len(events) == 4:
            stop.set()

    run_scheduler(job, 0.0005, stop, run_on_startup=True)
    assert [event for event, _ in events] == ['start', 'end', 'start', 'end']
    assert events[2][1] - events[1][1] >= 0.025


def test_sigterm_during_job_finishes_browser_cleanup_and_stops(tmp_path):
    from volrota_sync.browser import browser_page
    from volrota_sync.config import Settings

    handlers = {}
    previous = object()
    closed = []
    calls = []

    def set_handler(sig, handler):
        if handler is not previous:
            handlers[sig] = handler
        return previous

    with patch('volrota_sync.scheduler.signal.signal', side_effect=set_handler), \
            patch('playwright.sync_api.sync_playwright') as driver:
        context = driver.return_value.__enter__.return_value.chromium.launch_persistent_context.return_value
        context.pages = []
        context.close.side_effect = lambda: closed.append(True)
        settings = Settings('unused', None, browser_profile_dir=tmp_path)

        def job():
            calls.append('start')
            with browser_page(settings, 'vk'):
                handlers[signal.SIGTERM](signal.SIGTERM, None)
                assert not closed
            calls.append('end')

        serve(job, 0.0001, run_on_startup=True)

    assert calls == ['start', 'end']
    assert closed == [True]
