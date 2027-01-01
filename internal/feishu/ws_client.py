"""Async Feishu WebSocket long-connection client (zero external SDK dependency)."""

from __future__ import annotations

import asyncio
import base64
from contextlib import suppress
import inspect
import json
import time
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlparse

import httpx
import websockets

from internal.common.logging import get_logger
from internal.feishu.client import DEFAULT_FEISHU_API_BASE
from internal.feishu.proto import (
    FRAME_TYPE_CONTROL,
    FRAME_TYPE_DATA,
    Frame,
    Header,
    decode_frame,
    encode_frame,
)

logger = get_logger("feishu_ws")

GEN_ENDPOINT_URI = "/callback/ws/endpoint"
HEADER_TYPE = "type"
HEADER_MESSAGE_ID = "message_id"
HEADER_SUM = "sum"
HEADER_SEQ = "seq"
HEADER_BIZ_RT = "biz_rt"

FEISHU_STATUS_REDIS_KEY = "feishu:bot:status"

EventCallback = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any] | None]]


def _ws_connect_kwargs() -> dict[str, Any]:
    params = inspect.signature(websockets.connect).parameters
    kwargs: dict[str, Any] = {"open_timeout": 15, "close_timeout": 5}
    if "proxy" in params:
        kwargs["proxy"] = None
    return kwargs


async def fetch_ws_endpoint(
    app_id: str,
    app_secret: str,
    *,
    api_base: str = DEFAULT_FEISHU_API_BASE,
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[str, int, dict[str, Any]]:
    """Negotiate the dynamic Feishu WebSocket URL, service_id, and ClientConfig."""
    url = f"{(api_base or DEFAULT_FEISHU_API_BASE).rstrip('/')}{GEN_ENDPOINT_URI}"
    async with httpx.AsyncClient(
        transport=transport,
        timeout=15.0,
        follow_redirects=False,
        trust_env=False,
    ) as client:
        response = await client.post(
            url,
            json={"AppID": app_id.strip(), "AppSecret": app_secret.strip()},
            headers={"locale": "zh"},
        )
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"飞书长连接协商失败：HTTP {response.status_code}")
    body = response.json()
    if body.get("code") != 0:
        raise RuntimeError(f"飞书长连接鉴权失败({body.get('code')})：{body.get('msg') or '请检查 App ID/Secret 与长连接订阅配置'}")
    data = body.get("data") or {}
    ws_url = str(data.get("URL") or "").strip()
    if not ws_url:
        raise RuntimeError("飞书未返回有效的长连接地址")
    qs = parse_qs(urlparse(ws_url).query)
    service_id_raw = (qs.get("service_id") or ["0"])[0]
    try:
        service_id = int(service_id_raw)
    except ValueError:
        service_id = 0
    client_config = data.get("ClientConfig") or {}
    return ws_url, service_id, client_config


class FragmentAssembler:
    """Reassemble multi-frame pbbp2 payloads with bounded TTL cleanup."""

    def __init__(self, ttl_seconds: float = 30.0) -> None:
        self.ttl_seconds = ttl_seconds
        self._buckets: dict[str, tuple[float, int, dict[int, bytes]]] = {}

    def add(self, message_id: str, total: int, seq: int, chunk: bytes) -> bytes | None:
        now = time.monotonic()
        self._prune(now)
        if total <= 1:
            return chunk
        if not message_id or total > 64 or seq < 0 or seq >= total:
            return None
        entry = self._buckets.get(message_id)
        if entry is None:
            if len(self._buckets) >= 256:
                oldest_key = min(self._buckets, key=lambda k: self._buckets[k][0])
                self._buckets.pop(oldest_key, None)
            parts: dict[int, bytes] = {seq: chunk}
            self._buckets[message_id] = (now, total, parts)
        else:
            _, stored_total, parts = entry
            if stored_total != total or seq >= stored_total:
                return None
            parts[seq] = chunk
        if len(parts) < total:
            return None
        self._buckets.pop(message_id, None)
        return b"".join(parts.get(idx, b"") for idx in range(total))

    def _prune(self, now: float) -> None:
        expired = [k for k, (ts, _, _) in self._buckets.items() if now - ts > self.ttl_seconds]
        for k in expired:
            self._buckets.pop(k, None)


class FeishuWSClient:
    """Persistent WebSocket client for Feishu events and card callbacks."""

    def __init__(
        self,
        app_id: str,
        app_secret: str,
        on_event: EventCallback,
        *,
        api_base: str = DEFAULT_FEISHU_API_BASE,
        redis=None,
    ) -> None:
        self.app_id = app_id.strip()
        self.app_secret = app_secret.strip()
        self.api_base = (api_base or DEFAULT_FEISHU_API_BASE).strip().rstrip("/")
        self.on_event = on_event
        self.redis = redis
        self.ping_interval = 120
        self.reconnect_interval = 15
        self._assembler = FragmentAssembler()
        self._send_lock = asyncio.Lock()
        self._connected_at: str | None = None
        self._last_pong_at: str | None = None
        self._last_pong_mono: float = 0.0
        self._bg_tasks: set[asyncio.Task] = set()
        self._max_data_tasks = 64
        self._max_bg_tasks = 64
        self._bg_task_timeout_seconds = 60.0

    async def _publish_status(self, *, connected: bool, error: str | None = None) -> None:
        if self.redis is None:
            return
        payload = {
            "connected": connected,
            "app_id": self.app_id,
            "connected_at": self._connected_at,
            "last_pong_at": self._last_pong_at,
            "last_error": error,
            "updated_at": int(time.time()),
        }
        try:
            await self.redis.set(
                FEISHU_STATUS_REDIS_KEY,
                json.dumps(payload, ensure_ascii=False),
                ex=max(180, self.ping_interval * 2),
            )
        except Exception:  # noqa: BLE001
            pass

    def _apply_client_config(self, cfg: dict[str, Any]) -> None:
        if not isinstance(cfg, dict):
            return
        ping = cfg.get("PingInterval")
        if isinstance(ping, int) and 10 <= ping <= 600:
            self.ping_interval = ping
        recon = cfg.get("ReconnectInterval")
        if isinstance(recon, int) and 5 <= recon <= 300:
            self.reconnect_interval = recon

    async def _send_frame(self, ws, frame: Frame) -> None:
        raw = encode_frame(frame)
        async with self._send_lock:
            await ws.send(raw)

    async def _ping_loop(self, ws, service_id: int, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=self.ping_interval)
                return
            except TimeoutError:
                pass
            pong_deadline = max(self.ping_interval * 2.5, 90.0)
            if self._last_pong_mono > 0 and (time.monotonic() - self._last_pong_mono) > pong_deadline:
                raise ConnectionError(f"Feishu WS pong timeout after {int(time.monotonic() - self._last_pong_mono)}s")
            frame = Frame(
                seq_id=0,
                log_id=0,
                service=service_id,
                method=FRAME_TYPE_CONTROL,
                headers=[Header(key=HEADER_TYPE, value="ping")],
            )
            await asyncio.wait_for(self._send_frame(ws, frame), timeout=10.0)

    async def _handle_control_frame(self, frame: Frame) -> None:
        msg_type = (frame.header_value(HEADER_TYPE) or "").lower()
        if msg_type == "pong":
            self._last_pong_mono = time.monotonic()
            self._last_pong_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            if frame.payload:
                with suppress(Exception):
                    self._apply_client_config(json.loads(frame.payload.decode("utf-8", errors="replace")))
            await self._publish_status(connected=True)

    async def _handle_data_frame(self, ws, frame: Frame) -> None:
        msg_type = (frame.header_value(HEADER_TYPE) or "").lower()
        msg_id = frame.header_value(HEADER_MESSAGE_ID) or ""
        try:
            total = int(frame.header_value(HEADER_SUM) or "1")
            seq = int(frame.header_value(HEADER_SEQ) or "0")
        except ValueError:
            total, seq = 1, 0

        payload_bytes = self._assembler.add(msg_id, total, seq, frame.payload)
        if payload_bytes is None:
            return

        start_ms = int(round(time.time() * 1000))
        resp_obj: dict[str, Any] = {"code": 200}
        try:
            parsed = json.loads(payload_bytes.decode("utf-8"))
            if msg_type in {"event", "card"}:
                handler_task = asyncio.create_task(self.on_event(msg_type, parsed))
                done, _ = await asyncio.wait({handler_task}, timeout=2.5)
                if handler_task in done:
                    result = handler_task.result()
                    if isinstance(result, dict):
                        encoded = base64.b64encode(
                            json.dumps(result, ensure_ascii=False).encode("utf-8")
                        ).decode("ascii")
                        resp_obj["data"] = encoded
                else:
                    # Send 200 ACK promptly to prevent Feishu retry storms while letting
                    # the in-flight handler finish in the background with a bounded lifetime.
                    if len(self._bg_tasks) >= self._max_bg_tasks:
                        handler_task.cancel()
                        with suppress(asyncio.CancelledError, Exception):
                            await handler_task
                        logger.warning(
                            "Feishu WS background task cap reached (%d); cancelled slow handler type=%s msg_id=%s",
                            self._max_bg_tasks,
                            msg_type,
                            msg_id,
                        )
                    else:
                        async def _guard_bg(
                            task: asyncio.Task,
                            _type: str = msg_type,
                            _mid: str = msg_id,
                        ) -> None:
                            try:
                                await asyncio.wait_for(
                                    task, timeout=self._bg_task_timeout_seconds
                                )
                            except asyncio.TimeoutError:
                                task.cancel()
                                with suppress(asyncio.CancelledError, Exception):
                                    await task
                                logger.warning(
                                    "Feishu WS background handler timed out after %.0fs type=%s msg_id=%s",
                                    self._bg_task_timeout_seconds,
                                    _type,
                                    _mid,
                                )
                            except asyncio.CancelledError:
                                task.cancel()
                                with suppress(asyncio.CancelledError, Exception):
                                    await task
                                raise
                            except Exception as exc:  # noqa: BLE001
                                logger.warning(
                                    "Feishu WS background handler failed type=%s msg_id=%s: %s",
                                    _type,
                                    _mid,
                                    exc,
                                )

                        bg_wrapper = asyncio.create_task(_guard_bg(handler_task))
                        self._bg_tasks.add(bg_wrapper)
                        bg_wrapper.add_done_callback(self._bg_tasks.discard)
                        logger.warning(
                            "Feishu WS event handler exceeded 2.5s ACK guard; continuing in background type=%s msg_id=%s",
                            msg_type,
                            msg_id,
                        )
        except Exception as exc:  # noqa: BLE001
            logger.exception("Feishu WS data frame error type=%s msg_id=%s: %s", msg_type, msg_id, exc)
            resp_obj = {"code": 500}

        elapsed_ms = max(0, int(round(time.time() * 1000)) - start_ms)
        ack_frame = Frame(
            seq_id=frame.seq_id,
            log_id=frame.log_id,
            service=frame.service,
            method=frame.method,
            headers=list(frame.headers) + [Header(key=HEADER_BIZ_RT, value=str(elapsed_ms))],
            payload_encoding=frame.payload_encoding,
            payload_type=frame.payload_type,
            payload=json.dumps(resp_obj, ensure_ascii=False).encode("utf-8"),
            log_id_new=frame.log_id_new,
        )
        await self._send_frame(ws, ack_frame)

    async def run_once(self, stop_event: asyncio.Event) -> None:
        """Connect once and pump frames until disconnected or stop_event is set."""
        ws_url, service_id, client_cfg = await fetch_ws_endpoint(
            self.app_id, self.app_secret, api_base=self.api_base
        )
        self._apply_client_config(client_cfg)
        logger.info("Connecting Feishu WS long connection service_id=%s ping=%ss", service_id, self.ping_interval)
        async with websockets.connect(ws_url, **_ws_connect_kwargs()) as ws:
            self._connected_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            self._last_pong_at = self._connected_at
            self._last_pong_mono = time.monotonic()
            await self._publish_status(connected=True)
            ping_task = asyncio.create_task(self._ping_loop(ws, service_id, stop_event))
            stop_waiter = asyncio.create_task(stop_event.wait())
            data_tasks: set[asyncio.Task] = set()
            try:
                while not stop_event.is_set():
                    recv_task = asyncio.create_task(ws.recv())
                    done, _ = await asyncio.wait(
                        {recv_task, stop_waiter, ping_task},
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if stop_waiter in done:
                        recv_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await recv_task
                        break
                    if ping_task in done:
                        recv_task.cancel()
                        with suppress(asyncio.CancelledError):
                            await recv_task
                        # Re-raise ping/pong timeout or send error so outer loop reconnects.
                        ping_task.result()
                        break
                    raw = recv_task.result()
                    if not isinstance(raw, (bytes, bytearray)):
                        continue
                    try:
                        frame = decode_frame(bytes(raw))
                    except ValueError as exc:
                        logger.warning("Dropped malformed Feishu WS frame (%d bytes): %s", len(raw), exc)
                        continue
                    if frame.method == FRAME_TYPE_CONTROL:
                        await self._handle_control_frame(frame)
                    elif frame.method == FRAME_TYPE_DATA:
                        if len(data_tasks) >= self._max_data_tasks:
                            logger.warning(
                                "Feishu WS concurrent data frame limit reached (%d); dropping frame seq=%s",
                                self._max_data_tasks,
                                frame.seq_id,
                            )
                            continue
                        task = asyncio.create_task(self._safe_handle_data(ws, frame))
                        data_tasks.add(task)
                        task.add_done_callback(data_tasks.discard)
            finally:
                ping_task.cancel()
                stop_waiter.cancel()
                for dt in list(data_tasks):
                    dt.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await ping_task
                with suppress(asyncio.CancelledError, Exception):
                    await stop_waiter
                if data_tasks:
                    await asyncio.gather(*data_tasks, return_exceptions=True)
                if stop_event.is_set() and self._bg_tasks:
                    pending_bg = list(self._bg_tasks)
                    _, still_running = await asyncio.wait(pending_bg, timeout=3.0)
                    for bg in still_running:
                        bg.cancel()
                    if still_running:
                        await asyncio.gather(*still_running, return_exceptions=True)
                await self._publish_status(connected=False)

    async def _safe_handle_data(self, ws, frame: Frame) -> None:
        try:
            await self._handle_data_frame(ws, frame)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Feishu WS ACK send failed: %s", exc)
