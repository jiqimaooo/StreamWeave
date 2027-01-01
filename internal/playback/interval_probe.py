"""Time-window diagnosis through a private, byte-limited seekable HTTP bridge."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import json
import math
import re
import secrets
import tempfile

import httpx

from internal.playback.health import _packet_gap_count, _video_points, _read_range

MAX_INTERVAL_SECONDS = 120
MAX_INTERVAL_BYTES = 512 * 1024 * 1024
INTERVAL_TIMEOUT_SECONDS = 180
BLOCK_BYTES = 1024 * 1024


def validate_interval(start: float | None, end: float | None) -> tuple[float, float]:
    if start is None or end is None or not math.isfinite(start) or not math.isfinite(end):
        raise ValueError("请提供有效的起止秒数")
    if start < 0 or end <= start or end - start > MAX_INTERVAL_SECONDS:
        raise ValueError("检查区间必须从非负时间开始，且长度在 0 到 120 秒之间")
    return start, end


async def _finish_cleanup(operation):
    """Finish closing local resources even if shutdown cancels their owner twice."""
    task = asyncio.create_task(operation)
    interrupted = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            interrupted = True
    result = task.result()
    if interrupted:
        raise asyncio.CancelledError
    return result


_SAFE_RANGE_ERRORS = {
    "网盘播放地址不支持安全的分段探测",
    "网盘返回的视频探测区间与请求不一致",
    "读取到的视频片段不完整",
}


def _safe_read_error(error):
    # Exception strings from HTTP clients can contain signed URLs or headers.
    if isinstance(error, RuntimeError) and str(error) in _SAFE_RANGE_ERRORS:
        return str(error)
    if isinstance(error, httpx.TimeoutException):
        return "网盘分段请求超时，未完成探测"
    if isinstance(error, httpx.HTTPStatusError):
        return f"网盘分段请求失败（HTTP {error.response.status_code}），未完成探测"
    if isinstance(error, httpx.ProtocolError):
        return "网盘分段响应协议异常，未完成探测"
    if isinstance(error, httpx.NetworkError):
        return "网盘分段网络连接异常，未完成探测"
    return "网盘区间读取失败，未完成探测"


def _safe_float(value) -> float | None:
    if value is None:
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _safe_int(value, default: int = 0) -> int:
    if value is None:
        return default
    text = str(value).strip()
    if not text or text.upper() == "N/A":
        return default
    try:
        return int(text)
    except ValueError:
        try:
            return int(float(text))
        except ValueError:
            return default


def _parse_ffmpeg_out_time(values: dict[str, str]) -> float:
    us = _safe_int(values.get("out_time_us"), -1)
    if us >= 0:
        return us / 1_000_000
    ms = _safe_int(values.get("out_time_ms"), -1)
    if ms >= 0:
        return ms / 1_000_000
    raw = str(values.get("out_time") or "").strip()
    match = re.fullmatch(r"(\d+):(\d+):(\d+(?:\.\d+)?)", raw)
    if match:
        hours, minutes, seconds = int(match.group(1)), int(match.group(2)), float(match.group(3))
        return hours * 3600 + minutes * 60 + seconds
    return 0.0


class ProbeBridge:
    """Only the random local URL reaches ffmpeg; provider headers stay in memory."""
    def __init__(self, client, url, headers, size, *, limit=MAX_INTERVAL_BYTES, prefix_bytes: int = 0):
        self.client, self.url, self.headers = client, url, headers
        self.prefix_bytes = max(0, int(prefix_bytes or 0))
        self.size = max(0, int(size) - self.prefix_bytes)
        self.limit, self.downloaded = limit, 0
        self.error = None
        self.path = "/" + secrets.token_urlsafe(32)
        self.blocks = {}
        self.cache = tempfile.TemporaryFile()
        self.lock = asyncio.Lock()
        self.connections = set()

    async def block(self, number):
        async with self.lock:
            start = number * BLOCK_BYTES
            count = min(BLOCK_BYTES, self.size - start)
            if number not in self.blocks:
                if self.downloaded + count > self.limit:
                    limit_mib = max(1, round(self.limit / (1024 * 1024)))
                    self.error = f"已达到 {limit_mib} MiB 探测流量上限，区间未完整检查"
                    raise RuntimeError(self.error)
                # Reserve before I/O: failed and concurrent requests cannot evade the cap.
                offset = self.downloaded
                self.downloaded += count
                physical_start = start + self.prefix_bytes
                physical_end = physical_start + count - 1
                data = None
                for attempt in range(2):
                    try:
                        data = await _read_range(
                            self.client,
                            self.url,
                            self.headers,
                            physical_start,
                            physical_end,
                        )
                        break
                    except (httpx.TimeoutException, httpx.NetworkError, httpx.ProtocolError):
                        if attempt >= 1:
                            raise
                        await asyncio.sleep(0.3)
                assert data is not None
                self.cache.seek(offset)
                self.cache.write(data)
                self.blocks[number] = offset
            self.cache.seek(self.blocks[number])
            return self.cache.read(count)

    async def handle(self, reader, writer):
        task = asyncio.current_task()
        self.connections.add(task)
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 5)
            lines = raw.decode("ascii").split("\r\n")
            method, path, _ = lines[0].split(" ", 2)
            if path != self.path or method not in {"GET", "HEAD"}:
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return
            headers = dict(line.lower().split(":", 1) for line in lines[1:] if ":" in line)
            range_value = headers.get("range", "").strip()
            start, end = 0, self.size - 1
            if range_value:
                match = re.fullmatch(r"bytes=(\d+)-(\d*)", range_value)
                if not match:
                    raise ValueError("unsupported range")
                start = int(match[1])
                end = min(end, int(match[2])) if match[2] else end
            if not 0 <= start <= end < self.size:
                writer.write(b"HTTP/1.1 416 Range Not Satisfiable\r\nContent-Length: 0\r\n\r\n")
                await writer.drain()
                return
            status = "206 Partial Content" if range_value else "200 OK"
            reply = f"HTTP/1.1 {status}\r\nAccept-Ranges: bytes\r\nContent-Length: {end-start+1}\r\nConnection: close\r\n"
            if range_value:
                reply += f"Content-Range: bytes {start}-{end}/{self.size}\r\n"
            writer.write((reply + "\r\n").encode())
            await writer.drain()
            if method == "HEAD":
                return
            while start <= end:
                # Read EOF alone can be a legitimate HTTP half-close: the peer
                # may still consume the response. Only stop on a closed/reset
                # transport, not merely reader.at_eof().
                if writer.is_closing() or reader.exception() is not None:
                    return
                data = await self.block(start // BLOCK_BYTES)
                offset = start % BLOCK_BYTES
                chunk = data[offset:min(len(data), offset + end - start + 1)]
                writer.write(chunk)
                await writer.drain()
                start += len(chunk)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass  # ffmpeg closes a range connection when it seeks.
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A failed upstream read-ahead request from an abandoned seek must
            # not poison the next, successfully completed range connection.
            transport = getattr(writer, "transport", None)
            peer_closed = writer.is_closing() or (transport is not None and transport.is_closing())
            if not peer_closed and reader.exception() is None:
                self.error = self.error or _safe_read_error(exc)
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            self.connections.discard(task)

    @asynccontextmanager
    async def serve(self):
        server = await asyncio.start_server(self.handle, "127.0.0.1", 0, limit=8192)
        try:
            yield f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}{self.path}"
        finally:
            async def close_bridge():
                server.close()
                try:
                    # Cancel active handler tasks BEFORE wait_closed() to prevent
                    # Python 3.12+ wait_closed() from deadlocking on active connections.
                    connections = list(self.connections)
                    for task in connections:
                        task.cancel()
                    if connections:
                        await asyncio.gather(*connections, return_exceptions=True)
                    await server.wait_closed()
                finally:
                    self.cache.close()
            await _finish_cleanup(close_bridge())


async def _process(*command):
    process = await asyncio.create_subprocess_exec(
        "nice", "-n", "10", *command,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    async def bounded_read(stream):
        output = bytearray()
        while chunk := await stream.read(65536):
            if len(output) + len(chunk) > 16 * 1024 * 1024:
                raise RuntimeError("探测输出过多，已停止本次检查")
            output.extend(chunk)
        return bytes(output)
    readers = [asyncio.create_task(bounded_read(process.stdout)), asyncio.create_task(bounded_read(process.stderr))]
    try:
        stdout, stderr = await asyncio.gather(*readers)
        await process.wait()
        return process.returncode, stdout, stderr
    finally:
        async def close_process():
            if process.returncode is None:
                process.kill()
            await process.wait()
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
        await _finish_cleanup(close_process())


def assess_interval(packets, start, end, *, decoded_frames, decoded_seconds, decode_error):
    selected = [
        row
        for row in packets
        if (pts := _safe_float(row.get("pts_time"))) is not None
        and start <= pts <= end
    ]
    points = _video_points(selected)
    gaps, max_gap = _packet_gap_count(selected)
    dts = []
    for row in selected:
        value = _safe_float(row.get("dts_time"))
        if value is not None:
            dts.append(value)
    backwards = sum(right <= left for left, right in zip(dts, dts[1:]))
    complete = bool(points) and points[0] <= start + .25 and points[-1] >= end - .25
    complete = complete and decoded_frames > 0 and decoded_seconds >= end - start - .5
    reasons = []
    if gaps:
        reasons.append("timestamp_gap")
    if backwards:
        reasons.append("non_monotonic_dts")
    if decode_error:
        reasons.append("decode_error")
    return {
        "status": "warning" if reasons else "healthy" if complete else "unknown",
        "summary": "指定区间检测到视频异常" if reasons else "指定区间时间戳与视频解码未发现明显异常" if complete else "未完整覆盖指定区间，无法判断该区间是否正常",
        "reasons": reasons,
        "coverage": {"first_video_pts": points[0] if points else None,
                     "last_video_pts": points[-1] if points else None, "complete": complete},
        "decoded_frames": decoded_frames,
        "timestamp_gap_count": gaps,
        "largest_timestamp_gap_seconds": max_gap,
        "non_monotonic_dts_count": backwards,
    }


async def probe_personal_interval(adapter, personal, media_file, start, end, *, prefix_bytes: int = 0):
    start, end = validate_interval(start, end)
    size = int(personal.size or media_file.file_size or 0)
    if size <= max(0, int(prefix_bytes or 0)):
        raise RuntimeError("文件大小未知，无法执行有流量上限的区间检查")
    play = await adapter.get_playback_url(None, personal.file_id)
    async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
        bridge = ProbeBridge(client, play.url, play.headers, size, prefix_bytes=prefix_bytes)
        base = {"source": "interval_ffmpeg", "requested_range": {"start_seconds": start, "end_seconds": end},
                "sample_limit_bytes": MAX_INTERVAL_BYTES}
        try:
            async with asyncio.timeout(INTERVAL_TIMEOUT_SECONDS), bridge.serve() as url:
                code, output, _ = await _process("ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-read_intervals", f"{start}%{end}", "-show_packets", "-show_entries",
                    "format=duration:packet=pts_time,dts_time,duration_time", "-of", "json", url)
                if code or bridge.error:
                    raise RuntimeError(bridge.error or "视频时间戳读取失败")
                packet_data = json.loads(output)
                code, progress, stderr = await _process("ffmpeg", "-nostdin", "-v", "error", "-threads", "1",
                    "-ss", str(start), "-i", url, "-t", str(end-start), "-map", "0:v:0", "-an", "-sn",
                    "-threads", "1", "-fps_mode", "passthrough", "-progress", "pipe:1", "-f", "null", "-")
                if bridge.error:
                    raise RuntimeError(bridge.error)
                values = dict(line.split("=", 1) for line in progress.decode().splitlines() if "=" in line)
                result = assess_interval(packet_data.get("packets", []), start, end,
                    decoded_frames=_safe_int(values.get("frame"), 0),
                    decoded_seconds=_parse_ffmpeg_out_time(values),
                    decode_error=bool(code or stderr.strip()))
                return {**base, **result, "sampled_bytes": bridge.downloaded}
        except (TimeoutError, RuntimeError, OSError, ValueError) as exc:
            return {**base, "status": "unknown", "summary": "区间检查超时，未能完成" if isinstance(exc, TimeoutError) else str(exc),
                    "reasons": ["incomplete_probe"], "coverage": {"complete": False}, "sampled_bytes": bridge.downloaded}
