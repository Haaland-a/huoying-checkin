# 一键部署（Windows PowerShell）：生成 .env（如不存在）→ 构建并启动容器 → 等待健康检查通过。
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    Write-Host "[x] 未找到 docker，请先安装 Docker Desktop。" -ForegroundColor Red
    exit 1
}
# docker 会向 stderr 输出进度信息，这里临时放宽 ErrorActionPreference，改用手动检查退出码。
$ErrorActionPreference = "Continue"
docker compose version *> $null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[x] 未找到 docker compose（需要 Compose v2）。" -ForegroundColor Red
    exit 1
}
$ErrorActionPreference = "Stop"

function New-RandomString([int]$Length) {
    $alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
    $bytes = New-Object byte[] $Length
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($bytes) } finally { $rng.Dispose() }
    -join ($bytes | ForEach-Object { $alphabet[$_ % $alphabet.Length] })
}

$newEnv = $false
$password = $null
$envPath = Join-Path $PSScriptRoot ".env"
if (-not (Test-Path -LiteralPath $envPath)) {
    $password = New-RandomString 24
    $keyBytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($keyBytes) } finally { $rng.Dispose() }
    $fernetKey = [Convert]::ToBase64String($keyBytes).Replace("+", "-").Replace("/", "_")
    $template = [System.IO.File]::ReadAllText((Join-Path $PSScriptRoot ".env.example"), [System.Text.Encoding]::UTF8)
    $template = $template.Replace("change-me-to-a-long-random-password", $password).Replace("replace-with-a-generated-fernet-key", $fernetKey)
    [System.IO.File]::WriteAllText($envPath, $template, (New-Object System.Text.UTF8Encoding($false)))
    $newEnv = $true
    Write-Host "[+] 已生成 .env（随机管理员密码与 Fernet 密钥）"
}

$appPort = "8080"
foreach ($line in (Get-Content -LiteralPath $envPath -Encoding UTF8)) {
    if ($line -match '^\s*APP_PORT\s*=\s*"?(\d+)"?\s*$') { $appPort = $Matches[1] }
}

Write-Host "[*] 构建并启动容器（首次构建需要几分钟）..."
$ErrorActionPreference = "Continue"
docker compose up -d --build
$upCode = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($upCode -ne 0) {
    Write-Host "[x] docker compose 启动失败，请查看上方输出。" -ForegroundColor Red
    exit 1
}

Write-Host "[*] 等待服务就绪..."
$ready = $false
for ($i = 0; $i -lt 60; $i++) {
    try {
        $resp = Invoke-WebRequest -Uri "http://127.0.0.1:$appPort/api/health" -UseBasicParsing -TimeoutSec 3 -ErrorAction Stop
        if ($resp.StatusCode -eq 200) { $ready = $true; break }
    } catch { }
    Start-Sleep -Seconds 2
}

Write-Host ""
if ($ready) {
    Write-Host "[✓] 部署完成：http://127.0.0.1:$appPort" -ForegroundColor Green
} else {
    Write-Host "[!] 容器已启动，但健康检查尚未通过，请查看日志：docker compose logs -f --tail=100" -ForegroundColor Yellow
}
if ($newEnv) {
    Write-Host "    初始管理员密码：$password"
    Write-Host "    请登录后在「系统设置」修改密码，并妥善备份 .env 中的 FERNET_KEY。"
} else {
    Write-Host "    使用已有 .env 中的管理员密码（见 ADMIN_PASSWORD；若后台已改密则以后台为准）。"
}
Write-Host "    默认仅监听 127.0.0.1；远程访问请用 SSH 隧道或自建 HTTPS 反向代理。"
