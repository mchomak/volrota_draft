"""Explicit anchor and per-run reconciliation; retain legacy checkpoints.

Revision ID: d96cf31a7201
Revises: 7a6c9e208b32
"""
from alembic import op
import sqlalchemy as sa

revision = 'd96cf31a7201'
down_revision = '7a6c9e208b32'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('sync_anchors',
        sa.Column('id', sa.BigInteger(), primary_key=True),
        sa.Column('source', sa.String(32), nullable=False),
        sa.Column('owner_id', sa.BigInteger(), nullable=False),
        sa.Column('source_post_id', sa.BigInteger(), sa.ForeignKey('source_posts.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('wp_mapping_id', sa.BigInteger(), sa.ForeignKey('wp_mappings.id', ondelete='RESTRICT')),
        sa.Column('last_complete_scan_at', sa.DateTime(timezone=True)),
        sa.Column('latest_published_mapping_id', sa.BigInteger(), sa.ForeignKey('wp_mappings.id', ondelete='RESTRICT')),
        sa.Column('latest_published_at', sa.DateTime(timezone=True)),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('source', 'owner_id'))
    op.create_table('scan_reconciliations',
        sa.Column('id', sa.BigInteger(), primary_key=True),
        sa.Column('run_id', sa.BigInteger(), sa.ForeignKey('sync_runs.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('source_post_id', sa.BigInteger(), sa.ForeignKey('source_posts.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('result', sa.String(40), nullable=False),
        sa.Column('wp_mapping_id', sa.BigInteger(), sa.ForeignKey('wp_mappings.id', ondelete='RESTRICT')),
        sa.Column('reason', sa.Text()),
        sa.UniqueConstraint('run_id', 'source_post_id'))


def downgrade():
    raise RuntimeError('Anchor and reconciliation history must be retained')
