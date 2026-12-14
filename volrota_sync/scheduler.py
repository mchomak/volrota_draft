"""Single interval loop; each call completes before the next wait begins."""
import signal
import threading

def run_scheduler(job, interval_minutes, stop_event, run_on_startup=False):
    if interval_minutes <= 0: raise ValueError('interval must be positive')
    if run_on_startup and not stop_event.is_set(): job()
    while not stop_event.wait(interval_minutes * 60):
        if stop_event.is_set(): break
        job()

def serve(job, interval_minutes, run_on_startup=False):
    stop = threading.Event()
    previous = {}
    def request_stop(signum, frame): stop.set()
    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, request_stop)
        run_scheduler(job, interval_minutes, stop, run_on_startup)
    finally:
        for sig, handler in previous.items(): signal.signal(sig, handler)


def _parse_time(value):
    from datetime import time as clock_time
    import re
    if not isinstance(value, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError('schedule time must be HH:MM')
    try:
        parsed = clock_time.fromisoformat(value)
    except ValueError:
        raise ValueError('schedule time must be HH:MM') from None
    if parsed.second or parsed.microsecond or parsed.tzinfo is not None:
        raise ValueError('schedule time must be HH:MM')
    return parsed


def next_nightly_run(now, time_of_day, timezone_name='Europe/Moscow'):
    """Return the next local wall-clock run time as an aware datetime."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError('now must be timezone-aware')
    at = _parse_time(time_of_day)
    try:
        zone = ZoneInfo(timezone_name)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise ValueError('invalid scheduler timezone') from None
    local_now = now.astimezone(zone)
    candidate = datetime.combine(local_now.date(), at, tzinfo=zone)
    if candidate <= local_now:
        candidate = datetime.combine(local_now.date() + timedelta(days=1), at, tzinfo=zone)
    return candidate


def run_nightly_scheduler(job, time_of_day, timezone_name, stop_event,
                          run_on_startup=False, now_fn=None):
    """Run once per local calendar day, only after each preceding job completes."""
    from datetime import datetime, timezone
    clock = now_fn or (lambda: datetime.now(timezone.utc))
    if run_on_startup and not stop_event.is_set():
        job()
    while not stop_event.is_set():
        now = clock()
        target = next_nightly_run(now, time_of_day, timezone_name)
        seconds = max(0.0, (target - now.astimezone(target.tzinfo)).total_seconds())
        if stop_event.wait(seconds):
            break
        if stop_event.is_set():
            break
        job()


def serve_nightly(job, time_of_day, timezone_name='Europe/Moscow', run_on_startup=False):
    """Run the Moscow-night schedule with graceful SIGINT/SIGTERM handling."""
    stop = threading.Event()
    previous = {}

    def request_stop(signum, frame):
        stop.set()

    try:
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous[sig] = signal.signal(sig, request_stop)
        run_nightly_scheduler(job, time_of_day, timezone_name, stop, run_on_startup)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
