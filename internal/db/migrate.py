"""Explicit, serialized schema upgrades, separate from service startup."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import inspect, text


def migration_config() -> Config:
    import migrations
    config = Config()
    config.set_main_option("script_location", str(Path(migrations.__file__).parent))
    return config


async def upgrade_database(engine) -> None:
    config = migration_config()
    async with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            await connection.execute(text("SELECT pg_advisory_xact_lock(1398230349)"))
        elif connection.dialect.name == "sqlite":
            await connection.execute(text("BEGIN IMMEDIATE"))
        def upgrade(sync_connection):
            config.attributes["connection"] = sync_connection
            command.upgrade(config, "head")
        await connection.run_sync(upgrade)


def _check_required_tables_and_columns(sync_connection) -> list[str]:
    from internal.db import models as _models  # noqa: F401
    from internal.db.base import Base

    inspector = inspect(sync_connection)
    actual_tables = set(inspector.get_table_names())
    issues: list[str] = []
    for table_name, table in Base.metadata.tables.items():
        if table_name not in actual_tables:
            issues.append(f"missing table '{table_name}'")
            continue
        actual_columns = {col["name"] for col in inspector.get_columns(table_name)}
        missing_cols = sorted(
            col.name for col in table.columns if col.name not in actual_columns
        )
        if missing_cols:
            issues.append(f"table '{table_name}' missing columns: {', '.join(missing_cols)}")
    return issues


async def check_schema(engine) -> None:
    expected = ScriptDirectory.from_config(migration_config()).get_current_head()
    async with engine.connect() as connection:
        actual = await connection.run_sync(
            lambda conn: MigrationContext.configure(conn).get_current_revision()
        )
        if actual != expected:
            raise RuntimeError(
                "Database migration required: run python -m scripts.migrate_db before starting services"
            )
        issues = await connection.run_sync(_check_required_tables_and_columns)
    if issues:
        raise RuntimeError(
            "Database schema mismatch despite head revision: " + "; ".join(issues)
        )
