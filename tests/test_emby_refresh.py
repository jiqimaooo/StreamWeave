import json

import httpx
import pytest

from internal.config.settings import get_settings
from internal.emby.client import EmbyClient


def _settings():
    return get_settings().model_copy(
        update={
            "emby_url": "http://emby.test",
            "emby_api_key": "test-key",
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("video_data", [b"v" * 4096, b""])
async def test_strm_replacement_invalidates_stale_streams_before_probe(tmp_path, video_data):
    target = tmp_path / "STRM/movie.strm"
    target.parent.mkdir();target.write_text("video")
    alias = tmp_path / "STRM/alias.strm";alias.symlink_to(target)
    requests = []
    def handler(request):
        requests.append((request.method, request.url.path))
        if request.url.path == "/Items" and "SearchTerm" in request.url.params:
            return httpx.Response(200, json={"Items": [
                {"Id": "1", "Path": "/media/STRM/movie.strm"},
                {"Id": "2", "Path": "/media/STRM/alias.strm"},
                {"Id": "other", "Path": "/media/STRM/other.strm"},
            ]})
        if request.url.path.endswith("/Refresh"):
            assert request.url.params["MetadataRefreshMode"] == "FullRefresh"
            assert request.url.params["ReplaceAllMetadata"] == "false"
            return httpx.Response(204)
        if request.url.path == "/Items":
            return httpx.Response(200, json={"Items": [{"Id": "1", "MediaStreams": []}, {"Id": "2", "MediaStreams": []}]})
        if request.url.path.startswith("/videos/"):
            assert request.headers["Range"] == "bytes=0-4095"
            return httpx.Response(206, content=video_data)
        raise AssertionError(request.url.path)
    settings = _settings().model_copy(update={"media_library_path": tmp_path})
    result = await EmbyClient(settings, transport=httpx.MockTransport(handler)).refresh_stream_info("STRM/movie.strm", "Movie")
    assert result["ok"] == bool(video_data)
    assert requests[:4] == [("GET", "/Items"), ("POST", "/Items/1/Refresh"), ("POST", "/Items/2/Refresh"), ("GET", "/Items")]
    assert all("other" not in path for _, path in requests)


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
async def test_incremental_update_maps_generated_paths_to_emby_mounts():
    posted: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Library/PhysicalPaths":
            return httpx.Response(200, json=[
                "/media/STRM/电影/中国",
                "/media/STRM/豆瓣热门电影",
            ])
        if request.url.path == "/Library/Media/Updated":
            posted.append(json.loads(request.content))
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.url}")

    result = await EmbyClient(
        _settings(), transport=httpx.MockTransport(handler)
    ).notify_media_updated([
        "STRM/电影/中国/测试电影 (2026)",
        "STRM/豆瓣热门电影",
    ])

    assert result == {
        "ok": True,
        "updated": 2,
        "message": "incremental update notified",
    }
    assert posted == [{
        "Updates": [
            {
                "Path": "/media/STRM/电影/中国/测试电影 (2026)",
                "UpdateType": "Modified",
            },
            {
                "Path": "/media/STRM/豆瓣热门电影",
                "UpdateType": "Modified",
            },
        ]
    }]


@pytest.mark.asyncio
async def test_incremental_tv_update_recursively_refreshes_only_changed_series():
    posted: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Library/PhysicalPaths":
            return httpx.Response(200, json=["/media/STRM/电视剧/韩国"])
        if request.url.path == "/Library/Media/Updated":
            return httpx.Response(204)
        if request.url.path == "/Items":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "changed-series",
                            "Path": "/media/STRM/电视剧/韩国/测试剧 (2026)",
                        },
                        {
                            "Id": "other-series",
                            "Path": "/media/STRM/电视剧/韩国/其他剧 (2026)",
                        },
                    ]
                },
            )
        if request.url.path == "/Items/changed-series/Refresh":
            posted.append(request.url)
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.url}")

    result = await EmbyClient(
        _settings(), transport=httpx.MockTransport(handler)
    ).notify_media_updated(["STRM/电视剧/韩国/测试剧 (2026)"])

    assert result["series_refreshed"] == 1
    assert len(posted) == 1
    assert posted[0].params["Recursive"] == "true"
    assert posted[0].params["ImageRefreshMode"] == "FullRefresh"


@pytest.mark.asyncio
async def test_missing_local_metadata_refreshes_only_items_with_local_content(tmp_path):
    movie_folder = tmp_path / "STRM" / "电影" / "中国" / "测试电影 (2026)"
    movie_folder.mkdir(parents=True)
    (movie_folder / "测试电影.2026.strm").write_text("http://example.test/play")
    (movie_folder / "poster.jpg").write_bytes(b"poster")
    (movie_folder / "movie.nfo").write_text(
        "<movie><plot>中文简介</plot></movie>",
        encoding="utf-8",
    )
    posted: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Items":
            return httpx.Response(
                200,
                json={
                    "Items": [
                        {
                            "Id": "missing-local",
                            "Type": "Movie",
                            "Path": (
                                "/media/STRM/电影/中国/测试电影 (2026)/"
                                "测试电影.2026.strm"
                            ),
                            "Overview": "",
                            "ImageTags": {},
                        },
                        {
                            "Id": "no-local-files",
                            "Type": "Movie",
                            "Path": "/media/STRM/电影/中国/不存在/不存在.strm",
                            "Overview": "",
                            "ImageTags": {},
                        },
                    ]
                },
            )
        if request.url.path == "/Items/missing-local/Refresh":
            posted.append(request.url.path)
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.url}")

    settings = _settings().model_copy(update={"media_library_path": tmp_path})
    result = await EmbyClient(
        settings, transport=httpx.MockTransport(handler)
    ).refresh_missing_local_metadata(concurrency=2)

    assert result == {
        "ok": True,
        "candidates": 1,
        "updated": 1,
        "failed": 0,
        "message": "local metadata refresh completed",
    }
    assert posted == ["/Items/missing-local/Refresh"]


@pytest.mark.asyncio
async def test_libraries_are_kept_in_product_order_for_each_user():
    posted: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ScheduledTasks":
            return httpx.Response(200, json=[])
        if request.url.path == "/Library/VirtualFolders":
            return httpx.Response(200, json=[
                {"Name": "豆瓣热门剧集", "ItemId": "hot-tv"},
                {"Name": "豆瓣热门电影", "ItemId": "hot-movie"},
                {"Name": "豆瓣电影Top250", "ItemId": "top250"},
                {"Name": "电影", "ItemId": "movies"},
                {"Name": "电视剧", "ItemId": "shows"},
                {"Name": "动漫", "ItemId": "anime"},
                {"Name": "纪录片", "ItemId": "docs"},
                {"Name": "短剧", "ItemId": "shorts"},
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
                    {"Id": "shorts"},
                    {"Id": "shows"},
                    {"Id": "hot-movie"},
                    {"Id": "top250"},
                    {"Id": "docs"},
                    {"Id": "anime"},
                    {"Id": "other"},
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
        "hot-movie",
        "hot-tv",
        "top250",
        "movies",
        "shows",
        "anime",
        "docs",
        "shorts",
        "other",
    ]


@pytest.mark.asyncio
async def test_library_order_is_skipped_while_scan_is_running():
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/ScheduledTasks":
            return httpx.Response(200, json=[{
                "Key": "RefreshLibrary",
                "State": "Running",
            }])
        raise AssertionError("library views must not be read while a scan is running")

    result = await EmbyClient(
        _settings(), transport=httpx.MockTransport(handler)
    ).order_featured_libraries()

    assert result == {
        "ok": True,
        "ready": False,
        "message": "library scan is running",
    }
    assert requests == ["/ScheduledTasks"]


@pytest.mark.asyncio
async def test_featured_libraries_are_excluded_from_global_search():
    posted: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/Library/VirtualFolders":
            return httpx.Response(
                200,
                json=[
                    {
                        "Name": "电视剧",
                        "Guid": "regular-guid",
                        "LibraryOptions": {"ExcludeFromSearch": False},
                    },
                    {
                        "Name": "豆瓣热门剧集",
                        "Guid": "featured-guid",
                        "LibraryOptions": {"ExcludeFromSearch": False},
                    },
                ],
            )
        if request.url.path == "/Library/VirtualFolders/LibraryOptions":
            posted.append(json.loads(request.content))
            return httpx.Response(204)
        raise AssertionError(f"unexpected request: {request.url}")

    result = await EmbyClient(
        _settings(), transport=httpx.MockTransport(handler)
    ).exclude_featured_libraries_from_search()

    assert result == {
        "ok": True,
        "updated": 1,
        "message": "featured search visibility synchronized",
    }
    assert posted == [
        {
            "Id": "featured-guid",
            "LibraryOptions": {"ExcludeFromSearch": True},
        }
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("library_name", ["电影", "电视剧"])
async def test_region_paths_replace_parent_without_triggering_each_change(
    tmp_path,
    library_name,
):
    media = tmp_path / "STRM" / library_name / "中国" / "测试条目"
    media.mkdir(parents=True)
    (media / "测试条目.strm").write_text("http://example.test/play")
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
                        "Name": library_name,
                        "Locations": [f"/media/STRM/{library_name}"],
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
