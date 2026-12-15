"""Isolated customer follow-ups; no changes to orders."""
from alembic import op
import sqlalchemy as sa

revision = "0165_customer_followups"
down_revision = "0164_purchase_cost_links"
branch_labels = depends_on = None


def common(size):
    return [sa.Column("key", sa.String(size), primary_key=True),
            sa.Column("day", sa.Date(), nullable=False, index=True),
            sa.Column("employee", sa.String(32), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())]


def upgrade():
    op.create_table("customer_followup_days", *common(80),
                    sa.Column("digest", sa.String(64), nullable=False),
                    sa.Column("coverage", sa.JSON(), nullable=False),
                    sa.Column("model", sa.String(96), nullable=False))
    op.create_table("customer_followups", *common(64),
                    sa.Column("fact", sa.JSON(), nullable=False),
                    sa.Column("state", sa.String(16), nullable=False, index=True),
                    sa.Column("revision", sa.Integer(), nullable=False),
                    sa.Column("actions", sa.JSON(), nullable=False))


def downgrade():
    op.drop_table("customer_followups")
    op.drop_table("customer_followup_days")
