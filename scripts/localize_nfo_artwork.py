#!/usr/bin/env python3
"""Make movie and series NFO artwork references local-only."""

from __future__ import annotations

import argparse
import os
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path


EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp")


def local_name(folder: Path, stem: str) -> str | None:
    for extension in EXTENSIONS:
        candidate = folder / f"{stem}{extension}"
        if candidate.is_file():
            return candidate.name
    return None


def localized_content(path: Path, *, strip_artwork: bool = False) -> tuple[bytes, int, int]:
    root = ET.parse(path).getroot()
    remote_removed = 0
    for thumb in list(root.findall("thumb")):
        if str(thumb.text or "").startswith(("http://", "https://")):
            remote_removed += 1
        root.remove(thumb)
    poster = None if strip_artwork else local_name(path.parent, "poster")
    if poster:
        ET.SubElement(root, "thumb").text = poster

    fanart = root.find("fanart")
    if fanart is not None:
        remote_removed += sum(
            1
            for thumb in fanart.findall("thumb")
            if str(thumb.text or "").startswith(("http://", "https://"))
        )
        root.remove(fanart)
    fanart_name = None if strip_artwork else local_name(path.parent, "fanart")
    if fanart_name:
        fanart = ET.SubElement(root, "fanart")
        ET.SubElement(fanart, "thumb").text = fanart_name

    ET.indent(root, space="  ")
    content = ET.tostring(root, encoding="utf-8", xml_declaration=True)
    return content, remote_removed, int(bool(poster)) + int(bool(fanart_name))


def atomic_replace(path: Path, content: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, path.stat().st_mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--strm-root", type=Path, required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--strip-artwork", action="store_true")
    args = parser.parse_args()
    checked = changed = remote_removed = local_refs = errors = 0
    paths = list(args.strm_root.rglob("movie.nfo"))
    paths.extend(args.strm_root.rglob("tvshow.nfo"))
    for path in paths:
        checked += 1
        try:
            content, removed, references = localized_content(
                path, strip_artwork=args.strip_artwork
            )
            current = path.read_bytes()
            remote_removed += removed
            local_refs += references
            if content != current:
                changed += 1
                if args.apply:
                    atomic_replace(path, content)
        except (OSError, ET.ParseError):
            errors += 1
    print(f"checked={checked}")
    print(f"changed={changed}")
    print(f"remote_removed={remote_removed}")
    print(f"local_refs={local_refs}")
    print(f"errors={errors}")


if __name__ == "__main__":
    main()
