#!/usr/bin/env python3
"""生成内置演示样例 demo/刷卡样例.csv（确定性，仅用标准库）。

数据特征：
- 7 个日期（2026-11-23 ~ 2026-11-29）× 5 个车站；
- 80 张卡片代号；每行一次刷卡，同一(日期,车站,卡片)可重复多行；
- 手工铺设若干“同一张卡同一天出现在不同车站 / 跨日期”的记录，
  用于演示跨站去重与卡次明细合并重去重。

重新生成：python3 demo/generate_demo.py
"""
from __future__ import annotations

import csv
import random
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT_CSV = HERE / "刷卡样例.csv"

SEED = 20261201
DATES = [f"2026-11-{day:02d}" for day in range(23, 30)]  # 7 天
STATIONS = ["中心站", "东郊站", "西站", "南站", "北站"]
N_CARDS = 80


def card_code(index: int) -> str:
    return f"C{index:04d}"


# 确定性的跨站 / 跨日通勤记录：(日期, 车站, 卡片, 刷卡次数)
CROSS_STATION_CASES = [
    ("2026-11-23", "中心站", "C0001", 2),  # 同日两站，中心站刷 2 次
    ("2026-11-23", "东郊站", "C0001", 1),  # 同日跨站：按日去重应为 1 人
    ("2026-11-23", "中心站", "C0002", 1),
    ("2026-11-23", "西站", "C0002", 2),
    ("2026-11-24", "东郊站", "C0001", 1),  # 跨日再次出现
    ("2026-11-24", "南站", "C0001", 1),    # 同日又跨两站
    ("2026-11-25", "中心站", "C0003", 3),  # 同组内多次刷卡
    ("2026-11-25", "北站", "C0003", 1),
    ("2026-11-26", "西站", "C0004", 1),
    ("2026-11-26", "南站", "C0004", 1),
    ("2026-11-27", "东郊站", "C0005", 2),
    ("2026-11-27", "中心站", "C0005", 1),
    ("2026-11-28", "北站", "C0006", 1),
    ("2026-11-28", "西站", "C0006", 1),
    ("2026-11-29", "南站", "C0007", 2),
    ("2026-11-29", "中心站", "C0007", 1),
]


def main() -> None:
    rng = random.Random(SEED)
    rows: list[tuple[str, str, str]] = []

    # 1) 手工跨站案例（按次数展开为逐行刷卡记录）
    for date, station, card, cnt in CROSS_STATION_CASES:
        rows.extend([(date, station, card)] * cnt)

    # 2) 程序化生成常规客流
    for di, date in enumerate(DATES):
        for sj, station in enumerate(STATIONS):
            # 每组 7~15 张不同卡片
            k = 7 + ((di * 7 + sj * 11) % 9)
            chosen = rng.sample(range(1, N_CARDS + 1), k)
            for card_idx in chosen:
                roll = rng.random()
                cnt = 1 + (1 if roll < 0.30 else 0) + (1 if roll < 0.08 else 0)
                rows.extend([(date, station, card_code(card_idx))] * cnt)

    # 按 日期/车站/卡片 排序，重复刷卡行相邻，便于人工核对
    rows.sort(key=lambda r: (r[0], STATIONS.index(r[1]) if r[1] in STATIONS else 99, r[2]))

    with OUT_CSV.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["日期", "车站", "卡片代号"])
        writer.writerows(rows)

    n_dates = len({r[0] for r in rows})
    n_stations = len({r[1] for r in rows})
    n_cards = len({r[2] for r in rows})
    print(f"已写出 {OUT_CSV}")
    print(f"刷卡行数={len(rows)} 日期={n_dates} 车站={n_stations} 卡片={n_cards}")
    print(f"日期×车站组={n_dates * n_stations}")


if __name__ == "__main__":
    main()
