"""ERP image ratings and content tags; existing files remain untouched."""
from alembic import op
import sqlalchemy as sa

revision = '0161'
down_revision = '0160'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('gallery_annotations',
        sa.Column('path', sa.String(768), primary_key=True),
        sa.Column('product_code', sa.String(32), nullable=False),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('fingerprint', sa.String(100), nullable=False),
        sa.Column('sha256', sa.String(64), nullable=False),
        sa.Column('payload', sa.JSON, nullable=False),
        sa.Column('updated_by', sa.String(128), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False))
    op.create_index('ix_gallery_annotations_product_code', 'gallery_annotations', ['product_code'])


def downgrade():
    op.drop_index('ix_gallery_annotations_product_code', table_name='gallery_annotations')
    op.drop_table('gallery_annotations')
