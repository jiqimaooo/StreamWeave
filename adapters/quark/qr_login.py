"""Quark Drive mobile-app QR code login flow for zero-copy cookie onboarding."""

from __future__ import annotations

import json
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import httpx

from internal.common.logging import get_logger
from internal.common.qrcode_svg import render_qr_svg_data_url
from internal.common.redis import get_redis_client
from internal.security.auth import decrypt_secret, encrypt_secret

logger = get_logger(__name__)

QUARK_CAS_BASE = "https://uop.quark.cn"
QUARK_PAN_BASE = "https://pan.quark.cn"
QUARK_DRIVE_BASE = "https://drive-pc.quark.cn"
QUARK_QR_CLIENT_ID = "532"
QUARK_QR_VERSION = "1.2"
QUARK_QR_TTL_SECONDS = 300
_MAX_ACTIVE_SESSIONS = 32

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://pan.quark.cn/",
    "Accept": "application/json, text/plain, */*",
}


def _harvest_cookies(cookies: httpx.Cookies, target: dict[str, str]) -> None:
    """Safely extract cookies across overlapping domains without triggering CookieConflict."""
    for cookie in cookies.jar:
        if cookie.name and cookie.value:
            target[cookie.name] = cookie.value


def build_quark_qr_url(token: str) -> str:
    params = urlencode(
        {
            "token": token,
            "client_id": QUARK_QR_CLIENT_ID,
            "ssb": "weblogin",
            "uc_param_str": "",
            "uc_biz_str": "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0",
        }
    )
    return f"https://su.quark.cn/4_eMHBJ?{params}"


@dataclass
class QuarkQRSession:
    session_id: str
    token: str
    request_id: str
    qr_url: str
    qr_svg_data_url: str
    created_at: float
    expires_at: float
    cookies: dict[str, str]


@dataclass
class QuarkQRPollResult:
    status: str  # pending | confirmed | expired | error
    message: str
    cookie: str | None = None
    nickname: str | None = None


class QuarkQRLoginManager:
    """Manages short-lived Quark QR login sessions (Redis-backed with in-memory fallback)."""

    _REDIS_KEY_PREFIX = "quark:qr_session:"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport
        self._sessions: dict[str, QuarkQRSession] = {}

    def _prune(self, now: float) -> None:
        expired = [sid for sid, sess in self._sessions.items() if now >= sess.expires_at]
        for sid in expired:
            self._sessions.pop(sid, None)
        while len(self._sessions) >= _MAX_ACTIVE_SESSIONS:
            oldest = min(self._sessions.values(), key=lambda s: s.created_at)
            self._sessions.pop(oldest.session_id, None)

    async def _save_session(self, session: QuarkQRSession) -> None:
        self._sessions[session.session_id] = session
        if self.transport is not None:
            return
        client = await get_redis_client()
        if client is None:
            return
        now_wall = time.time()
        ttl = max(10, int(session.expires_at - time.monotonic()))
        payload = json.dumps(
            {
                "session_id": session.session_id,
                "token": session.token,
                "request_id": session.request_id,
                "qr_url": session.qr_url,
                "created_at_wall": now_wall,
                "expires_at_wall": now_wall + ttl,
                "cookies": session.cookies,
            },
            ensure_ascii=False,
        )
        try:
            await client.set(
                f"{self._REDIS_KEY_PREFIX}{session.session_id}",
                encrypt_secret(payload),
                ex=ttl,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to save Quark QR login session to Redis: %s", type(exc).__name__)

    _STORAGE_ERROR = object()

    @staticmethod
    def _parse_status_code(payload: Any) -> int | None:
        if not isinstance(payload, dict):
            return None
        raw = payload.get("status")
        if raw is None or raw == "":
            return 0
        try:
            return int(raw)
        except (TypeError, ValueError):
            return None

    async def _load_session(self, session_id: str) -> QuarkQRSession | object | None:
        now_mono = time.monotonic()
        local = self._sessions.get(session_id)
        if local is not None:
            if now_mono >= local.expires_at:
                self._sessions.pop(session_id, None)
                return None
            return local
        if self.transport is not None:
            return None
        client = await get_redis_client()
        if client is None:
            return None
        try:
            raw = await client.get(f"{self._REDIS_KEY_PREFIX}{session_id}")
            if not raw:
                return None
            data = json.loads(decrypt_secret(raw if isinstance(raw, str) else raw.decode("utf-8")))
            now_wall = time.time()
            remaining = float(data.get("expires_at_wall", 0)) - now_wall
            if remaining <= 0:
                return None
            age = max(0.0, now_wall - float(data.get("created_at_wall", now_wall)))
            session = QuarkQRSession(
                session_id=str(data["session_id"]),
                token=str(data["token"]),
                request_id=str(data["request_id"]),
                qr_url=str(data["qr_url"]),
                qr_svg_data_url="",
                created_at=now_mono - age,
                expires_at=now_mono + remaining,
                cookies=dict(data.get("cookies") or {}),
            )
            self._sessions[session_id] = session
            return session
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to load Quark QR login session from Redis session_id=%s: %s",
                session_id,
                type(exc).__name__,
            )
            return self._STORAGE_ERROR

    async def _delete_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        if self.transport is not None:
            return
        client = await get_redis_client()
        if client is None:
            return
        try:
            await client.delete(f"{self._REDIS_KEY_PREFIX}{session_id}")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to delete Quark QR login session from Redis: %s", type(exc).__name__)

    async def start_session(self) -> QuarkQRSession:
        now = time.monotonic()
        self._prune(now)
        request_id = str(uuid.uuid4())
        async with httpx.AsyncClient(
            headers=_BROWSER_HEADERS,
            timeout=15.0,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            resp = await client.get(
                f"{QUARK_CAS_BASE}/cas/ajax/getTokenForQrcodeLogin",
                params={
                    "client_id": QUARK_QR_CLIENT_ID,
                    "v": QUARK_QR_VERSION,
                    "request_id": request_id,
                },
            )
            resp.raise_for_status()
            try:
                payload = resp.json()
            except ValueError as exc:
                raise RuntimeError("夸克二维码接口返回非 JSON 响应，请稍后重试") from exc
            session_cookies: dict[str, str] = {}
            _harvest_cookies(resp.cookies, session_cookies)
            _harvest_cookies(client.cookies, session_cookies)
        status_code = self._parse_status_code(payload)
        if status_code != 2000000:
            msg = payload.get("message") or payload.get("status") if isinstance(payload, dict) else "响应格式异常"
            raise RuntimeError(f"获取夸克登录二维码失败：{msg}")
        token = str(((payload.get("data") or {}).get("members") or {}).get("token") or "").strip()
        if not token:
            raise RuntimeError("夸克二维码接口未返回有效 token")

        qr_url = build_quark_qr_url(token)
        qr_svg_data_url = render_qr_svg_data_url(qr_url)
        session = QuarkQRSession(
            session_id=secrets.token_urlsafe(16),
            token=token,
            request_id=request_id,
            qr_url=qr_url,
            qr_svg_data_url=qr_svg_data_url,
            created_at=now,
            expires_at=now + QUARK_QR_TTL_SECONDS,
            cookies=session_cookies,
        )
        await self._save_session(session)
        return session

    async def poll_session(self, session_id: str) -> QuarkQRPollResult:
        now = time.monotonic()
        session = await self._load_session(session_id)
        if session is self._STORAGE_ERROR:
            return QuarkQRPollResult(
                status="error",
                message="扫码会话存储暂时不可用，请稍后重试",
            )
        if not isinstance(session, QuarkQRSession) or now >= session.expires_at:
            await self._delete_session(session_id)
            return QuarkQRPollResult(status="expired", message="二维码已过期，请点击刷新重新扫码")

        async with httpx.AsyncClient(
            headers=_BROWSER_HEADERS,
            cookies=session.cookies,
            timeout=15.0,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            resp = await client.get(
                f"{QUARK_CAS_BASE}/cas/ajax/getServiceTicketByQrcodeToken",
                params={
                    "client_id": QUARK_QR_CLIENT_ID,
                    "v": QUARK_QR_VERSION,
                    "token": session.token,
                    "request_id": str(uuid.uuid4()),
                },
            )
            resp.raise_for_status()
            _harvest_cookies(resp.cookies, session.cookies)
            _harvest_cookies(client.cookies, session.cookies)
            try:
                payload = resp.json()
            except ValueError:
                return QuarkQRPollResult(
                    status="error",
                    message="夸克扫码接口返回非 JSON 响应，请稍后重试",
                )
            code = self._parse_status_code(payload)
            if code is None:
                return QuarkQRPollResult(
                    status="error",
                    message="夸克扫码返回状态格式异常，请稍后重试",
                )

            if code == 50004001:
                await self._save_session(session)
                return QuarkQRPollResult(status="pending", message="等待夸克 App 扫码并确认登录…")
            if code == 50004002:
                if now - session.created_at < 3.0:
                    await self._save_session(session)
                    return QuarkQRPollResult(status="pending", message="等待夸克 App 扫码并确认登录…")
                await self._delete_session(session_id)
                return QuarkQRPollResult(status="expired", message="二维码已失效，请重新生成")
            if code != 2000000:
                return QuarkQRPollResult(
                    status="error",
                    message=f"夸克扫码状态异常（{code}）：{payload.get('message') or '请重试'}",
                )

            service_ticket = str(
                ((payload.get("data") or {}).get("members") or {}).get("service_ticket") or ""
            ).strip()
            if not service_ticket:
                return QuarkQRPollResult(status="error", message="未获取到夸克登录票据，请重新扫码")

            cookie_jar: dict[str, str] = {}

            def harvest(response: httpx.Response) -> None:
                _harvest_cookies(response.cookies, cookie_jar)
                _harvest_cookies(client.cookies, cookie_jar)

            info_resp = await client.get(
                f"{QUARK_PAN_BASE}/account/info",
                params={"st": service_ticket, "lw": "scan"},
            )
            info_resp.raise_for_status()
            harvest(info_resp)

            nickname: str | None = None
            try:
                info_json = info_resp.json()
                nickname = str((info_json.get("data") or {}).get("nickname") or "").strip() or None
            except Exception:  # noqa: BLE001
                nickname = None

            # Trigger drive-pc endpoint so Quark issues the __puus drive session cookie.
            try:
                drive_resp = await client.get(
                    f"{QUARK_DRIVE_BASE}/1/clouddrive/file/sort",
                    params={
                        "pr": "ucpro",
                        "fr": "pc",
                        "uc_param_str": "",
                        "pdir_fid": "0",
                        "_page": "1",
                        "_size": "1",
                    },
                )
                harvest(drive_resp)
            except Exception:  # noqa: BLE001
                pass

            if not cookie_jar:
                return QuarkQRPollResult(
                    status="error",
                    message="登录已确认但未捕获到有效 Cookie，请重试或手动粘贴 Cookie",
                )

            cookie_str = "; ".join(f"{k}={v}" for k, v in cookie_jar.items())
            await self._delete_session(session_id)
            label = f"（{nickname}）" if nickname else ""
            return QuarkQRPollResult(
                status="confirmed",
                message=f"夸克扫码登录成功{label}，Cookie 已自动加密保存！",
                cookie=cookie_str,
                nickname=nickname,
            )


quark_qr_manager = QuarkQRLoginManager()
