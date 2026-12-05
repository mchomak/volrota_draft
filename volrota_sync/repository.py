"""Durable intent operations. Call only while holding Database.run_lock()."""
from uuid import uuid4
from copy import deepcopy
import re
from datetime import datetime, timezone
from sqlalchemy import select
from .models import SourcePost, WpMapping

class UnresolvedWrite(RuntimeError): pass

def _validate_expectations(value):
    """Require explicit normalized expectations, including explicit empty media lists."""
    fields = {'date', 'category', 'tags', 'photos', 'cover', 'videos'}
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError('complete draft expectations required')
    if not all(isinstance(value[k], str) and value[k].strip() for k in ('date', 'category')):
        raise ValueError('date and category required')
    try:
        parsed_date = datetime.fromisoformat(value['date'])
        if parsed_date.tzinfo is None or parsed_date.utcoffset() != timezone.utc.utcoffset(None):
            raise ValueError
    except ValueError:
        raise ValueError('date must be a UTC ISO datetime') from None
    for key in ('tags', 'videos'):
        if not isinstance(value[key], list) or not all(isinstance(x, str) and x.strip() for x in value[key]):
            raise ValueError('invalid draft expectations')
    if value['tags'] != sorted(value['tags']):
        raise ValueError('tags must be sorted')
    if not isinstance(value['photos'], list) or not all(type(x) is int and x > 0 for x in value['photos']):
        raise ValueError('photos must be WP attachment IDs')
    if type(value['cover']) is not int or value['cover'] != (value['photos'][0] if value['photos'] else 0):
        raise ValueError('cover must be first photo')
    return deepcopy(value)


def _validate_hash(value):
    if not isinstance(value, str) or not re.fullmatch(r'[0-9a-f]{64}', value):
        raise ValueError('valid expected SHA-256 required')
    return value


class Repository:
    def __init__(self, db): self.db = db

    def begin_write(self, source_post_id, target_site, remote_marker):
        # A committed writing row is itself the recovery barrier after a crash.
        with self.db.session() as s:
            if s.scalar(select(WpMapping.id).where(WpMapping.status.in_(['writing', 'wp_uncertain'])).limit(1)) is not None:
                raise UnresolvedWrite('unresolved write requires reconciliation')
            if s.scalar(select(WpMapping.id).where(WpMapping.source_post_id == source_post_id, WpMapping.target_site == target_site)) is not None:
                raise UnresolvedWrite('source already has a mapping')
            post = s.get(SourcePost, source_post_id)
            if post is None: raise ValueError('source post not found')
            expected_hash = _validate_hash(post.content_hash)
            expected_fields = _validate_expectations((post.snapshot or {}).get('draft_expectations'))
            intent = uuid4()
            s.add(WpMapping(source_post_id=source_post_id, target_site=target_site, status='writing', intent_id=intent, remote_marker=remote_marker,
                            verification={'expected_hash': expected_hash, 'expected_fields': expected_fields}))
            post.status = 'writing'
        return intent

    def record_wp_id(self, intent_id, wp_post_id):
        if wp_post_id <= 0: raise ValueError('invalid WP ID')
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id).with_for_update())
            if mapping is None or mapping.status not in ('writing', 'wp_uncertain'): raise UnresolvedWrite('intent not writable')
            if mapping.wp_post_id is not None and mapping.wp_post_id != wp_post_id: raise UnresolvedWrite('WP ID conflicts with intent')
            mapping.wp_post_id = wp_post_id

    def mark_uncertain(self, intent_id, reason):
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id).with_for_update())
            if mapping is None or mapping.status not in ('writing', 'wp_uncertain'): raise UnresolvedWrite('intent not writable')
            mapping.status = 'wp_uncertain'
            post = s.get(SourcePost, mapping.source_post_id)
            post.status, post.reason = 'wp_uncertain', reason

    def upsert_source(self, source, owner_id, post_id, source_url):
        from sqlalchemy import func
        from sqlalchemy.dialects.postgresql import insert
        with self.db.session() as s:
            stmt = insert(SourcePost).values(source=source, owner_id=owner_id, post_id=post_id, source_url=source_url)
            stmt = stmt.on_conflict_do_update(index_elements=['source', 'owner_id', 'post_id'], set_={'last_seen_at': func.now()}).returning(SourcePost.id)
            return s.scalar(stmt)

    def prepare_manual_reconciliation(self, intent_id, expected_hash, expected_fields, operator_reason):
        """Record operator-reviewed expectations for legacy uncertainty; keep write blocked."""
        expected_hash = _validate_hash(expected_hash)
        expected_fields = _validate_expectations(expected_fields)
        if not isinstance(operator_reason, str) or not operator_reason.strip():
            raise ValueError('operator review reason required')
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id).with_for_update())
            if mapping is None or mapping.status != 'wp_uncertain' or mapping.verification:
                raise UnresolvedWrite('manual preparation only for unprepared uncertain writes')
            mapping.verification = {'expected_hash': expected_hash, 'expected_fields': expected_fields,
                                    'operator_reason': operator_reason.strip()}

    def complete_verified(self, intent_id, wp_url, verified_hash, verification):
        # verification must come from an independent read of the saved draft.
        from datetime import datetime, timezone
        if not wp_url or not verified_hash or verification.get('verified') is not True or verification.get('wp_url') != wp_url or verification.get('status') != 'draft' or verification.get('content_hash') != verified_hash:
            raise ValueError('independent draft verification required')
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id).with_for_update())
            if mapping is None or mapping.status not in ('writing', 'wp_uncertain'):
                raise UnresolvedWrite('intent not writable')
            expected_hash = (mapping.verification or {}).get('expected_hash')
            _validate_hash(expected_hash)
            if verified_hash != expected_hash:
                raise ValueError('persisted expected content hash must match verification')
            expected_fields = _validate_expectations((mapping.verification or {}).get('expected_fields'))
            if any(key not in verification or verification[key] != value for key, value in expected_fields.items()):
                raise ValueError('draft fields differ from persisted expectations')
            if mapping.wp_post_id is None or verification.get('wp_post_id') != mapping.wp_post_id:
                raise ValueError('verified WP ID must match persisted ID')
            now = datetime.now(timezone.utc)
            mapping.status = 'done'
            mapping.wp_url, mapping.verified_hash, mapping.verification = wp_url, verified_hash, {**(mapping.verification or {}), **verification, 'expected_hash': expected_hash, 'expected_fields': expected_fields}
            mapping.verified_at = mapping.transferred_at = now
            s.get(SourcePost, mapping.source_post_id).status = 'done'

    def record_attempt(self, run_id, source_post_id, attempt_no, stage, result, *, error_code=None, error_message=None, wp_post_id=None, diagnostic_ref=None):
        """Append a completed attempt in its own transaction; caller sanitizes diagnostics."""
        from datetime import datetime, timezone
        from .models import TransferAttempt
        with self.db.session() as s:
            attempt = TransferAttempt(run_id=run_id, source_post_id=source_post_id, attempt_no=attempt_no,
                                      stage=stage, result=result, finished_at=datetime.now(timezone.utc),
                                      error_code=error_code, error_message=error_message,
                                      wp_post_id=wp_post_id, diagnostic_ref=diagnostic_ref)
            s.add(attempt)
            s.flush()
            return attempt.id
