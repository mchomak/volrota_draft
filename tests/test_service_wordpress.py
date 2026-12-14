from copy import deepcopy
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from volrota_sync.adapters.wordpress import WordPressAdapter, WritesDisabled


SITE = 'https://wp.example'
KEY = 'vk:-158520732_7'
MARKER = '<!-- volrota-vk-source:-158520732_7 -->'


class FixtureWP:
    """WordPress HTTP boundary. Records every collection mutation."""

    def __init__(self):
        self.page = SimpleNamespace(context=SimpleNamespace(request=self))
        self.rows = []
        self.calls = []
        self.caps = dict.fromkeys(('edit_posts', 'edit_others_posts', 'read_private_posts',
                                   'edit_published_posts'), True)
        self.denied = None
        self.terms = {'tags': [(2, '#ВолонтерскаяРота')], 'categories': [(3, 'News')]}
        self.lost_reply = False

    def fetch(self, url, *, method, **kwargs):
        path = urlsplit(url).path
        query = parse_qs(urlsplit(url).query)
        assert kwargs['max_redirects'] == 0
        self.calls.append((method, path, query, kwargs.get('data')))
        status, headers = 200, {}
        if path == self.denied:
            status, data = 403, {}
        elif path == '/wp-admin/admin-ajax.php':
            assert query == {'action': ['rest-nonce']}
            data = '012345abcd'
        elif path.endswith('/users/me'):
            data = {'id': 5, 'capabilities': self.caps}
        elif path.endswith('/posts') and method == 'GET':
            data = [r for r in self.rows if r['status'] == query['status'][0]]
            headers = {'x-wp-totalpages': str(bool(data) * 1), 'x-wp-total': str(len(data))}
        elif path.split('/')[-1] in self.terms:
            data = [dict(id=i, name=n) for i, n in self.terms[path.split('/')[-1]]
                    if n == query['search'][0]]
            headers = {'x-wp-totalpages': str(int(bool(data))), 'x-wp-total': str(len(data))}
        elif path.endswith('/media/89'):
            data = {'id': 89, 'media_type': 'image'}
        elif path.endswith('/posts') and method == 'POST':
            sent = kwargs['data']
            result = row(81, sent['status'], sent['title'], sent['content'])
            for name in ('date_gmt', 'tags', 'categories', 'featured_media'):
                result[name] = deepcopy(sent[name])
            self.rows.append(result)
            if self.lost_reply:
                raise TimeoutError('connection closed')
            status, data = 201, {'id': 81, 'status': 'draft'}
        elif path.endswith('/posts/81'):
            data = self.rows[-1]
        else:
            raise AssertionError((method, path, query))
        return SimpleNamespace(status=status, headers=headers, text=lambda: data,
                               json=lambda: deepcopy(data), url=url, dispose=lambda: None)

    def adapter(self, enabled=False):
        return WordPressAdapter(page=self.page, site=SITE, writes_enabled=enabled)


def row(wp_id, status, title, content):
    return {'id': wp_id, 'status': status, 'title': {'raw': title}, 'content': {'raw': content}}


def test_draft_marker_is_an_exact_match_even_with_different_title():
    site = FixtureWP()
    site.rows = [row(3, 'draft', 'Edited', 'Body\n' + MARKER),
                 row(4, 'publish', 'News', 'Other content')]
    result = site.adapter().find(KEY, 'News', 'Body')
    assert (result.status, result.wp_id) == ('match', 3)
    assert all(method == 'GET' for method, *_ in site.calls)


def test_title_only_and_unmarked_body_matches_require_review():
    site = FixtureWP()
    site.rows = [row(6, 'trash', 'News', '<p>Other text</p>')]
    assert site.adapter().find(KEY, 'News', 'Body').status == 'uncertain'
    site.rows = [row(7, 'private', 'Other title', '<p>Body</p>')]
    assert site.adapter().find(KEY, 'News', 'Body').status == 'uncertain'


def test_detects_ambiguous_marker_and_incomplete_visibility():
    site = FixtureWP()
    site.rows = [row(i, 'draft', 'old', MARKER) for i in (4, 5)]
    assert site.adapter().find(KEY, 'News').status == 'uncertain'
    del site.caps['read_private_posts']
    assert site.adapter().find(KEY, 'News').status == 'uncertain'
    site.denied = '/wp-admin/admin-ajax.php'
    assert site.adapter().find(KEY, 'News').status == 'auth_required'


def payload():
    from volrota_sync.runtime import content_hashes
    data = {'source_key': KEY, 'title': 'News today', 'text': 'A & B',
            'hashtags': ['#ВолонтерскаяРота'], 'category': 'News',
            'published_at': '2025-01-03T11:48:33+03:00',
            'videos': [{'type': 'video', 'owner_id': -2, 'media_id': 9}],
            'photos': []}
    data['content_hash'] = content_hashes(data)[0]
    return data


def test_creation_is_blocked_even_when_explicitly_enabled():
    site = FixtureWP()
    with pytest.raises(WritesDisabled, match='atomic duplicate protection'):
        site.adapter(True).create_draft(payload(), lambda _: pytest.fail('callback called'), intent_id=uuid4())
    assert site.calls == []
    assert site.adapter().find(KEY, 'News today').status == 'uncertain'


def test_no_mutations_without_intent_callback_terms_or_photo_mapping():
    site = FixtureWP()
    data = payload()
    with pytest.raises(WritesDisabled):
        site.adapter().create_draft(data, lambda i: None, intent_id=uuid4())
    with pytest.raises(WritesDisabled):
        site.adapter(True).create_draft(data, lambda i: None)
    with pytest.raises(WritesDisabled):
        site.adapter(True).create_draft(data, intent_id=uuid4())
    data['photos'] = [{'type': 'photo', 'owner_id': -2, 'media_id': 3}]
    with pytest.raises((ValueError, RuntimeError)):
        site.adapter(True).create_draft(data, lambda i: None, intent_id=uuid4())
    site.terms['tags'] = []
    with pytest.raises((ValueError, RuntimeError)):
        site.adapter(True).create_draft(payload(), lambda i: None, intent_id=uuid4())
    assert all(c[0] == 'GET' for c in site.calls)


def test_unproven_existing_image_mapping_cannot_create_draft():
    site = FixtureWP()
    data = payload()
    data['photos'] = [{'type': 'photo', 'owner_id': -2, 'media_id': 3, 'wp_attachment_id': 89}]
    from volrota_sync.runtime import content_hashes
    data['content_hash'] = content_hashes(data)[0]
    with pytest.raises(WritesDisabled, match='image mapping protocol'):
        site.adapter(True).verify(81, data)
    assert all(call[0] == 'GET' for call in site.calls)


def test_verification_reads_independent_expected_saved_content():
    site = FixtureWP()
    data = payload()
    data['photos'] = []
    from volrota_sync.runtime import content_hashes
    data['content_hash'] = content_hashes(data)[0]
    html = ('<iframe src="https://vk.com/video_ext.php?oid=-2&amp;id=9&amp;autoplay=0" '
            'width="853" height="480" frameborder="0" '
            'allow="encrypted-media; fullscreen; picture-in-picture" allowfullscreen></iframe>'
            '\n\n<p>A &amp; B</p>\n\n' + MARKER)
    saved = row(81, 'draft', 'News today', html)
    saved.update(date_gmt='2025-01-03T08:48:33', tags=[2], categories=[3], featured_media=0)
    site.rows = [saved]
    result = site.adapter().verify(81, data)
    assert result['verified'] is True
    for key, wrong in [('id', 82), ('status', 'publish'), ('title', {'raw': 'wrong'}),
                       ('content', {'raw': html.replace('id=9', 'id=8')}),
                       ('date_gmt', '2025-01-03T08:48:32'), ('tags', []),
                       ('categories', [4]), ('featured_media', 89)]:
        original = saved[key]
        saved[key] = wrong
        with pytest.raises(RuntimeError):
            site.adapter().verify(81, data)
        saved[key] = original
    assert all(call[0] == 'GET' for call in site.calls)


def test_verification_uses_persisted_exact_expectation_and_rejects_mismatch():
    site = FixtureWP()
    html = '<p>Original body</p>\n\n' + MARKER
    draft = {'title': 'Original title', 'content': html, 'date_gmt': '2025-01-03T08:48:33',
             'status': 'draft', 'categories': [3], 'tags': [2], 'featured_media': 0}
    expected = {'source_key': KEY, 'draft': draft,
                'fields': {'date': '2025-01-03T08:48:33+00:00', 'category': 'News',
                           'tags': ['#ВолонтерскаяРота'], 'photos': [], 'cover': 0, 'videos': []},
                'content_hash': 'a' * 64}
    saved = row(81, 'draft', draft['title'], html)
    saved.update(date_gmt=draft['date_gmt'], tags=[2], categories=[3], featured_media=0)
    site.rows = [saved]
    assert site.adapter().verify_expected(81, expected)['verified'] is True
    saved['content']['raw'] = '<p>Edited body</p>\n\n' + MARKER
    with pytest.raises(RuntimeError):
        site.adapter().verify_expected(81, expected)
    assert all(call[0] == 'GET' for call in site.calls)


def test_persisted_expectation_cannot_claim_unverified_media_or_another_identity():
    site = FixtureWP()
    draft = {'title': 'Title', 'content': MARKER, 'date_gmt': '2025-01-03T08:48:33',
             'status': 'draft', 'categories': [3], 'tags': [2], 'featured_media': 0}
    expected = {'source_key': KEY, 'draft': draft,
                'fields': {'date': '2025-01-03T08:48:33+00:00', 'category': 'News',
                           'tags': ['#ВолонтерскаяРота'], 'photos': [], 'cover': 0, 'videos': []},
                'content_hash': 'a' * 64}
    saved = row(81, 'draft', 'Title', MARKER)
    saved.update(date_gmt=draft['date_gmt'], tags=[2], categories=[3], featured_media=0)
    site.rows = [saved]
    for field, value in [('source_key', 'vk:-158520732_8'), ('videos', ['-2_9']),
                         ('photos', [89])]:
        altered = deepcopy(expected)
        (altered if field == 'source_key' else altered['fields'])[field] = value
        with pytest.raises(RuntimeError):
            site.adapter().verify_expected(81, altered)


@pytest.mark.parametrize('content', ['<img src="https://example.test/a.jpg">', '[gallery ids="89"]'])
def test_persisted_expectation_rejects_unclaimed_photo_content(content):
    site = FixtureWP()
    html = content + '\n\n' + MARKER
    expected = {'source_key': KEY,
                'draft': {'title': 'Title', 'content': html, 'date_gmt': '2025-01-03T08:48:33',
                          'status': 'draft', 'categories': [3], 'tags': [2], 'featured_media': 0},
                'fields': {'date': '2025-01-03T08:48:33+00:00', 'category': 'News',
                           'tags': ['#ВолонтерскаяРота'], 'photos': [], 'cover': 0, 'videos': []},
                'content_hash': 'a' * 64}
    saved = row(81, 'draft', 'Title', html)
    saved.update(date_gmt='2025-01-03T08:48:33', tags=[2], categories=[3], featured_media=0)
    site.rows = [saved]
    with pytest.raises(RuntimeError):
        site.adapter().verify_expected(81, expected)


def test_inventory_with_inconsistent_total_is_uncertain():
    site = FixtureWP()
    site.rows = [row(3, 'draft', 'Other', 'Unrelated')]
    fetch = site.fetch
    def incomplete(url, **kwargs):
        response = fetch(url, **kwargs)
        if urlsplit(url).path.endswith('/posts') and kwargs['method'] == 'GET':
            response.headers['x-wp-total'] = '2'
        return response
    site.page.context.request.fetch = incomplete
    assert site.adapter().find(KEY, 'News').status == 'uncertain'
    assert all(call[0] == 'GET' for call in site.calls)


def test_status_transition_during_inventory_never_establishes_absence_or_writes():
    site = FixtureWP()
    existing = row(12, 'publish', 'Edited title', MARKER)
    site.rows = [existing]
    fetch = site.fetch
    def move_after_draft_read(url, **kwargs):
        response = fetch(url, **kwargs)
        query = parse_qs(urlsplit(url).query)
        if urlsplit(url).path.endswith('/posts') and query.get('status') == ['draft']:
            existing['status'] = 'draft'
        return response
    site.page.context.request.fetch = move_after_draft_read
    assert site.adapter().find(KEY, 'News today').status == 'uncertain'
    existing['status'] = 'publish'
    with pytest.raises(WritesDisabled):
        site.adapter(True).create_draft(payload(), lambda _: None, intent_id=uuid4())
    assert all(call[0] == 'GET' for call in site.calls)


def test_verify_accepts_title_only_post_with_empty_body():
    site = FixtureWP()
    data = payload()
    data['text'] = ''
    data['videos'] = []
    from volrota_sync.runtime import content_hashes
    data['content_hash'] = content_hashes(data)[0]
    saved = row(81, 'draft', 'News today', MARKER)
    saved.update(date_gmt='2025-01-03T08:48:33', tags=[2], categories=[3], featured_media=0)
    site.rows = [saved]
    assert site.adapter().verify(81, data)['verified'] is True
    assert all(call[0] == 'GET' for call in site.calls)

def test_exact_match_is_rechecked_by_id_before_recording_metadata(monkeypatch):
    site = FixtureWP()
    adapter = site.adapter()
    monkeypatch.setattr(adapter, 'find', lambda *args: __import__('volrota_sync.adapters.wordpress', fromlist=['DuplicateResult']).DuplicateResult('match', 81))
    monkeypatch.setattr(adapter, '_session', lambda: 'nonce')
    data = {'id': 81, 'status': 'publish', 'content': {'raw': MARKER}, 'link': 'https://wp.example/notice/', 'date_gmt': '2026-11-28T15:00:00'}
    monkeypatch.setattr(adapter, '_get', lambda *args, **kwargs: (data, {}))
    result = adapter.find_exact(KEY)
    assert (result.status, result.wp_id, result.wp_status, result.wp_url) == ('match', 81, 'publish', 'https://wp.example/notice/')
    assert result.published_at.isoformat() == '2026-11-28T15:00:00+00:00'
    data['content']['raw'] = 'edited'
    assert adapter.find_exact(KEY).status == 'uncertain'

def test_incidental_vk_link_is_not_source_evidence_even_when_label_says_source(monkeypatch):
    site = FixtureWP()
    site.rows = [row(3, 'draft', 'Edited', '<a href="https://vk.ru/wall-158520732_7">Source</a>')]
    adapter = site.adapter()
    assert adapter.find(KEY, 'News').status == 'uncertain'
    monkeypatch.setattr(adapter, '_session', lambda: 'nonce')
    data = {'id': 3, 'status': 'draft', 'content': {'raw': site.rows[0]['content']['raw']}, 'link': 'https://wp.example/news/'}
    monkeypatch.setattr(adapter, '_get', lambda *args, **kwargs: (data, {}))
    monkeypatch.setattr(adapter, 'find', lambda *args: __import__('volrota_sync.adapters.wordpress', fromlist=['DuplicateResult']).DuplicateResult('match', 3))
    assert adapter.find_exact(KEY).status == 'uncertain'


def test_proven_marker_remains_valid_with_incidental_other_vk_link():
    site = FixtureWP()
    site.rows = [row(3, 'draft', 'Edited', MARKER + '<a href="https://vk.ru/wall-158520732_8">related post</a>')]
    assert site.adapter().find(KEY, 'News').status == 'match'


def test_source_links_require_trusted_unambiguous_identity():
    site = FixtureWP()
    for content in ('<a href="https://vk.ru.evil.example/wall-158520732_7">x</a>',
                    '<a href="https://vk.ru/wall-158520732_7?other=1">x</a>',
                    '<a href="https://vk.ru/wall-158520732_7">x</a><a href="https://vk.ru/wall-158520732_8">y</a>'):
        site.rows = [row(3, 'draft', 'Edited', content)]
        assert site.adapter().find(KEY, 'News').status != 'match'


def test_similarity_thresholds_and_service_markup():
    from volrota_sync.adapters.wordpress import compare_fields
    title = 'a' * 100
    body = 'b' * 100
    at = compare_fields(title, body, title[:80] + 'c' * 20, '<iframe>ignore</iframe><p>' + body[:80] + 'd' * 20 + '</p>[gallery ids="1"]')
    below = compare_fields(title, body, title[:79] + 'c' * 21, body)
    assert at.status == 'candidate'
    assert (at.title_score, at.body_score) == (0.8, 0.8)
    assert below.status == 'weak_candidate'
    assert below.title_score == 0.79


def test_short_or_conflicting_text_cannot_establish_a_duplicate():
    from volrota_sync.adapters.wordpress import compare_fields
    assert compare_fields('News 2025', 'Short', 'News 2025', '<p>Short</p>').status == 'uncertain'
    result = compare_fields('Annual report 2025', 'a' * 100, 'Annual report 2026', 'b' * 100)
    assert result.status == 'uncertain'
    assert result.body_score == 0.0


def test_result_reports_status_scores_and_contradictory_marker():
    site = FixtureWP()
    body = 'Detailed account of the event. ' * 4
    site.rows = [row(3, 'private', 'News', '<p>' + body + '</p>')]
    result = site.adapter().find(KEY, 'News', body)
    assert (result.status, result.wp_id, result.wp_status, result.title_score, result.body_score) == ('candidate', 3, 'private', 1.0, 1.0)
    site.rows[0]['content']['raw'] += '<!-- volrota-vk-source:-158520732_8 -->'
    assert site.adapter().find(KEY, 'News', body).status == 'uncertain'


def test_changed_page_during_pagination_is_uncertain():
    site = FixtureWP()
    fetch = site.fetch
    def inconsistent(url, **kwargs):
        response = fetch(url, **kwargs)
        query = parse_qs(urlsplit(url).query)
        if urlsplit(url).path.endswith('/posts') and query.get('status') == ['draft']:
            page = int(query['page'][0])
            data = [row(i, 'draft', 'irrelevant', MARKER if i == 1 else 'irrelevant') for i in range(1, 101)] if page == 1 else [row(100, 'draft', 'duplicate', 'irrelevant')]
            response.headers.update({'x-wp-total': '101', 'x-wp-totalpages': '2'})
            response.json = lambda: data
        return response
    site.page.context.request.fetch = inconsistent
    assert site.adapter().find(KEY, 'News', 'body').status == 'uncertain'


def test_editor_insertion_between_checks_cannot_allow_creation():
    site = FixtureWP()
    adapter = site.adapter(True)
    assert adapter.find(KEY, 'News', 'body').status == 'uncertain'
    site.rows.append(row(42, 'publish', 'News', MARKER))
    assert adapter.find(KEY, 'News', 'body').wp_id == 42
    with pytest.raises(WritesDisabled):
        adapter.create_draft(payload(), lambda _: pytest.fail('must not save'), intent_id=uuid4())
    assert all(call[0] == 'GET' for call in site.calls)


def test_conflicting_year_in_similar_body_is_uncertain():
    from volrota_sync.adapters.wordpress import compare_fields
    body = 'Detailed annual report for the community and its volunteers. ' * 2
    result = compare_fields('Annual report', body + '2025', 'Annual report', body + '2026')
    assert result.body_score >= 0.8
    assert result.status == 'uncertain'


def test_unrelated_short_post_does_not_hide_candidate_evidence():
    site = FixtureWP()
    body = 'Detailed account of the community and volunteers. ' * 3
    site.rows = [row(3, 'draft', 'Unrelated', 'short'), row(4, 'publish', 'News', body)]
    result = site.adapter().find(KEY, 'News', body)
    assert result.status == 'uncertain'
    assert (result.wp_id, result.wp_status, result.title_score, result.body_score) == (4, 'publish', 1.0, 1.0)
    assert 'ambiguous' in result.reason


def test_expensive_comparison_is_bounded_and_uncertain():
    from volrota_sync.adapters.wordpress import compare_fields
    result = compare_fields('News', 'a' * 4000, 'News', 'b' * 4000)
    assert result.status == 'uncertain'
    assert 'budget' in result.reason


def test_multiple_candidates_keep_each_identity_and_scores():
    site = FixtureWP()
    body = 'Detailed account of the community and volunteers. ' * 3
    site.rows = [row(3, 'draft', 'News', body), row(4, 'publish', 'News', body)]
    result = site.adapter().find(KEY, 'News', body)
    assert result.status == 'uncertain'
    assert [(item['wp_id'], item['wp_status'], item['title_score'], item['body_score']) for item in result.candidates] == [(3, 'draft', 1.0, 1.0), (4, 'publish', 1.0, 1.0)]

@pytest.mark.parametrize('bad_marker', [
    '<!-- volrota-vk-source:-158520732_0 -->',
    '<!-- volrota-vk-source:-158520732_8',
    '<!-- volrota-vk-source : -158520732_8 -->',
])
def test_malformed_additional_source_marker_requires_review(bad_marker):
    site = FixtureWP()
    site.rows = [row(3, 'draft', 'Edited', MARKER + bad_marker)]
    assert site.adapter().find(KEY, 'News').status == 'uncertain'
