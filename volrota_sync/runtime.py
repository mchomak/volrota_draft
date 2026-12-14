"""Read-only synchronization under the PostgreSQL advisory lock."""
from contextlib import contextmanager, nullcontext
from collections import Counter
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html import unescape
import json
import re
import random
import unicodedata

from sqlalchemy import delete, func, or_, select
from sqlalchemy.dialects.postgresql import insert

from .adapters.vk import ExtractResult, ScanObservation, VKAdapter
from .browser import browser_page
from .models import PostMedia, ScanReconciliation, SourcePost, SyncAnchor, SyncCheckpoint, SyncRun, WpMapping

RETRY_EXHAUSTED = datetime.max.replace(tzinfo=timezone.utc)
PHOTOS_PENDING = 'photos pending verification'
WP_ABSENCE_UNCERTAIN = 'WordPress duplicate check did not establish absence; manual review required'


@dataclass(frozen=True)
class RunResult:
    status: str
    discovered: int = 0
    reason: str = ''
    new: int = 0
    ready: int = 0
    review: int = 0
    skipped: int = 0
    api_calls: int = 0
    api_budget_used: int = 0
    api_budget_remaining: int | None = None


def validated_anchor(key, initial_from, timezone_name, extraction):
    """Establish an initial anchor only from a matching VK timestamp."""
    from zoneinfo import ZoneInfo
    if not re.fullmatch(r'vk:-[1-9]\d*_[1-9]\d*', key):
        raise ValueError('invalid anchor identity')
    data = extraction.data or {}
    if data.get('post_id') != key[3:] or data.get('date_source') != 'vk_wall_timestamp':
        raise ValueError('anchor identity or exact date unverified')
    try:
        stamp = datetime.fromisoformat(data['published_at'])
        zone = ZoneInfo(timezone_name)
        if stamp.utcoffset() is None or initial_from.utcoffset() is None:
            raise ValueError()
        if stamp.astimezone(zone).date() != initial_from.astimezone(zone).date():
            raise ValueError()
    except (KeyError, TypeError, ValueError):
        raise ValueError('anchor date does not match configured calendar boundary') from None
    return ScanObservation(key, 'https://vk.ru/wall' + key[3:], stamp.astimezone(timezone.utc))


@dataclass(frozen=True)
class Reconciliation:
    anchor: object
    uncovered: tuple
    matches: tuple


def reconcile_sequence(observations, checks):
    """Compute the contiguous confirmed prefix; later matches never close a gap."""
    def order(post):
        match = re.fullmatch(r'vk:-[1-9]\d*_([1-9]\d*)', post.key)
        if not match or post.published_at.utcoffset() is None:
            raise ValueError('invalid observed identity or date')
        return post.published_at.astimezone(timezone.utc), int(match.group(1))
    ordered = sorted(observations, key=order)
    if not ordered or len({post.key for post in ordered}) != len(ordered):
        raise ValueError('missing or duplicate observations')
    anchor = ordered[0]
    uncovered, matches = [], []
    contiguous = True
    for post in ordered:
        status = checks.get(post.key, 'uncertain')
        if status == 'match':
            matches.append(post)
            if contiguous:
                anchor = post
        else:
            contiguous = False
            uncovered.append(post)
    return Reconciliation(anchor, tuple(uncovered), tuple(matches))


def _normalized(value):
    return ' '.join(unicodedata.normalize('NFC', unescape(value or '')).split())


def content_hashes(data):
    body = _normalized(data.get('text'))
    parts = [_normalized(data.get('title')), body, [_normalized(t) for t in data.get('hashtags', [])],
             [(m['type'], m['owner_id'], m['media_id']) for m in data.get('photos', []) + data.get('videos', [])]]
    encoded = json.dumps(parts, ensure_ascii=False, separators=(',', ':')).encode()
    return sha256(encoded).hexdigest(), sha256(body.encode()).hexdigest()


def media_order(data):
    """Return proven combined attachment order, or None for ambiguous old snapshots."""
    media = data.get('photos', []) + data.get('videos', [])
    positions = [item.get('order') for item in media]
    if any(type(position) is not int for position in positions) or sorted(positions) != list(range(1, len(media) + 1)):
        return None
    return tuple((item['type'], item['owner_id'], item['media_id'])
                 for item in sorted(media, key=lambda item: item['order']))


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

    @staticmethod
    def _validate_anchor_mappings(session, anchor):
        for mapping_id in (anchor.wp_mapping_id, anchor.latest_published_mapping_id):
            mapping = session.get(WpMapping, mapping_id) if mapping_id else None
            if mapping and mapping.status == 'matched' and (mapping.verification or {}).get('identity_method') != 'source_marker':
                raise ValueError('stored anchor or published match requires operator review')

    def anchor(self):
        with self.db.session() as s:
            row = s.execute(select(SyncAnchor, SourcePost).join(SourcePost, SyncAnchor.source_post_id == SourcePost.id).where(
                SyncAnchor.source == 'vk', SyncAnchor.owner_id == self.settings.vk_owner_id)).first()
            if row is None:
                return None
            anchor, post = row
            self._validate_anchor_mappings(s, anchor)
            if post.owner_id != self.settings.vk_owner_id or post.source_published_at is None:
                raise ValueError('stored anchor is inconsistent')
            return ScanObservation(f'vk:{post.owner_id}_{post.post_id}', post.source_url, post.source_published_at)

    def initialize_anchor(self, observation):
        post_id, = self._ids((observation.key,))
        if observation.url != 'https://vk.ru/wall' + observation.key[3:] or observation.published_at.utcoffset() is None:
            raise ValueError('invalid anchor observation')
        with self.db.session() as s:
            existing = s.scalar(select(SyncAnchor).where(SyncAnchor.source == 'vk',
                SyncAnchor.owner_id == self.settings.vk_owner_id).with_for_update())
            post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.post_id == post_id).with_for_update())
            if existing is not None:
                if post is None or existing.source_post_id != post.id or post.source_published_at != observation.published_at:
                    raise ValueError('anchor replacement requires an explicit operator action')
                return
            if post is None:
                post = SourcePost(source='vk', owner_id=self.settings.vk_owner_id, post_id=post_id,
                                  source_url=observation.url, status='discovered')
                s.add(post)
                s.flush()
            if post.source_published_at is not None and post.source_published_at != observation.published_at:
                raise ValueError('anchor date conflicts with stored observation')
            post.source_published_at = observation.published_at
            post.date_source = 'vk_wall_timestamp'
            s.add(SyncAnchor(source='vk', owner_id=self.settings.vk_owner_id, source_post_id=post.id))

    def verified_mapping_ids(self, keys):
        ids = self._ids(keys)
        with self.db.session() as s:
            rows = s.execute(select(SourcePost.post_id, WpMapping.id, WpMapping.status, WpMapping.verification).join(WpMapping, WpMapping.source_post_id == SourcePost.id).where(
                SourcePost.source == 'vk', SourcePost.owner_id == self.settings.vk_owner_id,
                SourcePost.post_id.in_(ids), WpMapping.target_site == self.settings.wp_base_url.rstrip('/'),
                WpMapping.status.in_(('done', 'matched')), WpMapping.verified_at.is_not(None), WpMapping.wp_post_id.is_not(None))).all()
            return {f'vk:{self.settings.vk_owner_id}_{post_id}': mapping_id
                    for post_id, mapping_id, status, verification in rows
                    if status == 'done' or (verification or {}).get('identity_method') == 'source_marker'}

    def record_observations(self, observations):
        """Keep exact feed timestamps even when the overall traversal is incomplete."""
        with self.db.session() as s:
            for observation in observations:
                post_id, = self._ids((observation.key,))
                if observation.url != 'https://vk.ru/wall' + observation.key[3:] or observation.published_at.utcoffset() is None:
                    raise ValueError('invalid scan observation')
                post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                    SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.post_id == post_id).with_for_update())
                if post is None or (post.source_published_at is not None and post.source_published_at != observation.published_at):
                    raise ValueError('missing post or conflicting date')
                post.source_published_at = observation.published_at
                post.date_source = 'vk_wall_timestamp'

    def commit_reconciliation(self, run_id, end, scan, checks):
        """Commit a proven scan and its complete reconciliation in one transaction."""
        if not scan.complete or not scan.reached_anchor or end.utcoffset() is None:
            raise ValueError('scan completeness not proven')
        observations = scan.observations
        if set(checks) != {o.key for o in observations} or set(scan.posts) != set(checks):
            raise ValueError('incomplete reconciliation')
        with self.db.session() as s:
            anchor = s.scalar(select(SyncAnchor).where(SyncAnchor.source == 'vk',
                SyncAnchor.owner_id == self.settings.vk_owner_id).with_for_update())
            if anchor is None:
                raise ValueError('explicit anchor required')
            self._validate_anchor_mappings(s, anchor)
            old = s.get(SourcePost, anchor.source_post_id)
            if old is None or scan.reached_anchor != f'vk:{old.owner_id}_{old.post_id}':
                raise ValueError('scan did not reach current anchor')
            ordered = sorted(observations, key=lambda item: (item.published_at, int(item.key.split('_')[1])))
            if (not ordered or ordered[0].key != scan.reached_anchor
                    or ordered[0].published_at != old.source_published_at):
                raise ValueError('scan boundary is inconsistent')
            resolved, selected = {}, {}
            for observation in ordered:
                post_id, = self._ids((observation.key,))
                if observation.url != 'https://vk.ru/wall' + observation.key[3:] or observation.published_at.utcoffset() is None or observation.published_at >= end:
                    raise ValueError('invalid scan observation')
                post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                    SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.post_id == post_id).with_for_update())
                if post is None or (post.source_published_at is not None and post.source_published_at != observation.published_at):
                    raise ValueError('missing post or conflicting date')
                post.source_published_at = observation.published_at
                post.date_source = 'vk_wall_timestamp'
                check = checks[observation.key]
                status, evidence = check[:2]
                reason = check[2] if len(check) > 2 else None
                if status not in ('match', 'absent', 'uncertain', 'candidate'):
                    raise ValueError('invalid reconciliation result')
                from .adapters.wordpress import ExactResult
                mapping = s.get(WpMapping, evidence) if type(evidence) is int else None
                if status == 'match' and isinstance(evidence, ExactResult):
                    from urllib.parse import urlsplit
                    from uuid import uuid4
                    site, link = urlsplit(self.settings.wp_base_url), urlsplit(evidence.wp_url or '')
                    if (evidence.status != 'match' or evidence.source_key != observation.key
                            or type(evidence.wp_id) is not int or evidence.wp_id <= 0
                            or evidence.wp_status not in ('publish', 'draft', 'pending', 'future', 'private', 'trash')
                            or evidence.identity_method != 'source_marker'
                            or site.scheme != link.scheme or site.netloc != link.netloc or link.fragment
                            or (evidence.wp_status == 'publish' and (evidence.published_at is None or evidence.published_at.utcoffset() is None))):
                        raise ValueError('invalid exact marker evidence')
                    site_name = self.settings.wp_base_url.rstrip('/')
                    existing = s.scalar(select(WpMapping).where(WpMapping.source_post_id == post.id,
                        WpMapping.target_site == site_name).with_for_update())
                    remote = s.scalar(select(WpMapping).where(WpMapping.target_site == site_name,
                        WpMapping.wp_post_id == evidence.wp_id).with_for_update())
                    if post.status in ('writing', 'wp_uncertain') or existing is not None or remote is not None:
                        status, evidence = 'uncertain', None
                        reason = ('existing WordPress write or identity conflict requires operator review')
                    else:
                        mapping = WpMapping(source_post_id=post.id, target_site=site_name,
                            wp_post_id=evidence.wp_id, wp_url=evidence.wp_url, status='matched', intent_id=uuid4(),
                            remote_marker=observation.key, verified_at=datetime.now(timezone.utc),
                            verification={'identity_method': evidence.identity_method, 'status': evidence.wp_status,
                                          'wp_published_at': evidence.published_at.isoformat() if evidence.published_at else None})
                        s.add(mapping)
                        s.flush()
                if (status == 'match' and mapping is not None and mapping.status == 'matched'
                        and (mapping.verification or {}).get('identity_method') != 'source_marker'):
                    status, evidence, mapping = 'uncertain', None, None
                    reason = 'previous WordPress link evidence requires operator review'
                if post.status in ('writing', 'wp_uncertain'):
                    status, evidence, mapping = 'uncertain', None, None
                    reason = 'unfinished WordPress write requires operator review'
                if status == 'match':
                    if (mapping is None or mapping.source_post_id != post.id or mapping.verified_at is None
                            or mapping.wp_post_id is None or mapping.status not in ('done', 'matched')
                            or mapping.target_site != self.settings.wp_base_url.rstrip('/')):
                        raise ValueError('match is not a verified mapping')
                    details = mapping.verification or {}
                    if details.get('status') == 'publish' and details.get('wp_published_at'):
                        published = datetime.fromisoformat(details['wp_published_at'])
                        if published.utcoffset() is None:
                            raise ValueError('published WordPress date lacks timezone')
                        if anchor.latest_published_at is None or published > anchor.latest_published_at:
                            anchor.latest_published_mapping_id, anchor.latest_published_at = mapping.id, published
                elif evidence is not None:
                    raise ValueError('unconfirmed result has a mapping')
                s.add(ScanReconciliation(run_id=run_id, source_post_id=post.id, result=status,
                                         wp_mapping_id=mapping.id if mapping else None, reason=reason))
                resolved[observation.key] = status
                selected[observation.key] = (post, mapping)
            decision = reconcile_sequence(observations, resolved)
            selected_post, selected_mapping = selected[decision.anchor.key]
            anchor.source_post_id = selected_post.id
            anchor.wp_mapping_id = selected_mapping.id if selected_mapping else None
            anchor.last_complete_scan_at = end
        return resolved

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
        # A fresh sighting queues a recheck, but does not erase the previous read.
        with self.db.session() as s:
            return s.scalar(select(func.count()).select_from(SourcePost).where(
                SourcePost.source == 'vk', SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.status.not_in(('writing', 'wp_uncertain', 'excluded', 'pending')),
                or_(SourcePost.next_retry_at.is_(None), SourcePost.next_retry_at < RETRY_EXHAUSTED),
                or_(SourcePost.status.in_(('discovered', 'retryable_error')),
                    SourcePost.next_retry_at.is_not(None))))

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
            if data is not None and post.date_source == 'vk_wall_timestamp' and post.source_published_at is not None:
                try:
                    extracted_date = datetime.fromisoformat(data.get('published_at') or '')
                except (TypeError, ValueError):
                    extracted_date = None
                if (extracted_date is None or extracted_date.utcoffset() is None
                        or extracted_date != post.source_published_at):
                    post.next_retry_at = None
                    post.status = 'source_changed' if post.status in ('done', 'source_changed') else 'review'
                    post.reason = (extraction.reason if not extraction.observation_complete and extraction.status != 'ready' and extraction.reason
                                   else 'extracted source date conflicts with proven feed date; manual review required')
                    post.snapshot = {**snapshot, '_sync': meta, 'observed_change': data}
                    return
            observation_complete = extraction.observation_complete or extraction.status == 'ready'
            confirmed = post.content_hash and (post.status in ('ready', 'skipped_editorial') or meta.get('ready_after_photos')
                                               or meta.get('confirmed_extraction'))
            if (extraction.status in ('review', 'outside') and confirmed and not observation_complete
                    and post.status not in ('done', 'source_changed', 'duplicate_candidate')):
                post.next_retry_at = None
                meta.pop('read_failures', None)
                meta.pop('read_issue', None)
                meta['confirmed_extraction'] = True
                post.status, post.reason = 'review', extraction.reason or 'source observation requires review'
                post.snapshot = {**snapshot, '_sync': meta, 'observed_change': data}
                return
            if data is None:
                if extraction.status in ('auth_required', 'access_restricted', 'budget_exhausted'):
                    meta['read_issue'] = extraction.reason or 'VK access requires operator review'
                    if post.status not in ('done', 'source_changed', 'duplicate_candidate'):
                        post.status, post.reason = 'review', meta['read_issue']
                    post.next_retry_at = None
                    post.snapshot = {**snapshot, '_sync': meta}
                    return
                if extraction.status == 'retryable_error':
                    attempts = int(meta.get('read_failures', 0)) + 1
                    meta['read_failures'] = attempts
                    if attempts >= 5:
                        post.next_retry_at = RETRY_EXHAUSTED
                        meta['read_issue'] = 'read retry limit reached; operator review required'
                        if post.status not in ('done', 'source_changed', 'duplicate_candidate'):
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
            if post.status in ('done', 'source_changed', 'duplicate_candidate'):
                previous_order = media_order(snapshot)
                observed_order = media_order(data)
                order_unknown = previous_order is None or observed_order is None
                changed = changed or order_unknown or previous_order != observed_order
                if changed or (post.status == 'done' and not post.content_hash):
                    post.status, post.reason = 'source_changed', 'source observation requires editorial comparison'
                    post.snapshot = {**(post.snapshot or {}), '_sync': meta, 'observed_change': data}
                return
            existing = s.scalars(select(PostMedia).where(PostMedia.source_post_id == post.id)
                                 .order_by(PostMedia.position, PostMedia.id)).all()
            counts = Counter((item['type'], item['owner_id'], item['media_id'])
                             for item in data.get('photos', []) + data.get('videos', []))
            for row in existing:
                identity = (row.kind, row.vk_owner_id, row.vk_media_id)
                if counts[identity]:
                    counts[identity] -= 1
                elif row.local_path or row.wp_attachment_id:
                    post.status, post.reason = 'review', 'removed media has retained files; manual review required'
                    post.snapshot = {**snapshot, '_sync': meta, 'observed_change': data}
                    return
            post.content_hash, post.body_hash = digest, body_hash
            post.title, post.body_text = data.get('title'), data.get('text')
            if observation_complete:
                meta['confirmed_extraction'] = True
            else:
                meta.pop('confirmed_extraction', None)
            wp_review = (post.status == 'review' and
                         (meta.get('wordpress_duplicate_check') or {}).get('status') not in (None, 'absent'))
            wp_reason = post.reason
            if wp_review and changed:
                meta['wordpress_duplicate_check_stale'] = True
            if extraction.status == 'ready' and data.get('photos'):
                meta['ready_after_photos'] = True
                previous_order = media_order(snapshot)
                same_media = previous_order is not None and previous_order == media_order(data)
                existing_photos = [row for row in existing if row.kind == 'photo']
                verified = (post.status == 'ready' and len(existing_photos) == len(data['photos'])
                            and all(row.download_status == 'downloaded' for row in existing_photos))
                if wp_review:
                    post.status, post.reason = 'review', wp_reason
                elif changed or not same_media or not verified:
                    post.status, post.reason = 'review', PHOTOS_PENDING
                post.snapshot = {**data, '_sync': meta}
            else:
                meta.pop('ready_after_photos', None)
                post.snapshot = {**data, '_sync': meta}
                if wp_review:
                    post.status, post.reason = 'review', wp_reason
                else:
                    post.status, post.reason = extraction.status, extraction.reason or None
            if post.date_source != 'vk_wall_timestamp':
                post.date_source = data.get('date_source')
            post.date_raw = data.get('published_at') or data.get('date_raw')
            observed = datetime.fromisoformat(data['published_at']) if data.get('published_at') else None
            post.source_published_at = observed if observed is not None and observed.utcoffset() is not None else None
            # Match repeated identities by occurrence, retaining IDs and download state.
            by_identity = {}
            for row in existing:
                by_identity.setdefault((row.kind, row.vk_owner_id, row.vk_media_id), []).append(row)
            media = data.get('photos', []) + data.get('videos', [])
            media = sorted(enumerate(media), key=lambda pair: (pair[1].get('order', pair[0] + 1), pair[0]))
            for position, (_, medium) in enumerate(media, 1):
                identity = (medium['type'], medium['owner_id'], medium['media_id'])
                matches = by_identity.get(identity, [])
                embed_url = medium.get('embed_url') if medium.get('embed_verified') is True else None
                if matches:
                    row = matches.pop(0)
                    row.position = position
                    row.embed_url = embed_url
                else:
                    s.add(PostMedia(source_post_id=post.id, kind=identity[0], position=position,
                                    vk_owner_id=identity[1], vk_media_id=identity[2],
                                    embed_url=embed_url))
            leftovers = [row for rows in by_identity.values() for row in rows]
            for row in leftovers:
                s.delete(row)
            return post.status == 'review' and post.reason == PHOTOS_PENDING

    def photo_candidates(self, limit):
        owner = self.settings.vk_owner_id
        has_photos = select(PostMedia.id).where(PostMedia.source_post_id == SourcePost.id,
                                                PostMedia.kind == 'photo').exists()
        with self.db.session() as s:
            rows = s.execute(select(SourcePost.post_id, SourcePost.source_published_at,
                                    SourcePost.title, SourcePost.body_text).where(
                SourcePost.source == 'vk', SourcePost.owner_id == owner,
                SourcePost.status == 'review', SourcePost.reason == PHOTOS_PENDING,
                SourcePost.source_published_at.is_not(None), SourcePost.next_retry_at.is_(None), has_photos,
                SourcePost.snapshot.contains({'_sync': {'ready_after_photos': True}}),
            ).order_by(SourcePost.source_published_at, SourcePost.post_id).limit(limit)).all()
            return [(f'vk:{owner}_{post_id}', stamp, title, body) for post_id, stamp, title, body in rows]

    def text_candidates(self, limit):
        has_photos = select(PostMedia.id).where(PostMedia.source_post_id == SourcePost.id,
                                                PostMedia.kind == 'photo').exists()
        with self.db.session() as s:
            rows = s.execute(select(SourcePost.post_id, SourcePost.source_published_at,
                                    SourcePost.title, SourcePost.body_text).where(
                SourcePost.source == 'vk', SourcePost.owner_id == self.settings.vk_owner_id,
                SourcePost.status == 'ready', SourcePost.source_published_at.is_not(None),
                SourcePost.next_retry_at.is_(None), ~has_photos,
            ).order_by(SourcePost.source_published_at, SourcePost.post_id).limit(limit)).all()
            return [(f'vk:{self.settings.vk_owner_id}_{post_id}', stamp, title, body)
                    for post_id, stamp, title, body in rows]

    def anchored_queue_state(self, key):
        post_id, = self._ids((key,))
        with self.db.session() as s:
            post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.post_id == post_id))
            if post is None:
                raise ValueError('missing discovered post')
            check = ((post.snapshot or {}).get('_sync') or {}).get('wordpress_duplicate_check') or {}
            return post.status, post.reason, check.get('status'), post.next_retry_at

    def source_review(self, key, reason):
        post_id, = self._ids((key,))
        with self.db.session() as s:
            post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.post_id == post_id).with_for_update())
            if post and post.status == 'ready':
                post.status, post.reason = 'review', reason

    def text_review(self, key, result):
        from dataclasses import asdict
        post_id, = self._ids((key,))
        with self.db.session() as s:
            post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.post_id == post_id).with_for_update())
            if post and post.status == 'ready':
                snapshot = dict(post.snapshot or {})
                meta = dict(snapshot.get('_sync') or {})
                meta['wordpress_duplicate_check'] = asdict(result)
                snapshot['_sync'] = meta
                post.snapshot = snapshot
                if result.status != 'absent':
                    post.status = 'review'
                    post.reason = ('WordPress source marker matched; exact identity requires recheck'
                                   if result.status == 'match' else WP_ABSENCE_UNCERTAIN)

    def photo_review(self, key, result):
        post_id, = self._ids((key,))
        with self.db.session() as s:
            post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.post_id == post_id).with_for_update())
            if post and post.status == 'review' and post.reason == PHOTOS_PENDING:
                from dataclasses import asdict
                snapshot = dict(post.snapshot or {})
                meta = dict(snapshot.get('_sync') or {})
                meta['wordpress_duplicate_check'] = asdict(result)
                snapshot['_sync'] = meta
                post.snapshot = snapshot
                if result.status != 'absent':
                    post.reason = ('WordPress source marker matched; exact identity requires recheck'
                                   if result.status == 'match' else WP_ABSENCE_UNCERTAIN)

    def download_photos(self, key, adapter, lock):
        """Persist expected bytes before writing, then verify the file before readiness."""
        from . import media
        post_id, = self._ids((key,))
        lock.assert_held()
        with self.db.session() as s:
            post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                SourcePost.owner_id == self.settings.vk_owner_id, SourcePost.post_id == post_id))
            if post is None or post.status in ('done', 'writing', 'wp_uncertain', 'excluded', 'pending', 'source_changed'):
                raise ValueError('post unavailable for photo download')
            db_post_id = post.id
            rows = s.scalars(select(PostMedia).where(PostMedia.source_post_id == post.id,
                PostMedia.kind == 'photo').order_by(PostMedia.position, PostMedia.id)).all()
            ids = [row.id for row in rows]
        downloaded = failed = 0
        for row_id in ids:
            lock.assert_held()
            try:
                with self.db.session() as s:
                    row = s.get(PostMedia, row_id)
                    owner, identity = row.vk_owner_id, row.vk_media_id
                    expected = (media.ImageDetails(row.file_size, row.sha256, row.content_type)
                                if row.file_size and row.sha256 and row.content_type else None)
                root, destination = media.media_path(self.settings.media_dir, db_post_id, row_id)
                if destination.exists():
                    if expected is None or destination.stat().st_size != expected.size:
                        raise media.MediaError('unverified existing photo')
                    body = destination.read_bytes()
                    if media.inspect_image(body, expected.content_type, expected.size) != expected:
                        raise media.MediaError('existing photo differs from recorded checksum')
                else:
                    body, expected = adapter.photo(key, owner, identity)
                    lock.assert_held()
                    with self.db.session() as s:
                        row = s.get(PostMedia, row_id, with_for_update=True)
                        row.file_size, row.sha256, row.content_type = expected.size, expected.sha256, expected.content_type
                        row.download_status = 'downloading'
                        row.local_path = destination.relative_to(root).as_posix()
                    lock.assert_held()
                    media.store_image(self.settings.media_dir, db_post_id, row_id, body, expected)
                    if (not destination.is_file() or destination.is_symlink()
                            or destination.stat().st_size != expected.size
                            or media.inspect_image(destination.read_bytes(), expected.content_type, expected.size) != expected):
                        raise media.MediaError('stored photo failed integrity verification')
                lock.assert_held()
                with self.db.session() as s:
                    row = s.get(PostMedia, row_id, with_for_update=True)
                    if (row.file_size, row.sha256, row.content_type) != (expected.size, expected.sha256, expected.content_type):
                        raise media.MediaError('photo metadata changed')
                    row.local_path = destination.relative_to(root).as_posix()
                    row.download_status = 'downloaded'
                downloaded += 1
            except media.PhotoAccessError as exc:
                lock.assert_held()
                with self.db.session() as s:
                    row = s.get(PostMedia, row_id, with_for_update=True)
                    row.download_status = 'failed'
                    post = s.get(SourcePost, db_post_id, with_for_update=True)
                    post.status, post.reason = 'review', f'VK photo access stopped: {exc.status}'
                exc.downloaded, exc.failed = downloaded, failed + 1
                raise
            except (media.MediaError, OSError):
                lock.assert_held()
                with self.db.session() as s:
                    row = s.get(PostMedia, row_id, with_for_update=True)
                    row.download_status = 'failed'
                    post = s.get(SourcePost, db_post_id, with_for_update=True)
                    post.status, post.reason = 'review', 'photo unavailable or failed integrity verification'
                failed += 1
        if ids and not failed:
            lock.assert_held()
            with self.db.session() as s:
                post = s.get(SourcePost, db_post_id, with_for_update=True)
                meta = (post.snapshot or {}).get('_sync', {})
                if meta.get('ready_after_photos') and post.status == 'review' and post.reason == PHOTOS_PENDING:
                    post.status, post.reason = 'ready', None
        return downloaded, failed

    def complete_scan(self, run_id, end):
        with self.db.session() as s:
            row = s.scalar(select(SyncCheckpoint).where(SyncCheckpoint.source == 'vk', SyncCheckpoint.owner_id == self.settings.vk_owner_id))
            if row is None:
                s.add(SyncCheckpoint(source='vk', owner_id=self.settings.vk_owner_id, last_complete_scan_at=end, run_id=run_id))
            elif end > row.last_complete_scan_at:
                row.last_complete_scan_at, row.run_id = end, run_id


@contextmanager
def _vk_session(settings, db=None, run_id=None):
    """VK reads use the service API; Chromium is reserved for WordPress."""
    reserve = None
    if db is not None:
        from .vk_budget import reserve_vk_api_call
        reserve = lambda method: reserve_vk_api_call(db, settings, method, run_id=run_id)
    adapter = VKAdapter(community_url=settings.vk_community_url, owner=settings.vk_owner_id,
                        service_key=settings.vk_service_key, api_version=settings.vk_api_version,
                        max_pages=settings.vk_api_max_pages, reserve_call=reserve)
    if db is not None:
        # A previously verified player URL is durable media metadata. Reuse it
        # only after binding it again to the exact API attachment identity.
        with db.session() as session:
            rows = session.execute(select(PostMedia.vk_owner_id, PostMedia.vk_media_id,
                                          PostMedia.embed_url).join(SourcePost).where(
                SourcePost.source == 'vk', SourcePost.owner_id == settings.vk_owner_id,
                PostMedia.kind == 'video', PostMedia.embed_url.is_not(None))).all()
        adapter.video_cache.update({(owner, media_id): player for owner, media_id, player in rows
                                    if owner is not None and media_id is not None and player})
    yield adapter


@contextmanager
def _wp_session(settings):
    from .adapters.wordpress import WordPressAdapter
    with browser_page(settings, 'wordpress') as page:
        yield WordPressAdapter(page=page, site=settings.wp_base_url)


def extract_one(settings, db, url):
    from .adapters.vk import normalize_post_url
    key = normalize_post_url(url, settings.vk_owner_id)
    store = RuntimeStore(db, settings)
    with db.run_lock() as lock:
        if not lock:
            raise RuntimeError('another run holds the lock')
        lock.assert_held()
        with _vk_session(settings, db) as adapter:
            result = adapter.extract(key)
            if result.status in ('auth_required', 'access_restricted', 'budget_exhausted'):
                return {'source_key': key, 'status': result.status, 'photos': 0, 'videos': 0,
                        'downloaded': 0, 'failed': 0}
            lock.assert_held()
            store.discover([key])
            store.save_post(key, result)
            post_id, = store._ids((key,))
            with db.session() as s:
                post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                    SourcePost.owner_id == settings.vk_owner_id, SourcePost.post_id == post_id))
                status = post.status
                preserved = 'observed_change' in (post.snapshot or {})
            downloaded = failed = 0
            stop_status = None
            if result.data and not preserved and status in ('ready', 'review', 'skipped_editorial'):
                from .media import PhotoAccessError
                try:
                    downloaded, failed = store.download_photos(key, adapter, lock)
                except PhotoAccessError as exc:
                    stop_status = exc.status
                    downloaded, failed = exc.downloaded, exc.failed
            lock.assert_held()
            with db.session() as s:
                post = s.scalar(select(SourcePost).where(SourcePost.source == 'vk',
                    SourcePost.owner_id == settings.vk_owner_id, SourcePost.post_id == post_id))
                rows = s.scalars(select(PostMedia).where(PostMedia.source_post_id == post.id)).all()
                return {'source_key': key, 'status': stop_status or post.status,
                        'photos': sum(row.kind == 'photo' for row in rows),
                        'videos': sum(row.kind == 'video' for row in rows),
                        'downloaded': downloaded, 'failed': failed}


def _extract_observation(store, vk, key, start, end, dry_run, lock):
    lock.assert_held()
    extraction = vk.extract(key)
    if extraction.status in ('auth_required', 'access_restricted', 'budget_exhausted'):
        return extraction
    data = extraction.data or {}
    published_at = data.get('published_at')
    stamp = datetime.fromisoformat(published_at) if published_at else None
    if stamp is not None and stamp.utcoffset() is not None:
        lock.assert_held()
        intervals = [(start, end)] if dry_run else store.intervals(key)
        observation_complete = getattr(extraction, 'observation_complete', False)
        if not intervals:
            return ExtractResult('review', data, 'discovery interval unavailable; manual review required',
                                 observation_complete=observation_complete)
        if not any(left <= stamp < right for left, right in intervals):
            return ExtractResult('outside', data, 'source date outside discovery intervals',
                                 observation_complete=observation_complete)
    elif extraction.status == 'ready' and data.get('photos'):
        return ExtractResult('review', data, 'exact source date unavailable; manual review required')
    return extraction


def _scan(store, vk, start, end, limit, dry_run, lock, wp_session=None, on_complete=None):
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
    observed_photos = set()
    for key in candidates:
        extraction = _extract_observation(store, vk, key, start, end, dry_run, lock)
        if extraction.status in ('auth_required', 'access_restricted', 'budget_exhausted'):
            return RunResult(extraction.status, len(keys), extraction.reason, new, **counters)
        pending_photo = False
        if not dry_run:
            lock.assert_held()
            pending_photo = store.save_post(key, extraction)
            if pending_photo:
                observed_photos.add(key)
        if extraction.status == 'retryable_error':
            failed = True
        if extraction.status in ('ready', 'review'):
            counters['review' if pending_photo else extraction.status] += 1
        elif extraction.status in ('skipped_editorial', 'outside'):
            counters['skipped'] += 1
    lock.assert_held()
    pending = len(keys) > limit if dry_run else store.pending_count(keys)
    if not dry_run:
        lock.assert_held()
        counters['review'] += store.exhausted_count()
    if not result.complete or pending or failed:
        return RunResult('incomplete', len(keys), result.reason or 'discovered posts remain queued', new, **counters)
    # Commit the VK observation window after the full queue is durable and
    # before opening WordPress for duplicate checks or transfer preparation.
    if not dry_run and on_complete is not None:
        lock.assert_held()
        on_complete()
    photo_candidates = store.photo_candidates(limit) if not dry_run and wp_session is not None else []
    prepared_photos = []
    for key, stamp, title, body in photo_candidates:
        if key not in observed_photos:
            counters['review'] += 1
            extraction = _extract_observation(store, vk, key, start, end, False, lock)
            if extraction.status in ('auth_required', 'access_restricted', 'budget_exhausted'):
                lock.assert_held()
                store.save_post(key, extraction)
                return RunResult(extraction.status, len(keys), extraction.reason, new, **counters)
            lock.assert_held()
            still_pending = store.save_post(key, extraction)
            if extraction.status == 'retryable_error':
                return RunResult('incomplete', len(keys), extraction.reason, new, **counters)
            if not still_pending:
                continue
            data = extraction.data or {}
            try:
                same_stamp = datetime.fromisoformat(data.get('published_at') or '') == stamp
            except (TypeError, ValueError):
                same_stamp = False
            if not same_stamp:
                return RunResult('incomplete', len(keys), 'source date changed; photo queue will be reordered', new, **counters)
            title, body = data.get('title'), data.get('text')
        prepared_photos.append((key, stamp, title, body))

    text_candidates = store.text_candidates(limit) if not dry_run and wp_session is not None else []
    prepared_text = []
    for key, stamp, title, body in text_candidates:
        lock.assert_held()
        extraction = _extract_observation(store, vk, key, start, end, False, lock)
        if extraction.status in ('auth_required', 'access_restricted', 'budget_exhausted'):
            lock.assert_held()
            store.save_post(key, extraction)
            return RunResult(extraction.status, len(keys), extraction.reason, new, **counters)
        if extraction.status != 'ready' or not extraction.data:
            lock.assert_held()
            store.save_post(key, extraction)
            failed = True
            continue
        data = extraction.data
        try:
            unchanged_date = datetime.fromisoformat(data.get('published_at') or '') == stamp
        except (TypeError, ValueError):
            unchanged_date = False
        if data.get('photos') or not unchanged_date:
            lock.assert_held()
            store.save_post(key, extraction)
            store.source_review(key, 'text source changed; recheck required')
            failed = True
            continue
        lock.assert_held()
        store.save_post(key, extraction)
        prepared_text.append((key, data))

    # No VK request may occur after this point. Persist all source rechecks
    # before opening WordPress, including for queue tails from older runs.
    if failed:
        return RunResult('incomplete', len(keys), 'source recheck incomplete', new, **counters)

    if prepared_photos:
        from .media import PhotoAccessError
        with wp_session() as wp:
            for key, stamp, title, body in prepared_photos:
                lock.assert_held()
                duplicate = wp.find(key, title or '', body or '')
                lock.assert_held()
                if duplicate.status == 'auth_required':
                    return RunResult('auth_required', len(keys), duplicate.reason, new, **counters)
                if duplicate.status != 'absent':
                    store.photo_review(key, duplicate)
                    continue
                try:
                    downloaded, photo_failures = store.download_photos(key, vk, lock)
                except PhotoAccessError as exc:
                    return RunResult(exc.status, len(keys), 'VK photo access stopped', new, **counters)
                if downloaded and not photo_failures:
                    counters['review'] -= 1
                    counters['ready'] += 1
    if prepared_text:
        with wp_session() as wp:
            for key, data in prepared_text:
                lock.assert_held()
                duplicate = wp.find(key, data.get('title') or '', data.get('text') or '')
                lock.assert_held()
                if duplicate.status == 'auth_required':
                    return RunResult('auth_required', len(keys), duplicate.reason, new, **counters)
                store.text_review(key, duplicate)
                if duplicate.status != 'absent':
                    counters['ready'] = max(0, counters['ready'] - 1)
                    counters['review'] += 1
    if failed:
        return RunResult('incomplete', len(keys), 'text source recheck incomplete', new, **counters)
    status = 'review' if counters['review'] else (
        'processed' if new or candidates or prepared_photos or prepared_text else 'no_new_posts')
    return RunResult(status, len(keys), '', new, **counters)


def _scan_anchored(store, vk, settings, end, dry_run, trigger, lock, run_id, wp_session, limit):
    """Keep observations while anchor traversal and reconciliation are unproven."""
    from zoneinfo import ZoneInfo
    from .adapters.vk import normalize_post_url
    anchor = store.anchor()
    if anchor is None:
        initial = settings.initial_scan_from.astimezone(ZoneInfo(settings.sync_timezone))
        start = initial.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        start = anchor.published_at
    if start >= end:
        return RunResult('incomplete', reason='anchor is not before scan end')
    lock.assert_held()
    if hasattr(vk, 'scan_anchor'):
        vk.scan_anchor = anchor.key if anchor is not None else None
    scanned = vk.scan(start, end)
    keys = tuple(dict.fromkeys(scanned.posts))
    lock.assert_held()
    new = 0 if dry_run else store.discover(keys, start, end)
    if not dry_run and scanned.observations:
        lock.assert_held()
        store.record_observations(scanned.observations)
    if scanned.stop_status:
        return RunResult(scanned.stop_status, len(keys), scanned.reason, new)
    if anchor is None:
        key = normalize_post_url(settings.initial_scan_anchor_url, settings.vk_owner_id)
        lock.assert_held()
        extraction = vk.extract(key)
        if extraction.status in ('auth_required', 'access_restricted', 'budget_exhausted'):
            return RunResult(extraction.status, len(keys), extraction.reason, new)
        try:
            anchor = validated_anchor(key, settings.initial_scan_from, settings.sync_timezone, extraction)
        except ValueError:
            return RunResult('incomplete', len(keys), 'initial anchor identity or date unverified', new)
        if not dry_run and trigger != 'backfill':
            lock.assert_held()
            store.initialize_anchor(anchor)
        return RunResult('incomplete', len(keys), 'initial anchor established; a new anchored traversal is required', new)
    if not scanned.complete or scanned.reached_anchor != anchor.key:
        return RunResult('incomplete', len(keys), scanned.reason or 'anchor traversal unverified', new)
    if dry_run or trigger == 'backfill':
        return RunResult('incomplete', len(keys), 'anchor reconciliation is read-only for this run', new)
    try:
        ordered = sorted(scanned.observations, key=lambda o: (o.published_at, int(o.key.split('_')[1])))
        if (not ordered or ordered[0] != anchor or len(keys) != len(ordered)
                or set(keys) != {observation.key for observation in ordered}):
            raise ValueError()
    except (ValueError, TypeError, IndexError):
        return RunResult('incomplete', len(keys), 'scan observations are inconsistent', new)
    lock.assert_held()
    mappings = store.verified_mapping_ids(keys)
    source_reads = {}
    now = datetime.now(timezone.utc)
    capture_limit = 0
    # MAX_POSTS_PER_RUN bounds post extraction/transfer work. Prepare only the
    # next eligible batch before WordPress; later eligible rows stay queued for
    # the following run.
    for observation in ordered:
        if observation.key in mappings:
            continue
        if hasattr(store, 'anchored_queue_state'):
            status, reason, duplicate_status, retry_at = store.anchored_queue_state(observation.key)
        else:
            status, reason, duplicate_status, retry_at = 'discovered', None, None, None
        if not (status in ('discovered', 'retryable_error')
                or (status == 'ready' and duplicate_status is None)
                or (status == 'review' and reason == PHOTOS_PENDING)):
            continue
        if retry_at is not None and retry_at > now:
            continue
        if capture_limit >= limit:
            break
        lock.assert_held()
        extraction = vk.extract(observation.key)
        lock.assert_held()
        store.save_post(observation.key, extraction)
        source_reads[observation.key] = extraction
        capture_limit += 1
        if extraction.status in ('auth_required', 'access_restricted', 'retryable_error', 'budget_exhausted'):
            status = 'incomplete' if extraction.status == 'retryable_error' else extraction.status
            return RunResult(status, len(keys), extraction.reason, new)
    # Source observations and queue state now survive a WordPress outage.
    lock.assert_held()
    store.complete_scan(run_id, end)
    checks = {}
    with wp_session() as wp:
        for observation in ordered:
            lock.assert_held()
            if observation.key in mappings:
                checks[observation.key] = ('match', mappings[observation.key])
                continue
            result = wp.find_exact(observation.key)
            if result.status == 'auth_required':
                return RunResult('auth_required', len(keys), result.reason, new)
            reason = result.reason or 'WordPress match is unresolved'
            if (any(getattr(result, field, None) is not None for field in ('wp_id', 'title_score', 'body_score')) or getattr(result, 'candidates', ())) and result.status != 'match':
                reason = json.dumps({field: getattr(result, field, None) for field in
                                     ('status', 'wp_id', 'wp_status', 'title_score', 'body_score', 'reason')},
                                    ensure_ascii=False, sort_keys=True)
            if getattr(result, 'candidates', ()) and result.status != 'match':
                details = json.loads(reason)
                details['candidates'] = result.candidates
                reason = json.dumps(details, ensure_ascii=False, sort_keys=True)
            checks[observation.key] = (('match', result) if result.status == 'match' else
                                       (result.status if result.status in ('absent', 'candidate') else 'uncertain', None, reason))
    lock.assert_held()
    resolved = store.commit_reconciliation(run_id, end, scanned, checks)
    resolved = resolved if resolved is not None else {key: value[0] for key, value in checks.items()}
    counters = dict(ready=0, review=0, skipped=0)
    processed = 0
    with wp_session() as wp:
        for observation in ordered:
            if resolved[observation.key] != 'absent':
                continue
            key = observation.key
            status, reason, duplicate_status, retry_at = store.anchored_queue_state(key)
            if not (status in ('discovered', 'retryable_error')
                    or (status == 'ready' and duplicate_status is None)
                    or (status == 'review' and reason == PHOTOS_PENDING)):
                continue
            if retry_at is not None and retry_at > datetime.now(timezone.utc):
                continue
            if processed >= limit:
                break
            processed += 1
            lock.assert_held()
            extraction = source_reads.get(key)
            if extraction is None:
                # The pre-WP batch reached MAX_POSTS_PER_RUN. Leave this row in
                # its durable queue state for the next run; never call VK here.
                break
            lock.assert_held()
            store.save_post(key, extraction)
            if extraction.status in ('auth_required', 'access_restricted', 'retryable_error', 'budget_exhausted'):
                return RunResult(extraction.status if extraction.status != 'retryable_error' else 'incomplete',
                                 len(keys), extraction.reason, new, **counters)
            status, reason, _, _ = store.anchored_queue_state(key)
            if status != 'ready' and not (status == 'review' and reason == PHOTOS_PENDING):
                counters['review' if status == 'review' else 'skipped'] += 1
                continue
            data = extraction.data or {}
            lock.assert_held()
            duplicate = wp.find(key, data.get('title') or '', data.get('text') or '')
            lock.assert_held()
            if status == 'ready':
                store.text_review(key, duplicate)
            else:
                store.photo_review(key, duplicate)
                if duplicate.status == 'absent':
                    from .media import PhotoAccessError
                    try:
                        store.download_photos(key, vk, lock)
                    except PhotoAccessError as exc:
                        return RunResult(exc.status, len(keys), 'VK photo access stopped', new, **counters)
            if duplicate.status == 'auth_required':
                return RunResult('auth_required', len(keys), duplicate.reason, new, **counters)
            status, _, _, _ = store.anchored_queue_state(key)
            counters['ready' if status == 'ready' else 'review'] += 1
    return RunResult('review' if any(status != 'match' for status in resolved.values()) else 'processed',
                     len(keys), '', new, **counters)


def run_once(settings, db, vk=None, *, store=None, wp=None, trigger='manual', dry_run=False, limit=None, now=None, start=None, end=None):
    store = store or RuntimeStore(db, settings)
    now = now or datetime.now(timezone.utc)
    run_id = store.start_run(trigger, settings.browser_mode)
    result = RunResult('error', reason='synchronization failed; check configuration and access')
    scanner = None
    try:
        with db.run_lock() as lock:
            if not lock:
                result = RunResult('skipped_locked', reason='another run holds the lock')
            else:
                lock.assert_held()
                end = end or now
                anchored = bool(getattr(settings, 'initial_scan_anchor_url', None)) and start is None
                if not anchored:
                    checkpoint = store.checkpoint()
                    start = start or (max(settings.initial_scan_from, checkpoint - timedelta(hours=settings.lookback_hours)) if checkpoint else settings.initial_scan_from)
                lock.assert_held()
                with (nullcontext(vk) if vk is not None else _vk_session(settings, db, run_id)) as scanner:
                    if anchored:
                        scanned = _scan_anchored(store, scanner, settings, end, dry_run, trigger, lock, run_id,
                                                 (lambda: nullcontext(wp)) if wp is not None else (lambda: _wp_session(settings)),
                                                 min(limit or settings.max_posts_per_run, settings.max_posts_per_run))
                    else:
                        scanned = _scan(store, scanner, start, end, min(limit or settings.max_posts_per_run, settings.max_posts_per_run), dry_run, lock,
                                        (lambda: nullcontext(wp)) if wp is not None else (lambda: _wp_session(settings)),
                                        on_complete=(lambda: store.complete_scan(run_id, end))
                                        if not dry_run and trigger != 'backfill' else None)
                result = scanned
                if hasattr(scanner, 'api_calls'):
                    from .vk_budget import budget_usage
                    used = budget_usage(db)
                    result = replace(result, api_calls=scanner.api_calls, api_budget_used=used,
                                     api_budget_remaining=max(0, settings.vk_api_budget_monthly - used))
    finally:
        store.finish_run(run_id, result.status, result.discovered, result.reason, result.new, result.ready, result.review, result.skipped)
    return result
