#!/usr/bin/env python3
"""Remove only recent Jellyfin cache directories absent from a chosen database."""

from __future__ import annotations

import argparse
import shutil
import sqlite3
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--library-cache", type=Path, required=True)
    parser.add_argument("--created-after", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    connection = sqlite3.connect(f"file:{args.database}?mode=ro", uri=True)
    valid_ids = {
        str(row[0]).replace("-", "").lower()
        for row in connection.execute("SELECT Id FROM BaseItems")
    }
    connection.close()
    cutoff = args.created_after.stat().st_mtime
    candidates: list[Path] = []
    allocated = files = 0
    for prefix in args.library_cache.iterdir():
        if not prefix.is_dir():
            continue
        for item_dir in prefix.iterdir():
            if (
                not item_dir.is_dir()
                or item_dir.name.lower() in valid_ids
                or item_dir.stat().st_ctime <= cutoff
            ):
                continue
            candidates.append(item_dir)
            for path in item_dir.rglob("*"):
                if path.is_file():
                    stat = path.stat()
                    allocated += stat.st_blocks * 512
                    files += 1
    if args.apply:
        for candidate in candidates:
            shutil.rmtree(candidate)
    print(f"directories={len(candidates)}")
    print(f"files={files}")
    print(f"allocated_bytes={allocated}")


if __name__ == "__main__":
    main()
