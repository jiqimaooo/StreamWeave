"""Isolated StreamWeave online updater sidecar (zero third-party dependencies).

Runs on the internal Compose network only (no host ports) and exposes a small
whitelisted HTTP API protected by ``X-Updater-Token`` (matching ``UPDATER_SECRET``):
  - GET  /health    -> liveness & busy flag (unauthenticated, no sensitive info)
  - GET  /status    -> current update job state, recent logs, rollback availability
  - POST /apply     -> pull prebuilt images (or sync/build source), migrate DB,
                       rolling-recreate stateless StreamWeave services, healthcheck
  - POST /rollback  -> restore previous recorded image snapshot & .env settings
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any
import urllib.error
import urllib.request
import uuid

TAG_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
MAX_LOG_LINES = 160
MIN_SECRET_LENGTH = 16

ROLLBACK_TAG_PREFIX = "streamweave-rollback"
MANAGED_SERVICES = ("streamweave-worker", "streamweave-api", "streamweave-web")
SENSITIVE_KEY_MARKERS = ("SECRET", "PASSWORD", "TOKEN", "COOKIE", "KEY")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def validate_tag(tag: str) -> str:
    cleaned = (tag or "").strip()
    if not cleaned or ".." in cleaned or not TAG_PATTERN.match(cleaned):
        raise ValueError(
            "非法的目标版本标签（仅允许字母、数字、点、下划线和连字符，且不能包含 '..'）"
        )
    return cleaned


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            values[key] = value.strip()
    return values


def upsert_env_values(path: Path, updates: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    remaining = dict(updates)
    new_lines: list[str] = []
    for line in lines:
        if "=" in line and not line.lstrip().startswith("#"):
            key = line.split("=", 1)[0].strip()
            if key in remaining:
                new_lines.append(f"{key}={remaining.pop(key)}")
                continue
        new_lines.append(line)
    for key, value in remaining.items():
        new_lines.append(f"{key}={value}")
    tmp_path = path.with_suffix(".env.updater.tmp")
    tmp_path.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp_path, 0o600)
    except OSError:
        pass
    os.replace(tmp_path, path)


def _compose_file_list(env_map: dict[str, str], host_dir: Path, mode: str) -> list[str]:
    raw = env_map.get("COMPOSE_FILE", "").strip()
    parts = [p.strip() for p in raw.split(":") if p.strip()] if raw else ["docker-compose.yml"]
    if "docker-compose.yml" not in parts:
        parts.insert(0, "docker-compose.yml")
    if mode == "prebuilt":
        if "docker-compose.prebuilt.yml" not in parts and (
            host_dir / "docker-compose.prebuilt.yml"
        ).is_file():
            idx = parts.index("docker-compose.yml") + 1
            parts.insert(idx, "docker-compose.prebuilt.yml")
    elif mode == "source":
        parts = [p for p in parts if p != "docker-compose.prebuilt.yml"]
    return [p for p in parts if (host_dir / p).is_file()]


@dataclass
class UpdaterConfig:
    host_dir: Path
    secret: str
    listen_host: str = "0.0.0.0"
    listen_port: int = 8099
    api_health_url: str = "http://streamweave-api:8080/health"
    web_health_url: str = "http://streamweave-web:80/"
    health_timeout_seconds: float = 90.0
    health_poll_interval: float = 2.0

    @classmethod
    def from_env(cls) -> UpdaterConfig:
        host_dir_raw = os.environ.get("STREAMWEAVE_HOST_DIR", "").strip()
        if not host_dir_raw:
            host_dir_raw = str(Path.cwd())
        return cls(
            host_dir=Path(host_dir_raw),
            secret=os.environ.get("UPDATER_SECRET", "").strip(),
            listen_host=os.environ.get("UPDATER_HOST", "0.0.0.0").strip() or "0.0.0.0",
            listen_port=int(os.environ.get("UPDATER_PORT", "8099") or "8099"),
            api_health_url=os.environ.get(
                "UPDATER_API_HEALTH_URL", "http://streamweave-api:8080/health"
            ).strip(),
            web_health_url=os.environ.get(
                "UPDATER_WEB_HEALTH_URL", "http://streamweave-web:80/"
            ).strip(),
            health_timeout_seconds=float(
                os.environ.get("UPDATER_HEALTH_TIMEOUT_SECONDS", "90") or "90"
            ),
            health_poll_interval=float(
                os.environ.get("UPDATER_HEALTH_POLL_INTERVAL", "2") or "2"
            ),
        )


class UpdaterEngine:
    """Thread-safe whitelisted update & rollback executor."""

    def __init__(self, config: UpdaterConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._busy = False
        self._state_path = self.config.host_dir / "data" / "logs" / "updater_state.json"
        self._rollback_path = self.config.host_dir / "data" / "logs" / "updater_rollback.json"
        self._state: dict[str, Any] = self._load_state()
        # Recover if the updater container was restarted mid-job.
        if self._state.get("status") == "running":
            self._state["status"] = "failed"
            self._state["error"] = "更新服务在作业执行期间发生重启，请重新检查服务状态。"
            self._state["finished_at"] = utc_now_iso()
            self._persist_state()

    @property
    def is_busy(self) -> bool:
        with self._lock:
            return self._busy

    def _default_state(self) -> dict[str, Any]:
        return {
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
        }

    def _load_state(self) -> dict[str, Any]:
        if not self._state_path.is_file():
            return self._default_state()
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                merged = self._default_state()
                merged.update(data)
                return merged
        except Exception:
            pass
        return self._default_state()

    def _persist_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            os.replace(tmp, self._state_path)
        except OSError:
            pass

    def _load_rollback_snapshot(self) -> dict[str, Any] | None:
        if not self._rollback_path.is_file():
            return None
        try:
            data = json.loads(self._rollback_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _save_rollback_snapshot(self, snapshot: dict[str, Any]) -> None:
        self._rollback_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._rollback_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(snapshot, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self._rollback_path)

    def _redact(self, text: str) -> str:
        env_map = parse_env_file(self.config.host_dir / ".env")
        cleaned = text
        for key, value in env_map.items():
            if len(value) >= 8 and any(marker in key.upper() for marker in SENSITIVE_KEY_MARKERS):
                cleaned = cleaned.replace(value, "***")
        if self.config.secret:
            cleaned = cleaned.replace(self.config.secret, "***")
        return cleaned

    def _append_log(self, line: str) -> None:
        ts = datetime.now(timezone.utc).strftime("%H:%M:%S")
        entry = f"[{ts}] {self._redact(line)}"
        with self._lock:
            logs = list(self._state.get("logs") or [])
            logs.append(entry)
            self._state["logs"] = logs[-MAX_LOG_LINES:]
            self._persist_state()

    def _set_phase(self, phase: str, message: str) -> None:
        with self._lock:
            self._state["phase"] = phase
            self._state["message"] = message
            self._persist_state()
        self._append_log(message)

    def get_status(self) -> dict[str, Any]:
        env_map = parse_env_file(self.config.host_dir / ".env")
        rollback = self._load_rollback_snapshot()
        rollback_summary = None
        if rollback:
            rollback_summary = {
                "available": True,
                "saved_at": rollback.get("saved_at"),
                "install_mode": rollback.get("install_mode"),
                "image_tag": rollback.get("image_tag"),
                "git_head": rollback.get("git_head"),
                "services": list((rollback.get("images") or {}).keys()),
            }
        with self._lock:
            state_copy = dict(self._state)
            busy = self._busy
        return {
            **state_copy,
            "busy": busy,
            "install_mode": env_map.get("STREAMWEAVE_INSTALL_MODE", "source") or "source",
            "image_tag": env_map.get("STREAMWEAVE_IMAGE_TAG", "latest") or "latest",
            "host_dir": str(self.config.host_dir),
            "updater_version": os.environ.get("APP_VERSION", "1.0.0"),
            "updater_git_sha": os.environ.get("APP_GIT_SHA", ""),
            "rollback": rollback_summary or {"available": False},
        }

    def start_apply(self, *, target_tag: str | None = None, mode: str | None = None) -> dict[str, Any]:
        env_map = parse_env_file(self.config.host_dir / ".env")
        resolved_mode = (mode or env_map.get("STREAMWEAVE_INSTALL_MODE") or "prebuilt").strip().lower()
        if resolved_mode not in {"prebuilt", "source"}:
            raise ValueError("不支持的安装模式，仅允许 prebuilt 或 source")
        resolved_tag = validate_tag(
            target_tag or env_map.get("STREAMWEAVE_IMAGE_TAG") or "latest"
        )

        with self._lock:
            if self._busy:
                raise RuntimeError("已有更新或回滚任务正在执行，请等待完成后再试")
            self._busy = True
            job_id = uuid.uuid4().hex[:12]
            self._state = {
                "job_id": job_id,
                "action": "apply",
                "status": "running",
                "phase": "preflight",
                "message": f"正在启动在线更新（模式: {resolved_mode}，目标版本: {resolved_tag}）",
                "mode": resolved_mode,
                "target_tag": resolved_tag,
                "started_at": utc_now_iso(),
                "finished_at": None,
                "error": None,
                "result_version": None,
                "result_git_sha": None,
                "logs": [],
            }
            self._persist_state()

        thread = threading.Thread(
            target=self._run_apply_job,
            args=(job_id, resolved_mode, resolved_tag),
            name=f"sw-updater-{job_id}",
            daemon=True,
        )
        thread.start()
        return self.get_status()

    def start_rollback(self) -> dict[str, Any]:
        snapshot = self._load_rollback_snapshot()
        if not snapshot:
            raise ValueError("当前没有可用的版本回滚快照")

        with self._lock:
            if self._busy:
                raise RuntimeError("已有更新或回滚任务正在执行，请等待完成后再试")
            self._busy = True
            job_id = uuid.uuid4().hex[:12]
            self._state = {
                "job_id": job_id,
                "action": "rollback",
                "status": "running",
                "phase": "rollback",
                "message": "正在启动版本回滚…",
                "mode": snapshot.get("install_mode"),
                "target_tag": snapshot.get("image_tag"),
                "started_at": utc_now_iso(),
                "finished_at": None,
                "error": None,
                "result_version": None,
                "result_git_sha": None,
                "logs": [],
            }
            self._persist_state()

        thread = threading.Thread(
            target=self._run_rollback_job,
            args=(job_id, snapshot),
            name=f"sw-rollback-{job_id}",
            daemon=True,
        )
        thread.start()
        return self.get_status()

    def _run_cmd(
        self,
        cmd: list[str],
        *,
        env: dict[str, str] | None = None,
        timeout: int = 600,
        check: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        merged_env = os.environ.copy()
        if env:
            merged_env.update(env)
        proc = subprocess.run(
            cmd,
            cwd=str(self.config.host_dir),
            env=merged_env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        for stream in (proc.stdout, proc.stderr):
            if not stream:
                continue
            for line in stream.splitlines()[-25:]:
                stripped = line.strip()
                if stripped:
                    self._append_log(stripped)
        if check and proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()
            summary = tail[-1] if tail else f"退出码 {proc.returncode}"
            raise RuntimeError(f"命令执行失败 ({cmd[0]}): {self._redact(summary)}")
        return proc

    def _run_quiet_cmd(
        self,
        cmd: list[str],
        *,
        cwd: str | None = None,
        timeout: int = 30,
    ) -> subprocess.CompletedProcess[str] | None:
        try:
            return subprocess.run(
                cmd,
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

    def _inspect_container(self, name: str) -> dict[str, Any] | None:
        proc = self._run_quiet_cmd(["docker", "inspect", name], timeout=15)
        if not proc or proc.returncode != 0:
            return None
        try:
            items = json.loads(proc.stdout)
            return items[0] if isinstance(items, list) and items else None
        except Exception:
            return None

    def _detect_project_and_verify_mount(self) -> tuple[str, bool]:
        api_info = self._inspect_container("sw-api")
        project_name = ""
        if api_info:
            labels = (api_info.get("Config") or {}).get("Labels") or {}
            project_name = str(labels.get("com.docker.compose.project") or "").strip()
            expected_media = os.path.normpath(str(self.config.host_dir / "data" / "media-library"))
            for mount in api_info.get("Mounts") or []:
                if mount.get("Destination") == "/data/media-library":
                    actual_source = os.path.normpath(str(mount.get("Source") or ""))
                    if actual_source and actual_source != expected_media:
                        raise RuntimeError(
                            f"宿主机路径校验失败：sw-api 挂载的媒体目录为 {actual_source}，"
                            f"与 STREAMWEAVE_HOST_DIR ({self.config.host_dir}) 不一致，已中止升级以保护数据。"
                        )
        if not project_name:
            project_name = re.sub(r"[^a-z0-9_-]+", "", self.config.host_dir.name.lower()) or "streamweave"

        emby_proxy_running = self._inspect_container("sw-emby-proxy") is not None
        return project_name, emby_proxy_running

    def _build_compose_base_cmd(
        self, project_name: str, compose_files: list[str]
    ) -> list[str]:
        cmd = [
            "docker",
            "compose",
            "-p",
            project_name,
            "--project-directory",
            str(self.config.host_dir),
        ]
        for rel in compose_files:
            cmd.extend(["-f", str(self.config.host_dir / rel)])
        return cmd

    def _capture_rollback_snapshot(
        self, env_map: dict[str, str], include_emby_proxy: bool
    ) -> dict[str, Any]:
        service_containers = {
            "streamweave-api": "sw-api",
            "streamweave-worker": "sw-worker",
            "streamweave-web": "sw-web",
        }
        if include_emby_proxy:
            service_containers["emby-proxy"] = "sw-emby-proxy"

        images: dict[str, dict[str, str]] = {}
        for service, container in service_containers.items():
            info = self._inspect_container(container)
            if not info:
                continue
            image_id = str(info.get("Image") or "")
            image_name = str((info.get("Config") or {}).get("Image") or "")
            rollback_ref = f"{ROLLBACK_TAG_PREFIX}-{service}:prev"
            tagged = False
            for candidate_ref in dict.fromkeys(r for r in (image_id, image_name) if r):
                tag_proc = self._run_quiet_cmd(
                    ["docker", "tag", candidate_ref, rollback_ref],
                    timeout=30,
                )
                if tag_proc and tag_proc.returncode == 0:
                    tagged = True
                    break
            images[service] = {
                "container": container,
                "image_id": image_id,
                "image_name": image_name,
                "rollback_ref": rollback_ref if tagged else "",
            }

        git_head = ""
        if (self.config.host_dir / ".git").exists():
            proc = self._run_quiet_cmd(
                ["git", "rev-parse", "HEAD"],
                cwd=str(self.config.host_dir),
                timeout=15,
            )
            if proc and proc.returncode == 0:
                git_head = proc.stdout.strip()

        snapshot = {
            "saved_at": utc_now_iso(),
            "install_mode": env_map.get("STREAMWEAVE_INSTALL_MODE", "source") or "source",
            "image_registry": env_map.get("STREAMWEAVE_IMAGE_REGISTRY", "ghcr.io/jiqimaooo"),
            "image_tag": env_map.get("STREAMWEAVE_IMAGE_TAG", "latest") or "latest",
            "api_image": env_map.get("STREAMWEAVE_API_IMAGE", ""),
            "updater_image": env_map.get("STREAMWEAVE_UPDATER_IMAGE", ""),
            "compose_file": env_map.get("COMPOSE_FILE", "docker-compose.yml"),
            "compose_profiles": env_map.get("COMPOSE_PROFILES", ""),
            "git_head": git_head,
            "images": images,
        }
        self._save_rollback_snapshot(snapshot)
        return snapshot

    def _check_web_container_health(self) -> bool:
        """Fallback health check for sw-web when updater is not attached to api_proxy network."""
        info = self._inspect_container("sw-web")
        if not info:
            return False
        state = info.get("State") or {}
        if not state.get("Running"):
            return False
        health_status = str((state.get("Health") or {}).get("Status") or "").lower()
        if health_status == "healthy":
            return True
        proc = self._run_quiet_cmd(
            ["docker", "exec", "sw-web", "wget", "-qO-", "-T", "3", "http://127.0.0.1/"],
            timeout=6,
        )
        return bool(proc and proc.returncode == 0)

    def _poll_health(self) -> tuple[bool, dict[str, Any]]:
        deadline = time.monotonic() + self.config.health_timeout_seconds
        last_api_data: dict[str, Any] = {}
        api_ok = False
        web_ok = False

        while time.monotonic() < deadline:
            if not api_ok:
                try:
                    with urllib.request.urlopen(self.config.api_health_url, timeout=4) as resp:
                        if 200 <= resp.status < 300:
                            body = resp.read().decode("utf-8", errors="replace")
                            try:
                                parsed = json.loads(body)
                                if isinstance(parsed, dict):
                                    last_api_data = parsed
                            except json.JSONDecodeError:
                                pass
                            api_ok = True
                except (urllib.error.URLError, TimeoutError, OSError):
                    pass

            if not web_ok:
                try:
                    with urllib.request.urlopen(self.config.web_health_url, timeout=4) as resp:
                        if 200 <= resp.status < 400:
                            web_ok = True
                except (urllib.error.URLError, TimeoutError, OSError):
                    if self._check_web_container_health():
                        web_ok = True

            if api_ok and web_ok:
                return True, last_api_data
            time.sleep(self.config.health_poll_interval)

        self._append_log(f"健康检查未就绪（api_ok={api_ok}, web_ok={web_ok}）")
        return False, last_api_data

    def _restore_from_snapshot(
        self,
        snapshot: dict[str, Any],
        project_name: str,
        include_emby_proxy: bool,
    ) -> None:
        env_path = self.config.host_dir / ".env"
        restore_env = {
            "STREAMWEAVE_INSTALL_MODE": str(snapshot.get("install_mode") or "prebuilt"),
            "STREAMWEAVE_IMAGE_TAG": str(snapshot.get("image_tag") or "latest"),
            "STREAMWEAVE_API_IMAGE": str(snapshot.get("api_image") or ""),
            "STREAMWEAVE_UPDATER_IMAGE": str(snapshot.get("updater_image") or ""),
            "COMPOSE_FILE": str(snapshot.get("compose_file") or "docker-compose.yml"),
        }
        upsert_env_values(env_path, restore_env)

        # Re-tag saved previous image snapshots back to the expected image names so
        # rollback succeeds even when both old and new builds shared the `:latest` tag.
        images = snapshot.get("images") or {}
        for service, meta in images.items():
            rollback_ref = meta.get("rollback_ref")
            image_name = meta.get("image_name")
            if rollback_ref and image_name:
                self._run_cmd(["docker", "tag", rollback_ref, image_name], check=False, timeout=30)

        env_map = parse_env_file(env_path)
        compose_files = _compose_file_list(
            env_map, self.config.host_dir, restore_env["STREAMWEAVE_INSTALL_MODE"]
        )
        base_cmd = self._build_compose_base_cmd(project_name, compose_files)
        services = ["streamweave-worker"]
        if include_emby_proxy and "docker-compose.emby-proxy.yml" in compose_files:
            services.append("emby-proxy")
        services.extend(["streamweave-api", "streamweave-web"])
        for svc in services:
            self._run_cmd(
                [*base_cmd, "up", "-d", "--no-deps", "--no-build", svc],
                env=env_map,
                timeout=180,
            )

    def _run_apply_job(self, job_id: str, mode: str, target_tag: str) -> None:
        env_path = self.config.host_dir / ".env"
        snapshot: dict[str, Any] | None = None
        project_name = "streamweave"
        include_emby_proxy = False
        recreated = False
        try:
            self._set_phase("preflight", "正在执行升级前检查并保存当前版本回滚点…")
            env_map = parse_env_file(env_path)
            project_name, emby_proxy_running = self._detect_project_and_verify_mount()
            has_emby_proxy_cfg = (
                "docker-compose.emby-proxy.yml" in env_map.get("COMPOSE_FILE", "")
                and "bundled-emby" in env_map.get("COMPOSE_PROFILES", "")
            )
            include_emby_proxy = emby_proxy_running or has_emby_proxy_cfg
            snapshot = self._capture_rollback_snapshot(env_map, include_emby_proxy)

            registry = (
                env_map.get("STREAMWEAVE_IMAGE_REGISTRY", "ghcr.io/jiqimaooo").strip()
                or "ghcr.io/jiqimaooo"
            )
            compose_files = _compose_file_list(env_map, self.config.host_dir, mode)
            if mode == "prebuilt" and "docker-compose.prebuilt.yml" not in compose_files:
                raise RuntimeError(
                    "项目目录中缺少 docker-compose.prebuilt.yml，请先同步最新代码或使用 ./scripts/update.sh。"
                )

            planned_env = dict(env_map)
            planned_env["STREAMWEAVE_INSTALL_MODE"] = mode
            planned_env["STREAMWEAVE_IMAGE_REGISTRY"] = registry
            planned_env["STREAMWEAVE_IMAGE_TAG"] = target_tag
            planned_env["COMPOSE_FILE"] = ":".join(compose_files)
            if mode == "prebuilt":
                planned_env["STREAMWEAVE_API_IMAGE"] = f"{registry}/streamweave-api:{target_tag}"
                planned_env["STREAMWEAVE_UPDATER_IMAGE"] = f"{registry}/streamweave-updater:{target_tag}"
            else:
                planned_env["STREAMWEAVE_API_IMAGE"] = ""
                planned_env["STREAMWEAVE_UPDATER_IMAGE"] = ""

            base_cmd = self._build_compose_base_cmd(project_name, compose_files)
            target_services = ["streamweave-migrate", *MANAGED_SERVICES]
            if include_emby_proxy and "docker-compose.emby-proxy.yml" in compose_files:
                target_services.append("emby-proxy")

            if mode == "prebuilt":
                self._set_phase("pull", f"正在从 GHCR 拉取多架构预构建镜像（标签: {target_tag}）…")
                self._run_cmd([*base_cmd, "pull", *target_services], env=planned_env, timeout=900)
            else:
                self._set_phase("source_sync", "正在同步最新仓库代码…")
                if not (self.config.host_dir / ".git").exists():
                    raise RuntimeError(
                        "当前目录不是 Git 仓库，无法在源码模式自动拉取代码；请切换为预构建模式或手动更新。"
                    )
                dirty = subprocess.run(
                    ["git", "status", "--porcelain"],
                    cwd=str(self.config.host_dir),
                    capture_output=True,
                    text=True,
                    timeout=20,
                    check=False,
                )
                if dirty.returncode == 0 and dirty.stdout.strip():
                    raise RuntimeError(
                        "检测到本地源码存在未提交修改，为保护你的更改已中止自动更新；请在终端处理后再更新。"
                    )
                self._run_cmd(["git", "fetch", "--tags", "origin"], timeout=180)
                if target_tag in {"latest", "main"}:
                    self._run_cmd(["git", "checkout", "main"], timeout=60)
                    self._run_cmd(["git", "pull", "--ff-only", "origin", "main"], timeout=180)
                else:
                    self._run_cmd(["git", "checkout", target_tag], timeout=60)

                self._set_phase("build", "正在本地构建新版本容器镜像（可能需要数分钟）…")
                self._run_cmd(
                    [*base_cmd, "build", *target_services],
                    env=planned_env,
                    timeout=1800,
                )

            # Persist updated env only after pull/build succeeded.
            upsert_env_values(
                env_path,
                {
                    "STREAMWEAVE_INSTALL_MODE": planned_env["STREAMWEAVE_INSTALL_MODE"],
                    "STREAMWEAVE_IMAGE_REGISTRY": planned_env["STREAMWEAVE_IMAGE_REGISTRY"],
                    "STREAMWEAVE_IMAGE_TAG": planned_env["STREAMWEAVE_IMAGE_TAG"],
                    "STREAMWEAVE_API_IMAGE": planned_env["STREAMWEAVE_API_IMAGE"],
                    "STREAMWEAVE_UPDATER_IMAGE": planned_env["STREAMWEAVE_UPDATER_IMAGE"],
                    "COMPOSE_FILE": planned_env["COMPOSE_FILE"],
                },
            )

            self._set_phase("migrate", "正在执行数据库结构迁移（不动数据库与 Emby 数据）…")
            self._run_cmd(
                [*base_cmd, "run", "--rm", "--no-deps", "streamweave-migrate"],
                env=planned_env,
                timeout=300,
            )

            self._set_phase("recreate", "正在平滑滚动重启业务容器（Worker / API / Web）…")
            recreated = True
            rollout_order = ["streamweave-worker"]
            if include_emby_proxy and "docker-compose.emby-proxy.yml" in compose_files:
                rollout_order.append("emby-proxy")
            rollout_order.extend(["streamweave-api", "streamweave-web"])
            for svc in rollout_order:
                self._append_log(f"重建服务: {svc}")
                self._run_cmd(
                    [*base_cmd, "up", "-d", "--no-deps", "--no-build", svc],
                    env=planned_env,
                    timeout=180,
                )

            self._set_phase("healthcheck", "正在等待新版 API 与 Web 服务健康就绪…")
            healthy, api_data = self._poll_health()
            if not healthy:
                raise RuntimeError("新版本启动后健康检查超时（90s 内未就绪）")

            with self._lock:
                self._state["status"] = "succeeded"
                self._state["phase"] = "completed"
                self._state["message"] = "在线更新完成，所有核心服务已健康就绪！"
                self._state["finished_at"] = utc_now_iso()
                self._state["result_version"] = api_data.get("version")
                self._state["result_git_sha"] = api_data.get("git_sha")
                self._persist_state()
            self._append_log(
                f"更新成功：version={api_data.get('version') or target_tag}, sha={(api_data.get('git_sha') or '')[:7]}"
            )
        except Exception as exc:
            err_msg = self._redact(str(exc))
            self._append_log(f"升级异常：{err_msg}")
            rolled_back = False
            if recreated and snapshot:
                try:
                    self._set_phase("rollback", "新版本启动异常，正在自动回滚到升级前版本…")
                    self._restore_from_snapshot(snapshot, project_name, include_emby_proxy)
                    ok, _ = self._poll_health()
                    rolled_back = ok
                except Exception as rb_exc:
                    self._append_log(f"自动回滚失败：{self._redact(str(rb_exc))}")
            elif snapshot and not recreated:
                # Restore .env if pull/migrate failed before recreate
                upsert_env_values(
                    env_path,
                    {
                        "STREAMWEAVE_INSTALL_MODE": str(snapshot.get("install_mode") or "prebuilt"),
                        "STREAMWEAVE_IMAGE_TAG": str(snapshot.get("image_tag") or "latest"),
                        "STREAMWEAVE_API_IMAGE": str(snapshot.get("api_image") or ""),
                        "STREAMWEAVE_UPDATER_IMAGE": str(snapshot.get("updater_image") or ""),
                        "COMPOSE_FILE": str(snapshot.get("compose_file") or "docker-compose.yml"),
                    },
                )
            with self._lock:
                self._state["status"] = "rolled_back" if rolled_back else "failed"
                self._state["phase"] = "rolled_back" if rolled_back else "failed"
                self._state["error"] = err_msg
                self._state["message"] = (
                    f"升级失败并已自动回滚至原版本：{err_msg}"
                    if rolled_back
                    else f"升级失败：{err_msg}"
                )
                self._state["finished_at"] = utc_now_iso()
                self._persist_state()
        finally:
            with self._lock:
                self._busy = False

    def _run_rollback_job(self, job_id: str, snapshot: dict[str, Any]) -> None:
        try:
            self._set_phase("rollback", "正在恢复上一版本配置与容器镜像…")
            project_name, emby_proxy_running = self._detect_project_and_verify_mount()
            include_emby_proxy = emby_proxy_running or "emby-proxy" in (snapshot.get("images") or {})
            self._restore_from_snapshot(snapshot, project_name, include_emby_proxy)
            self._set_phase("healthcheck", "正在验证回滚后服务健康状态…")
            healthy, api_data = self._poll_health()
            if not healthy:
                raise RuntimeError("回滚后健康检查超时，请检查容器日志")
            with self._lock:
                self._state["status"] = "succeeded"
                self._state["phase"] = "completed"
                self._state["message"] = "已成功回滚至上一版本，服务运行正常。"
                self._state["finished_at"] = utc_now_iso()
                self._state["result_version"] = api_data.get("version")
                self._state["result_git_sha"] = api_data.get("git_sha")
                self._persist_state()
        except Exception as exc:
            err_msg = self._redact(str(exc))
            self._append_log(f"回滚异常：{err_msg}")
            with self._lock:
                self._state["status"] = "failed"
                self._state["phase"] = "failed"
                self._state["error"] = err_msg
                self._state["message"] = f"回滚失败：{err_msg}"
                self._state["finished_at"] = utc_now_iso()
                self._persist_state()
        finally:
            with self._lock:
                self._busy = False


def make_handler(engine: UpdaterEngine) -> type[BaseHTTPRequestHandler]:
    class UpdaterHandler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: D401
            # Suppress default stderr chatter containing paths/headers
            return

        def _send_json(self, status: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _authorize(self) -> bool:
            secret = engine.config.secret
            if not secret or len(secret) < MIN_SECRET_LENGTH:
                self._send_json(
                    HTTPStatus.SERVICE_UNAVAILABLE,
                    {"detail": "UPDATER_SECRET 未配置或长度不足，在线更新服务已处于安全锁定状态"},
                )
                return False
            token = (self.headers.get("X-Updater-Token") or "").strip()
            if not token or not hmac.compare_digest(token, secret):
                self._send_json(HTTPStatus.UNAUTHORIZED, {"detail": "无效的更新器凭据"})
                return False
            return True

        def _read_json_body(self) -> dict[str, Any]:
            raw_len = self.headers.get("Content-Length")
            if not raw_len:
                return {}
            try:
                length = int(raw_len)
            except ValueError:
                raise ValueError("无效的 Content-Length") from None
            if length <= 0:
                return {}
            if length > 65536:
                raise ValueError("请求体过大")
            raw = self.rfile.read(length)
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("请求体必须是 JSON 对象")
            return data

        def do_GET(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if path == "/health":
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "busy": engine.is_busy,
                        "configured": len(engine.config.secret) >= MIN_SECRET_LENGTH,
                    },
                )
                return
            if path == "/status":
                if not self._authorize():
                    return
                self._send_json(HTTPStatus.OK, engine.get_status())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"detail": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            path = self.path.split("?", 1)[0]
            if not self._authorize():
                return
            if path == "/apply":
                try:
                    payload = self._read_json_body()
                    result = engine.start_apply(
                        target_tag=payload.get("target_tag"),
                        mode=payload.get("mode"),
                    )
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"detail": str(exc)})
                    return
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"detail": str(exc)})
                    return
                self._send_json(HTTPStatus.ACCEPTED, result)
                return

            if path == "/rollback":
                try:
                    result = engine.start_rollback()
                except ValueError as exc:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"detail": str(exc)})
                    return
                except RuntimeError as exc:
                    self._send_json(HTTPStatus.CONFLICT, {"detail": str(exc)})
                    return
                self._send_json(HTTPStatus.ACCEPTED, result)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"detail": "Not found"})

    return UpdaterHandler


def serve() -> None:
    config = UpdaterConfig.from_env()
    engine = UpdaterEngine(config)
    server = ThreadingHTTPServer((config.listen_host, config.listen_port), make_handler(engine))
    print(
        f"StreamWeave updater listening on {config.listen_host}:{config.listen_port} "
        f"(host_dir={config.host_dir})",
        flush=True,
    )
    server.serve_forever()


if __name__ == "__main__":
    serve()
