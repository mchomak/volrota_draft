import os
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url

from volrota_sync.db import Database
from volrota_sync.models import Base, SyncRun, VkApiBudget, VkApiCall
from volrota_sync.vk_budget import VKApiBudgetExceeded, budget_usage, reserve_vk_api_call

URL = os.environ.get('VOLROTA_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='requires a disposable PostgreSQL database')


@pytest.fixture
def budget_db():
    schema = 'vk_budget_test_' + uuid.uuid4().hex
    admin = create_engine(URL)
    with admin.begin() as connection:
        connection.execute(text(f'CREATE SCHEMA {schema}'))
    scoped_url = make_url(URL).update_query_dict(
        {'options': f'-csearch_path={schema}'}).render_as_string(hide_password=False)
    db = Database(scoped_url)
    try:
        Base.metadata.create_all(db.engine)
        yield db
    finally:
        Base.metadata.drop_all(db.engine)
        db.engine.dispose()
        with admin.begin() as connection:
            connection.execute(text(f'DROP SCHEMA {schema} CASCADE'))
        admin.dispose()


def settings(limit):
    return SimpleNamespace(vk_api_budget_monthly=limit)


def test_reservations_are_persistent_and_count_failed_attempts(budget_db):
    with budget_db.session() as session:
        run = SyncRun(trigger='manual', status='running', browser_mode='headless')
        session.add(run)
        session.flush()
        run_id = run.id

    reserve_vk_api_call(budget_db, settings(3), 'wall.get', run_id)
    reserve_vk_api_call(budget_db, settings(3), 'wall.getById', run_id)
    # Reservation commits before HTTP, so a process crash still spends it.
    reserve_vk_api_call(budget_db, settings(3), 'video.get')
    with pytest.raises(VKApiBudgetExceeded):
        reserve_vk_api_call(budget_db, settings(3), 'wall.get')

    assert budget_usage(budget_db) == 3
    with budget_db.session() as session:
        calls = session.scalars(select(VkApiCall).order_by(VkApiCall.id)).all()
        assert [(call.method, call.run_id) for call in calls] == [
            ('wall.get', run_id), ('wall.getById', run_id), ('video.get', None)
        ]
        assert session.scalar(select(VkApiBudget.reserved_calls)) == 3


def test_monthly_period_rollover_keeps_old_audit_and_starts_fresh_quota(budget_db, monkeypatch):
    import volrota_sync.vk_budget as module
    monkeypatch.setattr(module, '_utc_month', lambda: date(2026, 12, 1))
    reserve_vk_api_call(budget_db, settings(1), 'wall.get')
    with pytest.raises(VKApiBudgetExceeded):
        reserve_vk_api_call(budget_db, settings(1), 'wall.get')

    monkeypatch.setattr(module, '_utc_month', lambda: date(2027, 1, 1))
    reserve_vk_api_call(budget_db, settings(1), 'wall.get')
    assert budget_usage(budget_db) == 1
    assert budget_usage(budget_db, date(2026, 12, 1)) == 1


def test_concurrent_reservations_cannot_exceed_month_limit(budget_db):
    def reserve(_):
        try:
            reserve_vk_api_call(budget_db, settings(5), 'wall.get')
            return True
        except VKApiBudgetExceeded:
            return False

    with ThreadPoolExecutor(max_workers=12) as executor:
        outcomes = list(executor.map(reserve, range(12)))
    assert sum(outcomes) == 5
    assert budget_usage(budget_db) == 5
    with budget_db.session() as session:
        assert session.scalar(select(VkApiBudget.reserved_calls)) == 5
        assert len(session.scalars(select(VkApiCall)).all()) == 5
