#!/usr/bin/env bash
# StreamWeave Interactive Uninstaller
# Safely signs out of Quark Drive (revokes web session & clears local credentials),
# stops and removes all StreamWeave Docker containers/networks, and optionally purges
# local images, .env, data/, and the project directory.
#
# Usage:
#   ./scripts/uninstall.sh                # Interactive uninstall (safe defaults)
#   ./scripts/uninstall.sh --purge        # Stop containers and purge local .env, data/, and built images
#   ./scripts/uninstall.sh --purge --yes  # Non-interactive full local purge (keeps project dir)

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT_DIR/.env"

PURGE=0
ASSUME_YES=0
KEEP_IMAGES=0
DELETE_PROJECT_DIR=0
DOCKER_CMD=(docker)
COMPOSE_CMD=(docker compose)

# --- Styling helpers ---
if [[ -t 1 ]]; then
  C_BLUE='\033[1;34m'
  C_GREEN='\033[1;32m'
  C_YELLOW='\033[1;33m'
  C_RED='\033[1;31m'
  C_RESET='\033[0m'
else
  C_BLUE='' C_GREEN='' C_YELLOW='' C_RED='' C_RESET=''
fi

info() { printf "${C_BLUE}[INFO]${C_RESET} %s\n" "$*"; }
ok()   { printf "${C_GREEN}[ OK ]${C_RESET} %s\n" "$*"; }
warn() { printf "${C_YELLOW}[WARN]${C_RESET} %s\n" "$*"; }
err()  { printf "${C_RED}[ERR ]${C_RESET} %s\n" "$*" >&2; }

usage() {
  cat <<'EOF'
StreamWeave 一键卸载脚本

用法:
  ./scripts/uninstall.sh [选项]

选项:
  --purge        彻底卸载：除停止并删除容器/网络外，一并清除本地 .env、data/ 数据目录与本地构建镜像
  --keep-images  卸载时保留本地 Docker 镜像
  -y, --yes      跳过交互确认（配合 --purge 使用时自动清理 .env 与 data/，但不会自动删除整个项目源码目录）
  -h, --help     显示此帮助信息

安全说明:
  1. 卸载前会自动尝试注销本机保存的夸克网盘网页会话并清空本地登录凭据；
  2. 本脚本绝不会删除你夸克个人网盘中的任何文件或缓存目录。
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --purge)
        PURGE=1
        shift
        ;;
      --keep-images)
        KEEP_IMAGES=1
        shift
        ;;
      -y|--yes)
        ASSUME_YES=1
        shift
        ;;
      -h|--help)
        usage
        exit 0
        ;;
      *)
        err "未知参数: $1（使用 --help 查看用法）"
        exit 2
        ;;
    esac
  done
}

has_tty() {
  ( : </dev/tty ) >/dev/null 2>&1
}

prompt_yes_no() {
  local question="$1"
  local default="${2:-N}"
  if [[ "$ASSUME_YES" -eq 1 ]]; then
    [[ "$default" == "Y" ]] && return 0 || return 1
  fi
  local hint="[y/N]"
  [[ "$default" == "Y" ]] && hint="[Y/n]"
  local answer=""
  if [[ -t 0 ]]; then
    read -r -p "$question $hint: " answer || true
  elif has_tty; then
    read -r -p "$question $hint: " answer </dev/tty || true
  fi
  answer="${answer:-$default}"
  case "$answer" in
    [Yy]|[Yy][Ee][Ss]) return 0 ;;
    *) return 1 ;;
  esac
}

detect_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    warn "未检测到 Docker，将跳过容器停止步骤。"
    DOCKER_CMD=()
    return
  fi
  if docker info >/dev/null 2>&1; then
    DOCKER_CMD=(docker)
  elif command -v sudo >/dev/null 2>&1 && sudo -n docker info >/dev/null 2>&1; then
    DOCKER_CMD=(sudo docker)
  elif command -v sudo >/dev/null 2>&1 && ( [[ -t 0 ]] || has_tty ); then
    if sudo docker info >/dev/null 2>&1; then
      DOCKER_CMD=(sudo docker)
    else
      warn "无法连接 Docker 守护进程，将跳过容器清理步骤。"
      DOCKER_CMD=()
      return
    fi
  else
    warn "无法连接 Docker 守护进程，将跳过容器清理步骤。"
    DOCKER_CMD=()
    return
  fi

  if "${DOCKER_CMD[@]}" compose version >/dev/null 2>&1; then
    COMPOSE_CMD=("${DOCKER_CMD[@]}" compose)
  elif command -v docker-compose >/dev/null 2>&1; then
    if [[ "${DOCKER_CMD[0]}" == "sudo" ]]; then
      COMPOSE_CMD=(sudo docker-compose)
    else
      COMPOSE_CMD=(docker-compose)
    fi
  else
    COMPOSE_CMD=()
  fi
}

logout_quark_before_stop() {
  if [[ ${#DOCKER_CMD[@]} -gt 0 ]]; then
    if "${DOCKER_CMD[@]}" ps --format '{{.Names}}' 2>/dev/null | grep -qx 'sw-api'; then
      info "正在退出夸克网盘账号并清除数据库中的登录凭据..."
      if "${DOCKER_CMD[@]}" exec sw-api python -m scripts.seed_bootstrap_cli logout-quark; then
        ok "夸克登录凭据已清除。"
      else
        warn "容器内夸克登出命令未能完成（可能 API 尚未初始化），将继续卸载。"
      fi
    fi
  fi

  # Also clear any manual QUARK_COOKIE written directly into .env
  if [[ -f "$ENV_FILE" ]] && grep -q '^QUARK_COOKIE=.\+' "$ENV_FILE"; then
    local tmp
    tmp="$(mktemp)"
    awk '
      /^QUARK_COOKIE=/ { print "QUARK_COOKIE="; next }
      { print }
    ' "$ENV_FILE" > "$tmp"
    mv "$tmp" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
    ok "已清空 .env 中的 QUARK_COOKIE 配置。"
  fi
}

stop_and_remove_containers() {
  if [[ ${#DOCKER_CMD[@]} -eq 0 ]]; then
    return
  fi

  cd "$ROOT_DIR"

  local compose_args=(-f docker-compose.yml)
  [[ -f "$ROOT_DIR/docker-compose.prebuilt.yml" ]] && compose_args+=(-f docker-compose.prebuilt.yml)
  [[ -f "$ROOT_DIR/docker-compose.emby-proxy.yml" ]] && compose_args+=(-f docker-compose.emby-proxy.yml)
  [[ -f "$ROOT_DIR/docker-compose.hwaccel.yml" ]] && compose_args+=(-f docker-compose.hwaccel.yml)
  [[ -f "$ROOT_DIR/docker-compose.updater.yml" ]] && compose_args+=(-f docker-compose.updater.yml)

  if [[ ${#COMPOSE_CMD[@]} -gt 0 && -f "$ROOT_DIR/docker-compose.yml" ]]; then
    info "正在停止并移除 StreamWeave 容器与网络..."
    if [[ -f "$ENV_FILE" ]]; then
      # shellcheck disable=SC1090
      set -a && source "$ENV_FILE" && set +a
    fi
    STREAMWEAVE_HOST_DIR="${STREAMWEAVE_HOST_DIR:-$ROOT_DIR}" \
      COMPOSE_PROFILES=bundled-emby "${COMPOSE_CMD[@]}" "${compose_args[@]}" down --remove-orphans || true
  fi

  # Fallback: ensure named StreamWeave containers are removed even if .env was already gone
  local existing=()
  local name
  for name in sw-web sw-api sw-worker sw-updater sw-emby-proxy sw-emby sw-openlist sw-postgres sw-redis; do
    if "${DOCKER_CMD[@]}" ps -a --format '{{.Names}}' 2>/dev/null | grep -qx "$name"; then
      existing+=("$name")
    fi
  done
  if [[ ${#existing[@]} -gt 0 ]]; then
    info "正在清理残留容器: ${existing[*]}"
    "${DOCKER_CMD[@]}" rm -f "${existing[@]}" >/dev/null 2>&1 || true
  fi
  ok "所有 StreamWeave 容器与网络已停止并移除。"
}

remove_local_images() {
  if [[ ${#DOCKER_CMD[@]} -eq 0 || "$KEEP_IMAGES" -eq 1 ]]; then
    return
  fi
  local images
  images="$("${DOCKER_CMD[@]}" images --format '{{.Repository}}:{{.Tag}}' 2>/dev/null | grep -E '^(streamweave[-_]|streamweave-rollback-|ghcr\.io/[^/]+/streamweave-)' || true)"
  if [[ -z "$images" ]]; then
    return
  fi
  info "正在删除本地 StreamWeave 镜像..."
  while IFS= read -r img; do
    [[ -n "$img" ]] && "${DOCKER_CMD[@]}" rmi "$img" >/dev/null 2>&1 || true
  done <<< "$images"
  ok "已清理本地构建镜像。"
}

purge_local_data() {
  info "正在彻底清除本地配置 (.env) 与运行数据目录 (data/)..."
  rm -f "$ENV_FILE"
  if [[ -d "$ROOT_DIR/data" ]]; then
    # Use sudo fallback if postgres/emby created root-owned files inside data/
    if ! rm -rf "$ROOT_DIR/data" 2>/dev/null; then
      if command -v sudo >/dev/null 2>&1; then
        sudo rm -rf "$ROOT_DIR/data"
      else
        err "删除 $ROOT_DIR/data 权限不足，请手动使用 sudo rm -rf \"$ROOT_DIR/data\" 清理。"
      fi
    fi
  fi
  ok "已清除本地 .env 与 data/ 运行数据。"
}

main() {
  parse_args "$@"

  echo "============================================================"
  echo "   StreamWeave 一键卸载向导"
  echo "============================================================"
  echo "  项目目录 : ${ROOT_DIR}"
  echo "  安全承诺 : 绝不删除你夸克网盘中的任何文件或缓存目录"
  echo ""

  if [[ "$ASSUME_YES" -eq 0 ]]; then
    if ! prompt_yes_no "确认停止并卸载此目录下的 StreamWeave 服务？" "N"; then
      info "已取消卸载。"
      exit 0
    fi
  fi

  local remove_images=0
  local purge_data="$PURGE"

  if [[ "$PURGE" -eq 1 ]]; then
    remove_images=1
    if [[ "$ASSUME_YES" -eq 0 ]]; then
      warn "你启用了 --purge：将会删除本地数据库、Emby/OpenList 配置、STRM 目录及 .env（不可恢复）。"
      if ! prompt_yes_no "再次确认要彻底清除本地 .env 与 data/ 目录？" "N"; then
        purge_data=0
        info "已切换为仅停止并移除容器（保留 .env 与 data/）。"
      fi
    fi
  elif [[ "$ASSUME_YES" -eq 0 ]]; then
    if [[ "$KEEP_IMAGES" -eq 0 ]] && prompt_yes_no "1) 是否一并删除本地构建的 StreamWeave Docker 镜像？" "Y"; then
      remove_images=1
    fi
    if prompt_yes_no "2) 是否彻底删除本地数据（.env、数据库、Emby 配置与 STRM，不可恢复）？" "N"; then
      purge_data=1
      if prompt_yes_no "   └─ 是否在清理完成后一并删除整个项目文件夹 (${ROOT_DIR})？" "N"; then
        DELETE_PROJECT_DIR=1
      fi
    fi
  fi

  echo ""
  detect_docker
  logout_quark_before_stop
  stop_and_remove_containers

  if [[ "$remove_images" -eq 1 ]]; then
    remove_local_images
  fi

  if [[ "$purge_data" -eq 1 ]]; then
    purge_local_data
  else
    info "已保留本地 .env 与 data/ 目录（如需彻底清除，可运行 ./scripts/uninstall.sh --purge）。"
  fi

  echo ""
  echo "============================================================"
  ok "StreamWeave 卸载完成！"
  echo "============================================================"
  echo "  - 本地夸克登录凭据：已自动清除并尝试注销网页会话"
  echo "  - 夸克网盘个人文件：原封未动（未删除任何云端文件）"
  echo "  - 如需确认云端会话彻底下线，可在手机夸克 App「设置 → 账号与安全 → 登录设备管理」检查"
  echo "============================================================"

  if [[ "$DELETE_PROJECT_DIR" -eq 1 && "$purge_data" -eq 1 ]]; then
    # Guard against deleting root or home directory by accident
    if [[ "$ROOT_DIR" != "/" && "$ROOT_DIR" != "$HOME" && -f "$ROOT_DIR/docker-compose.yml" ]]; then
      info "正在删除项目文件夹: ${ROOT_DIR}"
      cd "$HOME"
      rm -rf "$ROOT_DIR" 2>/dev/null || sudo rm -rf "$ROOT_DIR"
      ok "已删除项目文件夹: ${ROOT_DIR}"
    fi
  fi
}

main "$@"
