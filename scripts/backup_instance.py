"""Create a private, consistent StreamWeave core recovery snapshot.

Run on the Docker host. This snapshots catalog state and generated text metadata;
OpenList/Emby state, Redis, artwork and original video need separate backups.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import shutil
import subprocess
import tarfile
from datetime import datetime, timezone
from pathlib import Path

CONTAINERS = {"api": "sw-api", "worker": "sw-worker", "postgres": "sw-postgres"}
SERVICES = {"api": "streamweave-api", "worker": "streamweave-worker", "postgres": "postgres"}
TEXT_SUFFIXES = {".strm", ".nfo", ".json", ".m3u", ".m3u8"}
COUNT_SQL = """
CREATE TEMP TABLE backup_counts (table_name text, row_count bigint);
DO $$ DECLARE t record; BEGIN
 FOR t IN SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename LOOP
  EXECUTE format('INSERT INTO backup_counts SELECT %L, count(*) FROM public.%I', t.tablename, t.tablename);
 END LOOP;
END $$;
SELECT coalesce(json_object_agg(table_name, row_count), '{}'::json) FROM backup_counts;
"""


def run(args: list[str], *, input_data: bytes | None = None, stdout=None, timeout: int = 900) -> bytes:
    """Keep stderr private: database/HTTP/config errors can contain credentials."""
    try:
        result = subprocess.run(args, input=input_data, stdout=stdout or subprocess.PIPE,
                                stderr=subprocess.PIPE, check=False, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"{args[0]} operation failed ({type(exc).__name__}); no credentials logged") from None
    if result.returncode:
        raise RuntimeError(f"{args[0]} operation failed (exit {result.returncode}); no credentials logged")
    return result.stdout or b""


def inspect_container(name: str) -> dict:
    return json.loads(run(["docker", "inspect", name]))[0]


def environment(info: dict) -> dict[str, str]:
    return dict(value.split("=", 1) for value in info["Config"].get("Env", []) if "=" in value)


def private_write(path: Path, data: bytes) -> None:
    with path.open("xb") as handle:
        os.chmod(path, 0o600)
        handle.write(data)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def table_counts(container: str, user: str, database: str) -> dict[str, int]:
    raw = run(["docker", "exec", "-i", container, "psql", "-X", "-qAt", "-v", "ON_ERROR_STOP=1",
               "-U", user, "-d", database], input_data=COUNT_SQL.encode())
    return json.loads(raw)


def metadata_files(root: Path):
    # os.walk never follows directory links; originals outside this tree are not read.
    for directory, folders, names in os.walk(root, followlinks=False):
        folders[:] = sorted(name for name in folders if not name.startswith("._"))
        for name in sorted(names):
            path = Path(directory) / name
            if not name.startswith("._") and path.suffix.lower() in TEXT_SUFFIXES:
                yield path


def archive_metadata(root: Path, destination: Path) -> dict:
    count, size = 0, 0
    with tarfile.open(destination, "x:gz", dereference=False) as archive:
        os.chmod(destination, 0o600)
        for path in metadata_files(root):
            if path.is_symlink() and not path.resolve().is_relative_to(root.resolve()):
                raise RuntimeError("Media metadata link escapes library root; snapshot refused")
            def portable_link(info):
                if info.issym() and os.path.isabs(info.linkname):
                    info.linkname = os.path.relpath(path.resolve(), start=path.parent)
                return info
            archive.add(path, arcname=path.relative_to(root).as_posix(), recursive=False, filter=portable_link)
            count += 1
            size += path.lstat().st_size
    return {"entries": count, "bytes_uncompressed": size}


def create_backup(project_dir: Path, output_dir: Path, *, stop_writers: bool, project_name: str = "streamweave") -> dict:
    project_dir, output_dir = project_dir.resolve(), output_dir.resolve()
    if not stop_writers:
        raise ValueError("Consistent snapshots require --stop-writers; no services were changed")
    if output_dir.is_relative_to(project_dir):
        raise ValueError("Backup directory must be outside the project and its published data")
    if not (project_dir / ".env").is_file() or not (project_dir / "docker-compose.yml").is_file():
        raise ValueError("Project .env and docker-compose.yml are required")
    infos = {role: inspect_container(name) for role, name in CONTAINERS.items()}
    for role, info in infos.items():
        labels = info["Config"].get("Labels") or {}
        if labels.get("com.docker.compose.project") != project_name or labels.get("com.docker.compose.service") != SERVICES[role]:
            raise ValueError(f"Container ownership mismatch for {CONTAINERS[role]}; nothing stopped")
    if not infos["postgres"]["State"]["Running"]:
        raise ValueError("PostgreSQL must already be running for a logical snapshot")
    mounts = {value["Destination"]: value for value in infos["api"].get("Mounts", [])}
    media_mount = mounts.get("/data/media-library")
    if not media_mount or media_mount["Type"] != "bind":
        raise ValueError("This tool requires the existing bind-mounted media library")
    media_root = Path(media_mount["Source"])
    if not media_root.is_dir():
        raise ValueError("Media library host directory is missing")
    pg = environment(infos["postgres"])
    pg_user, pg_db = pg.get("POSTGRES_USER", "postgres"), pg.get("POSTGRES_DB", pg.get("POSTGRES_USER", "postgres"))
    size = int(run(["docker", "exec", CONTAINERS["postgres"], "psql", "-XAt", "-U", pg_user, "-d", pg_db,
                    "-c", "SELECT pg_database_size(current_database())"]).strip())
    output_dir.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if shutil.disk_usage(output_dir.parent).free < size * 2 + 1024 ** 3:
        raise ValueError("Insufficient space: reserve twice the database size plus 1 GiB for metadata")
    output_dir.mkdir(mode=0o700, exist_ok=False)
    running = [CONTAINERS[role] for role in ("api", "worker") if infos[role]["State"]["Running"]]
    completed = False
    try:
        if running:
            # Stop new worker writes before API shutdown. Only these exact containers.
            run(["docker", "stop", "--time", "60", *reversed(running)], timeout=150)
        with (output_dir / "database.dump").open("xb") as dump:
            os.chmod(output_dir / "database.dump", 0o600)
            run(["docker", "exec", CONTAINERS["postgres"], "pg_dump", "-Fc", "--no-owner", "--no-acl",
                 "-U", pg_user, "-d", pg_db], stdout=dump, timeout=3600)
        counts = table_counts(CONTAINERS["postgres"], pg_user, pg_db)
        with tarfile.open(output_dir / "configuration.tar.gz", "x:gz", dereference=False) as archive:
            os.chmod(output_dir / "configuration.tar.gz", 0o600)
            for path in [project_dir / ".env", *sorted(project_dir.glob("*compose*.y*ml"))]:
                if path.is_symlink():
                    raise ValueError("Configuration must be regular files; copy external secret files explicitly")
                archive.add(path, arcname=path.name, recursive=False)
            # Preserve the effective encryption key even when Compose overrode
            # .env; this private file is consumed only by isolated verification.
            runtime = json.dumps(environment(infos["api"])).encode()
            runtime_info = tarfile.TarInfo("runtime-api-environment.json")
            runtime_info.size, runtime_info.mode = len(runtime), 0o600
            archive.addfile(runtime_info, io.BytesIO(runtime))
        metadata = archive_metadata(media_root, output_dir / "media-metadata.tar.gz")
        manifest = {
            "format_version": 1, "scope": "streamweave-core-recovery-snapshot",
            "created_at": datetime.now(timezone.utc).isoformat(),
            "project_name": project_name, "table_counts": counts, "media_metadata": metadata,
            "images": {role: info["Image"] for role, info in infos.items()},
            "originally_running": running,
            "excluded": ["OpenList state", "Emby state and playback history", "Redis state", "artwork", "original video", "external secret files"],
            "sha256": {name: sha256(output_dir / name) for name in ("database.dump", "configuration.tar.gz", "media-metadata.tar.gz")},
        }
        private_write(output_dir / "manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2).encode())
        completed = True
        return manifest
    finally:
        if running:
            # Restart only containers that this invocation found running, even if
            # dump/archive failed. No compose up, recreated services, or neighbors.
            run(["docker", "start", *running], timeout=150)
        if not completed:
            private_write(output_dir / "INCOMPLETE", b"Snapshot did not finish. Do not use for recovery.\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project-dir", type=Path, default=Path.cwd())
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--project-name", default="streamweave")
    parser.add_argument("--stop-writers", action="store_true")
    args = parser.parse_args()
    try:
        manifest = create_backup(args.project_dir, args.output, stop_writers=args.stop_writers, project_name=args.project_name)
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f"Snapshot failed: {exc}\n")
    print(f"Core recovery snapshot complete: {args.output.resolve()} ({len(manifest['table_counts'])} tables)")


if __name__ == "__main__":
    main()
