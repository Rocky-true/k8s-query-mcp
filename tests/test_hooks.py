"""轻量 Hook 链的行为断言：顺序 / 白名单 / 参数范围 / Gateway 收口。"""
import unittest

from k8s_mcp.core import AppError, Config, ErrorCode
from k8s_mcp.gateway import ToolGateway
from k8s_mcp.hooks import (
    Action,
    ArgsHook,
    Decision,
    Hook,
    HookContext,
    Identity,
    NamespaceHook,
    build_default_hooks,
)

CFG = Config(namespace_allowlist=("default", "monitoring"), max_log_lines=500)


def _ctx(tool: str, args: dict | None = None, cfg: Config = CFG) -> HookContext:
    return HookContext(identity=Identity(), tool=tool, args=args or {}, cfg=cfg)


class TestNamespaceHook(unittest.TestCase):
    def setUp(self):
        self.hook = NamespaceHook()

    def test_denies_non_allowlisted_namespace(self):
        d = self.hook.check(_ctx("list_pods", {"namespace": "prod"}))
        self.assertEqual(d.action, Action.DENY)
        self.assertEqual(d.code, ErrorCode.FORBIDDEN_NAMESPACE)
        self.assertIn("prod", d.reason)

    def test_allows_allowlisted_namespace(self):
        d = self.hook.check(_ctx("list_pods", {"namespace": "monitoring"}))
        self.assertTrue(d.allowed)

    def test_all_namespaces_skips_namespace_check(self):
        # all_namespaces=True 时 namespace 参数被忽略，结果在工具内按白名单过滤
        d = self.hook.check(_ctx("list_pods", {"namespace": "prod", "all_namespaces": True}))
        self.assertTrue(d.allowed)

    def test_empty_namespace_allowed_for_events(self):
        # list_events 的 namespace 留空表示全部 namespace
        d = self.hook.check(_ctx("list_events", {"namespace": ""}))
        self.assertTrue(d.allowed)

    def test_applies_to_get_pod_logs(self):
        d = self.hook.check(_ctx("get_pod_logs", {"name": "api", "namespace": "prod"}))
        self.assertEqual(d.code, ErrorCode.FORBIDDEN_NAMESPACE)

    def test_ignores_tools_without_namespace(self):
        d = self.hook.check(_ctx("cluster_overview"))
        self.assertTrue(d.allowed)

    def test_non_string_namespace_denied(self):
        d = self.hook.check(_ctx("list_pods", {"namespace": 123}))
        self.assertEqual(d.code, ErrorCode.INVALID_ARGUMENT)


class TestArgsHook(unittest.TestCase):
    def setUp(self):
        self.hook = ArgsHook()

    def test_logs_empty_name_denied(self):
        d = self.hook.check(_ctx("get_pod_logs", {"name": "", "namespace": "default"}))
        self.assertEqual(d.code, ErrorCode.INVALID_ARGUMENT)
        self.assertIn("name", d.reason)

    def test_logs_tail_lines_zero_denied(self):
        d = self.hook.check(
            _ctx("get_pod_logs", {"name": "api", "namespace": "default", "tail_lines": 0})
        )
        self.assertEqual(d.code, ErrorCode.INVALID_ARGUMENT)

    def test_logs_tail_lines_over_max_denied(self):
        d = self.hook.check(
            _ctx("get_pod_logs", {"name": "api", "namespace": "default", "tail_lines": 9999})
        )
        self.assertEqual(d.code, ErrorCode.INVALID_ARGUMENT)
        self.assertIn("500", d.reason)

    def test_logs_valid_args_allowed(self):
        d = self.hook.check(
            _ctx("get_pod_logs", {"name": "api", "namespace": "default", "tail_lines": 100})
        )
        self.assertTrue(d.allowed)

    def test_events_limit_non_positive_denied(self):
        d = self.hook.check(_ctx("list_events", {"namespace": "", "limit": 0}))
        self.assertEqual(d.code, ErrorCode.INVALID_ARGUMENT)

    def test_events_limit_bool_denied(self):
        # bool 是 int 的子类，必须显式排除
        d = self.hook.check(_ctx("list_events", {"namespace": "", "limit": True}))
        self.assertEqual(d.code, ErrorCode.INVALID_ARGUMENT)

    def test_events_valid_allowed(self):
        d = self.hook.check(_ctx("list_events", {"namespace": "", "limit": 50}))
        self.assertTrue(d.allowed)

    def test_other_tools_allowed(self):
        self.assertTrue(self.hook.check(_ctx("list_nodes")).allowed)


class _Recorder(Hook):
    def __init__(self, name: str, decision: Decision):
        self.name = name
        self.decision = decision
        self.calls = 0

    def check(self, ctx: HookContext) -> Decision:
        self.calls += 1
        return self.decision


class TestGateway(unittest.TestCase):
    def test_default_hook_order(self):
        names = [h.name for h in build_default_hooks()]
        self.assertEqual(names, ["namespace", "args"])

    def test_allow_executes_callable(self):
        gw = ToolGateway(CFG, build_default_hooks())
        called = []
        out = gw.invoke("list_pods", {"namespace": "default"}, lambda: called.append(1) or "ok")
        self.assertEqual(out, "ok")
        self.assertEqual(called, [1])

    def test_deny_raises_app_error_and_skips_callable(self):
        gw = ToolGateway(CFG, build_default_hooks())
        called = []
        with self.assertRaises(AppError) as cm:
            gw.invoke("list_pods", {"namespace": "prod"}, lambda: called.append(1))
        self.assertEqual(cm.exception.code, ErrorCode.FORBIDDEN_NAMESPACE)
        self.assertEqual(called, [])  # 没有碰工具，更没有碰集群

    def test_args_deny_reaches_through_gateway(self):
        gw = ToolGateway(CFG, build_default_hooks())
        with self.assertRaises(AppError) as cm:
            gw.invoke("get_pod_logs", {"name": "api", "namespace": "default", "tail_lines": 0}, lambda: None)
        self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARGUMENT)

    def test_first_deny_short_circuits(self):
        first = _Recorder("first", Decision.deny(ErrorCode.FORBIDDEN_NAMESPACE, "no"))
        second = _Recorder("second", Decision())
        gw = ToolGateway(CFG, (first, second))
        with self.assertRaises(AppError):
            gw.invoke("list_pods", {}, lambda: None)
        self.assertEqual(first.calls, 1)
        self.assertEqual(second.calls, 0)  # 第一个拒绝后不再执行后面的 Hook


if __name__ == "__main__":
    unittest.main()
