"""Independent supplier bill originals, preprocessing and payment allocation archive."""
from alembic import op
import sqlalchemy as sa

revision = '0163_supplier_bills'
down_revision = '0162_tmp_campaign'
branch_labels = None
depends_on = None


def timestamps():
    return [sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())]


def upgrade():
    op.create_table('supplier_bill_intakes',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('data', sa.JSON, nullable=False),
        sa.Column('created_by', sa.String(128), nullable=False), *timestamps())
    op.create_table('supplier_bill_attachments',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('bill_id', sa.String(32), sa.ForeignKey('supplier_bill_intakes.id'), nullable=False),
        sa.Column('source_file_id', sa.Integer, sa.ForeignKey('purchase_files.id'), nullable=False),
        sa.Column('position', sa.Integer, nullable=False),
        sa.Column('sha256', sa.String(64), nullable=False, unique=True),
        sa.Column('ocr_state', sa.String(20), nullable=False),
        sa.Column('ocr_result', sa.JSON, nullable=False), *timestamps())
    op.create_index('ix_supplier_bill_attachments_bill_id', 'supplier_bill_attachments', ['bill_id'])
    op.create_table('supplier_bill_payments',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('bill_id', sa.String(32), sa.ForeignKey('supplier_bill_intakes.id'), nullable=False),
        sa.Column('flow_id', sa.Integer, sa.ForeignKey('alipay_flows.id'), nullable=False),
        sa.Column('amount', sa.Numeric(14, 2), nullable=False),
        sa.Column('snapshot', sa.JSON, nullable=False),
        sa.Column('basis', sa.Text, nullable=False), *timestamps(),
        sa.UniqueConstraint('bill_id', 'flow_id', name='uq_supplier_bill_payment'))
    op.create_index('ix_supplier_bill_payments_bill_id', 'supplier_bill_payments', ['bill_id'])
    op.create_index('ix_supplier_bill_payments_flow_id', 'supplier_bill_payments', ['flow_id'])
    op.create_table('supplier_bill_events',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('bill_id', sa.String(32), sa.ForeignKey('supplier_bill_intakes.id'), nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('actor', sa.String(128), nullable=False),
        sa.Column('action', sa.String(40), nullable=False),
        sa.Column('payload', sa.JSON, nullable=False), *timestamps())
    op.create_index('ix_supplier_bill_events_bill_id', 'supplier_bill_events', ['bill_id'])


def downgrade():
    raise RuntimeError('账单原件、人工确认和付款历史必须保留，禁止直接删除')
