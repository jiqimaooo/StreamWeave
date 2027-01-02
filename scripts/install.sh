#!/usr/bin/env bash
# StreamWeave Interactive Installer (Self-Bootstrapping)
# Supports:
#   - Standalone / piped execution (curl -fsSL ... | bash) without requiring git
#   - Automatic installation directory creation & source download
#   - Docker Compose v2 & v1, optional bundled Emby, toggleable Emby
#     deduplication proxy, and automatic /dev/dri hardware-acceleration detection
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh | bash
#   ./scripts/install.sh [--dir <install_dir>] [--branch <git_branch>]

set -euo pipefail

DEFAULT_GITHUB_REPO="${STREAMWEAVE_GITHUB_REPO:-jiqimaooo/StreamWeave}"
DEFAULT_REPO_URL="${STREAMWEAVE_REPO_URL:-https://github.com/${DEFAULT_GITHUB_REPO}.git}"
DEFAULT_REPO_BRANCH="${STREAMWEAVE_BRANCH:-main}"
DEFAULT_ARCHIVE_URL="${STREAMWEAVE_ARCHIVE_URL:-https://github.com/${DEFAULT_GITHUB_REPO}/archive/refs/heads/${DEFAULT_REPO_BRANCH}.tar.gz}"
DEFAULT_IMAGE_REGISTRY="${STREAMWEAVE_IMAGE_REGISTRY:-ghcr.io/jiqimaooo}"

CLI_DIR=""
CLI_BRANCH=""
CLI_MODE="${STREAMWEAVE_INSTALL_MODE:-}"
CLI_TAG="${STREAMWEAVE_IMAGE_TAG:-}"
CLI_NO_UPDATER=0
BOOTSTRAP_ONLY=0

ROOT_DIR=""
ENV_FILE=""
EXAMPLE_FILE=""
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
StreamWeave 一键交互安装脚本

用法:
  curl -fsSL https://raw.githubusercontent.com/jiqimaooo/StreamWeave/main/scripts/install.sh | bash
  ./scripts/install.sh [选项]

选项:
  -d, --dir <路径>            指定安装目录（默认：当前目录下的 ./StreamWeave，不存在时自动创建）
  -b, --branch <分支>         指定拉取的仓库分支（默认：main）
  -m, --mode <prebuilt|source> 指定安装方式：prebuilt（GitHub 预构建镜像极速安装）或 source（本地源码构建）
  -t, --tag <版本标签>         指定预构建镜像版本标签（默认：latest，也可填如 v1.0.0）
      --no-updater            不启用 Web 后台一键在线更新服务（sw-updater）
      --bootstrap-only        仅自动创建目录并拉取项目文件，不执行 Docker 安装与启动
  -h, --help                  显示此帮助信息

环境变量:
  STREAMWEAVE_DIR             安装目录（优先级低于 --dir）
  STREAMWEAVE_INSTALL_MODE    默认安装模式（prebuilt 或 source）
  STREAMWEAVE_IMAGE_TAG       预构建镜像标签（默认 latest）
  STREAMWEAVE_IMAGE_REGISTRY  镜像仓库前缀（默认 ghcr.io/jiqimaooo）
  STREAMWEAVE_GITHUB_REPO     GitHub 仓库（默认 jiqimaooo/StreamWeave）
  STREAMWEAVE_REPO_URL        自定义 Git 仓库地址
  STREAMWEAVE_BRANCH          自定义分支名（默认 main）
  STREAMWEAVE_ARCHIVE_URL     自定义源码 .tar.gz 下载地址（无 git 环境兜底使用）
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -d|--dir)
        if [[ $# -lt 2 || -z "$2" ]]; then
          err "参数 $1 需要指定目录路径。"
          exit 2
        fi
        CLI_DIR="$2"
        shift 2
        ;;
      -b|--branch)
        if [[ $# -lt 2 || -z "$2" ]]; then
          err "参数 $1 需要指定分支名称。"
          exit 2
        fi
        CLI_BRANCH="$2"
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
            err "无效的安装方式: $2（仅支持 prebuilt 或 source）"
            exit 2
            ;;
        esac
        shift 2
        ;;
      -t|--tag)
        if [[ $# -lt 2 || -z "$2" ]]; then
          err "参数 $1 需要指定镜像版本标签。"
          exit 2
        fi
        CLI_TAG="$2"
        shift 2
        ;;
      --no-updater)
        CLI_NO_UPDATER=1
        shift
        ;;
      --bootstrap-only)
        BOOTSTRAP_ONLY=1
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

  if [[ -n "$CLI_BRANCH" ]]; then
    DEFAULT_REPO_BRANCH="$CLI_BRANCH"
    if [[ -z "${STREAMWEAVE_ARCHIVE_URL:-}" ]]; then
      DEFAULT_ARCHIVE_URL="https://github.com/${DEFAULT_GITHUB_REPO}/archive/refs/heads/${DEFAULT_REPO_BRANCH}.tar.gz"
    fi
  fi
}

has_tty() {
  ( : </dev/tty ) >/dev/null 2>&1
}

is_valid_project_dir() {
  local dir="$1"
  [[ -n "$dir" && -d "$dir" && -f "$dir/docker-compose.yml" && -f "$dir/.env.example" ]]
}

is_dir_empty() {
  local dir="$1"
  [[ -d "$dir" ]] || return 1
  local first
  first="$(ls -A "$dir" 2>/dev/null | head -n 1 || true)"
  [[ -z "$first" ]]
}

resolve_target_path() {
  local raw="$1"
  # Expand leading ~/
  if [[ "$raw" == "~" ]]; then
    raw="$HOME"
  elif [[ "$raw" == "~/"* ]]; then
    raw="${HOME}/${raw#~/}"
  fi
  if [[ "$raw" != /* ]]; then
    raw="${PWD}/${raw}"
  fi
  # Strip trailing slashes (except root /)
  while [[ "$raw" != "/" && "$raw" == */ ]]; do
    raw="${raw%/}"
  done
  printf '%s\n' "$raw"
}

download_file() {
  local url="$1"
  local dest="$2"
  if command -v curl >/dev/null 2>&1; then
    curl -fsSL "$url" -o "$dest"
  elif command -v wget >/dev/null 2>&1; then
    wget -qO "$dest" "$url"
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c '
import sys, urllib.request
req = urllib.request.Request(sys.argv[1], headers={"User-Agent": "StreamWeave-Installer/1.0"})
with urllib.request.urlopen(req, timeout=60) as resp, open(sys.argv[2], "wb") as out:
    while True:
        chunk = resp.read(65536)
        if not chunk:
            break
        out.write(chunk)
' "$url" "$dest"
  else
    err "未检测到 curl、wget 或 python3，无法自动下载文件。"
    return 1
  fi
}

http_get_ok() {
  local url="$1"
  if command -v curl >/dev/null 2>&1; then
    curl -fsS "$url" >/dev/null 2>&1
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- "$url" >/dev/null 2>&1
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c '
import sys, urllib.request
with urllib.request.urlopen(sys.argv[1], timeout=3) as resp:
    sys.exit(0 if 200 <= resp.status < 400 else 1)
' "$url" >/dev/null 2>&1
  else
    return 1
  fi
}

extract_tar_gz() {
  local archive="$1"
  local target_dir="$2"
  if command -v tar >/dev/null 2>&1; then
    tar -xzf "$archive" --strip-components=1 -C "$target_dir"
    return $?
  fi
  if command -v python3 >/dev/null 2>&1; then
    python3 -c '
import os, pathlib, sys, tarfile

archive_path = sys.argv[1]
target_root = pathlib.Path(sys.argv[2]).resolve()

with tarfile.open(archive_path, "r:gz") as tf:
    for member in tf.getmembers():
        if member.issym() or member.islnk() or member.isdev():
            continue
        parts = pathlib.PurePosixPath(member.name).parts
        if len(parts) <= 1:
            continue
        rel = pathlib.PurePosixPath(*parts[1:])
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"Unsafe archive entry: {member.name}")
        dest = (target_root / pathlib.Path(*rel.parts)).resolve()
        if dest != target_root and target_root not in dest.parents:
            raise ValueError(f"Archive path escapes target: {member.name}")
        if member.isdir():
            dest.mkdir(parents=True, exist_ok=True)
        elif member.isfile():
            dest.parent.mkdir(parents=True, exist_ok=True)
            src = tf.extractfile(member)
            if src is not None:
                with src, open(dest, "wb") as out:
                    out.write(src.read())
                os.chmod(dest, member.mode & 0o777)
' "$archive" "$target_dir"
    return $?
  fi
  err "未检测到 tar 或 python3，无法解压源码压缩包。"
  return 1
}

fetch_project_source() {
  local target_dir="$1"
  local fetched=0

  # When explicitly requesting prebuilt mode, try the lightweight GitHub Release
  # deployment bundle first (under 1 MB, contains compose files + scripts + seed).
  if [[ "$CLI_MODE" == "prebuilt" && -z "${STREAMWEAVE_ARCHIVE_URL:-}" ]]; then
    local release_tag="${CLI_TAG:-latest}"
    local bundle_url="https://github.com/${DEFAULT_GITHUB_REPO}/releases/download/${release_tag}/streamweave-deploy-${release_tag}.tar.gz"
    local tmp_bundle
    tmp_bundle="$(mktemp -t streamweave-bundle.XXXXXX.tar.gz 2>/dev/null || mktemp)"
    info "正在尝试拉取 GitHub Release 预构建部署包 (${release_tag})..."
    if download_file "$bundle_url" "$tmp_bundle" 2>/dev/null && extract_tar_gz "$tmp_bundle" "$target_dir" 2>/dev/null; then
      if is_valid_project_dir "$target_dir"; then
        fetched=1
        ok "已下载并解压 GitHub Release 预构建部署包。"
      else
        find "$target_dir" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
      fi
    else
      warn "未找到对应 Release 部署包或网络受限，自动回退为拉取仓库文件..."
    fi
    rm -f "$tmp_bundle"
  fi

  if [[ "$fetched" -eq 0 ]] && command -v git >/dev/null 2>&1 && [[ -z "${STREAMWEAVE_ARCHIVE_URL:-}" ]]; then
    info "正在使用 git 克隆 StreamWeave（分支: ${DEFAULT_REPO_BRANCH}）至 ${target_dir} ..."
    if git clone --depth 1 --branch "$DEFAULT_REPO_BRANCH" "$DEFAULT_REPO_URL" "$target_dir"; then
      fetched=1
    else
      warn "git 克隆失败，自动回退为下载源码压缩包..."
      # Clean up any partial files left inside the freshly created directory
      find "$target_dir" -mindepth 1 -maxdepth 1 -exec rm -rf {} + 2>/dev/null || true
    fi
  elif [[ "$fetched" -eq 0 ]] && ! command -v git >/dev/null 2>&1; then
    info "未检测到 git，将自动下载源码压缩包并解压至 ${target_dir}（无需安装 git）..."
  fi

  if [[ "$fetched" -eq 0 ]]; then
    local tmp_archive
    tmp_archive="$(mktemp -t streamweave-src.XXXXXX.tar.gz 2>/dev/null || mktemp)"
    info "正在下载源码包: ${DEFAULT_ARCHIVE_URL}"
    if ! download_file "$DEFAULT_ARCHIVE_URL" "$tmp_archive"; then
      rm -f "$tmp_archive"
      err "源码下载失败，请检查网络连接（也可通过环境变量 STREAMWEAVE_ARCHIVE_URL 指定镜像地址）。"
      exit 1
    fi
    info "正在解压源码至 ${target_dir} ..."
    if ! extract_tar_gz "$tmp_archive" "$target_dir"; then
      rm -f "$tmp_archive"
      err "源码解压失败。"
      exit 1
    fi
    rm -f "$tmp_archive"
  fi

  if ! is_valid_project_dir "$target_dir"; then
    err "文件拉取后未在 ${target_dir} 中找到 docker-compose.yml / .env.example，安装已中止。"
    exit 1
  fi

  chmod +x "$target_dir/scripts/"*.sh 2>/dev/null || true
  ok "已准备好 StreamWeave 项目目录: ${target_dir}"
}

ensure_full_source_for_build() {
  if [[ -f "$ROOT_DIR/Dockerfile.api" && -f "$ROOT_DIR/Dockerfile.worker" && -f "$ROOT_DIR/Dockerfile.web" ]]; then
    return 0
  fi
  info "当前目录为精简预构建部署包，正在补充完整源码以支持本地构建（不会覆盖 .env 与 data/）..."
  local tmp_archive tmp_stage
  tmp_archive="$(mktemp -t streamweave-fullsrc.XXXXXX.tar.gz 2>/dev/null || mktemp)"
  tmp_stage="$(mktemp -d -t streamweave-stage.XXXXXX 2>/dev/null || mktemp -d)"
  if ! download_file "$DEFAULT_ARCHIVE_URL" "$tmp_archive"; then
    rm -rf "$tmp_archive" "$tmp_stage"
    err "无法下载完整源码包: ${DEFAULT_ARCHIVE_URL}"
    return 1
  fi
  if ! extract_tar_gz "$tmp_archive" "$tmp_stage"; then
    rm -rf "$tmp_archive" "$tmp_stage"
    err "完整源码解压失败。"
    return 1
  fi
  rm -f "$tmp_archive"
  # Copy source tree without touching existing .env or data/
  (
    cd "$tmp_stage"
    for item in *; do
      [[ "$item" == "data" || "$item" == ".env" ]] && continue
      cp -R "$item" "$ROOT_DIR/"
    done
  )
  rm -rf "$tmp_stage"
  chmod +x "$ROOT_DIR/scripts/"*.sh 2>/dev/null || true
  ok "完整源码已补充就绪。"
}

prepare_project_dir() {
  local explicit_dir="${CLI_DIR:-${STREAMWEAVE_DIR:-}}"
  local script_source=""
  if [[ ${#BASH_SOURCE[@]} -gt 0 ]]; then
    script_source="${BASH_SOURCE[0]}"
  fi

  # Case 1: Already running inside a cloned/extracted StreamWeave repo (no explicit override)
  if [[ -z "$explicit_dir" && -n "$script_source" && -f "$script_source" ]]; then
    local candidate_root
    candidate_root="$(cd "$(dirname "$script_source")/.." 2>/dev/null && pwd || true)"
    if is_valid_project_dir "$candidate_root"; then
      ROOT_DIR="$candidate_root"
      return
    fi
  fi

  # Case 2: Running from outside the repo or via `curl | bash`; check if PWD is already the repo
  if [[ -z "$explicit_dir" ]] && is_valid_project_dir "$PWD"; then
    ROOT_DIR="$PWD"
    info "检测到当前目录已是 StreamWeave 项目目录: ${ROOT_DIR}"
    return
  fi

  # Case 3: Automatically create/use target directory and fetch source if missing
  local target_dir
  target_dir="$(resolve_target_path "${explicit_dir:-$PWD/StreamWeave}")"

  if is_valid_project_dir "$target_dir"; then
    ok "检测到已有 StreamWeave 项目目录: ${target_dir}（将保留现有配置与数据）"
  else
    if [[ ! -d "$target_dir" ]]; then
      info "未检测到项目目录，正在自动创建: ${target_dir}"
      mkdir -p "$target_dir"
      ok "已创建目录: ${target_dir}"
    elif ! is_dir_empty "$target_dir"; then
      err "目标目录已存在且非空，但不是有效的 StreamWeave 项目目录: ${target_dir}"
      err "为避免覆盖你的现有文件，请使用 --dir 指定一个空目录或新目录。"
      exit 1
    fi
    fetch_project_source "$target_dir"
  fi

  ROOT_DIR="$target_dir"

  if [[ "$BOOTSTRAP_ONLY" -eq 1 ]]; then
    ok "源码目录已准备就绪: ${ROOT_DIR}"
    info "下一步可执行: cd \"${ROOT_DIR}\" && ./scripts/install.sh"
    exit 0
  fi

  # If launched via pipe (`curl | bash`) or external script, re-exec the local installer
  # attached to /dev/tty so interactive prompts and QR login work cleanly.
  if [[ "${_STREAMWEAVE_BOOTSTRAPPED:-0}" != "1" && -f "$ROOT_DIR/scripts/install.sh" ]]; then
    local self_real="" target_real=""
    if [[ -n "$script_source" && -f "$script_source" ]]; then
      self_real="$(cd "$(dirname "$script_source")" && pwd)/$(basename "$script_source")"
    fi
    target_real="${ROOT_DIR}/scripts/install.sh"

    if [[ "$self_real" != "$target_real" ]]; then
      info "正在进入 ${ROOT_DIR} 并启动安装向导..."
      local forward_args=(--dir "$ROOT_DIR")
      [[ -n "$CLI_BRANCH" ]] && forward_args+=(--branch "$CLI_BRANCH")
      [[ -n "$CLI_MODE" ]] && forward_args+=(--mode "$CLI_MODE")
      [[ -n "$CLI_TAG" ]] && forward_args+=(--tag "$CLI_TAG")
      [[ "$CLI_NO_UPDATER" -eq 1 ]] && forward_args+=(--no-updater)
      if [[ ! -t 0 ]] && has_tty; then
        exec env _STREAMWEAVE_BOOTSTRAPPED=1 STREAMWEAVE_DIR="$ROOT_DIR" \
          bash "$target_real" "${forward_args[@]}" </dev/tty
      else
        exec env _STREAMWEAVE_BOOTSTRAPPED=1 STREAMWEAVE_DIR="$ROOT_DIR" \
          bash "$target_real" "${forward_args[@]}"
      fi
    fi
  fi
}

# --- Prompt helpers ---
prompt_yes_no() {
  local question="$1"
  local default="${2:-Y}"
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

prompt_value() {
  local question="$1"
  local default="$2"
  local answer=""
  if [[ -t 0 ]]; then
    read -r -p "$question [默认: $default]: " answer || true
  elif has_tty; then
    read -r -p "$question [默认: $default]: " answer </dev/tty || true
  fi
  echo "${answer:-$default}"
}

normalize_api_base() {
  local raw="$1"
  raw="${raw#"${raw%%[![:space:]]*}"}"
  raw="${raw%"${raw##*[![:space:]]}"}"
  if [[ -z "$raw" ]]; then
    echo ""
    return
  fi
  if [[ "$raw" != http://* && "$raw" != https://* ]]; then
    if [[ "$raw" == *:* ]]; then
      raw="http://${raw}"
    else
      raw="http://${raw}:8080"
    fi
  fi
  while [[ "$raw" == */ ]]; do
    raw="${raw%/}"
  done
  echo "$raw"
}

prompt_optional() {
  local question="$1"
  local answer=""
  if [[ -t 0 ]]; then
    read -r -p "$question: " answer || true
  elif has_tty; then
    read -r -p "$question: " answer </dev/tty || true
  fi
  echo "$answer"
}

# --- Checks ---
install_docker_linux() {
  local tmp_script
  tmp_script="$(mktemp -t get-docker.XXXXXX.sh 2>/dev/null || mktemp)"
  info "正在下载 Docker 官方安装脚本 (https://get.docker.com)..."
  if ! download_file "https://get.docker.com" "$tmp_script"; then
    rm -f "$tmp_script"
    err "Docker 安装脚本下载失败，请手动参考 https://docs.docker.com/get-docker/ 安装。"
    exit 1
  fi
  if [[ "$(id -u)" -eq 0 ]]; then
    sh "$tmp_script"
  elif command -v sudo >/dev/null 2>&1; then
    sudo sh "$tmp_script"
  else
    rm -f "$tmp_script"
    err "需要 root 或 sudo 权限才能自动安装 Docker。"
    exit 1
  fi
  rm -f "$tmp_script"

  if [[ "$(id -u)" -ne 0 ]] && command -v sudo >/dev/null 2>&1; then
    sudo usermod -aG docker "$USER" >/dev/null 2>&1 || true
    sudo systemctl enable --now docker >/dev/null 2>&1 || true
  fi
  ok "Docker 安装完成。"
}

detect_docker() {
  if ! command -v docker >/dev/null 2>&1; then
    warn "未检测到 Docker。"
    if [[ "$(uname -s)" == "Linux" ]] && ( [[ -t 0 ]] || has_tty ); then
      if prompt_yes_no "是否立即使用官方脚本自动安装 Docker？（需要 sudo 权限）" "Y"; then
        install_docker_linux
      else
        err "请先安装 Docker 后重新运行: cd \"${ROOT_DIR}\" && ./scripts/install.sh"
        exit 1
      fi
    else
      err "未检测到 Docker，请先安装 Docker（https://docs.docker.com/get-docker/）。"
      exit 1
    fi
  fi

  if docker info >/dev/null 2>&1; then
    DOCKER_CMD=(docker)
  elif command -v sudo >/dev/null 2>&1 && sudo -n docker info >/dev/null 2>&1; then
    DOCKER_CMD=(sudo docker)
    warn "当前用户暂无直接访问 Docker 的权限，本次将通过 sudo 执行 Docker 命令。"
  elif command -v sudo >/dev/null 2>&1 && ( [[ -t 0 ]] || has_tty ); then
    warn "当前用户无法直接连接 Docker 守护进程（常见于新安装 Docker 尚未重新登录生效 docker 组）。"
    if prompt_yes_no "是否临时使用 sudo 执行 Docker 命令继续安装？" "Y"; then
      if sudo docker info >/dev/null 2>&1; then
        DOCKER_CMD=(sudo docker)
      else
        err "即使使用 sudo 也无法连接 Docker 守护进程，请确认 Docker 服务已启动（sudo systemctl start docker）。"
        exit 1
      fi
    else
      err "请执行 'sudo usermod -aG docker \"\$USER\" && newgrp docker' 后重试。"
      exit 1
    fi
  else
    err "无法连接 Docker 守护进程，请确认 Docker 已启动且当前用户有权限执行 docker。"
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
    err "未检测到 docker compose 或 docker-compose，请安装 docker-compose-plugin 后重试。"
    exit 1
  fi
  ok "检测到容器引擎: $("${DOCKER_CMD[@]}" --version | head -n 1) | Compose: ${COMPOSE_CMD[*]}"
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

ensure_data_dirs() {
  mkdir -p \
    "$ROOT_DIR/data/media-library" \
    "$ROOT_DIR/data/mock-quark-cache" \
    "$ROOT_DIR/data/logs"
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
    local pg_pass openlist_pass webdav_pass
    pg_pass="$(rand_hex 16)"
    openlist_pass="$(rand_hex 12)"
    webdav_pass="$(rand_hex 12)"
    upsert_env SECRET_KEY "$(rand_hex 32)"
    upsert_env ENCRYPTION_KEY "$(rand_fernet_key)"
    upsert_env ADMIN_PASSWORD "admin"
    upsert_env PLAY_TOKEN "$(rand_hex 24)"
    upsert_env POSTGRES_PASSWORD "$pg_pass"
    upsert_env DATABASE_URL "postgresql+asyncpg://streamweave:${pg_pass}@postgres:5432/streamweave"
    upsert_env DATABASE_URL_SYNC "postgresql://streamweave:${pg_pass}@postgres:5432/streamweave"
    upsert_env OPENLIST_PASSWORD "$openlist_pass"
    upsert_env OPENLIST_WEBDAV_PASSWORD "$webdav_pass"
    upsert_env UPDATER_SECRET "$(rand_hex 32)"
  fi
  chmod 600 "$ENV_FILE"
  ok "已生成 .env 并设置 600 权限。"
}

prompt_install_mode() {
  local existing_mode="$1"
  local default_choice="1"
  if [[ "$existing_mode" == "source" ]]; then
    default_choice="2"
  fi
  echo "1) 选择安装与构建方式：" >&2
  echo "   [1] GitHub 预构建镜像极速安装（推荐：免本地编译，约 1~2 分钟启动，支持后台一键更新）" >&2
  echo "   [2] 本地源码构建安装（适合开发者或自行修改代码）" >&2
  local answer=""
  if [[ -t 0 ]]; then
    read -r -p "   请输入序号 [1/2，默认: ${default_choice}]: " answer || true
  elif has_tty; then
    read -r -p "   请输入序号 [1/2，默认: ${default_choice}]: " answer </dev/tty || true
  fi
  answer="${answer:-$default_choice}"
  case "$answer" in
    2|source|local) echo "source" ;;
    *) echo "prebuilt" ;;
  esac
}

main() {
  parse_args "$@"

  echo "============================================================"
  echo "   StreamWeave 一键交互安装向导 (GPL-3.0)"
  echo "============================================================"
  echo ""

  prepare_project_dir
  ENV_FILE="$ROOT_DIR/.env"
  EXAMPLE_FILE="$ROOT_DIR/.env.example"
  cd "$ROOT_DIR"

  if [[ "$BOOTSTRAP_ONLY" -eq 1 ]]; then
    ok "项目目录已准备就绪: ${ROOT_DIR}"
    exit 0
  fi

  detect_docker
  ensure_data_dirs
  bootstrap_env

  local detected_ip current_api_base current_web_port api_base_input api_base web_port
  detected_ip="$(detect_host_ip)"
  current_api_base="$(get_env PUBLIC_API_BASE)"
  if [[ -z "$current_api_base" || "$current_api_base" == "http://localhost:8080" ]]; then
    current_api_base="http://${detected_ip}:8080"
  fi
  current_web_port="$(get_env WEB_PORT)"
  [[ -z "$current_web_port" ]] && current_web_port="3001"

  local existing_mode existing_tag install_mode image_tag image_registry enable_updater
  existing_mode="$(get_env STREAMWEAVE_INSTALL_MODE)"
  existing_tag="$(get_env STREAMWEAVE_IMAGE_TAG)"
  image_registry="$(get_env STREAMWEAVE_IMAGE_REGISTRY)"
  [[ -z "$image_registry" ]] && image_registry="$DEFAULT_IMAGE_REGISTRY"

  echo ""
  info "接下来进行几项基础配置（不懂或无需修改时，直接按回车使用默认值即可）："
  echo ""

  if [[ -n "$CLI_MODE" ]]; then
    install_mode="$CLI_MODE"
    info "1) 安装方式（参数指定）: ${install_mode}"
  else
    install_mode="$(prompt_install_mode "$existing_mode")"
  fi

  if [[ "$install_mode" == "prebuilt" && ! -f "$ROOT_DIR/docker-compose.prebuilt.yml" ]]; then
    warn "当前目录缺少 docker-compose.prebuilt.yml，自动回退为本地源码构建。"
    install_mode="source"
  fi

  image_tag="${CLI_TAG:-${existing_tag:-latest}}"
  enable_updater="no"
  if [[ "$CLI_NO_UPDATER" -eq 0 && -f "$ROOT_DIR/docker-compose.updater.yml" ]]; then
    if [[ "$install_mode" == "prebuilt" ]]; then
      if prompt_yes_no "   └─ 是否启用 Web 后台「一键在线更新」服务？（推荐开启，独立内网隔离容器）" "Y"; then
        enable_updater="yes"
      fi
    elif [[ -d "$ROOT_DIR/.git" ]]; then
      if prompt_yes_no "   └─ 是否启用 Web 后台「一键在线更新」服务？（基于 Git 拉取并本地重编）" "Y"; then
        enable_updater="yes"
      fi
    fi
  fi

  api_base_input="$(prompt_value "2) 设置 Emby / 播放器访问的 API 地址（可只填 IP，默认回车即可）" "$current_api_base")"
  api_base="$(normalize_api_base "$api_base_input")"
  if [[ "$api_base" != "$api_base_input" && -n "$api_base" ]]; then
    info "   └─ 已自动补全为完整地址: $api_base"
  fi

  web_port="$(prompt_value "3) 设置 Web 管理后台端口（默认回车即可）" "$current_web_port")"
  [[ -z "$web_port" ]] && web_port="3001"

  local install_emby="no"
  local enable_emby_proxy="no"
  local enable_hwaccel="no"

  if prompt_yes_no "4) 是否一并安装内置 Emby 媒体服务器？（已有外部 Emby 可选 N，默认回车安装）" "Y"; then
    install_emby="yes"
    if prompt_yes_no "   ├─ 是否开启 Emby 播放记录去重反代？（推荐开启，避免客户端出现重复记录）" "Y"; then
      enable_emby_proxy="yes"
    fi
    if [[ -d /dev/dri ]]; then
      if prompt_yes_no "   └─ 检测到宿主机显卡 (/dev/dri)，是否开启硬件转码？" "Y"; then
        enable_hwaccel="yes"
      fi
    else
      info "   └─ 未检测到 /dev/dri，自动跳过硬件转码挂载（兼容无核显/VPS/Mac）。"
    fi
  fi

  local quark_mode
  if prompt_yes_no "5) 是否连接真实夸克网盘？（默认回车接入；选 N 仅进入演示沙盒模式）" "Y"; then
    quark_mode="direct"
  else
    quark_mode="mock"
  fi

  local current_tmdb=""
  local tmdb_input=""
  current_tmdb="$(get_env TMDB_API_KEY)"
  if [[ -z "$current_tmdb" ]]; then
    tmdb_input="$(prompt_optional "6) 可选：填写 TMDB API Key（直接回车跳过，稍后可在 Web 后台填写）")"
  fi

  # 高级用法：仅在通过环境变量显式指定时才执行本地/直链快照导入，常规安装直接走启动后的夸克扫码预置包引导
  local snapshot_source="${STREAMWEAVE_SNAPSHOT_FILE:-${STREAMWEAVE_SNAPSHOT_URL:-}}"

  # Ensure UPDATER_SECRET exists when upgrading an older .env
  local existing_updater_secret
  existing_updater_secret="$(get_env UPDATER_SECRET)"
  if [[ -z "$existing_updater_secret" ]]; then
    upsert_env UPDATER_SECRET "$(rand_hex 32)"
  fi

  # --- Persist configuration into .env ---
  upsert_env PUBLIC_API_BASE "$api_base"
  upsert_env WEB_PORT "$web_port"
  upsert_env PLAYBACK_MODE "proxy"
  upsert_env QUARK_ADAPTER_MODE "$quark_mode"
  upsert_env STREAMWEAVE_INSTALL_MODE "$install_mode"
  upsert_env STREAMWEAVE_IMAGE_REGISTRY "$image_registry"
  upsert_env STREAMWEAVE_IMAGE_TAG "$image_tag"
  upsert_env STREAMWEAVE_GITHUB_REPO "$DEFAULT_GITHUB_REPO"
  upsert_env STREAMWEAVE_HOST_DIR "$ROOT_DIR"
  [[ -n "$tmdb_input" ]] && upsert_env TMDB_API_KEY "$tmdb_input"

  local compose_files="docker-compose.yml"
  if [[ "$install_mode" == "prebuilt" ]]; then
    compose_files="${compose_files}:docker-compose.prebuilt.yml"
    upsert_env STREAMWEAVE_API_IMAGE "${image_registry}/streamweave-api:${image_tag}"
    upsert_env STREAMWEAVE_UPDATER_IMAGE "${image_registry}/streamweave-updater:${image_tag}"
  else
    upsert_env STREAMWEAVE_API_IMAGE ""
    upsert_env STREAMWEAVE_UPDATER_IMAGE ""
  fi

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

  if [[ "$enable_updater" == "yes" ]]; then
    upsert_env UPDATER_ENABLED "true"
    compose_files="${compose_files}:docker-compose.updater.yml"
  else
    upsert_env UPDATER_ENABLED "false"
  fi

  upsert_env COMPOSE_FILE "$compose_files"
  chmod 600 "$ENV_FILE"

  echo ""
  info "配置摘要："
  echo "  - 项目目录           : $ROOT_DIR"
  if [[ "$install_mode" == "prebuilt" ]]; then
    echo "  - 安装方式           : GitHub 预构建镜像（${image_registry}/streamweave-*:${image_tag}）"
  else
    echo "  - 安装方式           : 本地源码构建"
  fi
  echo "  - 后台一键在线更新   : $enable_updater"
  echo "  - COMPOSE_FILE       : $compose_files"
  echo "  - 内置 Emby          : $install_emby"
  echo "  - Emby 去重反代      : $enable_emby_proxy"
  echo "  - 硬件转码 (/dev/dri): $enable_hwaccel"
  echo "  - 夸克模式           : $quark_mode"
  if [[ "$quark_mode" == "direct" && -z "$snapshot_source" ]]; then
    echo "  - 预置数据引导       : 容器启动就绪后，将直接在当前终端弹出夸克扫码并下载导入"
  fi
  echo ""

  if ! prompt_yes_no "确认开始启动 StreamWeave 服务？" "Y"; then
    if [[ "$install_mode" == "prebuilt" ]]; then
      warn "已保存配置到 .env，未启动容器。你可以随时运行 'cd \"${ROOT_DIR}\" && ${COMPOSE_CMD[*]} pull && ${COMPOSE_CMD[*]} up -d --no-build' 启动。"
    else
      warn "已保存配置到 .env，未启动容器。你可以随时运行 'cd \"${ROOT_DIR}\" && ${COMPOSE_CMD[*]} up -d --build' 启动。"
    fi
    exit 0
  fi

  # shellcheck disable=SC1090
  set -a && source "$ENV_FILE" && set +a

  if [[ "$install_mode" == "prebuilt" ]]; then
    info "正在从 GitHub Container Registry 拉取预构建多架构镜像（标签: ${image_tag}）..."
    if "${COMPOSE_CMD[@]}" pull; then
      ok "预构建镜像拉取完成，正在启动服务..."
      "${COMPOSE_CMD[@]}" up -d --no-build
    else
      warn "预构建镜像拉取失败（可能原因：仓库尚未公开 GHCR 镜像包、GitHub Actions 正在构建中或当前网络访问 ghcr.io 受限）。"
      if ( [[ -t 0 ]] || has_tty ) && prompt_yes_no "是否立即切换为「本地源码构建」继续完成安装？" "Y"; then
        install_mode="source"
        ensure_full_source_for_build
        upsert_env STREAMWEAVE_INSTALL_MODE "source"
        upsert_env STREAMWEAVE_API_IMAGE ""
        upsert_env STREAMWEAVE_UPDATER_IMAGE ""
        compose_files="${compose_files//:docker-compose.prebuilt.yml/}"
        upsert_env COMPOSE_FILE "$compose_files"
        chmod 600 "$ENV_FILE"
        # shellcheck disable=SC1090
        set -a && source "$ENV_FILE" && set +a
        info "已切换为本地源码构建模式，正在构建并启动服务（首次构建可能需要几分钟）..."
        "${COMPOSE_CMD[@]}" up -d --build
      else
        err "安装已中止。待镜像就绪后可重新运行 ./scripts/install.sh 或使用 --mode source 本地构建。"
        exit 1
      fi
    fi
  else
    ensure_full_source_for_build
    info "正在本地构建镜像并启动 StreamWeave 服务（首次构建可能需要几分钟）..."
    "${COMPOSE_CMD[@]}" up -d --build
  fi

  info "等待 API 服务就绪..."
  local ready=0
  for _ in $(seq 1 30); do
    if http_get_ok "http://127.0.0.1:8080/health"; then
      ready=1
      break
    fi
    sleep 2
  done

  local emby_auto_status="skipped"
  if [[ "$ready" -eq 1 && "$install_emby" == "yes" ]]; then
    info "正在自动初始化内置 Emby 并获取专属 API Key（默认管理员：admin / admin）..."
    if "${DOCKER_CMD[@]}" exec sw-api python -m scripts.emby_bootstrap_cli auto --wait-seconds 60 --ensure-libraries; then
      emby_auto_status="ok"
    else
      emby_auto_status="failed"
      warn "内置 Emby 自动初始化或获取 API Key 未完成（可能已修改过默认密码或服务仍在启动），稍后可在 Web 管理后台「系统设置 → Emby 服务」一键用账号密码获取 API Key。"
    fi
  fi

  if [[ "$ready" -eq 1 && -n "$snapshot_source" ]]; then
    info "准备导入脱敏目录快照..."
    mkdir -p "$ROOT_DIR/data/logs/snapshots"
    local tmp_snap="$ROOT_DIR/data/logs/snapshots/_install_import.swsnap.gz"
    local snap_ready=0
    if [[ "$snapshot_source" =~ ^https?:// ]]; then
      if download_file "$snapshot_source" "$tmp_snap"; then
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
      if "${DOCKER_CMD[@]}" exec sw-api python -m scripts.catalog_snapshot audit --no-env-secrets /data/logs/snapshots/_install_import.swsnap.gz >/dev/null; then
        info "安全审计通过，正在合并目录并生成 STRM/NFO（大包可能需要 1~3 分钟）..."
        if "${DOCKER_CMD[@]}" exec sw-api python -m scripts.catalog_snapshot import --publish /data/logs/snapshots/_install_import.swsnap.gz; then
          ok "目录快照已成功导入并重建 STRM/NFO！"
        else
          warn "目录快照导入过程发生异常，可稍后在 Web 后台重新导入。"
        fi
      else
        warn "快照未通过安全与结构审计，已拒绝导入。"
      fi
    fi
    rm -f "$tmp_snap"
  elif [[ "$ready" -eq 1 && "$quark_mode" == "direct" && -t 0 && -t 1 ]]; then
    echo ""
    if prompt_yes_no "是否现在通过夸克 App 扫码登录并快速导入预置影视数据包（省去全网刮削耗时与流量）？" "Y"; then
      if ! "${DOCKER_CMD[@]}" exec -it sw-api python -m scripts.seed_bootstrap_cli interactive; then
        warn "终端种子数据初始化未完成，你可随时在 Web 管理后台首页或「系统设置 → 目录快照」继续。"
      fi
    else
      info "已跳过终端导入，打开 Web 管理后台首次开箱向导同样支持扫码登录与一键导入。"
    fi
  fi

  echo ""
  echo "============================================================"
  if [[ "$ready" -eq 1 ]]; then
    ok "StreamWeave 安装并启动成功！"
  else
    warn "容器已启动，但 API 仍在初始化中，请稍候查看 '${DOCKER_CMD[*]} logs sw-api'。"
  fi
  echo "============================================================"
  echo "  项目目录     : ${ROOT_DIR}"
  echo "  安装方式     : ${install_mode}$([[ "$install_mode" == "prebuilt" ]] && echo " (${image_tag})" || true)"
  echo "  Web 管理后台 : http://${detected_ip}:${web_port}"
  echo "  API / 文档   : http://${detected_ip}:8080/docs"
  if [[ "$install_emby" == "yes" ]]; then
    echo "  Emby 入口    : http://${detected_ip}:8096"
    if [[ "$emby_auto_status" == "ok" ]]; then
      echo "  Emby 对接    : 已自动初始化、加密写入专属 API Key 并配置好标准媒体库"
      echo "  Emby 默认账号: admin / admin（首次登录 Emby 后建议尽快修改密码）"
    elif [[ "$emby_auto_status" == "failed" ]]; then
      echo "  Emby 对接    : 待配置（可在 Web 后台「系统设置 → Emby 服务」输入 Emby 账号密码一键获取 API Key）"
    fi
  fi
  echo "  OpenList     : http://${detected_ip}:5244"
  if [[ "$enable_updater" == "yes" ]]; then
    echo "  在线更新     : 已启用（可在 Web 后台「系统设置 → 系统更新」一键升级）"
  fi
  echo ""
  local final_admin_user final_admin_pass
  final_admin_user="$(get_env ADMIN_USERNAME)"
  [[ -z "$final_admin_user" ]] && final_admin_user="admin"
  final_admin_pass="$(get_env ADMIN_PASSWORD)"
  echo "  初始管理员   : ${final_admin_user}"
  if [[ "$final_admin_pass" == "admin" ]]; then
    echo "  初始密码     : admin（首次登录后建议在 Web 后台「系统设置」修改密码）"
  else
    echo "  初始密码     : 查看 ${ENV_FILE} 中的 ADMIN_PASSWORD（切勿泄露 .env）"
  fi
  echo ""
  echo "常用运维命令（先 cd \"${ROOT_DIR}\"）："
  echo "  查看状态     : ${COMPOSE_CMD[*]} ps"
  echo "  在线更新     : ./scripts/update.sh"
  echo "  启停去重反代 : ./scripts/toggle-emby-proxy.sh {on|off|status}"
  echo "  停止服务     : ${COMPOSE_CMD[*]} down"
  echo "  一键卸载     : ./scripts/uninstall.sh"
  echo "============================================================"
}

main "$@"
