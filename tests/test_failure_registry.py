import json

import httpx
import pytest

from internal.config.settings import get_settings
from internal.emby.client import EmbyClient
from internal.failures.registry import FailureRegistry


def test_failure_marker_is_updated_and_removed(tmp_path):
    settings = get_settings().model_copy(update={"media_library_path": tmp_path})
    registry = FailureRegistry(settings)

    marker = registry.record(
        "resource", "target:1", "测试电影 (2026)", "未找到可用资源"
    )
    assert marker.parent.name == "资源获取失败"
    assert marker.parent.parent.name == "处理失败"
    assert json.loads(marker.read_text(encoding="utf-8"))["attempts"] == 1

    updated = registry.record(
        "resource", "target:1", "测试电影 (2026)", "分享已失效"
    )
    payload = json.loads(updated.read_text(encoding="utf-8"))
    assert payload["attempts"] == 2
    assert payload["reason"] == "分享已失效"

    assert registry.resolve("resource", "target:1") is True
    assert not updated.exists()
    assert registry.resolve("resource", "target:1") is False


@pytest.mark.asyncio
async def test_emby_audit_removes_marker_after_scrape_succeeds(tmp_path):
    settings = get_settings().model_copy(
        update={
            "media_library_path": tmp_path,
            "emby_url": "http://emby.test",
            "emby_api_key": "test-key",
        }
    )
    registry = FailureRegistry(settings)
    scraped = False

    def handler(request: httpx.Request) -> httpx.Response:
        name = "测试剧" if scraped else "{tmdb-88}"
        return httpx.Response(
            200,
            json={
                "Items": [{
                    "Id": "emby-1",
                    "Name": name,
                    "Type": "Series",
                    "Path": "/mnt/media-direct/STRM/电视剧/测试剧 (2026)/{tmdb-88}",
                    "ProviderIds": {"Tmdb": "88"},
                }],
                "TotalRecordCount": 1,
            },
        )

    client = EmbyClient(settings, transport=httpx.MockTransport(handler))
    first = await client.audit_metadata(registry)
    assert first == {"ok": True, "checked": 1, "failed": 1}
    assert registry.counts()["emby_metadata"] == 1

    scraped = True
    second = await client.audit_metadata(registry)
    assert second == {"ok": True, "checked": 1, "failed": 0}
    assert registry.counts()["emby_metadata"] == 0
