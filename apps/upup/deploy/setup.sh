#!/usr/bin/env bash
# apps/upup/deploy/setup.sh —— 在干净 Linux 上准备 upup 运行环境
# P2 安全窗口：本脚本只做本地/内网准备，不要据此把服务暴露到公网。
set -euo pipefail

APP_DIR="${1:-/opt/upup}"
DATA_DIR="${2:-/var/lib/upup}"
PYTHON="${PYTHON:-python3}"

# 脚本在源仓里位于 apps/upup/deploy，由此反推仓库根；已部署时用第三个参数显式指定。
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# 源仓布局 apps/upup/deploy → 上三级是仓库根；已部署时该路径不存在，用第三个参数显式指定。
if cd "$SCRIPT_DIR/../../.." 2>/dev/null; then
  DEFAULT_SOURCE_ROOT="$(pwd)"
else
  DEFAULT_SOURCE_ROOT=""
fi
SOURCE_ROOT="${3:-$DEFAULT_SOURCE_ROOT}"
# wiki 的 PROJECTS_ROOT 目录：放语料 docs/wiki/projects 与脚本 scripts/wiki
PROJECTS_DIR="${UPUP_PROJECTS_ROOT_DIR:-$APP_DIR/wiki-projects}"

echo "== 准备目录 =="
mkdir -p "$DATA_DIR" "$APP_DIR" "$PROJECTS_DIR"

echo "== 创建运行用户 upup（若不存在）=="
id -u upup >/dev/null 2>&1 || useradd --system --home "$APP_DIR" --shell /usr/sbin/nologin upup

echo "== 安装 wiki 子进程依赖（venv）=="
cd "$APP_DIR"
if ! "$PYTHON" -m venv wiki/.venv; then
  echo "错误：无法创建 Python venv。Debian/Ubuntu 请先安装 python3-venv 与 python3-pip：" >&2
  echo "  sudo apt-get install -y python3-venv python3-pip" >&2
  exit 1
fi
if ! wiki/.venv/bin/pip install -r wiki/requirements.txt; then
  echo "错误：wiki 依赖安装失败，请检查 wiki/requirements.txt 与网络。" >&2
  exit 1
fi

echo "== 布置 wiki 语料与脚本 =="
# config.py 的 PROJECTS_ROOT 默认为 APP_ROOT.parent.parent.parent，部署到 /opt/upup 后会指到根目录，
# 因此显式写入 UPUP_PROJECTS_ROOT / UPUP_WIKI_CORPUS，避免语料与门禁脚本失效。
if [[ -z "$SOURCE_ROOT" ]]; then
  echo "警告：无法确定源仓根目录；请在第三个参数显式指定仓库根，语料/脚本需手动放到 $PROJECTS_DIR"
else
  mkdir -p "$PROJECTS_DIR/docs/wiki" "$PROJECTS_DIR/scripts"
  if [[ -d "$SOURCE_ROOT/docs/wiki/projects" ]]; then
    cp -a "$SOURCE_ROOT/docs/wiki/projects" "$PROJECTS_DIR/docs/wiki/"
    echo "  已复制语料：$SOURCE_ROOT/docs/wiki/projects"
  else
    echo "  警告：源仓 $SOURCE_ROOT 下未找到 docs/wiki/projects，请手动放到 $PROJECTS_DIR/docs/wiki/projects"
  fi
  if [[ -d "$SOURCE_ROOT/scripts/wiki" ]]; then
    cp -a "$SOURCE_ROOT/scripts/wiki" "$PROJECTS_DIR/scripts/"
    echo "  已复制脚本：$SOURCE_ROOT/scripts/wiki"
  else
    echo "  警告：源仓 $SOURCE_ROOT 下未找到 scripts/wiki，请手动放到 $PROJECTS_DIR/scripts/wiki"
  fi
fi

echo "== 授权 =="
chown -R upup:upup "$APP_DIR" "$DATA_DIR" "$PROJECTS_DIR"

echo "== 生成 /etc/upup.env =="
umask 077
# 重跑时复用已有 secret，避免服务重启后鉴权材料失效（P3 预留）。
SECRET=""
if [[ -f /etc/upup.env ]]; then
  SECRET="$(sed -n 's/^UPUP_SESSION_SECRET=//p' /etc/upup.env | head -n 1 || true)"
fi
if [[ -z "$SECRET" ]]; then
  SECRET="$(openssl rand -hex 32)"
fi
printf 'HOST=127.0.0.1\nPORT=5173\nUPUP_DATA_DIR=%s\nUPUP_WIKI_PYTHON=%s/wiki/.venv/bin/python\nUPUP_PROJECTS_ROOT=%s\nUPUP_WIKI_CORPUS=%s/docs/wiki/projects\nUPUP_SESSION_SECRET=%s\n' \
  "$DATA_DIR" "$APP_DIR" "$PROJECTS_DIR" "$PROJECTS_DIR" "$SECRET" > /etc/upup.env
chmod 600 /etc/upup.env
echo "已生成 /etc/upup.env（权限 600）；请在 TLS 就绪且 P3 鉴权完成后再对外开放"
echo "下一步：确认 command -v node 与 upup.service 的 ExecStart=/usr/bin/node 一致"
