"""SQLite 留存层。

- batches：每次试算/提交一个批次，保存参数、统计、优化方案 JSON 与状态；
- agg_groups：分组汇总（按日/按站/按日分站/全量），按 batch_id 隔离；
- card_counts：组内每张卡的刷卡次数，按 batch_id 隔离，供合并重去重；
- card_changes：换卡单（旧卡→新卡 + 含首尾生效区间 + active/revoked），按 batch_id 隔离；
- meta.active_batch_id：当前对外供数批次指针。

提交在单个事务内完成“写汇总行 + 批次置为 committed + 切换 active 指针”，
因此汇总与可查范围一起切换；任一步失败整体回滚，旧批次继续供数。
查询路径只读本库，不触碰上传 CSV。
"""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from . import csv_source, summarize

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    code            TEXT NOT NULL UNIQUE,
    name            TEXT,
    source_filename TEXT,
    stored_path     TEXT,
    status          TEXT NOT NULL CHECK (status IN ('trial','committed','failed')),
    cap             INTEGER NOT NULL,
    freq_json       TEXT NOT NULL,
    stats_json      TEXT NOT NULL,
    plan_json       TEXT,
    error           TEXT,
    created_at      TEXT NOT NULL,
    committed_at    TEXT
);

CREATE TABLE IF NOT EXISTS agg_groups (
    batch_id         INTEGER NOT NULL,
    granularity      TEXT NOT NULL,
    dim_date         TEXT NOT NULL DEFAULT '',
    dim_station      TEXT NOT NULL DEFAULT '',
    trips            INTEGER NOT NULL,
    distinct_cards   INTEGER NOT NULL,
    PRIMARY KEY (batch_id, granularity, dim_date, dim_station)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS card_counts (
    batch_id     INTEGER NOT NULL,
    granularity  TEXT NOT NULL,
    dim_date     TEXT NOT NULL DEFAULT '',
    dim_station  TEXT NOT NULL DEFAULT '',
    card         TEXT NOT NULL,
    cnt          INTEGER NOT NULL,
    PRIMARY KEY (batch_id, granularity, dim_date, dim_station, card)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_agg_batch ON agg_groups(batch_id, granularity);
CREATE INDEX IF NOT EXISTS idx_card_batch ON card_counts(batch_id, granularity);

-- 换卡单（补卡交接期 旧卡→新卡，按批次隔离）。
-- status='active' 为生效单据；撤销为软删除（revoked），保留留痕与计数重算依据。
-- 生效区间为闭区间 [start_date, end_date]（含首尾），按 YYYY-MM-DD 字典序比较。
CREATE TABLE IF NOT EXISTS card_changes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id    INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    old_card    TEXT NOT NULL,
    new_card    TEXT NOT NULL,
    start_date  TEXT NOT NULL,
    end_date    TEXT NOT NULL,
    status      TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','revoked')),
    created_at  TEXT NOT NULL,
    revoked_at  TEXT,
    created_by  TEXT
);

CREATE INDEX IF NOT EXISTS idx_card_changes_batch
    ON card_changes(batch_id, status, start_date, end_date);
"""


class StorageError(RuntimeError):
    pass


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S%z")


def connect(db_path: str | Path) -> sqlite3.Connection:
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


@contextmanager
def db_conn(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    conn = connect(db_path)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: str | Path) -> None:
    with db_conn(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass


def _batch_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    for json_col in ("freq_json", "stats_json", "plan_json"):
        raw = data.get(json_col)
        data[json_col.replace("_json", "")] = json.loads(raw) if raw else None
    # 便于模板使用的扁平字段
    data["frequencies"] = data.get("freq") or {}
    data["stats"] = data.get("stats") or {}
    data["plan"] = data.get("plan") or {}
    return data


def create_trial(db_path: str | Path, *, code: str, source_filename: str,
                 stored_path: str | Path, cap: int,
                 frequencies: dict[str, float], stats: dict[str, Any],
                 plan: dict[str, Any]) -> dict[str, Any]:
    with db_conn(db_path) as conn:
        cur = conn.execute(
            """INSERT INTO batches
               (code, name, source_filename, stored_path, status, cap,
                freq_json, stats_json, plan_json, created_at)
               VALUES (?, ?, ?, ?, 'trial', ?, ?, ?, ?, ?)""",
            (code, code, source_filename, str(stored_path), cap,
             json.dumps(frequencies, ensure_ascii=False),
             json.dumps(stats, ensure_ascii=False),
             json.dumps(plan, ensure_ascii=False), now_iso()),
        )
        batch_id = int(cur.lastrowid)
    batch = get_batch(db_path, batch_id)
    assert batch is not None
    return batch


def get_batch(db_path: str | Path, batch_id: int) -> dict[str, Any] | None:
    with db_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
    return _batch_to_dict(row)


def get_batch_by_code(db_path: str | Path, code: str) -> dict[str, Any] | None:
    with db_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM batches WHERE code=?", (code,)).fetchone()
    return _batch_to_dict(row)


def list_batches(db_path: str | Path, limit: int = 200) -> list[dict[str, Any]]:
    with db_conn(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM batches ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return [b for b in (_batch_to_dict(r) for r in rows) if b is not None]


def list_committed_batches(db_path: str | Path) -> list[dict[str, Any]]:
    return [b for b in list_batches(db_path) if b["status"] == "committed"]


def get_active_batch_id(db_path: str | Path) -> int | None:
    with db_conn(db_path) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key='active_batch_id'").fetchone()
    if row is None:
        return None
    try:
        return int(row["value"])
    except (TypeError, ValueError):
        return None


def get_active_batch(db_path: str | Path) -> dict[str, Any] | None:
    bid = get_active_batch_id(db_path)
    if bid is None:
        return None
    batch = get_batch(db_path, bid)
    if batch and batch["status"] == "committed":
        return batch
    return None


def mark_batch_failed(db_path: str | Path, batch_id: int, error: str) -> None:
    with db_conn(db_path) as conn:
        conn.execute(
            "UPDATE batches SET status='failed', error=? "
            "WHERE id=? AND status='trial'",
            (error[:2000], batch_id),
        )


def materialize_selected_rows(conn: sqlite3.Connection, batch_id: int,
                              selected: list[str],
                              bundle: summarize.Bundle) -> None:
    """把方案选中的产物行写入汇总表（在调用方事务内执行）。"""
    for key in selected:
        artifact = bundle.artifacts[key]
        spec = summarize.SPEC_BY_KEY[key]
        if spec["table"] == "agg_groups":
            conn.executemany(
                """INSERT INTO agg_groups
                   (batch_id, granularity, dim_date, dim_station, trips, distinct_cards)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(batch_id, *row) for row in artifact.rows],
            )
        elif spec["table"] == "card_counts":
            conn.executemany(
                """INSERT INTO card_counts
                   (batch_id, granularity, dim_date, dim_station, card, cnt)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                [(batch_id, *row) for row in artifact.rows],
            )
        else:  # pragma: no cover - 配置错误防护
            raise StorageError(f"未知汇总表：{spec['table']}")


def commit_batch(db_path: str | Path, batch_id: int) -> dict[str, Any]:
    """提交试算批次：重解析留存 CSV → 物化选中汇总 → 事务内切换 active 指针。

    失败时把试算批次标记为 failed 并抛出异常；active 指针与旧批次汇总不动。
    """
    batch = get_batch(db_path, batch_id)
    if batch is None:
        raise StorageError(f"批次 {batch_id} 不存在")
    if batch["status"] == "committed":
        return batch
    if batch["status"] != "trial":
        raise StorageError(f"批次 {batch['code']} 当前状态为 {batch['status']}，不能提交")

    stored_path = batch.get("stored_path")
    if not stored_path or not Path(stored_path).exists():
        err = f"试算源 CSV 已丢失（{stored_path}），无法物化汇总"
        mark_batch_failed(db_path, batch_id, err)
        raise StorageError(err)

    # 提交前重新解析源文件并重建候选，保证落库数据与试算方案同口径
    loaded = csv_source.load_swipe_csv(stored_path)
    bundle = summarize.build_bundle(loaded.rows)
    plan = batch.get("plan") or {}
    selected = list(plan.get("selected") or [])

    try:
        with db_conn(db_path) as conn:
            materialize_selected_rows(conn, batch_id, selected, bundle)
            conn.execute(
                "UPDATE batches SET status='committed', error=NULL, committed_at=? "
                "WHERE id=?",
                (now_iso(), batch_id),
            )
            # 汇总行写入、批次状态、可查范围指针三者在同一事务提交
            conn.execute(
                """INSERT INTO meta(key, value) VALUES ('active_batch_id', ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value""",
                (str(batch_id),),
            )
    except Exception as exc:
        mark_batch_failed(db_path, batch_id, f"提交失败：{exc}")
        raise StorageError(f"提交失败，当前供数批次未切换：{exc}") from exc

    committed = get_batch(db_path, batch_id)
    assert committed is not None
    return committed


# ---------------- 只读查询（网页/API 共用，只访问 SQLite） ----------------

def _rows_to_dicts(cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
    return [dict(r) for r in cursor.fetchall()]


def _execute_route(conn: sqlite3.Connection, batch_id: int, qid: str,
                   route: dict[str, str], date: str | None,
                   station: str | None) -> list[dict[str, Any]]:
    """按“请求查法 qid + 方案路由产物”生成只读聚合 SQL。

    分组汇总产物与查法一一对应，直接选留存行；卡次明细产物可能向上合并支撑
    多个更粗查法，此时按 qid 决定 GROUP BY 粒度并用 COUNT(DISTINCT card) 重去重。
    """
    artifact = route["artifact"]
    spec = summarize.SPEC_BY_KEY[artifact]
    table = str(spec["table"])
    gran = str(spec["granularity"])

    # ---------- 分组汇总直读 ----------
    if table == "agg_groups":
        if artifact == "agg_day":
            sql = ("SELECT dim_date AS date, '' AS station, trips, distinct_cards "
                   "FROM agg_groups WHERE batch_id=? AND granularity='day'")
            params: list[Any] = [batch_id]
            if date:
                sql += " AND dim_date=?"
                params.append(date)
            sql += " ORDER BY dim_date"
            return _rows_to_dicts(conn.execute(sql, params))

        if artifact == "agg_station":
            sql = ("SELECT '' AS date, dim_station AS station, trips, distinct_cards "
                   "FROM agg_groups WHERE batch_id=? AND granularity='station'")
            params = [batch_id]
            if station:
                sql += " AND dim_station=?"
                params.append(station)
            sql += " ORDER BY dim_station"
            return _rows_to_dicts(conn.execute(sql, params))

        if artifact == "agg_day_station":
            sql = ("SELECT dim_date AS date, dim_station AS station, trips, distinct_cards "
                   "FROM agg_groups WHERE batch_id=? AND granularity='day_station'")
            params = [batch_id]
            if date:
                sql += " AND dim_date=?"
                params.append(date)
            if station:
                sql += " AND dim_station=?"
                params.append(station)
            sql += " ORDER BY dim_date, dim_station"
            return _rows_to_dicts(conn.execute(sql, params))

        if artifact == "agg_full":
            sql = ("SELECT '' AS date, '' AS station, trips, distinct_cards "
                   "FROM agg_groups WHERE batch_id=? AND granularity='full'")
            return _rows_to_dicts(conn.execute(sql, [batch_id]))

        raise StorageError(f"未知分组汇总产物：{artifact}")

    # ---------- 组内卡次明细（合并 + 重新去重） ----------
    if table != "card_counts":  # pragma: no cover - 配置防护
        raise StorageError(f"未知汇总表：{table}")

    def card_query(group_cols: str, select_cols: str,
                   filters: list[tuple[str, Any]] | None = None,
                   order: str = "") -> list[dict[str, Any]]:
        sql = (f"SELECT {select_cols} FROM card_counts "
               f"WHERE batch_id=? AND granularity=?")
        params = [batch_id, gran]
        for clause, value in (filters or []):
            sql += f" AND {clause}=?"
            params.append(value)
        if group_cols:
            sql += f" GROUP BY {group_cols}"
        if order:
            sql += f" ORDER BY {order}"
        return _rows_to_dicts(conn.execute(sql, params))

    if qid == "day":
        # card_day 本身按日；card_day_station 需跨车站合并到日
        filters = [("dim_date", date)] if date else []
        if station and gran == "day_station":
            filters.append(("dim_station", station))
        return card_query(
            "dim_date",
            "dim_date AS date, '' AS station, SUM(cnt) AS trips, "
            "COUNT(DISTINCT card) AS distinct_cards",
            filters=filters, order="dim_date",
        )

    if qid == "station":
        # card_station 本身按站；card_day_station 需跨日期合并到站
        filters = [("dim_station", station)] if station else []
        if date and gran == "day_station":
            filters.append(("dim_date", date))
        return card_query(
            "dim_station",
            "'' AS date, dim_station AS station, SUM(cnt) AS trips, "
            "COUNT(DISTINCT card) AS distinct_cards",
            filters=filters, order="dim_station",
        )

    if qid == "day_station":
        if gran != "day_station":  # 路由优先级保证不会发生
            raise StorageError(f"产物 {artifact} 不支持按日分站查询")
        filters = []
        if date:
            filters.append(("dim_date", date))
        if station:
            filters.append(("dim_station", station))
        return card_query(
            "dim_date, dim_station",
            "dim_date AS date, dim_station AS station, SUM(cnt) AS trips, "
            "COUNT(DISTINCT card) AS distinct_cards",
            filters=filters, order="dim_date, dim_station",
        )

    if qid == "full":
        # 任意粒度的卡次明细都可全局合并：SUM(cnt) 得总人次，COUNT(DISTINCT card) 得全局去重
        return card_query(
            "",
            "'' AS date, '' AS station, SUM(cnt) AS trips, "
            "COUNT(DISTINCT card) AS distinct_cards",
        )

    raise StorageError(f"未知查法：{qid}")


def query_summary(db_path: str | Path, batch_id: int, qid: str,
                  date: str | None = None, station: str | None = None) -> dict[str, Any]:
    """按方案记录的路由查询某查法；未覆盖时返回 covered=False（供页面标明）。"""
    if qid not in summarize.QUERY_IDS:
        raise StorageError(f"未知查法：{qid}")
    batch = get_batch(db_path, batch_id)
    if batch is None:
        raise StorageError(f"批次 {batch_id} 不存在")

    public_batch = {
        "id": batch["id"],
        "code": batch["code"],
        "source_filename": batch["source_filename"],
        "status": batch["status"],
        "created_at": batch["created_at"],
        "committed_at": batch["committed_at"],
        "cap": batch["cap"],
        "frequencies": batch.get("frequencies") or {},
        "plan": batch.get("plan") or {},
    }
    if batch["status"] != "committed":
        return {
            "covered": False,
            "qid": qid,
            "reason": f"批次 {batch['code']} 尚未提交供数（状态：{batch['status']}）",
            "batch": public_batch,
            "rows": [],
            "route": None,
        }

    plan = batch.get("plan") or {}
    route = (plan.get("routes") or {}).get(qid)
    if not route:
        return {
            "covered": False,
            "qid": qid,
            "reason": "本批所选汇总组合未覆盖该查法",
            "batch": public_batch,
            "rows": [],
            "route": None,
        }

    with db_conn(db_path) as conn:
        rows = _execute_route(conn, batch_id, qid, route, date, station)
    for r in rows:
        r["trips"] = int(r["trips"])
        r["distinct_cards"] = int(r["distinct_cards"])

    return {
        "covered": True,
        "qid": qid,
        "route": route,
        "rows": rows,
        "batch": public_batch,
    }


def summary_row_counts(db_path: str | Path, batch_id: int) -> dict[str, int]:
    """统计某批次实际落库的汇总行数（按产物粒度标签）。"""
    with db_conn(db_path) as conn:
        agg = conn.execute(
            "SELECT granularity, COUNT(*) AS n FROM agg_groups WHERE batch_id=? GROUP BY granularity",
            (batch_id,),
        ).fetchall()
        card = conn.execute(
            "SELECT granularity, COUNT(*) AS n FROM card_counts WHERE batch_id=? GROUP BY granularity",
            (batch_id,),
        ).fetchall()
    return {f"agg_{r['granularity']}": r["n"] for r in agg} | {
        f"card_{r['granularity']}": r["n"] for r in card
    }
