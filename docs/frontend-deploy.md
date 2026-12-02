# 前端与部署说明（4 号交付）

本文档说明排行榜前端、Docker 编排和本地联调方式，全部基于 1 号后端与 2 号复制模块，
**不修改任何业务逻辑，不重新实现排行榜算法与复制协议**。

---

## 1. 组成

```
├── Dockerfile              后端镜像（FastAPI + 复制模块，原样运行）
├── docker-compose.yml      node-a + node-b + web 三服务
├── .dockerignore
├── web/
│   ├── index.html          页面结构
│   ├── app.js              全部数据来自后端接口，无本地假数据
│   ├── style.css
│   ├── nginx.conf          静态托管 + 同源反代两个节点
│   └── Dockerfile          前端镜像
├── scripts/
│   ├── dev_local.py        无 Docker 时一键起两个节点 + 本地代理
│   └── verify_acceptance.py 验收脚本（15 项 + 重启持久化 6 项）
└── docs/frontend-deploy.md 本文件
```

## 2. 请求怎么走

```
浏览器  ──GET /api/a/leaderboard──►  web(nginx:8080)  ──► node-a:8000 /leaderboard
        ──POST /api/a/scores─────►                   ──► node-a:8000 /scores
        ──GET /api/b/leaderboard─►                   ──► node-b:8000 /leaderboard
```

两点原因让代理成为必需，而不是可选：

1. **后端没有开 CORS**（`docs/integration-guide.md` 明确写了"当前 API 未启用跨域访问，浏览器前端可经同源反向代理调用后端"）。
2. 页面只认 `/api/a`、`/api/b` 两个前缀，节点端口藏在网关后面，换端口只改 `nginx.conf` 一处。

`proxy_pass http://node-a:8000/;` 末尾的斜杠会剥掉 `/api/a/` 前缀，所以转发到后端的路径与
`docs/api-contract.md` 完全一致，后端不需要任何改动。

## 3. 前端用了哪些接口

| 用途 | 请求 | 用到的字段 |
| --- | --- | --- |
| 节点健康 | `GET /api/{a,b}/health` | `status` |
| 排行榜 | `GET /api/{a,b}/leaderboard` | `entries[].rank`、`entries[].player_id`、`entries[].best_score` |
| 提交成绩 | `POST /api/a/scores` | `request_id`、`player_id`、`score` → 响应 `best_score`、`improved` |
| 观察复制 | `GET /api/b/scores/{player_id}` | `best_score`（轮询直到追平，最多 12 秒） |

几个刻意的设计：

- **名次直接显示后端返回的 `rank`**，前端不重新排序，避免两套排名规则打架。
- **`request_id` 由前端生成**（`req-<时间戳>-<随机>`），"重试上一次请求"复用同一个 ID，
  用来演示契约里的幂等重放；改内容复用 ID 会拿到 `409 request_id_conflict`。
- **提交后轮询节点 B**，把"复制耗时约 X 秒"显示出来。这是真实的复制观测，不是假动画；
  超时就显示未同步，不美化。
- 自动刷新默认 3 秒，可关闭；手动刷新按钮随时可用。

## 4. 环境变量

| 变量 | 谁用 | 本部署取值 |
| --- | --- | --- |
| `LEADERBOARD_DB_PATH` | 后端 | `/var/lib/leaderboard/leaderboard.sqlite3` |
| `LEADERBOARD_NODE_ID` | 后端 | `node-a` / `node-b` |
| `LEADERBOARD_PEER_ID` | 2 号复制 | 互为对方节点 |
| `LEADERBOARD_PEER_URL` | 2 号复制 | `http://node-b:8000` / `http://node-a:8000` |
| `LEADERBOARD_REPLICATION_INTERVAL` | 2 号复制 | `1.0` 秒 |

`WEB_PORT`、`NODE_A_PORT`、`NODE_B_PORT` 可在 `.env` 覆盖，默认 8080 / 8001 / 8002。

## 5. 持久化

两个节点各自一个命名卷：

```yaml
volumes: [a-data:/var/lib/leaderboard]   # node-a
volumes: [b-data:/var/lib/leaderboard]   # node-b
```

- `docker compose restart` 或重建容器后数据仍在。
- `docker compose down` 保留卷；`down -v` 才会清空，用于把榜单恢复成空。

## 6. 实测记录

测试环境：Windows，Python 3.13 + 依赖按 `requirements.txt` 安装，两个 uvicorn 进程 + 本地代理（等价于容器里的两节点 + nginx）。

### 6.1 功能与复制（`python scripts/verify_acceptance.py`）

```
== 1. 页面与静态资源 ==                        PASS ×3
== 2. 通过前端代理提交成绩（真实写库） ==        PASS ×2   best_score=880 improved=True
== 3. 刷新排行榜（读到刚写的数据） ==            PASS ×2   rank=1
== 4. 接口与节点数据库对照 ==                    PASS ×2   A 1 条 / B 0 条
== 5. 观察 2 号复制模块把事件推到 B ==           PASS     耗时 0.9s
== 6. 请求幂等与冲突 ==                          PASS ×2   重放 200 / 改内容 409
== 7. 排名规则 ==                                PASS ×3
合计：15/15 通过
```

### 6.2 重启后的持久化（`--persist`）

停掉两个节点进程，用同一份数据目录重新启动后再跑：

```
A 节点重启后可访问          PASS
A 接口与数据库一致          PASS   接口 4 条 / 数据库 4 条
A 仍有成绩数据              PASS   4 条
B 节点重启后可访问          PASS
B 接口与数据库一致          PASS   接口 4 条 / 数据库 4 条
B 仍有成绩数据              PASS   4 条
合计：6/6 通过
```

同时查了 2 号新增的两张表，确认复制是真的跑过：

```
a: replication_progress [('node-b', 4)]   outbox 4   received_events 0
b: received_events 4                      outbox 0
```

### 6.3 真实 nginx 反代（已用 nginx 1.28.0 实测）

为了不让"代理"停留在纸面，把 `web/nginx.conf` **原文**嵌进一个最小 nginx 主配置，只替换 4 个部署相关值：

| 替换项 | 容器内 | 本机测试 |
| --- | --- | --- |
| `server node-a:8000;` | compose 服务名 | `server 127.0.0.1:8001;` |
| `server node-b:8000;` | compose 服务名 | `server 127.0.0.1:8002;` |
| `listen 80;` | 容器 80 | `listen 8080;` |
| `root /usr/share/nginx/html;` | 镜像内路径 | 本地 `web/` 绝对路径 |

其余每一行（location、`proxy_pass http://node_a/`、超时、`add_header`）原样不动。结果：

```
nginx -t                        → syntax is ok / test is successful
GET  http://127.0.0.1:8080/          → 200, 3617 bytes
GET  http://127.0.0.1:8080/app.js    → 200, 7326 bytes
GET  http://127.0.0.1:8080/style.css → 200, 5335 bytes
GET  http://127.0.0.1:8080/api/a/health → {"status":"ok"}
GET  http://127.0.0.1:8080/api/b/health → {"status":"ok"}
```

在这个真实 nginx 后面重跑验收脚本：**15/15 通过**；停掉两个节点再用同一数据目录重启：**6/6 通过**。
所以"`/api/a` 前缀剥离是否正确""反代会不会把中文 ID 弄坏""节点重启后页面还读不读得到数据"这三个问题已经落地验证。

### 6.4 官方 compose 解析器校验

用 Docker 官方 Compose 二进制（v5.8.1，独立 exe，不需要 daemon）校验编排文件：

```
$ docker-compose -f docker-compose.yml config --quiet
（exit 0，无输出）

$ docker-compose -f docker-compose.yml config
name: distributed-leaderboard
services:
  node-a: build=./  ports=8001->8000  volume=a-data:/var/lib/leaderboard
  node-b: build=./  ports=8002->8000  volume=b-data:/var/lib/leaderboard
  web:    build=./web  ports=8080->80  depends_on=[node-a, node-b]
```

这说明变量插值、卷挂载、端口映射、`depends_on` 都能被官方解析器接受，不只是"YAML 能读"。

### 6.5 镜像构建模拟

Docker 需要容器引擎，本机没有；但可以把镜像做的事情原样在本地做一遍，验证 Dockerfile 的内容集合是否正确：

1. 只复制 Dockerfile 会 `COPY` 的两样东西：`requirements.txt` 和 `app/`；
2. 干净目标目录执行 `pip install -r requirements.txt`；
3. 用镜像的 `CMD`（`python -m uvicorn app.main:app --host 0.0.0.0 --port 8000`）和 compose 的 `LEADERBOARD_*` 环境变量启动；
4. 打接口并检查数据库文件。

结果：

```
/health           -> 200 {"status":"ok"}
POST /scores      -> {"player_id":"simplayer","best_score":777,...,"improved":true}
GET  /leaderboard -> {"entries":[{"player_id":"simplayer","best_score":777,"rank":1}]}
数据库文件         -> leaderboard.sqlite3 (57344 bytes)
```

也就是说镜像里"装依赖 → 启动 → 写库"这条链路是通的；剩下未验证的只有容器引擎本身（构建、网络、卷）。

### 6.6 容器内实跑（Docker Engine 29.1.3 / Compose 2.40.3）

开发机原本没有 Docker，通过 WSL2 + Docker Engine 搭出一套，直接对 `docker-compose.yml` 执行：

```
$ docker compose up -d --build
 Container lb-node-a  Healthy
 Container lb-node-b  Healthy
 Container lb-web     Started

$ docker compose ps
lb-node-a   Up (healthy)   0.0.0.0:8001->8000/tcp
lb-node-b   Up (healthy)   0.0.0.0:8002->8000/tcp
lb-web      Up (healthy)   0.0.0.0:8080->80/tcp
```

在容器栈上重跑验收（页面走 8080，数据库用 `docker cp` 从容器里拷出来逐条对照）：

```
三个容器都在运行                     PASS
首页 / app.js / style.css            PASS ×3
提交成绩（真实写库）                 PASS ×2   best_score=880 improved=True
刷新读到数据                         PASS ×2   rank=1
A 接口 = 容器内 SQLite               PASS     1 条 / 1 条
B 接口 = 容器内 SQLite               PASS     1 条 / 1 条
B 端收到复制                         PASS     耗时 < 1s
幂等重放 / 改内容 409                PASS ×2
排名规则                             PASS ×2
docker compose restart 后数据仍在     PASS     4 条 → 4 条
合计：17/17 通过
```

另外单独验证了卷的持久化：`docker compose down`（不带 `-v`）再 `up -d`，榜单仍是原来 4 条，
`docker volume ls` 显示 `distributed-leaderboard_a-data` / `_b-data` 保留。

### 6.7 页面视觉与交互（headless Chrome 实拍）

用本机 Chrome 无头模式访问 `http://localhost:8080`（容器内 nginx），逐屏截图并驱动交互：

| 场景 | 结果 |
| --- | --- |
| 页面总览 | 两栏各 4–5 行，徽章均为绿色「正常 · database ok」 |
| 提交 `zhangsan / 950` | 结果条显示「节点 B 已同步 · 耗时约 0.4 s」，两栏同时出现该玩家 |
| 点「重试上一次请求」 | 榜单不新增行，分数不变（幂等） |
| `docker compose restart` 后刷新 | 数据仍在 |
| `docker stop lb-node-b` | A 仍 5 条且正常，B 徽章变红「离线」、表格空 |
| `docker start lb-node-b` | B 恢复 5 条 |

截图见本目录 `screenshots/`（01–07）。

**页面总览**（两栏都是绿色「正常」）：

![页面总览](screenshots/01-overview.png)

**提交 `zhangsan / 950`**：结果条显示「节点 B 已同步 · 耗时约 0.4 s」，两栏同时出现该玩家：

![提交后节点 B 同步](screenshots/03-submit.png)

**重试上一次请求**：榜单不新增行，分数不变（幂等）：

![重试幂等](screenshots/04-retry.png)

**`docker compose restart` 后刷新**：数据仍在：

![重启后数据仍在](screenshots/05-after-restart.png)

**`docker stop lb-node-b`**：A 仍 5 条且正常，B 徽章变红「离线」、表格空：

![停掉节点 B](screenshots/06-node-b-down.png)

**`docker start lb-node-b`**：B 恢复 5 条：

![恢复后](screenshots/07-recovered.png)

### 6.8 仍未验证的部分

| 项目 | 状态 | 原因 |
| --- | --- | --- |
| Windows 原生 Docker Desktop | 未做 | 本机用 WSL2 内的 Docker Engine 验证；跑的是同一个 `docker compose` 文件 |
| 真机多浏览器/移动端适配 | 未做 | 只在 Chrome 1440×1000 视口下看过 |

Docker 的构建、启动、网络、卷、重启持久化，以及页面视觉与交互，都已经在真容器里跑过。

## 7. 复跑步骤（已验证）

```bash
docker compose up -d --build
docker compose ps                     # 三个服务 healthy
curl http://localhost:8080/api/a/health   # {"status":"ok"}
curl http://localhost:8080/api/b/health   # {"status":"ok"}
```

然后：

1. 打开 http://localhost:8080 ，两栏都应显示"正常"。
2. 提交 `player=zhangsan, score=950`，左侧立即出现，右侧约 1 秒后出现。
3. `docker compose restart`，刷新页面，成绩仍在。
4. `docker compose down` 再 `up -d`（不带 `-v`），成绩仍在。
5. `docker compose down -v` 再 `up -d`，榜单清空。

## 8. 已知问题

- **`requirements.txt` 缺 `httpx`**：`app/replication.py` 里 `import httpx`，而依赖清单只有 `httpx2`。
  干净环境执行 `pip install -r requirements.txt` 后 `import app.main` 会直接 `ModuleNotFoundError: httpx`，
  容器同样起不来。本次已在该文件补一行 `httpx==0.29.0`，需要 2 号确认（详见 PR 说明）。
- 后端未开 CORS，任何"前端直连 8001/8002"的方案都不可行，必须走同源代理。
- 页面没有做鉴权，只适合课堂演示环境。
- 排行榜一次拉全量，玩家上万时表格会很长；合同里没有分页接口，暂不做前端假分页。
