"""Isolated finance batches. Never update historical business tables."""
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class ShadowFinanceBase(DeclarativeBase):
    """Separate metadata: legacy table discovery/migrations never see shadow rows."""
    pass


Base=ShadowFinanceBase


class UnifiedFinanceBatch(Base):
    __tablename__ = 'unified_finance_batches'
    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default='draft')
    cutoff: Mapped[str] = mapped_column(String(32), nullable=False)
    source_version: Mapped[str] = mapped_column(String(128), nullable=False)
    formula_version: Mapped[str] = mapped_column(String(64), nullable=False)
    note_revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source_manifest: Mapped[dict] = mapped_column(JSON, nullable=False)
    verification: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    result_hash: Mapped[Optional[str]] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True))


class UnifiedFinanceRow(Base):
    __tablename__ = 'unified_finance_rows'
    id: Mapped[int] = mapped_column(primary_key=True)
    batch_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    table_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    row_id: Mapped[str] = mapped_column(String(255), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    __table_args__ = (UniqueConstraint('batch_id','table_key','row_id',name='uq_unified_finance_row'),)


class UnifiedFinanceControl(Base):
    __tablename__ = 'unified_finance_control'
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class UnifiedFinanceNote(Base):
    __tablename__ = 'unified_finance_notes'
    id: Mapped[int] = mapped_column(primary_key=True)
    table_key: Mapped[str] = mapped_column(String(128), nullable=False)
    row_id: Mapped[str] = mapped_column(String(255), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    note: Mapped[str] = mapped_column(Text, nullable=False)
    origin: Mapped[str] = mapped_column(String(32), nullable=False)
    author: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (UniqueConstraint('table_key','row_id','revision',name='uq_unified_finance_note_revision'),)
