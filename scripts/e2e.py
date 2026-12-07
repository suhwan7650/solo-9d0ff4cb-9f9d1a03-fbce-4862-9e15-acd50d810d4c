"""End-to-end demo against a running server (docker compose or local).

Usage:
    python3 scripts/e2e.py http://127.0.0.1:8000 all

Scenarios (run on one fresh sample database, in this order):
  1. rollback  – undo batch 1 (the mistaken entry).  Batches 2 and 3 were
                 entered later and would drive the lamp negative, so the whole
                 undo must roll back; prices and ledger stay unchanged.
  2. success   – undo batch 2 while a new batch is submitted during the
                 recovery pause.  The mid-flight batch must be included in the
                 replay, batch 2 is skipped, and the undo succeeds.
  3. cache     – resubmit batch 2: returns the first success result unchanged.
  4. reject    – undo batch 3: rejected because the sample DB already let one
                 batch be undone successfully.

`rollback` does not consume the one-success allowance, so both scenarios fit in
a single fresh database.

Scenario group ``accelerate`` (fresh database required) demonstrates the fast
commit path: long ledger, enabling on an old database while an undo lands
during the preparation, and two concurrent decreases where only one may
succeed.
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"
SCENARIO = sys.argv[2] if len(sys.argv) > 2 else "all"


def call(method: str, path: str, payload: dict | None = None) -> tuple[int, dict]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode()
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def yuan(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}¥{cents // 100}.{cents % 100:02d}"


def show(title: str, state: dict) -> None:
    print(f"\n== {title} ==")
    for p in state["products"]:
        print(f"  {p['name']:<14} {yuan(p['current_price_cents']):>9}")
    print("  流水：", ", ".join(f"#{b['id']}({b['status']})" for b in state["batches"]))


def scenario_rollback() -> None:
    _, state = call("GET", "/api/state")
    show("撤销前", state)
    before = {p["id"]: p["current_price_cents"] for p in state["products"]}

    code, body = call("POST", "/api/undo/1")
    print("\n== 撤销批次 #1（误提交；后续批次已依赖其涨价）==")
    print("HTTP", code, json.dumps(
        {k: body.get(k) for k in ("status", "message", "negative_prices")},
        ensure_ascii=False, indent=2))
    _, after = call("GET", "/api/state")
    unchanged = before == {p["id"]: p["current_price_cents"] for p in after["products"]}
    print("  现价未变：", unchanged)
    print("  流水状态：", [(b["id"], b["status"]) for b in after["batches"]])
    print("  undo_success_batch_id：", after.get("undo_success_batch_id"))


def scenario_success() -> None:
    _, state = call("GET", "/api/state")
    show("撤销前", state)
    if state.get("undo_success_batch_id") is not None:
        print("\n  跳过：本库已成功撤销过一批；请重建样例库后重跑。")
        return

    result: dict = {}

    def worker() -> None:
        code, body = call("POST", "/api/undo/2", {"pause_ms": 800})
        result["code"], result["body"] = code, body

    thread = threading.Thread(target=worker)
    thread.start()
    time.sleep(0.25)
    code, created = call("POST", "/api/batches", {
        "title": "撤销途中提交 · 音箱改价",
        "mode": "set",
        "product_ids": [3],
        "amount_cents": 20500,
    })
    print(f"\n[撤销计算中提交] HTTP {code} batch #{created.get('batch_id')}"
          + (f" 错误：{created['error']}" if "error" in created else ""))
    thread.join()

    code, body = result["code"], result["body"]
    print("\n== 撤销批次 #2（计算期间有后来调价） ==")
    print("HTTP", code, json.dumps(
        {k: body.get(k) for k in ("status", "batch_id", "snapshot_batch_id", "message")},
        ensure_ascii=False, indent=2))
    if body.get("status") in ("success", "cached"):
        for b, a in zip(body["before_products"], body["after_products"]):
            print(f"  {b['name']:<14} {b['price_cents']:>7} -> {a['price_cents']:>7} 分")
        print("  重算生效于批次 #", body["snapshot_batch_id"],
              "，撤销途中提交且已纳入重算：", [lb["id"] for lb in body["later_batches"]])
    _, state = call("GET", "/api/state")
    show("恢复后", state)

    code, cached = call("POST", "/api/undo/2")
    print("\n== 同批重交 ==")
    print("HTTP", code, cached.get("status"), cached.get("cache_note"))
    same = all(
        c["price_cents"] == f["price_cents"]
        for c, f in zip(cached.get("after_products", []), body.get("after_products", []))
    )
    print("  恢复后价格与首次成功结果一致：", same)

    code, rejected = call("POST", "/api/undo/3")
    print("\n== 再撤销另一批（样例库只允许成功一批）==")
    print("HTTP", code, rejected.get("error"))


def scenario_accelerate() -> None:
    _, state = call("GET", "/api/state")
    show("初始（未启用提速）", state)
    accel = state.get("acceleration", {})
    print("提速状态：", accel.get("status"))

    # 1. Long ledger on the legacy path.
    before = {p["id"]: p["current_price_cents"] for p in state["products"]}
    for i in range(30):
        code, body = call("POST", "/api/batches", {
            "title": f"长流水 {i + 1}", "mode": "increase",
            "product_ids": [1], "amount_cents": 1,
        })
        if code != 201:
            print("  长流水提交失败：", code, body)
            return
    print(f"\n== 长流水：已提交 30 笔（保温杯 {before[1]} → "
          f"{body['prices']['1']} 分） ==")

    # 2. Enable acceleration while a successful undo runs mid-preparation.
    undo = {}

    def undo_worker():
        code, payload = call("POST", "/api/undo/2")
        undo["code"], undo["body"] = code, payload

    thread = threading.Thread(target=undo_worker)
    thread.start()
    time.sleep(0.1)
    code, enabled = call("POST", "/api/accelerate", {"pause_ms": 800})
    thread.join()
    print("\n== 准备提速（期间撤销批次 #2） ==")
    print("启用 HTTP", code, json.dumps(
        {k: enabled.get(k) for k in ("status", "watermark_batch_id", "message")},
        ensure_ascii=False))
    print("撤销 HTTP", undo.get("code"), (undo.get("body") or {}).get("status"))
    _, after = call("GET", "/api/state")
    show("启用后", after)
    print("  提速状态：", after["acceleration"]["status"],
          "· 水位 #", after["acceleration"]["watermark_batch_id"])

    # 3. Fast-path receipt still carries the whole price table.
    code, receipt = call("POST", "/api/batches", {
        "title": "提速后提交", "mode": "set", "product_ids": [4], "amount_cents": 9900,
    })
    print("\n== 提速后提交（回执仍给出全表价格） ==")
    print("HTTP", code, "batch #", receipt.get("batch_id"),
          "· 回执商品数：", len(receipt.get("prices", {})))
    print("  机械键盘报价：", receipt.get("prices", {}).get("4", "?"))

    # 4. Two concurrent decreases that jointly go negative.
    barrier = threading.Barrier(2)
    race = {}

    def decrease(name):
        barrier.wait()
        payload = {"title": name, "mode": "decrease", "product_ids": [1], "amount_cents": 2000}
        race[name] = call("POST", "/api/batches", payload)

    threads = [threading.Thread(target=decrease, args=(n,)) for n in ("甲", "乙")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    print("\n== 两笔并发降价（单独合法，合起来为负） ==")
    ok = [code for code, _ in race.values() if code == 201]
    for name, (code, body) in race.items():
        print(f"  {name}: HTTP {code}", "成功" if code == 201 else body.get("error", ""))
    print("  成功笔数：", len(ok), "（应为 1）")
    _, final = call("GET", "/api/state")
    show("并发后", final)


def main() -> None:
    _, state = call("GET", "/api/state")
    print("server:", BASE)
    show("初始（恢复前）", state)

    if SCENARIO in ("all", "rollback"):
        scenario_rollback()
    if SCENARIO in ("all", "success"):
        scenario_success()
    if SCENARIO in ("accelerate",):
        scenario_accelerate()

    _, attempts = call("GET", "/api/undo-attempts")
    print("\n== 恢复操作记录（独立审计表）==")
    for a in reversed(attempts["attempts"]):
        print(f"  #{a['id']} 批次#{a['batch_id']} {a['status']:<11} {a['message'][:52]}")


if __name__ == "__main__":
    main()
