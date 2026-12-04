"""Supplier bill intake archives. These tables are NOT additional cost sources."""
from sqlalchemy import ForeignKey, Integer, JSON, Numeric, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base, TimestampMixin


class SupplierBill(Base, TimestampMixin):
    __tablename__ = 'supplier_bill_intakes'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    data: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    created_by: Mapped[str] = mapped_column(String(128), nullable=False)


class SupplierBillAttachment(Base, TimestampMixin):
    __tablename__ = 'supplier_bill_attachments'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    bill_id: Mapped[str] = mapped_column(ForeignKey('supplier_bill_intakes.id'), nullable=False, index=True)
    source_file_id: Mapped[int] = mapped_column(ForeignKey('purchase_files.id'), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    ocr_state: Mapped[str] = mapped_column(String(20), nullable=False, default='pending')
    ocr_result: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)


class SupplierBillPayment(Base, TimestampMixin):
    __tablename__ = 'supplier_bill_payments'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    bill_id: Mapped[str] = mapped_column(ForeignKey('supplier_bill_intakes.id'), nullable=False, index=True)
    flow_id: Mapped[int] = mapped_column(ForeignKey('alipay_flows.id'), nullable=False, index=True)
    amount: Mapped[object] = mapped_column(Numeric(14, 2), nullable=False)
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)
    basis: Mapped[str] = mapped_column(Text, nullable=False)
    __table_args__ = (UniqueConstraint('bill_id', 'flow_id', name='uq_supplier_bill_payment'),)


class SupplierBillEvent(Base, TimestampMixin):
    __tablename__ = 'supplier_bill_events'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    bill_id: Mapped[str] = mapped_column(ForeignKey('supplier_bill_intakes.id'), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    action: Mapped[str] = mapped_column(String(40), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
