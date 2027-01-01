"""Douban mobile-app QR code login flow for zero-copy cookie and UID onboarding."""

from __future__ import annotations

from dataclasses import dataclass
import html
import json
import re
import secrets
import time
from urllib.parse import urlsplit

import httpx

from internal.common.qrcode_svg import render_qr_svg_data_url
from internal.common.redis import get_redis_client
from internal.security.auth import decrypt_secret, encrypt_secret

DOUBAN_ACCOUNTS_BASE = "https://accounts.douban.com"
DOUBAN_WEB_BASE = "https://www.douban.com"
DOUBAN_QR_TTL_SECONDS = 300
_MAX_ACTIVE_SESSIONS = 32

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": f"{DOUBAN_ACCOUNTS_BASE}/passport/login_popup?login_source=anony",
    "Origin": DOUBAN_ACCOUNTS_BASE,
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "X-Requested-With": "XMLHttpRequest",
}
_PEOPLE_UID_RE = re.compile(r"/people/([^/?#]+)", re.I)
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.I | re.S)


def _harvest_cookies(cookies: httpx.Cookies, target: dict[str, str]) -> None:
    """Safely extract cookies across subdomains without triggering CookieConflict."""
    for cookie in cookies.jar:
        if cookie.name and cookie.value:
            target[cookie.name] = cookie.value


def extract_uid_from_dbcl2(dbcl2: str | None) -> str | None:
    """Extract numeric Douban user ID from a dbcl2 cookie value such as '\"123456:token\"'."""
    raw = str(dbcl2 or "").strip().strip('"').strip("'")
    if ":" not in raw:
        return None
    uid = raw.split(":", 1)[0].strip()
    return uid if uid.isdigit() else None


@dataclass
class DoubanQRSession:
    session_id: str
    code: str
    login_url: str
    qr_svg_data_url: str
    created_at: float
    expires_at: float
    cookies: dict[str, str]
    emby_user_id: str | None = None
    emby_user_name: str | None = None


@dataclass
class DoubanQRPollResult:
    status: str  # pending | scanned | confirmed | expired | cancelled | error
    message: str
    cookie: str | None = None
    user_id: str | None = None
    nickname: str | None = None
    emby_user_id: str | None = None
    emby_user_name: str | None = None


class DoubanQRLoginManager:
    """Manages short-lived Douban QR login sessions (Redis-backed with in-memory fallback)."""

    _REDIS_KEY_PREFIX = "douban:qr_session:"

    def __init__(self, *, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.transport = transport
        self._sessions: dict[str, DoubanQRSession] = {}

    def _prune(self, now: float) -> None:
        expired = [sid for sid, sess in self._sessions.items() if now >= sess.expires_at]
        for sid in expired:
            self._sessions.pop(sid, None)
        while len(self._sessions) >= _MAX_ACTIVE_SESSIONS:
            oldest = min(self._sessions.values(), key=lambda s: s.created_at)
            self._sessions.pop(oldest.session_id, None)

    async def _save_session(self, session: DoubanQRSession) -> None:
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
                "code": session.code,
                "login_url": session.login_url,
                "created_at_wall": now_wall,
                "expires_at_wall": now_wall + ttl,
                "cookies": session.cookies,
                "emby_user_id": session.emby_user_id,
                "emby_user_name": session.emby_user_name,
            },
            ensure_ascii=False,
        )
        try:
            await client.set(
                f"{self._REDIS_KEY_PREFIX}{session.session_id}",
                encrypt_secret(payload),
                ex=ttl,
            )
        except Exception:  # noqa: BLE001
            pass

    async def _load_session(self, session_id: str) -> DoubanQRSession | None:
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
            data = json.loads(
                decrypt_secret(raw if isinstance(raw, str) else raw.decode("utf-8"))
            )
            now_wall = time.time()
            remaining = float(data.get("expires_at_wall", 0)) - now_wall
            if remaining <= 0:
                return None
            age = max(0.0, now_wall - float(data.get("created_at_wall", now_wall)))
            session = DoubanQRSession(
                session_id=str(data["session_id"]),
                code=str(data["code"]),
                login_url=str(data["login_url"]),
                qr_svg_data_url="",
                created_at=now_mono - age,
                expires_at=now_mono + remaining,
                cookies=dict(data.get("cookies") or {}),
                emby_user_id=(str(data.get("emby_user_id") or "").strip() or None),
                emby_user_name=(str(data.get("emby_user_name") or "").strip() or None),
            )
            self._sessions[session_id] = session
            return session
        except Exception:  # noqa: BLE001
            return None

    async def _delete_session(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        if self.transport is not None:
            return
        client = await get_redis_client()
        if client is None:
            return
        try:
            await client.delete(f"{self._REDIS_KEY_PREFIX}{session_id}")
        except Exception:  # noqa: BLE001
            pass

    async def start_session(
        self,
        *,
        emby_user_id: str | None = None,
        emby_user_name: str | None = None,
    ) -> DoubanQRSession:
        now = time.monotonic()
        self._prune(now)
        target_uid = str(emby_user_id or "").strip() or None
        target_uname = str(emby_user_name or "").strip() or None
        session_cookies: dict[str, str] = {}
        async with httpx.AsyncClient(
            headers=_BROWSER_HEADERS,
            timeout=15.0,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            # Initialize anonymous login session so Douban issues a valid bid cookie.
            try:
                init_resp = await client.get(
                    f"{DOUBAN_ACCOUNTS_BASE}/passport/login_popup",
                    params={"login_source": "anony"},
                    headers={"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"},
                )
                _harvest_cookies(init_resp.cookies, session_cookies)
                _harvest_cookies(client.cookies, session_cookies)
            except httpx.HTTPError:
                pass

            resp = await client.post(
                f"{DOUBAN_ACCOUNTS_BASE}/j/mobile/login/qrlogin_code",
                data={"ck": session_cookies.get("ck", "")},
            )
            resp.raise_for_status()
            _harvest_cookies(resp.cookies, session_cookies)
            _harvest_cookies(client.cookies, session_cookies)
            payload_root = resp.json()

        if str(payload_root.get("status") or "").lower() != "success":
            raise RuntimeError(
                f"获取豆瓣登录二维码失败：{payload_root.get('description') or payload_root.get('message') or '接口拒绝'}"
            )
        payload = payload_root.get("payload") or {}
        code = str(payload.get("code") or "").strip()
        login_url = str(payload.get("login_url") or "").strip()
        if not code:
            raise RuntimeError("豆瓣二维码接口未返回有效 code")
        if not login_url:
            login_url = f"{DOUBAN_ACCOUNTS_BASE}/passport/qrlogin?code={code}"

        qr_svg_data_url = render_qr_svg_data_url(login_url)
        session = DoubanQRSession(
            session_id=secrets.token_urlsafe(16),
            code=code,
            login_url=login_url,
            qr_svg_data_url=qr_svg_data_url,
            created_at=now,
            expires_at=now + DOUBAN_QR_TTL_SECONDS,
            cookies=session_cookies,
            emby_user_id=target_uid,
            emby_user_name=target_uname,
        )
        await self._save_session(session)
        return session

    async def poll_session(self, session_id: str) -> DoubanQRPollResult:
        now = time.monotonic()
        session = await self._load_session(session_id)
        if session is None or now >= session.expires_at:
            await self._delete_session(session_id)
            return DoubanQRPollResult(status="expired", message="二维码已过期，请点击刷新重新扫码")

        cookie_jar = dict(session.cookies)
        async with httpx.AsyncClient(
            headers=_BROWSER_HEADERS,
            cookies=cookie_jar,
            timeout=15.0,
            follow_redirects=True,
            transport=self.transport,
        ) as client:
            resp = await client.get(
                f"{DOUBAN_ACCOUNTS_BASE}/j/mobile/login/qrlogin_status",
                params={"ck": cookie_jar.get("ck", ""), "code": session.code},
            )
            resp.raise_for_status()
            _harvest_cookies(resp.cookies, cookie_jar)
            _harvest_cookies(client.cookies, cookie_jar)
            payload_root = resp.json()

            if str(payload_root.get("status") or "").lower() != "success":
                return DoubanQRPollResult(
                    status="error",
                    message=str(
                        payload_root.get("description")
                        or payload_root.get("message")
                        or "豆瓣扫码状态查询失败"
                    ),
                )

            payload = payload_root.get("payload") or {}
            login_status = str(payload.get("login_status") or "").strip().lower()

            if login_status == "pending":
                session.cookies = cookie_jar
                await self._save_session(session)
                return DoubanQRPollResult(
                    status="pending",
                    message="请使用手机「豆瓣 App」扫一扫并确认登录…",
                    emby_user_id=session.emby_user_id,
                    emby_user_name=session.emby_user_name,
                )
            if login_status in {"scan", "scanned"}:
                session.cookies = cookie_jar
                await self._save_session(session)
                return DoubanQRPollResult(
                    status="scanned",
                    message="手机已扫码，请在豆瓣 App 中点击「确认登录」",
                    emby_user_id=session.emby_user_id,
                    emby_user_name=session.emby_user_name,
                )
            if login_status == "cancel":
                await self._delete_session(session_id)
                return DoubanQRPollResult(
                    status="cancelled",
                    message="已在手机端取消登录，请点击刷新重新扫码",
                    emby_user_id=session.emby_user_id,
                    emby_user_name=session.emby_user_name,
                )
            if login_status in {"invalid", "expired"}:
                await self._delete_session(session_id)
                return DoubanQRPollResult(
                    status="expired",
                    message="二维码已失效，请点击刷新重新生成",
                    emby_user_id=session.emby_user_id,
                    emby_user_name=session.emby_user_name,
                )
            if login_status not in {"login", "success", "confirmed"}:
                session.cookies = cookie_jar
                await self._save_session(session)
                return DoubanQRPollResult(
                    status="pending",
                    message="正在等待豆瓣 App 确认登录…",
                    emby_user_id=session.emby_user_id,
                    emby_user_name=session.emby_user_name,
                )

            # Confirmed! Follow /mine/ to ensure ck/bid cookies are populated and capture UID & nickname.
            user_id = extract_uid_from_dbcl2(cookie_jar.get("dbcl2"))
            nickname: str | None = None
            try:
                mine_resp = await client.get(
                    f"{DOUBAN_WEB_BASE}/mine/",
                    headers={
                        "User-Agent": _BROWSER_HEADERS["User-Agent"],
                        "Referer": f"{DOUBAN_WEB_BASE}/",
                        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    },
                )
                _harvest_cookies(mine_resp.cookies, cookie_jar)
                _harvest_cookies(client.cookies, cookie_jar)
                final_path = urlsplit(str(mine_resp.url)).path
                uid_match = _PEOPLE_UID_RE.search(final_path)
                if uid_match and not user_id:
                    user_id = uid_match.group(1).strip()
                title_match = _TITLE_RE.search(mine_resp.text or "")
                if title_match:
                    raw_title = html.unescape(title_match.group(1)).strip()
                    if raw_title and "登录" not in raw_title and "豆瓣" != raw_title:
                        nickname = raw_title
            except httpx.HTTPError:
                pass

            if not cookie_jar.get("dbcl2") and not cookie_jar:
                return DoubanQRPollResult(
                    status="error",
                    message="登录已确认但未捕获到豆瓣凭据，请刷新二维码重试",
                )

            cookie_str = "; ".join(f"{k}={v}" for k, v in cookie_jar.items())
            await self._delete_session(session_id)
            label_parts = [p for p in (nickname, f"ID: {user_id}" if user_id else None) if p]
            label = f"（{' · '.join(label_parts)}）" if label_parts else ""
            return DoubanQRPollResult(
                status="confirmed",
                message=f"豆瓣扫码登录成功{label}，账号 ID 与 Cookie 已自动保存！",
                cookie=cookie_str,
                user_id=user_id,
                nickname=nickname,
                emby_user_id=session.emby_user_id,
                emby_user_name=session.emby_user_name,
            )


douban_qr_manager = DoubanQRLoginManager()
