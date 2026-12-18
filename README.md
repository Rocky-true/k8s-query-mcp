# k8s-query-mcp

只读的 Kubernetes MCP Server，给 Trae / Claude Desktop 这类 Agent 用，问一句就能查集群状态。

只做了 7 个查询工具，没有增删改、没有 exec、不读 Secret。适合 AIOps 演示，或者团队内部当个只读查询入口。

下面按「阿里云 Workbench 登录 ECS + ACK 集群」写，照着做能跑起来。整套只起 1 个容器，kubeconfig 放 ECS 上，成员本机什么都不用装。

## 架构

![k8s-query-mcp 架构图](docs/architecture.svg)

对外就一个 `/mcp` 接口，请求带 Bearer Token 鉴权。内部只有 7 个只读查询，没有任何增删改、exec 或者读 Secret 的逻辑。

请求进来先走 `_run` 统一包装（request_id / 计时 / metrics / 日志 / 错误包），再进 `ToolGateway` 做校验：`NamespaceHook` 看 namespace 白名单，`ArgsHook` 校验参数，不合法直接返回，不会去请求 K8s API。校验通过才执行工具实现（结果整形、截断），最后 `K8sClient` 用只读 kubeconfig 连集群，内置 10s 超时和熔断，防止把 APIServer 打挂。

核心文件就这几个：

- `k8s_mcp/server.py`：MCP 入口，7 个工具，Bearer 鉴权，`_run` 统一包装
- `k8s_mcp/gateway.py` + `k8s_mcp/hooks.py`：调用前的校验入口，先 namespace 白名单再参数校验，不通过就短路
- `k8s_mcp/core.py`：配置、`K8sClient`（kubeconfig 加载 / 超时 / 熔断 / 错误映射）、结果整形和截断、日志脱敏
- `deploy/team/docker-compose.yaml`：唯一部署文件
- `scripts/quickstart.sh`、`scripts/make-readonly-kubeconfig.sh`

## 部署前准备

- 一台阿里云 ECS（Workbench 能登）
- 一个 ACK 集群
- Trae / Claude Desktop 或其他支持 MCP 的客户端

## 部署流程

### 装 Docker

```bash
docker --version
docker compose version
```

没有的话：

```bash
curl -fsSL https://get.docker.com | sh
systemctl enable --now docker
docker --version
```

### 放 ACK 的 kubeconfig

从 ACK 控制台复制：容器服务 → 集群 → 点进集群 → 集群信息 → 连接信息 / KubeConfig。

> 踩坑：ACK 开了 API Server 白名单的话，一定要把 ECS 的公网 IP 加进去，否则连不上，后面会报 `UPSTREAM_ERROR`。

```bash
mkdir -p ~/.kube
cat > ~/.kube/config      # 粘贴复制的内容，Ctrl+D 结束
chmod 600 ~/.kube/config
kubectl get nodes         # 能列出节点就说明能用
```

ECS 上没装 `kubectl` 可以先跳过验证，后面用 MCP 工具也能验证。

不想覆盖 ECS 上已有的 `~/.kube/config`，可以另存成 `~/.kube/ack-config`，后面用 `K8S_KUBECONFIG` 指定路径。

如果想用只读凭据（不懂 RBAC 也没关系，脚本包好了）：

```bash
git clone https://github.com/Rocky-true/k8s-query-mcp.git
cd k8s-query-mcp
bash scripts/make-readonly-kubeconfig.sh
```

会创建 `k8s-mcp-viewer` ServiceAccount，绑定内置只读 `view` ClusterRole，生成 `~/.kube/config-readonly`。后面的 `quickstart.sh` 会优先用它。

### 起服务

```bash
git clone https://github.com/Rocky-true/k8s-query-mcp.git   # 前面已 clone 可跳过
cd k8s-query-mcp
bash scripts/quickstart.sh
```

脚本干的事：生成随机 `K8S_MCP_TOKEN` 写进 `deploy/team/.env` → 复制 kubeconfig 到 `deploy/team/kubeconfig` → `docker compose up -d --build` → 打印地址和 token。

看到类似输出就说明起来了：

```
服务已启动：http://127.0.0.1:8080/mcp
Token: xxxxxxxxxxxxxxxxxxxxxxxx
```

确认一下：

```bash
docker ps --filter name=k8s-mcp
curl -i http://127.0.0.1:8080/mcp
```

不带 token 返回 401，说明服务在跑、鉴权生效。Token 在 `deploy/team/.env` 里，后面要用。

手动启动也可以：

```bash
cd deploy/team
cp ../../.env.example .env      # 设置 K8S_MCP_TOKEN，按需设置 K8S_NAMESPACE_ALLOWLIST
cp ~/.kube/config ./kubeconfig
docker compose up -d --build
```

> 注意：compose 里 `K8S_MCP_TOKEN` 是必填项，没设会直接拒绝启动。

### 开端口

要检查三个地方：

- **ECS 安全组入方向**：放行 TCP `8080`，来源填办公网 / 出口 IP。`9110` 不要放（metrics 只绑 `127.0.0.1`）
- **ACK API Server 白名单**：集群开了的话，把 ECS IP 加进去
- **namespace 白名单**：`deploy/team/.env` 里的 `K8S_NAMESPACE_ALLOWLIST`，比如 `default,monitoring`

> 提示：`K8S_NAMESPACE_ALLOWLIST` 逗号分隔，不要加空格，容易踩坑。不设 = 全部允许。

ECS IP 在控制台实例详情里看，或者在 ECS 上 `curl ifconfig.me`。

### 接到 Trae / Claude Desktop

把下面配置加到 MCP 设置，替换两处占位符：`<ECS公网IP>`（客户端和 ECS 同内网就填内网 IP）、`<K8S_MCP_TOKEN>`。

```json
{
  "mcpServers": {
    "kubernetes": {
      "type": "http",
      "url": "http://<ECS公网IP>:8080/mcp",
      "headers": {
        "Authorization": "Bearer <K8S_MCP_TOKEN>"
      }
    }
  }
}
```

比如 ECS 公网 IP 是 `47.100.1.2`，就写成 `http://47.100.1.2:8080/mcp`。

保存后重启客户端，工具列表里出现 `kubernetes` 的 7 个工具就接上了。

### 试一下

在对话框里问：

```
帮我看看集群现在有没有异常的 Pod
```

正常会先调 `cluster_overview`，需要的话再调 `list_pods` / `get_pod_logs` / `list_events`。

## 工具

- `cluster_overview`：集群总览，节点 / Pod / Deployment 健康统计 + 异常 Pod
- `list_namespaces`：命名空间列表
- `list_nodes`：节点状态、角色、版本、可分配 CPU/内存
- `list_pods`：Pod 列表，参数 `namespace` / `all_namespaces` / `label_selector` / `field_selector`
- `get_pod_logs`：Pod 日志尾部，参数 `name` / `namespace` / `container` / `tail_lines` / `previous`
- `list_deployments`：Deployment 副本数和镜像，参数 `namespace` / `all_namespaces` / `label_selector`
- `list_events`：最近事件，按时间倒序，参数 `namespace` / `limit` / `warnings_only`

排查一般这么走：`cluster_overview` → `list_pods` → `get_pod_logs` / `list_events`。

## 返回格式

成功：

```json
{
  "ok": true,
  "data": {"items": [ ... ], "total": 12},
  "meta": {"request_id": "a1b2c3d4e5f6a7b8", "tool": "list_pods", "rows": 12, "duration_ms": 42.1, "truncated": false}
}
```

失败：

```json
{
  "ok": false,
  "error": {"code": "FORBIDDEN_NAMESPACE", "message": "namespace 'prod' 不在允许列表内（K8S_NAMESPACE_ALLOWLIST）"},
  "request_id": "a1b2c3d4e5f6a7b8"
}
```

常见错误码：

- `INVALID_ARGUMENT`：参数不对，比如 `tail_lines` 超上限、`limit<=0`
- `FORBIDDEN_NAMESPACE`：namespace 不在白名单
- `NOT_FOUND`：资源不存在，比如 Pod 名写错
- `PERMISSION_DENIED`：K8s API 返回 401/403，RBAC 不够
- `TIMEOUT`：请求超时
- `CIRCUIT_OPEN`：熔断中，等 30 秒再试
- `UPSTREAM_ERROR`：API Server 5xx 或连不上
- `INTERNAL`：没预料到的异常，兜底用

## 配置项

- `K8S_KUBECONFIG`：kubeconfig 路径（支持 `~`），留空用 `~/.kube/config`
- `K8S_CONTEXT`：kubeconfig context，留空用 current-context
- `K8S_NAMESPACE_ALLOWLIST`：允许查询的 namespace，逗号分隔；空 = 全部
- `K8S_MAX_ITEMS`：列表单次最多返回条数，默认 `200`
- `K8S_MAX_LOG_LINES`：`tail_lines` 上限，默认 `500`
- `K8S_MAX_LOG_CHARS`：日志返回字符上限（保留尾部），默认 `20000`
- `K8S_REQUEST_TIMEOUT`：单次 API 请求超时（秒），默认 `10`
- `K8S_BREAKER_THRESHOLD`：连续失败多少次打开熔断，默认 `5`
- `K8S_BREAKER_RESET_SECONDS`：熔断冷却时间（秒），默认 `30`
- `K8S_MCP_HOST` / `K8S_MCP_PORT`：HTTP 监听地址，默认 `0.0.0.0` / `8080`
- `K8S_MCP_METRICS_PORT`：metrics 端口，默认 `9110`；`<=0` 关闭
- `K8S_MCP_TOKEN`：HTTP 入口 Bearer token，必须设置

## 注意事项

- 鉴权用的是 Bearer Token，当前 token 全局共享，区分不了访问人。需要操作审计的话，前面要再加一层网关做 SSO/JWT 身份。
- 没有独立审计库，只有 stderr 的结构化日志，依赖日志收集。
- 容器内是明文 HTTP，跨机器访问尽量放内网，或者前面挂 Nginx 终结 TLS。
- namespace 白名单是参数和结果上的过滤，不是数据源物理隔离。
- 日志返回有字符截断（默认 2 万字符，保留尾部），适合排查报错，不要用来导出完整日志。
- 列表默认最多 200 条，超了会标 `truncated`。
- 熔断连续 5 次失败打开 30 秒；401/403/404 不算失败，那是配置或权限问题，不是后端挂了。
- 容器本身加固过：非 root（uid 65532）、只读根文件系统、`cap_drop: ALL`、内存/CPU 限制、日志轮转，kubeconfig 只读挂载。
- 日志里的 token / password / secret 字段会自动打码。
- `.env` 和 `kubeconfig` 不要提交到 Git（`.gitignore` 已经排除了）。

## 常见问题

- `docker: command not found`：Docker 没装，回到「装 Docker」那步
- 脚本提示 `未找到 kubeconfig`：kubeconfig 没放到 `~/.kube/config`
- `curl: (7) Failed to connect`：容器没起来，`docker logs k8s-mcp` 看报错
- Trae 连接超时：安全组没放行 8080，或者 URL 里 IP 写错
- 返回 401：`Authorization` 里的 token 和 `deploy/team/.env` 里的不一致
- `UPSTREAM_ERROR: 加载 Kubernetes 配置失败`：kubeconfig 内容不对，或 ECS 不在 ACK API Server 白名单
- `PERMISSION_DENIED`：kubeconfig 对应身份没读权限，用 `make-readonly-kubeconfig.sh` 生成只读凭据
- `CIRCUIT_OPEN`：后端连续失败触发熔断，等 30 秒再试

## License

MIT
