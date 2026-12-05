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
