"""Explicit, serialized schema upgrades, separate from service startup."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text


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


async def check_schema(engine) -> None:
    expected = ScriptDirectory.from_config(migration_config()).get_current_head()
    async with engine.connect() as connection:
        actual = await connection.run_sync(
            lambda conn: MigrationContext.configure(conn).get_current_revision()
        )
    if actual != expected:
        raise RuntimeError("Database migration required: run python -m scripts.migrate_db before starting services")
