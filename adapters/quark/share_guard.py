"""Bound concurrent share requests, pace upstream calls, and cool down on 403/429."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager
from weakref import WeakKeyDictionary

logger = logging.getLogger(__name__)

REQUEST_INTERVAL = 0.6
THROTTLE_BACKOFF_SECONDS: tuple[float, ...] = (15.0, 45.0, 120.0)
CIRCUIT_OPEN_SECONDS = 300.0
_states: WeakKeyDictionary = WeakKeyDictionary()


class QuarkShareUnavailable(RuntimeError):
    pass


class QuarkShareThrottled(QuarkShareUnavailable):
    """Raised when Quark share API repeatedly returns 403/429 and circuit opens."""


def _state() -> dict:
    loop = asyncio.get_running_loop()
    if loop not in _states:
        _states[loop] = {
            "semaphore": asyncio.Semaphore(2),
            "pace": asyncio.Lock(),
            "next_request": 0.0,
            "consecutive_throttles": 0,
            "cooldown_until": 0.0,
            "circuit_until": 0.0,
        }
    return _states[loop]


def reset_share_guard() -> None:
    """Reset per-loop throttle and circuit-breaker state (primarily for tests)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    _states.pop(loop, None)


def is_share_circuit_open() -> bool:
    try:
        state = _state()
    except RuntimeError:
        return False
    return time.monotonic() < state["circuit_until"]


def share_circuit_remaining_seconds() -> float:
    try:
        state = _state()
    except RuntimeError:
        return 0.0
    return max(0.0, state["circuit_until"] - time.monotonic())


def record_share_success() -> None:
    try:
        state = _state()
    except RuntimeError:
        return
    state["consecutive_throttles"] = 0
    state["cooldown_until"] = 0.0
    state["circuit_until"] = 0.0


def record_share_throttle(status_code: int = 403) -> bool:
    """Record a 403/429 throttle event and return True if the circuit breaker opened."""
    try:
        state = _state()
    except RuntimeError:
        return False
    now = time.monotonic()
    count = int(state["consecutive_throttles"]) + 1
    state["consecutive_throttles"] = count
    if count > len(THROTTLE_BACKOFF_SECONDS):
        state["circuit_until"] = max(state["circuit_until"], now + CIRCUIT_OPEN_SECONDS)
        state["cooldown_until"] = max(state["cooldown_until"], state["circuit_until"])
        logger.warning(
            "Quark share API throttled (HTTP %s x%s); circuit open for %.0fs",
            status_code,
            count,
            CIRCUIT_OPEN_SECONDS,
        )
        return True
    delay = THROTTLE_BACKOFF_SECONDS[count - 1]
    state["cooldown_until"] = max(state["cooldown_until"], now + delay)
    logger.warning(
        "Quark share API throttled (HTTP %s x%s); backing off for %.0fs",
        status_code,
        count,
        delay,
    )
    return False


@asynccontextmanager
async def share_request():
    state = _state()
    now = time.monotonic()
    if now < state["circuit_until"]:
        remaining = int(max(1, round(state["circuit_until"] - now)))
        raise QuarkShareThrottled(
            f"夸克分享接口触发风控限流(403/429)，已熔断冷却（剩余约 {remaining} 秒）"
        )
    if now < state["cooldown_until"]:
        await asyncio.sleep(state["cooldown_until"] - now)
        now = time.monotonic()
        if now < state["circuit_until"]:
            remaining = int(max(1, round(state["circuit_until"] - now)))
            raise QuarkShareThrottled(
                f"夸克分享接口触发风控限流(403/429)，已熔断冷却（剩余约 {remaining} 秒）"
            )
    async with state["semaphore"]:
        async with state["pace"]:
            now = time.monotonic()
            if now < state["circuit_until"]:
                remaining = int(max(1, round(state["circuit_until"] - now)))
                raise QuarkShareThrottled(
                    f"夸克分享接口触发风控限流(403/429)，已熔断冷却（剩余约 {remaining} 秒）"
                )
            wait_until = max(state["next_request"], state["cooldown_until"])
            if wait_until > now:
                await asyncio.sleep(wait_until - now)
            state["next_request"] = time.monotonic() + REQUEST_INTERVAL
        yield
