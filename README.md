# WaveMonitor

股票与衍生品价格监控服务：按配置的标的与数据源轮询行情，在触及支撑/阻力等规则时记录告警，并可通过 Telegram 推送。

## 功能概览

- **标的管理**：配置名称、支撑/阻力、阈值及多数据源映射（交易所、品种、是否启用）
- **仪表盘**：系统运行状态与全宽价格监控表格
- **告警与诊断**：最近告警、Telegram 测试告警与各数据源最近错误
- **Telegram**：配置 `TELEGRAM_BOT_TOKEN` 与 `TELEGRAM_CHAT_ID` 后可发送测试消息与告警
- **访问验证**：可通过 `WAVEMONITOR_WEB_PASSWORD` 启用首次访问密码验证（无需账号）

## 技术栈

| 层级 | 说明 |
| --- | --- |
| 后端 | Python 3.11+、FastAPI、SQLModel、SQLite |
| 前端 | React、TypeScript、Vite、Wouter |
| 部署 | Docker Compose |

API 约定见 [`backend/API_CONTRACT.md`](backend/API_CONTRACT.md)。
架构决策及其历史背景见 [`docs/adr/`](docs/adr/README.md)。

---

## 环境要求

### 使用 Docker 部署（推荐）

| 依赖 | 版本建议 |
| --- | --- |
| Docker | 24+ |
| Docker Compose | v2（`docker compose` 子命令） |
| 架构 | Linux amd64（x86_64）或 arm64（aarch64）；不支持 32 位 ARM |
| 磁盘 | 需预留镜像与数据库空间；部署端不再需要构建缓存 |
| 网络 | 部署端需能访问 `ghcr.io` 拉取镜像；容器需访问 Binance / Hyperliquid / Yahoo Finance 等行情服务 |

### 本地开发

| 依赖 | 版本建议 |
| --- | --- |
| Python | 3.11+ |
| Node.js | 20+（与 `frontend/Dockerfile` 中 Node 24 构建环境兼容即可） |
| npm | 随 Node 安装 |

---

## 安装与部署（Docker Compose）

使用 GitHub Actions 已发布的 GHCR 镜像部署，**无需克隆仓库、下载源码或在服务器编译**。
服务器只需 Docker、Docker Compose，以及用于下载配置文件的 `curl`。

### 1. 创建部署目录并下载配置

在首次部署时执行以下命令，仅下载两个配置文件，不下载应用源码：

```bash copy Copy Deployment Setup
mkdir wavemonitor
cd wavemonitor
curl -fSL https://raw.githubusercontent.com/svlic/wavemonitor/main/docker-compose.yml -o docker-compose.yml
curl -fSL https://raw.githubusercontent.com/svlic/wavemonitor/main/.env.example -o .env.example
```

后续部署与运维命令均在此**部署目录**（含 `docker-compose.yml` 的目录）执行。
已有部署时直接进入原目录，保留原 `.env` 和数据卷，不要重复初始化或覆盖配置。

### 2. 配置环境变量

首次部署时复制模板，然后编辑 `.env`，按需填写访问密码和 Telegram 配置：

```bash copy Copy Environment Setup
cp .env.example .env
```

**完整配置示例**（按需修改；勿将含真实 Token 的 `.env` 提交到 Git）：

```bash
# ---------- Docker 镜像 ----------
WAVEMONITOR_IMAGE_PREFIX=ghcr.io/svlic/wavemonitor
# 可改为已发布的 v* 标签或 sha-<完整提交 SHA>，前后端使用相同标签
WAVEMONITOR_IMAGE_TAG=latest

# ---------- Telegram（可选；不填则仅 Web 告警，不推送）----------
# 在 @BotFather 创建 Bot 后获得的 Token
TELEGRAM_BOT_TOKEN=123456789:AAxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
# 接收告警的 Chat ID（可为个人、群组或频道；频道常用 -100 开头）
TELEGRAM_CHAT_ID=-1001234567890

# ---------- 可选：Web 访问验证（不填则关闭密码验证）----------
# 首次访问前端和受保护 /api 时使用的共享密码，无需账号
WAVEMONITOR_WEB_PASSWORD=change-me
# 可选：Cookie 签名密钥；不填则在首次启动时自动生成并保存在 SQLite 同目录（Docker 为 /data/session_secret）
# WAVEMONITOR_SESSION_SECRET=
# 可选：所有行情数据源使用的 SOCKS5 代理；推荐 socks5h，让 DNS 查询也经过代理
# WAVEMONITOR_SOCKS5_PROXY=socks5h://proxy-host:1080
```

模板中的 `DATABASE_URL` 与 `VITE_API_BASE_URL` 仅供源码开发使用，镜像部署无需修改，
Compose 不读取这两项的模板值；Docker 后端数据库路径固定在数据卷内，前端通过同源 `/api` 访问后端。

**Docker Compose 实际注入后端的变量**（定义在 `docker-compose.yml`）：

| 变量 | Compose 中的值 | 说明 |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:////data/wavemonitor.sqlite3` | 固定写在 compose 中，覆盖 `.env` 里同名项对**容器**无效 |
| `TELEGRAM_BOT_TOKEN` | 从宿主机 `.env` 或环境传入 | 空则 Telegram 未就绪 |
| `TELEGRAM_CHAT_ID` | 从宿主机 `.env` 或环境传入 | 须与 Token 同时配置 |
| `WAVEMONITOR_WEB_PASSWORD` | 从宿主机 `.env` 或环境传入 | 空则关闭访问验证；设置后首次访问需输入共享密码 |
| `WAVEMONITOR_SESSION_SECRET` | 可选；未设置时自动生成并写入数据卷 `/data/session_secret` | 覆盖自动生成的 Cookie 签名密钥（多实例部署时需显式配置同一密钥） |
| `WAVEMONITOR_SOCKS5_PROXY` | 从宿主机 `.env` 或环境传入 | 可选；代理 YFinance、Binance 和 Hyperliquid 的行情轮询及标的查询；推荐使用 `socks5h://` |

Compose **不会**自动把 `WAVEMONITOR_POLL_INTERVAL_SECONDS`、`WAVEMONITOR_MONITORING_DISABLED` 传入容器。若要在 Docker 中调整轮询间隔或关闭调度，在 `docker-compose.yml` 的 `backend.environment` 中增加，例如：

```yaml
    environment:
      DATABASE_URL: sqlite:////data/wavemonitor.sqlite3
      TELEGRAM_BOT_TOKEN: ${TELEGRAM_BOT_TOKEN:-}
      TELEGRAM_CHAT_ID: ${TELEGRAM_CHAT_ID:-}
      WAVEMONITOR_POLL_INTERVAL_SECONDS: "120"
      # WAVEMONITOR_MONITORING_DISABLED: "1"   # 设为 1/true/yes 可关闭后台轮询
```

### 3. 拉取镜像并启动

```bash
docker compose pull && docker compose up -d --no-build
```

默认拉取 `ghcr.io/svlic/wavemonitor-backend:latest` 和
`ghcr.io/svlic/wavemonitor-frontend:latest`。两个镜像均包含 `linux/amd64` 与
`linux/arm64`，Docker 自动选择宿主机架构，无需手动指定 `platform`。
`frontend` 会等待 `backend` 健康检查通过后再启动。

**首次发布前提**：仓库的 GitHub Actions 工作流必须先成功发布两个镜像，才能拉取。
GHCR 新建包默认可能为私有；维护者需在两个包的 Package settings 中将可见性改为
Public，才能免登录部署。若保持私有，部署者需使用具有包读取权限的账号及
`read:packages` 令牌登录（令牌通过标准输入，不写入 Compose 或命令历史）：

```bash
read -rsp 'GHCR token: ' GHCR_TOKEN; echo
printf '%s' "$GHCR_TOKEN" | docker login ghcr.io -u YOUR_GITHUB_USERNAME --password-stdin
unset GHCR_TOKEN
```

**版本选择**：`latest` 跟随 `main` 的成功构建；生产环境建议将 `.env` 的
`WAVEMONITOR_IMAGE_TAG` 固定为已发布的 `v1.2.3` 等 Git 标签，或
`sha-<40 位完整提交 SHA>`，避免更新时意外切换版本。前后端共用此标签。
回退时改回此前已发布的标签，再执行同一条拉取与启动命令；镜像回退不会还原数据库，
涉及数据库迁移时应先备份并确认兼容性。

Fork 部署时，将 `WAVEMONITOR_IMAGE_PREFIX` 改为小写的
`ghcr.io/<owner>/<repo>`，并确认该仓库已发布对应镜像。

**升级提醒**：从曾持久化行情观测的旧版本升级时，后端启动迁移会删除已废弃的
`priceobservation` 表。该表不再用于产品功能；如需自行留存其中的历史行情，请先备份
SQLite 数据库再升级。

### 4. 访问与验证

| 入口 | 地址 | 说明 |
| --- | --- | --- |
| **Web 管理界面** | <http://localhost:54002> | 日常使用入口；`/api` 由 Nginx 转发到后端 |
| 后端 API（直连） | <http://localhost:8000> | 调试、脚本调用 |
| 健康检查 | <http://localhost:54002/health> 或 <http://localhost:8000/health> | 应返回 JSON，含 `status`、`telegram_ready` |

命令行快速检查：

```bash
curl -s http://localhost:54002/health | python3 -m json.tool
curl -s http://localhost:8000/api/runtime | python3 -m json.tool
```

在 Web 界面中：

1. 若设置了 `WAVEMONITOR_WEB_PASSWORD`，先在中文访问验证页输入共享密码；会话通过 7 天有效的 `HttpOnly` Cookie 保持。
2. 打开 **标的管理**，新建标的并配置支撑/阻力、阈值及数据源（YFinance / Binance / Hyperliquid 等）；Symbol 输入框会通过实时查询接口给出候选项，也支持手动输入。
3. 在 **仪表盘** 查看 `scheduler_ready`、`polled_sources` 与全宽价格监控表格。
4. 在 **告警与诊断** 查看最近告警；若已配置 Telegram，发送测试告警（或 `POST /api/telegram/test`）并查看数据源错误。

**一次性告警**：同一标的、同一行情源、同一规则配置周期内，相同告警条件只记录和
推送一次。阻力突破按阻力位区分，支撑跌破按支撑位区分，接近支撑按支撑位和整数
百分点档位区分，盈亏比整个周期一次。价格离开后再进入相同条件、服务重启或暂停再
恢复均不会重新提醒；不同价位或更近的新档位仍可首次提醒。修改支撑/阻力、阈值等
规则字段会开始新周期，名称或启停修改不会。升级前的本周期告警历史也参与去重；
当前 Telegram 发送失败仍会消耗该次告警，不会因价格再次命中而重发。

### 5. 日常运维

```bash
# 查看日志
docker compose logs -f
docker compose logs -f backend
docker compose logs -f frontend

# 停止服务（保留数据卷）
docker compose down

# 停止并删除数据库卷（清空 SQLite，慎用）
docker compose down -v

# 拉取所选标签的新镜像并重建容器（单实例更新会短暂中断服务）
docker compose pull && docker compose up -d --no-build
```

**数据持久化**：SQLite 保存在 Docker 命名卷 `wavemonitor-sqlite`，挂载到后端容器
`/data/wavemonitor.sqlite3`。标的、告警、规则状态和 Telegram 投递记录会持久化；最新行情
和数据源错误仅保存在后端进程内存中。删除卷会丢失全部持久化数据。

**端口说明**：

- `54002:8080` — 前端 Nginx（对外 Web）
- `8000:8000` — 后端 FastAPI（可选直连；前端容器通过服务名 `backend:8000` 访问 API）

修改对外端口时，请同步改 `docker-compose.yml` 与本 README。

---

## Telegram 配置说明

1. 在 Telegram 中联系 [@BotFather](https://t.me/BotFather)，执行 `/newbot`，按提示创建 Bot，保存 **Bot Token**（形如 `数字:字母数字`）。
2. 获取 **Chat ID**：
   - **个人**：先给 Bot 发一条消息，再访问 `https://api.telegram.org/bot<TOKEN>/getUpdates`，在 JSON 中查看 `message.chat.id`。
   - **群组**：将 Bot 拉入群并发言一次，同样在 `getUpdates` 中查看群的 `id`（常为负数）。
   - **频道**：将 Bot 设为管理员，频道 ID 多为 `-100` 开头。
3. 将 Token 与 Chat ID 写入部署目录 `.env` 的 `TELEGRAM_BOT_TOKEN`、`TELEGRAM_CHAT_ID`。
4. 重启后端使环境变量生效：

   ```bash
   docker compose up -d --force-recreate backend
   ```

5. 确认 `GET /health` 或仪表盘/告警与诊断页中 `telegram_ready` 为 `true`，再发送测试消息。

密钥仅由**后端**进程读取；前端与 Nginx 不接收 Telegram 环境变量。日志与 API 会对敏感信息脱敏。

---

## 环境变量参考

| 变量 | 默认值 / 行为 | 说明 |
| --- | --- | --- |
| `WAVEMONITOR_IMAGE_PREFIX` | `ghcr.io/svlic/wavemonitor` | 仅 Compose 使用；自动追加 `-backend` / `-frontend` |
| `WAVEMONITOR_IMAGE_TAG` | `latest` | 仅 Compose 使用；两个服务共用的镜像标签，可固定为已发布的 `v*` 或 `sha-<完整提交 SHA>` |
| `DATABASE_URL` | 本地：`sqlite:///./wavemonitor.sqlite3` | SQLAlchemy 连接串；Docker 后端使用卷内绝对路径 |
| `TELEGRAM_BOT_TOKEN` | 无 | Telegram Bot Token（可选） |
| `TELEGRAM_CHAT_ID` | 无 | 告警接收方 Chat ID（可选） |
| `WAVEMONITOR_WEB_PASSWORD` | 无，访问验证关闭 | 设置后，前端首次访问显示密码验证页，且 `/api/*` 需要会话 Cookie（`/api/auth/*` 与 `/health` 除外） |
| `WAVEMONITOR_SESSION_SECRET` | 无（启用密码时自动生成并持久化） | 可选覆盖；未设置时在数据库文件旁写入 `session_secret` |
| `WAVEMONITOR_SOCKS5_PROXY` | 无 | 可选；所有行情数据源使用的 `socks5://` 或 `socks5h://` 代理 URL，推荐 `socks5h://` 以代理 DNS 查询 |
| `WAVEMONITOR_POLL_INTERVAL_SECONDS` | `120` | 行情轮询周期（秒），须 > 0；默认 2 分钟 |
| `WAVEMONITOR_MONITORING_DISABLED` | 未设置 | 设为 `1` / `true` / `yes` 时关闭后台调度（仅 API，不轮询） |
| `VITE_API_BASE_URL` | 空字符串 | **仅本地前端构建/开发**：API 根地址；Docker 生产构建留空，使用同源 `/api` |

---

## 本地开发

以下仅供修改源码、跑测试使用，**镜像部署无需执行**。本地开发不依赖 Docker。
先克隆源码，再在项目根目录执行本节命令：

```bash copy Copy Development Setup
git clone https://github.com/svlic/wavemonitor.git
cd wavemonitor
```

### 镜像构建与发布

工作流 [`.github/workflows/images.yml`](.github/workflows/images.yml) 使用
Buildx、QEMU 和 GitHub Actions 缓存，分别构建前后端的 amd64/arm64 多架构镜像：

- 推送到 `main`：发布 `latest` 和 `sha-<完整提交 SHA>`。
- 推送 `v*` Git 标签：发布同名版本标签和提交标签，不覆盖 `latest`。
- 面向 `main` 的 Pull Request：只构建验证，不登录 GHCR、不推送镜像。
- 手动运行（Actions → Build and publish images → Run workflow）：发布提交标签；
  若选择 `main`，同时更新 `latest`。

工作流通过内置 `GITHUB_TOKEN` 发布（`packages: write`），无需额外配置发布密钥。
仓库需允许 GitHub Actions 运行和写入 Packages。前后端独立发布，不是原子操作；
升级前确认两个任务都成功，固定提交标签可避免 `latest` 在发布期间短暂指向不同提交。

如需在本机验证 Dockerfile，可显式构建本地标签，不修改默认部署配置：

```bash
docker build -f backend/Dockerfile -t wavemonitor-local-backend:dev .
docker build -f frontend/Dockerfile -t wavemonitor-local-frontend:dev frontend
WAVEMONITOR_IMAGE_PREFIX=wavemonitor-local WAVEMONITOR_IMAGE_TAG=dev docker compose up -d --no-build --pull never
```

这些命令只构建宿主机架构。依赖层和 pip/npm 下载缓存仍由 BuildKit 复用；
低配置机器可按上面的顺序逐个构建，避免前后端同时争抢资源。

### 后端

在**项目根目录**：

```bash
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[test]"

# 可选：加载 .env（若未 export，可手动 export 或使用 direnv）
export DATABASE_URL=sqlite:///./wavemonitor.sqlite3
export TELEGRAM_BOT_TOKEN=...
export TELEGRAM_CHAT_ID=...

uvicorn wavemonitor_backend.app:get_application --factory --reload --app-dir backend/src --host 0.0.0.0 --port 8000
```

运行测试：

```bash
pytest
```

### 前端

```bash
cd frontend
npm ci
npm test
npm run build
```

开发服务器（需能访问后端 API）：

```bash
# 方式 A：通过环境变量指向后端（与 .env.example 一致）
export VITE_API_BASE_URL=http://localhost:8000
npx vite --host 0.0.0.0 --port 5173

# 方式 B：不设置 VITE_API_BASE_URL 时，请求为相对路径 /api/...
# 需在 vite.config.ts 中自行添加 server.proxy，将 /api 与 /health 代理到 http://localhost:8000
```

本地联调时，先启动后端（8000），再启动前端（5173），浏览器打开 Vite 提示的地址。

### 与 Docker 的差异

| 项目 | 本地开发 | Docker |
| --- | --- | --- |
| 数据库文件 | 项目根目录 `wavemonitor.sqlite3` | 卷 `wavemonitor-sqlite` |
| 前端访问 API | `VITE_API_BASE_URL` 或 Vite proxy | Nginx 同源 `/api` |
| 对外端口 | 5173 + 8000 | **54002**（Web）+ 8000（API） |

---

## 目录结构

```text
wavemonitor/
├── backend/                 # FastAPI 应用、Dockerfile、测试
│   ├── src/wavemonitor_backend/
│   ├── tests/
│   └── API_CONTRACT.md
├── frontend/                # React SPA、Nginx 配置、Dockerfile
├── docker-compose.yml
├── .env.example             # 环境变量模板（复制为 .env）
├── pyproject.toml
├── AGENTS.md                # AI 协作者说明
└── README.md
```

---

## 常见问题

**Q：界面打不开或 API 404**  
检查 `docker compose ps` 是否两个服务均为 `running`，`backend` 为 `healthy`。查看 `docker compose logs frontend` 中 Nginx 是否正常。

**Q：`telegram_ready` 一直为 false**  
确认 `.env` 中两项均已填写且无多余引号/空格，并执行 `docker compose up -d --force-recreate backend`。

**Q：有标的但仪表盘无价格**  
确认标的已启用、数据源映射已启用且 symbol 正确；在 **告警与诊断** 查看数据源错误表或 `GET /api/source-errors`。容器需能访问外网。

**Q：价格长时间不更新，如何排查**

先比较 `GET /api/prices/latest` 的 `last_observed_at` 和 `GET /api/source-errors` 的错误，
再查看 `GET /api/runtime` 的 `last_tick_started_at`、`last_tick_finished_at`、
`source_errors` 和 `providers_ready`。默认在每轮结束后等待 120 秒，因此实际更新间隔
还包含整轮请求和通知耗时；`/health` 可访问不代表行情仍然新鲜。

行情 SDK 单次调用最多等待 20 秒，超时保留最后成功价格及原时间，并记录 `timeout`。
同一供应商若仍有未完成请求，后续来源会报告 `Previous provider request is still running`，
但其他供应商继续轮询；不会无限追加请求线程。请求结束后会重新取价，成功后清除错误。
Hyperliquid 同时设置了 5 秒网络超时，首次联网初始化失败也会在后续轮询重试。
若同一供应商持续报告未完成请求，说明 SDK 调用仍未返回，应检查供应商和代理网络；
必要时重启后端以释放卡死请求。Python 线程隔离不能强杀 SDK，也不能保证故障供应商
永久卡死后自行恢复。排查时保留上述诊断结果和后端日志，不要仅凭价格不变判断刷新失败
（休市期间价格也可能不变）。

**Q：如何备份数据**  
从卷中拷贝 SQLite 文件，例如：

```bash
docker compose exec backend cat /data/wavemonitor.sqlite3 > wavemonitor-backup.sqlite3
```

---

## 许可证

按仓库所有者约定使用；贡献前请阅读 `AGENTS.md`（面向 AI 协作者的项目说明）。
