from __future__ import annotations

import pytest

from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    CopyStatus,
    ItemStatus,
    MediaFile,
    MediaItem,
    MediaSource,
    MediaType,
    PersonalCopy,
    SearchIndexEntry,
    SourceStatus,
)
from internal.discovery.resource_audit import (
    repair_resource_match_audit,
    scan_resource_match_audit,
)


@pytest.mark.asyncio
async def test_audit_detects_same_title_movie_bound_to_short_series(session):
    item = MediaItem(id="kungfu", media_type=MediaType.movie, title="功夫女足",
                     year=2026, tmdb_id="1491920", status=ItemStatus.active)
    media_file = MediaFile(id="episode", media_item_id=item.id, filename="1.mp4")
    source = MediaSource(id="short-series", media_file_id=media_file.id,
                         share_url="https://pan.quark.cn/s/short-series", share_file_id="first")
    index = SearchIndexEntry(share_url=source.share_url,
                             raw_title="剧名- 功夫女足 （62集）徐绍航&唐齐遥",
                             normalized_text="功夫女足62集")
    copy = PersonalCopy(media_file_id=media_file.id, source_id=source.id,
                         quark_file_id="cached-short", status=CopyStatus.ready)
    session.add_all([item, media_file, source, index, copy])
    await session.flush()

    report = await scan_resource_match_audit(session)
    assert report.suspects == 1
    assert "分集" in report.findings[0].reason
    result = await repair_resource_match_audit(session, report.as_dict())
    assert result.repaired == 1
    assert copy.status == CopyStatus.missing
    assert source.status == SourceStatus.invalid


@pytest.mark.asyncio
async def test_audit_rejects_description_only_match_and_requeues_source(session):
    item = MediaItem(
        id="audit-item",
        media_type=MediaType.movie,
        title="群体",
        original_title="군체",
        year=2026,
        tmdb_id="1375646",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id="audit-file",
        media_item_id=item.id,
        filename="wrong.mkv",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="audit-source",
        media_file_id=media_file.id,
        share_url="https://pan.quark.cn/s/audit-wrong",
        share_file_id="file",
        status=SourceStatus.available,
    )
    target = CatalogTarget(
        id="audit-target",
        source="douban_hot",
        media_type=MediaType.movie,
        title="群体",
        year=2026,
        tmdb_id="1375646",
        status=CatalogTargetStatus.matched,
        matched_media_item_id=item.id,
    )
    index = SearchIndexEntry(
        id="audit-index",
        share_url=source.share_url,
        raw_title="夫妻的博弈 (2026)\n描述：男性群体之间的博弈",
        normalized_text="夫妻的博弈2026描述男性群体之间的博弈",
        year=2026,
        status="available",
    )
    copy = PersonalCopy(
        id="audit-copy",
        media_file_id=media_file.id,
        source_id=source.id,
        quark_file_id="cached-file",
        status=CopyStatus.ready,
    )
    session.add_all([item, media_file, source, target, index, copy])
    await session.flush()

    report = await scan_resource_match_audit(session)
    assert report.checked == 1
    assert report.suspects == 1
    assert report.findings[0].title == "群体"

    alternate = MediaSource(
        id="audit-source-alternate",
        media_file_id=media_file.id,
        share_url="https://pan.quark.cn/s/audit-correct",
        share_file_id="correct-file",
        status=SourceStatus.available,
    )
    session.add(alternate)
    await session.flush()

    repaired = await repair_resource_match_audit(session, report.as_dict())
    assert repaired.repaired == 1
    await session.flush()
    await session.refresh(source)
    await session.refresh(copy)
    await session.refresh(target)
    await session.refresh(media_file)
    assert source.status == SourceStatus.invalid
    assert copy.status == CopyStatus.missing
    assert target.status == CatalogTargetStatus.pending
    assert target.next_search_at is not None
    assert media_file.status == ItemStatus.active

    stored_index = await session.get(SearchIndexEntry, index.id)
    assert stored_index is not None
    assert stored_index.status == "available"


@pytest.mark.asyncio
async def test_audit_rejects_short_title_embedded_in_first_line_prose(session):
    item = MediaItem(
        id="earth-mother-item", media_type=MediaType.movie, title="地母",
        original_title="Ibu Bhumi", year=2025, tmdb_id="1367555",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id="earth-mother-file", media_item_id=item.id, filename="04.mp4",
        status=ItemStatus.active,
    )
    source = MediaSource(
        id="earth-mother-source", media_file_id=media_file.id,
        share_url="https://pan.quark.cn/s/the-rumour", share_file_id="04",
        status=SourceStatus.available,
    )
    target = CatalogTarget(
        id="earth-mother-target", source="douban_hot",
        media_type=MediaType.movie, title="地母", year=2025,
        tmdb_id="1367555", status=CatalogTargetStatus.matched,
        matched_media_item_id=item.id,
    )
    index = SearchIndexEntry(
        id="earth-mother-index", share_url=source.share_url,
        raw_title="乔安娜很快卷入当地母亲的生活和社区动态。\n#谣言 #英国 #剧情",
        normalized_text="乔安娜很快卷入当地母亲的生活和社区动态谣言英国剧情",
        status="available",
    )
    session.add_all([item, media_file, source, target, index])
    await session.flush()

    report = await scan_resource_match_audit(session)

    assert report.checked == 1
    assert report.suspects == 1
    assert report.findings[0].title == "地母"

    repaired = await repair_resource_match_audit(session, report.as_dict())
    assert repaired.repaired == 1
    await session.flush()
    await session.refresh(media_file)
    assert media_file.status == ItemStatus.invalid


@pytest.mark.asyncio
async def test_audit_is_manual_and_hidden_from_scheduled_tasks(client, auth_headers):
    scheduled = await client.get("/api/v1/tasks", headers=auth_headers)
    assert scheduled.status_code == 200, scheduled.text
    assert all(row["key"] != "resource_match_audit" for row in scheduled.json())

    current = await client.get(
        "/api/v1/maintenance/resource-match-audit", headers=auth_headers
    )
    assert current.status_code == 200, current.text
    assert current.json()["status"] == "idle"

    queued = await client.post(
        "/api/v1/maintenance/resource-match-audit/scan", headers=auth_headers
    )
    assert queued.status_code == 200, queued.text
    assert queued.json()["status"] == "queued"
    assert queued.json()["phase"] == "等待执行"

    stopped = await client.post(
        "/api/v1/maintenance/resource-match-audit/stop", headers=auth_headers
    )
    assert stopped.status_code == 200, stopped.text
    assert stopped.json()["phase"] == "已停止"


@pytest.mark.asyncio
async def test_audit_detects_old_episode_even_under_matching_new_series_heading(session):
    item = MediaItem(id="nine-new", media_type=MediaType.tv, title="九门", year=2026, tmdb_id="271016")
    file = MediaFile(id="nine-wrong", media_item_id=item.id, filename="The.Mystic.Nine.2016.S01E02.mp4")
    source = MediaSource(id="nine-source", media_file_id=file.id, provider="quark", share_url="https://pan.quark.cn/s/mixed", share_file_id="old-2", status=SourceStatus.available)
    index = SearchIndexEntry(share_url=source.share_url, raw_title="九门2026 内附第一季", normalized_text="九门2026内附第一季")
    session.add_all([item, file, source, index])
    await session.flush()
    report = await scan_resource_match_audit(session)
    assert report.suspects == 1
    assert "年份" in report.findings[0].reason
