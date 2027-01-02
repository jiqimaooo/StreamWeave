#!/usr/bin/env bash
# StreamWeave Unified Host Updater & Rollback CLI
# Supports both GitHub prebuilt multi-arch images (ghcr.io) and local source builds.
# Keeps PostgreSQL, Redis, Emby, and OpenList running untouched while rolling stateless
# StreamWeave services (migrate -> worker -> emby-proxy -> api -> web).
#
# Usage:
#   ./scripts/update.sh                      # Update using current mode in .env
#   ./scripts/update.sh --check              # Check current vs latest GitHub build
#   ./scripts/update.sh --tag v1.0.0         # Update to a specific release tag
#   ./scripts/update.sh --mode prebuilt      # Switch to prebuilt GHCR images and update
#   ./scripts/update.sh --rollback           # Roll back to the snapshot saved before last update

set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$ROOT_DIR/.env"
ROLLBACK_FILE="$ROOT_DIR/data/logs/updater_rollback.json"

CLI_MODE=""
CLI_TAG=""
CHECK_ONLY=0
DO_ROLLBACK=0
INCLUDE_UPDATER=0
ASSUME_YES=0

DOCKER_CMD=(docker)
COMPOSE_CMD=(docker compose)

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
StreamWeave 命令行在线更新与回滚脚本

用法:
  ./scripts/update.sh [选项]

选项:
  --check                     仅检查当前运行版本与 GitHub 最新构建版本，不执行变更
  -t, --tag <标签>            指定目标版本标签（如 latest、v1.0.0，默认沿用 .env 配置）
  -m, --mode <prebuilt|source> 指定或切换安装方式（prebuilt 预构建镜像 / source 本地源码构建）
  --include-updater           一并更新后台隔离更新器容器（sw-updater）
  --rollback                  回滚至上一次升级前保存的版本快照
  -y, --yes                   跳过交互确认直接执行
  -h, --help                  显示此帮助信息
EOF
}

validate_tag() {
  local tag="$1"
  if [[ -z "$tag" || "$tag" == *".."* || ! "$tag" =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$ ]]; then
    err "非法的目标版本标签: ${tag}"
    exit 2
  fi
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --check)
        CHECK_ONLY=1
        shift
        ;;
      -t|--tag)
        if [[ $# -lt 2 || -z "$2" ]]; then
          err "参数 $1 需要指定版本标签。"
          exit 2
        fi
        validate_tag "$2"
        CLI_TAG="$2"
        shift 2
        ;;
      -m|--mode)
        if [[ $# -lt 2 || -z "$2" ]]; then
          err "参数 $1 需要指定 prebuilt 或 source。"
          exit 2
        fi
        case "$2" in
          prebuilt|source) CLI_MODE="$2" ;;
          *)
            err "无效的安装模式: $2（仅允许 prebuilt 或 source）"
            exit 2
            ;;
        esac
        shift 2
        ;;
      --include-updater)
        INCLUDE_UPDATER=1
        shift
        ;;
      --rollback)
        DO_ROLLBACK=1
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
  local default="${2:-Y}"
  if [[ "$ASSUME_YES" -eq 1 ]]; then
    [[ "$default" == "Y" ]] && return 0 || return 1
  fi
  local hint="[Y/n]"
  [[ "$default" == "N" ]] && hint="[y/N]"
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

get_env() {
  local key="$1"
  if [[ -f "$ENV_FILE" ]]; then
    grep "^${key}=" "$ENV_FILE" | tail -n 1 | cut -d '=' -f 2- || true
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
  chmod 600 "$ENV_FILE"
}

detect_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    err "未检测到 Docker。"
    exit 1
  fi
  if docker info >/dev/null 2>&1; then
    DOCKER_CMD=(docker)
  elif command -v sudo >/dev/null 2>&1 && sudo -n docker info >/dev/null 2>&1; then
    DOCKER_CMD=(sudo docker)
  elif command -v sudo >/dev/null 2>&1 && ( [[ -t 0 ]] || has_tty ) && sudo docker info >/dev/null 2>&1; then
    DOCKER_CMD=(sudo docker)
  else
    err "无法连接 Docker 守护进程，请确认 Docker 已启动且具备操作权限。"
    exit 1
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
    err "未检测到 docker compose 或 docker-compose。"
    exit 1
  fi
}

http_get_body() {
  local url="$1"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL --max-time 10 "$url" 2>/dev/null || true
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- --timeout=10 "$url" 2>/dev/null || true
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c '
import sys, urllib.request
try:
    with urllib.request.urlopen(sys.argv[1], timeout=10) as r:
        print(r.read().decode("utf-8", errors="replace"))
except Exception:
    pass
' "$url" 2>/dev/null || true
  fi
}

check_versions() {
  local repo current_json manifest_json
  repo="$(get_env STREAMWEAVE_GITHUB_REPO)"
  [[ -z "$repo" ]] && repo="jiqimaooo/StreamWeave"
  local tag="${CLI_TAG:-$(get_env STREAMWEAVE_IMAGE_TAG)}"
  [[ -z "$tag" ]] && tag="latest"

  info "正在检查当前运行版本与 GitHub 最新构建（${repo} / ${tag}）..."
  current_json="$(http_get_body "http://127.0.0.1:8080/health")"
  manifest_json="$(http_get_body "https://github.com/${repo}/releases/download/${tag}/RELEASE_MANIFEST.json")"

  if command -v python3 >/dev/null 2>&1; then
    python3 - "$current_json" "$manifest_json" <<'PY'
import json, sys

cur = {}
rem = {}
try:
    cur = json.loads(sys.argv[1]) if sys.argv[1].strip() else {}
except Exception:
    pass
try:
    rem = json.loads(sys.argv[2]) if sys.argv[2].strip() else {}
except Exception:
    pass

cur_ver = cur.get("version") or "未知（服务未运行）"
cur_sha = (cur.get("git_sha") or "")[:7] or "无"
cur_mode = cur.get("install_mode") or "未知"
rem_ver = rem.get("version") or "未找到对应 Release 清单"
rem_sha = (rem.get("short_sha") or (rem.get("git_sha") or "")[:7]) or "无"
rem_time = rem.get("build_time") or "未知"
rem_msg = rem.get("commit_message") or ""

print(f"  当前版本 : {cur_ver} (SHA: {cur_sha}, 模式: {cur_mode})")
print(f"  远程最新 : {rem_ver} (SHA: {rem_sha}, 构建时间: {rem_time})")
if rem_msg:
    print(f"  最新提交 : {rem_msg}")
if cur_sha != "无" and rem_sha != "无":
    if cur_sha == rem_sha:
        print("  检测结论 : 已是最新版本。")
    else:
        print("  检测结论 : 发现新版本，可运行 ./scripts/update.sh 进行升级。")
PY
  else
    echo "  当前健康检查响应: ${current_json:-无响应}"
    echo "  远程构建清单响应: ${manifest_json:-未获取到}"
  fi
}

update_compose_file_for_mode() {
  local mode="$1"
  local current
  current="$(get_env COMPOSE_FILE)"
  [[ -z "$current" ]] && current="docker-compose.yml"

  local IFS=':'
  read -r -a parts <<< "$current"
  local out=()
  local has_base=0 has_prebuilt=0
  for p in "${parts[@]}"; do
    [[ -z "$p" ]] && continue
    if [[ "$p" == "docker-compose.yml" ]]; then
      has_base=1
      out+=("$p")
      continue
    fi
    if [[ "$p" == "docker-compose.prebuilt.yml" ]]; then
      has_prebuilt=1
      [[ "$mode" == "source" ]] && continue
    fi
    out+=("$p")
  done

  if [[ "$has_base" -eq 0 ]]; then
    out=("docker-compose.yml" "${out[@]}")
  fi
  if [[ "$mode" == "prebuilt" && "$has_prebuilt" -eq 0 && -f "$ROOT_DIR/docker-compose.prebuilt.yml" ]]; then
    # Insert right after docker-compose.yml
    local rebuilt=("${out[0]}" "docker-compose.prebuilt.yml")
    local i
    for ((i = 1; i < ${#out[@]}; i++)); do
      rebuilt+=("${out[$i]}")
    done
    out=("${rebuilt[@]}")
  fi

  local joined
  joined="$(IFS=':'; echo "${out[*]}")"
  printf '%s\n' "$joined"
}

save_rollback_snapshot() {
  local mode="$1"
  local include_emby_proxy="$2"
  mkdir -p "$ROOT_DIR/data/logs"

  local svc container img_id img_name rb_ref
  local entries=()
  local pairs=("streamweave-api:sw-api" "streamweave-worker:sw-worker" "streamweave-web:sw-web")
  [[ "$include_emby_proxy" -eq 1 ]] && pairs+=("emby-proxy:sw-emby-proxy")

  for pair in "${pairs[@]}"; do
    svc="${pair%%:*}"
    container="${pair##*:}"
    img_id="$("${DOCKER_CMD[@]}" inspect -f '{{.Image}}' "$container" 2>/dev/null || true)"
    img_name="$("${DOCKER_CMD[@]}" inspect -f '{{.Config.Image}}' "$container" 2>/dev/null || true)"
    rb_ref="streamweave-rollback-${svc}:prev"
    if [[ -n "$img_id" ]]; then
      "${DOCKER_CMD[@]}" tag "$img_id" "$rb_ref" >/dev/null 2>&1 || true
      entries+=("${svc}|${container}|${img_id}|${img_name}|${rb_ref}")
    fi
  done

  local git_head=""
  if [[ -d "$ROOT_DIR/.git" ]] && command -v git >/dev/null 2>&1; then
    git_head="$(git -C "$ROOT_DIR" rev-parse HEAD 2>/dev/null || true)"
  fi

  if command -v python3 >/dev/null 2>&1; then
    python3 - "$ROLLBACK_FILE" \
      "$(get_env STREAMWEAVE_INSTALL_MODE)" \
      "$(get_env STREAMWEAVE_IMAGE_REGISTRY)" \
      "$(get_env STREAMWEAVE_IMAGE_TAG)" \
      "$(get_env STREAMWEAVE_API_IMAGE)" \
      "$(get_env STREAMWEAVE_UPDATER_IMAGE)" \
      "$(get_env COMPOSE_FILE)" \
      "$(get_env COMPOSE_PROFILES)" \
      "$git_head" \
      "${entries[@]}" <<'PY'
import datetime, json, pathlib, sys

out_path = pathlib.Path(sys.argv[1])
images = {}
for item in sys.argv[10:]:
    svc, container, img_id, img_name, rb_ref = item.split("|", 4)
    images[svc] = {
        "container": container,
        "image_id": img_id,
        "image_name": img_name,
        "rollback_ref": rb_ref,
    }
payload = {
    "saved_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    "install_mode": sys.argv[2] or "source",
    "image_registry": sys.argv[3] or "ghcr.io/jiqimaooo",
    "image_tag": sys.argv[4] or "latest",
    "api_image": sys.argv[5] or "",
    "updater_image": sys.argv[6] or "",
    "compose_file": sys.argv[7] or "docker-compose.yml",
    "compose_profiles": sys.argv[8] or "",
    "git_head": sys.argv[9] or "",
    "images": images,
}
tmp = out_path.with_suffix(".json.tmp")
tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
tmp.replace(out_path)
PY
    ok "已保存升级前回滚快照: ${ROLLBACK_FILE}"
  else
    warn "未检测到 python3，跳过写入结构化回滚快照文件（本地镜像回滚标签仍已创建）。"
  fi
}

wait_for_health() {
  info "正在等待新版 API 与 Web 服务健康就绪..."
  local i body
  for i in $(seq 1 45); do
    body="$(http_get_body "http://127.0.0.1:8080/health")"
    if [[ "$body" == *'"status":"ok"'* || "$body" == *'"status": "ok"'* ]]; then
      ok "API 健康检查通过！"
      return 0
    fi
    sleep 2
  done
  return 1
}

perform_rollback() {
  if [[ ! -f "$ROLLBACK_FILE" ]]; then
    err "未找到回滚快照文件: ${ROLLBACK_FILE}"
    exit 1
  fi
  if ! command -v python3 >/dev/null 2>&1; then
    err "执行回滚需要 python3 解析 ${ROLLBACK_FILE}。"
    exit 1
  fi

  info "正在读取回滚快照: ${ROLLBACK_FILE}"
  local meta
  meta="$(python3 - "$ROLLBACK_FILE" <<'PY'
import json, pathlib, sys
d = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
print(d.get("install_mode", "prebuilt"))
print(d.get("image_tag", "latest"))
print(d.get("api_image", ""))
print(d.get("updater_image", ""))
print(d.get("compose_file", "docker-compose.yml"))
for svc, info in (d.get("images") or {}).items():
    print(f"IMG|{svc}|{info.get('rollback_ref', '')}|{info.get('image_name', '')}")
PY
)"

  local rb_mode rb_tag rb_api_img rb_updater_img rb_compose
  rb_mode="$(echo "$meta" | sed -n '1p')"
  rb_tag="$(echo "$meta" | sed -n '2p')"
  rb_api_img="$(echo "$meta" | sed -n '3p')"
  rb_updater_img="$(echo "$meta" | sed -n '4p')"
  rb_compose="$(echo "$meta" | sed -n '5p')"

  if ! prompt_yes_no "确认回滚至快照记录版本（模式: ${rb_mode}，标签: ${rb_tag}）？" "Y"; then
    info "已取消回滚。"
    exit 0
  fi

  upsert_env STREAMWEAVE_INSTALL_MODE "$rb_mode"
  upsert_env STREAMWEAVE_IMAGE_TAG "$rb_tag"
  upsert_env STREAMWEAVE_API_IMAGE "$rb_api_img"
  upsert_env STREAMWEAVE_UPDATER_IMAGE "$rb_updater_img"
  upsert_env COMPOSE_FILE "$rb_compose"

  local include_emby_proxy=0
  while IFS='|' read -r marker svc rb_ref img_name; do
    [[ "$marker" != "IMG" ]] && continue
    [[ "$svc" == "emby-proxy" ]] && include_emby_proxy=1
    if [[ -n "$rb_ref" && -n "$img_name" ]]; then
      "${DOCKER_CMD[@]}" tag "$rb_ref" "$img_name" >/dev/null 2>&1 || true
    fi
  done <<< "$meta"

  # shellcheck disable=SC1090
  set -a && source "$ENV_FILE" && set +a
  local services=(streamweave-worker)
  [[ "$include_emby_proxy" -eq 1 ]] && services+=(emby-proxy)
  services+=(streamweave-api streamweave-web)

  info "正在重启回滚版本业务容器: ${services[*]}"
  "${COMPOSE_CMD[@]}" up -d --no-deps --no-build "${services[@]}"

  if wait_for_health; then
    ok "回滚完成，所有核心服务运行正常！"
  else
    err "回滚后 API 健康检查超时，请查看 '${DOCKER_CMD[*]} logs sw-api'。"
    exit 1
  fi
}

main() {
  parse_args "$@"
  cd "$ROOT_DIR"

  if [[ ! -f "$ENV_FILE" ]]; then
    err "未找到 ${ENV_FILE}，请先运行 ./scripts/install.sh 完成初始化安装。"
    exit 1
  fi

  if [[ "$CHECK_ONLY" -eq 1 ]]; then
    check_versions
    exit 0
  fi

  detect_docker

  if [[ "$DO_ROLLBACK" -eq 1 ]]; then
    perform_rollback
    exit 0
  fi

  local current_mode current_tag registry mode target_tag
  current_mode="$(get_env STREAMWEAVE_INSTALL_MODE)"
  [[ -z "$current_mode" ]] && current_mode="source"
  current_tag="$(get_env STREAMWEAVE_IMAGE_TAG)"
  [[ -z "$current_tag" ]] && current_tag="latest"
  registry="$(get_env STREAMWEAVE_IMAGE_REGISTRY)"
  [[ -z "$registry" ]] && registry="ghcr.io/jiqimaooo"

  mode="${CLI_MODE:-$current_mode}"
  target_tag="${CLI_TAG:-$current_tag}"

  if [[ "$mode" == "prebuilt" && ! -f "$ROOT_DIR/docker-compose.prebuilt.yml" ]]; then
    err "当前目录缺少 docker-compose.prebuilt.yml，请先更新仓库文件或使用 --mode source。"
    exit 1
  fi

  local include_emby_proxy=0
  if "${DOCKER_CMD[@]}" ps -a --format '{{.Names}}' 2>/dev/null | grep -qx 'sw-emby-proxy'; then
    include_emby_proxy=1
  elif [[ "$(get_env COMPOSE_FILE)" == *"docker-compose.emby-proxy.yml"* && "$(get_env COMPOSE_PROFILES)" == *"bundled-emby"* ]]; then
    include_emby_proxy=1
  fi

  local updater_active=0
  if [[ "$INCLUDE_UPDATER" -eq 1 ]] || [[ "$(get_env COMPOSE_FILE)" == *"docker-compose.updater.yml"* ]]; then
    updater_active=1
  fi

  echo "============================================================"
  echo "   StreamWeave 在线更新向导"
  echo "============================================================"
  echo "  项目目录   : ${ROOT_DIR}"
  echo "  更新方式   : ${mode}$([[ "$mode" == "prebuilt" ]] && echo " (${registry}/streamweave-*:${target_tag})" || echo " (本地源码构建)")"
  echo "  Emby 反代  : $([[ "$include_emby_proxy" -eq 1 ]] && echo "一并更新" || echo "未启用")"
  echo "  数据保护   : PostgreSQL / Redis / Emby / OpenList 保持运行不重启"
  echo ""

  if ! prompt_yes_no "确认立即开始更新 StreamWeave？" "Y"; then
    info "已取消更新。"
    exit 0
  fi

  save_rollback_snapshot "$current_mode" "$include_emby_proxy"

  local new_compose_file
  new_compose_file="$(update_compose_file_for_mode "$mode")"

  local pull_services=(streamweave-migrate streamweave-worker streamweave-api streamweave-web)
  [[ "$include_emby_proxy" -eq 1 ]] && pull_services+=(emby-proxy)
  [[ "$updater_active" -eq 1 && -f "$ROOT_DIR/docker-compose.updater.yml" ]] && pull_services+=(streamweave-updater)

  if [[ "$mode" == "prebuilt" ]]; then
    local api_image="${registry}/streamweave-api:${target_tag}"
    local updater_image="${registry}/streamweave-updater:${target_tag}"
    info "正在从 GHCR 拉取目标版本镜像 (${target_tag})..."
    (
      # shellcheck disable=SC1090
      set -a && source "$ENV_FILE" && set +a
      export STREAMWEAVE_INSTALL_MODE="prebuilt"
      export STREAMWEAVE_IMAGE_REGISTRY="$registry"
      export STREAMWEAVE_IMAGE_TAG="$target_tag"
      export STREAMWEAVE_API_IMAGE="$api_image"
      export STREAMWEAVE_UPDATER_IMAGE="$updater_image"
      export STREAMWEAVE_HOST_DIR="${STREAMWEAVE_HOST_DIR:-$ROOT_DIR}"
      export COMPOSE_FILE="$new_compose_file"
      "${COMPOSE_CMD[@]}" pull "${pull_services[@]}"
    )
    upsert_env STREAMWEAVE_INSTALL_MODE "prebuilt"
    upsert_env STREAMWEAVE_IMAGE_REGISTRY "$registry"
    upsert_env STREAMWEAVE_IMAGE_TAG "$target_tag"
    upsert_env STREAMWEAVE_API_IMAGE "$api_image"
    upsert_env STREAMWEAVE_UPDATER_IMAGE "$updater_image"
    upsert_env STREAMWEAVE_HOST_DIR "$ROOT_DIR"
    upsert_env COMPOSE_FILE "$new_compose_file"
  else
    if [[ -d "$ROOT_DIR/.git" ]] && command -v git >/dev/null 2>&1; then
      if [[ -n "$(git status --porcelain)" ]]; then
        err "检测到本地仓库存在未提交修改，为避免覆盖你的代码已中止更新。请先 commit/stash 后重试。"
        exit 1
      fi
      info "正在拉取最新 Git 源码..."
      git fetch --tags origin
      if [[ "$target_tag" == "latest" || "$target_tag" == "main" ]]; then
        git checkout main
        git pull --ff-only origin main
      else
        git checkout "$target_tag"
      fi
    else
      warn "当前目录不是 Git 仓库，将直接使用当前目录源码重新构建镜像。"
    fi

    upsert_env STREAMWEAVE_INSTALL_MODE "source"
    upsert_env STREAMWEAVE_IMAGE_TAG "$target_tag"
    upsert_env STREAMWEAVE_API_IMAGE ""
    upsert_env STREAMWEAVE_UPDATER_IMAGE ""
    upsert_env STREAMWEAVE_HOST_DIR "$ROOT_DIR"
    upsert_env COMPOSE_FILE "$new_compose_file"

    info "正在本地重新构建业务镜像（可能需要数分钟）..."
    # shellcheck disable=SC1090
    set -a && source "$ENV_FILE" && set +a
    "${COMPOSE_CMD[@]}" build "${pull_services[@]}"
  fi

  # shellcheck disable=SC1090
  set -a && source "$ENV_FILE" && set +a

  info "正在执行数据库迁移（streamweave-migrate）..."
  "${COMPOSE_CMD[@]}" run --rm --no-deps streamweave-migrate

  local rollout_services=(streamweave-worker)
  [[ "$include_emby_proxy" -eq 1 ]] && rollout_services+=(emby-proxy)
  rollout_services+=(streamweave-api streamweave-web)
  [[ "$updater_active" -eq 1 && -f "$ROOT_DIR/docker-compose.updater.yml" ]] && rollout_services+=(streamweave-updater)

  info "正在平滑滚动重启业务容器: ${rollout_services[*]} ..."
  "${COMPOSE_CMD[@]}" up -d --no-deps --no-build "${rollout_services[@]}"

  if wait_for_health; then
    echo ""
    echo "============================================================"
    ok "StreamWeave 更新完成！"
    echo "============================================================"
    check_versions
    echo "  如需回滚到上一版本，可执行: ./scripts/update.sh --rollback"
    echo "============================================================"
  else
    err "新版启动后健康检查超时！你可以执行 './scripts/update.sh --rollback' 快速回退到上一版本。"
    exit 1
  fi
}

main "$@"
