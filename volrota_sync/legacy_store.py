"""Insert-only legacy migration storage backed by PostgreSQL."""
from dataclasses import asdict
from uuid import uuid4
from sqlalchemy import select
from .legacy import LegacyRecord
from .models import SourcePost, WpMapping

class LegacyStore:
    def __init__(self, db, owner, target_site):
        self.db, self.owner, self.target_site = db, int(owner), target_site

    def snapshot(self):
        with self.db.session() as s:
            posts = s.scalars(select(SourcePost).where(SourcePost.source == 'vk', SourcePost.owner_id == self.owner)).all()
            result = {}
            for post in posts:
                key = f'{post.owner_id}_{post.post_id}'
                legacy = (post.snapshot or {}).get('legacy_record')
                # Non-legacy records deliberately differ from every legacy record.
                result[key] = LegacyRecord(**legacy) if legacy else 'existing non-legacy record'
            return result

    def apply_new(self, records):
        with self.db.session() as s:
            for r in records:
                owner, post_id = map(int, r.vk_id.split('_'))
                if owner != self.owner: raise ValueError('legacy owner mismatch')
                status = {'reconcile': 'wp_uncertain', 'retry': 'pending', 'review': 'review', 'excluded': 'excluded'}[r.action]
                post = SourcePost(source='vk', owner_id=owner, post_id=post_id,
                    source_url=r.source_url or f'https://vk.ru/wall{r.vk_id}', title=r.title or None,
                    date_raw=r.published_at or r.hint or None, status=status,
                    reason=r.reason or f'legacy status: {r.legacy_status}', snapshot={'legacy_record': asdict(r)})
                s.add(post); s.flush()
                if r.action == 'reconcile':
                    s.add(WpMapping(source_post_id=post.id, target_site=self.target_site, wp_post_id=r.wp_id,
                                    status='wp_uncertain', intent_id=uuid4(), remote_marker=f'vk:{r.vk_id}', wp_url=r.wp_url or None))
