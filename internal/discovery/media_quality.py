"""Shared release ranking after media identity and availability checks."""
from __future__ import annotations

import re
from typing import Any


_DEGRADED_CUT_RE = re.compile(
    r"有删减|删减版|阉割版|枪版|抢先版|"
    r"(?<![a-z0-9])(?:hdcam|camrip|cam|hdts|telesync|ts|hdtc|telecine)(?![a-z0-9])",
    re.I,
)
_DEGRADED_TC_RE = re.compile(
    r"(?<![a-z0-9])tc(?![a-z0-9])",
    re.I,
)
_TC_SUBTITLE_SAFE_RE = re.compile(
    r"(?:(?:chs|cht|sc|gb|big5|简|繁)\s*[&+/_.\-\s]*\s*tc|tc\s*(?:中字|字幕|繁|双语|简))",
    re.I,
)
_VIDEO_EXT_SUFFIX_RE = re.compile(r"\.(?:ts|m2ts|mts|mkv|mp4|avi|mov|wmv|flv|webm|iso)$", re.I)
_FAKE_4K_RESTORE_RE = re.compile(r"4k\s*(?:修复|重制|精修|蓝光修复)", re.I)


def _resolution(text: str) -> str | None:
    # A 1080p encode mastered from a 4K restoration (e.g. "1080P.法版4K修复蓝光") is 1080p, not 2160p.
    cleaned = text
    if (
        re.search(r"(?<!\d)1080(?:p|i)?(?!\d)", text)
        and not re.search(r"(?<!\d)2160(?:p)?(?!\d)", text)
        and _FAKE_4K_RESTORE_RE.search(text)
    ):
        cleaned = _FAKE_4K_RESTORE_RE.sub(" ", text)
    for pattern, label in (
        (
            r"(?<!\d)4320(?:p)?(?!\d)|(?<![a-z0-9])8k(?:(?=\s*(?:60|120)\s*帧)|(?![a-z0-9]))",
            "4320p / 8K",
        ),
        (
            r"(?<!\d)2160(?:p)?(?!\d)|(?<![a-z0-9])(?:4k(?:(?=\s*(?:60|120)\s*帧)|(?![a-z0-9]))|uhd(?![a-z0-9]))",
            "2160p / 4K",
        ),
        (r"(?<!\d)1440(?:p)?(?!\d)", "1440p"),
        (r"(?<!\d)1080(?:p|i)?(?!\d)", "1080p"),
        (r"(?<!\d)720(?:p)?(?!\d)", "720p"),
        (r"(?<!\d)480(?:p)?(?!\d)", "480p"),
    ):
        if re.search(pattern, cleaned):
            return label
    return None


def _rank(specs: dict[str, Any]) -> tuple[int, int, int, int, int]:
    resolution = {"4320p / 8K": 6, "2160p / 4K": 5, "1440p": 4,
                  "1080p": 3, "720p": 2, "480p": 1}.get(specs["resolution"], 0)
    source = {"REMUX": 4, "原盘": 4, "BluRay": 3, "WEB-DL": 2, "WEBRip": 1}.get(specs["source"], 0)
    hdr = {"Dolby Vision": 3, "HDR10+": 2, "HDR10": 1, "HDR": 1}.get(specs["hdr"], 0)
    audio = 2 if any(tag in specs["audio"] for tag in ("TRUEHD", "DTS-HD", "FLAC")) else int("ATMOS" in specs["audio"])
    return resolution, source, hdr, audio, int(specs["file_size"] or 0)


_REENCODE_MARKER_RE = re.compile(
    r"bdrip|web[. _-]?dl|webrip|x26[45]|hdtv|dvdrip",
    re.I,
)
_DISC_ORIGINAL_RE = re.compile(
    r"原盘|原碟|蓝光原盘|4k原盘|uhd原盘|bdmv|(?<![a-z0-9])bd(?:25|50|66|100)(?![a-z0-9])|(?<![a-z0-9])uhd[. _-]?bd(?![a-z0-9])",
    re.I,
)
_BLURAY_RE = re.compile(r"blu[. _-]?ray|bdrip|蓝光", re.I)


def _detect_source(text: str, *, allow_disc: bool = True, is_m2ts: bool = False) -> str | None:
    if allow_disc:
        if "remux" in text:
            return "REMUX"
        if is_m2ts or _DISC_ORIGINAL_RE.search(text):
            return "原盘"
    if _BLURAY_RE.search(text):
        return "BluRay"
    if re.search(r"web[. _-]?dl", text):
        return "WEB-DL"
    if "webrip" in text:
        return "WEBRip"
    return None


def parse_specs(
    filename: str,
    relative_path: str = "",
    size: int | None = None,
    *,
    context: str = "",
) -> dict[str, Any]:
    name = filename.lower()
    # A collection's 4K label must not relabel an explicitly 1080p file.
    normalized_rel = relative_path.replace("\\", "/")
    parent = normalized_rel.rsplit("/", 1)[0] if "/" in normalized_rel else ""
    parent_lower = parent.lower()
    ctx_lower = (context or "").lower()
    text = f"{name} {parent_lower}"
    is_m2ts = name.endswith((".m2ts", ".mts"))
    has_reencode_marker = bool(_REENCODE_MARKER_RE.search(name))

    name_res = _resolution(name)
    parent_res = _resolution(parent_lower)
    resolution = name_res or parent_res
    if not resolution and ctx_lower:
        resolution = _resolution(ctx_lower)

    # File-level encoding markers override an original-disc collection label,
    # but an x265/x264 filename inside a BluRay/蓝光 folder still keeps BluRay.
    source = _detect_source(name, allow_disc=not has_reencode_marker, is_m2ts=is_m2ts)
    if source is None:
        source = _detect_source(
            parent_lower,
            allow_disc=not has_reencode_marker,
            is_m2ts=False,
        )
    if source is None and ctx_lower and not has_reencode_marker:
        # Guard against clickbait posts labeling a small 1.5GB rip as REMUX/原盘,
        # and prevent unlabeled 1080p files (~12-20GB) from inheriting 4K REMUX
        # from a post title when file-level resolution is missing.
        ctx_is_4k = _resolution(ctx_lower) in {"2160p / 4K", "4320p / 8K"}
        min_disc_bytes = (
            25 * 1024**3
            if (ctx_is_4k and not (name_res or parent_res))
            else 12 * 1024**3
        )
        allow_ctx_disc = (
            resolution not in {"720p", "480p"}
            and (size is None or int(size) <= 0 or int(size) >= min_disc_bytes)
        )
        source = _detect_source(ctx_lower, allow_disc=allow_ctx_disc, is_m2ts=False)
    source = source or "未知"

    # Prevent unlabeled BluRay/REMUX/BDMV discs (e.g. BDMV/STREAM/00001.m2ts)
    # or large minimally named movie files from losing to 720p/1080p WEB-DL.
    numeric_size = int(size or 0)
    if not resolution:
        if source in {"REMUX", "原盘"}:
            resolution = "2160p / 4K" if numeric_size >= 45 * 1024**3 else "1080p"
        elif source == "BluRay":
            resolution = "1080p"
        elif source == "未知" and numeric_size >= 35 * 1024**3:
            resolution = "2160p / 4K"
        elif source == "未知" and numeric_size >= 12 * 1024**3:
            resolution = "1080p"
        else:
            resolution = "未知"

    hdr_text = text if re.search(r"dolby[. _-]?vision|(?<![a-z0-9])(?:dovi|dv)(?![a-z0-9])|杜比视界|hdr|sdr", text) else f"{text} {ctx_lower}"
    hdr = ("Dolby Vision" if re.search(r"dolby[. _-]?vision|(?<![a-z0-9])(?:dovi|dv)(?![a-z0-9])|杜比视界", hdr_text)
           else "HDR10+" if "hdr10+" in hdr_text else "HDR10" if "hdr10" in hdr_text
           else "HDR" if "hdr" in hdr_text else "SDR" if "sdr" in hdr_text else "未知")
    codec = "H.265/HEVC" if re.search(r"hevc|x265|h[. _-]?265", text) else "AV1" if "av1" in text else "H.264" if re.search(r"x264|h[. _-]?264|avc", text) else "未知"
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
    return _rank(
        parse_specs(
            str(video.get("file_name") or video.get("filename") or video.get("name") or ""),
            str(video.get("relative_path") or ""),
            video.get("size") or video.get("file_size"),
            context=str(video.get("candidate_context") or ""),
        )
    )


def is_uhd_original(video: dict[str, Any]) -> bool:
    rank = video_quality_rank(video)
    return rank[0] >= 5 and rank[1] == 4


def is_degraded_release(filename: str, size: int | None = None) -> bool:
    """Detect cut/censored/cam or low-bitrate AI-interpolated variants that should not replace normal masters."""
    text = filename or ""
    stem_text = _VIDEO_EXT_SUFFIX_RE.sub("", text)
    if _DEGRADED_CUT_RE.search(stem_text):
        return True
    if _DEGRADED_TC_RE.search(stem_text) and not _TC_SUBTITLE_SAFE_RE.search(stem_text):
        return True
    # Avoid replacing BluRay/REMUX with small 120fps AI-interpolated mp4 encodes
    if (
        re.search(r"(?<!\d)120\s*(?:fps|帧)", text, re.I)
        and not re.search(r"remux|原盘|bdmv|blu[. _-]?ray", text, re.I)
        and (size is None or int(size) < 25 * 1024**3)
    ):
        return True
    return False


def is_strict_quality_upgrade(
    cur_rank: tuple[int, int, int, int, int],
    new_rank: tuple[int, int, int, int, int],
    *,
    cur_filename: str = "",
    new_filename: str = "",
    is_mismatch: bool = False,
) -> bool:
    """Decide whether new_rank is a genuine, non-regressive upgrade over cur_rank."""
    if is_mismatch:
        return True
    # Never let a cut/interpolated rip overwrite a normal master
    if is_degraded_release(new_filename, new_rank[4]) and not is_degraded_release(cur_filename, cur_rank[4]):
        return False
    # Never let a tiny low-bitrate 4K WEB-DL (<8GB) overwrite a high-bitrate 1080p BluRay/REMUX (>=15GB)
    if (
        new_rank[0] >= 5
        and new_rank[1] <= 2
        and 0 < new_rank[4] < 8 * 1024**3
        and cur_rank[0] == 3
        and cur_rank[1] >= 3
        and cur_rank[4] >= 15 * 1024**3
    ):
        return False
    # Never let a smaller WEB-DL/WEBRip overwrite a much larger unlabeled high-bitrate file at the same resolution
    # (e.g. 40.9GB 4K UHD DoVi without explicit "BluRay" tag -> 20.9GB 4K WEB-DL SDR)
    if (
        new_rank[0] == cur_rank[0]
        and cur_rank[1] == 0
        and new_rank[1] in {1, 2}
        and cur_rank[4] > 0
        and cur_rank[4] >= int(new_rank[4] * 1.2)
    ):
        return False
    # Higher resolution, source tier, HDR tier, or lossless audio tier
    if new_rank[:4] > cur_rank[:4]:
        # Avoid replacing a 1080p REMUX/BluRay (>=18GB) with an unlabeled 4K of smaller size unless >=12GB
        if (
            new_rank[0] >= 5
            and new_rank[1] == 0
            and 0 < new_rank[4] < 12 * 1024**3
            and cur_rank[0] == 3
            and cur_rank[1] >= 3
            and cur_rank[4] >= 18 * 1024**3
        ):
            return False
        return True
    # Same quality tier: require substantial bitrate/size upgrade
    if new_rank[:4] == cur_rank[:4]:
        old_size = cur_rank[4]
        new_size = new_rank[4]
        if old_size <= 0 and new_size > 0:
            return True
        if new_size >= int(old_size * 1.8) and (new_size - old_size) >= 4 * 1024**3:
            return True
    return False
