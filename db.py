"""SQLite persistence and the append-only price ledger.

Money is always an integer number of cents.  The current price of a product is
derived by replaying every committed adjustment batch in ledger order; undoing
a batch only flips its status to ``revoked``, it never deletes rows.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
    id INTEGER PRIMARY KEY,
    sku TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    base_price_cents INTEGER NOT NULL CHECK (base_price_cents >= 0),
    sort_order INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'committed'
        CHECK (status IN ('committed', 'revoked')),
    created_at TEXT NOT NULL,
    revoked_at TEXT,
    seeded INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS adjustments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    product_id INTEGER NOT NULL REFERENCES products(id),
    op TEXT NOT NULL CHECK (op IN ('set', 'delta')),
    value_cents INTEGER NOT NULL,
    UNIQUE (batch_id, product_id)
);

CREATE TABLE IF NOT EXISTS undo_results (
    batch_id INTEGER PRIMARY KEY REFERENCES batches(id),
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- The sample database permits exactly one successful undo.  The foreign-key
-- primary key plus this expression index enforces the cap even under races.
CREATE UNIQUE INDEX IF NOT EXISTS undo_results_single ON undo_results((1));

-- Audit trail for recovery attempts only.  It is deliberately separate from
-- the adjustment ledger, which stays untouched when an undo is rolled back.
CREATE TABLE IF NOT EXISTS undo_attempts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('success', 'cached', 'rolled_back', 'rejected')),
    message TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_adjustments_batch ON adjustments(batch_id, id);
CREATE INDEX IF NOT EXISTS idx_batches_status ON batches(status, id);

-- Materialised current prices.  This table is authoritative only while
-- acceleration_state.status = 'enabled'; until then prices are derived by
-- replaying the ledger exactly as before.
CREATE TABLE IF NOT EXISTS current_prices (
    product_id INTEGER PRIMARY KEY REFERENCES products(id),
    price_cents INTEGER NOT NULL,
    updated_at TEXT NOT NULL
);

-- One row per database describing the acceleration lifecycle:
--   disabled  -> no cache (legacy replay path)
--   preparing -> a backfill is in flight; legacy path keeps serving writes
--   enabled   -> current_prices is authoritative
--   failed    -> the last preparation failed; legacy path + retry available
CREATE TABLE IF NOT EXISTS acceleration_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    status TEXT NOT NULL DEFAULT 'disabled'
        CHECK (status IN ('disabled', 'preparing', 'enabled', 'failed')),
    watermark_batch_id INTEGER NOT NULL DEFAULT 0,
    prep_token INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    enabled_at TEXT,
    last_error TEXT
);
"""

ACCELERATION_PREPARE_ATTEMPTS = 3

PRODUCT_SEED = [
    # sku, name, base price in cents
    ("CUP-001", "轻氧保温杯", 3200),
    ("EAR-002", "降噪蓝牙耳机", 8900),
    ("SPK-003", "便携蓝牙音箱", 5600),
    ("KEY-004", "机械键盘 87 键", 12900),
    ("LMP-005", "护眼台灯", 4500),
]

# Batch 1 is the deliberately mistaken entry.  Batch 2 was entered later and
# relies on batch 1's increase: undoing batch 1 would make the lamp negative,
# so it demonstrates a whole-batch rollback.  Undoing batch 2 instead succeeds.
BATCH_SEED = [
    (
        "误提交 · 台灯点错小数位",
        -3,
        [
            (3, "set", 19900),   # speaker set to ¥199.00 by mistake
            (5, "delta", 5000),  # lamp +¥50.00 -> ¥95.00
        ],
    ),
    (
        "后补录入 · 促销回调",
        -2,
        [
            (3, "delta", -3000),  # speaker -> ¥169.00
            (5, "delta", -6000),  # lamp -> ¥35.00
        ],
    ),
    (
        "后补录入 · 周末活动",
        -1,
        [
            (1, "delta", -500),  # cup -> ¥27.00
            (2, "delta", 300),   # earphones -> ¥92.00
        ],
    ),
]


class ValidationError(Exception):
    """A rejected request that should be shown to the user."""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None, http_status: int = 400):
        super().__init__(message)
        self.message = message
        self.details = details or {}
        self.http_status = http_status


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(db_path: str | os.PathLike[str]) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


@contextmanager
def write_transaction(conn: sqlite3.Connection):
    """Serialize writers with BEGIN IMMEDIATE, then commit or roll back."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except Exception:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def _seed(conn: sqlite3.Connection) -> None:
    for order, (sku, name, base) in enumerate(PRODUCT_SEED, start=1):
        conn.execute(
            "INSERT INTO products (sku, name, base_price_cents, sort_order) VALUES (?, ?, ?, ?)",
            (sku, name, base, order),
        )

    start = datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)
    for title, day_offset, adjustments in BATCH_SEED:
        conn.execute(
            "INSERT INTO batches (title, status, created_at, seeded) VALUES (?, 'committed', ?, 1)",
            (title, (start + timedelta(days=day_offset + 3)).isoformat(timespec="seconds")),
        )
        batch_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
        for product_id, op, value in adjustments:
            conn.execute(
                "INSERT INTO adjustments (batch_id, product_id, op, value_cents) VALUES (?, ?, ?, ?)",
                (batch_id, product_id, op, value),
            )


def init_db(db_path: str | os.PathLike[str]) -> None:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        with write_transaction(conn):
            count = conn.execute("SELECT COUNT(*) AS n FROM products").fetchone()["n"]
            if count == 0:
                _seed(conn)
            # Older databases gain the acceleration tables empty and disabled;
            # nothing about their existing ledger or replay behaviour changes.
            conn.execute(
                "INSERT OR IGNORE INTO acceleration_state (id, status) VALUES (1, 'disabled')"
            )
    finally:
        conn.close()


def parse_cents(value: Any, *, allow_negative: bool = False, field: str = "金额") -> int:
    """Accept only an integer number of cents (JSON int or decimal string)."""
    if isinstance(value, bool):
        raise ValidationError(f"{field}必须是整数分，不能是布尔值。")
    if isinstance(value, int):
        cents = value
    elif isinstance(value, str) and re.fullmatch(r"-?\d+", value.strip()):
        cents = int(value.strip())
    else:
        raise ValidationError(f"{field}必须是整数分（不能带小数或单位）。")
    if not allow_negative and cents < 0:
        raise ValidationError(f"{field}不能为负数。")
    return cents


def parse_batch_id(value: Any) -> int:
    if isinstance(value, bool):
        raise ValidationError("批次编号必须是整数。")
    if isinstance(value, int):
        batch_id = value
    elif isinstance(value, str) and re.fullmatch(r"\d+", value.strip()):
        batch_id = int(value.strip())
    else:
        raise ValidationError("批次编号必须是整数。")
    if batch_id <= 0:
        raise ValidationError("批次编号必须是正整数。")
    return batch_id


def products(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return list(conn.execute("SELECT * FROM products ORDER BY sort_order, id"))


def apply_adjustment(price_cents: int, op: str, value_cents: int) -> int:
    if op == "set":
        return value_cents
    if op == "delta":
        return price_cents + value_cents
    raise ValueError(f"unknown adjustment op: {op!r}")


def replay_prices(
    conn: sqlite3.Connection,
    *,
    max_batch_id: int | None = None,
    exclude_batch_id: int | None = None,
    base_prices: dict[int, int] | None = None,
    min_batch_id: int = 0,
) -> dict[int, int]:
    """Replay committed batches from base prices.

    ``max_batch_id`` freezes the ledger at the effective instant of an undo;
    batches created during the recovery calculation (with a larger id) are
    deliberately left out of the snapshot calculation.

    ``base_prices`` / ``min_batch_id`` let the acceleration backfill start
    from prices already accumulated up to a watermark and only replay the
    batches that were committed after it.
    """
    if base_prices is None:
        prices = {row["id"]: row["base_price_cents"] for row in products(conn)}
    else:
        prices = dict(base_prices)
    where = ["b.status = 'committed'"]
    params: list[Any] = []
    if max_batch_id is not None:
        where.append("b.id <= ?")
        params.append(max_batch_id)
    if exclude_batch_id is not None:
        where.append("b.id != ?")
        params.append(exclude_batch_id)
    if min_batch_id:
        where.append("b.id >= ?")
        params.append(min_batch_id)
    rows = conn.execute(
        f"""
        SELECT a.product_id, a.op, a.value_cents
        FROM adjustments a
        JOIN batches b ON b.id = a.batch_id
        WHERE {' AND '.join(where)}
        ORDER BY b.id, a.id
        """,
        params,
    )
    for row in rows:
        prices[row["product_id"]] = apply_adjustment(
            prices[row["product_id"]], row["op"], row["value_cents"]
        )
    return prices


def negative_prices(prices: dict[int, int], product_rows: Iterable[sqlite3.Row]) -> list[dict[str, Any]]:
    result = []
    for row in product_rows:
        price = prices[row["id"]]
        if price < 0:
            result.append(
                {
                    "product_id": row["id"],
                    "sku": row["sku"],
                    "name": row["name"],
                    "price_cents": price,
                }
            )
    return result


def acceleration_state(conn: sqlite3.Connection) -> dict[str, Any]:
    """Return the acceleration lifecycle row (defaulting to disabled)."""
    row = conn.execute("SELECT * FROM acceleration_state WHERE id = 1").fetchone()
    if row is None:
        return {
            "status": "disabled",
            "watermark_batch_id": 0,
            "prep_token": 0,
            "started_at": None,
            "enabled_at": None,
            "last_error": None,
        }
    return dict(row)


def read_current_prices(conn: sqlite3.Connection) -> dict[int, int]:
    return {
        row["product_id"]: row["price_cents"]
        for row in conn.execute("SELECT product_id, price_cents FROM current_prices")
    }


def write_current_prices(conn: sqlite3.Connection, prices: dict[int, int], when: str) -> None:
    """Replace the whole materialised price snapshot inside a write txn."""
    conn.execute("DELETE FROM current_prices")
    conn.executemany(
        "INSERT INTO current_prices (product_id, price_cents, updated_at) VALUES (?, ?, ?)",
        [(pid, price, when) for pid, price in prices.items()],
    )


def upsert_current_prices(conn: sqlite3.Connection, prices: dict[int, int], when: str) -> None:
    """Update only the touched rows of an already complete cache."""
    conn.executemany(
        "INSERT INTO current_prices (product_id, price_cents, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT (product_id) DO UPDATE SET "
        "price_cents = excluded.price_cents, updated_at = excluded.updated_at",
        [(pid, price, when) for pid, price in prices.items()],
    )


def ensure_acceleration_tables(db_path: str | os.PathLike[str]) -> None:
    """Create acceleration tables in an old database without seeding anything.

    ``init_db`` runs at app start, but an operator may enable acceleration on a
    database opened by an older build; this keeps that safe even if the schema
    was never upgraded.
    """
    conn = connect(db_path)
    try:
        conn.executescript(SCHEMA)
        with write_transaction(conn):
            conn.execute(
                "INSERT OR IGNORE INTO acceleration_state (id, status) VALUES (1, 'disabled')"
            )
    finally:
        conn.close()


def effective_prices(conn: sqlite3.Connection) -> dict[int, int]:
    """Prices used for reads: cached when enabled, replayed otherwise."""
    state = acceleration_state(conn)
    if state["status"] == "enabled":
        cached = read_current_prices(conn)
        product_ids = {row["id"] for row in products(conn)}
        if set(cached) == product_ids:
            return cached
    return replay_prices(conn)


def cache_is_complete(conn: sqlite3.Connection, product_rows: list[sqlite3.Row]) -> bool:
    return set(read_current_prices(conn)) == {row["id"] for row in product_rows}


def default_title(title: Any) -> str:
    if title is None or not str(title).strip():
        return "手工调价 · " + datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    title = str(title).strip()
    if len(title) > 120:
        raise ValidationError("批次标题不能超过 120 个字符。")
    return title


def normalize_items(
    *,
    mode: str,
    product_ids: Iterable[Any],
    amount_cents: Any,
    items: Iterable[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Turn the web form / API payload into a list of ledger instructions."""
    if items is not None:
        normalized: list[dict[str, Any]] = []
        seen: set[int] = set()
        for raw in items:
            if not isinstance(raw, dict):
                raise ValidationError("调价项格式不正确。")
            try:
                pid = int(raw.get("product_id"))
            except (TypeError, ValueError):
                raise ValidationError("商品编号必须是整数。")
            if pid <= 0:
                raise ValidationError("商品编号必须是正整数。")
            if pid in seen:
                raise ValidationError(f"商品 #{pid} 在同一批次中重复出现。")
            seen.add(pid)
            op = str(raw.get("op", "")).strip()
            if op not in ("set", "delta"):
                raise ValidationError("调价方式必须是 set 或 delta。")
            value = parse_cents(
                raw.get("value_cents"),
                allow_negative=(op == "delta"),
                field="调价金额",
            )
            normalized.append({"product_id": pid, "op": op, "value_cents": value})
        if not normalized:
            raise ValidationError("请至少选择一个商品。")
        return normalized

    mode = str(mode or "").strip()
    value = parse_cents(amount_cents, field="金额")
    if mode in ("increase", "decrease") and value == 0:
        raise ValidationError("增减金额必须大于 0 分。")
    try:
        ids = [int(pid) for pid in product_ids]
    except (TypeError, ValueError):
        raise ValidationError("商品编号必须是整数。")
    if not ids:
        raise ValidationError("请至少选择一个商品。")
    if len(set(ids)) != len(ids):
        raise ValidationError("同一商品不能重复选择。")
    if any(pid <= 0 for pid in ids):
        raise ValidationError("商品编号必须是正整数。")

    if mode == "set":
        op, signed_value = "set", value
    elif mode == "increase":
        op, signed_value = "delta", value
    elif mode == "decrease":
        op, signed_value = "delta", -value
    else:
        raise ValidationError("调价方式必须是 set、increase 或 decrease。")
    return [{"product_id": pid, "op": op, "value_cents": signed_value} for pid in ids]


def create_batch(
    db_path: str | os.PathLike[str],
    *,
    title: Any,
    mode: str,
    product_ids: Iterable[Any],
    amount_cents: Any,
    items: Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Validate a full batch against current prices, then append it atomically."""
    instructions = normalize_items(
        mode=mode, product_ids=product_ids, amount_cents=amount_cents, items=items
    )
    title = default_title(title)
    conn = connect(db_path)
    try:
        with write_transaction(conn):
            product_rows = products(conn)
            by_id = {row["id"]: row for row in product_rows}
            missing = [item["product_id"] for item in instructions if item["product_id"] not in by_id]
            if missing:
                raise ValidationError(
                    "存在未知商品编号：" + "、".join(f"#{pid}" for pid in missing)
                )
            accel = acceleration_state(conn)
            accelerated = accel["status"] == "enabled"
            if accelerated:
                # Fast path: the materialised prices are authoritative, so the
                # whole history does not need to be replayed for validation.
                current = read_current_prices(conn)
                if not cache_is_complete(conn, product_rows):
                    raise ValidationError(
                        "提速数据缺失，请在原网页重新准备提速后再提交。",
                        details={"acceleration_status": accel["status"]},
                        http_status=409,
                    )
            else:
                current = replay_prices(conn)
            candidate = dict(current)
            for item in instructions:
                pid = item["product_id"]
                candidate[pid] = apply_adjustment(candidate[pid], item["op"], item["value_cents"])
            negatives = negative_prices(candidate, product_rows)
            if negatives:
                raise ValidationError(
                    "整批未提交：调价后出现负价。",
                    details={"negative_prices": negatives},
                )
            created_at = utc_now()
            conn.execute(
                "INSERT INTO batches (title, status, created_at) VALUES (?, 'committed', ?)",
                (title, created_at),
            )
            batch_id = conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]
            for item in instructions:
                conn.execute(
                    "INSERT INTO adjustments (batch_id, product_id, op, value_cents) VALUES (?, ?, ?, ?)",
                    (batch_id, item["product_id"], item["op"], item["value_cents"]),
                )
            if accelerated:
                # Keep the cache authoritative in the same transaction as the
                # ledger append, so concurrent writers stay serialized.
                touched = {item["product_id"]: candidate[item["product_id"]]
                           for item in instructions}
                upsert_current_prices(conn, touched, created_at)
        return {
            "batch_id": batch_id,
            "title": title,
            "created_at": created_at,
            "adjustment_count": len(instructions),
            "prices": candidate,
        }
    finally:
        conn.close()


def fetch_batches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    batch_rows = list(conn.execute("SELECT * FROM batches ORDER BY id"))
    adjustment_rows = list(
        conn.execute(
            """
            SELECT a.*, p.sku, p.name
            FROM adjustments a
            JOIN products p ON p.id = a.product_id
            ORDER BY a.batch_id, a.id
            """
        )
    )
    grouped: dict[int, list[dict[str, Any]]] = {}
    for row in adjustment_rows:
        grouped.setdefault(row["batch_id"], []).append(dict(row))
    return [
        {
            "id": row["id"],
            "title": row["title"],
            "status": row["status"],
            "created_at": row["created_at"],
            "revoked_at": row["revoked_at"],
            "seeded": bool(row["seeded"]),
            "adjustments": grouped.get(row["id"], []),
        }
        for row in batch_rows
    ]


def state_snapshot(db_path: str | os.PathLike[str]) -> dict[str, Any]:
    conn = connect(db_path)
    try:
        product_rows = products(conn)
        prices = effective_prices(conn)
        accel = acceleration_state(conn)
        result = conn.execute("SELECT batch_id FROM undo_results LIMIT 1").fetchone()
        return {
            "products": [
                {
                    "id": row["id"],
                    "sku": row["sku"],
                    "name": row["name"],
                    "base_price_cents": row["base_price_cents"],
                    "current_price_cents": prices[row["id"]],
                }
                for row in product_rows
            ],
            "batches": fetch_batches(conn),
            "undo_success_batch_id": result["batch_id"] if result else None,
            "acceleration": {
                "status": accel["status"],
                "watermark_batch_id": accel["watermark_batch_id"],
                "enabled_at": accel["enabled_at"],
                "last_error": accel["last_error"],
            },
        }
    finally:
        conn.close()


def record_attempt(
    conn: sqlite3.Connection,
    *,
    batch_id: int,
    status: str,
    message: str,
    result: dict[str, Any] | None,
) -> int:
    created_at = utc_now()
    payload = result
    if payload is not None:
        payload = {**payload, "created_at": created_at}
    conn.execute(
        "INSERT INTO undo_attempts (batch_id, status, message, result_json, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (batch_id, status, message, json.dumps(payload, ensure_ascii=False) if payload else None, created_at),
    )
    return conn.execute("SELECT last_insert_rowid() AS id").fetchone()["id"]


def batch_by_id(conn: sqlite3.Connection, batch_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone()


def latest_batches_after(conn: sqlite3.Connection, batch_id: int) -> list[dict[str, Any]]:
    return [
        {"id": row["id"], "title": row["title"], "created_at": row["created_at"]}
        for row in conn.execute(
            "SELECT id, title, created_at FROM batches "
            "WHERE id > ? AND status = 'committed' ORDER BY id",
            (batch_id,),
        )
    ]
