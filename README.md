# 分布式游戏排行榜与故障恢复实验平台

这是课程项目的排行榜后端。它提供成绩提交、最高分查询和排行榜，并把本地最高分刷新记录到 SQLite Outbox。配置对端即可启用异步复制。[课件故障验收手册](docs/fault-lab/course-topics.md)包含热点分片、CAS、节点迁移和实验复现。

## Windows 与 VS Code

在 VS Code 中打开项目文件夹，选择「终端 → 新建终端」，确认终端使用 PowerShell。然后在项目根目录执行以下命令。`py -3.12 --version` 应显示 Python 3.12.x。安装完成后，可在 VS Code 的 `Python: Select Interpreter` 中选择 `.venv` 下的 Python。

```powershell
py -3.12 --version
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pytest -q
```

从同一目录启动服务。保持终端打开，启动完成后可访问 [Swagger API 文档](http://127.0.0.1:8000/docs) 或 [健康检查](http://127.0.0.1:8000/health)。Swagger 中展开接口，然后点击 **Try it out → Execute**。Swagger 界面资源随项目提供，断网时仍可在本机使用。打包时请保留 `app/static/swagger/` 及其中的许可文件。[FastAPI 自托管文档](https://fastapi.tiangolo.com/how-to/custom-docs-ui-assets/)、[Swagger UI v5.35.0](https://github.com/swagger-api/swagger-ui/releases/tag/v5.35.0)

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

也可以另开一个 PowerShell 终端，执行以下命令提交成绩并查询榜单。

```powershell
$body = @{ request_id = 'req001'; player_id = 'zhangsan'; score = 950 } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8000/scores' -ContentType 'application/json' -Body $body
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/leaderboard'
Invoke-RestMethod -Uri 'http://127.0.0.1:8000/scores/zhangsan'
```

重复执行同一个提交会重放首次响应。要提交另一笔成绩，给它一个新的 `request_id`。按 **Ctrl+C** 停止服务。在相同目录使用相同数据库路径重新启动，已提交的数据仍可读取。

## 数据库配置

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `LEADERBOARD_DB_PATH` | `data/leaderboard.sqlite3` | SQLite 文件路径。相对路径从启动目录计算，父目录会自动创建。 |
| `LEADERBOARD_NODE_ID` | `node-1` | 本地 outbox 事件的来源。长度为 1–64 个字符，同一个节点重启时使用原来的值。 |

需要指定路径时，在**启动服务的同一个终端**先执行以下命令，再执行上面的启动命令。

```powershell
$env:LEADERBOARD_DB_PATH = Join-Path $PWD.Path 'data\demo.sqlite3'
$env:LEADERBOARD_NODE_ID = 'node-1'
```

测试使用 pytest 分配的临时文件数据库，可在本地服务运行期间执行。

## 双节点 Docker 部署（4 号）

需要 Docker Desktop（或 Linux 上的 docker + docker compose 插件）。

```bash
docker compose up -d --build
```

构建完成后打开 **http://localhost:8080**：页面左边是节点 A，右边是节点 B，两栏分别读取两个节点自己的 SQLite。
向节点 A 提交一条成绩，约 1 秒后节点 B 的出现同一条——这就是 2 号复制模块在起作用。

| 服务 | 容器 | 宿主机端口 | 数据卷 |
| --- | --- | --- | --- |
| node-a | `lb-node-a` | 8001 | `a-data` → `/var/lib/leaderboard` |
| node-b | `lb-node-b` | 8002 | `b-data` → `/var/lib/leaderboard` |
| web | `lb-web` | 8080 | 无（纯静态 + 反代） |

```bash
docker compose ps          # 三个服务应为 healthy / running
docker compose logs -f web # 看前端容器日志
docker compose down        # 停止（保留数据卷）
docker compose down -v     # 停止并删除数据，回到空榜单
```

端口被占用时，新建 `.env` 覆盖 `WEB_PORT` / `NODE_A_PORT` / `NODE_B_PORT` 后重新 `up`。

### 没有 Docker 时

```bash
python scripts/dev_local.py
```

脚本会起同样的两个节点（8001/8002）和一个 8080 的本地代理，路由规则与 `web/nginx.conf` 一致，
适合在装不上 Docker 的机器上联调与录屏。

### 前端与部署自检

```bash
python scripts/verify_acceptance.py            # 页面、提交、排行、读库对照、复制、幂等、排名
python scripts/verify_acceptance.py --persist  # 重启后再跑，检查数据是否还在
```

详细说明与实测记录见 [docs/frontend-deploy.md](docs/frontend-deploy.md)。

### 演示视频（按课程要求：预测 → 注入 → 对照 → 解释）

[▶ 播放实验演示（1 分 37 秒，带字幕）](docs/videos/experiment-demo.mp4) ｜ 字幕：[experiment-demo.srt](docs/videos/experiment-demo.srt)

- **预测**：停掉节点 B 后 A 仍可写；期间两节点不一致；B 恢复后自动追平。
- **注入**：真的 `docker stop lb-node-b`，并向 A 提交新成绩 `lisi / 990`。
- **对照**：A 写入成功（`improved=true`），B 端该玩家缺失；`docker start` 后 B 自动补齐。
- **解释**：违反的是「分区期间两节点强一致」；「最终一致」仍成立——事件在 outbox 排队，恢复后重放。
  第二个实验证明重复 `request_id` 被幂等表去重，重复提交不改变状态。

## 交接

- 四位同学可从 [交接手册](HANDOFF.md) 找到阅读顺序和各自的接入说明。
- 2 号阅读[集成指南](docs/integration-guide.md)，从 `app/database.py` 的 `merge_best_score` 和 `outbox` 接入复制。
- 3 号的[故障实验手册](docs/fault-lab/README.md)提供复现命令、结果对照和运行日志。
- 4 号使用 [API 契约](docs/api-contract.md) 对接前端，参考[集成指南](docs/integration-guide.md)中的容器启动和持久化约定。


