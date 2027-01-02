"""Direct Quark web adapter used by the on-demand playback resolver.

The endpoints are the same browser contracts used by Quark's web client. They
are intentionally isolated here because they can change independently of the
catalog, STRM and Emby layers.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from email.utils import parsedate_to_datetime
import re
import time
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlparse

import httpx

from adapters.quark.base import (
    AccountInfo,
    MediaValidation,
    PersonalFile,
    PlaybackURL,
    QuarkTransferAdapter,
    ShareFile,
    Source,
    StorageInfo,
    TransferResult,
    TransferStatus,
)
from internal.config.settings import Settings, get_settings
from internal.discovery.resource_matching import contains_excluded_marker
from internal.discovery.media_quality import video_quality_rank
from internal.media_validation import (
    recoverable_video_prefix_bytes,
    validate_video_header,
)


class DirectQuarkAdapter(QuarkTransferAdapter):
    BASE = "https://drive-pc.quark.cn"
    USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) quark-cloud-drive/3.14.2 "
        "Chrome/112.0.5615.165 Electron/24.1.3.8 Safari/537.36"
    )
    # Auxiliary folders that never hold main movie/episode video files.
    # Skipping them during share traversal avoids wasting 10+ API calls on
    # BDMV metadata folders, subtitle packs, extras, or bundled ebooks.
    _SKIP_SHARE_DIRS: frozenset[str] = frozenset(
        {
            "backup",
            "clipinf",
            "jar",
            "meta",
            "playlist",
            "auxdata",
            "bdjo",
            "certificate",
            "audio_ts",
            "__macosx",
            "subs",
            "subtitles",
            "subtitle",
            "srt",
            "ass",
            "sample",
            "samples",
            "proof",
            "covers",
            "scans",
            "artwork",
            "extras",
            "specials",
            "bonus",
            "featurettes",
            "trailers",
            "花絮",
            "预告",
            "预告片",
            "彩蛋",
            "字幕",
            "外挂字幕",
            "电子书",
            "原著",
            "原声",
            "ost",
        }
    )
    _DEFAULT_BOUNDED_MAX_REQUESTS = 24
    _MAX_SESSION_COOKIES = 64
    _MAX_DOWNLOAD_CACHE = 512
    _CORE_COOKIE_NAMES: frozenset[str] = frozenset(
        {"__puus", "__pus", "__uid", "__kp", "__kps", "__kt", "__wpkreporterwid_"}
    )

    def __init__(
        self,
        settings: Settings | None = None,
        transport=None,
        *,
        authenticated: bool = True,
    ):
        self.settings = settings or get_settings()
        self.authenticated = authenticated
        if self.authenticated and not self.settings.quark_cookie:
            raise RuntimeError("QUARK_COOKIE is required for direct mode")
        self.transport = transport
        self._tasks: dict[str, tuple[str, str]] = {}
        self._shared_client: httpx.AsyncClient | None = None
        self._retired = False
        self._client_users = 0
        self._client_idle = asyncio.Event()
        self._client_idle.set()
        self._session_cookies: OrderedDict[str, str] = OrderedDict()
        self._session_cookie_expiries: dict[str, float] = {}
        self._download_cache: OrderedDict[str, tuple[float, dict[str, Any], str]] = OrderedDict()
        self._download_locks: dict[str, list[Any]] = {}
        self._fresh_auth_lock = asyncio.Lock()
        self._force_fresh_download: bool = False

    async def _get_client(self) -> httpx.AsyncClient:
        if self._shared_client is None:
            # JSON bodies set their own Content-Type; a default breaks signed CDN GETs.
            headers = {
                "User-Agent": self.USER_AGENT,
                "Referer": "https://pan.quark.cn/",
            }
            if self.authenticated:
                headers["Cookie"] = self.settings.quark_cookie
            self._shared_client = httpx.AsyncClient(
                headers=headers,
                timeout=httpx.Timeout(30, connect=10),
                follow_redirects=True,
                transport=self.transport,
                limits=httpx.Limits(max_connections=200, max_keepalive_connections=100),
            )
        return self._shared_client

    async def aclose(self) -> None:
        self._retired = True
        await self._client_idle.wait()
        if self._shared_client is not None:
            client = self._shared_client
            self._shared_client = None
            await client.aclose()

    def retire(self) -> None:
        self._retired = True

    def _client(self) -> httpx.AsyncClient:
        headers = {
            "User-Agent": self.USER_AGENT,
            "Referer": "https://pan.quark.cn/",
        }
        if self.authenticated:
            headers["Cookie"] = self.settings.quark_cookie
        return httpx.AsyncClient(
            headers=headers,
            timeout=httpx.Timeout(30, connect=10),
            follow_redirects=True,
            transport=self.transport,
        )

    @staticmethod
    def video_quality_score(item: dict[str, Any]) -> tuple[int, int, int, int, int]:
        """Prefer playable high-quality releases deterministically."""
        return video_quality_rank(item)

    def _is_video(self, item: dict[str, Any]) -> bool:
        if item.get("dir"):
            return False
        name = item.get("file_name") or item.get("name") or ""
        video_exts = {
            ".mp4",
            ".mkv",
            ".mov",
            ".m4v",
            ".avi",
            ".webm",
            ".ts",
            ".m2ts",
            ".mts",
            ".flv",
        }
        if not any(name.lower().endswith(ext) for ext in video_exts):
            return False
        if contains_excluded_marker(name):
            return False
        if re.search(r"(?:广告|预告|片花|sample|trailer)", name, re.I):
            return False
        minimum = max(0, self.settings.quark_min_video_size_mb) * 1024 * 1024
        size = int(item.get("size") or 0)
        return not minimum or not size or size >= minimum

    @asynccontextmanager
    async def _client_scope(self):
        if self._retired:
            async with self._client() as client:
                yield client
            return
        self._client_users += 1
        self._client_idle.clear()
        try:
            yield await self._get_client()
        finally:
            self._client_users -= 1
            if not self._client_users:
                self._client_idle.set()

    def _prune_session_cookies(self, now: float | None = None) -> None:
        current = time.time() if now is None else now
        for name in list(self._session_cookie_expiries):
            if self._session_cookie_expiries[name] <= current:
                self._session_cookie_expiries.pop(name, None)
                self._session_cookies.pop(name, None)
        while len(self._session_cookies) > self._MAX_SESSION_COOKIES:
            evicted = False
            for candidate in list(self._session_cookies):
                if candidate not in self._CORE_COOKIE_NAMES:
                    self._session_cookies.pop(candidate, None)
                    self._session_cookie_expiries.pop(candidate, None)
                    evicted = True
                    break
            if not evicted:
                old_name, _ = self._session_cookies.popitem(last=False)
                self._session_cookie_expiries.pop(old_name, None)

    def _record_response_cookies(self, response: httpx.Response) -> None:
        if not self.authenticated:
            return
        now = time.time()
        handled_header_names: set[str] = set()
        for raw in response.headers.get_list("set-cookie"):
            segments = [seg.strip() for seg in raw.split(";") if seg.strip()]
            if not segments or "=" not in segments[0]:
                continue
            name, value = segments[0].split("=", 1)
            name = name.strip()
            if not name:
                continue
            handled_header_names.add(name)
            expired = False
            expiry_ts: float | None = None
            for attr in segments[1:]:
                if "=" not in attr:
                    continue
                k, v = attr.split("=", 1)
                lk = k.strip().lower()
                val = v.strip()
                if lk == "max-age":
                    try:
                        max_age = int(val)
                        if max_age <= 0:
                            expired = True
                        else:
                            expiry_ts = now + max_age
                    except ValueError:
                        pass
                elif lk == "expires" and expiry_ts is None and not expired:
                    try:
                        dt = parsedate_to_datetime(val)
                        exp_epoch = dt.timestamp()
                        if exp_epoch <= now:
                            expired = True
                        else:
                            expiry_ts = exp_epoch
                    except (TypeError, ValueError):
                        pass
            if expired:
                self._session_cookies.pop(name, None)
                self._session_cookie_expiries.pop(name, None)
                continue
            self._session_cookies[name] = value.strip()
            self._session_cookies.move_to_end(name)
            if expiry_ts is not None:
                self._session_cookie_expiries[name] = expiry_ts
            else:
                self._session_cookie_expiries.pop(name, None)
        try:
            cookie_items = list(response.cookies.items())
        except RuntimeError:
            # httpx.Response.cookies raises if no request instance was bound (e.g. unit-test stubs).
            cookie_items = []
        for name, value in cookie_items:
            clean_name = str(name).strip()
            if clean_name and clean_name not in handled_header_names:
                self._session_cookies[clean_name] = str(value).strip()
                self._session_cookies.move_to_end(clean_name)
        self._prune_session_cookies(now)

    def invalidate_download_session(
        self,
        file_id: str | None = None,
        *,
        reset_auth: bool = False,
    ) -> None:
        """Drop short-lived /file/download cache; only clear shared session cookies on explicit auth reset."""
        if file_id is None:
            self._download_cache.clear()
        else:
            self._download_cache.pop(file_id, None)
        if reset_auth:
            self._session_cookies.clear()
            self._session_cookie_expiries.clear()
            if self._shared_client is not None:
                self._shared_client.cookies.clear()
            self._force_fresh_download = True

    @asynccontextmanager
    async def _download_lock(self, file_id: str):
        entry = self._download_locks.get(file_id)
        if entry is None:
            entry = [asyncio.Lock(), 0]
            self._download_locks[file_id] = entry
        entry[1] += 1
        try:
            async with entry[0]:
                yield
        finally:
            entry[1] -= 1
            if entry[1] <= 0 and self._download_locks.get(file_id) is entry:
                self._download_locks.pop(file_id, None)

    async def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        from adapters.quark.share_guard import (
            QuarkSharePermanentError,
            QuarkShareThrottled,
            QuarkShareUnavailable,
            is_quark_share_permanent_response,
            record_share_success,
            record_share_throttle,
            share_request,
        )

        if self.authenticated and self._session_cookies:
            self._prune_session_cookies()
        if self.authenticated and self._session_cookies:
            headers = dict(kwargs.get("headers") or {})
            if "Cookie" not in headers and "cookie" not in headers:
                headers["Cookie"] = self._merge_cookie_header(
                    self.settings.quark_cookie,
                    self._session_cookies,
                )
                kwargs["headers"] = headers
        if path.startswith("/1/clouddrive/share/"):
            async with share_request():
                try:
                    async with self._client_scope() as client:
                        response = await client.request(method, f"{self.BASE}{path}", **kwargs)
                except (httpx.TimeoutException, httpx.NetworkError) as exc:
                    raise QuarkShareUnavailable("夸克分享接口连接失败") from exc
                self._record_response_cookies(response)
                if response.status_code in {400, 403, 404}:
                    parsed_body: Any = None
                    try:
                        parsed_body = response.json()
                    except ValueError:
                        parsed_body = None
                    if is_quark_share_permanent_response(response.status_code, parsed_body):
                        # A single link's permanent business error (e.g. 403 code=41031
                        # sharer banned, 404 code=41010/41011/41012) must neither trigger
                        # global throttle backoff nor be counted as a recovery signal.
                        raw_code = parsed_body.get("code") if isinstance(parsed_body, dict) else None
                        code_val = (
                            int(raw_code)
                            if isinstance(raw_code, int)
                            or (isinstance(raw_code, str) and raw_code.strip().isdigit())
                            else None
                        )
                        msg = str(
                            (parsed_body.get("message") if isinstance(parsed_body, dict) else "")
                            or f"夸克分享已失效或受限 (HTTP {response.status_code})"
                        )
                        raise QuarkSharePermanentError(
                            msg,
                            code=code_val,
                            status_code=response.status_code,
                        )
                if response.status_code in {403, 429}:
                    opened = record_share_throttle(response.status_code)
                    if opened:
                        raise QuarkShareThrottled(
                            f"夸克分享接口连续触发风控限流（HTTP {response.status_code}），已熔断冷却"
                        )
                    response.raise_for_status()
                else:
                    response.raise_for_status()
                    record_share_success()
                return response
        async with self._client_scope() as client:
            response = await client.request(method, f"{self.BASE}{path}", **kwargs)
        self._record_response_cookies(response)
        response.raise_for_status()
        return response

    async def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        from adapters.quark.share_guard import (
            QuarkSharePermanentError,
            is_quark_share_permanent_response,
        )

        response = await self._send(method, path, **kwargs)
        data = response.json()
        if data.get("code", 0) != 0:
            if path.startswith("/1/clouddrive/share/") and is_quark_share_permanent_response(
                response.status_code, data
            ):
                raw_code = data.get("code")
                code_val = (
                    int(raw_code)
                    if isinstance(raw_code, int)
                    or (isinstance(raw_code, str) and raw_code.strip().isdigit())
                    else None
                )
                raise QuarkSharePermanentError(
                    str(data.get("message") or "Quark share unavailable"),
                    code=code_val,
                    status_code=response.status_code,
                )
            raise RuntimeError(data.get("message") or "Quark request failed")
        return data

    @staticmethod
    def _share_id(source: Source) -> str:
        if source.share_id:
            return source.share_id
        if source.share_url:
            match = re.search(r"/s/([^/?#]+)", source.share_url)
            if match:
                return match.group(1)
        raise RuntimeError("Quark source is missing share_id/share_url")

    async def _share_item(self, source: Source) -> tuple[str, dict[str, Any]]:
        pwd_id = self._share_id(source)
        token = await self._request(
            "POST",
            "/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc"},
            json={"pwd_id": pwd_id, "passcode": source.share_password or ""},
        )
        stoken = token["data"]["stoken"]
        pdir_fid = source.share_parent_id or "0"
        selected = None
        fallback_by_name = None
        page = 1
        while True:
            detail = await self._request(
                "GET",
                "/1/clouddrive/share/sharepage/detail",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "pwd_id": pwd_id,
                    "stoken": stoken,
                    "pdir_fid": pdir_fid,
                    "_page": page,
                    "_size": 100,
                    "_fetch_total": 1,
                    "_sort": "file_type:asc,updated_at:desc",
                },
            )
            items = detail.get("data", {}).get("list") or []
            if source.share_file_id:
                selected = next(
                    (
                        item
                        for item in items
                        if item.get("fid") == source.share_file_id and self._is_video(item)
                    ),
                    None,
                )
                if selected is not None:
                    selected.setdefault("_parent_id", pdir_fid)
                    break
            if fallback_by_name is None and source.filename:
                fallback_by_name = next(
                    (
                        item
                        for item in items
                        if item.get("file_name") == source.filename and self._is_video(item)
                    ),
                    None,
                )
                if fallback_by_name is not None:
                    fallback_by_name.setdefault("_parent_id", pdir_fid)
                    if not source.share_file_id:
                        selected = fallback_by_name
                        break
            total = int((detail.get("metadata") or {}).get("_total") or len(items))
            if not items or page * 100 >= total:
                break
            page += 1
        if selected is None:
            selected = fallback_by_name
        if selected is None:
            videos = await self._list_share_video_files(
                source,
                pwd_id,
                stoken,
                root_fid="0",
                max_requests=32,
            )
            if source.share_file_id:
                selected = next(
                    (item for item in videos if item.get("fid") == source.share_file_id),
                    None,
                )
            elif source.filename:
                selected = next(
                    (item for item in videos if item.get("file_name") == source.filename),
                    None,
                )
            if selected is None and not source.share_file_id and videos:
                selected = max(videos, key=self.video_quality_score)
        if not selected:
            raise FileNotFoundError("No verified video file found in Quark share")
        return stoken, selected

    async def _list_share_video_files(
        self,
        source: Source,
        pwd_id: str,
        stoken: str,
        *,
        max_files: int | None = None,
        max_requests: int | None = None,
        root_fid: str | None = None,
        max_depth: int = 12,
        max_pages_per_dir: int = 50,
    ) -> list[dict[str, Any]]:
        start_fid = root_fid if root_fid is not None else (source.share_parent_id or "0")
        # Breadth-first traversal discovers top-level movies/seasons first instead
        # of getting stuck deep inside nested extras or software/game trees.
        pending: deque[tuple[str, str, int]] = deque([(start_fid, "", 0)])
        visited_fids: set[str] = {str(start_fid)}
        videos: list[dict[str, Any]] = []
        inspected = 0
        request_count = 0
        hard_limit = max_files if max_files is not None else 20_000
        while pending:
            parent_id, parent_path, depth = pending.popleft()
            page = 1
            while page <= max_pages_per_dir:
                if max_requests is not None and request_count >= max_requests:
                    return videos
                request_count += 1
                detail = await self._request(
                    "GET",
                    "/1/clouddrive/share/sharepage/detail",
                    params={
                        "pr": "ucpro",
                        "fr": "pc",
                        "pwd_id": pwd_id,
                        "stoken": stoken,
                        "pdir_fid": parent_id,
                        "_page": page,
                        "_size": 100,
                        "_fetch_total": 1,
                        "_sort": "file_type:asc,updated_at:desc",
                    },
                )
                rows = detail.get("data", {}).get("list") or []
                for item in rows:
                    inspected += 1
                    if inspected > hard_limit:
                        return videos
                    name = item.get("file_name") or item.get("name") or item.get("fid")
                    relative_path = f"{parent_path}/{name}".lstrip("/")
                    if item.get("dir"):
                        if str(name or "").strip().casefold() in self._SKIP_SHARE_DIRS:
                            continue
                        child_fid = str(item.get("fid") or "")
                        if child_fid and child_fid not in visited_fids and depth < max_depth:
                            visited_fids.add(child_fid)
                            pending.append((child_fid, relative_path, depth + 1))
                    elif self._is_video(item):
                        video = {
                            "fid": item["fid"],
                            "parent_id": parent_id,
                            "_parent_id": parent_id,
                            "share_fid_token": item.get("share_fid_token"),
                            "file_name": name,
                            "relative_path": relative_path,
                            "size": item.get("size"),
                        }
                        videos.append(video)
                total = int((detail.get("metadata") or {}).get("_total") or len(rows))
                if not rows or page * 100 >= total:
                    break
                page += 1
        return videos

    async def get_share_stoken(self, source: Source) -> tuple[str, str]:
        """Resolve public share ``pwd_id`` and ``stoken`` without filtering by file type."""
        pwd_id = self._share_id(source)
        token = await self._request(
            "POST",
            "/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc"},
            json={"pwd_id": pwd_id, "passcode": source.share_password or ""},
        )
        stoken = str((token.get("data") or {}).get("stoken") or "").strip()
        if not stoken:
            raise RuntimeError("夸克分享接口未返回有效 stoken")
        return pwd_id, stoken

    async def list_share_files(
        self,
        source: Source,
        *,
        max_files: int = 200,
        max_depth: int = 2,
        max_requests: int = 20,
    ) -> tuple[str, str, list[dict[str, Any]]]:
        """Enumerate all files (any extension) from a public Quark share folder."""
        pwd_id, stoken = await self.get_share_stoken(source)
        start_fid = source.share_parent_id or "0"
        pending: deque[tuple[str, str, int]] = deque([(start_fid, "", 0)])
        visited_fids: set[str] = {str(start_fid)}
        files: list[dict[str, Any]] = []
        request_count = 0

        while pending:
            parent_id, parent_path, depth = pending.popleft()
            page = 1
            while page <= 10:
                if request_count >= max_requests or len(files) >= max_files:
                    return pwd_id, stoken, files
                request_count += 1
                detail = await self._request(
                    "GET",
                    "/1/clouddrive/share/sharepage/detail",
                    params={
                        "pr": "ucpro",
                        "fr": "pc",
                        "pwd_id": pwd_id,
                        "stoken": stoken,
                        "pdir_fid": parent_id,
                        "_page": page,
                        "_size": 100,
                        "_fetch_total": 1,
                        "_sort": "file_type:asc,updated_at:desc",
                    },
                )
                rows = detail.get("data", {}).get("list") or []
                for item in rows:
                    name = str(item.get("file_name") or item.get("name") or item.get("fid") or "").strip()
                    if not name:
                        continue
                    relative_path = f"{parent_path}/{name}".lstrip("/")
                    if item.get("dir"):
                        child_fid = str(item.get("fid") or "")
                        if child_fid and child_fid not in visited_fids and depth < max_depth:
                            visited_fids.add(child_fid)
                            pending.append((child_fid, relative_path, depth + 1))
                    else:
                        files.append(
                            {
                                "fid": str(item.get("fid") or ""),
                                "parent_id": str(parent_id),
                                "share_fid_token": str(item.get("share_fid_token") or ""),
                                "file_name": name,
                                "relative_path": relative_path,
                                "size": int(item.get("size") or 0),
                                "updated_at": item.get("updated_at") or item.get("l_updated_at"),
                            }
                        )
                        if len(files) >= max_files:
                            return pwd_id, stoken, files
                total = int((detail.get("metadata") or {}).get("_total") or len(rows))
                if not rows or page * 100 >= total:
                    break
                page += 1
        return pwd_id, stoken, files

    @staticmethod
    def is_vip_member_type(member_type: str | None) -> bool | None:
        """Classify Quark member_type into VIP (True), regular (False), or unknown (None)."""
        raw = str(member_type or "").strip().upper()
        if not raw or raw == "UNKNOWN":
            return None
        if raw in {"SUPER_VIP", "SVIP", "VIP", "Z_VIP", "ZVIP", "YEAR_VIP", "EXP_SVIP"}:
            return True
        if "VIP" in raw and "NON" not in raw and "NOT" not in raw:
            return True
        if raw in {"NORMAL", "FREE", "COMMON", "NONE", "REGULAR"}:
            return False
        return False

    async def get_member_profile(self, ctx: Any = None) -> dict[str, Any]:
        """Fetch Quark nickname, membership tier, and storage quota together."""
        nickname = "Quark"
        account_member_type: str | None = None
        try:
            acct = await self.get_account_info(ctx)
            nickname = acct.nickname or nickname
            account_member_type = acct.member_type
        except Exception:  # noqa: BLE001
            pass

        storage = await self.get_storage_info(ctx)
        member_type = storage.member_type or account_member_type
        is_vip = self.is_vip_member_type(member_type)
        return {
            "nickname": nickname,
            "member_type": member_type,
            "is_vip": is_vip,
            "total_bytes": max(0, int(storage.total_bytes or 0)),
            "used_bytes": max(0, int(storage.used_bytes or 0)),
            "free_bytes": max(0, int(storage.free_bytes or 0)),
        }

    async def transfer_share_entry(
        self,
        *,
        pwd_id: str,
        stoken: str,
        fid: str,
        share_fid_token: str,
        parent_id: str,
        filename: str,
        target_folder: str,
    ) -> TransferResult:
        """Transfer an arbitrary (non-video) share file into a personal Quark folder."""
        target_id = await self._folder_id(target_folder)
        saved = await self._request(
            "POST",
            "/1/clouddrive/share/sharepage/save",
            params={
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "app": "clouddrive",
                "__t": int(time.time() * 1000),
            },
            json={
                "fid_list": [fid],
                "fid_token_list": [share_fid_token],
                "to_pdir_fid": target_id,
                "pwd_id": pwd_id,
                "stoken": stoken,
                "pdir_fid": parent_id or "0",
                "scene": "link",
            },
        )
        task_id = saved["data"]["task_id"]
        if len(self._tasks) >= 512:
            for stale_key in list(self._tasks.keys())[:256]:
                self._tasks.pop(stale_key, None)
        self._tasks[task_id] = (filename, f"{target_folder.rstrip('/')}/{filename}")
        return TransferResult(transfer_id=task_id, status="pending")

    async def get_download_url(
        self,
        file_id: str,
        *,
        force_refresh: bool = False,
    ) -> PlaybackURL:
        """Resolve an authenticated direct download URL for any personal Quark file."""
        data, download_cookie = await self._download_data(
            file_id, force_refresh=force_refresh
        )
        rows = data.get("data")
        if rows == []:
            raise FileNotFoundError("Personal Quark file not found")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise RuntimeError("Quark returned an unrecognized download URL response")
        row = rows[0]
        url = row.get("download_url")
        if not url or urlparse(url).scheme not in {"http", "https"}:
            raise RuntimeError("Quark did not return a valid download URL")
        return PlaybackURL(
            url=url,
            expires_in=300,
            content_type="application/octet-stream",
            headers={
                "Cookie": download_cookie,
                "Referer": "https://pan.quark.cn/",
                "User-Agent": self.USER_AGENT,
            },
        )

    async def list_share_video_files(
        self,
        source: Source,
        *,
        max_files: int | None = None,
        max_requests: int | None = None,
    ) -> list[dict[str, Any]]:
        """Recursively enumerate verified video files from one user-provided share."""
        pwd_id = self._share_id(source)
        token = await self._request(
            "POST",
            "/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc"},
            json={"pwd_id": pwd_id, "passcode": source.share_password or ""},
        )
        effective_max_requests = max_requests
        if effective_max_requests is None and max_files is not None and max_files <= 1000:
            effective_max_requests = self._DEFAULT_BOUNDED_MAX_REQUESTS
        return await self._list_share_video_files(
            source,
            pwd_id,
            token["data"]["stoken"],
            max_files=max_files,
            max_requests=effective_max_requests,
        )

    async def probe_share_video(self, source: Source) -> dict[str, Any]:
        """Read media fields exposed by Quark without saving or downloading it."""
        _, item = await self._share_item(source)
        width = item.get("video_width") or item.get("width")
        height = item.get("video_height") or item.get("height")
        codec = item.get("video_codec") or item.get("codec")
        duration = item.get("duration") or item.get("video_duration")
        return {
            "width": int(width) if str(width or "").isdigit() else None,
            "height": int(height) if str(height or "").isdigit() else None,
            "codec": str(codec) if codec else None,
            "duration": int(duration) if str(duration or "").isdigit() else None,
            "size": int(item.get("size") or 0) or None,
            "source": "夸克文件元信息",
        }

    async def test_account(self, ctx: Any = None) -> None:
        await self.get_account_info(ctx)

    async def get_account_info(self, ctx: Any = None) -> AccountInfo:
        async with self._client() as client:
            response = await client.get(
                "https://pan.quark.cn/account/info",
                params={"fr": "pc", "platform": "pc"},
            )
            response.raise_for_status()
            data = response.json().get("data") or {}
        if not data:
            raise RuntimeError("Quark Cookie is invalid or expired")
        return AccountInfo(
            nickname=data.get("nickname", "Quark"),
            member_type=str(data.get("member_type", "unknown")),
            mode="direct",
        )

    async def get_storage_info(self, ctx: Any = None) -> StorageInfo:
        """Query live Quark quota via `/1/clouddrive/member`, falling back to legacy endpoint."""
        member_error: Exception | None = None
        try:
            data = await self._request(
                "GET",
                "/1/clouddrive/member",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "fetch_subscribe": "true",
                    "_ch": "home",
                    "fetch_identity": "true",
                },
            )
            info = data.get("data") if isinstance(data, dict) else None
            if isinstance(info, dict):
                total = int(info.get("total_capacity") or 0)
                used = int(info.get("use_capacity") or info.get("used_capacity") or 0)
                if total > 0:
                    member_type = info.get("member_type")
                    return StorageInfo(
                        total_bytes=total,
                        used_bytes=used,
                        free_bytes=max(total - used, 0),
                        member_type=str(member_type) if member_type else None,
                    )
        except Exception as exc:  # noqa: BLE001
            member_error = exc

        try:
            data = await self._request(
                "GET",
                "/1/clouddrive/capacity/growth/info",
                params={"pr": "ucpro", "fr": "pc"},
            )
            info = data.get("data") if isinstance(data, dict) else None
            if isinstance(info, dict):
                total = int(info.get("total_capacity") or 0)
                used = int(info.get("use_capacity") or info.get("used_capacity") or 0)
                if total > 0 or member_error is None:
                    member_type = info.get("member_type")
                    return StorageInfo(
                        total_bytes=total,
                        used_bytes=used,
                        free_bytes=max(total - used, 0),
                        member_type=str(member_type) if member_type else None,
                    )
        except Exception:  # noqa: BLE001
            if member_error is not None:
                raise member_error
            raise

        if member_error is not None:
            raise member_error
        return StorageInfo(total_bytes=0, used_bytes=0, free_bytes=0)

    async def check_share_file(self, ctx: Any, source: Source) -> ShareFile:
        try:
            _, item = await self._share_item(source)
            return ShareFile(
                file_id=item["fid"],
                name=item.get("file_name") or source.filename or "",
                size=item.get("size"),
                available=True,
                message="ok",
            )
        except Exception as exc:
            return ShareFile(
                file_id=source.share_file_id or "",
                name=source.filename or "",
                available=False,
                message=str(exc),
            )

    async def find_personal_copy(self, ctx: Any, fingerprint: str) -> PersonalFile | None:
        return None

    async def _folder_id(self, folder: str) -> str:
        lookup = await self._request(
            "POST",
            "/1/clouddrive/file/info/path_list",
            params={"pr": "ucpro", "fr": "pc"},
            json={"file_path": [folder], "namespace": "0"},
        )
        rows = lookup.get("data") or []
        if rows:
            return rows[0]["fid"]
        try:
            created = await self._request(
                "POST",
                "/1/clouddrive/file",
                params={"pr": "ucpro", "fr": "pc"},
                json={"pdir_fid": "0", "file_name": "", "dir_path": folder, "dir_init_lock": False},
            )
            return created["data"]["fid"]
        except Exception:
            # Another concurrent first-time transfer may have just created the folder.
            retry_lookup = await self._request(
                "POST",
                "/1/clouddrive/file/info/path_list",
                params={"pr": "ucpro", "fr": "pc"},
                json={"file_path": [folder], "namespace": "0"},
            )
            retry_rows = retry_lookup.get("data") or []
            if retry_rows:
                return retry_rows[0]["fid"]
            raise

    async def transfer(self, ctx: Any, source: Source, target_folder: str) -> TransferResult:
        stoken, item = await self._share_item(source)
        target_id = await self._folder_id(target_folder)
        pwd_id = self._share_id(source)
        saved = await self._request(
            "POST",
            "/1/clouddrive/share/sharepage/save",
            params={
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "app": "clouddrive",
                "__t": int(time.time() * 1000),
            },
            json={
                "fid_list": [item["fid"]],
                "fid_token_list": [item["share_fid_token"]],
                "to_pdir_fid": target_id,
                "pwd_id": pwd_id,
                "stoken": stoken,
                "pdir_fid": item.get("_parent_id") or source.share_parent_id or "0",
                "scene": "link",
            },
        )
        task_id = saved["data"]["task_id"]
        filename = item.get("file_name") or source.filename or item["fid"]
        if len(self._tasks) >= 512:
            for stale_key in list(self._tasks.keys())[:256]:
                self._tasks.pop(stale_key, None)
        self._tasks[task_id] = (filename, f"{target_folder.rstrip('/')}/{filename}")
        return TransferResult(transfer_id=task_id, status="pending")

    async def get_transfer_status(self, ctx: Any, transfer_id: str) -> TransferStatus:
        data = await self._request(
            "GET",
            "/1/clouddrive/task",
            params={
                "pr": "ucpro",
                "fr": "pc",
                "task_id": transfer_id,
                "retry_index": 0,
                "__t": int(time.time() * 1000),
            },
        )
        task = data.get("data") or {}
        task_status = task.get("status")
        if task_status in {None, 0, 1}:
            return TransferStatus(transfer_id=transfer_id, status="running", progress=0.5)
        if task_status != 2:
            self._tasks.pop(transfer_id, None)
            return TransferStatus(
                transfer_id=transfer_id,
                status="failed",
                error_message=str(
                    task.get("message")
                    or data.get("message")
                    or f"Quark transfer failed (status={task_status})"
                ),
            )
        fids = (task.get("save_as") or {}).get("save_as_top_fids") or []
        if not fids:
            self._tasks.pop(transfer_id, None)
            return TransferStatus(
                transfer_id=transfer_id,
                status="failed",
                error_message=task.get("message") or "Quark transfer returned no file",
            )
        _, path = self._tasks.pop(transfer_id, (fids[0], fids[0]))
        return TransferStatus(
            transfer_id=transfer_id,
            status="success",
            progress=1.0,
            target_file_id=fids[0],
            target_path=path,
        )

    @staticmethod
    def _merge_cookie_header(raw_cookie: str, updates: Any) -> str:
        """Merge refreshed response cookies without SimpleCookie's strict truncation."""
        cleaned = (raw_cookie or "").strip()
        if cleaned.lower().startswith("cookie:"):
            cleaned = cleaned.split(":", 1)[1].strip()
        pairs: dict[str, str] = {}
        for part in cleaned.split(";"):
            item = part.strip()
            if not item or "=" not in item:
                continue
            name, value = item.split("=", 1)
            name = name.strip()
            if name:
                pairs[name] = value.strip()
        for name, value in (updates.items() if hasattr(updates, "items") else ()):
            if name:
                pairs[str(name).strip()] = str(value).strip()
        return "; ".join(f"{name}={value}" for name, value in pairs.items())

    async def _download_data(
        self,
        file_id: str,
        *,
        force_refresh: bool = False,
    ) -> tuple[dict[str, Any], str]:
        async with self._download_lock(file_id):
            now = time.monotonic()
            need_fresh = force_refresh or self._force_fresh_download
            if not need_fresh:
                cached = self._download_cache.get(file_id)
                if cached is not None and cached[0] > now:
                    return cached[1], cached[2]
                if cached is not None:
                    self._download_cache.pop(file_id, None)

            if need_fresh:
                async with self._fresh_auth_lock:
                    self._force_fresh_download = False
                    # Use an isolated client carrying only the base account cookie so
                    # stale session jar cookies cannot prevent Quark from issuing a
                    # brand-new __puus download token.
                    async with self._client() as fresh_client:
                        response = await fresh_client.request(
                            "POST",
                            f"{self.BASE}/1/clouddrive/file/download",
                            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
                            json={"fids": [file_id]},
                        )
                    response.raise_for_status()
                    self._record_response_cookies(response)
            else:
                response = await self._send(
                    "POST",
                    "/1/clouddrive/file/download",
                    params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
                    json={"fids": [file_id]},
                )

            data = response.json()
            if data.get("code", 0) != 0:
                raise RuntimeError(data.get("message") or "Quark request failed")

            # Merge the long-lived account cookie with accumulated session
            # cookies (including refreshed __puus) so responses that omit a
            # redundant Set-Cookie header never regress to a stale __puus.
            merged_updates = dict(self._session_cookies)
            for name, value in response.cookies.items():
                if name:
                    merged_updates[str(name).strip()] = str(value).strip()
            playback_cookie = self._merge_cookie_header(
                self.settings.quark_cookie,
                merged_updates,
            )

            rows = data.get("data")
            if isinstance(rows, list) and rows and isinstance(rows[0], dict) and rows[0].get("download_url"):
                if len(self._download_cache) >= self._MAX_DOWNLOAD_CACHE:
                    expired = [k for k, (exp, _, _) in self._download_cache.items() if exp <= now]
                    for k in expired:
                        self._download_cache.pop(k, None)
                    while len(self._download_cache) >= self._MAX_DOWNLOAD_CACHE:
                        self._download_cache.popitem(last=False)
                self._download_cache[file_id] = (now + 15.0, data, playback_cookie)
                self._download_cache.move_to_end(file_id)
            return data, playback_cookie

    async def get_personal_file(self, ctx: Any, file_id: str) -> PersonalFile:
        data, _ = await self._download_data(file_id)
        rows = data.get("data")
        if rows == []:
            return PersonalFile(file_id=file_id, name="", path="", exists=False)
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise RuntimeError("Quark returned an unrecognized personal file response")
        row = rows[0]
        if not row.get("download_url"):
            raise RuntimeError("Quark did not confirm personal file availability")
        return PersonalFile(file_id=file_id, name=row.get("file_name") or file_id,
                            path=row.get("file_name") or file_id,
                            size=row.get("size"), exists=True)

    async def get_playback_url(self, ctx: Any, file_id: str) -> PlaybackURL:
        data, playback_cookie = await self._download_data(file_id)
        rows = data.get("data")
        if rows == []:
            raise FileNotFoundError("Personal Quark file not found")
        if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
            raise RuntimeError("Quark returned an unrecognized playback URL response")
        row = rows[0]
        url = row.get("download_url")
        if not url or urlparse(url).scheme not in {"http", "https"}:
            raise RuntimeError("Quark did not return a playable URL")
        return PlaybackURL(
            url=url,
            expires_in=300,
            content_type="video/mp4",
            headers={
                "Cookie": playback_cookie,
                "Referer": "https://pan.quark.cn/",
                "User-Agent": self.USER_AGENT,
            },
        )

    async def validate_personal_file(
        self,
        ctx: Any,
        file_id: str,
        filename: str | None = None,
    ) -> MediaValidation:
        """Validate only the first bytes of a transferred Quark file.

        This deliberately uses a bounded Range request.  It does not download
        the video or create another transfer, and it lets transient HTTP
        failures remain retryable instead of invalidating a source.
        """

        try:
            play = await self.get_playback_url(ctx, file_id)
            headers = dict(play.headers or {})
            headers["Range"] = "bytes=0-63"
            async with self._client_scope() as client:
                async with client.stream("GET", play.url, headers=headers) as response:
                    if response.status_code in {401, 403, 404, 410}:
                        # CDN credentials/URLs can expire independently of the
                        # saved file. Only observed file bytes prove corruption.
                        return MediaValidation(
                            "unknown",
                            f"个人文件播放地址暂不可用（HTTP {response.status_code}）",
                        )
                    if response.status_code not in {200, 206}:
                        return MediaValidation(
                            "unknown",
                            f"文件头探测暂时失败（HTTP {response.status_code}）",
                        )
                    prefix = bytearray()
                    async for chunk in response.aiter_bytes():
                        prefix.extend(chunk)
                        if len(prefix) >= 64:
                            break
            prefix_bytes = recoverable_video_prefix_bytes(filename, bytes(prefix[:64]))
            if prefix_bytes:
                return MediaValidation(
                    "valid",
                    "检测到 PNG 前缀，播放代理将安全跳过前 8 字节",
                    prefix_bytes=prefix_bytes,
                )
            status, message = validate_video_header(filename, bytes(prefix[:64]))
            return MediaValidation(status, message)
        except (httpx.TimeoutException, httpx.NetworkError, OSError) as exc:
            return MediaValidation("unknown", f"文件头探测网络异常：{type(exc).__name__}")
        except Exception as exc:  # noqa: BLE001
            # A malformed response is diagnostically useful, but an adapter
            # contract/API change should not automatically invalidate a source.
            return MediaValidation("unknown", f"文件头探测未完成：{type(exc).__name__}")

    async def delete_personal_file(self, ctx: Any, file_id: str) -> None:
        # Only a successful, explicitly empty lookup confirms an earlier deletion.
        # Network/auth/provider errors stay retryable and retain the cleanup record.
        self._download_cache.pop(file_id, None)
        if not (await self.get_personal_file(ctx, file_id)).exists:
            return
        await self._request(
            "POST",
            "/1/clouddrive/file/delete",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            json={"action_type": 2, "filelist": [file_id], "exclude_fids": []},
        )
        self._download_cache.pop(file_id, None)

    async def logout_session(self) -> bool:
        """Best-effort revoke the current Quark web session and clear in-memory cookies.

        Always clears local in-memory cookies/caches even if remote logout endpoints
        are unreachable or change behavior. Never touches any files in Quark Drive.
        """
        cookie_header = self._current_cookie_header()
        revoked = False
        if cookie_header:
            headers = {
                "User-Agent": _USER_AGENT,
                "Referer": "https://pan.quark.cn/",
                "Origin": "https://pan.quark.cn",
                "Cookie": cookie_header,
            }
            endpoints = (
                ("GET", "https://uop.quark.cn/cas/logout", {"client_id": "532", "v": "1.2"}),
                ("POST", "https://pan.quark.cn/account/logout", None),
            )
            try:
                async with httpx.AsyncClient(timeout=5.0, follow_redirects=False) as client:
                    for method, url, params in endpoints:
                        try:
                            resp = await client.request(method, url, params=params, headers=headers)
                            if 200 <= resp.status_code < 400:
                                revoked = True
                        except Exception:  # noqa: BLE001
                            continue
            except Exception:  # noqa: BLE001
                pass
        self._cookie_jar.clear()
        self._download_cache.clear()
        self._tasks.clear()
        return revoked
