"""Alembic uses the same async driver and upgrade lock as the application."""

import asyncio
from alembic import context
from internal.db.base import Base, close_db, get_engine
from internal.db import models  # noqa: F401
from internal.db.migrate import upgrade_database

connection = context.config.attributes.get("connection")
if context.is_offline_mode():
    raise RuntimeError("Legacy schema adoption requires an online database")
if connection is not None:
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()
else:
    async def run():
        try:
            await upgrade_database(get_engine())
        finally:
            await close_db()
    asyncio.run(run())
