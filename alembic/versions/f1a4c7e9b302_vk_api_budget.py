"""Persist VK API monthly reservations and attempt details.

Revision ID: f1a4c7e9b302
Revises: 90cbdd2c3015
"""
from alembic import op
import sqlalchemy as sa

revision = 'f1a4c7e9b302'
down_revision = '90cbdd2c3015'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('vk_api_budgets',
        sa.Column('period_start', sa.Date(), primary_key=True),
        sa.Column('reserved_calls', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint('reserved_calls >= 0', name='ck_vk_api_budgets_nonnegative'))
    op.create_table('vk_api_calls',
        sa.Column('id', sa.BigInteger(), primary_key=True),
        sa.Column('period_start', sa.Date(), sa.ForeignKey('vk_api_budgets.period_start', ondelete='RESTRICT'), nullable=False),
        sa.Column('method', sa.String(80), nullable=False),
        sa.Column('run_id', sa.BigInteger(), sa.ForeignKey('sync_runs.id', ondelete='RESTRICT')),
        sa.Column('reserved_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))
    op.create_index('ix_vk_api_calls_period', 'vk_api_calls', ['period_start'])
    op.create_index('ix_vk_api_calls_run', 'vk_api_calls', ['run_id'])


def downgrade():
    raise RuntimeError('VK API budget reservation history must be retained')
