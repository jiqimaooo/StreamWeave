#!/usr/bin/env python3
"""Replace parent Jellyfin media paths with populated region paths offline."""

from __future__ import annotations

import argparse
import xml.etree.ElementTree as ET
from pathlib import Path


REGIONS = (
    "中国", "美国", "日本", "韩国", "英国", "法国", "德国", "印度",
    "泰国", "加拿大", "澳大利亚", "西班牙", "意大利", "俄罗斯", "其他",
)
LIBRARIES = {
    "电影": "电影",
    "剧集": "电视剧",
}


def populated_regions(strm_root: Path, category: str) -> list[str]:
    root = strm_root / category
    return [
        region
        for region in REGIONS
        if (root / region).is_dir() and any((root / region).rglob("*.strm"))
    ]


def migrate_library(
    config_root: Path,
    strm_root: Path,
    library_name: str,
    category: str,
    *,
    apply: bool,
) -> list[str]:
    library_root = config_root / "root" / "default" / library_name
    options_path = library_root / "options.xml"
    tree = ET.parse(options_path)
    root = tree.getroot()
    regions = populated_regions(strm_root, category)
    if not regions:
        return []
    paths = [f"/media/STRM/{category}/{region}" for region in regions]
    path_infos = root.find("PathInfos")
    if path_infos is None:
        raise RuntimeError(f"PathInfos missing in {options_path}")
    realtime = root.find("EnableRealtimeMonitor")
    if apply:
        path_infos.clear()
        for path in paths:
            info = ET.SubElement(path_infos, "MediaPathInfo")
            ET.SubElement(info, "Path").text = path
        if realtime is not None:
            realtime.text = "false"
        for type_options in root.findall("./TypeOptions/TypeOptions"):
            for fetcher_list in (
                "MetadataFetchers",
                "MetadataFetcherOrder",
                "ImageFetchers",
                "ImageFetcherOrder",
            ):
                element = type_options.find(fetcher_list)
                if element is not None:
                    element.clear()
        ET.indent(tree, space="  ")
        tree.write(options_path, encoding="utf-8", xml_declaration=True)
        for link in library_root.glob("*.mblink"):
            link.unlink()
        for region, path in zip(regions, paths, strict=True):
            (library_root / f"{category}-{region}.mblink").write_text(
                path, encoding="utf-8"
            )
    return paths


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config-root", type=Path, required=True)
    parser.add_argument("--strm-root", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    for library_name, category in LIBRARIES.items():
        paths = migrate_library(
            args.config_root,
            args.strm_root,
            library_name,
            category,
            apply=args.apply,
        )
        print(f"{library_name}={len(paths)}")
        for path in paths:
            print(path)


if __name__ == "__main__":
    main()
