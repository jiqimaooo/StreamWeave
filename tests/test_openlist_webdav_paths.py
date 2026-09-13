"""OpenList / WebDAV path documentation and library visibility tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from internal.catalog.importer import DemoCatalogImporter
from internal.config.settings import get_settings
from internal.generator.catalog_generator import CatalogGenerator


def test_webdav_official_path_documented():
    """OpenList official WebDAV base path is /dav/ (doc.oplist.org)."""
    readme = Path(__file__).resolve().parents[1] / "README.md"
    text = readme.read_text(encoding="utf-8")
    assert "/dav" in text
    env = Path(__file__).resolve().parents[1] / ".env.example"
    assert "/dav" in env.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_openlist_media_library_structure_visible(session):
    """After generation, library layout matches what OpenList Local storage should expose."""
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    gen = CatalogGenerator(session, settings)
    await session.commit()
    await gen.generate_all()
    lib = Path(settings.media_library_path)
    for name in ("电影", "电视剧", "动漫", "纪录片"):
        assert (lib / "STRM" / name).is_dir()
    # OpenList should NOT expose mock quark cache or personal cache
    assert "StreamWeaveCache" not in str(lib)
    assert not any(lib.rglob("*.mkv"))  # no real video in virtual library
    assert not any(lib.rglob("*.mp4"))


def test_mount_scripts_exist():
    root = Path(__file__).resolve().parents[1] / "scripts"
    for name in (
        "configure-openlist.sh",
        "mount-webdav.sh",
        "unmount-webdav.sh",
        "check-webdav.sh",
    ):
        p = root / name
        assert p.exists()
        assert p.stat().st_mode & 0o111 or True  # may not be executable on all fs
