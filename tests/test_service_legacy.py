import csv
import json
from datetime import date

from volrota_sync.legacy import plan_legacy, migrate_legacy

OWNER = '-158520732'
HEADER = ['ID', 'Ссылка', 'Дата в ленте', 'Точная дата', 'Заголовок', 'Статус', 'Причина', 'WordPress']


def files(tmp_path, items, rows=None):
    state = {'version': 12, 'owner': OWNER, 'start': '2026-01-01', 'end': '2026-01-31', 'scan_complete': True, 'items': items}
    state_path = tmp_path / 'state.json'
    state_path.write_text(json.dumps(state), encoding='utf-8')
    report_path = tmp_path / 'report.csv'
    if rows is None:
        rows = [[item.get(k, '') for k in ('id', 'url', 'hint', 'published_at', 'title', 'status', 'reason', 'wp_url')] for item in items.values()]
    with report_path.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f, delimiter=';')
        writer.writerow(HEADER)
        writer.writerows(rows)
    return state_path, report_path


def test_done_requires_reconciliation_and_dry_run_never_writes(tmp_path):
    item = {'id': OWNER + '_12', 'status': 'done', 'wp_url': 'https://volrota.ru/wp-admin/post.php?post=42&action=edit', 'published_at': '2026-01-05T12:15:00', 'reason': 'old'}
    paths = files(tmp_path, {item['id']: item})
    plan = plan_legacy(*paths, owner=OWNER, start=date(2026, 1, 1), end=date(2026, 1, 31))
    assert not plan.conflicts
    assert plan.records[0].action == 'reconcile'
    assert plan.records[0].wp_id == 42
    assert plan.records[0].published_at == '2026-01-05T12:15:00'
    class Store:
        def snapshot(self): return {}
        def apply_new(self, records): raise AssertionError('dry run must not write')
    result = migrate_legacy(plan, Store(), dry_run=True)
    assert result.before == 0 and result.after == 0 and result.inserted == 0
    assert result.planned_after == 1 and result.planned_inserted == 1


def test_existing_wp_link_overrides_retry_and_video_policy(tmp_path):
    pending = {'id': OWNER + '_1', 'status': 'pending', 'wp_url': 'https://volrota.ru/wp-admin/post.php?post=7&action=edit'}
    video = {'id': OWNER + '_2', 'status': 'skipped_video'}
    paths = files(tmp_path, {x['id']: x for x in (pending, video)})
    plan = plan_legacy(*paths, owner=OWNER, start=date(2026, 1, 1), end=date(2026, 1, 31), include_video=True)
    assert [r.action for r in plan.records] == ['reconcile', 'retry']


def test_conflicts_prevent_all_writes_and_retry_is_idempotent(tmp_path):
    item = {'id': OWNER + '_1', 'status': 'review', 'reason': 'manual'}
    paths = files(tmp_path, {item['id']: item})
    plan = plan_legacy(*paths, owner=OWNER, start=date(2026, 1, 1), end=date(2026, 1, 31))
    class Store:
        def __init__(self): self.data = {}
        def snapshot(self): return dict(self.data)
        def apply_new(self, records):
            assert all(r.vk_id not in self.data for r in records)
            self.data.update((r.vk_id, r) for r in records)
    store = Store()
    assert migrate_legacy(plan, store, dry_run=False).inserted == 1
    repeat = migrate_legacy(plan, store, dry_run=False)
    assert repeat.inserted == 0 and repeat.unchanged == 1
    changed = {'id': item['id'], 'status': 'pending'}
    paths = files(tmp_path, {item['id']: changed})
    changed_plan = plan_legacy(*paths, owner=OWNER, start=date(2026, 1, 1), end=date(2026, 1, 31))
    assert migrate_legacy(changed_plan, store, dry_run=False).conflicts
    assert store.data[item['id']].reason == 'manual'


def test_stale_report_and_invalid_identity_or_date_are_conflicts(tmp_path):
    items = {OWNER + '_1': {'id': OWNER + '_1', 'status': 'pending', 'published_at': '2026-02-01T10:00:00'},
             OWNER + '_2': {'id': '-9_2', 'status': 'pending'}}
    paths = files(tmp_path, items, rows=[])
    plan = plan_legacy(*paths, owner=OWNER, start=date(2026, 1, 1), end=date(2026, 1, 31))
    assert plan.conflicts and not plan.records
    class Store:
        def snapshot(self): return {}
        def apply_new(self, records): raise AssertionError('conflict must block writes')
    assert migrate_legacy(plan, Store(), dry_run=False).after == 0


def test_legacy_statuses_and_invalid_wordpress_host(tmp_path):
    statuses = ['done', 'tag_review', 'wp_uncertain', 'pending', 'failed_vk', 'ready', 'review', 'duplicate', 'outside', 'outside_hint', 'skipped_editorial', 'skipped_video']
    items = {f'{OWNER}_{i}': {'id': f'{OWNER}_{i}', 'status': s} for i, s in enumerate(statuses, 1)}
    paths = files(tmp_path, items)
    plan = plan_legacy(*paths, owner=OWNER, start=date(2026, 1, 1), end=date(2026, 1, 31))
    assert [r.action for r in plan.records] == ['reconcile'] * 3 + ['retry'] * 3 + ['review'] * 2 + ['review', 'review', 'review', 'review']
    items[OWNER + '_4']['wp_url'] = 'https://evil.example/wp-admin/post.php?post=1'
    plan = plan_legacy(*files(tmp_path, items), owner=OWNER, start=date(2026, 1, 1), end=date(2026, 1, 31))
    assert any('invalid WordPress URL' in c for c in plan.conflicts)
