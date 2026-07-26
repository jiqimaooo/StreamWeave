#!/usr/bin/env python3
"""Hard-link existing Jellyfin artwork into a relocated STRM library."""

from __future__ import annotations

import argparse
import os
import sqlite3
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


REGIONS = {
    "中国", "美国", "日本", "韩国", "英国", "法国", "德国", "印度",
    "泰国", "加拿大", "澳大利亚", "西班牙", "意大利", "俄罗斯", "其他",
}
IMAGE_NAMES = {0: "poster", 2: "fanart", 4: "logo", 5: "thumb"}


@dataclass(frozen=True)
class Proposal:
    source: Path
    destination: Path
    priority: int


def _title_directories(strm_root: Path, category: str) -> dict[str, Path]:
    result: dict[str, Path] = {}
    duplicates: set[str] = set()
    root = strm_root / category
    for region in REGIONS:
        region_root = root / region
        if not region_root.is_dir():
            continue
        for child in region_root.iterdir():
            if not child.is_dir():
                continue
            if child.name in result:
                duplicates.add(child.name)
            else:
                result[child.name] = child
    for title in duplicates:
        result.pop(title, None)
    return result


def _mapped_item_path(
    old_path: str,
    *,
    movies: dict[str, Path],
    shows: dict[str, Path],
) -> tuple[Path | None, str]:
    path = PurePosixPath(old_path)
    parts = path.parts
    if len(parts) < 5 or parts[:3] != ("/", "media", "STRM"):
        return None, "outside_library"
    category = parts[3]
    relative = list(parts[4:])
    if not relative:
        return None, "category_root"
    if relative[0] in REGIONS and len(relative) > 1:
        title = relative[1]
        tail = relative[2:]
    else:
        title = relative[0]
        tail = relative[1:]
    title_root = (movies if category == "电影" else shows if category == "电视剧" else {}).get(title)
    if title_root is None:
        return None, "title_not_published"
    removed_tmdb_folder = bool(tail and tail[0].startswith("{tmdb-"))
    if removed_tmdb_folder:
        tail = tail[1:]
    if category == "电视剧" and removed_tmdb_folder and not tail:
        return None, "obsolete_tmdb_season"
    return title_root.joinpath(*tail), "mapped"


def _artwork_destination(item_type: str, item_path: Path, image_type: int, extension: str) -> Path | None:
    name = IMAGE_NAMES.get(image_type)
    if name is None:
        return None
    if item_type.endswith(".Episode"):
        return item_path.with_name(f"{item_path.stem}-thumb{extension}") if image_type == 0 else None
    if item_type.endswith(".Season") or (
        item_type.endswith(".Folder") and item_path.name.lower().startswith("season ")
    ):
        return item_path / f"{name}{extension}" if image_type == 0 else None
    if item_type.endswith(".Movie") or item_type.endswith(".Series"):
        folder = item_path.parent if item_path.suffix.lower() == ".strm" else item_path
        return folder / f"{name}{extension}"
    if item_type.endswith(".Folder"):
        return item_path / f"{name}{extension}"
    return None


def build_proposals(database: Path, config_root: Path, strm_root: Path) -> tuple[list[Proposal], Counter]:
    movies = _title_directories(strm_root, "电影")
    shows = _title_directories(strm_root, "电视剧")
    connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    stats: Counter = Counter()
    best: dict[Path, Proposal] = {}
    rows = connection.execute(
        """
        SELECT b.Type, b.Path AS ItemPath, i.Path AS ImagePath, i.ImageType
        FROM BaseItems b
        JOIN BaseItemImageInfos i ON i.ItemId = b.Id
        WHERE b.Path LIKE '/media/STRM/%'
        """
    )
    for row in rows:
        mapped, reason = _mapped_item_path(
            row["ItemPath"], movies=movies, shows=shows
        )
        if mapped is None:
            stats[reason] += 1
            continue
        image_path = str(row["ImagePath"] or "")
        if not image_path.startswith("/config/"):
            stats["image_outside_config"] += 1
            continue
        source = config_root / image_path.removeprefix("/config/")
        if not source.is_file():
            stats["source_missing"] += 1
            continue
        destination = _artwork_destination(
            row["Type"], mapped, int(row["ImageType"]), source.suffix.lower()
        )
        if destination is None:
            stats["unsupported_image"] += 1
            continue
        priority = 3 if row["Type"].endswith((".Movie", ".Series", ".Episode")) else 1
        proposal = Proposal(source, destination, priority)
        previous = best.get(destination)
        if previous is None or proposal.priority > previous.priority:
            best[destination] = proposal
        elif previous.source != proposal.source:
            stats["destination_conflict"] += 1
    connection.close()
    stats["proposed"] = len(best)
    return list(best.values()), stats


def apply_proposals(proposals: list[Proposal], *, apply: bool) -> Counter:
    stats: Counter = Counter()
    for proposal in proposals:
        source = proposal.source
        destination = proposal.destination
        if destination.exists():
            try:
                if os.path.samefile(source, destination):
                    stats["already_linked"] += 1
                else:
                    stats["destination_exists"] += 1
            except OSError:
                stats["destination_exists"] += 1
            continue
        if source.stat().st_dev != destination.parent.stat().st_dev:
            stats["different_filesystem"] += 1
            continue
        stats["linkable_bytes"] += source.stat().st_size
        if apply:
            os.link(source, destination)
            stats["linked"] += 1
        else:
            stats["dry_run_linkable"] += 1
    return stats


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--config-root", type=Path, required=True)
    parser.add_argument("--strm-root", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    proposals, build_stats = build_proposals(
        args.database, args.config_root, args.strm_root
    )
    apply_stats = apply_proposals(proposals, apply=args.apply)
    for key, value in sorted((build_stats + apply_stats).items()):
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
