"""Conservative, explicit legacy state migration planning.

The report is a consistency check, never an independent source of truth. Storage
must implement atomic insert-only writes and reject concurrent key collisions.
No WordPress operations or media paths are imported here.
"""
from __future__ import annotations

import csv
import json
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Mapping, Protocol
from urllib.parse import parse_qs, urlparse


HEADER = ('ID', 'Ссылка', 'Дата в ленте', 'Точная дата', 'Заголовок', 'Статус', 'Причина', 'WordPress')
FIELDS = ('id', 'url', 'hint', 'published_at', 'title', 'status', 'reason', 'wp_url')
ACTIONS = {'done': 'reconcile', 'tag_review': 'reconcile', 'wp_uncertain': 'reconcile',
           'pending': 'retry', 'failed_vk': 'retry', 'ready': 'retry',
           'review': 'review', 'duplicate': 'review', 'outside': 'review',
           'outside_hint': 'review', 'skipped_editorial': 'review', 'skipped_video': 'review'}


@dataclass(frozen=True)
class LegacyRecord:
    vk_id: str
    legacy_status: str
    action: str
    source_url: str
    hint: str
    published_at: str
    title: str
    reason: str
    wp_url: str
    wp_id: int | None


@dataclass(frozen=True)
class MigrationPlan:
    records: tuple[LegacyRecord, ...]
    conflicts: tuple[str, ...]
    source_counts: Mapping[str, int]


@dataclass(frozen=True)
class MigrationResult:
    before: int
    after: int
    inserted: int
    unchanged: int
    conflicts: tuple[str, ...]
    dry_run: bool
    planned_inserted: int
    planned_after: int


class LegacyStore(Protocol):
    def snapshot(self) -> Mapping[str, LegacyRecord]: ...
    def apply_new(self, records: tuple[LegacyRecord, ...]) -> None:
        """Atomically insert all records, rejecting every existing key; never overwrite."""
        ...


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'duplicate JSON key: {key}')
        result[key] = value
    return result


def _wp_id(url: str, host: str) -> int | None:
    if not url:
        return None
    p = urlparse(url)
    if p.scheme != 'https' or p.hostname != host or p.username or p.password or p.port not in (None, 443):
        raise ValueError('invalid WordPress URL')
    query = parse_qs(p.query)
    ids = query.get('post', [])
    if p.path != '/wp-admin/post.php' or len(ids) != 1 or not re.fullmatch(r'[1-9]\d*', ids[0]):
        raise ValueError('invalid WordPress editor ID')
    return int(ids[0])


def plan_legacy(state_path: Path, report_path: Path, *, owner: str, start: date, end: date,
                include_video: bool = False, wp_host: str = 'volrota.ru') -> MigrationPlan:
    """Read V11/V12 JSON and matching CSV; never touch source files or storage."""
    if not re.fullmatch(r'-[1-9]\d*', owner) or start > end:
        raise ValueError('invalid expected owner or date range')
    state = json.loads(Path(state_path).read_text(encoding='utf-8-sig'), object_pairs_hook=_unique_object)
    if not isinstance(state, dict) or state.get('version') not in (1, 12) or state.get('owner') != owner:
        raise ValueError('invalid legacy version or owner')
    if state.get('start') != start.isoformat() or state.get('end') != end.isoformat():
        raise ValueError('legacy date range does not match expected range')
    items = state.get('items')
    if not isinstance(items, dict):
        raise ValueError('invalid items')
    with Path(report_path).open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.reader(stream, delimiter=';')
        if tuple(next(reader, ())) != HEADER:
            raise ValueError('invalid report header')
        rows = list(reader)
    report = {}
    for row in rows:
        if len(row) != len(HEADER) or row[0] in report:
            raise ValueError('invalid or duplicate report row')
        report[row[0]] = row
    conflicts, records = [], []
    if set(report) != set(items):
        conflicts.append('report and state IDs differ')
    counts = Counter()
    for key, item in items.items():
        if not isinstance(item, dict):
            conflicts.append(f'{key}: invalid item')
            continue
        status = item.get('status')
        if isinstance(status, str):
            counts[status] += 1
        try:
            if not isinstance(key, str) or not re.fullmatch(re.escape(owner) + r'_[1-9]\d*', key) or item.get('id') != key:
                raise ValueError('invalid VK ID')
            values = [item.get(field, '') for field in FIELDS]
            if not all(isinstance(value, str) for value in values):
                raise ValueError('invalid field type')
            if report.get(key) != values:
                raise ValueError('report differs from state')
            if status not in ACTIONS:
                raise ValueError('unknown status')
            url, hint, published, title, reason, wp_url = (item.get(k, '') for k in ('url', 'hint', 'published_at', 'title', 'reason', 'wp_url'))
            if url and url not in (f'https://vk.ru/wall{key}', f'https://vk.com/wall{key}'):
                raise ValueError('invalid VK URL')
            if hint:
                date.fromisoformat(hint)
            if published:
                day = datetime.fromisoformat(published).date()
                if status not in ('outside', 'outside_hint') and not start <= day <= end:
                    raise ValueError('published date outside range')
            wp_id = _wp_id(wp_url, wp_host)
            action = ('reconcile' if wp_id is not None else
                      'retry' if status == 'skipped_video' and include_video else ACTIONS[status])
            records.append(LegacyRecord(key, status, action, url, hint, published, title, reason, wp_url, wp_id))
        except (ValueError, TypeError) as exc:
            conflicts.append(f'{key}: {exc}')
    return MigrationPlan(tuple(records), tuple(conflicts), dict(counts))


def migrate_legacy(plan: MigrationPlan, store: LegacyStore, *, dry_run: bool = True) -> MigrationResult:
    """Compare before writing; any conflict blocks the complete transaction."""
    existing = store.snapshot()
    conflicts = list(plan.conflicts)
    new, unchanged = [], 0
    for record in plan.records:
        old = existing.get(record.vk_id)
        if old is None:
            new.append(record)
        elif old == record:
            unchanged += 1
        else:
            conflicts.append(f'{record.vk_id}: existing data differs')
    if conflicts:
        return MigrationResult(len(existing), len(existing), 0, unchanged, tuple(conflicts), dry_run, 0, len(existing))
    if not dry_run and new:
        store.apply_new(tuple(new))
    inserted = 0 if dry_run else len(new)
    return MigrationResult(len(existing), len(existing) + inserted, inserted, unchanged, (), dry_run, len(new), len(existing) + len(new))
