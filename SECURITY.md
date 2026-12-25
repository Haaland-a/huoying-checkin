# Security Policy

## 报告问题

如果你发现凭证泄露、鉴权绕过、命令/模板注入、SSRF 或其他安全问题，请不要在公开 issue 中粘贴真实凭证、数据库或服务器地址。请通过仓库维护者提供的私密渠道联系，并附上最小复现步骤与影响范围。

## 部署基线

- 首次部署使用 `python3 scripts/bootstrap.py` 生成随机管理员密码与 Fernet 密钥。
- `.env`、`data/`、`config/`、`qqlogin/qqlogin.env` 不应提交到版本库。
- 默认 Compose 只监听 `127.0.0.1`；远程访问使用 SSH 隧道或 HTTPS 反向代理。
- 若在反向代理后运行，只把代理地址加入 `HYRZ_TRUSTED_PROXIES`，不要信任任意来源的 `X-Forwarded-For`。
- 定期通过面板备份 SQLite 数据库，并将 `FERNET_KEY` 与数据库分开保管。
- 不要在公开 issue 中提供完整 Cookie、access_token、openid、QQ 号或代理凭据。
