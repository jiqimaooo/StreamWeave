from __future__ import annotations

import asyncio

import httpx
import pytest

from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.media_validation import (
    recoverable_video_prefix_bytes,
    validate_video_header,
)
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


def test_video_header_rejects_image_prefix_before_matroska_header():
    status, reason = validate_video_header(
        "Episode.mkv",
        b"\x89PNG\r\n\x1a\n\x1a\x45\xdf\xa3\x42\x86\x81\x01",
    )
    assert status == "invalid"
    assert "PNG" in reason


def test_png_prefix_immediately_before_matroska_is_recoverable_by_proxy():
    header = b"\x89PNG\r\n\x1a\n\x1a\x45\xdf\xa3\x42\x86\x81\x01"
    assert recoverable_video_prefix_bytes("Episode.mkv", header) == 8
    assert recoverable_video_prefix_bytes("Episode.mp4", header) == 0


def test_video_header_accepts_normal_matroska_header():
    status, reason = validate_video_header(
        "Episode.mkv", b"\x1a\x45\xdf\xa3\x42\x86\x81\x01"
    )
    assert status == "valid"
    assert "Matroska" in reason


def test_video_header_accepts_cross_container_renames_but_rejects_corrupt_data():
    # Anti-censorship shares frequently rename a valid MKV to .mp4 (or vice versa).
    status, reason = validate_video_header(
        "S01E29 4KHDR60FPS.mp4", b"\x1a\x45\xdf\xa3\x42\x86\x81\x01"
    )
    assert status == "valid"
    assert "Matroska" in reason

    status, reason = validate_video_header(
        "Movie.mkv", b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00"
    )
    assert status == "valid"
    assert "ISO-BMFF" in reason

    # Non-video / HTML error payload / image headers must still be rejected.
    status, _ = validate_video_header("S01E29.mp4", b"<html><body>403 Forbidden</body></html>")
    assert status == "invalid"
    status, _ = validate_video_header(
        "S01E29.mp4", b"\x89PNG\r\n\x1a\n\x1a\x45\xdf\xa3\x42\x86\x81\x01"
    )
    assert status == "invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize("retired", [False, True])
async def test_direct_personal_file_probe_reads_only_a_bounded_prefix(retired):
    seen_ranges: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/file/download"):
            assert request.headers.get("content-type") == "application/json"
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "file_name": "Example.mkv",
                            "size": 64,
                            "download_url": "https://download.example/video",
                        }
                    ],
                },
            )
        if request.url.host == "download.example":
            seen_ranges.append(request.headers.get("range"))
            # OSS signs Content-Type too: an API default invalidates CDN GETs.
            if "content-type" in request.headers:
                return httpx.Response(403, content=b"SignatureDoesNotMatch")
            return httpx.Response(
                206,
                content=b"\x1a\x45\xdf\xa3" + b"\x00" * 60,
                headers={
                    "Content-Range": "bytes 0-63/64",
                    "Content-Length": "64",
                    "Content-Type": "video/x-matroska",
                },
            )
        return httpx.Response(404)

    settings = get_settings().model_copy(update={"quark_cookie": "test-cookie"})
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    if retired:
        adapter.retire()
    result = await adapter.validate_personal_file(None, "personal-1", "Example.mkv")
    assert result.status == "valid"
    assert seen_ranges == ["bytes=0-63"]


@pytest.mark.asyncio
async def test_direct_personal_file_probe_marks_png_prefixed_matroska_recoverable():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/file/download"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "file_name": "Example.mkv",
                            "size": 72,
                            "download_url": "https://download.example/video",
                        }
                    ],
                },
            )
        if request.url.host == "download.example":
            return httpx.Response(
                206,
                content=b"\x89PNG\r\n\x1a\n\x1a\x45\xdf\xa3" + b"\x00" * 52,
                headers={"Content-Range": "bytes 0-63/72"},
            )
        return httpx.Response(404)

    settings = get_settings().model_copy(update={"quark_cookie": "test-cookie"})
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    result = await adapter.validate_personal_file(None, "personal-1", "Example.mkv")
    assert result.status == "valid"
    assert result.prefix_bytes == 8


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 404, 410])
async def test_expired_cdn_access_does_not_prove_corrupt_media(monkeypatch, status):
    from unittest.mock import AsyncMock
    from adapters.quark.base import PlaybackURL
    adapter = DirectQuarkAdapter(get_settings().model_copy(update={"quark_cookie": "synthetic-cookie"}),
                                  transport=httpx.MockTransport(lambda request: httpx.Response(status)))
    monkeypatch.setattr(adapter, "get_playback_url", AsyncMock(return_value=PlaybackURL(
        "https://example.invalid/expired-playback", headers={},
    )))
    try:
        validation = await adapter.validate_personal_file(None, "personal-file", "Example.mkv")
        assert validation.status == "unknown"
        assert str(status) in validation.message
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_get_storage_info_prefers_member_endpoint():
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/1/clouddrive/member"):
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "code": 0,
                    "data": {
                        "member_type": "SUPER_VIP",
                        "total_capacity": 6598118342656,
                        "use_capacity": 3606497685875,
                    },
                },
            )
        return httpx.Response(404)

    settings = get_settings().model_copy(update={"quark_cookie": "test-cookie"})
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    try:
        info = await adapter.get_storage_info()
        assert info.total_bytes == 6598118342656
        assert info.used_bytes == 3606497685875
        assert info.free_bytes == 6598118342656 - 3606497685875
        assert info.member_type == "SUPER_VIP"
        assert seen_paths == ["/1/clouddrive/member"]
    finally:
        await adapter.aclose()


@pytest.mark.asyncio
async def test_get_storage_info_falls_back_to_growth_info_when_member_empty():
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/1/clouddrive/member"):
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {}})
        if request.url.path.endswith("/1/clouddrive/capacity/growth/info"):
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "code": 0,
                    "data": {
                        "total_capacity": 1000,
                        "use_capacity": 350,
                    },
                },
            )
        return httpx.Response(404)

    settings = get_settings().model_copy(update={"quark_cookie": "test-cookie"})
    adapter = DirectQuarkAdapter(settings, transport=httpx.MockTransport(handler))
    try:
        info = await adapter.get_storage_info()
        assert info.total_bytes == 1000
        assert info.used_bytes == 350
        assert info.free_bytes == 650
        assert seen_paths == ["/1/clouddrive/member", "/1/clouddrive/capacity/growth/info"]
    finally:
        await adapter.aclose()
