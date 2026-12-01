#!/usr/bin/env python3
"""生成“换卡去重”专项可试样例（确定性，仅用标准库）。

产出两个文件：

- ``demo/换卡刷卡样例.csv``：补卡交接期的小份刷卡流水（日期、车站、卡片代号）。
  刻意铺设：
  * OLD-A / NEW-A 在 2026-11-23 同站（中心站）都有记录，OLD-A 还跨东郊站，
    对应单据 OLD-A→NEW-A 有效期 11-23~11-24（含首尾，两天都生效）；
  * OLD-B→MID-B 仅 11-23 一天有效，MID-B→NEW-B 在 11-23~11-24 有效，
    两张单在 11-23 交叠成链 OLD-B→MID-B→NEW-B（OLD-B、NEW-B 都在西站刷卡），
    11-24 只剩 MID-B→NEW-B 一段——用于自测“有效期交叠”的按日差异；
  * OLD-C→NEW-C 仅 2026-11-24 一天有效且两卡都在中心站刷卡，
    用于在网页上撤销该单后核对计数回退。
- ``demo/换卡样例.csv``：对应的换卡单台账（旧卡,新卡,生效起,生效止，含首尾），
  全部单据在任意生效日都满足“单一前卡/单一后卡/无环”，可直接通过登记核对。

重新生成：python3 demo/generate_change_sample.py
"""
from __future__ import annotations

import csv
from pathlib import Path

HERE = Path(__file__).resolve().parent
SWIPE_CSV = HERE / "换卡刷卡样例.csv"
ORDERS_CSV = HERE / "换卡样例.csv"

# (日期, 车站, 卡片, 刷卡次数)；每行一次刷卡，按次数展开
SWIPE_CASES: list[tuple[str, str, str, int]] = [
    # 2026-11-23：OLD-A 旧卡交接（中心站刷 2 次，东郊站 1 次），NEW-A 新卡中心站 1 次
    ("2026-11-23", "中心站", "OLD-A", 2),
    ("2026-11-23", "中心站", "NEW-A", 1),
    ("2026-11-23", "中心站", "K01", 1),
    ("2026-11-23", "东郊站", "OLD-A", 1),
    # 2026-11-23：交叠链 OLD-B→MID-B→NEW-B（OLD-B/NEW-B 同在西站）
    ("2026-11-23", "西站", "OLD-B", 1),
    ("2026-11-23", "中心站", "MID-B", 1),
    ("2026-11-23", "西站", "NEW-B", 1),
    ("2026-11-23", "中心站", "K02", 1),
    # 2026-11-24：OLD-A/NEW-A 单仍生效（OLD-A 在东郊，NEW-A 在中心）
    ("2026-11-24", "中心站", "NEW-A", 1),
    ("2026-11-24", "东郊站", "OLD-A", 1),
    # 2026-11-24：OLD-B→MID-B 已到期，仅 MID-B→NEW-B 生效（两卡同在中心站）
    ("2026-11-24", "中心站", "MID-B", 1),
    ("2026-11-24", "中心站", "NEW-B", 1),
    # 2026-11-24：OLD-C→NEW-C 当日单（撤销演练用，两卡同在中心站）
    ("2026-11-24", "中心站", "OLD-C", 1),
    ("2026-11-24", "中心站", "NEW-C", 1),
    ("2026-11-24", "西站", "K03", 1),
]

# (旧卡, 新卡, 生效起, 生效止)；闭区间含首尾
CHANGE_ORDERS: list[tuple[str, str, str, str]] = [
    ("OLD-A", "NEW-A", "2026-11-23", "2026-11-24"),
    ("OLD-B", "MID-B", "2026-11-23", "2026-11-23"),
    ("MID-B", "NEW-B", "2026-11-23", "2026-11-24"),
    ("OLD-C", "NEW-C", "2026-11-24", "2026-11-24"),
]

STATION_ORDER = ["中心站", "东郊站", "西站", "南站", "北站"]


def main() -> None:
    rows: list[tuple[str, str, str]] = []
    for date, station, card, cnt in SWIPE_CASES:
        rows.extend([(date, station, card)] * cnt)
    rows.sort(key=lambda r: (
        r[0],
        STATION_ORDER.index(r[1]) if r[1] in STATION_ORDER else 99,
        r[2],
    ))

    with SWIPE_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["日期", "车站", "卡片代号"])
        writer.writerows(rows)

    with ORDERS_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["旧卡", "新卡", "生效起", "生效止"])
        writer.writerows(CHANGE_ORDERS)

    n_dates = len({r[0] for r in rows})
    n_stations = len({r[1] for r in rows})
    n_cards = len({r[2] for r in rows})
    n_ds_cards = len({(r[0], r[1], r[2]) for r in rows})
    print(f"已写出 {SWIPE_CSV}")
    print(f"刷卡行数={len(rows)} 日期={n_dates} 车站={n_stations} 卡片={n_cards} "
          f"当日分站卡次行 card_day_station={n_ds_cards}")
    print(f"已写出 {ORDERS_CSV}（换卡单 {len(CHANGE_ORDERS)} 张）")


if __name__ == "__main__":
    main()
