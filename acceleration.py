"""One-time backfill that turns on the materialised price cache.

The accelerated commit path (``db.create_batch``) validates against and
updates ``current_prices`` instead of replaying the whole ledger, and the undo
engine refreshes that cache after a successful recovery.

Enabling on an existing database is a three-step dance so that normal work
never stops:

1. a short write transaction marks ``acceleration_state`` as ``preparing``
   and hands out a preparation token;
2. a read-only SQLite snapshot replays the ledger once at a frozen watermark
   (in WAL mode writers are not blocked by this reader);
3. a short write transaction applies only the batches committed after the
   snapshot and atomically flips the state to ``enabled`` together with the
   first full ``current_prices`` snapshot.

Commits keep using the legacy replay path while the status is ``preparing``,
``failed`` or ``disabled``, so a failed or interrupted preparation never
blocks normal pricing.  If a recovery (undo) succeeds while preparing, the
finalisation sees the changed ``undo_results`` count and restarts from a
fresh snapshot; the enabled prices therefore always include every change
that took effect before the switch.
"""
from __future__ import annotations

import os
import sqlite3
import time
from typing import Any, Callable

import db

PauseHook = Callable[[str], None]


class _RetrySnapshot(Exception):
    """An undo landed during preparation: take a fresh snapshot."""


class _Superseded(Exception):
    """Another preparation (or a completed one) owns the state now."""


def _snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read a consistent price snapshot without blocking writers (WAL)."""
    conn.execute("BEGIN")
    try:
        watermark = int(
            conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM batches").fetchone()["m"]
        )
        undo_count = int(
            conn.execute("SELECT COUNT(*) AS n FROM undo_results").fetchone()["n"]
        )
        prices = db.replay_prices(conn, max_batch_id=watermark)
        return {"watermark": watermark, "undo_count": undo_count, "prices": prices}
    finally:
        try:
            conn.execute("COMMIT")
        except sqlite3.Error:
            conn.execute("ROLLBACK")


def _begin_preparation(conn: sqlite3.Connection) -> tuple[int, int] | None:
    """Mark the database as preparing.  Returns ``(token, watermark)``."""
    with db.write_transaction(conn):
        state = db.acceleration_state(conn)
        if state["status"] == "enabled":
            return None
        token = int(state["prep_token"]) + 1
        watermark = int(
            conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM batches").fetchone()["m"]
        )
        conn.execute(
            "UPDATE acceleration_state SET status = 'preparing', prep_token = ?, "
            "watermark_batch_id = ?, started_at = ?, enabled_at = NULL, last_error = NULL "
            "WHERE id = 1",
            (token, watermark, db.utc_now()),
        )
        return token, watermark


def _mark_failed(db_path: str | os.PathLike[str], token: int, message: str) -> None:
    """Record a failure only if this preparation still owns the state."""
    try:
        conn = db.connect(db_path)
    except sqlite3.Error:
        return
    try:
        with db.write_transaction(conn):
            state = db.acceleration_state(conn)
            if state["status"] == "preparing" and int(state["prep_token"]) == token:
                conn.execute(
                    "UPDATE acceleration_state SET status = 'failed', last_error = ? "
                    "WHERE id = 1",
                    (message[:500],),
                )
    except sqlite3.Error:
        pass
    finally:
        conn.close()


def _finalise(
    conn: sqlite3.Connection, token: int, snapshot: dict[str, Any]
) -> dict[str, Any]:
    """Apply the post-snapshot delta and switch to the accelerated cache."""
    with db.write_transaction(conn):
        state = db.acceleration_state(conn)
        if state["prep_token"] != token or state["status"] != "preparing":
            raise _Superseded()
        undo_count = int(
            conn.execute("SELECT COUNT(*) AS n FROM undo_results").fetchone()["n"]
        )
        if undo_count != snapshot["undo_count"]:
            # An undo succeeded after our snapshot: its recalculation is a
            # whole-ledger event, so the delta trick is no longer valid.
            raise _RetrySnapshot()

        product_rows = db.products(conn)
        watermark = snapshot["watermark"]
        now_max = int(
            conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM batches").fetchone()["m"]
        )
        prices = dict(snapshot["prices"])
        if now_max > watermark:
            # Batches committed while the snapshot was being read: only this
            # delta is replayed, not the entire history.
            prices = db.replay_prices(
                conn,
                base_prices=prices,
                min_batch_id=watermark + 1,
                max_batch_id=now_max,
            )
        negative = db.negative_prices(prices, product_rows)
        if negative:
            # Defensive: every committed batch was validated against a
            # non-negative result, so this indicates a broken cache history.
            raise _RetrySnapshot()

        enabled_at = db.utc_now()
        db.write_current_prices(conn, prices, enabled_at)
        conn.execute(
            "UPDATE acceleration_state SET status = 'enabled', watermark_batch_id = ?, "
            "enabled_at = ?, last_error = NULL WHERE id = 1",
            (now_max, enabled_at),
        )
        return {
            "status": "enabled",
            "watermark_batch_id": now_max,
            "enabled_at": enabled_at,
            "prices": prices,
        }


def enable(
    db_path: str | os.PathLike[str],
    *,
    pause_hook: PauseHook | None = None,
    attempts: int = db.ACCELERATION_PREPARE_ATTEMPTS,
) -> dict[str, Any]:
    """Backfill ``current_prices`` and enable the fast commit path.

    Safe to call repeatedly and safe to call while another preparation is
    running or a previous one was interrupted: the newest call takes over the
    preparing state, older ones stop before touching prices.
    """
    pause = pause_hook or (lambda phase: None)
    started = time.monotonic()

    try:
        db.ensure_acceleration_tables(db_path)
        conn = db.connect(db_path)
        try:
            began = _begin_preparation(conn)
            if began is None:
                state = db.acceleration_state(conn)
                return {
                    "status": "already_enabled",
                    "watermark_batch_id": state["watermark_batch_id"],
                    "enabled_at": state["enabled_at"],
                    "message": "提速已启用，无需重复准备。",
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                }
            token, _watermark = began
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001 - report a clean failure
        message = f"提速准备失败：{exc}"
        return {
            "status": "failed",
            "message": message + "；仍可按原流程调价，也可重新准备。",
            "last_error": str(exc),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    try:
        for _attempt in range(max(1, attempts)):
            read_conn = db.connect(db_path)
            try:
                snapshot = _snapshot(read_conn)
            finally:
                read_conn.close()
            pause("snapshot")

            write_conn = db.connect(db_path)
            try:
                try:
                    result = _finalise(write_conn, token, snapshot)
                except _RetrySnapshot:
                    # An undo changed the effective prices mid-preparation;
                    # take a new snapshot and try again.
                    pause("retry")
                    continue
            finally:
                write_conn.close()
            result["message"] = "提速已启用：后续提交与回执只读取现价缓存。"
            result["elapsed_ms"] = int((time.monotonic() - started) * 1000)
            return result
    except _Superseded:
        conn = db.connect(db_path)
        try:
            state = db.acceleration_state(conn)
        finally:
            conn.close()
        return {
            "status": "superseded",
            "watermark_batch_id": state["watermark_batch_id"],
            "message": "另一次提速准备已接管，本次准备未改动现价。",
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - surfaced to the operator
        message = f"提速准备失败：{exc}"
        _mark_failed(db_path, token, message)
        return {
            "status": "failed",
            "message": message + "；仍可按原流程调价，也可重新准备。",
            "last_error": str(exc),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    message = "提速准备多次遇到撤销，未能取得稳定快照；仍可按原流程调价，也可重新准备。"
    _mark_failed(db_path, token, message)
    return {
        "status": "failed",
        "message": message,
        "last_error": "snapshot changed during every attempt",
        "elapsed_ms": int((time.monotonic() - started) * 1000),
    }
