#!/usr/bin/env bash
# 一键部署：生成 .env（如不存在）→ 构建并启动容器 → 等待健康检查通过。
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v docker >/dev/null 2>&1; then
  echo "[x] 未找到 docker，请先安装 Docker Engine 24+ 或 Docker Desktop。" >&2
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "[x] 未找到 docker compose（需要 Compose v2）。" >&2
  exit 1
fi

NEW_ENV=0
if [ ! -f .env ]; then
  password="$(LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom | head -c 24 || true)"
  fernet_key="$(head -c 32 /dev/urandom | base64 | tr '+/' '-_' | tr -d '\n')"
  sed \
    -e "s|change-me-to-a-long-random-password|${password}|" \
    -e "s|replace-with-a-generated-fernet-key|${fernet_key}|" \
    .env.example > .env
  chmod 600 .env 2>/dev/null || true
  NEW_ENV=1
  echo "[+] 已生成 .env（随机管理员密码与 Fernet 密钥）"
fi

APP_PORT="$(grep -E '^APP_PORT=' .env | tail -n1 | cut -d= -f2- | tr -d '"'"'"' \r' || true)"
APP_PORT="${APP_PORT:-8080}"

echo "[*] 构建并启动容器（首次构建需要几分钟）..."
docker compose up -d --build

echo "[*] 等待服务就绪..."
ready=0
for _ in $(seq 1 60); do
  if command -v curl >/dev/null 2>&1; then
    if curl -fsS --max-time 3 "http://127.0.0.1:${APP_PORT}/api/health" >/dev/null 2>&1; then ready=1; break; fi
  elif command -v wget >/dev/null 2>&1; then
    if wget -q -T 3 -O /dev/null "http://127.0.0.1:${APP_PORT}/api/health" >/dev/null 2>&1; then ready=1; break; fi
  else
    break
  fi
  sleep 2
done

echo
if [ "$ready" = "1" ]; then
  echo "[✓] 部署完成：http://127.0.0.1:${APP_PORT}"
else
  echo "[!] 容器已启动，但健康检查尚未通过，请查看日志：docker compose logs -f --tail=100"
fi
if [ "$NEW_ENV" = "1" ]; then
  echo "    初始管理员密码：${password}"
  echo "    请登录后在「系统设置」修改密码，并妥善备份 .env 中的 FERNET_KEY。"
else
  echo "    使用已有 .env 中的管理员密码（见 ADMIN_PASSWORD；若后台已改密则以后台为准）。"
fi
echo "    默认仅监听 127.0.0.1；远程访问请用 SSH 隧道或自建 HTTPS 反向代理。"
