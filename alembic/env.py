import os
from alembic import context
from sqlalchemy import create_engine, pool
from volrota_sync.models import Base

config = context.config
target_metadata = Base.metadata
url = os.environ.get('DATABASE_URL')
if not url or not url.startswith('postgresql+psycopg://'):
    raise RuntimeError('DATABASE_URL must use postgresql+psycopg')

def run_migrations_offline():
    context.configure(url=url, target_metadata=target_metadata, literal_binds=True, dialect_opts={'paramstyle': 'named'})
    with context.begin_transaction(): context.run_migrations()

def run_migrations_online():
    engine = create_engine(url, poolclass=pool.NullPool, hide_parameters=True)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=target_metadata)
        with context.begin_transaction(): context.run_migrations()
    engine.dispose()

if context.is_offline_mode(): run_migrations_offline()
else: run_migrations_online()
