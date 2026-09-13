"""Adopt legacy schema without deleting data."""
from alembic import op
from sqlalchemy import inspect, Column, Enum
from sqlalchemy.dialects import postgresql
from migrations import schema_v1
from migrations.legacy import upgrade_legacy
revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None

def upgrade():
    connection = op.get_bind()
    existing = set(inspect(connection).get_table_names())
    create_table, create_index = op.create_table, op.create_index
    def table(name, *args, **kwargs):
        if name not in existing:
            if connection.dialect.name == "postgresql":
                args = list(args)
                for index, column in enumerate(args):
                    if isinstance(column, Column) and isinstance(column.type, Enum):
                        enum_type = column.type
                        enum_type.create(connection, checkfirst=True)
                        args[index] = Column(
                            column.name,
                            postgresql.ENUM(*enum_type.enums, name=enum_type.name, create_type=False),
                            nullable=column.nullable, server_default=column.server_default,
                        )
            return create_table(name, *args, **kwargs)
    def index(name, table_name, *args, **kwargs):
        if table_name not in existing:
            return create_index(name, table_name, *args, **kwargs)
    # The frozen generated operations provide exact names, enums, defaults and FKs.
    # Override only this module's operation facade, not Alembic globals.
    class Operations:
        create_table = staticmethod(table)
        create_index = staticmethod(index)
        f = staticmethod(op.f)
    original = schema_v1.op
    try:
        schema_v1.op = Operations
        schema_v1.create_schema()
    finally:
        schema_v1.op = original
    upgrade_legacy(connection)

def downgrade():
    raise RuntimeError("Restore a verified database backup to roll back the baseline")
