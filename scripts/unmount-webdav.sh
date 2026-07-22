#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck disable=SC1091
[[ -f "$ROOT/.env" ]] && set -a && source "$ROOT/.env" && set +a

MOUNT_PATH="${WEBDAV_MOUNT_PATH:-$ROOT/data/webdav-mount}"
[[ "$MOUNT_PATH" != /* ]] && MOUNT_PATH="$ROOT/$MOUNT_PATH"

echo "==> Unmount $MOUNT_PATH"

if command -v fusermount3 >/dev/null 2>&1; then
  fusermount3 -uz "$MOUNT_PATH" 2>/dev/null || true
elif command -v fusermount >/dev/null 2>&1; then
  fusermount -uz "$MOUNT_PATH" 2>/dev/null || true
elif [[ "$(uname -s)" == "Darwin" ]]; then
  umount "$MOUNT_PATH" 2>/dev/null || diskutil unmount force "$MOUNT_PATH" 2>/dev/null || true
else
  umount -l "$MOUNT_PATH" 2>/dev/null || true
fi

if [[ -f "$ROOT/data/logs/rclone-mount.pid" ]]; then
  kill "$(cat "$ROOT/data/logs/rclone-mount.pid")" 2>/dev/null || true
  rm -f "$ROOT/data/logs/rclone-mount.pid"
fi

# Kill leftover rclone mounts for this path
pkill -f "rclone mount.*$MOUNT_PATH" 2>/dev/null || true
echo "Done."
