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

    def scalars(self, query):
        return []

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

EXACT = {'source_key': 'vk:-1_1', 'draft': {'title': 'Title', 'content': '<p>text</p>', 'date_gmt': '2026-01-05T09:15:00', 'status': 'draft', 'categories': [1], 'tags': [2], 'featured_media': 0}, 'fields': {**EXPECTED, 'photos': [], 'cover': 0}, 'content_hash': HASH}


def test_exact_expectation_is_versioned_frozen_and_readable():
    db = FakeDB()
    repo = Repository(db)
    expected = deepcopy(EXACT)
    intent = repo.begin_write(1, 'https://example.org', 'vk:-1_1', expectation=expected, media=[])
    expected['draft']['title'] = 'Changed'
    assert repo.get_expectation(intent) == EXACT
    assert db.mapping.verification['expectation_version'] == 2
    returned = repo.get_expectation(intent)
    returned['draft']['title'] = 'Changed again'
    assert repo.get_expectation(intent) == EXACT


def test_legacy_expectation_is_not_treated_as_exact():
    db = FakeDB()
    repo = Repository(db)
    intent = repo.begin_write(1, 'https://example.org', 'vk:-1_1')
    with pytest.raises(UnresolvedWrite):
        repo.get_expectation(intent)


def test_exact_expectation_rejects_non_draft_before_intent():
    db = FakeDB()
    expected = deepcopy(EXACT)
    expected['draft']['status'] = 'publish'
    with pytest.raises(ValueError):
        Repository(db).begin_write(1, 'https://example.org', 'vk:-1_1', expectation=expected, media=[])
    assert db.mapping is None



def photo_template():
    template = deepcopy(EXACT)
    ref = {'post_media_id': 9, 'sha256': HASH}
    template['fields']['photos'] = [ref]
    template['fields']['cover'] = ref
    template['draft']['featured_media'] = ref
    template['draft']['content'] = '<p>text</p>[gallery ids="{{media:9}}"]'
    return template


def test_photo_plan_is_frozen_before_upload_and_rejects_wrong_checksum():
    db = FakeDB()
    photo = SimpleNamespace(id=9, source_post_id=1, kind='photo', position=0, sha256=HASH, download_status='downloaded', wp_attachment_id=None)
    original_get = db.get
    db.get = lambda model, key, **kwargs: photo if model.__name__ == 'PostMedia' and key == 9 else original_get(model, key)
    db.scalars = lambda query: [photo]
    repo = Repository(db)
    intent = repo.begin_write(1, 'https://example.org', 'vk:-1_1', expectation=photo_template(), media=[{'post_media_id': 9, 'sha256': HASH}])
    assert db.mapping.verification['media'] == [{'post_media_id': 9, 'sha256': HASH}]
    with pytest.raises(UnresolvedWrite):
        repo.get_expectation(intent)
    with pytest.raises(ValueError):
        repo.record_media_response(intent, 9, OTHER_HASH, 42)
    assert photo.wp_attachment_id is None


def test_frozen_plan_requires_complete_bindings_before_final_expectation():
    db = FakeDB()
    photo = SimpleNamespace(id=9, source_post_id=1, kind='photo', position=0, sha256=HASH, download_status='downloaded', wp_attachment_id=None)
    original_get = db.get
    db.get = lambda model, key, **kwargs: photo if model.__name__ == 'PostMedia' and key == 9 else original_get(model, key)
    db.scalars = lambda query: [photo]
    repo = Repository(db)
    intent = repo.begin_write(1, 'https://example.org', 'vk:-1_1', expectation=photo_template(), media=[{'post_media_id': 9, 'sha256': HASH}])
    exact = deepcopy(EXACT)
    exact['draft']['content'] = '<p>text</p>[gallery ids="42"]'
    exact['fields']['photos'], exact['fields']['cover'], exact['draft']['featured_media'] = [42], 42, 42
    with pytest.raises(UnresolvedWrite):
        repo.freeze_expectation(intent, exact)
    db.mapping.id = 7
    steps = []
    db.add = steps.append
    repo.record_media_response(intent, 9, HASH, 42)
    modified = deepcopy(exact)
    modified['draft']['title'] = 'Changed'
    with pytest.raises(ValueError):
        repo.freeze_expectation(intent, modified)
    repo.freeze_expectation(intent, exact)
    assert repo.get_expectation(intent) == exact
    assert steps[0].post_media_id == 9 and steps[0].sha256 == HASH and steps[0].remote_id == 42
    with pytest.raises(UnresolvedWrite):
        repo.freeze_expectation(intent, exact)


def test_reconcile_completion_rechecks_frozen_expectation_and_uncertainty():
    db = FakeDB()
    repo = Repository(db)
    exact = deepcopy(EXACT)
    intent = repo.begin_write(1, 'https://example.org', 'vk:-1_1', expectation=exact, media=[])
    db.mapping.wp_post_id = 42
    ev = evidence(photos=[], cover=0)
    with pytest.raises(UnresolvedWrite):
        repo.complete_verified(intent, ev['wp_url'], HASH, ev, expected_expectation=exact, require_uncertain=True)
    db.mapping.status = 'wp_uncertain'
    changed = deepcopy(exact)
    changed['draft']['title'] = 'another title'
    with pytest.raises(UnresolvedWrite):
        repo.complete_verified(intent, ev['wp_url'], HASH, ev, expected_expectation=changed, require_uncertain=True)
    with pytest.raises(UnresolvedWrite, match='provenance and commit fencing'):
        repo.complete_verified(intent, ev['wp_url'], HASH, ev, expected_expectation=exact, require_uncertain=True)
    assert db.mapping.status == 'wp_uncertain'
