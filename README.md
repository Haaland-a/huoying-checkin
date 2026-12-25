# 火影情报社 · 多账号自动签到面板

[![Release](https://img.shields.io/github/v/release/Haaland-a/huoying-checkin)](https://github.com/Haaland-a/huoying-checkin/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

一个面向个人多账号管理的微信小程序签到系统：每天按北京时间自动签到、处理可接口化的每日活跃任务、领取可领取的免费奖励，并提供 Web 管理后台、持久化调度队列、代理池、日志与通知能力。

> 非官方开源项目，与腾讯、火影忍者手游官方无关。请仅管理你本人有权使用的账号，并遵守目标平台的服务条款。

## 功能特性

- **自动签到**：默认每天 `23:00`（`Asia/Shanghai`）执行；支持错峰窗口、抖动、并发上限。
- **幂等重试与补跑**：默认重试点 `23:05 / 23:20 / 23:45`；计划与队列持久化到 SQLite，进程重启后可恢复，同一账号不会并发执行，跨多个重试点的停机合并为一次补跑。
- **每日活跃任务**：通过任务中心扫描并执行可接口化的任务；分享、答题、看广告等需要人工交互的任务不会绕过，会在面板中标明。
- **免费奖励领取**：只领取状态为“可领取”的免费奖励；不会消耗金币/点券，不会执行兑换、抽奖或购买。
- **多账号管理**：备注、平台（QQ/微信）、区服/角色、启用状态、凭证状态、最近执行结果；支持单账号/批量执行。
- **凭证安全**：账号凭证使用 Fernet（AES-128-CBC + HMAC-SHA256）加密后入库；接口返回和日志默认脱敏。
- **代理池**：支持账号固定绑定代理、代理健康检查、多账号并发租约；账号请求强制走所选代理，代理不可用时失败而不是静默直连。
- **Web 管理后台**：仪表盘（账号数、今日签到、倒计时、30 天热力图）、账号管理、任务队列、奖励记录、日志中心、系统设置、备份恢复。
- **通知通道**：Webhook（自定义 JSON）、Server酱、Telegram；未启用时静默跳过，通知失败不影响签到。
- **后台鉴权**：PBKDF2-SHA256 管理员密码、服务端会话、改密后撤销其他会话；支持审计日志与操作记录。
- **可选扫码/卡密模块**：内置卡密批次管理与一次性扫码链接签名；`qqlogin/` 提供可选的 QQ/微信扫码取登录态服务源码，需要额外部署环境，不在默认 Compose 内。

## 技术栈

| 层 | 选型 |
| --- | --- |
| 后端 | Python 3.11+、FastAPI、Uvicorn |
| 调度 | APScheduler + 自研持久化任务队列（SQLite） |
| 数据库 | SQLite（WAL） |
| 前端 | 原生 Vue 3 + Element Plus + ECharts（静态资源随仓库分发） |
| 加密 | cryptography / Fernet、PBKDF2-SHA256 |
| 部署 | Dockerfile、Docker Compose |

## 一键部署（Docker Compose）

只需要一台装有 Docker（Engine 24+ / Docker Desktop）的机器，不需要预装 Python 或 Node。

### Linux / macOS

```bash
git clone https://github.com/Haaland-a/huoying-checkin.git
cd huoying-checkin
chmod +x deploy.sh
./deploy.sh
```

也可以从 [Releases](https://github.com/Haaland-a/huoying-checkin/releases) 下载源码压缩包，解压后直接运行 `./deploy.sh`。

### Windows

安装 Docker Desktop 后，双击 `deploy.cmd`，或在 PowerShell 中执行：

```powershell
powershell -ExecutionPolicy Bypass -File .\deploy.ps1
```

### 脚本做了什么

1. 若 `.env` 不存在，从 `.env.example` 生成，并写入随机管理员密码与随机 Fernet 密钥（已存在则绝不覆盖）。
2. 执行 `docker compose up -d --build` 构建并后台启动容器。
3. 轮询 `/api/health` 等待服务就绪，然后打印访问地址与初始管理员密码。

部署完成后打开 `http://127.0.0.1:8080`，用脚本输出的密码登录，并尽快在后台修改密码。

> 默认只监听宿主机回环地址 `127.0.0.1`。远程访问推荐 SSH 隧道 `ssh -L 8080:127.0.0.1:8080 user@your-server`，或自行在前方放置 HTTPS 反向代理并把代理地址加入 `HYRZ_TRUSTED_PROXIES`。不要直接把未加密的 8080 端口暴露到公网。

### 手动部署（等价步骤）

### 1. 准备

需要：

- Docker Engine 24+ 与 Docker Compose v2（`docker compose` 命令）
- 一台可访问目标小程序的服务器或本机

### 2. 生成配置

```bash
python3 scripts/bootstrap.py
```

脚本会从 `.env.example` 生成 `.env`，写入随机管理员密码与 Fernet 密钥；已存在 `.env` 时不会覆盖。也可以手动复制并编辑：

```bash
cp .env.example .env
# 修改 ADMIN_PASSWORD 与 FERNET_KEY
```

生成 Fernet 密钥：

```bash
python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

### 3. 启动

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f --tail=100
```

首次启动会初始化数据库、启动调度器并生成/读取管理员密码。若使用 `bootstrap.py`，密码在 `.env` 中：

```bash
grep '^ADMIN_PASSWORD=' .env
```

### 4. 访问

浏览器打开 `http://127.0.0.1:8080`，使用管理员密码登录。

## 本地开发

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python3 scripts/bootstrap.py     # 或手动配置环境变量
python3 scripts/run_local.py
```

`scripts/run_local.py` 会读取项目根目录 `.env`（不覆盖已有环境变量）并启动 `uvicorn`，默认监听 `127.0.0.1:8080`。

## 环境变量

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `ADMIN_PASSWORD` | 首次启动 | 管理员初始密码。仅在数据库尚未初始化时写入哈希，之后以后台修改为准。 |
| `FERNET_KEY` | 强烈建议 | 凭证加密密钥。未设置时会尝试在 `config/fernet_key` 自动生成；生产环境建议显式设置并与数据库分开备份。 |
| `APP_PORT` | 否 | Compose 映射到宿主机的端口，默认 `8080`。 |
| `TZ` | 否 | 容器时区，默认 `Asia/Shanghai`。业务时间固定按北京时间计算。 |
| `HYRZ_DB` | 否 | SQLite 路径，默认 `data/hyrz.db`。 |
| `HYRZ_TRUSTED_PROXIES` | 否 | 可信反向代理 CIDR，默认 `127.0.0.1,::1`。仅当直连对端在此列表时才解析 `X-Forwarded-For`。 |
| `HYRZ_PROXY` | 否 | 账号请求的全局 HTTP/SOCKS 代理；未配置时使用后台代理池或直连（取决于代理池配置）。 |
| `ULINK_PROXY_URL` / `ULINK_PROXY_KEY` | 否 | ULink 请求中转地址与密钥。 |
| `HYRZ_QQLOGIN_BASE` / `HYRZ_QQLOGIN_KEY` | 否 | 可选 QQ 扫码服务地址与页面密钥。 |
| `HYRZ_WXLOGIN_BASE` / `HYRZ_WXLOGIN_KEY` | 否 | 可选微信扫码服务地址与页面密钥。 |
| `HYRZ_INGEST_KEY` | 否 | 扫码服务回调 `/api/accounts/ingest` 的共享密钥；未配置时回调会被拒绝。 |
| `HYRZ_CARD_PAGE` | 否 | 卡密扫码页地址，用于生成一次性链接。 |
| `HYRZ_CARD_LINK_SECRET` | 否 | 卡密链接签名密钥；未设置时由 Fernet 密钥派生。 |
| `HYRZ_AUTORUN_AFTER_INGEST` | 否 | 扫码入库后是否自动排队执行一次，默认 `1`；设为 `0` 关闭。 |
| `HYRZ_RENEW_MIN_AGE_HOURS` | 否 | 凭证续期最小年龄（小时），默认 `6`。 |

## 添加账号

### 方式一：手动抓包 Cookie（默认可用）

1. 启动 mitmproxy / Charles / Fiddler，让微信小程序流量经过抓包代理。
2. 打开小程序「火影情报社」→ 福利站，或触发一次签到请求。
3. 在抓包结果中找到 `x8m8.ams.game.qq.com` 或 `ulinkact.game.qq.com` 的请求。
4. 复制请求的整段 Cookie（包含 `openid`、`access_token`、`acctype`、`appid` 等）。
5. 在后台「账号管理 → 新建账号」粘贴 Cookie，自动识别后点「查询该登录态下的区服角色」，选择角色并保存。

`access_token` 有效期有限，失效后账号会被标记为登录失效，需要重新抓取或扫码更新凭证。

### 方式二：可选扫码登录服务

仓库的 `qqlogin/svc.py`（QQ，基于 NapCat）与 `qqlogin/wxsvc.py`（微信网页扫码）是独立的扫码取登录态服务，默认 Compose **不会启动**。部署后配置：

```dotenv
HYRZ_QQLOGIN_BASE=http://127.0.0.1:8090
HYRZ_QQLOGIN_KEY=your-page-key
HYRZ_WXLOGIN_BASE=http://127.0.0.1:8091/wxlogin
HYRZ_WXLOGIN_KEY=your-wx-key
HYRZ_INGEST_KEY=your-ingest-key
```

扫码服务还需要它自己的 `qqlogin.env`（通过 `HYRZ_QQLOGIN_CONF` 指定），至少包括 `BACKEND_URL`、`PAGE_BASE`、`PAGE_KEY`、`INGEST_KEY` 等。NapCat 与对应运行环境需自行准备；不部署扫码服务不影响手动 Cookie 方式。

## 调度与幂等

- 调度器只做“到期派发”，真正的网络执行由持久化任务队列的 worker 完成。
- 每个账号每天有确定性错峰时刻（按账号 ID 哈希分桶），计划写入 `schedule_plans`。
- 每个重试点最多消耗一次调度额度；任务入队与额度预约在同一 SQLite 事务中完成，重复 tick 不会重复派发。
- 任务有租约与心跳；worker 崩溃后租约过期可被其他 worker 回收，旧 owner 的写回会被 fencing 拒绝。
- 已签到/已领取的重复请求按幂等成功处理；已成功账号不会再派发重试。
- 修改调度时间/重试点/窗口会热更新未派发计划，不会改变已派发任务。

## 安全说明

- 不要把 `.env`、`data/`、`config/`、`qqlogin/qqlogin.env` 提交到版本库；`.gitignore` 已忽略这些路径。
- `FERNET_KEY` 与数据库应分开备份。丢失 `FERNET_KEY` 后，已保存的账号凭证无法解密。
- 后台默认只监听 `127.0.0.1`；公网访问请使用 HTTPS 反向代理，并限制来源 IP。
- 日志与接口返回对凭证做脱敏；仍建议不要将完整日志公开。
- 修改管理员密码后，其他已登录会话会被撤销。
- 删除账号、恢复备份等高风险操作有二次确认或显式接口；生产操作前建议先通过面板创建备份。

## 数据备份与升级

```bash
# 备份（面板「系统设置 → 备份」也可触发）
docker compose exec huoying-checkin python -c "import sysinfo; print(sysinfo.backup('manual'))"

# 查看卷
docker volume ls | grep huoying

# 升级代码后重建镜像
docker compose up -d --build
```

数据库结构在启动时自动迁移；升级前建议先备份 `huoying_data` 卷。恢复接口会先备份当前数据库，再替换并重新加载。

## 测试

离线回归不访问真实业务接口、不读取生产数据库：

```bash
pip install -r requirements.txt
python tests/run_all.py
```

覆盖范围包括：

- 调度器持久化、错峰、重复 tick、失败重试、跨午夜、租约恢复、worker 崩溃恢复
- 代理池健康检查、账号固定绑定、并发租约、禁止静默直连、凭证脱敏
- 管理员会话、改密撤销会话、可信代理解析
- 任务中心与奖励领取幂等、部分失败处理
- 多 QQ 续期归属过滤与轮换逻辑
- 配置密钥脱敏

仓库还提供可选 CI 工作流模板 `scripts/ci-workflow.yml`：复制到 `.github/workflows/ci.yml` 即可在 GitHub Actions 上运行（Python 3.11 / 3.12）。

## 项目结构

```text
.
├── main.py                 # FastAPI 入口与全部后台 API
├── runner.py               # 单账号签到/任务/奖励执行器
├── checkin.py              # 小程序协议客户端（AMS / ULink / 任务接口）
├── scheduler.py            # 错峰调度与持久化计划
├── task_center.py          # 持久化任务队列、worker、租约
├── proxy_pool.py           # 代理池、健康检查、租约与账号绑定
├── db.py                   # SQLite 数据层与迁移
├── auth.py                 # 管理员鉴权与会话
├── crypto_util.py          # Fernet 加解密与脱敏
├── cards.py                # 可选卡密/授权链接模块
├── config_store.py         # 运行配置中心
├── notify.py               # 通知通道
├── sysinfo.py              # 系统信息、备份恢复
├── static/                 # Vue 3 + Element Plus 前端
├── qqlogin/                # 可选扫码登录服务（需额外部署）
├── scripts/                # bootstrap / run_local / ci-workflow 模板
├── tests/                  # 离线回归
├── Dockerfile
└── compose.yaml
```

## API 概览

除 `/api/health`、`/api/login` 以及带独立密钥/签名的公开回调外，API 均需登录（`Authorization: Bearer <token>` 或 `session` Cookie）。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `POST` | `/api/login` | 管理员登录 |
| `GET` | `/api/health` | 存活检查 |
| `GET` | `/api/dashboard` | 仪表盘数据 |
| `GET/POST` | `/api/accounts` | 账号列表 / 新建 |
| `POST` | `/api/accounts/{id}/run` | 单账号立即执行 |
| `POST` | `/api/run` | 全部启用账号执行 |
| `GET/POST` | `/api/proxies` | 代理池管理 |
| `GET` | `/api/tasks/queue` | 任务队列 |
| `GET` | `/api/rewards` | 奖励记录 |
| `GET` | `/api/logs` | 日志查询 |
| `GET/PUT` | `/api/config` | 系统配置 |
| `POST` | `/api/system/backup` | 创建数据库备份 |

完整路由可在 `main.py` 中检索 `@app.`。

## 第三方组件

前端静态依赖（Vue 3、Element Plus、ECharts、qrcode）与后端 Python 依赖遵循各自许可证；详见 `THIRD_PARTY_NOTICES.md`。

## License

[MIT](LICENSE)

## 友情链接

- [LINUX DO](https://linux.do)
