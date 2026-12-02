"""Tests for library-scoped automated quality upgrade task and safety guards."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    CopyStatus,
    ItemStatus,
    MediaEpisode,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    SearchIndexEntry,
    SourceStatus,
)
from internal.discovery.media_quality import (
    is_degraded_release,
    is_strict_quality_upgrade,
    parse_specs,
    video_quality_rank,
)
from internal.discovery.quality_upgrade import (
    LIBRARY_KEY_ORDER,
    QualityUpgradeConfig,
    has_franchise_sequel_mismatch,
    run_quality_upgrade,
    select_upgrade_candidates,
)
from internal.discovery.resource_matching import movie_video_is_serialized


def test_quality_guards_prevent_regressions_and_mixups():
    # 1) "1080P.法版4K修复蓝光" must be parsed as 1080p, not inflated to 4K
    restored = parse_specs(
        "【阳光灿烂的日子】原始无损画质1080P.内封中字.法版4K修复蓝光.Bluray.Remux.mkv",
        size=32 * 1024**3,
    )
    assert restored["resolution"] == "1080p"

    # 2) Degraded cut / low-bitrate 120fps AI interpolation must be rejected
    assert is_degraded_release("让子弹飞.2010.4K.120FPS 有删减.mp4", 15 * 1024**3)
    cur_remux = video_quality_rank({"filename": "让子弹飞.2010.1080p.BluRay.REMUX.mkv", "size": 37 * 1024**3})
    cut_4k = video_quality_rank({"filename": "让子弹飞.2010.4K.120FPS 有删减.mp4", "size": 15 * 1024**3})
    assert not is_strict_quality_upgrade(
        cur_remux,
        cut_4k,
        cur_filename="让子弹飞.2010.1080p.BluRay.REMUX.mkv",
        new_filename="让子弹飞.2010.4K.120FPS 有删减.mp4",
    )

    # 3) Tiny 3.8GB 4K WEB-DL must not overwrite 19GB 1080p BluRay
    cur_bd = video_quality_rank({"filename": "Movie.2004.1080p.BluRay.DTS-HD.mkv", "size": 19 * 1024**3})
    tiny_4k = video_quality_rank({"filename": "Movie.2004.2160p.WEB-DL.H265.mkv", "size": 4 * 1024**3})
    assert not is_strict_quality_upgrade(cur_bd, tiny_4k)

    # 4) Smaller 4K WEB-DL must not overwrite 41GB unlabeled 4K DoVi master
    cur_dovi = video_quality_rank({"filename": "Edward.1990.2160p.UHD.DoVi.mkv", "size": 41 * 1024**3})
    web_sdr = video_quality_rank({"filename": "Edward.1990.2160p.WEB-DL.SDR.mkv", "size": 21 * 1024**3})
    assert not is_strict_quality_upgrade(cur_dovi, web_sdr)

    # 5) Genuine 4K REMUX strictly beats 1080p BluRay
    uhd_remux = video_quality_rank({"filename": "Movie.2003.2160p.BluRay.REMUX.DV.mkv", "size": 78 * 1024**3})
    assert is_strict_quality_upgrade(cur_bd, uhd_remux)

    # 6) Franchise installment anti-mixup & numbered episode guard
    assert has_franchise_sequel_mismatch("无间道2", "Infernal Affairs II", "Infernal.Affairs.III.2003.2160p.mkv")
    assert not has_franchise_sequel_mismatch("无间道2", "Infernal Affairs II", "Infernal.Affairs.II.2003.2160p.mkv")
    assert has_franchise_sequel_mismatch(
        "哈利·波特与火焰杯",
        "Harry Potter and the Goblet of Fire",
        "Harry.Potter.and.the.Prisoner.of.Azkaban.2004.2160p.mkv",
    )
    assert movie_video_is_serialized("新世界 4K", {"file_name": "01_60fps.mkv"})


@pytest.mark.asyncio
async def test_quality_upgrade_task_api_switches_and_validation(client, auth_headers):
    listed = await client.get("/api/v1/tasks", headers=auth_headers)
    assert listed.status_code == 200
    qu_task = next(row for row in listed.json() if row["key"] == "quality_upgrade")
    assert qu_task["enabled"] is False
    assert qu_task["quality_upgrade"]["config"]["libraries"]["douban_top250"] is True
    assert qu_task["quality_upgrade"]["config"]["libraries"]["hot_movie"] is True
    assert qu_task["quality_upgrade"]["config"]["libraries"]["movie"] is False
    assert len(qu_task["quality_upgrade"]["libraries_meta"]) == len(LIBRARY_KEY_ORDER)

    # Toggle only hot_movie on via lightweight config endpoint
    only_hot_movie = {k: (k == "hot_movie") for k in LIBRARY_KEY_ORDER}
    upd = await client.patch(
        "/api/v1/tasks/quality_upgrade/config",
        headers=auth_headers,
        json={
            "libraries": only_hot_movie,
            "max_items_per_run": 15,
            "cooldown_days": 3,
            "use_remote_search": False,
        },
    )
    assert upd.status_code == 200
    body = upd.json()["quality_upgrade"]["config"]
    assert body["libraries"]["hot_movie"] is True
    assert body["libraries"]["douban_top250"] is False
    assert body["max_items_per_run"] == 15

    # Unknown library key rejected with 422
    bad = await client.patch(
        "/api/v1/tasks/quality_upgrade/config",
        headers=auth_headers,
        json={"libraries": {"unknown_lib": True}},
    )
    assert bad.status_code == 422

    # Disabling all libraries prevents accidental empty run
    all_off = {k: False for k in LIBRARY_KEY_ORDER}
    off_resp = await client.patch(
        "/api/v1/tasks/quality_upgrade/config",
        headers=auth_headers,
        json={"libraries": all_off},
    )
    assert off_resp.status_code == 200
    run_resp = await client.post("/api/v1/tasks/quality_upgrade/run", headers=auth_headers)
    assert run_resp.status_code == 422


@pytest.mark.asyncio
async def test_select_candidates_respects_library_switches_and_upgrades_in_place(session):
    # Create 3 items across distinct libraries: hot_movie, douban_top250, and hot_tv
    hot_movie = MediaItem(
        title="星际测试片",
        original_title="Star Demo",
        year=2024,
        media_type=MediaType.movie,
        tmdb_id="900001",
        status=ItemStatus.active,
    )
    top250_movie = MediaItem(
        title="经典老片",
        original_title="Classic Demo",
        year=1999,
        media_type=MediaType.movie,
        tmdb_id="900002",
        status=ItemStatus.active,
    )
    hot_tv = MediaItem(
        title="热播测试剧",
        original_title="Hot Show",
        year=2025,
        media_type=MediaType.tv,
        tmdb_id="900003",
        status=ItemStatus.active,
    )
    session.add_all([hot_movie, top250_movie, hot_tv])
    await session.flush()

    hm_file = MediaFile(
        media_item_id=hot_movie.id,
        filename="Star.Demo.2024.1080p.BluRay.mkv",
        file_size=6 * 1024**3,
        resolution="1080p",
        status=ItemStatus.active,
    )
    t250_file = MediaFile(
        media_item_id=top250_movie.id,
        filename="Classic.Demo.1999.1080p.BluRay.mkv",
        file_size=8 * 1024**3,
        resolution="1080p",
        status=ItemStatus.active,
    )
    ep1 = MediaEpisode(media_item_id=hot_tv.id, season_number=1, episode_number=1, title="第1集")
    session.add_all([hm_file, t250_file, ep1])
    await session.flush()

    tv_file = MediaFile(
        media_item_id=hot_tv.id,
        episode_id=ep1.id,
        filename="Hot.Show.S01E01.1080p.WEB-DL.mkv",
        file_size=1 * 1024**3,
        resolution="1080p",
        status=ItemStatus.active,
    )
    session.add(tv_file)
    await session.flush()

    old_src = MediaSource(
        media_file_id=hm_file.id,
        provider="quark",
        share_url="https://pan.quark.cn/s/old1080movie",
        share_id="old1080movie",
        share_file_id="old_fid_1",
        priority=10,
        status=SourceStatus.available,
    )
    session.add(old_src)
    await session.flush()
    old_copy = PersonalCopy(
        media_file_id=hm_file.id,
        source_id=old_src.id,
        quark_file_id="personal_old_1",
        status=CopyStatus.ready,
    )
    session.add_all(
        [
            old_copy,
            CatalogTarget(
                media_type=MediaType.movie,
                tmdb_id="900001",
                title="星际测试片",
                year=2024,
                source="douban_hot",
                source_rank=1,
                status=CatalogTargetStatus.matched,
                matched_media_item_id=hot_movie.id,
            ),
            CatalogTarget(
                media_type=MediaType.movie,
                tmdb_id="900002",
                title="经典老片",
                year=1999,
                source="douban_top250",
                source_rank=5,
                collection_ranks=json.dumps({"douban_top250": 5}),
                status=CatalogTargetStatus.matched,
                matched_media_item_id=top250_movie.id,
            ),
            CatalogTarget(
                media_type=MediaType.tv,
                tmdb_id="900003",
                title="热播测试剧",
                year=2025,
                source="douban_hot",
                source_rank=2,
                status=CatalogTargetStatus.matched,
                matched_media_item_id=hot_tv.id,
            ),
            SearchIndexEntry(
                share_url="https://pan.quark.cn/s/uhd4kmovie",
                raw_title="星际测试片 2024 4K REMUX 杜比视界",
                normalized_text="星际测试片20244kremux",
                status="available",
            ),
            SearchIndexEntry(
                share_url="https://pan.quark.cn/s/uhd4kshow",
                raw_title="热播测试剧 2025 4K 2160p 全集",
                normalized_text="热播测试剧20254k2160p",
                status="available",
            ),
        ]
    )
    await session.commit()

    # Select ONLY hot_movie & hot_tv -> douban_top250 must NOT be included
    cfg = QualityUpgradeConfig(
        libraries={k: (k in {"hot_movie", "hot_tv"}) for k in LIBRARY_KEY_ORDER},
        cooldown_days=7,
        use_remote_search=False,
    )
    picked = await select_upgrade_candidates(session, cfg)
    assert [c.library_key for c in picked] == ["hot_movie", "hot_tv"]

    # Cooldown skips recently checked item unless cooldown_days == 0
    recent = {hot_movie.id: datetime.now(timezone.utc).isoformat()}
    picked_cd = await select_upgrade_candidates(session, cfg, checked_map=recent)
    assert [c.library_key for c in picked_cd] == ["hot_tv"]

    # Run full in-place upgrade for both movie & show episode with mocked Quark share listing
    fake_quark = AsyncMock()

    async def fake_list(source, max_files=300):
        if source.share_url == "https://pan.quark.cn/s/uhd4kmovie":
            return [
                {
                    "fid": "new_uhd_fid_1",
                    "parent_id": "p1",
                    "file_name": "Star.Demo.2024.2160p.BluRay.REMUX.DV.HEVC.mkv",
                    "relative_path": "Star.Demo.2024.2160p.BluRay.REMUX.DV.HEVC.mkv",
                    "size": 62 * 1024**3,
                }
            ]
        if source.share_url == "https://pan.quark.cn/s/uhd4kshow":
            return [
                {
                    "fid": "new_uhd_ep1",
                    "parent_id": "p2",
                    "file_name": "Hot.Show.S01E01.2160p.WEB-DL.H265.mkv",
                    "relative_path": "Season 1/Hot.Show.S01E01.2160p.WEB-DL.H265.mkv",
                    "size": 5 * 1024**3,
                }
            ]
        return []

    fake_quark.list_share_video_files.side_effect = fake_list

    report = await run_quality_upgrade(
        get_settings(),
        cfg,
        quark_adapter=fake_quark,
    )
    assert report.scanned == 2
    assert report.upgraded_items == 2
    assert report.upgraded_files == 2
    assert report.by_library["hot_movie"]["upgraded"] == 1
    assert report.by_library["hot_tv"]["upgraded"] == 1

    hm_id, copy_id, tv_id, t250_id = hm_file.id, old_copy.id, tv_file.id, t250_file.id
    session.expire_all()
    refreshed_hm = await session.get(MediaFile, hm_id)
    assert refreshed_hm is not None
    assert refreshed_hm.resolution == "2160p / 4K"
    assert "REMUX" in refreshed_hm.filename

    refreshed_copy = await session.get(PersonalCopy, copy_id)
    assert refreshed_copy is not None
    assert refreshed_copy.status == CopyStatus.missing
    assert refreshed_copy.cleanup_pending is True

    refreshed_tv = await session.get(MediaFile, tv_id)
    assert refreshed_tv is not None
    assert refreshed_tv.resolution == "2160p / 4K"

    # Untouched top250 movie stayed 1080p
    refreshed_t250 = await session.get(MediaFile, t250_id)
    assert refreshed_t250 is not None
    assert refreshed_t250.resolution == "1080p"
