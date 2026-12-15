import json
from datetime import datetime, timezone
from urllib.error import URLError

from volrota_sync.adapters.vk import VKAdapter


class Response:
    status = 200

    def __init__(self, value):
        self.value = value

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, _limit):
        return json.dumps(self.value).encode()


def wall(items, total=None):
    return {'response': {'count': len(items) if total is None else total, 'items': items}}


def post(post_id, day=1, text='Заголовок\nТекст'):
    return {'owner_id': -158520732, 'id': post_id, 'date': 1798761600 + day,
            'post_type': 'post', 'text': text, 'attachments': []}


def test_api_scan_reads_and_rechecks_window_and_caches_complete_posts(monkeypatch):
    item = post(8)
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append(request.full_url)
            return Response(wall([item], total=1))

    monkeypatch.setattr('volrota_sync.adapters.vk.build_opener', lambda: Opener())
    adapter = VKAdapter(service_key='test-key')
    adapter.scan_anchor = 'vk:-158520732_8'
    result = adapter.scan(datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2028, 1, 1, tzinfo=timezone.utc))
    assert result.complete
    assert result.reached_anchor == 'vk:-158520732_8'
    assert result.posts == ('vk:-158520732_8',)
    assert adapter.api_calls == 2  # initial page plus stable-window verification
    assert len(calls) == 2
    assert adapter.extract('vk:-158520732_8').status == 'ready'


def test_builtin_scan_accepts_injected_loopback_transport_and_anchor():
    calls = []
    item = post(22540)
    class Transport:
        def __call__(self, request, timeout):
            from urllib.parse import parse_qs
            fields = parse_qs(request.data.decode())
            calls.append(fields['offset'][0])
            return Response(wall([item], total=1))
    adapter = VKAdapter(service_key='proxy-placeholder', http_transport=Transport())
    adapter.scan_anchor = 'vk:-158520732_22540'
    result = adapter.scan(datetime(2026, 1, 1, tzinfo=timezone.utc),
                          datetime(2028, 1, 1, tzinfo=timezone.utc))
    assert result.complete and result.reached_anchor == 'vk:-158520732_22540'
    assert calls == ['0', '0']  # page plus stable-window recheck
    assert adapter.api_calls == 2


def test_scan_diagnostic_callback_contains_only_exception_type_and_locations():
    diagnostics = []
    class Broken:
        def __call__(self, request, timeout):
            return Response({'response': {'count': 1, 'items': [{'bad': 'shape'}]}})
    adapter = VKAdapter(service_key='placeholder', http_transport=Broken(),
                        scan_diagnostic=diagnostics.append)
    result = adapter.scan(datetime(2026, 1, 1, tzinfo=timezone.utc),
                          datetime(2028, 1, 1, tzinfo=timezone.utc))
    assert not result.complete
    assert len(diagnostics) == 1
    assert set(diagnostics[0]) == {'exception_class', 'frames'}
    assert diagnostics[0]['exception_class'] == 'ValueError'
    assert all(set(frame) == {'file', 'line'} for frame in diagnostics[0]['frames'])


def test_api_scan_rejects_window_that_changes_during_verification(monkeypatch):
    calls = 0

    class Opener:
        def open(self, request, timeout):
            nonlocal calls
            calls += 1
            item = post(8 if calls == 1 else 9)
            return Response(wall([item], total=1))

    monkeypatch.setattr('volrota_sync.adapters.vk.build_opener', lambda: Opener())
    result = VKAdapter(service_key='test-key').scan(
        datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2028, 1, 1, tzinfo=timezone.utc))
    assert not result.complete
    assert result.stop_status == 'retryable_error'


def test_api_scan_uses_one_item_page_overlap(monkeypatch):
    items = [post(number + 1, day=number) for number in range(101)]
    offsets = []

    class Opener:
        def open(self, request, timeout):
            from urllib.parse import parse_qs
            body = request.data.decode()
            values = parse_qs(body)
            offset = int(values['offset'][0])
            count = int(values['count'][0])
            offsets.append(offset)
            return Response(wall(items[offset:offset + count], total=len(items)))

    monkeypatch.setattr('volrota_sync.adapters.vk.build_opener', lambda: Opener())
    result = VKAdapter(service_key='test-key').scan(
        datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2028, 1, 1, tzinfo=timezone.utc))
    assert result.complete
    assert len(result.posts) == 101
    assert offsets == [0, 99, 0, 99]


def test_video_metadata_is_fetched_only_for_posts_selected_for_extraction(monkeypatch):
    item = post(21)
    item['attachments'] = [{'type': 'video', 'video': {'owner_id': -158520732, 'id': 42}}]
    methods = []

    class Opener:
        def open(self, request, timeout):
            from urllib.parse import parse_qs
            fields = parse_qs(request.data.decode())
            method = request.full_url.rsplit('/', 1)[-1]
            methods.append(method)
            if method == 'wall.get':
                value = wall([item], total=1)
            else:
                value = {'response': {'items': [{'owner_id': -158520732, 'id': 42,
                          'player': 'https://vk.ru/video_ext.php?oid=-158520732&id=42&autoplay=0'}]}}
            return Response(value)

    monkeypatch.setattr('volrota_sync.adapters.vk.build_opener', lambda: Opener())
    adapter = VKAdapter(service_key='test-key')
    result = adapter.scan(datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2028, 1, 1, tzinfo=timezone.utc))
    assert result.complete
    assert methods == ['wall.get', 'wall.get']
    extracted = adapter.extract('vk:-158520732_21')
    assert extracted.status == 'ready'
    assert methods.count('video.get') == 1
    adapter.extract('vk:-158520732_21')
    assert methods.count('video.get') == 1

    # A new adapter models restart: its already-verified player URL comes from
    # PostgreSQL and must survive scan initialization.
    methods.clear()
    restarted = VKAdapter(service_key='test-key')
    restarted.video_cache[(-158520732, 42)] = 'https://vk.ru/video_ext.php?oid=-158520732&id=42&autoplay=0'
    assert restarted.scan(datetime(2026, 1, 1, tzinfo=timezone.utc),
                          datetime(2028, 1, 1, tzinfo=timezone.utc)).complete
    assert restarted.extract('vk:-158520732_21').status == 'ready'
    assert methods == ['wall.get', 'wall.get']  # cold: 2 + 1, repeat: 2 + 0


def test_network_retries_are_counted_and_budget_stop_is_distinct(monkeypatch):
    monkeypatch.setattr('volrota_sync.adapters.vk.time.sleep', lambda _: None)
    attempts = []

    class Broken:
        def open(self, request, timeout):
            raise URLError('test outage')

    def reserve(method):
        attempts.append(method)

    adapter = VKAdapter(service_key='test-key', reserve_call=reserve)
    monkeypatch.setattr('volrota_sync.adapters.vk.build_opener', lambda: Broken())
    assert adapter.check_access() == 'retryable_error'
    assert adapter.api_calls == 3
    assert attempts == ['wall.get'] * 3

    adapter = VKAdapter(service_key='test-key', reserve_call=lambda _: (_ for _ in ()).throw(RuntimeError()))
    assert adapter.check_access() == 'budget_exhausted'
    assert adapter.api_calls == 0
