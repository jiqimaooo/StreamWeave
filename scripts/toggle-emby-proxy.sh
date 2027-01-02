#!/usr/bin/env bash
# Toggle the optional Emby deduplication reverse proxy (sw-emby-proxy) on or off.
# Usage:
#   ./scripts/toggle-emby-proxy.sh on
#   ./scripts/toggle-emby-proxy.sh off
#   ./scripts/toggle-emby-proxy.sh status

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT_DIR/.env"
ACTION="${1:-status}"

cd "$ROOT_DIR"

detect_compose() {
  if docker compose version >/dev/null 2>&1; then
    COMPOSE_CMD=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE_CMD=(docker-compose)
  else
    echo "Error: neither 'docker compose' nor 'docker-compose' is installed." >&2
    exit 1
  fi
}

upsert_env() {
  local key="$1"
  local value="$2"
  touch "$ENV_FILE"
  if grep -q "^${key}=" "$ENV_FILE"; then
    local tmp
    tmp="$(mktemp)"
    awk -v k="$key" -v v="$value" '
      BEGIN { replaced = 0 }
      $0 ~ ("^" k "=") { print k "=" v; replaced = 1; next }
      { print }
      END { if (!replaced) print k "=" v }
    ' "$ENV_FILE" > "$tmp"
    mv "$tmp" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$value" >> "$ENV_FILE"
  fi
}

get_env() {
  local key="$1"
  if [[ -f "$ENV_FILE" ]]; then
    grep "^${key}=" "$ENV_FILE" | tail -n 1 | cut -d '=' -f 2- || true
  fi
}

update_compose_file_list() {
  local mode="$1" # add | remove
  local current
  current="$(get_env COMPOSE_FILE)"
  [[ -z "$current" ]] && current="docker-compose.yml"
  local IFS=':'
  read -r -a parts <<< "$current"
  local out=()
  local found=0
  for p in "${parts[@]}"; do
    [[ -z "$p" ]] && continue
    if [[ "$p" == "docker-compose.emby-proxy.yml" ]]; then
      found=1
      [[ "$mode" == "remove" ]] && continue
    fi
    out+=("$p")
  done
  if [[ "$mode" == "add" && "$found" -eq 0 ]]; then
    out+=("docker-compose.emby-proxy.yml")
  fi
  local joined
  joined="$(IFS=':'; echo "${out[*]}")"
  upsert_env COMPOSE_FILE "$joined"
}

show_status() {
  local bind compose_files
  bind="$(get_env EMBY_HOST_BIND)"
  compose_files="$(get_env COMPOSE_FILE)"
  echo "EMBY_HOST_BIND : ${bind:-8096 (default)}"
  echo "COMPOSE_FILE   : ${compose_files:-docker-compose.yml}"
  echo "--- Containers ---"
  docker ps --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}" | grep -E "NAMES|sw-emby" || true
}

detect_compose

case "$ACTION" in
  status)
    show_status
    ;;
  on)
    echo "[1/3] Enabling Emby deduplication proxy in .env ..."
    upsert_env EMBY_HOST_BIND "127.0.0.1:18096"
    upsert_env COMPOSE_PROFILES "bundled-emby"
    update_compose_file_list add
    install_mode="$(get_env STREAMWEAVE_INSTALL_MODE)"
    if [[ "$install_mode" == "prebuilt" ]]; then
      reg="$(get_env STREAMWEAVE_IMAGE_REGISTRY)"
      tag="$(get_env STREAMWEAVE_IMAGE_TAG)"
      upsert_env STREAMWEAVE_API_IMAGE "${reg:-ghcr.io/jiqimaooo}/streamweave-api:${tag:-latest}"
    fi

    echo "[2/3] Switching sw-emby to 127.0.0.1:18096 and starting sw-emby-proxy on :8096 ..."
    docker rm -f sw-emby sw-emby-proxy >/dev/null 2>&1 || true
    # shellcheck disable=SC1090
    set -a && source "$ENV_FILE" && set +a
    if [[ "${install_mode:-}" == "prebuilt" ]]; then
      "${COMPOSE_CMD[@]}" pull emby-proxy || true
    fi
    "${COMPOSE_CMD[@]}" up -d --no-deps --no-build emby emby-proxy

    echo "[3/3] Waiting for health check ..."
    sleep 5
    show_status
    echo "Done! Clients continue connecting to port 8096 with cross-library playback history deduplicated."
    ;;
  off)
    echo "[1/3] Disabling Emby deduplication proxy in .env ..."
    upsert_env EMBY_HOST_BIND "8096"
    upsert_env COMPOSE_PROFILES "bundled-emby"
    update_compose_file_list remove

    echo "[2/3] Stopping sw-emby-proxy and restoring sw-emby directly on :8096 ..."
    docker rm -f sw-emby-proxy sw-emby >/dev/null 2>&1 || true
    # shellcheck disable=SC1090
    set -a && source "$ENV_FILE" && set +a
    "${COMPOSE_CMD[@]}" up -d --no-deps emby

    echo "[3/3] Waiting for Emby ..."
    sleep 5
    show_status
    echo "Done! Emby is now exposed directly on port 8096 without the deduplication proxy."
    ;;
  *)
    echo "Usage: $0 {on|off|status}" >&2
    exit 2
    ;;
esac
