# 双节点复制交接文档 · 给 3 号

课件的端到端实验与后续功能见[课件故障验收手册](fault-lab/course-topics.md)。

> 承接 1 号单节点后端，本文档汇总 2 号交付的复制链路、新增表/端点/环境变量、故障实验矩阵、已知边界，以及本地双节点联调命令。
> 阅读顺序建议：本文档第 1～2 节了解交付范围 → 第 5 节按顺序动手 → 第 3～4 节做实验与写报告 → 第 6 节查阅启动命令。

---

## 1. 2 号交付了什么

| 能力 | 实现位置 | 一句话说明 |
|---|---|---|
| 双节点通信 | `app/replication.py::_send_batch` + `POST /replication/events` | `httpx` 同步推送 JSON 批次到对端 |
| 发送进度持久化 | `replication_progress(peer_id, last_sequence)` | 每对 peer 独立游标，只增不减 |
| 远端事件去重 | `received_events(event_id PK)` | 重放同一批不再合并，直接确认 |
| 断网重放 | `replication_loop` + `drain_outbox` | 断网期间每轮失败但不推进游标，恢复后自动重放 |
| 跨节点最高分合并 | `database.receive_events` 内调 `merge_best_score` | 只抬高不降低，且不写回本地 outbox |

**未做、也不该由 2 号做**（避免 3 号误判为缺陷）：

- 跨节点 `request_id` 去重与首次响应重放——接入点明确"另行设计"。
- 热点分片、多节点环形拓扑——文档要求之外。
- 端点认证、TLS——部署层问题。

---

## 2. 新增的表、端点、环境变量

### 2.1 新增表（`initialize_database` 自动创建，旧库兼容）

| 表 | 关键字段 | 3 号做实验时的用途 |
|---|---|---|
| `replication_progress` | `peer_id PK, last_sequence, updated_at` | 观测某 peer 复制是否推进；断网时该值应停滞 |
| `received_events` | `event_id PK, source_node_id, request_id, player_id, score, received_at` | 核对"接收了多少、从谁接收、何时接收" |

> 均为 `CREATE TABLE IF NOT EXISTS` + STRICT，旧库启动后自动补齐，`player_scores / score_requests / outbox` 一律不动。`received_events` 不引用 `score_requests`，因为远端 `request_id` 本地不存在。

### 2.2 新增端点

`POST /replication/events`

- 请求体：`ReplicationBatch`，`events` 数组，1～1000 条
- 响应：`{"accepted": N}`
- **只有当 `accepted == len(events)` 时发送端才推进游标**

请求体校验失败返回 422（走既有 `RequestValidationError` 处理器），SQLite 异常返回 503（走既有 `database_error` 处理器）。

### 2.3 新增环境变量

| 变量 | 必填 | 默认 | 说明 |
|---|---|---|---|
| `LEADERBOARD_PEER_ID` | 否 | 无 | 对端节点 ID；与 `LEADERBOARD_NODE_ID` 相等时自动禁用复制并打 warning |
| `LEADERBOARD_PEER_URL` | 否 | 无 | 对端基址，例如 `http://127.0.0.1:8002` |
| `LEADERBOARD_REPLICATION_INTERVAL` | 否 | `1.0` | 轮询间隔（秒） |

任一 peer 变量缺失 → 复制循环不启动，1 号行为完全不受影响。单向复制只需给一端配置 peer 变量（例如只配 A），便于故障实验。

---

## 3. 3 号可用的故障实验场景与观测点

### 3.1 实验矩阵

| 编号 | 故障注入 | 操作 | 断言 |
|---|---|---|---|
| F1 | 对端离线 | 停 B，A 连续提交 3 条更高分 | A 的 `replication_progress.last_sequence` 停在断网前；`outbox` 保留 3 条 |
| F2 | 断网恢复 | 重启 B | 下一轮 `drain_outbox` 返回 3；B 的 `received_events` 新增 3；游标推进到最新 |
| F3 | 重复投递 | 手工 `POST /replication/events` 同一批两次 | B 的 `received_events` 行数不变；`player_scores` 不变 |
| F4 | 高低分乱序 | 先推高分，再推低分，最后重放高分 | B 的 `best_score` 始终等于高分（`merge_best_score` 的 `WHERE excluded > existing` + `event_id` 去重共同保证） |
| F5 | 接收端崩溃 | 用 SIGKILL 在 B 的 `receive_events` 中途杀进程 | B 无半提交（SQLite 单事务原子性）；A 下一轮重发整批成功 |
| F6 | 发送端崩溃 | SIGKILL A 的 uvicorn | 重启后 `replication_progress` 保留，未确认事件会被重发 |
| F7 | 单批超过上限 | 一次提交 >1000 条（分批推送） | `push_once` 一次只发 100 条，`drain_outbox` 循环直到清空 |
| F8 | 坏载荷 | 手工向 B 发 `score: -1` 或非整数 | 422；A 若真发出这种事件，游标不会推进（用于验证保守失败语义） |

### 3.2 关键观测命令

```powershell
# 查看 A 的发送游标
sqlite3 data/a.sqlite3 "SELECT * FROM replication_progress;"

# 查看 A 的待发事件
sqlite3 data/a.sqlite3 "SELECT sequence, player_id, score FROM outbox ORDER BY sequence;"

# 查看 B 的接收记录
sqlite3 data/b.sqlite3 "SELECT event_id, source_node_id, player_id, score, received_at FROM received_events ORDER BY received_at;"

# 对比两端最高分
curl http://127.0.0.1:8001/leaderboard
curl http://127.0.0.1:8002/leaderboard
```

也可以用两个 `TestClient` 完全在进程内复现（见 `tests/test_replication.py::test_end_to_end_two_nodes`），无需真起两个端口。

---

## 4. 已知边界与 3 号报告可写的"限制"章节

1. **整批原子**：接收端一批失败即整批回滚，发送端重发整批；不丢事件，但单批越大重传成本越高（默认 100）。3 号可测不同 `BATCH_SIZE` 对恢复时间的影响。
2. **持续 4xx 会卡游标**：若对端永久拒绝某事件，游标停在该批之前并持续告警。这是保守一致性选择，需要人工修数据；3 号可在报告中讨论"跳过 vs 阻塞"的权衡。
3. **跨节点 request_id 不去重**：同一 `request_id` 在两个节点分别提交被视为两次独立请求；`received_events` 只按 `event_id` 去重。这是接入点明确划出的范围外项。
4. **无认证**：`/replication/events` 未鉴权，仅适合可信内网/实验环境。
5. **单向配置即单向复制**：只给 A 配 peer 则 B→A 不复制。3 号做"半断开"实验可直接利用这一点。
6. **游标按 peer 独立**：扩展多节点拓扑时，每个 peer 一条 `replication_progress` 行，`advance_send_progress` 天然支持。

---

## 5. 3 号接入顺序建议

1. 跑 `pytest -q` 确认 1 号 + 2 号全部通过。
2. 按第 6 节起两个节点，用 Swagger 手工验证一次正常复制。
3. 用第 3.1 节 F1/F2 做断网重放，记录 `replication_progress` 与 `outbox` 的时序。
4. 用 F3/F4 验证幂等与合并顺序。
5. 需要更强故障注入时，可在 `_send_batch` 外层 `monkeypatch` 模拟 5xx/超时，或使用 `tc netem` 注入丢包/延迟。

---

## 6. 本地双节点联调

### 6.1 启动命令（PowerShell）

节点 A（终端 1）：

```powershell
$env:LEADERBOARD_DB_PATH="data/a.sqlite3"
$env:LEADERBOARD_NODE_ID="node-a"
$env:LEADERBOARD_PEER_ID="node-b"
$env:LEADERBOARD_PEER_URL="http://127.0.0.1:8002"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8001
```

节点 B（终端 2）：

```powershell
$env:LEADERBOARD_DB_PATH="data/b.sqlite3"
$env:LEADERBOARD_NODE_ID="node-b"
$env:LEADERBOARD_PEER_ID="node-a"
$env:LEADERBOARD_PEER_URL="http://127.0.0.1:8001"
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8002
```

> 也可以只给 A 配 peer、B 不配（单向复制），3 号做故障实验时更方便控制。
> 单节点启动方式不变，不设 `LEADERBOARD_PEER_*` 即退化为 1 号行为。

### 6.2 观测发送端（节点 A）

```powershell
# 发送游标：断网时应停滞
sqlite3 data/a.sqlite3 "SELECT * FROM replication_progress;"

# 待发事件：断网期间持续累积
sqlite3 data/a.sqlite3 "SELECT sequence, player_id, score, source_node_id FROM outbox ORDER BY sequence;"
```

### 6.3 观测接收端（节点 B）

```powershell
# 已接收事件
sqlite3 data/b.sqlite3 "SELECT event_id, source_node_id, player_id, score, received_at FROM received_events ORDER BY received_at;"

# 两端榜单对比
curl http://127.0.0.1:8001/leaderboard
curl http://127.0.0.1:8002/leaderboard
```

### 6.4 无需起端口的进程内复现

`tests/test_replication.py::test_end_to_end_two_nodes` 用两个 `TestClient` + `monkeypatch` 替换 `_send_batch`，可在单进程内完整验证复制链路，适合 CI 与快速回归：

```powershell
.\.venv\Scripts\python.exe -m pytest tests/test_replication.py -q
```

### 6.5 快速手工验证步骤

1. 启动 A、B（第 6.1 节），用 Swagger 打开 `http://127.0.0.1:8001/docs`。
2. `POST /scores` 提交 `{"request_id":"r1","player_id":"p1","score":800}`。
3. 等 1～2 秒，在 B 上 `GET /scores/p1`，应返回 `best_score: 800`。
4. 在 A 上再提交 `{"request_id":"r2","player_id":"p1","score":950}`，B 端 `best_score` 应更新为 950。
5. `Ctrl+C` 停 B，在 A 上再提交 2 条更高分，观察 `data/a.sqlite3` 的 `replication_progress.last_sequence` 不再前进。
6. 重启 B，等下一轮轮询后两端榜单一致。

---

**交付状态**：1 号语义零修改；2 号复制链路闭环；`pytest -q` 覆盖接收幂等、合并顺序、游标单调、断网保留与端到端复制。3 号可直接在 `tests/test_replication.py` 基础上扩展故障实验与报告。
