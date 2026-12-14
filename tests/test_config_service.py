import pytest
from volrota_sync.config import Settings, ConfigError


def test_safe_defaults_and_required_start_boundary():
    with pytest.raises(ConfigError):
        Settings.from_env({"DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db"})
    s = Settings.from_env({"DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db", "INITIAL_SCAN_FROM": "2026-01-01T00:00:00+03:00", "INITIAL_SCAN_ANCHOR_URL": "https://vk.ru/wall-158520732_5"})
    assert not s.wp_write_enabled
    assert s.sync_time == '02:00'
    assert s.vk_api_budget_monthly == 10000
    assert "pass" not in repr(s)


def test_invalid_values_rejected():
    env = {"DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db", "INITIAL_SCAN_FROM": "2026-01-01T00:00:00+03:00", "INITIAL_SCAN_ANCHOR_URL": "https://vk.ru/wall-158520732_5"}
    for key, value in [("WP_WRITE_ENABLED", "yes"), ("SYNC_TIME", "24:00"), ("SYNC_TIMEZONE", "invalid"), ("INITIAL_SCAN_FROM", "2026-01-01"), ("BROWSER_MODE", "bogus"), ("VK_API_BUDGET_MONTHLY", "0")]:
        with pytest.raises(ConfigError):
            Settings.from_env({**env, key: value})

def test_anchor_required_and_belongs_to_configured_community():
    env = {'DATABASE_URL': 'postgresql+psycopg://user:pass@localhost/db', 'INITIAL_SCAN_FROM': '2026-01-01T00:00:00+03:00'}
    with pytest.raises(ConfigError, match='INITIAL_SCAN_ANCHOR_URL'):
        Settings.from_env(env)
    with pytest.raises(ConfigError, match='INITIAL_SCAN_ANCHOR_URL'):
        Settings.from_env({**env, 'INITIAL_SCAN_ANCHOR_URL': 'https://vk.ru/wall-1_5'})
    settings = Settings.from_env({**env, 'INITIAL_SCAN_ANCHOR_URL': 'https://vk.ru/wall-158520732_5'})
    assert settings.initial_scan_anchor_url == 'https://vk.ru/wall-158520732_5'
