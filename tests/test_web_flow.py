"""端到端 Web/存储流程测试：

1. 上传→试算→提交→API/页面查询，跨站去重口径正确（含卡次合并路由）；
2. 直接物化分组汇总/部分产物，验证直读路由与“无法供数”标记；
3. 坏 CSV 试算失败，旧批照常取数；
4. 提交事务注入故障 → 回滚、旧 active 不变、失败批次留痕；之后新批成功切换且旧批仍可查；
5. 内置演示样例全流程与四查法人次对账。
"""
import csv
import io

import pytest

from app import csv_source, storage, summarize

from conftest import BAD_HEADER_CSV, CROSS_CSV, DEMO_CSV, FREQS, api_query, commit_trial, post_trial


def _dict_rows(resp_json, key):
    return {r[key]: r for r in resp_json["rows"]}


def test_web_full_flow_cross_station_merge_routes(client):
    """cap=5 时最优组合是 card_day_station 单产物（5 行），四种查法都走合并重去重。"""
    bid = post_trial(client, CROSS_CSV, cap=5)
    resp = commit_trial(client, bid)
    assert resp.status_code == 302
    assert f"/query?batch={bid}" in resp.headers["Location"]

    day = api_query(client, bid, "day")
    assert day["covered"] is True
    assert day["route"]["artifact"] == "card_day_station"
    assert day["route"]["mode"] == "merge_rededup"
    day_by_date = _dict_rows(day, "date")
    assert day_by_date["2026-11-01"] == {"date": "2026-11-01", "station": "",
                                         "trips": 3, "distinct_cards": 2}
    assert day_by_date["2026-11-02"]["trips"] == 2
    assert day_by_date["2026-11-02"]["distinct_cards"] == 2

    station = api_query(client, bid, "station")
    st = _dict_rows(station, "station")
    assert st["中心站"]["trips"] == 3 and st["中心站"]["distinct_cards"] == 2
    assert st["东郊站"]["trips"] == 1 and st["东郊站"]["distinct_cards"] == 1
    assert st["西站"]["distinct_cards"] == 1

    ds = api_query(client, bid, "day_station")
    ds_map = {(r["date"], r["station"]): r for r in ds["rows"]}
    assert ds_map[("2026-11-01", "中心站")]["distinct_cards"] == 2
    assert ds_map[("2026-11-01", "东郊站")]["distinct_cards"] == 1

    full = api_query(client, bid, "full")
    assert full["rows"][0]["trips"] == 5
    assert full["rows"][0]["distinct_cards"] == 3

    # 过滤参数生效
    filtered = api_query(client, bid, "day", date="2026-11-01")
    assert len(filtered["rows"]) == 1 and filtered["rows"][0]["trips"] == 3

    # 页面可渲染且包含结果
    page = client.get(f"/query?batch={bid}&q=day")
    assert page.status_code == 200
    assert "跨站" .encode() in page.data or "重新去重".encode() in page.data


def test_direct_agg_routes_partial_coverage_and_unavailable_marker(app, client, tmp_path):
    db = app.config["GSB_PATHS"].db_path
    csv_path = tmp_path / "cross.csv"
    csv_path.write_text(CROSS_CSV, encoding="utf-8")
    loaded = csv_source.load_swipe_csv(csv_path)
    bundle = summarize.build_bundle(loaded.rows)

    # 批次 1：四个分组汇总全选 → 全部直读
    plan_all = summarize.build_plan(
        bundle, ["agg_day", "agg_station", "agg_day_station", "agg_full"], 999, FREQS)
    b1 = storage.create_trial(
        db, code="T-AGG-ALL", source_filename="cross.csv", stored_path=csv_path,
        cap=999, frequencies=FREQS, stats={}, plan=plan_all)
    storage.commit_batch(db, b1["id"])

    day = storage.query_summary(db, b1["id"], "day")
    assert day["covered"] and day["route"]["mode"] == "direct"
    assert day["rows"][0]["trips"] == 3 and day["rows"][0]["distinct_cards"] == 2
    full = storage.query_summary(db, b1["id"], "full")
    assert full["rows"][0] == {"date": "", "station": "", "trips": 5, "distinct_cards": 3}

    # 批次 2：只存全量分组 → 只有查全量可供数
    plan_full = summarize.build_plan(bundle, ["agg_full"], 1, FREQS)
    b2 = storage.create_trial(
        db, code="T-FULL-ONLY", source_filename="cross.csv", stored_path=csv_path,
        cap=1, frequencies=FREQS, stats={}, plan=plan_full)
    storage.commit_batch(db, b2["id"])

    missing_day = storage.query_summary(db, b2["id"], "day")
    assert missing_day["covered"] is False and missing_day["route"] is None
    assert "未覆盖" in missing_day["reason"]
    assert storage.query_summary(db, b2["id"], "full")["covered"] is True

    # 网页与 API 都明确标注无法供数
    page = client.get(f"/query?batch={b2['id']}&q=day")
    assert page.status_code == 200
    assert "无法供数".encode("utf-8") in page.data
    api = client.get(f"/api/query?batch={b2['id']}&q=day").get_json()
    assert api["ok"] is True and api["covered"] is False

    # 批次 3：卡次明细组合 card_day + card_station + card_full
    # 按日/按站/全量走合并重去重；按日分站无产物覆盖
    plan_cards = summarize.build_plan(
        bundle, ["card_day", "card_station", "card_full"], 999, FREQS)
    b3 = storage.create_trial(
        db, code="T-CARDS-MERGE", source_filename="cross.csv", stored_path=csv_path,
        cap=999, frequencies=FREQS, stats={}, plan=plan_cards)
    storage.commit_batch(db, b3["id"])

    d3 = storage.query_summary(db, b3["id"], "day")
    assert d3["route"]["artifact"] == "card_day"
    day_map = {r["date"]: r for r in d3["rows"]}
    assert day_map["2026-11-01"]["distinct_cards"] == 2  # C001 跨两站仍为 1 人
    s3 = storage.query_summary(db, b3["id"], "station")
    st_map = {r["station"]: r for r in s3["rows"]}
    assert st_map["中心站"]["distinct_cards"] == 2
    assert storage.query_summary(db, b3["id"], "day_station")["covered"] is False
    f3 = storage.query_summary(db, b3["id"], "full")
    assert f3["rows"][0]["distinct_cards"] == 3 and f3["rows"][0]["trips"] == 5


def test_bad_csv_trial_failure_keeps_old_batch_servable(client):
    bid_a = post_trial(client, CROSS_CSV, cap=4)
    commit_trial(client, bid_a)
    assert client.get("/healthz").get_json()["active_batch_id"] == bid_a

    # 表头缺列 → 试算失败，重定向回首页并带错误提示
    resp = client.post(
        "/trial",
        data={"cap": "100", "freq_day": "1", "freq_station": "1",
              "freq_day_station": "1", "freq_full": "1", "source": "upload",
              "csv": (io.BytesIO(BAD_HEADER_CSV.encode("utf-8")), "bad.csv")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith("/")

    # 默认查询仍是旧批 A，数据准确
    day = client.get("/api/query?q=day").get_json()
    assert day["ok"] is True and day["batch"]["id"] == bid_a
    assert _dict_rows(day, "date")["2026-11-01"]["distinct_cards"] == 2

    # 批次列表里没有因坏 CSV 产生的记录
    batches = client.get("/api/batches").get_json()["batches"]
    assert [b["id"] for b in batches] == [bid_a]

    # 查询页与首页仍正常
    assert client.get("/query").status_code == 200
    assert client.get("/").status_code == 200


def test_commit_failure_rolls_back_and_old_batch_keeps_serving_then_recovery(app, client, monkeypatch):
    db = app.config["GSB_PATHS"].db_path

    # 旧批 A 先提交并成为当前供数
    bid_a = post_trial(client, CROSS_CSV, cap=4)
    commit_trial(client, bid_a)
    assert client.get("/healthz").get_json()["active_batch_id"] == bid_a
    old_full = api_query(client, bid_a, "full")["rows"][0]
    assert old_full == {"date": "", "station": "", "trips": 5, "distinct_cards": 3}

    # 新批 B1 试算完成（尚未提交）
    bid_bad = post_trial(client, CROSS_CSV.replace("中心站", "新站"), cap=4)

    # 注入提交期故障：先写一行再抛错，验证事务回滚
    def boom(conn, batch_id, selected, bundle):
        conn.execute(
            "INSERT INTO agg_groups(batch_id, granularity, dim_date, dim_station, trips, distinct_cards) "
            "VALUES (?, 'full', '', '', 999, 999)", (batch_id,))
        raise RuntimeError("注入的提交故障")

    monkeypatch.setattr(storage, "materialize_selected_rows", boom)
    resp = commit_trial(client, bid_bad)
    assert resp.status_code == 302
    assert resp.headers["Location"].endswith(f"/trial/{bid_bad}")

    # active 指针仍是 A；健康检查与默认取数都是 A
    assert client.get("/healthz").get_json()["active_batch_id"] == bid_a
    cur = client.get("/api/query?q=full").get_json()
    assert cur["batch"]["id"] == bid_a
    assert cur["rows"][0]["trips"] == 5 and cur["rows"][0]["distinct_cards"] == 3

    # 故障批被标记 failed 且没有任何汇总行落库（插入的那行也回滚）
    failed = storage.get_batch(db, bid_bad)
    assert failed["status"] == "failed"
    assert "注入的提交故障" in (failed["error"] or "")
    assert storage.summary_row_counts(db, bid_bad) == {}
    with storage.db_conn(db) as conn:
        n = conn.execute("SELECT COUNT(*) AS n FROM agg_groups WHERE batch_id=?", (bid_bad,)).fetchone()["n"]
    assert n == 0

    # 撤销故障注入后，新建试算批 B2 并成功切换
    monkeypatch.undo()
    bid_ok = post_trial(client, CROSS_CSV, cap=100,
                        freqs={"day": 50.0, "station": 50.0, "day_station": 50.0, "full": 50.0})
    resp2 = commit_trial(client, bid_ok)
    assert resp2.status_code == 302
    assert f"/query?batch={bid_ok}" in resp2.headers["Location"]
    assert client.get("/healthz").get_json()["active_batch_id"] == bid_ok

    # 默认查询切到 B2
    now = client.get("/api/query?q=day_station").get_json()
    assert now["batch"]["id"] == bid_ok and now["covered"] is True
    # 旧批 A 仍留存且可按 batch 参数查询（旧批照常可查）
    old = api_query(client, bid_a, "day")
    assert old["batch"]["id"] == bid_a
    assert _dict_rows(old, "date")["2026-11-01"]["distinct_cards"] == 2
    # 留档页同时能看到 A、失败 B1、成功 B2
    page = client.get("/batches")
    assert page.status_code == 200
    text = page.data.decode("utf-8")
    assert "失败" in text and "当前供数" in text


def test_demo_sample_end_to_end_reconciliation(client):
    """内置演示样例一键试算→提交；四查法人次必须与原始行数对账一致。"""
    bid = post_trial(client, demo=True, cap=200)
    commit_trial(client, bid)

    plan = client.get(f"/trial/{bid}")  # 已提交会重定向到查询页
    assert plan.status_code == 302

    q_day = api_query(client, bid, "day")
    q_st = api_query(client, bid, "station")
    q_ds = api_query(client, bid, "day_station")
    q_full = api_query(client, bid, "full")
    assert all(q["covered"] for q in (q_day, q_st, q_ds, q_full))

    total = q_full["rows"][0]["trips"]
    assert total == 569
    assert q_full["rows"][0]["distinct_cards"] == 78
    assert sum(r["trips"] for r in q_day["rows"]) == total
    assert sum(r["trips"] for r in q_st["rows"]) == total
    assert sum(r["trips"] for r in q_ds["rows"]) == total
    assert len(q_day["rows"]) == 7
    assert len(q_st["rows"]) == 5
    assert len(q_ds["rows"]) == 35

    # 独立用标准库核对 2026-11-23 的跨站去重：C0001/C0002 同日跨站只算一次
    with DEMO_CSV.open(encoding="utf-8-sig", newline="") as f:
        demo_rows = list(csv.DictReader(f))
    day_cards = {r["卡片代号"] for r in demo_rows if r["日期"] == "2026-11-23"}
    ds_distinct_sum_1123 = sum(
        r["distinct_cards"] for r in q_ds["rows"] if r["date"] == "2026-11-23")
    day_1123 = next(r for r in q_day["rows"] if r["date"] == "2026-11-23")
    assert day_1123["distinct_cards"] == len(day_cards)
    # 分站去重人数之和 ≥ 按日去重人数（跨站同卡被分站重复计数）
    assert ds_distinct_sum_1123 >= day_1123["distinct_cards"]
    assert ds_distinct_sum_1123 > day_1123["distinct_cards"]  # 演示数据确有跨站同卡

    # 首页与查询页渲染正常
    assert client.get("/").status_code == 200
    qpage = client.get(f"/query?batch={bid}&q=station")
    assert qpage.status_code == 200 and "中心站".encode("utf-8") in qpage.data
