"""Shared title and path checks for Quark resource candidates."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from dataclasses import dataclass
from typing import Any


# These markers describe companion material rather than a playable movie or
# episode.  They are deliberately checked against the whole candidate context
# and every Quark relative path, not just the post title.
RESOURCE_EXCLUSION_MARKERS = (
    "书评",
    "读书",
    "书籍",
    "小说",
    "电子书",
    "有声书",
    "讲书",
    "影评",
    "解读",
    "解析",
    "评析",
    "讲解",
    "解说",
    "预告",
    "片花",
    "花絮",
    "采访",
    "访谈",
    "课程",
    "教程",
    "剪辑",
    "混剪",
)


_CUT_EDITION_RE = re.compile(
    r"(?:导演|加长|终极|完整|剧场|院线|特别|重制|未删减|原始|公映|国际|经典|修复)剪辑(?:版)?"
)


def _mask_allowed_aliases(text: str, allowed_aliases: tuple[str, ...] | set[str] | list[str]) -> str:
    if not allowed_aliases:
        return text
    masked = text
    for alias in allowed_aliases:
        alias_cf = str(alias or "").strip().casefold()
        if len(alias_cf) >= 2 and any(marker in alias_cf for marker in RESOURCE_EXCLUSION_MARKERS):
            masked = masked.replace(alias_cf, " ")
    return masked


def contains_excluded_marker(
    *values: object,
    allowed_aliases: tuple[str, ...] | set[str] | list[str] = (),
) -> bool:
    """Return whether any candidate context/path contains a blocked marker."""
    text = "\n".join(str(value or "") for value in values).casefold()
    text = _CUT_EDITION_RE.sub("版本", text)
    text = _mask_allowed_aliases(text, allowed_aliases)
    return any(marker in text for marker in RESOURCE_EXCLUSION_MARKERS)


_COMPANION_FILENAME_RE = re.compile(
    r"(?:片头曲?|片尾曲?|主题曲|插曲|预告片?|先导片|花絮|彩蛋|特辑|幕后|番外|宣传片)",
    re.I,
)


def is_companion_video_path(*values: object) -> bool:
    """Return True when a video's filename itself is a non-episode clip (e.g. 片头/片尾/花絮)."""
    for value in values:
        if not value:
            continue
        name = PurePosixPath(str(value).replace("\\", "/")).name
        stem = PurePosixPath(name).stem
        if not stem:
            continue
        cleaned = re.sub(r"无\s*(?:片头|片尾|广告|水印)", "", stem)
        if _COMPANION_FILENAME_RE.search(cleaned):
            return True
    return False


_NOVEL_ADAPTATION_PROSE = re.compile(
    r"((?:影片|本片|该片|电影)改编自[^\r\n。！？!?；;：:/\\]{0,80})小说"
    r"(?=[。！？!?；;，,\s]|$)"
)


def candidate_has_excluded_content(
    value: object,
    *,
    allowed_aliases: tuple[str, ...] | set[str] | list[str] = (),
) -> bool:
    """Allow an explicit film-adaptation sentence without relaxing path checks.

    Only its final '小说' is masked. Other references to books, commentary or
    courses anywhere in the post still reject the candidate.
    """
    context = _NOVEL_ADAPTATION_PROSE.sub(r"\1原作", str(value or ""))
    return contains_excluded_marker(context, allowed_aliases=allowed_aliases)


def normalize_resource_text(value: object) -> str:
    # ``str.isalnum`` keeps CJK and Hangul titles while still stripping the
    # punctuation and spacing commonly added by release names.  The previous
    # ASCII/CJK-only regex silently erased Korean originals such as ``군체``.
    return "".join(
        char for char in str(value or "").casefold() if char.isalnum()
    )


_EAST_ASIAN_CHAR = r"\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af"


def resource_text_contains_alias(value: object, alias: object) -> bool:
    """Match an alias without accepting short substrings inside unrelated words."""
    normalized = normalize_resource_text(alias)
    if not normalized:
        return False
    raw = str(value or "").casefold()
    if normalized.isdigit() or (normalized.isascii() and len(normalized) < 4):
        return bool(
            re.search(
                rf"(?<![a-z0-9]){re.escape(normalized)}(?![a-z0-9])",
                raw,
            )
        )
    if len(normalized) > 3 or normalized.isascii():
        return normalized in normalize_resource_text(value)
    if not all(re.fullmatch(f"[{_EAST_ASIAN_CHAR}]", char) for char in normalized):
        return normalized in normalize_resource_text(value)
    separated = r"[\W_]*".join(re.escape(char) for char in normalized)
    return bool(
        re.search(
            rf"(?<![{_EAST_ASIAN_CHAR}]){separated}(?![{_EAST_ASIAN_CHAR}])",
            raw,
        )
    )


_RESOLUTION_OR_RATE_RE = re.compile(
    r"(?<!\d)\d{3,4}\s*[x×*]\s*\d{3,4}(?!\d)|\b\d{3,5}\s*(?:kbps|mbps|hz|khz)\b",
    re.I,
)


def extract_years(*values: object) -> set[int]:
    years: set[int] = set()
    for raw in values:
        cleaned = _RESOLUTION_OR_RATE_RE.sub(" ", str(raw or ""))
        for value in re.findall(r"(?<!\d)((?:19|20)\d{2})(?!\d)", cleaned):
            years.add(int(value))
    return years


def tmdb_title_aliases(
    details: dict[str, Any],
    *,
    fallback_title: str | None = None,
) -> tuple[str, ...]:
    """Collect localized, original and alternative TMDB names."""
    primary: list[str] = []
    for key in ("title", "name", "original_title", "original_name"):
        value = str(details.get(key) or "").strip()
        if value:
            primary.append(value)
    if fallback_title:
        primary.append(fallback_title)

    secondary: list[str] = []
    alternative_titles = details.get("alternative_titles") or {}
    for row in alternative_titles.get("titles") or alternative_titles.get("results") or []:
        if isinstance(row, dict):
            value = str(row.get("title") or row.get("name") or "").strip()
            if value:
                secondary.append(value)
    for key in ("aliases", "also_known_as"):
        raw = details.get(key) or []
        if isinstance(raw, str):
            raw = [raw]
        for value in raw:
            value = str(value or "").strip()
            if value:
                secondary.append(value)

    seen: set[str] = set()
    result: list[str] = []
    for value in primary:
        normalized = normalize_resource_text(value)
        if not normalized:
            continue
        # Primary titles may legitimately be pure years/numbers (1917, 2012, 300),
        # short ASCII names (F1, Up, Her), or single CJK characters (影); boundary
        # matching in resource_text_contains_alias prevents prose false hits.
        if normalized.isdigit() and len(normalized) < 3:
            continue
        if normalized.isascii() and not normalized.isdigit() and len(normalized) < 2:
            continue
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)

    for value in secondary:
        normalized = normalize_resource_text(value)
        if (
            not normalized
            or normalized.isdigit()
            or (normalized.isascii() and len(normalized) < 4)
            or (not normalized.isascii() and len(normalized) < 2)
        ):
            continue
        if normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return tuple(result)


def series_video_matches(
    details: dict[str, Any], *, fallback_title: str | None,
    fallback_year: int | None, candidate_context: str,
    video: dict[str, Any], season: int,
) -> bool:
    """Check each episode's identity; a new heading cannot mask an old file."""
    filename = str(video.get("file_name") or video.get("filename") or "")
    path = str(video.get("relative_path") or filename)
    aliases = tmdb_title_aliases(details, fallback_title=fallback_title)
    if (
        candidate_has_excluded_content(candidate_context, allowed_aliases=aliases)
        or contains_excluded_marker(filename, path, allowed_aliases=aliases)
    ):
        return False
    if not any(resource_text_contains_alias(f"{candidate_context}\n{path}", alias)
               for alias in aliases):
        return False
    premiere = str(details.get("first_air_date") or "")[:4]
    expected_year = int(premiere) if premiere.isdigit() else fallback_year
    allowed_years = {expected_year} if expected_year else set()
    season_year_known = False
    for row in details.get("seasons") or []:
        year = str(row.get("air_date") or "")[:4]
        if row.get("season_number") == season and year.isdigit():
            allowed_years.add(int(year))
            season_year_known = True
    title_years = extract_years(*aliases)
    # Prefer the actual file year to a collection folder or channel-post year.
    file_years = (extract_years(filename) - title_years) or (extract_years(path) - title_years)
    if allowed_years and file_years and not file_years.intersection(allowed_years):
        # Cached item metadata can omit season premiere dates. Later seasons
        # may use a later release year, but cannot predate the series itself.
        if season <= 1 or season_year_known or min(file_years) < min(allowed_years):
            return False
    context_years = extract_years(candidate_context) - title_years
    if allowed_years and not file_years and context_years and not context_years.intersection(allowed_years):
        if season <= 1 or season_year_known or min(context_years) < min(allowed_years):
            return False
    return True


@dataclass(frozen=True)
class MovieVideoMatch:
    video: dict[str, Any]
    score: int
    path_match: bool


_SERIES_MARKERS = re.compile(
    r"短剧|微剧|(?:第\s*)?[0-9零〇一二两三四五六七八九十百]+\s*集"
    r"|(?<![a-z0-9])s\d{1,2}[ ._-]*e\d{1,3}(?!\d)"
    r"|(?<![a-z0-9])ep[ ._-]*\d{1,3}(?!\d)", re.I,
)


def _bdmv_stream_root(video: dict[str, Any]) -> str | None:
    """Return the BDMV disc root path for a Blu-ray stream .m2ts/.mts file."""
    filename = str(video.get("file_name") or video.get("name") or "").lower()
    rel = str(video.get("relative_path") or filename).replace("\\", "/")
    if not (filename.endswith((".m2ts", ".mts")) or rel.lower().endswith((".m2ts", ".mts"))):
        return None
    match = re.search(r"(^|/)bdmv/stream/", rel, re.I)
    if not match:
        return None
    return rel[: match.start()].rstrip("/").casefold()


_NUMBERED_EPISODE_STEM_RE = re.compile(
    r"^(?:ep|e|第)?\s*\d{1,3}(?:[_.\-\s]*(?:集|话|60fps|120fps|4k|2160p|1080p|720p|hdr|dv|国语|粤语|英语|日语|韩语|中字|双语|原声|hq|修复|版))*$",
    re.I,
)


def movie_video_is_serialized(candidate_context: str, video: dict[str, Any]) -> bool:
    """A shared movie title does not turn a short series/episode into a feature."""
    filename = str(video.get("file_name") or video.get("name") or "")
    path = str(video.get("relative_path") or "")
    if _SERIES_MARKERS.search(f"{candidate_context}\n{filename}\n{path}"):
        return True
    if _bdmv_stream_root(video) is not None:
        return False
    return bool(_NUMBERED_EPISODE_STEM_RE.fullmatch(PurePosixPath(filename or path).stem.strip()))


def match_movie_video(
    details: dict[str, Any],
    *,
    fallback_title: str | None,
    fallback_year: int | None,
    candidate_context: str,
    video: dict[str, Any],
) -> MovieVideoMatch | None:
    """Score a video against TMDB names and year, rejecting companion media."""
    file_name = video.get("file_name") or video.get("name") or ""
    relative_path = video.get("relative_path") or ""
    aliases = tmdb_title_aliases(details, fallback_title=fallback_title)
    if (
        candidate_has_excluded_content(candidate_context, allowed_aliases=aliases)
        or contains_excluded_marker(file_name, relative_path, allowed_aliases=aliases)
    ):
        return None
    if movie_video_is_serialized(candidate_context, video):
        return None

    path_context = f"{file_name}\n{relative_path}"
    context_matches = [
        alias for alias in aliases
        if resource_text_contains_alias(candidate_context, alias)
    ]
    path_matches = [
        alias for alias in aliases
        if resource_text_contains_alias(path_context, alias)
    ]
    if not context_matches and not path_matches:
        return None

    expected_year = fallback_year
    release_date = str(details.get("release_date") or details.get("first_air_date") or "")
    if release_date[:4].isdigit():
        expected_year = int(release_date[:4])
    # A collection mentioning several years cannot override this file's year.
    title_years = extract_years(*aliases)
    years = ((extract_years(file_name) - title_years) or (extract_years(relative_path) - title_years)
             or (extract_years(candidate_context) - title_years))
    if expected_year and years and expected_year not in years:
        return None

    best_alias = max(context_matches + path_matches, key=len)
    score = len(best_alias)
    if context_matches:
        score += 30
    if path_matches:
        score += 100
    if expected_year and expected_year in years:
        score += 20
    return MovieVideoMatch(video=video, score=score, path_match=bool(path_matches))


def select_movie_videos(
    details: dict[str, Any],
    *,
    fallback_title: str | None,
    fallback_year: int | None,
    candidate_context: str,
    videos: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Return only semantically matching movie files from a share.

    A path/name match is required when a share contains multiple generic
    videos.  Once files are confirmed as the same title, quality selection may
    choose among them later; quality is never used to turn a review into a
    movie.
    """
    matches = [
        matched
        for video in videos
        if (matched := match_movie_video(
            details,
            fallback_title=fallback_title,
            fallback_year=fallback_year,
            candidate_context=candidate_context,
            video=video,
        ))
        is not None
    ]
    if not matches:
        return []
    # Collapse each BDMV/STREAM disc directory to its largest main feature .m2ts
    # so menu/trailer fragments neither trigger multi-file ambiguity nor win.
    collapsed: list[MovieVideoMatch] = []
    bdmv_best: dict[str, MovieVideoMatch] = {}
    for matched in matches:
        bdmv_root = _bdmv_stream_root(matched.video)
        if bdmv_root is None:
            collapsed.append(matched)
            continue
        existing = bdmv_best.get(bdmv_root)
        matched_size = int(matched.video.get("size") or matched.video.get("file_size") or 0)
        existing_size = (
            int(existing.video.get("size") or existing.video.get("file_size") or 0)
            if existing is not None
            else -1
        )
        if existing is None or matched_size > existing_size:
            bdmv_best[bdmv_root] = matched
    matches = collapsed + list(bdmv_best.values())
    path_matches = [matched for matched in matches if matched.path_match]
    if path_matches:
        matches = path_matches
    elif len(matches) > 1:
        # Multiple files are only described by a context title; without a
        # filename/path match we cannot safely tell a feature from commentary.
        return []
    return [matched.video for matched in sorted(matches, key=lambda row: row.score, reverse=True)]
