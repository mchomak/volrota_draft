"""Durable intent operations. Call only while holding Database.run_lock()."""
from uuid import uuid4
from copy import deepcopy
import re
from datetime import datetime, timezone
from sqlalchemy import select
from .models import SourcePost, WpMapping, PostMedia, WriteStep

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


def _validate_exact_expectation(value, expected_hash, marker):
    if not isinstance(value, dict) or set(value) != {'source_key', 'draft', 'fields', 'content_hash'}:
        raise ValueError('complete exact draft expectation required')
    if value['source_key'] != marker or value['content_hash'] != expected_hash:
        raise ValueError('expectation identity or content hash mismatch')
    fields = _validate_expectations(value['fields'])
    draft = value['draft']
    if (not isinstance(draft, dict) or set(draft) != {'title', 'content', 'date_gmt', 'status', 'categories', 'tags', 'featured_media'}
            or not isinstance(draft['title'], str) or not draft['title'].strip()
            or not isinstance(draft['content'], str) or not isinstance(draft['date_gmt'], str)
            or draft['status'] != 'draft' or draft['featured_media'] != fields['cover']
            or type(draft['featured_media']) is not int):
        raise ValueError('invalid exact draft expectation')
    for key in ('categories', 'tags'):
        if not isinstance(draft[key], list) or not all(type(x) is int and x > 0 for x in draft[key]):
            raise ValueError('invalid exact draft taxonomy')
    return deepcopy(value)


def _render_template(value, plan, ids):
    """Resolve only explicit references; no other field can change during finalization."""
    bindings = {item['post_media_id']: (item['sha256'], wp_id) for item, wp_id in zip(plan, ids)}
    def render(node):
        if isinstance(node, dict):
            if set(node) == {'post_media_id', 'sha256'}:
                match = bindings.get(node['post_media_id'])
                if match is None or match[0] != node['sha256']:
                    raise ValueError('unknown media template reference')
                return match[1]
            return {key: render(item) for key, item in node.items()}
        if isinstance(node, list):
            return [render(item) for item in node]
        if isinstance(node, str):
            def replace(match):
                binding = bindings.get(int(match.group(1)))
                if binding is None:
                    raise ValueError('unknown media template reference')
                return str(binding[1])
            rendered = re.sub(r'\{\{media:([0-9]+)\}\}', replace, node)
            if '{{media:' in rendered:
                raise ValueError('invalid media template reference')
            return rendered
        return node
    return render(value)


class Repository:
    def __init__(self, db): self.db = db

    def begin_write(self, source_post_id, target_site, remote_marker, *, expectation=None, media=None):
        # A committed writing row is itself the recovery barrier after a crash.
        with self.db.session() as s:
            if s.scalar(select(WpMapping.id).where(WpMapping.status.in_(['writing', 'wp_uncertain'])).limit(1)) is not None:
                raise UnresolvedWrite('unresolved write requires reconciliation')
            if s.scalar(select(WpMapping.id).where(WpMapping.source_post_id == source_post_id, WpMapping.target_site == target_site)) is not None:
                raise UnresolvedWrite('source already has a mapping')
            post = s.get(SourcePost, source_post_id)
            if post is None: raise ValueError('source post not found')
            expected_hash = _validate_hash(post.content_hash)
            if expectation is None and media is None:
                expected_fields = _validate_expectations((post.snapshot or {}).get('draft_expectations'))
                verification = {'expected_hash': expected_hash, 'expected_fields': expected_fields}
            else:
                if not isinstance(media, list):
                    raise ValueError('ordered media plan required')
                photos = list(s.scalars(select(PostMedia).where(PostMedia.source_post_id == source_post_id, PostMedia.kind == 'photo').order_by(PostMedia.position, PostMedia.id)))
                planned = []
                for photo in photos:
                    if photo.download_status != 'downloaded' or photo.wp_attachment_id is not None:
                        raise ValueError('media must be downloaded and unbound')
                    planned.append({'post_media_id': photo.id, 'sha256': _validate_hash(photo.sha256)})
                if media != planned:
                    raise ValueError('media plan differs from source media')
                template = deepcopy(expectation)
                candidate = _render_template(template, planned, list(range(1, len(planned) + 1)))
                exact = _validate_exact_expectation(candidate, expected_hash, remote_marker)
                if exact['fields']['photos'] != list(range(1, len(planned) + 1)):
                    raise ValueError('template photo order differs from media plan')
                verification = {'expected_hash': expected_hash, 'expectation_version': 2,
                                'media': planned, 'template': template}
                if not planned:
                    verification.update(expected_fields=exact['fields'], expectation=exact)
            intent = uuid4()
            s.add(WpMapping(source_post_id=source_post_id, target_site=target_site, status='writing', intent_id=intent, remote_marker=remote_marker,
                            verification=verification))
            post.status = 'writing'
        return intent

    def get_expectation(self, intent_id):
        """Return the immutable version-2 draft; older intents cannot be reconstructed safely."""
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id))
            if mapping is None or mapping.status not in ('writing', 'wp_uncertain'):
                raise UnresolvedWrite('intent not readable')
            record = mapping.verification or {}
            if record.get('expectation_version') != 2:
                raise UnresolvedWrite('exact versioned expectation unavailable')
            try:
                return _validate_exact_expectation(record.get('expectation'), record.get('expected_hash'), mapping.remote_marker)
            except (TypeError, ValueError):
                raise UnresolvedWrite('exact versioned expectation invalid') from None

    def freeze_expectation(self, intent_id, expectation):
        """Freeze the exact draft once, after all planned media responses are durable."""
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id).with_for_update())
            if mapping is None or mapping.status != 'writing':
                raise UnresolvedWrite('intent not writable')
            record = mapping.verification or {}
            if record.get('expectation_version') != 2 or 'expectation' in record or mapping.wp_post_id is not None:
                raise UnresolvedWrite('expectation cannot be replaced')
            ids = []
            for item in record.get('media', []):
                photo = s.get(PostMedia, item['post_media_id'], with_for_update=True)
                if (photo is None or photo.source_post_id != mapping.source_post_id or photo.kind != 'photo'
                        or photo.sha256 != item['sha256'] or photo.download_status != 'downloaded'
                        or type(photo.wp_attachment_id) is not int or photo.wp_attachment_id <= 0):
                    raise UnresolvedWrite('media binding incomplete or changed')
                ids.append(photo.wp_attachment_id)
            exact = _validate_exact_expectation(_render_template(record['template'], record['media'], ids), record.get('expected_hash'), mapping.remote_marker)
            if expectation != exact or ids != exact['fields']['photos']:
                raise ValueError('draft differs from frozen template or media order')
            mapping.verification = {**record, 'expected_fields': exact['fields'], 'expectation': exact}

    def record_media_response(self, intent_id, post_media_id, sha256, wp_attachment_id):
        """Atomically bind a response to the frozen source file; never replace a binding."""
        if type(wp_attachment_id) is not int or wp_attachment_id <= 0:
            raise ValueError('positive attachment ID required')
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id).with_for_update())
            if mapping is None or mapping.status != 'writing':
                raise UnresolvedWrite('intent not writable')
            plan = (mapping.verification or {}).get('media')
            if (mapping.verification or {}).get('expectation_version') != 2 or not isinstance(plan, list):
                raise UnresolvedWrite('media plan unavailable')
            item = {'post_media_id': post_media_id, 'sha256': sha256}
            if item not in plan:
                raise ValueError('media does not match frozen plan')
            photo = s.get(PostMedia, post_media_id, with_for_update=True)
            if (photo is None or photo.source_post_id != mapping.source_post_id or photo.kind != 'photo'
                    or photo.sha256 != sha256 or photo.download_status != 'downloaded'):
                raise ValueError('media identity or checksum changed')
            if photo.wp_attachment_id is not None:
                raise UnresolvedWrite('media response already recorded')
            photo.wp_attachment_id = wp_attachment_id
            s.add(WriteStep(wp_mapping_id=mapping.id, stage='media_upload', result='accepted',
                            post_media_id=post_media_id, sha256=sha256, remote_id=wp_attachment_id))

    def record_step(self, intent_id, stage, result, *, reason=None):
        """Append a sanitized external-step result without changing intent state."""
        if not all(isinstance(v, str) and v.strip() for v in (stage, result)):
            raise ValueError('stage and result required')
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id).with_for_update())
            if mapping is None or mapping.status not in ('writing', 'wp_uncertain'):
                raise UnresolvedWrite('intent not writable')
            s.add(WriteStep(wp_mapping_id=mapping.id, stage=stage, result=result, reason=reason))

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

    def complete_verified(self, intent_id, wp_url, verified_hash, verification, *, expected_expectation=None, require_uncertain=False):
        # verification must come from an independent read of the saved draft.
        from datetime import datetime, timezone
        if not wp_url or not verified_hash or verification.get('verified') is not True or verification.get('wp_url') != wp_url or verification.get('status') != 'draft' or verification.get('content_hash') != verified_hash:
            raise ValueError('independent draft verification required')
        with self.db.session() as s:
            mapping = s.scalar(select(WpMapping).where(WpMapping.intent_id == intent_id).with_for_update())
            if mapping is None or mapping.status not in ('writing', 'wp_uncertain'):
                raise UnresolvedWrite('intent not writable')
            stored = mapping.verification or {}
            if stored.get('expectation_version') == 2:
                raise UnresolvedWrite('source-to-draft provenance and commit fencing are not verified')
            if require_uncertain and mapping.status != 'wp_uncertain':
                raise UnresolvedWrite('reconciliation requires uncertain intent')
            if expected_expectation is not None:
                if stored.get('expectation_version') != 2 or stored.get('expectation') != expected_expectation:
                    raise UnresolvedWrite('persisted exact expectation changed')
                _validate_exact_expectation(stored['expectation'], stored.get('expected_hash'), mapping.remote_marker)
            elif require_uncertain:
                raise UnresolvedWrite('exact expectation required for reconciliation')
            expected_hash = stored.get('expected_hash')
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
