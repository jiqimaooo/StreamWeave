from __future__ import annotations

from internal.discovery.resource_matching import (
    contains_excluded_marker,
    select_movie_videos,
    tmdb_title_aliases,
)


def _details() -> dict:
    return {
        "title": "海上钢琴师",
        "original_title": "The Legend of 1900",
        "release_date": "1998-10-28",
        "alternative_titles": {
            "titles": [{"title": "La leggenda del pianista sull'oceano"}]
        },
    }


def _video(file_name: str, path: str | None = None) -> dict:
    return {
        "fid": file_name,
        "file_name": file_name,
        "relative_path": path or file_name,
        "size": 1_000_000,
    }


def test_book_review_candidate_context_is_rejected():
    assert contains_excluded_marker("海上钢琴师 书评 1998")
    assert select_movie_videos(
        _details(),
        fallback_title="海上钢琴师",
        fallback_year=1998,
        candidate_context="海上钢琴师 书评",
        videos=[_video("海上钢琴师书评.mp4")],
    ) == []


def test_book_review_filename_is_rejected():
    assert select_movie_videos(
        _details(),
        fallback_title="海上钢琴师",
        fallback_year=1998,
        candidate_context="海上钢琴师 1998",
        videos=[_video("海上钢琴师_书评.mp4")],
    ) == []


def test_mixed_share_keeps_feature_and_drops_review():
    videos = select_movie_videos(
        _details(),
        fallback_title="海上钢琴师",
        fallback_year=1998,
        candidate_context="海上钢琴师 1998",
        videos=[
            _video("海上钢琴师_书评.mp4"),
            _video("The.Legend.of.1900.1998.1080p.mkv"),
        ],
    )
    assert [row["file_name"] for row in videos] == [
        "The.Legend.of.1900.1998.1080p.mkv"
    ]


def test_chinese_title_matches_english_original_filename():
    videos = select_movie_videos(
        _details(),
        fallback_title="海上钢琴师",
        fallback_year=1998,
        candidate_context="海上钢琴师 1998",
        videos=[_video("The.Legend.of.1900.1998.2160p.mkv")],
    )
    assert len(videos) == 1


def test_multiple_generic_videos_are_not_resolved_by_quality_alone():
    assert select_movie_videos(
        _details(),
        fallback_title="海上钢琴师",
        fallback_year=1998,
        candidate_context="海上钢琴师 1998",
        videos=[_video("2160p.mkv"), _video("1080p.mkv")],
    ) == []


def test_short_cjk_and_hangul_titles_remain_searchable_aliases():
    aliases = tmdb_title_aliases(
        {"title": "群体", "original_title": "군체"},
        fallback_title="群体",
    )

    assert "群体" in aliases
    assert "군체" in aliases
