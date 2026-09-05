"""Bounded media-health checks for already transferred personal copies."""

from __future__ import annotations

import asyncio
import json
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
    return result if result > 0 else None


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

    status = "warning" if reasons else "healthy"
    if "frame_rate_mismatch" in reasons:
        summary = (
            f"平均帧率 {average:.2f}fps，偏离标称帧率 {real:.2f}fps，"
            "可能出现声音正常但画面间歇停顿"
        )
    elif "duration_mismatch" in reasons:
        summary = "Emby 识别到的音视频时长不一致，建议进一步检查"
    else:
        summary = "未发现明显的帧率或时长异常"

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
    info = await EmbyClient(settings, transport=emby_transport).get_media_info(
        media_file.logical_path,
        item.title,
    )
    detail = assess_emby_media_info(info)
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
    async with client.stream("GET", url, headers=request_headers) as response:
        if response.status_code != 206:
            raise RuntimeError("网盘播放地址不支持安全的分段探测")
        expected = end - start + 1
        payload = bytearray()
        async for chunk in response.aiter_bytes():
            remaining = expected - len(payload)
            if remaining <= 0:
                break
            payload.extend(chunk[:remaining])
        if not payload:
            raise RuntimeError("没有读取到可分析的视频片段")
        return bytes(payload)


async def _run_ffprobe(path: str, *, intervals: str | None = None) -> dict[str, Any]:
    command = [
        "nice",
        "-n",
        "10",
        "ffprobe",
        "-v",
        "error",
    ]
    if intervals:
        command.extend(["-read_intervals", intervals, "-show_packets"])
    command.extend(
        [
            "-show_entries",
            (
                "format=duration:"
                "stream=index,codec_type,codec_name,width,height,r_frame_rate,"
                "avg_frame_rate,duration:packet=pts_time,duration_time"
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
    except TimeoutError:
        process.kill()
        await process.communicate()
        raise RuntimeError("视频深入探测超时") from None
    try:
        payload = json.loads(stdout.decode("utf-8", errors="replace") or "{}")
    except ValueError as exc:
        raise RuntimeError("视频探测结果无法解析") from exc
    if not payload.get("streams") and process.returncode:
        message = stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(message[:160] or "ffprobe 未识别到媒体流")
    return payload


def _packet_gap_count(packets: list[dict[str, Any]]) -> tuple[int, float | None]:
    points = sorted(
        value
        for value in (_float(packet.get("pts_time")) for packet in packets)
        if value is not None
    )
    if len(points) < 3:
        return 0, None
    deltas = [right - left for left, right in zip(points, points[1:]) if right > left]
    normal = [value for value in deltas if value < 0.2]
    median = statistics.median(normal) if normal else None
    threshold = max(0.2, (median or 0.04) * 4)
    # Jumps above five seconds are boundaries between the three sampled
    # windows, not packet discontinuities inside one window.
    gaps = [value for value in deltas if threshold < value <= 5]
    return len(gaps), round(max(gaps), 3) if gaps else None


async def deep_probe_personal_file(
    adapter: QuarkTransferAdapter,
    personal: PersonalFile,
    media_file: MediaFile,
) -> dict[str, Any]:
    """Read at most 24 MiB and run ffprobe on a sparse local sample."""
    size = int(personal.size or media_file.file_size or 0)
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
                    data = await _read_range(client, play.url, play.headers, start, end)
                    target.seek(start)
                    target.write(data)
                    sampled_bytes += len(data)

        header = await _run_ffprobe(sample_path)
        duration = _float((header.get("format") or {}).get("duration"))
        intervals = None
        if duration and duration > 20:
            starts_seconds = (0, duration / 2, max(0, duration - 5))
            intervals = ",".join(f"{value:.3f}%+5" for value in starts_seconds)
        packets = await _run_ffprobe(sample_path, intervals=intervals) if intervals else header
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
        gap_count, max_gap = _packet_gap_count(packets.get("packets") or [])
        reasons = []
        if deviation is not None and deviation >= 2:
            reasons.append("frame_rate_mismatch")
        if gap_count:
            reasons.append("timestamp_gap")
        return {
            "status": "warning" if reasons else "healthy",
            "summary": (
                "抽样检测到帧率或时间戳异常，建议替换片源"
                if reasons
                else "抽样检查未发现明显异常"
            ),
            "source": "bounded_ffprobe",
            "reasons": reasons,
            "sampled_bytes": sampled_bytes,
            "sample_limit_bytes": MAX_SAMPLE_BYTES,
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
