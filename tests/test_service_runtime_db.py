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


def test_anchored_queue_prepares_absent_posts_in_order_across_runs(store):
    from volrota_sync.adapters.vk import ScanObservation, ScanResult
    from volrota_sync.adapters.wordpress import DuplicateResult
    from volrota_sync.runtime import run_once

    stamps = [datetime(2024, 1, day, tzinfo=timezone.utc) for day in (1, 2, 3)]
    observations = tuple(ScanObservation(f'vk:-1_{n}', f'https://vk.ru/wall-1_{n}', stamp)
                         for n, stamp in enumerate(stamps, 1))
    store.settings.initial_scan_anchor_url = observations[0].url
    store.settings.initial_scan_from = stamps[0]
    store.settings.sync_timezone = 'UTC'
    store.settings.browser_mode = 'headless'
    store.settings.max_posts_per_run = 1
    store.settings.wp_base_url = 'https://example.org'
    store.initialize_anchor(observations[0])
    calls = []

    class VK:
        def scan(self, start, end):
            return ScanResult(tuple(o.key for o in observations), True, '', observations=observations,
                              reached_anchor=observations[0].key)
        def extract(self, key):
            calls.append(key)
            stamp = observations[int(key.rsplit('_', 1)[1]) - 1].published_at
            return ExtractResult('ready', {**data(key), 'published_at': stamp.isoformat(),
                                          'date_source': 'vk_wall_timestamp'}, '', True)

    class WP:
        def find_exact(self, key): return DuplicateResult('absent')
        def find(self, key, title, body): return DuplicateResult('absent')

    end = datetime(2024, 2, 1, tzinfo=timezone.utc)
    for expected in range(1, 4):
        run_once(store.settings, store.db, VK(), wp=WP(), now=end)
        assert calls == [o.key for o in observations[:expected]]
        assert store.anchor().key == observations[0].key
    with store.db.session() as s:
        posts = s.scalars(select(SourcePost).order_by(SourcePost.post_id)).all()
        assert [p.status for p in posts] == ['ready'] * 3
        assert all(p.snapshot['_sync']['wordpress_duplicate_check']['status'] == 'absent' for p in posts)


@pytest.mark.parametrize('duplicate_status', ['candidate', 'auth_required'])
def test_anchored_queue_recovers_interrupted_ready_post_and_blocks_unverified_duplicate(store, duplicate_status):
    from volrota_sync.adapters.vk import ScanObservation, ScanResult
    from volrota_sync.adapters.wordpress import DuplicateResult
    from volrota_sync.runtime import run_once

    stamp = datetime(2024, 1, 1, tzinfo=timezone.utc)
    observation = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    store.settings.initial_scan_anchor_url = observation.url
    store.settings.initial_scan_from = stamp
    store.settings.sync_timezone = 'UTC'
    store.settings.browser_mode = 'headless'
    store.settings.max_posts_per_run = 1
    store.settings.wp_base_url = 'https://example.org'
    store.initialize_anchor(observation)
    payload = {**data('body'), 'date_source': 'vk_wall_timestamp'}
    store.save_post(observation.key, ExtractResult('ready', payload, ''))

    class VK:
        def scan(self, start, end):
            return ScanResult((observation.key,), True, '', observations=(observation,),
                              reached_anchor=observation.key)
        def extract(self, key):
            return ExtractResult('ready', payload, '')

    class WP:
        def find_exact(self, key): return DuplicateResult('absent')
        def find(self, key, title, body): return DuplicateResult(duplicate_status, reason='unverified')

    result = run_once(store.settings, store.db, VK(), wp=WP(), now=datetime(2024, 2, 1, tzinfo=timezone.utc))
    assert result.status == ('auth_required' if duplicate_status == 'auth_required' else 'review')
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.status == 'review'
        assert post.snapshot['_sync']['wordpress_duplicate_check']['status'] == duplicate_status


@pytest.mark.parametrize('observed_date', ['2024-01-02T00:00:00+00:00', None])
def test_extraction_preserves_proven_feed_timestamp(store, observed_date):
    from volrota_sync.adapters.vk import ScanObservation

    key = 'vk:-1_1'
    stamp = datetime(2024, 1, 1, tzinfo=timezone.utc)
    store.discover([key])
    store.record_observations([ScanObservation(key, 'https://vk.ru/wall-1_1', stamp)])
    store.save_post(key, ExtractResult('ready', {**data('body'), 'published_at': observed_date}, ''))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.source_published_at == stamp
        assert post.date_source == 'vk_wall_timestamp'
        assert post.status == 'review'
        assert post.reason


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
    def session(settings, db=None, run_id=None): yield adapter
    monkeypatch.setattr(runtime, '_vk_session', session)
    result = runtime.extract_one(store.settings, store.db, 'https://vk.ru/wall-1_29')
    assert result['status'] == 'auth_required'
    assert result['downloaded'] == 1
    assert result['failed'] == 1
    assert result['photos'] == 2

def test_explicit_anchor_does_not_infer_old_checkpoint_and_preserves_identity(store):
    from volrota_sync.adapters.vk import ScanObservation
    from volrota_sync.models import SyncAnchor
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    observation = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    assert store.anchor() is None
    store.initialize_anchor(observation)
    assert store.anchor() == observation
    with pytest.raises(ValueError):
        store.initialize_anchor(ScanObservation('vk:-1_2', 'https://vk.ru/wall-1_2', stamp))
    with store.db.session() as s:
        assert len(s.scalars(select(SyncAnchor)).all()) == 1

def test_reconciliation_saves_gap_and_anchor_atomically(store):
    from uuid import uuid4
    from volrota_sync.adapters.vk import ScanObservation
    from volrota_sync.models import SyncAnchor, ScanReconciliation, SyncRun, WpMapping
    dates = [datetime(2026, 10, 1, tzinfo=timezone.utc), datetime(2026, 11, 28, tzinfo=timezone.utc), datetime(2026, 12, 1, tzinfo=timezone.utc), datetime(2026, 12, 2, tzinfo=timezone.utc)]
    observations = [ScanObservation(f'vk:-1_{i}', f'https://vk.ru/wall-1_{i}', date) for i, date in enumerate(dates, 1)]
    store.settings.wp_base_url = 'https://example.org'
    store.initialize_anchor(observations[0])
    store.discover([o.key for o in observations])
    with store.db.session() as s:
        run = SyncRun(trigger='manual', browser_mode='headless', status='running'); s.add(run); s.flush(); run_id = run.id
        ids = {}
        for post in s.scalars(select(SourcePost)).all():
            if post.post_id != 3:
                mapping = WpMapping(source_post_id=post.id, target_site='https://example.org', wp_post_id=post.post_id, status='done', intent_id=uuid4(), remote_marker=f'vk:-1_{post.post_id}', verified_at=dates[0])
                s.add(mapping); s.flush(); ids[post.post_id] = mapping.id
    from volrota_sync.adapters.vk import ScanResult
    scan = ScanResult(tuple(o.key for o in observations), True, 'anchor reached', observations=tuple(observations), reached_anchor='vk:-1_1')
    checks = {f'vk:-1_{i}': ('match', ids[i]) if i != 3 else ('absent', None) for i in range(1, 5)}
    broken = dict(checks); broken['vk:-1_4'] = ('match', 999999)
    with pytest.raises(ValueError):
        store.commit_reconciliation(run_id, datetime(2026, 12, 3, tzinfo=timezone.utc), scan, broken)
    assert store.anchor().key == 'vk:-1_1'
    with store.db.session() as s:
        assert s.scalars(select(ScanReconciliation)).all() == []
    store.commit_reconciliation(run_id, datetime(2026, 12, 3, tzinfo=timezone.utc), scan, checks)
    assert store.anchor().key == 'vk:-1_2'
    with store.db.session() as s:
        assert len(s.scalars(select(ScanReconciliation)).all()) == 4
        assert s.scalar(select(SyncAnchor)).last_complete_scan_at == datetime(2026, 12, 3, tzinfo=timezone.utc)

def test_incomplete_feed_keeps_proven_dates_and_rejects_conflicts_atomically(store):
    from volrota_sync.adapters.vk import ScanObservation
    from datetime import timedelta
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    store.discover(['vk:-1_1', 'vk:-1_2'])
    first = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    second = ScanObservation('vk:-1_2', 'https://vk.ru/wall-1_2', stamp)
    store.record_observations([first])
    with pytest.raises(ValueError):
        store.record_observations([second, ScanObservation(first.key, first.url, stamp + timedelta(seconds=1))])
    with store.db.session() as s:
        posts = {p.post_id: p for p in s.scalars(select(SourcePost)).all()}
        assert posts[1].source_published_at == stamp
        assert posts[2].source_published_at is None

def test_exact_marker_link_is_saved_with_reconciliation_in_one_transaction(store):
    from volrota_sync.adapters.vk import ScanObservation, ScanResult
    from volrota_sync.adapters.wordpress import ExactResult
    from volrota_sync.models import SyncRun, WpMapping, SyncAnchor
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    store.settings.wp_base_url = 'https://example.org'
    observation = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    store.initialize_anchor(observation)
    with store.db.session() as s:
        run = SyncRun(trigger='manual', browser_mode='headless', status='running'); s.add(run); s.flush(); run_id = run.id
    scan = ScanResult((observation.key,), True, '', observations=(observation,), reached_anchor=observation.key)
    exact = ExactResult('match', 9, 'publish', 'https://example.org/news/', stamp, source_key=observation.key, identity_method='source_marker')
    store.commit_reconciliation(run_id, datetime(2026, 12, 1, tzinfo=timezone.utc), scan, {observation.key: ('match', exact)})
    with store.db.session() as s:
        mapping = s.scalar(select(WpMapping)); anchor = s.scalar(select(SyncAnchor))
        assert (mapping.wp_post_id, mapping.wp_url, mapping.status) == (9, 'https://example.org/news/', 'matched')
        assert mapping.verification['identity_method'] == 'source_marker'
        assert anchor.wp_mapping_id == mapping.id
        assert anchor.latest_published_mapping_id == mapping.id
        assert anchor.latest_published_at == stamp

@pytest.mark.parametrize('stored_wp_id,post_status', [(None, 'wp_uncertain'), (8, 'discovered'), (9, 'discovered')])
def test_exact_match_does_not_replace_unverified_mapping(store, stored_wp_id, post_status):
    from uuid import uuid4
    from volrota_sync.adapters.vk import ScanObservation, ScanResult
    from volrota_sync.adapters.wordpress import ExactResult
    from volrota_sync.models import ScanReconciliation, SyncRun, WpMapping
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    store.settings.wp_base_url = 'https://example.org'
    observation = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    store.initialize_anchor(observation)
    with store.db.session() as s:
        post = s.scalar(select(SourcePost)); post.status = post_status
        mapping = WpMapping(source_post_id=post.id, target_site='https://example.org', wp_post_id=stored_wp_id,
                            status='writing', intent_id=uuid4(), remote_marker=observation.key)
        run = SyncRun(trigger='manual', browser_mode='headless', status='running'); s.add_all([mapping, run]); s.flush()
        run_id, mapping_id, intent_id = run.id, mapping.id, mapping.intent_id
    scan = ScanResult((observation.key,), True, '', observations=(observation,), reached_anchor=observation.key)
    exact = ExactResult('match', 9, 'draft', 'https://example.org/news/', source_key=observation.key)
    store.commit_reconciliation(run_id, datetime(2026, 12, 1, tzinfo=timezone.utc), scan, {observation.key: ('match', exact)})
    with store.db.session() as s:
        mappings = s.scalars(select(WpMapping)).all()
        assert len(mappings) == 1
        assert (mappings[0].id, mappings[0].intent_id, mappings[0].wp_post_id, mappings[0].status) == (mapping_id, intent_id, stored_wp_id, 'writing')
        reconciliation = s.scalar(select(ScanReconciliation))
        assert reconciliation.result == 'uncertain'
        assert reconciliation.reason
    assert store.anchor().key == observation.key

def test_reconciliation_saves_uncertainty_reason(store):
    from volrota_sync.adapters.vk import ScanObservation, ScanResult
    from volrota_sync.models import ScanReconciliation, SyncRun
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    store.settings.wp_base_url = 'https://example.org'
    observation = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    store.initialize_anchor(observation)
    with store.db.session() as s:
        run = SyncRun(trigger='manual', browser_mode='headless', status='running'); s.add(run); s.flush(); run_id = run.id
    scan = ScanResult((observation.key,), True, '', observations=(observation,), reached_anchor=observation.key)
    store.commit_reconciliation(run_id, datetime(2026, 12, 1, tzinfo=timezone.utc), scan,
                                {observation.key: ('uncertain', None, 'incomplete WordPress collection')})
    with store.db.session() as s:
        row = s.scalar(select(ScanReconciliation))
        assert row.result == 'uncertain'
        assert row.reason == 'incomplete WordPress collection'

def test_exact_match_to_another_sources_wordpress_id_stays_uncertain(store):
    from uuid import uuid4
    from volrota_sync.adapters.vk import ScanObservation, ScanResult
    from volrota_sync.adapters.wordpress import ExactResult
    from volrota_sync.models import ScanReconciliation, SyncRun, WpMapping
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    store.settings.wp_base_url = 'https://example.org'
    observation = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    store.initialize_anchor(observation)
    store.discover(['vk:-1_2'])
    with store.db.session() as s:
        other = s.scalar(select(SourcePost).where(SourcePost.post_id == 2))
        mapping = WpMapping(source_post_id=other.id, target_site='https://example.org', wp_post_id=9,
                            status='done', verified_at=stamp, intent_id=uuid4(), remote_marker='vk:-1_2')
        run = SyncRun(trigger='manual', browser_mode='headless', status='running'); s.add_all([mapping, run]); s.flush(); run_id = run.id
    scan = ScanResult((observation.key,), True, '', observations=(observation,), reached_anchor=observation.key)
    exact = ExactResult('match', 9, 'draft', 'https://example.org/news/', source_key=observation.key)
    result = store.commit_reconciliation(run_id, datetime(2026, 12, 1, tzinfo=timezone.utc), scan, {observation.key: ('match', exact)})
    assert result == {observation.key: 'uncertain'}
    with store.db.session() as s:
        assert len(s.scalars(select(WpMapping)).all()) == 1
        row = s.scalar(select(ScanReconciliation))
        assert row.result == 'uncertain' and row.reason

def test_old_incidental_link_mapping_is_not_reused_as_verified(store):
    from uuid import uuid4
    from volrota_sync.adapters.vk import ScanObservation, ScanResult
    from volrota_sync.models import ScanReconciliation, SyncRun, WpMapping
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    store.settings.wp_base_url = 'https://example.org'
    observation = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    store.initialize_anchor(observation)
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        mapping = WpMapping(source_post_id=post.id, target_site='https://example.org', wp_post_id=9,
                            status='matched', verified_at=stamp, intent_id=uuid4(), remote_marker=observation.key,
                            verification={'identity_method': 'source_link'})
        run = SyncRun(trigger='manual', browser_mode='headless', status='running'); s.add_all([mapping, run]); s.flush()
        run_id, mapping_id = run.id, mapping.id
    assert store.verified_mapping_ids([observation.key]) == {}
    scan = ScanResult((observation.key,), True, '', observations=(observation,), reached_anchor=observation.key)
    result = store.commit_reconciliation(run_id, datetime(2026, 12, 1, tzinfo=timezone.utc), scan, {observation.key: ('match', mapping_id)})
    assert result == {observation.key: 'uncertain'}
    with store.db.session() as s:
        assert s.get(WpMapping, mapping_id).verification['identity_method'] == 'source_link'
        row = s.scalar(select(ScanReconciliation))
        assert row.result == 'uncertain' and row.reason

def test_old_link_based_anchor_blocks_use_and_reconciliation(store):
    from uuid import uuid4
    from volrota_sync.adapters.vk import ScanObservation, ScanResult
    from volrota_sync.models import SyncAnchor, SyncRun, WpMapping
    stamp = datetime(2026, 10, 1, tzinfo=timezone.utc)
    store.settings.wp_base_url = 'https://example.org'
    observation = ScanObservation('vk:-1_1', 'https://vk.ru/wall-1_1', stamp)
    store.initialize_anchor(observation)
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        mapping = WpMapping(source_post_id=post.id, target_site='https://example.org', wp_post_id=9,
                            status='matched', verified_at=stamp, intent_id=uuid4(), remote_marker=observation.key,
                            verification={'identity_method': 'source_link'})
        run = SyncRun(trigger='manual', browser_mode='headless', status='running'); s.add_all([mapping, run]); s.flush()
        s.scalar(select(SyncAnchor)).wp_mapping_id = mapping.id
        run_id = run.id
    with pytest.raises(ValueError, match='operator review'):
        store.anchor()
    scan = ScanResult((observation.key,), True, '', observations=(observation,), reached_anchor=observation.key)
    with pytest.raises(ValueError, match='operator review'):
        store.commit_reconciliation(run_id, datetime(2026, 12, 1, tzinfo=timezone.utc), scan, {observation.key: ('uncertain', None)})


def test_photo_review_persists_weak_candidate_evidence(store):
    from volrota_sync.adapters.wordpress import DuplicateResult
    from volrota_sync.runtime import WP_ABSENCE_UNCERTAIN
    key = 'vk:-1_1'
    store.discover([key])
    original = {**data('full text'), 'photos': [{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}]}
    store.save_post(key, ExtractResult('ready', original, ''))
    result = DuplicateResult('weak_candidate', 47, 'only title similar', 'draft', 0.9, 0.4)
    store.photo_review(key, result)
    store.save_post(key, ExtractResult('ready', original, ''))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.reason == WP_ABSENCE_UNCERTAIN
        assert post.snapshot['_sync']['wordpress_duplicate_check'] == {
            'status': 'weak_candidate', 'wp_id': 47, 'reason': 'only title similar',
            'wp_status': 'draft', 'title_score': 0.9, 'body_score': 0.4, 'candidates': []}


def test_text_queue_records_duplicate_evidence_and_removes_review_from_queue(store):
    from volrota_sync.adapters.wordpress import DuplicateResult
    key = 'vk:-1_1'
    store.discover([key])
    store.save_post(key, ExtractResult('ready', data('full text'), ''))
    assert [row[0] for row in store.text_candidates(10)] == [key]
    result = DuplicateResult('weak_candidate', 47, 'review text', 'draft', 0.9, 0.4)
    store.text_review(key, result)
    assert store.text_candidates(10) == []
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        evidence = post.snapshot['_sync']['wordpress_duplicate_check']
        assert post.status == 'review'
        assert (evidence['status'], evidence['wp_id'], evidence['body_score']) == ('weak_candidate', 47, 0.4)


@pytest.mark.parametrize('photos, duplicate_status', [(False, 'weak_candidate'), (True, 'match')])
def test_wp_review_and_evidence_survive_source_refresh(store, photos, duplicate_status):
    from volrota_sync.adapters.wordpress import DuplicateResult
    key = 'vk:-1_1'
    original = {**data('full text'), 'photos': ([{'type': 'photo', 'owner_id': -1, 'media_id': 3, 'order': 1}] if photos else [])}
    store.discover([key])
    store.save_post(key, ExtractResult('ready', original, ''))
    result = DuplicateResult(duplicate_status, 47, 'review evidence', 'draft', 0.9, 0.4)
    (store.photo_review if photos else store.text_review)(key, result)
    with store.db.session() as s:
        reason = s.scalar(select(SourcePost)).reason
    store.save_post(key, ExtractResult('ready', original, ''))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert (post.status, post.reason) == ('review', reason)
        assert post.snapshot['_sync']['wordpress_duplicate_check']['wp_id'] == 47


@pytest.mark.parametrize('stop_status', ['retryable_error', 'auth_required'])
def test_text_recheck_stop_retains_source_and_evidence_through_run_once(store, stop_status):
    from volrota_sync.adapters.vk import ScanResult
    from volrota_sync.runtime import RETRY_EXHAUSTED, run_once
    key = 'vk:-1_1'
    start = datetime(2023, 1, 1, tzinfo=timezone.utc)
    end = datetime(2025, 1, 1, tzinfo=timezone.utc)
    store.settings.browser_mode = 'headless'
    store.settings.max_posts_per_run = 1
    store.discover([key], start, end)
    original = data('original content')
    store.save_post(key, ExtractResult('ready', original, ''))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        snapshot = dict(post.snapshot)
        meta = dict(snapshot['_sync'])
        meta['wordpress_duplicate_check'] = {'status': 'uncertain', 'wp_id': 47}
        snapshot['_sync'] = meta
        post.snapshot = snapshot
    store.candidates = lambda keys, limit: []
    store.pending_count = lambda keys: 0
    class VK:
        def scan(self, start, end): return ScanResult((), True, '')
        def extract(self, key): return ExtractResult(stop_status, None, 'VK access stopped')
    class WP:
        def find(self, *args): pytest.fail('must stop before WordPress search')
    for i in range(5 if stop_status == 'retryable_error' else 1):
        if i:
            with store.db.session() as s:
                s.scalar(select(SourcePost)).next_retry_at = None
        result = run_once(store.settings, store.db, VK(), wp=WP(), start=start, end=end)
        assert result.status == ('incomplete' if stop_status == 'retryable_error' else 'auth_required')
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert post.status == 'review'
        assert post.body_text == 'original content'
        assert post.snapshot['_sync']['wordpress_duplicate_check']['wp_id'] == 47
        if stop_status == 'retryable_error':
            assert post.next_retry_at == RETRY_EXHAUSTED
            assert post.snapshot['_sync']['read_failures'] == 5
        else:
            assert post.reason == 'VK access stopped'


def test_done_auth_stop_preserves_transfer_result(store):
    key = 'vk:-1_33'
    store.discover([key])
    store.save_post(key, ExtractResult('ready', data('original'), ''))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        post.status, post.reason = 'done', 'original result'
    store.save_post(key, ExtractResult('auth_required', None, 'VK session expired'))
    with store.db.session() as s:
        post = s.scalar(select(SourcePost))
        assert (post.status, post.reason, post.body_text) == ('done', 'original result', 'original')
        assert post.snapshot['_sync']['read_issue'] == 'VK session expired'
