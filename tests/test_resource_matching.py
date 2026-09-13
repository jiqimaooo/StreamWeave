from __future__ import annotations

from internal.discovery.resource_matching import (
    contains_excluded_marker,
    match_movie_video,
    resource_text_contains_alias,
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


def test_short_cjk_alias_requires_a_title_boundary():
    assert resource_text_contains_alias("【地母】2025 1080P", "地母")
    assert resource_text_contains_alias("地.母.2025.1080p.mkv", "地母")
    assert not resource_text_contains_alias("乔安娜卷入当地母亲的生活", "地母")


def test_short_cjk_prose_does_not_match_a_generic_movie_file():
    details = {
        "title": "地母",
        "original_title": "Ibu Bhumi",
        "release_date": "2025-01-01",
    }
    assert match_movie_video(
        details,
        fallback_title="地母",
        fallback_year=2025,
        candidate_context="乔安娜很快卷入当地母亲的生活和社区动态",
        video=_video("04.mp4"),
    ) is None
