"""Daily, de-identified service notes. Never store raw chats or screenshots."""
from datetime import date
from sqlalchemy import Date, JSON, String
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base, TimestampMixin


class FollowupDay(Base, TimestampMixin):
    __tablename__ = "customer_followup_days"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    employee: Mapped[str] = mapped_column(String(32))
    digest: Mapped[str] = mapped_column(String(64))
    coverage: Mapped[dict] = mapped_column(JSON)
    model: Mapped[str] = mapped_column(String(96))


class Followup(Base, TimestampMixin):
    __tablename__ = "customer_followups"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    day: Mapped[date] = mapped_column(Date, index=True)
    employee: Mapped[str] = mapped_column(String(32))
    fact: Mapped[dict] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(16), index=True)
    revision: Mapped[int]
    actions: Mapped[list] = mapped_column(JSON)
