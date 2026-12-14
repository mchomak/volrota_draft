"""Upgrade the existing service schema without losing queued source data."""
import os
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

URL = os.environ.get('VOLROTA_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='requires a disposable PostgreSQL database')


def test_existing_schema_upgrade_preserves_queue_and_adds_budget_tables(monkeypatch):
    schema = 'vk_budget_migration_' + uuid.uuid4().hex
    engine = create_engine(URL)
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA {schema}'))

    monkeypatch.setenv('DATABASE_URL', URL)
    monkeypatch.setenv('PGOPTIONS', f'-csearch_path={schema}')
    config = Config('alembic.ini')
    try:
        command.upgrade(config, '90cbdd2c3015')
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO {schema}'))
            connection.execute(text("INSERT INTO sync_runs (id,trigger,status,browser_mode) VALUES (812,'manual','running','headless')"))
            connection.execute(text("INSERT INTO source_posts (id,source,owner_id,post_id,source_url,status,body_text) VALUES (813,'vk',-158520732,813,'https://vk.ru/wall-158520732_813','ready','preserved queue text')"))

        command.upgrade(config, 'head')
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO {schema}'))
            assert connection.execute(text('SELECT status, body_text FROM source_posts WHERE id=813')).one() == (
                'ready', 'preserved queue text')
            assert connection.execute(text('SELECT status FROM sync_runs WHERE id=812')).scalar_one() == 'running'
            assert connection.execute(text("SELECT to_regclass('vk_api_budgets')")).scalar_one() == 'vk_api_budgets'
            assert connection.execute(text("SELECT to_regclass('vk_api_calls')")).scalar_one() == 'vk_api_calls'
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        engine.dispose()
