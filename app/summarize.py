"""汇总候选构建与“行数上限 × 频次覆盖”组合优化。

可选择的汇总产物（每种都是 SQLite 中的一张留存表，行数即占用行数）：

分组汇总（同粒度直读，组内已算好 人次 与 去重人数）：
  agg_day          按日，行数 = 日期数                 覆盖：按日
  agg_station      按站，行数 = 车站数                 覆盖：按站
  agg_day_station  按日分站，行数 = 日期×车站组数      覆盖：按日分站
  agg_full         全量，行数 = 1                      覆盖：查全量

组内卡次明细（每行 = 某组内一张卡的刷卡次数；合并到更粗粒度时按卡片重新去重）：
  card_day          (日期, 卡片) 次数      覆盖：按日、查全量
  card_station      (车站, 卡片) 次数      覆盖：按站、查全量
  card_day_station  (日期, 车站, 卡片)次数 覆盖：四种查法（向上合并均可精确重算）
  card_full         (卡片) 总次数          覆盖：查全量

优化：枚举 2^8 种产物子集，总行数 ≤ 上限，目标为被覆盖查法的频次之和最大；
同分时依次按 覆盖查法数多、占用行数少、产物数少、固定次序 决胜负。
每种查法在目标中只计一次（覆盖取并集）。
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Iterable

QUERY_IDS: tuple[str, ...] = ("day", "station", "day_station", "full")

QUERY_META: dict[str, dict[str, str]] = {
    "day": {"name": "按日", "desc": "每个日期的刷卡人次与去重人数"},
    "station": {"name": "按站", "desc": "每个车站的刷卡人次与去重人数"},
    "day_station": {"name": "按日分站", "desc": "每个日期+车站组合的人次与去重人数"},
    "full": {"name": "查全量", "desc": "整批数据的总人次与全局去重人数"},
}

# 表单中四个频次输入框的字段名
FREQ_FORM_FIELDS: dict[str, str] = {
    "day": "freq_day",
    "station": "freq_station",
    "day_station": "freq_day_station",
    "full": "freq_full",
}

ARTIFACT_SPECS: list[dict[str, object]] = [
    {
        "key": "agg_day",
        "label": "按日分组汇总",
        "detail": "每个日期一行，存该日人次与去重人数（同粒度直读）",
        "table": "agg_groups",
        "granularity": "day",
        "covers": ("day",),
    },
    {
        "key": "agg_station",
        "label": "按站分组汇总",
        "detail": "每个车站一行，存该站人次与去重人数（同粒度直读）",
        "table": "agg_groups",
        "granularity": "station",
        "covers": ("station",),
    },
    {
        "key": "agg_day_station",
        "label": "按日分站分组汇总",
        "detail": "每个日期+车站一行，存组内人次与去重人数（同粒度直读）",
        "table": "agg_groups",
        "granularity": "day_station",
        "covers": ("day_station",),
    },
    {
        "key": "agg_full",
        "label": "全量汇总",
        "detail": "整批一行：总人次与全局去重人数",
        "table": "agg_groups",
        "granularity": "full",
        "covers": ("full",),
    },
    {
        "key": "card_day",
        "label": "按日·组内卡次明细",
        "detail": "每个(日期,卡片)一行刷卡次数；可合并出按日与全量，合并时按卡片重新去重",
        "table": "card_counts",
        "granularity": "day",
        "covers": ("day", "full"),
    },
    {
        "key": "card_station",
        "label": "按站·组内卡次明细",
        "detail": "每个(车站,卡片)一行刷卡次数；可合并出按站与全量，合并时按卡片重新去重",
        "table": "card_counts",
        "granularity": "station",
        "covers": ("station", "full"),
    },
    {
        "key": "card_day_station",
        "label": "按日分站·组内卡次明细",
        "detail": "每个(日期,车站,卡片)一行刷卡次数；向上合并可精确支撑全部四种查法并重新去重",
        "table": "card_counts",
        "granularity": "day_station",
        "covers": ("day", "station", "day_station", "full"),
    },
    {
        "key": "card_full",
        "label": "全量·卡次明细",
        "detail": "每张卡片一行总刷卡次数；可精确汇总查全量",
        "table": "card_counts",
        "granularity": "full",
        "covers": ("full",),
    },
]

ARTIFACT_KEYS: list[str] = [str(a["key"]) for a in ARTIFACT_SPECS]
SPEC_BY_KEY: dict[str, dict[str, object]] = {str(a["key"]): a for a in ARTIFACT_SPECS}

# 某查法在已选产物中的取数路径优先级：先同粒度分组直读，再粒度最贴合的卡次合并。
ROUTE_PREFERENCE: dict[str, tuple[str, ...]] = {
    "day": ("agg_day", "card_day", "card_day_station"),
    "station": ("agg_station", "card_station", "card_day_station"),
    "day_station": ("agg_day_station", "card_day_station"),
    "full": ("agg_full", "card_full", "card_day", "card_station", "card_day_station"),
}


@dataclass
class Artifact:
    key: str
    # 插入参数行：agg 为 (granularity, dim_date, dim_station, trips, distinct)；
    # card 为 (granularity, dim_date, dim_station, card, cnt)
    rows: list[tuple] = field(default_factory=list)

    @property
    def row_count(self) -> int:
        return len(self.rows)


@dataclass
class Bundle:
    n_swipes: int
    n_dates: int
    n_stations: int
    n_cards: int
    artifacts: dict[str, Artifact]


def parse_cap(raw: object) -> int:
    """解析行数上限：正整数。"""
    if raw is None or str(raw).strip() == "":
        raise ValueError("请填写汇总行数上限（正整数）")
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("汇总行数上限必须是正整数") from exc
    if not math.isfinite(value) or value < 1 or not value.is_integer():
        raise ValueError("汇总行数上限必须是不小于 1 的整数")
    return int(value)


def parse_frequency(raw: object, field_name: str) -> float:
    """解析单个查法频次：非负数字。"""
    label = QUERY_META[field_name]["name"] if field_name in QUERY_META else field_name
    if raw is None or str(raw).strip() == "":
        raise ValueError(f"请填写「{label}」查法的频次（不小于 0 的数字）")
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError(f"「{label}」频次必须是不小于 0 的数字") from exc
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"「{label}」频次必须是不小于 0 的数字")
    return value


def build_bundle(rows: Iterable[tuple[str, str, str]]) -> Bundle:
    """一次扫描构建四张卡次明细，并由其派生四种分组汇总（保证口径一致）。"""
    card_day: dict[tuple[str, str], int] = {}
    card_station: dict[tuple[str, str], int] = {}
    card_ds: dict[tuple[str, str, str], int] = {}
    card_full: dict[str, int] = {}
    dates: set[str] = set()
    stations: set[str] = set()
    cards: set[str] = set()
    n_swipes = 0

    for date, station, card in rows:
        n_swipes += 1
        dates.add(date)
        stations.add(station)
        cards.add(card)
        kd = (date, card)
        card_day[kd] = card_day.get(kd, 0) + 1
        ks = (station, card)
        card_station[ks] = card_station.get(ks, 0) + 1
        kds = (date, station, card)
        card_ds[kds] = card_ds.get(kds, 0) + 1
        card_full[card] = card_full.get(card, 0) + 1

    # ---- 分组汇总行（人次=卡次之和；去重人数=组内不同卡片数）----
    day_trips: dict[str, int] = {}
    day_distinct: dict[str, int] = {}
    for (date, _card), cnt in card_day.items():
        day_trips[date] = day_trips.get(date, 0) + cnt
        day_distinct[date] = day_distinct.get(date, 0) + 1
    agg_day_rows = [
        ("day", d, "", day_trips[d], day_distinct[d])
        for d in sorted(day_trips)
    ]

    station_trips: dict[str, int] = {}
    station_distinct: dict[str, int] = {}
    for (station, _card), cnt in card_station.items():
        station_trips[station] = station_trips.get(station, 0) + cnt
        station_distinct[station] = station_distinct.get(station, 0) + 1
    agg_station_rows = [
        ("station", "", s, station_trips[s], station_distinct[s])
        for s in sorted(station_trips)
    ]

    ds_trips: dict[tuple[str, str], int] = {}
    ds_distinct: dict[tuple[str, str], int] = {}
    for (date, station, _card), cnt in card_ds.items():
        key = (date, station)
        ds_trips[key] = ds_trips.get(key, 0) + cnt
        ds_distinct[key] = ds_distinct.get(key, 0) + 1
    agg_ds_rows = [
        ("day_station", d, s, ds_trips[(d, s)], ds_distinct[(d, s)])
        for d, s in sorted(ds_trips)
    ]

    agg_full_rows = [("full", "", "", n_swipes, len(card_full))]

    # ---- 卡次明细行 ----
    card_day_rows = [
        ("day", d, "", c, cnt)
        for (d, c), cnt in sorted(card_day.items())
    ]
    card_station_rows = [
        ("station", "", s, c, cnt)
        for (s, c), cnt in sorted(card_station.items())
    ]
    card_ds_rows = [
        ("day_station", d, s, c, cnt)
        for (d, s, c), cnt in sorted(card_ds.items())
    ]
    card_full_rows = [
        ("full", "", "", c, cnt)
        for c, cnt in sorted(card_full.items())
    ]

    row_map = {
        "agg_day": agg_day_rows,
        "agg_station": agg_station_rows,
        "agg_day_station": agg_ds_rows,
        "agg_full": agg_full_rows,
        "card_day": card_day_rows,
        "card_station": card_station_rows,
        "card_day_station": card_ds_rows,
        "card_full": card_full_rows,
    }
    artifacts = {key: Artifact(key=key, rows=row_map[key]) for key in ARTIFACT_KEYS}

    return Bundle(
        n_swipes=n_swipes,
        n_dates=len(dates),
        n_stations=len(stations),
        n_cards=len(cards),
        artifacts=artifacts,
    )


def _resolve_routes(selected: list[str]) -> dict[str, dict[str, str]]:
    selected_set = set(selected)
    routes: dict[str, dict[str, str]] = {}
    for qid in QUERY_IDS:
        for art_key in ROUTE_PREFERENCE[qid]:
            if art_key in selected_set:
                spec = SPEC_BY_KEY[art_key]
                is_direct = spec["table"] == "agg_groups"
                routes[qid] = {
                    "artifact": art_key,
                    "artifact_label": str(spec["label"]),
                    "mode": "direct" if is_direct else "merge_rededup",
                    "mode_label": (
                        "同粒度分组汇总直读（组内已去重）"
                        if is_direct
                        else "读取组内卡次明细，合并分组后按卡片代号重新去重"
                    ),
                }
                break
    return routes


def build_plan(bundle: Bundle,
               selected: list[str],
               cap: int,
               frequencies: dict[str, float],
               used_rows: int | None = None,
               covered: set[str] | None = None,
               score: float | None = None) -> dict:
    """组装可 JSON 化、可直接落库的方案（含每查法取数路由与产物清单）。"""
    selected = [k for k in ARTIFACT_KEYS if k in set(selected)]  # 按固定次序
    selected_set = set(selected)
    if used_rows is None:
        used_rows = sum(bundle.artifacts[k].row_count for k in selected)
    if covered is None:
        covered = set()
        for k in selected:
            covered.update(str(c) for c in SPEC_BY_KEY[k]["covers"])
    if score is None:
        score = sum(float(frequencies.get(q, 0) or 0) for q in QUERY_IDS if q in covered)

    artifacts_view = []
    for spec in ARTIFACT_SPECS:
        key = str(spec["key"])
        covers = [str(c) for c in spec["covers"]]
        artifacts_view.append({
            "key": key,
            "label": str(spec["label"]),
            "detail": str(spec["detail"]),
            "table": str(spec["table"]),
            "granularity": str(spec["granularity"]),
            "rows": bundle.artifacts[key].row_count,
            "covers": covers,
            "covered_names": [QUERY_META[q]["name"] for q in covers],
            "selected": key in selected_set,
        })

    return {
        "cap": int(cap),
        "frequencies": {q: float(frequencies.get(q, 0) or 0) for q in QUERY_IDS},
        "selected": selected,
        "used_rows": int(used_rows),
        "score": float(score),
        "covered": [q for q in QUERY_IDS if q in covered],
        "uncovered": [q for q in QUERY_IDS if q not in covered],
        "routes": _resolve_routes(selected),
        "artifacts": artifacts_view,
    }


def optimize(bundle: Bundle, cap: int, frequencies: dict[str, float]) -> dict:
    """枚举全部产物子集，求预算内频次覆盖最大的组合（每种查法只计一次）。"""
    freq = {q: float(frequencies.get(q, 0) or 0) for q in QUERY_IDS}
    n = len(ARTIFACT_KEYS)
    best_tuple: tuple | None = None
    best_payload: tuple[list[str], int, set[str], float] | None = None

    for mask in range(1 << n):
        selected = [ARTIFACT_KEYS[i] for i in range(n) if mask & (1 << i)]
        used = sum(bundle.artifacts[k].row_count for k in selected)
        if used > cap:
            continue
        covered: set[str] = set()
        for key in selected:
            covered.update(str(c) for c in SPEC_BY_KEY[key]["covers"])
        score = sum(freq[q] for q in covered)
        # 决胜：频次分高 → 覆盖查法多 → 占用行少 → 产物少 → 固定字典序
        tie = (-score, -len(covered), used, len(selected), ",".join(selected))
        if best_tuple is None or tie < best_tuple:
            best_tuple = tie
            best_payload = (selected, used, covered, score)

    assert best_payload is not None  # 空集一定可行（cap>=1）
    selected, used, covered, score = best_payload
    return build_plan(bundle, selected, cap, freq,
                      used_rows=used, covered=covered, score=score)
