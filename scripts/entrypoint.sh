#!/usr/bin/env bash
# 容器入口：确保数据目录存在、单进程初始化 SQLite，然后执行 CMD（gunicorn / 其他命令）。
set -euo pipefail

DATA_DIR="${GSB_DATA_DIR:-/app/data}"
mkdir -p "$DATA_DIR/uploads"

# 单进程建库/迁移（CREATE TABLE IF NOT EXISTS，幂等），避免多 worker 并发初始化。
python - <<'PY'
from app.config import resolve_paths
from app.storage import init_db

paths = resolve_paths()
init_db(paths.db_path)
print(f"[entrypoint] SQLite ready: {paths.db_path}")
PY

exec "$@"
