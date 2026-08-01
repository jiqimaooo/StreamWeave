from __future__ import annotations

import os
from pathlib import Path

import httpx
import pytest
from sqlalchemy import func, select

from internal.config.settings import get_settings
from internal.db.base import get_session_factory
from internal.db.models import ItemStatus, MediaFile, MediaItem, MediaType, TaskState
from internal.discovery.tmdb import TMDBClient
from internal.metadata.backfill import BackfillSelector, run_backfill


class EmbyRecorder:
    def __init__(self) -> None:
        self.paths: list[str] = []

    async def notify_media_updated(self, paths: list[str]) -> dict:
        self.paths.extend(paths)
        return {"ok": True, "updated": len(paths)}


@pytest.mark.asyncio
async def test_backfill_default_dry_run_is_pure_and_apply_preserves_strm(
    session, tmp_path
):
    settings = get_settings().model_copy(
        update={"tmdb_api_key": "key", "media_library_path": tmp_path}
    )
    folder = Path(settings.media_library_path) / "STRM" / "电影" / "美国" / "回填电影 (2000)"
    folder.mkdir(parents=True, exist_ok=True)
    strm = folder / "回填电影.2000.strm"
    canonical = Path(settings.media_library_path) / ".strm-links" / "backfill-file.strm"
    canonical.parent.mkdir(parents=True, exist_ok=True)
    canonical.write_text("http://testserver/play/backfill\n", encoding="utf-8")
    strm.symlink_to(Path(os.path.relpath(canonical, start=strm.parent)))
    nfo = folder / "movie.nfo"
    nfo.write_text("<movie><title>旧数据</title></movie>", encoding="utf-8")
    item = MediaItem(
        id="backfill-item",
        media_type=MediaType.movie,
        title="回填电影",
        year=2000,
        tmdb_id="500",
        status=ItemStatus.active,
    )
    media_file = MediaFile(
        id="backfill-file",
        media_item_id=item.id,
        filename="backfill.mkv",
        logical_path=str(strm.relative_to(settings.media_library_path)),
        status=ItemStatus.active,
    )
    session.add_all([item, media_file])
    await session.commit()
    original_strm = strm.read_bytes()
    original_target = strm.readlink()
    original_nfo = nfo.read_bytes()
    original_path = media_file.logical_path

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": 500,
                "title": "回填电影",
                "release_date": "2000-01-02",
                "overview": "完整简介",
                "runtime": 100,
                "vote_average": 7.5,
                "vote_count": 20,
                "genres": [{"name": "剧情"}],
                "production_countries": [{"iso_3166_1": "US", "name": "美国"}],
                "production_companies": [{"name": "测试公司"}],
                "credits": {
                    "cast": [{"id": 1, "name": "演员", "character": "主角"}],
                    "crew": [{"id": 2, "name": "导演", "job": "Director"}],
                },
                "external_ids": {"imdb_id": "tt0000500"},
                "release_dates": {"results": []},
                "keywords": {"keywords": []},
                "videos": {"results": []},
            },
        )

    client = TMDBClient(settings, httpx.MockTransport(handler))
    selector = BackfillSelector(media_item_ids=(item.id,))
    factory = get_session_factory()
    preview = await run_backfill(factory, settings, selector, client=client)
    assert preview.dry_run is True
    assert preview.nfo_updated == 1
    assert strm.read_bytes() == original_strm
    assert strm.is_symlink() and strm.readlink() == original_target
    assert nfo.read_bytes() == original_nfo
    await session.refresh(item)
    await session.refresh(media_file)
    assert item.overview is None
    assert media_file.logical_path == original_path
    assert await session.scalar(select(func.count()).select_from(TaskState)) == 0

    emby = EmbyRecorder()
    applied = await run_backfill(
        factory,
        settings,
        selector,
        apply=True,
        client=client,
        emby=emby,
    )
    assert applied.failed == 0
    assert applied.nfo_updated == 1
    assert strm.read_bytes() == original_strm
    assert strm.is_symlink() and strm.readlink() == original_target
    assert media_file.logical_path == original_path
    assert "<director>导演</director>" in nfo.read_text(encoding="utf-8")
    assert emby.paths == [str(folder.relative_to(settings.media_library_path))]
    assert await session.scalar(select(func.count()).select_from(TaskState)) == 0

    second = await run_backfill(
        factory,
        settings,
        selector,
        apply=True,
        client=client,
        emby=emby,
    )
    assert second.nfo_unchanged == 1
    assert second.nfo_updated == 0
    assert emby.paths == [str(folder.relative_to(settings.media_library_path))]


def test_backfill_selector_requires_explicit_scope():
    with pytest.raises(ValueError, match="筛选条件"):
        BackfillSelector().validate()
    with pytest.raises(ValueError, match="不能与其他"):
        BackfillSelector(all_items=True, media_type=MediaType.movie).validate()
