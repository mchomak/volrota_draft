from contextlib import contextmanager
from types import SimpleNamespace

from volrota_sync import cli


def test_vk_auth_status_uses_api_check_and_shared_budget(monkeypatch):
    from volrota_sync import vk_budget
    from volrota_sync.adapters import vk

    settings = SimpleNamespace(vk_service_key='do-not-print', vk_owner_id=-7,
                               vk_community_url='https://vk.ru/community', vk_api_version='5.199',
                               vk_api_max_pages=10)
    db = object()
    reserved = []

    def reserve(database, configured, method):
        assert database is db
        assert configured is settings
        reserved.append(method)

    class Adapter:
        def __init__(self, **kwargs):
            assert kwargs['community_url'] == settings.vk_community_url
            assert kwargs['owner'] == settings.vk_owner_id
            assert kwargs['service_key'] == settings.vk_service_key
            self.reserve = kwargs['reserve_call']

        def check_access(self):
            self.reserve('wall.get')
            return 'ok'

    monkeypatch.setattr(vk_budget, 'reserve_vk_api_call', reserve)
    monkeypatch.setattr(vk, 'VKAdapter', Adapter)
    assert cli.vk_api_auth_status(settings, db) == 'ok'
    assert reserved == ['wall.get']


def test_auth_status_never_uses_browser_for_vk(monkeypatch, capsys):
    from volrota_sync import browser, config, db

    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))

    class Database:
        def __init__(self, url):
            self.engine = SimpleNamespace(dispose=lambda: None)

        @contextmanager
        def run_lock(self):
            yield SimpleNamespace(assert_held=lambda: None)

    monkeypatch.setattr(db, 'Database', Database)
    browser_services = []
    monkeypatch.setattr(browser, 'check_authorization',
                        lambda settings, service, **kw: browser_services.append(service) or 'ok')
    api_checks = []
    monkeypatch.setattr(cli, 'vk_api_auth_status', lambda settings, database: api_checks.append(database) or 'ok')

    assert cli.main(['auth-status']) == 0
    assert len(api_checks) == 1
    assert browser_services == ['wordpress']
    assert 'do-not-print' not in capsys.readouterr().out


def test_auth_setup_vk_uses_api_and_reports_status_without_key(monkeypatch, capsys):
    from volrota_sync import config, db

    monkeypatch.setattr(config.Settings, 'from_env', lambda: SimpleNamespace(database_url='unused'))

    class Database:
        def __init__(self, url):
            self.engine = SimpleNamespace(dispose=lambda: None)

        @contextmanager
        def run_lock(self):
            yield SimpleNamespace(assert_held=lambda: None)

    monkeypatch.setattr(db, 'Database', Database)
    api_checks = []
    monkeypatch.setattr(cli, 'vk_api_auth_status', lambda settings, database: api_checks.append(database) or 'auth_required')

    assert cli.main(['auth-setup', 'vk']) == 2
    assert len(api_checks) == 1
    output = capsys.readouterr().out
    assert 'auth_required' in output
    assert 'access_token' not in output


def test_scheduler_cli_uses_one_fixed_local_nightly_schedule(monkeypatch):
    from volrota_sync import config, db, runtime, scheduler

    settings = SimpleNamespace(database_url='unused', sync_time='02:30',
                               sync_timezone='Europe/Moscow', run_on_startup=False)
    monkeypatch.setattr(config.Settings, 'from_env', lambda: settings)

    class Database:
        def __init__(self, url):
            self.engine = SimpleNamespace(dispose=lambda: None)

    monkeypatch.setattr(db, 'Database', Database)
    captured = []
    monkeypatch.setattr(scheduler, 'serve_nightly',
                        lambda job, time_of_day, timezone_name, run_on_startup:
                        captured.append((job, time_of_day, timezone_name, run_on_startup)), raising=False)
    monkeypatch.setattr(runtime, 'run_once', lambda *args, **kwargs: runtime.RunResult('processed'))

    assert cli.main(['scheduler']) == 0
    assert len(captured) == 1
    job, time_of_day, timezone_name, run_on_startup = captured[0]
    assert (time_of_day, timezone_name, run_on_startup) == ('02:30', 'Europe/Moscow', False)
    job()
