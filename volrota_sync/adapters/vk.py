"""Read-only VK discovery and extraction. A scroll limit never proves coverage."""
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.parse import urlencode
from urllib.error import URLError
import json
import time
import traceback
from hashlib import sha256

from ..browser import trusted_vk_url, vk_access

_ID = re.compile(r'wall(-?\d+)_(\d+)/?\Z')
_VIDEO_EMBED_HOSTS = {'vk.com', 'vk.ru', 'www.vk.com', 'www.vk.ru', 'vkvideo.ru'}


class VKApiError(RuntimeError):
    def __init__(self, status):
        self.status = status
        super().__init__('VK API request failed')


def _wall_item_fingerprint(item):
    attachments = []
    for attachment in item.get('attachments', []) if isinstance(item, dict) else []:
        if not isinstance(attachment, dict):
            attachments.append(('invalid',))
            continue
        kind = attachment.get('type')
        medium = attachment.get(kind) if isinstance(kind, str) else None
        if not isinstance(medium, dict):
            attachments.append((kind, 'invalid'))
            continue
        sizes = medium.get('sizes') or []
        size_sig = tuple((size.get('width'), size.get('height'),
                          sha256(size['url'].encode()).hexdigest() if isinstance(size.get('url'), str) else None)
                         for size in sizes if isinstance(size, dict)) if isinstance(sizes, list) else ()
        attachments.append((kind, medium.get('owner_id'), medium.get('id'), bool(medium.get('access_key')),
                            medium.get('is_private'), medium.get('type'), medium.get('player'), size_sig))
    copies = tuple((p.get('owner_id'), p.get('id'), p.get('date'), p.get('text'))
                   for p in item.get('copy_history', []) if isinstance(p, dict)) if isinstance(item, dict) else ()
    return (item.get('owner_id'), item.get('id'), item.get('date'), item.get('text'),
            item.get('post_type'), item.get('is_deleted'), item.get('signer_id'), copies, tuple(attachments))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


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
class ScanObservation:
    key: str
    url: str
    published_at: datetime


@dataclass(frozen=True)
class ScanResult:
    posts: tuple[str, ...]
    complete: bool
    reason: str
    stop_status: str | None = None
    observations: tuple[ScanObservation, ...] = ()
    reached_anchor: str | None = None


@dataclass(frozen=True)
class ExtractResult:
    status: str
    data: dict | None
    reason: str
    # Text, date and attachments are established independently of transfer readiness.
    observation_complete: bool = False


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
    return ExtractResult('skipped_editorial', data, ', '.join(reasons), observation_complete=True) if reasons else None


def _video_candidate(video):
    from legacy.volrota_vk_to_wp_v6_4 import build_video_embed

    return {
        **video,
        'embed_url_candidate': build_video_embed(video)['embed_url_candidate'],
        'embed_verified': False,
    }


def _verified_api_embed(medium):
    """Validate VK's own player URL for this attachment without opening the player."""
    player = medium.get('player')
    if (not isinstance(player, str) or medium['id'] <= 0 or not medium['owner_id']
            or medium.get('type') not in (None, 'video')
            or any(medium.get(flag) for flag in (
                'access_key', 'is_private', 'content_restricted', 'processing', 'converting', 'platform', 'live', 'upcoming'
            ))):
        return None
    try:
        parsed = urlsplit(player)
        params = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    if (parsed.scheme != 'https' or parsed.netloc not in _VIDEO_EMBED_HOSTS or parsed.path != '/video_ext.php'
            or parsed.fragment or set(params) - {'oid', 'id', 'autoplay'}
            or params.get('oid') != [str(medium['owner_id'])] or params.get('id') != [str(medium['id'])]
            or params.get('autoplay', ['0']) not in (['0'], ['1'])):
        return None
    return f"https://{parsed.netloc}/video_ext.php?oid={medium['owner_id']}&id={medium['id']}&autoplay=0"


def _api_extraction(item, stamp):
    raw = item.get('text')
    data = dict(post_id=f"{item['owner_id']}_{item['id']}", published_at=stamp.isoformat(),
                date_source='vk_wall_timestamp', timezone='UTC', photos=[], videos=[],
                is_repost=bool(item.get('copy_history')))
    data.update(_content(raw if isinstance(raw, str) else ''))
    attachments = item.get('attachments', [])
    ambiguous = (not isinstance(raw, str) or not data['title'] or item.get('post_type') != 'post' or item.get('is_deleted')
                 or item.get('copyright') or item.get('signer_id') or item.get('donut', {}).get('is_donut')
                 or item.get('geo') or item.get('text_more') or not isinstance(attachments, list))
    for position, value in enumerate(attachments if isinstance(attachments, list) else (), 1):
        kind = value.get('type') if isinstance(value, dict) else None
        medium = value.get(kind) if kind in ('video', 'photo') else None
        if not isinstance(medium, dict) or type(medium.get('id')) is not int or type(medium.get('owner_id')) is not int:
            ambiguous = True
            continue
        if (medium['id'] <= 0 or not medium['owner_id'] or medium.get('access_key') or medium.get('is_private')
                or medium.get('content_restricted') or medium.get('type') == 'short_video'):
            ambiguous = True
        dest = data[kind + 's']
        result = dict(type=kind, owner_id=medium['owner_id'], media_id=medium['id'], order=position)
        if kind == 'photo' and not any(isinstance(size, dict) and isinstance(size.get('url'), str)
                                      for size in (medium.get('sizes') or [])):
            ambiguous = True
        if kind == 'video':
            result = _video_candidate(result)
            embed_url = _verified_api_embed(medium)
            if embed_url:
                result.update(embed_url=embed_url, embed_verified=True)
        dest.append(result)
    if ambiguous:
        return ExtractResult('review', data, 'ambiguous content or unsupported attachment')
    editorial = _editorial(data)
    if editorial:
        return editorial
    if any(not video['embed_verified'] for video in data['videos']):
        return ExtractResult('review', data, 'VK video embed requires verification', observation_complete=True)
    return ExtractResult('ready', data, '', observation_complete=True)


def _undated_dom_snapshot(page, post_id):
    from legacy import volrota_vk_to_wp_v6_4 as legacy_vk

    # The legacy extractor already expanded the selected post before checking its date.
    data = dict(post_id=post_id)
    try:
        post = legacy_vk.locate_vk_post(page, post_id)
        raw_text, _ = legacy_vk.collect_post_text(post)
    except Exception:
        return data
    data.update(_content(raw_text))
    try:
        dom_media = legacy_vk.collect_dom_media(post)
        media = legacy_vk.extract_media_ids(dom_media.get('attributes', []))
        data['videos'] = [item for item in media if item['type'] == 'video']
        data['photos'], _ = legacy_vk.attach_photo_urls(media, dom_media)
    except Exception:
        # A partial DOM read still provides the available text for manual review.
        pass
    return data


class _WallInventory:
    """Observe only wall.get calls already made by VK's main page, without replaying requests."""
    def __init__(self, owner, start, end, frame):
        self.owner, self.start, self.end, self.frame = owner, start, end, frame
        self.positions = {}
        self.dates = {}
        self.posts = {}
        self.photo_urls = {}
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
                self.posts[key] = stamp

    def complete(self, visible):
        return (not self.inconsistent and self.total is not None and self.total == len(self.positions)
                and self.total == len(self.dates) and visible.issubset(self.dates))


class _SinglePostCapture:
    """Accept only a matching wall.getById response from this page's main frame."""
    def __init__(self, post, frame):
        self.post, self.frame = post, frame
        self.result = None
        self.photo_urls = {}
        self.invalid = False
        self.stop = None

    def observe(self, response):
        try:
            u = urlsplit(response.url)
            if (u.scheme != 'https' or u.netloc not in ('api.vk.com', 'api.vk.ru')
                    or u.path != '/method/wall.getById' or response.request.frame != self.frame):
                return
            params = parse_qs(u.query)
            if response.request.method == 'POST':
                for key, values in parse_qs(response.request.post_data or '').items():
                    params.setdefault(key, []).extend(values)
            elif response.request.method != 'GET':
                return
            allowed = {'posts', 'extended', 'copy_history_depth', 'v', 'access_token', 'lang', 'fields', 'client_id'}
            if (set(params) - allowed or params.get('posts') != [self.post[3:]]
                    or any(len(values) != 1 for values in params.values())):
                return
            if response.status >= 400:
                self.stop = 'auth_required' if response.status == 401 else 'access_restricted'
                return
            payload = response.json()
            if 'error' in payload:
                code = payload['error'].get('error_code')
                self.stop = 'auth_required' if code in (5, 14, 17) else 'access_restricted'
                return
            items = payload['response']
            if isinstance(items, dict):
                items = items.get('items')
            if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                self.invalid = True
                return
            item = items[0]
            owner, post_id = map(int, self.post[3:].split('_'))
            if (type(item.get('owner_id')) is not int or item['owner_id'] != owner
                    or type(item.get('id')) is not int or item['id'] != post_id
                    or type(item.get('date')) is not int or item['date'] <= 0):
                self.invalid = True
                return
            stamp = datetime.fromtimestamp(item['date'], timezone.utc)
            result = _api_extraction(item, stamp)
            if self.result is not None and self.result != result:
                self.invalid = True
                return
            urls = {}
            for attachment in item.get('attachments', []):
                if not isinstance(attachment, dict) or attachment.get('type') != 'photo':
                    continue
                photo = attachment.get('photo') or {}
                sizes = photo.get('sizes') or []
                if not isinstance(sizes, list):
                    self.invalid = True
                    return
                sizes = [size for size in sizes if isinstance(size, dict) and isinstance(size.get('url'), str)]
                sizes.sort(key=lambda size: (int(size.get('width') or 0) * int(size.get('height') or 0)), reverse=True)
                urls[(self.post, photo.get('owner_id'), photo.get('id'))] = [size['url'] for size in sizes]
            self.result, self.photo_urls = result, urls
        except Exception:
            self.invalid = True


class VKAdapter:
    def __init__(self, page=None, community_url='https://vk.ru/volrota', owner=-158520732, max_steps=40,
                 service_key=None, reserve_call=None, api_version='5.199', max_pages=100,
                 http_transport=None, scan_diagnostic=None):
        parsed = urlsplit(community_url)
        if not trusted_vk_url(community_url) or parsed.query or parsed.fragment:
            raise ValueError('Untrusted community URL')
        if max_steps < 1:
            raise ValueError('max_steps must be positive')
        self.page, self.community_url, self.owner, self.max_steps = page, community_url, owner, max_steps
        self.service_key, self.reserve_call = service_key, reserve_call
        self.api_version, self.max_pages = api_version, max_pages
        self.http_transport = http_transport
        self.scan_diagnostic = scan_diagnostic
        self.api_calls = 0
        self.scan_anchor = None
        self.cache = {}
        self.raw_posts = {}
        self.photo_urls = {}
        self.video_cache = {}

    def scan(self, start: datetime, end: datetime) -> ScanResult:
        if start.utcoffset() is None or end.utcoffset() is None or start >= end:
            raise ValueError('Scan interval must contain ordered aware datetimes')
        self.cache = {}
        self.raw_posts = {}
        self.photo_urls = {}
        if self.service_key:
            return self._api_scan(start, end)
        if self.page is None:
            return ScanResult((), False, 'VK service key is not configured', 'auth_required')
        from legacy.volrota_bulk_v12 import SCAN_JS
        inventory = _WallInventory(self.owner, start, end, self.page.main_frame)
        visible = set()
        def found():
            return tuple(sorted(set(inventory.posts) | (visible - inventory.dates.keys())))
        def result(posts, complete, reason, stop_status=None):
            observations = tuple(ScanObservation(key, 'https://vk.ru/wall' + key[3:], stamp)
                                 for key, stamp in sorted(inventory.posts.items(),
                                     key=lambda pair: (pair[1], int(pair[0].split('_')[1]))))
            return ScanResult(posts, complete, reason, stop_status, observations)
        self.page.on('response', inventory.observe)
        try:
            response = self.page.goto(self.community_url, wait_until='domcontentloaded')
            if response is not None and isinstance(response.status, int) and response.status >= 400:
                stop = 'access_restricted' if response.status in (401, 403, 429) else 'error'
                return ScanResult((), False, 'VK access denied or unavailable', stop)
            # The first observation has no preceding wait to count as idle.
            idle = -1
            for step in range(self.max_steps):
                if vk_access(self.page) != 'ok':
                    return result(found(), False, 'VK authorization or challenge requires operator', 'auth_required')
                if urlsplit(self.page.url).path.rstrip('/') != urlsplit(self.community_url).path.rstrip('/'):
                    return result(found(), False, 'unexpected community redirect', 'access_restricted')
                if inventory.stop:
                    return result(found(), False, 'VK wall request restricted', inventory.stop)
                rows = self.page.evaluate(SCAN_JS, str(self.owner))
                previous = len(visible)
                if not isinstance(rows, list):
                    raise ValueError('unexpected VK response')
                for row in rows:
                    visible.add(normalize_post_url('https://vk.ru/wall' + row['id'], self.owner))
                idle = idle + 1 if previous == len(visible) else 0
                if idle * 1400 >= 30000 or step + 1 == self.max_steps:
                    break
                self.page.mouse.wheel(0, 820)
                self.page.wait_for_timeout(1400)
        except Exception:
            return result(found(), False, 'VK scan failed or access restricted')
        finally:
            self.page.remove_listener('response', inventory.observe)
        return result(found(), False, 'VK feed completeness cannot be proven')

    def extract(self, post: str) -> ExtractResult:
        if self.service_key:
            return self._api_extract(post)
        if self.page is None:
            return ExtractResult('auth_required', None, 'VK service key is not configured')
        if self.page is None or not isinstance(post, str) or not re.fullmatch(r'vk:-?\d+_\d+', post):
            return ExtractResult('review', None, 'VK page or source identity unavailable')
        if post in self.cache:
            return self.cache[post]
        post_id = post[3:]
        target = 'https://vk.ru/wall' + post_id
        capture = _SinglePostCapture(post, self.page.main_frame)
        self.page.on('response', capture.observe)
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
            self.page.wait_for_timeout(1000)
            if capture.stop:
                return ExtractResult(capture.stop, None, 'VK post request requires operator')
            if capture.result is not None and not capture.invalid:
                self.photo_urls.update(capture.photo_urls)
                return capture.result
            from legacy.volrota_vk_to_wp_v6_4 import snapshot_post

            reason = 'VK date and attachment completeness require verification'
            try:
                data = snapshot_post(self.page, target, post_id)
            except RuntimeError as exc:
                # Legacy exposes date ambiguity as a CLI error instead of returning a snapshot.
                if 'Укажите проверенную дату через --published-at' not in str(exc):
                    raise
                data = _undated_dom_snapshot(self.page, post_id)
                reason = 'Exact VK publication date unavailable'
            if data.get('post_id') != post_id:
                raise RuntimeError('VK identity mismatch')
            for photo in data.get('photos', []):
                self.photo_urls[(post, photo.get('owner_id'), photo.get('media_id'))] = [item.get('url') for item in photo.get('image_urls', []) if isinstance(item, dict)]
            safe = {k: data[k] for k in ('post_id', 'title', 'text', 'date_source', 'hashtags', 'is_repost') if k in data}
            # A local timestamp with an inferred year or zone cannot establish an instant.
            safe['date_raw'] = data.get('published_at') if data.get('date_source') == 'vk_tooltip' else None
            for name in ('photos', 'videos'):
                safe[name] = [{k: item[k] for k in ('type', 'owner_id', 'media_id', 'order')} for item in data.get(name, [])]
            safe['videos'] = [_video_candidate(video) for video in safe['videos']]
            return ExtractResult('review', safe, reason)
        except Exception:
            return ExtractResult('retryable_error', None, 'VK extraction failed or access restricted')
        finally:
            self.page.remove_listener('response', capture.observe)

    def photo(self, post, owner_id, media_id):
        """Fetch one photo using the current context; never expose its URL."""
        from ..media import MAX_IMAGE_BYTES, MediaError, PhotoAccessError, inspect_image
        for url in self.photo_urls.get((post, owner_id, media_id), []):
            if not isinstance(url, str):
                continue
            parsed = urlsplit(url)
            host = (parsed.hostname or '').lower()
            if (parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443)
                    or not any(host == suffix or host.endswith('.' + suffix)
                               for suffix in ('userapi.com', 'vkuser.net', 'vk-cdn.net', 'vkuserphoto.ru'))):
                continue
            try:
                # APIRequestContext buffers the entire response before body() can be
                # inspected. Stream instead, with only cookies scoped to this URL.
                cookies = self.page.context.cookies([url]) if self.page is not None else []
                values = [(c['name'], c['value']) for c in cookies]
                if any(any(ch in str(part) for ch in '\r\n;') for pair in values for part in pair):
                    raise MediaError('invalid cookie')
                headers = {'Referer': 'https://vk.ru/'}
                if values:
                    headers['Cookie'] = '; '.join(f'{name}={value}' for name, value in values)
                request = Request(url, headers=headers)
                with build_opener(_NoRedirect()).open(request, timeout=30) as response:
                    if response.status != 200:
                        continue
                    length = response.headers.get('content-length')
                    if length is not None:
                        if not length.isdecimal() or int(length) > MAX_IMAGE_BYTES:
                            continue
                        length = int(length)
                    body = response.read(MAX_IMAGE_BYTES + 1)
                    details = inspect_image(body, response.headers.get('content-type', ''), length)
                return body, details
            except HTTPError as exc:
                exc.close()
                if exc.code in (401, 403, 429):
                    raise PhotoAccessError('auth_required' if exc.code == 401 else 'access_restricted') from None
            except PhotoAccessError:
                raise
            except Exception:
                continue
        raise MediaError('photo unavailable or invalid')

    def _api_call(self, method, **params):
        """One counted VK method attempt. Secrets and response URLs are never logged."""
        self._reserve(method)
        self.api_calls += 1
        fields = {**params, 'access_token': self.service_key, 'v': self.api_version}
        request = Request('https://api.vk.com/method/' + method, data=urlencode(fields).encode(),
                          headers={'Content-Type': 'application/x-www-form-urlencoded'})
        for attempt in range(3):
            try:
                opener = self.http_transport or build_opener()
                response_context = opener(request, timeout=20) if self.http_transport else opener.open(request, timeout=20)
                with response_context as response:
                    payload = json.loads(response.read(2_000_001))
                if not isinstance(payload, dict):
                    raise ValueError('invalid VK response')
                error = payload.get('error')
                if error:
                    code = error.get('error_code') if isinstance(error, dict) else None
                    if code in (5, 14, 17):
                        raise VKApiError('auth_required')
                    if code in (6, 10, 29) and attempt < 2:
                        time.sleep(min(2 ** attempt, 4))
                        self._reserve(method)
                        self.api_calls += 1
                        continue
                    if code in (6, 29):
                        raise VKApiError('access_restricted')
                    raise VKApiError('access_restricted')
                if 'response' not in payload:
                    raise ValueError('invalid VK response')
                return payload['response']
            except VKApiError:
                raise
            except HTTPError as exc:
                exc.close()
                if exc.code in (401, 403):
                    raise VKApiError('access_restricted') from None
                if (exc.code in (408, 429) or 500 <= exc.code < 600) and attempt < 2:
                    time.sleep(min(2 ** attempt, 4))
                    self._reserve(method)
                    self.api_calls += 1
                    continue
                raise VKApiError('access_restricted' if exc.code == 429 else
                                 'retryable_error' if exc.code == 408 or exc.code >= 500 else 'access_restricted') from None
            except (TimeoutError, URLError, OSError, ValueError, json.JSONDecodeError):
                if attempt >= 2:
                    raise VKApiError('retryable_error') from None
                time.sleep(min(2 ** attempt, 4))
                self._reserve(method)
                self.api_calls += 1

    def check_access(self):
        if not self.service_key:
            return 'auth_required'
        try:
            response = self._api_call('wall.get', owner_id=self.owner, count=1,
                                      offset=0, filter='owner', extended=0)
            if (not isinstance(response, dict) or type(response.get('count')) is not int
                    or not isinstance(response.get('items'), list)):
                return 'access_restricted'
            return 'ok'
        except VKApiError as exc:
            return exc.status

    def _reserve(self, method):
        if self.reserve_call:
            try:
                self.reserve_call(method)
            except VKApiError:
                raise
            except Exception:
                raise VKApiError('budget_exhausted') from None

    def _api_scan(self, start, end):
        found, seen = {}, {}
        page_signatures = []
        try:
            for page_no in range(self.max_pages):
                offset = page_no * 99
                wall = self._api_call('wall.get', owner_id=self.owner, count=100,
                                      offset=offset, filter='owner', extended=0)
                if not isinstance(wall, dict) or type(wall.get('count')) is not int or not isinstance(wall.get('items'), list):
                    raise ValueError('invalid wall response')
                total, items = wall['count'], wall['items']
                if offset > total or len(items) > 100 or offset + len(items) > total:
                    raise ValueError('invalid wall page')
                signature = tuple((item.get('owner_id'), item.get('id'), item.get('date'))
                                  for item in items if isinstance(item, dict))
                fingerprint = tuple(_wall_item_fingerprint(item) for item in items)
                page_signatures.append((signature, fingerprint))
                if page_no == 0:
                    original_total = total
                elif total != original_total:
                    raise ValueError('wall changed during scan')
                elif not signature or not previous_page or signature[0] != previous_page[-1]:
                    # A one-item overlap proves the page boundary did not shift.
                    raise ValueError('wall page boundary shifted during scan')
                previous_page = signature
                for item in items:
                    if (not isinstance(item, dict) or type(item.get('owner_id')) is not int
                            or item['owner_id'] != self.owner or type(item.get('id')) is not int
                            or item['id'] <= 0 or type(item.get('date')) is not int or item['date'] <= 0):
                        raise ValueError('invalid wall item')
                    key = f"vk:{self.owner}_{item['id']}"
                    stamp = datetime.fromtimestamp(item['date'], timezone.utc)
                    old = seen.get(key)
                    if old is not None and old != stamp:
                        raise ValueError('conflicting duplicate post')
                    seen[key] = stamp
                    if start <= stamp < end:
                        found[key] = stamp
                    if key not in self.cache:
                        result = _api_extraction(item, stamp)
                        self.cache[key] = result
                        self.raw_posts[key] = item
                        self._remember_photo_urls(key, item)
                # wall.get is newest-first apart from a possible pinned entry.
                # Once a later page is wholly before the requested boundary,
                # older pages cannot add posts to this scan window.
                window_complete = (offset + len(items) >= total or
                                   (page_no > 0 and bool(items) and all(
                                       datetime.fromtimestamp(p['date'], timezone.utc) < start for p in items)))
                if window_complete:
                    # VK has no snapshot cursor. A second bounded pass proves that
                    # every observed page in this scan window stayed stable.
                    for verify_no, (expected_ids, expected_body) in enumerate(page_signatures):
                        verify_offset = verify_no * 99
                        verify = self._api_call('wall.get', owner_id=self.owner, count=100,
                                                offset=verify_offset, filter='owner', extended=0)
                        if (not isinstance(verify, dict) or verify.get('count') != original_total
                                or not isinstance(verify.get('items'), list)
                                or tuple((p.get('owner_id'), p.get('id'), p.get('date')) for p in verify['items'] if isinstance(p, dict)) != expected_ids
                                or tuple(_wall_item_fingerprint(p) for p in verify['items']) != expected_body):
                            raise ValueError('wall changed during verification pass')
                    observations = tuple(ScanObservation(key, 'https://vk.ru/wall' + key[3:], stamp)
                                         for key, stamp in sorted(found.items(), key=lambda row: (row[1], int(row[0].split('_')[1]))))
                    anchor_reached = self.scan_anchor if self.scan_anchor in seen else None
                    if self.scan_anchor and anchor_reached is None:
                        return ScanResult(tuple(o.key for o in observations), False,
                                          'configured scan anchor was not observed',
                                          'access_restricted', observations=observations)
                    return ScanResult(tuple(o.key for o in observations), True, '',
                                      observations=observations, reached_anchor=anchor_reached)
                if not items:
                    raise ValueError('empty wall page before end')
            observations = tuple(ScanObservation(key, 'https://vk.ru/wall' + key[3:], stamp) for key, stamp in found.items())
            return ScanResult(tuple(o.key for o in observations), False, 'VK page limit reached', observations=observations)
        except VKApiError as exc:
            observations = tuple(ScanObservation(key, 'https://vk.ru/wall' + key[3:], stamp) for key, stamp in found.items())
            return ScanResult(tuple(o.key for o in observations), False, 'VK API access or availability failure', exc.status, observations)
        except Exception as exc:
            if self.scan_diagnostic:
                try:
                    frames = traceback.extract_tb(exc.__traceback__)
                    self.scan_diagnostic({"exception_class": type(exc).__name__,
                                          "frames": [{"file": __import__('os').path.basename(f.filename),
                                                      "line": f.lineno} for f in frames]})
                except Exception:
                    pass
            observations = tuple(ScanObservation(key, 'https://vk.ru/wall' + key[3:], stamp) for key, stamp in found.items())
            return ScanResult(tuple(o.key for o in observations), False, 'VK scan incomplete or response changed', 'retryable_error', observations)

    def _remember_photo_urls(self, key, item):
        for attachment in item.get('attachments', []):
            if not isinstance(attachment, dict) or attachment.get('type') != 'photo':
                continue
            photo = attachment.get('photo')
            if not isinstance(photo, dict):
                continue
            sizes = photo.get('sizes') or []
            if not isinstance(sizes, list):
                continue
            choices = [size for size in sizes if isinstance(size, dict) and isinstance(size.get('url'), str)]
            choices.sort(key=lambda s: (int(s.get('width') or 0) * int(s.get('height') or 0)), reverse=True)
            self.photo_urls[(key, photo.get('owner_id'), photo.get('id'))] = [s['url'] for s in choices]

    def _api_extract(self, post):
        if not isinstance(post, str) or not re.fullmatch(r'vk:-?\d+_\d+', post):
            return ExtractResult('review', None, 'invalid VK identity')
        if post in self.cache:
            item = self.raw_posts.get(post)
            if item is not None:
                self.cache[post] = self._api_enrich_videos(post, item, self.cache[post])
            return self.cache[post]
        try:
            result = self._api_call('wall.getById', posts=post[3:], copy_history_depth=0)
            items = result.get('items') if isinstance(result, dict) else result
            if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict):
                return ExtractResult('review', None, 'VK post not found or ambiguous')
            item = items[0]
            if item.get('owner_id') != self.owner or item.get('id') != int(post.split('_')[1]):
                return ExtractResult('review', None, 'VK post identity mismatch')
            if type(item.get('date')) is not int or item['date'] <= 0:
                return ExtractResult('review', None, 'VK publication date unavailable')
            stamp = datetime.fromtimestamp(item['date'], timezone.utc)
            extracted = _api_extraction(item, stamp)
            extracted = self._api_enrich_videos(post, item, extracted)
            self._remember_photo_urls(post, item)
            self.raw_posts[post] = item
            self.cache[post] = extracted
            return extracted
        except VKApiError as exc:
            return ExtractResult(exc.status, None, 'VK API access or availability failure')
        except Exception:
            return ExtractResult('retryable_error', None, 'VK extraction failed')

    def _api_enrich_videos(self, post, item, extracted):
        if not extracted.data or not extracted.data.get('videos'):
            return extracted
        enriched = []
        try:
            for video in extracted.data['videos']:
                candidate = dict(video)
                owner, media_id = candidate['owner_id'], candidate['media_id']
                raw = next((attachment.get('video') for attachment in item.get('attachments', [])
                            if isinstance(attachment, dict) and attachment.get('type') == 'video'
                            and isinstance(attachment.get('video'), dict)
                            and attachment['video'].get('owner_id') == owner
                            and attachment['video'].get('id') == media_id), None)
                cache_key = (owner, media_id)
                cached_player = self.video_cache.get(cache_key)
                embed = (_verified_api_embed({**raw, 'player': cached_player})
                         if cached_player and raw else None) or _verified_api_embed(raw or {})
                if embed is None and raw and not (raw.get('access_key') or raw.get('is_private')):
                    response = self._api_call('video.get', videos=f'{owner}_{media_id}')
                    entries = response.get('items') if isinstance(response, dict) else None
                    if isinstance(entries, list):
                        match = next((entry for entry in entries if isinstance(entry, dict)
                                      and entry.get('owner_id') == owner and entry.get('id') == media_id), None)
                        embed = _verified_api_embed({**raw, **match}) if match else None
                if embed:
                    self.video_cache[cache_key] = embed
                    candidate.update(embed_url=embed, embed_verified=True)
                enriched.append(candidate)
        except VKApiError as exc:
            return ExtractResult(exc.status, extracted.data, 'VK video metadata unavailable')
        data = {**extracted.data, 'videos': enriched}
        if all(video.get('embed_verified') for video in enriched) and extracted.reason == 'VK video embed requires verification':
            return ExtractResult('ready', data, '', observation_complete=True)
        if not all(video.get('embed_verified') for video in enriched):
            return ExtractResult('review', data, 'VK video embed requires verification', observation_complete=True)
        return ExtractResult(extracted.status, data, extracted.reason, extracted.observation_complete)


def check_vk_api(settings, reserve_call=None):
    """Probe service-key access without printing or returning credential data."""
    adapter = VKAdapter(community_url=settings.vk_community_url, owner=settings.vk_owner_id,
                        service_key=settings.vk_service_key, api_version=settings.vk_api_version,
                        reserve_call=reserve_call)
    return adapter.check_access()
