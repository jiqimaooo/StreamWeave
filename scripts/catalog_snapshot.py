"""CLI tool to export, audit, and import sanitized StreamWeave catalog snapshots."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from internal.catalog.snapshot import (
    audit_snapshot_archive,
    collect_environment_secrets,
    export_catalog_snapshot,
    import_catalog_snapshot,
)
from internal.config.runtime import get_effective_settings
from internal.db.base import get_session_factory
from internal.emby.client import EmbyClient
from internal.generator.catalog_generator import CatalogGenerator


async def _cmd_export(args: argparse.Namespace) -> int:
    factory = get_session_factory()
    async with factory() as db:
        secrets = await collect_environment_secrets(db)
        summary = await export_catalog_snapshot(
            db,
            args.output,
            scope=args.scope,
            include_search_index=not args.no_search_index,
            include_credits=not args.no_credits,
            forbidden_literals=secrets,
        )
        audit = audit_snapshot_archive(args.output, forbidden_literals=secrets)

    size_mb = round(summary.compressed_bytes / (1024 * 1024), 2)
    print(
        json.dumps(
            {
                "output_path": summary.output_path,
                "scope": summary.scope,
                "size_bytes": summary.compressed_bytes,
                "size_mb": size_mb,
                "sha256": summary.sha256,
                "counts": summary.counts,
                "skipped_unsafe_rows": summary.skipped_unsafe_rows,
                "skipped_by_rule": summary.skipped_by_rule,
                "audit_passed": audit.passed,
                "audit_lines_scanned": audit.lines_scanned,
                "audit_checked_literals": audit.checked_literal_count,
                "audit_findings": [
                    {"line": f.line_number, "rule": f.rule, "record_type": f.record_type}
                    for f in audit.findings
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    if not audit.passed:
        print("ERROR: Snapshot failed security audit! Removing unsafe file.", file=sys.stderr)
        Path(summary.output_path).unlink(missing_ok=True)
        return 2
    return 0


async def _cmd_audit(args: argparse.Namespace) -> int:
    factory = get_session_factory()
    secrets: list[tuple[str, str]] = []
    if not args.no_env_secrets:
        async with factory() as db:
            secrets = await collect_environment_secrets(db)
    audit = audit_snapshot_archive(args.archive, forbidden_literals=secrets)
    print(
        json.dumps(
            {
                "path": audit.path,
                "sha256": audit.sha256,
                "passed": audit.passed,
                "lines_scanned": audit.lines_scanned,
                "checked_literals": audit.checked_literal_count,
                "record_counts": audit.record_counts,
                "findings": [
                    {"line": f.line_number, "rule": f.rule, "record_type": f.record_type}
                    for f in audit.findings
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if audit.passed else 2


async def _cmd_import(args: argparse.Namespace) -> int:
    factory = get_session_factory()
    async with factory() as db:
        counts = await import_catalog_snapshot(
            db,
            args.archive,
            import_search_index=not args.no_search_index,
        )
        await db.commit()
        settings = await get_effective_settings(db)

    publish_summary = None
    if args.publish:
        async with factory() as db:
            gen = CatalogGenerator(db, settings)
            # Generate STRM & NFO fast without blocking on remote episode metadata or artwork fetches
            gen_res = await gen.generate_all(
                fetch_episode_metadata=False,
                preserve_artwork=True,
                download_artwork=False,
            )
            await db.commit()
            publish_summary = {"paths": len(gen_res.paths), "strm_files": gen_res.strm_files, "nfo_files": gen_res.nfo_files}
        emby = EmbyClient(settings)
        if emby.enabled:
            try:
                await emby.ensure_default_libraries(refresh=True)
            except Exception:  # noqa: BLE001
                pass

    print(
        json.dumps(
            {"imported": counts, "published": publish_summary},
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="StreamWeave sanitized catalog snapshot utility")
    sub = parser.add_subparsers(dest="command", required=True)

    p_exp = sub.add_parser("export", help="Export sanitized snapshot and run mandatory security audit")
    p_exp.add_argument("--scope", choices=("full", "curated"), default="full")
    p_exp.add_argument("--output", type=Path, required=True)
    p_exp.add_argument("--no-search-index", action="store_true")
    p_exp.add_argument("--no-credits", action="store_true")

    p_aud = sub.add_parser("audit", help="Audit an existing snapshot archive for sensitive data")
    p_aud.add_argument("archive", type=Path)
    p_aud.add_argument("--no-env-secrets", action="store_true")

    p_imp = sub.add_parser("import", help="Merge a sanitized snapshot into the local database")
    p_imp.add_argument("archive", type=Path)
    p_imp.add_argument("--no-search-index", action="store_true")
    p_imp.add_argument("--publish", action="store_true", help="Generate STRM/NFO (no blocking artwork download) and notify Emby")

    args = parser.parse_args()
    if args.command == "export":
        code = asyncio.run(_cmd_export(args))
    elif args.command == "audit":
        code = asyncio.run(_cmd_audit(args))
    else:
        code = asyncio.run(_cmd_import(args))
    raise SystemExit(code)


if __name__ == "__main__":
    main()
