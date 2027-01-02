from unittest.mock import AsyncMock
import asyncio
import json

import httpx
import pytest
from sqlalchemy import select

from adapters.quark.base import MediaValidation, PersonalFile, ShareFile
from internal.config.settings import get_settings
from internal.db.models import CopyStatus, ItemStatus, MediaFile, MediaItem, MediaSource, MediaType, PersonalCopy, TaskState
from internal.monitoring import ensure_task_states
from internal.playback.resource_check import TASK_KEY, check_resources


async def seed(session, shares, *, copies=False):
    await ensure_task_states(session)
    state = await session.get(TaskState, TASK_KEY)
    state.task_config = json.dumps({"batch_size": 10, "concurrency": 2, "check_saved_copies": copies})
    session.add(MediaItem(id="item", title="正确作品", year=2026, tmdb_id="123", media_type=MediaType.tv))
    for index, share in enumerate(shares):
        file = MediaFile(id=f"f{index:02}", media_item_id="item", filename=f"{index}.mkv", logical_path=f"STRM/{index}.strm", status=ItemStatus.active)
        session.add(file)
        session.add(MediaSource(id=f"s{index:02}", media_file_id=file.id, provider="quark", share_url=f"https://pan.quark.cn/s/{share}", share_file_id=f"v{index:02}", status="available"))
    await session.commit()
    return state


def adapter(shares):
    async def listing(source, **kwargs):
        key = source.share_url.rsplit("/", 1)[-1]
        value = shares[key]
        if isinstance(value, Exception):
            raise value
        return [{"fid": fid} for fid in value]
    return AsyncMock(
        list_share_video_files=AsyncMock(side_effect=listing),
        check_share_file=AsyncMock(return_value=ShareFile("", "", available=False, message="file not found")),
    )


async def test_confirmed_expiry_deduplicates_shares_and_queues_source_only_repair(session, monkeypatch):
    import internal.playback.resource_check as checks
    await seed(session, ["expired", "expired", "good"])
    client = adapter({"expired": RuntimeError("好友已取消了分享"), "good": ["v02"]})
    queue = AsyncMock(return_value="repair-job")
    monkeypatch.setattr(checks, "enqueue_playback_repair", queue)
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["checked_shares"] == 2 and result["invalid_sources"] == 2
    assert result["repair_queued"] == 1
    assert client.list_share_video_files.await_count == 3
    queue.assert_awaited_once()
    assert queue.call_args.kwargs["resource_only"] is True
    assert (await session.get(MediaSource, "s02")).status.value == "available"
    assert all(x.status == ItemStatus.active for x in (await session.scalars(select(MediaFile))).all())


async def test_unknown_share_is_preserved_and_missing_file_does_not_disable_siblings(session, monkeypatch):
    import internal.playback.resource_check as checks
    await seed(session, ["timeout", "partial", "partial"])
    client = adapter({"timeout": TimeoutError("network"), "partial": ["v02"]})
    monkeypatch.setattr(checks, "enqueue_playback_repair", AsyncMock(return_value="job"))
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["unknown"] == 1 and result["invalid_sources"] == 1
    assert (await session.get(MediaSource, "s00")).status.value == "available"
    assert (await session.get(MediaSource, "s01")).status.value == "invalid"
    assert (await session.get(MediaSource, "s02")).status.value == "available"


async def test_one_expiry_error_followed_by_success_never_invalidates(session):
    await seed(session, ["good"])
    client = adapter({})
    client.list_share_video_files.side_effect = [RuntimeError("share expired"), [{"fid": "v00"}]]
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["invalid_sources"] == 0
    assert (await session.get(MediaSource, "s00")).status.value == "available"


@pytest.mark.parametrize("confirmed", [False, True])
async def test_http_404_requires_explicit_provider_expiry_message(session, monkeypatch, confirmed):
    import internal.playback.resource_check as checks
    await seed(session, ["expired"])
    request = httpx.Request("GET", "https://drive-pc.quark.cn/1/clouddrive/share/sharepage/token")
    response = httpx.Response(404, request=request, **({"json": {"message": "好友已取消了分享"}} if confirmed else {"text": "<html>404 Not Found</html>"}))
    error = httpx.HTTPStatusError("404 Not Found", request=request, response=response)
    client = adapter({"expired": error})
    monkeypatch.setattr(checks, "enqueue_playback_repair", AsyncMock(return_value="job"))
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["invalid_sources"] == int(confirmed)
    assert result["unknown"] == int(not confirmed)
    assert (await session.get(MediaSource, "s00")).status.value == ("invalid" if confirmed else "available")


@pytest.mark.parametrize("count", [12, 20])
async def test_each_run_scans_all_pages_and_next_run_starts_over(session, count):
    state = await seed(session, [f"{x:02}" for x in range(count)])
    client = adapter({f"{x:02}": [f"v{x:02}"] for x in range(count)})
    first = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert first["checked_shares"] == count and first["scan_complete"]
    assert first["share_cycle_complete"] and first["completed"] == first["total"] == count
    second = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert second["checked_shares"] == second["cycle_checked_shares"] == count
    assert client.list_share_video_files.await_count == count * 2
    await session.refresh(state)
    assert json.loads(state.result_detail)["scan_complete"]


async def test_interrupted_full_scan_resumes_checkpoint_and_finishes_remaining_pages(session):
    state = await seed(session, [f"{x:02}" for x in range(12)])
    client = adapter({f"{x:02}": [f"v{x:02}"] for x in range(12)})
    listing = client.list_share_video_files.side_effect
    calls = 0
    async def cancel_after_checkpoint(source, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 5:
            raise asyncio.CancelledError
        return await listing(source, **kwargs)
    client.list_share_video_files.side_effect = cancel_after_checkpoint
    with pytest.raises(asyncio.CancelledError):
        await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    await session.refresh(state)
    checkpoint = json.loads(state.result_detail)
    assert checkpoint["checked_shares"] == 4 and checkpoint["_share_cursor"].endswith("03")
    resumed = adapter({f"{x:02}": [f"v{x:02}"] for x in range(12)})
    result = await check_resources(session, get_settings(), share_adapter=resumed, copy_adapter=resumed)
    assert result["scan_complete"] and result["checked_shares"] == 12
    assert resumed.list_share_video_files.await_count == 8


async def test_all_saved_copy_pages_are_checked_in_one_run(session):
    await seed(session, ["good"] * 12, copies=True)
    for n in range(12):
        session.add(PersonalCopy(id=f"c{n:02}", media_file_id=f"f{n:02}", quark_file_id=f"p{n}", status=CopyStatus.ready))
    await session.commit()
    client = adapter({"good": [f"v{x:02}" for x in range(12)]})
    client.get_personal_file.return_value = PersonalFile("", "", "", exists=True)
    client.validate_personal_file.return_value = MediaValidation("valid", "")
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["checked_copies"] == result["copy_total"] == 12
    assert result["completed"] == result["total"] == 13 and result["scan_complete"]
    assert client.validate_personal_file.await_count == 12


async def test_interrupted_copy_scan_resumes_without_rechecking_completed_shares(session):
    state = await seed(session, ["good"] * 12, copies=True)
    for n in range(12):
        session.add(PersonalCopy(id=f"c{n:02}", media_file_id=f"f{n:02}", quark_file_id=f"p{n}", status=CopyStatus.ready))
    await session.commit()
    client = adapter({"good": [f"v{x:02}" for x in range(12)]})
    calls = 0
    async def personal_file(*args):
        nonlocal calls
        calls += 1
        if calls == 5:
            raise asyncio.CancelledError
        return PersonalFile("", "", "", exists=True)
    client.get_personal_file.side_effect = personal_file
    client.validate_personal_file.return_value = MediaValidation("valid", "")
    with pytest.raises(asyncio.CancelledError):
        await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    await session.refresh(state)
    detail = json.loads(state.result_detail)
    assert detail["share_cycle_complete"] and detail["checked_copies"] == 4
    resumed = adapter({})
    resumed.get_personal_file.return_value = PersonalFile("", "", "", exists=True)
    resumed.validate_personal_file.return_value = MediaValidation("valid", "")
    result = await check_resources(session, get_settings(), share_adapter=resumed, copy_adapter=resumed)
    assert result["scan_complete"] and result["checked_copies"] == 12
    resumed.list_share_video_files.assert_not_awaited()
    assert resumed.validate_personal_file.await_count == 8


async def test_provider_outage_preserves_partial_progress_instead_of_reporting_full_completion(session):
    state = await seed(session, [f"{x:02}" for x in range(12)], copies=True)
    session.add(PersonalCopy(id="copy", media_file_id="f00", quark_file_id="personal", status=CopyStatus.ready))
    await session.commit()
    client = adapter({f"{x:02}": TimeoutError("network") for x in range(12)})
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["status"] == "partial" and not result["scan_complete"]
    assert result["checked_shares"] == result["unknown"] == 6
    assert result["invalid_sources"] == 0
    client.get_personal_file.assert_not_awaited()
    await session.refresh(state)
    assert json.loads(state.result_detail)["_share_cursor"].endswith("05")


async def test_unknown_copy_results_scan_all_pages_without_claiming_all_resources_valid(session):
    await seed(session, ["good"] * 12, copies=True)
    for n in range(12):
        session.add(PersonalCopy(id=f"c{n:02}", media_file_id=f"f{n:02}", quark_file_id=f"p{n}", status=CopyStatus.ready))
    await session.commit()
    client = adapter({"good": [f"v{x:02}" for x in range(12)]})
    client.get_personal_file.return_value = PersonalFile("", "", "", exists=True)
    client.validate_personal_file.return_value = MediaValidation("unknown", "network")
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["status"] == "partial" and result["scan_complete"]
    assert result["checked_copies"] == result["unknown"] == 12
    assert result["invalid_copies"] == 0 and result["share_cycle_complete"]


async def test_consecutive_unknown_shares_after_success_do_not_truncate_full_scan(session):
    await seed(session, [f"{x:02}" for x in range(20)])
    client = adapter({f"{x:02}": TimeoutError("unknown share") if 2 <= x < 14 else [f"v{x:02}"] for x in range(20)})
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["scan_complete"] and result["checked_shares"] == 20
    assert result["unknown"] == 12 and result["status"] == "partial"
    assert client.list_share_video_files.await_count == 20


async def test_new_shares_beyond_start_boundary_are_checked_on_next_full_run(session):
    await seed(session, ["00", "01", "02"])
    client = adapter({"00": ["v00"], "01": ["v01"], "02": ["v02"], "99": ["v99"]})
    listing = client.list_share_video_files.side_effect
    async def add_share(source, **kwargs):
        if source.share_url.endswith("/00"):
            session.add(MediaFile(id="new", media_item_id="item", filename="new.mkv", logical_path="STRM/new.strm"))
            session.add(MediaSource(id="new-source", media_file_id="new", provider="quark", share_url="https://pan.quark.cn/s/99", share_file_id="v99"))
            await session.commit()
        return await listing(source, **kwargs)
    client.list_share_video_files.side_effect = add_share
    first = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert first["scan_complete"] and first["checked_shares"] == 3
    client.list_share_video_files.side_effect = listing
    second = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert second["scan_complete"] and second["checked_shares"] == 4


async def test_legacy_rolling_checkpoint_starts_a_new_full_scan(session):
    state = await seed(session, [f"{x:02}" for x in range(12)])
    state.result_detail = json.dumps({"_share_cursor": "https://pan.quark.cn/s/09", "cycle_checked_shares": 10})
    await session.commit()
    client = adapter({f"{x:02}": [f"v{x:02}"] for x in range(12)})
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["scan_complete"] and result["checked_shares"] == 12


async def test_saved_copy_unknown_is_preserved_and_confirmed_invalid_copy_queues_current_repair(session, monkeypatch):
    import internal.playback.resource_check as checks
    await seed(session, ["good", "good"], copies=True)
    for n in range(2):
        session.add(PersonalCopy(id=f"c{n}", media_file_id=f"f{n:02}", quark_file_id=f"p{n}", status=CopyStatus.ready))
    await session.commit()
    client = adapter({"good": ["v00", "v01"]})
    client.get_personal_file.return_value = PersonalFile("", "", "", exists=True)
    client.validate_personal_file.side_effect = [MediaValidation("unknown", "HTTP 403"), MediaValidation("invalid", "PNG")]
    queue = AsyncMock(return_value="job")
    monkeypatch.setattr(checks, "enqueue_playback_repair", queue)
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["invalid_copies"] == 1 and result["unknown"] == 1
    assert (await session.get(PersonalCopy, "c0")).status == CopyStatus.ready
    assert (await session.get(PersonalCopy, "c1")).status == CopyStatus.missing
    assert queue.call_args.args[0] == "f01" and queue.call_args.kwargs == {"resource_only": True}


async def test_disabled_auto_repair_does_not_queue_and_can_be_enabled_later(session, monkeypatch):
    import internal.playback.resource_check as checks
    state = await seed(session, ["expired"])
    state.task_config = json.dumps({"auto_repair": False, "check_saved_copies": False})
    await session.commit()
    client = adapter({"expired": RuntimeError("share expired")})
    queue = AsyncMock(return_value="job")
    monkeypatch.setattr(checks, "enqueue_playback_repair", queue)
    result = await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    assert result["invalid_sources"] == 1
    queue.assert_not_awaited()
    state.task_config = json.dumps({"auto_repair": True, "check_saved_copies": False})
    await session.commit()
    await check_resources(session, get_settings(), share_adapter=client, copy_adapter=client)
    queue.assert_awaited_once()


async def test_task_configuration_is_admin_only_atomic_and_preserves_scan_cursor(client, auth_headers, session):
    await ensure_task_states(session)
    state = await session.get(TaskState, TASK_KEY)
    state.result_detail = json.dumps({"_share_cursor": "private-link", "checked_shares": 4})
    await session.commit()
    path = f"/api/v1/tasks/{TASK_KEY}/schedule"
    config = {"batch_size": 50, "concurrency": 2, "auto_repair": False, "check_saved_copies": True}
    response = await client.patch(path, json={"resource_check": config})
    assert response.status_code == 401
    response = await client.patch(path, headers=auth_headers, json={"resource_check": config, "schedule_type": "cron", "schedule_start_at": "2026-10-12T00:00:00+08:00", "cron_expression": "0 */3 * * *"})
    assert response.status_code == 200
    assert response.json()["resource_check"]["config"] == config
    assert "_share_cursor" not in response.json()["resource_check"]["result"]
    bad = await client.patch(path, headers=auth_headers, json={"resource_check": {**config, "batch_size": 5001}})
    assert bad.status_code == 422
    bad = await client.patch(path, headers=auth_headers, json={"resource_check": {**config, "concurrency": 5}, "schedule_type": "cron", "schedule_start_at": "2026-10-12T00:00:00+08:00", "cron_expression": "60 * * * *"})
    assert bad.status_code == 422
    await session.refresh(state)
    assert json.loads(state.task_config) == config
    assert json.loads(state.result_detail)["_share_cursor"] == "private-link"
