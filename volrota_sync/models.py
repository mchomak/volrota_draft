"""PostgreSQL state schema; timestamps are timezone-aware."""
from datetime import date, datetime
from uuid import UUID
from sqlalchemy import BigInteger, CheckConstraint, Date, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB, UUID as PGUUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

class Base(DeclarativeBase): pass

def timestamp(): return mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())

def fk(table): return mapped_column(ForeignKey(table, ondelete='RESTRICT'), nullable=False)

class SourcePost(Base):
    __tablename__ = 'source_posts'
    __table_args__ = (UniqueConstraint('source', 'owner_id', 'post_id'), Index('ix_source_status_retry', 'status', 'next_retry_at'), Index('ix_source_published', 'source_published_at'))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    post_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str | None] = mapped_column(Text)
    body_text: Mapped[str | None] = mapped_column(Text)
    source_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    date_raw: Mapped[str | None] = mapped_column(Text)
    date_source: Mapped[str | None] = mapped_column(String(100))
    first_seen_at: Mapped[datetime] = timestamp()
    last_seen_at: Mapped[datetime] = timestamp()
    content_hash: Mapped[str | None] = mapped_column(String(64))
    body_hash: Mapped[str | None] = mapped_column(String(64))
    snapshot: Mapped[dict | None] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(40), nullable=False, server_default='discovered')
    reason: Mapped[str | None] = mapped_column(Text)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamp()
    updated_at: Mapped[datetime] = timestamp()

class PostMedia(Base):
    __tablename__ = 'post_media'
    __table_args__ = (Index('ix_media_post_position', 'source_post_id', 'position'),
                      CheckConstraint('file_size IS NULL OR file_size > 0', name='ck_media_file_size_positive'),
                      CheckConstraint("sha256 IS NULL OR sha256 ~ '^[0-9a-f]{64}$'", name='ck_media_sha256'),
                      CheckConstraint("download_status IS NULL OR download_status IN ('pending', 'downloading', 'downloaded', 'failed')", name='ck_media_download_status'),
                      CheckConstraint("download_status IS DISTINCT FROM 'downloaded' OR (kind = 'photo' AND local_path IS NOT NULL AND file_size IS NOT NULL AND sha256 IS NOT NULL AND content_type IS NOT NULL)", name='ck_media_downloaded_metadata'),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_post_id: Mapped[int] = fk('source_posts.id')
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    vk_owner_id: Mapped[int | None] = mapped_column(BigInteger)
    vk_media_id: Mapped[int | None] = mapped_column(BigInteger)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    source_url: Mapped[str | None] = mapped_column(Text)
    embed_url: Mapped[str | None] = mapped_column(Text)
    local_path: Mapped[str | None] = mapped_column(Text)
    file_size: Mapped[int | None] = mapped_column(BigInteger)
    content_type: Mapped[str | None] = mapped_column(String(100))
    sha256: Mapped[str | None] = mapped_column(String(64))
    download_status: Mapped[str | None] = mapped_column(String(40))
    wp_attachment_id: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = timestamp()
    updated_at: Mapped[datetime] = timestamp()

class WpMapping(Base):
    __tablename__ = 'wp_mappings'
    __table_args__ = (UniqueConstraint('source_post_id', 'target_site'), UniqueConstraint('target_site', 'wp_post_id'), UniqueConstraint('intent_id'))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source_post_id: Mapped[int] = fk('source_posts.id')
    target_site: Mapped[str] = mapped_column(String(512), nullable=False)
    wp_post_id: Mapped[int | None] = mapped_column(BigInteger)
    wp_url: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    intent_id: Mapped[UUID] = mapped_column(PGUUID(as_uuid=True), nullable=False)
    remote_marker: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = timestamp()
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    transferred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_hash: Mapped[str | None] = mapped_column(String(64))
    verification: Mapped[dict | None] = mapped_column(JSONB)

class SyncRun(Base):
    __tablename__ = 'sync_runs'
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    started_at: Mapped[datetime] = timestamp()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(40), nullable=False)
    browser_mode: Mapped[str] = mapped_column(String(32), nullable=False)
    discovered: Mapped[int] = mapped_column(Integer, nullable=False, server_default='0')
    new: Mapped[int] = mapped_column(Integer, nullable=False, server_default='0')
    ready: Mapped[int] = mapped_column(Integer, nullable=False, server_default='0')
    transferred: Mapped[int] = mapped_column(Integer, nullable=False, server_default='0')
    review: Mapped[int] = mapped_column(Integer, nullable=False, server_default='0')
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, server_default='0')
    errors: Mapped[int] = mapped_column(Integer, nullable=False, server_default='0')
    duration_seconds: Mapped[int | None] = mapped_column(Integer)
    error_summary: Mapped[str | None] = mapped_column(Text)

class TransferAttempt(Base):
    __tablename__ = 'transfer_attempts'
    __table_args__ = (UniqueConstraint('source_post_id', 'attempt_no'), Index('ix_attempt_run_post', 'run_id', 'source_post_id'))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[int] = fk('sync_runs.id')
    source_post_id: Mapped[int] = fk('source_posts.id')
    attempt_no: Mapped[int] = mapped_column(Integer, nullable=False)
    stage: Mapped[str] = mapped_column(String(40), nullable=False)
    started_at: Mapped[datetime] = timestamp()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[str | None] = mapped_column(String(40))
    error_code: Mapped[str | None] = mapped_column(String(80))
    error_message: Mapped[str | None] = mapped_column(Text)
    wp_post_id: Mapped[int | None] = mapped_column(BigInteger)
    diagnostic_ref: Mapped[str | None] = mapped_column(Text)

class SyncCheckpoint(Base):
    __tablename__ = 'sync_checkpoints'
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    last_complete_scan_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    run_id: Mapped[int] = fk('sync_runs.id')
    updated_at: Mapped[datetime] = timestamp()
    __table_args__ = (UniqueConstraint('source', 'owner_id'),)

class SyncAnchor(Base):
    """Explicit source identity; legacy timestamp checkpoints are never anchors."""
    __tablename__ = 'sync_anchors'
    __table_args__ = (UniqueConstraint('source', 'owner_id'),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    owner_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    source_post_id: Mapped[int] = fk('source_posts.id')
    wp_mapping_id: Mapped[int | None] = mapped_column(ForeignKey('wp_mappings.id', ondelete='RESTRICT'))
    last_complete_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    latest_published_mapping_id: Mapped[int | None] = mapped_column(ForeignKey('wp_mappings.id', ondelete='RESTRICT'))
    latest_published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = timestamp()


class ScanReconciliation(Base):
    __tablename__ = 'scan_reconciliations'
    __table_args__ = (UniqueConstraint('run_id', 'source_post_id'),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[int] = fk('sync_runs.id')
    source_post_id: Mapped[int] = fk('source_posts.id')
    result: Mapped[str] = mapped_column(String(40), nullable=False)
    wp_mapping_id: Mapped[int | None] = mapped_column(ForeignKey('wp_mappings.id', ondelete='RESTRICT'))
    reason: Mapped[str | None] = mapped_column(Text)


class WriteStep(Base):
    """Append-only observations of external operations for an intent."""
    __tablename__ = 'write_steps'
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    wp_mapping_id: Mapped[int] = fk('wp_mappings.id')
    stage: Mapped[str] = mapped_column(String(40), nullable=False)
    result: Mapped[str] = mapped_column(String(40), nullable=False)
    post_media_id: Mapped[int | None] = mapped_column(ForeignKey('post_media.id', ondelete='RESTRICT'))
    sha256: Mapped[str | None] = mapped_column(String(64))
    remote_id: Mapped[int | None] = mapped_column(BigInteger)
    reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = timestamp()


class VkApiBudget(Base):
    """Persistent monthly reservation counter for VK API attempts."""
    __tablename__ = 'vk_api_budgets'
    __table_args__ = (CheckConstraint('reserved_calls >= 0', name='ck_vk_api_budgets_nonnegative'),)
    period_start: Mapped[date] = mapped_column(Date, primary_key=True)
    reserved_calls: Mapped[int] = mapped_column(Integer, nullable=False, server_default='0')
    updated_at: Mapped[datetime] = timestamp()


class VkApiCall(Base):
    """Append-only ledger; reservations are committed before network attempts."""
    __tablename__ = 'vk_api_calls'
    __table_args__ = (Index('ix_vk_api_calls_period', 'period_start'), Index('ix_vk_api_calls_run', 'run_id'))
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    period_start: Mapped[date] = mapped_column(Date, ForeignKey('vk_api_budgets.period_start', ondelete='RESTRICT'), nullable=False)
    method: Mapped[str] = mapped_column(String(80), nullable=False)
    run_id: Mapped[int | None] = mapped_column(ForeignKey('sync_runs.id', ondelete='RESTRICT'))
    reserved_at: Mapped[datetime] = timestamp()
