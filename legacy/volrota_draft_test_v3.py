#!/usr/bin/env python3
# Тест WordPress: одна запись, только черновик. Не публикует.
from pathlib import Path
from urllib.parse import urlparse, urlencode
from html import escape
import re
import sys

from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

BASE = Path(__file__).resolve().parent.parent
SITE = 'https://volrota.ru'
MARK = 'ТЕСТ VOLROTA 22522'
TITLE = ('[' + MARK + ' — НЕ ПУБЛИКОВАТЬ] '
         'Активисты «Волонтерской Роты» и «Молодой Гвардии» Санкт-Петербурга '
         'развернули гигантский Государственный флаг России в центре города')
BODY = ('Напротив Законодательного собрания добровольцы развернули большой российский флаг. '
        'Акция состоялась в рамках закрытия IV Санкт-Петербургского межрегионального форума '
        'Всемирного русского народного собора «Российское образование как фундамент единства народа».')
TAGS = ['#ВолонтерскаяРота', '#СанктПетербург']
CATEGORY = 'Новости Движения'
DATE = {'mm': '11', 'jj': '01', 'aa': '2026', 'hh': '13', 'mn': '01'}


def require_admin(page):
    url = urlparse(page.url)
    if url.scheme != 'https' or url.hostname != 'volrota.ru' or not (url.path == '/wp-admin' or url.path.startswith('/wp-admin/')):
        raise RuntimeError('Не открыт авторизованный wp-admin на volrota.ru.')


def find_admin_page(context):
    # Проверяем все открытые вкладки, а не только исходную страницу входа.
    for candidate in reversed(context.pages):
        if candidate.is_closed():
            continue
        try:
            require_admin(candidate)
            if candidate.locator('#wpadminbar').count() == 1:
                return candidate
        except Exception:
            continue
    return None


def one_visible(page, selector):
    loc = page.locator(selector)
    visible = [loc.nth(i) for i in range(loc.count()) if loc.nth(i).is_visible()]
    if len(visible) != 1:
        raise RuntimeError(f'Ожидался один видимый элемент {selector}, найдено {len(visible)}. Сохранение отменено.')
    return visible[0]


def main():
    profile = BASE / 'browser-profile'
    if not profile.is_dir():
        raise RuntimeError('Не найдена папка browser-profile рядом с программой.')
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(str(profile), headless=False)
        page = None
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.set_default_timeout(12000)
            page.goto(SITE + '/wp-admin/edit.php', wait_until='domcontentloaded', timeout=90000)
            print('Открылся WordPress. Проверьте адрес volrota.ru.')
            print('При необходимости откройте панель редактора в этом же браузере.')
            print('Вводите пароль только после согласования с администратором и при отсутствии предупреждений безопасности.')
            print('Пароли в чат не отправляйте. Для отмены введите НЕТ.')
            while True:
                if input('Когда видите список записей или панель редактора, введите ДА: ').strip().upper() not in ('ДА', 'DA'):
                    print('Тест отменён до создания записи.')
                    return
                selected = find_admin_page(context)
                if selected is None:
                    # Сессия могла обновиться в другой вкладке. Проверяем её свежей навигацией.
                    page = context.new_page()
                    page.set_default_timeout(12000)
                    page.goto(SITE + '/wp-admin/edit.php', wait_until='domcontentloaded', timeout=90000)
                    selected = find_admin_page(context)
                if selected is not None:
                    page = selected
                    page.set_default_timeout(12000)
                    page.bring_to_front()
                    print('Найдена вкладка редактора WordPress. Продолжаем.')
                    break
                print('Авторизованная панель пока не найдена. Браузер остаётся открытым.')
                print('Если уже видите список записей, убедитесь, что он открыт именно в Google Chrome for Testing.')
            require_admin(page)
            page.locator('#wpadminbar').wait_for(state='attached')
            query = urlencode({'s': MARK, 'post_type': 'post', 'post_status': 'all'})
            page.goto(SITE + '/wp-admin/edit.php?' + query, wait_until='domcontentloaded', timeout=90000)
            require_admin(page)
            page.locator('#the-list').wait_for(state='attached')
            if page.locator('#post-search-input').count() != 1 or page.locator('#post-search-input').input_value() != MARK:
                raise RuntimeError('Не удалось подтвердить поиск дубликатов. Остановка.')
            for title in page.locator('#the-list a.row-title').all_text_contents():
                if MARK in title:
                    print('Тестовый черновик с таким названием уже существует. Новая запись не создана.')
                    input('Нажмите Enter для завершения: ')
                    return
            page.goto(SITE + '/wp-admin/post-new.php', wait_until='domcontentloaded', timeout=90000)
            require_admin(page)
            page.locator('#title').wait_for(state='visible')
            # Не работаем с существующими или опубликованными записями.
            if urlparse(page.url).path != '/wp-admin/post-new.php':
                raise RuntimeError('Это не страница новой записи. Остановка.')
            status = page.locator('#original_post_status')
            if status.count() != 1 or status.input_value() not in ('auto-draft', 'draft'):
                raise RuntimeError('Статус новой записи не подтверждён. Остановка.')
            one_visible(page, '#title').fill(TITLE)
            if not page.locator('textarea#content').is_visible():
                one_visible(page, '#content-html').click()
            one_visible(page, 'textarea#content').fill('<p>' + escape(BODY) + '</p>')
            # Рубрика: выбираем только существующую, новую не создаём.
            labels = page.locator('#categorychecklist label').filter(has_text=re.compile(r'^\s*Новости Движения\s*$'))
            if labels.count() != 1:
                raise RuntimeError('Не найдена единственная рубрика «Новости Движения». Остановка.')
            cat = labels.locator('input[type=checkbox]')
            cat.check()
            # Не меняем другие рубрики глобально, только выбор в новой записи.
            for cb in page.locator('#categorychecklist input[type=checkbox]:checked').all():
                if cb.get_attribute('value') != cat.get_attribute('value'):
                    cb.uncheck()
            # Метки могут быть созданы WordPress при сохранении; это часть заполнения записи.
            one_visible(page, '#new-tag-post_tag').fill(', '.join(TAGS))
            one_visible(page, '#tagsdiv-post_tag .tagadd').click()
            date_filled = False
            try:
                one_visible(page, '#submitdiv .edit-timestamp').click()
                for key, value in DATE.items():
                    field = one_visible(page, '#timestampdiv #' + key)
                    if key == 'mm':
                        field.select_option(value)
                    else:
                        field.fill(value)
                one_visible(page, '#timestampdiv .save-timestamp').click()
                date_filled = True
            except (RuntimeError, PWTimeout) as exc:
                print('Дата не подтверждена в интерфейсе. При необходимости поправьте её в черновике.')
            print('\nЗаполнена тестовая запись. Видео и обложка не добавляются в этом тесте.')
            print('Дата введена:', '01.11.2026 13:01 (время сайта)' if date_filled else 'нет')
            print('Проверьте открывшийся редактор. НЕ нажимайте «Опубликовать».')
            answer = input('Для сохранения только в черновик введите ДА и нажмите Enter: ').strip().upper()
            if answer not in ('ДА', 'DA'):
                print('Явное сохранение отменено. WordPress мог создать автосохранение.')
                return
            require_admin(page)
            if page.locator('#original_post_status').input_value() not in ('auto-draft', 'draft'):
                raise RuntimeError('Статус изменился. Остановка.')
            if page.locator('#title').input_value() != TITLE:
                raise RuntimeError('Заголовок изменился. Остановка.')
            save = one_visible(page, '#save-post')
            # Не нажимаем #publish ни при каких обстоятельствах.
            save.click()
            page.wait_for_url(re.compile(r'^https://volrota\.ru/wp-admin/post\.php(?:\?|$)'), timeout=30000)
            require_admin(page)
            page.locator('#original_post_status').wait_for(state='attached')
            # Проверка после загрузки страницы сохранённой записи.
            page.wait_for_function("document.querySelector('#original_post_status')?.value === 'draft'", timeout=15000)
            if page.locator('#title').input_value() != TITLE:
                raise RuntimeError('После сохранения заголовок не совпадает. Проверьте записи вручную.')
            print('\nУСПЕХ: WordPress подтвердил статус draft (черновик).')
            print('Дата публикации в черновике требует визуальной проверки.')
            print('Ничего не опубликовано. Ссылку на закрытый редактор пересылать не требуется.')
            input('Нажмите Enter для закрытия браузера: ')
        except Exception as exc:
            print('Остановка:', str(exc).splitlines()[0])
            try:
                current = urlparse(page.url if page is not None else '')
                print('Текущая страница:', current.scheme + '://' + (current.hostname or '') + current.path)
                input('Браузер оставлен открытым для проверки. Нажмите Enter для выхода: ')
            except (Exception, KeyboardInterrupt):
                pass
            raise
        finally:
            context.close()


if __name__ == '__main__':
    try:
        main()
    except KeyboardInterrupt:
        print('\nТест остановлен. При необходимости проверьте список черновиков на сайте.')
    except Exception as exc:
        print('\nТест остановлен:', str(exc).splitlines()[0])
        print('Не запускайте повторно до проверки списка черновиков. Не присылайте пароли или папку browser-profile.')
        sys.exit(1)
