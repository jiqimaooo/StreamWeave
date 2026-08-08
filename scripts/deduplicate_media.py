"""Generate or apply a conservative MediaFile duplicate cleanup plan."""

from __future__ import annotations

import argparse
import asyncio
import json

from internal.db.base import get_session_factory, init_db
from internal.catalog.dedup import (
    deduplicate_media_item_files,
    plan_media_file_dedup,
)


async def _run(apply: bool) -> int:
    await init_db()
    factory = get_session_factory()
    async with factory() as session:
        if not apply:
            report = await plan_media_file_dedup(session)
            print(json.dumps([row.to_dict() for row in report], ensure_ascii=False, indent=2))
            return 0

        report = await plan_media_file_dedup(session)
        for row in report:
            await deduplicate_media_item_files(
                session,
                row.media_item_id,
                dry_run=False,
            )
        await session.commit()
        print(json.dumps([row.to_dict() for row in report], ensure_ascii=False, indent=2))
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="mark duplicates invalid and merge distinct sources; never delete originals",
    )
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_run(args.apply)))


if __name__ == "__main__":
    main()
