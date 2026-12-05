from contextlib import contextmanager
from copy import deepcopy
from types import SimpleNamespace

import pytest
from volrota_sync.repository import Repository, UnresolvedWrite

HASH = 'a' * 64
OTHER_HASH = 'b' * 64
EXPECTED = {'date': '2026-01-05T09:15:00+00:00', 'category': 'Новости Движения', 'tags': ['ВолонтерскаяРота'], 'photos': [10, 11], 'cover': 10, 'videos': ['-1_2']}

class FakeDB:
    def __init__(self, content_hash=HASH, expected=EXPECTED):
        self.post = SimpleNamespace(content_hash=content_hash, snapshot={'draft_expectations': deepcopy(expected)}, status='pending')
        self.mapping = None

    @contextmanager
    def session(self):
        yield self

    def scalar(self, query):
        return self.mapping

    def get(self, model, key):
        return self.post

    def add(self, mapping):
        self.mapping = mapping


def evidence(**changes):
    return {'wp_url': 'https://example.org/?p=42', 'verified': True, 'status': 'draft', 'wp_post_id': 42, 'content_hash': HASH, **deepcopy(EXPECTED), **changes}


def test_verification_uses_expectations_frozen_in_intent():
    db = FakeDB()
    repo = Repository(db)
    intent = repo.begin_write(1, 'https://example.org', 'vk:-1_1')
    db.mapping.wp_post_id = 42
    db.post.content_hash = OTHER_HASH
    db.post.snapshot['draft_expectations']['photos'].reverse()
    with pytest.raises(ValueError):
        repo.complete_verified(intent, 'https://example.org/?p=42', OTHER_HASH, evidence(content_hash=OTHER_HASH))
    assert db.mapping.status == 'writing'
    repo.complete_verified(intent, 'https://example.org/?p=42', HASH, evidence())
    assert db.mapping.status == 'done'


@pytest.mark.parametrize('bad_hash', [None, '', 'abc', 'g' * 64])
def test_missing_or_invalid_expected_hash_blocks_intent(bad_hash):
    db = FakeDB(bad_hash)
    with pytest.raises(ValueError):
        Repository(db).begin_write(1, 'https://example.org', 'vk:-1_1')
    assert db.mapping is None


@pytest.mark.parametrize('missing', list(EXPECTED))
def test_missing_expected_field_blocks_intent(missing):
    expected = deepcopy(EXPECTED)
    del expected[missing]
    db = FakeDB(expected=expected)
    with pytest.raises(ValueError):
        Repository(db).begin_write(1, 'https://example.org', 'vk:-1_1')
    assert db.mapping is None


@pytest.mark.parametrize('field,bad', [
    ('date', '2026-01-06T12:15:00+03:00'), ('category', 'Other'),
    ('tags', []), ('photos', [11, 10]), ('cover', 11), ('videos', []),
    ('verified', False), ('wp_url', 'https://other.invalid'), ('status', 'publish'), ('wp_post_id', 43), ('content_hash', OTHER_HASH),
])
def test_each_mismatched_independent_field_blocks_completion(field, bad):
    db = FakeDB()
    repo = Repository(db)
    intent = repo.begin_write(1, 'https://example.org', 'vk:-1_1')
    db.mapping.wp_post_id = 42
    with pytest.raises(ValueError):
        repo.complete_verified(intent, 'https://example.org/?p=42', HASH, evidence(**{field: bad}))
    assert db.mapping.status == 'writing'


def test_legacy_uncertain_without_expectations_remains_blocked():
    db = FakeDB()
    db.mapping = SimpleNamespace(status='wp_uncertain', verification=None, wp_post_id=42, source_post_id=1)
    with pytest.raises(ValueError):
        Repository(db).complete_verified('legacy', 'https://example.org/?p=42', HASH, evidence())
    assert db.mapping.status == 'wp_uncertain'


def test_operator_prepares_legacy_reconciliation_without_unblocking():
    db = FakeDB()
    db.mapping = SimpleNamespace(status='wp_uncertain', verification=None, wp_post_id=42, source_post_id=1)
    repo = Repository(db)
    repo.prepare_manual_reconciliation('legacy', HASH, EXPECTED, 'Reviewed against source and editor')
    assert db.mapping.status == 'wp_uncertain'
    with pytest.raises(UnresolvedWrite):
        repo.prepare_manual_reconciliation('legacy', OTHER_HASH, EXPECTED, 'another attempt')
    repo.complete_verified('legacy', 'https://example.org/?p=42', HASH, evidence())
    assert db.mapping.status == 'done'
