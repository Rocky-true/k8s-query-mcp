#!/usr/bin/env bash
# 一键启动团队服务：bash scripts/quickstart.sh
set -euo pipefail
cd "$(dirname "$0")/.."

command -v docker >/dev/null || { echo "需要 docker"; exit 1; }
cd deploy/team

if [ ! -f .env ]; then
  cp ../../.env.example .env
  token=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))' 2>/dev/null || openssl rand -hex 24)
  if sed --version >/dev/null 2>&1; then
    sed -i "s|^K8S_MCP_TOKEN=.*|K8S_MCP_TOKEN=$token|" .env
  else
    sed -i '' "s|^K8S_MCP_TOKEN=.*|K8S_MCP_TOKEN=$token|" .env
  fi
  echo "已生成随机 K8S_MCP_TOKEN 写入 deploy/team/.env"
fi

if [ ! -f kubeconfig ]; then
  if [ -f "$HOME/.kube/config-readonly" ]; then
    src="$HOME/.kube/config-readonly"
  elif [ -f "$HOME/.kube/config" ]; then
    src="$HOME/.kube/config"
  else
    echo "未找到 kubeconfig，请先放到 ~/.kube/config（或 ~/.kube/config-readonly）"
    exit 1
  fi
  cp "$src" kubeconfig
  echo "已复制 $src -> deploy/team/kubeconfig"
fi

docker compose up -d --build

token=$(grep '^K8S_MCP_TOKEN=' .env | cut -d= -f2-)
echo
echo "服务已启动：http://127.0.0.1:8080/mcp"
echo "Token: $token"
echo
echo "接入配置（填入 Trae / Claude Desktop）："
printf '{\n  "mcpServers": {\n    "kubernetes": {\n      "type": "http",\n      "url": "http://127.0.0.1:8080/mcp",\n      "headers": { "Authorization": "Bearer %s" }\n    }\n  }\n}\n' "$token"
