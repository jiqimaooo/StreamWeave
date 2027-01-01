from __future__ import annotations

import pytest

from internal.discovery.resource_matching import (
    candidate_has_excluded_content,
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


def test_collection_year_cannot_validate_a_different_installment():
    assert match_movie_video({"title": "生化危机", "original_title": "Resident Evil", "release_date": "2002-01-01"},
        fallback_title="生化危机", fallback_year=2002, candidate_context="生化危机 2002-2016 4K 原盘合集",
        video=_video("Resident.Evil.Apocalypse.2004.2160p.REMUX.mkv")) is None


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


def test_explicit_novel_adaptation_prose_keeps_matching_feature():
    context = "挽救计划 2026 4K\n影片改编自安迪·威尔的同名畅销科幻小说。"
    assert not candidate_has_excluded_content(context)
    assert len(select_movie_videos(
        {"title": "挽救计划", "original_title": "Project Hail Mary", "release_date": "2026-03-18"},
        fallback_title="挽救计划", fallback_year=2026, candidate_context=context,
        videos=[_video("Project.Hail.Mary.2026.2160p.mkv")],
    )) == 1


@pytest.mark.parametrize("context", [
    "挽救计划 小说",
    "挽救计划 科幻小说电子书",
    "影片改编自安迪·威尔的同名小说。附原著小说下载",
    "影片改编自安迪·威尔的同名小说。电影解说",
    "影片改编自安迪·威尔的同名小说。书籍精读课程",
    "影片改编自安迪·威尔的同名小说讲解",
    "影片改编自解说课程中的小说。",
])
def test_adaptation_exception_does_not_hide_companion_material(context):
    assert candidate_has_excluded_content(context)


def test_adaptation_exception_never_applies_to_video_paths():
    context = "海上钢琴师 1998\n影片改编自同名小说。"
    assert contains_excluded_marker("影片改编自同名小说。")
    assert select_movie_videos(
        _details(), fallback_title="海上钢琴师", fallback_year=1998,
        candidate_context=context,
        videos=[_video("海上钢琴师.1998.mkv", "影片改编自同名小说。/海上钢琴师.1998.mkv")],
    ) == []


@pytest.mark.parametrize("context,filename,path", [
    ("剧名- 功夫女足 （62集）徐绍航&唐齐遥", "功夫女足.mp4", None),
    ("功夫女足 短剧合集", "功夫女足.mp4", None),
    ("功夫女足 2026", "1.mp4", "功夫女足/1.mp4"),
    ("功夫女足 2026", "功夫女足.S01E01.mkv", None),
    ("功夫女足 2026", "功夫女足.EP02.mp4", None),
    ("功夫女足 2026", "功夫女足第十集.mp4", None),
])
def test_movie_rejects_same_title_short_series(context, filename, path):
    assert select_movie_videos(
        {"title": "功夫女足", "release_date": "2026-07-11"},
        fallback_title="功夫女足", fallback_year=2026,
        candidate_context=context, videos=[_video(filename, path)],
    ) == []


def test_movie_share_drops_numbered_episodes_but_keeps_feature_versions():
    result = select_movie_videos(
        {"title": "功夫女足", "release_date": "2026-07-11"},
        fallback_title="功夫女足", fallback_year=2026,
        candidate_context="功夫女足 2026 电影",
        videos=[_video("1.mp4", "功夫女足/1.mp4"),
                _video("功夫女足.2026.1080p.mkv"),
                _video("功夫女足.2026.2160p.mkv")],
    )
    assert {row["file_name"] for row in result} == {
        "功夫女足.2026.1080p.mkv", "功夫女足.2026.2160p.mkv",
    }


def test_series_does_not_accept_old_year_under_new_title():
    from internal.discovery.resource_matching import series_video_matches
    details = {"name": "九门", "first_air_date": "2026-07-30", "alternative_titles": {"results": [{"title": "The Mystic Nine"}]}}
    assert not series_video_matches(details, fallback_title="九门", fallback_year=2026,
        candidate_context="九门 2026 内附第一季", video=_video("The.Mystic.Nine.2016.S01E02.mp4", "九门2026/The.Mystic.Nine.2016.S01E02.mp4"), season=1)
    assert series_video_matches(details, fallback_title="九门", fallback_year=2026,
        candidate_context="九门 全30集 2026", video=_video("九门.2026.S01E02.mp4"), season=1)
    assert not series_video_matches(details, fallback_title="九门", fallback_year=2026,
        candidate_context="老九门 2016", video=_video("02.mp4"), season=1)


def test_series_checks_later_season_year_without_rejecting_premiere_year():
    from internal.discovery.resource_matching import series_video_matches
    details = {"name": "Example Show", "first_air_date": "2020-01-01", "seasons": [{"season_number": 2, "air_date": "2023-01-01"}]}
    assert series_video_matches(details, fallback_title="Example Show", fallback_year=2020,
        candidate_context="Example Show", video=_video("Example.Show.2023.S02E01.mp4"), season=2)
    assert not series_video_matches(details, fallback_title="Example Show", fallback_year=2020,
        candidate_context="Example Show 2020", video=_video("Example.Show.2016.S02E01.mp4"), season=2)


def test_multiseason_collection_latest_year_keeps_earlier_seasons_and_rejects_different_remake():
    from internal.catalog.quark_expand import episode_numbers
    from internal.discovery.resource_matching import is_companion_video_path, series_video_matches

    details = {
        "name": "武动乾坤",
        "first_air_date": "2019-01-27",
        "seasons": [
            {"season_number": 1, "air_date": "2019-01-27"},
            {"season_number": 2, "air_date": "2020-07-12"},
            {"season_number": 6, "air_date": "2025-11-20"},
            {"season_number": 7, "air_date": "2026-11-29"},
        ],
    }
    post_title = "名称： 武动乾坤 第七季 (2026) 4K SDR 更07集，附前6季"
    for season, rel in [
        (1, "W 倵动.墘堒/第1~6季/第1季/01.mkv"),
        (2, "W 倵动.墘堒/第1~6季/第2季/05.mkv"),
        (6, "W 倵动.墘堒/第1~6季/第6季/12.mkv"),
        (7, "W 倵动.墘堒/第7季 (在更)/07.mkv"),
    ]:
        parsed_s, _ = episode_numbers(rel, 0)
        assert parsed_s == season
        assert series_video_matches(
            details,
            fallback_title="武动乾坤",
            fallback_year=2019,
            candidate_context=post_title,
            video=_video(rel.rsplit("/", 1)[-1], rel),
            season=season,
        )

    # A 2018 live-action drama post must still be rejected for the 2019-2026 anime.
    assert not series_video_matches(
        details,
        fallback_title="武动乾坤",
        fallback_year=2019,
        candidate_context="武动乾坤 2018 杨洋 全60集",
        video=_video("01.mkv", "武动乾坤/01.mkv"),
        season=1,
    )

    # Companion compilation folder "合集篇" under "第1~6季" must be skipped, and
    # "第1~6季" range folder must not be misread as Season 6.
    comp_path = "W 倵动.墘堒/第1~6季/合集篇/01.mkv"
    assert is_companion_video_path("01.mkv", comp_path) is True
    assert episode_numbers(comp_path, 0) == (1, 1)

