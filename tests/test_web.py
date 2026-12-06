"""HTTP-level recovery tests, plus a small manual stress demo.

The Flask test client exercises the real routes; the demo driver below starts
a live Werkzeug server so it can be used by ``scripts/demo.sh`` against a
running container too.
"""
from __future__ import annotations

import pytest

import db
from app import create_app


@pytest.fixture()
def web(tmp_path):
    path = tmp_path / "web.db"
    db.init_db(path)
    app = create_app({"TESTING": True, "DATABASE": str(path)})
    return app.test_client(), str(path)


def state(client):
    return client.get("/api/state").get_json()


def test_web_pricing_form_and_price_everything(web):
    client, path = web
    before = {p["id"]: p["current_price_cents"] for p in state(client)["products"]}
    resp = client.post(
        "/pricing",
        data={"mode": "increase", "product_ids": ["1", "2"], "amount_cents": "700"},
    )
    assert resp.status_code == 302
    after = {p["id"]: p["current_price_cents"] for p in state(client)["products"]}
    assert after[1] == before[1] + 700
    assert after[2] == before[2] + 700
    assert len(state(client)["batches"]) == 4


def test_web_rejects_set_negative_amount_and_bad_select(web):
    client, _ = web
    resp = client.post("/pricing", data={"mode": "set", "product_ids": [], "amount_cents": "100"})
    assert resp.status_code == 302
    resp = client.post("/pricing", data={"mode": "decrease", "product_ids": ["5"], "amount_cents": "99999"})
    assert resp.status_code == 302
    snapshot = state(client)
    assert all(p["current_price_cents"] >= 0 for p in snapshot["products"])
    assert len(snapshot["batches"]) == 3


def test_web_undo_renders_before_and_after(web):
    client, _ = web
    resp = client.post("/undo/2")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "¥199.00" in html and "¥169.00" in html
    assert "结果" in html
    # Same-batch resubmission shows the cached first result.
    again = client.post("/undo/2")
    assert again.status_code == 200
    assert "缓存结果" in again.data.decode()
    assert "¥199.00" in again.data.decode()


def test_web_undo_rollback_message(web):
    client, _ = web
    resp = client.post("/undo/1")
    assert resp.status_code == 200
    html = resp.data.decode()
    assert "整批退回" in html
    assert "¥-15.00" in html or "-¥15.00" in html
    snapshot = state(client)
    assert snapshot["undo_success_batch_id"] is None
    assert all(b["status"] == "committed" for b in snapshot["batches"])


def test_api_negative_batch_returns_422_or_400(web):
    client, _ = web
    resp = client.post("/api/batches", json={
        "mode": "decrease", "product_ids": [2], "amount_cents": 99999,
    })
    assert resp.status_code == 400
    body = resp.get_json()
    assert body["negative_prices"]


def test_api_boolean_amount_is_rejected(web):
    client, _ = web
    resp = client.post("/api/batches", json={
        "mode": "set", "product_ids": [1], "amount_cents": True,
    })
    assert resp.status_code == 400
