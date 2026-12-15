"""Private chat archive, isolated from follow-up packets and AI tasks."""
from datetime import date
from sqlalchemy import Index, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from app.models.base import Base


class ChatCustomer(Base):
    __tablename__ = "chat_customers"
    peer: Mapped[str] = mapped_column(String(64), primary_key=True)
    nickname: Mapped[str] = mapped_column(Text)


class ChatMessage(Base):
    __tablename__ = "chat_messages"
    __table_args__ = (Index("ix_chat_timeline", "peer", "day", "clock", "source", "seq"),)
    source: Mapped[str] = mapped_column(String(90), primary_key=True)
    seq: Mapped[int] = mapped_column(primary_key=True)
    peer: Mapped[str] = mapped_column(String(64))
    day: Mapped[date | None] = mapped_column(index=True)
    clock: Mapped[str] = mapped_column(String(8))
    speaker: Mapped[str] = mapped_column(String(16))
    body: Mapped[str] = mapped_column(Text)
    original: Mapped[str] = mapped_column(Text)
    label: Mapped[str] = mapped_column(String(32))
    digest: Mapped[str] = mapped_column(String(64))


class ChatOrder(Base):
    __tablename__ = "chat_order_refs"
    peer: Mapped[str] = mapped_column(String(64), primary_key=True)
    number: Mapped[str] = mapped_column(String(24), primary_key=True, index=True)
    evidence: Mapped[str] = mapped_column(String(16), primary_key=True)
