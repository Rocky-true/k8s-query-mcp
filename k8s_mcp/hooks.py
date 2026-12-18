"""轻量 Hook 链：所有工具调用先经过固定顺序的策略检查。

定位（刻意保持轻量）：
  * 只做「顺序编排 + Decision 返回」——不引入审批、审计库、多租户身份
  * 入口鉴权（Bearer token）在 server.BearerAuthMiddleware，不在这里
  * core 里已有的校验函数（check_namespace / validate_tail_lines）被包装成 Hook

新增规则：写一个 Hook 子类并加入 build_default_hooks() 即可，工具函数不用改。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Mapping, Sequence

from .core import (
    AppError,
    Config,
    ErrorCode,
    check_namespace,
    validate_tail_lines,
)


class Action(str, Enum):
    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True)
class Identity:
    """当前只有共享 Bearer token，没有 per-user 身份；留字段方便以后接 JWT / SSO。"""

    subject: str = "token-client"


@dataclass
class HookContext:
    identity: Identity
    tool: str
    args: Mapping[str, Any]
    cfg: Config


@dataclass
class Decision:
    action: Action = Action.ALLOW
    code: ErrorCode | None = None
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.action is Action.ALLOW

    @classmethod
    def deny(cls, code: ErrorCode, reason: str) -> "Decision":
        return cls(Action.DENY, code, reason)


class Hook:
    name = "hook"

    def check(self, ctx: HookContext) -> Decision:  # pragma: no cover - 接口
        return Decision()


_NAMESPACE_TOOLS = frozenset({"list_pods", "list_deployments", "get_pod_logs", "list_events"})


class NamespaceHook(Hook):
    """namespace 白名单：不在 K8S_NAMESPACE_ALLOWLIST 内直接拒绝，不碰集群。"""

    name = "namespace"

    def check(self, ctx: HookContext) -> Decision:
        if ctx.tool not in _NAMESPACE_TOOLS:
            return Decision()
        # all_namespaces=True 时忽略 namespace 参数，结果由工具按白名单过滤
        if ctx.tool in ("list_pods", "list_deployments") and ctx.args.get("all_namespaces"):
            return Decision()
        ns = ctx.args.get("namespace", "")
        if not isinstance(ns, str):
            return Decision.deny(ErrorCode.INVALID_ARGUMENT, "namespace 必须是字符串")
        if not ns:
            return Decision()  # list_events 留空表示全部 namespace
        try:
            check_namespace(ctx.cfg, ns)
        except AppError as exc:
            return Decision.deny(exc.code, exc.message)
        return Decision()


class ArgsHook(Hook):
    """参数范围校验：在调 Kubernetes API 之前拦住明显非法参数。"""

    name = "args"

    def check(self, ctx: HookContext) -> Decision:
        if ctx.tool == "get_pod_logs":
            name = ctx.args.get("name", "")
            if not isinstance(name, str) or not name:
                return Decision.deny(ErrorCode.INVALID_ARGUMENT, "name 不能为空")
            try:
                validate_tail_lines(ctx.args.get("tail_lines", 100), ctx.cfg.max_log_lines)
            except AppError as exc:
                return Decision.deny(exc.code, exc.message)
        elif ctx.tool == "list_events":
            limit = ctx.args.get("limit", 50)
            if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                return Decision.deny(ErrorCode.INVALID_ARGUMENT, "limit 必须是正整数")
        return Decision()


def build_default_hooks() -> Sequence[Hook]:
    """固定顺序：先范围（namespace），再参数。"""
    return (NamespaceHook(), ArgsHook())
