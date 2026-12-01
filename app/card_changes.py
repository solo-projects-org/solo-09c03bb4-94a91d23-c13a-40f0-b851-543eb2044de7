"""换卡单（旧卡 → 新卡）登记/撤销与按日换卡链去重校正。

补卡交接期内旧卡与新卡都可能留下刷卡记录，本模块提供：

1. 换卡单台账 ``card_changes``：按**已发布（committed）批次**隔离，每张单含
   旧卡、新卡与生效起止日（``[start_date, end_date]``，**含首尾**，按日判定）。
2. 登记核对（``register_orders``）：只核对单据台账，**不扫描刷卡卡次**。
   把某一天生效的单据看成 ``旧卡 → 新卡`` 有向边，若当天出现
   - 同一新卡对应多个不同旧卡（同一卡有多个前卡）；
   - 同一旧卡指向多个不同新卡（同一卡有多个后卡）；
   - 有向换卡链成环（含旧卡=新卡自环）；
   则抛出 :class:`ChangeOrderError`，本次登记（含批量载入）整体回滚，原单据不变。
3. 查询日校正（``correct_day``）：用该日**同一份**生效单据构建并查集，
   把相连卡号计作同一人；各站与全日去重人数都来自这一个并查集快照。
   人次始终是 ``card_counts(granularity='day_station')`` 的 ``SUM(cnt)``，
   不因换卡合并改变。
4. 校正只使用 SQLite 中该批次留存的**当日分站卡次明细**；没有这类留存时
   返回 ``available=False`` 并由页面/API 提示“无法校正”，不回查 CSV、不用
   分组汇总替代。

登记/撤销都是短事务，不持有跨批次锁；核对一个批次的单据时，其他批次仍可改单、
客流照常查询。
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable

from . import csv_source, storage

#: 校正所依赖的卡次留存粒度（当日 × 分站 × 卡片）
DETAIL_GRANULARITY = "day_station"

DATE_LABELS = {
    "old_card": "旧卡",
    "new_card": "新卡",
    "start_date": "生效起",
    "end_date": "生效止",
}


class ChangeOrderError(RuntimeError):
    """换卡单登记/撤销/校正的业务校验错误，信息面向数据员展示。"""


# ---------------------------------------------------------------------------
# 日期与卡号解析
# ---------------------------------------------------------------------------

def parse_order_date(raw: object, label: str = "日期") -> str:
    """把表单/CSV 中的日期归一为 YYYY-MM-DD；无法识别抛 ChangeOrderError。"""
    text = str(raw if raw is not None else "").strip()
    if not text:
        raise ChangeOrderError(f"{label}不能为空（请选择或填写 YYYY-MM-DD 日期）")
    try:
        return csv_source.normalize_date(text)
    except csv_source.CsvFormatError as exc:
        raise ChangeOrderError(f"{label}日期无法识别：{text!r}（{exc}）") from exc


def normalize_card(raw: object) -> str:
    card = str(raw if raw is not None else "").strip()
    if not card:
        raise ChangeOrderError("卡号不能为空（旧卡、新卡都需填写卡片代号）")
    if len(card) > 128:
        raise ChangeOrderError("卡号长度超过 128 个字符，请核对后再登记")
    return card


def iter_days(start_iso: str, end_iso: str) -> list[str]:
    """返回闭区间 [start, end] 内的全部日期字符串（含首尾）；起>止报错。"""
    try:
        d0 = date.fromisoformat(start_iso)
        d1 = date.fromisoformat(end_iso)
    except ValueError as exc:  # pragma: no cover - 上游已归一
        raise ChangeOrderError(f"日期不是 YYYY-MM-DD：{start_iso!r}~{end_iso!r}") from exc
    if d0 > d1:
        raise ChangeOrderError(
            f"生效起止日填反：{start_iso} 晚于 {end_iso}；开始日不能晚于结束日（起止均含当天）"
        )
    return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]


# ---------------------------------------------------------------------------
# 并查集：沿换卡链把相连卡号合并为同一人
# ---------------------------------------------------------------------------

class UnionFind:
    """动态并查集；卡片代号作为节点，union 一条 旧卡→新卡 边。"""

    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def add(self, x: str) -> None:
        if x not in self.parent:
            self.parent[x] = x

    def find(self, x: str) -> str:
        self.add(x)
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != x:  # 路径压缩
            nxt = self.parent[x]
            self.parent[x] = root
            x = nxt
        return root

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            # 不关心方向，只关心“相连即同一人”；按字典序挂接保证确定性
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


# ---------------------------------------------------------------------------
# 单据核对：多个前卡 / 多个后卡 / 成环
# ---------------------------------------------------------------------------

def _find_cycle(adj: dict[str, list[str]]) -> list[str] | None:
    """在有向图中找一个环，返回环上节点序列（不含重复收尾）；无环返回 None。"""
    WHITE, GRAY, BLACK = 0, 1, 2
    color: dict[str, int] = {}
    stack: list[str] = []

    def dfs(u: str) -> list[str] | None:
        color[u] = GRAY
        stack.append(u)
        for v in adj.get(u, []):
            if color.get(v, WHITE) == GRAY:
                return stack[stack.index(v):]
            if color.get(v, WHITE) == WHITE:
                cycle = dfs(v)
                if cycle is not None:
                    return cycle
        stack.pop()
        color[u] = BLACK
        return None

    for u in list(adj):
        if color.get(u, WHITE) == WHITE:
            cycle = dfs(u)
            if cycle is not None:
                return cycle
    return None


def conflict_for_day(edges: list[tuple[str, str]], day: str) -> str | None:
    """核对某一天生效的边；返回首个冲突的中文说明，无冲突返回 None。"""
    predecessors: dict[str, set[str]] = {}   # 新卡 -> 当天不同旧卡集合
    successors: dict[str, set[str]] = {}     # 旧卡 -> 当天不同新卡集合
    adj: dict[str, list[str]] = {}
    for old_card, new_card in edges:
        if old_card == new_card:
            return (
                f"{day} 当天换卡单 {old_card}→{new_card} 为同卡自环，"
                "换卡链成环，换卡关系矛盾，本次登记退回。"
            )
        predecessors.setdefault(new_card, set()).add(old_card)
        successors.setdefault(old_card, set()).add(new_card)
        adj.setdefault(old_card, []).append(new_card)

    for new_card, old_cards in predecessors.items():
        if len(old_cards) > 1:
            olds = "、".join(sorted(old_cards))
            return (
                f"{day} 当天新卡 {new_card} 有多个前卡（旧卡：{olds}）："
                "同一张新卡不能由多张旧卡换发，本次登记退回。"
            )

    for old_card, new_cards in successors.items():
        if len(new_cards) > 1:
            news = "、".join(sorted(new_cards))
            return (
                f"{day} 当天旧卡 {old_card} 有多个后卡（新卡：{news}）："
                "同一张旧卡只能换发一张新卡，本次登记退回。"
            )

    cycle = _find_cycle(adj)
    if cycle is not None:
        path = " → ".join(cycle + [cycle[0]])
        return f"{day} 当天换卡链成环（{path}），换卡关系矛盾，本次登记退回。"

    return None


def _effective_edges(orders: list[dict[str, Any]], day: str) -> list[tuple[str, str]]:
    return [
        (str(o["old_card"]), str(o["new_card"]))
        for o in orders
        if o["start_date"] <= day <= o["end_date"]
    ]


def validate_orders_on_days(orders: list[dict[str, Any]], days: Iterable[str]) -> None:
    """对给定每一天核对整张单据集合；任一冲突抛 ChangeOrderError。"""
    for day in sorted(set(days)):
        conflict = conflict_for_day(_effective_edges(orders, day), day)
        if conflict is not None:
            raise ChangeOrderError(conflict)


# ---------------------------------------------------------------------------
# SQLite 台账访问
# ---------------------------------------------------------------------------

def list_orders(db_path: str | Path, batch_id: int,
                include_revoked: bool = True) -> list[dict[str, Any]]:
    """列出某批次的换卡单（默认含已撤销），新登记在前。"""
    sql = "SELECT * FROM card_changes WHERE batch_id=?"
    params: list[Any] = [batch_id]
    if not include_revoked:
        sql += " AND status='active'"
    sql += " ORDER BY id DESC"
    with storage.db_conn(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


def get_order(db_path: str | Path, order_id: int) -> dict[str, Any] | None:
    with storage.db_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM card_changes WHERE id=?", (order_id,)).fetchone()
    return dict(row) if row is not None else None


@dataclass(frozen=True)
class OrderInput:
    old_card: str
    new_card: str
    start_date: str
    end_date: str

    def as_dict(self) -> dict[str, str]:
        return {
            "old_card": self.old_card,
            "new_card": self.new_card,
            "start_date": self.start_date,
            "end_date": self.end_date,
        }


def parse_order_input(raw: dict[str, Any]) -> OrderInput:
    """解析并校验一张登记表单/CSV 行（日期归一、起止顺序、卡号非空）。"""
    old_card = normalize_card(raw.get("old_card"))
    new_card = normalize_card(raw.get("new_card"))
    start = parse_order_date(raw.get("start_date"), DATE_LABELS["start_date"])
    end = parse_order_date(raw.get("end_date"), DATE_LABELS["end_date"])
    if start > end:
        raise ChangeOrderError(
            f"生效起止日填反：{start} 晚于 {end}；开始日不能晚于结束日（起止均含当天）"
        )
    if old_card == new_card:
        raise ChangeOrderError(
            f"旧卡与新卡不能相同（{old_card}）；相同卡号无需登记换卡单。"
        )
    return OrderInput(old_card=old_card, new_card=new_card,
                      start_date=start, end_date=end)


def register_orders(db_path: str | Path, batch_id: int,
                     items: Iterable[dict[str, Any] | OrderInput],
                     created_by: str | None = "web") -> list[dict[str, Any]]:
    """登记一张或多张换卡单（单事务）。

    先把本次全部新单与该批次现有**生效中**单据合并，对新单覆盖的每一天做
    拓扑核对；任一冲突或写入失败都回滚，已有原单保持不变。返回新登记的单据列表。
    """
    parsed: list[OrderInput] = []
    for item in items:
        if isinstance(item, OrderInput):
            parsed.append(item)
        else:
            parsed.append(parse_order_input(item))
    if not parsed:
        raise ChangeOrderError("没有可登记的换卡单")

    check_days = sorted({
        day
        for order in parsed
        for day in iter_days(order.start_date, order.end_date)
    })

    with storage.db_conn(db_path) as conn:
        # IMMEDIATE：核对+写入在同一个写事务里串行化，避免同批次并发登记穿插；
        # 事务极短且不扫描卡次，不会阻塞其他批次。
        conn.execute("BEGIN IMMEDIATE")
        batch = conn.execute(
            "SELECT id, code, status FROM batches WHERE id=?", (batch_id,)
        ).fetchone()
        if batch is None:
            raise ChangeOrderError(f"批次 {batch_id} 不存在，不能登记换卡单")
        if batch["status"] != "committed":
            raise ChangeOrderError(
                f"批次 {batch['code']} 尚未发布供数（状态：{batch['status']}）；"
                "只能为已提交（committed）批次登记或撤销换卡单"
            )

        existing = [
            dict(r) for r in conn.execute(
                "SELECT * FROM card_changes WHERE batch_id=? AND status='active'",
                (batch_id,),
            ).fetchall()
        ]
        candidate = existing + [o.as_dict() for o in parsed]
        # 仅需核对新单区间内的日子：既有生效台账在历次登记时已逐天核对通过，
        # 撤销只会删边、不会制造冲突。
        validate_orders_on_days(candidate, check_days)

        ts = storage.now_iso()
        new_ids: list[int] = []
        for order in parsed:
            cur = conn.execute(
                """INSERT INTO card_changes
                   (batch_id, old_card, new_card, start_date, end_date,
                    status, created_at, created_by)
                   VALUES (?, ?, ?, ?, ?, 'active', ?, ?)""",
                (batch_id, order.old_card, order.new_card,
                 order.start_date, order.end_date, ts, created_by),
            )
            new_ids.append(int(cur.lastrowid))

    return [order for oid in new_ids if (order := get_order(db_path, oid)) is not None]


def revoke_order(db_path: str | Path, order_id: int,
                 batch_id: int | None = None) -> dict[str, Any]:
    """撤销一张生效中的换卡单（软撤销，留痕）；撤销不做拓扑核对（删边安全）。"""
    with storage.db_conn(db_path) as conn:
        row = conn.execute("SELECT * FROM card_changes WHERE id=?", (order_id,)).fetchone()
        if row is None:
            raise ChangeOrderError(f"换卡单 #{order_id} 不存在")
        order = dict(row)
        if batch_id is not None and int(order["batch_id"]) != int(batch_id):
            raise ChangeOrderError("换卡单与所选批次不匹配，未执行撤销")
        if order["status"] == "revoked":
            raise ChangeOrderError(f"换卡单 #{order_id} 已撤销，无需重复操作")
        conn.execute(
            "UPDATE card_changes SET status='revoked', revoked_at=? WHERE id=?",
            (storage.now_iso(), order_id),
        )
    revoked = get_order(db_path, order_id)
    assert revoked is not None
    return revoked


# ---------------------------------------------------------------------------
# 换卡样例单据 CSV（demo/换卡样例.csv）
# ---------------------------------------------------------------------------

_ORDER_HEADER_ALIASES: dict[str, tuple[str, ...]] = {
    "old_card": ("旧卡", "原卡", "旧卡号", "原卡号", "旧卡代号", "原卡代号",
                 "oldcard", "old_card", "old"),
    "new_card": ("新卡", "新卡号", "新卡代号", "换发卡", "newcard", "new_card", "new"),
    "start_date": ("生效起", "生效开始", "开始日期", "起始日期", "生效开始日期",
                   "开始时间", "startdate", "start_date", "start"),
    "end_date": ("生效止", "生效结束", "结束日期", "终止日期", "生效结束日期",
                 "结束时间", "enddate", "end_date", "end"),
}
_ORDER_ALIAS_LOOKUP: dict[str, str] = {}
for _field, _aliases in _ORDER_HEADER_ALIASES.items():
    for _alias in _aliases:
        _ORDER_ALIAS_LOOKUP[csv_source._normalize_header(_alias)] = _field  # noqa: SLF001


def load_change_orders_csv(path: str | Path) -> list[dict[str, str]]:
    """解析换卡单样例 CSV（表头别名同上；编码 UTF-8-BOM/GB18030）。

    返回原始字符串字典列表，日期/卡号校验在 ``register_orders`` 时统一进行。
    """
    path = Path(path)
    if not path.exists():
        raise ChangeOrderError(f"换卡样例文件不存在：{path}")
    raw = path.read_bytes()
    text = None
    for enc in ("utf-8-sig", "gb18030", "utf-8"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:  # pragma: no cover
        raise ChangeOrderError("换卡样例 CSV 编码无法识别（请另存为 UTF-8 或 GBK）")

    reader = csv.reader(io.StringIO(text))
    header: list[str] | None = None
    header_lineno = 0
    for lineno, row in enumerate(reader, start=1):
        if not row or all(not (c or "").strip() for c in row):
            continue
        header = [c.strip() for c in row]
        header_lineno = lineno
        break
    if header is None:
        raise ChangeOrderError("换卡样例 CSV 内容为空，缺少表头（旧卡,新卡,生效起,生效止）")

    col_index: dict[str, int] = {}
    for idx, cell in enumerate(header):
        field = _ORDER_ALIAS_LOOKUP.get(csv_source._normalize_header(cell))  # noqa: SLF001
        if field and field not in col_index:
            col_index[field] = idx
    missing = [f for f in ("old_card", "new_card", "start_date", "end_date")
               if f not in col_index]
    if missing:
        names = {"old_card": "旧卡", "new_card": "新卡",
                 "start_date": "生效起", "end_date": "生效止"}
        raise ChangeOrderError(
            f"换卡样例表头缺少必需列：{'、'.join(names[m] for m in missing)}；"
            f"实际表头为：{'、'.join(header)}"
        )

    items: list[dict[str, str]] = []
    for lineno, row in enumerate(reader, start=header_lineno + 1):
        if not row or all(not (c or "").strip() for c in row):
            continue
        max_idx = max(col_index.values())
        if len(row) <= max_idx:
            raise ChangeOrderError(f"换卡样例第 {lineno} 行列数不足，期望至少 {max_idx + 1} 列")
        item = {
            field: (row[idx].strip() if idx < len(row) else "")
            for field, idx in col_index.items()
        }
        if not any(item.values()):
            continue
        items.append(item)
    if not items:
        raise ChangeOrderError("换卡样例 CSV 没有任何单据行")
    return items


# ---------------------------------------------------------------------------
# 按日换卡链校正（查询页 / API 共用，只读 SQLite）
# ---------------------------------------------------------------------------

def detail_retention_exists(conn: Any, batch_id: int) -> bool:
    """该批次是否留存了当日分站卡次明细（校正的唯一卡次来源）。"""
    row = conn.execute(
        "SELECT 1 FROM card_counts "
        "WHERE batch_id=? AND granularity=? LIMIT 1",
        (batch_id, DETAIL_GRANULARITY),
    ).fetchone()
    return row is not None


def correct_day(db_path: str | Path, batch_id: int,
                date_raw: object) -> dict[str, Any]:
    """计算某批次某一天的换卡校正结果。

    返回字典：
    - ``available=False`` + ``reason``：批次不存在/未发布，或缺少当日分站卡次留存；
    - ``available=True``：``orders``（当天生效单据快照）、``stations``（各站
      人次/原去重/校正后去重/合并卡号）、``day``（全日同口径）、
      ``merged_groups``（实际合并的卡号组）。

    分站与全日使用同一事务读出的同一份单据与同一个并查集，保证口径一致。
    """
    day = parse_order_date(date_raw, "查询日期")

    with storage.db_conn(db_path) as conn:
        # 显式只读事务：单据与卡次两次读取落在同一快照上。
        conn.execute("BEGIN")
        batch = conn.execute(
            "SELECT id, code, status FROM batches WHERE id=?", (batch_id,)
        ).fetchone()
        if batch is None:
            raise ChangeOrderError(f"批次 {batch_id} 不存在")
        if batch["status"] != "committed":
            return {
                "available": False,
                "kind": "not_committed",
                "date": day,
                "batch_id": batch_id,
                "reason": f"批次 {batch['code']} 尚未发布供数（状态：{batch['status']}），不能校正",
            }

        if not detail_retention_exists(conn, batch_id):
            return {
                "available": False,
                "kind": "no_detail",
                "date": day,
                "batch_id": batch_id,
                "batch_code": batch["code"],
                "reason": (
                    f"批次 {batch['code']} 在 SQLite 中没有留存「按日分站·组内卡次明细」"
                    f"（card_counts.granularity='{DETAIL_GRANULARITY}'）；"
                    "换卡校正只取该当日分站卡次数据，无法用分组汇总或原始 CSV 替代，"
                    "因此本日无法校正。请在新试算中保留 card_day_station 产物后提交。"
                ),
            }

        order_rows = conn.execute(
            """SELECT * FROM card_changes
               WHERE batch_id=? AND status='active'
                 AND start_date<=? AND end_date>=?
               ORDER BY id""",
            (batch_id, day, day),
        ).fetchall()
        orders = [dict(r) for r in order_rows]

        card_rows = conn.execute(
            """SELECT dim_station AS station, card AS card, cnt AS cnt
               FROM card_counts
               WHERE batch_id=? AND granularity=? AND dim_date=?
               ORDER BY dim_station, card""",
            (batch_id, DETAIL_GRANULARITY, day),
        ).fetchall()

        uf = UnionFind()
        # 先装入当天全部有效换卡边（端点即使当天无刷卡也参与并查集，保证链完整）
        for order in orders:
            uf.union(order["old_card"], order["new_card"])

        station_agg: dict[str, dict[str, Any]] = {}
        card_stations: dict[str, set[str]] = {}
        all_cards: set[str] = set()
        total_trips = 0
        for r in card_rows:
            station = str(r["station"])
            card = str(r["card"])
            cnt = int(r["cnt"])
            uf.add(card)
            agg = station_agg.setdefault(
                station, {"trips": 0, "cards": set()})
            agg["trips"] += cnt
            agg["cards"].add(card)
            card_stations.setdefault(card, set()).add(station)
            all_cards.add(card)
            total_trips += cnt

        # 以“当天有刷卡记录的卡号”为计数对象，按并查集根节点去重
        observed_root_count: dict[str, int] = {}
        card_root: dict[str, str] = {}
        for card in all_cards:
            root = uf.find(card)
            card_root[card] = root
            observed_root_count[root] = observed_root_count.get(root, 0) + 1

        stations: list[dict[str, Any]] = []
        for station in sorted(station_agg):
            agg = station_agg[station]
            cards = agg["cards"]
            roots = {card_root[c] for c in cards}
            merged_cards = sorted(
                c for c in cards if observed_root_count.get(card_root[c], 0) > 1
            )
            stations.append({
                "station": station,
                "trips": int(agg["trips"]),
                "raw_distinct": len(cards),
                "corrected_distinct": len(roots),
                "merged_cards": merged_cards,
            })

        day_roots = {card_root[c] for c in all_cards}
        day_result = {
            "date": day,
            "trips": total_trips,
            "raw_distinct": len(all_cards),
            "corrected_distinct": len(day_roots),
        }

        # 实际影响计数的合并组（组内至少 2 张当天有刷卡的卡号）
        groups_by_root: dict[str, list[str]] = {}
        for card in sorted(all_cards):
            groups_by_root.setdefault(card_root[card], []).append(card)
        merged_groups: list[dict[str, Any]] = []
        for cards in groups_by_root.values():
            if len(cards) > 1:
                stations_of_group = sorted({
                    st for c in cards for st in card_stations.get(c, set())
                })
                merged_groups.append({
                    "cards": cards,
                    "size": len(cards),
                    "stations": stations_of_group,
                })
        merged_groups.sort(key=lambda g: (-g["size"], g["cards"]))

    return {
        "available": True,
        "kind": "ok",
        "date": day,
        "batch_id": batch_id,
        "batch_code": batch["code"],
        "orders": orders,
        "n_orders_effective": len(orders),
        "stations": stations,
        "day": day_result,
        "merged_groups": merged_groups,
    }
