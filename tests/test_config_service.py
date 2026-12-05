import pytest
from volrota_sync.config import Settings, ConfigError


def test_safe_defaults_and_required_start_boundary():
    with pytest.raises(ConfigError):
        Settings.from_env({"DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db"})
    s = Settings.from_env({"DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db", "INITIAL_SCAN_FROM": "2026-01-01T00:00:00+03:00"})
    assert not s.wp_write_enabled
    assert s.sync_interval_minutes == 60
    assert "pass" not in repr(s)


def test_invalid_values_rejected():
    env = {"DATABASE_URL": "postgresql+psycopg://user:pass@localhost/db", "INITIAL_SCAN_FROM": "2026-01-01T00:00:00+03:00"}
    for key, value in [("WP_WRITE_ENABLED", "yes"), ("SYNC_INTERVAL_MINUTES", "0"), ("SYNC_TIMEZONE", "invalid"), ("INITIAL_SCAN_FROM", "2026-01-01"), ("BROWSER_MODE", "bogus")]:
        with pytest.raises(ConfigError):
            Settings.from_env({**env, key: value})
