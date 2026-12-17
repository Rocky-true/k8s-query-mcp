"""Kubernetes MCP Server 内核（只读瘦适配器）。

职责边界（刻意保持得很窄）：
  * 转发 Kubernetes API 只读查询（list / logs）
  * 结果整形：只返回模型需要的字段，不把完整 V1Pod 塞给模型
  * 基础防护：namespace 白名单 / 结果截断 / 日志截断 / 超时 / 熔断
  * 自身可观测：metrics + JSON 结构化日志

不做：任何写操作（create/update/delete/exec）、Secret 读取、多租户鉴权。
"""
from __future__ import annotations

import base64
import json
import os
import re
import socket
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Iterable, Mapping, Sequence

try:  # 自身指标：没装 prometheus_client 时降级为空实现
    from prometheus_client import Counter, Histogram

    REQUESTS = Counter("k8s_mcp_requests_total", "MCP tool requests", ["tool", "status"])
    DURATION = Histogram(
        "k8s_mcp_request_duration_seconds", "MCP tool latency", ["tool"],
        buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 15),
    )
    REJECTED = Counter(
        "k8s_mcp_rejected_total", "Rejected before hitting Kubernetes API", ["reason"]
    )
    SLOW = Counter("k8s_mcp_slow_queries_total", "Queries slower than threshold")
    _HAS_METRICS = True
except Exception:  # pragma: no cover
    _HAS_METRICS = False

    class _Noop:
        def labels(self, *a, **k):
            return self

        def inc(self, *a, **k):
            pass

        def observe(self, *a, **k):
            pass

    REQUESTS = DURATION = REJECTED = SLOW = _Noop()


# ---------------------------------------------------------------- 错误模型
class ErrorCode(str, Enum):
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
    FORBIDDEN_NAMESPACE = "FORBIDDEN_NAMESPACE"
    NOT_FOUND = "NOT_FOUND"
    PERMISSION_DENIED = "PERMISSION_DENIED"
    TIMEOUT = "TIMEOUT"
    CIRCUIT_OPEN = "CIRCUIT_OPEN"
    UPSTREAM_ERROR = "UPSTREAM_ERROR"
    INTERNAL = "INTERNAL"


class AppError(Exception):
    """带标准错误码的异常。调用方靠 code 分支，不解析 message 文本。"""

    def __init__(self, code: ErrorCode, message: str, *, detail: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail

    def to_dict(self, request_id: str | None = None) -> dict:
        err: dict[str, Any] = {"code": self.code.value, "message": self.message}
        if self.detail is not None:
            err["detail"] = self.detail
        out: dict[str, Any] = {"ok": False, "error": err}
        if request_id:
            out["request_id"] = request_id
        return out


# ---------------------------------------------------------------- 配置
@dataclass
class Config:
    kubeconfig: str = ""            # 留空则用 ~/.kube/config 或 in-cluster
    kubeconfig_data: str = ""       # 直接给 kubeconfig 内容（YAML 或 base64），优先于 kubeconfig 路径
    context: str = ""               # kubeconfig context，留空用 current-context
    kube_mode: str = "auto"         # auto | incluster | kubeconfig
    timeout_seconds: float = 10.0
    max_items: int = 200            # 列表类工具单次最多返回条数
    max_log_lines: int = 500        # get_pod_logs 的 tail_lines 上限
    max_log_chars: int = 20000      # get_pod_logs 返回字符上限（保留尾部）
    namespace_allowlist: tuple[str, ...] = ()  # 空 = 允许所有 namespace
    breaker_fail_threshold: int = 5
    breaker_reset_seconds: float = 30.0
    slow_query_seconds: float = 5.0
    metrics_port: int = 9110        # <=0 关闭 metrics
    host: str = "0.0.0.0"
    port: int = 8080
    token: str = ""                 # 可选：HTTP 入口的 Bearer token，空 = 不鉴权

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        e = env or os.environ
        allow = tuple(
            p.strip() for p in e.get("K8S_NAMESPACE_ALLOWLIST", "").split(",") if p.strip()
        )
        return cls(
            kubeconfig=e.get("K8S_KUBECONFIG", ""),
            kubeconfig_data=e.get("K8S_KUBECONFIG_DATA", ""),
            context=e.get("K8S_CONTEXT", ""),
            kube_mode=e.get("K8S_MODE", "auto").lower(),
            timeout_seconds=float(e.get("K8S_REQUEST_TIMEOUT", 10)),
            max_items=int(e.get("K8S_MAX_ITEMS", 200)),
            max_log_lines=int(e.get("K8S_MAX_LOG_LINES", 500)),
            max_log_chars=int(e.get("K8S_MAX_LOG_CHARS", 20000)),
            namespace_allowlist=allow,
            breaker_fail_threshold=int(e.get("K8S_BREAKER_THRESHOLD", 5)),
            breaker_reset_seconds=float(e.get("K8S_BREAKER_RESET_SECONDS", 30)),
            slow_query_seconds=float(e.get("K8S_SLOW_QUERY_SECONDS", 5)),
            metrics_port=int(e.get("K8S_MCP_METRICS_PORT", 9110)),
            host=e.get("K8S_MCP_HOST", "0.0.0.0"),
            port=int(e.get("K8S_MCP_PORT", 8080)),
            token=e.get("K8S_MCP_TOKEN", ""),
        )


# ---------------------------------------------------------------- 熔断
class CircuitBreaker:
    """连续失败 N 次后打开，冷却期内直接拒绝，避免把 API Server 打穿。"""

    def __init__(self, threshold: int = 5, reset_seconds: float = 30.0):
        self.threshold = threshold
        self.reset_seconds = reset_seconds
        self._failures = 0
        self._opened_at = 0.0
        self._lock = threading.Lock()

    def allow(self) -> bool:
        with self._lock:
            if self._opened_at == 0:
                return True
            if time.time() - self._opened_at >= self.reset_seconds:
                # 半开：放一个请求试探
                self._opened_at = 0.0
                self._failures = 0
                return True
            return False

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_at = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self.threshold:
                self._opened_at = time.time()


# ---------------------------------------------------------------- 客户端
def _short(exc: Exception, limit: int = 300) -> str:
    body = getattr(exc, "body", None)
    if body:
        try:
            msg = json.loads(body).get("message")
            if msg:
                return str(msg)[:limit]
        except Exception:
            pass
    return str(exc)[:limit]


def _decode_kubeconfig(text: str) -> dict:
    """解析 K8S_KUBECONFIG_DATA：支持原始 YAML 或 base64(YAML)。"""
    import yaml

    s = text.strip()
    if not s:
        raise AppError(ErrorCode.INVALID_ARGUMENT, "K8S_KUBECONFIG_DATA 为空")
    candidate = s
    try:
        decoded = base64.b64decode("".join(s.split()), validate=True).decode("utf-8")
        if "apiVersion" in decoded or "clusters" in decoded:
            candidate = decoded
    except Exception:
        pass
    try:
        data = yaml.safe_load(candidate)
    except Exception as exc:
        raise AppError(
            ErrorCode.INVALID_ARGUMENT, f"K8S_KUBECONFIG_DATA 不是合法 YAML: {_short(exc)}"
        ) from exc
    if not isinstance(data, dict):
        raise AppError(ErrorCode.INVALID_ARGUMENT, "K8S_KUBECONFIG_DATA 解析结果不是对象")
    return data


class K8sClient:
    """只读 Kubernetes 客户端。配置懒加载，首次调用才连集群。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.breaker = CircuitBreaker(cfg.breaker_fail_threshold, cfg.breaker_reset_seconds)
        self._core: Any = None
        self._apps: Any = None

    def _ensure(self) -> None:
        if self._core is not None:
            return
        try:
            from kubernetes import client as k8s_client
            from kubernetes import config as k8s_config

            in_cluster = os.path.exists("/var/run/secrets/kubernetes.io/serviceaccount/token")
            mode = self.cfg.kube_mode
            if mode == "incluster" or (mode == "auto" and in_cluster):
                k8s_config.load_incluster_config()
            elif mode in ("auto", "kubeconfig"):
                if self.cfg.kubeconfig_data:
                    k8s_config.load_kube_config_from_dict(
                        _decode_kubeconfig(self.cfg.kubeconfig_data),
                        context=self.cfg.context or None,
                    )
                else:
                    kwargs: dict[str, Any] = {}
                    if self.cfg.kubeconfig:
                        kwargs["config_file"] = os.path.expanduser(self.cfg.kubeconfig)
                    if self.cfg.context:
                        kwargs["context"] = self.cfg.context
                    k8s_config.load_kube_config(**kwargs)
            else:
                raise AppError(ErrorCode.INVALID_ARGUMENT, f"不支持的 K8S_MODE: {mode}")
            self._core = k8s_client.CoreV1Api()
            self._apps = k8s_client.AppsV1Api()
        except AppError:
            raise
        except Exception as exc:
            raise AppError(
                ErrorCode.UPSTREAM_ERROR, f"加载 Kubernetes 配置失败: {_short(exc)}"
            ) from exc

    def _translate(self, exc: Exception) -> AppError:
        status = getattr(exc, "status", None)
        if isinstance(status, int):
            if status in (401, 403):
                return AppError(
                    ErrorCode.PERMISSION_DENIED,
                    f"Kubernetes 鉴权失败（{status}）: {_short(exc)}",
                )
            if status == 404:
                return AppError(ErrorCode.NOT_FOUND, f"资源不存在: {_short(exc)}")
            if status in (400, 422):
                return AppError(ErrorCode.INVALID_ARGUMENT, f"参数非法: {_short(exc)}")
            self.breaker.record_failure()
            return AppError(
                ErrorCode.UPSTREAM_ERROR, f"Kubernetes API 错误 {status}: {_short(exc)}"
            )
        if "timeout" in type(exc).__name__.lower() or isinstance(exc, (TimeoutError, socket.timeout)):
            self.breaker.record_failure()
            return AppError(
                ErrorCode.TIMEOUT,
                f"Kubernetes API 请求超时（>{self.cfg.timeout_seconds}s）",
            )
        self.breaker.record_failure()
        return AppError(ErrorCode.UPSTREAM_ERROR, f"Kubernetes API 调用失败: {_short(exc)}")

    def _call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        if not self.breaker.allow():
            raise AppError(
                ErrorCode.CIRCUIT_OPEN, "Kubernetes API 连续失败，熔断中，请稍后重试"
            )
        try:
            resp = fn(*args, _request_timeout=self.cfg.timeout_seconds, **kwargs)
        except Exception as exc:
            raise self._translate(exc) from exc
        self.breaker.record_success()
        return resp

    # ---- 具体只读接口 ----
    def list_namespaces(self) -> list:
        self._ensure()
        return self._call(self._core.list_namespace).items

    def list_nodes(self) -> list:
        self._ensure()
        return self._call(self._core.list_node).items

    def list_pods(
        self,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str = "",
        field_selector: str = "",
    ) -> list:
        self._ensure()
        kw: dict[str, Any] = {}
        if label_selector:
            kw["label_selector"] = label_selector
        if field_selector:
            kw["field_selector"] = field_selector
        if all_namespaces:
            return self._call(self._core.list_pod_for_all_namespaces, **kw).items
        return self._call(self._core.list_namespaced_pod, namespace, **kw).items

    def list_deployments(
        self,
        namespace: str | None = None,
        all_namespaces: bool = False,
        label_selector: str = "",
    ) -> list:
        self._ensure()
        kw: dict[str, Any] = {}
        if label_selector:
            kw["label_selector"] = label_selector
        if all_namespaces:
            return self._call(self._apps.list_deployment_for_all_namespaces, **kw).items
        return self._call(self._apps.list_namespaced_deployment, namespace, **kw).items

    def list_events(self, namespace: str | None = None) -> list:
        self._ensure()
        if namespace:
            return self._call(self._core.list_namespaced_event, namespace).items
        return self._call(self._core.list_event_for_all_namespaces).items

    def get_pod_logs(
        self,
        name: str,
        namespace: str,
        container: str = "",
        tail_lines: int = 100,
        previous: bool = False,
    ) -> str:
        self._ensure()
        kw: dict[str, Any] = {"tail_lines": tail_lines, "timestamps": True, "previous": previous}
        if container:
            kw["container"] = container
        return self._call(self._core.read_namespaced_pod_log, name, namespace, **kw)


# ---------------------------------------------------------------- 入参校验
def namespace_allowed(cfg: Config, namespace: str) -> bool:
    return not cfg.namespace_allowlist or namespace in cfg.namespace_allowlist


def check_namespace(cfg: Config, namespace: str) -> None:
    if not namespace_allowed(cfg, namespace):
        raise AppError(
            ErrorCode.FORBIDDEN_NAMESPACE,
            f"namespace {namespace!r} 不在允许列表内（K8S_NAMESPACE_ALLOWLIST）",
        )


def validate_tail_lines(tail_lines: Any, max_lines: int) -> int:
    if not isinstance(tail_lines, int) or isinstance(tail_lines, bool) or tail_lines < 1:
        raise AppError(ErrorCode.INVALID_ARGUMENT, "tail_lines 必须是正整数")
    if tail_lines > max_lines:
        raise AppError(
            ErrorCode.INVALID_ARGUMENT, f"tail_lines 最大 {max_lines}，请调小后重试"
        )
    return tail_lines


def truncate_items(items: Sequence[Any], max_items: int) -> tuple[list, int, bool]:
    total = len(items)
    if total > max_items:
        return list(items[:max_items]), total, True
    return list(items), total, False


def truncate_logs(text: str | None, max_chars: int) -> tuple[str, bool]:
    """保留日志尾部（最新内容），超长时截掉头部。"""
    text = text or ""
    if len(text) <= max_chars:
        return text, False
    return text[-max_chars:], True


# ---------------------------------------------------------------- 时间工具
def _to_datetime(ts: Any) -> datetime | None:
    if ts is None:
        return None
    if isinstance(ts, str):
        try:
            ts = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(ts, datetime):
        if ts.tzinfo is None:
            return ts.replace(tzinfo=timezone.utc)
        return ts
    return None


def age_seconds(ts: Any) -> int | None:
    dt = _to_datetime(ts)
    if dt is None:
        return None
    return max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))


def _iso(ts: Any) -> str | None:
    dt = _to_datetime(ts)
    return dt.isoformat() if dt else None


def _ts_epoch(ts: Any) -> float:
    dt = _to_datetime(ts)
    return dt.timestamp() if dt else 0.0


# ---------------------------------------------------------------- 结果整形
def _container_state(cs: Any) -> str:
    st = getattr(cs, "state", None)
    if st is None:
        return "unknown"
    if getattr(st, "running", None) is not None:
        return "running"
    waiting = getattr(st, "waiting", None)
    if waiting is not None:
        return f"waiting:{getattr(waiting, 'reason', None) or 'Unknown'}"
    terminated = getattr(st, "terminated", None)
    if terminated is not None:
        return f"terminated:{getattr(terminated, 'reason', None) or 'Unknown'}"
    return "unknown"


def compact_pod(pod: Any) -> dict:
    md = pod.metadata
    st = pod.status
    statuses = st.container_statuses or []
    containers = []
    restarts = 0
    for cs in statuses:
        restarts += cs.restart_count or 0
        containers.append(
            {
                "name": cs.name,
                "image": cs.image,
                "ready": bool(cs.ready),
                "restarts": cs.restart_count or 0,
                "state": _container_state(cs),
            }
        )
    ready_count = sum(1 for c in containers if c["ready"])
    total = len(pod.spec.containers or []) if pod.spec and pod.spec.containers else len(containers)
    return {
        "name": md.name,
        "namespace": md.namespace,
        "phase": st.phase,
        "ready": f"{ready_count}/{total}",
        "restarts": restarts,
        "node": pod.spec.node_name if pod.spec else None,
        "pod_ip": st.pod_ip,
        "age_seconds": age_seconds(md.creation_timestamp),
        "containers": containers,
    }


def pod_is_problem(pod: Any) -> bool:
    st = getattr(pod, "status", None)
    if st is None:
        return False
    if (st.phase or "") not in ("Running", "Succeeded"):
        return True
    for cs in st.container_statuses or []:
        if (cs.restart_count or 0) >= 5:
            return True
        if cs.state is not None and getattr(cs.state, "waiting", None) is not None:
            return True
    return False


def compact_node(node: Any) -> dict:
    md = node.metadata
    st = node.status
    ready = "Unknown"
    for cond in st.conditions or []:
        if cond.type == "Ready":
            ready = cond.status
    labels = md.labels or {}
    roles = sorted(
        k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/") and k.split("/", 1)[1]
    )
    if not roles and "kubernetes.io/role" in labels:
        roles = [labels["kubernetes.io/role"]]
    addr = ""
    for a in st.addresses or []:
        if a.type == "InternalIP":
            addr = a.address
    alloc = st.allocatable or {}
    return {
        "name": md.name,
        "status": "Ready" if ready == "True" else ("NotReady" if ready == "False" else "Unknown"),
        "roles": ",".join(roles) or "<none>",
        "version": st.node_info.kubelet_version if st.node_info else "",
        "internal_ip": addr,
        "cpu": alloc.get("cpu"),
        "memory": alloc.get("memory"),
        "pods_capacity": alloc.get("pods"),
        "schedulable": not bool(node.spec.unschedulable) if node.spec else True,
        "age_seconds": age_seconds(md.creation_timestamp),
    }


def compact_deployment(dep: Any) -> dict:
    md = dep.metadata
    st = dep.status
    images = []
    try:
        for c in dep.spec.template.spec.containers or []:
            images.append(c.image)
    except Exception:
        pass
    return {
        "name": md.name,
        "namespace": md.namespace,
        "desired": st.replicas or 0,
        "ready": st.ready_replicas or 0,
        "available": st.available_replicas or 0,
        "updated": st.updated_replicas or 0,
        "images": images,
        "age_seconds": age_seconds(md.creation_timestamp),
    }


def deployment_unavailable(dep: Any) -> bool:
    st = getattr(dep, "status", None)
    if st is None:
        return False
    return (st.available_replicas or 0) < (st.replicas or 0)


def compact_namespace(ns: Any) -> dict:
    md = ns.metadata
    return {
        "name": md.name,
        "status": ns.status.phase if ns.status else None,
        "age_seconds": age_seconds(md.creation_timestamp),
    }


def _event_ts(ev: Any) -> Any:
    ts = getattr(ev, "last_timestamp", None) or getattr(ev, "event_time", None)
    if ts is None and getattr(ev, "metadata", None) is not None:
        ts = ev.metadata.creation_timestamp
    return ts


def compact_event(ev: Any) -> dict:
    md = ev.metadata
    inv = getattr(ev, "involved_object", None)
    obj = f"{inv.kind}/{inv.name}" if inv else ""
    return {
        "namespace": md.namespace if md else None,
        "type": ev.type,
        "reason": ev.reason,
        "object": obj,
        "message": (ev.message or "").strip(),
        "count": ev.count or 1,
        "last_seen": _iso(_event_ts(ev)),
    }


def select_events(
    events: Iterable[Any],
    *,
    warnings_only: bool = False,
    allowlist: Sequence[str] = (),
    limit: int = 50,
) -> tuple[list, int, bool]:
    rows = []
    for ev in events:
        if warnings_only and getattr(ev, "type", "") != "Warning":
            continue
        md = getattr(ev, "metadata", None)
        ns = md.namespace if md else ""
        if allowlist and ns not in allowlist:
            continue
        rows.append(ev)
    rows.sort(key=lambda e: _ts_epoch(_event_ts(e)), reverse=True)
    total = len(rows)
    truncated = total > limit
    return [compact_event(e) for e in rows[:limit]], total, truncated


# ---------------------------------------------------------------- 日志
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9]{8,}|(?i:bearer)\s+[A-Za-z0-9._-]{8,})")
_KV_SECRET_RE = re.compile(
    r"(?i)(password|passwd|token|secret|authorization)\s*[=:]\s*\S+"
)


def redact(text: str) -> str:
    text = _SECRET_RE.sub("***", str(text))
    return _KV_SECRET_RE.sub(r"\1=***", text)


def log_json(event: str, **fields: Any) -> None:
    """结构化日志写 stderr —— stdout 留给 MCP stdio 协议，不能污染。"""
    rec: dict[str, Any] = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event}
    for k, v in fields.items():
        rec[k] = redact(v) if isinstance(v, str) else v
    print(json.dumps(rec, ensure_ascii=False), file=sys.stderr, flush=True)


def new_request_id() -> str:
    return uuid.uuid4().hex[:16]
