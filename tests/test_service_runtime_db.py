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


@pytest.mark.parametrize('repeat_discovery', [False, True])
def test_regular_photo_queue_resumes_in_date_and_numeric_id_order(store, tmp_path, repeat_discovery):
    from volrota_sync import media
    from volrota_sync.adapters.vk import ScanResult
    from volrota_sync.adapters.wordpress import DuplicateResult
    from volrota_sync.runtime import run_once
    from tests.test_service_media import png_bytes

    store.settings.browser_mode = 'headless'
    store.settings.max_posts_per_run = 2
    store.settings.media_dir = tmp_path
    oldest, tied, newest = 'vk:-1_2', 'vk:-1_10', 'vk:-1_1'
    dates = {oldest: '2024-02-01T02:00:00+02:00', tied: '2024-02-01T00:00:00+00:00',
             newest: '2024-02-01T02:00:00+00:00'}
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 3, 1, tzinfo=timezone.utc)
    body = png_bytes()
    details = media.inspect_image(body, 'image/png', len(body))
    events = []

    class VK:
        def __init__(self, keys):
            self.keys = keys
            self.extracted = set()

        def scan(self, start, end):
            return ScanResult(self.keys, True, '')

        def extract(self, key):
            self.extracted.add(key)
            return ExtractResult('ready', {**data(key), 'published_at': dates[key],
                'photos': [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}]}, '')

        def photo(self, key, owner, identity):
            assert key in self.extracted
            events.append(('photo', key))
            return body, details

    class WP:
        def find(self, key, title, body):
            assert (title, body) == ('Title', key)
            events.append(('find', key))
            return DuplicateResult('absent')

    def run(keys):
        return run_once(store.settings, store.db, VK(keys), wp=WP(), start=start, end=end)

    keys = (tied, oldest, newest)
    assert run(keys).status == 'incomplete'
    assert events == []
    second = run(keys if repeat_discovery else ())
    assert events == [('find', oldest), ('photo', oldest), ('find', tied), ('photo', tied)]
    assert (second.ready, second.review) == (2, 1)
    third = run(keys if repeat_discovery else ())
    assert events[-2:] == [('find', newest), ('photo', newest)]
    assert (third.status, third.review) == ('processed', 0)
    with store.db.session() as s:
        assert s.scalars(select(SourcePost.status)).all() == ['ready'] * 3
    if not repeat_discovery:
        assert run(()).status == 'no_new_posts'
    assert len(events) == 6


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


def test_partial_review_preserves_confirmed_snapshot_and_media(store):
    from volrota_sync.models import PostMedia

    key = 'vk:-1_1'
    original = {**data('full text'), 'date_source': 'vk_api', 'photos': [
        {'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1},
        {'type': 'photo', 'owner_id': -1, 'media_id': 4, 'order': 2},
    ]}
    partial = {**data('truncated text'), 'published_at': None, 'date_raw': '1 Jan', 'photos': original['photos'][:1]}
    store.discover([key])
    store.save_post(key, ExtractResult('ready', original, ''))
    with store.db.session() as s:
        digest = s.scalar(select(SourcePost.content_hash))
        photo_ids = s.scalars(select(PostMedia.id).order_by(PostMedia.position)).all()

    store.save_post(key, ExtractResult('review', partial, 'VK observation is incomplete'))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert (post.status, post.reason) == ('review', 'VK observation is incomplete')
        assert post.body_text == 'full text'
        assert post.content_hash == digest
        assert post.source_published_at == datetime(2024, 1, 1, tzinfo=timezone.utc)
        assert post.date_source == 'vk_api'
        assert post.snapshot['photos'] == original['photos']
        assert post.snapshot['observed_change'] == partial
        assert s.scalars(select(PostMedia.id).order_by(PostMedia.position)).all() == photo_ids


def test_complete_api_video_review_survives_partial_dom_observation(store):
    from volrota_sync.adapters.vk import _api_extraction
    from volrota_sync.models import PostMedia

    key = 'vk:-1_1'
    stamp = datetime(2024, 1, 1, tzinfo=timezone.utc)
    item = {'owner_id': -1, 'id': 1, 'post_type': 'post', 'text': 'Headline\nFull body text.',
            'attachments': [{'type': 'video', 'video': {'owner_id': -1, 'id': 10}}]}
    api_observation = _api_extraction(item, stamp)
    assert api_observation.status == 'review'
    store.discover([key])
    store.save_post(key, api_observation)
    with store.db.session() as s:
        digest = s.scalar(select(SourcePost.content_hash))
        video_id = s.scalar(select(PostMedia.id))

    partial_dom = {**data('Truncated text.'), 'published_at': None, 'date_raw': '1 Jan'}
    store.save_post(key, ExtractResult('review', partial_dom, 'VK observation is incomplete'))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert (post.status, post.reason) == ('review', 'VK observation is incomplete')
        assert post.body_text == 'Full body text.'
        assert post.source_published_at == stamp
        assert post.content_hash == digest
        assert post.snapshot['videos'] == api_observation.data['videos']
        assert post.snapshot['observed_change'] == partial_dom
        assert s.scalar(select(PostMedia.id)) == video_id

    refreshed = _api_extraction({**item, 'text': 'Headline\nUpdated full text.'}, stamp)
    store.save_post(key, refreshed)
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert (post.status, post.reason) == ('review', refreshed.reason)
        assert post.body_text == 'Updated full text.'
        assert 'observed_change' not in post.snapshot
        assert s.scalar(select(PostMedia.id)) == video_id


def test_unverified_video_candidate_is_kept_only_in_snapshot(store):
    from volrota_sync.models import PostMedia

    key = 'vk:-1_1'
    url = 'https://vkvideo.ru/video_ext.php?oid=-1&id=3'
    video = {'type': 'video', 'owner_id': -1, 'media_id': 3, 'order': 1,
             'embed_url_candidate': url, 'embed_verified': False}
    store.discover([key])
    store.save_post(key, ExtractResult('review', {**data('with video'), 'videos': [video]}, 'unverified embed'))
    with store.db.session() as s:
        assert s.scalar(select(SourcePost)).snapshot['videos'][0]['embed_url_candidate'] == url
        assert s.scalar(select(PostMedia)).embed_url is None

    store.save_post(key, ExtractResult('ready', {**data('with video'), 'videos': [
        {**video, 'embed_url': url, 'embed_verified': True}]}, ''))
    with store.db.session() as s:
        assert s.scalar(select(PostMedia)).embed_url == url


@pytest.mark.parametrize('read_status, run_status', [('retryable_error', 'incomplete'), ('review', 'review')])
def test_photo_queue_never_uses_snapshot_when_vk_refresh_is_unavailable(store, read_status, run_status):
    from volrota_sync.adapters.vk import ScanResult
    from volrota_sync.runtime import run_once

    key = 'vk:-1_1'
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 3, 1, tzinfo=timezone.utc)
    store.settings.browser_mode = 'headless'
    store.settings.max_posts_per_run = 1
    store.discover([key], start, end)
    original = {**data('full text'), 'photos': [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}]}
    store.save_post(key, ExtractResult('ready', original, ''))

    class VK:
        def scan(self, start, end): return ScanResult((), True, '')
        def extract(self, post): return ExtractResult(read_status, None, 'VK post unavailable')

    class WP:
        def find(self, *args): pytest.fail('Unable to verify current source content')

    result = run_once(store.settings, store.db, VK(), wp=WP(), start=start, end=end)
    assert (result.status, result.ready, result.review) == (run_status, 0, 1)
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.body_text == 'full text'
        if read_status == 'review':
            assert post.reason == 'VK post unavailable'
        else:
            assert post.next_retry_at is not None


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


def test_reextract_preserves_media_ids_and_order(store):
    from volrota_sync.models import PostMedia
    key = 'vk:-1_20'
    store.discover([key])
    post = data('body')
    photo = {'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 2}
    video = {'type': 'video', 'owner_id': -1, 'media_id': 4, 'order': 1}
    post.update(photos=[photo], videos=[video])
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        rows = s.scalars(select(PostMedia).order_by(PostMedia.position)).all()
        original = {r.kind: r.id for r in rows}
        assert [r.kind for r in rows] == ['video', 'photo']
        rows[1].download_status = 'failed'
    photo['order'], video['order'] = 1, 2
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        rows = s.scalars(select(PostMedia).order_by(PostMedia.position)).all()
        assert [r.kind for r in rows] == ['photo', 'video']
        assert {r.kind: r.id for r in rows} == original
        assert rows[0].download_status == 'failed'


def test_repeated_media_occurrences_keep_distinct_ids(store):
    from volrota_sync.models import PostMedia
    key = 'vk:-1_21'
    store.discover([key])
    post = data('body')
    post['photos'] = [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': n} for n in (1, 2)]
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        original = [r.id for r in s.scalars(select(PostMedia).order_by(PostMedia.position)).all()]
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        assert [r.id for r in s.scalars(select(PostMedia).order_by(PostMedia.position)).all()] == original
        assert len(set(original)) == 2


def test_photo_restart_after_rename_reuses_verified_file(store, tmp_path, monkeypatch):
    from volrota_sync import media
    from volrota_sync.models import PostMedia
    from tests.test_service_media import png_bytes
    key = 'vk:-1_22'
    store.settings.media_dir = tmp_path
    store.discover([key])
    post = data('body')
    post['photos'] = [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}]
    store.save_post(key, ExtractResult('review', post, 'needs review'))
    body = png_bytes()
    details = media.inspect_image(body, 'image/png', len(body))
    class Adapter:
        calls = 0
        def photo(self, *args):
            self.calls += 1
            return body, details
    class Lock:
        def assert_held(self): pass
    adapter = Adapter()
    original = media.store_image
    def interrupt(*args):
        original(*args)
        raise KeyboardInterrupt()
    monkeypatch.setattr(media, 'store_image', interrupt)
    with pytest.raises(KeyboardInterrupt):
        store.download_photos(key, adapter, Lock())
    monkeypatch.setattr(media, 'store_image', original)
    assert store.download_photos(key, adapter, Lock()) == (1, 0)
    assert adapter.calls == 1
    with store.db.session() as s:
        row = s.scalar(select(PostMedia))
        assert row.download_status == 'downloaded'
        assert row.sha256 == details.sha256
        assert row.file_size == len(body)


def test_download_photos_does_not_fetch_video(store, tmp_path):
    key = 'vk:-1_23'
    store.settings.media_dir = tmp_path
    store.discover([key])
    post = data('body')
    post['videos'] = [{'type': 'video', 'owner_id': -1, 'media_id': 3, 'order': 1}]
    store.save_post(key, ExtractResult('ready', post, ''))
    class Adapter:
        def photo(self, *args): raise AssertionError('video must not be downloaded')
    class Lock:
        def assert_held(self): pass
    assert store.download_photos(key, Adapter(), Lock()) == (0, 0)


def test_unavailable_photo_keeps_post_in_review(store, tmp_path):
    from volrota_sync.media import MediaError
    from volrota_sync.models import PostMedia
    key = 'vk:-1_24'
    store.settings.media_dir = tmp_path
    store.discover([key])
    post = data('body')
    post['photos'] = [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}]
    store.save_post(key, ExtractResult('ready', post, ''))
    class Adapter:
        def photo(self, *args): raise MediaError('unavailable')
    class Lock:
        def assert_held(self): pass
    assert store.download_photos(key, Adapter(), Lock()) == (0, 1)
    with store.db.session() as s:
        assert s.scalar(select(SourcePost)).status == 'review'
        assert s.scalar(select(PostMedia)).download_status == 'failed'


def test_transferred_post_detects_cross_type_order_change(store):
    key = 'vk:-1_25'
    store.discover([key])
    post = data('body')
    post['photos'] = [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}]
    post['videos'] = [{'type': 'video', 'owner_id': -1, 'media_id': 4, 'order': 2}]
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        s.scalar(select(SourcePost)).status = 'done'
    post['photos'][0]['order'], post['videos'][0]['order'] = 2, 1
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        assert s.scalar(select(SourcePost)).status == 'source_changed'


def test_photo_authorization_failure_stops_following_downloads(store, tmp_path):
    from volrota_sync.media import PhotoAccessError
    key = 'vk:-1_26'
    store.settings.media_dir = tmp_path
    store.discover([key])
    post = data('body')
    post['photos'] = [{'type': 'photo', 'owner_id': -1, 'media_id': n, 'order': n} for n in (1, 2)]
    store.save_post(key, ExtractResult('ready', post, ''))
    class Adapter:
        calls = 0
        def photo(self, *args):
            self.calls += 1
            raise PhotoAccessError('auth_required')
    class Lock:
        def assert_held(self): pass
    adapter = Adapter()
    with pytest.raises(PhotoAccessError):
        store.download_photos(key, adapter, Lock())
    assert adapter.calls == 1
    with store.db.session() as s:
        assert s.scalar(select(SourcePost)).status == 'review'


def test_old_ambiguous_mixed_order_requires_review(store):
    key = 'vk:-1_27'
    store.discover([key])
    post = data('body')
    post['photos'] = [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}]
    post['videos'] = [{'type': 'video', 'owner_id': -1, 'media_id': 4, 'order': 1}]
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        s.scalar(select(SourcePost)).status = 'done'
    post['videos'][0]['order'] = 2
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        assert s.scalar(select(SourcePost)).status == 'source_changed'


def test_old_valid_snapshot_with_legacy_hash_remains_done(store):
    key = 'vk:-1_28'
    store.discover([key])
    post = data('body')
    post['photos'] = [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}]
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        s.scalar(select(SourcePost)).status = 'done'
    store.save_post(key, ExtractResult('ready', post, ''))
    with store.db.session() as s:
        assert s.scalar(select(SourcePost)).status == 'done'


def test_extract_one_reports_downloads_before_authorization_failure(store, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from volrota_sync import media, runtime
    from tests.test_service_media import png_bytes
    store.settings.media_dir = tmp_path
    post = data('body')
    post['photos'] = [{'type': 'photo', 'owner_id': -1, 'media_id': n, 'order': n} for n in (1, 2)]
    body = png_bytes()
    details = media.inspect_image(body, 'image/png', len(body))
    class Adapter:
        calls = 0
        def extract(self, key): return ExtractResult('ready', post, '')
        def photo(self, *args):
            self.calls += 1
            if self.calls == 2:
                raise media.PhotoAccessError('auth_required')
            return body, details
    adapter = Adapter()
    @contextmanager
    def session(settings): yield adapter
    monkeypatch.setattr(runtime, '_vk_session', session)
    result = runtime.extract_one(store.settings, store.db, 'https://vk.ru/wall-1_29')
    assert result['status'] == 'auth_required'
    assert result['downloaded'] == 1
    assert result['failed'] == 1
    assert result['photos'] == 2
