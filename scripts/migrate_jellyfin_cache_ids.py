#!/usr/bin/env python3
"""Reindex old Jellyfin artwork under item IDs generated for relocated paths."""

from __future__ import annotations

import argparse
import os
import re
import sqlite3
import uuid
from collections import Counter
from pathlib import Path, PurePosixPath


REGIONS = {
    "中国", "美国", "日本", "韩国", "英国", "法国", "德国", "印度",
    "泰国", "加拿大", "澳大利亚", "西班牙", "意大利", "俄罗斯", "其他",
}
IMAGE_TYPE_STEMS = {0: "poster", 2: "fanart", 4: "logo", 5: "thumb"}
LOCAL_ARTWORK_RE = re.compile(
    r"^(?:poster|fanart|backdrop|logo|thumb|"
    r"season\d{1,2}-poster|.+-thumb)\.(?:jpe?g|png|webp)$",
    re.I,
)


def title_directories(strm_root: Path, category: str) -> dict[str, Path]:
    result: dict[str, Path] = {}
    duplicates: set[str] = set()
    for region in REGIONS:
        region_root = strm_root / category / region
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


def relocated_path(
    old_path: str,
    *,
    movies: dict[str, Path],
    shows: dict[str, Path],
) -> Path | None:
    parts = PurePosixPath(old_path).parts
    if len(parts) < 5 or parts[:3] != ("/", "media", "STRM"):
        return None
    category = parts[3]
    relative = list(parts[4:])
    if not relative:
        return None
    title = relative[0]
    root = (movies if category == "电影" else shows if category == "电视剧" else {}).get(title)
    if root is None:
        return None
    tail = relative[1:]
    removed_tmdb = bool(tail and tail[0].startswith("{tmdb-"))
    if removed_tmdb:
        tail = tail[1:]
    if category == "电视剧" and removed_tmdb and not tail:
        return None
    return root.joinpath(*tail)


def jellyfin_path(host_path: Path, media_root: Path) -> str:
    return "/media/" + str(host_path.relative_to(media_root))


def fallback_sidecar(item_type: str, item_path: Path, image_type: int, suffix: str) -> Path | None:
    stem = IMAGE_TYPE_STEMS.get(image_type)
    if stem is None:
        return None
    if item_type.endswith(".Episode"):
        return item_path.with_name(f"{item_path.stem}-thumb{suffix}") if image_type == 0 else None
    if item_type.endswith(".Season") or (
        item_type.endswith(".Folder") and item_path.name.lower().startswith("season ")
    ):
        return item_path / f"{stem}{suffix}" if image_type == 0 else None
    folder = item_path.parent if item_path.suffix.lower() == ".strm" else item_path
    return folder / f"{stem}{suffix}"


def migrate(
    old_database: Path,
    target_database: Path,
    config_root: Path,
    media_root: Path,
    strm_root: Path,
    *,
    apply: bool,
) -> Counter:
    movies = title_directories(strm_root, "电影")
    shows = title_directories(strm_root, "电视剧")
    old = sqlite3.connect(f"file:{old_database}?mode=ro", uri=True)
    old.row_factory = sqlite3.Row
    target = sqlite3.connect(target_database)
    target.row_factory = sqlite3.Row
    target_items = {
        row["Path"]: (row["Id"], row["Type"])
        for row in target.execute(
            "SELECT Id, Type, Path FROM BaseItems WHERE Path LIKE '/media/STRM/%'"
        )
        if row["Path"]
    }
    stats: Counter = Counter()
    linked_sidecars: set[Path] = set()
    rows = old.execute(
        """
        SELECT b.Type, b.Path AS ItemPath, i.*
        FROM BaseItems b
        JOIN BaseItemImageInfos i ON i.ItemId = b.Id
        WHERE b.Path LIKE '/media/STRM/%'
        """
    )
    for row in rows:
        stats["old_images"] += 1
        mapped = relocated_path(
            row["ItemPath"], movies=movies, shows=shows
        )
        if mapped is None:
            stats["item_not_published"] += 1
            continue
        target_item = target_items.get(jellyfin_path(mapped, media_root))
        if target_item is None:
            stats["target_item_missing"] += 1
            continue
        target_id, target_type = target_item
        old_image = str(row["Path"] or "")
        source = (
            config_root / old_image.removeprefix("/config/")
            if old_image.startswith("/config/")
            else Path()
        )
        if not source.is_file():
            fallback = fallback_sidecar(
                row["Type"], mapped, int(row["ImageType"]), Path(old_image).suffix.lower()
            )
            if fallback is None or not fallback.is_file():
                stats["source_missing"] += 1
                continue
            source = fallback
        target_key = str(target_id).replace("-", "").lower()
        filename = source.name
        destination = (
            config_root / "metadata" / "library" / target_key[:2] / target_key / filename
        )
        destination_path = f"/config/metadata/library/{target_key[:2]}/{target_key}/{filename}"
        if apply:
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists() and not os.path.samefile(source, destination):
                if destination.stat().st_nlink == 1:
                    stats["reclaimed_blocks"] += destination.stat().st_blocks * 512
                destination.unlink()
            if not destination.exists():
                os.link(source, destination)
                stats["linked"] += 1
            target.execute(
                "DELETE FROM BaseItemImageInfos WHERE ItemId = ? AND ImageType = ?",
                (target_id, row["ImageType"]),
            )
            target.execute(
                """
                INSERT INTO BaseItemImageInfos
                (Id, Blurhash, DateModified, Height, ImageType, ItemId, Path, Width)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()).upper(),
                    row["Blurhash"],
                    row["DateModified"],
                    row["Height"],
                    row["ImageType"],
                    target_id,
                    destination_path,
                    row["Width"],
                ),
            )
        stats["mapped"] += 1
        fallback = fallback_sidecar(
            target_type, mapped, int(row["ImageType"]), source.suffix.lower()
        )
        if fallback is not None and fallback.is_file():
            linked_sidecars.add(fallback)
    for category in ("电影", "电视剧"):
        category_root = strm_root / category
        if not category_root.is_dir():
            continue
        for sidecar in category_root.rglob("*"):
            if not sidecar.is_file() or not LOCAL_ARTWORK_RE.fullmatch(sidecar.name):
                continue
            relative = sidecar.relative_to(strm_root)
            if len(relative.parts) != 4:
                continue
            _, _, _, filename = relative.parts
            stem = Path(filename).stem.lower()
            image_type = {"poster": 0, "fanart": 2, "backdrop": 2, "logo": 4, "thumb": 5}.get(stem)
            if image_type is None:
                continue
            item_root = "/media/STRM/" + "/".join(relative.parts[:3])
            if category == "电影":
                target_row = target.execute(
                    """
                    SELECT Id, Type FROM BaseItems
                    WHERE Path LIKE ? AND Type LIKE '%.Movies.Movie'
                    ORDER BY Path LIMIT 1
                    """,
                    (item_root + "/%.strm",),
                ).fetchone()
            else:
                target_row = target.execute(
                    """
                    SELECT Id, Type FROM BaseItems
                    WHERE Path = ? AND Type LIKE '%.TV.Series'
                    LIMIT 1
                    """,
                    (item_root,),
                ).fetchone()
            if target_row is None:
                stats["sidecar_item_missing"] += 1
                continue
            target_id = target_row["Id"]
            target_key = str(target_id).replace("-", "").lower()
            destination = (
                config_root / "metadata" / "library" / target_key[:2] / target_key / filename
            )
            destination_path = (
                f"/config/metadata/library/{target_key[:2]}/{target_key}/{filename}"
            )
            if apply:
                existing_height = 0
                existing_width = 0
                for old_row in target.execute(
                    """
                    SELECT Path, Height, Width
                    FROM BaseItemImageInfos
                    WHERE ItemId = ? AND ImageType = ?
                    """,
                    (target_id, image_type),
                ):
                    existing_height = int(old_row["Height"] or existing_height)
                    existing_width = int(old_row["Width"] or existing_width)
                    old_path = str(old_row["Path"] or "")
                    if not old_path.startswith("/config/"):
                        continue
                    old_file = config_root / old_path.removeprefix("/config/")
                    if (
                        old_file.is_file()
                        and old_file != destination
                        and old_file.is_relative_to(destination.parent)
                    ):
                        if old_file.stat().st_nlink == 1:
                            stats["reclaimed_blocks"] += old_file.stat().st_blocks * 512
                        old_file.unlink()
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists() and not os.path.samefile(sidecar, destination):
                    if destination.stat().st_nlink == 1:
                        stats["reclaimed_blocks"] += destination.stat().st_blocks * 512
                    destination.unlink()
                if not destination.exists():
                    os.link(sidecar, destination)
                target.execute(
                    "DELETE FROM BaseItemImageInfos WHERE ItemId = ? AND ImageType = ?",
                    (target_id, image_type),
                )
                target.execute(
                    """
                    INSERT INTO BaseItemImageInfos
                    (Id, Blurhash, DateModified, Height, ImageType, ItemId, Path, Width)
                    VALUES (?, NULL, datetime('now'), ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()).upper(),
                        existing_height,
                        image_type,
                        target_id,
                        destination_path,
                        existing_width,
                    ),
                )
            stats["sidecars_ingested"] += 1
    if apply:
        target.commit()
        for sidecar in linked_sidecars:
            try:
                sidecar.unlink()
                stats["sidecars_removed"] += 1
            except FileNotFoundError:
                pass
        referenced_inodes: set[tuple[int, int]] = set()
        for image_row in target.execute(
            """
            SELECT DISTINCT i.Path
            FROM BaseItemImageInfos i
            JOIN BaseItems b ON b.Id = i.ItemId
            WHERE b.Path LIKE '/media/STRM/%'
              AND i.Path LIKE '/config/%'
            """
        ):
            referenced = config_root / str(image_row["Path"]).removeprefix("/config/")
            if referenced.is_file():
                stat = referenced.stat()
                referenced_inodes.add((stat.st_dev, stat.st_ino))
        for category in ("电影", "电视剧"):
            root = strm_root / category
            if not root.is_dir():
                continue
            for sidecar in root.rglob("*"):
                if not sidecar.is_file() or not LOCAL_ARTWORK_RE.fullmatch(sidecar.name):
                    continue
                stat = sidecar.stat()
                if (stat.st_dev, stat.st_ino) in referenced_inodes:
                    sidecar.unlink()
                    stats["indexed_sidecars_removed"] += 1
    else:
        target.rollback()
    target.close()
    old.close()
    stats["safe_sidecars"] = len(linked_sidecars)
    return stats


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--old-database", type=Path, required=True)
    parser.add_argument("--target-database", type=Path, required=True)
    parser.add_argument("--config-root", type=Path, required=True)
    parser.add_argument("--media-root", type=Path, required=True)
    parser.add_argument("--strm-root", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    stats = migrate(
        args.old_database,
        args.target_database,
        args.config_root,
        args.media_root,
        args.strm_root,
        apply=args.apply,
    )
    for key, value in sorted(stats.items()):
        print(f"{key}={value}")


if __name__ == "__main__":
    main()
