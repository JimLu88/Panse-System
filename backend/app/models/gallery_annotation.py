"""ERP-owned image curation. Customer-service apps may only consume it."""
from sqlalchemy import JSON, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base, TimestampMixin


class GalleryAnnotation(Base, TimestampMixin):
    __tablename__ = 'gallery_annotations'
    path: Mapped[str] = mapped_column(String(768), primary_key=True)
    product_code: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    fingerprint: Mapped[str] = mapped_column(String(100), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    updated_by: Mapped[str] = mapped_column(String(128), nullable=False)
