from volrota_sync.cli import main

def test_help_works_without_configuration(capsys):
    assert main(['--help']) == 0
    assert 'run-once' in capsys.readouterr().out

def test_unsupported_reconcile_reports_blocked(capsys):
    assert main(['reconcile']) != 0
    assert 'unavailable' in capsys.readouterr().err.lower()


def test_reconcile_cli_delegates_read_and_explicit_confirmation(monkeypatch, capsys):
    from types import SimpleNamespace
    from volrota_sync import cli, config, db
    from uuid import UUID
    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))
    class Database:
        def __init__(self, url): self.engine = SimpleNamespace(dispose=lambda: None)
    monkeypatch.setattr(db, 'Database', Database)
    seen = []
    monkeypatch.setattr(cli, 'reconcile', lambda settings, database, intent, confirm: seen.append((intent, confirm)) or {'status': 'unresolved' if confirm else 'matches_expectation'})
    identifier = '12345678-1234-5678-1234-567812345678'
    assert main(['reconcile', '--intent', identifier]) == 0
    assert main(['reconcile', '--intent', identifier, '--confirm']) == 2
    assert seen == [(UUID(identifier), False), (UUID(identifier), True)]


def test_reconcile_only_commits_after_independent_verification(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from uuid import uuid4
    from volrota_sync import cli, repository, runtime

    calls = []
    expected = {'source_key': 'vk:-1_2', 'content_hash': 'a' * 64}
    mapping = SimpleNamespace(target_site='https://wp.example', status='wp_uncertain', wp_post_id=None)
    source = SimpleNamespace(source='vk', owner_id=-1, post_id=2)
    class Database:
        @contextmanager
        def run_lock(self):
            yield SimpleNamespace(assert_held=lambda: None)
        @contextmanager
        def session(self):
            yield SimpleNamespace(execute=lambda query: SimpleNamespace(one_or_none=lambda: (mapping, source)))
    class Repository:
        def __init__(self, db): pass
        def get_expectation(self, intent): return expected
        def record_wp_id(self, intent, wp_id): calls.append(('id', wp_id))
        def complete_verified(self, intent, url, digest, verified, *, expected_expectation, require_uncertain):
            assert expected_expectation == expected and require_uncertain is True
            calls.append(('complete', verified['wp_post_id']))
    class WP:
        found = SimpleNamespace(status='match', wp_status='draft', wp_id=7)
        def find_exact(self, key): return self.found
        def verify_expected(self, wp_id, expectation):
            calls.append(('verify', wp_id))
            return {'verified': True, 'status': 'draft', 'content_hash': 'a' * 64,
                    'wp_post_id': wp_id, 'wp_url': 'https://wp.example/draft'}
    wp = WP()
    @contextmanager
    def session(settings): yield wp
    monkeypatch.setattr(repository, 'Repository', Repository)
    monkeypatch.setattr(runtime, '_wp_session', session)
    settings = SimpleNamespace(vk_owner_id=-1, wp_base_url='https://wp.example')
    intent = uuid4()
    assert cli.reconcile(settings, Database(), intent)['status'] == 'candidate'
    assert calls == [('verify', 7)]
    calls.clear()
    assert cli.reconcile(settings, Database(), intent, True)['status'] == 'unresolved'
    assert calls == [('verify', 7)]
    calls.clear()
    mapping.wp_post_id = 7
    assert cli.reconcile(settings, Database(), intent, True)['status'] == 'unresolved'
    assert calls == [('verify', 7)]
    calls.clear()
    mapping.status = 'writing'
    import pytest
    with pytest.raises(ValueError):
        cli.reconcile(settings, Database(), intent, True)
    assert calls == []
    mapping.status = 'wp_uncertain'
    calls.clear()
    mapping.wp_post_id = None
    wp.found = SimpleNamespace(status='uncertain')
    assert cli.reconcile(settings, Database(), intent, True)['status'] == 'unresolved'
    assert calls == []

def test_backfill_requires_explicit_dates():
    import pytest
    with pytest.raises(SystemExit): main(['backfill', '--dry-run'])

def test_cli_run_uses_runtime_browser_session(monkeypatch, capsys):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from volrota_sync import config, db, runtime
    calls = []
    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))
    class Database:
        def __init__(self, url): self.engine = SimpleNamespace(dispose=lambda: None)
    monkeypatch.setattr(db, 'Database', Database)
    def run(settings, database, *args, **kwargs):
        calls.append(args)
        return runtime.RunResult('processed')
    monkeypatch.setattr(runtime, 'run_once', run)
    assert main(['run-once']) == 0
    assert calls == [()]


def test_auth_status_uses_separate_locked_profiles(monkeypatch, capsys):
    from contextlib import contextmanager
    from types import SimpleNamespace
    from volrota_sync import browser, config, db, cli
    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))
    class Database:
        def __init__(self, url): self.engine = SimpleNamespace(dispose=lambda: None)
        @contextmanager
        def run_lock(self): yield SimpleNamespace(assert_held=lambda: None)
    monkeypatch.setattr(db, 'Database', Database)
    calls = []
    monkeypatch.setattr(cli, 'vk_api_auth_status', lambda settings, database: calls.append(('vk_api', {})) or 'ok')
    monkeypatch.setattr(browser, 'check_authorization', lambda settings, service, **kw: calls.append((service, kw)) or 'ok')
    assert main(['auth-status']) == 0
    assert [service for service, _ in calls] == ['vk_api', 'wordpress']


def test_status_lists_exhausted_source_ids_without_snapshot(monkeypatch, capsys):
    import json
    import os
    from datetime import datetime, timezone
    from types import SimpleNamespace
    import pytest
    from sqlalchemy import select
    from volrota_sync import config, db
    from volrota_sync.models import Base, SourcePost
    from volrota_sync.runtime import RETRY_EXHAUSTED

    url = os.environ.get('VOLROTA_TEST_DATABASE_URL')
    if not url:
        pytest.skip('requires a disposable PostgreSQL database')
    database = db.Database(url)
    Base.metadata.drop_all(database.engine)
    Base.metadata.create_all(database.engine)
    try:
        with database.session() as s:
            for post_id, status, retry in [(1, 'done', RETRY_EXHAUSTED), (2, 'review', RETRY_EXHAUSTED), (3, 'retryable_error', datetime.now(timezone.utc))]:
                s.add(SourcePost(source='vk', owner_id=-1, post_id=post_id, source_url=f'https://vk.ru/wall-1_{post_id}', status=status, next_retry_at=retry, reason='SECRET_RAW_REASON', snapshot={'private': 'SECRET_SNAPSHOT'}))
            s.add(SourcePost(source='vk', owner_id=-2, post_id=4, source_url='https://vk.ru/wall-2_4', status='review', next_retry_at=RETRY_EXHAUSTED))
        monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url=url, vk_owner_id=-1))
        assert main(['status']) == 0
        output = capsys.readouterr().out
        parsed = json.loads(output)
        assert parsed['read_review'] == [
            {'source_key': 'vk:-1_1', 'status': 'done', 'reason': 'read retry limit reached; operator review required'},
            {'source_key': 'vk:-1_2', 'status': 'review', 'reason': 'read retry limit reached; operator review required'},
        ]
        assert 'SECRET_' not in output
        with database.session() as s:
            assert s.scalar(select(SourcePost.status).where(SourcePost.post_id == 1)) == 'done'
    finally:
        Base.metadata.drop_all(database.engine)
        database.engine.dispose()


def test_extract_one_cli_uses_locked_runtime(monkeypatch, capsys):
    from types import SimpleNamespace
    from volrota_sync import config, db, runtime
    seen = []
    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))
    class Database:
        def __init__(self, url): self.engine = SimpleNamespace(dispose=lambda: None)
    monkeypatch.setattr(db, 'Database', Database)
    monkeypatch.setattr(runtime, 'extract_one', lambda settings, database, url: seen.append(url) or {'source_key': 'vk:-1_1', 'status': 'review', 'photos': 1, 'videos': 0})
    assert main(['extract-one', '--post-url', 'https://vk.ru/wall-1_1']) == 0
    assert seen == ['https://vk.ru/wall-1_1']
    assert 'vk:-1_1' in capsys.readouterr().out


def test_cli_reports_lost_lock_without_exception_details(monkeypatch, capsys):
    from types import SimpleNamespace
    from volrota_sync import config, db, runtime
    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))
    class Database:
        def __init__(self, url): self.engine = SimpleNamespace(dispose=lambda: None)
    monkeypatch.setattr(db, 'Database', Database)
    def run(*args, **kwargs):
        raise db.LockLostError('SECRET connection details')
    monkeypatch.setattr(runtime, 'run_once', run)
    assert main(['run-once']) == 2
    output = capsys.readouterr().err
    assert 'lock' in output.lower() and 'lost' in output.lower()
    assert 'SECRET' not in output


def test_reconcile_reports_unresolved_reason(monkeypatch, capsys):
    from types import SimpleNamespace
    from volrota_sync import cli, config, db
    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))
    class Database:
        def __init__(self, url): self.engine = SimpleNamespace(dispose=lambda: None)
    monkeypatch.setattr(db, 'Database', Database)
    monkeypatch.setattr(cli, 'reconcile', lambda *args: {'status': 'unresolved'})
    assert main(['reconcile', '--intent', '12345678-1234-5678-1234-567812345678']) == 2
    import json
    result = json.loads(capsys.readouterr().out)
    assert 'reason' in result and result['reason']


def test_configuration_exception_does_not_expose_details(monkeypatch, capsys):
    from volrota_sync import config
    def fail():
        raise ValueError('SECRET configuration')
    monkeypatch.setattr(config.Settings, 'from_env', fail)
    assert main(['run-once']) == 2
    output = capsys.readouterr().err
    assert 'configuration' in output.lower()
    assert 'SECRET' not in output


def test_run_reports_operational_stop_reasons(monkeypatch, capsys):
    import json
    from types import SimpleNamespace
    from volrota_sync import config, db, runtime
    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))
    class Database:
        def __init__(self, url): self.engine = SimpleNamespace(dispose=lambda: None)
    monkeypatch.setattr(db, 'Database', Database)
    for status, reason in [('skipped_locked', 'another run holds the lock'),
                           ('incomplete', 'VK feed completeness cannot be proven'),
                           ('auth_required', 'VK authorization requires operator')]:
        monkeypatch.setattr(runtime, 'run_once', lambda *args, **kwargs: runtime.RunResult(status, reason=reason))
        assert main(['run-once']) == 2
        result = json.loads(capsys.readouterr().out)
        assert (result['status'], result['reason']) == (status, reason)
