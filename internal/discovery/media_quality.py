"""Shared release ranking after media identity and availability checks."""
from __future__ import annotations

import re
from typing import Any


def _resolution(text: str) -> str | None:
    for pattern, label in (
        (r"4320|(?<![a-z0-9])8k(?![a-z0-9])", "4320p / 8K"),
        (r"2160|(?<![a-z0-9])(?:4k|uhd)(?![a-z0-9])", "2160p / 4K"),
        (r"1440", "1440p"),
        (r"1080", "1080p"),
        (r"720", "720p"),
        (r"480", "480p"),
    ):
        if re.search(pattern, text):
            return label
    return None


def _rank(specs: dict[str, Any]) -> tuple[int, int, int, int, int]:
    resolution = {"4320p / 8K": 6, "2160p / 4K": 5, "1440p": 4,
                  "1080p": 3, "720p": 2, "480p": 1}.get(specs["resolution"], 0)
    source = {"REMUX": 4, "原盘": 4, "BluRay": 3, "WEB-DL": 2, "WEBRip": 1}.get(specs["source"], 0)
    hdr = {"Dolby Vision": 3, "HDR10+": 2, "HDR10": 1, "HDR": 1}.get(specs["hdr"], 0)
    audio = 2 if any(tag in specs["audio"] for tag in ("TRUEHD", "DTS-HD", "FLAC")) else int("ATMOS" in specs["audio"])
    return resolution, source, hdr, audio, int(specs["file_size"] or 0)


def parse_specs(filename: str, relative_path: str = "", size: int | None = None) -> dict[str, Any]:
    name = filename.lower()
    # A collection's 4K label must not relabel an explicitly 1080p file.
    parent = relative_path.replace("\\", "/").rsplit("/", 1)[0] if "/" in relative_path.replace("\\", "/") else ""
    text = f"{name} {parent.lower()}"
    resolution = _resolution(name) or _resolution(parent.lower()) or "未知"
    hdr = ("Dolby Vision" if re.search(r"dolby[. _-]?vision|\bdv\b|杜比视界", text)
           else "HDR10+" if "hdr10+" in text else "HDR10" if "hdr10" in text
           else "HDR" if "hdr" in text else "SDR" if "sdr" in text else "未知")
    codec = "H.265/HEVC" if re.search(r"hevc|x265|h[. -]?265", text) else "AV1" if "av1" in text else "H.264" if re.search(r"x264|h[. -]?264|avc", text) else "未知"
    # File-level encoding markers override an original-disc collection label.
    source_text = name if re.search(r"remux|原盘|原碟|bdmv|blu.?ray|bdrip|web[. -]?dl|webrip|x26[45]", name) else text
    source = ("REMUX" if "remux" in source_text
              else "原盘" if re.search(r"原盘|原碟|bdmv", source_text)
              else "BluRay" if re.search(r"blu.?ray|bdrip", source_text)
              else "WEB-DL" if re.search(r"web[. -]?dl", source_text)
              else "WEBRip" if "webrip" in source_text else "未知")
    audio = [label for pattern, label in ((r"atmos", "ATMOS"), (r"ddp", "DDP"),
             (r"dts[. _-]?hd", "DTS-HD"), (r"dts", "DTS"), (r"aac", "AAC"),
             (r"true[. _-]?hd", "TRUEHD"), (r"flac", "FLAC")) if re.search(pattern, text)]
    subtitles = [tag for tag in ("中字", "双语", "简", "繁", "内封") if tag in text]
    specs = {"resolution": resolution, "hdr": hdr, "codec": codec, "source": source,
             "audio": audio, "subtitles": subtitles, "file_size": size, "confidence": "文件名推断"}
    resolution_rank, source_rank, hdr_rank, audio_rank, file_size = _rank(specs)
    specs["sort_score"] = resolution_rank * 1_000_000 + source_rank * 100_000 + hdr_rank * 10_000 + audio_rank * 1000 + min(999, file_size // (1024**3))
    return specs


def video_quality_rank(video: dict[str, Any]) -> tuple[int, int, int, int, int]:
    return _rank(parse_specs(str(video.get("file_name") or video.get("filename") or video.get("name") or ""),
                            str(video.get("relative_path") or ""), video.get("size") or video.get("file_size")))


def is_uhd_original(video: dict[str, Any]) -> bool:
    rank = video_quality_rank(video)
    return rank[0] >= 5 and rank[1] == 4
