"""Catalog import + media library generation tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from internal.catalog.importer import DemoCatalogImporter, ManualJSONImporter, delete_demo_catalog
from internal.common.paths import (
    clean_media_title,
    clean_short_drama_title,
    explicit_release_year,
    sanitize_name,
)
from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    MediaFile,
    MediaItem,
    MediaType,
)
from internal.generator.catalog_generator import CatalogGenerator, is_publishable_media


@pytest.mark.asyncio
async def test_demo_catalog_import(session):
    settings = get_settings()
    importer = DemoCatalogImporter(session, settings.seed_path)
    result = await importer.import_data()
    await session.commit()
    assert result.items_created >= 5
    assert result.files_created >= 5
    assert result.episodes_created >= 3
    items = (await session.execute(select(MediaItem))).scalars().all()
    assert all(i.demo_data for i in items)


@pytest.mark.asyncio
async def test_json_import(session):
    payload = {
        "items": [
            {
                "id": "mi_manual_1",
                "media_type": "movie",
                "title": "Manual Demo Film",
                "year": 2021,
                "demo_data": True,
                "status": "active",
                "files": [
                    {
                        "id": "mf_manual_1",
                        "filename": "manual.mkv",
                        "sources": [
                            {
                                "share_id": "S1",
                                "share_file_id": "F1",
                                "priority": 10,
                                "status": "available",
                            }
                        ],
                    }
                ],
            }
        ]
    }
    importer = ManualJSONImporter(session, payload)
    result = await importer.import_data()
    await session.commit()
    assert result.items_created == 1
    assert result.files_created == 1


@pytest.mark.asyncio
async def test_movie_and_tv_generation(session):
    settings = get_settings()
    importer = DemoCatalogImporter(session, settings.seed_path)
    await importer.import_data()
    await session.commit()

    gen = CatalogGenerator(session, settings)
    result = await gen.generate_all()
    await session.commit()

    assert result.movies >= 2
    assert result.shows >= 2
    assert result.strm_files >= 5
    assert result.nfo_files >= 4
    assert result.images == 0

    lib = Path(settings.media_library_path)
    movie_strm = list((lib / "STRM" / "电影").rglob("*.strm"))
    assert movie_strm, "movie strm missing"
    tv_strm = list((lib / "STRM" / "电视剧").rglob("*.strm"))
    assert tv_strm, "tv strm missing"
    assert list((lib / "STRM").rglob("*.nfo"))
    assert not list((lib / "STRM").rglob("*.jpg"))
    assert any((lib / "STRM" / "动漫").rglob("*.strm"))
    assert all(path.is_symlink() for path in movie_strm + tv_strm)
    assert all(not Path(path.readlink()).is_absolute() for path in movie_strm + tv_strm)
    assert not any("{tmdb-" in str(path) for path in movie_strm + tv_strm)
    assert not any("{streamweave-" in str(path) for path in movie_strm + tv_strm)
    assert all("其他" in path.parts for path in movie_strm + tv_strm)
    assert any("Season 1" in str(path) for path in tv_strm)


@pytest.mark.asyncio
async def test_douban_hot_views_mirror_only_current_matched_items(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    session.add_all(
        [
            CatalogTarget(
                source="douban_hot",
                source_rank=4,
                media_type=MediaType.movie,
                title="Demo Interstellar",
                tmdb_id="demo-tmdb-157336",
                status=CatalogTargetStatus.matched,
                matched_media_item_id="mi_demo_movie_001",
            ),
            CatalogTarget(
                source="douban_hot",
                source_rank=7,
                media_type=MediaType.tv,
                title="Demo Example Show",
                tmdb_id="demo-tmdb-tv-90001",
                status=CatalogTargetStatus.matched,
                matched_media_item_id="mi_demo_tv_001",
            ),
        ]
    )
    await session.flush()

    await CatalogGenerator(session, settings).generate_all()

    root = Path(settings.media_library_path) / "STRM"
    hot_movies = list((root / "豆瓣热门电影").rglob("*.strm"))
    hot_tv = list((root / "豆瓣热门剧集").rglob("*.strm"))
    assert len(hot_movies) == 1
    assert hot_tv
    assert all(path.is_symlink() for path in hot_movies + hot_tv)
    assert hot_movies[0].relative_to(root / "豆瓣热门电影").parts[0].startswith("004. ")
    assert hot_tv[0].relative_to(root / "豆瓣热门剧集").parts[0].startswith("007. ")

    targets = list((await session.execute(select(CatalogTarget))).scalars())
    for target in targets:
        target.source = "hot_archive"
    await session.flush()
    await CatalogGenerator(session, settings).generate_all()

    assert not list((root / "豆瓣热门电影").rglob("*.strm"))
    assert not list((root / "豆瓣热门剧集").rglob("*.strm"))


@pytest.mark.asyncio
async def test_strm_content(session):
    settings = get_settings()
    importer = DemoCatalogImporter(session, settings.seed_path)
    await importer.import_data()
    gen = CatalogGenerator(session, settings)
    await gen.generate_all()
    await session.commit()

    lib = Path(settings.media_library_path)
    strm = next((lib / "STRM" / "电影").rglob("*.strm"))
    content = strm.read_text(encoding="utf-8").strip()
    assert content.startswith("http://")
    assert "/api/v1/play/" in content
    assert "token=" in content
    # Forbidden secrets
    assert "cookie" not in content.lower()
    assert "pan.quark.cn" not in content
    assert settings.admin_password not in content


@pytest.mark.asyncio
async def test_unchanged_strm_keeps_mtime(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    gen = CatalogGenerator(session, settings)
    await gen.generate_all()

    strm = next((Path(settings.media_library_path) / "STRM" / "电影").rglob("*.strm"))
    canonical = strm.resolve()
    strm_mtime = strm.lstat().st_mtime_ns
    canonical_mtime = canonical.stat().st_mtime_ns

    await asyncio.sleep(0.02)
    await gen.generate_all()

    assert strm.lstat().st_mtime_ns == strm_mtime
    assert canonical.stat().st_mtime_ns == canonical_mtime


@pytest.mark.asyncio
async def test_generation_repairs_canonical_strm_symlink_loop(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    media_file = (await session.execute(select(MediaFile))).scalars().first()
    assert media_file is not None
    link_root = Path(settings.media_library_path) / ".strm-links"
    link_root.mkdir(parents=True, exist_ok=True)
    canonical = link_root / f"{media_file.id}.strm"
    canonical.unlink(missing_ok=True)
    canonical.symlink_to(canonical.name)

    await CatalogGenerator(session, settings).generate_all()

    assert canonical.is_file()
    assert not canonical.is_symlink()


@pytest.mark.asyncio
async def test_unchanged_generation_does_not_mark_catalog_dirty(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    gen = CatalogGenerator(session, settings)
    await gen.generate_all()
    await session.commit()

    await gen.generate_all()

    assert not session.dirty


@pytest.mark.asyncio
async def test_incremental_generation_only_processes_requested_items(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    stale = Path(settings.media_library_path) / "STRM" / "电影" / "keep.strm"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_text("keep\n", encoding="utf-8")

    result = await CatalogGenerator(session, settings).generate_all(
        item_ids={"mi_demo_movie_001"}
    )

    assert result.movies == 1
    assert result.shows == 0
    assert stale.exists()


@pytest.mark.asyncio
async def test_generation_removes_non_strm_files(session):
    settings = get_settings()
    importer = DemoCatalogImporter(session, settings.seed_path)
    await importer.import_data()
    stale = Path(settings.media_library_path) / "STRM" / "电影" / "stale.jpg"
    imported = Path(settings.media_library_path) / "STRM" / "电影" / "poster.jpg"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")
    imported.write_bytes(b"imported")
    gen = CatalogGenerator(session, settings)
    await gen.generate_all()
    published = Path(settings.media_library_path) / "STRM"
    assert not stale.exists()
    assert imported.read_bytes() == b"imported"
    assert all(
        path.suffix.lower() in {".strm", ".nfo", ".jpg"}
        for path in published.rglob("*")
        if path.is_file() or path.is_symlink()
    )


def test_path_sanitize():
    dirty = 'Bad/Name\\With:Chars*?"<>|'
    clean = sanitize_name(dirty)
    for ch in r'/\:*?"<>|':
        assert ch not in clean
    assert "Bad" in clean
    assert sanitize_name("Interstellar (2014)") == "Interstellar (2014)"
    long_chinese = "这是一个非常长的中文媒体标题" * 30
    assert len(sanitize_name(long_chinese).encode("utf-8")) <= 180


@pytest.mark.asyncio
async def test_path_traversal_guard(session, tmp_path):
    from internal.common.paths import ensure_within

    base = tmp_path / "lib"
    base.mkdir()
    with pytest.raises(ValueError):
        ensure_within(base, Path("../../etc/passwd"))


@pytest.mark.asyncio
async def test_delete_demo(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()
    n = await delete_demo_catalog(session)
    await session.commit()
    assert n >= 1
    left = (await session.execute(select(MediaItem).where(MediaItem.demo_data.is_(True)))).scalars().all()
    assert left == []


def test_clean_media_title_removes_release_noise_and_duplicate_year():
    assert clean_media_title("支配物种 (2024)", 2024) == "支配物种"
    assert clean_media_title("电影： 牧神记 (2024)", 2024) == "牧神记"
    assert clean_media_title("亲爱的你 (2025) 4K 臻彩 高码率 更新19集", 2025) == "亲爱的你"
    assert clean_media_title("香港电影《四千金》（1988）[夸克网盘]", 1988) == "香港电影《四千金》"
    assert clean_media_title("【国漫】牧神记 (2024) 更新92集", 2024) == "牧神记"
    assert clean_media_title("偷拐抢骗（2000·豆瓣8.5·1080P）", 2000) == "偷拐抢骗"
    assert clean_media_title("[我是杀人犯][2012][韩语中字][1080P蓝光]", 2012) == "我是杀人犯"
    assert clean_media_title("敦刻尔克 [4K原盘REMUX] [HDR]", 2017) == "敦刻尔克"
    assert clean_media_title("小芳【更06集", 2026) == "小芳"
    assert clean_media_title("猎魔人(1-4季合集", None) == "猎魔人"
    assert clean_media_title("10间敢死队 (2026)剧情 喜剧 蒋龙 齐溪 4K", 2026) == "10间敢死队"
    assert explicit_release_year("2001太空漫游 [1968]") == 1968


def test_clean_short_drama_title_removes_cast_and_release_copy():
    assert clean_short_drama_title("浪子回头：我靠预知未来走向人生巅峰赵沐沐＆吕岳") == "浪子回头：我靠预知未来走向人生巅峰"
    assert clean_short_drama_title("逆光Backlight金泽&黄圣桀&闫佳颖") == "逆光Backlight"
    assert clean_short_drama_title("发配边关，罪妻开荒养出战神AI真人版") == "发配边关，罪妻开荒养出战神"
    assert clean_short_drama_title("大小姐，您给恶魔执事调成啥了未删减版本") == "大小姐，您给恶魔执事调成啥了"
    assert clean_short_drama_title("误变小猫后我成陛下掌心娇王康＆杨琳") == "误变小猫后我成陛下掌心娇"
    assert clean_short_drama_title("快穿，女配又跪了李欢＆李浠雯") == "快穿，女配又跪了"
    assert clean_short_drama_title("杀手老婆虽厉害，纨绔老公更无敌高凯＆修雨秀") == "杀手老婆虽厉害，纨绔老公更无敌"
    assert clean_short_drama_title("118 集超清完整版】《带领全村致富后，才发现村长是皇帝》陈雷雷＆北果") == "带领全村致富后，才发现村长是皇帝"
    assert clean_media_title("熊出没之环球大冒险 未删减版104集全") == "熊出没之环球大冒险"


@pytest.mark.asyncio
async def test_disabled_short_drama_stays_in_tv_root(session):
    payload = {
        "items": [
            {
                "id": "short-1",
                "media_type": "tv",
                "title": "短剧示例",
                "metadata": {"content_kind": "short_drama"},
                "files": [
                    {
                        "id": "short-file-1",
                        "filename": "S01E01.mp4",
                        "season_number": 1,
                        "episode_number": 1,
                        "sources": [
                            {
                                "share_url": "https://pan.quark.cn/s/short",
                                "share_file_id": "video-1",
                            }
                        ],
                    }
                ],
            }
        ]
    }
    await ManualJSONImporter(session, payload).import_data()
    await CatalogGenerator(session, get_settings()).generate_all()
    root = Path(get_settings().media_library_path) / "STRM"
    assert list((root / "电视剧").rglob("*.strm"))
    assert not list((root / "短剧").rglob("*.strm"))


def test_obvious_non_media_posts_are_not_publishable():
    item = MediaItem(media_type=MediaType.movie, title="Python 从入门到精通视频教程")
    assert is_publishable_media(item) is False
