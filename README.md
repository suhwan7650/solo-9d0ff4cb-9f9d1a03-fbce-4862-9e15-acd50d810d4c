# 价目表恢复台（price-recovery）

Flask + SQLite 的小型恢复页：内置样例商品与调价批次，可以批量给商品设价或增减价格，选中一个已提交的调价批次即可撤销。金额一律按**整数分**计。

## 启动

```bash
docker compose up --build -d
open http://127.0.0.1:8000     # 或直接 curl
docker compose logs -f        # 查看访问日志
```

样例库落在一个命名卷 `prices-data` 上（SQLite WAL）。想看「恢复前 → 恢复后」对比、或回到最初的样例状态：

```bash
docker compose down -v && docker compose up --build -d   # 重建样例库
```

本机没有 Docker 时也可以直接用 Python 起（依赖仅 Flask/gunicorn）：

```bash
python3 -m venv .venv && .venv/bin/pip install flask gunicorn
DATABASE=./data/prices.db .venv/bin/gunicorn -w 2 --threads 4 -b 0.0.0.0:8000 app:app
```

## 样例数据

| SKU | 商品 | 基础价 | 现价 |
| --- | --- | --- | --- |
| CUP-001 | 轻氧保温杯 | ¥32.00 | ¥27.00 |
| EAR-002 | 降噪蓝牙耳机 | ¥89.00 | ¥92.00 |
| SPK-003 | 便携蓝牙音箱 | ¥56.00 | ¥169.00 |
| KEY-004 | 机械键盘 87 键 | ¥129.00 | ¥129.00 |
| LMP-005 | 护眼台灯 | ¥45.00 | ¥35.00 |

预置 3 个已提交批次：

1. `#1 误提交 · 台灯点错小数位`：音箱设为 ¥199.00，台灯 +¥50.00（这是要撤销的误提交）
2. `#2 后补录入 · 促销回调`：音箱 −¥30.00，台灯 −¥60.00
3. `#3 后补录入 · 周末活动`：保温杯 −¥5.00，耳机 +¥3.00

- **撤销 #2 → 成功**：跳过 #2 后重放 #1、#3，音箱 ¥199.00、台灯 ¥95.00（恢复后结果页同时列出恢复前/后价格）。
- **撤销 #1 → 整批退回**：跳过 #1 后 #2 的台灯 −¥60.00 落在基础价 ¥45.00 上得到 −¥15.00，整次恢复回滚，现价、流水原样。
- 批次 **#1 #2 #3** 的顺序是刻意安排的：只要先撤销 #2（消费掉样例库唯一一次成功额度）再撤销其它批次就会被拒绝；先撤销 #1 的整批退回**不消耗**成功额度，所以同一库上可以依次演示两种结果。

## 语义与实现

### 金额

- 所有金额字段（基础价、调价值、现价）都是 SQLite `INTEGER` 的**分**；页面展示用 `divmod` 输出 `¥x.xx`，不经过浮点。
- API 只接受 JSON 整数或整数字符串（`"1234"`）；`12.5`、`true`、`-100`（作为「设为」/「增减」输入）都会被 400 拒绝。

### 批量调价

页面表单/`POST /api/batches` 两处入口共用 `db.create_batch`：

- 三种指令：`set`（设为指定价）、`increase`（现价 +N）、`decrease`（现价 −N），或 `items` 逐商品指令。
- 未启用提速时：提交前在同一个写事务中重放全部已提交批次，**先校验整批结果**：任一商品为负则整批 400 拒绝，不写任何流水。
- 已启用提速时：只读取 `current_prices` 现价缓存（并原子更新本批涉及的商品），**不再读取历史调价指令**；回执仍是原格式（`batch_id/title/created_at/adjustment_count/prices`），`prices` 给出该批生效后的**全表**价格。
- 两笔并发降价即便单独提交都合法，也会被 SQLite 写锁串行化；后到的一笔按前者生效后的价格校验，若合计为负则整批 400 拒绝，因此最多只有一笔成功。
- 批次写入后 `batches.status = 'committed'`；流水表 `adjustments` 只增不删。

### 提交提速（现价缓存）

旧库默认不启用提速，仍按上面的重放路径工作。值班员可在原网页点「启用提速」（或 `POST /api/accelerate`）：

1. 短写事务把 `acceleration_state.status` 置为 `preparing` 并领取准备令牌；
2. WAL 只读快照按水位（`MAX(batches.id)`）重放一次历史，得到现价；
3. 短写事务只补放快照之后新提交的批次，再把整表现价写入 `current_prices`，与状态 `enabled` 原子切换。

- **准备期间**：调价与撤销照常提交并生效（`preparing` 时提交仍走原重放路径，不受影响）。
- **纳入已生效改动**：若准备期间有撤销成功，生效事务会看到 `undo_results` 计数变化并重新取快照；其余在切换前提交的批次通过增量补放纳入，所以启用时的现价一定包含此前所有已生效的改动。
- **失败/中断**：状态记为 `failed`（未完成则停留在 `preparing`），提交仍按原流程可用；网页「重新准备」或再次调用接口即可重做，新一次准备会接管旧令牌，旧准备在写入前自动放弃。
- **撤销**：成功撤销在同一事务内刷新 `current_prices`，其后的调价按恢复后的价格校验；整批退回不写任何价格与流水，缓存保持原样。

### 撤销 / 恢复计算

撤销不是删除，而是**跳过选中批次、重放其余已提交批次**的重算：

1. **预演阶段（只读）**：按当前流水排掉选中批次算一遍，提前给出结果。
2. **生效阶段（`BEGIN IMMEDIATE` 写事务）**：在事务内重新取快照——
   - 冻结 `snapshot_batch_id = MAX(batches.id)`，重放 `id <= snapshot` 且排除选中批次的全部批次；
   - 因此**恢复计算期间提交的调价**（只要在生效事务前提交成功）都会被纳入重算，其余调价严格照原指令执行；
   - 若任一商品为负：整次恢复回滚，不写 `undo_results`、不把批次置为 `revoked`，现价与流水照旧（审计表 `undo_attempts` 另记一条 `rolled_back`），**提速已启用时现价缓存同样不动**；
   - 校验通过才把批次 `revoked` 并写入 `undo_results`；若提速已启用，同时用重算后的价格刷新 `current_prices`，之后的调价都按恢复后的价格校验。
3. 并发：提交与撤销都用 SQLite 写锁串行化；撤销的预演与生效之间允许并发提交，生效事务一定能看到它们。

### 样例库只允许成功撤销一批

- `undo_results` 表上建了 `UNIQUE INDEX undo_results_single ON undo_results((1))`，加上主键 `batch_id`，数据库层面最多一行成功结果。
- 成功撤销一批后：
  - **同批重交**：命中 `undo_results` 缓存，返回首次成功结果的完整快照（`status: "cached"`，不写任何价格/流水）；
  - **撤销其它批次**：409 拒绝（`status: "rejected"`，审计表记一笔）。

## 页面与接口

| 方法/路径 | 说明 |
| --- | --- |
| `GET /` | 价目表、批量调价表单、调价流水与撤销按钮、恢复结果卡片、审计记录 |
| `POST /pricing` | HTML 表单提交（`title`, `mode`, `product_ids[]`, `amount_cents`） |
| `POST /undo/<batch_id>` | HTML 撤销（可带 `pause_ms` 模拟计算耗时），结果页展示前/后价格 |
| `POST /accelerate` | HTML 启用提速（旧库回填现价缓存，可带 `pause_ms`） |
| `GET /api/state` | 完整状态 JSON（商品、批次、是否已成功撤销过、提速状态） |
| `POST /api/batches` | JSON 建批次；负价返回 400 |
| `POST /api/undo/<id>` | JSON 撤销；支持 `pause_ms` 制造「计算中」窗口 |
| `GET /api/undo-attempts` | 撤销审计记录 |
| `POST /api/accelerate` | JSON 启用提速；返回 `enabled` / `already_enabled` / `failed` / `superseded` |
| `GET /api/acceleration` | 提速状态与水位 |
| `GET /healthz` | 容器健康检查 |

`scripts/e2e.py` 可对运行中的实例跑完整演示：

```bash
python3 scripts/e2e.py http://127.0.0.1:8000 all
```

## 测试

```bash
pip install -r requirements.txt
PYTHONPATH=. python3 -m pytest tests -q
```

覆盖：整数分解析与拒绝、三种调价方式、负价整批拒绝、撤销跳过选中批次、整批退回、单次成功额度、同批重交缓存、计算期间并发提交纳入重算、计算期间提交导致重放负价整批退回、HTML/JSON 路由；以及提速相关：启用前后价格与重放一致、启用后提交不读取 `adjustments`、并发降价只放行一笔、撤销后的缓存刷新、准备期间调价/撤销、失败与中断后的重试、旧准备被新准备接管。

## 文件

- `db.py`：schema、样例数据、金额解析、重放、批次写入、现价缓存与提速状态
- `recovery.py`：撤销 / 恢复计算（预演 + 生效事务、缓存、单次额度、成功后刷新现价）
- `acceleration.py`：旧库的一次性现价回填（preparing → enabled，支持接管与重试）
- `app.py`：Flask 路由与模板过滤器
- `templates/index.html`, `static/`：单页界面（含「启用提速」卡片）
- `Dockerfile`, `docker-compose.yml`, `requirements.txt`
- `tests/`, `scripts/e2e.py`
