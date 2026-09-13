"""Keep cloud deletions recoverable after a failed request or worker restart."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy import inspect
revision = "0003_cleanup_pending"
down_revision = "0002_durable_execution"
branch_labels = None
depends_on = None


def upgrade():
    columns = {row['name'] for row in inspect(op.get_bind()).get_columns('personal_copies')}
    if 'cleanup_pending' not in columns:
        op.add_column('personal_copies', sa.Column('cleanup_pending', sa.Boolean(), nullable=False, server_default=sa.text('false')))


def downgrade():
    raise RuntimeError('Complete pending deletions or restore a verified backup before downgrading')
