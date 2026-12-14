"""Read-only VK API experiment; never writes to WordPress."""
import argparse
import datetime as dt
import html
import json
import os
from pathlib import Path
import re
import sys
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
OWNER = -158520732


def token_from_env():
    token = os.environ.get('vk_service_key') or os.environ.get('VK_SERVICE_KEY')
    if token:
        return token
    for line in (ROOT / '.env').read_text(encoding='utf-8-sig').splitlines():
        if '=' in line and not line.lstrip().startswith('#'):
            key, value = line.split('=', 1)
            if key.strip().lower() == 'vk_service_key':
                return value.strip().strip('"\'')
    raise ValueError('vk_service_key отсутствует в .env')


def api(method, **params):
    params.update(access_token=token_from_env(), v='5.199')
    request = urllib.request.Request('https://api.vk.com/method/' + method,
                                     data=urllib.parse.urlencode(params).encode())
    with urllib.request.urlopen(request, timeout=20) as response:
        result = json.load(response)
    if 'error' in result:
        error = result['error']
        raise RuntimeError(f"VK API {method}: {error.get('error_code')} {error.get('error_msg')}")
    return result['response']


def post_id(value):
    match = re.search(r'(?:wall)?(-?\d+_\d+)', value)
    if not match:
        raise ValueError('Ожидается ссылка wall<owner>_<id> или <owner>_<id>')
    return match.group(1)


def get_post(identifier):
    result = api('wall.getById', posts=identifier)
    items = result.get('items', []) if isinstance(result, dict) else result
    if not items:
        raise ValueError('Пост не найден или недоступен')
    return items[0]


def scan(boundary_date=None, boundary_post=None, max_pages=10):
    boundary = post_id(boundary_post) if boundary_post else None
    cutoff = None
    if boundary_date:
        cutoff = dt.datetime.fromisoformat(boundary_date).replace(tzinfo=ZoneInfo('Europe/Moscow')).timestamp()
    seen = set()
    posts = []
    for page in range(max_pages):
        items = api('wall.get', owner_id=OWNER, count=100, offset=page * 100, filter='owner').get('items', [])
        if not items:
            return posts, boundary is None
        stop = False
        for item in items:
            identifier = f"{item['owner_id']}_{item['id']}"
            if identifier in seen:
                continue
            seen.add(identifier)
            pinned = bool(item.get('is_pinned'))
            if identifier == boundary:
                if pinned:
                    raise ValueError('????????? ???? ?????????: ??????????? ??????? ?? ????')
                stop = True
                break
            if cutoff is not None and item['date'] < cutoff:
                if not pinned:
                    stop = True
                    break
                continue
            posts.append(item)
        if stop:
            return posts, True
    return posts, False


def describe(post, download_dir=None):
    identifier = f"{post['owner_id']}_{post['id']}"
    result = {'id': identifier, 'url': 'https://vk.com/wall' + identifier,
              'date': dt.datetime.fromtimestamp(post['date'], ZoneInfo('Europe/Moscow')).isoformat(),
              'text': post.get('text', ''), 'photos': [], 'videos': [], 'other_attachments': [],
              'has_repost': bool(post.get('copy_history'))}
    for attachment in post.get('attachments', []):
        kind = attachment.get('type')
        obj = attachment.get(kind, {})
        if kind == 'photo':
            sizes = [size for size in obj.get('sizes', []) if size.get('url')]
            if not sizes:
                result['other_attachments'].append('photo_without_url')
                continue
            url = max(sizes, key=lambda x: x.get('width', 0) * x.get('height', 0))['url']
            photo = {'url': url}
            if download_dir:
                download_dir.mkdir(parents=True, exist_ok=True)
                path = download_dir / f"{identifier}_{len(result['photos']) + 1}.jpg"
                with urllib.request.urlopen(url, timeout=30) as source, path.open('xb') as target:
                    target.write(source.read())
                photo['file'] = str(path)
            result['photos'].append(photo)
        elif kind == 'video':
            video_id = f"{obj['owner_id']}_{obj['id']}"
            if obj.get('access_key'):
                video_id += '_' + obj['access_key']
            videos = api('video.get', videos=video_id).get('items', [])
            player = videos[0].get('player') if videos else None
            result['videos'].append({'id': video_id, 'player': player,
                                     'iframe': f'<iframe src="{html.escape(player, quote=True)}" allowfullscreen></iframe>' if player else None})
        else:
            result['other_attachments'].append(kind or 'unknown')
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--since', help='Дата включительно, YYYY-MM-DD, Москва')
    group.add_argument('--until-post', help='Граничная ссылка или owner_id_post_id')
    group.add_argument('--post', help='Прочитать конкретный пост')
    parser.add_argument('--max-pages', type=int, default=10)
    parser.add_argument('--download-dir', type=Path, help='Каталог для фотографий')
    args = parser.parse_args()
    if args.max_pages < 1:
        parser.error('--max-pages должен быть положительным')
    if args.post:
        posts, complete = [get_post(post_id(args.post))], True
    else:
        posts, complete = scan(args.since, args.until_post, args.max_pages)
    output = {'complete': complete, 'posts': [describe(p, args.download_dir) for p in posts]}
    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0 if complete else 2


if __name__ == '__main__':
    try:
        sys.exit(main())
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(f'Ошибка: {exc}', file=sys.stderr)
        sys.exit(1)
