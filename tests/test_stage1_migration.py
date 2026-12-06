"""Exercise migration of existing rows against a disposable PostgreSQL database."""
import os
import uuid

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text

URL = os.environ.get('VOLROTA_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='requires a disposable PostgreSQL database')


def test_legacy_media_remains_auditable_and_can_be_updated(monkeypatch):
    schema = 'stage1_' + uuid.uuid4().hex
    engine = create_engine(URL)
    with engine.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA {schema}'))
    monkeypatch.setenv('DATABASE_URL', URL)
    monkeypatch.setenv('PGOPTIONS', f'-csearch_path={schema}')
    config = Config('alembic.ini')
    try:
        command.upgrade(config, '2e14c06ed731')
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO {schema}'))
            connection.execute(text("INSERT INTO source_posts (id,source,owner_id,post_id,source_url,status) VALUES (1,'vk',-1,1,'https://vk.ru/wall-1_1','ready')"))
            connection.execute(text("INSERT INTO post_media (id,source_post_id,kind,position,local_path,sha256,download_status) VALUES (1,1,'photo',1,'old/path','legacy-hash','downloaded')"))
            connection.execute(text("INSERT INTO post_media (id,source_post_id,kind,position,local_path,sha256,download_status) VALUES (2,1,'photo',2,'old/second',:digest,'downloaded')"), {'digest': 'a' * 64})
            connection.execute(text("INSERT INTO source_posts (id,source,owner_id,post_id,source_url,status,reason) VALUES (2,'vk',-1,2,'https://vk.ru/wall-1_2','pending','legacy decision'), (3,'vk',-1,3,'https://vk.ru/wall-1_3','duplicate_candidate','possible duplicate')"))
            connection.execute(text("INSERT INTO post_media (id,source_post_id,kind,position,download_status) VALUES (3,2,'photo',1,'downloaded'),(4,3,'photo',1,'downloaded')"))
        # Also cover installations where the previous migration was already applied.
        command.upgrade(config, '44a11db1e2c0')
        command.upgrade(config, 'head')
        with engine.begin() as connection:
            connection.execute(text(f'SET LOCAL search_path TO {schema}'))
            archived = connection.execute(text('SELECT local_path, sha256, download_status FROM legacy_media_metadata WHERE media_id=1')).one()
            assert tuple(archived) == ('old/path', 'legacy-hash', 'downloaded')
            row = connection.execute(text('SELECT local_path, sha256, download_status FROM post_media WHERE id=1')).one()
            assert tuple(row) == ('old/path', None, 'pending')
            second = connection.execute(text('SELECT local_path, sha256, download_status FROM post_media WHERE id=2')).one()
            assert tuple(second) == ('old/second', 'a' * 64, 'pending')
            assert connection.execute(text('SELECT status FROM source_posts WHERE id=1')).scalar_one() == 'review'
            protected = connection.execute(text('SELECT status, reason FROM source_posts WHERE id IN (2,3) ORDER BY id')).all()
            assert protected == [('pending', 'legacy decision'), ('duplicate_candidate', 'possible duplicate')]
            connection.execute(text('UPDATE post_media SET position=2 WHERE id=1'))
    finally:
        with engine.begin() as connection:
            connection.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        engine.dispose()
