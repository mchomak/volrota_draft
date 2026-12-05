from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

from volrota_sync.adapters.vk import ScanResult
from volrota_sync.runtime import run_once
from volrota_sync.scheduler import run_scheduler

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)

class DB:
    def __init__(self, locked=False): self.locked = locked
    @contextmanager
    def run_lock(self):
        class Lock:
            def __bool__(inner): return not self.locked
            def assert_held(inner): assert not self.locked
        yield Lock()

class Store:
    def __init__(self): self.events = []; self.pending = {}
    def start_run(self, *args): self.events.append(('start', *args)); return 1
    def checkpoint(self): return None
    def finish_run(self, *args): self.events.append(('finish', *args))
    def discover(self, keys, start, end):
        created = sum(k not in self.pending for k in keys)
        for key in keys: self.pending.setdefault(key, True)
        return created
    def intervals(self, key): return [(datetime(2026, 1, 1, tzinfo=timezone.utc), NOW)]
    def candidates(self, keys, limit):
        return sorted(keys, key=lambda key: not self.pending[key])[:limit]
    def pending_count(self, keys): return sum(self.pending[key] for key in keys)
    def exhausted_count(self): return 0
    def save_post(self, key, extraction):
        self.pending[key] = False
        self.events.append(('post', key, extraction))
    def complete_scan(self, *args): self.events.append(('checkpoint', *args))

class VK:
    def __init__(self, result): self.result = result
    def scan(self, start, end): return self.result
    def extract(self, post): return SimpleNamespace(status='review', data=None, reason='uncertain')

def settings():
    return SimpleNamespace(initial_scan_from=datetime(2026, 1, 1, tzinfo=timezone.utc), lookback_hours=72, max_posts_per_run=5, browser_mode='headless')

def test_locked_run_never_scans():
    store = Store()
    result = run_once(settings(), DB(True), VK(None), store=store, now=NOW)
    assert result.status == 'skipped_locked'
    assert store.events[-1][2] == 'skipped_locked'

def test_incomplete_scan_never_advances_checkpoint():
    store = Store()
    result = run_once(settings(), DB(), VK(ScanResult(('vk:-158520732_1',), False, 'incomplete')), store=store, now=NOW)
    assert result.status == 'incomplete'
    assert store.pending == {'vk:-158520732_1': False}
    assert not any(e[0] == 'checkpoint' for e in store.events)

def test_complete_empty_scan_advances_checkpoint():
    store = Store()
    result = run_once(settings(), DB(), VK(ScanResult((), True, '')), store=store, now=NOW)
    assert result.status == 'no_new_posts'
    assert any(e[0] == 'checkpoint' for e in store.events)

def test_scheduler_waits_before_first_run_and_stops():
    class Stop:
        def __init__(self): self.waits = []
        def is_set(self): return False
        def wait(self, seconds): self.waits.append(seconds); return True
    stop = Stop(); calls = []
    run_scheduler(lambda: calls.append(1), 60, stop)
    assert stop.waits == [3600] and calls == []

def test_legacy_store_existing_nonlegacy_row_is_a_conflict():
    from volrota_sync.legacy import LegacyRecord, MigrationPlan, migrate_legacy
    from volrota_sync.legacy_store import LegacyStore
    from contextlib import contextmanager
    class Scalars:
        def all(self): return [SimpleNamespace(owner_id=-1, post_id=1, snapshot=None)]
    class Session:
        def scalars(self, statement): return Scalars()
    class Database:
        @contextmanager
        def session(self): yield Session()
    record = LegacyRecord('-1_1', 'pending', 'retry', '', '', '', '', '', '', None)
    store = LegacyStore(Database(), -1, 'https://example.org')
    result = migrate_legacy(MigrationPlan((record,), (), {}), store)
    assert result.conflicts and result.inserted == 0

def test_dry_run_does_not_save_or_advance_checkpoint():
    store = Store()
    result = run_once(settings(), DB(), VK(ScanResult(('vk:-158520732_1',), True, '')), store=store, now=NOW, dry_run=True)
    assert result.status == 'review'
    assert not any(e[0] in ('post', 'checkpoint') for e in store.events)

def test_limit_records_all_discoveries_and_drains_next_batch():
    store = Store()
    result = run_once(settings(), DB(), VK(ScanResult(('vk:-158520732_1', 'vk:-158520732_2'), True, '')), store=store, now=NOW, limit=1)
    assert result.status == 'incomplete'
    assert list(store.pending.values()) == [False, True]
    assert not any(e[0] == 'checkpoint' for e in store.events)
    run_once(settings(), DB(), VK(ScanResult(tuple(store.pending), True, '')), store=store, now=NOW, limit=1)
    assert list(store.pending.values()) == [False, False]
    assert any(e[0] == 'checkpoint' for e in store.events)

def test_retryable_extraction_does_not_report_success_or_advance_checkpoint():
    store = Store()
    vk = VK(ScanResult(('vk:-158520732_1',), True, ''))
    vk.extract = lambda key: SimpleNamespace(status='retryable_error', data=None, reason='temporary failure')
    result = run_once(settings(), DB(), vk, store=store, now=NOW)
    assert result.status == 'incomplete'
    assert not any(e[0] == 'checkpoint' for e in store.events)


def test_partial_discovery_is_persisted_before_auth_stop():
    store = Store()
    result = run_once(settings(), DB(), VK(ScanResult(('vk:-158520732_1',), False, 'login', 'auth_required')), store=store, now=NOW)
    assert result.status == 'auth_required'
    assert store.pending == {'vk:-158520732_1': True}
    assert not any(e[0] == 'checkpoint' for e in store.events)

def test_lost_lock_stops_before_browser_scan_and_finishes_as_error():
    class LostDB:
        @contextmanager
        def run_lock(self):
            class Lost:
                def __bool__(self): return True
                def assert_held(self): raise RuntimeError('lock lost')
            yield Lost()
    store = Store()
    vk = VK(None)
    import pytest
    with pytest.raises(RuntimeError, match='lock lost'):
        run_once(settings(), LostDB(), vk, store=store, now=NOW)
    assert store.events[-1][2] == 'error'
    assert not any(e[0] == 'checkpoint' for e in store.events)

def test_backlog_keeps_its_original_interval_not_current_run():
    from volrota_sync.runtime import _scan
    class Queue(Store):
        def discover(self, keys, start, end): return 0
        def candidates(self, keys, limit): return ['vk:-158520732_1']
        def pending_count(self, keys): return 0
        def intervals(self, key): return [(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2025, 1, 1, tzinfo=timezone.utc))]
    class Lock:
        def assert_held(self): pass
    queue = Queue()
    vk = VK(ScanResult((), True, ''))
    vk.extract = lambda key: SimpleNamespace(status='ready', data={'published_at': '2024-06-01T00:00:00+00:00'}, reason='')
    _scan(queue, vk, datetime(2026, 1, 1, tzinfo=timezone.utc), NOW, 1, False, Lock())
    assert queue.events[0][2].status == 'ready'
