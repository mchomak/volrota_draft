"""WordPress safety boundary; writing is unavailable until verified end to end."""
from dataclasses import dataclass
from datetime import datetime, timezone
from html import unescape
import re
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit


_STATUSES = ('draft', 'publish', 'pending', 'future', 'private', 'trash')
_CAPS = ('edit_posts', 'edit_others_posts', 'read_private_posts', 'edit_published_posts')
_MARKER = re.compile(r'<!--\s*volrota-vk-source:(-[1-9][0-9]*_[1-9][0-9]*)\s*-->')
_MARKER_START = re.compile(r'<!--\s*volrota-vk-source\s*:', re.IGNORECASE)


class WordPressUnavailable(RuntimeError):
    pass


class AuthorizationRequired(WordPressUnavailable):
    pass


class WritesDisabled(RuntimeError):
    pass


@dataclass(frozen=True)
class DuplicateResult:
    status: str
    wp_id: int | None = None
    reason: str = ''
    wp_status: str | None = None
    title_score: float | None = None
    body_score: float | None = None
    candidates: tuple[dict, ...] = ()


@dataclass(frozen=True)
class ExactResult:
    status: str
    wp_id: int | None = None
    wp_status: str | None = None
    wp_url: str | None = None
    published_at: datetime | None = None
    reason: str = ''
    source_key: str | None = None
    identity_method: str = 'source_marker'


def _source_identity(content):
    # Only the established explicit marker proves that a VK link is the
    # source. A normal hyperlink, even if labelled "source", may be quoted.
    markers = _MARKER.findall(content)
    if len(markers) > 1 or len(_MARKER_START.findall(content)) != len(markers):
        raise ValueError('multiple or malformed source markers')
    return (markers[0], 'source_marker') if markers else (None, None)


def _post_id(source_key):
    if not isinstance(source_key, str) or not re.fullmatch(r'vk:-[1-9][0-9]*_[1-9][0-9]*', source_key):
        raise ValueError('invalid VK identity')
    return source_key[3:]


def _positive_id(value):
    return type(value) is int and value > 0


def _normalized(text):
    return ' '.join(unicodedata.normalize('NFC', unescape(text)).split()).casefold()


@dataclass(frozen=True)
class FieldComparison:
    status: str
    title_score: float
    body_score: float
    reason: str


def _comparison_text(text):
    from legacy.volrota_bulk_v12 import normalized_body
    return _normalized(normalized_body(text))


def _similarity(left, right):
    if not left or not right:
        return 0.0
    if len(left) < len(right):
        left, right = right, left
    previous = list(range(len(right) + 1))
    for i, char in enumerate(left, 1):
        current = [i]
        for j, other in enumerate(right, 1):
            current.append(min(current[-1] + 1, previous[j] + 1, previous[j - 1] + (char != other)))
        previous = current
    return 1 - previous[-1] / len(left)


def compare_fields(title, body, remote_title, remote_body):
    """Compare separately; 80 non-whitespace body characters is provisional evidence.

    This conservative minimum is uncalibrated against editorial samples; it
    never proves identity and must be validated before enabling writes.
    """
    title, body, remote_title, remote_body = map(_comparison_text, (title, body, remote_title, remote_body))
    if max(map(len, (title, body, remote_title, remote_body))) > 4000:
        return FieldComparison('uncertain', 0.0, 0.0, 'text too long for bounded comparison')
    if len(title) * len(remote_title) + len(body) * len(remote_body) > 250_000:
        return FieldComparison('uncertain', 0.0, 0.0, 'comparison budget exceeded')
    ts, bs = _similarity(title, remote_title), _similarity(body, remote_body)
    if min(len(body.replace(' ', '')), len(remote_body.replace(' ', ''))) < 80:
        return FieldComparison('uncertain', ts, bs, 'body too short to compare reliably')
    if re.findall(r'\d+', title) != re.findall(r'\d+', remote_title) and ts >= 0.8:
        return FieldComparison('uncertain', ts, bs, 'title numbers conflict')
    if bs >= 0.8 and re.findall(r'\d+', body) != re.findall(r'\d+', remote_body):
        return FieldComparison('uncertain', ts, bs, 'body numbers conflict')
    if ts >= 0.8 and bs >= 0.8:
        return FieldComparison('candidate', ts, bs, 'title and body similarity require editorial review')
    if ts >= 0.8 or bs >= 0.8:
        return FieldComparison('weak_candidate', ts, bs, 'only one field is similar')
    return FieldComparison('different', ts, bs, 'neither field is similar')


class WordPressAdapter:
    def __init__(self, page=None, writes_enabled=False, site='https://volrota.ru'):
        parts = urlsplit(site)
        if (parts.scheme != 'https' or not parts.hostname or parts.username or parts.password
                or parts.path not in ('', '/') or parts.query or parts.fragment):
            raise ValueError('WordPress site must be an HTTPS origin')
        self.page = page
        self.writes_enabled = writes_enabled
        self.site = site.rstrip('/')

    def _request(self, path, *, query=None, nonce=None, draft=None, on_id=None):
        if draft is not None:
            raise WritesDisabled('WordPress writes require atomic duplicate protection')
        if self.page is None:
            raise WordPressUnavailable('WordPress browser session unavailable')
        url = self.site + path + (('?' + urlencode(query)) if query else '')
        options = {'headers': {'X-WP-Nonce': nonce}} if nonce else {}
        try:
            response = self.page.context.request.fetch(url, method='GET', max_redirects=0,
                                                       max_retries=0, timeout=60000, **options)
            try:
                if response.status in (401, 403):
                    raise AuthorizationRequired('WordPress authorization required')
                if response.status != 200 or response.url != url:
                    raise WordPressUnavailable('unexpected WordPress response')
                return (response.json() if nonce else response.text()), response.headers
            finally:
                response.dispose()
        except WordPressUnavailable:
            raise
        except Exception:
            raise WordPressUnavailable('WordPress request or response unavailable') from None

    def _session(self):
        nonce, _ = self._request('/wp-admin/admin-ajax.php', query={'action': 'rest-nonce'})
        if not isinstance(nonce, str) or not re.fullmatch(r'[a-zA-Z0-9]{10}', nonce):
            raise AuthorizationRequired('authenticated WordPress session required')
        user, _ = self._get('users/me', nonce, context='edit')
        if not _positive_id(user.get('id')) or not all(user.get('capabilities', {}).get(c) is True for c in _CAPS):
            raise WordPressUnavailable('WordPress visibility across statuses not established')
        return nonce

    def _get(self, resource, nonce, **query):
        return self._request('/wp-json/wp/v2/' + resource, nonce=nonce, query=query)

    def _collection(self, resource, nonce, **query):
        seen = set()
        total = None
        page = 1
        while True:
            rows, headers = self._get(resource, nonce, **query, page=page, per_page=100,
                                      orderby='id', order='asc')
            count, pages = int(headers['x-wp-total']), int(headers['x-wp-totalpages'])
            if (count < 0 or pages != (count + 99) // 100 or
                    (total is not None and total != count) or not isinstance(rows, list) or
                    len(rows) != min(100, count - len(seen))):
                raise WordPressUnavailable('incomplete WordPress collection')
            total = count
            for item in rows:
                wp_id = item.get('id')
                if not _positive_id(wp_id) or wp_id in seen:
                    raise WordPressUnavailable('ambiguous WordPress identity')
                seen.add(wp_id)
                yield item
            if page >= pages:
                return
            page += 1

    def _find(self, nonce, post_id, title, body_text):
        matches, candidates, uncertain, seen = [], [], [], set()
        for status in _STATUSES:
            for row in self._collection('posts', nonce, status=status, context='edit',
                                        _fields='id,status,title.raw,content.raw'):
                wp_id = row['id']
                if wp_id in seen or row['status'] != status:
                    raise WordPressUnavailable('WordPress inventory changed')
                seen.add(wp_id)
                content, remote_title = row['content']['raw'], row['title']['raw']
                if not isinstance(content, str) or not isinstance(remote_title, str):
                    raise WordPressUnavailable('WordPress content unavailable')
                identity, _ = _source_identity(content)
                if identity == post_id:
                    matches.append(DuplicateResult('match', wp_id, 'exact source marker', status))
                    continue
                # Exact-only lookups deliberately omit comparison fields.
                if not title and not body_text:
                    continue
                comparison = compare_fields(title, body_text, remote_title, content)
                result = DuplicateResult(comparison.status, wp_id, comparison.reason, status,
                                         comparison.title_score, comparison.body_score)
                if identity is not None and comparison.status != 'different':
                    uncertain.append(DuplicateResult('uncertain', wp_id, 'conflicting source marker', status,
                                                     comparison.title_score, comparison.body_score))
                elif comparison.status == 'uncertain':
                    uncertain.append(result)
                elif comparison.status in ('candidate', 'weak_candidate'):
                    candidates.append(result)
        if len(matches) > 1:
            return DuplicateResult('uncertain', reason='source marker occurs on multiple posts')
        if matches:
            return matches[0]
        candidate_details = tuple({'wp_id': item.wp_id, 'wp_status': item.wp_status,
                                   'title_score': item.title_score, 'body_score': item.body_score,
                                   'status': item.status, 'reason': item.reason} for item in candidates)
        if uncertain:
            if len(candidates) == 1:
                candidate = candidates[0]
                return DuplicateResult('uncertain', candidate.wp_id,
                                       'candidate requires review; other posts are ambiguous: ' + candidate.reason,
                                       candidate.wp_status, candidate.title_score, candidate.body_score, candidate_details)
            if candidates:
                return DuplicateResult('uncertain', reason='multiple possible duplicates and ambiguous posts', candidates=candidate_details)
            return uncertain[0] if len(uncertain) == 1 else DuplicateResult('uncertain', reason='multiple ambiguous posts')
        if candidates:
            if len(candidates) == 1:
                return candidates[0]
            return DuplicateResult('uncertain', reason='multiple possible duplicates', candidates=candidate_details)
        # REST pages cannot be read as an atomic inventory; absence is unproven.
        return DuplicateResult('uncertain', reason='atomic WordPress inventory unavailable')

    def find(self, source_key: str, title: str, body_text: str = '') -> DuplicateResult:
        try:
            return self._find(self._session(), _post_id(source_key), title, body_text)
        except AuthorizationRequired:
            return DuplicateResult('auth_required', reason='WordPress authorization required')
        except Exception:
            return DuplicateResult('uncertain', reason='WordPress inventory is incomplete or ambiguous')

    def find_exact(self, source_key):
        """Re-read a unique marker match by ID before treating it as a link."""
        result = self.find(source_key, '', '')
        if result.status != 'match':
            return ExactResult(result.status, reason=result.reason)
        try:
            nonce = self._session()
            row, _ = self._get(f'posts/{result.wp_id}', nonce, context='edit',
                               _fields='id,status,content.raw,link,date_gmt')
            content = row['content']['raw']
            link = urlsplit(row['link'])
            site = urlsplit(self.site)
            if (row['id'] != result.wp_id or row['status'] not in _STATUSES
                    or not isinstance(content, str) or _source_identity(content)[0] != _post_id(source_key)
                    or link.scheme != site.scheme or link.netloc != site.netloc or link.fragment):
                raise ValueError('exact match changed')
            published_at = None
            if row['status'] == 'publish':
                published_at = datetime.fromisoformat(row['date_gmt'])
                if published_at.utcoffset() is None:
                    published_at = published_at.replace(tzinfo=timezone.utc)
                published_at = published_at.astimezone(timezone.utc)
            return ExactResult('match', result.wp_id, row['status'], row['link'], published_at,
                               source_key=source_key, identity_method=_source_identity(content)[1])
        except AuthorizationRequired:
            return ExactResult('auth_required', reason='WordPress authorization required')
        except Exception:
            return ExactResult('uncertain', reason='exact WordPress match could not be rechecked')

    def read(self, wp_id: int):
        if not isinstance(wp_id, int) or isinstance(wp_id, bool) or wp_id <= 0 or self.page is None:
            raise ValueError('A page and positive WordPress ID are required')
        self.page.goto(f'{self.site}/wp-admin/post.php?post={wp_id}&action=edit', wait_until='domcontentloaded', timeout=90000)
        actual = urlsplit(self.page.url)
        expected = urlsplit(self.site)
        query = parse_qs(actual.query)
        if (actual.scheme != expected.scheme or actual.netloc != expected.netloc
                or actual.path != '/wp-admin/post.php' or query.get('post') != [str(wp_id)]
                or query.get('action') != ['edit']):
            raise RuntimeError('WordPress editor redirect or identity mismatch')
        values = {}
        for key, selector in (('id', '#post_ID'), ('status', '#original_post_status'), ('title', '#title'), ('content', '#content')):
            field = self.page.locator(selector)
            if field.count() != 1:
                raise RuntimeError('WordPress editor field unavailable')
            values[key] = field.input_value()
        if values['id'] != str(wp_id):
            raise RuntimeError('WordPress editor ID mismatch')
        values['verified'] = False
        return values

    def _term(self, resource, name, nonce):
        matching = [term['id'] for term in self._collection(resource, nonce, search=name,
                                                             context='view', _fields='id,name')
                    if unescape(term['name']) == name]
        if len(matching) != 1:
            raise WritesDisabled('exact existing WordPress taxonomy term required')
        return matching[0]

    def _prepare(self, payload, nonce):
        from volrota_sync.runtime import content_hashes
        from legacy.volrota_vk_to_wp_v6_4 import build_video_embed, compose_post_html
        post_id = _post_id(payload['source_key'])
        title = payload['title']
        body = payload.get('body_text', payload.get('text'))
        tags = payload.get('tags', payload.get('hashtags'))
        category = payload['category']
        if (not all(isinstance(s, str) and s.strip() for s in (title, category))
                or not isinstance(body, str)):
            raise ValueError('complete draft text and category required')
        if re.search(r'\[/?[A-Za-z_]', body):
            raise WritesDisabled('source text contains possible WordPress shortcode')
        if (not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags)
                or len(set(tags)) != len(tags) or '#ВолонтерскаяРота' not in tags):
            raise ValueError('complete canonical hashtag list required')
        published = datetime.fromisoformat(payload['published_at'])
        if published.utcoffset() is None or published.microsecond:
            raise ValueError('exact timezone-aware source timestamp required')
        utc = published.astimezone(timezone.utc)
        photos, videos = payload['photos'], payload['videos']
        for kind, items in [('photo', photos), ('video', videos)]:
            if not isinstance(items, list):
                raise ValueError('explicit media list required')
            seen = set()
            for item in items:
                owner, media = item.get('owner_id'), item.get('media_id')
                if (item.get('type') != kind or type(owner) is not int or not owner
                        or not _positive_id(media) or (owner, media) in seen):
                    raise ValueError('invalid or ambiguous VK attachment identity')
                seen.add((owner, media))
        digest, _ = content_hashes({'title': title, 'text': body, 'hashtags': tags,
                                    'photos': photos, 'videos': videos})
        if digest != payload.get('content_hash'):
            raise ValueError('source content hash mismatch')
        # An image ID and media_type do not prove which VK photo it represents.
        # Until a durable mapping protocol is verified, neither a write nor a
        # successful verification may rely on such an assertion.
        if photos:
            raise WritesDisabled('verified VK-to-WordPress image mapping protocol required')
        photo_ids = []
        gallery = ''
        content = compose_post_html({'post_id': post_id, 'text': body,
                                     'videos': [build_video_embed(v) for v in videos]}, gallery)
        fields = {'date': utc.isoformat(), 'category': category, 'tags': sorted(tags), 'photos': photo_ids,
                  'cover': photo_ids[0] if photo_ids else 0,
                  'videos': [f"{v['owner_id']}_{v['media_id']}" for v in videos]}
        draft = {'title': title, 'content': content, 'date_gmt': utc.replace(tzinfo=None).isoformat(),
                 'status': 'draft', 'categories': [self._term('categories', category, nonce)],
                 'tags': [self._term('tags', tag, nonce) for tag in tags], 'featured_media': fields['cover']}
        return draft, fields, digest

    def create_draft(self, payload: dict, on_id=None, *, intent_id=None):
        """Writes stay blocked until WordPress provides atomic duplicate protection."""
        raise WritesDisabled('WordPress writes require atomic duplicate protection')

    def verify(self, wp_id: int, payload: dict):
        """Independently fetch raw saved fields, resolve taxonomy, and compare the entire draft."""
        if not _positive_id(wp_id):
            raise ValueError('positive WordPress ID required')
        nonce = self._session()
        draft, fields, digest = self._prepare(payload, nonce)
        return self._verify_expected(wp_id, {'source_key': payload['source_key'], 'draft': draft,
                                             'fields': fields, 'content_hash': digest}, nonce)

    def verify_expected(self, wp_id: int, expectation: dict):
        """Compare a fresh remote read with a previously persisted exact expectation.

        Photo verification remains unavailable until attachment provenance can be
        proven; a bare WordPress attachment ID is insufficient evidence.
        """
        if not _positive_id(wp_id):
            raise ValueError('positive WordPress ID required')
        return self._verify_expected(wp_id, expectation, self._session())

    def _verify_expected(self, wp_id, expectation, nonce):
        try:
            if set(expectation) != {'source_key', 'draft', 'fields', 'content_hash'}:
                raise ValueError()
            draft, fields, digest = expectation['draft'], expectation['fields'], expectation['content_hash']
            if (set(draft) != {'title', 'content', 'date_gmt', 'status', 'categories', 'tags', 'featured_media'}
                    or set(fields) != {'date', 'category', 'tags', 'photos', 'cover', 'videos'}
                    or not isinstance(draft['title'], str) or not draft['title'].strip()
                    or not isinstance(draft['content'], str)
                    or _source_identity(draft['content'])[0] != _post_id(expectation['source_key'])
                    or draft['status'] != 'draft' or not isinstance(digest, str)
                    or not re.fullmatch(r'[0-9a-f]{64}', digest)):
                raise ValueError()
            if (fields['photos'] != [] or type(fields['cover']) is not int or fields['cover'] != 0
                    or type(draft['featured_media']) is not int or draft['featured_media'] != 0):
                raise WritesDisabled('verified VK-to-WordPress image mapping protocol required')
            stamp = datetime.fromisoformat(fields['date'])
            if (stamp.utcoffset() != timezone.utc.utcoffset(None) or stamp.microsecond
                    or stamp.replace(tzinfo=None).isoformat() != draft['date_gmt']
                    or not isinstance(fields['category'], str) or not fields['category'].strip()
                    or not isinstance(fields['tags'], list) or not all(isinstance(t, str) and t.strip() for t in fields['tags'])
                    or fields['tags'] != sorted(set(fields['tags'])) or '#ВолонтерскаяРота' not in fields['tags']
                    or not isinstance(fields['videos'], list) or not all(isinstance(v, str) and re.fullmatch(r'-?[1-9][0-9]*_[1-9][0-9]*', v) for v in fields['videos'])
                    or not isinstance(draft['categories'], list) or not all(_positive_id(x) for x in draft['categories'])
                    or draft['categories'] != [self._term('categories', fields['category'], nonce)]
                    or not isinstance(draft['tags'], list) or not all(_positive_id(x) for x in draft['tags'])
                    or sorted(draft['tags']) != sorted(self._term('tags', t, nonce) for t in fields['tags'])):
                raise ValueError()
            from legacy.volrota_vk_to_wp_v6_4 import build_video_embed
            videos = [build_video_embed({'owner_id': int(v.split('_')[0]), 'media_id': int(v.split('_')[1])})['embed_html_candidate']
                      for v in fields['videos']]
            parts = draft['content'].split('\n\n')
            marker = f"<!-- volrota-vk-source:{_post_id(expectation['source_key'])} -->"
            paragraphs = parts[len(videos):-1]
            if (parts[:len(videos)] != videos or parts[-1] != marker
                    or any(not re.fullmatch(r'<p>(?:[^<]|<br />\n)*</p>', part)
                           or re.search(r'\[/?[A-Za-z_]', part) for part in paragraphs)):
                raise ValueError()
        except WritesDisabled:
            raise
        except (KeyError, TypeError, ValueError):
            raise WordPressUnavailable('invalid persisted draft expectation') from None
        saved, _ = self._get(f'posts/{wp_id}', nonce, context='edit',
                             _fields='id,status,title.raw,content.raw,date_gmt,tags,categories,featured_media')
        if (not _positive_id(saved.get('id')) or saved.get('id') != wp_id or saved.get('status') != 'draft'
                or saved.get('title', {}).get('raw') != draft['title']
                or saved.get('content', {}).get('raw') != draft['content']
                or saved.get('date_gmt') != draft['date_gmt']
                or not isinstance(saved.get('categories'), list) or not all(_positive_id(x) for x in saved['categories'])
                or saved['categories'] != draft['categories']
                or type(saved.get('featured_media')) is not int or saved['featured_media'] != draft['featured_media']
                or not isinstance(saved.get('tags'), list) or not all(_positive_id(x) for x in saved['tags'])
                or sorted(saved['tags']) != sorted(draft['tags'])):
            raise WordPressUnavailable('saved WordPress draft differs from expected fields')
        return {**fields, 'verified': True, 'wp_post_id': wp_id, 'status': saved['status'],
                'content_hash': digest, 'wp_url': f'{self.site}/wp-admin/post.php?post={wp_id}&action=edit'}
