"""Versioned temporary campaign prices; retain every prior calculation."""
from alembic import op
import sqlalchemy as sa
revision = '0162_tmp_campaign'
down_revision = '0161'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('temporary_campaign_versions',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('kind', sa.String(24), nullable=False),
        sa.Column('series', sa.String(80), nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('payload', sa.JSON, nullable=False),
        sa.Column('fingerprint', sa.String(64), nullable=False),
        sa.Column('created_by', sa.String(128), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint('series', 'revision', name='uq_temporary_campaign_revision'))
    op.create_index('ix_temporary_campaign_versions_kind', 'temporary_campaign_versions', ['kind'])
    op.create_index('ix_temporary_campaign_versions_series', 'temporary_campaign_versions', ['series'])
    op.create_table('temporary_campaign_executions',
        sa.Column('id', sa.String(32), primary_key=True),
        sa.Column('version_id', sa.String(32), nullable=False),
        sa.Column('item_id', sa.String(64), nullable=False),
        sa.Column('sku_id', sa.String(64), nullable=False),
        sa.Column('request_id', sa.String(80), nullable=False, unique=True),
        sa.Column('status', sa.String(24), nullable=False),
        sa.Column('effective_at', sa.DateTime(timezone=True)),
        sa.Column('payload', sa.JSON, nullable=False),
        sa.Column('created_by', sa.String(128), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.create_index('ix_temporary_campaign_executions_version_id', 'temporary_campaign_executions', ['version_id'])


def downgrade():
    raise RuntimeError('Temporary price and financial history must be archived, not dropped')
