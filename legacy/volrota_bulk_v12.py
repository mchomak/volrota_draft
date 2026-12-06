#!/usr/bin/env python3
"""Массовый импорт VK -> WordPress V12. Требует неизменённый volrota_vk_to_wp_v6_4.py.
По умолчанию ничего не записывает в WordPress: явные команды scan/extract/import.
"""
from __future__ import annotations
import argparse
import csv
import os
import contextlib
if os.name == "nt":
    import msvcrt
else:
    import fcntl
import json
import re
import sys
import time
import traceback
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
from urllib.parse import urlparse, urlencode, parse_qs, urljoin
from html import unescape
from collections import Counter
import unicodedata

BASE = Path(__file__).resolve().parents[1]
OWNER = '-158520732'
COMMUNITY = 'https://vk.ru/volrota'
DEFAULT_START = '2026-01-15'
DEFAULT_END = '2026-10-27'
VERSION = 12

# Only own wall permalinks that look like the date of a post. No guessed IDs.
SCAN_JS = r'''owner => {
  const out = [];
  for (const a of document.querySelectorAll('a[href]')) {
    if (!a.getClientRects().length) continue;
    let u; try {u = new URL(a.getAttribute('href'), location.href);} catch (_) {continue;}
    if (!['vk.ru','vk.com','www.vk.ru','www.vk.com'].includes(u.hostname)) continue;
    let raw = u.searchParams.get('w') || u.pathname.replace(/^\//,'');
    const m = raw.match(/^wall(-?\d+)_(\d+)\/?$/);
    if (!m || m[1] !== owner) continue;
    const label = (a.innerText || '').trim().replace(/\s+/g,' ');
    const testid = a.getAttribute('data-testid') || '';
    const dateish = /^(?:\d{1,2}\s+(?:янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек)[а-яё]*|\d+\s*(?:мин|ч|д|сек|нед)|сегодня|вчера|только что)/i;
    if (!/post_date/i.test(testid) && !(label.length < 65 && dateish.test(label))) continue;
    out.push({id:m[1]+'_'+m[2], label, title:a.getAttribute('title')||'', aria:a.getAttribute('aria-label')||''});
  }
  // IDs from actual post containers are useful even when their date is hidden.
  for (const el of document.querySelectorAll('[data-testid="post"][data-post-id]')) {
    const id = el.getAttribute('data-post-id');
    if (el.getClientRects().length && new RegExp('^'+owner+'_\\d+$').test(id)) out.push({id,label:'',title:'',aria:''});
  }
  return out;
}'''
VIDEO_JS = r'''root => {
  const sel = 'video,iframe,[data-video],[data-clip],[data-testid*="video" i],[data-testid*="clip" i],a[href*="/video"],a[href*="/clip"],a[href*="w=video"],a[href*="z=video"],a[href*="w=clip"],a[href*="z=clip"],[aria-label*="видео" i],[aria-label*="клип" i]';
  return [...root.querySelectorAll(sel)].map(e => {
    const nodes = [e, ...e.querySelectorAll('[href],[data-video],[data-clip],[src]')];
    const values = nodes.flatMap(n => ['href','data-video','data-clip','src'].map(k => n.getAttribute(k)).filter(Boolean));
    const own = [...e.attributes].map(a => a.name + '=' + a.value).join(' ');
    return {values, clip: /clip|\u043a\u043b\u0438\u043f/i.test(own) || values.some(v => /(?:^|[/?=&])clip-?\d/i.test(v))};
  });
}'''
MONTHS = {'янв':1,'фев':2,'мар':3,'апр':4,'май':5,'мая':5,'июн':6,'июл':7,'авг':8,'сен':9,'окт':10,'ноя':11,'дек':12}
DAY_RE = re.compile(r'^\s*(\d{1,2})\s+(янв\w*|фев\w*|мар\w*|апр\w*|май|мая|июн\w*|июл\w*|авг\w*|сен\w*|окт\w*|ноя\w*|дек\w*)(?:\s+(\d{4})(?!\d))?(?:\s|,|\.|$)', re.I)


def hint_date(label: str, today: date) -> date | None:
    s = ' '.join((label or '').lower().replace('\xa0',' ').split())
    if s.startswith('сегодня') or s == 'только что': return today
    if s.startswith('вчера'): return today - timedelta(days=1)
    # Relative times are intentionally not used for excluding posts near boundaries.
    m = DAY_RE.match(s)
    if not m: return None
    day, month, year = m.groups()
    for y in ([int(year)] if year else [today.year, today.year-1]):
        try: d = date(y, MONTHS[month[:3]], int(day))
        except (ValueError, KeyError): continue
        if year or d <= today: return d
    return None


def in_period(d: date, start: date, end: date) -> bool:
    return start <= d <= end


def atomic_json(path: Path, obj: dict) -> None:
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding='utf-8')
    tmp.replace(path)


def save_state(folder: Path, state: dict) -> None:
    atomic_json(folder/'state.json', state)
    dest = folder/'report.csv'
    tmp = dest.with_suffix('.tmp')
    with tmp.open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f, delimiter=';')
        w.writerow(['ID','Ссылка','Дата в ленте','Точная дата','Заголовок','Статус','Причина','WordPress'])
        for item in state['items'].values():
            w.writerow([item.get(k,'') for k in ('id','url','hint','published_at','title','status','reason','wp_url')])
    tmp.replace(dest)


def make_state(start: date, end: date) -> dict:
    return {'version':VERSION,'owner':OWNER,'start':str(start),'end':str(end),'scan_complete':False,'items':{}}


def add_rows(state: dict, rows: list[dict], today: date, start: date, end: date) -> list[date | None]:
    observed = {}
    for row in rows:
        pid = row['id']
        if not re.fullmatch(re.escape(OWNER)+r'_\d+',pid): continue
        dates = {d for k in ('title','aria','label') if (d:=hint_date(row.get(k,''),today)) is not None}
        d = next(iter(dates)) if len(dates)==1 else None
        if pid not in observed or d is not None: observed[pid] = d
    new_dates = []
    for pid,d in observed.items():
        items = state['items']
        if pid not in items:
            new_dates.append(d)
            items[pid] = {'id':pid,'url':'https://vk.ru/wall'+pid,'hint':str(d) if d else '', 'status':'pending','reason':''}
        elif d and items[pid]['status'] in {'pending','outside_hint'}:
            old = items[pid].get('hint','')
            if old and old != str(d):
                items[pid]['hint'] = ''
                items[pid]['hint_conflict'] = True
            elif not items[pid].get('hint_conflict'):
                items[pid]['hint'] = str(d)
        item = items[pid]
        if item['status'] in {'pending','outside_hint'}:
            # Keep two days of margin for date-label/time-zone inconsistencies.
            h = date.fromisoformat(item['hint']) if item.get('hint') else None
            outside = h and (h < start-timedelta(days=2) or h > end+timedelta(days=2))
            item['status'] = 'outside_hint' if outside else 'pending'
            item['reason'] = 'Дата в ленте далеко за пределами периода' if outside else ''
    return new_dates


def launch(p, v):
    profile = BASE/'browser-profile'
    profile.mkdir(parents=True, exist_ok=True)
    context = p.chromium.launch_persistent_context(str(profile), headless=False, args=['--autoplay-policy=user-gesture-required'], viewport={'width':1440,'height':1000})
    context.set_default_timeout(15000)
    return context


def setup_browser(v):
    with v.sync_playwright() as p:
        context = launch(p, v)
        try:
            page = context.new_page()
            page.goto(COMMUNITY, wait_until='domcontentloaded', timeout=90000)
            input('Войдите в VK в открытом браузере, затем нажмите Enter здесь: ')
            if confirm_wp(v, context, context.new_page()) is None:
                return 1
            print('WordPress открыт. Профиль браузера сохранён.')
            return 0
        finally:
            context.close()


def scan(v, folder, state, start, end, max_steps):
    today = datetime.now(timezone(timedelta(hours=3))).date()
    state['scan_complete'] = False
    state['scan_stop'] = 'running'
    save_state(folder,state)
    # A new scan traverses from the top; existing status records remain intact.
    traversal = make_state(start,end)
    idle = 0
    with v.sync_playwright() as p:
        context = launch(p,v)
        try:
            page = context.new_page()
            page.route('**/*',v.block_media_request)
            page.goto(COMMUNITY,wait_until='domcontentloaded',timeout=90000)
            page.wait_for_timeout(5000)
            for i in range(1,max_steps+1):
                if urlparse(page.url).hostname not in {'vk.ru','vk.com','www.vk.ru','www.vk.com'}:
                    raise RuntimeError('Открылась не страница ВК.')
                rows = page.evaluate(SCAN_JS,OWNER)
                fresh = add_rows(traversal,rows,today,start,end)
                add_rows(state,rows,today,start,end)
                tail = [date.fromisoformat(i["hint"]) if i.get("hint") else None for i in list(traversal["items"].values())[-24:]]
                if fresh:
                    idle = 0
                    save_state(folder,state)
                    known = [str(d) for d in tail if d]
                    print(f'Шаг {i}: ссылок {len(traversal["items"])}; последние даты: {", ".join(known[-3:]) or "не определены"}',flush=True)
                else:
                    idle += 1
                # Several older posts, not just one pinned/out-of-order entry.
                if len(tail)>=16 and all(d is not None and d < start-timedelta(days=2) for d in tail[-16:]):
                    state['scan_complete'] = True
                    state['scan_stop'] = 'older_boundary_observed'
                    break
                if idle >= 20:
                    state['scan_stop'] = 'no_new_links'
                    break
                page.mouse.move(950,750)
                page.mouse.wheel(0,820)
                page.wait_for_timeout(1400 if idle<4 else 3000)
            else:
                state['scan_stop'] = 'step_limit'
        finally:
            save_state(folder,state)
            context.close()
    print_summary(folder,state)
    if not state['scan_complete']:
        print('Нижняя граница не подтверждена. Импорт заблокирован. Проверьте отчёт; при необходимости повторите scan с большим --max-steps.')
        return 2
    print('Найдены публикации старше начала периода. Сбор завершён по эвристике ленты; полнота зависит от выдачи ВК.')
    return 0


def video_markers_match(markers, videos):
    ids = {f"{v.get('owner_id')}_{v.get('media_id')}" for v in videos if isinstance(v, dict) and isinstance(v.get('owner_id'), int) and isinstance(v.get('media_id'), int)}
    for marker in markers:
        if not isinstance(marker, dict) or marker.get('clip') or not isinstance(marker.get('values'), list):
            return False
        values = marker['values']
        if not any(isinstance(value, str) and any(re.search(r'(?<!\d)' + re.escape(id_) + r'(?!\d)', value) for id_ in ids) for value in values):
            return False
    return True


def classify(v, data, page, start, end):
    d = datetime.fromisoformat(data['published_at']).date()
    if not in_period(d,start,end): return ('outside','Точная дата вне периода')
    root = page.locator('[data-volrota-selected-root="'+data['post_id']+'"]')
    if root.count()!=1: raise RuntimeError('Контейнер публикации утрачен перед проверкой видео.')
    markers = root.evaluate(VIDEO_JS)
    if not video_markers_match(markers, data.get('videos', [])): return ('review', 'Unrecognized or ambiguous video/clip')
    verify_video_embeds(v.compose_post_html(data, ''), data)
    reasons = v.should_skip_post(data)
    if v.GREETING_RE.search(re.sub(r'^\W+', '', data.get('title',''))) and not any('поздравительную' in r for r in reasons):
        reasons.append('похоже на поздравительную публикацию')
    if reasons: return ('skipped_editorial','; '.join(reasons))
    # An unrecognized carousel must not be imported as a text-only post.
    text = root.inner_text()
    totals = [int(x) for x in re.findall(r'(?m)^\s*\d{1,3}\s*/\s*(\d{1,3})\s*$',text)]
    if totals and max(totals)>len(data.get('photos',[])):
        return ('review','Счётчик вложений больше числа найденных фотографий')
    if not data.get('photos') and root.locator('[data-photo],a[href*="photo-"],a[href*="z=photo"]').count():
        return ('review','Есть признаки фото, но фото не распознаны')
    return ('ready','')


def confirm_wp(v, context, page):
    page.goto(v.SITE+'/wp-admin/edit.php',wait_until='domcontentloaded',timeout=90000)
    try:
        v.require_admin(page)
        page.locator('#wpadminbar').wait_for(state='attached',timeout=5000)
        return page
    except Exception:
        return v.wait_for_wordpress_authorization(context,page)


def check_saved_date(page, published_at):
    d = datetime.fromisoformat(published_at)
    expected = {'aa':d.year,'mm':d.month,'jj':d.day,'hh':d.hour,'mn':d.minute}
    for k,n in expected.items():
        if int(page.locator('#timestampdiv #'+k).input_value()) != n:
            raise RuntimeError('Дата сохранённого черновика отличается от ВК: '+k)


def reliable_text_mode(page):
    """Use the real Classic Editor switch, never unhide the field artificially."""
    page.bring_to_front()
    field = page.locator('textarea#content')
    field.wait_for(state='attached', timeout=30000)
    if field.is_visible():
        return field
    # The tab may be rendered before WordPress has loaded its event handlers.
    page.wait_for_function("""() => typeof window.switchEditors?.go === 'function' &&
        document.readyState === 'complete'""", timeout=45000)
    tab = page.locator('#content-html')
    tab.wait_for(state='visible', timeout=15000)
    for attempt in range(3):
        if field.is_visible():
            return field
        print(f'editor.text_mode: попытка {attempt+1}/3', flush=True)
        try:
            if attempt == 0:
                tab.click(timeout=10000)
            else:
                # Invoke the same WordPress handler as its Text tab.
                page.evaluate("() => window.switchEditors.go('content', 'html')")
            field.wait_for(state='visible', timeout=10000)
            return field
        except Exception as exc:
            print('editor.text_mode: '+str(exc).splitlines()[0], flush=True)
    raise RuntimeError('Текстовый режим Classic Editor не открылся после 3 попыток')


def canonical_tags(tags):
    """Only the confirmed organization alias; do not silently change other tags."""
    result = {}
    for tag in tags:
        if tag.casefold() in ('#волонтёрскаярота', '#волонтерскаярота'):
            tag = '#ВолонтерскаяРота'
        result.setdefault(tag.casefold(), tag)
    return list(result.values())



def tag_variant_key(tag):
    # Compare labels only, not WordPress slugs or global tag names.
    key = unicodedata.normalize('NFC', tag).strip().removeprefix('#').casefold().replace('ё', 'е')
    # Explicit alias observed in the actual WordPress draft; do not strip soft signs globally.
    aliases = {
        'росмолодеж': 'росмолодежь',
        'росмолодежгранты': 'росмолодежьгранты',
    }
    return aliases.get(key, key)


def tag_variant_differences(expected, actual):
    """One-to-one tag label differences: #, capitalization, е/ё and explicit observed alias only.
    Return None on missing/extra/ambiguous labels; no global mutations.
    """
    if not isinstance(actual, list) or not all(isinstance(t, str) for t in actual):
        return None
    if Counter(expected) == Counter(actual):
        return []
    if len(expected) != len(actual):
        return None
    if any(not t or not tag_variant_key(t) for t in [*expected, *actual]):
        return None
    expected_keys = Counter(map(tag_variant_key, expected))
    actual_keys = Counter(map(tag_variant_key, actual))
    if expected_keys != actual_keys:
        return None
    # Do not guess which term corresponds to which if normalization collides.
    actual_by_key = {}
    for t in actual:
        actual_by_key.setdefault(tag_variant_key(t), []).append(t)
    pairs = []
    for t in expected:
        key = tag_variant_key(t)
        candidates = actual_by_key[key]
        if expected_keys[key] > 1:
            if Counter(x for x in expected if tag_variant_key(x)==key) != Counter(candidates):
                return None
            continue
        if candidates[0] != t:
            pairs.append((t,candidates[0]))
    return pairs


def tag_review_reason(pairs):
    return 'Черновик проверен; расхождения меток WordPress: ' + ', '.join(a+' → '+b for a,b in pairs) + '. Проверить перед публикацией.'


def verify_tags_after_save(v, page, tags, stage, strict_verify=None, *, allow_review=False):
    # Compare one DOM snapshot directly, not the exception text of the old strict verifier.
    # Wait for the Classic Editor tag checklist to finish initializing.
    expected = v.normalize_tags(' '.join(tags))
    actual = None
    recent = []
    for attempt in range(41):
        actual = page.evaluate(v.READ_POST_TAGS_JS)
        # A missing checklist (null), malformed rows or unstable reads remain
        # errors: do not confuse failure to inspect WordPress with real tags.
        valid = isinstance(actual, list) and all(isinstance(t, str) and t.strip() for t in actual)
        recent.append(Counter(actual) if valid else None)
        recent = recent[-3:]
        pairs = tag_variant_differences(expected, actual)
        if pairs is not None:
            if pairs:
                print('ПРОВЕРКА МЕТОК ('+stage+'): '+', '.join(a+' → '+b for a,b in pairs), flush=True)
            return pairs
        if attempt < 40:
            page.wait_for_timeout(250)
    if allow_review and len(recent) == 3 and recent[0] is not None and recent[0] == recent[1] == recent[2]:
        # Preserve EXACT labels. Unknown variants, absent or extra terms are
        # editorial review items, not evidence that the draft is fully correct.
        # Never change shared terms or silently classify them as equivalent.
        missing_exact = list((Counter(expected) - Counter(actual)).elements())
        extra_exact = list((Counter(actual) - Counter(expected)).elements())
        pairs = [(t, '[нет точной метки в WordPress]') for t in missing_exact]
        pairs += [('[лишняя или изменённая метка WordPress]', t) for t in extra_exact]
        if pairs:
            print('ПРОВЕРКА МЕТОК ('+stage+'): исходные='+repr(expected)+'; сохранённые='+repr(actual)+'; требуется ручная проверка.', flush=True)
            return pairs
    expected_keys = Counter(map(tag_variant_key, expected))
    actual_keys = Counter(map(tag_variant_key, actual)) if isinstance(actual, list) and all(isinstance(t, str) for t in actual) else Counter()
    missing = list((expected_keys - actual_keys).elements())
    extra = list((actual_keys - expected_keys).elements())
    raise RuntimeError(f'Метки не совпали ({stage}). Ожидалось: {expected!r}; в редакторе: {actual!r}. Отсутствующие, лишние или неоднозначные метки; проверьте черновик. После нормализации не хватает: {missing!r}; лишние: {extra!r}.')


def normalized_body(html):
    html = re.sub(r'<iframe\b[^>]*>.*?</iframe\s*>', '', html, flags=re.I | re.S)
    html = re.sub(r'<!--.*?-->', '', html, flags=re.S)
    html = re.sub(r'\[gallery[^\]]*\]', '', html)
    html = re.sub(r'<[^>]+>', ' ', html)
    return ' '.join(unescape(html).split())


def checked_editor_url(url):
    p = urlparse(url)
    q = parse_qs(p.query)
    if (p.scheme != 'https' or p.netloc != 'volrota.ru' or p.path != '/wp-admin/post.php'
            or q.get('action') != ['edit'] or len(q.get('post', [])) != 1
            or not re.fullmatch(r'[1-9][0-9]*', q['post'][0])):
        raise RuntimeError('Нужна ссылка на редактор volrota.ru/wp-admin/post.php?post=...&action=edit')
    return 'https://volrota.ru/wp-admin/post.php?' + urlencode({'post':q['post'][0], 'action':'edit'})


def new_draft_editor_url(v, page):
    v.require_admin(page)
    if urlparse(page.url).path != '/wp-admin/post-new.php':
        raise RuntimeError('Открыта не страница создания записи')
    status = page.locator('#original_post_status')
    post_id = page.locator('input#post_ID')
    if status.count() != 1 or status.input_value() not in ('auto-draft', 'draft'):
        raise RuntimeError('Статус новой записи не подтверждён')
    if post_id.count() != 1 or not re.fullmatch(r'[1-9][0-9]*', post_id.input_value()):
        raise RuntimeError('Не удалось получить ID новой записи; сохранение заблокировано')
    return checked_editor_url(v.SITE+'/wp-admin/post.php?'+urlencode({'post':post_id.input_value(),'action':'edit'}))


def save_draft_once(v, page, title, final_html, data, target):
    """One submit only; the caller must independently verify the persisted draft."""
    if new_draft_editor_url(v,page) != target:
        raise RuntimeError('ID записи изменился до сохранения')
    if v.one_visible(page,'#title').input_value() != title:
        raise RuntimeError('Заголовок в редакторе не совпадает с исходным')
    textarea = v.switch_to_text_mode(page)
    textarea.fill(final_html)
    if textarea.input_value() != final_html:
        raise RuntimeError('HTML до сохранения не совпадает с подготовленным')
    verify_video_embeds(final_html, data)
    if data.get('photos') and '[gallery' not in final_html:
        raise RuntimeError('Перед сохранением отсутствует галерея')
    v.verify_post_tags(page,data.get('hashtags',[]),'перед сохранением')
    save_button = v.one_visible(page,'#save-post')
    try:
        # Never click #publish. Never repeat this click, even after a timeout.
        save_button.click(timeout=90000)
    except v.PWTimeout as exc:
        msg = str(exc)
        if 'click action done' not in msg or 'waiting for scheduled navigations' not in msg:
            raise
        print('Сохранить нажато; WordPress задерживает ответ. Повторного нажатия не будет.',flush=True)
    try:
        page.wait_for_url(lambda url: _same_editor(url,target),wait_until='domcontentloaded',timeout=90000)
    except v.PWTimeout:
        print('Переход не подтверждён; проверяем сохранённую запись по заранее записанному ID. Новая запись не создаётся.',flush=True)
    return target


def _same_editor(url,target):
    try: return checked_editor_url(str(url)) == target
    except RuntimeError: return False


def title_key(value):
    return ' '.join(value.split())


def search_terms(data):
    # WP sometimes fails on long titles; the numeric suffix can be found in the
    # source marker in post_content. Exact title AND source marker are verified later.
    return list(dict.fromkeys([data['post_id'].rsplit('_', 1)[-1], data['title'],
                              ' '.join(data['title'].split()[:4])]))


DUPLICATE_SNAPSHOT_JS = """() => {
          const search = document.querySelector('#post-search-input');
          const nav = document.querySelector('.tablenav.top .tablenav-pages');
          const current = nav?.querySelector('.current-page');
          const total = nav?.querySelector('.total-pages');
          const next = nav?.querySelector('a.next-page');
          return {search: search?.value ?? null,
            titles: [...document.querySelectorAll('#the-list a.row-title')].map(a => a.textContent),
            current: current?.value ?? null, total: total?.textContent?.trim() ?? null,
            next: next?.getAttribute('href') ?? null,
            no_items: !!document.querySelector('#the-list tr.no-items')};
        }"""


class DuplicateTitle(RuntimeError):
    pass


def check_duplicate_title(v, page, title):
    """Search every results page; any unverifiable pagination blocks writing."""
    query = {'s': title, 'post_type': 'post', 'post_status': 'all'}
    url = v.SITE + '/wp-admin/edit.php?' + urlencode(query)
    expected_page, expected_total = 1, None
    visited = set()
    while True:
        if url in visited: raise RuntimeError('Duplicate search pagination loop')
        visited.add(url)
        page.goto(url, wait_until='domcontentloaded', timeout=90000)
        v.require_admin(page)
        page.locator('#the-list').wait_for(state='attached', timeout=20000)
        snapshot = page.evaluate(DUPLICATE_SNAPSHOT_JS)
        actual = urlparse(page.url)
        params = parse_qs(actual.query, keep_blank_values=True)
        if (actual.scheme != 'https' or actual.netloc != urlparse(v.SITE).netloc or actual.path != '/wp-admin/edit.php'
            or any(params.get(k) != [value] for k, value in query.items())
            or params.get('paged', ['1']) != [str(expected_page)] or snapshot.get('search') != title):
            raise RuntimeError('Duplicate search page could not be verified')
        titles = snapshot.get('titles')
        if not isinstance(titles, list) or not all(isinstance(t, str) for t in titles):
            raise RuntimeError('Duplicate search results could not be verified')
        if title.strip() in [t.strip() for t in titles]: raise DuplicateTitle('Exact title already exists')
        current, total, next_link = snapshot.get('current'), snapshot.get('total'), snapshot.get('next')
        if expected_page == 1 and current == '1' and total == '0' and not titles and snapshot.get('no_items') is True:
            return
        if current is None and total is None and next_link is None and expected_page == 1:
            return
        if not isinstance(current, str) or not current.isdigit() or not isinstance(total, str) or not total.isdigit():
            raise RuntimeError('Duplicate search pagination is incomplete')
        total = int(total)
        if int(current) != expected_page or total < expected_page or total < 1 or (expected_total is not None and total != expected_total):
            raise RuntimeError('Duplicate search pagination changed')
        expected_total = total
        if expected_page == total:
            if next_link: raise RuntimeError('Unexpected next page in duplicate search')
            return
        if not isinstance(next_link, str) or not next_link:
            raise RuntimeError('Missing next page in duplicate search')
        url = urljoin(page.url, next_link)
        next_url = urlparse(url); next_params = parse_qs(next_url.query, keep_blank_values=True)
        if (next_url.scheme != 'https' or next_url.netloc != urlparse(v.SITE).netloc or next_url.path != '/wp-admin/edit.php'
            or any(next_params.get(k) != [value] for k, value in query.items())
            or next_params.get('paged') != [str(expected_page + 1)]):
            raise RuntimeError('Invalid next page in duplicate search')
        expected_page += 1


def find_existing_editor(v, wp, data):
    for term in search_terms(data):
        matches = set()
        exhausted = False
        for number in range(1, 11):
            query = urlencode({'s':term, 'post_type':'post','post_status':'draft','paged':number})
            wp.goto(v.SITE+'/wp-admin/edit.php?'+query, wait_until='domcontentloaded', timeout=90000)
            v.require_admin(wp)
            wp.locator('#the-list').wait_for(state='attached',timeout=20000)
            if wp.locator('#post-search-input').input_value()!=term:
                raise RuntimeError('Не подтверждён поиск черновика')
            for a in wp.locator('#the-list a.row-title').all():
                if title_key(a.text_content() or '') == title_key(data['title']):
                    matches.add(checked_editor_url(a.evaluate('(el) => el.href')))
            next_link = wp.locator('.tablenav.top a.next-page')
            if next_link.count()==0 or not next_link.first.is_visible():
                exhausted = True
                break
        print(f'Поиск черновика: {term!r}; точных совпадений: {len(matches)}',flush=True)
        if len(matches)>1:
            raise RuntimeError('Найдено несколько черновиков. Укажите точную ссылку через --existing-url; запись не изменена.')
        if exhausted and len(matches)==1:
            return next(iter(matches))
    raise RuntimeError('Не найден однозначный черновик. Откройте его вручную по заголовку выше и укажите ссылку через --existing-url; запись не изменена.')


def verify_existing(v, wp, data, existing_url=None, strict_verify=None, expected_ids=None):
    """Open a candidate and verify it; never save or create a replacement."""
    print('Искомый заголовок: '+data['title'],flush=True)
    target = checked_editor_url(existing_url) if existing_url else find_existing_editor(v,wp,data)
    wp.goto(target,wait_until='load',timeout=90000)
    v.require_admin(wp)
    if checked_editor_url(wp.url)!=target:
        raise RuntimeError('Открылась другая запись WordPress')
    wp.locator('#title').wait_for(state='visible',timeout=20000)
    if wp.locator('#original_post_status').input_value()!='draft' or title_key(wp.locator('#title').input_value())!=title_key(data['title']):
        raise RuntimeError('Не подтверждён статус или заголовок черновика')
    html = reliable_text_mode(wp).input_value()
    if '<!-- volrota-vk-source:'+data['post_id']+' -->' not in html:
        raise RuntimeError('Не найдена метка источника в HTML черновика')
    if normalized_body(html)!=normalized_body(v.text_to_html(data.get('text',''))):
        raise RuntimeError('Текст сохранённого черновика отличается от ВК')
    verify_video_embeds(html, data)
    galleries = re.findall(r'\[gallery[^\]]*\]',html)
    ids=[]; cover=''
    if data['photos']:
        if len(galleries)!=1: raise RuntimeError('Не найдена единственная галерея')
        attrs=dict(re.findall(r'(\w+)="([^"]*)"',galleries[0]))
        ids=attrs.get('ids','').split(',')
        if len(ids)!=len(data['photos']) or len(set(ids))!=len(ids) or not all(i.isdigit() for i in ids):
            raise RuntimeError('Количество или ID фотографий не совпадают')
        if attrs.get('columns','3')!=str(v.choose_gallery_columns(len(ids))) or attrs.get('size')!='full' or attrs.get('link') not in (None,'post') or attrs.get('orderby')=='rand':
            raise RuntimeError('Настройки сохранённой галереи отличаются от эталона')
        cover=wp.locator('#_thumbnail_id').input_value()
        if cover!=ids[0]: raise RuntimeError('Обложка не совпадает с первым фото галереи')
    elif galleries: raise RuntimeError('Неожиданная галерея в черновике')
    if expected_ids is not None and ids != expected_ids:
        raise RuntimeError('Сохранённые ID или порядок фотографий отличаются от загруженных')
    pairs = verify_tags_after_save(v,wp,data['hashtags'],'проверка существующего черновика',strict_verify or v.verify_post_tags,allow_review=True)
    labels=wp.locator('#categorychecklist label').filter(has_text=re.compile(r'^\s*'+re.escape(v.DEFAULT_CATEGORY)+r'\s*$'))
    if labels.count()!=1 or not labels.locator('input[type="checkbox"]').is_checked() or wp.locator('#categorychecklist input[type="checkbox"]:checked').count()!=1:
        raise RuntimeError('Не совпадает рубрика')
    check_saved_date(wp,data['published_at'])
    return len(ids),cover,pairs


def recovery_item(state, retry_id, accept=False):
    uncertain = [i['id'] for i in state['items'].values() if i['status']=='wp_uncertain']
    if not uncertain:
        if retry_id:
            item = state['items'].get(retry_id)
            if accept and item and item.get('status')=='tag_review': return item
            raise RuntimeError('Нет незавершённой операции для повтора или проверки меток.')
        return None
    if not retry_id or uncertain != [retry_id]:
        raise RuntimeError('Есть незавершённая операция WordPress: '+', '.join(uncertain)+'; проверьте сайт. Для безопасности продолжение заблокировано.')
    item = state['items'][retry_id]
    if not item.get('title'): raise RuntimeError('Нет заголовка для проверки дубликата; повтор заблокирован.')
    return item


def auto_accept_id(state):
    ids = [i['id'] for i in state['items'].values() if i.get('status')=='wp_uncertain']
    if len(ids)!=1:
        raise RuntimeError('Автовосстановление требует ровно одну незавершённую операцию; найдено: '+str(len(ids))+' '+', '.join(ids)+'. Используйте status для проверки.')
    return ids[0]


def verify_video_embeds(html, data):
    from html.parser import HTMLParser
    class Frames(HTMLParser):
        def __init__(self):
            super().__init__()
            self.urls = []
            self.invalid = False
        def handle_starttag(self, tag, attrs):
            if tag == 'video': self.invalid = True
            if tag == 'iframe': self.urls.append(dict(attrs).get('src', ''))
    expected = [v.get('embed_url_candidate', '') for v in data.get('videos', [])]
    if any(not u or urlparse(u).scheme != 'https' or urlparse(u).hostname not in ('vk.com', 'vk.ru') or urlparse(u).path != '/video_ext.php' for u in expected):
        raise RuntimeError('Invalid or unsafe VK video URL')
    parser = Frames(); parser.feed(html)
    if parser.invalid or Counter(parser.urls) != Counter(expected):
        raise RuntimeError('Video embeds do not match VK source')


def cached_photo_paths(data):
    paths = []
    for photo in data.get('photos', []):
        if photo.get('download_status') != 'downloaded' or not photo.get('downloaded_file'):
            raise RuntimeError('Photo was not downloaded')
        path = Path(photo['downloaded_file'])
        if not path.is_file() or not path.stat().st_size:
            raise RuntimeError('Downloaded photo missing or empty: ' + str(path))
        paths.append(path)
    return paths


def require_extraction_complete(state):
    # Import only cached, ready items. Unread or unvisited posts remain reported.
    return None


def extract(v, folder, state, start, end, limit=0):
    if not state.get('scan_complete'):
        raise RuntimeError('Complete scan first')
    items = [i for i in state['items'].values() if i['status'] == 'pending']
    if not items: print_summary(folder, state); return 0
    with v.sync_playwright() as p:
        context = launch(p, v)
        try:
            page = context.new_page(); page.route('**/*', v.block_media_request)
            for item in items[:limit or None]:
                try:
                    page.goto(item['url'], wait_until='domcontentloaded', timeout=90000)
                    page.wait_for_timeout(5000)
                    data = v.snapshot_post(page, item['url'], item['id'])
                    item.update(published_at=data['published_at'], title=data['title'])
                    data['hashtags'] = canonical_tags(data['hashtags'])
                    if item.get('hint') and abs((datetime.fromisoformat(data['published_at']).date()-date.fromisoformat(item['hint'])).days)>1:
                        raise RuntimeError('Exact date differs from feed hint')
                    status, reason = classify(v, data, page, start, end)
                    if status == 'ready':
                        photos = data['photos']
                        result = v.download_photo_files(context, photos, BASE/'media'/item['id']) if photos else {'failed_or_unavailable': 0}
                        if result['failed_or_unavailable']: raise RuntimeError('Some photos failed to download')
                        cached_photo_paths(data)
                        item['data'] = data
                    item.update(status=status, reason=reason)
                except Exception as exc:
                    item.update(status='failed_vk', reason='VK: '+str(exc).splitlines()[0])
                    (folder/(item['id']+'_vk_traceback.txt')).write_text(traceback.format_exc(), encoding='utf-8')
                save_state(folder, state)
                print(item['id'], item['status'], item.get('reason', ''), flush=True)
        finally:
            save_state(folder, state); context.close()
    print_summary(folder, state)
    return 2 if any(i['status'] == 'pending' for i in state['items'].values()) else 0


def do_import(v, folder, state, start, end, limit, retry_id=None, accept_id=None, existing_url=None):
    require_extraction_complete(state)
    retry = recovery_item(state,retry_id or accept_id,accept=bool(accept_id))
    v.switch_to_text_mode = reliable_text_mode
    strict_verify = v.verify_post_tags
    save_tag_pairs = []
    def guarded_verify(page, tags, stage):
        # Exact input format is still checked by v.set_post_tags. Readable,
        # stable tag discrepancies are reviewable; no global terms are changed.
        # Independently verify the saved draft before assigning tag_review.
        if stage not in ('после добавления','до сохранения','перед сохранением','после сохранения черновика'):
            return strict_verify(page,tags,stage)
        pairs = verify_tags_after_save(v,page,tags,stage,strict_verify,allow_review=True)
        if stage == 'после сохранения черновика':
            save_tag_pairs[:] = pairs
    v.verify_post_tags = guarded_verify
    items = sorted((i for i in state['items'].values() if i['status']=='ready'),key=lambda i:(i.get('hint') or '9999',int(i['id'].split('_')[1])))
    if not items and retry is None: print_summary(folder,state); return 0
    completed = 0
    with v.sync_playwright() as p:
        context = launch(p,v)
        try:
            wp = None
            if retry is not None:
                wp = confirm_wp(v,context,context.new_page())
                if wp is None: return 0
                wp.bring_to_front()
                if accept_id:
                    # Confirm the existing record without creating or writing any WordPress post.
                    if not retry.get('published_at'):
                        raise RuntimeError('Нет ранее полученной точной даты; нужна ручная проверка')
                    data = retry.get('data')
                    if not data: raise RuntimeError('Missing cached VK data for verification')
                    wp.bring_to_front()
                    count,cover,pairs=verify_existing(v,wp,data,existing_url or retry.get('wp_url') or None,strict_verify,retry.get('expected_gallery_ids'))
                    retry.update(status='tag_review' if pairs else 'done',reason=tag_review_reason(pairs) if pairs else 'Существующий черновик проверен без повторной загрузки',wp_url=wp.url,photo_count=count,cover_id=cover)
                    save_state(folder,state)
                    print('Существующий черновик подтверждён; новый не создавался. '+('Метки требуют исправления; очередь разблокирована.' if pairs else 'Готово.'),flush=True)
                    print_summary(folder,state)
                    return 0
                # No reset until the exact-title search verifies absence.
                check_duplicate_title(v,wp,retry['title'])
                retry.update(status='ready',reason='Повтор после ручной проверки WordPress')
                retry.pop('wp_url',None); retry.pop('expected_gallery_ids',None)
                save_state(folder,state)
                items.insert(0,retry)
                print('Повтор разрешён: совпадений заголовка в списке записей нет.',flush=True)
            for n,item in enumerate(items,1):
                if limit and completed>=limit: break
                print(f'\n[{n}/{len(items)}] {item["url"]}',flush=True)
                try:
                    data = item['data']
                    paths = cached_photo_paths(data)
                    verify_video_embeds(v.compose_post_html(data, ''), data)
                except Exception as exc:
                    item.update(status='review',reason='VK: '+str(exc).splitlines()[0]); save_state(folder,state); print(item['reason'],flush=True); continue
                if wp is None:
                    wp = confirm_wp(v,context,context.new_page())
                    if wp is None: print('Импорт отменён.'); return 0
                try:
                    wp.bring_to_front()
                    check_duplicate_title(v,wp,data['title'])
                except DuplicateTitle:
                    item.update(status='duplicate',reason='Запись с таким заголовком уже существует'); save_state(folder,state); print(item['reason']); continue
                except Exception as exc:
                    print('Ошибка проверки дубликата; импорт остановлен:',exc); return 2
                # Persist BEFORE any editor-side activity. Even an interrupted process must not retry blindly.
                item.update(status='wp_uncertain',reason='Начат перенос; необходимо подтверждение сохранения')
                save_state(folder,state)
                try:
                    wp.bring_to_front()
                    wp.goto(v.SITE+'/wp-admin/post-new.php',wait_until='load',timeout=90000)
                    v.require_admin(wp)
                    wp.locator('#title').wait_for(state='visible',timeout=20000)
                    if urlparse(wp.url).path!='/wp-admin/post-new.php' or wp.locator('#original_post_status').input_value() not in ('auto-draft','draft'):
                        raise RuntimeError('Не подтверждён новый черновик')
                    # Persist the allocated WordPress ID before title/autosave or media upload.
                    item['wp_url'] = new_draft_editor_url(v,wp)
                    save_state(folder,state)
                    # Verify that the editor is functional before title autosave can create an incomplete draft.
                    v.switch_to_text_mode(wp)
                    v.one_visible(wp,'#title').fill(data['title'])
                    shortcode = ''; ids = []; cover = ''
                    if paths:
                        shortcode,ids,columns = v.upload_and_insert_gallery(wp,paths,log=lambda event,**kwargs: print(event, json.dumps(kwargs,ensure_ascii=False,default=str),flush=True))
                        if len(ids)!=len(paths): raise RuntimeError('Не совпало количество фото в галерее')
                        cover = v.set_featured_image(wp,ids[0])
                    html = v.compose_post_html(data,shortcode)
                    v.switch_to_text_mode(wp).fill(html)
                    v.set_post_category(wp,v.DEFAULT_CATEGORY)
                    v.set_post_tags(wp,data['hashtags'])
                    v.set_post_date(wp,data['published_at'])
                    # Verify exact video URLs before saving and again from the reopened draft.
                    verify_video_embeds(html, data)
                    save_tag_pairs.clear()
                    item['expected_gallery_ids'] = list(ids)
                    save_state(folder,state)
                    target = save_draft_once(v,wp,data['title'],html,data,item['wp_url'])
                    # Never infer success from a click or an autosave. Reopen the exact
                    # record and verify status, source, full text, photo IDs/order,
                    # cover, date, category and tags. If verification fails, stop.
                    count,cover,pairs=verify_existing(v,wp,data,target,strict_verify,ids)
                    item.update(status='tag_review' if pairs else 'done',reason=tag_review_reason(pairs) if pairs else '',photo_count=len(paths),cover_id=cover)
                    save_state(folder,state); completed += 1
                    print(f'Готово: {item["title"]} — черновик. Сохранено за запуск: {completed}; статус {item["status"]}',flush=True)
                except Exception as exc:
                    # Retain exact editor URL when already on a saved record.
                    if not item.get('wp_url'):
                        try: item['wp_url'] = checked_editor_url(wp.url)
                        except Exception: pass
                    item.update(reason='WordPress: '+str(exc).splitlines()[0]); save_state(folder,state)
                    print('СТОП: '+item['reason']+'\nНе повторяйте импорт до проверки WordPress.',flush=True)
                    (folder/(item['id']+'_wp_traceback.txt')).write_text(traceback.format_exc(),encoding='utf-8')
                    try: wp.screenshot(path=str(folder/(item['id']+'_wp_error.png')),full_page=False)
                    except Exception: pass
                    return 2
                time.sleep(2)
        finally:
            save_state(folder,state)
            context.close()
            print_summary(folder,state)
    return 0


def print_summary(folder,state):
    from collections import Counter
    counts = Counter(i['status'] for i in state['items'].values())
    print('\nОтчёт:',folder/'report.csv')
    print('Статусы:',json.dumps(dict(counts),ensure_ascii=False))
    print('Нижняя граница:', 'достигнута' if state.get('scan_complete') else 'не подтверждена')
    for item in state['items'].values():
        if item['status'] in ('pending', 'failed_vk', 'review'):
            print('Не перенесён:', item.get('url', item.get('id')), '—', item.get('reason') or 'не обработан')


def self_test():
    today=date(2026,12,1); start=date(2026,1,15); end=date(2026,10,27)
    assert hint_date('27 окт в 11:15',today)==end
    assert hint_date('15 января 2026 г. в 12:00',today)==start
    assert hint_date('29 ноября',today)==date(2026,11,29)
    assert hint_date('1 д назад',today) is None
    assert hint_date('31 фев',today) is None
    assert hint_date('31 декабря',today)==date(2025,12,31)
    assert in_period(start,start,end) and in_period(end,start,end)
    assert not in_period(end+timedelta(days=1),start,end)
    s=make_state(start,end)
    rows=[{'id':OWNER+'_1','label':'27 окт'},{'id':OWNER+'_2','label':'1 ноя'},{'id':OWNER+'_3','label':''},{'id':'-42_1','label':'27 окт'}]
    assert len(add_rows(s,rows,today,start,end))==3
    assert s['items'][OWNER+'_2']['status']=='outside_hint'
    assert s['items'][OWNER+'_3']['status']=='pending'
    s['items'][OWNER+'_1']['status']='done'
    assert not add_rows(s,rows,today,start,end)
    assert s['items'][OWNER+'_1']['status']=='done'
    from types import SimpleNamespace
    class MockRoot:
        def __init__(self,markers): self.markers=markers
        def count(self): return 1
        def evaluate(self,js): return self.markers
        def inner_text(self): return ''
        def locator(self,sel): return SimpleNamespace(count=lambda:0)
    mockv=SimpleNamespace(compose_post_html=lambda data, gallery: '', should_skip_post=lambda d: [], GREETING_RE=re.compile('^поздравляем',re.I))
    page=SimpleNamespace(locator=lambda sel:MockRoot([]))
    data={'published_at':'2026-10-27T12:00:00','post_id':OWNER+'_1','videos':[],'photos':[],'title':'Новость'}
    assert classify(mockv,data,page,start,end)==('ready','')
    assert classify(mockv,data,SimpleNamespace(locator=lambda sel:MockRoot(['VIDEO:'])),start,end)[0]=='review'
    assert classify(mockv,{**data,'published_at':'2026-10-28T00:00:00'},page,start,end)[0]=='outside'
    assert classify(mockv,{**data,'title':'🎉 Поздравляем'},page,start,end)[0]=='skipped_editorial'
    assert canonical_tags(['#ВолонтёрскаяРота','#Москва','#ВолонтерскаяРота','#Росмолодёжь'])==['#ВолонтерскаяРота','#Москва','#Росмолодёжь']
    assert normalized_body('[gallery ids="1"]<p>А &amp; Б</p><!-- volrota-vk-source:-1_1 -->')=='А & Б'
    assert title_key('А\xa0Б\nВ')=='А Б В'
    assert search_terms({'post_id':OWNER+'_21114','title':'А Б В Г Д'})==['21114','А Б В Г Д','А Б В Г']
    assert checked_editor_url('https://volrota.ru/wp-admin/post.php?action=edit&post=123')=='https://volrota.ru/wp-admin/post.php?post=123&action=edit'
    for bad in ['https://other.ru/wp-admin/post.php?post=1&action=edit','https://volrota.ru/wp-admin/post.php?post=1&action=trash','https://volrota.ru/wp-admin/post.php?post=1&post=2&action=edit']:
        try: checked_editor_url(bad)
        except RuntimeError: pass
        else: raise AssertionError('unsafe editor URL accepted')
    assert tag_variant_differences(['#ВолонтерскаяРота','#Москва'],['Москва','#ВолонтерскаяРота'])==[('#Москва','Москва')]
    assert tag_variant_differences(['#A','#B'],['#B','#A'])==[]
    assert tag_variant_differences(['#A','#B'],['A','B'])==[('#A','A'),('#B','B')]
    assert tag_variant_differences(['#A','#B'],['A']) is None
    assert tag_variant_differences(['#A','#B'],['A','#C']) is None
    assert tag_variant_differences(['#A'],['A','A']) is None
    assert tag_variant_differences(['#A'],['a'])==[('#A','a')]
    assert tag_variant_differences(['#ВолонтерскаяРота','#СаратовскаяОбласть'],['#Саратовскаяобласть','#ВолонтерскаяРота'])==[('#СаратовскаяОбласть','#Саратовскаяобласть')]
    assert tag_variant_differences(['#Росмолодёжь','#Москва'],['москва','#Росмолодежь'])==[('#Росмолодёжь','#Росмолодежь'),('#Москва','москва')]
    assert tag_variant_differences(['#Всё','#Все'],['#ВСЁ','#Все']) is None
    assert tag_variant_differences(['#Всё','#Все'],['#Все','#Всё'])==[]
    assert tag_variant_differences(['#Москва'],['#МосковскаяОбласть']) is None
    assert tag_variant_differences(['#A','#B'],['#a','#a']) is None
    assert tag_variant_differences(['#A'],['##A']) is None
    class FakeV:
        READ_POST_TAGS_JS = 'tags'
        @staticmethod
        def normalize_tags(raw): return raw.split()
    class FakePage:
        def __init__(self, tags): self.tags=tags
        def evaluate(self, js): return self.tags
        def wait_for_timeout(self, ms): pass
    def fake_strict(page,tags,stage):
        if Counter(tags)!=Counter(page.tags): raise RuntimeError('Метки не совпали ('+stage+')')
    for stage in ('после добавления','перед сохранением','после сохранения черновика','проверка существующего черновика'):
        assert verify_tags_after_save(FakeV,FakePage(['#Саратовскаяобласть']),['#СаратовскаяОбласть'],stage,fake_strict)==[('#СаратовскаяОбласть','#Саратовскаяобласть')]
    try: verify_tags_after_save(FakeV,FakePage(['#Москва']),['#Москва','#Тула'],'после сохранения черновика',fake_strict)
    except RuntimeError: pass
    else: raise AssertionError('missing tag accepted')
    assert tag_variant_differences(['#A'],None) is None
    st=make_state(start,end); pid=OWNER+'_1'
    st['items'][pid]={'id':pid,'status':'tag_review','title':'Новость'}
    assert recovery_item(st,None) is None
    assert recovery_item(st,pid,accept=True) is st['items'][pid]
    st['items'][pid]['status']='wp_uncertain'
    try: recovery_item(st,None)
    except RuntimeError: pass
    else: raise AssertionError('uncertain recovery block missing')
    assert recovery_item(st,pid,accept=True) is st['items'][pid]
    expected=['#ВолонтерскаяРота','#Москва','#Росмолодёжь','#РосмолодёжьГранты','#ТактическоеПреимущество']
    actual=['#ВолонтерскаяРота','#Росмолодёжь','#РосмолодёжьГранты','#ТактическоеПреимущество','Москва']
    def must_not_call(*args): raise AssertionError('Old strict validator called')
    assert verify_tags_after_save(FakeV,FakePage(actual),expected,'после сохранения черновика',must_not_call)==[('#Москва','Москва')]
    class DelayedPage(FakePage):
        def __init__(self): self.reads=0
        def evaluate(self, js):
            self.reads+=1
            return [] if self.reads<3 else actual
    assert verify_tags_after_save(FakeV,DelayedPage(),expected,'после сохранения черновика',must_not_call)==[('#Москва','Москва')]
    # Regression: real V7 recovery error, not the previously mis-transcribed fixture.
    expected_screen=['#ВолонтерскаяРота','#Москва','#Росмолодёжь','#РосмолодёжГранты','#ТактическоеПреимущество']
    actual_screen=['#ВолонтерскаяРота','#Росмолодёжь','#РосмолодёжьГранты','#ТактическоеПреимущество','Москва']
    assert verify_tags_after_save(FakeV,FakePage(actual_screen),expected_screen,'проверка существующего черновика',must_not_call)==[('#Москва','Москва'),('#РосмолодёжГранты','#РосмолодёжьГранты')]
    assert tag_variant_differences(expected_screen,actual_screen[:-1]) is None
    assert tag_variant_differences(expected_screen,actual_screen+['#Лишняя']) is None
    assert tag_variant_differences(['#угол'],['#уголь']) is None
    assert tag_variant_differences(['#РосмолодёжГранты','#РосмолодёжьГранты'],['#РосмолодёжьГранты','#РОСМОЛОДЁЖЬГРАНТЫ']) is None
    # Exact expected and actual lists from the V8 failure at 14:54:46.
    expected_v8=['#ВолонтерскаяРота','#Москва','#Росмолодёж','#РосмолодёжГранты','#ТактическоеПреимущество']
    actual_v8=['#ВолонтерскаяРота','#Росмолодёжь','#РосмолодёжьГранты','#ТактическоеПреимущество','Москва']
    expected_pairs=[('#Москва','Москва'),('#Росмолодёж','#Росмолодёжь'),('#РосмолодёжГранты','#РосмолодёжьГранты')]
    for stage in ('после добавления','перед сохранением','после сохранения черновика','проверка существующего черновика'):
        assert verify_tags_after_save(FakeV,FakePage(actual_v8),expected_v8,stage,must_not_call)==expected_pairs
    assert tag_variant_differences(expected_v8,actual_v8[:-1]) is None
    assert tag_variant_differences(expected_v8,actual_v8+['#Лишняя']) is None
    assert tag_variant_differences(['#угол'],['#уголь']) is None
    assert tag_variant_differences(['#Росмолодёж','#Росмолодёжь'],['#Росмолодёжь','#РОСМОЛОДЁЖЬ']) is None
    # New policy: keep strict comparator, but let verified drafts with any
    # stable readable tag differences proceed to a clearly marked review queue.
    for stage in ('после добавления','перед сохранением','после сохранения черновика','проверка существующего черновика'):
        result = verify_tags_after_save(FakeV,FakePage(['Москва','#РосмолодёжьГранты','#Другое']),['#Москва','#РосмолодежГранты','#Тула'],stage,must_not_call,allow_review=True)
        assert ('#Тула','[нет точной метки в WordPress]') in result
        assert ('[лишняя или изменённая метка WordPress]','#Другое') in result
        assert verify_tags_after_save(FakeV,FakePage(['#Москва']),['#Москва'],stage,must_not_call,allow_review=True)==[]
        assert verify_tags_after_save(FakeV,FakePage([]),['#Москва'],stage,must_not_call,allow_review=True)
    for invalid in (None, 'not a list', [None], ['']):
        try: verify_tags_after_save(FakeV,FakePage(invalid),['#Москва'],'проверка существующего черновика',must_not_call,allow_review=True)
        except RuntimeError: pass
        else: raise AssertionError('unreadable tags accepted')
    class UnstablePage(FakePage):
        def __init__(self): self.reads=0
        def evaluate(self, js):
            self.reads += 1
            return ['#Тула'] if self.reads % 2 else ['#Казань']
    try: verify_tags_after_save(FakeV,UnstablePage(),['#Москва'],'проверка существующего черновика',must_not_call,allow_review=True)
    except RuntimeError: pass
    else: raise AssertionError('unstable tags accepted')
    assert tag_variant_differences(['#Москва'],['#Тула']) is None
    # Test the latest visible screenshot with ordinary е and ё and a novel
    # Unicode near-lookalike (the exact codepoints of the actual UI are unknown).
    latest_expected=['#ВолонтерскаяРота','#Москва','#Росмолодеж','#РосмолодежГранты','#ТактическоеПреимущество']
    latest_actual=['#ВолонтерскаяРота','#Росмолодёжь','#РосмолодёжьГранты','#ТактическоеПреимущество','Москва']
    assert len(verify_tags_after_save(FakeV,FakePage(latest_actual),latest_expected,'проверка существующего черновика',must_not_call,allow_review=True))==3
    assert verify_tags_after_save(FakeV,FakePage([x.replace('ё','ӧ') for x in latest_actual]),latest_expected,'проверка существующего черновика',must_not_call,allow_review=True)
    print('PASS: stable exact tag differences -> review; malformed or unstable checklist -> stop; strict comparator unchanged')
    print('PASS: exact V8 screenshot (three differences), all four stages, strict missing/extra/collision detection')
    print('PASS: V7 regression, explicit grant-tag alias, missing/extra tags and ambiguous collisions rejected')
    assert auto_accept_id(st)==pid
    st['items'][OWNER+'_2']={'id':OWNER+'_2','status':'wp_uncertain'}
    try: auto_accept_id(st)
    except RuntimeError: pass
    else: raise AssertionError('multiple unresolved drafts accepted automatically')
    print('PASS: exact screenshot tags, delayed checklist, no strict-validator dependency, automatic unique recovery')
    print('PASS: hash/case/е-ё variants, reject missing/extra/ambiguous tags, tag review and recovery state')
    # Regression: a timeout AFTER the save click must never cause another click.
    class SaveTimeout(Exception): pass
    class Field:
        def __init__(self,value): self.value=value
        def count(self): return 1
        def input_value(self): return self.value
        def fill(self,value): self.value=value
    class SavePage:
        url='https://volrota.ru/wp-admin/post-new.php'
        def __init__(self, click_error=None, navigation_error=False):
            self.fields={'#original_post_status':Field('auto-draft'),'input#post_ID':Field('55287'),'#title':Field('Test'),'textarea#content':Field('')}
            self.click_error=click_error; self.navigation_error=navigation_error; self.clicks=0
        def locator(self,key): return self.fields[key]
        def click(self,timeout):
            assert timeout==90000
            self.clicks+=1
            if self.click_error: raise SaveTimeout(self.click_error)
        def wait_for_url(self,match,wait_until,timeout):
            assert wait_until=='domcontentloaded' and timeout==90000
            assert match('https://volrota.ru/wp-admin/post.php?post=55287&action=edit&message=10')
            assert not match('https://volrota.ru/wp-admin/post.php?post=55288&action=edit')
            if self.navigation_error: raise SaveTimeout('navigation')
    fake=SimpleNamespace(SITE='https://volrota.ru',PWTimeout=SaveTimeout,require_admin=lambda p:None,
        one_visible=lambda p,k:p if k=='#save-post' else p.locator(k),
        switch_to_text_mode=lambda p:p.locator('textarea#content'),verify_post_tags=lambda *a:None)
    target='https://volrota.ru/wp-admin/post.php?post=55287&action=edit'
    for err,nav in [(None,False),('click action done; waiting for scheduled navigations',False),('click action done; waiting for scheduled navigations',True),(None,True)]:
        page=SavePage(err,nav)
        assert save_draft_once(fake,page,'Test','body',{},target)==target and page.clicks==1
    page=SavePage('waiting for locator')
    try: save_draft_once(fake,page,'Test','body',{},target)
    except SaveTimeout: pass
    else: raise AssertionError('timeout before click incorrectly accepted')
    assert page.clicks==1
    for status in ('publish','future','trash'):
        page=SavePage(); page.fields['#original_post_status'].value=status
        try: save_draft_once(fake,page,'Test','body',{},target)
        except RuntimeError: pass
        else: raise AssertionError('non-draft accepted')
        assert page.clicks==0
    page=SavePage()
    try: save_draft_once(fake,page,'Test','body',{},target.replace('55287','55288'))
    except RuntimeError: pass
    else: raise AssertionError('wrong ID accepted')
    assert page.clicks==0
    print('PASS: save once, delayed navigation, pre-click timeout, draft status and exact ID guards')
    print('Self-test: OK (date bounds, hints, deduplication, resume state, video and editorial filters, organization tag alias, body comparison).')
    return 0


def main():
    # Windows redirected consoles may use a legacy code page.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='backslashreplace')
    parser=argparse.ArgumentParser(description=__doc__)
    settings_path = Path(__file__).with_name('volrota_bulk_v12_settings.json')
    try:
        settings = json.loads(settings_path.read_text(encoding='utf-8')) if settings_path.exists() else {}
        default_start = date.fromisoformat(settings.get('from', DEFAULT_START))
        default_end = date.fromisoformat(settings.get('to', DEFAULT_END))
    except (ValueError, TypeError, AttributeError, OSError) as exc:
        parser.error(f'Некорректные настройки периода в {settings_path.name}: {exc}')
    parser.add_argument('mode',nargs='?',default=settings.get('mode', 'full'),choices=['setup','full','single','wordpress','scan','extract','import','status','self-test'])
    parser.add_argument('--from',dest='start',type=date.fromisoformat,default=default_start)
    parser.add_argument('--to',dest='end',type=date.fromisoformat,default=default_end)
    parser.add_argument('--limit',type=int,default=0,help='Ограничить число новых черновиков; 0 — все')
    parser.add_argument('--accept-existing',help='ID или auto: проверить уже сохранённый черновик без записи в WordPress')
    parser.add_argument('--existing-url',help='Прямая ссылка редактора существующего черновика; только вместе с --accept-existing')
    parser.add_argument('--retry-uncertain',help='Полный ID незавершённого поста после ручной проверки WordPress')
    parser.add_argument('--max-steps',type=int,default=12000)
    args=parser.parse_args()
    if args.mode=='self-test': return self_test()
    if (args.retry_uncertain or args.accept_existing) and args.mode not in ('import','wordpress'): parser.error('Восстановление допустимо только в import или wordpress')
    if args.existing_url and not args.accept_existing: parser.error('--existing-url допустим только с --accept-existing')
    if args.existing_url: checked_editor_url(args.existing_url)
    if args.retry_uncertain and args.accept_existing: parser.error('Выберите только один режим восстановления')
    if args.start>args.end or args.limit<0 or args.max_steps<1: parser.error('Некорректный диапазон или лимит')
    # Same browser profile must never be used by two bulk processes at once.
    lock = os.fdopen(os.open(BASE/'.volrota_bulk.lock', os.O_CREAT | os.O_RDWR, 0o600), 'r+b')
    try:
        if os.name == 'nt':
            lock.seek(0); lock.write(b'0'); lock.flush(); lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise RuntimeError('Another bulk process is running')
    from legacy import volrota_vk_to_wp_v6_4 as v
    if args.mode == 'setup':
        return setup_browser(v)
    if args.mode == 'single':
        try:
            post_url = settings['post_url']
            post_id = v.parse_post_id(post_url)
            parsed = urlparse(post_url)
            if parsed.scheme != 'https' or parsed.hostname not in ('vk.ru','vk.com','www.vk.ru','www.vk.com') or not post_id.startswith(OWNER + '_'):
                raise ValueError('Нужна ссылка на пост группы VK')
        except (KeyError, ValueError, TypeError) as exc:
            parser.error(f'Проверьте post_url в настройках: {exc}')
        folder = BASE / ('bulk_v12_single_' + post_id)
    else:
        folder=BASE/f'bulk_v12_{args.start}_{args.end}'
    folder.mkdir(exist_ok=True)
    state_path=folder/'state.json'
    state=json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else make_state(args.start,args.end)
    if (state['owner'],state['start'],state['end'],state['version'])!=(OWNER,str(args.start),str(args.end),VERSION): raise RuntimeError('Несовместимый файл состояния')
    if args.mode=='status': print_summary(folder,state); return 0
    if args.accept_existing == 'auto':
        args.accept_existing = auto_accept_id(state)
        print('Автовосстановление: '+args.accept_existing,flush=True)
    print('Volrota Bulk V12: сохранение одним нажатием, ожидание до 90 с, проверка по ID черновика',flush=True)
    if args.mode == 'single' and post_id not in state['items']:
        state['items'][post_id] = {'id': post_id, 'url': post_url, 'hint': '', 'status': 'pending', 'reason': ''}
        state['scan_complete'] = True
        save_state(folder,state)
    with (folder/'run.log').open('a', encoding='utf-8', buffering=1) as logfile:
        class Tee:
            def __init__(self, terminal): self.terminal = terminal
            def write(self, value):
                self.terminal.write(value); logfile.write(value)
            def flush(self):
                self.terminal.flush(); logfile.flush()
        with contextlib.redirect_stdout(Tee(sys.stdout)), contextlib.redirect_stderr(Tee(sys.stderr)):
            print('\n---', datetime.now().isoformat(), args.mode, '---', flush=True)
            try:
                if args.mode=='scan': return scan(v,folder,state,args.start,args.end,args.max_steps)
                if args.mode=='extract': return extract(v,folder,state,args.start,args.end,args.limit)
                if args.mode=='full':
                    result = scan(v,folder,state,args.start,args.end,args.max_steps)
                    if result: return result
                    extract(v,folder,state,args.start,args.end,args.limit)
                if args.mode=='single':
                    extract(v,folder,state,date.min,date.max,0)
                return do_import(v,folder,state,args.start,args.end,args.limit,args.retry_uncertain,args.accept_existing,args.existing_url)
            except BaseException:
                traceback.print_exc()
                raise

if __name__=='__main__':
    try: sys.exit(main())
    except KeyboardInterrupt:
        print('\nОстановлено. Состояние сохранено до начала операций WordPress; проверьте status.'); sys.exit(130)
    except Exception as exc:
        print('Ошибка:',exc); sys.exit(1)
