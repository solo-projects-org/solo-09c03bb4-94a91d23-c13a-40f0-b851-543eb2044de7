"""Flask 网页：上传试算、方案确认切换、只读查询、换卡去重、批次留档、JSON API、健康检查。"""
from __future__ import annotations

import os
import shutil
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import (
    Flask, flash, jsonify, redirect, render_template, request, url_for,
)
from werkzeug.utils import secure_filename

from . import card_changes, config, csv_source, storage, summarize


def create_app(data_dir: str | Path | None = None,
               demo_csv: str | Path | None = None,
               secret_key: str | None = None,
               demo_change_csv: str | Path | None = None,
               demo_change_orders_csv: str | Path | None = None) -> Flask:
    app = Flask(__name__)
    paths = config.resolve_paths(
        data_dir=data_dir,
        demo_csv=demo_csv,
        demo_change_csv=demo_change_csv,
        demo_change_orders_csv=demo_change_orders_csv,
    )
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    paths.upload_dir.mkdir(parents=True, exist_ok=True)
    app.config["GSB_PATHS"] = paths
    app.config["MAX_CONTENT_LENGTH"] = config.MAX_UPLOAD_MB * 1024 * 1024
    app.config["SECRET_KEY"] = secret_key or config.load_secret_key(paths)

    storage.init_db(paths.db_path)

    # 模板全局可用的查法元数据
    app.jinja_env.globals["QUERY_META"] = summarize.QUERY_META
    app.jinja_env.globals["QUERY_IDS"] = summarize.QUERY_IDS

    def p() -> config.Paths:
        return app.config["GSB_PATHS"]

    @app.errorhandler(413)
    def too_large(_exc):
        if request.path.startswith("/api/"):
            return jsonify({"ok": False, "error": f"上传文件超过 {config.MAX_UPLOAD_MB}MB 限制"}), 413
        flash(f"上传文件超过 {config.MAX_UPLOAD_MB}MB 限制，请拆分后再试", "error")
        return redirect(url_for("index")), 413

    @app.get("/healthz")
    def healthz():
        active_id = storage.get_active_batch_id(p().db_path)
        return jsonify({"status": "ok", "active_batch_id": active_id})

    # ---------------- 首页：上传 + 参数 + 当前供数状态 + 最近批次 ----------------
    @app.get("/")
    def index():
        db = p().db_path
        active = storage.get_active_batch(db)
        batches = storage.list_batches(db, limit=10)
        return render_template(
            "index.html",
            active=active,
            batches=batches,
            defaults_cap=config.DEFAULT_CAP,
            defaults_freq=config.DEFAULT_FREQUENCIES,
        )

    # ---------------- 试算：解析 CSV + 优化，生成 trial 批次 ----------------
    @app.post("/trial")
    def trial():
        paths = p()
        try:
            cap = summarize.parse_cap(request.form.get("cap"))
            frequencies = {
                q: summarize.parse_frequency(request.form.get(summarize.FREQ_FORM_FIELDS[q]), q)
                for q in summarize.QUERY_IDS
            }
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("index"))

        code = "B" + datetime.now().strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)
        stored_path = paths.upload_dir / f"{code}.csv"
        source_label = code

        source_kind = request.form.get("source") or "upload"
        use_demo = source_kind == "demo"
        use_change_demo = source_kind == "change_demo"
        try:
            if use_demo:
                demo_path = Path(paths.demo_csv)
                if not demo_path.exists():
                    raise csv_source.CsvFormatError(f"内置演示样例不存在：{demo_path}")
                shutil.copyfile(demo_path, stored_path)
                source_label = demo_path.name
            elif use_change_demo:
                # 换卡去重专项样例：小份交接期流水，含旧卡/新卡同日与跨站记录
                change_demo_path = Path(paths.demo_change_csv)
                if not change_demo_path.exists():
                    raise csv_source.CsvFormatError(
                        f"换卡专项样例不存在：{change_demo_path}")
                shutil.copyfile(change_demo_path, stored_path)
                source_label = change_demo_path.name
            else:
                upload = request.files.get("csv")
                if upload is None or not upload.filename:
                    flash("请选择要上传的刷卡 CSV 文件（或使用内置演示样例）", "error")
                    return redirect(url_for("index"))
                filename = secure_filename(upload.filename) or "swipes.csv"
                if not filename.lower().endswith(".csv"):
                    raise csv_source.CsvFormatError("仅支持 .csv 文件")
                upload.save(stored_path)
                source_label = upload.filename

            loaded = csv_source.load_swipe_csv(stored_path)
            bundle = summarize.build_bundle(loaded.rows)
            if use_change_demo:
                # 换卡校正只认 SQLite 留存的当日分站卡次明细；专项样例显式只选
                # card_day_station（该产物单独即可支撑四种查法的合并重去重），
                # 保证提交后查询页可直接登记换卡单并做链合并校正。
                plan = summarize.build_plan(
                    bundle, ["card_day_station"], cap=cap, frequencies=frequencies)
            else:
                plan = summarize.optimize(bundle, cap, frequencies)
            stats = {
                "encoding": loaded.encoding,
                "n_swipes": bundle.n_swipes,
                "n_dates": bundle.n_dates,
                "n_stations": bundle.n_stations,
                "n_cards": bundle.n_cards,
                "blank_lines": loaded.blank_lines,
            }
            batch = storage.create_trial(
                paths.db_path,
                code=code,
                source_filename=source_label,
                stored_path=stored_path,
                cap=cap,
                frequencies=frequencies,
                stats=stats,
                plan=plan,
            )
        except csv_source.CsvFormatError as exc:
            flash(f"CSV 解析失败，未创建试算批次，当前供数批次不受影响：{exc}", "error")
            try:
                stored_path.unlink(missing_ok=True)
            except OSError:
                pass
            return redirect(url_for("index"))
        except Exception as exc:  # noqa: BLE001 - 任何试算异常都不能影响旧批
            flash(f"试算失败，当前供数批次不受影响：{exc}", "error")
            return redirect(url_for("index"))

        return redirect(url_for("trial_detail", batch_id=batch["id"]))

    @app.get("/trial/<int:batch_id>")
    def trial_detail(batch_id: int):
        batch = storage.get_batch(p().db_path, batch_id)
        if batch is None:
            flash("试算批次不存在", "error")
            return redirect(url_for("index"))
        if batch["status"] == "committed":
            return redirect(url_for("query_page", batch=batch_id))
        active = storage.get_active_batch(p().db_path)
        return render_template("trial.html", batch=batch, active=active)

    # ---------------- 提交：事务内物化并切换 ----------------
    @app.post("/commit/<int:batch_id>")
    def commit(batch_id: int):
        try:
            batch = storage.commit_batch(p().db_path, batch_id)
        except Exception as exc:  # noqa: BLE001
            flash(f"{exc} 旧批次继续供数，可修正后重新试算。", "error")
            return redirect(url_for("trial_detail", batch_id=batch_id))
        flash(
            f"批次 {batch['code']} 提交成功：汇总已写入 SQLite，查询范围已切换到本批；"
            "历史批次仍在「批次留档」中可查。",
            "success",
        )
        return redirect(url_for("query_page", batch=batch_id))

    # ---------------- 查询页（只读 SQLite） ----------------
    def _query_args():
        qid = request.args.get("q", "day")
        if qid not in summarize.QUERY_IDS:
            qid = "day"
        date = (request.args.get("date") or "").strip() or None
        station = (request.args.get("station") or "").strip() or None
        return qid, date, station

    @app.get("/query")
    def query_page():
        db = p().db_path
        committed = storage.list_committed_batches(db)
        active = storage.get_active_batch(db)
        active_id = active["id"] if active else None

        batch_id_raw = request.args.get("batch")
        if batch_id_raw:
            try:
                batch_id = int(batch_id_raw)
            except ValueError:
                batch_id = active_id
        else:
            batch_id = active_id

        qid, date, station = _query_args()
        correct_flag = request.args.get("correct") == "1"
        result = None
        selected_batch = storage.get_batch(db, batch_id) if batch_id else None
        if selected_batch is not None and selected_batch["status"] == "committed":
            result = storage.query_summary(db, batch_id, qid, date=date, station=station)
        elif selected_batch is not None:
            flash(f"批次 {selected_batch['code']} 尚未提交，不能查询供数", "warning")

        # 换卡去重：管理单据列表 + 当日校正结果（分站/全日共用同一份单据快照）
        change_orders: list[dict[str, Any]] = []
        correction: dict[str, Any] | None = None
        if selected_batch is not None and selected_batch["status"] == "committed":
            change_orders = card_changes.list_orders(db, selected_batch["id"])
            if correct_flag:
                if not date:
                    correction = {
                        "available": False,
                        "kind": "no_date",
                        "date": "",
                        "reason": "换卡去重按“查询日当天有效”的换卡链计算，请先选择一个日期"
                                  "（单据生效起止含首尾，按日判定）。",
                    }
                else:
                    try:
                        correction = card_changes.correct_day(
                            db, selected_batch["id"], date)
                    except card_changes.ChangeOrderError as exc:
                        correction = {
                            "available": False,
                            "kind": "error",
                            "date": date,
                            "reason": str(exc),
                        }

        return render_template(
            "query.html",
            batches=committed,
            active_id=active_id,
            selected_batch=selected_batch,
            qid=qid,
            current_qid=qid,
            date=date or "",
            station=station or "",
            result=result,
            correct_flag=correct_flag,
            correction=correction,
            change_orders=change_orders,
        )

    @app.get("/api/query")
    def api_query():
        db = p().db_path
        qid, date, station = _query_args()
        batch_id_raw = request.args.get("batch")
        if batch_id_raw:
            try:
                batch_id = int(batch_id_raw)
            except ValueError:
                return jsonify({"ok": False, "error": "batch 参数必须是整数"}), 400
        else:
            active = storage.get_active_batch(db)
            if active is None:
                return jsonify({"ok": False, "error": "尚无已提交批次，请先上传试算并提交"}), 409
            batch_id = active["id"]
        try:
            result = storage.query_summary(db, batch_id, qid, date=date, station=station)
        except storage.StorageError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, **result})

    @app.get("/api/batches")
    def api_batches():
        return jsonify({"ok": True, "batches": storage.list_batches(p().db_path)})

    # ---------------- 换卡单：登记 / 撤销 / 样例载入（网页表单） ----------------
    def _query_redirect(batch_id: int | None, *, date: str | None = None,
                         correct: bool = False, anchor: str = ""):
        if not batch_id:
            return redirect(url_for("query_page"))
        kwargs: dict[str, Any] = {"batch": batch_id}
        if date:
            kwargs["date"] = date
        if correct:
            kwargs["correct"] = "1"
        target = url_for("query_page", **kwargs)
        return redirect(target + (f"#{anchor}" if anchor else ""))

    @app.post("/changes/register")
    def change_register():
        db = p().db_path
        try:
            batch_id = int(request.form.get("batch") or 0)
        except (TypeError, ValueError):
            flash("缺少有效的批次编号，换卡单未登记", "error")
            return redirect(url_for("query_page"))
        form_date = (request.form.get("date") or "").strip() or None
        keep_correct = request.form.get("correct") == "1"
        payload = {
            "old_card": request.form.get("old_card", ""),
            "new_card": request.form.get("new_card", ""),
            "start_date": request.form.get("start_date", ""),
            "end_date": request.form.get("end_date", ""),
        }
        try:
            orders = card_changes.register_orders(
                db, batch_id, [payload], created_by="web-form")
        except card_changes.ChangeOrderError as exc:
            # 核对退回：事务已回滚，原单全部沿用；回到查询页换卡单区
            flash(f"换卡单登记被退回，本次未写入、原单据保持不变：{exc}", "error")
            return _query_redirect(batch_id, date=form_date, correct=keep_correct,
                                   anchor="changes")
        order = orders[0]
        flash(
            f"换卡单 #{order['id']} 已登记并生效：{order['old_card']} → {order['new_card']}，"
            f"有效期 {order['start_date']} 至 {order['end_date']}（含首尾）。"
            "已按登记时台账逐天核对前卡/后卡与链路；可在查询页选该起始日勾选校正查看。",
            "success",
        )
        return _query_redirect(batch_id, date=order["start_date"],
                               correct=True, anchor="correction")

    @app.post("/changes/<int:order_id>/revoke")
    def change_revoke(order_id: int):
        db = p().db_path
        form_date = (request.form.get("date") or "").strip() or None
        keep_correct = request.form.get("correct") == "1"
        try:
            order = card_changes.revoke_order(db, order_id)
        except card_changes.ChangeOrderError as exc:
            existing = card_changes.get_order(db, order_id)
            bid = existing["batch_id"] if existing else None
            flash(f"撤销换卡单失败：{exc}", "error")
            return _query_redirect(bid, date=form_date, correct=keep_correct,
                                   anchor="changes")
        flash(
            f"换卡单 #{order_id}（{order['old_card']} → {order['new_card']}）已撤销；"
            "之后查询不再沿该单合并，计数按剩余有效单据立即重算。",
            "success",
        )
        return _query_redirect(int(order["batch_id"]), date=form_date,
                               correct=keep_correct, anchor="correction")

    @app.post("/changes/load-demo")
    def change_load_demo():
        db = p().db_path
        try:
            batch_id = int(request.form.get("batch") or 0)
        except (TypeError, ValueError):
            flash("缺少有效的批次编号，样例换卡单未载入", "error")
            return redirect(url_for("query_page"))
        orders_csv = Path(p().demo_change_orders_csv)
        try:
            items = card_changes.load_change_orders_csv(orders_csv)
            inserted = card_changes.register_orders(
                db, batch_id, items, created_by="demo-sample")
        except (card_changes.ChangeOrderError, OSError) as exc:
            flash(f"换卡样例载入失败，本次未写入、原单据保持不变：{exc}", "error")
            return _query_redirect(batch_id, anchor="changes")
        first_day = min(o["start_date"] for o in inserted)
        flash(
            f"已从 {orders_csv.name} 载入 {len(inserted)} 张换卡样例单（全部通过逐天核对）。"
            f"已为你打开 {first_day} 的换卡校正视图；也可在下方单据表撤销任意一张核对计数变化。",
            "success",
        )
        return _query_redirect(batch_id, date=first_day, correct=True,
                               anchor="correction")

    # ---------------- 换卡去重 JSON API ----------------
    def _resolve_batch_id_for_api():
        raw = request.args.get("batch")
        if raw:
            try:
                return int(raw), None
            except ValueError:
                return None, "batch 参数必须是整数"
        active = storage.get_active_batch(p().db_path)
        if active is None:
            return None, "尚无已提交批次，请先上传试算并提交"
        return active["id"], None

    @app.get("/api/card-changes")
    def api_card_changes_list():
        batch_id, err = _resolve_batch_id_for_api()
        if err:
            return jsonify({"ok": False, "error": err}), 400 if "整数" in err else 409
        include_revoked = request.args.get("include_revoked", "1") != "0"
        orders = card_changes.list_orders(p().db_path, batch_id,
                                          include_revoked=include_revoked)
        return jsonify({"ok": True, "batch_id": batch_id, "orders": orders})

    @app.post("/api/card-changes")
    def api_card_changes_create():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            payload = request.form.to_dict()
        try:
            batch_id = int(payload.get("batch") or 0)
            orders = card_changes.register_orders(p().db_path, batch_id, [payload])
        except (TypeError, ValueError) as exc:
            return jsonify({"ok": False, "error": f"batch 参数必须是整数：{exc}"}), 400
        except card_changes.ChangeOrderError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "order": orders[0]}), 201

    @app.post("/api/card-changes/<int:order_id>/revoke")
    def api_card_changes_revoke(order_id: int):
        try:
            order = card_changes.revoke_order(p().db_path, order_id)
        except card_changes.ChangeOrderError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify({"ok": True, "order": order})

    @app.get("/api/correction")
    def api_correction():
        batch_id, err = _resolve_batch_id_for_api()
        if err:
            return jsonify({"ok": False, "error": err}), 400 if "整数" in err else 409
        date = (request.args.get("date") or "").strip()
        if not date:
            return jsonify({"ok": False, "error": "date 参数必填（YYYY-MM-DD，换卡链按日生效）"}), 400
        try:
            correction = card_changes.correct_day(p().db_path, batch_id, date)
        except card_changes.ChangeOrderError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        # 缺少当日分站卡次留存等情况是“可预期的无法校正”，与 covered:false 同口径 200
        return jsonify({"ok": True, **correction})

    # ---------------- 批次留档 ----------------
    @app.get("/batches")
    def batches_page():
        db = p().db_path
        all_batches = storage.list_batches(db, limit=200)
        active_id = storage.get_active_batch_id(db)
        return render_template("batches.html", batches=all_batches, active_id=active_id)

    return app


# gunicorn / flask 入口：app.web:app
app = create_app()


if __name__ == "__main__":
    # 本地直接运行：python -m app.web
    app.run(host="0.0.0.0", port=int(os.environ.get("GSB_PORT", "8000")),
            debug=False)
