"""Add photo metadata without rewriting existing media rows.

Revision ID: 44a11db1e2c0
Revises: 2e14c06ed731
"""
from alembic import op
import sqlalchemy as sa

revision = '44a11db1e2c0'
down_revision = '2e14c06ed731'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('post_media', sa.Column('file_size', sa.BigInteger(), nullable=True))
    op.add_column('post_media', sa.Column('content_type', sa.String(100), nullable=True))
    # Existing rows may contain legacy hashes. Keep them intact; new changes must comply.
    op.execute('ALTER TABLE post_media ADD CONSTRAINT ck_media_file_size_positive CHECK (file_size IS NULL OR file_size > 0) NOT VALID')
    op.execute("ALTER TABLE post_media ADD CONSTRAINT ck_media_sha256 CHECK (sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$') NOT VALID")
    op.execute("ALTER TABLE post_media ADD CONSTRAINT ck_media_download_status CHECK (download_status IS NULL OR download_status IN ('pending', 'downloading', 'downloaded', 'failed')) NOT VALID")
    op.execute("ALTER TABLE post_media ADD CONSTRAINT ck_media_downloaded_metadata CHECK (download_status IS DISTINCT FROM 'downloaded' OR (kind = 'photo' AND local_path IS NOT NULL AND file_size IS NOT NULL AND sha256 IS NOT NULL AND content_type IS NOT NULL)) NOT VALID")


def downgrade():
    op.drop_constraint('ck_media_downloaded_metadata', 'post_media', type_='check')
    op.drop_constraint('ck_media_download_status', 'post_media', type_='check')
    op.drop_constraint('ck_media_sha256', 'post_media', type_='check')
    op.drop_constraint('ck_media_file_size_positive', 'post_media', type_='check')
    op.drop_column('post_media', 'content_type')
    op.drop_column('post_media', 'file_size')
