# 排行榜 API 契约 v1

默认服务地址为 `http://127.0.0.1:8000`。使用 UTF-8 JSON，提交成绩时设置 `Content-Type: application/json`。Swagger 位于 `/docs`，OpenAPI JSON 位于 `/openapi.json`。

| 方法与路径 | 成功 | 业务错误 |
| --- | --- | --- |
| `POST /scores` | `200`，返回该请求的提交结果 | `400`、`409`、`422`、`503` |
| `GET /leaderboard` | `200`，返回含 `rank` 的 `entries` 数组 | `503` |
| `GET /scores/{player_id}` | `200`，返回玩家当前最高分 | `404`、`422`、`503` |
| `GET /health` | `200`，返回 `status: "ok"` | `503` |

## `POST /scores`

请求示例

```json
{
  "request_id": "req001",
  "player_id": "zhangsan",
  "score": 950
}
```

- 三个字段都必填。额外字段返回 `422`。
- `player_id`、`request_id` 都是长度为 1–64 个字符的字符串，区分大小写，保留空白和原始字符。
- `score` 为 0 至 1000000000，包含两端。它必须是 JSON 整数。`true`、`false`、`"950"` 和 `950.0` 均返回 `422`。

首次提交成功示例

```json
{
  "request_id": "req001",
  "player_id": "zhangsan",
  "score": 950,
  "best_score": 950,
  "improved": true
}
```

`score` 是本次提交分数。`best_score` 是首次处理该请求时，合并成绩后得到的最高分。玩家首次上榜或分数严格提高时，`improved` 为 `true`。等于或低于当前最高分的合法请求仍返回 `200`，`improved` 为 `false`。

每个 `request_id` 在当前数据库中全局唯一。同一 `request_id`、`player_id` 和 `score` 的重试会重放首次成功响应。后续分数变动不会改变该响应。有效请求复用 `request_id` 并修改 `player_id` 或 `score` 时返回 `409`。客户端发起新提交时应生成新 ID，网络超时后用原始 ID 和请求内容重试。需要刷新当前最高分时调用查询接口。

## `GET /leaderboard`

返回当前全部玩家，按 `best_score` 降序排列。同分按 `player_id` 升序排列，使用 SQLite 默认的 `BINARY` 比较，区分大小写。数据库为空时返回 `{"entries":[]}`。

每项的 `rank` 是从 1 开始的整数，等于该项在本次排行榜中的顺序名次。同分玩家按上述顺序分别获得连续名次。刷新排行榜时，玩家的名次可能随最高分变动。

```json
{
  "entries": [
    {"player_id": "lisi", "best_score": 950, "rank": 1},
    {"player_id": "zhangsan", "best_score": 950, "rank": 2},
    {"player_id": "wangwu", "best_score": 810, "rank": 3}
  ]
}
```

## `GET /scores/{player_id}`

URL 路径中的 `player_id` 必须满足同样的长度限制。构造 URL 时对 ID 做百分号编码，如 `team/a` 使用 `/scores/team%2Fa`。如果 ID 中有独立的 `.` 或 `..` 路径段，使用可保留 `%2E` 编码的 HTTP 客户端，避免客户端或代理归一化路径。

```json
{"player_id": "zhangsan", "best_score": 950}
```

## `GET /health`

数据库核心表可读取时返回 `{"status":"ok"}`。数据库读失败时返回 `503`。检查执行只读查询，应用启动时会初始化表结构。

## 错误格式

业务错误返回 `error.code` 和 `error.message`。`422` 额外返回 `error.issues`。客户端使用 HTTP 状态码和 `error.code` 判断错误类型，界面可显示 `message`，校验错误的 `location` 指明请求部分和字段。

| HTTP 状态码 | `error.code` | 场景 |
| --- | --- | --- |
| `400` | `bad_request` | 请求体无法解码，例如非法 UTF-8。 |
| `404` | `player_not_found` | 当前数据库没有指定玩家。 |
| `409` | `request_id_conflict` | 同一个请求 ID 已用于另一个有效请求内容。 |
| `422` | `validation_error` | JSON 语法错误或请求数据不符合字段约束。 |
| `503` | `database_unavailable` | SQLite 操作失败，例如数据库持续锁定。数据库恢复后，提交请求可使用原 ID 重试。 |

```json
{
  "error": {
    "code": "validation_error",
    "message": "Invalid request.",
    "issues": [
      {"location": ["body", "score"], "message": "Input should be a valid integer"}
    ]
  }
}
```
