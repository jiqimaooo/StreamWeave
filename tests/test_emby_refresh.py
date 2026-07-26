import json

import httpx
import pytest

from internal.config.settings import get_settings
from internal.emby.client import EmbyClient


def _settings():
    return get_settings().model_copy(
        update={
            "emby_url": "http://jellyfin.test",
            "emby_api_key": "test-key",
        }
    )


@pytest.mark.asyncio
async def test_refresh_is_skipped_while_library_scan_is_running():
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/ScheduledTasks":
            return httpx.Response(
                200,
                json=[{
                    "Key": "RefreshLibrary",
                    "Name": "扫描媒体库",
                    "State": "Running",
                }],
            )
        raise AssertionError("refresh must not be sent while a scan is running")

    client = EmbyClient(_settings(), transport=httpx.MockTransport(handler))
    result = await client.refresh_library()

    assert result == {
        "ok": True,
        "message": "library scan already running",
        "skipped": True,
        "reason": "scan_running",
    }
    assert requests == [("GET", "/ScheduledTasks")]


@pytest.mark.asyncio
async def test_refresh_is_sent_when_library_scan_is_idle():
    requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path))
        if request.url.path == "/ScheduledTasks":
            return httpx.Response(
                200,
                json=[{
                    "Key": "RefreshLibrary",
                    "Name": "扫描媒体库",
                    "State": "Idle",
                }],
            )
        if request.url.path == "/Library/Refresh":
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.url}")

    client = EmbyClient(_settings(), transport=httpx.MockTransport(handler))
    result = await client.refresh_library()

    assert result == {
        "ok": True,
        "status_code": 204,
        "message": "refresh triggered",
    }
    assert requests == [
        ("GET", "/ScheduledTasks"),
        ("POST", "/Library/Refresh"),
    ]


@pytest.mark.asyncio
async def test_douban_libraries_are_ordered_first_for_each_user():
    posted: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Library/VirtualFolders":
            return httpx.Response(200, json=[
                {"Name": "豆瓣热门剧集", "ItemId": "hot-tv"},
                {"Name": "豆瓣热门电影", "ItemId": "hot-movie"},
            ])
        if request.url.path == "/Users":
            return httpx.Response(200, json=[{"Id": "user-1"}])
        if request.url.path == "/Users/user-1":
            return httpx.Response(200, json={
                "Configuration": {"OrderedViews": []},
            })
        if request.url.path == "/Users/user-1/Views":
            return httpx.Response(200, json={
                "Items": [
                    {"Id": "movies"},
                    {"Id": "hot-tv"},
                    {"Id": "shows"},
                    {"Id": "hot-movie"},
                ]
            })
        if request.url.path == "/Users/user-1/Configuration":
            posted.append(json.loads(request.content))
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.url}")

    result = await EmbyClient(
        _settings(), transport=httpx.MockTransport(handler)
    ).order_featured_libraries()

    assert result == {"ok": True, "ready": True, "updated_users": 1}
    assert posted[0]["OrderedViews"] == [
        "hot-tv", "hot-movie", "movies", "shows",
    ]


@pytest.mark.asyncio
async def test_region_paths_replace_parent_without_triggering_each_change(tmp_path):
    movie = tmp_path / "STRM" / "电影" / "中国" / "测试电影"
    movie.mkdir(parents=True)
    (movie / "测试电影.strm").write_text("http://example.test/play")
    requests: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path, dict(request.url.params)))
        if request.url.path == "/ScheduledTasks":
            return httpx.Response(200, json=[])
        if request.url.path == "/Library/VirtualFolders":
            return httpx.Response(
                200,
                json=[
                    {
                        "Name": "电影",
                        "Locations": ["/media/STRM/电影"],
                    }
                ],
            )
        if request.url.path == "/Library/VirtualFolders/Paths":
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.url}")

    settings = _settings().model_copy(update={"media_library_path": tmp_path})
    result = await EmbyClient(
        settings, transport=httpx.MockTransport(handler)
    ).sync_region_paths()

    assert result == {"ok": True, "ready": True, "added": 1, "removed": 1}
    assert requests[-2][0] == "POST"
    assert requests[-1][0] == "DELETE"
    assert requests[-2][2]["refreshLibrary"] == "false"
    assert requests[-1][2]["refreshLibrary"] == "false"
