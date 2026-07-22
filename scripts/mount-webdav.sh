#!/usr/bin/env bash
# Host-side rclone mount of OpenList WebDAV → ./data/webdav-mount
# Official OpenList WebDAV base: http[s]://host:port/dav/
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck disable=SC1091
[[ -f "$ROOT/.env" ]] && set -a && source "$ROOT/.env" && set +a

MOUNT_PATH="${WEBDAV_MOUNT_PATH:-$ROOT/data/webdav-mount}"
# Resolve relative paths
[[ "$MOUNT_PATH" != /* ]] && MOUNT_PATH="$ROOT/$MOUNT_PATH"

WEBDAV_URL="${WEBDAV_URL:-http://localhost:5244/dav}"
WEBDAV_USER="${OPENLIST_WEBDAV_USER:-${OPENLIST_USERNAME:-admin}}"
WEBDAV_PASS="${OPENLIST_WEBDAV_PASSWORD:-${OPENLIST_PASSWORD:-}}"
REMOTE_NAME="${RCLONE_REMOTE_NAME:-openlist}"
REMOTE_PATH="${RCLONE_REMOTE_PATH:-Media}"
RCLONE_CONF="${RCLONE_CONFIG:-$ROOT/data/rclone/rclone.conf}"

echo "==> rclone WebDAV mount"
echo "    URL: $WEBDAV_URL"
echo "    Remote path: $REMOTE_PATH"
echo "    Mount: $MOUNT_PATH"

if ! command -v rclone >/dev/null 2>&1; then
  echo "ERROR: rclone not found. Install: https://rclone.org/install/" >&2
  exit 1
fi

if [[ -z "$WEBDAV_PASS" ]]; then
  echo "ERROR: set OPENLIST_WEBDAV_PASSWORD or OPENLIST_PASSWORD in .env" >&2
  exit 1
fi

mkdir -p "$MOUNT_PATH" "$(dirname "$RCLONE_CONF")"

# macOS: osxfuse/macFUSE required for rclone mount
if [[ "$(uname -s)" == "Darwin" ]]; then
  if ! rclone mount --help 2>&1 | head -1 >/dev/null; then
    echo "NOTE: macOS needs macFUSE for rclone mount."
  fi
fi

cat > "$RCLONE_CONF" <<EOF
[$REMOTE_NAME]
type = webdav
url = $WEBDAV_URL
vendor = other
user = $WEBDAV_USER
pass = $(rclone obscure "$WEBDAV_PASS")
EOF

# Unmount if already mounted
if mount | grep -q "$MOUNT_PATH" || mount | grep -q "on $MOUNT_PATH"; then
  echo "    Already mounted; unmounting first..."
  "$ROOT/scripts/unmount-webdav.sh" || true
  sleep 1
fi

LOG_FILE="$ROOT/data/logs/rclone-mount.log"
mkdir -p "$ROOT/data/logs"

# Background mount
nohup rclone mount "${REMOTE_NAME}:${REMOTE_PATH}" "$MOUNT_PATH" \
  --config "$RCLONE_CONF" \
  --vfs-cache-mode full \
  --dir-cache-time 30s \
  --poll-interval 30s \
  --read-only \
  --allow-non-empty \
  --daemon \
  --log-file "$LOG_FILE" \
  --log-level INFO \
  2>>"$LOG_FILE" || {
    # Some platforms reject --daemon; fall back to background process
    echo "    daemon flag failed; starting background mount..."
    nohup rclone mount "${REMOTE_NAME}:${REMOTE_PATH}" "$MOUNT_PATH" \
      --config "$RCLONE_CONF" \
      --vfs-cache-mode full \
      --dir-cache-time 30s \
      --read-only \
      --allow-non-empty \
      --log-file "$LOG_FILE" \
      --log-level INFO \
      >/dev/null 2>&1 &
    echo $! > "$ROOT/data/logs/rclone-mount.pid"
  }

sleep 2
if [[ -d "$MOUNT_PATH" ]] && ( ls "$MOUNT_PATH" >/dev/null 2>&1 ); then
  echo "    Mount appears ready. Contents:"
  ls -la "$MOUNT_PATH" | head -20 || true
  echo "    Log: $LOG_FILE"
else
  echo "WARNING: Mount may have failed. Check $LOG_FILE" >&2
  echo "Do NOT assume success. Emby can use /mnt/media-direct as fallback." >&2
  exit 1
fi
