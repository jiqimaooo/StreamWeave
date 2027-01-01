"""Owned, renewable Redis leases; local leases require explicit test/development opt-in."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
import secrets
import time


class LeaseUnavailable(RuntimeError):
    """The coordination backend cannot safely grant or verify ownership."""


class LeaseLost(LeaseUnavailable):
    """The protected operation no longer owns its lease."""


class RedisLease:
    _local: dict[str, tuple[str, float]] = {}
    _RENEW = """if redis.call('GET', KEYS[1]) == ARGV[1] then
        return redis.call('PEXPIRE', KEYS[1], ARGV[2]) else return 0 end"""
    _RELEASE = """if redis.call('GET', KEYS[1]) == ARGV[1] then
        return redis.call('DEL', KEYS[1]) else return 0 end"""

    def __init__(self, redis, key: str, *, ttl: float = 120, allow_local: bool = False):
        if ttl <= 0:
            raise ValueError("Lease TTL must be positive")
        self.redis = redis
        self.key = key
        self.ttl = ttl
        self.allow_local = allow_local
        self.token: str | None = None

    async def _call(self, name: str, *args, **kwargs):
        try:
            async with asyncio.timeout(min(10, self.ttl / 3)):
                return await getattr(self.redis, name)(*args, **kwargs)
        except Exception as exc:
            raise LeaseUnavailable("Redis coordination unavailable") from exc

    def _require_local(self):
        if not self.allow_local:
            raise LeaseUnavailable("Redis is required for coordination")

    async def acquire(self) -> bool:
        if self.token is not None:
            raise RuntimeError("Lease instance already owns an acquisition")
        token = secrets.token_urlsafe(24)
        if self.redis is not None:
            try:
                acquired = bool(
                    await self._call(
                        "set",
                        self.key,
                        token,
                        nx=True,
                        px=max(1, int(self.ttl * 1000)),
                    )
                )
            except BaseException:
                # If SET succeeded on Redis right before client timeout, release our own token best-effort.
                with suppress(Exception):
                    async with asyncio.timeout(1.0):
                        await self.redis.eval(self._RELEASE, 1, self.key, token)
                raise
        else:
            self._require_local()
            entry = self._local.get(self.key)
            acquired = entry is None or entry[1] <= time.monotonic()
            if acquired:
                self._local[self.key] = (token, time.monotonic() + self.ttl)
        if acquired:
            self.token = token
        return acquired

    async def renew(self) -> bool:
        if self.token is None:
            return False
        if self.redis is not None:
            return bool(await self._call("eval", self._RENEW, 1, self.key, self.token, max(1, int(self.ttl * 1000))))
        self._require_local()
        entry = self._local.get(self.key)
        if entry is None or entry[0] != self.token or entry[1] <= time.monotonic():
            return False
        self._local[self.key] = (self.token, time.monotonic() + self.ttl)
        return True

    async def assert_owned(self) -> None:
        if not await self.renew():
            raise LeaseLost("Resource lease was lost")

    async def release(self) -> None:
        token, self.token = self.token, None
        if token is None:
            return
        if self.redis is not None:
            await self._call("eval", self._RELEASE, 1, self.key, token)
        else:
            self._require_local()
            entry = self._local.get(self.key)
            if entry and entry[0] == token:
                self._local.pop(self.key, None)

    async def is_locked(self) -> bool:
        if self.redis is not None:
            return bool(await self._call("exists", self.key))
        self._require_local()
        entry = self._local.get(self.key)
        return bool(entry and entry[1] > time.monotonic())

    @asynccontextmanager
    async def keepalive(self):
        await self.assert_owned()
        owner = asyncio.current_task()
        lost = False

        async def heartbeat():
            nonlocal lost
            try:
                while True:
                    await asyncio.sleep(self.ttl / 3)
                    try:
                        await self.assert_owned()
                    except LeaseLost:
                        raise
                    except LeaseUnavailable:
                        await asyncio.sleep(min(1.0, max(0.05, self.ttl / 6)))
                        await self.assert_owned()
            except LeaseUnavailable:
                lost = True
                owner.cancel()

        task = asyncio.create_task(heartbeat(), name=f"lease:{self.key}")
        try:
            yield self
            if lost:
                raise LeaseLost("Resource lease was lost")
            await self.assert_owned()
        except asyncio.CancelledError:
            if lost and owner.uncancel() == 0:
                raise LeaseLost("Resource lease was lost") from None
            raise
        finally:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


class ActivityLease(RedisLease):
    """Multiple independently owned stream heartbeats, indexed per media file."""
    _members: dict[str, dict[str, float]] = {}
    _ACQUIRE = """local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
        local ttl=tonumber(ARGV[2])
        redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
        redis.call('ZADD',KEYS[1],now+ttl,ARGV[1])
        local cur=redis.call('PTTL',KEYS[1])
        if cur > ttl then ttl = cur end
        redis.call('PEXPIRE',KEYS[1],ttl); return 1"""
    _RENEW_ACTIVITY = """local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
        local score=redis.call('ZSCORE',KEYS[1],ARGV[1])
        if not score or tonumber(score)<=now then return 0 end
        local ttl=tonumber(ARGV[2])
        redis.call('ZADD',KEYS[1],now+ttl,ARGV[1])
        local cur=redis.call('PTTL',KEYS[1])
        if cur > ttl then ttl = cur end
        redis.call('PEXPIRE',KEYS[1],ttl); return 1"""
    _ACTIVE = """local t=redis.call('TIME'); local now=t[1]*1000+math.floor(t[2]/1000)
        redis.call('ZREMRANGEBYSCORE',KEYS[1],'-inf',now)
        return redis.call('ZCARD',KEYS[1])"""

    async def acquire(self) -> bool:
        if self.token is not None:
            raise RuntimeError("Activity lease already acquired")
        token = secrets.token_urlsafe(24)
        if self.redis is not None:
            try:
                await self._call(
                    "eval",
                    self._ACQUIRE,
                    1,
                    self.key,
                    token,
                    max(1, int(self.ttl * 1000)),
                )
            except BaseException:
                # Clean up a potentially committed ZADD if EVAL timed out before returning.
                with suppress(Exception):
                    async with asyncio.timeout(1.0):
                        await self.redis.zrem(self.key, token)
                raise
        else:
            self._require_local()
            self._members.setdefault(self.key, {})[token] = time.monotonic() + self.ttl
        self.token = token
        return True

    async def renew(self) -> bool:
        if self.token is None:
            return False
        if self.redis is not None:
            return bool(await self._call("eval", self._RENEW_ACTIVITY, 1, self.key, self.token, max(1, int(self.ttl * 1000))))
        self._require_local()
        members = self._members.get(self.key, {})
        if members.get(self.token, 0) <= time.monotonic():
            return False
        members[self.token] = time.monotonic() + self.ttl
        return True

    async def release(self) -> None:
        token, self.token = self.token, None
        if token is None:
            return
        if self.redis is not None:
            await self._call("zrem", self.key, token)
        else:
            self._require_local()
            members = self._members.get(self.key, {})
            members.pop(token, None)
            if not members:
                self._members.pop(self.key, None)

    async def is_locked(self) -> bool:
        if self.redis is not None:
            return bool(await self._call("eval", self._ACTIVE, 1, self.key))
        self._require_local()
        members = self._members.get(self.key, {})
        now = time.monotonic()
        for token in list(members):
            if members[token] <= now:
                members.pop(token)
        if not members:
            self._members.pop(self.key, None)
        return bool(members)
