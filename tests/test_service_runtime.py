from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

from volrota_sync.adapters.vk import ScanResult
from volrota_sync.runtime import run_once
from volrota_sync.scheduler import run_scheduler
import pytest

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


@pytest.mark.parametrize('observed_date', ['2026-01-02T00:00:00+00:00', None])
def test_extraction_cannot_replace_proven_feed_date(observed_date):
    from volrota_sync.adapters.vk import ExtractResult
    from volrota_sync.runtime import RuntimeStore

    stamp = datetime(2026, 1, 1, tzinfo=timezone.utc)
    post = SimpleNamespace(id=1, status='discovered', snapshot={}, content_hash=None,
                           source_published_at=stamp, date_source='vk_wall_timestamp',
                           reason=None, next_retry_at=None)

    class PostDB:
        @contextmanager
        def session(self):
            yield self
        def scalar(self, query):
            return post
        def scalars(self, query):
            return SimpleNamespace(all=lambda: [])
        def add(self, value):
            pass

    store = RuntimeStore(PostDB(), SimpleNamespace(vk_owner_id=-1))
    data = {'title': 'Title', 'text': 'Body', 'published_at': observed_date,
            'date_source': 'vk_wall_timestamp', 'hashtags': [], 'photos': [], 'videos': []}
    store.save_post('vk:-1_1', ExtractResult('ready', data, ''))
    assert post.source_published_at == stamp
    assert post.date_source == 'vk_wall_timestamp'
    assert post.status == 'review'
    assert post.reason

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
    def photo_candidates(self, limit): return []
    def text_candidates(self, limit): return []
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

def test_regular_photo_download_requires_complete_scan_and_proven_wp_absence():
    from volrota_sync.adapters.wordpress import DuplicateResult
    key = 'vk:-158520732_1'
    class WP:
        def __init__(self, status): self.status = status; self.calls = []
        def find(self, key, title, body): self.calls.append(key); return DuplicateResult(self.status)
    class PhotoVK(VK):
        def extract(self, key): return SimpleNamespace(status='ready', data={'title': 'A', 'text': 'B', 'published_at': '2026-06-01T00:00:00+00:00', 'photos': [{'type': 'photo'}]}, reason='')
    for complete, wp_status, should_download in [(False, 'absent', False), (True, 'uncertain', False), (True, 'absent', True)]:
        store, wp = PhotoStore(), WP(wp_status)
        result = run_once(settings(), DB(), PhotoVK(ScanResult((key,), complete, '')), store=store, wp=wp, now=NOW)
        assert any(e[0] == 'download' for e in store.events) is should_download
        if not complete:
            assert result.status == 'incomplete' and not wp.calls
        elif wp_status == 'uncertain':
            assert result.status == 'review' and any(e[0] == 'review' for e in store.events)

def test_regular_photo_queue_runs_oldest_first_and_stops_on_wp_auth():
    from volrota_sync.adapters.wordpress import DuplicateResult
    class WP:
        def __init__(self, events): self.calls, self.events = [], events
        def find(self, key, title, body):
            self.calls.append(key)
            self.events.append(('wp_find', key))
            return DuplicateResult('auth_required')
    keys = ('vk:-158520732_2', 'vk:-158520732_1')
    class PhotoVK(VK):
        def extract(self, key):
            day = '02' if key.endswith('_2') else '01'
            return SimpleNamespace(status='ready', data={'title': 'A', 'text': 'B', 'published_at': f'2026-06-{day}T00:00:00+00:00', 'photos': [{'type': 'photo'}]}, reason='')
    store = PhotoStore()
    wp = WP(store.events)
    result = run_once(settings(), DB(), PhotoVK(ScanResult(keys, True, '')), store=store, wp=wp, now=NOW)
    assert wp.calls == [keys[1]]
    assert result.status == 'auth_required'
    names = [e[0] for e in store.events]
    assert names.index('checkpoint') < names.index('wp_find')
    assert not any(e[0] in ('download', 'review') for e in store.events)


class PhotoStore(Store):
    def __init__(self):
        super().__init__()
        self.photos = {}

    def save_post(self, key, extraction):
        super().save_post(key, extraction)
        if extraction.status == 'ready' and extraction.data.get('photos'):
            data = extraction.data
            self.photos[key] = (key, datetime.fromisoformat(data['published_at']), data['title'], data['text'])
            return True
        return False

    def photo_candidates(self, limit):
        return sorted(self.photos.values(), key=lambda row: (row[1], int(row[0].rsplit('_', 1)[1])))[:limit]

    def photo_review(self, key, reason):
        self.events.append(('review', key, reason))
        self.photos.pop(key)

    def download_photos(self, key, vk, lock):
        self.events.append(('download', key))
        self.photos.pop(key)
        return (1, 0)

def test_reconciliation_stops_anchor_at_first_gap_but_keeps_later_matches():
    from volrota_sync.runtime import reconcile_sequence
    from volrota_sync.adapters.vk import ScanObservation
    def obs(day, number):
        return ScanObservation(f'vk:-1_{number}', f'https://vk.ru/wall-1_{number}', datetime.fromisoformat(day).replace(tzinfo=timezone.utc))
    posts = [obs('2026-10-01', 1), obs('2026-11-28', 2), obs('2026-12-01', 3), obs('2026-12-02', 4)]
    checks = {'vk:-1_1': 'match', 'vk:-1_2': 'match', 'vk:-1_3': 'absent', 'vk:-1_4': 'match'}
    result = reconcile_sequence(posts, checks)
    assert result.anchor.key == 'vk:-1_2'
    assert [post.key for post in result.uncovered] == ['vk:-1_3']
    assert [post.key for post in result.matches] == ['vk:-1_1', 'vk:-1_2', 'vk:-1_4']


def test_reconciliation_unknown_breaks_contiguity_and_sorts_equal_dates():
    from volrota_sync.runtime import reconcile_sequence
    from volrota_sync.adapters.vk import ScanObservation
    stamp = datetime(2026, 12, 1, tzinfo=timezone.utc)
    posts = [ScanObservation(f'vk:-1_{i}', f'https://vk.ru/wall-1_{i}', stamp) for i in [3, 1, 2]]
    result = reconcile_sequence(posts, {'vk:-1_1': 'match', 'vk:-1_2': 'uncertain', 'vk:-1_3': 'match'})
    assert result.anchor.key == 'vk:-1_1'
    assert [post.key for post in result.uncovered] == ['vk:-1_2']
    assert [post.key for post in result.matches] == ['vk:-1_1', 'vk:-1_3']

def test_anchor_requires_exact_identity_aware_date_and_local_calendar_day():
    import pytest
    from volrota_sync.runtime import validated_anchor
    from volrota_sync.adapters.vk import ExtractResult
    base = datetime.fromisoformat('2026-10-01T00:00:00+03:00')
    key = 'vk:-158520732_7'
    data = {'post_id': '-158520732_7', 'published_at': '2026-09-30T22:00:00+00:00', 'date_source': 'vk_wall_timestamp'}
    observation = validated_anchor(key, base, 'Europe/Moscow', ExtractResult('ready', data, '', True))
    assert observation.published_at == datetime.fromisoformat('2026-09-30T22:00:00+00:00')
    for changed in ({**data, 'post_id': '-158520732_8'}, {**data, 'published_at': '2026-09-29T22:00:00+00:00'}, {**data, 'published_at': '2026-10-01T00:00:00'}):
        with pytest.raises(ValueError):
            validated_anchor(key, base, 'Europe/Moscow', ExtractResult('ready', changed, '', True))
    with pytest.raises(ValueError):
        validated_anchor(key, base, 'Europe/Moscow', ExtractResult('review', {**data, 'date_source': 'vk_tooltip'}, '', False))

def test_first_run_initializes_anchor_after_feed_without_advancing_or_processing():
    from volrota_sync.adapters.vk import ExtractResult
    class AnchorStore(Store):
        def anchor(self): return None
        def initialize_anchor(self, observation): self.events.append(('anchor', observation))
    class Scanner(VK):
        def scan(self, start, end): self.order = ['scan']; return ScanResult(('vk:-1_1',), False, 'unproven')
        def extract(self, key):
            self.order.append('extract')
            return ExtractResult('ready', {'post_id': '-1_1', 'date_source': 'vk_wall_timestamp', 'published_at': '2026-01-01T10:00:00+00:00'}, '', True)
    store, vk = AnchorStore(), Scanner(None)
    cfg = settings()
    cfg.initial_scan_anchor_url = 'https://vk.ru/wall-1_1'
    cfg.vk_owner_id, cfg.sync_timezone = -1, 'UTC'
    result = run_once(cfg, DB(), vk, store=store, now=NOW)
    assert result.status == 'incomplete'
    assert vk.order == ['scan', 'extract']
    assert any(event[0] == 'anchor' for event in store.events)
    assert not any(event[0] in ('post', 'checkpoint') for event in store.events)

def test_proven_anchor_scan_checks_posts_oldest_first_and_commits_once():
    from volrota_sync.adapters.vk import ScanObservation
    from volrota_sync.adapters.wordpress import DuplicateResult
    events = []
    class AnchorStore(Store):
        def __init__(self): super().__init__(); self.saved = None
        def anchor(self): return ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', datetime(2026, 1, 1, tzinfo=timezone.utc))
        def record_observations(self, observations): pass
        def verified_mapping_ids(self, keys): return {'vk:-1_1': 42}
        def commit_reconciliation(self, run_id, end, scan, checks):
            events.append('commit_reconciliation')
            self.saved = checks
        def complete_scan(self, *args):
            events.append('complete_scan')
            super().complete_scan(*args)
    class WP:
        def __init__(self): self.calls = []
        def find_exact(self, key):
            events.append('wordpress')
            self.calls.append(key)
            return DuplicateResult('uncertain')
    class Scanner(VK):
        def scan(self, start, end):
            posts = [ScanObservation(f'vk:-1_{i}', f'https://vk.ru/wall-1_{i}', datetime(2026, 1, i, tzinfo=timezone.utc)) for i in [3, 1, 2]]
            return ScanResult(tuple(p.key for p in posts), True, 'anchor reached', observations=tuple(posts), reached_anchor='vk:-1_1')
        def extract(self, key):
            events.append('vk_extract')
            return SimpleNamespace(status='ready', data={'title': 'Title', 'text': 'Body',
                'published_at': f'2026-01-{key.rsplit("_", 1)[1]}T00:00:00+00:00', 'photos': []}, reason='')
    cfg = settings(); cfg.initial_scan_anchor_url = 'https://vk.ru/wall-1_1'; cfg.vk_owner_id = -1; cfg.sync_timezone = 'UTC'
    store, wp = AnchorStore(), WP()
    run_once(cfg, DB(), Scanner(None), store=store, wp=wp, now=NOW)
    assert events.index('complete_scan') < events.index('wordpress')
    assert max(i for i, event in enumerate(events) if event == 'vk_extract') < events.index('wordpress')
    assert wp.calls == ['vk:-1_2', 'vk:-1_3']
    assert store.saved == {'vk:-1_1': ('match', 42), 'vk:-1_2': ('uncertain', None, 'WordPress match is unresolved'), 'vk:-1_3': ('uncertain', None, 'WordPress match is unresolved')}


def test_weak_candidate_is_preserved_and_prevents_photo_download():
    from volrota_sync.adapters.wordpress import DuplicateResult
    key = 'vk:-158520732_1'
    result = DuplicateResult('weak_candidate', 47, 'only title similar', 'draft', 0.9, 0.4)
    class WP:
        def find(self, *args): return result
    class PhotoVK(VK):
        def extract(self, key):
            return SimpleNamespace(status='ready', data={'title': 'A', 'text': 'B', 'published_at': '2026-06-01T00:00:00+00:00', 'photos': [{'type': 'photo'}]}, reason='')
    store = PhotoStore()
    run = run_once(settings(), DB(), PhotoVK(ScanResult((key,), True, '')), store=store, wp=WP(), now=NOW)
    assert run.status == 'review'
    assert ('review', key, result) in store.events
    assert not any(e[0] == 'download' for e in store.events)


def test_anchored_reconciliation_keeps_candidate_evidence():
    import json
    from volrota_sync.adapters.vk import ScanObservation
    from volrota_sync.adapters.wordpress import DuplicateResult
    anchor = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', datetime(2026, 1, 1, tzinfo=timezone.utc))
    next_post = ScanObservation('vk:-1_2', 'https://vk.ru/wall-1_2', datetime(2026, 1, 2, tzinfo=timezone.utc))
    class AnchorStore(Store):
        def anchor(self): return anchor
        def record_observations(self, observations): pass
        def verified_mapping_ids(self, keys): return {anchor.key: 42}
        def commit_reconciliation(self, run_id, end, scan, checks): self.saved = checks
    class WP:
        def find_exact(self, key): return DuplicateResult('weak_candidate', 47, 'only title similar', 'draft', 0.9, 0.4)
    class Scanner(VK):
        def scan(self, start, end):
            return ScanResult((anchor.key, next_post.key), True, '', observations=(anchor, next_post), reached_anchor=anchor.key)
    cfg = settings(); cfg.initial_scan_anchor_url = anchor.url; cfg.vk_owner_id = -1; cfg.sync_timezone = 'UTC'
    store = AnchorStore()
    run_once(cfg, DB(), Scanner(None), store=store, wp=WP(), now=NOW)
    status, _, reason = store.saved[next_post.key]
    assert status == 'uncertain'
    assert json.loads(reason) == {'status': 'weak_candidate', 'wp_id': 47, 'wp_status': 'draft', 'title_score': 0.9, 'body_score': 0.4, 'reason': 'only title similar'}


def test_text_post_is_checked_and_uncertainty_is_saved():
    from volrota_sync.adapters.wordpress import DuplicateResult
    key = 'vk:-158520732_1'
    result = DuplicateResult('weak_candidate', 47, 'review text', 'draft', 0.9, 0.4)
    stamp = datetime(2026, 6, 1, tzinfo=timezone.utc)
    class TextStore(Store):
        def text_candidates(self, limit): return [(key, stamp, 'Title', 'Body')]
        def text_review(self, key, result): self.events.append(('text_review', key, result))
    class WP:
        def find(self, key, title, body): return result
    class TextVK(VK):
        def extract(self, key): return SimpleNamespace(status='ready', data={'title': 'Title', 'text': 'Body', 'published_at': stamp.isoformat(), 'photos': []}, reason='')
    store = TextStore()
    outcome = run_once(settings(), DB(), TextVK(ScanResult((key,), True, '')), store=store, wp=WP(), now=NOW)
    assert outcome.status == 'review'
    assert ('text_review', key, result) in store.events


def test_text_recheck_persists_failed_observation_and_continues_tail():
    from volrota_sync.adapters.wordpress import DuplicateResult
    stamp = datetime(2026, 6, 1, tzinfo=timezone.utc)
    keys = ('vk:-158520732_1', 'vk:-158520732_2')
    class TextStore(Store):
        def text_candidates(self, limit): return [(key, stamp, 'Title', 'Body') for key in keys]
        def text_review(self, key, result): self.events.append(('text_review', key, result))
        def source_review(self, key, reason): self.events.append(('source_review', key, reason))
    class WP:
        def find(self, key, title, body): return DuplicateResult('uncertain', reason='review')
    class TextVK(VK):
        def __init__(self): super().__init__(ScanResult(keys, True, '')); self.calls = {}
        def extract(self, key):
            self.calls[key] = self.calls.get(key, 0) + 1
            if key == keys[0] and self.calls[key] == 2:
                return SimpleNamespace(status='retryable_error', data=None, reason='temporary failure')
            return SimpleNamespace(status='ready', data={'title': 'Title', 'text': 'Body', 'published_at': stamp.isoformat(), 'photos': []}, reason='')
    store = TextStore()
    result = run_once(settings(), DB(), TextVK(), store=store, wp=WP(), now=NOW)
    assert result.status == 'incomplete'
    assert any(e[0] == 'post' and e[1] == keys[0] and e[2].status == 'retryable_error' for e in store.events)
    assert not any(e[0] == 'text_review' for e in store.events)


def test_legacy_text_queue_is_rechecked_before_wordpress_session(monkeypatch):
    from contextlib import contextmanager
    from volrota_sync.adapters.wordpress import DuplicateResult
    from volrota_sync import runtime
    key = 'vk:-158520732_41'
    stamp = datetime(2026, 6, 1, tzinfo=timezone.utc)
    state = {'wp_open': False}

    class TextStore(Store):
        def candidates(self, keys, limit): return []
        def text_candidates(self, limit): return [(key, stamp, 'Title', 'Body')]
        def text_review(self, key, result): self.events.append(('text_review', key, result))

    class TextVK(VK):
        def __init__(self): super().__init__(ScanResult((), True, ''))
        def extract(self, post):
            assert not state['wp_open'], 'VK read occurred after WordPress session started'
            return SimpleNamespace(status='ready', data={
                'title': 'Title', 'text': 'Body', 'published_at': stamp.isoformat(), 'photos': []}, reason='')

    class WP:
        def find(self, *args):
            assert state['wp_open']
            return DuplicateResult('absent')

    @contextmanager
    def wp_session(_settings):
        state['wp_open'] = True
        try:
            yield WP()
        finally:
            state['wp_open'] = False

    monkeypatch.setattr(runtime, '_wp_session', wp_session)
    store = TextStore()
    result = run_once(settings(), DB(), TextVK(), store=store, now=NOW)
    assert result.status == 'processed'
    names = [event[0] for event in store.events]
    assert names.index('checkpoint') < names.index('text_review')


def test_text_recheck_records_new_photos_and_changed_date():
    from volrota_sync.adapters.wordpress import DuplicateResult
    stamp = datetime(2026, 6, 1, tzinfo=timezone.utc)
    key = 'vk:-158520732_1'
    for changed in ({'photos': [{'type': 'photo'}]}, {'published_at': '2026-06-02T00:00:00+00:00'}):
        class TextStore(Store):
            def text_candidates(self, limit): return [(key, stamp, 'Title', 'Body')]
            def source_review(self, key, reason): self.events.append(('source_review', key, reason))
        class WP:
            def find(self, *args): raise AssertionError('must not reconcile changed observation')
        class TextVK(VK):
            def __init__(self): super().__init__(ScanResult((key,), True, '')); self.calls = 0
            def extract(self, key):
                self.calls += 1
                payload = {'title': 'Title', 'text': 'Body', 'published_at': stamp.isoformat(), 'photos': []}
                if self.calls == 2: payload.update(changed)
                return SimpleNamespace(status='ready', data=payload, reason='')
        store = TextStore()
        result = run_once(settings(), DB(), TextVK(), store=store, wp=WP(), now=NOW)
        assert result.status == 'incomplete'
        assert any(e[0] == 'post' and all(e[2].data.get(k) == v for k, v in changed.items()) for e in store.events)
        assert any(e[0] == 'source_review' for e in store.events)


def test_text_recheck_records_auth_stop_before_return():
    key = 'vk:-158520732_1'
    stamp = datetime(2026, 6, 1, tzinfo=timezone.utc)
    class TextStore(Store):
        def text_candidates(self, limit): return [(key, stamp, 'Title', 'Body')]
    class WP:
        def find(self, *args): raise AssertionError('authentication stopped processing')
    class TextVK(VK):
        def __init__(self): super().__init__(ScanResult((key,), True, '')); self.calls = 0
        def extract(self, key):
            self.calls += 1
            if self.calls == 2: return SimpleNamespace(status='auth_required', data=None, reason='VK session expired')
            return SimpleNamespace(status='ready', data={'title': 'Title', 'text': 'Body', 'published_at': stamp.isoformat(), 'photos': []}, reason='')
    store = TextStore()
    result = run_once(settings(), DB(), TextVK(), store=store, wp=WP(), now=NOW)
    assert result.status == 'auth_required'
    assert any(e[0] == 'post' and e[2].status == 'auth_required' for e in store.events)
