#!/usr/bin/env python3
"""Read-only, isolated headless probe. It does not create WordPress records."""
import argparse
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]


def vk_post_id(value):
    p = urlsplit(value)
    if p.scheme != 'https' or p.netloc not in ('vk.ru', 'vk.com', 'www.vk.ru', 'www.vk.com') or p.query or p.fragment:
        raise ValueError('Expected an HTTPS VK permalink without query or fragment')
    match = re.fullmatch(r'/wall(-158520732_\d+)/?', p.path)
    if not match:
        raise ValueError('Expected a permalink for the approved VK community')
    return match.group(1)


def wp_target(value):
    p = urlsplit(value)
    if p.scheme != 'https' or p.netloc != 'volrota.ru' or p.path not in ('', '/') or p.query or p.fragment:
        raise ValueError('Only the exact approved HTTPS WordPress origin is supported')
    return 'https://volrota.ru'


def read_only_route(route, request, allowed_admin_url=None):
    parsed = urlsplit(request.url)
    unsafe_admin = (parsed.hostname == 'volrota.ru'
                    and parsed.path.startswith('/wp-admin/')
                    and request.url != allowed_admin_url
                    and not parsed.path.startswith(('/wp-admin/css/', '/wp-admin/js/', '/wp-admin/images/')))
    if request.method not in ('GET', 'HEAD') or unsafe_admin:
        route.abort()
    else:
        route.continue_()


def snapshot_vk_post(legacy, page, target, post_id):
    try:
        return legacy.snapshot_post(page, target, post_id)
    except RuntimeError as exc:
        if not str(exc).startswith('Не удалось однозначно определить контейнер VK:'):
            raise
        print('BLOCKED: VK post container was not found or was ambiguous; authentication, access restrictions, blocked requests, or changed selectors may be responsible. Check the session and access without bypassing restrictions.')
        return None


def run(args):
    if args.stage == 'e2e':
        print('BLOCKED: writing is not implemented; duplicate reconciliation and durable single-writer journal are required.')
        return 2
    if args.stage in ('wp-read', 'verify'):
        print('BLOCKED: WordPress admin GET requests can alter state, including an edit lock; safe read-only verification is unavailable.')
        return 2
    if args.allow_write:
        raise ValueError('--allow-write is unsupported by this read-only probe')
    if not args.profile:
        raise ValueError('--profile must name a dedicated, protected browser profile outside the repository')
    profile = Path(args.profile).expanduser().resolve()
    if profile == ROOT or ROOT in profile.parents:
        raise ValueError('Profile must be outside the repository')
    if args.stage == 'vk-read':
        if not args.post_url:
            raise ValueError('--post-url is required')
        post_id = vk_post_id(args.post_url)
        target = 'https://vk.ru/wall' + post_id
    else:
        target = wp_target(args.wp_target or '')
        if args.stage == 'verify':
            if not args.wp_post_id or not re.fullmatch(r'[1-9]\d*', args.wp_post_id):
                raise ValueError('--wp-post-id must be a positive integer')
            target += '/wp-admin/post.php?post=' + args.wp_post_id + '&action=edit'
        else:
            target += '/wp-admin/'

    from playwright.sync_api import sync_playwright
    sys.path.insert(0, str(ROOT))
    from legacy import volrota_vk_to_wp_v6_4 as legacy
    start = time.monotonic()
    with sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            str(profile), headless=args.mode == 'headless',
            viewport={'width': 1440, 'height': 1000}, service_workers='block')
        try:
            context.route('**/*', lambda route, request: read_only_route(route, request, target))
            page = context.pages[0] if context.pages else context.new_page()
            response = page.goto(target, wait_until='domcontentloaded', timeout=60000)
            if not response or response.status >= 400:
                print('BLOCKED: HTTP access failure')
                return 2
            if args.stage == 'vk-read':
                p = urlsplit(page.url)
                if p.scheme != 'https' or p.hostname not in ('vk.ru', 'vk.com', 'www.vk.ru', 'www.vk.com'):
                    print('BLOCKED: VK redirected outside approved hosts or requires authentication')
                    return 2
                data = snapshot_vk_post(legacy, page, target, post_id)
                if data is None:
                    return 2
                result = {'post_id': post_id, 'published_at': data['published_at'],
                          'date_source': data['date_source'], 'photo_count': len(data['photos']),
                          'video_count': len(data['videos']), 'skip_reasons': legacy.should_skip_post(data)}
                print(json.dumps(result, ensure_ascii=False))
                print('INCOMPLETE: compare all content and attachments with an independent reference.')
            else:
                p = urlsplit(page.url)
                if p.scheme != 'https' or p.netloc != 'volrota.ru' or not p.path.startswith('/wp-admin/') or not page.locator('#wpadminbar').count():
                    print('AUTH_REQUIRED: WordPress admin session unavailable')
                    return 2
                if args.stage == 'verify':
                    if (p.path != '/wp-admin/post.php' or parse_qs(p.query).get('post') != [args.wp_post_id]
                            or not page.locator('#post_ID').count()
                            or page.locator('#post_ID').input_value() != args.wp_post_id
                            or not page.locator('#original_post_status').count()):
                        print('BLOCKED: exact Classic Editor was not opened')
                        return 2
                    print('WordPress status:', page.locator('#original_post_status').input_value())
                    print('INCOMPLETE: status alone does not verify the draft or its content.')
                else:
                    print('WordPress admin session detected; no record was created.')
            print('mode:', args.mode, 'elapsed_seconds:', round(time.monotonic() - start, 2))
            return 0
        finally:
            context.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage', required=True, choices=('vk-read', 'wp-read', 'verify', 'e2e'))
    parser.add_argument('--mode', choices=('headless', 'headed-xvfb'), default='headless')
    parser.add_argument('--post-url')
    parser.add_argument('--wp-target')
    parser.add_argument('--wp-post-id')
    parser.add_argument('--profile')
    parser.add_argument('--allow-write', action='store_true')
    parser.add_argument('--limit', type=int, default=1)
    args = parser.parse_args(argv)
    try:
        return run(args)
    except Exception as exc:
        # Avoid leaking page URLs, tokens, cookies, or content in exception messages.
        print('BLOCKED:', type(exc).__name__, '(details suppressed; inspect access and configuration locally)')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
