"""Flask app: sample price list, batch pricing, and undo/recovery page."""
from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

from flask import Flask, jsonify, request, render_template, redirect, url_for, flash

import db
import recovery
from acceleration import enable as enable_acceleration

APP_DIR = Path(__file__).resolve().parent


def create_app(test_config: dict | None = None) -> Flask:
    app = Flask(__name__)
    app.config.update(
        DATABASE=os.environ.get("DATABASE", str(APP_DIR / "data" / "prices.db")),
        SECRET_KEY=os.environ.get("SECRET_KEY", "sample-only-secret"),
        JSON_AS_ASCII=False,
    )
    if test_config:
        app.config.update(test_config)

    db.init_db(app.config["DATABASE"])

    @app.template_filter("cents")
    def cents_filter(value: int) -> str:
        """Render integer cents as yuan with two decimals; never float math."""
        sign = "-" if value < 0 else ""
        value = abs(int(value))
        return f"{sign}¥{value // 100}.{value % 100:02d}"

    @app.template_filter("signed_cents")
    def signed_cents_filter(value: int) -> str:
        return f"{'+' if value > 0 else ''}{cents_filter(value)}"

    def database() -> str:
        return app.config["DATABASE"]

    def render_index(undo_result: dict | None = None, batch_id: int | None = None,
                     accel_result: dict | None = None):
        snapshot = db.state_snapshot(database())
        # Only expose the first successful undo result from the cache; a
        # cached re-submission must show the same before/after numbers.
        return render_template(
            "index.html",
            products=snapshot["products"],
            batches=snapshot["batches"],
            undo_success_batch_id=snapshot["undo_success_batch_id"],
            acceleration=snapshot["acceleration"],
            attempts=recovery.undo_attempts(database()),
            undo_result=undo_result,
            accel_result=accel_result,
        )

    # ---- HTML pages -----------------------------------------------------
    @app.get("/")
    def index():
        return render_index()

    @app.post("/pricing")
    def submit_pricing():
        form = request.form
        mode = form.get("mode", "")
        product_ids = form.getlist("product_ids")
        title = form.get("title", "")
        amount_raw = form.get("amount_cents", "")
        try:
            if not product_ids:
                raise db.ValidationError("请至少选择一个商品。")
            try:
                ids = [int(pid) for pid in product_ids]
            except ValueError:
                raise db.ValidationError("商品编号必须是整数。")
            result = db.create_batch(
                database(),
                title=title,
                mode=mode,
                product_ids=ids,
                amount_cents=amount_raw,
            )
        except db.ValidationError as exc:
            flash(exc.message, "error")
            if exc.details.get("negative_prices"):
                for item in exc.details["negative_prices"]:
                    flash(
                        f"{item['name']}（{item['sku']}）提交后将为 {item['price_cents']} 分（负数）。",
                        "error",
                    )
            return redirect(url_for("index"))
        flash(
            f"已提交批次 #{result['batch_id']}（{result['title']}），"
            f"涉及 {result['adjustment_count']} 个商品。",
            "success",
        )
        return redirect(url_for("index", batch=result["batch_id"]))

    @app.post("/undo/<int:batch_id>")
    def undo(batch_id: int):
        try:
            pause_ms = max(0, min(int(request.form.get("pause_ms", "0") or 0), 5000))
        except ValueError:
            pause_ms = 0

        def pause(_phase: str) -> None:
            if pause_ms:
                time.sleep(pause_ms / 1000)

        try:
            result, _status = recovery.undo_batch(database(), batch_id, pause_hook=pause)
        except db.ValidationError as exc:
            flash(exc.message, "error")
            return render_index(batch_id=batch_id)
        category = {
            "success": "success",
            "cached": "info",
            "rolled_back": "error",
            "rejected": "error",
        }.get(result["status"], "info")
        flash(result.get("cache_note") or result.get("message", ""), category)
        return render_index(undo_result=result, batch_id=batch_id)

    @app.post("/accelerate")
    def accelerate():
        """Operator action on the original page: backfill the fast path."""
        try:
            pause_ms = max(0, min(int(request.form.get("pause_ms", "0") or 0), 5000))
        except ValueError:
            pause_ms = 0

        result = enable_acceleration(
            database(),
            pause_hook=lambda phase: time.sleep(pause_ms / 1000) if pause_ms else None,
        )
        category = {
            "enabled": "success",
            "already_enabled": "info",
            "failed": "error",
            "superseded": "info",
        }.get(result["status"], "info")
        flash(result.get("message", ""), category)
        return render_index(accel_result=result)

    # ---- JSON API, useful for scripting and the test suite --------------
    @app.get("/api/state")
    def api_state():
        return jsonify(db.state_snapshot(database()))

    @app.post("/api/batches")
    def api_create_batch():
        payload = request.get_json(silent=True) or {}
        try:
            result = db.create_batch(
                database(),
                title=payload.get("title"),
                mode=payload.get("mode", ""),
                product_ids=payload.get("product_ids") or [],
                amount_cents=payload.get("amount_cents"),
                items=payload.get("items"),
            )
        except db.ValidationError as exc:
            return jsonify({"error": exc.message, **exc.details}), exc.http_status
        return jsonify(result), 201

    @app.post("/api/undo/<int:batch_id>")
    def api_undo(batch_id: int):
        payload = request.get_json(silent=True) or {}
        try:
            pause_ms = max(0, min(int(payload.get("pause_ms", 0) or 0), 5000))
        except (TypeError, ValueError):
            pause_ms = 0

        def pause(_phase: str) -> None:
            if pause_ms:
                time.sleep(pause_ms / 1000)

        try:
            result, status = recovery.undo_batch(
                database(), batch_id, pause_hook=pause
            )
        except db.ValidationError as exc:
            return jsonify({"error": exc.message, **exc.details}), exc.http_status
        return jsonify(result), status

    @app.get("/api/undo-attempts")
    def api_attempts():
        return jsonify({"attempts": recovery.undo_attempts(database(), limit=50)})

    @app.post("/api/accelerate")
    def api_accelerate():
        payload = request.get_json(silent=True) or {}
        try:
            pause_ms = max(0, min(int(payload.get("pause_ms", 0) or 0), 5000))
        except (TypeError, ValueError):
            pause_ms = 0
        result = enable_acceleration(
            database(),
            pause_hook=lambda phase: time.sleep(pause_ms / 1000) if pause_ms else None,
        )
        status = 200 if result["status"] in ("enabled", "already_enabled") else 409
        return jsonify(result), status

    @app.get("/api/acceleration")
    def api_acceleration():
        conn = db.connect(database())
        try:
            return jsonify(db.acceleration_state(conn))
        finally:
            conn.close()

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")), debug=False)
