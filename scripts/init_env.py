#!/usr/bin/env python3
"""Create a private first-install configuration without replacing existing secrets."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import secrets


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def create_env(output: Path) -> None:
    values = {
        name: secrets.token_urlsafe(32)
        for name in (
            "SECRET_KEY", "ENCRYPTION_KEY", "PLAY_TOKEN", "POSTGRES_PASSWORD", "UPDATER_SECRET"
        )
    }
    values["ADMIN_PASSWORD"] = "admin"
    password = values["POSTGRES_PASSWORD"]
    address = f"streamweave:{password}@localhost:5432/streamweave"
    values["DATABASE_URL"] = f"postgresql+asyncpg://{address}"
    values["DATABASE_URL_SYNC"] = f"postgresql://{address}"
    template = (PROJECT_ROOT / ".env.example").read_text(encoding="utf-8")
    lines = []
    for line in template.splitlines():
        key, separator, _ = line.partition("=")
        lines.append(f"{key}={values[key]}" if separator and key in values else line)

    # O_EXCL refuses existing files and symlinks, including dangling symlinks.
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write("\n".join(lines) + "\n")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=PROJECT_ROOT / ".env")
    args = parser.parse_args()
    try:
        create_env(args.output)
    except FileExistsError:
        parser.exit(1, "Refusing to replace an existing configuration file or symlink.\n")
    except OSError:
        parser.exit(1, "Unable to create the configuration file; check the output directory.\n")
    print(f"Created {args.output}. Keep this file private; no secret values were printed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
