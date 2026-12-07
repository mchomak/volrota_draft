"""Append-only external write step observations.

Revision ID: 90cbdd2c3015
Revises: d96cf31a7201
"""
from alembic import op
import sqlalchemy as sa

revision = '90cbdd2c3015'
down_revision = 'd96cf31a7201'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('write_steps',
        sa.Column('id', sa.BigInteger(), primary_key=True),
        sa.Column('wp_mapping_id', sa.BigInteger(), sa.ForeignKey('wp_mappings.id', ondelete='RESTRICT'), nullable=False),
        sa.Column('stage', sa.String(40), nullable=False),
        sa.Column('result', sa.String(40), nullable=False),
        sa.Column('post_media_id', sa.BigInteger(), sa.ForeignKey('post_media.id', ondelete='RESTRICT')),
        sa.Column('sha256', sa.String(64)),
        sa.Column('remote_id', sa.BigInteger()),
        sa.Column('reason', sa.Text()),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()))


def downgrade():
    raise RuntimeError('Write step history must be retained')
