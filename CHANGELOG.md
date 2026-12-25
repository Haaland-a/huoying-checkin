# 更新日志

## v0.5.0 — 2026-12-25

首个公开版本。

### 功能

- 多账号自动签到：默认每天 23:00（Asia/Shanghai）执行，支持错峰窗口、抖动与并发上限。
- 持久化调度与任务队列：SQLite 存储计划、重试点、租约与心跳，重启后可恢复，重复 tick 幂等。
- 每日活跃任务与免费奖励领取：只处理可接口化的任务与“可领取”的免费奖励，不消耗金币/点券。
- 多账号管理、Web 管理后台（Vue 3 + Element Plus + ECharts）、日志中心、备份恢复。
- 代理池：账号固定绑定、健康检查、并发租约，代理不可用时失败而不是静默直连。
- 通知通道：Webhook、Server酱、Telegram。
- 管理员鉴权：PBKDF2-SHA256、服务端会话、改密撤销其他会话、登录失败锁定、审计日志。
- 可选扩展：卡密批次/一次性签名链接，以及 `qqlogin/` 扫码取登录态服务（默认不随 Compose 启动）。

### 部署

- 新增 `Dockerfile`、`compose.yaml`，默认仅监听 `127.0.0.1`，以非 root 用户运行。
- 新增一键部署脚本：`deploy.sh`（Linux/macOS）、`deploy.ps1` / `deploy.cmd`（Windows）。
- 新增 `scripts/bootstrap.py` 与 `scripts/run_local.py`，分别用于生成配置与本地开发启动。
- 默认配置不再内置任何私有服务器地址；所有外部地址通过环境变量配置。

### 质量与安全

- 新增离线回归测试套件（10 个测试文件），覆盖调度持久化、租约恢复、代理池、鉴权会话、凭证脱敏等。
- 提供可选 GitHub Actions CI 工作流模板 `scripts/ci-workflow.yml`（复制到 `.github/workflows/ci.yml` 即可启用，Python 3.11 / 3.12）。
- 移除源码中的私有部署地址与硬编码回退密钥；卡密链接签名缺少密钥时显式报错。
- 开源包已剔除抓包/逆向产物、运行数据与本地环境文件。

### 许可证

- 以 MIT 许可证发布；第三方组件见 `THIRD_PARTY_NOTICES.md`。
