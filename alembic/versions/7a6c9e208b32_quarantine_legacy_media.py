"""Preserve and quarantine legacy media metadata that cannot prove readiness.

Revision ID: 7a6c9e208b32
Revises: 44a11db1e2c0
"""
from alembic import op
import sqlalchemy as sa

revision = '7a6c9e208b32'
down_revision = '44a11db1e2c0'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'legacy_media_metadata',
        sa.Column('media_id', sa.BigInteger(), primary_key=True),
        sa.Column('local_path', sa.Text()),
        sa.Column('sha256', sa.String(64)),
        sa.Column('download_status', sa.String(40)),
        sa.Column('file_size', sa.BigInteger()),
        sa.Column('content_type', sa.String(100)),
    )
    invalid = """(file_size IS NOT NULL AND file_size <= 0)
        OR (sha256 IS NOT NULL AND sha256 !~ '^[0-9a-f]{64}$')
        OR (download_status IS NOT NULL AND download_status NOT IN ('pending','downloading','downloaded','failed'))
        OR (download_status = 'downloaded' AND (kind <> 'photo' OR local_path IS NULL
            OR file_size IS NULL OR sha256 IS NULL OR content_type IS NULL))"""
    op.execute(f"""INSERT INTO legacy_media_metadata
        (media_id, local_path, sha256, download_status, file_size, content_type)
        SELECT id, local_path, sha256, download_status, file_size, content_type
        FROM post_media WHERE {invalid}""")
    op.execute("""UPDATE source_posts SET status='review',
        reason='legacy media metadata requires manual verification'
        WHERE id IN (SELECT m.source_post_id FROM post_media m
                     JOIN legacy_media_metadata a ON a.media_id=m.id)
          AND status NOT IN ('done','writing','wp_uncertain','excluded','source_changed',
                             'pending','duplicate_candidate')""")
    op.execute("""UPDATE post_media SET
        file_size = CASE WHEN file_size > 0 THEN file_size ELSE NULL END,
        sha256 = CASE WHEN sha256 ~ '^[0-9a-f]{64}$' THEN sha256 ELSE NULL END,
        download_status = 'pending'
        WHERE id IN (SELECT media_id FROM legacy_media_metadata)""")
    for name in ('ck_media_file_size_positive', 'ck_media_sha256',
                 'ck_media_download_status', 'ck_media_downloaded_metadata'):
        op.execute(f'ALTER TABLE post_media VALIDATE CONSTRAINT {name}')


def downgrade():
    raise RuntimeError('Irreversible safety migration: retain legacy media audit data')
