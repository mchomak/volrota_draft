"""Read-only VK discovery and extraction. A scroll limit never proves coverage."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from urllib.parse import parse_qs, urlsplit

from ..browser import trusted_vk_url, vk_access

_ID = re.compile(r'wall(-?\d+)_(\d+)/?\Z')


def normalize_post_url(url: str, owner: int) -> str:
    parsed = urlsplit(url)
    if not trusted_vk_url(url):
        raise ValueError('Untrusted VK URL')
    values = parse_qs(parsed.query).get('w', [])
    if len(values) > 1:
        raise ValueError('Ambiguous VK URL')
    path_match = _ID.fullmatch(parsed.path.lstrip('/'))
    query_match = _ID.fullmatch(values[0]) if values else None
    if path_match and query_match and path_match.groups() != query_match.groups():
        raise ValueError('Ambiguous VK URL')
    match = query_match or path_match
    if not match or int(match.group(1)) != owner or int(match.group(2)) <= 0:
        raise ValueError('Invalid VK post or owner')
    return f'vk:{owner}_{int(match.group(2))}'


@dataclass(frozen=True)
class ScanResult:
    posts: tuple[str, ...]
    complete: bool
    reason: str
    stop_status: str | None = None


@dataclass(frozen=True)
class ExtractResult:
    status: str
    data: dict | None
    reason: str


def _content(raw):
    from legacy.volrota_vk_to_wp_v6_4 import clean_text, extract_title, normalize_tags, remove_tag_only_lines
    from legacy.volrota_bulk_v12 import canonical_tags
    raw = clean_text(raw)
    lines = raw.splitlines()
    tags = ['#ВолонтерскаяРота']
    for line in lines:
        if line.strip() and not remove_tag_only_lines(line):
            tags.extend(normalize_tags(line))
    cleaned = remove_tag_only_lines(raw)
    return dict(title=extract_title(cleaned), text='\n'.join(cleaned.splitlines()[1:]).strip(), hashtags=canonical_tags(tags))


def _editorial(data):
    from legacy.volrota_vk_to_wp_v6_4 import GREETING_RE, should_skip_post
    reasons = should_skip_post(data)
    if not reasons and GREETING_RE.search(re.sub(r'^\W+', '', data.get('title') or '')):
        reasons.append('editorial greeting')
    return ExtractResult('skipped_editorial', data, ', '.join(reasons)) if reasons else None


def _api_extraction(item, stamp):
    from legacy.volrota_vk_to_wp_v6_4 import build_video_embed
    raw = item.get('text')
    data = dict(post_id=f"{item['owner_id']}_{item['id']}", published_at=stamp.isoformat(),
                date_source='vk_wall_timestamp', timezone='UTC', photos=[], videos=[],
                is_repost=bool(item.get('copy_history')))
    data.update(_content(raw if isinstance(raw, str) else ''))
    attachments = item.get('attachments', [])
    ambiguous = (not data['title'] or item.get('post_type') != 'post' or item.get('is_deleted')
                 or item.get('copyright') or item.get('signer_id') or item.get('donut', {}).get('is_donut')
                 or item.get('geo') or item.get('text_more') or not isinstance(attachments, list))
    for value in attachments if isinstance(attachments, list) else ():
        kind = value.get('type') if isinstance(value, dict) else None
        medium = value.get(kind) if kind in ('video', 'photo') else None
        if not isinstance(medium, dict) or type(medium.get('id')) is not int or type(medium.get('owner_id')) is not int:
            ambiguous = True
            continue
        if (medium['id'] <= 0 or not medium['owner_id'] or medium.get('access_key') or medium.get('is_private')
                or medium.get('content_restricted') or medium.get('type') == 'short_video'):
            ambiguous = True
        dest = data[kind + 's']
        result = dict(type=kind, owner_id=medium['owner_id'], media_id=medium['id'], order=len(dest)+1)
        if kind == 'video':
            result['embed_url_candidate'] = build_video_embed(result)['embed_url_candidate']
        dest.append(result)
    if ambiguous:
        return ExtractResult('review', data, 'ambiguous content or unsupported attachment')
    return _editorial(data) or ExtractResult('ready', data, '')


class _WallInventory:
    """Observe only wall.get calls already made by VK's main page, without replaying requests."""
    def __init__(self, owner, start, end, frame):
        self.owner, self.start, self.end, self.frame = owner, start, end, frame
        self.positions = {}
        self.dates = {}
        self.posts = {}
        self.total = None
        self.inconsistent = False
        self.stop = None

    def observe(self, response):
        try:
            self._read(response)
        except (ValueError, KeyError, TypeError, OSError, OverflowError, AttributeError):
            self.inconsistent = True
        except Exception:
            # Browser navigation can destroy a response body mid-read.
            self.inconsistent = True

    def _read(self, response):
        u = urlsplit(response.url)
        if (u.scheme != 'https' or u.netloc not in ('api.vk.com', 'api.vk.ru') or u.path != '/method/wall.get'
                or response.request.frame != self.frame):
            return
        params = parse_qs(u.query)
        if response.request.method == 'POST':
            for key, values in parse_qs(response.request.post_data or '').items():
                params.setdefault(key, []).extend(values)
        elif response.request.method != 'GET':
            return
        allowed = {'owner_id', 'count', 'offset', 'filter', 'extended', 'v', 'access_token', 'lang', 'fields', 'client_id'}
        if (set(params) - allowed or params.get('owner_id') != [str(self.owner)]
                or params.get('filter', ['all']) != ['all'] or any(len(v) != 1 for v in params.values())):
            return
        if response.status >= 400:
            self.stop = 'access_restricted' if response.status in (401, 403, 429) else 'error'
            return
        payload = response.json()
        if 'error' in payload:
            code = payload['error'].get('error_code')
            self.stop = 'auth_required' if code in (5, 14, 17) else 'access_restricted'
            return
        wall = payload['response']
        total = wall['count']
        offset = int(params.get('offset', ['0'])[0])
        items = wall['items']
        if type(total) is not int or total < 0 or offset < 0 or not isinstance(items, list) or offset + len(items) > total:
            self.inconsistent = True
            return
        if self.total is not None and self.total != total:
            self.inconsistent = True
        self.total = total
        for position, item in enumerate(items, offset):
            if (item['owner_id'] != self.owner or type(item['id']) is not int or item['id'] <= 0
                    or type(item['date']) is not int or item['date'] <= 0):
                self.inconsistent = True
                continue
            key = f"vk:{self.owner}_{item['id']}"
            stamp = datetime.fromtimestamp(item['date'], timezone.utc)
            if self.positions.get(position, key) != key or self.dates.get(key, stamp) != stamp:
                self.inconsistent = True
            self.positions[position] = key
            self.dates[key] = stamp
            if self.start <= stamp < self.end:
                self.posts[key] = _api_extraction(item, stamp)

    def complete(self, visible):
        return (not self.inconsistent and self.total is not None and self.total == len(self.positions)
                and self.total == len(self.dates) and visible.issubset(self.dates))


class VKAdapter:
    def __init__(self, page=None, community_url='https://vk.ru/volrota', owner=-158520732, max_steps=40):
        parsed = urlsplit(community_url)
        if not trusted_vk_url(community_url) or parsed.query or parsed.fragment:
            raise ValueError('Untrusted community URL')
        if max_steps < 1:
            raise ValueError('max_steps must be positive')
        self.page, self.community_url, self.owner, self.max_steps = page, community_url, owner, max_steps
        self.cache = {}

    def scan(self, start: datetime, end: datetime) -> ScanResult:
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError('Scan interval must contain ordered aware datetimes')
        self.cache = {}
        if self.page is None:
            return ScanResult((), False, 'VK browser backend unavailable')
        from legacy.volrota_bulk_v12 import SCAN_JS
        inventory = _WallInventory(self.owner, start, end, self.page.main_frame)
        visible = set()
        def found():
            return tuple(sorted(set(inventory.posts) | (visible - inventory.dates.keys())))
        self.page.on('response', inventory.observe)
        try:
            response = self.page.goto(self.community_url, wait_until='domcontentloaded')
            if response is not None and isinstance(response.status, int) and response.status >= 400:
                stop = 'access_restricted' if response.status in (401, 403, 429) else 'error'
                return ScanResult((), False, 'VK access denied or unavailable', stop)
            idle = 0
            for step in range(self.max_steps):
                if vk_access(self.page) != 'ok':
                    return ScanResult(found(), False, 'VK authorization or challenge requires operator', 'auth_required')
                if urlsplit(self.page.url).path.rstrip('/') != urlsplit(self.community_url).path.rstrip('/'):
                    return ScanResult(found(), False, 'unexpected community redirect', 'access_restricted')
                if inventory.stop:
                    return ScanResult(found(), False, 'VK wall request restricted', inventory.stop)
                rows = self.page.evaluate(SCAN_JS, str(self.owner))
                previous = len(visible)
                if not isinstance(rows, list):
                    raise ValueError('unexpected VK response')
                for row in rows:
                    visible.add(normalize_post_url('https://vk.ru/wall' + row['id'], self.owner))
                if inventory.complete(visible):
                    return ScanResult(found(), False, 'VK wall inventory completeness is not verified')
                idle = idle + 1 if previous == len(visible) else 0
                if idle >= 4 or step + 1 == self.max_steps:
                    break
                self.page.mouse.wheel(0, 820)
                self.page.wait_for_timeout(1400)
        except Exception:
            return ScanResult(found(), False, 'VK scan failed or access restricted')
        finally:
            self.page.remove_listener('response', inventory.observe)
            self.cache = inventory.posts
        return ScanResult(found(), False, 'VK feed completeness cannot be proven')

    def extract(self, post: str) -> ExtractResult:
        if self.page is None or not isinstance(post, str) or not re.fullmatch(r'vk:-?\d+_\d+', post):
            return ExtractResult('review', None, 'VK page or source identity unavailable')
        if post in self.cache:
            return self.cache[post]
        post_id = post[3:]
        target = 'https://vk.ru/wall' + post_id
        try:
            if normalize_post_url(target, self.owner) != post:
                raise ValueError('Noncanonical VK ID')
            response = self.page.goto(target, wait_until='domcontentloaded')
            if response is not None and isinstance(response.status, int) and response.status >= 400:
                status = 'access_restricted' if response.status in (401, 403, 429) else 'retryable_error'
                return ExtractResult(status, None, 'VK post access unavailable')
            if vk_access(self.page) != 'ok':
                return ExtractResult('auth_required', None, 'VK authorization or challenge requires operator')
            if normalize_post_url(self.page.url, self.owner) != post:
                return ExtractResult('review', None, 'VK post redirect')
            from legacy.volrota_vk_to_wp_v6_4 import snapshot_post, build_video_embed
            data = snapshot_post(self.page, target, post_id)
            if data.get('post_id') != post_id:
                raise RuntimeError('VK identity mismatch')
            safe = {k: data[k] for k in ('post_id', 'title', 'text', 'date_source', 'hashtags', 'is_repost') if k in data}
            # A local timestamp with an inferred year or zone cannot establish an instant.
            safe['date_raw'] = data.get('published_at') if data.get('date_source') == 'vk_tooltip' else None
            for name in ('photos', 'videos'):
                safe[name] = [{k: item[k] for k in ('type', 'owner_id', 'media_id', 'order')} for item in data.get(name, [])]
            for video in safe['videos']:
                video['embed_url_candidate'] = build_video_embed(video)['embed_url_candidate']
            return ExtractResult('review', safe, 'VK date and attachment completeness require verification')
        except Exception:
            return ExtractResult('retryable_error', None, 'VK extraction failed or access restricted')
