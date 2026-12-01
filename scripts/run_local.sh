#!/usr/bin/env bash
# 本地直接启动（不走 Docker）。建议先建虚拟环境并安装依赖：
#   python3 -m venv .venv && . .venv/bin/activate
#   pip install -r requirements.txt
# 然后：bash scripts/run_local.sh
set -euo pipefail
cd "$(dirname "$0")/.."
export GSB_DATA_DIR="${GSB_DATA_DIR:-$PWD/data}"
export GSB_PORT="${GSB_PORT:-8000}"
exec python -m app.web
