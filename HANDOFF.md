# 1 号交接手册｜游戏排行榜单节点后端

## 1. 这里交接什么

这个项目用游戏排行榜研究分布式系统。1 号交付的是可以单独运行的后端。它接收成绩、保存每位玩家的最高分，并提供排行榜。其他同学可以在这份代码上接入节点复制、设计故障实验、制作网页和整理报告。

## 2. 已完成的功能

| 功能 | 目前能做什么 |
| --- | --- |
| 上传玩家成绩 | 提交 `player_id`、`score` 和 `request_id`。成绩必须是 0～1000000000 的整数，两个 ID 的长度为 1～64 个字符。 |
| 查询排行榜及名次 | 最高分从高到低，同分按 `player_id` 升序。同分玩家依次获得连续名次，例如第 2 和第 3。 |
| SQLite 持久化 | 已提交数据保存在数据库文件中，使用同一个文件重启服务后可以继续查询。 |
| 历史最高分保护 | 新玩家会进入榜单。已有玩家只有提交更高分时才刷新最高分。 |
| `request_id` 去重与冲突 | 相同 ID 和内容重试会拿到首次成功响应。如果复用 ID 却改了玩家或成绩，会收到 `409`。 |
| 并发安全 | 多个请求同时更新同一位玩家时，SQLite 会协调写入，避免较低分覆盖较高分。 |
| Outbox 事件记录 | 玩家首次上榜或刷新最高分时，在同一次数据库提交里保存一条事件，供 2 号读取。 |
| API 和自动化测试 | 提供提交、排行榜、玩家查询和健康检查四个接口，可在 Swagger 试用。pytest 覆盖业务规则、重启、并发和 Outbox 回滚。 |

## 3. 文件怎么找

```text
distributed-leaderboard/
├── HANDOFF.md                     本交接手册
├── README.md                      安装、运行、数据库配置和 Git 操作
├── requirements.txt               固定版本的 Python 依赖
├── .gitignore                     排除本地环境、运行数据、缓存和敏感配置
├── app/
│   ├── __init__.py                Python 包标记
│   ├── main.py                    FastAPI 启动入口、路由、错误响应和 Swagger
│   ├── models.py                  请求与响应字段、输入校验规则
│   ├── database.py                建表、最高分合并、请求去重、Outbox 和查询
│   └── static/swagger/            本地 Swagger 的 JS、CSS 和许可证
├── docs/
│   ├── api-contract.md            HTTP 路径、JSON、状态码和排名规则
│   └── integration-guide.md       复制模块的接入点及容器部署约定
└── tests/
    └── test_api.py                业务、接口、并发、持久化和 Outbox 测试
```

首次启动会按需创建 `data/leaderboard.sqlite3`。运行数据库和 `.venv/` 都保留在各自电脑上。

## 4. 如何在 Windows 运行

交接版本发布后，请使用有团队仓库访问权限的 GitHub 账号。安装 Git 和 Python 3.12，在 PowerShell 中逐行执行。`pytest` 完成后再启动服务。

```powershell
git clone https://github.com/Caesar0121/distributed-leaderboard.git
Set-Location .\distributed-leaderboard
py -3.12 --version
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

- 用 [Swagger](http://127.0.0.1:8000/docs) 试用接口，展开接口后点击 **Try it out → Execute**。
- 用 [排行榜](http://127.0.0.1:8000/leaderboard) 查看 JSON，用[健康检查](http://127.0.0.1:8000/health) 确认服务已启动。按 **Ctrl+C** 停止服务。
- 默认从项目目录使用 `data/leaderboard.sqlite3`。如需指定其他文件，在启动服务的同一个终端里设置 `LEADERBOARD_DB_PATH`，方法见 [README](README.md#数据库配置)。

## 5. 给 2 号｜复制和数据合并

建议按顺序读 [集成指南](docs/integration-guide.md)、[数据库代码](app/database.py)、[API 契约](docs/api-contract.md)。需要确认启动配置时，再看 [FastAPI 入口](app/main.py) 的 `create_app`。

- `submit_score(db_path, submission, source_node_id)` 处理本地 API 提交，负责整个写入事务。`POST /scores`、`GET /leaderboard`、`GET /scores/{player_id}` 和 `GET /health` 都可直接用于联调。
- `connect_database(db_path)` 打开 SQLite 连接并启用外键。`merge_best_score(connection, player_id, score)` 在调用方事务中合并已校验的远端分数，返回 `(best_score, improved)`。由调用方提交或回滚。远端成绩走合并函数，避免被重新写为本地发送事件。
- `create_app(db_path=None, node_id=None)` 允许测试为不同应用传入各自的数据库和节点 ID。部署时可分别设置 `LEADERBOARD_DB_PATH` 和 `LEADERBOARD_NODE_ID`。

| SQLite 表 | 存什么 |
| --- | --- |
| `player_scores` | `player_id` 为主键，`best_score` 为当前最高分。 |
| `score_requests` | `request_id` 为主键，保存 `player_id`、`score` 和首次响应对应的 `best_score`、`improved`。 |
| `outbox` | `sequence` 是本库的递增读取游标。`event_id` 是唯一 UUID。另有 `request_id`、`player_id`、`score` 和 `source_node_id`。`request_id` 唯一且引用请求表。 |

保持现有 API 字段、主键、唯一约束和历史请求记录的语义。最高分、请求记录和需要产生的 Outbox 事件由同一事务提交。低分、同分、重试和冲突都不会生成新事件。本地请求 ID 的去重范围是当前数据库。

可以先让两个节点使用各自的数据库文件和节点 ID，再按 `sequence` 读取已提交事件。节点间发送、确认和重试、接收端按 `event_id` 去重、断网后重放、跨节点合并流程和热点分片方案由 2 号接着实现。合并函数可直接用于接收事务，远端确认和发送进度由复制模块管理。

## 6. 给 3 号｜测试和实验

从 [tests/test_api.py](tests/test_api.py) 开始，运行第 4 节的 pytest 命令。每次测试使用临时数据库，可以在演示服务运行时执行。

- 成绩规则、输入校验和排名测试验证了首次上榜、高低分更新、同分编号，以及非法输入被拒绝。
- 幂等、并发和应用重启测试验证了请求重放、`409` 冲突、同时写同一玩家、重启后成绩和请求仍可读取。
- Outbox 测试验证了事件生成规则、并发重试只写一次，以及事件插入失败时成绩和请求一起回滚。另有健康检查和本地 Swagger 资源用例。
- 可以先录制单节点提交、查询和重启。网络分区、断网补发、乱序与重复远端消息、节点恢复和分片相关实验，等 2 号对应功能接入后再安排。

## 7. 给 4 号｜网页和 Docker

先看 [API 契约](docs/api-contract.md)，再看 [README](README.md) 的启动方式和[集成指南的容器段落](docs/integration-guide.md#4-号同学的前端与容器接入)。

向 `POST /scores` 发送 `Content-Type: application/json` 的请求。每次新提交生成一个 `request_id`，超时重试沿用原 ID 和内容。

```json
{"request_id":"req001","player_id":"zhangsan","score":950}
```

成功返回 `200`。响应中的 `best_score` 是首次处理这笔请求时的最高分，`improved` 表示这笔请求是否让玩家首次上榜或刷新了最高分。需要当前名次时查询排行榜。

调用 `GET /leaderboard` 后按 `entries` 的返回顺序画表格。`rank` 用来显示名次，`player_id` 显示玩家并作为列表行的唯一标识，`best_score` 显示最高分。每次刷新使用新响应中的名次。

```json
{"entries":[{"player_id":"zhangsan","best_score":950,"rank":1}]}
```

- `GET /health` 返回 `200` 和 `{"status":"ok"}` 表示数据库核心表可读。浏览器联调可通过同源代理访问后端。
- 容器内从项目目录用 `python -m uvicorn app.main:app --host 0.0.0.0 --port 8000` 启动。将 `LEADERBOARD_DB_PATH` 指向有写权限的持久化卷内，例如 `/var/lib/leaderboard/leaderboard.sqlite3`。挂载数据库所在的整个目录。不同节点使用各自的卷和节点 ID。
- 打包时带上 `app/static/swagger/` 的 JS、CSS 和许可证，Swagger 通过后端本地提供这些文件。

## 8. 给 5 号｜报告可引用的资料

可以写入报告的路径是「客户端 → FastAPI → SQLite」。本地事务把成绩更新、首次请求结果和需要记录的 Outbox 事件一起提交。请求响应见 [API 契约](docs/api-contract.md)，表结构与复用边界见 [集成指南](docs/integration-guide.md)，可复查的断言见 [测试文件](tests/test_api.py)。最终验收结论和数字见下一节。

双节点最终一致性、断网恢复、跨节点故障和热点分片的结果栏先标待测。等 2、3 号完成实现和实际实验后，再引用对应的日志、录屏和测量结果。

## 9. 验收与已知限制

- 单节点最终验收为 **CONDITIONAL PASS**，未发现 P0 问题。验收时项目环境和全新 Python 3.12 环境各是 **36 通过、0 失败、0 跳过**。另用独立 Uvicorn 进程和临时数据库验证了真实 HTTP、并发写入、进程重启、Outbox 回滚和 Swagger 渲染。
- P1 已修复。`.env.local`、`.env.production` 等环境配置及常见私钥文件会被 Git 忽略。可提交不含秘密的 `.env.example`，当前项目没有该文件。
- P2 保留。SQLite 同一时间只有一个写入事务，已提交请求的重放也会竞争写锁。验收中持续持锁约 5.6 秒时，API 返回 `503`，释放锁后可用原 ID 重试。
- 后续工作包括节点间复制和恢复、分布式故障实验、热点分片、前端与 Docker 部署，以及对应的报告和答辩材料。

## 10. GitHub 版本信息

团队仓库为 [Caesar0121/distributed-leaderboard](https://github.com/Caesar0121/distributed-leaderboard)。交接 commit ID 待推送并核验后公布。发布后，可在 GitHub 打开此文件查看历史，或在克隆目录用下面的命令查找首次加入本交接手册的提交。

```powershell
git log -1 --diff-filter=A --format=%H -- HANDOFF.md
```
