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
from internal.catalog.coordination import catalog_write
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    MediaFile,
    MediaEpisode,
    MediaItem,
    MediaSource,
    MediaType,
    SourceStatus,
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

    await session.commit()
    await CatalogGenerator(session, settings).generate_all()

    root = Path(settings.media_library_path) / "STRM"
    hot_movies = list((root / "豆瓣热门电影").rglob("*.strm"))
    hot_tv = list((root / "豆瓣热门剧集").rglob("*.strm"))
    top250_dir = root / "豆瓣电影Top250"
    assert len(hot_movies) == 1
    assert hot_tv
    assert not top250_dir.exists()
    assert all(path.is_symlink() for path in hot_movies + hot_tv)
    assert hot_movies[0].relative_to(root / "豆瓣热门电影").parts[0].startswith("004. ")
    assert hot_tv[0].relative_to(root / "豆瓣热门剧集").parts[0].startswith("007. ")

    targets = list((await session.execute(select(CatalogTarget))).scalars())
    for target in targets:
        target.source = "hot_archive"
        target.collection_ranks = None
    await session.flush()
    await session.commit()
    await CatalogGenerator(session, settings).generate_all()

    assert not list((root / "豆瓣热门电影").rglob("*.strm"))
    assert not list((root / "豆瓣热门剧集").rglob("*.strm"))
    assert not top250_dir.exists()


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
    await session.commit()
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
    await session.commit()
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

    await session.commit()
    await CatalogGenerator(session, settings).generate_all()

    assert canonical.is_file()
    assert not canonical.is_symlink()


@pytest.mark.asyncio
async def test_unchanged_generation_does_not_mark_catalog_dirty(session):
    settings = get_settings()
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    gen = CatalogGenerator(session, settings)
    await session.commit()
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
async def test_incremental_generation_moves_series_and_cleans_old_generated_files(
    session, tmp_path
):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    payload = {
        "items": [
            {
                "id": "black-mirror",
                "media_type": "tv",
                "title": "黑镜",
                "year": 2011,
                "tmdb_id": "42009",
                "metadata": {"metadata_hydrated": True},
                "episodes": [
                    {"id": "black-mirror-e1", "season_number": 1, "episode_number": 1}
                ],
                "files": [
                    {
                        "id": "black-mirror-file",
                        "filename": "Black.Mirror.S01E01.mkv",
                        "season_number": 1,
                        "episode_number": 1,
                        "sources": [{"share_file_id": "black-mirror-fid"}],
                    }
                ],
            },
            {
                "id": "other-series",
                "media_type": "tv",
                "title": "保留剧集",
                "year": 2024,
                "tmdb_id": "99999",
                "metadata": {"metadata_hydrated": True},
                "episodes": [
                    {"id": "other-series-e1", "season_number": 1, "episode_number": 1}
                ],
                "files": [
                    {
                        "id": "other-series-file",
                        "filename": "Other.S01E01.mkv",
                        "season_number": 1,
                        "episode_number": 1,
                        "sources": [{"share_file_id": "other-series-fid"}],
                    }
                ],
            },
        ]
    }
    await ManualJSONImporter(session, payload).import_data()
    generator = CatalogGenerator(session, settings)
    await session.commit()
    await generator.generate_all(item_ids={"black-mirror", "other-series"})

    old_strm = next(
        (tmp_path / "STRM" / "电视剧" / "其他" / "黑镜 (2011)").rglob("*.strm")
    )
    old_show_dir = old_strm.parents[1]
    old_logical_path = str(old_strm.relative_to(tmp_path))
    (old_show_dir / "poster.jpg").write_bytes(b"generated-poster")
    (old_show_dir / "keep.txt").write_text("manual", encoding="utf-8")
    retained_strm = next(
        (tmp_path / "STRM" / "电视剧" / "其他" / "保留剧集 (2024)").rglob(
            "*.strm"
        )
    )
    retained_target = retained_strm.resolve()
    item = await session.get(MediaItem, "black-mirror")
    assert item is not None
    async with catalog_write():
        item.extra_meta = json.dumps(
            {"metadata_hydrated": True, "region": "英国"}, ensure_ascii=False
        )

        result = await generator.generate_all(
            item_ids={item.id}, fetch_episode_metadata=False
        )

    new_strm = next(
        (tmp_path / "STRM" / "电视剧" / "英国" / "黑镜 (2011)").rglob("*.strm")
    )
    media_file = await session.get(MediaFile, "black-mirror-file")
    assert media_file is not None
    assert media_file.logical_path == str(new_strm.relative_to(tmp_path))
    assert media_file.logical_path != old_logical_path
    assert not old_strm.exists()
    assert not (old_show_dir / "tvshow.nfo").exists()
    assert not list(old_show_dir.rglob("*.nfo"))
    assert not (old_show_dir / "poster.jpg").exists()
    assert (old_show_dir / "keep.txt").read_text(encoding="utf-8") == "manual"
    assert retained_strm.exists()
    assert retained_strm.resolve() == retained_target
    assert (tmp_path / ".strm-links" / "black-mirror-file.strm").is_file()
    assert str(old_show_dir.relative_to(tmp_path)) in result.paths
    assert str(new_strm.parents[1].relative_to(tmp_path)) in result.paths


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "item_status", "tmdb_id", "metadata", "source_status", "share_file_id"),
    [
        ("no-tmdb", "active", None, {}, "available", "fid"),
        (
            "unmatched-item",
            "unmatched",
            "123",
            {"metadata_hydrated": True},
            "available",
            "fid",
        ),
        (
            "metadata-pending",
            "active",
            "123",
            {},
            "available",
            "fid",
        ),
        (
            "metadata-unavailable",
            "active",
            "123",
            {"metadata_unavailable": True},
            "available",
            "fid",
        ),
        (
            "explicitly-hidden",
            "active",
            "123",
            {"publishable": False},
            "available",
            "fid",
        ),
        (
            "invalid-source",
            "active",
            "123",
            {"metadata_hydrated": True},
            "invalid",
            "fid",
        ),
        (
            "missing-share-file",
            "active",
            "123",
            {"metadata_hydrated": True},
            "available",
            None,
        ),
    ],
)
async def test_non_publishable_series_never_enters_strm(
    session,
    tmp_path,
    case,
    item_status,
    tmdb_id,
    metadata,
    source_status,
    share_file_id,
):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    raw_item = {
        "id": f"item-{case}",
        "media_type": "tv",
        "title": f"不可发布-{case}",
        "year": 2026,
        "status": item_status,
        "metadata": metadata,
        "episodes": [
            {"id": f"episode-{case}", "season_number": 1, "episode_number": 1}
        ],
        "files": [
            {
                "id": f"file-{case}",
                "filename": "S01E01.mkv",
                "season_number": 1,
                "episode_number": 1,
                "sources": [
                    {
                        "status": source_status,
                        "share_file_id": share_file_id,
                    }
                ],
            }
        ],
    }
    if tmdb_id:
        raw_item["tmdb_id"] = tmdb_id
    await ManualJSONImporter(session, {"items": [raw_item]}).import_data()

    await session.commit()
    result = await CatalogGenerator(session, settings).generate_all(
        item_ids={raw_item["id"]}
    )

    media_file = await session.get(MediaFile, f"file-{case}")
    assert media_file is not None
    assert media_file.logical_path is None
    assert result.shows == 0
    assert not list((tmp_path / "STRM").rglob("*.strm"))
    assert not list((tmp_path / "STRM").rglob("*.nfo"))


@pytest.mark.asyncio
async def test_incremental_generation_unpublishes_series_after_source_failure(
    session, tmp_path
):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    payload = {
        "items": [
            {
                "id": "failed-series",
                "media_type": "tv",
                "title": "来源失效剧集",
                "year": 2025,
                "tmdb_id": "555",
                "metadata": {"metadata_hydrated": True, "region": "中国"},
                "episodes": [
                    {"id": "failed-series-e1", "season_number": 1, "episode_number": 1}
                ],
                "files": [
                    {
                        "id": "failed-series-file",
                        "filename": "S01E01.mkv",
                        "season_number": 1,
                        "episode_number": 1,
                        "sources": [
                            {"id": "failed-series-source", "share_file_id": "fid"}
                        ],
                    }
                ],
            }
        ]
    }
    await ManualJSONImporter(session, payload).import_data()
    generator = CatalogGenerator(session, settings)
    await session.commit()
    await generator.generate_all(item_ids={"failed-series"})
    old_strm = next((tmp_path / "STRM" / "电视剧").rglob("*.strm"))
    old_show_dir = old_strm.parents[1]
    (old_show_dir / "poster.jpg").write_bytes(b"poster")
    source = await session.get(MediaSource, "failed-series-source")
    assert source is not None
    async with catalog_write():
        source.status = SourceStatus.invalid

        result = await generator.generate_all(item_ids={"failed-series"})

    media_file = await session.get(MediaFile, "failed-series-file")
    assert media_file is not None
    assert media_file.logical_path is None
    assert not old_strm.exists()
    assert not (old_show_dir / "tvshow.nfo").exists()
    assert not (old_show_dir / "poster.jpg").exists()
    assert not (tmp_path / ".strm-links" / "failed-series-file.strm").exists()
    assert str(old_show_dir.relative_to(tmp_path)) in result.paths


@pytest.mark.asyncio
async def test_generation_does_not_overwrite_directory_owned_by_another_item(
    session, tmp_path
):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})

    def item_payload(item_id: str, file_id: str) -> dict:
        return {
            "id": item_id,
            "media_type": "tv",
            "title": "同名剧集",
            "year": 2025,
            "tmdb_id": "123",
            "metadata": {"metadata_hydrated": True, "region": "中国"},
            "episodes": [
                {
                    "id": f"episode-{item_id}",
                    "season_number": 1,
                    "episode_number": 1,
                }
            ],
            "files": [
                {
                    "id": file_id,
                    "filename": "S01E01.mkv",
                    "season_number": 1,
                    "episode_number": 1,
                    "sources": [{"share_file_id": f"source-{item_id}"}],
                }
            ],
        }

    await ManualJSONImporter(
        session,
        {
            "items": [
                item_payload("directory-owner", "owner-file"),
                item_payload("directory-conflict", "conflict-file"),
            ]
        },
    ).import_data()
    generator = CatalogGenerator(session, settings)
    await session.commit()
    first = await generator.generate_all(item_ids={"directory-owner"})
    original_strm = next((tmp_path / "STRM" / "电视剧").rglob("*.strm"))
    original_target = original_strm.resolve()

    second = await generator.generate_all(item_ids={"directory-conflict"})

    owner_file = await session.get(MediaFile, "owner-file")
    conflict_file = await session.get(MediaFile, "conflict-file")
    assert owner_file is not None and conflict_file is not None
    assert first.shows == 1
    assert second.shows == 0
    assert second.errors
    assert original_strm.exists()
    assert original_strm.resolve() == original_target
    assert owner_file.logical_path == str(original_strm.relative_to(tmp_path))
    assert conflict_file.logical_path is None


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
    await session.commit()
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
    async with catalog_write():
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

    await session.commit()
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
    await session.commit()
    featured = await generator.generate_all(item_ids={show.id})

    # Persisted still references are sufficient to redownload a different image
    # size; the season metadata endpoint is not fetched again.
    assert season_requests == 1
    assert featured.images == 2
    assert all("/t/p/original/" in path for path in image_requests[-2:])
    assert json.loads(show.extra_meta or "{}")["episode_image_size"] == "original"


@pytest.mark.asyncio
async def test_series_generation_repairs_missing_cached_episode_still(
    session, tmp_path
):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    show = await session.get(MediaItem, "mi_demo_tv_001")
    assert show is not None
    episodes = list(
        (
            await session.execute(
                select(MediaEpisode)
                .where(MediaEpisode.media_item_id == show.id)
                .order_by(MediaEpisode.episode_number)
            )
        ).scalars()
    )
    assert len(episodes) == 3
    for index, episode in enumerate(episodes, start=1):
        episode.still_path = f"/cached-still-{index}.jpg"
        episode.tmdb_id = str(90000 + index)
    show.extra_meta = json.dumps(
        {
            "metadata_hydrated": True,
            "episode_metadata_schema_version": 2,
            "episode_metadata_cached": ["1:1", "1:2", "1:3"],
            "episode_image_size": "w780",
        },
        ensure_ascii=False,
    )
    await session.flush()
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "image.tmdb.org"
        requests.append(request.url.path)
        return httpx.Response(200, content=request.url.path.encode())

    generator = CatalogGenerator(
        session, settings, transport=httpx.MockTransport(handler)
    )
    await session.commit()
    first = await generator.generate_all(
        item_ids={show.id}, fetch_episode_metadata=False
    )
    assert first.images == 3
    assert len(list((tmp_path / "STRM" / "电视剧").rglob("*-thumb.jpg"))) == 3

    missing = next((tmp_path / "STRM" / "电视剧").rglob("*S01E02-thumb.jpg"))
    missing.unlink()
    requests.clear()
    second = await generator.generate_all(
        item_ids={show.id}, fetch_episode_metadata=False
    )

    assert second.images == 1
    assert requests == ["/t/p/w780/cached-still-2.jpg"]
    assert len(list((tmp_path / "STRM" / "电视剧").rglob("*-thumb.jpg"))) == 3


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

    await session.commit()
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
async def test_generation_preserves_unowned_files(session):
    settings = get_settings()
    importer = DemoCatalogImporter(session, settings.seed_path)
    await importer.import_data()
    stale = Path(settings.media_library_path) / "STRM" / "电影" / "stale.jpg"
    imported = Path(settings.media_library_path) / "STRM" / "电影" / "poster.jpg"
    stale.parent.mkdir(parents=True, exist_ok=True)
    stale.write_bytes(b"stale")
    imported.write_bytes(b"imported")
    gen = CatalogGenerator(session, settings)
    await session.commit()
    await gen.generate_all()
    published = Path(settings.media_library_path) / "STRM"
    assert stale.read_bytes() == b"stale"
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
                "tmdb_id": "123456",
                "metadata": {
                    "content_kind": "short_drama",
                    "metadata_hydrated": True,
                },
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
    await session.commit()
    await CatalogGenerator(session, get_settings()).generate_all()
    root = Path(get_settings().media_library_path) / "STRM"
    assert list((root / "电视剧").rglob("*.strm"))
    assert not list((root / "短剧").rglob("*.strm"))


def test_obvious_non_media_posts_are_not_publishable():
    item = MediaItem(media_type=MediaType.movie, title="Python 从入门到精通视频教程")
    assert is_publishable_media(item) is False


@pytest.mark.asyncio
async def test_anime_bucket_migration_cleans_duplicate_region_copy(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    payload = {
        "items": [
            {
                "id": "anime-mushishi-1",
                "media_type": "anime",
                "title": "虫师",
                "year": 2005,
                "tmdb_id": "26867",
                "metadata": {
                    "metadata_hydrated": True,
                    "region": "日本",
                    "anime_directory_v1": True,
                    "anime_collection": "经典",
                },
                "files": [
                    {
                        "id": "mf-mushishi-1",
                        "filename": "Mushishi.S01E01.mkv",
                        "season_number": 1,
                        "episode_number": 1,
                        "sources": [
                            {
                                "share_url": "https://pan.quark.cn/s/mushishi1",
                                "share_file_id": "fid-mushishi-1",
                            }
                        ],
                    }
                ],
            }
        ]
    }
    await ManualJSONImporter(session, payload).import_data()
    await session.commit()

    gen = CatalogGenerator(session, settings)
    # Simulate a legacy duplicate copy left behind under 动漫/日本 even when DB
    # logical_path already points to 动漫/经典 (or after a source file replacement).
    stale_dir = tmp_path / "STRM" / "动漫" / "日本" / "虫师 (2005)"
    stale_season = stale_dir / "Season 1"
    stale_season.mkdir(parents=True, exist_ok=True)
    gen._write_strm(stale_season / "虫师.2005.S01E01.strm", "mf-old-replaced-id")
    (stale_dir / "tvshow.nfo").write_text(
        '<tvshow><title>虫师</title><uniqueid type="streamweave">anime-mushishi-1</uniqueid></tvshow>',
        encoding="utf-8",
    )
    (stale_dir / "poster.jpg").write_bytes(b"old-poster")
    (stale_season / "虫师.2005.S01E01-thumb.jpg").write_bytes(b"old-thumb")

    result = await gen.generate_all(
        item_ids={"anime-mushishi-1"},
        preserve_artwork=True,
        fetch_episode_metadata=False,
    )
    await session.commit()

    current_dir = tmp_path / "STRM" / "动漫" / "经典" / "虫师 (2005)"
    assert current_dir.is_dir()
    assert list(current_dir.rglob("*.strm"))
    assert not stale_dir.exists()
    assert not (tmp_path / "STRM" / "动漫" / "日本").exists()
    assert "STRM/动漫/日本/虫师 (2005)" in result.paths


@pytest.mark.asyncio
async def test_relocated_series_with_preserve_artwork_leaves_no_empty_shell(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    payload = {
        "items": [
            {
                "id": "tv-annika-1",
                "media_type": "tv",
                "title": "安妮卡",
                "year": None,
                "tmdb_id": "123456",
                "metadata": {"metadata_hydrated": True, "region": "英国"},
                "files": [
                    {
                        "id": "mf-annika-1",
                        "filename": "Annika.S01E01.mkv",
                        "season_number": 1,
                        "episode_number": 1,
                        "sources": [
                            {
                                "share_url": "https://pan.quark.cn/s/annika1",
                                "share_file_id": "fid-annika-1",
                            }
                        ],
                    }
                ],
            }
        ]
    }
    await ManualJSONImporter(session, payload).import_data()
    await session.commit()

    gen = CatalogGenerator(session, settings)
    await gen.generate_all(item_ids={"tv-annika-1"}, fetch_episode_metadata=False)
    await session.commit()

    old_dir = tmp_path / "STRM" / "电视剧" / "英国" / "安妮卡"
    (old_dir / "poster.jpg").write_bytes(b"poster")
    (old_dir / "Season 1" / "安妮卡.S01E01-thumb.jpg").write_bytes(b"thumb")

    # Relocate the series by updating its release year (安妮卡 -> 安妮卡 (2021)).
    item = await session.get(MediaItem, "tv-annika-1")
    assert item is not None
    item.year = 2021
    await session.commit()

    await gen.generate_all(
        item_ids={"tv-annika-1"},
        preserve_artwork=True,
        fetch_episode_metadata=False,
    )
    await session.commit()

    new_dir = tmp_path / "STRM" / "电视剧" / "英国" / "安妮卡 (2021)"
    assert new_dir.is_dir()
    assert list(new_dir.rglob("*.strm"))
    assert not old_dir.exists()


@pytest.mark.asyncio
async def test_full_generate_cleans_orphans_even_when_unrelated_item_fails(
    session, tmp_path, monkeypatch
):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    payload = {
        "items": [
            {
                "id": "mv-ok-1",
                "media_type": "movie",
                "title": "正常电影",
                "year": 2024,
                "tmdb_id": "5001",
                "metadata": {"metadata_hydrated": True, "region": "中国"},
                "files": [
                    {
                        "id": "mf-ok-1",
                        "filename": "ok.mkv",
                        "sources": [{"share_url": "https://pan.quark.cn/s/ok1", "share_file_id": "fid-ok-1"}],
                    }
                ],
            },
            {
                "id": "mv-fail-1",
                "media_type": "movie",
                "title": "异常电影",
                "year": 2024,
                "tmdb_id": "5002",
                "metadata": {"metadata_hydrated": True, "region": "中国"},
                "files": [
                    {
                        "id": "mf-fail-1",
                        "filename": "fail.mkv",
                        "sources": [{"share_url": "https://pan.quark.cn/s/fail1", "share_file_id": "fid-fail-1"}],
                    }
                ],
            },
        ]
    }
    await ManualJSONImporter(session, payload).import_data()
    await session.commit()

    gen = CatalogGenerator(session, settings)
    await gen.generate_all(fetch_episode_metadata=False)
    await session.commit()

    # Create an unrelated orphan directory and an artwork-only empty shell.
    orphan_dir = tmp_path / "STRM" / "电影" / "中国" / "已删除电影 (2020)"
    orphan_dir.mkdir(parents=True, exist_ok=True)
    gen._write_strm(orphan_dir / "已删除电影 (2020).strm", "mf-deleted-999")
    (orphan_dir / "movie.nfo").write_text(
        '<movie><uniqueid type="streamweave">mv-deleted-999</uniqueid></movie>',
        encoding="utf-8",
    )
    shell_dir = tmp_path / "STRM" / "电影" / "中国" / "空壳电影 (2019)"
    shell_dir.mkdir(parents=True, exist_ok=True)
    (shell_dir / "poster.jpg").write_bytes(b"shell-poster")

    # Force mv-fail-1 to fail during full generation.
    original_generate_movie = gen._generate_movie

    async def flaky_generate_movie(item, *args, **kwargs):
        if item.id == "mv-fail-1":
            raise RuntimeError("simulated error")
        return await original_generate_movie(item, *args, **kwargs)

    monkeypatch.setattr(gen, "_generate_movie", flaky_generate_movie)
    res = await gen.generate_all(fetch_episode_metadata=False)
    await session.commit()

    assert res.errors
    assert (tmp_path / "STRM" / "电影" / "中国" / "正常电影 (2024)").is_dir()
    # Failed item's existing published file must be preserved safely.
    assert list((tmp_path / "STRM" / "电影" / "中国" / "异常电影 (2024)").rglob("*.strm"))
    # Unrelated orphans and artwork-only shells must still be cleaned.
    assert not orphan_dir.exists()
    assert not shell_dir.exists()

