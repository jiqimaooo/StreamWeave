"""Restore a core snapshot into disposable Docker storage and verify it.

No host ports or production network are used. Original data is never modified.
"""

from __future__ import annotations

import argparse
import json
import posixpath
import sys
import tarfile
import time
import uuid
from pathlib import Path, PurePosixPath

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.backup_instance import private_write, run, sha256, table_counts

VERIFY_SECRETS = r'''
import asyncio, base64, hashlib, json, tarfile
import asyncpg
from cryptography.fernet import Fernet

async def main():
    with tarfile.open('/snapshot/configuration.tar.gz', 'r:gz') as archive:
        runtime = json.load(archive.extractfile('runtime-api-environment.json'))
        if not archive.extractfile('.env').read():
            raise RuntimeError('Snapshot configuration is empty')
    key = runtime.get('ENCRYPTION_KEY', '')
    if not key:
        raise RuntimeError('Snapshot runtime encryption key is missing')
    fernet = Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))
    db = await asyncpg.connect(host='restore-db', port=5432, user='postgres', database='snapshot')
    try:
        rows = await db.fetch("SELECT key, value FROM system_settings WHERE is_secret = true AND value IS NOT NULL AND value <> ''")
        for row in rows:
            fernet.decrypt(row['value'].encode())
        version = await db.fetchval('SELECT version_num FROM alembic_version')
        print(json.dumps({'encrypted_settings_verified': len(rows), 'schema_revision': version}))
    finally:
        await db.close()

asyncio.run(main())
'''


def validate_archive(path: Path) -> int:
    """Validate structure without extracting potentially sensitive files."""
    count = 0
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts or not member.name:
                raise ValueError("Unsafe archive member path")
            if member.isdev() or member.isfifo():
                raise ValueError("Device/FIFO entries are not permitted in a core snapshot")
            if member.issym() or member.islnk():
                link = PurePosixPath(member.linkname)
                resolved = posixpath.normpath(posixpath.join(str(name.parent), member.linkname) if member.issym() else member.linkname)
                if link.is_absolute() or resolved == ".." or resolved.startswith("../"):
                    raise ValueError("Archive link escapes its root")
            if member.isfile():
                handle = archive.extractfile(member)
                assert handle is not None
                # Reading consumes and validates the compressed payload too.
                while handle.read(1024 * 1024):
                    pass
            count += 1
    return count


def check_snapshot(snapshot: Path) -> dict:
    if (snapshot / "INCOMPLETE").exists():
        raise ValueError("Snapshot is marked incomplete")
    manifest = json.loads((snapshot / "manifest.json").read_text())
    if manifest.get("format_version") != 1 or manifest.get("scope") != "streamweave-core-recovery-snapshot":
        raise ValueError("Unsupported snapshot format")
    expected = {"database.dump", "configuration.tar.gz", "media-metadata.tar.gz"}
    if set(manifest.get("sha256", {})) != expected:
        raise ValueError("Snapshot manifest must cover all three core artifacts")
    for name in expected:
        path = snapshot / name
        if path.is_symlink() or not path.is_file() or sha256(path) != manifest["sha256"][name]:
            raise ValueError(f"Snapshot checksum mismatch: {name}")
    validate_archive(snapshot / "configuration.tar.gz")
    entries = validate_archive(snapshot / "media-metadata.tar.gz")
    if entries != manifest["media_metadata"]["entries"]:
        raise ValueError("Media metadata entry count mismatch")
    return manifest


def verify_backup(snapshot: Path) -> dict:
    snapshot = snapshot.resolve()
    manifest = check_snapshot(snapshot)
    images = manifest["images"]
    for role in ("postgres", "api"):
        image = images.get(role, "")
        if not image.startswith("sha256:") or len(image) != 71 or any(char not in "0123456789abcdef" for char in image[7:]):
            raise ValueError("Verification requires the exact locally available snapshot image IDs")
        run(["docker", "image", "inspect", image])
    suffix = uuid.uuid4().hex[:12]
    network, volume, container = (f"sw-backup-verify-{suffix}-{kind}" for kind in ("network", "data", "db"))
    created = []
    try:
        run(["docker", "network", "create", "--internal", network])
        created.append(("network", network))
        run(["docker", "volume", "create", volume])
        created.append(("volume", volume))
        run(["docker", "create", "--name", container, "--network", network, "--network-alias", "restore-db",
             "--mount", f"type=volume,src={volume},dst=/var/lib/postgresql/data",
             "--mount", f"type=bind,src={snapshot},dst=/snapshot,readonly",
             "-e", "POSTGRES_HOST_AUTH_METHOD=trust", "-e", "POSTGRES_DB=snapshot", images["postgres"]])
        created.append(("container", container))
        run(["docker", "start", container])
        ready = False
        for _ in range(60):
            try:
                # The entrypoint's temporary initialization server accepts only Unix sockets.
                run(["docker", "exec", container, "pg_isready", "-h", "127.0.0.1", "-U", "postgres", "-d", "snapshot"], timeout=5)
                ready = True
                break
            except RuntimeError:
                time.sleep(1)
        if not ready:
            raise RuntimeError("Isolated PostgreSQL did not become ready")
        run(["docker", "exec", container, "pg_restore", "--exit-on-error", "--no-owner", "--no-acl",
             "-U", "postgres", "-d", "snapshot", "/snapshot/database.dump"], timeout=3600)
        actual_counts = table_counts(container, "postgres", "snapshot")
        if actual_counts != manifest["table_counts"]:
            raise ValueError("Restored table counts differ from the consistent snapshot")
        raw = run(["docker", "run", "--rm", "--user", "0:0", "--read-only", "--tmpfs", "/tmp",
                   "--network", network, "--mount", f"type=bind,src={snapshot},dst=/snapshot,readonly",
                   "--entrypoint", "python", images["api"], "-c", VERIFY_SECRETS], timeout=120)
        checked = json.loads(raw)
        result = {"verified": True, "tables_verified": len(actual_counts),
                  "media_metadata_entries": manifest["media_metadata"]["entries"], **checked}
        report = snapshot / f"verification-{suffix}.json"
        private_write(report, json.dumps(result, ensure_ascii=False, indent=2).encode())
        return result
    finally:
        failures = []
        for kind, name in reversed(created):
            try:
                run(["docker", "rm", "-f", name] if kind == "container" else ["docker", kind, "rm", name])
            except RuntimeError:
                failures.append(name)
        if failures:
            raise RuntimeError("Verification temporary resource cleanup failed: " + ", ".join(failures))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    try:
        result = verify_backup(args.snapshot)
    except (ValueError, RuntimeError, OSError, tarfile.TarError) as exc:
        parser.exit(1, f"Verification failed: {exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
