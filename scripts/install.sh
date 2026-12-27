#!/usr/bin/env bash
# StreamWeave Interactive Installer
# Supports Docker Compose v2 & v1, optional bundled Emby, toggleable Emby
# deduplication proxy, and automatic /dev/dri hardware-acceleration detection.
#
# Usage:
#   ./scripts/install.sh

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT_DIR/.env"
EXAMPLE_FILE="$ROOT_DIR/.env.example"

cd "$ROOT_DIR"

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

# --- Checks ---
detect_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    err "未检测到 Docker，请先安装 Docker（https://docs.docker.com/get-docker/）。"
    exit 1
  fi
  if ! docker info >/dev/null 2>&1; then
    err "无法连接 Docker 守护进程，请确认 Docker 已启动且当前用户有权限执行 docker。"
    exit 1
  fi
  if docker compose version >/dev/null 2>&1; then
    COMPOSE_CMD=(docker compose)
  elif command -v docker-compose >/dev/null 2>&1; then
    COMPOSE_CMD=(docker-compose)
  else
    err "未检测到 docker compose 或 docker-compose。"
    exit 1
  fi
  ok "检测到容器引擎: $(docker --version | head -n 1) | Compose: ${COMPOSE_CMD[*]}"
}

detect_host_ip() {
  local ip=""
  if command -v ip >/dev/null 2>&1; then
    ip="$(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") {print $(i+1); exit}}' || true)"
  fi
  if [[ -z "$ip" ]] && command -v hostname >/dev/null 2>&1; then
    ip="$(hostname -I 2>/dev/null | awk '{print $1}' || true)"
  fi
  if [[ -z "$ip" ]] && command -v ipconfig >/dev/null 2>&1; then
    ip="$(ipconfig getifaddr en0 2>/dev/null || ipconfig getifaddr en1 2>/dev/null || true)"
  fi
  echo "${ip:-127.0.0.1}"
}

rand_hex() {
  local bytes="${1:-32}"
  if command -v openssl >/dev/null 2>&1; then
    openssl rand -hex "$bytes"
  else
    od -An -tx1 -N "$bytes" /dev/urandom | tr -d ' \n'
  fi
}

rand_fernet_key() {
  if command -v python3 >/dev/null 2>&1; then
    python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())'
  elif command -v openssl >/dev/null 2>&1; then
    openssl rand 32 | base64 | tr '+/' '-_' | tr -d '\n'
  else
    err "需要 python3 或 openssl 来生成 ENCRYPTION_KEY。"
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

bootstrap_env() {
  if [[ -f "$ENV_FILE" ]]; then
    ok "检测到已有 .env，将保留原有密钥与凭据，仅更新本次确认的可选项。"
    return
  fi
  if command -v python3 >/dev/null 2>&1 && [[ -f "$ROOT_DIR/scripts/init_env.py" ]]; then
    info "正在使用 scripts/init_env.py 生成安全随机配置..."
    python3 "$ROOT_DIR/scripts/init_env.py"
  else
    info "正在从 .env.example 生成安全随机配置..."
    cp "$EXAMPLE_FILE" "$ENV_FILE"
    local pg_pass admin_pass openlist_pass webdav_pass
    pg_pass="$(rand_hex 16)"
    admin_pass="$(rand_hex 12)"
    openlist_pass="$(rand_hex 12)"
    webdav_pass="$(rand_hex 12)"
    upsert_env SECRET_KEY "$(rand_hex 32)"
    upsert_env ENCRYPTION_KEY "$(rand_fernet_key)"
    upsert_env ADMIN_PASSWORD "$admin_pass"
    upsert_env PLAY_TOKEN "$(rand_hex 24)"
    upsert_env POSTGRES_PASSWORD "$pg_pass"
    upsert_env DATABASE_URL "postgresql+asyncpg://streamweave:${pg_pass}@postgres:5432/streamweave"
    upsert_env DATABASE_URL_SYNC "postgresql://streamweave:${pg_pass}@postgres:5432/streamweave"
    upsert_env OPENLIST_PASSWORD "$openlist_pass"
    upsert_env OPENLIST_WEBDAV_PASSWORD "$webdav_pass"
  fi
  chmod 600 "$ENV_FILE"
  ok "已生成 .env 并设置 600 权限。"
}

prompt_yes_no() {
  local question="$1"
  local default="${2:-Y}"
  local hint="[Y/n]"
  [[ "$default" == "N" ]] && hint="[y/N]"
  local answer=""
  read -r -p "$question $hint: " answer || true
  answer="${answer:-$default}"
  case "$answer" in
    [Yy]|[Yy][Ee][Ss]) return 0 ;;
    *) return 1 ;;
  esac
}

prompt_value() {
  local question="$1"
  local default="$2"
  local answer=""
  read -r -p "$question [$default]: " answer || true
  echo "${answer:-$default}"
}

main() {
  echo "============================================================"
  echo "   StreamWeave 一键交互安装向导 (GPL-3.0)"
  echo "============================================================"
  echo ""

  detect_docker
  bootstrap_env

  local detected_ip current_api_base api_base web_port
  detected_ip="$(detect_host_ip)"
  current_api_base="$(get_env PUBLIC_API_BASE)"
  if [[ -z "$current_api_base" || "$current_api_base" == "http://localhost:8080" ]]; then
    current_api_base="http://${detected_ip}:8080"
  fi

  echo ""
  info "请按提示确认安装选项（直接回车采用中括号内默认值）："
  echo ""

  api_base="$(prompt_value "1) Emby/播放器访问 API 的地址 (PUBLIC_API_BASE)" "$current_api_base")"
  web_port="$(prompt_value "2) Web 管理后台端口 (WEB_PORT)" "$(get_env WEB_PORT || echo 3001)")"
  [[ -z "$web_port" ]] && web_port="3001"

  local install_emby="no"
  local enable_emby_proxy="no"
  local enable_hwaccel="no"

  if prompt_yes_no "3) 是否自动安装并启动内置 Emby Server？" "Y"; then
    install_emby="yes"
    if prompt_yes_no "   ├─ 是否启用 Emby 透明去重反代（消除双条播放记录，后续可随时关闭）？" "Y"; then
      enable_emby_proxy="yes"
    fi
    if [[ -d /dev/dri ]]; then
      if prompt_yes_no "   └─ 检测到宿主机存在 /dev/dri，是否开启硬件转码挂载？" "Y"; then
        enable_hwaccel="yes"
      fi
    else
      info "   └─ 未检测到 /dev/dri，自动跳过硬件转码挂载（兼容无核显/VPS/Mac）。"
    fi
  fi

  local quark_mode
  if prompt_yes_no "4) 是否接入真实夸克网盘（direct 模式；选 N 则先以 mock 沙盒模式体验）？" "Y"; then
    quark_mode="direct"
  else
    quark_mode="mock"
  fi

  local current_tmdb=""
  local tmdb_input=""
  current_tmdb="$(get_env TMDB_API_KEY)"
  if [[ -z "$current_tmdb" ]]; then
    read -r -p "5) 可选：输入 TMDB API Key（回车跳过，稍后可在 Web 后台配置）: " tmdb_input || true
  fi

  local snapshot_source="${STREAMWEAVE_SNAPSHOT_FILE:-${STREAMWEAVE_SNAPSHOT_URL:-}}"
  if [[ -z "$snapshot_source" ]]; then
    read -r -p "6) 可选：导入脱敏目录快照（本地 .swsnap.gz 路径或公开 https:// 直链，回车跳过）: " snapshot_source || true
  fi

  # --- Persist configuration into .env ---
  upsert_env PUBLIC_API_BASE "$api_base"
  upsert_env WEB_PORT "$web_port"
  upsert_env PLAYBACK_MODE "proxy"
  upsert_env QUARK_ADAPTER_MODE "$quark_mode"
  [[ -n "$tmdb_input" ]] && upsert_env TMDB_API_KEY "$tmdb_input"

  local compose_files="docker-compose.yml"
  if [[ "$install_emby" == "yes" ]]; then
    upsert_env COMPOSE_PROFILES "bundled-emby"
    upsert_env EMBY_URL "http://emby:8096"
    if [[ "$enable_emby_proxy" == "yes" ]]; then
      upsert_env EMBY_HOST_BIND "127.0.0.1:18096"
      compose_files="${compose_files}:docker-compose.emby-proxy.yml"
    else
      upsert_env EMBY_HOST_BIND "8096"
    fi
    if [[ "$enable_hwaccel" == "yes" ]]; then
      compose_files="${compose_files}:docker-compose.hwaccel.yml"
    fi
  else
    upsert_env COMPOSE_PROFILES ""
  fi
  upsert_env COMPOSE_FILE "$compose_files"
  chmod 600 "$ENV_FILE"

  echo ""
  info "配置摘要："
  echo "  - COMPOSE_FILE       : $compose_files"
  echo "  - 内置 Emby          : $install_emby"
  echo "  - Emby 去重反代      : $enable_emby_proxy"
  echo "  - 硬件转码 (/dev/dri): $enable_hwaccel"
  echo "  - 夸克模式           : $quark_mode"
  echo ""

  if ! prompt_yes_no "确认开始构建并启动服务？" "Y"; then
    warn "已保存配置到 .env，未启动容器。你可以随时运行 '${COMPOSE_CMD[*]} up -d --build' 启动。"
    exit 0
  fi

  info "正在构建镜像并启动 StreamWeave 服务（首次构建可能需要几分钟）..."
  # shellcheck disable=SC1090
  set -a && source "$ENV_FILE" && set +a
  "${COMPOSE_CMD[@]}" up -d --build

  info "等待 API 服务就绪..."
  local ready=0
  for _ in $(seq 1 30); do
    if curl -fsS "http://127.0.0.1:8080/health" >/dev/null 2>&1; then
      ready=1
      break
    fi
    sleep 2
  done

  if [[ "$ready" -eq 1 && -n "$snapshot_source" ]]; then
    info "准备导入脱敏目录快照..."
    mkdir -p "$ROOT_DIR/data/logs/snapshots"
    local tmp_snap="$ROOT_DIR/data/logs/snapshots/_install_import.swsnap.gz"
    local snap_ready=0
    if [[ "$snapshot_source" =~ ^https?:// ]]; then
      if command -v curl >/dev/null 2>&1 && curl -fsSL "$snapshot_source" -o "$tmp_snap"; then
        snap_ready=1
      else
        warn "快照下载失败，已跳过导入（稍后可在 Web 后台「系统设置 → 目录快照」手动上传导入）。"
      fi
    elif [[ -f "$snapshot_source" ]]; then
      cp "$snapshot_source" "$tmp_snap"
      snap_ready=1
    else
      warn "未找到指定的快照文件：$snapshot_source，已跳过导入。"
    fi

    if [[ "$snap_ready" -eq 1 ]]; then
      info "正在对快照执行安全脱敏审计..."
      if docker exec sw-api python -m scripts.catalog_snapshot audit --no-env-secrets /data/logs/snapshots/_install_import.swsnap.gz >/dev/null; then
        info "安全审计通过，正在合并目录并生成 STRM/NFO（大包可能需要 1~3 分钟）..."
        if docker exec sw-api python -m scripts.catalog_snapshot import --publish /data/logs/snapshots/_install_import.swsnap.gz; then
          ok "目录快照已成功导入并重建 STRM/NFO！"
        else
          warn "目录快照导入过程发生异常，可稍后在 Web 后台重新导入。"
        fi
      else
        warn "快照未通过安全与结构审计，已拒绝导入。"
      fi
    fi
    rm -f "$tmp_snap"
  fi

  echo ""
  echo "============================================================"
  if [[ "$ready" -eq 1 ]]; then
    ok "StreamWeave 安装并启动成功！"
  else
    warn "容器已启动，但 API 仍在初始化中，请稍候查看 'docker logs sw-api'。"
  fi
  echo "============================================================"
  echo "  Web 管理后台 : http://${detected_ip}:${web_port}"
  echo "  API / 文档   : http://${detected_ip}:8080/docs"
  if [[ "$install_emby" == "yes" ]]; then
    echo "  Emby 入口    : http://${detected_ip}:8096"
  fi
  echo "  OpenList     : http://${detected_ip}:5244"
  echo ""
  echo "  初始管理员   : $(get_env ADMIN_USERNAME)"
  echo "  密码位置     : 查看 .env 中的 ADMIN_PASSWORD（切勿泄露 .env）"
  echo ""
  echo "常用运维命令："
  echo "  查看状态     : ${COMPOSE_CMD[*]} ps"
  echo "  启停去重反代 : ./scripts/toggle-emby-proxy.sh {on|off|status}"
  echo "  停止服务     : ${COMPOSE_CMD[*]} down"
  echo "============================================================"
}

main "$@"
