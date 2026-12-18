"""SQLAlchemy 2.0 models. This file IS the schema (no migrations - see decisions.md).

Locking order used everywhere in the code base, so deadlocks cannot happen:

    transfer row  ->  tenant row          (never the other way round)

POST /transfers only locks the tenant row (the transfer row does not exist yet).
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    # Only the SHA-256 of the API key is stored, never the key itself.
    api_key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    quota_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    used_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    reserved_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)

    # The database refuses to ever store a negative counter or an over-allocated
    # tenant, even if application code has a bug. This is the last line of defence
    # behind the SELECT ... FOR UPDATE in services/quota.py.
    __table_args__ = (
        CheckConstraint("quota_bytes >= 0", name="ck_tenant_quota_nonneg"),
        CheckConstraint("used_bytes >= 0", name="ck_tenant_used_nonneg"),
        CheckConstraint("reserved_bytes >= 0", name="ck_tenant_reserved_nonneg"),
        CheckConstraint(
            "used_bytes + reserved_bytes <= quota_bytes", name="ck_tenant_within_quota"
        ),
    )


class Transfer(Base):
    __tablename__ = "transfers"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), nullable=False, index=True)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    chunk_size: Mapped[int] = mapped_column(Integer, nullable=False)
    total_chunks: Mapped[int] = mapped_column(Integer, nullable=False)
    # 'uploading' -> 'completed'. Abandoned/aborted transfers are DELETED, not flagged.
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="uploading")
    file_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    last_activity_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('uploading','completed')", name="ck_transfer_status"),
        CheckConstraint("size_bytes > 0", name="ck_transfer_size_pos"),
        # Used by the sweeper: WHERE status='uploading' AND last_activity_at < cutoff
        Index("ix_transfers_status_activity", "status", "last_activity_at"),
    )


class Chunk(Base):
    """One row per ACCEPTED chunk. A row exists only if the chunk file is durable."""

    __tablename__ = "chunks"

    transfer_id: Mapped[str] = mapped_column(
        ForeignKey("transfers.id", ondelete="CASCADE"), primary_key=True
    )
    idx: Mapped[int] = mapped_column(Integer, primary_key=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class FileObject(Base):
    """A finished, immutable file. A row here means objects/<id> is complete on disk."""

    __tablename__ = "files"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), nullable=False, index=True)
    transfer_id: Mapped[str] = mapped_column(String(36), nullable=False)
    filename: Mapped[str] = mapped_column(String(255), nullable=False)
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class Link(Base):
    """A signed download link. The HMAC token proves WE issued it; this row says
    whether it is still allowed (revocation) and is the source of truth for expiry."""

    __tablename__ = "links"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    file_id: Mapped[str] = mapped_column(
        ForeignKey("files.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
