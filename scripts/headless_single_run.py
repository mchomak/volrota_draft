"""One guarded headless VK-to-WP test; state and profile remain in a temp folder."""
import json
import os
import sys
import tempfile
from datetime import date
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from legacy import volrota_bulk_v12 as bulk
from legacy import volrota_vk_to_wp_v6_4 as legacy

POST_ID = '-158520732_22626'
POST_URL = 'https://vk.ru/wall' + POST_ID
RUN = Path(tempfile.gettempdir()) / 'volrota-headless-once-22626'


def log(message):
    print('[headless-test] ' + message, flush=True)


def launch(playwright, _legacy):
    context = playwright.chromium.launch_persistent_context(
        str(RUN / 'profile'), headless=True,
        args=['--autoplay-policy=user-gesture-required'],
        viewport={'width': 1440, 'height': 1000})
    context.set_default_timeout(15000)
    return context


def confirm_wp(_legacy, context, page):
    log('WordPress: вход и проверка панели')
    page.goto(legacy.SITE + '/wp-admin/edit.php', wait_until='domcontentloaded', timeout=90000)
    parsed = urlparse(page.url)
    log('WordPress: ответ получен, путь ' + parsed.path)
    if parsed.scheme == 'https' and parsed.hostname == 'volrota.ru' and parsed.path == '/wp-login.php':
        credentials = {}
        for line in (ROOT / '.env').read_text(encoding='utf-8-sig').splitlines():
            if '=' in line and not line.lstrip().startswith('#'):
                key, value = line.split('=', 1)
                credentials[key.strip()] = value.strip().strip('"\'')
        if not credentials.get('word_press_login') or not credentials.get('word_press_password'):
            raise RuntimeError('AUTH_REQUIRED')
        log('WordPress: заполняю форму авторизации')
        page.locator('#user_login').fill(credentials['word_press_login'])
        page.locator('#user_pass').fill(credentials['word_press_password'])
        page.locator('#wp-submit').click(timeout=15000)
        page.wait_for_load_state('domcontentloaded')
    legacy.require_admin(page)
    if page.locator('#wpadminbar').count() != 1:
        raise RuntimeError('AUTH_REQUIRED')
    log('WordPress: вход подтверждён')
    return page


def main():
    resume = sys.argv[1:] == ['--resume-before-write']
    if sys.argv[1:] and not resume:
        log('ОСТАНОВКА: неизвестный аргумент')
        return 2
    if RUN.exists() and not resume:
        log('ОСТАНОВКА: папка предыдущей попытки существует; проверьте state.json до повтора')
        return 2
    if resume:
        try:
            previous = json.loads((RUN / 'state.json').read_text(encoding='utf-8'))
            previous_item = previous['items'][POST_ID]
            if previous_item['status'] not in ('pending', 'ready') or previous_item.get('wp_url'):
                raise ValueError('Previous run may have reached WordPress')
        except (OSError, KeyError, ValueError, json.JSONDecodeError):
            log('ОСТАНОВКА: нельзя подтвердить состояние до записи')
            return 2
    # Share the lock with V12: do not run alongside another importer.
    lock = os.fdopen(os.open(ROOT / '.volrota_bulk.lock', os.O_CREAT | os.O_RDWR, 0o600), 'r+b')
    try:
        if os.name == 'nt':
            import msvcrt
            lock.seek(0); msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log('ОСТАНОВКА: другой импортёр удерживает блокировку')
        lock.close()
        return 2
    try:
        RUN.mkdir(mode=0o700, exist_ok=resume)
        bulk.launch = launch
        bulk.confirm_wp = confirm_wp
        today = date.today()
        state = bulk.make_state(today, today)
        state['scan_complete'] = True
        item = {'id': POST_ID, 'url': POST_URL, 'hint': '', 'status': 'pending', 'reason': ''}
        state['items'][POST_ID] = item
        bulk.save_state(RUN, state)
        log('VK: запуск headless Chromium и загрузка поста')
        with legacy.sync_playwright() as playwright:
            context = launch(playwright, legacy)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto(POST_URL, wait_until='domcontentloaded', timeout=90000)
                page.wait_for_timeout(2000)
                data = legacy.snapshot_post(page, POST_URL, POST_ID)
                data['hashtags'] = bulk.canonical_tags(data['hashtags'])
                status, reason = bulk.classify(legacy, data, page, date(2000, 1, 1), date(2100, 1, 1))
                if status != 'ready':
                    raise RuntimeError('VK classification: ' + status + ' ' + reason)
                if data['hashtags'] != ['#ВолонтерскаяРота']:
                    raise RuntimeError('Unexpected tags; manual check required')
                log(f"VK: пост распознан, фото={len(data['photos'])}, видео={len(data['videos'])}")
                # Reuse only files obtained by this isolated run for the same VK media IDs.
                cached = []
                for photo in data['photos']:
                    matches = list((RUN / 'media').glob(f"photo_{int(photo['order']):02d}_{photo['media_id']}.*"))
                    if len(matches) != 1 or not matches[0].is_file() or matches[0].stat().st_size == 0:
                        cached = []
                        break
                    cached.append(matches[0])
                if cached and len(cached) == len(data['photos']):
                    for photo, path in zip(data['photos'], cached):
                        photo.update(download_status='downloaded', downloaded_file=str(path), downloaded_bytes=path.stat().st_size)
                    result = {'downloaded': len(cached), 'failed_or_unavailable': 0}
                    log('VK: использую файлы, ранее скачанные в этой тестовой папке')
                else:
                    result = legacy.download_photo_files(context, data['photos'], RUN / 'media')
                if result['failed_or_unavailable']:
                    log(f"Скачано фото={result['downloaded']}, недоступно={result['failed_or_unavailable']}")
                    raise RuntimeError('Не все фотографии скачаны')
                bulk.cached_photo_paths(data)
                item.update(status='ready', data=data, title=data['title'], published_at=data['published_at'])
                bulk.save_state(RUN, state)
                log(f"VK: скачано фото={result['downloaded']}; состояние сохранено")
            finally:
                context.close()
        log('WordPress: проверка дублей и перенос одного поста')
        code = bulk.do_import(legacy, RUN, state, today, today, 1)
        item = state['items'][POST_ID]
        log('Результат: ' + item.get('status', 'unknown'))
        if item.get('wp_url'):
            log('URL редактора: ' + item['wp_url'])
        log('Состояние: ' + str(RUN / 'state.json'))
        return code if item.get('status') in ('done', 'tag_review') else 2
    except Exception as exc:
        detail = str(exc).splitlines()[0] if str(exc) else ''
        if 'http' in detail.lower():
            detail = 'ошибка сети или страницы; подробности скрыты'
        log('ОСТАНОВКА: ' + type(exc).__name__ + ': ' + detail + '; проверьте состояние до повтора')
        return 2
    finally:
        lock.close()


if __name__ == '__main__':
    sys.exit(main())
