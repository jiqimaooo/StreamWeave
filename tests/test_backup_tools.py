from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest

from scripts import backup_instance as backup
from scripts import verify_backup as verify


@pytest.fixture
def instance(tmp_path, monkeypatch):
    project = tmp_path / "instance"
    project.mkdir()
    (project / ".env").write_text("ENCRYPTION_KEY=private-key\n")
    (project / "docker-compose.yml").write_text("services: {}\n")
    media = project / "data" / "media-library"
    (media / ".strm-links").mkdir(parents=True)
    (media / ".strm-links" / "file.strm").write_text("http://api/play/file?token=private-token\n")
    (media / "movie.strm").symlink_to(".strm-links/file.strm")
    (media / "movie.nfo").write_text("<movie><title>Title</title></movie>")
    (media / "poster.jpg").write_bytes(b"regenerable artwork")
    commands = []
    infos = {
        name: {"Config": {"Env": ["POSTGRES_USER=quark", "POSTGRES_DB=quarkmedia", "ENCRYPTION_KEY=private-key"],
                           "Labels": {"com.docker.compose.project": "streamweave", "com.docker.compose.service": backup.SERVICES[role]}},
               "State": {"Running": role != "worker"}, "Image": "sha256:" + "a" * 64,
               "Mounts": [{"Destination": "/data/media-library", "Source": str(media), "Type": "bind"}]}
        for role, name in backup.CONTAINERS.items()
    }
    def run(args, *, input_data=None, stdout=None, timeout=900):
        commands.append(args)
        if "pg_database_size(current_database())" in " ".join(args):
            return b"1000\n"
        if "pg_dump" in args:
            stdout.write(b"custom-postgres-dump")
        return b""
    monkeypatch.setattr(backup, "inspect_container", lambda name: infos[name])
    monkeypatch.setattr(backup, "run", run)
    monkeypatch.setattr(backup, "table_counts", lambda *args: {"media_items": 1, "system_settings": 1})
    return project, tmp_path / "snapshots" / "one", commands, infos


def test_snapshot_requires_explicit_writer_stop_before_any_changes(instance):
    project, output, commands, _ = instance
    with pytest.raises(ValueError, match="stop-writers"):
        backup.create_backup(project, output, stop_writers=False)
    assert commands == [] and not output.exists()


def test_snapshot_checks_ownership_and_rejects_project_output(instance):
    project, output, commands, infos = instance
    with pytest.raises(ValueError, match="outside"):
        backup.create_backup(project, project / "backup", stop_writers=True)
    infos["sw-api"]["Config"]["Labels"]["com.docker.compose.project"] = "neighbor"
    with pytest.raises(ValueError, match="ownership"):
        backup.create_backup(project, output, stop_writers=True)
    assert commands == []


def test_core_snapshot_preserves_symlinks_and_only_resumes_original_running_services(instance):
    project, output, commands, _ = instance
    result = backup.create_backup(project, output, stop_writers=True)
    assert ["docker", "stop", "--time", "60", "sw-api"] in commands
    assert commands[-1] == ["docker", "start", "sw-api"]
    assert result["media_metadata"]["entries"] == 3
    assert output.stat().st_mode & 0o777 == 0o700
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in output.iterdir())
    with tarfile.open(output / "media-metadata.tar.gz") as archive:
        assert archive.getmember("movie.strm").issym()
        assert "poster.jpg" not in archive.getnames()
    assert verify.check_snapshot(output)["table_counts"] == {"media_items": 1, "system_settings": 1}


def test_failed_snapshot_resumes_services_and_is_not_accepted(instance, monkeypatch):
    project, output, commands, _ = instance
    def fail(*args):
        raise RuntimeError("Archive failed")
    monkeypatch.setattr(backup, "archive_metadata", fail)
    with pytest.raises(RuntimeError, match="Archive failed"):
        backup.create_backup(project, output, stop_writers=True)
    assert commands[-1] == ["docker", "start", "sw-api"]
    assert (output / "INCOMPLETE").exists()
    with pytest.raises(ValueError, match="incomplete"):
        verify.check_snapshot(output)


def test_internal_absolute_media_link_is_made_portable(instance):
    project, output, _, _ = instance
    media = project / "data" / "media-library"
    (media / "absolute.strm").symlink_to(media / ".strm-links" / "file.strm")
    backup.create_backup(project, output, stop_writers=True)
    with tarfile.open(output / "media-metadata.tar.gz") as archive:
        assert archive.getmember("absolute.strm").linkname == ".strm-links/file.strm"
    assert verify.check_snapshot(output)["media_metadata"]["entries"] == 4


def test_checksum_mismatch_stops_before_docker(instance, monkeypatch):
    project, output, _, _ = instance
    backup.create_backup(project, output, stop_writers=True)
    (output / "database.dump").write_bytes(b"corrupt")
    monkeypatch.setattr(verify, "run", lambda *args, **kwargs: pytest.fail("Should not start Docker"))
    with pytest.raises(ValueError, match="checksum"):
        verify.verify_backup(output)


@pytest.mark.parametrize("name,link", [("../../outside", None), ("movie.strm", "../../secret")])
def test_archive_traversal_is_rejected(tmp_path, name, link):
    path = tmp_path / "unsafe.tar.gz"
    with tarfile.open(path, "w:gz") as archive:
        info = tarfile.TarInfo(name)
        if link:
            info.type, info.linkname = tarfile.SYMTYPE, link
            archive.addfile(info)
        else:
            info.size = 1
            archive.addfile(info, io.BytesIO(b"a"))
    with pytest.raises(ValueError):
        verify.validate_archive(path)


def test_restore_uses_isolated_resources_and_always_cleans_them(instance, monkeypatch):
    project, output, _, _ = instance
    backup.create_backup(project, output, stop_writers=True)
    commands = []
    def run(args, **kwargs):
        commands.append(args)
        if verify.VERIFY_SECRETS in args:
            return json.dumps({"encrypted_settings_verified": 1, "schema_revision": "0005_media_workflows"}).encode()
        return b""
    monkeypatch.setattr(verify, "run", run)
    monkeypatch.setattr(verify, "table_counts", lambda *args: {"media_items": 1, "system_settings": 1})
    assert verify.verify_backup(output)["verified"]
    assert any(args[:4] == ["docker", "network", "create", "--internal"] for args in commands)
    assert not any("-p" in args or "--publish" in args or "sw-postgres" in args for args in commands)
    assert commands[-3][:3] == ["docker", "rm", "-f"]
    assert commands[-2][:3] == ["docker", "volume", "rm"]
    assert commands[-1][:3] == ["docker", "network", "rm"]


def test_restore_waits_for_final_tcp_server_before_loading_dump(instance, monkeypatch):
    project, output, _, _ = instance
    backup.create_backup(project, output, stop_writers=True)
    commands, sleeps = [], []
    tcp_attempts = 0
    tcp_ready = False

    def run(args, **kwargs):
        nonlocal tcp_attempts, tcp_ready
        commands.append(args)
        if "pg_isready" in args:
            if "-h" not in args:
                return b"accepting connections on temporary Unix socket"
            assert args[args.index("-h") + 1] == "127.0.0.1"
            tcp_attempts += 1
            if tcp_attempts == 1:
                raise RuntimeError("final TCP server is not ready")
            tcp_ready = True
        if "pg_restore" in args:
            assert tcp_ready, "Never restore into the temporary initialization server"
        if verify.VERIFY_SECRETS in args:
            return json.dumps({"encrypted_settings_verified": 1, "schema_revision": "0005_media_workflows"}).encode()
        return b""

    monkeypatch.setattr(verify, "run", run)
    monkeypatch.setattr(verify.time, "sleep", sleeps.append)
    monkeypatch.setattr(verify, "table_counts", lambda *args: {"media_items": 1, "system_settings": 1})
    assert verify.verify_backup(output)["verified"]
    assert tcp_attempts == 2 and sleeps == [1]
    assert sum("pg_restore" in args for args in commands) == 1
    assert commands[-3][:3] == ["docker", "rm", "-f"]
    assert commands[-2][:3] == ["docker", "volume", "rm"]
    assert commands[-1][:3] == ["docker", "network", "rm"]


def test_restore_count_mismatch_still_cleans_temporary_database(instance, monkeypatch):
    project, output, _, _ = instance
    backup.create_backup(project, output, stop_writers=True)
    commands = []
    monkeypatch.setattr(verify, "run", lambda args, **kwargs: commands.append(args) or b"")
    monkeypatch.setattr(verify, "table_counts", lambda *args: {"media_items": 999})
    with pytest.raises(ValueError, match="table counts"):
        verify.verify_backup(output)
    assert commands[-3][:3] == ["docker", "rm", "-f"]
    assert commands[-2][:3] == ["docker", "volume", "rm"]
    assert commands[-1][:3] == ["docker", "network", "rm"]
