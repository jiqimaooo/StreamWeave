"""Regression tests for end-to-end search resilience, error classification and noise governance."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import select

from adapters.quark import share_guard
from adapters.quark.base import Source
from adapters.quark.direct import DirectQuarkAdapter
from internal.config.settings import Settings
from internal.db.models import (
    CatalogTarget,
    CatalogTargetStatus,
    DirectedSearchJob,
    DirectedSearchJobStatus,
    DirectedSearchResult,
    MediaType,
    SearchIndexEntry,
    SearchSourceChannel,
)
from internal.discovery.directed_search import _candidate_priority_key, run_directed_search_job
from internal.discovery.resource_matching import (
    candidate_has_excluded_content,
    candidate_is_non_video_noise,
    contains_excluded_marker,
    is_collection_post,
)
from internal.discovery.search_index import (
    SearchCandidate,
    known_invalid_share_urls,
    search_local_candidates,
    store_candidates,
)
from internal.discovery.search_sources import enabled_search_channels
from internal.discovery.source_health import is_permanent_source_error
from internal.discovery.supplement import (
    IndependentSearchClient,
    _is_transient_rate_limit_error,
    supplement_catalog,
)


@pytest.mark.asyncio
async def test_quark_403_41031_sharer_banned_is_permanent_and_does_not_throttle(monkeypatch):
    share_guard.reset_share_guard()
    monkeypatch.setattr(share_guard, "REQUEST_INTERVAL", 0.01)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"status": 403, "code": 41031, "message": "分享者用户封禁链接查看受限"},
            request=request,
        )

    adapter = DirectQuarkAdapter(
        Settings(quark_cookie="k=v"),
        transport=httpx.MockTransport(handler),
        authenticated=False,
    )
    try:
        for idx in range(6):
            with pytest.raises(share_guard.QuarkSharePermanentError) as exc_info:
                await adapter.list_share_video_files(
                    Source(share_url=f"https://pan.quark.cn/s/banned{idx:06d}"),
                    max_files=1000,
                )
            assert exc_info.value.code == 41031
            assert exc_info.value.status_code == 403
            assert is_permanent_source_error(exc_info.value) is True
            assert is_permanent_source_error(str(exc_info.value)) is True
            assert _is_transient_rate_limit_error(exc_info.value) is False

        assert share_guard.is_share_circuit_open() is False
        assert share_guard.current_request_interval() == share_guard.REQUEST_INTERVAL
    finally:
        await adapter.aclose()
        share_guard.reset_share_guard()


@pytest.mark.asyncio
async def test_quark_200_41008_passcode_required_is_permanent_error():
    share_guard.reset_share_guard()

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"status": 200, "code": 41008, "message": "需要提取码"},
            request=request,
        )

    adapter = DirectQuarkAdapter(
        Settings(quark_cookie="k=v"),
        transport=httpx.MockTransport(handler),
        authenticated=False,
    )
    try:
        with pytest.raises(share_guard.QuarkSharePermanentError) as exc_info:
            await adapter.list_share_video_files(
                Source(share_url="https://pan.quark.cn/s/locked123456"),
                max_files=1000,
            )
        assert exc_info.value.code == 41008
        assert is_permanent_source_error(exc_info.value) is True
        assert is_permanent_source_error("需要提取码") is True
        assert share_guard.is_share_circuit_open() is False
    finally:
        await adapter.aclose()
        share_guard.reset_share_guard()


@pytest.mark.asyncio
async def test_quark_real_403_without_permanent_code_still_triggers_throttle(monkeypatch):
    share_guard.reset_share_guard()
    monkeypatch.setattr(share_guard, "THROTTLE_BACKOFF_SECONDS", (0.0, 0.0, 0.0))
    monkeypatch.setattr(share_guard, "REQUEST_INTERVAL", 0.0)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="Access Denied", request=request)

    adapter = DirectQuarkAdapter(
        Settings(quark_cookie="k=v"),
        transport=httpx.MockTransport(handler),
        authenticated=False,
    )
    try:
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            await adapter.list_share_video_files(
                Source(share_url="https://pan.quark.cn/s/throttled001"),
                max_files=1000,
            )
        assert is_permanent_source_error(exc_info.value) is False
        assert share_guard.current_request_interval() >= 1.5
    finally:
        await adapter.aclose()
        share_guard.reset_share_guard()


@pytest.mark.asyncio
async def test_quark_bfs_skips_auxiliary_bdmv_dirs_and_respects_max_requests(monkeypatch):
    share_guard.reset_share_guard()
    monkeypatch.setattr(share_guard, "REQUEST_INTERVAL", 0.0)

    requested_dirs: list[str] = []
    tree: dict[str, list[dict]] = {
        "0": [
            {"fid": "d_bdmv", "file_name": "BDMV", "dir": True},
            {"fid": "d_subs", "file_name": "Subs", "dir": True},
            {"fid": "d_extras", "file_name": "花絮", "dir": True},
        ],
        "d_bdmv": [
            {"fid": "d_backup", "file_name": "BACKUP", "dir": True},
            {"fid": "d_clipinf", "file_name": "CLIPINF", "dir": True},
            {"fid": "d_playlist", "file_name": "PLAYLIST", "dir": True},
            {"fid": "d_stream", "file_name": "STREAM", "dir": True},
        ],
        "d_stream": [
            {
                "fid": "f_main",
                "file_name": "00001.m2ts",
                "dir": False,
                "size": 70 * 1024**3,
                "share_fid_token": "tok_main",
            }
        ],
        "d_backup": [{"fid": "f_bak", "file_name": "index.bdmv", "dir": False, "size": 1024}],
        "d_extras": [{"fid": "f_ex", "file_name": "making.mkv", "dir": False, "size": 1024**3}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/sharepage/token"):
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "st"}}, request=request)
        pdir = request.url.params.get("pdir_fid", "0")
        requested_dirs.append(pdir)
        rows = tree.get(pdir, [])
        return httpx.Response(
            200,
            json={"code": 0, "data": {"list": rows}, "metadata": {"_total": len(rows)}},
            request=request,
        )

    adapter = DirectQuarkAdapter(
        Settings(quark_cookie="k=v", quark_min_video_size_mb=10),
        transport=httpx.MockTransport(handler),
        authenticated=False,
    )
    try:
        videos = await adapter.list_share_video_files(
            Source(share_url="https://pan.quark.cn/s/bdmvdisc0001"),
            max_files=1000,
        )
        assert [v["fid"] for v in videos] == ["f_main"]
        assert requested_dirs == ["0", "d_bdmv", "d_stream"]
    finally:
        await adapter.aclose()
        share_guard.reset_share_guard()

    # Now verify bounded max_requests + BFS finds top-level movie before deep subfolders.
    deep_calls = 0

    def deep_handler(request: httpx.Request) -> httpx.Response:
        nonlocal deep_calls
        if request.url.path.endswith("/sharepage/token"):
            return httpx.Response(200, json={"code": 0, "data": {"stoken": "st"}}, request=request)
        deep_calls += 1
        pdir = request.url.params.get("pdir_fid", "0")
        if pdir == "0":
            rows = [
                {"fid": f"sub_{i}", "file_name": f"Folder_{i}", "dir": True}
                for i in range(40)
            ] + [
                {
                    "fid": "f_root_movie",
                    "file_name": "Dune.2021.2160p.REMUX.mkv",
                    "dir": False,
                    "size": 50 * 1024**3,
                    "share_fid_token": "tok_root",
                }
            ]
        else:
            rows = []
        return httpx.Response(
            200,
            json={"code": 0, "data": {"list": rows}, "metadata": {"_total": len(rows)}},
            request=request,
        )

    adapter2 = DirectQuarkAdapter(
        Settings(quark_cookie="k=v", quark_min_video_size_mb=10),
        transport=httpx.MockTransport(deep_handler),
        authenticated=False,
    )
    try:
        videos = await adapter2.list_share_video_files(
            Source(share_url="https://pan.quark.cn/s/deeptree0001"),
            max_files=1000,
        )
        assert [v["fid"] for v in videos] == ["f_root_movie"]
        assert deep_calls == DirectQuarkAdapter._DEFAULT_BOUNDED_MAX_REQUESTS
    finally:
        await adapter2.aclose()
        share_guard.reset_share_guard()


@pytest.mark.parametrize(
    "context",
    [
        "🎬名称：沙丘 (2021) 4K HDR REMUX 内封中英字幕\n📝描述：根据弗兰克·赫伯特同名科幻小说改编，讲述少年保罗的史诗冒险。",
        "降临 (2016) 4K 蓝光原盘\n根据姜峯楠小说《你一生的故事》改编",
        "比利·林恩的中场战事 (2016) 4K 60帧 影评人协会奖\n简介：通过记者采访与多维解读展现战争创伤，穿插巧妙剪辑。",
        "拿破仑 (2023) 4K HDR 蓝光原盘 + 原著电子书",
        "少年歌行 (2022) 全40集 4K 高码 含花絮",
        "地球脉动 (2023) 全8集 1080P 无解说",
    ],
)
def test_candidate_exclusion_preserves_valid_film_synopses(context):
    assert candidate_has_excluded_content(context) is False


@pytest.mark.parametrize(
    "context",
    [
        "名称：沙丘 电影深度解说\n简介：一口气看完沙丘宇宙",
        "名称：沙丘 4K 蓝光原盘\n描述：本课程系统教学如何剪辑科幻大片",
        "名称：沙丘\n描述：提供全本小说与电子书下载",
        "名称：沙丘 (2021)\n描述：剧情精彩\n#小说 #电子书",
        "名称：沙丘 定档预告片\n简介：最新先导预告发布",
    ],
)
def test_candidate_exclusion_still_blocks_non_feature_posts(context):
    assert candidate_has_excluded_content(context) is True
    assert contains_excluded_marker("沙丘.原著小说.mp4") is True


@pytest.mark.parametrize(
    "text,expected_noise",
    [
        ("沙丘：香料战争 (Dune: Spice Wars) v2.2.0.35472 全DLC 中文版 免安装", True),
        ("沙丘：觉醒 PC游戏 Build.18492011 官方中文", True),
        ("周杰伦全集 无损音乐 FLAC+MP3 车载U盘合集", True),
        ("2026国考考公行测申论真题资料包", True),
        ("霸总归来 热门短剧全80集 夸克网盘", True),
        ("沙丘 (2021) 4K REMUX 杜比视界 中英双字", False),
        ("头号玩家 (2018) 4K 蓝光原盘 内封特效字幕", False),
        ("鱿鱼游戏 (2021) 全9集 4K HDR", False),
        ("音乐之声 (1965) 1080P 蓝光原盘 国英双语", False),
    ],
)
def test_non_video_noise_filter(text, expected_noise):
    assert candidate_is_non_video_noise(text) is expected_noise


@pytest.mark.asyncio
async def test_remote_channel_search_supports_multitoken_quality_and_collections():
    html_body = """
    <div class="tgme_widget_message_wrap" data-post="chan/101">
      <div class="tgme_widget_message_text">
        沙丘 (2021) 4K HDR REMUX 内封中英字幕
        https://pan.quark.cn/s/dune4kremux1
      </div>
    </div>
    <div class="tgme_widget_message_wrap" data-post="chan/102">
      <div class="tgme_widget_message_text">
        沙丘 (2021) 1080P WEB-DL
        https://pan.quark.cn/s/dune1080p001
      </div>
    </div>
    <div class="tgme_widget_message_wrap" data-post="chan/103">
      <div class="tgme_widget_message_text">
        沙丘：香料战争 v2.2.0.35472 全DLC 免安装 4K画质
        https://pan.quark.cn/s/dunegame0001
      </div>
    </div>
    <div class="tgme_widget_message_wrap" data-post="chan/104">
      <div class="tgme_widget_message_text">
        沙丘2 (2024) 4K HDR [1-2部] 蓝光原盘
        https://pan.quark.cn/s/dunebundle01
      </div>
    </div>
    <div class="tgme_widget_message_wrap" data-post="chan/105">
      <div class="tgme_widget_message_text">
        沙丘 (1984) 4K 修复版
        https://pan.quark.cn/s/dune1984old1
      </div>
    </div>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html_body, request=request)

    client = IndependentSearchClient(
        Settings(),
        transport=httpx.MockTransport(handler),
        channels=[{"name": "影视", "channel_id": "chan"}],
    )

    quality_hits = await client.search_remote("沙丘 4K", None)
    quality_urls = {c.share_url for c in quality_hits}
    assert "https://pan.quark.cn/s/dune4kremux1" in quality_urls
    assert "https://pan.quark.cn/s/dunebundle01" in quality_urls
    assert "https://pan.quark.cn/s/dune1080p001" not in quality_urls
    assert "https://pan.quark.cn/s/dunegame0001" not in quality_urls

    year_hits = await client.search_remote("沙丘", 2021)
    year_urls = {c.share_url for c in year_hits}
    assert "https://pan.quark.cn/s/dune4kremux1" in year_urls
    assert "https://pan.quark.cn/s/dunebundle01" in year_urls
    assert "https://pan.quark.cn/s/dune1984old1" not in year_urls
    assert is_collection_post("沙丘2 (2024) 4K HDR [1-2部]") is True
    assert _candidate_priority_key(
        SearchCandidate("沙丘2 (2024) 4K HDR [1-2部]", "https://pan.quark.cn/s/dunebundle01"),
        media_type=MediaType.movie,
        year=2021,
    )[0] == 0


@pytest.mark.asyncio
async def test_enabled_search_channels_media_only_filters_non_media_and_zero_yield(session):
    session.add_all(
        [
            SearchSourceChannel(
                provider="pansou",
                channel_id="good_movies",
                name="4K影视资源",
                enabled=True,
                fetch_count=10,
                success_count=10,
                quark_links_found=120,
                health_score=95,
            ),
            SearchSourceChannel(
                provider="pansou",
                channel_id="only_115_chan",
                name="115资源库",
                enabled=True,
                fetch_count=8,
                success_count=8,
                quark_links_found=0,
                health_score=60,
            ),
            SearchSourceChannel(
                provider="pansou",
                channel_id="yoyokuakeduanju",
                name="夸克短剧分享",
                enabled=True,
                fetch_count=10,
                success_count=10,
                quark_links_found=500,
                health_score=90,
            ),
            SearchSourceChannel(
                provider="pansou",
                channel_id="BooksRealm",
                name="电子书宝库",
                enabled=True,
                fetch_count=10,
                success_count=10,
                quark_links_found=200,
                health_score=85,
            ),
        ]
    )
    await session.commit()

    all_channels = await enabled_search_channels(session)
    assert len(all_channels) == 4
    media_channels = await enabled_search_channels(session, media_only=True)
    assert [c["channel_id"] for c in media_channels] == ["good_movies"]


@pytest.mark.asyncio
async def test_directed_search_prunes_dead_and_noise_and_survives_41031(
    session, monkeypatch
):
    share_guard.reset_share_guard()

    # Seed local index: 1 already-invalid dead link, 1 live 41031 banned link, 1 live 4K REMUX,
    # 1 live English-only alias 4K REMUX, and 1 PC game noise entry (should be ignored on store).
    await store_candidates(
        session,
        [
            SearchCandidate("沙丘 (2021) 4K REMUX 旧死链", "https://pan.quark.cn/s/alreadydead1", "c1"),
            SearchCandidate("沙丘 (2021) 4K REMUX 封禁链", "https://pan.quark.cn/s/banned41031a", "c1"),
            SearchCandidate("沙丘 (2021) 4K HDR REMUX 正片", "https://pan.quark.cn/s/alive4kremux", "c1"),
            SearchCandidate("Dune (2021) 2160p UHD REMUX", "https://pan.quark.cn/s/aliveeng4k01", "c2"),
            SearchCandidate("沙丘：香料战争 v2.2.0.35472 全DLC 免安装", "https://pan.quark.cn/s/gamejunk0001", "c3"),
        ],
    )
    dead_row = (
        await session.execute(
            select(SearchIndexEntry).where(
                SearchIndexEntry.share_url == "https://pan.quark.cn/s/alreadydead1"
            )
        )
    ).scalar_one()
    dead_row.status = "invalid"
    await session.commit()

    # Game noise was never stored in local index; known_invalid_share_urls returns alreadydead1.
    assert (
        await session.scalar(
            select(SearchIndexEntry).where(
                SearchIndexEntry.share_url == "https://pan.quark.cn/s/gamejunk0001"
            )
        )
        is None
    )
    assert await known_invalid_share_urls(
        session, ["https://pan.quark.cn/s/alreadydead1", "https://pan.quark.cn/s/alive4kremux"]
    ) == {"https://pan.quark.cn/s/alreadydead1"}

    # Collection local search also works for movie bundles.
    await store_candidates(
        session,
        [SearchCandidate("沙丘2 (2024) 4K HDR [1-2部]", "https://pan.quark.cn/s/dunebundle02", "c1")],
    )
    await session.commit()
    local_hits = await search_local_candidates(session, "沙丘", 2021, limit=16)
    assert "https://pan.quark.cn/s/dunebundle02" in {c.share_url for c in local_hits}

    inspected_urls: list[str] = []

    class FakeTMDB:
        configured = True

        def __init__(self, _settings):
            pass

        async def details(self, _kind, _tmdb_id):
            return {
                "id": 438631,
                "title": "沙丘",
                "original_title": "Dune",
                "release_date": "2021-09-15",
            }

    class FakeQuark:
        def __init__(self, *_args, **_kwargs):
            pass

        async def aclose(self):
            pass

        async def list_share_video_files(self, source, *, max_files=None):
            inspected_urls.append(source.share_url)
            if source.share_url == "https://pan.quark.cn/s/banned41031a":
                raise share_guard.QuarkSharePermanentError(
                    "分享者用户封禁链接查看受限", code=41031, status_code=403
                )
            if source.share_url == "https://pan.quark.cn/s/alive4kremux":
                return [
                    {
                        "fid": "fid_zh",
                        "parent_id": "0",
                        "file_name": "Dune.2021.2160p.UHD.BluRay.REMUX.mkv",
                        "relative_path": "Dune.2021.2160p.UHD.BluRay.REMUX.mkv",
                        "size": 72 * 1024**3,
                    }
                ]
            if source.share_url == "https://pan.quark.cn/s/aliveeng4k01":
                return [
                    {
                        "fid": "fid_en",
                        "parent_id": "0",
                        "file_name": "Dune.2021.2160p.REMUX.mkv",
                        "relative_path": "Dune.2021.2160p.REMUX.mkv",
                        "size": 65 * 1024**3,
                    }
                ]
            return []

    import internal.discovery.directed_search as ds

    monkeypatch.setattr(ds, "TMDBClient", FakeTMDB)
    monkeypatch.setattr(ds, "DirectQuarkAdapter", FakeQuark)

    job_id = "dsj_resilience_1"
    job = DirectedSearchJob(
        id=job_id,
        title="沙丘",
        year=2021,
        media_type=MediaType.movie,
        tmdb_id="438631",
        mode="new",
        scope="item",
        status=DirectedSearchJobStatus.queued,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
    )
    session.add(job)
    await session.commit()

    await run_directed_search_job(job_id, Settings(tmdb_api_key="k", quark_cookie="k=v"))

    session.expire_all()
    refreshed = await session.get(DirectedSearchJob, job_id)
    results = (
        await session.scalars(
            select(DirectedSearchResult).where(DirectedSearchResult.job_id == job_id)
        )
    ).all()
    assert refreshed.status == DirectedSearchJobStatus.success
    assert refreshed.error is None
    assert "https://pan.quark.cn/s/alreadydead1" not in inspected_urls
    assert {r.share_url for r in results} == {
        "https://pan.quark.cn/s/alive4kremux",
        "https://pan.quark.cn/s/aliveeng4k01",
    }
    # The 41031 banned share must be persisted as invalid in the local search index.
    banned_entry = (
        await session.execute(
            select(SearchIndexEntry).where(
                SearchIndexEntry.share_url == "https://pan.quark.cn/s/banned41031a"
            )
        )
    ).scalar_one()
    assert banned_entry.status == "invalid"


@pytest.mark.asyncio
async def test_supplement_does_not_fail_target_on_41031_or_passcode_errors(session):
    share_guard.reset_share_guard()
    target = CatalogTarget(
        id="ct_resilience_1",
        source="douban_hot",
        media_type=MediaType.tv,
        tmdb_id="94997",
        title="龙之家族",
        year=2022,
        status=CatalogTargetStatus.pending,
    )
    session.add(target)
    await store_candidates(
        session,
        [
            SearchCandidate("龙之家族 (2022) 4K 封禁链", "https://pan.quark.cn/s/hotd41031ban", "c1"),
            SearchCandidate("龙之家族 (2022) 4K 加密链", "https://pan.quark.cn/s/hotd41008pwd", "c1"),
            SearchCandidate("龙之家族 (2022) 1080P 空目录", "https://pan.quark.cn/s/hotdempty001", "c1"),
        ],
    )
    await session.commit()

    class FakeSearch:
        configured = True

        async def search_remote(self, _title, _year):
            return []

    class FakeTMDB:
        configured = True

        async def details(self, _kind, _tmdb_id):
            return {
                "id": 94997,
                "name": "龙之家族",
                "original_name": "House of the Dragon",
                "first_air_date": "2022-08-21",
                "status": "Returning Series",
                "seasons": [{"season_number": 1, "air_date": "2022-08-21", "episode_count": 10}],
            }

    class FakeQuark:
        async def list_share_video_files(self, source):
            if source.share_url.endswith("hotd41031ban"):
                raise share_guard.QuarkSharePermanentError("分享者用户封禁链接查看受限", code=41031, status_code=403)
            if source.share_url.endswith("hotd41008pwd"):
                raise share_guard.QuarkSharePermanentError("需要提取码", code=41008, status_code=200)
            return []

    res = await supplement_catalog(
        session,
        Settings(tmdb_api_key="k", quark_cookie="k=v"),
        FakeSearch(),
        FakeQuark(),
        FakeTMDB(),
        limit=5,
        target_ids={target.id},
    )
    await session.commit()
    await session.refresh(target)

    # Permanent single-link errors must mark index rows invalid and produce normal not_found,
    # NOT record errors or stop/skip automatic supplementation.
    assert res.errors == []
    assert res.not_found == 1
    assert res.invalidated == 2
    assert target.status == CatalogTargetStatus.not_found


def test_traditional_books_and_hires_audio_filtered_without_blocking_movies():
    assert candidate_has_excluded_content("标题：巴黎評論：出版人訪談 [文學 · 傳記]") is True
    assert candidate_is_non_video_noise("标题：文明論 [歷史人物]") is True
    assert candidate_is_non_video_noise("标题：公關啟示錄：我在大廠做公關 [成功勵志]") is True
    assert candidate_is_non_video_noise("标题：半小时漫画中国哲学史 [人文社科]") is True
    assert candidate_is_non_video_noise("名称：Mariah Carey Daydream (ALAC 24bit 44khz)") is True
    assert candidate_is_non_video_noise("名称：《某书》作者[epub]") is True
    assert candidate_has_excluded_content("名称：沙丘 (2021) 4K REMUX 国英双语") is False
    assert candidate_is_non_video_noise("名称：沙丘 (2021) 4K REMUX 国英双语") is False


@pytest.mark.asyncio
async def test_description_mention_never_matches_unrelated_title(session):
    from internal.discovery.resource_matching import (
        candidate_title_header,
        match_movie_video,
        series_video_matches,
    )
    from internal.discovery.supplement import _candidate_matches_aliases

    # Real production pollution case: Bears cartoon synopsis mentions "信号塔大战" / "不夜城",
    # and another unrelated drama mentions standalone "信号，" in its synopsis.
    bears_post = (
        "名称：熊出没之小小世界 1 / 熊出没之小小世界 2 1-2 季合集\n"
        "描述：“信号塔大战”后，熊大、熊二和光头强的缩小器再度遗失，留守不夜城。\n"
        "链接：https://pan.quark.cn/s/bears0000001\n"
        "标签：#动漫 #熊出没之小小世界"
    )
    standalone_synopsis_post = (
        "名称：神秘特工 (2016) 全16集 1080P\n"
        "描述：特工收到了神秘的信号，故事在1998年展开，最终回到不夜城。\n"
        "链接：https://pan.quark.cn/s/agent0000002"
    )
    inline_desc_post = (
        "名称：《吞噬星空 更159》|简介：主角收到神秘的信号，展开热血冒险。"
    )
    real_signal_post = (
        "名称：信号 (2016) 4K HDR 全16集 韩语中字\n"
        "描述：一部跨时空破案神剧，故事横跨1989年与2015年。\n"
        "链接：https://pan.quark.cn/s/realsignal16"
    )

    assert "信号" not in candidate_title_header(bears_post)
    assert "信号" not in candidate_title_header(standalone_synopsis_post)
    assert "信号" not in candidate_title_header(inline_desc_post)
    assert "吞噬星空" in candidate_title_header(inline_desc_post)

    # Series verification must reject unrelated shows even when year matches (2016)
    signal_details = {
        "name": "信号",
        "original_name": "시그널",
        "first_air_date": "2016-01-22",
        "seasons": [{"season_number": 1, "air_date": "2016-01-22", "episode_count": 16}],
    }
    generic_ep = {"file_name": "第01集.mp4", "relative_path": "Season 1/第01集.mp4"}
    assert (
        series_video_matches(
            signal_details,
            fallback_title="信号",
            fallback_year=2016,
            candidate_context=standalone_synopsis_post,
            video=generic_ep,
            season=1,
        )
        is False
    )
    assert (
        series_video_matches(
            signal_details,
            fallback_title="信号",
            fallback_year=2016,
            candidate_context=inline_desc_post,
            video=generic_ep,
            season=1,
        )
        is False
    )
    # Real Signal (2016) whose synopsis mentions 1989/2015 must still match!
    assert (
        series_video_matches(
            signal_details,
            fallback_title="信号",
            fallback_year=2016,
            candidate_context=real_signal_post,
            video=generic_ep,
            season=1,
        )
        is True
    )

    # Movie verification must reject unrelated posts whose synopsis mentions "不夜城"
    movie_details = {"title": "不夜城", "release_date": "2016-01-01"}
    movie_video = {"file_name": "movie.mkv", "relative_path": "movie.mkv"}
    assert (
        match_movie_video(
            movie_details,
            fallback_title="不夜城",
            fallback_year=2016,
            candidate_context=standalone_synopsis_post,
            video=movie_video,
        )
        is None
    )

    # _candidate_matches_aliases must reject inline description mentions too
    assert _candidate_matches_aliases(
        SearchCandidate(inline_desc_post, "https://pan.quark.cn/s/inline00001", "c1"),
        {"信号"},
    ) is False
    assert _candidate_matches_aliases(
        SearchCandidate(inline_desc_post, "https://pan.quark.cn/s/inline00001", "c1"),
        {"吞噬星空"},
    ) is True

    # Local search index must not recall Bears / standalone_synopsis_post for "信号"
    await store_candidates(
        session,
        [
            SearchCandidate(bears_post, "https://pan.quark.cn/s/bears0000001", "c1"),
            SearchCandidate(standalone_synopsis_post, "https://pan.quark.cn/s/agent0000002", "c1"),
            SearchCandidate(real_signal_post, "https://pan.quark.cn/s/realsignal16", "c1"),
        ],
    )
    await session.commit()
    hits = await search_local_candidates(session, "信号", 2016, limit=10)
    assert [c.share_url for c in hits] == ["https://pan.quark.cn/s/realsignal16"]


def test_bracketed_desc_and_channel_promo_footer_never_false_reject_real_media():
    from internal.discovery.resource_matching import (
        candidate_has_excluded_content,
        candidate_is_non_video_noise,
        candidate_title_header,
    )

    # 1. Bracketed 【描述】： with synopsis mentioning another show + stray '电子书'
    carnation_post = (
        "【标题】： 康乃馨 (2011) 高清1080P 日语外挂中字 全151集\n\n"
        "【描述】：本剧为首部晨间电子书连续剧，此前大河剧江～公主们的战国～曾采用。\n\n"
        " 👇 下载地址 👇 \n https://pan.quark.cn/s/76a8c97047eb\n"
        " 🏷️ 标 签： #传记 #剧情 #电视剧"
    )
    assert "江～公主们的战国～" not in candidate_title_header(carnation_post)
    assert candidate_has_excluded_content(carnation_post, allowed_aliases=("康乃馨",)) is False
    assert candidate_is_non_video_noise(carnation_post, allowed_aliases=("康乃馨",)) is False

    # 2. Synopsis mentioning 考公务员 (character backstory, not an exam prep pack)
    kdrama_post = (
        "名称： 美丽爱情完美人生 (2019)\n\n"
        "描述：薛仁雅饰演金清儿，连续8年准备考公务员的公考生。\n\n"
        "链接： https://pan.quark.cn/s/579585ce7d07\n"
        "🏷 标签： #剧情 #爱情"
    )
    assert candidate_is_non_video_noise(kdrama_post, allowed_aliases=("美丽爱情完美人生",)) is False

    # 3. Real movie/TV posts carrying @QuarkFree generic promo footer '👉 最新短剧搜索群'
    deadpool_post = (
        "电影： 死侍与金刚狼 （2024）4K HDR 内封简繁\n\n"
        "夸克链接： https://pan.quark.cn/s/deadpool2024\n\n"
        "频道： @QuarkFree\n 👉 最新短剧搜索群 👍 TG必备搜片神器"
    )
    sitcom_post = (
        "电视剧：经典情景喜剧《家有儿女》1-4部全\n\n"
        "夸克链接： https://pan.quark.cn/s/1f7e4127b32b\n\n"
        "频道： @QuarkFree\n 👉 最新短剧搜索群 👍 TG必备搜片神器"
    )
    assert candidate_is_non_video_noise(deadpool_post) is False
    assert candidate_is_non_video_noise(sitcom_post) is False

    # 4. Real short-drama dumps must STILL be rejected!
    real_short_drama = (
        "📢 剧名：妈咪我们真是普通家庭（81集）房蕾\n"
        "👉 👉 进群搜索更多短剧"
    )
    short_drama_digest = "10月26日短剧更新汇总链接"
    assert candidate_is_non_video_noise(real_short_drama) is True
    assert candidate_is_non_video_noise(short_drama_digest) is True



