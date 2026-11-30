#!/usr/bin/env bash
# apps/upup/deploy/setup.sh —— 在干净 Linux 上准备 upup 运行环境
# P2 安全窗口：本脚本只做本地/内网准备，不要据此把服务暴露到公网。
set -euo pipefail
APP_DIR="${1:-/opt/upup}"
DATA_DIR="${2:-/var/lib/upup}"
PYTHON="${PYTHON:-python3}"
mkdir -p "$DATA_DIR" "$APP_DIR"
cd "$APP_DIR"
# wiki 子进程依赖装在独立 venv；Node 通过 UPUP_WIKI_PYTHON 指向它
"$PYTHON" -m venv wiki/.venv
wiki/.venv/bin/pip install -r wiki/requirements.txt
printf 'HOST=127.0.0.1\nPORT=5173\nUPUP_DATA_DIR=%s\nUPUP_WIKI_PYTHON=%s/wiki/.venv/bin/python\nUPUP_SESSION_SECRET=%s\n' \
  "$DATA_DIR" "$APP_DIR" "$(openssl rand -hex 32)" > /etc/upup.env
echo "已生成 /etc/upup.env；请在 TLS 就绪且 P3 鉴权完成后再对外开放"
