# k8s-query-mcp

只读的 Kubernetes MCP Server：让 AI Agent（Trae / Claude Desktop / 自研 Agent）用一句话排查集群问题。

- 只读：7 个查询工具，没有 create / update / delete / exec，也不读取 Secret
- 适合 AIOps 演示或团队内部的只读查询入口

下面按「阿里云 Workbench 登录 ECS + ACK 集群」的场景，从零走一遍。照着做即可跑通。

---

## 开始前准备

| 你要有的东西 | 说明 |
|---|---|
| 一台阿里云 ECS | 能通过阿里云 Workbench 登录，后面命令都在它上面执行 |
| 一个 ACK 集群 | 阿里云容器服务 Kubernetes 集群 |
| 一个 MCP 客户端 | Trae / Claude Desktop / 任何支持 MCP 的 Agent |

> 整个方案只部署 **1 个服务**（ECS 上的 Docker 容器），kubeconfig 只放在 ECS 上；团队成员本机不需要 kubeconfig，也不用装任何东西。

---

## 第 1 步：在 ECS 上安装 Docker

用 Workbench 登录 ECS，执行：

```bash
docker --version
docker compose version
```

如果提示 `command not found`，执行：

```bash
curl -fsSL https://get.docker.com | sh
systemctl enable --now docker
docker --version
```

看到版本号即可。

---

## 第 2 步：把 ACK 的 kubeconfig 放到 ECS

### 2.1 从 ACK 控制台复制 kubeconfig

登录阿里云 → 容器服务 ACK → 集群 → 点进你的集群 → 「集群信息」→ 找到「连接信息 / KubeConfig」→ 复制（或下载）kubeconfig 内容。

> 如果集群开启了 **API Server 访问控制白名单**：把当前 ECS 的公网 IP 加进去，否则后面连不上。
> 如果没开启白名单，跳过即可。

### 2.2 保存到 ECS 的固定位置

```bash
mkdir -p ~/.kube
cat > ~/.kube/config      # 粘贴复制的内容，按 Ctrl+D 结束
chmod 600 ~/.kube/config
```

### 2.3 验证

```bash
kubectl get nodes
```

能列出节点就说明 kubeconfig 可用。（如果 ECS 上没有 `kubectl`，可以先跳过这一步，第 6 步会通过 MCP 工具验证。）

> 不想覆盖 ECS 上已有的 `~/.kube/config` 时，可以另存为 `~/.kube/ack-config`，并在后面用 `K8S_KUBECONFIG` 指定路径。

### 2.4 可选：换成只读 kubeconfig（不懂 RBAC 就跳过，或直接跑脚本）

```bash
# 需要先在 ECS 上拿到本项目代码（见第 3 步）
bash scripts/make-readonly-kubeconfig.sh
```

脚本会创建 `k8s-mcp-viewer` ServiceAccount、绑定 Kubernetes 内置只读 `view` ClusterRole，生成 `~/.kube/config-readonly`。后面的 `quickstart.sh` 会优先使用它。

---

## 第 3 步：在 ECS 上启动服务

### 3.1 拉取代码

```bash
git clone https://github.com/Rocky-true/k8s-query-mcp.git
cd k8s-query-mcp
```

### 3.2 一键启动

```bash
bash scripts/quickstart.sh
```

脚本会自动完成：

1. 生成随机 `K8S_MCP_TOKEN` 写入 `deploy/team/.env`
2. 复制 kubeconfig 到 `deploy/team/kubeconfig`（优先 `~/.kube/config-readonly`，否则 `~/.kube/config`）
3. `docker compose up -d --build` 启动容器
4. 打印访问地址、Token 和可直接粘贴的 `mcp.json`

成功后你会看到类似输出：

```
服务已启动：http://127.0.0.1:8080/mcp
Token: xxxxxxxxxxxxxxxxxxxxxxxx
```

### 3.3 确认服务正常

```bash
docker ps --filter name=k8s-mcp
```

应看到 `k8s-mcp` 状态为 `Up`。

```bash
curl -i http://127.0.0.1:8080/mcp
```

不带 token 应返回 **401**（说明服务在跑、鉴权生效）。

记住 Token（`cat deploy/team/.env | grep K8S_MCP_TOKEN`），第 5 步要用。

> 手动启动也可以：
> ```bash
> cd deploy/team
> cp ../../.env.example .env      # 编辑：设置 K8S_MCP_TOKEN，按需设置 K8S_NAMESPACE_ALLOWLIST
> cp ~/.kube/config ./kubeconfig
> docker compose up -d --build
> ```
> compose 里 `K8S_MCP_TOKEN` 是必填项，没设会直接拒绝启动。

---

## 第 4 步：开放端口（白名单检查清单）

| 白名单 | 在哪里配 | 要放行 / 填写什么 |
|---|---|---|
| 阿里云安全组（ECS 入方向） | ECS 控制台 → 安全组 → 入方向 | 放行 TCP `8080`，来源填你的办公网 / 出口 IP；**不要**放行 `9110`（metrics 只绑 `127.0.0.1`） |
| ACK API Server 访问白名单 | ACK 控制台 → 集群 → 集群信息 → API Server 访问控制 | 开启了白名单时，把 ECS 公网 IP（走内网填内网 IP）加进去 |
| 工具自身 namespace 白名单 | `deploy/team/.env` 的 `K8S_NAMESPACE_ALLOWLIST` | 允许查询的 namespace，逗号分隔，例如 `default,monitoring`；不设 = 全部允许 |

ECS 的公网 IP 在 ECS 控制台实例详情里，或在 ECS 上执行 `curl ifconfig.me` 查看。

---

## 第 5 步：在 Trae / Claude Desktop 接入

把下面配置加入 MCP 设置，替换两处占位符：

- `<ECS公网IP>`：第 4 步查到的 IP（如果客户端和 ECS 同内网就用内网 IP）
- `<K8S_MCP_TOKEN>`：第 3 步拿到的 Token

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

例如 ECS 公网 IP 是 `47.100.1.2`，就写成 `http://47.100.1.2:8080/mcp`。

保存后重启 Trae / Claude Desktop，工具列表里应出现 `kubernetes` 的 7 个工具。

---

## 第 6 步：验证

在 Trae 对话框里问：

```
帮我看看集群现在有没有异常的 Pod
```

Agent 会调用 `cluster_overview`（必要时再调用 `list_pods` / `get_pod_logs` / `list_events`），返回集群健康情况和异常 Pod。

也可以直接问：

```
列出集群里的节点
```

---

## 常见问题排查

| 现象 | 原因 / 解决 |
|---|---|
| `docker: command not found` | 第 1 步没装 Docker，重新执行安装命令 |
| 脚本提示 `未找到 kubeconfig` | 第 2 步没把 kubeconfig 放到 `~/.kube/config` |
| `curl: (7) Failed to connect` | 容器没起来：`docker logs k8s-mcp` 查看报错 |
| Trae 连接超时 | 安全组没放行 8080，或 URL 里的 IP 写错 |
| 返回 401 | `Authorization` 里的 token 和 `deploy/team/.env` 里的不一致 |
| `UPSTREAM_ERROR: 加载 Kubernetes 配置失败` | kubeconfig 内容不对，或 ECS 不在 ACK API Server 白名单 |
| `PERMISSION_DENIED` | kubeconfig 对应身份没有读权限，可用第 2.4 步的只读脚本 |
| `CIRCUIT_OPEN` | 后端连续失败触发熔断，等 30 秒再试 |

---

## 架构图

![k8s-query-mcp 架构图](docs/architecture.svg)

- **入口**：`POST /mcp` + `Bearer token`，权限边界是 kubeconfig 对应身份的只读权限
- **只读内核**：FastMCP 7 个只读工具 → `_run` 统一包装（request_id / 计时 / metrics / 日志）→ 前置 Hook 链（`NamespaceHook` → `ArgsHook`，拒绝即返回）→ `K8sClient`（截断 / 超时 / 熔断）→ Kubernetes API Server

## 调用流程（按文件）

![按文件的调用流程图](docs/flow-by-file.svg)

| 文件 | 做什么 |
|---|---|
| `deploy/team/docker-compose.yaml` | 入口：构建镜像、启动 HTTP 服务（`/mcp`） |
| `k8s_mcp/server.py` | `main()`；`BearerAuthMiddleware`；7 个只读工具；`_run` 统一包装 |
| `k8s_mcp/gateway.py` | `ToolGateway.invoke`：所有工具调用的唯一入口（Hook 链 → 工具） |
| `k8s_mcp/hooks.py` | 轻量 Hook 链：`Decision` 契约、`NamespaceHook`、`ArgsHook` |
| `k8s_mcp/core.py` | 配置与错误契约；参数校验函数；`K8sClient`（凭据加载 / 熔断 / 超时 / 错误映射）；结果整形与截断；日志脱敏 |
| `scripts/quickstart.sh` | 一键启动 |
| `scripts/make-readonly-kubeconfig.sh` | 一键生成只读 kubeconfig |

## 工具列表

| 工具 | 作用 | 主要参数 |
|---|---|---|
| `cluster_overview` | 集群总览：节点/Pod/Deployment 健康统计 + 异常 Pod | 无 |
| `list_namespaces` | 命名空间列表 | 无 |
| `list_nodes` | 节点状态、角色、版本、可分配 CPU/内存 | 无 |
| `list_pods` | Pod 列表（phase / ready / restarts / 容器状态） | `namespace`, `all_namespaces`, `label_selector`, `field_selector` |
| `get_pod_logs` | Pod 日志尾部 | `name`, `namespace`, `container`, `tail_lines`, `previous` |
| `list_deployments` | Deployment 副本数与镜像 | `namespace`, `all_namespaces`, `label_selector` |
| `list_events` | 最近事件（按时间倒序） | `namespace`, `limit`, `warnings_only` |

典型排查链路：`cluster_overview` → `list_pods` → `get_pod_logs` / `list_events`。

## Hook 链（轻量）

所有工具调用统一经 `ToolGateway.invoke`，按固定顺序执行 Hook：

| 顺序 | Hook | 检查内容 | 拒绝码 |
|---|---|---|---|
| 1 | `NamespaceHook` | namespace 是否在 `K8S_NAMESPACE_ALLOWLIST` 内（`all_namespaces=True` 时跳过，结果由工具按白名单过滤） | `FORBIDDEN_NAMESPACE` / `INVALID_ARGUMENT` |
| 2 | `ArgsHook` | `get_pod_logs` 的 `name` / `tail_lines`、`list_events` 的 `limit` | `INVALID_ARGUMENT` |

任一 Hook 返回 `DENY` 立即返回，不执行后面的 Hook，也不碰 Kubernetes API。

> 定位说明：入口 Bearer token 在 `BearerAuthMiddleware`；审批与审计库刻意不做（保持轻量）。新增规则只需写一个 `Hook` 子类加入 `build_default_hooks()`，工具函数无需改动。

## 响应格式与错误码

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

| 错误码 | 含义 |
|---|---|
| `INVALID_ARGUMENT` | 参数不合法（如 `tail_lines` 超上限、`limit<=0`） |
| `FORBIDDEN_NAMESPACE` | namespace 不在白名单内 |
| `NOT_FOUND` | 资源不存在（如 Pod 名写错） |
| `PERMISSION_DENIED` | Kubernetes API 返回 401/403（RBAC 不足） |
| `TIMEOUT` | 请求超时 |
| `CIRCUIT_OPEN` | 熔断中，稍后重试 |
| `UPSTREAM_ERROR` | API Server 5xx / 连接失败 |
| `INTERNAL` | 未预期异常（兜底，不会让进程崩溃） |

## 配置项

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `K8S_KUBECONFIG` | 空 | kubeconfig 路径（支持 `~`）；留空用 `~/.kube/config` |
| `K8S_CONTEXT` | 空 | kubeconfig context；留空用 current-context |
| `K8S_NAMESPACE_ALLOWLIST` | 空 | 允许查询的 namespace，逗号分隔；空 = 全部 |
| `K8S_MAX_ITEMS` | `200` | 列表类工具单次最多返回条数 |
| `K8S_MAX_LOG_LINES` | `500` | `tail_lines` 上限 |
| `K8S_MAX_LOG_CHARS` | `20000` | 日志返回字符上限（保留尾部） |
| `K8S_REQUEST_TIMEOUT` | `10` | 单次 API 请求超时（秒） |
| `K8S_BREAKER_THRESHOLD` | `5` | 连续失败多少次打开熔断 |
| `K8S_BREAKER_RESET_SECONDS` | `30` | 熔断冷却时间（秒） |
| `K8S_MCP_HOST` / `K8S_MCP_PORT` | `0.0.0.0` / `8080` | HTTP 监听地址 |
| `K8S_MCP_METRICS_PORT` | `9110` | 自身 metrics 端口；`<=0` 关闭 |
| `K8S_MCP_TOKEN` | 空 | HTTP 入口 Bearer token；团队部署必须设置 |

## 安全设计

### 五层防护

| 层 | 靠什么 | 挡什么 |
|---|---|---|
| **入口** | `K8S_MCP_TOKEN`（Bearer 校验，不通过返回 401）；compose 里 token 未设置直接拒绝启动 | 未授权访问 |
| **网络** | 安全组只放行 `8080` 给办公网/出口 IP；`9110` metrics 只绑 `127.0.0.1` | 公网扫描、非授权来源 |
| **权限** | 只读 RBAC（`make-readonly-kubeconfig.sh` 用内置 `view` ClusterRole）；代码里没有任何 create/patch/delete/exec，也没有 Secret 相关工具 | 改集群、读 Secret |
| **策略** | 所有工具调用经 `ToolGateway` → Hook 链：`NamespaceHook`（namespace 白名单）→ `ArgsHook`（`name` / `tail_lines` / `limit` 范围校验），任一 DENY 立即返回，不碰集群 | 越权查 namespace、非法参数 |
| **后端保护** | 列表最多 `K8S_MAX_ITEMS`（200）条、日志最多 `K8S_MAX_LOG_CHARS`（20000）字符（保留尾部）；单次请求 10s 超时；连续 5 次失败熔断 30s（401/403/404 不计入）；上游异常收敛成 8 个错误码 | 打挂 API Server、超大响应 |

此外：

- **日志脱敏**：结构化日志里的 token / password / secret 等字段自动打码
- **部署加固**：非 root（uid 65532）、只读根文件系统、`cap_drop: ALL`、`no-new-privileges`、内存/CPU 限制、日志轮转；kubeconfig 只读挂载（`:ro`）
- **成员本机零凭据**：kubeconfig 只放在 ECS 上，成员只需要 URL + token

### 它能防什么，不能防什么

**能防**：误操作、越权尝试、非法参数、资源滥用、token 泄漏后改集群（只读 RBAC 兜底）。

**不能防**（使用前请知悉）：

- 共享 token 不是 per-user 身份，无法区分“谁查了什么”；需要追责时请前置带身份的网关（JWT / SSO）
- 没有独立审计库，只有 stderr 结构化日志（依赖日志收集）
- 容器内是明文 HTTP；跨机器访问请放内网，或前置 Nginx/网关终结 TLS
- namespace 白名单是逻辑过滤（参数 + 结果），不是数据源物理隔离
- 有权限的人本来就能看到的数据，本工具也能看到（只读 RBAC 范围内、非 Secret）

### 上线前检查清单

- [ ] `K8S_MCP_TOKEN` 是随机长串，没有写进代码/仓库
- [ ] 安全组 `8080` 只放行必要来源，未放行 `9110`
- [ ] ACK API Server 白名单已加入 ECS IP（若集群开启了白名单）
- [ ] kubeconfig 使用只读凭据（`~/.kube/config-readonly`）
- [ ] 按需设置 `K8S_NAMESPACE_ALLOWLIST`
- [ ] `.env`、`kubeconfig` 未被提交到 Git

## 项目结构

```
k8s_mcp/
  core.py                 # Config / K8sClient / CircuitBreaker / 整形 / 截断 / 错误码 / 日志
  hooks.py                # 轻量 Hook 链：Decision / NamespaceHook / ArgsHook
  gateway.py              # ToolGateway：所有工具调用的唯一入口
  server.py               # FastMCP + 7 个工具 + 可选 Bearer 鉴权 + metrics
deploy/
  team/
    docker-compose.yaml   # HTTP 常驻服务 + 强制 token
    mcp.json              # 客户端接入配置
scripts/
  quickstart.sh           # 一键开始
  make-readonly-kubeconfig.sh  # 一键生成只读 kubeconfig
docs/
  architecture.svg        # 架构图
  flow-by-file.svg        # 按文件的调用流程图
Dockerfile
pyproject.toml
requirements.txt
.env.example
```

## License

MIT
