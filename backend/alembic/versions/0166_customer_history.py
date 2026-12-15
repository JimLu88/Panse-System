"""Isolated private customer archive. Never change orders."""
from alembic import op
import sqlalchemy as sa

revision = "0166_customer_history"
down_revision = "0165_customer_followups"
branch_labels = depends_on = None


def upgrade():
    op.create_table("chat_customers", sa.Column("peer", sa.String(64), primary_key=True),
                    sa.Column("nickname", sa.Text, nullable=False))
    op.create_table("chat_messages",
                    sa.Column("source", sa.String(90), primary_key=True),
                    sa.Column("seq", sa.Integer, primary_key=True),
                    sa.Column("peer", sa.String(64), nullable=False),
                    sa.Column("day", sa.Date, index=True),
                    sa.Column("clock", sa.String(8), nullable=False),
                    sa.Column("speaker", sa.String(16), nullable=False),
                    sa.Column("body", sa.Text, nullable=False),
                    sa.Column("original", sa.Text, nullable=False),
                    sa.Column("label", sa.String(32), nullable=False),
                    sa.Column("digest", sa.String(64), nullable=False))
    op.create_index("ix_chat_timeline", "chat_messages", ["peer","day","clock","source","seq"])
    op.create_table("chat_order_refs", sa.Column("peer", sa.String(64), primary_key=True),
                    sa.Column("number", sa.String(24), primary_key=True, index=True),
                    sa.Column("evidence", sa.String(16), primary_key=True))


def downgrade():
    for name in ("chat_order_refs", "chat_messages", "chat_customers"):
        op.drop_table(name)
