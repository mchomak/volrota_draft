"""PostgreSQL runtime tests: VOLROTA_TEST_DATABASE_URL must be disposable."""
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from volrota_sync.db import Database
from volrota_sync.models import Base, SourcePost
from volrota_sync.runtime import RuntimeStore
from volrota_sync.adapters.vk import ExtractResult

URL = os.environ.get('VOLROTA_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='requires a disposable PostgreSQL database')

@pytest.fixture
def store():
    db = Database(URL)
    Base.metadata.drop_all(db.engine)
    Base.metadata.create_all(db.engine)
    yield RuntimeStore(db, SimpleNamespace(vk_owner_id=-1))
    Base.metadata.drop_all(db.engine)
    db.engine.dispose()


def data(text):
    return {'title': 'Title', 'text': text, 'published_at': '2024-01-01T00:00:00+00:00', 'hashtags': [], 'photos': [], 'videos': []}


def test_changed_transferred_source_preserves_original_snapshot(store):
    key = 'vk:-1_1'
    store.discover([key])
    store.save_post(key, ExtractResult('ready', data('original'), ''))
    with store.db.session() as s:
        s.scalar(select(SourcePost)).status = 'done'
    store.save_post(key, ExtractResult('ready', data('edited'), ''))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.status == 'source_changed'
        assert post.body_text == 'original'
        assert post.snapshot['observed_change']['text'] == 'edited'


def test_queue_rotates_and_retries_observations_outside_current_scan(store):
    keys = ['vk:-1_1', 'vk:-1_2']
    store.discover(keys)
    first = store.candidates(keys, 1)[0]
    store.save_post(first, ExtractResult('review', data('first'), ''))
    assert store.candidates(keys, 1) == [next(k for k in keys if k != first)]
    store.save_post(first, ExtractResult('retryable_error', None, 'temporary'))
    assert first not in store.candidates([], 10)


def test_persisted_discovery_interval_and_backoff_limit(store):
    from datetime import timedelta
    key = 'vk:-1_10'
    begin = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2025, 1, 1, tzinfo=timezone.utc)
    store.discover([key], begin, end)
    store.discover([key], datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert store.intervals(key) == [(begin, end), (datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc))]
    for attempt in range(5):
        store.save_post(key, ExtractResult('retryable_error', None, 'temporary'))
        with store.db.session() as s:
            post = s.scalar(select(SourcePost))
            assert post.next_retry_at > datetime.now(timezone.utc)
            if attempt < 4:
                post.next_retry_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    store.discover([key], begin, end)
    assert key not in store.candidates([key], 10)
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.status == 'review'
        assert 'retry' in post.reason


@pytest.mark.parametrize('discovery_year,run_year', [(2024, 2026), (2026, 2024)])
def test_backlog_keeps_range_across_scan_types_in_database(store, discovery_year, run_year):
    from volrota_sync.adapters.vk import ScanResult
    from volrota_sync.runtime import _scan
    key = 'vk:-1_20'
    begin = datetime(discovery_year, 1, 1, tzinfo=timezone.utc)
    end = datetime(discovery_year + 1, 1, 1, tzinfo=timezone.utc)
    store.discover([key], begin, end)
    class Lock:
        def assert_held(self): pass
    class Scanner:
        def scan(self, start, end): return ScanResult((), True, '')
        def extract(self, post):
            value = data('body')
            value['published_at'] = f'{discovery_year}-06-01T00:00:00+00:00'
            return ExtractResult('ready', value, '')
    _scan(store, Scanner(), datetime(run_year, 1, 1, tzinfo=timezone.utc),
          datetime(run_year + 1, 1, 1, tzinfo=timezone.utc), 1, False, Lock())
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.status == 'ready'


def test_old_queue_without_discovery_context_is_reviewed(store):
    store.discover(['vk:-1_21'])
    store.discover(['vk:-1_21'], datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert store.intervals('vk:-1_21') == []


def test_successful_read_resets_backoff_for_transferred_post(store):
    key = 'vk:-1_22'
    store.discover([key])
    store.save_post(key, ExtractResult('ready', data('original'), ''))
    with store.db.session() as s:
        s.scalar(select(SourcePost)).status = 'done'
    store.save_post(key, ExtractResult('retryable_error', None, 'temporary'))
    assert key not in store.candidates([key], 10)
    store.save_post(key, ExtractResult('ready', data('original'), ''))
    store.save_post(key, ExtractResult('retryable_error', None, 'temporary again'))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.snapshot['_sync']['read_failures'] == 1
        assert post.status == 'done'


def test_exhausted_read_does_not_block_completed_scan_but_is_reported(store):
    from volrota_sync.adapters.vk import ScanResult
    from volrota_sync.runtime import run_once
    from volrota_sync.models import SyncCheckpoint
    key = 'vk:-1_31'
    store.discover([key], datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2025, 1, 1, tzinfo=timezone.utc))
    for _ in range(5): store.save_post(key, ExtractResult('retryable_error', None, 'temporary'))
    class Scanner:
        def scan(self, start, end): return ScanResult((key,), True, '')
        def extract(self, post): raise AssertionError('exhausted post must not be retried')
    end = datetime(2027, 1, 1, tzinfo=timezone.utc)
    settings = SimpleNamespace(browser_mode='headless', initial_scan_from=datetime(2026, 1, 1, tzinfo=timezone.utc), lookback_hours=72, max_posts_per_run=10)
    result = run_once(settings, store.db, Scanner(), store=store, now=end)
    assert result.status == 'review'
    assert result.review == 1
    assert store.pending_count((key,)) == 0
    with store.db.session() as s:
        assert s.scalar(select(SyncCheckpoint)).last_complete_scan_at == end


def test_exhausted_done_retains_reason_and_requires_review_without_pending(store):
    key = 'vk:-1_32'
    store.discover([key])
    store.save_post(key, ExtractResult('ready', data('original'), ''))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        post.status, post.reason = 'done', 'original result'
    for _ in range(5): store.save_post(key, ExtractResult('retryable_error', None, 'temporary'))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.status == 'done'
        assert post.reason == 'original result'
        assert post.snapshot['_sync']['read_issue']
    assert store.exhausted_count() == 1
    assert store.pending_count(()) == 0
    assert store.candidates([key], 10) == []
