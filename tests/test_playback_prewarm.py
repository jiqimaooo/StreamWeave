from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select

from apps.api.routes.playback import _is_media_probe, _proxy_range
from internal.catalog.importer import DemoCatalogImporter
from internal.config.settings import get_settings
from internal.db.models import CopyStatus, MediaFile, PersonalCopy
from internal.playback.prewarm import (
    NextEpisode,
    _published_media_file_id,
    _scheduled,
    _suppress_scheduling,
    _warm_emby,
    find_next_episode,
    prewarm_next_episode,
    schedule_next_episode_prewarm,
)


def test_media_probe_user_agents_do_not_trigger_prewarm():
    assert _is_media_probe("Lavf/61.7.100") is True
    assert _is_media_probe("ffprobe/7.1") is True
    assert _is_media_probe("FFmpeg") is True
    assert _is_media_probe("SenPlayer/1.0") is False


def test_media_probe_ranges_are_bounded_for_fast_cdn_reads():
    assert (
        _proxy_range(None, 8 * 1024 * 1024, "Lavf/61.7.100")
        == "bytes=0-8388607"
    )
    assert (
        _proxy_range("bytes=123-", 8 * 1024 * 1024, "ffprobe/7.1")
        == "bytes=123-8388730"
    )
    assert (
        _proxy_range(None, 8 * 1024 * 1024, "SenPlayer/1.0")
        == "bytes=0-8388607"
    )


@pytest.mark.asyncio
async def test_find_and_transfer_next_episode_without_blocking_current(session):
    settings = get_settings().model_copy(
        update={"emby_url": "", "emby_api_key": ""}
    )
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()

    next_episode = await find_next_episode(session, "mf_test_tv_s01e01")
    assert next_episode is not None
    assert next_episode.media_file_id == "mf_test_tv_s01e02"

    ok = await prewarm_next_episode(
        "mf_test_tv_s01e01",
        session=session,
        redis=None,
        settings=settings,
    )
    assert ok is True

    copy = (
        await session.execute(
            select(PersonalCopy).where(
                PersonalCopy.media_file_id == "mf_test_tv_s01e02",
                PersonalCopy.status == CopyStatus.ready,
            )
        )
    ).scalar_one_or_none()
    assert copy is not None


@pytest.mark.asyncio
async def test_prewarm_uses_media_id_currently_published_in_strm(
    session,
    tmp_path,
):
    settings = get_settings().model_copy(
        update={"media_library_path": str(tmp_path)}
    )
    await DemoCatalogImporter(session, settings.seed_path).import_data()
    await session.commit()

    episode = await find_next_episode(session, "mf_test_tv_s01e01")
    assert episode is not None
    episode.logical_path = "STRM/TV/Example/Season 1/Example.S01E02.strm"
    original = await session.get(MediaFile, episode.media_file_id)
    assert original is not None
    published = "mf_test_tv_s01e02_published"
    session.add(
        MediaFile(
            id=published,
            media_item_id=original.media_item_id,
            episode_id=original.episode_id,
            filename=original.filename,
            logical_path=original.logical_path,
        )
    )
    await session.flush()
    path = tmp_path / (episode.logical_path or "episode.strm")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"http://streamweave/api/v1/play/{published}?token=test\n",
        encoding="utf-8",
    )

    assert (
        await _published_media_file_id(session, settings, episode)
        == published
    )


def test_emby_probe_does_not_schedule_another_episode():
    _suppress_scheduling.add("emby-probe")
    try:
        schedule_next_episode_prewarm("internal-playback")
        assert "internal-playback" not in _scheduled
    finally:
        _suppress_scheduling.discard("emby-probe")


@pytest.mark.asyncio
async def test_emby_prewarm_matches_path_and_requests_playback_info():
    seen: list[str] = []
    episode = NextEpisode(
        media_file_id="mf-next",
        episode_id="episode-next",
        title="Example Show",
        logical_path="STRM/电视剧/Example Show/Season 1/Example.S01E02.strm",
        season_number=1,
        episode_number=2,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/Users":
            return httpx.Response(200, json=[{"Id": "user-1"}])
        if request.url.path == "/Items":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "episode-2",
                            "Path": (
                                "/media/STRM/电视剧/Example Show/"
                                "Season 1/Example.S01E02.strm"
                            ),
                            "MediaStreams": [],
                        }
                    ]
                },
            )
        if request.url.path == "/Items/episode-2/PlaybackInfo":
            return httpx.Response(
                200,
                json={"MediaSources": [{"MediaStreams": [{"Type": "Video"}]}]},
            )
        return httpx.Response(404)

    settings = get_settings().model_copy(
        update={"emby_url": "http://emby", "emby_api_key": "test-key"}
    )
    ready = await _warm_emby(
        settings,
        episode,
        transport=httpx.MockTransport(handler),
    )

    assert ready is True
    assert seen == ["/Users", "/Items", "/Items/episode-2/PlaybackInfo"]


@pytest.mark.asyncio
async def test_successful_prewarm_can_run_again_after_cooldown(monkeypatch):
    import asyncio
    from internal.playback import prewarm
    await prewarm.shutdown_prewarm_tasks()
    calls = []
    async def warm(media_id):
        calls.append(media_id)
        return True
    monkeypatch.setattr(prewarm, "_delayed_prewarm", warm)
    monkeypatch.setattr(prewarm, "monotonic", lambda: 100.0)
    prewarm.schedule_next_episode_prewarm("ttl-episode")
    await asyncio.gather(*prewarm._tasks)
    await asyncio.sleep(0)
    prewarm.schedule_next_episode_prewarm("ttl-episode")
    assert calls == ["ttl-episode"]
    monkeypatch.setattr(prewarm, "monotonic", lambda: 100.0 + prewarm._PREWARM_COOLDOWN_SECONDS + 1)
    prewarm.schedule_next_episode_prewarm("ttl-episode")
    await asyncio.gather(*prewarm._tasks)
    assert calls == ["ttl-episode", "ttl-episode"]
    await prewarm.shutdown_prewarm_tasks()


@pytest.mark.asyncio
async def test_prewarm_shutdown_cancels_and_joins_tasks(monkeypatch):
    import asyncio
    from internal.playback import prewarm
    await prewarm.shutdown_prewarm_tasks()
    entered = asyncio.Event()
    closed = asyncio.Event()
    async def warm(media_id):
        entered.set()
        try:
            await asyncio.sleep(300)
        finally:
            closed.set()
    monkeypatch.setattr(prewarm, "_delayed_prewarm", warm)
    prewarm.schedule_next_episode_prewarm("shutdown-episode")
    await entered.wait()
    await prewarm.shutdown_prewarm_tasks()
    assert closed.is_set()
    assert not prewarm._tasks and not prewarm._scheduled
