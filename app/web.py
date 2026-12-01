"""Flask 网页：上传试算、方案确认切换、只读查询、批次留档、JSON API、健康检查。"""
from __future__ import annotations

import os
import shutil
import secrets
from datetime import datetime
from pathlib import Path

from flask import (
    Flask, flash, jsonify, redirect, render_template, request, url_for,
)
from werkzeug.utils import secure_filename

from . import config, csv_source, storage, summarize


def create_app(data_dir: str | Path | None = None,
               demo_csv: str | Path | None = None,
               secret_key: str | None = None) -> Flask:
    app = Flask(__name__)
    paths = config.resolve_paths(data_dir=data_dir, demo_csv=demo_csv)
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

        use_demo = request.form.get("source") == "demo"
        try:
            if use_demo:
                demo_path = Path(paths.demo_csv)
                if not demo_path.exists():
                    raise csv_source.CsvFormatError(f"内置演示样例不存在：{demo_path}")
                shutil.copyfile(demo_path, stored_path)
                source_label = demo_path.name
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
        result = None
        selected_batch = storage.get_batch(db, batch_id) if batch_id else None
        if selected_batch is not None and selected_batch["status"] == "committed":
            result = storage.query_summary(db, batch_id, qid, date=date, station=station)
        elif selected_batch is not None:
            flash(f"批次 {selected_batch['code']} 尚未提交，不能查询供数", "warning")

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
