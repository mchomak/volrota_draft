import unittest
from datetime import datetime, timezone

from volrota_sync.adapters.vk import normalize_post_url, VKAdapter
from volrota_sync.adapters.wordpress import WordPressAdapter, WritesDisabled


class AdaptersTests(unittest.TestCase):
    def test_vk_url_identity_and_origin(self):
        self.assertEqual(normalize_post_url('https://vk.com/feed?w=wall-158520732_123', -158520732), 'vk:-158520732_123')
        for url in ('https://evil.example/wall-158520732_123', 'https://vk.com/wall-1_123', 'http://vk.com/wall-158520732_123'):
            with self.assertRaises(ValueError):
                normalize_post_url(url, -158520732)

    def test_unavailable_scanner_does_not_claim_completeness(self):
        result = VKAdapter().scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))
        self.assertFalse(result.complete)
        self.assertEqual(result.posts, ())
        self.assertTrue(result.reason)

    def test_writer_is_disabled_even_if_enabled_without_verified_backend(self):
        with self.assertRaises(WritesDisabled):
            WordPressAdapter(writes_enabled=True).create_draft({'source_key': 'vk:-158520732_123'})


class BrowserDiscoveryTests(unittest.TestCase):
    def setUp(self):
        from unittest.mock import Mock
        from volrota_sync.browser import VK_PROFILE
        self.page = Mock()
        self.page.locator.side_effect = lambda selector: Mock(first=Mock(is_visible=Mock(return_value=selector == VK_PROFILE)))

    def test_extract_reads_legacy_snapshot_but_requires_review(self):
        from unittest.mock import Mock, patch
        page = self.page
        page.url = 'https://vk.ru/wall-158520732_7'
        snapshot = {'post_id': '-158520732_7', 'title': 'News', 'text': 'Full text', 'published_at': '2024-01-01T10:00:00', 'diagnostics': {'secret': 'x'}, 'photos': [], 'videos': []}
        with patch('legacy.volrota_vk_to_wp_v6_4.snapshot_post', return_value=snapshot):
            result = VKAdapter(page=page).extract('vk:-158520732_7')
        self.assertEqual(result.status, 'review')
        self.assertEqual(result.data['title'], 'News')
        self.assertNotIn('diagnostics', result.data)

    def test_discovery_uses_legacy_visible_links_but_remains_incomplete(self):
        from unittest.mock import Mock
        page = self.page
        page.url = 'https://vk.ru/volrota'
        page.evaluate.side_effect = [[{'id': '-158520732_7'}], [{'id': '-158520732_7'}, {'id': '-158520732_8'}]]
        result = VKAdapter(page=page, max_steps=2).scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))
        self.assertEqual(result.posts, ('vk:-158520732_7', 'vk:-158520732_8'))
        self.assertFalse(result.complete)
        self.assertEqual(page.evaluate.call_count, 2)

    def test_api_inventory_uses_exact_dates_but_does_not_claim_unverified_completeness(self):
        from unittest.mock import Mock
        page = self.page
        page.url = 'https://vk.ru/volrota'
        page.evaluate.return_value = []
        unix = 1704067200
        def item(n, date, **extra):
            return dict(id=n, owner_id=-158520732, date=date, text='Headline\nBody\n#Topic',
                        post_type='post', attachments=[], **extra)
        payload = {'response': {'count': 3, 'items': [item(4, unix-9, is_pinned=1), item(3, unix+400), item(2, unix-1)]}}
        api = Mock(url='https://api.vk.com/method/wall.get?owner_id=-158520732&offset=0', status=200)
        api.request.method = 'GET'
        api.request.frame = page.main_frame
        api.json.return_value = payload
        callbacks = {}
        page.on.side_effect = lambda event, handler: callbacks.update({event:handler})
        page.goto.side_effect = lambda *a, **k: callbacks['response'](api)
        adapter = VKAdapter(page=page)
        result = adapter.scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))
        self.assertFalse(result.complete)
        self.assertEqual(result.posts, ('vk:-158520732_3',))
        self.assertEqual(result.observations[0].published_at, datetime(2024, 1, 1, 0, 6, 40, tzinfo=timezone.utc))
        self.assertFalse(adapter.cache)
        payload['response']['count'] = 5
        self.assertFalse(adapter.scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc)).complete)

    def test_login_redirect_stops_discovery(self):
        from unittest.mock import Mock
        page = Mock()
        page.url = 'https://vk.ru/login'
        result = VKAdapter(page=page).scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))
        self.assertFalse(result.complete)
        self.assertIn('authorization', result.reason)
        page.evaluate.assert_not_called()

    def test_existing_wp_draft_is_read_from_exact_editor(self):
        from unittest.mock import Mock
        page = Mock()
        page.url = 'https://volrota.ru/wp-admin/post.php?post=42&action=edit'
        values = {'#post_ID': '42', '#original_post_status': 'draft', '#title': 'Title', '#content': 'Body'}
        page.locator.side_effect = lambda name: Mock(count=Mock(return_value=1), input_value=Mock(return_value=values[name]))
        result = WordPressAdapter(page=page).read(42)
        self.assertEqual(result['status'], 'draft')
        self.assertEqual(result['content'], 'Body')
        page.goto.assert_called_once()

    def test_wp_read_rejects_redirect(self):
        from unittest.mock import Mock
        page = Mock()
        page.url = 'https://volrota.ru/wp-login.php'
        with self.assertRaises(RuntimeError):
            WordPressAdapter(page=page).read(42)
        page.locator.assert_not_called()

    def test_scan_exception_is_not_empty_success(self):
        from unittest.mock import Mock
        page = Mock()
        page.goto.side_effect = RuntimeError('network failure')
        result = VKAdapter(page=page).scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))
        self.assertFalse(result.complete)
        self.assertTrue(result.reason)

    def test_denied_http_response_stops_without_reading_feed(self):
        from unittest.mock import Mock
        page = Mock()
        page.url = 'https://vk.ru/volrota'
        page.goto.return_value.status = 403
        result = VKAdapter(page=page).scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))
        self.assertFalse(result.complete)
        page.evaluate.assert_not_called()

def test_feed_observations_do_not_extract_media_or_cache_content():
    from unittest.mock import Mock, patch
    from volrota_sync.adapters.vk import VKAdapter
    page = Mock()
    page.url = 'https://vk.ru/volrota'
    page.locator.return_value.first.is_visible.return_value = False
    page.evaluate.return_value = []
    api = Mock(url='https://api.vk.com/method/wall.get?owner_id=-158520732&offset=0', status=200)
    api.request.method = 'GET'
    api.request.frame = page.main_frame
    api.json.return_value = {'response': {'count': 1, 'items': [{'owner_id': -158520732, 'id': 7, 'date': 1704067200, 'attachments': [{'type': 'video'}]}]}}
    callbacks = {}
    page.on.side_effect = lambda event, handler: callbacks.update({event: handler})
    page.goto.side_effect = lambda *a, **k: callbacks['response'](api)
    adapter = VKAdapter(page=page, max_steps=1)
    with patch('volrota_sync.adapters.vk._api_extraction', side_effect=AssertionError('feed extraction')):
        result = adapter.scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))
    assert result.posts == ('vk:-158520732_7',)
    assert not result.complete
    assert result.observations[0].published_at == datetime(2024, 1, 1, tzinfo=timezone.utc)
    assert not adapter.cache
    assert not adapter.photo_urls


def test_complete_api_inventory_does_not_stop_feed_scrolling():
    from unittest.mock import Mock
    page = Mock(url='https://vk.ru/volrota')
    page.locator.return_value.first.is_visible.return_value = False
    page.evaluate.return_value = [{'id': '-158520732_7'}]
    api = Mock(url='https://api.vk.com/method/wall.get?owner_id=-158520732&offset=0', status=200)
    api.request.method, api.request.frame = 'GET', page.main_frame
    api.json.return_value = {'response': {'count': 1, 'items': [
        {'owner_id': -158520732, 'id': 7, 'date': 1704067200}]}}
    callbacks = {}
    page.on.side_effect = lambda event, handler: callbacks.update({event: handler})
    page.goto.side_effect = lambda *a, **k: callbacks['response'](api)

    result = VKAdapter(page=page, max_steps=2).scan(
        datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))

    assert not result.complete
    assert result.posts == ('vk:-158520732_7',)
    page.mouse.wheel.assert_called_once_with(0, 820)
    assert page.evaluate.call_count == 2


def test_guest_scan_finishes_before_opening_post_and_reading_media(monkeypatch):
    from unittest.mock import Mock

    opener = Mock()
    monkeypatch.setattr('volrota_sync.adapters.vk.build_opener', opener)
    page = Mock(url='https://vk.ru/volrota')
    page.locator.return_value.first.is_visible.return_value = False
    page.evaluate.side_effect = [[{'id': '-158520732_7'}], [{'id': '-158520732_7'}]]
    callbacks = {}
    page.on.side_effect = lambda event, handler: callbacks.update({event: handler})
    item = {'owner_id': -158520732, 'id': 7, 'date': 1704067200,
            'text': 'Headline\nBody', 'post_type': 'post', 'attachments': [
                {'type': 'photo', 'photo': {'owner_id': -1, 'id': 11,
                                           'sizes': [{'url': 'https://sun.userapi.com/p', 'width': 10, 'height': 10}]}},
                {'type': 'video', 'video': {'owner_id': -1, 'id': 10,
                                           'player': 'https://vk.com/video_ext.php?oid=-1&id=10'}}]}
    response = Mock(url='https://api.vk.com/method/wall.getById?posts=-158520732_7', status=200)
    response.request.method, response.request.frame = 'GET', page.main_frame
    response.json.return_value = {'response': [item]}

    def navigate(url, **kwargs):
        page.url = url
        if '/wall' in url:
            assert page.evaluate.call_count == 2
            callbacks['response'](response)
        return None

    page.goto.side_effect = navigate
    adapter = VKAdapter(page=page, max_steps=2)
    scanned = adapter.scan(datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))
    assert scanned.posts == ('vk:-158520732_7',)
    assert not scanned.complete
    assert not adapter.photo_urls
    opener.assert_not_called()

    extracted = adapter.extract(scanned.posts[0])
    assert extracted.status == 'ready'
    assert extracted.data['videos'][0]['embed_url'] == 'https://vk.com/video_ext.php?oid=-1&id=10&autoplay=0'
    assert adapter.photo_urls[('vk:-158520732_7', -1, 11)] == ['https://sun.userapi.com/p']
    assert [call.args[0] for call in page.goto.call_args_list] == [
        'https://vk.ru/volrota', 'https://vk.ru/wall-158520732_7']
    opener.assert_not_called()


def test_discovery_waits_for_delayed_feed_cards_up_to_thirty_seconds():
    from unittest.mock import Mock
    page = Mock(url='https://vk.ru/volrota')
    page.locator.return_value.first.is_visible.return_value = False
    page.evaluate.side_effect = [[]] * 8 + [[{'id': '-158520732_7'}]] * 30

    result = VKAdapter(page=page, max_steps=40).scan(
        datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))

    assert result.posts == ('vk:-158520732_7',)
    assert not result.complete
    assert sum(call.args[0] for call in page.wait_for_timeout.call_args_list) >= 30000


def test_empty_feed_waits_at_least_thirty_seconds_before_stopping():
    from unittest.mock import Mock
    page = Mock(url='https://vk.ru/volrota')
    page.locator.return_value.first.is_visible.return_value = False
    page.evaluate.return_value = []

    result = VKAdapter(page=page, max_steps=40).scan(
        datetime(2024, 1, 1, tzinfo=timezone.utc), datetime(2024, 1, 2, tzinfo=timezone.utc))

    assert not result.complete
    assert sum(call.args[0] for call in page.wait_for_timeout.call_args_list) >= 30000
