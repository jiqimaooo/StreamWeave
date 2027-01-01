"""Bounded media-health checks for already transferred personal copies."""

from __future__ import annotations

import asyncio
import json
import math
import os
import statistics
import tempfile
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from adapters.quark.base import PersonalFile, QuarkTransferAdapter
from internal.config.settings import Settings
from internal.db.models import MediaFile, MediaItem
from internal.emby.client import EmbyClient

SAMPLE_BYTES = 8 * 1024 * 1024
MAX_SAMPLE_BYTES = 24 * 1024 * 1024
FFPROBE_TIMEOUT_SECONDS = 45


def _float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if math.isfinite(result) and result > 0 else None


def _rate(value: Any) -> float | None:
    text = str(value or "").strip()
    if "/" not in text:
        return _float(text)
    numerator, denominator = text.split("/", 1)
    top = _float(numerator)
    bottom = _float(denominator)
    return top / bottom if top and bottom else None


def assess_emby_media_info(info: dict[str, Any] | None) -> dict[str, Any]:
    """Classify already persisted Emby stream metadata without touching Quark."""
    if not info:
        return {
            "status": "unknown",
            "summary": "Emby 尚未生成可用的视频流信息",
            "reasons": [],
            "source": "emby",
        }

    streams = info.get("MediaStreams") or info.get("media_streams") or []
    if not streams:
        for source in info.get("MediaSources") or info.get("media_sources") or []:
            streams = source.get("MediaStreams") or source.get("media_streams") or []
            if streams:
                break
    if not streams:
        # STRM entries are only probed by Emby after server-side playback; an
        # empty stream list means "not probed yet", not "video track missing".
        return {
            "status": "unknown",
            "summary": "Emby 尚未探测该文件的媒体流（STRM 未经服务端播放时属正常现象）",
            "reasons": [],
            "source": "emby",
        }
    video = next(
        (row for row in streams if str(row.get("Type") or row.get("type")).lower() == "video"),
        None,
    )
    audio = next(
        (row for row in streams if str(row.get("Type") or row.get("type")).lower() == "audio"),
        None,
    )
    if not video:
        return {
            "status": "warning",
            "summary": "Emby 未识别到视频轨道",
            "reasons": ["missing_video_stream"],
            "source": "emby",
        }

    average = _float(video.get("AverageFrameRate") or video.get("average_frame_rate"))
    real = _float(video.get("RealFrameRate") or video.get("real_frame_rate"))
    reasons: list[str] = []
    deviation_percent = None
    if average and real:
        deviation_percent = abs(average - real) * 100 / real
        if deviation_percent >= 2:
            reasons.append("frame_rate_mismatch")

    item_ticks = _float(info.get("RunTimeTicks") or info.get("run_time_ticks"))
    source_ticks = None
    sources = info.get("MediaSources") or info.get("media_sources") or []
    if sources:
        source_ticks = _float(sources[0].get("RunTimeTicks"))
    duration_deviation_percent = None
    if item_ticks and source_ticks:
        duration_deviation_percent = abs(item_ticks - source_ticks) * 100 / item_ticks
        if duration_deviation_percent >= 1:
            reasons.append("duration_mismatch")

    enough_metadata = bool((average and real) or (item_ticks and source_ticks))
    status = "warning" if reasons else "healthy" if enough_metadata else "unknown"
    if "frame_rate_mismatch" in reasons:
        summary = (
            f"平均帧率 {average:.2f}fps，偏离标称帧率 {real:.2f}fps，"
            "可能出现声音正常但画面间歇停顿"
        )
    elif "duration_mismatch" in reasons:
        summary = "Emby 识别到的音视频时长不一致，建议进一步检查"
    elif enough_metadata:
        summary = "未发现明显的帧率或时长异常（仅元数据检查）"
    else:
        summary = "视频元数据不足，无法判断帧率或时长是否异常"

    return {
        "status": status,
        "summary": summary,
        "reasons": reasons,
        "source": "emby",
        "video": {
            "codec": video.get("Codec") or video.get("codec"),
            "width": video.get("Width") or video.get("width"),
            "height": video.get("Height") or video.get("height"),
            "average_frame_rate": average,
            "real_frame_rate": real,
            "frame_rate_deviation_percent": (
                round(deviation_percent, 2) if deviation_percent is not None else None
            ),
            "bit_rate": video.get("BitRate") or video.get("bit_rate"),
        },
        "audio": {
            "codec": (audio.get("Codec") or audio.get("codec")) if audio else None,
        },
        "duration_deviation_percent": (
            round(duration_deviation_percent, 2)
            if duration_deviation_percent is not None
            else None
        ),
    }


async def refresh_passive_health(
    session: AsyncSession,
    settings: Settings,
    media_file_id: str,
    *,
    emby_transport=None,
) -> dict[str, Any]:
    row = (
        await session.execute(
            select(MediaFile, MediaItem)
            .join(MediaItem, MediaFile.media_item_id == MediaItem.id)
            .where(MediaFile.id == media_file_id)
        )
    ).one_or_none()
    if row is None:
        raise ValueError("媒体文件不存在")
    media_file, item = row
    logical_path, title = media_file.logical_path, item.title
    await session.commit()
    info = await EmbyClient(settings, transport=emby_transport).get_media_info(
        logical_path, title,
    )
    detail = assess_emby_media_info(info)
    if detail.get("status") == "unknown" and media_file.health_status in {
        "healthy",
        "warning",
        "error",
        "unhealthy",
    }:
        try:
            existing_detail = json.loads(media_file.health_detail or "{}")
        except (TypeError, ValueError):
            existing_detail = {}
        if isinstance(existing_detail, dict) and existing_detail.get("source") in {
            "bounded_ffprobe",
            "interval_ffmpeg",
        }:
            return existing_detail
    media_file.health_status = str(detail["status"])
    media_file.health_detail = json.dumps(
        detail, ensure_ascii=False, separators=(",", ":")
    )
    from datetime import datetime, timezone

    media_file.health_checked_at = datetime.now(timezone.utc)
    await session.flush()
    return detail


async def _read_range(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    start: int,
    end: int,
) -> bytes:
    request_headers = dict(headers)
    request_headers["Range"] = f"bytes={start}-{end}"
    request_headers["Accept-Encoding"] = "identity"
    async with client.stream("GET", url, headers=request_headers) as response:
        if response.status_code != 206:
            raise RuntimeError("网盘播放地址不支持安全的分段探测")
        content_range = response.headers.get("content-range", "")
        if not content_range.startswith(f"bytes {start}-{end}/"):
            raise RuntimeError("网盘返回的视频探测区间与请求不一致")
        expected = end - start + 1
        payload = bytearray()
        async for chunk in response.aiter_bytes():
            remaining = expected - len(payload)
            if remaining <= 0:
                break
            payload.extend(chunk[:remaining])
        if len(payload) != expected:
            raise RuntimeError("读取到的视频片段不完整")
        return bytes(payload)


async def _run_ffprobe(path: str, *, intervals: str | None = None) -> dict[str, Any]:
    command = [
        "nice",
        "-n",
        "10",
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
    ]
    if intervals:
        command.extend(["-read_intervals", intervals, "-show_packets"])
    command.extend(
        [
            "-show_entries",
            (
                "format=duration:"
                "stream=index,codec_type,codec_name,width,height,r_frame_rate,"
                "avg_frame_rate,duration:packet=stream_index,pts_time,dts_time,duration_time"
            ),
            "-of",
            "json",
            path,
        ]
    )
    process = await asyncio.create_subprocess_exec(
        *command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            process.communicate(), timeout=FFPROBE_TIMEOUT_SECONDS
        )
    except (TimeoutError, asyncio.CancelledError) as exc:
        process.kill()
        await process.communicate()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise RuntimeError("视频深入探测超时") from None
    try:
        payload = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
    except ValueError as exc:
        raise RuntimeError("视频探测结果无法解析") from exc
    if not payload.get("streams") and process.returncode:
        message = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(message[:160] or "ffprobe 未识别到媒体流")
    return payload


def _video_points(packets: list[dict[str, Any]], stream_index: int | None = None) -> list[float]:
    points = []
    for packet in packets:
        if stream_index is not None and packet.get("stream_index") != stream_index:
            continue
        try:
            value = float(packet.get("pts_time"))
        except (TypeError, ValueError):
            continue
        if math.isfinite(value):
            points.append(value)
    return sorted(set(points))


def _packet_gap_count(packets: list[dict[str, Any]], stream_index: int | None = None) -> tuple[int, float | None]:
    # One invocation is exactly one seek window. Audio PTS and jumps between
    # independent windows must never conceal video discontinuities.
    points = _video_points(packets, stream_index)
    if len(points) < 3:
        return 0, None
    deltas = [right - left for left, right in zip(points, points[1:])]
    normal = [value for value in deltas if 0 < value < 0.2]
    median = statistics.median(normal) if normal else None
    threshold = max(0.075, (median or 0.04) * 1.75)
    gaps = [value for value in deltas if value > threshold]
    return len(gaps), round(max(gaps), 3) if gaps else None


def _assess_packet_windows(windows: list[dict[str, Any]], stream_index: int) -> dict[str, Any]:
    gap_count = 0
    max_gap = None
    sampled_windows = 0
    for window in windows:
        packets = window.get("packets") or []
        points = _video_points(packets, stream_index)
        if len(points) >= 10 and points[-1] - points[0] >= 0.25:
            sampled_windows += 1
        count, gap = _packet_gap_count(packets, stream_index)
        gap_count += count
        if gap is not None:
            max_gap = max(max_gap or 0, gap)
    return {
        "timestamp_gap_count": gap_count,
        "largest_timestamp_gap_seconds": max_gap,
        "sampled_windows": sampled_windows,
        "requested_windows": len(windows),
        "complete": bool(windows) and sampled_windows == len(windows),
    }


async def deep_probe_personal_file(
    adapter: QuarkTransferAdapter,
    personal: PersonalFile,
    media_file: MediaFile,
    *,
    prefix_bytes: int = 0,
) -> dict[str, Any]:
    """Read bounded samples and run ffprobe, using a seekable local bridge for large VBR files."""
    raw_size = int(personal.size or media_file.file_size or 0)
    prefix = max(0, int(prefix_bytes or 0))
    size = raw_size - prefix
    if size <= 0:
        raise RuntimeError("文件大小未知，无法执行有边界的深入探测")
    play = await adapter.get_playback_url(None, personal.file_id)
    sample_size = min(SAMPLE_BYTES, size)
    starts = sorted(
        {
            0,
            max(0, size // 2 - sample_size // 2),
            max(0, size - sample_size),
        }
    )
    suffix = Path(media_file.filename).suffix[:12] or ".media"
    descriptor, sample_path = tempfile.mkstemp(prefix="streamweave-probe-", suffix=suffix)
    os.close(descriptor)
    sampled_bytes = 0
    try:
        with open(sample_path, "r+b") as target:
            target.truncate(size)
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
                for start in starts:
                    if sampled_bytes >= MAX_SAMPLE_BYTES:
                        break
                    end = min(size - 1, start + sample_size - 1)
                    data = await _read_range(
                        client,
                        play.url,
                        play.headers,
                        start + prefix,
                        end + prefix,
                    )
                    target.seek(start)
                    target.write(data)
                    sampled_bytes += len(data)

        header = await _run_ffprobe(sample_path)
        duration = _float((header.get("format") or {}).get("duration"))
        video = next(
            (
                row
                for row in header.get("streams") or []
                if row.get("codec_type") == "video"
            ),
            None,
        )
        if not video:
            raise RuntimeError("深入探测未识别到视频轨道")
        average = _rate(video.get("avg_frame_rate"))
        real = _rate(video.get("r_frame_rate"))
        deviation = abs(average - real) * 100 / real if average and real else None
        starts_seconds = sorted({0.0, duration / 2, max(0.0, duration - 5)}) if duration and duration > 20 else [0.0]
        windows = []
        for start_second in starts_seconds:
            try:
                windows.append(await _run_ffprobe(sample_path, intervals=f"{start_second:.3f}%+5"))
            except RuntimeError:
                windows.append({"packets": []})
        sample_result = _assess_packet_windows(windows, int(video.get("index", 0)))
        # For large VBR files, the midpoint timestamp can lie outside the static
        # byte-midpoint sparse chunk. Fall back to a byte-capped HTTP bridge so
        # ffprobe seeks directly to the exact container offset for missing windows.
        if not sample_result["complete"] and size > MAX_SAMPLE_BYTES and len(starts_seconds) > 1:
            from internal.playback.interval_probe import ProbeBridge

            video_idx = int(video.get("index", 0))
            bridge_budget = max(MAX_SAMPLE_BYTES, 32 * 1024 * 1024)
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as bridge_client:
                bridge = ProbeBridge(
                    bridge_client,
                    play.url,
                    play.headers,
                    raw_size,
                    limit=bridge_budget,
                    prefix_bytes=prefix,
                )
                async with bridge.serve() as bridge_url:
                    for idx, start_second in enumerate(starts_seconds):
                        existing_pts = _video_points(windows[idx].get("packets") or [], video_idx)
                        if len(existing_pts) >= 10 and existing_pts[-1] - existing_pts[0] >= 0.25:
                            continue
                        try:
                            windows[idx] = await _run_ffprobe(
                                bridge_url, intervals=f"{start_second:.3f}%+5"
                            )
                        except RuntimeError:
                            pass
                sampled_bytes += bridge.downloaded
            sample_result = _assess_packet_windows(windows, video_idx)
        gap_count = sample_result["timestamp_gap_count"]
        max_gap = sample_result["largest_timestamp_gap_seconds"]
        reasons = []
        if deviation is not None and deviation >= 2:
            reasons.append("frame_rate_mismatch")
        if gap_count:
            reasons.append("timestamp_gap")
        return {
            "status": "warning" if reasons else "healthy" if sample_result["complete"] else "unknown",
            "summary": (
                "抽样检测到帧率或时间戳异常，建议替换片源"
                if reasons
                else "视频包抽样检查未发现明显异常" if sample_result["complete"]
                else "部分探测窗口没有足够的视频包，无法判断媒体健康状态"
            ),
            "source": "bounded_ffprobe",
            "reasons": reasons,
            "sampled_bytes": sampled_bytes,
            "sample_limit_bytes": MAX_SAMPLE_BYTES,
            "sampled_windows": sample_result["sampled_windows"],
            "requested_windows": sample_result["requested_windows"],
            "video": {
                "codec": video.get("codec_name"),
                "width": video.get("width"),
                "height": video.get("height"),
                "average_frame_rate": average,
                "real_frame_rate": real,
                "frame_rate_deviation_percent": (
                    round(deviation, 2) if deviation is not None else None
                ),
            },
            "timestamp_gap_count": gap_count,
            "largest_timestamp_gap_seconds": max_gap,
        }
    finally:
        try:
            os.unlink(sample_path)
        except FileNotFoundError:
            pass
