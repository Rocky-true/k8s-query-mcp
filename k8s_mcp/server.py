"""Kubernetes MCP Server（只读瘦适配器）。

对外只暴露 7 个只读工具：
  * cluster_overview —— 集群健康总览
  * list_namespaces  —— 命名空间列表
  * list_nodes       —— 节点列表
  * list_pods        —— Pod 列表
  * get_pod_logs     —— Pod 日志尾部
  * list_deployments —— Deployment 列表
  * list_events      —— 事件列表

所有响应统一为：
  成功 {"ok": true,  "data": ..., "meta": {...}}
  失败 {"ok": false, "error": {"code": "...", "message": "..."}, "request_id": "..."}
调用方依据 error.code 分支，不解析 message。
"""
from __future__ import annotations

import os
import sys
import time
from typing import Any, Callable

from mcp.server.fastmcp import FastMCP

from .core import (
    AppError,
    Config,
    DURATION,
    ErrorCode,
    K8sClient,
    REJECTED,
    REQUESTS,
    SLOW,
    compact_deployment,
    compact_namespace,
    compact_node,
    compact_pod,
    deployment_unavailable,
    log_json,
    namespace_allowed,
    new_request_id,
    pod_is_problem,
    select_events,
    truncate_items,
    truncate_logs,
)
from .gateway import ToolGateway
from .hooks import build_default_hooks

mcp = FastMCP(
    "k8s-query",
    instructions=(
        "只读查询 Kubernetes 集群，不会修改任何资源。"
        "排查建议：先调用 cluster_overview 看全局，再用 list_pods 定位异常 Pod，"
        "然后用 get_pod_logs 和 list_events 诊断。"
        "列表类工具只返回精简字段；结果过多会被截断并在 meta.truncated 标出。"
    ),
    host=os.environ.get("K8S_MCP_HOST", "0.0.0.0"),
    port=int(os.environ.get("K8S_MCP_PORT", "8080")),
)

_cfg: Config | None = None
_client: K8sClient | None = None
_gateway: ToolGateway | None = None


def _init() -> tuple[Config, K8sClient, ToolGateway]:
    global _cfg, _client, _gateway
    if _cfg is None:
        _cfg = Config.from_env()
        _client = K8sClient(_cfg)
        _gateway = ToolGateway(_cfg, build_default_hooks())
        log_json(
            "k8s_mcp.start",
            kubeconfig=_cfg.kubeconfig or "(default)",
            mode=_cfg.kube_mode,
            max_items=_cfg.max_items,
            max_log_lines=_cfg.max_log_lines,
            namespace_allowlist=list(_cfg.namespace_allowlist),
            hooks=[h.name for h in _gateway.hooks],
        )
    elif _gateway is None:
        _gateway = ToolGateway(_cfg, build_default_hooks())
    return _cfg, _client, _gateway  # type: ignore[return-value]


def _count_rows(data: Any) -> int:
    if isinstance(data, dict):
        if isinstance(data.get("items"), list):
            return len(data["items"])
        if isinstance(data.get("problem_pods"), list):
            return len(data["problem_pods"])
    return 1


def _run(
    tool: str,
    fn: Callable[[Config, K8sClient], tuple[Any, dict]],
    args: dict[str, Any] | None = None,
    **log_fields: Any,
) -> dict:
    """统一包装：Hook 链 → 工具 → 计时 / 自身指标 / 结构化日志 / 错误标准化。"""
    req_id = new_request_id()
    started = time.perf_counter()
    try:
        cfg, client, gateway = _init()
        data, extra_meta = gateway.invoke(tool, args or {}, lambda: fn(cfg, client))
        elapsed = time.perf_counter() - started
        rows = _count_rows(data)
        if elapsed >= cfg.slow_query_seconds:
            SLOW.inc()
            log_json(
                "k8s_mcp.slow_query", request_id=req_id, tool=tool,
                duration_ms=round(elapsed * 1000),
            )
        REQUESTS.labels(tool=tool, status="ok").inc()
        DURATION.labels(tool=tool).observe(elapsed)
        log_json(
            "k8s_mcp.request", request_id=req_id, tool=tool, status="ok",
            duration_ms=round(elapsed * 1000), rows=rows, **log_fields,
        )
        meta = {
            "request_id": req_id,
            "tool": tool,
            "rows": rows,
            "duration_ms": round(elapsed * 1000, 2),
        }
        meta.update(extra_meta or {})
        return {"ok": True, "data": data, "meta": meta}
    except AppError as exc:
        elapsed = time.perf_counter() - started
        REQUESTS.labels(tool=tool, status=exc.code.value).inc()
        if exc.code in (
            ErrorCode.INVALID_ARGUMENT,
            ErrorCode.FORBIDDEN_NAMESPACE,
            ErrorCode.NOT_FOUND,
        ):
            REJECTED.labels(reason=exc.code.value).inc()
        log_json(
            "k8s_mcp.request", request_id=req_id, tool=tool, status=exc.code.value,
            duration_ms=round(elapsed * 1000), error=exc.message, **log_fields,
        )
        return exc.to_dict(req_id)
    except Exception as exc:  # 兜底，绝不让单个请求把 MCP 进程弄崩
        elapsed = time.perf_counter() - started
        REQUESTS.labels(tool=tool, status="internal").inc()
        log_json(
            "k8s_mcp.request", request_id=req_id, tool=tool, status="internal",
            duration_ms=round(elapsed * 1000), error=str(exc),
        )
        return AppError(ErrorCode.INTERNAL, f"内部错误: {exc}").to_dict(req_id)


# ---------------------------------------------------------------- 工具定义
@mcp.tool()
def cluster_overview() -> dict:
    """集群总览：节点就绪数、Pod 相位统计、异常 Pod 与不可用 Deployment。

    适合作为排查的第一步，先看全局再下钻。
    """

    def _fn(cfg: Config, client: K8sClient):
        nodes = client.list_nodes()
        pods = client.list_pods(all_namespaces=True)
        deps = client.list_deployments(all_namespaces=True)
        namespaces = client.list_namespaces()
        if cfg.namespace_allowlist:
            allow = cfg.namespace_allowlist
            pods = [p for p in pods if p.metadata.namespace in allow]
            deps = [d for d in deps if d.metadata.namespace in allow]
            namespaces = [n for n in namespaces if n.metadata.name in allow]

        phase_counts: dict[str, int] = {}
        for p in pods:
            ph = p.status.phase or "Unknown"
            phase_counts[ph] = phase_counts.get(ph, 0) + 1
        problem_pods = [compact_pod(p) for p in pods if pod_is_problem(p)]
        bad_deps = [compact_deployment(d) for d in deps if deployment_unavailable(d)]
        node_ready = sum(1 for n in nodes if compact_node(n)["status"] == "Ready")

        data = {
            "nodes": {"total": len(nodes), "ready": node_ready},
            "namespaces": len(namespaces),
            "pods": {
                "total": len(pods),
                "by_phase": phase_counts,
                "problem_count": len(problem_pods),
            },
            "deployments": {"total": len(deps), "unavailable": len(bad_deps)},
            "problem_pods": problem_pods[:10],
            "unavailable_deployments": bad_deps[:10],
        }
        return data, {"truncated": len(problem_pods) > 10 or len(bad_deps) > 10}

    return _run("cluster_overview", _fn)


@mcp.tool()
def list_namespaces() -> dict:
    """列出所有命名空间及其状态。"""

    def _fn(cfg: Config, client: K8sClient):
        ns = [n for n in client.list_namespaces() if namespace_allowed(cfg, n.metadata.name)]
        items, total, truncated = truncate_items(
            [compact_namespace(n) for n in ns], cfg.max_items
        )
        return {"items": items, "total": total}, {"truncated": truncated}

    return _run("list_namespaces", _fn)


@mcp.tool()
def list_nodes() -> dict:
    """列出节点：就绪状态、角色、版本、可分配 CPU/内存、是否可调度。"""

    def _fn(cfg: Config, client: K8sClient):
        items, total, truncated = truncate_items(
            [compact_node(n) for n in client.list_nodes()], cfg.max_items
        )
        return {"items": items, "total": total}, {"truncated": truncated}

    return _run("list_nodes", _fn)


@mcp.tool()
def list_pods(
    namespace: str = "default",
    all_namespaces: bool = False,
    label_selector: str = "",
    field_selector: str = "",
) -> dict:
    """列出 Pod（精简字段：phase / ready / restarts / node / 容器状态）。

    Args:
        namespace: 命名空间，默认 default；all_namespaces=True 时忽略
        all_namespaces: 是否查询全部命名空间
        label_selector: 标签过滤，如 app=nginx
        field_selector: 字段过滤，如 status.phase=Running
    """

    def _fn(cfg: Config, client: K8sClient):
        if all_namespaces:
            raw = client.list_pods(
                all_namespaces=True,
                label_selector=label_selector,
                field_selector=field_selector,
            )
            raw = [p for p in raw if namespace_allowed(cfg, p.metadata.namespace)]
        else:
            raw = client.list_pods(
                namespace=namespace,
                label_selector=label_selector,
                field_selector=field_selector,
            )
        items, total, truncated = truncate_items(
            [compact_pod(p) for p in raw], cfg.max_items
        )
        return {"items": items, "total": total}, {"truncated": truncated}

    return _run(
        "list_pods",
        _fn,
        args={
            "namespace": namespace,
            "all_namespaces": all_namespaces,
            "label_selector": label_selector,
            "field_selector": field_selector,
        },
        namespace=namespace,
        all_namespaces=all_namespaces,
    )


@mcp.tool()
def get_pod_logs(
    name: str,
    namespace: str = "default",
    container: str = "",
    tail_lines: int = 100,
    previous: bool = False,
) -> dict:
    """获取 Pod 日志尾部（只读）。

    Args:
        name: Pod 名称
        namespace: 命名空间
        container: 容器名；多容器 Pod 必填，留空取默认容器
        tail_lines: 返回最后多少行，默认 100
        previous: 是否查看上一个已终止容器的日志（排查 CrashLoopBackOff 有用）
    """

    def _fn(cfg: Config, client: K8sClient):
        text = client.get_pod_logs(
            name=name,
            namespace=namespace,
            container=container,
            tail_lines=tail_lines,
            previous=previous,
        )
        text, cut = truncate_logs(text, cfg.max_log_chars)
        data = {
            "pod": name,
            "namespace": namespace,
            "container": container or "(default)",
            "previous": previous,
            "tail_lines": tail_lines,
            "logs": text,
            "truncated": cut,
        }
        return data, {"truncated": cut}

    return _run(
        "get_pod_logs",
        _fn,
        args={
            "name": name,
            "namespace": namespace,
            "container": container,
            "tail_lines": tail_lines,
            "previous": previous,
        },
        namespace=namespace,
        pod=name,
    )


@mcp.tool()
def list_deployments(
    namespace: str = "default",
    all_namespaces: bool = False,
    label_selector: str = "",
) -> dict:
    """列出 Deployment：期望/就绪/可用副本数与镜像。

    Args:
        namespace: 命名空间，默认 default；all_namespaces=True 时忽略
        all_namespaces: 是否查询全部命名空间
        label_selector: 标签过滤
    """

    def _fn(cfg: Config, client: K8sClient):
        if all_namespaces:
            raw = client.list_deployments(
                all_namespaces=True, label_selector=label_selector
            )
            raw = [d for d in raw if namespace_allowed(cfg, d.metadata.namespace)]
        else:
            raw = client.list_deployments(
                namespace=namespace, label_selector=label_selector
            )
        items, total, truncated = truncate_items(
            [compact_deployment(d) for d in raw], cfg.max_items
        )
        return {"items": items, "total": total}, {"truncated": truncated}

    return _run(
        "list_deployments",
        _fn,
        args={
            "namespace": namespace,
            "all_namespaces": all_namespaces,
            "label_selector": label_selector,
        },
        namespace=namespace,
        all_namespaces=all_namespaces,
    )


@mcp.tool()
def list_events(
    namespace: str = "",
    limit: int = 50,
    warnings_only: bool = False,
) -> dict:
    """列出最近事件（按时间倒序）。

    Args:
        namespace: 命名空间；留空表示全部命名空间
        limit: 最多返回多少条，默认 50
        warnings_only: 只返回 Warning 事件
    """

    def _fn(cfg: Config, client: K8sClient):
        effective_limit = min(limit, cfg.max_items)
        raw = client.list_events(namespace=namespace or None)
        items, total, truncated = select_events(
            raw,
            warnings_only=warnings_only,
            allowlist=cfg.namespace_allowlist,
            limit=effective_limit,
        )
        return {"items": items, "total": total}, {"truncated": truncated}

    return _run(
        "list_events",
        _fn,
        args={"namespace": namespace, "limit": limit, "warnings_only": warnings_only},
        namespace=namespace,
    )


# ---------------------------------------------------------------- HTTP 鉴权
class BearerAuthMiddleware:
    """纯 ASGI 中间件：设置 K8S_MCP_TOKEN 后，HTTP 入口必须带 Bearer token。"""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            headers = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            if headers.get("authorization", "") != f"Bearer {self.token}":
                from starlette.responses import JSONResponse

                resp = JSONResponse(
                    {
                        "ok": False,
                        "error": {
                            "code": "UNAUTHORIZED",
                            "message": "缺少或错误的 Authorization: Bearer <token>",
                        },
                    },
                    status_code=401,
                )
                await resp(scope, receive, send)
                return
        await self.app(scope, receive, send)


def main() -> None:
    cfg = Config.from_env()
    if cfg.metrics_port > 0:
        try:
            from prometheus_client import start_http_server

            start_http_server(cfg.metrics_port)
            log_json("k8s_mcp.metrics_started", port=cfg.metrics_port)
        except Exception as exc:  # pragma: no cover
            log_json("k8s_mcp.metrics_disabled", error=str(exc))

    transport = "stdio"
    for arg in sys.argv[1:]:
        if arg.startswith("--transport="):
            transport = arg.split("=", 1)[1]

    if transport == "stdio":
        log_json("k8s_mcp.serve", transport=transport)
        mcp.run(transport="stdio")
        return

    import uvicorn

    if transport == "streamable-http":
        app = mcp.streamable_http_app()
    elif transport == "sse":
        app = mcp.sse_app()
    else:
        raise SystemExit(f"不支持的 transport: {transport}")
    if cfg.token:
        app = BearerAuthMiddleware(app, cfg.token)
    log_json(
        "k8s_mcp.serve", transport=transport, host=cfg.host, port=cfg.port,
        auth=bool(cfg.token),
    )
    uvicorn.run(app, host=cfg.host, port=cfg.port, log_level="warning")


if __name__ == "__main__":
    main()
