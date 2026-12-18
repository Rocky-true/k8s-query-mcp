"""ToolGateway：所有工具调用的唯一入口。

调用链：Hook 链（顺序固定）→ 全部 ALLOW 才执行工具 → 否则抛 AppError。
  * 任一 Hook 返回 DENY 立即返回，不执行后面的 Hook，也不碰 Kubernetes API
  * 不在这里做审批 / 审计库（保持轻量）
"""
from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from .core import AppError, Config, ErrorCode
from .hooks import Action, Decision, Hook, HookContext, Identity


class ToolGateway:
    def __init__(
        self,
        cfg: Config,
        hooks: Sequence[Hook],
        identity: Identity | None = None,
    ):
        self.cfg = cfg
        self.hooks = tuple(hooks)
        self.identity = identity or Identity()

    def evaluate(self, tool: str, args: Mapping[str, Any]) -> Decision:
        ctx = HookContext(identity=self.identity, tool=tool, args=dict(args), cfg=self.cfg)
        for hook in self.hooks:
            decision = hook.check(ctx)
            if decision.action is Action.DENY:
                return decision
        return Decision()

    def invoke(self, tool: str, args: Mapping[str, Any], call: Callable[[], Any]) -> Any:
        decision = self.evaluate(tool, args)
        if not decision.allowed:
            raise AppError(decision.code or ErrorCode.INTERNAL, decision.reason)
        return call()
