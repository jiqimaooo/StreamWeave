"""Bound concurrent share requests, pace upstream calls, and cool down on 403/429."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager
from typing import Any
from weakref import WeakKeyDictionary

logger = logging.getLogger(__name__)

REQUEST_INTERVAL = 0.6
MAX_ADAPTIVE_INTERVAL = 3.5
SUCCESS_STREAK_TO_DECAY = 10
THROTTLE_BACKOFF_SECONDS: tuple[float, ...] = (15.0, 45.0, 120.0)
THROTTLE_WINDOW_SECONDS = 300.0
THROTTLE_WINDOW_LIMIT = 5
CIRCUIT_OPEN_SECONDS = 300.0
_states: WeakKeyDictionary = WeakKeyDictionary()

# Quark share-page business error codes that definitively indicate one share
# link is dead/banned/locked rather than global API rate-limiting:
# 41004/41006 invalid/expired, 41008 passcode required/wrong,
# 41010 violation, 41011 expired, 41012 cancelled, 41031 sharer banned.
QUARK_SHARE_PERMANENT_CODES: frozenset[int] = frozenset(
    {41004, 41006, 41008, 41009, 41010, 41011, 41012, 41013, 41014, 41015, 41020, 41021, 41031}
)
_QUARK_SHARE_PERMANENT_MESSAGE_RE = re.compile(
    r"(?:分享.*(?:失效|取消|不存在|删除|违规|过期|受限|封禁)|"
    r"(?:取消|删除).*分享|分享者.*封禁|链接查看受限|涉及违规|"
    r"需要提取码|提取码错误|提取码无效|passcode|"
    r"share.*(?:expired|invalid|cancelled|deleted|not\s+found|forbidden))",
    re.I,
)


class QuarkShareUnavailable(RuntimeError):
    pass


class QuarkShareThrottled(QuarkShareUnavailable):
    """Raised when Quark share API repeatedly returns 403/429 and circuit opens."""


class QuarkSharePermanentError(RuntimeError):
    """Raised when Quark explicitly reports one share link as banned/dead/locked."""

    def __init__(
        self,
        message: str,
        *,
        code: int | None = None,
        status_code: int | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.raw_message = message
        detail = message.strip() or "夸克分享链接已失效或受限"
        if code is not None and f"code={code}" not in detail:
            detail = f"{detail} (code={code})"
        super().__init__(detail)


def is_quark_share_permanent_response(status_code: int, data: Any) -> bool:
    """Return True when Quark's JSON body proves a single share link is permanently unusable."""
    if not isinstance(data, dict):
        return False
    raw_code = data.get("code")
    code: int | None = None
    if isinstance(raw_code, int):
        code = raw_code
    elif isinstance(raw_code, str) and raw_code.strip().isdigit():
        code = int(raw_code.strip())
    if code is not None and code != 0:
        if code in QUARK_SHARE_PERMANENT_CODES or 41000 <= code < 41100:
            return True
    message = str(data.get("message") or "").strip()
    if message and _QUARK_SHARE_PERMANENT_MESSAGE_RE.search(message):
        return True
    # Only treat numeric code=404 inside JSON as permanent when Quark also explains it.
    if status_code == 404 and code == 404 and message:
        return True
    return False


def _state() -> dict:
    loop = asyncio.get_running_loop()
    if loop not in _states:
        _states[loop] = {
            "semaphore": asyncio.Semaphore(2),
            "pace": asyncio.Lock(),
            "next_request": 0.0,
            "consecutive_throttles": 0,
            "throttle_timestamps": [],
            "adaptive_interval": REQUEST_INTERVAL,
            "success_streak": 0,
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


def current_request_interval() -> float:
    try:
        state = _state()
    except RuntimeError:
        return REQUEST_INTERVAL
    return max(REQUEST_INTERVAL, float(state["adaptive_interval"]))


def record_share_success() -> None:
    try:
        state = _state()
    except RuntimeError:
        return
    now = time.monotonic()
    # Never let an in-flight 200 or unrelated response clear an active cooldown
    # or open circuit breaker before its deadline actually elapses.
    if now < float(state["circuit_until"]) or now < float(state["cooldown_until"]):
        return
    state["consecutive_throttles"] = 0
    state["cooldown_until"] = 0.0
    state["circuit_until"] = 0.0
    # Keep recent throttle_timestamps intact so intermittent 200/404 responses
    # cannot mask persistent 403/429 throttling inside the sliding window.
    streak = int(state["success_streak"]) + 1
    if streak >= SUCCESS_STREAK_TO_DECAY:
        state["success_streak"] = 0
        state["adaptive_interval"] = max(
            REQUEST_INTERVAL,
            round(float(state["adaptive_interval"]) - 0.3, 3),
        )
    else:
        state["success_streak"] = streak


def record_share_throttle(status_code: int = 403) -> bool:
    """Record a 403/429 throttle event and return True if the circuit breaker opened."""
    try:
        state = _state()
    except RuntimeError:
        return False
    now = time.monotonic()
    count = int(state["consecutive_throttles"]) + 1
    state["consecutive_throttles"] = count
    state["success_streak"] = 0
    window_cutoff = now - THROTTLE_WINDOW_SECONDS
    timestamps = [ts for ts in state["throttle_timestamps"] if ts >= window_cutoff]
    timestamps.append(now)
    state["throttle_timestamps"] = timestamps
    window_count = len(timestamps)
    state["adaptive_interval"] = min(
        MAX_ADAPTIVE_INTERVAL,
        round(max(1.5, float(state["adaptive_interval"]) * 1.5), 3),
    )

    if count > len(THROTTLE_BACKOFF_SECONDS) or window_count >= THROTTLE_WINDOW_LIMIT:
        state["circuit_until"] = max(state["circuit_until"], now + CIRCUIT_OPEN_SECONDS)
        state["cooldown_until"] = max(state["cooldown_until"], state["circuit_until"])
        logger.warning(
            "Quark share API throttled (HTTP %s consecutive=%s window_5m=%s); circuit open for %.0fs (interval=%.2fs)",
            status_code,
            count,
            window_count,
            CIRCUIT_OPEN_SECONDS,
            state["adaptive_interval"],
        )
        return True
    delay = THROTTLE_BACKOFF_SECONDS[count - 1]
    state["cooldown_until"] = max(state["cooldown_until"], now + delay)
    logger.warning(
        "Quark share API throttled (HTTP %s consecutive=%s window_5m=%s); backing off for %.0fs (interval=%.2fs)",
        status_code,
        count,
        window_count,
        delay,
        state["adaptive_interval"],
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
                now = time.monotonic()
                if now < state["circuit_until"]:
                    remaining = int(max(1, round(state["circuit_until"] - now)))
                    raise QuarkShareThrottled(
                        f"夸克分享接口触发风控限流(403/429)，已熔断冷却（剩余约 {remaining} 秒）"
                    )
            interval = max(REQUEST_INTERVAL, float(state["adaptive_interval"]))
            state["next_request"] = time.monotonic() + interval
        yield
