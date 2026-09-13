"""Direct Quark web adapter used by the on-demand playback resolver.

The endpoints are the same browser contracts used by Quark's web client. They
are intentionally isolated here because they can change independently of the
catalog, STRM and Emby layers.
"""

from __future__ import annotations

import asyncio
import re
import time
from http.cookies import SimpleCookie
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

    async def _get_client(self) -> httpx.AsyncClient:
        if self._shared_client is None:
            headers = {
                "Content-Type": "application/json",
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
            "Content-Type": "application/json",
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
    def video_quality_score(item: dict[str, Any]) -> tuple[int, int, int]:
        """Prefer playable high-quality releases deterministically."""
        name = (item.get("file_name") or "").lower()
        quality = 0
        if "2160p" in name or re.search(r"(?:^|[. _-])4k(?:[. _-]|$)", name):
            quality = 4
        elif "1080p" in name:
            quality = 3
        elif "720p" in name:
            quality = 2
        elif "480p" in name:
            quality = 1
        hdr = int(any(tag in name for tag in ("hdr", "dolby vision", "dv", "杜比视界")))
        return quality, hdr, int(item.get("size") or 0)

    def _is_video(self, item: dict[str, Any]) -> bool:
        if item.get("dir"):
            return False
        name = item.get("file_name") or item.get("name") or ""
        video_exts = {".mp4", ".mkv", ".mov", ".m4v", ".avi", ".webm", ".ts", ".flv"}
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

    async def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        async with self._client_scope() as client:
            response = await client.request(method, f"{self.BASE}{path}", **kwargs)
        response.raise_for_status()
        return response

    async def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        response = await self._send(method, path, **kwargs)
        data = response.json()
        if data.get("code", 0) != 0:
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
        detail = await self._request(
            "GET",
            "/1/clouddrive/share/sharepage/detail",
            params={
                "pr": "ucpro",
                "fr": "pc",
                "pwd_id": pwd_id,
                "stoken": stoken,
                "pdir_fid": source.share_parent_id or "0",
                "_page": 1,
                "_size": 100,
                "_fetch_total": 1,
                "_sort": "file_type:asc,updated_at:desc",
            },
        )
        items = detail.get("data", {}).get("list") or []
        selected = next(
            (
                item
                for item in items
                if item.get("fid") == source.share_file_id and self._is_video(item)
            ),
            None,
        )
        if selected is None and source.filename:
            selected = next(
                (
                    item
                    for item in items
                    if item.get("file_name") == source.filename and self._is_video(item)
                ),
                None,
            )
        if selected is None and not source.share_file_id:
            videos = await self._list_share_video_files(source, pwd_id, stoken)
            if videos:
                selected = max(videos, key=self.video_quality_score)
        if not selected:
            raise FileNotFoundError("No verified video file found in Quark share")
        return stoken, selected

    async def _list_share_video_files(
        self, source: Source, pwd_id: str, stoken: str, *, max_files: int | None = None
    ) -> list[dict[str, Any]]:
        pending = [(source.share_parent_id or "0", "")]
        videos: list[dict[str, Any]] = []
        inspected = 0
        while pending:
            parent_id, parent_path = pending.pop()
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
                    if max_files is not None and inspected > max_files:
                        return videos
                    name = item.get("file_name") or item.get("name") or item.get("fid")
                    relative_path = f"{parent_path}/{name}".lstrip("/")
                    if item.get("dir"):
                        pending.append((item["fid"], relative_path))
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

    async def list_share_video_files(self, source: Source, *, max_files: int | None = None) -> list[dict[str, Any]]:
        """Recursively enumerate verified video files from one user-provided share."""
        pwd_id = self._share_id(source)
        token = await self._request(
            "POST",
            "/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc"},
            json={"pwd_id": pwd_id, "passcode": source.share_password or ""},
        )
        return await self._list_share_video_files(source, pwd_id, token["data"]["stoken"], max_files=max_files)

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
        data = await self._request(
            "GET",
            "/1/clouddrive/capacity/growth/info",
            params={"pr": "ucpro", "fr": "pc"},
        )
        info = data.get("data") or {}
        total = int(info.get("total_capacity") or 0)
        used = int(info.get("use_capacity") or info.get("used_capacity") or 0)
        return StorageInfo(total_bytes=total, used_bytes=used, free_bytes=max(total - used, 0))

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
        created = await self._request(
            "POST",
            "/1/clouddrive/file",
            params={"pr": "ucpro", "fr": "pc"},
            json={"pdir_fid": "0", "file_name": "", "dir_path": folder, "dir_init_lock": False},
        )
        return created["data"]["fid"]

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
        if task.get("status") != 2:
            return TransferStatus(transfer_id=transfer_id, status="running", progress=0.5)
        fids = (task.get("save_as") or {}).get("save_as_top_fids") or []
        if not fids:
            return TransferStatus(
                transfer_id=transfer_id,
                status="failed",
                error_message=task.get("message") or "Quark transfer returned no file",
            )
        _, path = self._tasks.get(transfer_id, (fids[0], fids[0]))
        return TransferStatus(
            transfer_id=transfer_id,
            status="success",
            progress=1.0,
            target_file_id=fids[0],
            target_path=path,
        )

    async def _download_data(self, file_id: str) -> tuple[dict[str, Any], str]:
        response = await self._send(
            "POST", "/1/clouddrive/file/download",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            json={"fids": [file_id]},
        )
        response.raise_for_status()
        data = response.json()
        if data.get("code", 0) != 0:
            raise RuntimeError(data.get("message") or "Quark request failed")

        # The download endpoint refreshes __puus for the returned CDN URL.
        # Forward that refreshed value instead of the long-lived account
        # cookie alone, otherwise the CDN rejects the URL as auth expired.
        cookie = SimpleCookie()
        cookie.load(self.settings.quark_cookie)
        for name, value in response.cookies.items():
            cookie[name] = value
        playback_cookie = "; ".join(
            f"{name}={morsel.value}" for name, morsel in cookie.items()
        )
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
        row = (data.get("data") or [])[0]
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
        if not (await self.get_personal_file(ctx, file_id)).exists:
            return
        await self._request(
            "POST",
            "/1/clouddrive/file/delete",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            json={"action_type": 2, "filelist": [file_id], "exclude_fids": []},
        )
