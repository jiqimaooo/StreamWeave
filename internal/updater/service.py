"""GitHub release/build version checker and isolated updater sidecar client."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import time
from typing import Any

import httpx

from internal.common.logging import get_logger
from internal.version import get_build_info, is_remote_newer, parse_semver

logger = get_logger("streamweave.updater")

UPDATE_CHECK_CACHE_TTL_SECONDS = 900.0  # 15 minutes
TAG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REPO_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def validate_target_tag(tag: str) -> str:
    cleaned = (tag or "").strip()
    if not cleaned or ".." in cleaned or not TAG_PATTERN.match(cleaned):
        raise ValueError(
            "非法的目标版本标签（仅允许字母、数字、点、下划线与连字符，且不能包含 '..'）"
        )
    return cleaned


def _resolve_channel(requested: str, current: dict[str, Any]) -> str:
    req = (requested or "auto").strip().lower()
    if req in {"main", "stable"}:
        return req
    tag = str(current.get("image_tag") or "").strip()
    if tag and tag.startswith("v") and parse_semver(tag) is not None:
        return "stable"
    return "main"


def _github_headers() -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "StreamWeave-Updater/1.0",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


class UpdateService:
    """Checks GitHub releases/manifests and proxies operations to sw-updater."""

    def __init__(self) -> None:
        self._cache: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
        self._check_lock = asyncio.Lock()
        self._bg_refresh_task: asyncio.Task[None] | None = None

    def clear_cache(self) -> None:
        self._cache.clear()

    def _validated_repo(self, settings: Any) -> str:
        repo = str(getattr(settings, "streamweave_github_repo", "") or "").strip()
        if not repo or not REPO_PATTERN.match(repo):
            return "jiqimaooo/StreamWeave"
        return repo

    async def _fetch_json(
        self,
        client: httpx.AsyncClient,
        url: str,
        *,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        resp = await client.get(url, headers=headers, follow_redirects=True)
        if resp.status_code != 200:
            return resp.status_code, None
        try:
            return 200, resp.json()
        except ValueError:
            return 200, None

    async def _fetch_remote_release_info(
        self,
        repo: str,
        channel: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        gh_headers = _github_headers()
        releases_url = f"https://api.github.com/repos/{repo}/releases?per_page=15"
        latest_manifest_url = (
            f"https://github.com/{repo}/releases/download/latest/RELEASE_MANIFEST.json"
        )
        stable_latest_manifest_url = (
            f"https://github.com/{repo}/releases/latest/download/RELEASE_MANIFEST.json"
        )
        main_commit_url = f"https://api.github.com/repos/{repo}/commits/main"

        client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(12.0, connect=6.0)}
        if transport is not None:
            client_kwargs["transport"] = transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            releases: list[dict[str, Any]] = []
            releases_status = 0
            manifest_data: dict[str, Any] | None = None
            stable_manifest_fallback: dict[str, Any] | None = None
            manifest_error: str | None = None

            try:
                rel_res, man_res, stable_man_res = await asyncio.gather(
                    self._fetch_json(client, releases_url, headers=gh_headers),
                    (
                        self._fetch_json(client, latest_manifest_url)
                        if channel == "main"
                        else asyncio.sleep(0, result=(0, None))
                    ),
                    self._fetch_json(client, stable_latest_manifest_url),
                    return_exceptions=True,
                )
                if isinstance(rel_res, tuple):
                    releases_status, rel_payload = rel_res
                    if isinstance(rel_payload, list):
                        releases = [r for r in rel_payload if isinstance(r, dict) and not r.get("draft")]
                elif isinstance(rel_res, Exception):
                    manifest_error = str(rel_res)

                if isinstance(man_res, tuple):
                    _, man_payload = man_res
                    if isinstance(man_payload, dict) and man_payload.get("version"):
                        manifest_data = man_payload
                elif isinstance(man_res, Exception) and not manifest_error:
                    manifest_error = str(man_res)

                if isinstance(stable_man_res, tuple):
                    _, sm_payload = stable_man_res
                    if isinstance(sm_payload, dict) and sm_payload.get("version"):
                        sm_tag = str(sm_payload.get("tag") or sm_payload.get("version") or "").strip()
                        if sm_tag.startswith("v"):
                            stable_manifest_fallback = sm_payload
                elif isinstance(stable_man_res, Exception) and not manifest_error:
                    manifest_error = str(stable_man_res)
            except Exception as exc:  # noqa: BLE001
                return None, f"检查 GitHub 更新失败：{exc}"

            stable_releases = [
                r
                for r in releases
                if not r.get("prerelease") and str(r.get("tag_name") or "").startswith("v")
            ]
            latest_rolling = next(
                (r for r in releases if str(r.get("tag_name") or "") == "latest"),
                None,
            )

            available_tags: list[str] = []
            if manifest_data or latest_rolling:
                available_tags.append("latest")
            for rel in stable_releases[:10]:
                tag_name = str(rel.get("tag_name") or "").strip()
                if tag_name and tag_name not in available_tags:
                    available_tags.append(tag_name)
            if stable_manifest_fallback:
                fb_tag = str(
                    stable_manifest_fallback.get("tag") or stable_manifest_fallback.get("version") or ""
                ).strip()
                if fb_tag and fb_tag not in available_tags:
                    available_tags.append(fb_tag)

            if channel == "stable":
                if not stable_releases:
                    if stable_manifest_fallback:
                        fb_tag = str(
                            stable_manifest_fallback.get("tag")
                            or stable_manifest_fallback.get("version")
                            or ""
                        ).strip()
                        git_sha = str(stable_manifest_fallback.get("git_sha") or "").strip()
                        commit_msg = str(stable_manifest_fallback.get("commit_message") or "").strip()
                        return {
                            "channel": "stable",
                            "version": str(stable_manifest_fallback.get("version") or fb_tag),
                            "tag": fb_tag,
                            "git_sha": git_sha,
                            "short_sha": str(stable_manifest_fallback.get("short_sha") or git_sha[:7]),
                            "build_time": str(stable_manifest_fallback.get("build_time") or "").strip(),
                            "release_name": f"StreamWeave {fb_tag}",
                            "release_notes": f"最新正式版提交：{commit_msg}" if commit_msg else "",
                            "release_url": str(
                                stable_manifest_fallback.get("release_url")
                                or f"https://github.com/{repo}/releases/tag/{fb_tag}"
                            ),
                            "prebuilt_available": True,
                            "available_tags": available_tags or [fb_tag],
                        }, None
                    if releases_status == 403:
                        return None, "GitHub API 触发匿名限流，请稍后再试或切换至最新构建通道"
                    return {
                        "channel": "stable",
                        "version": "",
                        "tag": "",
                        "git_sha": "",
                        "short_sha": "",
                        "build_time": "",
                        "release_name": "暂无正式版本（v*）",
                        "release_notes": "仓库当前尚未发布正式版本标签（v*），可切换至「最新构建 (main)」获取最新自动构建。",
                        "release_url": f"https://github.com/{repo}/releases",
                        "prebuilt_available": False,
                        "available_tags": available_tags,
                    }, None
                target_rel = stable_releases[0]
                tag_name = str(target_rel.get("tag_name") or "").strip()
                stable_manifest: dict[str, Any] | None = None
                try:
                    stable_manifest_url = (
                        f"https://github.com/{repo}/releases/download/{tag_name}/RELEASE_MANIFEST.json"
                    )
                    _, sm = await self._fetch_json(client, stable_manifest_url)
                    if isinstance(sm, dict):
                        stable_manifest = sm
                except Exception:  # noqa: BLE001
                    pass

                git_sha = str((stable_manifest or {}).get("git_sha") or "").strip()
                build_time = str(
                    (stable_manifest or {}).get("build_time")
                    or target_rel.get("published_at")
                    or ""
                ).strip()
                return {
                    "channel": "stable",
                    "version": str((stable_manifest or {}).get("version") or tag_name),
                    "tag": tag_name,
                    "git_sha": git_sha,
                    "short_sha": git_sha[:7] if git_sha else "",
                    "build_time": build_time,
                    "release_name": str(target_rel.get("name") or tag_name),
                    "release_notes": str(target_rel.get("body") or "").strip()[:4000],
                    "release_url": str(
                        target_rel.get("html_url")
                        or f"https://github.com/{repo}/releases/tag/{tag_name}"
                    ),
                    "prebuilt_available": bool(stable_manifest or target_rel.get("assets")),
                    "available_tags": available_tags or [tag_name],
                }, None

            # channel == "main"
            if manifest_data:
                git_sha = str(manifest_data.get("git_sha") or "").strip()
                notes = str((latest_rolling or {}).get("body") or "").strip()
                if not notes and manifest_data.get("commit_message"):
                    notes = f"最新提交：{manifest_data['commit_message']}"
                return {
                    "channel": "main",
                    "version": str(manifest_data.get("version") or "latest"),
                    "tag": str(manifest_data.get("tag") or "latest"),
                    "git_sha": git_sha,
                    "short_sha": str(manifest_data.get("short_sha") or git_sha[:7]),
                    "build_time": str(
                        manifest_data.get("build_time")
                        or (latest_rolling or {}).get("published_at")
                        or ""
                    ),
                    "release_name": str(
                        (latest_rolling or {}).get("name") or "StreamWeave Latest Build (main)"
                    ),
                    "release_notes": notes[:4000],
                    "release_url": str(
                        manifest_data.get("release_url")
                        or (latest_rolling or {}).get("html_url")
                        or f"https://github.com/{repo}/releases/tag/latest"
                    ),
                    "prebuilt_available": True,
                    "available_tags": available_tags or ["latest"],
                }, None

            if latest_rolling:
                return {
                    "channel": "main",
                    "version": str(latest_rolling.get("name") or "latest"),
                    "tag": "latest",
                    "git_sha": "",
                    "short_sha": "",
                    "build_time": str(latest_rolling.get("published_at") or ""),
                    "release_name": str(latest_rolling.get("name") or "StreamWeave Latest Build (main)"),
                    "release_notes": str(latest_rolling.get("body") or "").strip()[:4000],
                    "release_url": str(
                        latest_rolling.get("html_url")
                        or f"https://github.com/{repo}/releases/tag/latest"
                    ),
                    "prebuilt_available": True,
                    "available_tags": available_tags or ["latest"],
                }, None

            # Fallback: repo has not published any Release yet — inspect main branch HEAD commit.
            try:
                commit_status, commit_payload = await self._fetch_json(
                    client, main_commit_url, headers=gh_headers
                )
                if commit_status == 200 and isinstance(commit_payload, dict) and commit_payload.get("sha"):
                    sha = str(commit_payload["sha"]).strip()
                    commit_obj = commit_payload.get("commit") or {}
                    message = str(commit_obj.get("message") or "").splitlines()[0] if commit_obj.get("message") else ""
                    committer = commit_obj.get("committer") or {}
                    commit_date = str(committer.get("date") or "")
                    return {
                        "channel": "main",
                        "version": f"main+{sha[:7]}",
                        "tag": "latest",
                        "git_sha": sha,
                        "short_sha": sha[:7],
                        "build_time": commit_date,
                        "release_name": "main 分支最新提交（尚未生成预构建 Release）",
                        "release_notes": message,
                        "release_url": str(
                            commit_payload.get("html_url")
                            or f"https://github.com/{repo}/commit/{sha}"
                        ),
                        "prebuilt_available": False,
                        "available_tags": available_tags or ["latest"],
                    }, None
            except Exception as exc:  # noqa: BLE001
                if not manifest_error:
                    manifest_error = str(exc)

            if releases_status == 403:
                return None, "GitHub API 访问频率受限，请稍后再试"
            return None, (
                f"无法连接 GitHub 获取更新信息：{manifest_error}"
                if manifest_error
                else "暂未在 GitHub 上检测到可用的自动构建发布"
            )

    def _read_local_state_files(self, settings: Any) -> dict[str, Any]:
        logs_path = Path(getattr(settings, "logs_path", Path("./data/logs")))
        state_file = logs_path / "updater_state.json"
        rollback_file = logs_path / "updater_rollback.json"

        state: dict[str, Any] = {
            "job_id": None,
            "action": None,
            "status": "idle",
            "phase": "idle",
            "message": "空闲",
            "mode": None,
            "target_tag": None,
            "started_at": None,
            "finished_at": None,
            "error": None,
            "result_version": None,
            "result_git_sha": None,
            "logs": [],
            "busy": False,
        }
        if state_file.is_file():
            try:
                loaded = json.loads(state_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    state.update(loaded)
                    state["busy"] = state.get("status") == "running"
            except Exception:  # noqa: BLE001
                pass

        rollback: dict[str, Any] = {"available": False}
        if rollback_file.is_file():
            try:
                rb = json.loads(rollback_file.read_text(encoding="utf-8"))
                if isinstance(rb, dict):
                    rollback = {
                        "available": True,
                        "saved_at": rb.get("saved_at"),
                        "install_mode": rb.get("install_mode"),
                        "image_tag": rb.get("image_tag"),
                        "git_head": rb.get("git_head"),
                        "services": list((rb.get("images") or {}).keys()),
                    }
            except Exception:  # noqa: BLE001
                pass
        state["rollback"] = rollback
        return state

    async def probe_updater(
        self,
        settings: Any,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        updater_url = str(getattr(settings, "updater_url", "") or "").strip().rstrip("/")
        updater_secret = str(getattr(settings, "updater_secret", "") or "").strip()

        if not updater_url:
            return {
                "enabled": False,
                "reachable": False,
                "can_self_update": False,
                "busy": False,
                "reason": "未启用后台隔离更新服务（sw-updater），请在宿主机使用 ./scripts/update.sh 更新，或在安装时启用 docker-compose.updater.yml。",
            }
        if len(updater_secret) < 16:
            return {
                "enabled": True,
                "reachable": False,
                "can_self_update": False,
                "busy": False,
                "reason": "UPDATER_SECRET 未配置或长度不足，在线更新服务已安全锁定。",
            }

        client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(3.0, connect=2.0)}
        if transport is not None:
            client_kwargs["transport"] = transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get(f"{updater_url}/health")
                if resp.status_code != 200:
                    return {
                        "enabled": True,
                        "reachable": False,
                        "can_self_update": False,
                        "busy": False,
                        "reason": f"隔离更新服务返回异常状态（HTTP {resp.status_code}）。",
                    }
                data = resp.json() if resp.content else {}
                configured = bool(data.get("configured", True))
                busy = bool(data.get("busy", False))
                return {
                    "enabled": True,
                    "reachable": True,
                    "can_self_update": configured,
                    "busy": busy,
                    "reason": None if configured else "更新服务尚未配置有效密钥（UPDATER_SECRET）。",
                }
        except Exception:  # noqa: BLE001
            return {
                "enabled": True,
                "reachable": False,
                "can_self_update": False,
                "busy": False,
                "reason": "无法连接到隔离更新服务（sw-updater），请检查 sw-updater 容器是否正在运行。",
            }

    async def check_for_updates(
        self,
        settings: Any,
        *,
        force: bool = False,
        channel: str = "auto",
        github_transport: httpx.AsyncBaseTransport | None = None,
        updater_transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        current = get_build_info(settings)
        repo = self._validated_repo(settings)
        resolved_channel = _resolve_channel(channel, current)
        cache_key = (repo, resolved_channel)
        now = time.monotonic()

        cached = self._cache.get(cache_key)
        remote_info: dict[str, Any] | None = None
        check_error: str | None = None
        checked_at: str

        if not force and cached and (now - cached[0]) < UPDATE_CHECK_CACHE_TTL_SECONDS:
            remote_info = cached[1].get("latest")
            check_error = cached[1].get("check_error")
            checked_at = cached[1].get("checked_at") or datetime.now(timezone.utc).isoformat()
        else:
            async with self._check_lock:
                cached = self._cache.get(cache_key)
                if not force and cached and (time.monotonic() - cached[0]) < UPDATE_CHECK_CACHE_TTL_SECONDS:
                    remote_info = cached[1].get("latest")
                    check_error = cached[1].get("check_error")
                    checked_at = cached[1].get("checked_at") or datetime.now(timezone.utc).isoformat()
                else:
                    remote_info, check_error = await self._fetch_remote_release_info(
                        repo,
                        resolved_channel,
                        transport=github_transport,
                    )
                    checked_at = datetime.now(timezone.utc).isoformat()
                    self._cache[cache_key] = (
                        time.monotonic(),
                        {
                            "latest": remote_info,
                            "check_error": check_error,
                            "checked_at": checked_at,
                        },
                    )

        updater_state = await self.probe_updater(settings, transport=updater_transport)
        update_available = is_remote_newer(current, remote_info)

        return {
            "channel": resolved_channel,
            "current": current,
            "latest": remote_info,
            "update_available": update_available,
            "checked_at": checked_at,
            "check_error": check_error,
            "updater": updater_state,
        }

    def get_cached_summary(self, settings: Any) -> dict[str, Any]:
        """Non-blocking version summary for the global header/sidebar badge."""
        current = get_build_info(settings)
        repo = self._validated_repo(settings)
        resolved_channel = _resolve_channel("auto", current)
        cached = self._cache.get((repo, resolved_channel))

        if not cached and getattr(settings, "app_env", "production") != "test":
            # Kick off a single background refresh without blocking dashboard summary.
            if self._bg_refresh_task is None or self._bg_refresh_task.done():
                try:
                    loop = asyncio.get_running_loop()
                    self._bg_refresh_task = loop.create_task(
                        self._silent_refresh(settings, resolved_channel)
                    )
                except RuntimeError:
                    pass

        latest = cached[1].get("latest") if cached else None
        return {
            "current_version": current["version"],
            "current_short_sha": current["short_sha"],
            "install_mode": current["install_mode"],
            "latest_version": (latest or {}).get("version") or None,
            "latest_tag": (latest or {}).get("tag") or None,
            "update_available": is_remote_newer(current, latest),
            "checked_at": cached[1].get("checked_at") if cached else None,
        }

    async def _silent_refresh(self, settings: Any, channel: str) -> None:
        try:
            await self.check_for_updates(settings, force=False, channel=channel)
        except Exception as exc:  # noqa: BLE001
            logger.debug("Background update check skipped: %s", exc)

    async def get_updater_status(
        self,
        settings: Any,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        updater_url = str(getattr(settings, "updater_url", "") or "").strip().rstrip("/")
        updater_secret = str(getattr(settings, "updater_secret", "") or "").strip()
        fallback = self._read_local_state_files(settings)

        if not updater_url or len(updater_secret) < 16:
            return {
                **fallback,
                "updater_reachable": False,
                "updater_enabled": bool(updater_url),
            }

        client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(4.0, connect=2.0)}
        if transport is not None:
            client_kwargs["transport"] = transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get(
                    f"{updater_url}/status",
                    headers={"X-Updater-Token": updater_secret},
                )
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict):
                        data["updater_reachable"] = True
                        data["updater_enabled"] = True
                        return data
        except Exception:  # noqa: BLE001
            pass

        return {
            **fallback,
            "updater_reachable": False,
            "updater_enabled": True,
        }

    async def trigger_apply(
        self,
        settings: Any,
        *,
        target_tag: str | None = None,
        mode: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        updater_url = str(getattr(settings, "updater_url", "") or "").strip().rstrip("/")
        updater_secret = str(getattr(settings, "updater_secret", "") or "").strip()
        if not updater_url or len(updater_secret) < 16:
            raise RuntimeError(
                "在线更新服务（sw-updater）未启用或密钥未配置，请在宿主机执行 ./scripts/update.sh 进行更新。"
            )

        payload: dict[str, Any] = {}
        if target_tag is not None and target_tag.strip():
            payload["target_tag"] = validate_target_tag(target_tag)
        if mode is not None and mode.strip():
            cleaned_mode = mode.strip().lower()
            if cleaned_mode not in {"prebuilt", "source"}:
                raise ValueError("不支持的安装模式，仅允许 prebuilt 或 source")
            payload["mode"] = cleaned_mode

        client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(10.0, connect=4.0)}
        if transport is not None:
            client_kwargs["transport"] = transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(
                f"{updater_url}/apply",
                headers={"X-Updater-Token": updater_secret},
                json=payload,
            )
            data = resp.json() if resp.content else {}
            if resp.status_code not in {200, 202}:
                detail = data.get("detail") if isinstance(data, dict) else None
                raise RuntimeError(detail or f"更新服务拒绝请求（HTTP {resp.status_code}）")
            self.clear_cache()
            return data

    async def trigger_rollback(
        self,
        settings: Any,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> dict[str, Any]:
        updater_url = str(getattr(settings, "updater_url", "") or "").strip().rstrip("/")
        updater_secret = str(getattr(settings, "updater_secret", "") or "").strip()
        if not updater_url or len(updater_secret) < 16:
            raise RuntimeError(
                "在线更新服务（sw-updater）未启用，请在宿主机执行 ./scripts/update.sh --rollback 回滚。"
            )

        client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(10.0, connect=4.0)}
        if transport is not None:
            client_kwargs["transport"] = transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.post(
                f"{updater_url}/rollback",
                headers={"X-Updater-Token": updater_secret},
                json={},
            )
            data = resp.json() if resp.content else {}
            if resp.status_code not in {200, 202}:
                detail = data.get("detail") if isinstance(data, dict) else None
                raise RuntimeError(detail or f"更新服务拒绝回滚请求（HTTP {resp.status_code}）")
            self.clear_cache()
            return data


update_service = UpdateService()
