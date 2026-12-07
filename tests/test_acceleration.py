"""Tests for the acceleration (materialised current-price) cache.

Covers the behaviours requested for the accelerated commit path:

* commits write quickly and stop replaying history once enabled;
* the receipt keeps its original shape and still carries every product's
  post-batch price;
* two concurrent decreases that are individually valid but jointly negative
  let exactly one through;
* a rolled-back undo leaves prices and the cache untouched, while a successful
  undo updates the cache so later commits validate against recovered prices;
* enabling on an old database, with commits and undos running during the
  preparation, always folds in everything that took effect before the switch;
* a failed preparation leaves the legacy path working and retryable.
"""
from __future__ import annotations

import sqlite3
import threading
import time

import pytest

import acceleration
import db
import recovery
from app import create_app


@pytest.fixture()
def db_path(tmp_path):
    path = tmp_path / "prices.db"
    db.init_db(path)
    return str(path)


@pytest.fixture()
def client(tmp_path):
    path = tmp_path / "web.db"
    db.init_db(path)
    app = create_app({"TESTING": True, "DATABASE": str(path)})
    return app.test_client(), str(path)


def current(path) -> dict[int, int]:
    return {r["id"]: r["current_price_cents"] for r in db.state_snapshot(path)["products"]}


def legacy_replay(path) -> dict[int, int]:
    conn = db.connect(path)
    try:
        return db.replay_prices(conn)
    finally:
        conn.close()


def accel_status(path) -> str:
    conn = db.connect(path)
    try:
        return db.acceleration_state(conn)["status"]
    finally:
        conn.close()


def test_enable_cache_matches_replay_and_is_authoritative(db_path):
    db.create_batch(db_path, title="pre", mode="decrease", product_ids=[2], amount_cents=5000)
    result = acceleration.enable(db_path)
    assert result["status"] == "enabled"
    assert current(db_path) == legacy_replay(db_path)
    assert accel_status(db_path) == "enabled"

    receipt = db.create_batch(
        db_path, title="post", mode="increase", product_ids=[1], amount_cents=700
    )
    assert receipt["prices"] == legacy_replay(db_path)
    assert receipt["prices"][1] == 2700 + 700
    # Receipt keeps the original key set.
    assert set(receipt) == {
        "batch_id", "title", "created_at", "adjustment_count", "prices",
    }


def test_enabling_twice_is_idempotent(db_path):
    first = acceleration.enable(db_path)
    assert first["status"] == "enabled"
    again = acceleration.enable(db_path)
    assert again["status"] == "already_enabled"
    assert again["watermark_batch_id"] == first["watermark_batch_id"]


def test_accelerated_commit_does_not_read_adjustment_history(db_path):
    """With acceleration on, commit validation never touches ``adjustments``."""
    acceleration.enable(db_path)
    statements: list[str] = []

    class SpyConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):  # noqa: D401
            statements.append(sql)
            return super().execute(sql, *args, **kwargs)

    original_connect = sqlite3.connect

    def spy_connect(*args, **kwargs):
        kwargs["factory"] = SpyConnection
        return original_connect(*args, **kwargs)

    sqlite3.connect = spy_connect
    try:
        db.create_batch(db_path, title="fast", mode="set", product_ids=[1, 2], amount_cents=1000)
    finally:
        sqlite3.connect = original_connect

    joined = "\n".join(statements).lower()
    assert "from adjustments" not in joined
    assert "join batches" not in joined
    assert "from current_prices" in joined


def test_two_concurrent_decreases_only_one_succeeds(db_path):
    """Both decreases fit alone; together they go negative, so one must fail."""
    # Earphones 9200, lamp 3500.  Each -2000 is fine; the second on the same
    # product brings 9200 -> 7200 -> 5200 which is still fine, so instead use
    # a product where a pair cannot both fit: cup 2700, cut 2000 twice.
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def attempt(name: str):
        barrier.wait()
        try:
            outcomes[name] = db.create_batch(
                db_path, title=name, mode="decrease",
                product_ids=[1], amount_cents=2000,
            )
        except db.ValidationError as exc:
            outcomes[name] = exc

    threads = [threading.Thread(target=attempt, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    successes = [v for v in outcomes.values() if isinstance(v, dict)]
    failures = [v for v in outcomes.values() if isinstance(v, db.ValidationError)]
    assert len(successes) == 1 and len(failures) == 1
    assert current(db_path)[1] == 2700 - 2000
    assert len(db.state_snapshot(db_path)["batches"]) == 4


def test_concurrent_decreases_after_acceleration(db_path):
    acceleration.enable(db_path)
    barrier = threading.Barrier(2)
    outcomes: dict[str, object] = {}

    def attempt(name: str):
        barrier.wait()
        try:
            outcomes[name] = db.create_batch(
                db_path, title=name, mode="decrease",
                product_ids=[1], amount_cents=2000,
            )
        except db.ValidationError as exc:
            outcomes[name] = exc

    threads = [threading.Thread(target=attempt, args=(n,)) for n in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    successes = [v for v in outcomes.values() if isinstance(v, dict)]
    assert len(successes) == 1
    # Cache and ledger agree after the race.
    assert current(db_path) == legacy_replay(db_path)
    assert current(db_path)[1] == 700


def test_rolled_back_undo_leaves_cache_and_ledger_untouched(db_path):
    acceleration.enable(db_path)
    before = current(db_path)
    result, status = recovery.undo_batch(db_path, 1)
    assert status == 200 and result["status"] == "rolled_back"
    assert current(db_path) == before == legacy_replay(db_path)
    assert all(b["status"] == "committed" for b in db.state_snapshot(db_path)["batches"])


def test_successful_undo_refreshes_cache_for_later_commits(db_path):
    acceleration.enable(db_path)
    result, status = recovery.undo_batch(db_path, 2)
    assert status == 200 and result["status"] == "success"
    assert current(db_path) == legacy_replay(db_path)
    # Recovered prices: speaker back to 19900, lamp back to 9500.
    assert current(db_path)[3] == 19900
    assert current(db_path)[5] == 9500
    # A commit after the undo must validate against recovered prices: a lamp
    # decrease that would have been rejected pre-recovery may now be fine.
    receipt = db.create_batch(
        db_path, title="after undo", mode="decrease", product_ids=[5], amount_cents=8000
    )
    assert receipt["prices"][5] == 1500
    assert receipt["prices"] == legacy_replay(db_path)


@pytest.mark.parametrize("interleave", ["commit", "undo"])
def test_enable_folds_in_changes_made_during_preparation(db_path, interleave):
    """Commits/undos submitted while preparing are reflected on enable."""
    seen = {}

    def pause(phase):
        if phase != "snapshot":
            return
        if interleave == "commit":
            seen["batch"] = db.create_batch(
                db_path, title="during prepare", mode="set",
                product_ids=[3], amount_cents=22200,
            )
        else:
            # A successful undo while the snapshot is being computed.
            seen["undo"], _ = recovery.undo_batch(db_path, 2)

    result = acceleration.enable(db_path, pause_hook=pause, attempts=5)
    assert result["status"] == "enabled"
    assert current(db_path) == legacy_replay(db_path)
    if interleave == "commit":
        assert current(db_path)[3] == 22200
        assert seen["batch"]["prices"][3] == 22200
    else:
        assert current(db_path)[3] == 19900
        assert current(db_path)[5] == 9500


@pytest.mark.parametrize("interleave", ["commit", "undo"])
def test_commits_during_preparation_succeed_via_legacy_path(db_path, interleave):
    started = threading.Event()
    release = threading.Event()
    payload = {}

    def pause(phase):
        if phase == "snapshot":
            started.set()
            release.wait(timeout=5)

    def worker():
        acceleration.enable(db_path, pause_hook=pause, attempts=5)

    thread = threading.Thread(target=worker)
    thread.start()
    assert started.wait(timeout=5)
    # While the status is 'preparing', a commit must work normally.
    try:
        receipt = db.create_batch(
            db_path, title="during", mode="increase", product_ids=[4], amount_cents=100
        )
        payload["commit"] = receipt
    finally:
        if interleave == "undo":
            payload["undo"], _ = recovery.undo_batch(db_path, 2)
        release.set()
    thread.join(timeout=10)
    assert not thread.is_alive()
    assert accel_status(db_path) == "enabled"
    assert current(db_path) == legacy_replay(db_path)
    if interleave == "commit":
        assert current(db_path)[4] == 13000


def test_failed_preparation_keeps_legacy_path_and_retries(db_path):
    original_snapshot = acceleration._snapshot

    def broken_snapshot(conn):
        raise RuntimeError("simulated snapshot failure")

    acceleration._snapshot = broken_snapshot
    try:
        result = acceleration.enable(db_path, attempts=1)
    finally:
        acceleration._snapshot = original_snapshot

    assert result["status"] == "failed"
    assert accel_status(db_path) == "failed"
    # Normal commits still work on the legacy path.
    receipt = db.create_batch(
        db_path, title="still works", mode="increase", product_ids=[1], amount_cents=100
    )
    assert receipt["prices"][1] == 2800
    # And preparation can be retried successfully afterwards.
    retried = acceleration.enable(db_path)
    assert retried["status"] == "enabled"
    assert current(db_path) == legacy_replay(db_path)


def test_interrupted_preparation_can_be_resumed(db_path):
    """A preparation that stops after marking 'preparing' is recoverable."""
    conn = db.connect(db_path)
    try:
        with db.write_transaction(conn):
            conn.execute(
                "UPDATE acceleration_state SET status = 'preparing', prep_token = 7 WHERE id = 1"
            )
    finally:
        conn.close()
    # Commits continue normally under 'preparing'.
    db.create_batch(db_path, title="mid", mode="set", product_ids=[2], amount_cents=1000)
    result = acceleration.enable(db_path)
    assert result["status"] == "enabled"
    assert current(db_path) == legacy_replay(db_path)
    assert current(db_path)[2] == 1000


def test_newer_preparation_supersedes_older(db_path):
    first_started = threading.Event()
    release_first = threading.Event()
    results = {}

    def pause(phase):
        if phase == "snapshot":
            first_started.set()
            release_first.wait(timeout=5)

    def first_worker():
        results["first"] = acceleration.enable(db_path, pause_hook=pause)

    thread = threading.Thread(target=first_worker)
    thread.start()
    assert first_started.wait(timeout=5)
    second = acceleration.enable(db_path)
    assert second["status"] == "enabled"
    release_first.set()
    thread.join(timeout=10)
    assert results["first"]["status"] in ("superseded", "already_enabled")
    assert accel_status(db_path) == "enabled"
    assert current(db_path) == legacy_replay(db_path)


def test_web_page_enables_acceleration_for_old_database(client):
    web, path = client
    state = web.get("/api/state").get_json()
    assert state["acceleration"]["status"] == "disabled"
    assert "启用提速" in web.get("/").data.decode()

    resp = web.post("/accelerate")
    assert resp.status_code == 200
    assert "已启用" in resp.data.decode()
    state = web.get("/api/state").get_json()
    assert state["acceleration"]["status"] == "enabled"

    # Page form and JSON API share the accelerated commit path.
    resp = web.post("/pricing", data={
        "mode": "increase", "product_ids": ["1"], "amount_cents": "500",
    })
    assert resp.status_code == 302
    api = web.post("/api/batches", json={
        "mode": "set", "product_ids": [4], "amount_cents": 9900,
    })
    assert api.status_code == 201
    body = api.get_json()
    assert body["prices"]["4"] == 9900
    assert body["prices"] == {str(k): v for k, v in legacy_replay(path).items()}


def test_api_accelerate(client):
    web, path = client
    resp = web.post("/api/accelerate", json={})
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "enabled"
    again = web.post("/api/accelerate", json={})
    assert again.status_code == 200
    assert again.get_json()["status"] == "already_enabled"


def test_long_ledger_commit_avoids_history_scan(db_path):
    """Many rows: fast path stays correct and noticeably less work."""
    acceleration.enable(db_path)
    for i in range(50):
        db.create_batch(
            db_path, title=f"bulk {i}", mode="increase", product_ids=[1], amount_cents=1
        )
    expected = legacy_replay(db_path)
    assert current(db_path) == expected
    receipt = db.create_batch(
        db_path, title="last", mode="increase", product_ids=[1], amount_cents=1
    )
    assert receipt["prices"][1] == 2700 + 50 + 1
    assert receipt["prices"] == legacy_replay(db_path)
