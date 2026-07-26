#!/usr/bin/env bash
# Configure OpenList: local media storage at /Media + optional WebDAV user notes.
# Official WebDAV URL: http[s]://host:port/dav/
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck disable=SC1091
[[ -f "$ROOT/.env" ]] && set -a && source "$ROOT/.env" && set +a

OPENLIST_URL="${OPENLIST_URL:-http://localhost:5244}"
OPENLIST_USERNAME="${OPENLIST_USERNAME:-admin}"
OPENLIST_PASSWORD="${OPENLIST_PASSWORD:-}"
MOUNT_PATH="${OPENLIST_MEDIA_MOUNT:-/Media}"
LOCAL_ROOT="${OPENLIST_LOCAL_ROOT:-/srv/media-library}"

echo "==> OpenList configure"
echo "    URL: $OPENLIST_URL"
echo "    Mount: $MOUNT_PATH -> $LOCAL_ROOT (inside container)"
echo "    WebDAV: ${OPENLIST_URL%/}/dav/"

# Wait for OpenList
for i in $(seq 1 60); do
  if curl -fsS "$OPENLIST_URL/ping" >/dev/null 2>&1 \
    || curl -fsS "$OPENLIST_URL/" >/dev/null 2>&1; then
    echo "    OpenList is reachable"
    break
  fi
  if [[ $i -eq 60 ]]; then
    echo "ERROR: OpenList not reachable at $OPENLIST_URL" >&2
    exit 1
  fi
  sleep 2
done

# Initial admin password is printed in container logs if empty password.
if [[ -z "$OPENLIST_PASSWORD" ]]; then
  echo ""
  echo "OPENLIST_PASSWORD is empty."
  echo "1) Run: docker logs sw-openlist 2>&1 | grep -i password"
  echo "2) Put the initial admin password into .env as OPENLIST_PASSWORD"
  echo "3) Re-run this script"
  echo ""
  echo "Manual UI steps (always valid):"
  echo "  - Open $OPENLIST_URL"
  echo "  - Login as admin"
  echo "  - Storages → Add → Local"
  echo "      mount path: $MOUNT_PATH"
  echo "      root folder path: $LOCAL_ROOT"
  echo "  - Users → Add user '$OPENLIST_WEBDAV_USER' (permission: read only on $MOUNT_PATH)"
  echo "  - WebDAV clients use: ${OPENLIST_URL%/}/dav/"
  exit 0
fi

TOKEN=$(curl -fsS -X POST "$OPENLIST_URL/api/auth/login" \
  -H 'Content-Type: application/json' \
  -d "{\"username\":\"$OPENLIST_USERNAME\",\"password\":\"$OPENLIST_PASSWORD\"}" \
  | python3 -c "import sys,json; print(json.load(sys.stdin).get('data',{}).get('token',''))" 2>/dev/null || true)

if [[ -z "$TOKEN" ]]; then
  echo "ERROR: login failed. Check OPENLIST_USERNAME/PASSWORD." >&2
  exit 1
fi
echo "    Logged in (token redacted)"

# Create local storage if not exists
LIST=$(curl -fsS "$OPENLIST_URL/api/admin/storage/list" -H "Authorization: $TOKEN" || echo '{}')
if echo "$LIST" | grep -q "\"mount_path\":\"$MOUNT_PATH\""; then
  echo "    Storage $MOUNT_PATH already exists"
else
  # OpenList/AList local driver addition payload
  BODY=$(cat <<EOF
{
  "mount_path": "$MOUNT_PATH",
  "order": 0,
  "driver": "Local",
  "cache_expiration": 30,
  "status": "work",
  "addition": "{\"root_folder_path\":\"$LOCAL_ROOT\",\"thumbnail\":false,\"thumb_cache_folder\":\"\",\"show_hidden\":false,\"mkdir_perm\":\"777\"}",
  "remark": "StreamWeave virtual library",
  "modified": "",
  "disabled": false,
  "enable_sign": false,
  "order_by": "",
  "order_direction": "",
  "extract_folder": "",
  "web_proxy": false,
  "webdav_policy": "native_proxy",
  "down_proxy_url": ""
}
EOF
)
  RESP=$(curl -sS -X POST "$OPENLIST_URL/api/admin/storage/create" \
    -H "Authorization: $TOKEN" \
    -H 'Content-Type: application/json' \
    -d "$BODY" || true)
  echo "    create storage response: $RESP"
fi

echo ""
echo "Done."
echo "Verify in browser: $OPENLIST_URL  → path $MOUNT_PATH"
echo "WebDAV: ${OPENLIST_URL%/}/dav$MOUNT_PATH"
echo "Create readonly WebDAV user in OpenList admin if not already created:"
echo "  username: ${OPENLIST_WEBDAV_USER:-emby}"
