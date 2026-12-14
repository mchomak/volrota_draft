from datetime import datetime, timezone
import threading

import pytest

from volrota_sync.scheduler import next_nightly_run, run_nightly_scheduler


def test_next_nightly_run_uses_moscow_wall_clock_and_rolls_after_time():
    now = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)  # 03:00 Moscow
    next_run = next_nightly_run(now, '02:30')
    assert next_run.isoformat() == '2026-12-15T02:30:00+03:00'


def test_next_nightly_run_today_when_target_is_still_ahead():
    now = datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)  # 23:00 Moscow
    next_run = next_nightly_run(now, '23:30')
    assert next_run.isoformat() == '2026-12-13T23:30:00+03:00'


@pytest.mark.parametrize('bad_time', ['2:00', '25:00', '02:00:01', '02:00+03:00'])
def test_schedule_time_must_be_local_hh_mm(bad_time):
    with pytest.raises(ValueError, match='HH:MM'):
        next_nightly_run(datetime.now(timezone.utc), bad_time)


def test_nightly_loop_waits_one_day_and_stops_cleanly():
    stop = threading.Event()
    calls = []
    waits = []

    class StopAfterFirstWait:
        def is_set(self):
            return stop.is_set()

        def wait(self, seconds):
            waits.append(seconds)
            stop.set()
            return True

    event = StopAfterFirstWait()
    now = datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc)  # 03:00 Moscow
    run_nightly_scheduler(lambda: calls.append('run'), '02:00', 'Europe/Moscow', event,
                          now_fn=lambda: now)
    assert waits == [pytest.approx(23 * 60 * 60)]
    assert calls == []


def test_nightly_loop_run_on_startup_is_sequential():
    calls = []

    class StopAfterStartup:
        count = 0
        def is_set(self):
            return self.count > 0
        def wait(self, seconds):
            self.count += 1
            return True

    run_nightly_scheduler(lambda: calls.append('run'), '02:00', 'Europe/Moscow',
                          StopAfterStartup(), run_on_startup=True,
                          now_fn=lambda: datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc))
    assert calls == ['run']
