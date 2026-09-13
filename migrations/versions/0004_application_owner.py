"""Fence resumable applications against workers with expired leases."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
revision = "0004_application_owner"
down_revision = "0003_cleanup_pending"
branch_labels = None
depends_on = None


def upgrade():
    columns = {row['name'] for row in inspect(op.get_bind()).get_columns('directed_search_applications')}
    if 'run_owner' not in columns:
        op.add_column('directed_search_applications', sa.Column('run_owner', sa.String(64), nullable=True))


def downgrade():
    raise RuntimeError('Stop application workers and restore a verified backup before downgrading')
