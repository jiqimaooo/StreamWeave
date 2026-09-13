"""Run the versioned database upgrade once before starting API and workers."""

import asyncio

from internal.db.base import close_db, get_engine
from internal.db.migrate import upgrade_database


async def main() -> None:
    try:
        await upgrade_database(get_engine())
    finally:
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
