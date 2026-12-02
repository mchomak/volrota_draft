"""Read-only test of one specified VK community post. No WordPress access."""
from pathlib import Path
import json
import re
from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeoutError

BASE = Path(__file__).resolve().parent
POST_ID = '-158520732_22522'
URL = f'https://vk.ru/wall{POST_ID}'
OUTPUT = BASE / 'vk_test_result_v2.json'
ANCHOR = 'развернули гигантский Государственный флаг России'

# Only collect data from the selected post, not the entire account page.
EXTRACT = r'''(el, postId) => {
  const visible = e => !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
  const matchesPost = a => {
    try {
      const u = new URL(a.getAttribute('href') || '', location.href);
      return /(^|\.)vk\.(ru|com)$/.test(u.hostname) &&
        (u.pathname === '/wall' + postId || u.searchParams.get('w') === 'wall' + postId);
    } catch { return false; }
  };
  const datePattern = /(?:\d{1,2}\s+(?:янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек)[а-яё]*\.?)(?:\s+\d{4})?(?:\s*(?:в\s+)?\d{1,2}:\d{2})?/iu;
  let root = null, links = [];
  for (let p = el; p && p !== document.body; p = p.parentElement) {
    const found = [...p.querySelectorAll('a[href]')].filter(a => visible(a) && matchesPost(a));
    const dates = found.filter(a => datePattern.test(a.innerText) || datePattern.test(a.title || '') || datePattern.test(a.getAttribute('aria-label') || ''));
    if (dates.length) { root = p; links = dates; break; }
  }
  const dates = [];
  for (const a of links) {
    for (const s of [a.innerText, a.title, a.getAttribute('aria-label')]) {
      const m = (s || '').match(datePattern);
      if (m && !dates.includes(m[0])) dates.push(m[0]);
    }
  }
  const videos = new Set(), photos = new Set();
  if (root) {
    for (const node of root.querySelectorAll('*')) {
      for (const attr of node.attributes) {
        if (!/^(href|src|data-[\w-]+)$/.test(attr.name)) continue;
        const v = attr.value;
        for (const m of v.matchAll(/\bvideo(-?\d+)_(\d+)/gi)) videos.add(m[1]+'_'+m[2]);
        for (const m of v.matchAll(/\bphoto(-?\d+)_(\d+)/gi)) photos.add(m[1]+'_'+m[2]);
        if (v.includes('video_ext.php')) {
          try { const u = new URL(v, location.href); const o=u.searchParams.get('oid'), i=u.searchParams.get('id'); if (/^-?\d+$/.test(o || '') && /^\d+$/.test(i || '')) videos.add(o+'_'+i); } catch {}
        }
      }
    }
  }
  return {text: el.innerText, dates, video_ids: [...videos], photo_ids: [...photos], post_container_found: !!root};
}'''

DATE_RE = re.compile(r'\d{1,2}\s+(?:янв|фев|мар|апр|ма[йя]|июн|июл|авг|сен|окт|ноя|дек)[а-яё]*\.?(?:\s+\d{4})?(?:\s*(?:в\s+)?\d{1,2}:\d{2})?', re.I)

def find_block(page):
    # The observed selector matches several elements: require the known text
    # of this particular test post, rather than taking the first element.
    loc = page.locator('div.vkit-W8pHpr, .wall_post_text, [data-testid="post-text"]').filter(has_text=ANCHOR)
    loc.first.wait_for(state='visible', timeout=20000)
    found = [x for x in loc.all() if x.is_visible()]
    if not found:
        return None
    # Duplicate copies of a post (e.g. in a modal) are safe only if identical.
    contents = {re.sub(r'\s+', ' ', x.inner_text()).strip() for x in found}
    if len(contents) != 1:
        return None
    return found[0]


def main():
    result = {'source': URL, 'post_id': POST_ID}
    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(str(BASE / 'browser-profile'), headless=False)
        try:
            page = context.new_page()
            page.goto(URL, wait_until='domcontentloaded', timeout=60000)
            print('Открывается тестовая публикация. Пароли не вводите.')
            input('Если видите текст новости, вернитесь в терминал и нажмите Enter: ')
            try:
                block = find_block(page)
            except PlaywrightTimeoutError:
                block = None
            if block is None:
                result['error'] = 'Не найден однозначный текст тестовой публикации.'
            else:
                result.update(block.evaluate(EXTRACT, POST_ID))
                raw = result['text']
                lines = [x.strip() for x in raw.splitlines() if x.strip()]
                result['title_candidate'] = lines[0] if lines else None
                result['hashtags'] = list(dict.fromkeys(re.findall(r'#[\w]+', raw)))
                # Hover the exact post date link to try to reveal the time.
                dates = page.locator('a[href]').filter(has_text=DATE_RE)
                for link in dates.all()[:50]:
                    href = link.get_attribute('href') or ''
                    if ('wall'+POST_ID) not in href or not link.is_visible():
                        continue
                    try:
                        link.hover(timeout=3000)
                        page.wait_for_timeout(700)
                        vals = link.evaluate(r'''e => [e.title,e.getAttribute('aria-label'),...((e.getAttribute('aria-describedby')||'').split(/\s+/).filter(Boolean).map(id=>document.getElementById(id)?.innerText))]''')
                        for val in vals:
                            m = DATE_RE.search(val or '')
                            if m and m.group() not in result['dates']:
                                result['dates'].append(m.group())
                    except Exception:
                        pass
                    break
            OUTPUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
            print('\nРезультат сохранён:', OUTPUT.name)
            print('Текст:', 'найден' if result.get('text') else 'не найден')
            print('Дата:', ', '.join(result.get('dates', [])) or 'не найдена')
            print('Видео-кандидатов:', len(result.get('video_ids', [])))
            print('Фото-кандидатов:', len(result.get('photo_ids', [])))
            if result.get('error'):
                print(result['error'])
            print('Перед отправкой JSON проверьте, что там только данные новости.')
            input('Нажмите Enter для закрытия браузера: ')
        finally:
            context.close()

if __name__ == '__main__':
    main()
