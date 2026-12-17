# k8s-query-mcp

只读的 Kubernetes MCP Server：让 AI Agent（Trae / Claude Desktop / 自研 Agent）用一句话排查集群问题。

它是一个**瘦适配器**：只做只读查询、结果整形、基础防护、统一错误码和自身可观测，不包含任何写操作，也不读取 Secret。适合作为 AIOps 演示或团队内部的只读查询入口。

## 第 0 步：准备 kubeconfig（新手照做）

**1. 在阿里云 ACK 控制台拿到 kubeconfig**

登录阿里云 → 容器服务 ACK → 集群 → 点进你的集群 → 「集群信息」→ 找到「连接信息 / KubeConfig」→ 复制或下载 kubeconfig 内容。

> 如果集群开启了 API Server 访问白名单，需要把当前 ECS 的公网 IP 加进去，否则会连不上。

**2. 在 Workbench 终端保存到固定位置**

```bash
mkdir -p ~/.kube
cat > ~/.kube/config      # 粘贴复制的内容，按 Ctrl+D 结束
chmod 600 ~/.kube/config
```

**3. 验证**

```bash
kubectl get nodes
```

能列出节点就说明 kubeconfig 可用。之后这个工具默认就会读 `~/.kube/config`。

> 不想覆盖本机 `~/.kube/config` 时，可以把 ACK 下载的 kubeconfig 放在任意位置（例如 `~/.kube/ack-config`），用 `K8S_KUBECONFIG` 指定路径即可，工具不会去读别的 kubeconfig。

**可选：换成只读 kubeconfig（不懂 RBAC 就直接跑这个脚本）**

```bash
bash scripts/make-readonly-kubeconfig.sh
```

脚本会创建 `k8s-mcp-viewer` ServiceAccount，绑定 Kubernetes 内置的只读 `view` ClusterRole，生成 `~/.kube/config-readonly`。

```bash
KUBECONFIG=~/.kube/config-readonly kubectl get nodes   # 验证只读 kubeconfig
```

使用只读 kubeconfig 时：

- 个人模式：在 `mcp.json` 的 `env` 里加 `"K8S_KUBECONFIG": "~/.kube/config-readonly"`
- 团队模式：`cp ~/.kube/config-readonly deploy/team/kubeconfig`（`quickstart team` 也会优先用它）

**还需要**：一台能通过阿里云 Workbench 登录的 ECS、Python 3.10+ 或 Docker、一个 MCP 客户端（Trae / Claude Desktop / 任意支持 MCP 的 Agent）。

只读权限就够：代码里没有 create / update / delete / exec，也不提供 Secret 读取。

## 白名单要开哪些（检查清单）

| 白名单 | 在哪里配 | 要放行 / 填写什么 |
|---|---|---|
| 阿里云安全组（ECS 入方向） | ECS 控制台 → 安全组 → 入方向 | 放行 TCP `8080`，来源填办公网 / 你的出口 IP；**不要**放行 `9110`（metrics 只绑 `127.0.0.1`） |
| ACK API Server 访问白名单 | ACK 控制台 → 集群 → 集群信息 → API Server 访问控制 | 如果集群开启了白名单，把运行 `k8s-mcp` 的 ECS 公网 IP（走内网时填内网 IP）加进去 |
| 工具自身的 namespace 白名单 | `deploy/team/.env` 或 `mcp.json` 的 `env`：`K8S_NAMESPACE_ALLOWLIST` | 允许查询的 namespace，逗号分隔，例如 `default,monitoring`；不设 = 全部允许 |
| 个人模式 | 无需开网络白名单 | stdio 不监听端口，只需要 kubeconfig 可用 |

## 两种部署方式

### 方式一：个人使用（stdio）

适合：一个人通过 Workbench 登录 ECS 使用。**没有端口、没有鉴权**，权限边界就是那台机器上的 kubeconfig。

```bash
bash scripts/quickstart.sh personal
```

脚本会执行 `pip install -e .`，并把可直接粘贴到 Trae / Claude Desktop 的 MCP 配置打印出来：

```json
{
  "mcpServers": {
    "kubernetes": {
      "command": "k8s-mcp",
      "env": {
        "K8S_MCP_METRICS_PORT": "0"
      }
    }
  }
}
```

kubeconfig 不在默认路径时，在 `env` 里加一行：

```json
"env": {
  "K8S_KUBECONFIG": "~/.kube/config",
  "K8S_MCP_METRICS_PORT": "0"
}
```

### 方式二：团队使用（streamable-http）

适合：多人共用，部署在 Workbench 登录的那台 ECS 上。服务常驻监听 `8080`，入口 `POST /mcp`，**强制 Bearer token**。

> 推荐用法：kubeconfig 只放在 ECS 上（由服务端读取），团队成员本机不需要 kubeconfig，也不用安装 `k8s-mcp`，只填 `mcp.json` 的 URL 和 token 即可。

```bash
bash scripts/quickstart.sh team
```

脚本会自动完成：生成随机 `K8S_MCP_TOKEN` 写入 `deploy/team/.env` → 复制 kubeconfig 到 `deploy/team/kubeconfig`（优先 `~/.kube/config-readonly`，否则 `~/.kube/config`）→ `docker compose up -d --build` → 打印接入配置和 token。

也可以手动：

```bash
cd deploy/team
cp ../../.env.example .env        # 编辑 .env：必须设置 K8S_MCP_TOKEN，按需设置 K8S_NAMESPACE_ALLOWLIST
cp ~/.kube/config ./kubeconfig
docker compose up -d --build
```

团队成员（本机无需 kubeconfig）的 Trae / Claude Desktop 接入配置（见 [deploy/team/mcp.json](deploy/team/mcp.json)）：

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

**安全底线**

- 阿里云安全组只放行办公网 / 你的出口 IP 访问 `8080`，不要开 `0.0.0.0/0`
- 必须设置强随机 `K8S_MCP_TOKEN`，并定期轮换（compose 没设 token 会拒绝启动）
- 用 `K8S_NAMESPACE_ALLOWLIST` 缩小可查范围（例如 `default,monitoring`）
- 不要把 8080 直接暴露到公网；建议前置网关（JWT / SSO / 审计）

## 服务有几个、装在哪里、kubeconfig 怎么被调用

### 个人模式：0 个常驻服务

| 东西 | 数量 | 装在哪 |
|---|---|---|
| `k8s-mcp` 进程 | 1 个（随 MCP 客户端启动/退出） | `pip install -e .` 装进 Python 环境，入口命令 `k8s-mcp` |
| kubeconfig | 1 份 | 默认 `~/.kube/config`；或 `mcp.json` 的 `env` 里用 `K8S_KUBECONFIG` 指定 |
| 端口 | 0 个 | stdio 传输，不监听任何端口 |

调用方式：Trae / Claude Desktop 按 `mcp.json` 拉起 `k8s-mcp` 子进程 → 子进程里的 `K8sClient` 读取 `K8S_KUBECONFIG`（没设就读 `~/.kube/config`）→ 用里面的凭据访问 Kubernetes API Server。

### 团队模式：1 个常驻服务

| 东西 | 数量 | 装在哪 |
|---|---|---|
| `k8s-mcp` 容器 | 1 个（`docker compose up -d` 常驻） | Workbench 登录的那台 ECS 上，镜像 `k8s-mcp:0.1.0` |
| kubeconfig | 1 份 | ECS 上的 `deploy/team/kubeconfig`，只读挂载进容器 `/kubeconfig`，容器内通过 `K8S_KUBECONFIG=/kubeconfig` 读取 |
| 端口 | 2 个 | `8080`：MCP 入口 `POST /mcp`（对外）；`9110`：metrics（只绑 `127.0.0.1`） |
| 团队成员机器 | 0 个服务 | 只在自己的 Trae / Claude Desktop 里填 `mcp.json`（URL + Bearer token） |

调用方式：成员 Agent 发 `POST http://<ECS公网IP>:8080/mcp` → `BearerAuthMiddleware` 校验 token → FastMCP 工具 → `K8sClient` 读取容器内 `/kubeconfig` → 访问 Kubernetes API Server。

没有额外的数据库、网关或 Agent 服务：整个项目就是这一个服务（个人模式连常驻服务都没有）。

## 架构图

![k8s-query-mcp 架构图](docs/architecture.svg)

- **个人入口**：stdio 子进程，无端口、无鉴权，权限边界是本机 `~/.kube/config`
- **团队入口**：`POST /mcp` + `Bearer token`，权限边界是 kubeconfig 对应身份的只读权限
- **统一内核**：FastMCP 7 个只读工具 → `_run` 统一包装（request_id / 计时 / metrics / 日志）→ 前置校验（namespace 白名单 / 截断 / 超时 / 熔断）→ `K8sClient` → Kubernetes API Server

> 图源：[docs/architecture.svg](docs/architecture.svg)（可编辑的静态 SVG）

## 调用流程（按文件）

![按文件的调用流程图](docs/flow-by-file.svg)

| 文件 | 做什么 |
|---|---|
| `deploy/personal/mcp.json` | 个人入口配置：stdio 启动 `k8s-mcp` |
| `deploy/team/docker-compose.yaml` | 团队入口：构建镜像、启动 HTTP 服务（`/mcp`） |
| `pyproject.toml` | 定义 `k8s-mcp` 命令 → `k8s_mcp.server:main` |
| `Dockerfile` | 容器入口：`python -m k8s_mcp.server` |
| `k8s_mcp/server.py` | `main()` 解析传输方式；`BearerAuthMiddleware`；7 个只读工具；`_run` 统一包装（request_id / 计时 / metrics / 日志 / 错误格式） |
| `k8s_mcp/core.py` | 配置与错误契约；参数与范围校验；`K8sClient`（凭据加载 / 熔断 / 超时 / 错误映射）；结果整形与截断；日志脱敏 |
| `tests/test_core.py` | 用假对象覆盖 `core.py` 的整形、截断、白名单、熔断、错误映射 |
| `scripts/quickstart.*` | 一键安装 / 生成 token / 启动部署 |

## 特性

- **只读**：7 个查询工具，没有 create / update / delete / exec，也**不提供 Secret 读取**
- **结果整形**：返回精简字段而不是完整 `V1Pod` JSON，避免把模型 context 撑爆
- **防护**：namespace 白名单、列表截断、日志截断、请求超时、熔断
- **统一响应包**：`{ok, data, meta}` / `{ok, error:{code, message}}`，调用方靠 `error.code` 分支
- **自身可观测**：Prometheus metrics（`9110`）+ JSON 结构化日志（写 stderr）
- **可选鉴权**：设置 `K8S_MCP_TOKEN` 后，HTTP 入口强制 `Authorization: Bearer <token>`
- **两种传输**：`stdio`（个人接入）/ `streamable-http`（团队常驻，路径 `/mcp`）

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
| `K8S_MCP_TOKEN` | 空 | HTTP 入口 Bearer token；空 = 不鉴权（仅个人演示） |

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

## 安全设计

- **无写操作**：代码里没有任何 create/patch/delete/exec 调用
- **不碰 Secret**：没有 Secret 相关工具
- **可选的 namespace 白名单**：配置 `K8S_NAMESPACE_ALLOWLIST` 后，非白名单 namespace 直接拒绝
- **结果可控**：列表超 `K8S_MAX_ITEMS` 截断；日志超 `K8S_MAX_LOG_CHARS` 只留尾部，`meta.truncated` 标出
- **熔断**：连续 5 次后端故障后打开 30 秒，期间快速失败；401/403/404 不计入熔断
- **日志脱敏**：结构化日志里的 token / password 等字段自动打码
- **可选鉴权**：`K8S_MCP_TOKEN` 只保护 HTTP 入口；stdio 模式依赖本机 kubeconfig 权限

## 测试

单元测试不依赖真实集群（用假对象覆盖整形、截断、白名单、熔断、错误映射、响应包）：

```bash
python -m unittest discover -s tests -v
```

## 项目结构

```
k8s_mcp/
  core.py                 # Config / K8sClient / CircuitBreaker / 整形 / 截断 / 错误码 / 日志
  server.py               # FastMCP + 7 个工具 + 可选 Bearer 鉴权 + metrics
tests/
  test_core.py
deploy/
  personal/
    mcp.json              # 个人：stdio（无端口无鉴权）
    mcp.docker.json       # 个人：stdio（docker run -i）
  team/
    docker-compose.yaml   # 团队：HTTP 常驻 + 强制 token
    mcp.json              # 团队：http 接入配置
scripts/
  quickstart.sh           # 一键开始（bash）
  quickstart.ps1          # 一键开始（PowerShell）
  make-readonly-kubeconfig.sh  # 一键生成只读 kubeconfig（ServiceAccount + view ClusterRole）
docs/
  architecture.svg        # 架构图（README 引用）
  flow-by-file.svg        # 按文件的调用流程图
Dockerfile
pyproject.toml
requirements.txt
.env.example
```

## License

MIT
