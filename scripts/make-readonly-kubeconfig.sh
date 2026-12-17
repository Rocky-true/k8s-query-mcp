#!/usr/bin/env bash
# 生成只读 kubeconfig：创建 ServiceAccount + 绑定内置 view ClusterRole，导出 token 到 ~/.kube/config-readonly
# 用法：bash scripts/make-readonly-kubeconfig.sh [sa-name] [namespace] [output]
set -euo pipefail

NAME="${1:-k8s-mcp-viewer}"
NS="${2:-default}"
OUT="${3:-$HOME/.kube/config-readonly}"

command -v kubectl >/dev/null || { echo "需要 kubectl"; exit 1; }
kubectl config view --minify >/dev/null 2>&1 || {
  echo "当前没有可用的 kubeconfig，请先把集群 kubeconfig 放到 ~/.kube/config"
  exit 1
}

kubectl create serviceaccount "$NAME" -n "$NS" >/dev/null 2>&1 || true
kubectl create clusterrolebinding "$NAME" \
  --clusterrole=view --serviceaccount="$NS:$NAME" >/dev/null 2>&1 || true

TOKEN=$(kubectl create token "$NAME" -n "$NS" --duration=8760h)
SERVER=$(kubectl config view --minify -o jsonpath='{.clusters[0].cluster.server}')
CA=$(kubectl config view --raw --minify -o jsonpath='{.clusters[0].cluster.certificate-authority-data}')

mkdir -p "$(dirname "$OUT")"
if [ -n "$CA" ]; then
  cat > "$OUT" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: readonly
  cluster:
    server: $SERVER
    certificate-authority-data: $CA
contexts:
- name: readonly
  context:
    cluster: readonly
    user: readonly
current-context: readonly
users:
- name: readonly
  user:
    token: $TOKEN
EOF
else
  cat > "$OUT" <<EOF
apiVersion: v1
kind: Config
clusters:
- name: readonly
  cluster:
    server: $SERVER
    insecure-skip-tls-verify: true
contexts:
- name: readonly
  context:
    cluster: readonly
    user: readonly
current-context: readonly
users:
- name: readonly
  user:
    token: $TOKEN
EOF
fi
chmod 600 "$OUT"

echo "已生成只读 kubeconfig: $OUT"
echo "验证：KUBECONFIG=$OUT kubectl get nodes"
