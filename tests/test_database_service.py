import os
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from volrota_sync.db import Database
from volrota_sync.models import Base, SourcePost, TransferAttempt, WpMapping
from volrota_sync.repository import Repository, UnresolvedWrite

HASH = 'a' * 64
EXPECTED = {'date': '2026-01-05T09:15:00+00:00', 'category': 'News', 'tags': [], 'photos': [], 'cover': 0, 'videos': []}
EVIDENCE = {'verified': True, 'wp_url': 'https://example.org/?p=44', 'status': 'draft', 'wp_post_id': 44, 'content_hash': HASH, **EXPECTED}

URL = os.environ.get('VOLROTA_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='set VOLROTA_TEST_DATABASE_URL to a disposable PostgreSQL database')

@pytest.fixture
def db():
    db = Database(URL)
    Base.metadata.drop_all(db.engine)
    Base.metadata.create_all(db.engine)
    yield db
    Base.metadata.drop_all(db.engine)
    db.engine.dispose()

def test_source_uniqueness_and_transactions(db):
    with db.session() as s:
        s.add(SourcePost(source='vk', owner_id=-1, post_id=1, source_url='https://vk.ru/wall-1_1'))
    with pytest.raises(IntegrityError):
        with db.session() as s:
            s.add(SourcePost(source='vk', owner_id=-1, post_id=1, source_url='https://vk.ru/wall-1_1'))
    with db.session() as s:
        assert len(s.scalars(select(SourcePost)).all()) == 1

def test_lock_is_held_across_transactions(db):
    with db.run_lock() as acquired:
        assert acquired
        with db.session() as s: s.execute(select(1))
        with db.run_lock() as other: assert not other
    with db.run_lock() as again: assert again

def test_intent_survives_failure_and_blocks_other_writes(db):
    with db.session() as s:
        post = SourcePost(source='vk', owner_id=-1, post_id=1, source_url='https://vk.ru/wall-1_1', content_hash=HASH, snapshot={'draft_expectations': EXPECTED})
        s.add(post); s.flush(); post_id = post.id
    repo = Repository(db)
    intent = repo.begin_write(post_id, 'https://example.org', 'marker')
    with pytest.raises(UnresolvedWrite): repo.begin_write(post_id, 'https://example.org', 'marker')
    repo.record_wp_id(intent, 123)
    repo.mark_uncertain(intent, 'save outcome unknown')
    with pytest.raises(UnresolvedWrite): repo.begin_write(post_id, 'https://example.org', 'marker')
    with db.session() as s:
        mapping = s.scalar(select(WpMapping))
        assert mapping.wp_post_id == 123 and mapping.status == 'wp_uncertain'

def test_upsert_and_verified_mapping(db):
    repo = Repository(db)
    a = repo.upsert_source('vk', -1, 5, 'https://vk.ru/wall-1_5')
    b = repo.upsert_source('vk', -1, 5, 'https://vk.ru/wall-1_5')
    assert a == b
    with db.session() as s:
        post = s.get(SourcePost, a)
        post.content_hash, post.snapshot = HASH, {'draft_expectations': EXPECTED}
    intent = repo.begin_write(a, 'https://example.org', 'marker')
    repo.record_wp_id(intent, 44)
    with pytest.raises(ValueError):
        repo.complete_verified(intent, 'https://example.org/?p=44', HASH, {**EVIDENCE, 'status': 'publish'})
    with pytest.raises(ValueError):
        repo.complete_verified(intent, 'https://example.org/?p=44', HASH, {**EVIDENCE, 'content_hash': 'different'})
    repo.complete_verified(intent, 'https://example.org/?p=44', HASH, EVIDENCE)
    with db.session() as s:
        m = s.scalar(select(WpMapping))
        assert m.status == 'done' and m.verified_at and m.transferred_at

def test_transaction_rolls_back(db):
    with pytest.raises(RuntimeError):
        with db.session() as s:
            s.add(SourcePost(source='vk', owner_id=-1, post_id=2, source_url='https://vk.ru/wall-1_2'))
            raise RuntimeError('failure')
    with db.session() as s:
        assert not s.scalars(select(SourcePost)).all()

def test_attempt_history_is_retained(db):
    from volrota_sync.models import SyncRun
    repo = Repository(db)
    post_id = repo.upsert_source('vk', -1, 5, 'https://vk.ru/wall-1_5')
    with db.session() as s:
        run = SyncRun(trigger='reconcile', status='running', browser_mode='headless')
        s.add(run); s.flush(); run_id = run.id
    repo.record_attempt(run_id, post_id, 1, 'reconcile', 'uncertain', error_code='not_found')
    repo.record_attempt(run_id, post_id, 2, 'reconcile', 'found', wp_post_id=44)
    with db.session() as s:
        attempts = s.scalars(select(TransferAttempt).order_by(TransferAttempt.attempt_no)).all()
        assert [(a.result, a.wp_post_id) for a in attempts] == [('uncertain', None), ('found', 44)]

def test_concurrent_upsert_and_wp_uniqueness(db):
    from concurrent.futures import ThreadPoolExecutor
    repo = Repository(db)
    with ThreadPoolExecutor(max_workers=2) as executor:
        ids = list(executor.map(lambda _: repo.upsert_source('vk', -1, 10, 'https://vk.ru/wall-1_10'), range(2)))
    assert ids[0] == ids[1]
    other = repo.upsert_source('vk', -1, 11, 'https://vk.ru/wall-1_11')
    with db.session() as s:
        for post_id in (ids[0], other):
            post = s.get(SourcePost, post_id)
            post.content_hash, post.snapshot = HASH, {'draft_expectations': EXPECTED}
    intent = repo.begin_write(ids[0], 'https://example.org', 'marker1')
    repo.record_wp_id(intent, 44)
    repo.complete_verified(intent, 'https://example.org/?p=44', HASH, EVIDENCE)
    intent2 = repo.begin_write(other, 'https://example.org', 'marker2')
    with pytest.raises(IntegrityError):
        repo.record_wp_id(intent2, 44)
    with db.session() as s:
        assert s.scalar(select(WpMapping).where(WpMapping.intent_id == intent2)).wp_post_id is None
