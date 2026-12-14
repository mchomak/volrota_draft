import json, re, sys, time
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse, parse_qs
from difflib import SequenceMatcher

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from legacy import volrota_bulk_v12 as b
from legacy import volrota_vk_to_wp_v6_4 as v

base = Path(__file__).resolve().parents[2]
folder = base / 'bulk_v12_2026-10-01_2026-10-31'
state = json.loads((folder / 'state.json').read_text(encoding='utf-8'))
items = [x for x in state['items'].values() if x['status'] in ('done', 'tag_review')]
output = folder / 'audit_wordpress.json'
report = json.loads(output.read_text(encoding='utf-8')) if output.exists() else {'items': [], 'scope': '38 drafts; search by full title and first eight words, all statuses'}
completed_ids = {row['id'] for row in report['items']}

def persist():
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')

with v.sync_playwright() as p:
    context = b.launch(p, v)
    try:
        page = b.confirm_wp(v, context, context.new_page())
        if page is None: raise RuntimeError('WordPress authentication not confirmed')
        for index, item in enumerate(items, 1):
            if item['id'] in completed_ids: continue
            data = item['data']; rec = {'id': item['id'], 'wp_url': item['wp_url'], 'title': data['title'], 'search_errors': [], 'matches': [], 'verify': None}
            print(f'[{index}/{len(items)}] {item["id"]}', flush=True)
            try:
                count, cover, tags = b.verify_existing(v, page, data, item['wp_url'], expected_ids=item.get('expected_gallery_ids'))
                rec['verify'] = {'ok': True, 'photos': count, 'cover': cover, 'videos': len(data['videos']), 'tag_differences': tags}
            except Exception as exc:
                rec['verify'] = {'ok': False, 'error': str(exc).splitlines()[0]}
            own_id = parse_qs(urlparse(item['wp_url']).query).get('post', [''])[0]
            found = {}
            for term in dict.fromkeys([data['title'], ' '.join(data['title'].split()[:8])]):
                try:
                    number = 1
                    while True:
                        query = {'s': term, 'post_type': 'post', 'post_status': 'all', 'paged': number}
                        page.goto(v.SITE + '/wp-admin/edit.php?' + urlencode(query), wait_until='domcontentloaded', timeout=90000)
                        v.require_admin(page)
                        page.locator('#the-list').wait_for(state='attached', timeout=20000)
                        if page.locator('#post-search-input').input_value() != term: raise RuntimeError('Search term mismatch')
                        rows = page.locator('#the-list tr').evaluate_all("els => els.filter(e=>e.querySelector('a.row-title')).map(e=>({title:e.querySelector('a.row-title').textContent.trim(), url:e.querySelector('a.row-title').href, classes:e.className, status:e.querySelector('.post-state')?.textContent?.trim() || ''}))")
                        for row in rows:
                            wp_id = parse_qs(urlparse(row['url']).query).get('post', [''])[0]
                            if not wp_id or wp_id == own_id: continue
                            a, c = b.title_key(data['title']), b.title_key(row['title'])
                            score = SequenceMatcher(None, a, c).ratio()
                            if a == c or score >= .72:
                                row['similarity'] = round(score, 3); found[wp_id] = row
                        snap = page.evaluate(b.DUPLICATE_SNAPSHOT_JS)
                        total = int(snap['total']) if snap.get('total') and snap['total'].isdigit() else 1
                        if total == 0 or number >= total: break
                        if not snap.get('next') or number >= 10: raise RuntimeError('Incomplete search pagination')
                        number += 1
                except Exception as exc:
                    rec['search_errors'].append(str(exc).splitlines()[0])
            rec['matches'] = list(found.values())
            report['items'].append(rec); persist()
        report['completed'] = True; persist()
    finally:
        context.close()
