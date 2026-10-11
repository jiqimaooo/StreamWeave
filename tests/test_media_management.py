from __future__ import annotations

import asyncio
import json
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from internal.catalog.correction import (
    CorrectionConflict, confirm_correction, confirm_directory, preview_correction,
    preview_directory, republish_item,
)
from internal.config.settings import get_settings
from internal.db.models import (
    CatalogTarget, ItemStatus, MediaFile, MediaItem, MediaSource, MediaType,
    ResourceRejection, SearchIndexEntry, SourceStatus,
)
from internal.generator.catalog_generator import CatalogGenerator, PublishPathConflict
from internal.generator.publication import publication_io


async def media(session, item_id="correction-item", title="测试电影", tmdb="123"):
    item = MediaItem(id=item_id, title=title, year=2025, tmdb_id=tmdb,
                     media_type=MediaType.movie, status=ItemStatus.active,
                     extra_meta=json.dumps({"metadata_hydrated": True}))
    file = MediaFile(id=item_id + "-file", media_item_id=item_id, filename="film.mkv", status=ItemStatus.active)
    source = MediaSource(id=item_id + "-source", media_file_id=file.id,
                         share_url="https://pan.quark.cn/s/shared", share_file_id="file", status=SourceStatus.available)
    session.add_all([item, file, source])
    await session.commit()
    return item, file, source


@pytest.mark.asyncio
async def test_source_correction_preserves_global_index_and_other_title(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    item, file, source = await media(session)
    other, other_file, other_source = await media(session, "other-item", "其他电影", "456")
    index = SearchIndexEntry(id="shared-index", share_url=source.share_url,
                             raw_title="其他电影", normalized_text="其他电影", status="available")
    session.add(index)
    await session.commit()
    preview = await preview_correction(session, settings, item.id, [source.id], "实际是其他电影")
    assert preview["affected_files"][0]["will_be_unavailable"] is True
    assert source.status == SourceStatus.available
    result = await confirm_correction(session, settings, item.id, preview["token"])
    assert result["status"] == "success"
    await session.refresh(source)
    await session.refresh(file)
    await session.refresh(other_source)
    assert source.status == SourceStatus.invalid
    assert file.status == ItemStatus.invalid
    assert other_source.status == SourceStatus.available
    assert (await session.get(SearchIndexEntry, index.id)).status == "available"
    rejections = list((await session.execute(select(ResourceRejection))).scalars())
    assert len(rejections) == 1 and rejections[0].tmdb_id == "123"
    assert (await session.execute(select(CatalogTarget))).scalar_one().status.value == "pending"


@pytest.mark.asyncio
async def test_correction_preview_expands_same_share_and_rejects_changed_state(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    item, file, source = await media(session)
    second = MediaFile(id="second-file", media_item_id=item.id, filename="episode2.mkv", status=ItemStatus.active)
    second_source = MediaSource(id="second-source", media_file_id=second.id, share_url=source.share_url,
                               share_file_id="episode2", status=SourceStatus.available)
    session.add_all([second, second_source])
    await session.commit()
    preview = await preview_correction(session, settings, item.id, [source.id], "剧集身份不一致")
    assert set(preview["source_ids"]) == {source.id, second_source.id}
    assert len(preview["affected_files"]) == 2
    source.share_file_id = "replaced-since-preview"
    await session.commit()
    with pytest.raises(CorrectionConflict, match="已变化"):
        await confirm_correction(session, settings, item.id, preview["token"])
    await session.refresh(source)
    assert source.status == SourceStatus.available


@pytest.mark.asyncio
async def test_directory_resolution_preserves_foreign_nfo_and_publishes_separately(session, tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    item, file, source = await media(session)
    gen = CatalogGenerator(session, settings)
    from internal.catalog.correction import load_item
    loaded = await load_item(session, item.id)
    folder = gen._artwork_folder(loaded)
    folder.mkdir(parents=True)
    nfo = folder / "movie.nfo"
    original = '<movie><title>原有电影</title><uniqueid type="tmdb">456</uniqueid></movie>'
    nfo.write_text(original)
    with pytest.raises(PublishPathConflict):
        gen._ensure_entry_available(folder, loaded)
    preview = await preview_directory(session, settings, item.id)
    assert preview["path"] != preview["suggested_path"]
    assert not (tmp_path / preview["suggested_path"]).exists()
    result = await confirm_directory(session, settings, item.id, preview["token"])
    assert result["status"] == "success"
    assert nfo.read_text() == original
    new_folder = tmp_path / preview["suggested_path"]
    assert (new_folder / "movie.nfo").exists()
    assert len(list(new_folder.glob("*.strm"))) == 1
    await session.refresh(file)
    assert file.logical_path.startswith(preview["suggested_path"])


@pytest.mark.asyncio
async def test_publication_retry_remembers_deleted_paths_for_emby(session, tmp_path, monkeypatch):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path, "emby_url": "http://emby", "emby_api_key": "test-key"})
    item, file, source = await media(session)
    item.extra_meta = json.dumps({"publication_pending": True, "publication_paths": ["STRM/电影/其他/旧电影 (2025)"]})
    file.status = ItemStatus.invalid
    source.status = SourceStatus.invalid
    await session.commit()
    from internal.emby.client import EmbyClient
    notify = AsyncMock(side_effect=[{"ok": False, "message": "Emby timeout"}, {"ok": True}])
    monkeypatch.setattr(EmbyClient, "notify_media_updated", notify)
    first = await republish_item(session, settings, item.id)
    assert first["status"] == "partial"
    await session.refresh(item)
    assert json.loads(item.extra_meta)["publication_pending"] is True
    second = await republish_item(session, settings, item.id)
    assert second["status"] == "success"
    assert notify.await_args.args[0] == ["STRM/电影/其他/旧电影 (2025)"]


@pytest.mark.asyncio
async def test_publication_io_keeps_loop_alive_and_awaits_cancelled_thread():
    entered = threading.Event()
    finish = threading.Event()
    completed = threading.Event()
    def slow_cleanup():
        entered.set()
        finish.wait(timeout=2)
        completed.set()
    task = asyncio.create_task(publication_io(slow_cleanup))
    for _ in range(100):
        if entered.is_set():
            break
        await asyncio.sleep(.001)
    assert entered.is_set()
    task.cancel()
    await asyncio.sleep(.02)
    assert not task.done() and not completed.is_set()
    task.cancel()
    await asyncio.sleep(.02)
    assert not task.done() and not completed.is_set()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert completed.is_set()


@pytest.mark.asyncio
async def test_media_management_endpoints_require_auth_and_paginate(client, auth_headers, session):
    item, _, _ = await media(session)
    assert (await client.get("/api/v1/media/items")).status_code == 401
    response = await client.get("/api/v1/media/items?query=测试&limit=1", headers=auth_headers)
    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1
    assert response.json()["items"][0]["id"] == item.id
    detail = await client.get(f"/api/v1/media/items/{item.id}", headers=auth_headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["files"][0]["sources"][0]["status"] == "available"
