"""Tests for version metadata, GitHub update checking, isolated sw-updater sidecar, and compose overlays."""

from __future__ import annotations

import http.client
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import threading
import time
from typing import Any

import httpx
import pytest
import yaml

from apps.updater.main import (
    UpdaterConfig,
    UpdaterEngine,
    make_handler,
    parse_env_file,
    upsert_env_values,
    validate_tag,
)
from internal.config.settings import Settings, get_settings, warn_unknown_env_keys
from internal.updater.service import UpdateService, validate_target_tag
from internal.version import get_build_info, is_remote_newer, parse_semver

ROOT = Path(__file__).resolve().parents[1]


def test_version_semver_and_remote_comparison():
    assert parse_semver("v0.2.1") == (0, 2, 1)
    assert parse_semver("0.1.0+abc1234") == (0, 1, 0)
    assert parse_semver("latest") is None

    cur = {
        "version": "0.1.0+aaaa111",
        "base_version": "0.1.0",
        "git_sha": "aaaa111111111111111111111111111111111111",
        "build_time": "2027-01-01T10:00:00Z",
    }
    same = {
        "version": "0.1.0+aaaa111",
        "git_sha": "aaaa111111111111111111111111111111111111",
        "build_time": "2027-01-01T10:00:00Z",
    }
    newer = {
        "version": "0.1.0+bbbb222",
        "git_sha": "bbbb222222222222222222222222222222222222",
        "build_time": "2027-01-02T10:00:00Z",
    }
    older = {
        "version": "0.1.0+0000999",
        "git_sha": "0000999999999999999999999999999999999999",
        "build_time": "2026-12-31T10:00:00Z",
    }
    assert is_remote_newer(cur, same) is False
    assert is_remote_newer(cur, newer) is True
    assert is_remote_newer(cur, older) is False

    # Semver fallback when git_sha is absent (local dev builds)
    local_no_sha = {"version": "0.1.0", "base_version": "0.1.0", "git_sha": ""}
    assert is_remote_newer(local_no_sha, {"version": "v0.2.0", "tag": "v0.2.0"}) is True
    assert is_remote_newer(local_no_sha, {"version": "v0.1.0", "tag": "v0.1.0"}) is False


def test_build_info_and_env_whitelist(tmp_path: Path):
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_version="0.1.0+1234567",
        app_git_sha="1234567890abcdef1234567890abcdef12345678",
        app_build_time="2027-01-02T05:00:00Z",
        app_build_source="ghcr",
        streamweave_install_mode="prebuilt",
        streamweave_image_tag="latest",
        updater_secret="test_updater_" + "a" * 24,
    )
    info = get_build_info(settings)
    assert info["version"] == "0.1.0+1234567"
    assert info["short_sha"] == "1234567"
    assert info["install_mode"] == "prebuilt"
    assert ("test_updater_" + "a" * 24) not in repr(settings)

    env_file = tmp_path / ".env"
    env_file.write_text(
        "\n".join(
            [
                "STREAMWEAVE_INSTALL_MODE=prebuilt",
                "STREAMWEAVE_IMAGE_REGISTRY=ghcr.io/jiqimaooo",
                "STREAMWEAVE_IMAGE_TAG=latest",
                "STREAMWEAVE_API_IMAGE=ghcr.io/jiqimaooo/streamweave-api:latest",
                "STREAMWEAVE_UPDATER_IMAGE=ghcr.io/jiqimaooo/streamweave-updater:latest",
                "STREAMWEAVE_HOST_DIR=/opt/StreamWeave",
                "UPDATER_ENABLED=true",
                "UPDATER_SECRET=" + ("u" * 32),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert warn_unknown_env_keys(env_file) == []


def test_tag_validation_blocks_injection():
    for good in ("latest", "main", "v0.2.0", "0.2.0-rc1", "sha-abcdef1"):
        assert validate_tag(good) == good
        assert validate_target_tag(good) == good

    for bad in ("", "../etc/passwd", "latest;rm -rf /", "-flag", "v1 2", "a..b"):
        with pytest.raises(ValueError):
            validate_tag(bad)
        with pytest.raises(ValueError):
            validate_target_tag(bad)


@pytest.mark.asyncio
async def test_update_service_prefers_release_manifest_and_probes_updater():
    service = UpdateService()
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_version="0.1.0+aaaa111",
        app_git_sha="aaaa111111111111111111111111111111111111",
        app_build_time="2027-01-01T10:00:00Z",
        app_build_source="ghcr",
        streamweave_install_mode="prebuilt",
        streamweave_image_tag="latest",
        streamweave_github_repo="jiqimaooo/StreamWeave",
        updater_url="http://updater.test:8099",
        updater_secret="t" * 32,
    )

    def gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/RELEASE_MANIFEST.json"):
            return httpx.Response(
                200,
                json={
                    "channel": "main",
                    "version": "0.1.0+bbbb222",
                    "tag": "latest",
                    "git_sha": "bbbb222222222222222222222222222222222222",
                    "short_sha": "bbbb222",
                    "build_time": "2027-01-02T12:00:00Z",
                    "commit_message": "支持在线更新",
                    "release_url": "https://github.com/jiqimaooo/StreamWeave/releases/tag/latest",
                },
            )
        if request.url.path.endswith("/releases"):
            return httpx.Response(
                200,
                json=[
                    {
                        "tag_name": "latest",
                        "name": "StreamWeave Latest Build (main)",
                        "prerelease": True,
                        "draft": False,
                        "body": "最新 main 自动构建",
                        "published_at": "2027-01-02T12:00:00Z",
                        "html_url": "https://github.com/jiqimaooo/StreamWeave/releases/tag/latest",
                    },
                    {
                        "tag_name": "v0.2.0",
                        "name": "StreamWeave v0.2.0",
                        "prerelease": False,
                        "draft": False,
                        "body": "正式版发布",
                        "published_at": "2027-01-02T09:00:00Z",
                        "html_url": "https://github.com/jiqimaooo/StreamWeave/releases/tag/v0.2.0",
                        "assets": [{"name": "streamweave-deploy-v0.2.0.tar.gz"}],
                    },
                ],
            )
        return httpx.Response(404)

    def updater_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok", "busy": False, "configured": True})
        if request.url.path == "/apply":
            assert request.headers.get("X-Updater-Token") == settings.updater_secret
            body = json.loads(request.content)
            assert body == {"target_tag": "latest"}
            return httpx.Response(
                202,
                json={
                    "job_id": "job123",
                    "action": "apply",
                    "status": "running",
                    "phase": "preflight",
                    "target_tag": "latest",
                    "mode": "prebuilt",
                    "busy": True,
                },
            )
        return httpx.Response(404)

    res = await service.check_for_updates(
        settings,
        force=True,
        channel="auto",
        github_transport=httpx.MockTransport(gh_handler),
        updater_transport=httpx.MockTransport(updater_handler),
    )
    assert res["channel"] == "main"
    assert res["update_available"] is True
    assert res["latest"]["version"] == "0.1.0+bbbb222"
    assert res["latest"]["available_tags"] == ["latest", "v0.2.0"]
    assert res["updater"]["can_self_update"] is True

    # Cached summary should now reflect the discovered update without any network call
    summary = service.get_cached_summary(settings)
    assert summary["update_available"] is True
    assert summary["latest_version"] == "0.1.0+bbbb222"

    # Trigger apply proxies securely with X-Updater-Token
    applied = await service.trigger_apply(
        settings,
        target_tag="latest",
        transport=httpx.MockTransport(updater_handler),
    )
    assert applied["job_id"] == "job123"
    assert applied["status"] == "running"


def test_updater_http_auth_and_apply_lifecycle(tmp_path: Path, monkeypatch):
    # Prepare isolated synthetic host_dir with minimal compose files and .env
    (tmp_path / "docker-compose.yml").write_text("services: {}\n", encoding="utf-8")
    (tmp_path / "docker-compose.prebuilt.yml").write_text("services: {}\n", encoding="utf-8")
    (tmp_path / "data" / "media-library").mkdir(parents=True)
    (tmp_path / "data" / "logs").mkdir(parents=True)
    upsert_env_values(
        tmp_path / ".env",
        {
            "STREAMWEAVE_INSTALL_MODE": "prebuilt",
            "STREAMWEAVE_IMAGE_REGISTRY": "ghcr.io/jiqimaooo",
            "STREAMWEAVE_IMAGE_TAG": "latest",
            "STREAMWEAVE_API_IMAGE": "ghcr.io/jiqimaooo/streamweave-api:latest",
            "COMPOSE_FILE": "docker-compose.yml:docker-compose.prebuilt.yml",
        },
    )

    secret = "s" * 36
    config = UpdaterConfig(
        host_dir=tmp_path,
        secret=secret,
        health_timeout_seconds=2.0,
        health_poll_interval=0.05,
    )
    engine = UpdaterEngine(config)

    executed_cmds: list[list[str]] = []

    class FakeProc:
        returncode = 0
        stdout = "ok"
        stderr = ""

    def fake_inspect(name: str) -> dict[str, Any] | None:
        if name == "sw-api":
            return {
                "Image": "sha256:oldapi",
                "Config": {
                    "Image": "ghcr.io/jiqimaooo/streamweave-api:latest",
                    "Labels": {"com.docker.compose.project": "streamweave"},
                },
                "Mounts": [
                    {
                        "Destination": "/data/media-library",
                        "Source": str(tmp_path / "data" / "media-library"),
                    }
                ],
            }
        if name in {"sw-worker", "sw-web"}:
            return {
                "Image": f"sha256:old{name}",
                "Config": {"Image": f"ghcr.io/jiqimaooo/{name}:latest"},
            }
        return None

    def fake_run_cmd(cmd: list[str], *, env=None, timeout=600, check=True):
        executed_cmds.append(cmd)
        return FakeProc()

    monkeypatch.setattr(engine, "_inspect_container", fake_inspect)
    monkeypatch.setattr(engine, "_run_cmd", fake_run_cmd)
    monkeypatch.setattr(
        engine,
        "_poll_health",
        lambda: (True, {"version": "v0.2.0", "git_sha": "abcdef1234567890"}),
    )

    server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(engine))
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        # /health requires no auth
        conn.request("GET", "/health")
        resp = conn.getresponse()
        assert resp.status == 200
        assert json.loads(resp.read())["configured"] is True

        # /status without token -> 401
        conn.request("GET", "/status")
        resp = conn.getresponse()
        assert resp.status == 401
        resp.read()

        # /apply with invalid tag -> 400
        conn.request(
            "POST",
            "/apply",
            body=json.dumps({"target_tag": "bad;cmd"}),
            headers={
                "Content-Type": "application/json",
                "X-Updater-Token": secret,
            },
        )
        resp = conn.getresponse()
        assert resp.status == 400
        resp.read()

        # /apply valid tag -> 202 and completes asynchronously
        conn.request(
            "POST",
            "/apply",
            body=json.dumps({"target_tag": "v0.2.0"}),
            headers={
                "Content-Type": "application/json",
                "X-Updater-Token": secret,
            },
        )
        resp = conn.getresponse()
        assert resp.status == 202
        resp.read()

        # Poll until completion
        status_payload = {}
        for _ in range(40):
            conn.request("GET", "/status", headers={"X-Updater-Token": secret})
            resp = conn.getresponse()
            assert resp.status == 200
            status_payload = json.loads(resp.read())
            if status_payload["status"] != "running":
                break
            time.sleep(0.05)

        assert status_payload["status"] == "succeeded"
        assert status_payload["result_version"] == "v0.2.0"
        assert status_payload["rollback"]["available"] is True

        # Verify .env updated cleanly and compose commands followed safe rollout order
        updated_env = parse_env_file(tmp_path / ".env")
        assert updated_env["STREAMWEAVE_IMAGE_TAG"] == "v0.2.0"
        assert updated_env["STREAMWEAVE_API_IMAGE"] == "ghcr.io/jiqimaooo/streamweave-api:v0.2.0"
        assert any("pull" in cmd for cmd in executed_cmds)
        assert any("streamweave-migrate" in cmd and "run" in cmd for cmd in executed_cmds)
        recreate_order = [
            cmd[-1]
            for cmd in executed_cmds
            if "up" in cmd and "--no-deps" in cmd and "--no-build" in cmd
        ]
        assert recreate_order == ["streamweave-worker", "streamweave-api", "streamweave-web"]
    finally:
        server.shutdown()
        server.server_close()


def test_updater_rejects_mismatched_host_mount_path(tmp_path: Path, monkeypatch):
    (tmp_path / "data" / "logs").mkdir(parents=True)
    config = UpdaterConfig(host_dir=tmp_path, secret="x" * 32)
    engine = UpdaterEngine(config)

    monkeypatch.setattr(
        engine,
        "_inspect_container",
        lambda name: {
            "Config": {"Labels": {"com.docker.compose.project": "streamweave"}},
            "Mounts": [
                {"Destination": "/data/media-library", "Source": "/different/host/data/media-library"}
            ],
        }
        if name == "sw-api"
        else None,
    )

    with pytest.raises(RuntimeError, match="宿主机路径校验失败"):
        engine._detect_project_and_verify_mount()


def test_compose_overlays_and_workflow_structure():
    prebuilt = yaml.safe_load((ROOT / "docker-compose.prebuilt.yml").read_text())
    assert set(prebuilt["services"].keys()) == {
        "streamweave-migrate",
        "streamweave-api",
        "streamweave-worker",
        "streamweave-web",
    }
    for svc in prebuilt["services"].values():
        assert "ghcr.io/" in svc["image"]

    updater = yaml.safe_load((ROOT / "docker-compose.updater.yml").read_text())
    updater_svc = updater["services"]["streamweave-updater"]
    # Security boundary: updater must never expose host ports
    assert "ports" not in updater_svc
    assert set(updater_svc["networks"]) == {"default", "api_proxy"}
    assert updater["services"]["streamweave-api"]["environment"]["UPDATER_URL"] == "http://streamweave-updater:8099"

    emby_proxy = yaml.safe_load((ROOT / "docker-compose.emby-proxy.yml").read_text())
    assert "STREAMWEAVE_API_IMAGE" in emby_proxy["services"]["emby-proxy"]["image"]

    workflow = yaml.safe_load((ROOT / ".github/workflows/release.yml").read_text())
    on_block = workflow.get("on", workflow.get(True))
    assert "main" in on_block["push"]["branches"]
    assert "v*" in on_block["push"]["tags"]
    matrix_services = {
        item["service"] for item in workflow["jobs"]["build-and-push"]["strategy"]["matrix"]["include"]
    }
    assert matrix_services == {"api", "worker", "web", "updater"}
    assert "publish-release" in workflow["jobs"]


@pytest.mark.asyncio
async def test_stable_channel_falls_back_to_release_manifest_on_github_api_rate_limit():
    service = UpdateService()
    settings = Settings(
        _env_file=None,
        app_env="test",
        app_version="0.1.0",
        app_git_sha="",
        app_build_source="local",
        streamweave_install_mode="source",
        streamweave_github_repo="jiqimaooo/StreamWeave",
    )

    def gh_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/releases"):
            return httpx.Response(403, json={"message": "API rate limit exceeded"})
        if request.url.path.endswith("/releases/latest/download/RELEASE_MANIFEST.json"):
            return httpx.Response(
                200,
                json={
                    "channel": "stable",
                    "version": "v1.0.0",
                    "tag": "v1.0.0",
                    "git_sha": "751998eefbf828298d191f31d3132ae8f51acf0f",
                    "short_sha": "751998e",
                    "build_time": "2027-01-02T08:24:26Z",
                    "commit_message": "发布 v1.0.0",
                },
            )
        return httpx.Response(404)

    res = await service.check_for_updates(
        settings,
        force=True,
        channel="stable",
        github_transport=httpx.MockTransport(gh_handler),
    )
    assert res["check_error"] is None
    assert res["update_available"] is True
    assert res["latest"]["version"] == "v1.0.0"
    assert res["latest"]["tag"] == "v1.0.0"
    assert "v1.0.0" in res["latest"]["available_tags"]


def test_updater_poll_health_falls_back_to_web_container_check(tmp_path: Path, monkeypatch):
    (tmp_path / "data" / "logs").mkdir(parents=True)
    config = UpdaterConfig(
        host_dir=tmp_path,
        secret="s" * 32,
        api_health_url="http://api.test/health",
        web_health_url="http://unreachable-web.test/",
        health_timeout_seconds=2.0,
        health_poll_interval=0.05,
    )
    engine = UpdaterEngine(config)

    class _FakeResp:
        status = 200
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self):
            return json.dumps({"status": "ok", "version": "v1.0.0", "git_sha": "abc1234"}).encode()

    def fake_urlopen(url, timeout=4):
        if "api.test" in str(url):
            return _FakeResp()
        raise OSError("Name or service not known")

    monkeypatch.setattr("apps.updater.main.urllib.request.urlopen", fake_urlopen)
    monkeypatch.setattr(engine, "_check_web_container_health", lambda: True)

    ok, api_data = engine._poll_health()
    assert ok is True
    assert api_data["version"] == "v1.0.0"
