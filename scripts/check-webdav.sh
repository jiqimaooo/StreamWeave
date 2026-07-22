#!/usr/bin/env bash
# Check OpenList WebDAV + optional local mount health.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck disable=SC1091
[[ -f "$ROOT/.env" ]] && set -a && source "$ROOT/.env" && set +a

WEBDAV_URL="${WEBDAV_URL:-http://localhost:5244/dav}"
WEBDAV_USER="${OPENLIST_WEBDAV_USER:-${OPENLIST_USERNAME:-admin}}"
WEBDAV_PASS="${OPENLIST_WEBDAV_PASSWORD:-${OPENLIST_PASSWORD:-}}"
MOUNT_PATH="${WEBDAV_MOUNT_PATH:-$ROOT/data/webdav-mount}"
[[ "$MOUNT_PATH" != /* ]] && MOUNT_PATH="$ROOT/$MOUNT_PATH"
MEDIA_LIB="${MEDIA_LIBRARY_PATH:-$ROOT/data/media-library}"
[[ "$MEDIA_LIB" != /* ]] && MEDIA_LIB="$ROOT/$MEDIA_LIB"

echo "==> Check media library (source of truth for OpenList Local mount)"
if [[ -d "$MEDIA_LIB" ]]; then
  echo "    OK $MEDIA_LIB"
  find "$MEDIA_LIB" -name '*.strm' | head -10 || true
  STRM_COUNT=$(find "$MEDIA_LIB" -name '*.strm' | wc -l | tr -d ' ')
  echo "    STRM count: $STRM_COUNT"
else
  echo "    MISSING $MEDIA_LIB"
fi

echo ""
echo "==> Check OpenList HTTP"
if curl -fsS "${OPENLIST_URL:-http://localhost:5244}/" >/dev/null 2>&1 \
  || curl -fsS "${OPENLIST_URL:-http://localhost:5244}/ping" >/dev/null 2>&1; then
  echo "    OpenList reachable"
else
  echo "    OpenList NOT reachable"
fi

echo ""
echo "==> Check WebDAV PROPFIND (official path /dav/)"
echo "    URL: $WEBDAV_URL"
if [[ -n "$WEBDAV_PASS" ]]; then
  CODE=$(curl -s -o /tmp/qm-webdav-check.xml -w "%{http_code}" \
    -u "$WEBDAV_USER:$WEBDAV_PASS" \
    -X PROPFIND \
    -H "Depth: 1" \
    "$WEBDAV_URL/" || echo "000")
  echo "    HTTP $CODE"
  if [[ "$CODE" == "207" || "$CODE" == "200" ]]; then
    echo "    WebDAV OK"
    head -c 400 /tmp/qm-webdav-check.xml 2>/dev/null; echo
  else
    echo "    WebDAV failed (auth or storage not configured yet)"
  fi
else
  echo "    Skipped (no password in .env)"
fi

echo ""
echo "==> Check local rclone mount"
if [[ -d "$MOUNT_PATH" ]]; then
  if ls "$MOUNT_PATH" >/dev/null 2>&1; then
    echo "    Mount dir readable: $MOUNT_PATH"
    ls -la "$MOUNT_PATH" | head -15 || true
    if find "$MOUNT_PATH" -name '*.strm' 2>/dev/null | head -1 | grep -q .; then
      echo "    STRM visible via mount: YES"
    else
      echo "    STRM visible via mount: NO (mount empty or not pointing at /Media)"
    fi
  else
    echo "    Mount dir not readable"
  fi
else
  echo "    Mount path missing: $MOUNT_PATH"
fi

echo ""
echo "Done. Do not claim mount success if STRM is not visible."
