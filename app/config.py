"""运行路径与默认参数。

所有可写数据（SQLite、上传的试算 CSV、会话密钥）默认放在仓库根的 data/ 下，
容器中通过 GSB_DATA_DIR=/app/data 指向挂载卷。
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = BASE_DIR / "data"
DEFAULT_DEMO_CSV = BASE_DIR / "demo" / "刷卡样例.csv"
# 换卡去重专项样例：配套的小份刷卡流水与换卡单台账
DEFAULT_DEMO_CHANGE_CSV = BASE_DIR / "demo" / "换卡刷卡样例.csv"
DEFAULT_DEMO_CHANGE_ORDERS = BASE_DIR / "demo" / "换卡样例.csv"

DEFAULT_CAP = 200
DEFAULT_FREQUENCIES: dict[str, float] = {
    "day": 100.0,        # 按日
    "station": 60.0,     # 按站
    "day_station": 40.0,  # 按日分站
    "full": 10.0,        # 查全量
}
MAX_UPLOAD_MB = int(os.environ.get("GSB_MAX_UPLOAD_MB", "100"))


@dataclass(frozen=True)
class Paths:
    data_dir: Path
    upload_dir: Path
    db_path: Path
    secret_file: Path
    demo_csv: Path
    demo_change_csv: Path
    demo_change_orders_csv: Path


def resolve_paths(data_dir: str | Path | None = None,
                  demo_csv: str | Path | None = None,
                  demo_change_csv: str | Path | None = None,
                  demo_change_orders_csv: str | Path | None = None) -> Paths:
    dd = Path(data_dir) if data_dir else Path(
        os.environ.get("GSB_DATA_DIR", str(DEFAULT_DATA_DIR)))
    dc = Path(demo_csv) if demo_csv else Path(
        os.environ.get("GSB_DEMO_CSV", str(DEFAULT_DEMO_CSV)))
    dcc = Path(demo_change_csv) if demo_change_csv else Path(
        os.environ.get("GSB_DEMO_CHANGE_CSV", str(DEFAULT_DEMO_CHANGE_CSV)))
    dco = Path(demo_change_orders_csv) if demo_change_orders_csv else Path(
        os.environ.get("GSB_DEMO_CHANGE_ORDERS", str(DEFAULT_DEMO_CHANGE_ORDERS)))
    return Paths(
        data_dir=dd,
        upload_dir=dd / "uploads",
        db_path=dd / "gsb.db",
        secret_file=dd / ".secret_key",
        demo_csv=dc,
        demo_change_csv=dcc,
        demo_change_orders_csv=dco,
    )


def load_secret_key(paths: Paths) -> str:
    """优先环境变量；否则在数据目录持久化一个随机密钥（多 worker/重启共用）。"""
    env_key = os.environ.get("GSB_SECRET_KEY")
    if env_key:
        return env_key
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    if paths.secret_file.exists():
        key = paths.secret_file.read_text(encoding="utf-8").strip()
        if key:
            return key
    key = secrets.token_hex(32)
    paths.secret_file.write_text(key, encoding="utf-8")
    try:
        paths.secret_file.chmod(0o600)
    except OSError:
        pass
    return key
