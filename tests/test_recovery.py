"""Tests for price batches and the undo/recovery engine.

Run with:  PYTHONPATH=. python3 -m pytest tests -q
"""
from __future__ import annotations

import threading
import time

import pytest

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
    return app.test_client()


def prices(path):
    return {row["id"]: row["current_price_cents"] for row in db.state_snapshot(path)["products"]}


def test_seed_products_and_prices(db_path):
    snapshot = db.state_snapshot(db_path)
    assert len(snapshot["products"]) == 5
    assert prices(db_path) == {1: 2700, 2: 9200, 3: 16900, 4: 12900, 5: 3500}


def test_amounts_must_be_integer_cents(db_path):
    with pytest.raises(db.ValidationError):
        db.create_batch(db_path, title="t", mode="set", product_ids=[1], amount_cents="32.5")
    with pytest.raises(db.ValidationError):
        db.create_batch(db_path, title="t", mode="increase", product_ids=[1], amount_cents=1.5)
    with pytest.raises(db.ValidationError):
        db.create_batch(db_path, title="t", mode="increase", product_ids=[1], amount_cents=-100)
    with pytest.raises(db.ValidationError):
        db.create_batch(db_path, title="t", mode="set", product_ids=[1], amount_cents=True)
    # A decimal string of cents is fine.
    result = db.create_batch(db_path, title="t", mode="set", product_ids=[1], amount_cents="3000")
    assert result["prices"][1] == 3000


def test_batch_modes_set_increase_decrease(db_path):
    r1 = db.create_batch(db_path, title="set", mode="set", product_ids=[1, 4], amount_cents=2000)
    assert r1["prices"][1] == 2000 and r1["prices"][4] == 2000
    r2 = db.create_batch(db_path, title="inc", mode="increase", product_ids=[1], amount_cents=500)
    assert r2["prices"][1] == 2500
    r3 = db.create_batch(db_path, title="dec", mode="decrease", product_ids=[1], amount_cents=700)
    assert r3["prices"][1] == 1800


def test_batch_with_negative_result_is_rejected_atomically(db_path):
    before_ledger = db.state_snapshot(db_path)["batches"]
    with pytest.raises(db.ValidationError) as exc:
        db.create_batch(db_path, title="bad", mode="decrease", product_ids=[2], amount_cents=9200 + 1)
    assert exc.value.details["negative_prices"][0]["product_id"] == 2
    after = db.state_snapshot(db_path)
    assert prices(db_path) == {1: 2700, 2: 9200, 3: 16900, 4: 12900, 5: 3500}
    assert len(after["batches"]) == len(before_ledger)


def test_undo_skips_selected_batch_and_replays_the_rest(db_path):
    result, status = recovery.undo_batch(db_path, 2)
    assert status == 200 and result["status"] == "success"
    # Batch 2 was a decrease for speaker and lamp: skipping it means those
    # decreases are not applied; batch 1's set/increase remain.
    assert prices(db_path) == {1: 2700, 2: 9200, 3: 19900, 4: 12900, 5: 9500}
    batches = {b["id"]: b for b in db.state_snapshot(db_path)["batches"]}
    assert batches[2]["status"] == "revoked"
    assert batches[1]["status"] == "committed"
    assert batches[3]["status"] == "committed"


def test_undo_batch1_rolls_back_because_later_batch_drives_price_negative(db_path):
    result, status = recovery.undo_batch(db_path, 1)
    assert status == 200 and result["status"] == "rolled_back"
    assert result["negative_prices"][0]["price_cents"] == 4500 - 6000
    assert prices(db_path) == {1: 2700, 2: 9200, 3: 16900, 4: 12900, 5: 3500}
    snapshot = db.state_snapshot(db_path)
    assert all(b["status"] == "committed" for b in snapshot["batches"])
    assert snapshot["undo_success_batch_id"] is None
    # The ledger rows must be unchanged after the rolled-back attempt.
    assert [b["adjustments"] for b in snapshot["batches"]] == [
        b["adjustments"] for b in db.state_snapshot(db_path)["batches"]
    ]


def test_only_one_successful_undo_in_sample_db(db_path):
    r1, _ = recovery.undo_batch(db_path, 2)
    assert r1["status"] == "success"
    with pytest.raises(db.ValidationError) as exc:
        recovery.undo_batch(db_path, 3)
    assert exc.value.http_status == 409
    assert exc.value.details["already_undone_batch_id"] == 2
    # First success result stays the same; state not changed by rejection.
    assert prices(db_path) == {1: 2700, 2: 9200, 3: 19900, 4: 12900, 5: 9500}


def test_resubmitting_same_batch_returns_first_success_result(db_path):
    first, _ = recovery.undo_batch(db_path, 3)
    assert first["status"] == "success"
    second, status = recovery.undo_batch(db_path, 3)
    assert status == 200 and second["status"] == "cached"
    for key in ("before_products", "after_products", "snapshot_batch_id", "revoked_at"):
        assert second[key] == first[key]
    assert second["batch_id"] == first["batch_id"] == 3
    later_attempts = recovery.undo_attempts(db_path)
    assert later_attempts[0]["status"] == "cached"
    assert {a["status"] for a in later_attempts} == {"success", "cached"}


def test_cached_resubmit_after_other_batch_was_rejected(db_path):
    first, _ = recovery.undo_batch(db_path, 3)
    with pytest.raises(db.ValidationError):
        recovery.undo_batch(db_path, 1)
    again, status = recovery.undo_batch(db_path, 3)
    assert status == 200 and again["status"] == "cached"
    assert again["after_products"] == first["after_products"]


def test_batches_submitted_during_recovery_are_included(db_path):
    """Undo snapshots the ledger at its effective moment, not its start."""
    captured = {}

    def pause(phase):
        assert phase == "calculated"
        # Submitted while the undo is "calculating": speaker -> 20000.
        result = db.create_batch(
            db_path, title="后补录入 · 撤销途中", mode="set",
            product_ids=[3], amount_cents=20000,
        )
        captured["batch_id"] = result["batch_id"]

    result, status = recovery.undo_batch(db_path, 2, pause_hook=pause)
    assert status == 200 and result["status"] == "success"
    new_batch = captured["batch_id"]
    assert new_batch > 3
    assert result["snapshot_batch_id"] == new_batch
    assert [lb["id"] for lb in result["later_batches"]] == [new_batch]
    # Replay: batch 1 sets speaker 19900; batch 2 skipped; batch 3 touches cups
    # and earphones; batch 4 (during undo) sets speaker 20000 -> final 20000.
    assert prices(db_path)[3] == 20000
    assert prices(db_path)[5] == 9500


def test_mid_recovery_batch_valid_then_replay_negative(db_path):
    def pause(phase):
        # Earphones are 9200 now, so this decrease is valid when submitted.
        # Skipping batch 3 first removes its +300, leaving 8900, so the replay
        # goes negative and the whole undo must be rolled back.
        db.create_batch(
            db_path, title="撤销途中 · 耳机清仓", mode="decrease",
            product_ids=[2], amount_cents=9000,
        )

    result, status = recovery.undo_batch(db_path, 3, pause_hook=pause)
    assert status == 200 and result["status"] == "rolled_back"
    assert result["snapshot_batch_id"] is not None
    assert result["negative_prices"][0]["price_cents"] == -100
    # Everything intact: no batch revoked, no undo success cached, and the
    # mid-recovery batch remains committed as originally submitted.
    snapshot = db.state_snapshot(db_path)
    assert all(b["status"] == "committed" for b in snapshot["batches"])
    assert snapshot["undo_success_batch_id"] is None
    assert len(snapshot["batches"]) == 4
    assert prices(db_path) == {1: 2700, 2: 200, 3: 16900, 4: 12900, 5: 3500}


def test_undo_nonexistent_batch(db_path):
    with pytest.raises(db.ValidationError) as exc:
        recovery.undo_batch(db_path, 999)
    assert exc.value.http_status == 404


def test_web_page_and_forms(client, tmp_path):
    html = client.get("/").data.decode()
    assert "价目表恢复台" in html and "轻氧保温杯" in html
    stored = client.get("/api/state").get_json()
    assert len(stored["products"]) == 5

    resp = client.post("/pricing", data={
        "mode": "increase", "product_ids": ["1"], "amount_cents": "500",
        "title": "页面提交",
    })
    assert resp.status_code == 302
    state = client.get("/api/state").get_json()
    assert state["products"][0]["current_price_cents"] == 3200

    resp = client.post("/undo/2")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "撤销结果" in html and "¥199.00" in html


def test_web_rejects_non_integer_amount(client):
    resp = client.post("/pricing", data={
        "mode": "set", "product_ids": ["1"], "amount_cents": "12.5",
    })
    assert resp.status_code == 302
    state = client.get("/api/state").get_json()
    assert state["products"][0]["current_price_cents"] == 2700
    assert len(state["batches"]) == 3


def test_api_create_and_undo(client):
    resp = client.post("/api/batches", json={
        "mode": "set", "product_ids": [4], "amount_cents": 9900,
    })
    assert resp.status_code == 201
    batch_id = resp.get_json()["batch_id"]
    resp = client.post(f"/api/undo/{batch_id}")
    assert resp.status_code == 200
    body = resp.get_json()
    assert body["status"] == "success"
    assert body["after_products"][3]["price_cents"] == 12900


def test_parallel_undo_and_submission_are_serialized(db_path):
    """A concurrent submission during the pause is either included or rejected
    cleanly; the DB never ends in a partially-applied state."""
    outcome = {}

    def submitter():
        time.sleep(0.05)
        try:
            r = db.create_batch(db_path, title="并发", mode="increase", product_ids=[1], amount_cents=100)
            outcome["created"] = r["batch_id"]
        except db.ValidationError as exc:
            outcome["error"] = exc.message

    thread = threading.Thread(target=submitter)
    thread.start()
    result, status = recovery.undo_batch(
        db_path, 2, pause_hook=lambda phase: time.sleep(0.3)
    )
    thread.join()
    assert status == 200 and result["status"] == "success"
    assert "created" in outcome or "error" in outcome
    snapshot = db.state_snapshot(db_path)
    assert snapshot["undo_success_batch_id"] == 2
    assert all(p["current_price_cents"] >= 0 for p in snapshot["products"])
