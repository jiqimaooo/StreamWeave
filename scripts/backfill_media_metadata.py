"""One-time complete metadata backfill. Defaults to a read-only dry-run."""

from __future__ import annotations

import argparse
import asyncio
import json

from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory
from internal.db.models import MediaType
from internal.metadata.backfill import BackfillSelector, run_backfill


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="补齐历史媒体的完整 TMDB 数据与现有 NFO（默认 dry-run）"
    )
    parser.add_argument("--media-item-id", action="append", default=[])
    parser.add_argument("--tmdb-id", action="append", default=[])
    parser.add_argument(
        "--media-type",
        choices=[value.value for value in MediaType],
    )
    parser.add_argument("--all", action="store_true", dest="all_items")
    parser.add_argument(
        "--apply",
        action="store_true",
        help="实际写入数据库和现有 NFO；未提供时只输出计划",
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    selector = BackfillSelector(
        media_item_ids=tuple(dict.fromkeys(args.media_item_id)),
        tmdb_ids=tuple(dict.fromkeys(args.tmdb_id)),
        media_type=MediaType(args.media_type) if args.media_type else None,
        all_items=args.all_items,
    )
    try:
        selector.validate()
        factory = get_session_factory()
        async with factory() as session:
            settings = await get_effective_settings(session)
        summary = await run_backfill(
            factory,
            settings,
            selector,
            apply=args.apply,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        return 2
    print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    return 1 if summary.failed else 0


def main() -> int:
    return asyncio.run(_run(build_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
