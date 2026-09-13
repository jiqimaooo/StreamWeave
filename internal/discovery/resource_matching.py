"""Shared title and path checks for Quark resource candidates."""

from __future__ import annotations

import re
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


def contains_excluded_marker(*values: object) -> bool:
    """Return whether any candidate context/path contains a blocked marker."""
    text = "\n".join(str(value or "") for value in values).casefold()
    return any(marker in text for marker in RESOURCE_EXCLUSION_MARKERS)


def normalize_resource_text(value: object) -> str:
    # ``str.isalnum`` keeps CJK and Hangul titles while still stripping the
    # punctuation and spacing commonly added by release names.  The previous
    # ASCII/CJK-only regex silently erased Korean originals such as ``군체``.
    return "".join(
        char for char in str(value or "").casefold() if char.isalnum()
    )


_EAST_ASIAN_CHAR = r"\u3400-\u4dbf\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af"


def resource_text_contains_alias(value: object, alias: object) -> bool:
    """Match an alias without accepting short CJK substrings inside prose."""
    normalized = normalize_resource_text(alias)
    if not normalized:
        return False
    if len(normalized) > 3 or normalized.isascii():
        return normalized in normalize_resource_text(value)
    if not all(re.fullmatch(f"[{_EAST_ASIAN_CHAR}]", char) for char in normalized):
        return normalized in normalize_resource_text(value)
    separated = r"[\W_]*".join(re.escape(char) for char in normalized)
    return bool(
        re.search(
            rf"(?<![{_EAST_ASIAN_CHAR}]){separated}(?![{_EAST_ASIAN_CHAR}])",
            str(value or "").casefold(),
        )
    )


def extract_years(*values: object) -> set[int]:
    return {
        int(value)
        for raw in values
        for value in re.findall(r"(?:19|20)\d{2}", str(raw or ""))
    }


def tmdb_title_aliases(
    details: dict[str, Any],
    *,
    fallback_title: str | None = None,
) -> tuple[str, ...]:
    """Collect localized, original and alternative TMDB names."""
    values: list[str] = []
    for key in ("title", "name", "original_title", "original_name"):
        value = str(details.get(key) or "").strip()
        if value:
            values.append(value)
    alternative_titles = details.get("alternative_titles") or {}
    for row in alternative_titles.get("titles") or alternative_titles.get("results") or []:
        if isinstance(row, dict):
            value = str(row.get("title") or row.get("name") or "").strip()
            if value:
                values.append(value)
    for key in ("aliases", "also_known_as"):
        raw = details.get(key) or []
        if isinstance(raw, str):
            raw = [raw]
        for value in raw:
            value = str(value or "").strip()
            if value:
                values.append(value)
    if fallback_title:
        values.append(fallback_title)

    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        normalized = normalize_resource_text(value)
        # Avoid tiny/common ASCII words and numeric-only values producing
        # accidental matches in generic filenames.  Two-character CJK titles
        # are common and must remain valid aliases.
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


@dataclass(frozen=True)
class MovieVideoMatch:
    video: dict[str, Any]
    score: int
    path_match: bool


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
    if contains_excluded_marker(candidate_context, file_name, relative_path):
        return None

    aliases = tmdb_title_aliases(details, fallback_title=fallback_title)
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
    years = extract_years(candidate_context, file_name, relative_path)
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
    path_matches = [matched for matched in matches if matched.path_match]
    if path_matches:
        matches = path_matches
    elif len(matches) > 1:
        # Multiple files are only described by a context title; without a
        # filename/path match we cannot safely tell a feature from commentary.
        return []
    return [matched.video for matched in sorted(matches, key=lambda row: row.score, reverse=True)]
