"""Opt-in procurement links; legacy estimates remain untouched."""
from decimal import Decimal
from typing import Optional
from sqlalchemy import Boolean, ForeignKey, JSON, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base, TimestampMixin


class PurchaseCostLink(Base, TimestampMixin):
    __tablename__ = 'purchase_cost_links'
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    purchase_id: Mapped[int] = mapped_column(ForeignKey('part_purchases.id'), index=True)
    order_id: Mapped[int] = mapped_column(ForeignKey('orders.id'), index=True)
    accessory_item_id: Mapped[Optional[int]] = mapped_column(ForeignKey('order_accessory_items.id', ondelete='SET NULL'))
    kind: Mapped[str] = mapped_column(String(24))
    qty: Mapped[Decimal] = mapped_column(Numeric(12, 4))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    basis: Mapped[dict] = mapped_column(JSON, default=dict)
    actor: Mapped[str] = mapped_column(String(128))


class PurchaseCostSource(Base, TimestampMixin):
    __tablename__ = 'purchase_cost_sources'
    purchase_id: Mapped[int] = mapped_column(ForeignKey('part_purchases.id'), primary_key=True)
    original_related_orders: Mapped[Optional[str]] = mapped_column(Text)
    last_related_orders: Mapped[Optional[str]] = mapped_column(Text)


class PurchaseCostEvent(Base, TimestampMixin):
    __tablename__ = 'purchase_cost_events'
    id: Mapped[int] = mapped_column(primary_key=True)
    link_key: Mapped[str] = mapped_column(String(80), index=True)
    actor: Mapped[str] = mapped_column(String(128))
    data: Mapped[dict] = mapped_column(JSON)


class PurchasedProduct(Base, TimestampMixin):
    __tablename__ = 'purchased_products'
    product_code: Mapped[str] = mapped_column(String(32), primary_key=True)
    basis: Mapped[str] = mapped_column(Text)
