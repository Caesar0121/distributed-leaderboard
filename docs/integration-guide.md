# 双节点复制与部署交接指南

## 2 号同学的接入点

当前实现提供本地事务、持久化 outbox 和最高分合并函数。双节点通信、发送进度、远端事件去重和断网重放由复制阶段实现。

| 入口 | 用途 |
| --- | --- |
| `app.main.create_app(db_path=None, node_id=None)` | 创建 FastAPI 应用。显式参数可用于测试，省略时从环境变量读取。启动时初始化 SQLite 文件。 |
| `app.database.submit_score(db_path, submission, source_node_id)` | 处理本地客户端提交。`submission` 使用 `app.models.ScoreSubmission` 验证，来源节点使用已验证的 `LEADERBOARD_NODE_ID`。函数管理连接和事务，同 ID 内容冲突时抛出 `RequestIdConflict`。 |
| `app.database.connect_database(db_path)` | 返回新的 SQLite 连接，启用外键并等待数据库锁最多约 5 秒。调用方负责关闭连接。 |
| `app.database.merge_best_score(connection, player_id, score)` | 在调用方事务中合并一个已验证的成绩，返回 `(best_score, improved)`。该函数只更新玩家最高分，提交或回滚由调用方负责。 |

## 数据库表

| 表 | 字段与语义 |
| --- | --- |
| `player_scores` | `player_id TEXT` 主键，`best_score INTEGER` 为玩家当前最高分。 |
| `score_requests` | `request_id TEXT` 主键，`player_id TEXT` 和 `score INTEGER` 保存原请求，`best_score INTEGER` 和 `improved INTEGER` 保存首次响应。`improved` 存为 `0` 或 `1`。 |
| `outbox` | `sequence INTEGER` 是本数据库内递增的主键，`event_id TEXT` 是唯一的 UUID，`request_id TEXT` 唯一且引用 `score_requests`。`player_id TEXT`、`score INTEGER` 和 `source_node_id TEXT` 保存刷新最高分的玩家、新分数和来源。 |

保护上述字段、主键、唯一性和现有 API 字段语义。增加表或字段时使用兼容迁移，保留已有数据库。`request_id` 的幂等范围是当前数据库，outbox 只记录刷新最高分的提交。跨节点请求去重和跨节点重放首次响应需要另行设计。移除 `score_requests` 中的历史记录会改变 API 的重试行为。

本地提交先执行 `BEGIN IMMEDIATE`，在同一事务内检查请求 ID、更新最高分、记录请求，随后仅在最高分刷新时插入 outbox。事务提交后 HTTP 才返回。首次上榜（包括 0 分）会生成事件，低分、同分、重试和冲突均不会生成事件。outbox 暂时保留全部已提交事件。该表新增时从空表开始，既有成绩仍可查询，初始节点同步由复制阶段处理。

## 发送 outbox

给两个节点各自配置稳定的 `LEADERBOARD_NODE_ID`，例如 `node-a` 和 `node-b`，并使用各自的 SQLite 文件。发送端可按 `sequence` 升序批量读取已提交事件。

```sql
SELECT sequence, event_id, request_id, player_id, score, source_node_id
FROM outbox
WHERE sequence > ?
ORDER BY sequence ASC
LIMIT ?;
```

`sequence` 是源数据库内的读取游标，`event_id` 是传输、重试和接收端去重所用的事件 ID。将发送进度持久化到独立表。只有远端确认已经提交时才推进对应游标。批量发送中间出现失败时，保留失败事件以便重试，避免游标越过未确认事件。读取完批次即关闭数据库连接，再发网络请求。

## 接收与合并

1. 验证收到的 `event_id`、`source_node_id`、`player_id` 和整数 `score`。`app.models.Identifier` 和 `app.models.Score` 可复用。
2. 在接收端的同一个 SQLite 事务中，根据 `event_id` 检查或插入接收记录，并合并最高分。接收记录可用一张新增的表，`event_id` 为主键。接收过的事件直接确认，事务失败时保留发送端重试机会。
3. 在事务中调用 `merge_best_score`。例如在 `with closing(connect_database(db_path)) as conn, conn:` 代码块内执行 `conn.execute("BEGIN IMMEDIATE")`，再调用 `merge_best_score(conn, player_id, score)`，最后退出代码块提交。
4. 提交后回复成功。接收端使用合并函数直接更新 `player_scores`，避免通过 `submit_score` 把远端事件写回本地 outbox，形成循环。

验证时可以用两条同一玩家的事件，先应用高分、再应用低分、最后重放高分，查询结果应始终保留高分。继续用本地 API 合法提交更高分时，应新增一条事件，并使用当前节点作为来源。

## 4 号同学的前端与容器接入

- 使用 [API 契约](api-contract.md) 中的路径、JSON 字段和状态码。一次提交生成一个 `request_id`，网络重试继续用原 ID。页面刷新最高分使用查询接口。
- 部署入口为 `python -m uvicorn app.main:app --host 0.0.0.0 --port 8000`。从含 `app/` 的工作目录启动，运行环境为 Python 3.12，通过 `requirements.txt` 安装依赖。健康检查使用 `GET /health`。[Uvicorn 设置](https://uvicorn.dev/settings/)
- 设置 `LEADERBOARD_DB_PATH`，例如 `/var/lib/leaderboard/leaderboard.sqlite3`，将数据库所在的整个目录挂载到持久化卷，并让容器用户对该目录有写权限。为不同节点分配各自的卷和节点 ID。[Docker 卷文档](https://docs.docker.com/engine/storage/volumes/)
- 当前 API 未启用跨域访问，浏览器前端可经同源反向代理调用后端。联调时可从 `/docs` 试用四个接口，或从 `/openapi.json` 获取接口定义。
