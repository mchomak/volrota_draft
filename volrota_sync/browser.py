"""Short-lived Chromium sessions with separate persistent VK and WordPress profiles."""
from contextlib import contextmanager
import os
import re
from time import monotonic
from urllib.parse import urlsplit


VK_HOSTS = {'vk.com', 'vk.ru', 'www.vk.com', 'www.vk.ru'}
VK_PROFILE = '#top_profile_link, [data-testid="header-profile-menu-button"], [data-testid="top_profile_link"]'
CHALLENGE = (
    'input[type="password"]:visible, input[autocomplete="one-time-code"]:visible, '
    'iframe[src*="captcha" i]:visible, [data-testid*="captcha" i]:visible, '
    'input[name*="captcha" i]:visible, form[action*="login" i]:visible'
)


@contextmanager
def browser_page(settings, service, *, headed=False):
    from playwright.sync_api import sync_playwright
    from legacy.volrota_vk_to_wp_v6_4 import block_media_request
    if service not in ('vk', 'wordpress'):
        raise ValueError('unknown browser profile')
    profile = settings.browser_profile_dir / service
    profile.mkdir(parents=True, mode=0o700, exist_ok=True)
    if profile.is_symlink():
        raise ValueError('profile must be a directory')
    if os.name == 'posix':
        profile.chmod(0o700)
    with sync_playwright() as driver:
        context = driver.chromium.launch_persistent_context(
            user_data_dir=str(profile), headless=not headed and settings.browser_mode == 'headless',
            timezone_id=settings.sync_timezone, locale='ru-RU', accept_downloads=False,
            timeout=settings.browser_timeout_seconds * 1000,
        )
        try:
            context.set_default_timeout(settings.browser_timeout_seconds * 1000)
            if service == 'vk':
                context.route('**/*', block_media_request)
            yield context.pages[0] if context.pages else context.new_page()
        finally:
            context.close()


def trusted_vk_url(url):
    u = urlsplit(url)
    return (u.scheme == 'https' and u.hostname in VK_HOSTS and u.username is None
            and u.password is None and u.port in (None, 443))


def vk_access(page):
    if not trusted_vk_url(page.url) or re.search(r'login|auth|captcha|challenge|validate', urlsplit(page.url).path, re.I):
        return 'auth_required'
    if page.locator(CHALLENGE).first.is_visible():
        return 'auth_required'
    # Public community feeds and posts can be read without a signed-in profile.
    return 'ok'


def check_authorization(settings, service, *, setup=False):
    url = settings.vk_community_url if service == 'vk' else settings.wp_base_url.rstrip('/') + '/wp-admin/index.php'
    if service == 'vk' and not trusted_vk_url(url):
        raise ValueError('untrusted VK URL')
    with browser_page(settings, service, headed=setup) as page:
        response = page.goto(url, wait_until='domcontentloaded')
        if response and response.status >= 400:
            return 'access_restricted'
        if service == 'vk':
            from legacy.volrota_bulk_v12 import SCAN_JS
            deadline = monotonic() + (settings.browser_timeout_seconds if setup else min(30, settings.browser_timeout_seconds))
            while True:
                status = vk_access(page)
                if status != 'ok':
                    if not setup or monotonic() >= deadline:
                        return status
                elif urlsplit(page.url).path.rstrip('/') != urlsplit(url).path.rstrip('/'):
                    return 'access_restricted'
                else:
                    try:
                        rows = page.evaluate(SCAN_JS, str(settings.vk_owner_id))
                    except Exception:
                        return 'access_restricted'
                    if isinstance(rows, list) and any(
                        isinstance(row, dict) and isinstance(row.get('id'), str)
                        and re.fullmatch(re.escape(str(settings.vk_owner_id)) + r'_\d+', row['id'])
                        for row in rows
                    ):
                        return 'ok'
                    if monotonic() >= deadline:
                        return 'access_restricted'
                page.wait_for_timeout(500)
        deadline = monotonic() + settings.browser_timeout_seconds
        while True:
            u, target = urlsplit(page.url), urlsplit(url)
            confirmed = (u.scheme == target.scheme and u.netloc == target.netloc
                         and u.path.startswith(target.path.rsplit('/', 1)[0] + '/')
                         and page.locator('#wpadminbar').is_visible()
                         and not page.locator(CHALLENGE).first.is_visible())
            status = 'ok' if confirmed else 'auth_required'
            if status == 'ok' or not setup or monotonic() >= deadline:
                return status
            page.wait_for_timeout(500)
