"""Catalog import + media library generation tests."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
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
    movie_target = CatalogTarget(
                source="douban_hot",
                source_rank=4,
                collection_ranks='{"douban_top250":1}',
                media_type=MediaType.movie,
                title="Demo Interstellar",
                tmdb_id="demo-tmdb-157336",
                status=CatalogTargetStatus.matched,
                matched_media_item_id="mi_demo_movie_001",
            )
    tv_target = CatalogTarget(
                source="douban_hot",
                source_rank=7,
                media_type=MediaType.tv,
                title="Demo Example Show",
                tmdb_id="demo-tmdb-tv-90001",
                status=CatalogTargetStatus.matched,
                matched_media_item_id="mi_demo_tv_001",
            )
    session.add_all([movie_target, tv_target])
    await session.flush()

    await CatalogGenerator(session, settings).generate_all()

    root = Path(settings.media_library_path) / "STRM"
    hot_movies = list((root / "豆瓣热门电影").rglob("*.strm"))
    hot_tv = list((root / "豆瓣热门剧集").rglob("*.strm"))
    top250 = list((root / "豆瓣电影Top250").rglob("*.strm"))
    assert len(hot_movies) == 1
    assert hot_tv
    assert len(top250) == 1
    assert all(path.is_symlink() for path in hot_movies + hot_tv + top250)
    assert hot_movies[0].relative_to(root / "豆瓣热门电影").parts[0].startswith("004. ")
    assert hot_tv[0].relative_to(root / "豆瓣热门剧集").parts[0].startswith("007. ")
    assert top250[0].relative_to(root / "豆瓣电影Top250").parts[0].startswith("001. ")

    targets = list((await session.execute(select(CatalogTarget))).scalars())
    for target in targets:
        target.source = "hot_archive"
        target.collection_ranks = None
    await session.flush()
    await CatalogGenerator(session, settings).generate_all()

    assert not list((root / "豆瓣热门电影").rglob("*.strm"))
    assert not list((root / "豆瓣热门剧集").rglob("*.strm"))
    assert not list((root / "豆瓣电影Top250").rglob("*.strm"))


@pytest.mark.asyncio
async def test_targeted_hot_cleanup_removes_only_stale_aliases(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    generator = CatalogGenerator(session, settings)
    current = tmp_path / "STRM" / "豆瓣热门剧集" / "001. 当前" / "S01E01.strm"
    stale = tmp_path / "STRM" / "豆瓣热门剧集" / "009. 旧排名" / "S01E01.strm"
    regular = tmp_path / "STRM" / "电视剧" / "中国" / "当前" / "S01E01.strm"
    for path in (current, stale, regular):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("https://example.invalid/play", encoding="utf-8")

    removed = generator._remove_stale_hot_files({current})

    assert removed == 1
    assert current.exists()
    assert not stale.exists()
    assert regular.exists()


@pytest.mark.asyncio
async def test_hot_mirror_keeps_existing_alias_inside_hot_root(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    generator = CatalogGenerator(session, settings)
    regular_root = tmp_path / "STRM" / "电视剧"
    hot_root = tmp_path / "STRM" / "豆瓣热门剧集"
    source = regular_root / "中国" / "测试剧" / "Season 1" / "S01E01.strm"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("https://example.invalid/play", encoding="utf-8")

    generator._mirror_hot_paths([source], regular_root, hot_root, 1)
    directories, files = generator._mirror_hot_paths(
        [source], regular_root, hot_root, 1
    )

    alias = hot_root / "001. 测试剧" / "Season 1" / "S01E01.strm"
    assert alias in files
    assert alias.is_symlink()
    assert all(path.is_relative_to(hot_root) for path in directories)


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
async def test_artwork_backfill_caches_local_images_without_rebuilding_strm(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    movie = (
        await session.execute(
            select(MediaItem).where(MediaItem.media_type == MediaType.movie)
        )
    ).scalars().first()
    assert movie is not None
    await CatalogGenerator(session, settings).generate_all(item_ids={movie.id})
    folder = next(
        path.parent
        for path in (
            Path(settings.media_library_path) / "STRM" / "电影"
        ).rglob("movie.nfo")
        if f"<title>{movie.title}</title>" in path.read_text()
    )
    strm = next(folder.glob("*.strm"))
    strm_target = strm.readlink()

    movie.poster_path = "https://image.test/poster.jpg"
    movie.backdrop_path = "https://image.test/fanart.jpg"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=f"image:{request.url.path}".encode(),
            headers={"content-type": "image/jpeg"},
        )

    result = await CatalogGenerator(
        session,
        settings,
        transport=httpx.MockTransport(handler),
    ).backfill_artwork({movie.id}, concurrency=2)

    assert (folder / "poster.jpg").is_file()
    assert (folder / "fanart.jpg").is_file()
    assert "<thumb>poster.jpg</thumb>" in (folder / "movie.nfo").read_text()
    assert "<thumb>fanart.jpg</thumb>" in (folder / "movie.nfo").read_text()
    assert strm.readlink() == strm_target
    assert result.images == 2
    assert result.artwork_items == 1
    assert result.artwork_failures == 0
    assert json.loads(movie.extra_meta or "{}")["artwork_cached"] is True


@pytest.mark.asyncio
async def test_series_generation_writes_episode_nfo_and_unique_stills(session):
    settings = get_settings().model_copy(update={"tmdb_api_key": "tmdb-test-key"})
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    show = await session.get(MediaItem, "mi_demo_tv_001")
    assert show is not None
    show.tmdb_id = "90001"
    season_requests = 0
    image_requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal season_requests
        if request.url.host == "api.themoviedb.org":
            season_requests += 1
            assert request.url.path == "/3/tv/90001/season/1"
            return httpx.Response(
                200,
                json={
                    "episodes": [
                        {
                            "id": 101,
                            "episode_number": 1,
                            "name": "第一集",
                            "overview": "第一集简介",
                            "air_date": "2025-01-01",
                            "still_path": "/episode-1.jpg",
                        },
                        {
                            "id": 102,
                            "episode_number": 2,
                            "name": "第二集",
                            "overview": "第二集简介",
                            "air_date": "2025-01-08",
                            "still_path": "/episode-2.jpg",
                        },
                        {
                            "id": 103,
                            "episode_number": 3,
                            "name": "第三集",
                            "overview": "第三集简介",
                            "air_date": "2025-01-15",
                            "still_path": None,
                        },
                    ]
                },
            )
        image_requests.append(request.url.path)
        return httpx.Response(
            200,
            content=request.url.path.encode(),
            headers={"content-type": "image/jpeg"},
        )

    generator = CatalogGenerator(
        session, settings, transport=httpx.MockTransport(handler)
    )
    result = await generator.generate_all(item_ids={show.id})
    show_nfo = next(
        path
        for path in (
            Path(settings.media_library_path) / "STRM" / "电视剧"
        ).rglob("tvshow.nfo")
        if "<title>Demo Example Show</title>" in path.read_text()
    )
    folder = show_nfo.parent / "Season 1"

    nfo_1 = next(folder.glob("*S01E01*.nfo"))
    nfo_2 = next(folder.glob("*S01E02*.nfo"))
    thumb_1 = next(folder.glob("*S01E01*-thumb.jpg"))
    thumb_2 = next(folder.glob("*S01E02*-thumb.jpg"))
    assert "<title>第一集</title>" in nfo_1.read_text()
    assert "<plot>第一集简介</plot>" in nfo_1.read_text()
    assert "<title>第二集</title>" in nfo_2.read_text()
    assert thumb_1.read_bytes() != thumb_2.read_bytes()
    assert result.images == 2
    assert all("/t/p/w780/" in path for path in image_requests)
    assert json.loads(show.extra_meta or "{}")["episode_metadata_cached"] == [
        "1:1",
        "1:2",
        "1:3",
    ]
    assert json.loads(show.extra_meta or "{}")["episode_image_size"] == "w780"

    await generator.generate_all(item_ids={show.id})
    assert season_requests == 1

    session.add(
        CatalogTarget(
            source="douban_hot",
            source_rank=1,
            media_type=MediaType.tv,
            title=show.title,
            tmdb_id=show.tmdb_id,
            status=CatalogTargetStatus.matched,
            matched_media_item_id=show.id,
        )
    )
    await session.flush()
    featured = await generator.generate_all(item_ids={show.id})

    assert season_requests == 2
    assert featured.images == 2
    assert all("/t/p/original/" in path for path in image_requests[-2:])
    assert json.loads(show.extra_meta or "{}")["episode_image_size"] == "original"


@pytest.mark.asyncio
async def test_featured_rebuild_skips_remote_episode_metadata(session, tmp_path):
    settings = get_settings().model_copy(
        update={
            "media_library_path": tmp_path,
            "tmdb_api_key": "tmdb-test-key",
        }
    )
    await DemoCatalogImporter(session, settings.seed_path).import_data()

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected remote request: {request.url}")

    result = await CatalogGenerator(
        session, settings, transport=httpx.MockTransport(handler)
    ).generate_all(
        item_ids={"mi_demo_tv_001"},
        fetch_episode_metadata=False,
    )

    assert result.episodes == 3
    assert len(list((tmp_path / "STRM" / "电视剧").rglob("*.nfo"))) == 4
    assert not list((tmp_path / "STRM" / "电视剧").rglob("*-thumb.jpg"))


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
