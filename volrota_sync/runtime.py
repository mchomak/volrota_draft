"""Read-only synchronization under the PostgreSQL advisory lock."""
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
import json
import re
import random
import unicodedata

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from .adapters.vk import ExtractResult, VKAdapter
from .browser import browser_page
from .models import PostMedia, SourcePost, SyncCheckpoint, SyncRun

RETRY_EXHAUSTED = datetime.max.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class RunResult:
    status: str
    discovered: int = 0
    reason: str = ''
    new: int = 0
    ready: int = 0
    review: int = 0
    skipped: int = 0


def _normalized(value):
    return ' '.join(unicodedata.normalize('NFC', unescape(value or '')).split())


def content_hashes(data):
    body = _normalized(data.get('text'))
    parts = [_normalized(data.get('title')), body, [_normalized(t) for t in data.get('hashtags', [])],
             [(m['type'], m['owner_id'], m['media_id']) for m in data.get('photos', []) + data.get('videos', [])]]
    encoded = json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()
    return sha256(encoded).hexdigest(), sha256(body.encode()).hexdigest()


class RuntimeStore:
    def __init__(self, db, settings):
        self.db, self.settings = db, settings

    def start_run(self, trigger, browser_mode):
        with self.db.session() as s:
            run = SyncRun(trigger=trigger, browser_mode=browser_mode, status='running')
            s.add(run)
            s.flush()
            return run.id

    def finish_run(self, run_id, status, discovered, reason, new=0, ready=0, review=0, skipped=0):
        with self.db.session() as s:
            run = s.get(SyncRun, run_id)
            run.status, run.discovered, run.error_summary = status, discovered, reason or None
            run.new, run.ready, run.review, run.skipped = new, ready, review, skipped
            run.finished_at = datetime.now(timezone.utc)
            run.duration_seconds = max(0, int((run.finished_at - run.started_at).total_seconds()))
            run.errors = int(status in ('error', 'incomplete', 'auth_required', 'access_restricted'))

    def checkpoint(self):
        with self.db.session() as s:
            item = s.scalar(select(SyncCheckpoint).where(SyncCheckpoint.source == 'vk', SyncCheckpoint.owner_id == self.settings.vk_owner_id))
            return item.last_complete_scan_at if item else None

    def _ids(self, keys):
        result = []
        for key in keys:
            match = re.fullmatch(r'vk:(-\d+)_([1-9]\d*)', key)
            if not match or int(match[1]) != self.settings.vk_owner_id:
                raise ValueError('invalid source identity')
            result.append(int(match[2]))
        return result

    def discover(self, keys, start=None, end=None):
        ids = self._ids(keys)
        owner = self.settings.vk_owner_id
        new = 0
        with self.db.session() as s:
            for i in range(0, len(ids), 500):
                batch = ids[i:i+500]
                rows = [dict(source='vk', owner_id=owner, post_id=n, source_url=f'https://vk.ru/wall{owner}_{n}', status='discovered') for n in batch]
                stmt = insert(SourcePost).values(rows).on_conflict_do_nothing(index_elements=['source', 'owner_id', 'post_id'])
                inserted = set(s.scalars(stmt.returning(SourcePost.id)).all())
                new += len(inserted)
                from sqlalchemy import update
                s.execute(update(SourcePost).where(SourcePost.source == 'vk', SourcePost.owner_id == owner,
                                                   SourcePost.post_id.in_(batch)).values(last_seen_at=func.now()))
                if start is not None and end is not None:
                    posts = s.scalars(select(SourcePost).where(SourcePost.source == 'vk', SourcePost.owner_id == owner,
                                                              SourcePost.post_id.in_(batch)).with_for_update()).all()
                    for post in posts:
                        snapshot = dict(post.snapshot or {})
                        meta = dict(snapshot.get('_sync') or {})
                        # Existing pre-context queue rows must remain ambiguous.
                        if post.id not in inserted and 'intervals' not in meta:
                            continue
                        ranges = [(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in meta.get('intervals', [])]
                        ranges.append((start, end))
                        merged = []
                        for left, right in sorted(ranges):
                            if merged and left <= merged[-1][1]:
                                merged[-1] = (merged[-1][0], max(merged[-1][1], right))
                            else:
                                merged.append((left, right))
                        meta['intervals'] = [[a.isoformat(), b.isoformat()] for a, b in merged]
                        snapshot['_sync'] = meta
                        post.snapshot = snapshot
        return new

    def intervals(self, key):
        post_id, = self._ids((key,))
        with self.db.session() as s:
            post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk', SourcePost.owner_id == self.settings.vk_owner_id,
                                                     SourcePost.post_id == post_id))
            ranges = ((post.snapshot or {}).get('_sync') or {}).get('intervals', []) if post else []
            return [(datetime.fromisoformat(a), datetime.fromisoformat(b)) for a, b in ranges]

    def candidates(self, keys, limit):
        ids = self._ids(keys)
        owner = self.settings.vk_owner_id
        # Rotate eligible work by last processing time to prevent starvation.
        eligible = or_(SourcePost.status.in_(('discovered', 'retryable_error')),
                       SourcePost.last_seen_at > SourcePost.updated_at,
                       SourcePost.next_retry_at <= func.now(), SourcePost.post_id.in_(ids))
        with self.db.session() as s:
            posts = s.scalars(select(SourcePost.post_id).where(
                SourcePost.source == 'vk', SourcePost.owner_id == owner, eligible,
                SourcePost.status.not_in(('writing', 'wp_uncertain', 'excluded', 'pending')),
                or_(SourcePost.next_retry_at.is_(None), SourcePost.next_retry_at <= func.now()),
            ).order_by(SourcePost.updated_at, SourcePost.id).limit(limit)).all()
            return [f'vk:{owner}_{n}' for n in posts]

    def pending_count(self, keys):
        with self.db.session() as s:
            return s.scalar(select(func.count()).select_from(SourcePost).where(
                SourcePost.source == 'vk', SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.status.not_in(('writing', 'wp_uncertain', 'excluded', 'pending')),
                or_(SourcePost.next_retry_at.is_(None), SourcePost.next_retry_at < RETRY_EXHAUSTED),
                or_(SourcePost.status.in_(('discovered', 'retryable_error')),
                    SourcePost.last_seen_at > SourcePost.updated_at, SourcePost.next_retry_at.is_not(None))))

    def exhausted_count(self):
        with self.db.session() as s:
            return s.scalar(select(func.count()).select_from(SourcePost).where(
                SourcePost.source == 'vk', SourcePost.owner_id == self.settings.vk_owner_id,
                SourcePost.next_retry_at == RETRY_EXHAUSTED))

    def save_post(self, key, extraction):
        post_id, = self._ids((key,))
        with self.db.session() as s:
            post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk', SourcePost.owner_id == self.settings.vk_owner_id,
                                                     SourcePost.post_id == post_id).with_for_update())
            if post is None:
                raise RuntimeError('missing discovery')
            post.updated_at = datetime.now(timezone.utc)
            if post.status in ('writing', 'wp_uncertain', 'excluded', 'pending') or (post.snapshot or {}).get('legacy_record'):
                return
            data = extraction.data
            snapshot = dict(post.snapshot or {})
            meta = dict(snapshot.get('_sync') or {})
            if data is None:
                if extraction.status == 'retryable_error':
                    attempts = int(meta.get('read_failures', 0)) + 1
                    meta['read_failures'] = attempts
                    if attempts >= 5:
                        post.next_retry_at = RETRY_EXHAUSTED
                        meta['read_issue'] = 'read retry limit reached; operator review required'
                        if post.content_hash is None:
                            post.status, post.reason = 'review', meta['read_issue']
                    else:
                        delay = 60 * (2 ** (attempts - 1)) * random.uniform(0.8, 1.2)
                        post.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
                        if post.content_hash is None:
                            post.status, post.reason = extraction.status, extraction.reason
                    snapshot['_sync'] = meta
                    post.snapshot = snapshot
                else:
                    post.next_retry_at = None
                    meta.pop('read_failures', None)
                    meta.pop('read_issue', None)
                    post.snapshot = {**snapshot, '_sync': meta}
                    if post.content_hash is None:
                        post.status, post.reason = extraction.status, extraction.reason
                return
            post.next_retry_at = None
            meta.pop('read_failures', None)
            meta.pop('read_issue', None)
            post.snapshot = {**snapshot, '_sync': meta}
            digest, body_hash = content_hashes(data)
            changed = (post.content_hash and (post.content_hash != digest or
                       (post.snapshot or {}).get('published_at') != data.get('published_at')))
            if changed or post.status in ('done', 'source_changed', 'duplicate_candidate'):
                if changed or (post.status == 'done' and not post.content_hash):
                    post.status, post.reason = 'source_changed', 'source observation requires editorial comparison'
                    post.snapshot = {**(post.snapshot or {}), '_sync': meta, 'observed_change': data}
                return
            post.content_hash, post.body_hash = digest, body_hash
            post.title, post.body_text = data.get('title'), data.get('text')
            post.snapshot, post.status, post.reason = {**data, '_sync': meta}, extraction.status, extraction.reason or None
            post.date_source = data.get('date_source')
            post.date_raw = data.get('published_at') or data.get('date_raw')
            if data.get('published_at'):
                observed = datetime.fromisoformat(data['published_at'])
                post.source_published_at = observed if observed.utcoffset() is not None else None
            s.execute(delete(PostMedia).where(PostMedia.source_post_id == post.id))
            for position, medium in enumerate(data.get('photos', []) + data.get('videos', []), 1):
                s.add(PostMedia(source_post_id=post.id, kind=medium['type'], position=position,
                                vk_owner_id=medium['owner_id'], vk_media_id=medium['media_id'],
                                embed_url=medium.get('embed_url_candidate')))

    def complete_scan(self, run_id, end):
        with self.db.session() as s:
            row = s.scalar(select(SyncCheckpoint).where(SyncCheckpoint.source == 'vk', SyncCheckpoint.owner_id == self.settings.vk_owner_id))
            if row is None:
                s.add(SyncCheckpoint(source='vk', owner_id=self.settings.vk_owner_id, last_complete_scan_at=end, run_id=run_id))
            elif end > row.last_complete_scan_at:
                row.last_complete_scan_at, row.run_id = end, run_id


@contextmanager
def _vk_session(settings):
    with browser_page(settings, 'vk') as page:
        yield VKAdapter(page=page, community_url=settings.vk_community_url, owner=settings.vk_owner_id)


def _scan(store, vk, start, end, limit, dry_run, lock):
    lock.assert_held()
    result = vk.scan(start, end)
    keys = tuple(dict.fromkeys(result.posts))
    lock.assert_held()
    new = 0 if dry_run else store.discover(keys, start, end)
    stop = getattr(result, 'stop_status', None)
    if stop:
        return RunResult(stop, len(keys), result.reason, new)
    lock.assert_held()
    candidates = keys[:limit] if dry_run else store.candidates(keys, limit)
    counters = dict(ready=0, review=0, skipped=0)
    failed = False
    for key in candidates:
        lock.assert_held()
        extraction = vk.extract(key)
        if extraction.status in ('auth_required', 'access_restricted'):
            return RunResult(extraction.status, len(keys), extraction.reason, new, **counters)
        data = extraction.data or {}
        if data.get('published_at'):
            stamp = datetime.fromisoformat(data['published_at'])
            lock.assert_held()
            intervals = [(start, end)] if dry_run else store.intervals(key)
            if stamp.utcoffset() is not None:
                if not intervals:
                    extraction = ExtractResult('review', data, 'discovery interval unavailable; manual review required')
                elif not any(left <= stamp < right for left, right in intervals):
                    extraction = ExtractResult('outside', data, 'source date outside discovery intervals')
        if not dry_run:
            lock.assert_held()
            store.save_post(key, extraction)
        if extraction.status == 'retryable_error':
            failed = True
        if extraction.status in ('ready', 'review'):
            counters[extraction.status] += 1
        elif extraction.status in ('skipped_editorial', 'outside'):
            counters['skipped'] += 1
    lock.assert_held()
    pending = len(keys) > limit if dry_run else store.pending_count(keys)
    if not dry_run:
        lock.assert_held()
        counters['review'] += store.exhausted_count()
    if not result.complete or pending or failed:
        return RunResult('incomplete', len(keys), result.reason or 'discovered posts remain queued', new, **counters)
    status = 'review' if counters['review'] else ('processed' if new or candidates else 'no_new_posts')
    return RunResult(status, len(keys), '', new, **counters)


def run_once(settings, db, vk=None, *, store=None, trigger='manual', dry_run=False, limit=None, now=None, start=None, end=None):
    store = store or RuntimeStore(db, settings)
    now = now or datetime.now(timezone.utc)
    run_id = store.start_run(trigger, settings.browser_mode)
    result = RunResult('error', reason='synchronization failed; check configuration and access')
    try:
        with db.run_lock() as lock:
            if not lock:
                result = RunResult('skipped_locked', reason='another run holds the lock')
            else:
                lock.assert_held()
                checkpoint = store.checkpoint()
                start = start or (max(settings.initial_scan_from, checkpoint - timedelta(hours=settings.lookback_hours)) if checkpoint else settings.initial_scan_from)
                end = end or now
                lock.assert_held()
                with (nullcontext(vk) if vk is not None else _vk_session(settings)) as scanner:
                    scanned = _scan(store, scanner, start, end, min(limit or settings.max_posts_per_run, settings.max_posts_per_run), dry_run, lock)
                if scanned.status in ('review', 'processed', 'no_new_posts') and not dry_run and trigger != 'backfill':
                    lock.assert_held()
                    store.complete_scan(run_id, end)
                result = scanned
    finally:
        store.finish_run(run_id, result.status, result.discovered, result.reason, result.new, result.ready, result.review, result.skipped)
    return result
