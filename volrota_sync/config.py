"""Validated environment configuration; secrets never appear in repr or errors."""
from dataclasses import dataclass, field
from datetime import datetime
from os import environ
from pathlib import Path
import re
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Settings:
    database_url: str = field(repr=False)
    initial_scan_from: datetime
    vk_service_key: str = field(default='', repr=False)
    vk_api_budget_monthly: int = 10000
    vk_api_max_pages: int = 100
    vk_api_version: str = '5.199'
    initial_scan_anchor_url: str | None = None
    vk_community_url: str = "https://vk.ru/volrota"
    vk_owner_id: int = -158520732
    wp_base_url: str = "https://volrota.ru"
    wp_category: str = "Новости Движения"
    wp_write_enabled: bool = False
    wp_backend: str = "browser"
    browser_mode: str = "headless"
    browser_profile_dir: Path = Path('/data/browser-state')
    browser_timeout_seconds: int = 60
    sync_time: str = '02:00'
    sync_timezone: str = "Europe/Moscow"
    run_on_startup: bool = False
    lookback_hours: int = 72
    include_photos: bool = True
    include_video: bool = True
    max_posts_per_run: int = 100
    media_dir: Path = Path('/data/media')
    diagnostics_dir: Path = Path('/data/diagnostics')
    app_env: str = "production"
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env=None):
        e = environ if env is None else env
        def required(key):
            value = e.get(key, '').strip()
            if not value:
                raise ConfigError(f'{key} is required')
            return value
        def boolean(key, default):
            value = e.get(key, str(default)).lower()
            if value not in ('true', 'false'):
                raise ConfigError(f'{key} must be true or false')
            return value == 'true'
        def positive(key, default):
            try:
                value = int(e.get(key, default))
                if value <= 0: raise ValueError()
                return value
            except (TypeError, ValueError):
                raise ConfigError(f'{key} must be a positive integer') from None
        database_url = required('DATABASE_URL')
        if not database_url.startswith('postgresql+psycopg://'):
            raise ConfigError('DATABASE_URL must use postgresql+psycopg')
        try:
            start = datetime.fromisoformat(required('INITIAL_SCAN_FROM'))
            if start.utcoffset() is None: raise ValueError()
        except ValueError:
            raise ConfigError('INITIAL_SCAN_FROM must be an ISO datetime with timezone') from None
        tz = e.get('SYNC_TIMEZONE', 'Europe/Moscow')
        try: ZoneInfo(tz)
        except (ZoneInfoNotFoundError, ValueError): raise ConfigError('invalid SYNC_TIMEZONE') from None
        sync_time = e.get('SYNC_TIME', '02:00')
        if not isinstance(sync_time, str) or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', sync_time):
            raise ConfigError('SYNC_TIME must use HH:MM')
        mode = e.get('BROWSER_MODE', 'headless')
        if mode not in ('headless', 'headed'): raise ConfigError('invalid BROWSER_MODE')
        backend = e.get('WP_BACKEND', 'browser')
        if backend != 'browser': raise ConfigError('invalid WP_BACKEND')
        for key, default in [('VK_COMMUNITY_URL', 'https://vk.ru/volrota'), ('WP_BASE_URL', 'https://volrota.ru')]:
            u = urlsplit(e.get(key, default))
            if u.scheme != 'https' or not u.hostname or u.username or u.password or u.query or u.fragment:
                raise ConfigError(f'{key} must be an HTTPS URL without credentials or query')
        try:
            owner = int(e.get('VK_OWNER_ID', '-158520732'))
            if owner >= 0: raise ValueError()
        except ValueError: raise ConfigError('VK_OWNER_ID must be a negative integer') from None
        from .adapters.vk import normalize_post_url
        anchor = required('INITIAL_SCAN_ANCHOR_URL')
        try:
            key = normalize_post_url(anchor, owner)
            if anchor != 'https://vk.ru/wall' + key[3:]:
                raise ValueError()
        except (ValueError, TypeError):
            raise ConfigError('INITIAL_SCAN_ANCHOR_URL must be a canonical post URL for VK_OWNER_ID') from None
        api_key = e.get('VK_SERVICE_KEY', e.get('vk_service_key', '')).strip()
        if any(ch in api_key for ch in '\r\n'):
            raise ConfigError('VK_SERVICE_KEY is invalid')
        return cls(database_url, start, vk_service_key=api_key,
                   vk_api_budget_monthly=positive('VK_API_BUDGET_MONTHLY', 10000),
                   vk_api_max_pages=positive('VK_API_MAX_PAGES', 100),
                   vk_api_version=e.get('VK_API_VERSION', '5.199'),
                   initial_scan_anchor_url=anchor, vk_community_url=e.get('VK_COMMUNITY_URL', 'https://vk.ru/volrota'), vk_owner_id=owner,
                   wp_base_url=e.get('WP_BASE_URL', 'https://volrota.ru'), wp_category=e.get('WP_CATEGORY', 'Новости Движения'),
                   wp_write_enabled=boolean('WP_WRITE_ENABLED', False), wp_backend=backend, browser_mode=mode,
                   browser_profile_dir=Path(e.get('BROWSER_PROFILE_DIR', '/data/browser-state')),
                   browser_timeout_seconds=positive('BROWSER_TIMEOUT_SECONDS', 60), sync_time=sync_time,
                   sync_timezone=tz, run_on_startup=boolean('RUN_ON_STARTUP', False), lookback_hours=positive('LOOKBACK_HOURS', 72),
                   include_photos=boolean('INCLUDE_PHOTOS', True), include_video=boolean('INCLUDE_VIDEO', True),
                   max_posts_per_run=positive('MAX_POSTS_PER_RUN', 100), media_dir=Path(e.get('MEDIA_DIR', '/data/media')),
                   diagnostics_dir=Path(e.get('DIAGNOSTICS_DIR', '/data/diagnostics')), app_env=e.get('APP_ENV', 'production'), log_level=e.get('LOG_LEVEL', 'INFO'))
