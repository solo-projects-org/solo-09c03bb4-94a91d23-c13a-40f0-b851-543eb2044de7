"""换卡去重（补卡交接期）端到端与领域规则测试。

覆盖：
1. 换卡单登记核对：多个前卡 / 多个后卡 / 成环 / 自环全部退回，失败不写入、原单沿用；
2. 按日有效单据沿链并查集校正：各站 + 全日去重人数、人次不变；
3. 有效期交叠（链式单据按日差异）与撤单后计数回退（含内置换卡样例全流程）；
4. 缺少 SQLite 当日分站卡次留存时明确“无法校正”；
5. 换卡单按批次隔离、其他批次可照常改单/查询（含并发写入）；
6. 批量载入原子性、未发布批次禁登、日期/卡号校验、网页表单与 JSON API。
"""
import threading
from pathlib import Path

import pytest

from app import card_changes, csv_source, storage, summarize

from conftest import CROSS_CSV, FREQS, commit_trial, post_trial

CHANGE_DAYS = ("2026-11-23", "2026-11-24")


def post_change_demo_trial(client):
    """用首页“换卡专项样例”入口试算（显式 card_day_station 方案），返回批次 id。"""
    resp = client.post("/trial", data={
        "source": "change_demo",
        "cap": "200",
        "freq_day": "100",
        "freq_station": "60",
        "freq_day_station": "40",
        "freq_full": "10",
    })
    assert resp.status_code == 302, resp.data.decode()[:800]
    return int(resp.headers["Location"].rsplit("/", 1)[-1])


def api_register(client, batch_id, old, new, start, end, expect=201):
    resp = client.post("/api/card-changes", json={
        "batch": batch_id, "old_card": old, "new_card": new,
        "start_date": start, "end_date": end,
    })
    assert resp.status_code == expect, (resp.status_code, resp.data.decode()[:500])
    return resp.get_json()


def correction(client, batch_id, day):
    resp = client.get("/api/correction", query_string={"batch": batch_id, "date": day})
    assert resp.status_code == 200, resp.data.decode()
    return resp.get_json()


def station_map(corr):
    return {s["station"]: s for s in corr["stations"]}


# ---------------------------------------------------------------------------
# 样例文件本身
# ---------------------------------------------------------------------------

def test_bundled_change_sample_files_are_consistent(app):
    paths = app.config["GSB_PATHS"]
    orders = card_changes.load_change_orders_csv(paths.demo_change_orders_csv)
    assert len(orders) == 4
    assert {(o["old_card"], o["new_card"]) for o in orders} == {
        ("OLD-A", "NEW-A"), ("OLD-B", "MID-B"),
        ("MID-B", "NEW-B"), ("OLD-C", "NEW-C"),
    }
    loaded = csv_source.load_swipe_csv(paths.demo_change_csv)
    assert len(loaded.rows) == 16
    bundle = summarize.build_bundle(loaded.rows)
    assert bundle.n_dates == 2 and bundle.n_stations == 3 and bundle.n_cards == 10
    assert bundle.artifacts["card_day_station"].row_count == 15
    # 样例单据整体必须能通过逐天核对
    parsed = [card_changes.parse_order_input(o) for o in orders]
    days = sorted({d for o in parsed for d in card_changes.iter_days(o.start_date, o.end_date)})
    card_changes.validate_orders_on_days([o.as_dict() for o in parsed], days)


# ---------------------------------------------------------------------------
# 登记核对 + 基础校正口径（稀疏 CROSS 样例，cap=5 恰好留存 card_day_station）
# ---------------------------------------------------------------------------

def test_register_order_and_correction_station_and_day(client):
    bid = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid)

    created = api_register(client, bid, "C001", "C002", "2026-11-01", "2026-11-02")
    assert created["order"]["status"] == "active"
    oid = created["order"]["id"]

    corr = correction(client, bid, "2026-11-01")
    assert corr["available"] is True
    assert corr["n_orders_effective"] == 1
    assert corr["day"] == {
        "date": "2026-11-01", "trips": 3,
        "raw_distinct": 2, "corrected_distinct": 1,
    }
    sm = station_map(corr)
    assert sm["中心站"] == {
        "station": "中心站", "trips": 2, "raw_distinct": 2,
        "corrected_distinct": 1,
        "merged_cards": ["C001", "C002"],
    }
    assert sm["东郊站"]["trips"] == 1
    assert sm["东郊站"]["raw_distinct"] == 1
    assert sm["东郊站"]["corrected_distinct"] == 1  # 合并伙伴不在本站

    # 次日单据仍生效；C003 与链无关，仍为独立一人
    corr2 = correction(client, bid, "2026-11-02")
    assert corr2["day"] == {
        "date": "2026-11-02", "trips": 2,
        "raw_distinct": 2, "corrected_distinct": 2,
    }

    # 原查询口径（不校正）保持不变：人次 3、卡号去重 2
    q = client.get("/api/query", query_string={"batch": bid, "q": "day",
                                              "date": "2026-11-01"}).get_json()
    assert q["rows"][0]["trips"] == 3
    assert q["rows"][0]["distinct_cards"] == 2

    # 查询页校正视图可渲染，含关键文案与合并结果
    page = client.get(f"/query?batch={bid}&date=2026-11-01&correct=1")
    assert page.status_code == 200
    text = page.data.decode("utf-8")
    assert "换卡去重校正" in text and "校正后人数" in text
    assert "C001" in text and "登记换卡单" in text

    # API 单据列表含该单
    lst = client.get(f"/api/card-changes?batch={bid}").get_json()
    assert [o["id"] for o in lst["orders"]] == [oid]


def test_registration_rejects_branching_and_cycles_without_writing(client):
    bid = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid)
    first = api_register(client, bid, "C001", "C002", "2026-11-01", "2026-11-02")
    oid = first["order"]["id"]

    # 多个后卡：C001 当天已指向 C002，再登记 C001→C003（区间交叠）
    r = api_register(client, bid, "C001", "C003", "2026-11-01", "2026-11-02", expect=400)
    assert "多个后卡" in r["error"] and "C001" in r["error"]

    # 多个前卡：C002 当天已有前卡 C001，再登记 C003→C002（仅 11-01）
    r = api_register(client, bid, "C003", "C002", "2026-11-01", "2026-11-01", expect=400)
    assert "多个前卡" in r["error"] and "C002" in r["error"]

    # 成环：C001→C002 已生效，再登记 C002→C001
    r = api_register(client, bid, "C002", "C001", "2026-11-01", "2026-11-01", expect=400)
    assert "成环" in r["error"] and "C001 → C002 → C001" in r["error"]

    # 自环（旧卡=新卡）
    r = api_register(client, bid, "C001", "C001", "2026-11-01", "2026-11-01", expect=400)
    assert r["error"]

    # 失败后台账只有最初那张生效单，校正结果仍是按原单合并
    orders = client.get(f"/api/card-changes?batch={bid}").get_json()["orders"]
    active = [o for o in orders if o["status"] == "active"]
    assert len(active) == 1 and active[0]["id"] == oid
    corr = correction(client, bid, "2026-11-01")
    assert corr["day"]["corrected_distinct"] == 1


def test_validation_uses_overlap_days_not_only_registration_day(app, client):
    """冲突只在区间交叠日出现时，也要在新单覆盖的交叠日被拦下。"""
    db = app.config["GSB_PATHS"].db_path
    bid = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid)
    # 长区间单 A→B（11-01~11-30）
    card_changes.register_orders(db, bid, [{
        "old_card": "C001", "new_card": "C002",
        "start_date": "2026-11-01", "end_date": "2026-11-30"}])
    # 短区间单 C001→C003 只在 11-05~11-06 与原单交叠 → 仍须退回
    with pytest.raises(card_changes.ChangeOrderError, match="多个后卡"):
        card_changes.register_orders(db, bid, [{
            "old_card": "C001", "new_card": "C003",
            "start_date": "2026-11-05", "end_date": "2026-11-06"}])
    assert len(card_changes.list_orders(db, bid, include_revoked=False)) == 1

    # 不与任何日期交叠的区间（12 月）同样允许，且不影响 11 月校正
    new_orders = card_changes.register_orders(db, bid, [{
        "old_card": "C002", "new_card": "C003",
        "start_date": "2026-12-01", "end_date": "2026-12-02"}])
    assert len(new_orders) == 1
    corr = card_changes.correct_day(db, bid, "2026-11-01")
    assert corr["day"]["corrected_distinct"] == 1


# ---------------------------------------------------------------------------
# 内置换卡专项样例：有效期交叠 + 链 + 撤单后计数
# ---------------------------------------------------------------------------

def test_change_demo_sample_overlap_chain_and_revoke_counts(app, client):
    db = app.config["GSB_PATHS"].db_path
    bid = post_change_demo_trial(client)
    commit = commit_trial(client, bid)
    assert commit.status_code == 302

    # 试算方案显式保留 card_day_station
    batch = storage.get_batch(db, bid)
    assert "card_day_station" in batch["plan"]["selected"]

    # 一键载入内置换卡样例单据（网页路由，302 到校正视图）
    resp = client.post("/changes/load-demo", data={"batch": bid})
    assert resp.status_code == 302
    assert f"batch={bid}" in resp.headers["Location"]
    assert "correct=1" in resp.headers["Location"] and "#correction" in resp.headers["Location"]

    orders = client.get(f"/api/card-changes?batch={bid}").get_json()["orders"]
    assert len(orders) == 4
    assert all(o["status"] == "active" for o in orders)

    # ---- 2026-11-23：三张单生效，OLD-B→MID-B→NEW-B 链完整且两终端同在西站 ----
    c23 = correction(client, bid, "2026-11-23")
    assert c23["available"] is True
    assert c23["n_orders_effective"] == 3  # OLD-C 单 11-24 才生效
    assert c23["day"] == {"date": "2026-11-23", "trips": 9,
                          "raw_distinct": 7, "corrected_distinct": 4}
    sm23 = station_map(c23)
    assert sm23["中心站"]["trips"] == 6
    assert sm23["中心站"]["raw_distinct"] == 5
    assert sm23["中心站"]["corrected_distinct"] == 4  # OLD-A≡NEW-A；MID-B 链伙伴在外站
    assert sm23["东郊站"] == {"station": "东郊站", "trips": 1, "raw_distinct": 1,
                              "corrected_distinct": 1, "merged_cards": ["OLD-A"]}
    assert sm23["西站"]["trips"] == 2 and sm23["西站"]["raw_distinct"] == 2
    assert sm23["西站"]["corrected_distinct"] == 1  # OLD-B≡NEW-B 经 MID-B 成链
    group_cards = [set(g["cards"]) for g in c23["merged_groups"]]
    assert {"OLD-B", "MID-B", "NEW-B"} in group_cards
    assert {"OLD-A", "NEW-A"} in group_cards

    # ---- 2026-11-24：OLD-B→MID-B 到期；MID-B→NEW-B、OLD-C→NEW-C、A 单仍生效 ----
    c24 = correction(client, bid, "2026-11-24")
    assert c24["n_orders_effective"] == 3
    assert c24["day"] == {"date": "2026-11-24", "trips": 7,
                          "raw_distinct": 7, "corrected_distinct": 4}
    sm24 = station_map(c24)
    assert sm24["中心站"]["trips"] == 5 and sm24["中心站"]["raw_distinct"] == 5
    assert sm24["中心站"]["corrected_distinct"] == 3  # B 链一段 + C 单各合并一次
    assert sm24["东郊站"]["corrected_distinct"] == 1
    assert sm24["西站"]["corrected_distinct"] == 1

    # ---- 撤销 OLD-C→NEW-C 当日单：11-24 计数回退，11-23 不受影响 ----
    c_order = next(o for o in orders if o["old_card"] == "OLD-C")
    rv = client.post(f"/api/card-changes/{c_order['id']}/revoke")
    assert rv.status_code == 200
    assert rv.get_json()["order"]["status"] == "revoked"
    assert rv.get_json()["order"]["revoked_at"]

    c24_after = correction(client, bid, "2026-11-24")
    assert c24_after["day"]["corrected_distinct"] == 5
    assert station_map(c24_after)["中心站"]["corrected_distinct"] == 4
    # 人次始终不变
    assert c24_after["day"]["trips"] == 7
    c23_after = correction(client, bid, "2026-11-23")
    assert c23_after["day"]["corrected_distinct"] == 4

    # 重复撤销被拒
    again = client.post(f"/api/card-changes/{c_order['id']}/revoke")
    assert again.status_code == 400 and "已撤销" in again.get_json()["error"]

    # 校正页（跟随载入跳转的 URL）渲染出合并组与撤单按钮
    page = client.get(f"/query?batch={bid}&date=2026-11-23&correct=1")
    assert page.status_code == 200
    text = page.data.decode("utf-8")
    assert "OLD-B" in text and "MID-B" in text and "撤销" in text


def test_web_form_register_and_revoke_flow_with_flash(client):
    bid = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid)

    resp = client.post("/changes/register", data={
        "batch": bid, "old_card": "C001", "new_card": "C002",
        "start_date": "2026-11-01", "end_date": "2026-11-02",
        "date": "2026-11-01", "correct": "1",
    })
    assert resp.status_code == 302
    loc = resp.headers["Location"]
    assert f"batch={bid}" in loc and "date=2026-11-01" in loc
    assert "correct=1" in loc and "#correction" in loc

    page = client.get(loc)
    assert page.status_code == 200
    assert "换卡单 #1 已登记" in page.data.decode("utf-8") or "已登记并生效" in page.data.decode("utf-8")

    oid = client.get(f"/api/card-changes?batch={bid}").get_json()["orders"][0]["id"]

    # 冲突表单提交：302 回换卡单区，跟随重定向后页面出现退回提示，台账不变
    bad = client.post("/changes/register", data={
        "batch": bid, "old_card": "C001", "new_card": "C003",
        "start_date": "2026-11-01", "end_date": "2026-11-02",
        "date": "2026-11-01", "correct": "1",
    }, follow_redirects=True)
    assert bad.status_code == 200
    assert "登记被退回" in bad.data.decode("utf-8")
    assert len(card_changes.list_orders(
        client.application.config["GSB_PATHS"].db_path, bid, include_revoked=False)) == 1

    # 网页撤销表单：带 correct 上下文跳回校正视图，计数回退
    rv = client.post(f"/changes/{oid}/revoke", data={
        "batch": bid, "date": "2026-11-01", "correct": "1",
    })
    assert rv.status_code == 302
    assert "correct=1" in rv.headers["Location"] and "#correction" in rv.headers["Location"]
    corr = correction(client, bid, "2026-11-01")
    assert corr["day"]["corrected_distinct"] == 2  # C001/C002 恢复为两张卡


# ---------------------------------------------------------------------------
# 留存不足：明确无法校正
# ---------------------------------------------------------------------------

def _commit_plan_batch(app, tmp_path, client, code, selected):
    db = app.config["GSB_PATHS"].db_path
    csv_path = tmp_path / "cross.csv"
    csv_path.write_text(CROSS_CSV, encoding="utf-8")
    loaded = csv_source.load_swipe_csv(csv_path)
    bundle = summarize.build_bundle(loaded.rows)
    plan = summarize.build_plan(bundle, selected, 999, FREQS)
    batch = storage.create_trial(
        db, code=code, source_filename="cross.csv", stored_path=csv_path,
        cap=999, frequencies=FREQS, stats={}, plan=plan)
    storage.commit_batch(db, batch["id"])
    return batch["id"]


def test_correction_unavailable_without_day_station_card_detail(app, client, tmp_path):
    # 批次 1：只有分组汇总（agg_day + agg_full），无任何卡次明细
    b_agg = _commit_plan_batch(app, tmp_path, client, "T-CHG-AGG",
                              ["agg_day", "agg_full"])
    corr = card_changes.correct_day(app.config["GSB_PATHS"].db_path, b_agg, "2026-11-01")
    assert corr["available"] is False and corr["kind"] == "no_detail"
    assert "day_station" in corr["reason"]
    assert "无法校正" in corr["reason"] or "不能校正" in corr["reason"]

    api = client.get(f"/api/correction", query_string={"batch": b_agg, "date": "2026-11-01"})
    assert api.status_code == 200
    assert api.get_json()["available"] is False

    page = client.get(f"/query?batch={b_agg}&date=2026-11-01&correct=1")
    assert page.status_code == 200
    text = page.data.decode("utf-8")
    assert "无法校正" in text and "card_day_station" in text

    # 批次 2：只有 card_day（按日卡次，无分站维度）——同样不能做分站校正
    b_day = _commit_plan_batch(app, tmp_path, client, "T-CHG-DAYCARD", ["card_day"])
    corr2 = correction(client, b_day, "2026-11-01")
    assert corr2["available"] is False and corr2["kind"] == "no_detail"

    # 未指定日期：页面给出引导，API 400
    page_no_date = client.get(f"/query?batch={b_agg}&correct=1")
    assert "请先选择一个日期" in page_no_date.data.decode("utf-8")
    no_date = client.get(f"/api/correction", query_string={"batch": b_agg})
    assert no_date.status_code == 400


# ---------------------------------------------------------------------------
# 批次隔离、并发改单、原子写入
# ---------------------------------------------------------------------------

def test_change_orders_scoped_per_batch_and_other_batch_editable(client):
    bid_a = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid_a)
    bid_b = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid_b)

    api_register(client, bid_a, "C001", "C002", "2026-11-01", "2026-11-02")
    assert client.get(f"/api/card-changes?batch={bid_b}").get_json()["orders"] == []

    # B 批登记一条两跳链（当天 C002→C003→C001），与 A 批互不影响
    api_register(client, bid_b, "C003", "C001", "2026-11-02", "2026-11-02")
    api_register(client, bid_b, "C002", "C003", "2026-11-02", "2026-11-02")

    # A 批的冲突单仍被 A 批台账拦下（证明核对只看本批单据）
    r = api_register(client, bid_a, "C001", "C003", "2026-11-01", "2026-11-02", expect=400)
    assert "多个后卡" in r["error"]

    # B 批 11-02：当天有刷卡的 C001(中心)、C003(西站) 被链合并为 1 人
    cb = correction(client, bid_b, "2026-11-02")
    assert cb["day"]["trips"] == 2 and cb["day"]["raw_distinct"] == 2
    assert cb["day"]["corrected_distinct"] == 1
    # A 批 11-01 仍只有自己的 C001→C002 单效果
    ca = correction(client, bid_a, "2026-11-01")
    assert ca["day"]["corrected_distinct"] == 1
    # 两个批次的单据列表各自独立
    assert len(client.get(f"/api/card-changes?batch={bid_a}").get_json()["orders"]) == 1
    assert len(client.get(f"/api/card-changes?batch={bid_b}").get_json()["orders"]) == 2


def test_concurrent_registration_on_different_batches_all_succeed(app, client):
    """核对换卡单期间其他批次仍可改单：多线程并发写不同批次/不同卡号对。"""
    db = app.config["GSB_PATHS"].db_path
    bid_a = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid_a)
    bid_b = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid_b)

    errors: list[Exception] = []

    def worker(batch_id: int, idx: int) -> None:
        try:
            card_changes.register_orders(db, batch_id, [{
                "old_card": f"OLDX{idx:02d}", "new_card": f"NEWX{idx:02d}",
                "start_date": "2026-11-10", "end_date": "2026-11-12",
            }], created_by="concurrency-test")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = []
    for i in range(8):
        bid = bid_a if i % 2 == 0 else bid_b
        t = threading.Thread(target=worker, args=(bid, i))
        threads.append(t)
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)

    assert errors == [], errors
    assert len(card_changes.list_orders(db, bid_a, include_revoked=False)) == 4
    assert len(card_changes.list_orders(db, bid_b, include_revoked=False)) == 4


def test_bulk_register_atomic_failure_keeps_original_orders(app):
    db = app.config["GSB_PATHS"].db_path
    # 直接构造一个已提交、留存 card_day_station 的批次
    csv_path = Path(__file__).resolve().parent.parent / "demo" / "换卡刷卡样例.csv"
    loaded = csv_source.load_swipe_csv(csv_path)
    bundle = summarize.build_bundle(loaded.rows)
    plan = summarize.build_plan(bundle, ["card_day_station"], 200, FREQS)
    batch = storage.create_trial(
        db, code="T-BULK", source_filename=csv_path.name, stored_path=csv_path,
        cap=200, frequencies=FREQS, stats={}, plan=plan)
    storage.commit_batch(db, batch["id"])
    bid = batch["id"]

    card_changes.register_orders(db, bid, [{
        "old_card": "C001", "new_card": "C002",
        "start_date": "2026-11-01", "end_date": "2026-11-02"}])
    before_ids = [o["id"] for o in card_changes.list_orders(db, bid)]

    # 批量中第一张就与原单冲突、第二张本身合法：整批回滚，两张都不得写入
    with pytest.raises(card_changes.ChangeOrderError, match="多个后卡"):
        card_changes.register_orders(db, bid, [
            {"old_card": "C001", "new_card": "C009",
             "start_date": "2026-11-01", "end_date": "2026-11-01"},
            {"old_card": "C010", "new_card": "C011",
             "start_date": "2026-11-01", "end_date": "2026-11-01"},
        ])
    after = card_changes.list_orders(db, bid)
    assert [o["id"] for o in after] == before_ids
    assert all(o["old_card"] != "C010" for o in after)


# ---------------------------------------------------------------------------
# 状态与输入校验
# ---------------------------------------------------------------------------

def test_register_rejected_for_trial_batch_and_bad_inputs(client):
    bid_trial = post_trial(client, CROSS_CSV, cap=5)  # 不提交
    r = api_register(client, bid_trial, "C001", "C002", "2026-11-01", "2026-11-02", expect=400)
    assert "尚未发布" in r["error"]

    bid = post_trial(client, CROSS_CSV, cap=5)
    commit_trial(client, bid)

    # 起止颠倒
    r = api_register(client, bid, "C001", "C002", "2026-11-05", "2026-11-01", expect=400)
    assert "填反" in r["error"]
    # 坏日期
    r = api_register(client, bid, "C001", "C002", "下周一", "2026-11-02", expect=400)
    assert "日期" in r["error"]
    # 空卡号
    r = client.post("/api/card-changes", json={
        "batch": bid, "old_card": "  ", "new_card": "C002",
        "start_date": "2026-11-01", "end_date": "2026-11-02"})
    assert r.status_code == 400 and "卡号" in r.get_json()["error"]
    # 不存在的批次
    r = api_register(client, 999999, "A", "B", "2026-11-01", "2026-11-02", expect=400)
    assert "不存在" in r["error"]
    # 撤销不存在的单
    r = client.post("/api/card-changes/999999/revoke")
    assert r.status_code == 400


def test_query_page_without_batch_still_renders_changes_hidden(client):
    # 全新临时库（app fixture 每个测试独立 tmp 目录）：无批次时查询页正常
    page = client.get("/query")
    assert page.status_code == 200
    assert "还没有已提交的汇总批次".encode("utf-8") in page.data
