from contextlib import contextmanager
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

# A single global key deliberately serializes all writers, including different sources.
LOCK_KEY = 0x564f4c524f5441


class LockLostError(RuntimeError):
    """The run must stop because advisory-lock ownership cannot be confirmed."""


class RunLock:
    def __init__(self, conn, acquired):
        self._conn = conn
        self._acquired = acquired
        self._lost = False
        self._active = True

    def __bool__(self):
        return self._active and self._acquired and not self._lost

    def assert_held(self):
        """Check this session's lock now; ownership may still be lost afterwards."""
        if not self:
            raise LockLostError('run lock is not held')
        try:
            held = self._conn.execute(text('''
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks
                    WHERE locktype = 'advisory' AND granted
                      AND pid = pg_backend_pid()
                      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
                      AND classid = :high AND objid = :low AND objsubid = 1
                )
            '''), {'high': LOCK_KEY >> 32, 'low': LOCK_KEY & 0xffffffff}).scalar_one()
            self._conn.commit()
        except Exception as exc:
            self._lost = True
            self._conn.invalidate()
            raise LockLostError('could not verify run lock') from exc
        if not held:
            self._lost = True
            self._conn.invalidate()
            raise LockLostError('run lock was lost')


class Database:
    def __init__(self, url):
        self.engine = create_engine(url, pool_pre_ping=True, hide_parameters=True)
        if self.engine.dialect.name != 'postgresql':
            raise ValueError('PostgreSQL required')

    @contextmanager
    def session(self):
        with Session(self.engine, expire_on_commit=False) as session:
            with session.begin():
                yield session

    @contextmanager
    def run_lock(self):
        # Never return a connection still holding a session lock to the pool.
        with self.engine.connect() as conn:
            acquired = conn.execute(text('SELECT pg_try_advisory_lock(:key)'), {'key': LOCK_KEY}).scalar_one()
            conn.commit()
            lock = RunLock(conn, acquired)
            try:
                yield lock
            finally:
                lock._active = False
                if acquired and not lock._lost:
                    try:
                        conn.rollback()
                        released = conn.execute(text('SELECT pg_advisory_unlock(:key)'), {'key': LOCK_KEY}).scalar_one()
                        conn.commit()
                        if not released: conn.invalidate()
                    except Exception:
                        conn.invalidate()
                        raise
