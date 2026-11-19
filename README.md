# 分布式游戏排行榜与故障恢复实验平台

这是课程项目的单节点后端。它提供成绩提交、最高分查询和排行榜，并把每次本地最高分刷新记录到 SQLite outbox，供后续复制模块读取。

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

## 交接

- 四位同学可从 [交接手册](HANDOFF.md) 找到阅读顺序和各自的接入说明。
- 2 号阅读[集成指南](docs/integration-guide.md)，从 `app/database.py` 的 `merge_best_score` 和 `outbox` 接入复制。
- 4 号使用 [API 契约](docs/api-contract.md) 对接前端，参考[集成指南](docs/integration-guide.md)中的容器启动和持久化约定。

## 提交到 GitHub

如果 4 号已经创建了团队仓库，先在 GitHub 复制仓库的 HTTPS 地址。在项目目录的上一级克隆仓库，进入克隆目录后创建 `feature/single-node-backend` 分支。将本项目的 `app/`、`tests/`、`docs/`、`requirements.txt`、`README.md`、`HANDOFF.md`、`.gitignore` 合并到克隆目录，保留团队已有的文档和配置。之后提交并推送该分支，在 GitHub 打开 Pull Request 给 4 号合并。

```powershell
$repoUrl = Read-Host '粘贴团队仓库的 HTTPS 地址'
git clone $repoUrl leaderboard-team
Set-Location .\leaderboard-team
git switch -c feature/single-node-backend
```

复制并合并文件后再执行以下命令。可先用 `git status --short` 核对准备提交的文件。

```powershell
git add .gitignore requirements.txt README.md HANDOFF.md app tests docs
git status --short
git commit -m "Implement single-node leaderboard backend"
git push -u origin feature/single-node-backend
```

如果团队决定直接用本目录建立仓库，在 GitHub 创建一个空仓库，跳过初始化 README、许可证和 `.gitignore`。然后在本项目根目录运行以下命令，在提示时粘贴 GitHub 显示的 HTTPS 地址。[GitHub 官方上传指南](https://docs.github.com/en/migrations/importing-source-code/using-the-command-line-to-import-source-code/adding-locally-hosted-code-to-github)

```powershell
git init -b main
git add .gitignore requirements.txt README.md HANDOFF.md app tests docs
git status --short
git commit -m "Implement single-node leaderboard backend"
$repoUrl = Read-Host '粘贴新仓库的 HTTPS 地址'
git remote add origin $repoUrl
git push -u origin main
```

如果提交时提示 `Author identity unknown`，在仓库目录执行 `git config user.name "你的名字"` 和 `git config user.email "你的 GitHub 邮箱"`，然后重试提交。推送时按 Git Credential Manager 的提示登录 GitHub。`.venv/` 和默认的 `data/` 已被忽略。
