import os

import pytest
from sqlalchemy import text

from volrota_sync.db import Database, LOCK_KEY


URL = os.environ.get('VOLROTA_LOCK_TEST_DATABASE_URL')
pytestmark = pytest.mark.skipif(not URL, reason='set VOLROTA_LOCK_TEST_DATABASE_URL to a disposable PostgreSQL database')


def test_terminated_lock_owner_is_detected_before_further_work():
    from volrota_sync.db import LockLostError

    db = Database(URL)
    try:
        with db.run_lock() as lock:
            assert lock
            lock.assert_held()
            with db.engine.connect() as control:
                pid = control.execute(text('''
                    SELECT pid FROM pg_locks
                    WHERE locktype = 'advisory' AND granted
                      AND classid = :high AND objid = :low AND objsubid = 1
                      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                '''), {'high': LOCK_KEY >> 32, 'low': LOCK_KEY & 0xffffffff}).scalar_one()
                assert control.execute(text('SELECT pg_terminate_backend(:pid)'), {'pid': pid}).scalar_one()
                control.commit()
            with db.run_lock() as replacement:
                assert replacement
                replacement.assert_held()
                with pytest.raises(LockLostError):
                    lock.assert_held()
                with pytest.raises(LockLostError):
                    lock.assert_held()
    finally:
        db.engine.dispose()


def test_unacquired_lock_cannot_be_asserted():
    from volrota_sync.db import LockLostError

    db = Database(URL)
    try:
        with db.run_lock() as first:
            assert first
            with db.run_lock() as second:
                assert not second
                with pytest.raises(LockLostError):
                    second.assert_held()
    finally:
        db.engine.dispose()
