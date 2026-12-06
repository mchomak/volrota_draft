from volrota_sync.cli import main

def test_help_works_without_configuration(capsys):
    assert main(['--help']) == 0
    assert 'run-once' in capsys.readouterr().out

def test_unsupported_reconcile_reports_blocked(capsys):
    assert main(['reconcile']) != 0
    assert 'unavailable' in capsys.readouterr().err.lower()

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
    from volrota_sync import browser, config, db
    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))
    class Database:
        def __init__(self, url): self.engine = SimpleNamespace(dispose=lambda: None)
        @contextmanager
        def run_lock(self): yield SimpleNamespace(assert_held=lambda: None)
    monkeypatch.setattr(db, 'Database', Database)
    calls = []
    monkeypatch.setattr(browser, 'check_authorization', lambda settings, service, **kw: calls.append((service, kw)) or 'ok')
    assert main(['auth-status']) == 0
    assert [service for service, _ in calls] == ['vk', 'wordpress']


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
