from datetime import datetime, timezone

import pytest

from volrota_sync.adapters.vk import VKAdapter, _api_extraction


def test_api_preserves_attachment_order_and_rejects_missing_text():
    item = {'owner_id': -1, 'id': 5, 'post_type': 'post', 'attachments': [
        {'type': 'video', 'video': {'owner_id': -1, 'id': 10}},
        {'type': 'photo', 'photo': {'owner_id': -1, 'id': 11}},
    ]}
    result = _api_extraction(item, datetime(2024, 1, 1, tzinfo=timezone.utc))
    assert result.status == 'review'
    assert not result.observation_complete
    assert result.data['videos'][0]['order'] == 1
    assert result.data['photos'][0]['order'] == 2


def test_photo_without_downloadable_source_requires_review():
    item = {'owner_id': -1, 'id': 5, 'post_type': 'post', 'text': 'Headline\n' + 'Long body text. ' * 10,
            'attachments': [{'type': 'photo', 'photo': {'owner_id': -1, 'id': 11}}]}
    result = _api_extraction(item, datetime(2024, 1, 1, tzinfo=timezone.utc))
    assert result.status == 'review'
    assert result.reason


def test_unverified_api_video_requires_review():
    item = {'owner_id': -1, 'id': 5, 'post_type': 'post', 'text': 'Headline\nBody',
            'attachments': [{'type': 'video', 'video': {'owner_id': -1, 'id': 10}}]}
    result = _api_extraction(item, datetime(2024, 1, 1, tzinfo=timezone.utc))
    assert result.status == 'review'
    assert 'video' in result.reason
    assert result.observation_complete
    video = result.data['videos'][0]
    assert video['embed_url_candidate'] == 'https://vk.com/video_ext.php?oid=-1&id=10&autoplay=0'
    assert video['embed_verified'] is False
    assert 'embed_url' not in video


@pytest.mark.parametrize('text,copy_history,reason', [
    ('Headline\nBody', [{'owner_id': -2, 'id': 8}], 'похоже на репост'),
    ('Поздравляем с праздником!\nBody', [], 'похоже на поздравительную публикацию'),
])
def test_editorial_skip_applies_to_known_video_without_player(text, copy_history, reason):
    item = {'owner_id': -1, 'id': 5, 'post_type': 'post', 'text': text, 'copy_history': copy_history,
            'attachments': [{'type': 'video', 'video': {'owner_id': -1, 'id': 10}}]}

    result = _api_extraction(item, datetime(2024, 1, 1, tzinfo=timezone.utc))

    assert (result.status, result.reason) == ('skipped_editorial', reason)
    assert result.observation_complete
    assert result.data['videos'][0]['embed_verified'] is False


@pytest.mark.parametrize('player,flags', [
    ('http://vk.com/video_ext.php?oid=-1&id=10', {}),
    ('https://vk.com.evil.example/video_ext.php?oid=-1&id=10', {}),
    ('https://vk.com@evil.example/video_ext.php?oid=-1&id=10', {}),
    ('https://user@vk.com/video_ext.php?oid=-1&id=10', {}),
    ('https://vk.com:444/video_ext.php?oid=-1&id=10', {}),
    ('https://vk.com:invalid/video_ext.php?oid=-1&id=10', {}),
    ('https://vk.com/video-1_10?oid=-1&id=10', {}),
    ('https://vk.com/video_ext.php?oid=-2&id=10', {}),
    ('https://vk.com/video_ext.php?oid=-1&id=11', {}),
    ('https://vk.com/video_ext.php?oid=-1&id=10&id=10', {}),
    ('https://vk.com/video_ext.php?oid=-1&id=10&hash=hidden', {}),
    ('https://vk.com/video_ext.php?oid=-1&id=10#hidden', {}),
    ('https://vk.com/video_ext.php?oid=-1&id=10', {'is_private': 1}),
    ('https://vk.com/video_ext.php?oid=-1&id=10', {'access_key': 'hidden'}),
    ('https://vk.com/video_ext.php?oid=-1&id=10', {'content_restricted': 1}),
    ('https://vk.com/video_ext.php?oid=-1&id=10', {'processing': 1}),
])
def test_untrusted_or_restricted_api_player_remains_a_candidate(player, flags):
    item = {'owner_id': -1, 'id': 5, 'post_type': 'post', 'text': 'Headline\nBody',
            'attachments': [{'type': 'video', 'video': {'owner_id': -1, 'id': 10, 'player': player, **flags}}]}
    result = _api_extraction(item, datetime(2024, 1, 1, tzinfo=timezone.utc))
    assert result.status == 'review'
    assert result.data['videos'][0]['embed_verified'] is False
    assert 'embed_url' not in result.data['videos'][0]
    assert 'hidden' not in repr(result)


def test_photo_rejects_bad_response_without_exposing_url(monkeypatch):
    from unittest.mock import Mock
    from volrota_sync.adapters import vk
    from volrota_sync.media import MediaError
    import pytest
    page = Mock()
    response = Mock(status=200, headers={'content-type': 'text/html', 'content-length': '13'})
    response.read.return_value = b'<html></html>'
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    opener = Mock()
    opener.open.return_value = response
    monkeypatch.setattr(vk, 'build_opener', lambda *args: opener)
    page.context.cookies.return_value = []
    adapter = VKAdapter(page=page)
    adapter.photo_urls[('vk:-1_5', -1, 2)] = ['https://sun.userapi.com/photo?token=secret']
    with pytest.raises(MediaError) as error:
        adapter.photo('vk:-1_5', -1, 2)
    assert 'secret' not in str(error.value)
    assert opener.open.call_count == 1


def test_photo_rejects_untrusted_host_without_request():
    from unittest.mock import Mock
    from volrota_sync.media import MediaError
    import pytest
    page = Mock()
    adapter = VKAdapter(page=page)
    adapter.photo_urls[('vk:-1_5', -1, 2)] = ['https://userapi.com.evil.example/photo']
    with pytest.raises(MediaError):
        adapter.photo('vk:-1_5', -1, 2)
    page.context.request.get.assert_not_called()


@pytest.mark.parametrize('player', [None, 'https://vkvideo.ru/video_ext.php?oid=-158520732&id=10&autoplay=1'])
def test_single_post_reads_matching_api_response_and_cleans_listener(player):
    from unittest.mock import Mock
    from volrota_sync.browser import VK_PROFILE
    page = Mock(url='https://vk.ru/wall-158520732_7')
    page.locator.side_effect = lambda selector: Mock(first=Mock(is_visible=Mock(return_value=selector == VK_PROFILE)))
    item = {'owner_id': -158520732, 'id': 7, 'date': 1704067200,
            'text': 'Headline\nBody', 'post_type': 'post', 'attachments': []}
    if player:
        item['attachments'] = [{'type': 'video', 'video': {'owner_id': -158520732, 'id': 10, 'player': player}}]
    response = Mock(url='https://api.vk.com/method/wall.getById?posts=-158520732_7', status=200)
    response.request.method = 'GET'
    response.request.frame = page.main_frame
    response.json.return_value = {'response': [item]}
    callbacks = {}
    page.on.side_effect = lambda _, handler: callbacks.update(response=handler)
    page.goto.side_effect = lambda *a, **k: callbacks['response'](response)
    result = VKAdapter(page=page).extract('vk:-158520732_7')
    assert result.status == 'ready'
    assert result.data['published_at'] == '2024-01-01T00:00:00+00:00'
    if player:
        video = result.data['videos'][0]
        assert video['embed_verified'] is True
        assert video['embed_url'] == 'https://vkvideo.ru/video_ext.php?oid=-158520732&id=10&autoplay=0'
        page.context.request.get.assert_not_called()
    page.remove_listener.assert_called_once_with('response', callbacks['response'])


def test_single_post_api_wrong_identity_does_not_authorize_ready():
    from unittest.mock import Mock, patch
    from volrota_sync.browser import VK_PROFILE
    page = Mock(url='https://vk.ru/wall-158520732_7')
    page.locator.side_effect = lambda selector: Mock(first=Mock(is_visible=Mock(return_value=selector == VK_PROFILE)))
    item = {'owner_id': -158520732, 'id': 8, 'date': 1704067200,
            'text': 'Headline\nBody', 'post_type': 'post', 'attachments': []}
    response = Mock(url='https://api.vk.com/method/wall.getById?posts=-158520732_7', status=200)
    response.request.method, response.request.frame = 'GET', page.main_frame
    response.json.return_value = {'response': [item]}
    callbacks = {}
    page.on.side_effect = lambda _, handler: callbacks.update(response=handler)
    page.goto.side_effect = lambda *a, **k: callbacks['response'](response)
    with patch('legacy.volrota_vk_to_wp_v6_4.snapshot_post', return_value={'post_id': '-158520732_7', 'title': 'x', 'photos': [], 'videos': []}):
        result = VKAdapter(page=page).extract('vk:-158520732_7')
    assert result.status == 'review'


def test_dom_post_without_date_retains_content_for_review():
    from unittest.mock import Mock, patch
    from legacy import volrota_vk_to_wp_v6_4 as legacy_vk
    from volrota_sync.browser import VK_PROFILE

    page = Mock(url='https://vk.ru/wall-158520732_7')
    page.locator.side_effect = lambda selector: Mock(first=Mock(is_visible=Mock(return_value=selector == VK_PROFILE)))
    post = Mock()
    with patch.multiple(
        legacy_vk,
        locate_vk_post=Mock(return_value=post),
        expand_post_text=Mock(return_value=True),
        collect_post_text=Mock(return_value=('Headline\nBody\n#Topic', {})),
        collect_date_candidates=Mock(return_value=([], {})),
        collect_dom_media=Mock(return_value={'attributes': [{'data-video': '-1_10'}]}),
    ):
        result = VKAdapter(page=page).extract('vk:-158520732_7')

    assert result.status == 'review'
    assert 'date' in result.reason
    assert not result.observation_complete
    assert result.data['post_id'] == '-158520732_7'
    assert result.data['title'] == 'Headline'
    assert result.data['text'] == 'Body'
    assert '#Topic' in result.data['hashtags']
    assert not result.data.get('published_at')
    video = result.data['videos'][0]
    assert video['embed_url_candidate'] == 'https://vk.com/video_ext.php?oid=-1&id=10&autoplay=0'
    assert video['embed_verified'] is False
    assert 'embed_url' not in video


def test_photo_authorization_failure_is_not_treated_as_missing(monkeypatch):
    from unittest.mock import Mock
    from urllib.error import HTTPError
    from volrota_sync.adapters import vk
    from volrota_sync.media import PhotoAccessError
    import pytest
    page = Mock()
    page.context.cookies.return_value = []
    opener = Mock()
    opener.open.side_effect = HTTPError('https://sun.userapi.com/photo', 401, '', {}, None)
    monkeypatch.setattr(vk, 'build_opener', lambda *args: opener)
    adapter = VKAdapter(page=page)
    adapter.photo_urls[('vk:-1_5', -1, 2)] = ['https://sun.userapi.com/photo']
    with pytest.raises(PhotoAccessError) as error:
        adapter.photo('vk:-1_5', -1, 2)
    assert error.value.status == 'auth_required'


def test_photo_download_accepts_vkuserphoto_cdn(monkeypatch):
    from unittest.mock import MagicMock, Mock
    from volrota_sync.adapters import vk
    from tests.test_service_media import png_bytes
    body = png_bytes()
    page = Mock()
    response = MagicMock(status=200, headers={'content-type': 'image/png', 'content-length': str(len(body))})
    response.read.return_value = body
    response.__enter__.return_value = response
    opener = Mock()
    opener.open.return_value = response
    monkeypatch.setattr(vk, 'build_opener', lambda *args: opener)
    page.context.cookies.return_value = []
    adapter = VKAdapter(page=page)
    adapter.photo_urls[('vk:-1_5', -1, 2)] = ['https://sun9-16.vkuserphoto.ru/image?access=private']
    actual, details = adapter.photo('vk:-1_5', -1, 2)
    assert actual == body
    assert details.size == len(body)


def test_photo_stream_stops_at_maximum_even_if_length_lies(monkeypatch):
    from io import BytesIO
    from unittest.mock import Mock
    from volrota_sync.adapters import vk
    from volrota_sync.media import MediaError

    monkeypatch.setattr('volrota_sync.media.MAX_IMAGE_BYTES', 8)
    class Response(BytesIO):
        def close(self):
            self.consumed = self.tell()
            super().close()
    response = Response(b'0123456789abcdef')
    response.status = 200
    response.headers = {'content-type': 'image/png', 'content-length': '8'}
    opener = Mock()
    opener.open.return_value = response
    monkeypatch.setattr(vk, 'build_opener', lambda *args: opener)
    page = Mock()
    page.context.cookies.return_value = []
    adapter = VKAdapter(page=page)
    adapter.photo_urls[('vk:-1_5', -1, 2)] = ['https://sun.userapi.com/photo']
    with pytest.raises(MediaError):
        adapter.photo('vk:-1_5', -1, 2)
    assert response.consumed == 9


def test_photo_stream_uses_only_url_scoped_cookies_and_blocks_redirects(monkeypatch):
    from io import BytesIO
    from unittest.mock import Mock
    from volrota_sync.adapters import vk
    from tests.test_service_media import png_bytes

    body = png_bytes()
    response = BytesIO(body)
    response.status = 200
    response.headers = {'content-type': 'image/png', 'content-length': str(len(body))}
    opener = Mock()
    opener.open.return_value = response
    redirect_handlers = []
    def build(handler):
        redirect_handlers.append(handler)
        return opener
    monkeypatch.setattr(vk, 'build_opener', build)
    page = Mock()
    page.context.cookies.return_value = [{'name': 'session', 'value': 'private'}]
    adapter = VKAdapter(page=page)
    url = 'https://sun.userapi.com/photo'
    adapter.photo_urls[('vk:-1_5', -1, 2)] = [url]
    assert adapter.photo('vk:-1_5', -1, 2)[0] == body
    page.context.cookies.assert_called_once_with([url])
    request = opener.open.call_args.args[0]
    assert request.get_header('Cookie') == 'session=private'
    assert redirect_handlers[0].redirect_request(request, None, 302, '', {}, 'https://evil.example') is None
