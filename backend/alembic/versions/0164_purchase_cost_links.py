"""Scoped, auditable purchase cost links; no historical cost backfill."""
from alembic import op
import sqlalchemy as sa

revision = '0164_purchase_cost_links'
down_revision = '0163_supplier_bills'
branch_labels = None
depends_on = None


def times():
    return [sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())]


def upgrade():
    op.create_table('purchase_cost_links',
        sa.Column('key', sa.String(80), primary_key=True),
        sa.Column('purchase_id', sa.Integer, sa.ForeignKey('part_purchases.id'), nullable=False),
        sa.Column('order_id', sa.Integer, sa.ForeignKey('orders.id'), nullable=False),
        sa.Column('accessory_item_id', sa.Integer, sa.ForeignKey('order_accessory_items.id', ondelete='SET NULL')),
        sa.Column('kind', sa.String(24), nullable=False),
        sa.Column('qty', sa.Numeric(12,4), nullable=False),
        sa.Column('active', sa.Boolean, nullable=False),
        sa.Column('basis', sa.JSON, nullable=False),
        sa.Column('actor', sa.String(128), nullable=False), *times())
    for column in ('purchase_id','order_id'):
        op.create_index('ix_purchase_cost_links_'+column, 'purchase_cost_links', [column])
    op.create_table('purchase_cost_sources',
        sa.Column('purchase_id', sa.Integer, sa.ForeignKey('part_purchases.id'), primary_key=True),
        sa.Column('original_related_orders', sa.Text), sa.Column('last_related_orders', sa.Text), *times())
    op.create_table('purchase_cost_events', sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('link_key', sa.String(80), nullable=False), sa.Column('actor', sa.String(128), nullable=False),
        sa.Column('data', sa.JSON, nullable=False), *times())
    op.create_index('ix_purchase_cost_events_link_key','purchase_cost_events',['link_key'])
    table = op.create_table('purchased_products', sa.Column('product_code', sa.String(32), primary_key=True),
        sa.Column('basis', sa.Text, nullable=False), *times())
    op.bulk_insert(table, [dict(product_code=code, basis='2026-12-04 用户确认外购成品，无需配件 BOM')
                          for code in ('PPS26220071018','PPS26220081020')])


def downgrade():
    for name in ('purchase_cost_events','purchase_cost_sources','purchase_cost_links','purchased_products'):
        op.drop_table(name)
