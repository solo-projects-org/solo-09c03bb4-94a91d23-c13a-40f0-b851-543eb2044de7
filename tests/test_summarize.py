"""核心解析/聚合/优化器单元测试，重点是跨站去重口径与预算优化。"""
from pathlib import Path

import pytest

from app.csv_source import CsvFormatError, load_swipe_csv, normalize_date
from app.summarize import (
    build_bundle,
    build_plan,
    optimize,
    parse_cap,
    parse_frequency,
)

from conftest import CROSS_CSV, FREQS


def _rows(text=CROSS_CSV):
    import csv
    import io
    reader = csv.DictReader(io.StringIO(text))
    return [(r["日期"], r["车站"], r["卡片代号"]) for r in reader]


def test_normalize_date_variants():
    assert normalize_date("2026-11-01") == "2026-11-01"
    assert normalize_date("2026/11/1") == "2026-11-01"
    assert normalize_date("2026.11.01") == "2026-11-01"
    assert normalize_date("2026年11月1日") == "2026-11-01"
    assert normalize_date("2026-11-01 08:30:00") == "2026-11-01"
    assert normalize_date("20261101") == "2026-11-01"
    with pytest.raises(CsvFormatError):
        normalize_date("下周一")


def test_parse_cap_and_frequency_validation():
    assert parse_cap("200") == 200
    assert parse_cap("1") == 1
    with pytest.raises(ValueError):
        parse_cap("0")
    with pytest.raises(ValueError):
        parse_cap("abc")
    with pytest.raises(ValueError):
        parse_cap("1.5")
    assert parse_frequency("0", "day") == 0.0
    with pytest.raises(ValueError):
        parse_frequency("-3", "day")


def test_cross_station_dedup_numbers():
    """同一张 C001 在 11-01 出现在两个车站：按日/按站合并都只能算 1 人。"""
    b = build_bundle(_rows())

    assert b.n_swipes == 5
    assert b.n_dates == 2
    assert b.n_stations == 3
    assert b.n_cards == 3

    agg = {row[0] + "|" + row[1] + "|" + row[2]: row for row in b.artifacts["agg_day"].rows}
    # agg_day 行元组: (gran, date, '', trips, distinct)
    day_1101 = b.artifacts["agg_day"].rows[0]
    assert day_1101 == ("day", "2026-11-01", "", 3, 2)  # 3 人次，C001/C002 两人
    day_1102 = b.artifacts["agg_day"].rows[1]
    assert day_1102 == ("day", "2026-11-02", "", 2, 2)

    station_rows = {r[2]: r for r in b.artifacts["agg_station"].rows}
    assert station_rows["中心站"] == ("station", "", "中心站", 3, 2)
    assert station_rows["东郊站"] == ("station", "", "东郊站", 1, 1)
    assert station_rows["西站"] == ("station", "", "西站", 1, 1)

    ds = {(r[1], r[2]): r for r in b.artifacts["agg_day_station"].rows}
    assert ds[("2026-11-01", "中心站")] == ("day_station", "2026-11-01", "中心站", 2, 2)
    assert ds[("2026-11-01", "东郊站")] == ("day_station", "2026-11-01", "东郊站", 1, 1)

    full = b.artifacts["agg_full"].rows[0]
    assert full == ("full", "", "", 5, 3)

    # 卡次明细中，跨站两行已在 (日期,卡片) 键上合并计数为 2
    card_day = {r[1] + "|" + r[3]: r[4] for r in b.artifacts["card_day"].rows}
    assert card_day["2026-11-01|C001"] == 2
    assert card_day["2026-11-02|C001"] == 1
    # 全局卡次：C001 共 3 次刷卡
    card_full = {r[3]: r[4] for r in b.artifacts["card_full"].rows}
    assert card_full["C001"] == 3


def test_optimizer_budget_and_union_once():
    b = build_bundle(_rows())

    # cap=5：card_day_station 恰为 5 行且单独覆盖四种查法，得满分
    plan = optimize(b, 5, FREQS)
    assert plan["used_rows"] <= 5
    assert plan["selected"] == ["card_day_station"]
    assert set(plan["covered"]) == set(FREQS)
    assert plan["score"] == sum(FREQS.values())
    assert all(q in plan["routes"] for q in FREQS)
    assert plan["routes"]["day"]["mode"] == "merge_rededup"

    # cap=4：card_day_station(5 行) 放不下；agg_day(2)+agg_full(1)
    # 与 card_day(4) 同分(按日+全量=110)，按占用行数少决胜选前者
    plan4 = optimize(b, 4, FREQS)
    assert plan4["selected"] == ["agg_day", "agg_full"]
    assert plan4["covered"] == ["day", "full"]
    assert plan4["score"] == FREQS["day"] + FREQS["full"]
    assert plan4["routes"]["day"]["mode"] == "direct"

    # cap=1：只有 agg_full（1 行）放得下
    plan1 = optimize(b, 1, FREQS)
    assert plan1["selected"] == ["agg_full"]
    assert plan1["covered"] == ["full"]
    assert plan1["score"] == FREQS["full"]
    assert "day" not in plan1["routes"]

    # cap=0（直接调用优化器）：空组合，全部无法供数
    plan0 = optimize(b, 0, FREQS)
    assert plan0["selected"] == []
    assert plan0["covered"] == []
    assert plan0["score"] == 0.0

    # 任意上限下结果都不超预算
    for cap in range(1, 14):
        p = optimize(b, cap, FREQS)
        assert p["used_rows"] <= cap


def test_each_query_counted_once_even_if_multiple_artifacts_cover_it():
    b = build_bundle(_rows())
    # 同时选 agg_day 与 card_day：按日被两个产物覆盖，但频次只计一次；
    # card_day 额外覆盖 full，所以并集为 {day, full}
    plan = build_plan(b, ["agg_day", "card_day"], cap=999, frequencies=FREQS)
    assert plan["covered"] == ["day", "full"]
    assert plan["score"] == FREQS["day"] + FREQS["full"]
    # 路由优先直读 agg_day
    assert plan["routes"]["day"]["artifact"] == "agg_day"
    # 未选 agg_full/card_full 时，全量由 card_day 全局合并承担
    assert plan["routes"]["full"]["artifact"] == "card_day"


def test_frequency_weight_shapes_choice():
    """把按日频次拉满、其他为 0 且预算只够两个小产物时，应优先覆盖按日。"""
    b = build_bundle(_rows())
    freqs = {"day": 1000.0, "station": 0.0, "day_station": 0.0, "full": 0.0}
    plan = optimize(b, 3, freqs)
    # cap=3：agg_day(2) 可覆盖按日，得分 1000；agg_ds 单行数 4 放不下
    assert "day" in plan["covered"]
    assert plan["score"] == 1000.0


def test_load_demo_csv_and_artifact_invariants():
    demo = Path(__file__).resolve().parent.parent / "demo" / "刷卡样例.csv"
    loaded = load_swipe_csv(demo)
    b = build_bundle(loaded.rows)
    assert b.n_swipes == len(loaded.rows) == 569
    assert b.n_dates == 7 and b.n_stations == 5
    # 每个候选产物行数与计划清单一致
    plan = optimize(b, 200, {q: 1.0 for q in ("day", "station", "day_station", "full")})
    for view in plan["artifacts"]:
        assert view["rows"] == b.artifacts[view["key"]].row_count
    assert plan["used_rows"] == 48
    assert plan["covered"] == ["day", "station", "day_station", "full"]
