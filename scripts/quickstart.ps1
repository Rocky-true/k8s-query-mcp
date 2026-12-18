# 一键启动团队服务：.\scripts\quickstart.ps1
$ErrorActionPreference = "Stop"
Set-Location (Join-Path $PSScriptRoot "..")

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) { throw "需要 docker" }
Set-Location (Join-Path $PSScriptRoot "..\deploy\team")

if (-not (Test-Path .env)) {
    Copy-Item ..\..\.env.example .env
    $bytes = New-Object byte[] 32
    [Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($bytes)
    $token = [Convert]::ToBase64String($bytes).Replace("+", "-").Replace("/", "_").TrimEnd("=")
    (Get-Content .env) -replace '^K8S_MCP_TOKEN=.*', "K8S_MCP_TOKEN=$token" | Set-Content .env
    Write-Host "已生成随机 K8S_MCP_TOKEN 写入 deploy/team/.env"
}

if (-not (Test-Path kubeconfig)) {
    $readonly = Join-Path $env:USERPROFILE ".kube\config-readonly"
    $normal = Join-Path $env:USERPROFILE ".kube\config"
    if (Test-Path $readonly) { $src = $readonly }
    elseif (Test-Path $normal) { $src = $normal }
    else { throw "未找到 kubeconfig，请先放到 ~/.kube/config（或 ~/.kube/config-readonly）" }
    Copy-Item $src kubeconfig
    Write-Host "已复制 $src -> deploy/team/kubeconfig"
}

docker compose up -d --build

$token = ((Get-Content .env | Where-Object { $_ -match '^K8S_MCP_TOKEN=' }) -split '=', 2)[1]
Write-Host ""
Write-Host "服务已启动：http://127.0.0.1:8080/mcp"
Write-Host "Token: $token"
Write-Host ""
Write-Host "接入配置（填入 Trae / Claude Desktop）："
@"
{
  "mcpServers": {
    "kubernetes": {
      "type": "http",
      "url": "http://127.0.0.1:8080/mcp",
      "headers": { "Authorization": "Bearer $token" }
    }
  }
}
"@
