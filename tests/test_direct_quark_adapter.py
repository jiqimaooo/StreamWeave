from __future__ import annotations

import asyncio

import httpx
import pytest

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.config.settings import get_settings


def test_anonymous_share_inspector_does_not_send_cookie():
    settings = get_settings().model_copy(update={"quark_cookie": "personal-secret"})
    seen_cookie = None

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal seen_cookie
        seen_cookie = request.headers.get("cookie")
        return httpx.Response(200, json={"code": 0, "data": {"stoken": "st"}})

    adapter = DirectQuarkAdapter(
        settings,
        transport=httpx.MockTransport(handler),
        authenticated=False,
    )
    asyncio.run(adapter.list_share_video_files(Source(share_url="https://pan.quark.cn/s/abc")))
    assert seen_cookie is None


@pytest.mark.asyncio
async def test_direct_quark_transfer_and_playback_contract():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        path = request.url.path
        if path.endswith("/share/sharepage/token"):
            payload = {"code": 0, "data": {"stoken": "share-token"}}
        elif path.endswith("/share/sharepage/detail"):
            payload = {
                "code": 0,
                "data": {
                    "list": [
                        {
                            "fid": "share-file-1",
                            "share_fid_token": "file-token",
                            "file_name": "Example.2026.mkv",
                            "size": 123,
                        }
                    ]
                },
            }
        elif path.endswith("/file/info/path_list"):
            payload = {"code": 0, "data": [{"fid": "target-folder"}]}
        elif path.endswith("/share/sharepage/save"):
            payload = {"code": 0, "data": {"task_id": "task-1"}}
        elif path.endswith("/task"):
            payload = {
                "code": 0,
                "data": {"status": 2, "save_as": {"save_as_top_fids": ["personal-1"]}},
            }
        elif path.endswith("/file/download"):
            payload = {
                "code": 0,
                "data": [
                    {
                        "file_name": "Example.2026.mkv",
                        "size": 123,
                        "download_url": "https://download.example/video?expires=1",
                    }
                ],
            }
            return httpx.Response(
                200,
                json=payload,
                headers={"Set-Cookie": "__puus=fresh-download-session; Path=/"},
            )
        else:
            return httpx.Response(404, json={"code": 404, "message": path})
        return httpx.Response(200, json=payload)

    settings = get_settings().model_copy()
    settings.quark_cookie = "__uid=account-user; __puus=stale-session"
    settings.quark_min_video_size_mb = 0
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    source = Source(
        share_url="https://pan.quark.cn/s/share-id",
        share_file_id="share-file-1",
        filename="Example.2026.mkv",
    )

    checked = await adapter.check_share_file(None, source)
    assert checked.available is True
    transfer = await adapter.transfer(None, source, "/StreamWeaveCache/Movies")
    assert transfer.status == "pending"
    status = await adapter.get_transfer_status(None, transfer.transfer_id)
    assert status.status == "success"
    assert status.target_file_id == "personal-1"
    play = await adapter.get_playback_url(None, "personal-1")
    assert play.url.startswith("https://download.example/")
    assert "__uid=account-user" in play.headers["Cookie"]
    assert "__puus=fresh-download-session" in play.headers["Cookie"]
    assert "stale-session" not in play.headers["Cookie"]
    assert "/1/clouddrive/share/sharepage/save" in seen
    assert "/1/clouddrive/file/download" in seen


@pytest.mark.asyncio
async def test_direct_quark_recursively_lists_only_video_files():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/share/sharepage/token"):
            payload = {"code": 0, "data": {"stoken": "share-token"}}
        elif request.url.path.endswith("/share/sharepage/detail"):
            parent = request.url.params["pdir_fid"]
            rows = {
                "0": [
                    {"fid": "season", "file_name": "Season 1", "dir": True},
                    {"fid": "note", "file_name": "README.txt", "dir": False},
                ],
                "season": [
                    {
                        "fid": "episode",
                        "file_name": "Example.S01E01.mkv",
                        "dir": False,
                        "size": 456,
                        "share_fid_token": "episode-token",
                    }
                ],
            }[parent]
            payload = {
                "code": 0,
                "data": {"list": rows},
                "metadata": {"_total": len(rows)},
            }
        else:
            return httpx.Response(404)
        return httpx.Response(200, json=payload)

    settings = get_settings().model_copy()
    settings.quark_cookie = "test-cookie"
    settings.quark_min_video_size_mb = 0
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    videos = await adapter.list_share_video_files(
        Source(share_url="https://pan.quark.cn/s/share-id")
    )

    assert videos == [
        {
            "fid": "episode",
            "parent_id": "season",
            "_parent_id": "season",
            "share_fid_token": "episode-token",
            "file_name": "Example.S01E01.mkv",
            "relative_path": "Season 1/Example.S01E01.mkv",
            "size": 456,
        }
    ]


def test_video_quality_score_prefers_4k_then_hdr_then_size():
    score = DirectQuarkAdapter.video_quality_score
    assert score({"file_name": "Movie.2160p.mkv", "size": 100}) > score(
        {"file_name": "Movie.1080p.mkv", "size": 1000}
    )
    assert score({"file_name": "Movie.4K.HDR.mkv", "size": 100}) > score(
        {"file_name": "Movie.4K.mkv", "size": 1000}
    )
