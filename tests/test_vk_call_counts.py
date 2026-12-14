"""Cold/repeat API call accounting with persisted VK video metadata.

VOLROTA_TEST_DATABASE_URL must point to a disposable PostgreSQL database.
The test creates and removes only its own temporary schema.
"""
import json
import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from urllib.parse import parse_qs

import pytest
from sqlalchemy import create_engine
from sqlalchemy import select
from sqlalchemy.engine import make_url

from volrota_sync.db import Database
from volrota_sync.models import Base, PostMedia
from volrota_sync.runtime import RuntimeStore, run_once
from volrota_sync.config import Settings


DATABASE_URL = os.environ.get('VOLROTA_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not DATABASE_URL, reason='requires a disposable PostgreSQL database')


class _Response:
    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _limit):
        return json.dumps(self.value).encode()


@pytest.fixture
def isolated_database():
    schema = 'vk_call_counts_' + uuid.uuid4().hex
    admin = create_engine(DATABASE_URL)
    with admin.begin() as connection:
        connection.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    scoped_url = make_url(DATABASE_URL).update_query_dict(
        {'options': f'-csearch_path={schema}'}).render_as_string(hide_password=False)
    db = Database(scoped_url)
    try:
        Base.metadata.create_all(db.engine)
        yield db
    finally:
        db.engine.dispose()
        with admin.begin() as connection:
            connection.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()


def test_repeat_run_reuses_persisted_video_player_and_reports_exact_api_counts(
        isolated_database, monkeypatch):
    from volrota_sync.adapters import vk as vk_module

    owner, post_id, video_id = -158520732, 22665, 901
    published = int(datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp())
    source_post = {
        'owner_id': owner,
        'id': post_id,
        'date': published,
        'post_type': 'post',
        'text': 'Заголовок\nТекст публикации',
        'attachments': [{'type': 'video', 'video': {'owner_id': owner, 'id': video_id}}],
    }
    fixture_methods = []
    player = f'https://vk.ru/video_ext.php?oid={owner}&id={video_id}&autoplay=0'

    class _Opener:
        def open(self, request, timeout):
            method = request.full_url.rsplit('/', 1)[-1]
            fixture_methods.append(method)
            fields = parse_qs(request.data.decode())
            assert fields['v'] == ['5.199']
            assert fields['access_token'] == ['fixture-only-key']
            if method == 'wall.get':
                assert fields['owner_id'] == [str(owner)]
                assert fields['count'] == ['100']
                return _Response({'response': {'count': 1, 'items': [source_post]}})
            if method == 'video.get':
                assert fields['videos'] == [f'{owner}_{video_id}']
                return _Response({'response': {'items': [
                    {'owner_id': owner, 'id': video_id, 'player': player}
                ]}})
            pytest.fail(f'unexpected fixture API method: {method}')

    monkeypatch.setattr(vk_module, 'build_opener', lambda: _Opener())
    settings = Settings(
        database_url=DATABASE_URL,
        initial_scan_from=datetime(2026, 11, 1, tzinfo=timezone.utc),
        vk_service_key='fixture-only-key',
        vk_api_budget_monthly=100,
        initial_scan_anchor_url=None,
        vk_owner_id=owner,
        wp_base_url='https://test.invalid',
        wp_write_enabled=False,
        browser_mode='headless',
        lookback_hours=72,
        max_posts_per_run=20,
    )
    store = RuntimeStore(isolated_database, settings)
    from volrota_sync.adapters.wordpress import DuplicateResult

    class _WordPressReadOnly:
        def find(self, key, title, body):
            return DuplicateResult('absent')

    # Pin a wide, deterministic scan window so both runs observe the same fixture.
    scan_start = datetime(2026, 11, 1, tzinfo=timezone.utc)
    scan_end = datetime(2027, 1, 1, tzinfo=timezone.utc)
    first = run_once(settings, isolated_database, store=store, wp=_WordPressReadOnly(),
                     now=scan_end, start=scan_start, end=scan_end)
    with isolated_database.session() as session:
        persisted_player = session.scalar(select(PostMedia.embed_url))
    assert persisted_player == player
    from volrota_sync.runtime import _vk_session
    with _vk_session(settings, isolated_database) as cached_adapter:
        assert cached_adapter.video_cache == {(owner, video_id): player}
    cold_methods = tuple(fixture_methods)
    fixture_methods.clear()
    second = run_once(settings, isolated_database, store=store, wp=_WordPressReadOnly(),
                      now=scan_end, start=scan_start, end=scan_end)
    warm_methods = tuple(fixture_methods)

    assert first.api_calls == 3
    assert cold_methods == ('wall.get', 'wall.get', 'video.get')
    # The second run still scans and verifies the feed, but reuses the durable
    # verified video player instead of issuing another video.get.
    assert second.api_calls == 2
    assert warm_methods == ('wall.get', 'wall.get')
    assert first.status in ('processed', 'review')
    assert second.status in ('processed', 'review', 'no_new_posts')

    # Both runs' durable quota ledger agrees with the per-run report.
    from volrota_sync.vk_budget import budget_usage
    assert budget_usage(isolated_database) == first.api_calls + second.api_calls == 5
