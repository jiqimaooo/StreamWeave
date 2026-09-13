"""Ownership, renewal and fail-closed coordination regressions."""
import asyncio
from contextlib import suppress

import pytest

from internal.common.leases import ActivityLease, LeaseLost, LeaseUnavailable, RedisLease
from apps.api.routes.playback import _ActivePlaybackResponse
from starlette.responses import Response


class CompareRedis:
    """Small Redis protocol fake that deliberately rejects unowned deletion."""
    def __init__(self):
        self.values = {}
        self.eval_calls = []

    async def set(self, key, value, *, nx, px):
        if key in self.values:
            return False
        self.values[key] = value
        return True

    async def exists(self, key):
        return key in self.values

    async def eval(self, script, count, key, token, *args):
        self.eval_calls.append((script, token))
        if self.values.get(key) != token:
            return 0
        if "PEXPIRE" in script:
            return 1
        self.values.pop(key)
        return 1


@pytest.mark.asyncio
async def test_stale_redis_owner_cannot_delete_successor_or_renew_it():
    redis = CompareRedis()
    first = RedisLease(redis, "lease:ownership")
    assert await first.acquire()
    first_token = first.token
    redis.values.clear()  # Redis expiration occurs before the old worker resumes.
    second = RedisLease(redis, "lease:ownership")
    assert await second.acquire()
    assert second.token != first_token
    assert not await first.renew()
    await first.release()
    assert redis.values[second.key] == second.token
    assert await second.renew()
    await second.release()
    assert not await second.is_locked()
    assert all("GET" in script and "ARGV[1]" in script for script, _ in redis.eval_calls)


@pytest.mark.asyncio
async def test_redis_failure_never_falls_back_to_local():
    class BrokenRedis:
        async def set(self, *args, **kwargs):
            raise ConnectionError("offline")
    lock = RedisLease(BrokenRedis(), "lease:no-fallback", allow_local=True)
    with pytest.raises(LeaseUnavailable):
        await lock.acquire()
    assert lock.key not in RedisLease._local
    with pytest.raises(LeaseUnavailable):
        await RedisLease(None, "lease:production").acquire()


@pytest.mark.asyncio
async def test_keepalive_covers_work_longer_than_initial_ttl():
    lease = RedisLease(None, "lease:renewal", ttl=0.09, allow_local=True)
    competitor = RedisLease(None, lease.key, ttl=0.09, allow_local=True)
    assert await lease.acquire()
    async with lease.keepalive():
        await asyncio.sleep(0.25)
        assert not await competitor.acquire()
    await lease.release()
    assert await competitor.acquire()
    await competitor.release()


@pytest.mark.asyncio
async def test_lost_lease_cancels_work_before_it_can_publish():
    lease = RedisLease(None, "lease:fencing", ttl=0.06, allow_local=True)
    assert await lease.acquire()
    published = False
    with pytest.raises(LeaseLost):
        async with lease.keepalive():
            RedisLease._local[lease.key] = ("successor-owner", asyncio.get_running_loop().time() + 10)
            await asyncio.sleep(1)
            published = True
    assert not published
    await lease.release()
    assert RedisLease._local.pop(lease.key)[0] == "successor-owner"


@pytest.mark.asyncio
async def test_hung_redis_renewal_is_bounded_by_lease_ttl():
    redis = CompareRedis()
    lease = RedisLease(redis, "lease:timeout", ttl=0.09)
    assert await lease.acquire()
    async def hangs(*args):
        await asyncio.sleep(5)
    with pytest.raises(LeaseLost):
        async with lease.keepalive():
            redis.eval = hangs
            await asyncio.sleep(1)


@pytest.mark.asyncio
async def test_activity_sessions_release_independently_and_expire():
    first = ActivityLease(None, "playback:active:many", ttl=0.05, allow_local=True)
    second = ActivityLease(None, first.key, ttl=0.05, allow_local=True)
    await first.acquire()
    await second.acquire()
    await first.release()
    assert await second.is_locked()
    await asyncio.sleep(0.07)
    assert not await second.is_locked()
    assert not await second.renew()
    await second.release()


@pytest.mark.asyncio
async def test_stream_response_heartbeat_lives_until_disconnect():
    entered = asyncio.Event()
    class SlowResponse(Response):
        async def __call__(self, scope, receive, send):
            entered.set()
            await asyncio.sleep(10)
    activity = ActivityLease(None, "playback:active:stream", ttl=0.06, allow_local=True)
    await activity.acquire()
    response = _ActivePlaybackResponse(SlowResponse(), activity)
    task = asyncio.create_task(response({}, None, None))
    await entered.wait()
    await asyncio.sleep(0.14)
    assert await activity.is_locked()
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task
    assert not await activity.is_locked()


@pytest.mark.asyncio
async def test_lost_activity_before_asgi_call_closes_unstarted_upstream_once():
    from starlette.responses import StreamingResponse
    from starlette.background import BackgroundTask
    from unittest.mock import AsyncMock
    closed = AsyncMock()
    async def body():
        yield b"video"
    activity = ActivityLease(None, "playback:active:lost-before-send", allow_local=True)
    await activity.acquire()
    response = _ActivePlaybackResponse(StreamingResponse(body(), background=BackgroundTask(closed)), activity)
    await activity.release()  # Lease lost after endpoint constructed/opened its upstream.
    with pytest.raises(LeaseLost):
        await response({}, None, None)
    await response.cleanup()
    closed.assert_awaited_once()


@pytest.mark.asyncio
async def test_lost_activity_after_response_creation_closes_upstream(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from starlette.requests import Request
    from starlette.responses import StreamingResponse
    from starlette.background import BackgroundTask
    from apps.api.routes import playback
    from internal.config.settings import get_settings
    closed = AsyncMock()
    async def body():
        yield b"video"
    upstream_response = StreamingResponse(body(), background=BackgroundTask(closed))
    class LoseAfterBuild(ActivityLease):
        @asynccontextmanager
        async def keepalive(self):
            yield self
            raise LeaseLost("lost after upstream opened")
    monkeypatch.setattr(playback, "ActivityLease", LoseAfterBuild)
    monkeypatch.setattr(playback, "get_effective_settings", AsyncMock(return_value=get_settings()))
    monkeypatch.setattr(playback, "_play_response", AsyncMock(return_value=upstream_response))
    result = await playback.play("lost-after-build", Request({"type": "http", "query_string": b""}),
                                 SimpleNamespace(commit=AsyncMock()), token="TEST_PLAY_TOKEN", redis=None)
    assert result.status_code == 503
    closed.assert_awaited_once()
    assert not await ActivityLease(None, "playback:active:lost-after-build", allow_local=True).is_locked()
