from __future__ import annotations

import asyncio
import httpx
import pytest

from internal.playback.interval_probe import ProbeBridge, assess_interval, validate_interval


@pytest.mark.parametrize("start,end", [(-1, 10), (10, 10), (0, 121), (float('nan'), 2), (0, float('inf')), (None, 10)])
def test_invalid_interval_rejected(start, end):
    with pytest.raises(ValueError):
        validate_interval(start, end)


def packets(start=360, end=480):
    return [{"pts_time": str(i/25), "dts_time": str(i/25)} for i in range(start*25, end*25)]


def test_assessment_requires_timestamp_and_decoded_coverage():
    result = assess_interval(packets(), 360, 480, decoded_frames=3000, decoded_seconds=120, decode_error=False)
    assert result["status"] == "healthy"
    incomplete = assess_interval(packets(end=370), 360, 480, decoded_frames=250, decoded_seconds=10, decode_error=False)
    assert incomplete["status"] == "unknown"
    assert not incomplete["coverage"]["complete"]


def test_assessment_does_not_hide_video_gaps_or_backwards_dts():
    rows = packets()
    del rows[25:50]
    rows[2]["dts_time"] = rows[1]["dts_time"]
    result = assess_interval(rows, 360, 480, decoded_frames=2975, decoded_seconds=120, decode_error=False)
    assert result["status"] == "warning"
    assert result["timestamp_gap_count"] == 1
    assert result["non_monotonic_dts_count"] == 1


async def test_bridge_keeps_provider_headers_private_and_reuses_downloaded_blocks():
    calls = []
    def upstream(request):
        calls.append(request)
        assert request.headers["authorization"] == "private-credential"
        assert request.headers["range"] == "bytes=0-9"
        return httpx.Response(206, headers={"Content-Range": "bytes 0-9/10"}, content=b"0123456789")
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        bridge = ProbeBridge(provider, "https://provider.invalid/private", {"Authorization": "private-credential"}, 10, limit=10)
        async with bridge.serve() as url, httpx.AsyncClient() as client:
            response = await client.get(url, headers={"Range": "bytes=2-4"})
            assert response.status_code == 206 and response.content == b"234"
            response = await client.get(url, headers={"Range": "bytes=7-9"})
            assert response.content == b"789"
            assert "private-credential" not in str(response.headers)
            assert (await client.get(url + "bad")).status_code == 404
        assert bridge.downloaded == 10
        assert len(calls) == 1


async def test_bridge_budget_stops_reads_before_request():
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: pytest.fail("must not fetch"))) as provider:
        bridge = ProbeBridge(provider, "https://provider.invalid", {}, 10, limit=9)
        try:
            with pytest.raises(RuntimeError, match="流量上限"):
                await bridge.block(0)
            assert bridge.downloaded == 0
        finally:
            bridge.cache.close()


async def test_range_validation_precedes_media_lookup(client, auth_headers):
    response = await client.post('/api/v1/catalog/files/missing/health-check?mode=range&start_seconds=0&end_seconds=121', headers=auth_headers)
    assert response.status_code == 422


async def test_repeated_cancellation_cannot_interrupt_probe_resource_cleanup():
    from internal.playback.interval_probe import _finish_cleanup
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    async def cleanup():
        started.set()
        await release.wait()
        closed.set()
    task = asyncio.create_task(_finish_cleanup(cleanup()))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and not closed.is_set()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert closed.is_set()


async def test_keyframe_preroll_does_not_prove_missing_start_of_requested_window():
    rows = packets(start=359, end=360) + packets(start=361, end=480)
    result = assess_interval(rows, 360, 480, decoded_frames=3000, decoded_seconds=120, decode_error=False)
    assert result['status'] == 'unknown'
    assert not result['coverage']['complete']


async def test_abandoned_seek_read_ahead_error_does_not_poison_next_range():
    from internal.playback.interval_probe import BLOCK_BYTES
    size = 3 * BLOCK_BYTES + 19
    old_read_started, release_old_read = asyncio.Event(), asyncio.Event()

    async def upstream(request):
        start, end = map(int, request.headers["range"][6:].split("-"))
        if start == BLOCK_BYTES:
            old_read_started.set()
            await release_old_read.wait()
            raise httpx.ReadTimeout("synthetic failed read-ahead from a closed seek")
        return httpx.Response(206, headers={"Content-Range": f"bytes {start}-{end}/{size}"},
                              content=b"x" * (end - start + 1))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        bridge = ProbeBridge(provider, "https://synthetic.invalid", {}, size)
        async with bridge.serve() as url, httpx.AsyncClient() as client:
            async with client.stream("GET", url, headers={"Range": "bytes=0-"}) as response:
                async for _ in response.aiter_bytes():
                    break
                await asyncio.wait_for(old_read_started.wait(), 2)
            # Closing with an unread response resets this abandoned connection.
            await asyncio.sleep(.02)
            next_seek = asyncio.create_task(client.get(url, headers={"Range": f"bytes={size-10}-"}))
            release_old_read.set()
            response = await next_seek
            assert response.status_code == 206 and response.content == b"x" * 10
            assert bridge.error is None


async def test_http_half_close_still_receives_complete_range():
    from urllib.parse import urlsplit
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(
        206, headers={"Content-Range": "bytes 0-9/10"}, content=b"0123456789",
    ))) as provider:
        bridge = ProbeBridge(provider, "https://synthetic.invalid", {}, 10)
        async with bridge.serve() as url:
            address = urlsplit(url)
            reader, writer = await asyncio.open_connection(address.hostname, address.port)
            writer.write(f"GET {address.path} HTTP/1.1\r\nHost: localhost\r\nRange: bytes=0-9\r\n\r\n".encode())
            await writer.drain()
            writer.write_eof()
            response = await asyncio.wait_for(reader.read(), 2)
            assert response.startswith(b"HTTP/1.1 206") and response.endswith(b"0123456789")
            assert bridge.error is None
            writer.close()
            await writer.wait_closed()


@pytest.mark.parametrize("error_kind,expected", [
    ("timeout", "网盘分段请求超时"),
    ("protocol", "网盘分段响应协议异常"),
    ("network", "网盘分段网络连接异常"),
    ("status", "HTTP 403"),
    ("range_mismatch", "网盘返回的视频探测区间与请求不一致"),
    ("unsupported_range", "网盘播放地址不支持安全的分段探测"),
    ("truncated", "读取到的视频片段不完整"),
    ("unsafe_runtime", "网盘区间读取失败"),
])
async def test_active_upstream_failure_is_classified_without_disclosing_credentials(error_kind, expected):
    def upstream(request):
        unsafe_message = str(request.url) + " Authorization: private-header-value"
        if error_kind == "timeout":
            raise httpx.ReadTimeout(unsafe_message, request=request)
        if error_kind == "protocol":
            raise httpx.RemoteProtocolError(unsafe_message, request=request)
        if error_kind == "network":
            raise httpx.ConnectError(unsafe_message, request=request)
        if error_kind == "status":
            raise httpx.HTTPStatusError(unsafe_message, request=request, response=httpx.Response(403))
        if error_kind == "unsupported_range":
            return httpx.Response(200, content=b"0123456789")
        if error_kind == "range_mismatch":
            return httpx.Response(206, headers={"Content-Range": "bytes 1-9/10"}, content=b"123456789")
        if error_kind == "truncated":
            return httpx.Response(206, headers={"Content-Range": "bytes 0-9/10"}, content=b"123")
        raise RuntimeError(unsafe_message)

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as provider:
        bridge = ProbeBridge(provider, "https://provider.invalid/video?token=private-url-value",
                             {"Authorization": "private-header-value"}, 10)
        async with bridge.serve() as url, httpx.AsyncClient() as client:
            with pytest.raises(httpx.RemoteProtocolError):
                await client.get(url, headers={"Range": "bytes=0-9"})
            assert expected in bridge.error
            assert "private-" not in bridge.error and "provider.invalid" not in bridge.error
