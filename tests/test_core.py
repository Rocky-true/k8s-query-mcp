"""不依赖真实集群的行为断言：整形 / 截断 / 白名单 / 熔断 / 错误映射 / 响应包。"""
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from k8s_mcp.core import (
    AppError,
    CircuitBreaker,
    Config,
    ErrorCode,
    K8sClient,
    check_namespace,
    compact_deployment,
    compact_event,
    compact_namespace,
    compact_node,
    compact_pod,
    deployment_unavailable,
    namespace_allowed,
    pod_is_problem,
    select_events,
    truncate_items,
    truncate_logs,
    validate_tail_lines,
)

NOW = datetime.now(timezone.utc)


def _ev(ns: str, typ: str, reason: str, msg: str, ts: datetime, count: int = 1):
    return NS(
        metadata=NS(namespace=ns, creation_timestamp=ts),
        involved_object=NS(kind="Pod", name="web-1"),
        type=typ,
        reason=reason,
        message=msg,
        count=count,
        last_timestamp=ts,
        event_time=None,
    )


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        cfg = Config.from_env({})
        self.assertEqual(cfg.max_items, 200)
        self.assertEqual(cfg.max_log_lines, 500)
        self.assertEqual(cfg.timeout_seconds, 10.0)
        self.assertEqual(cfg.metrics_port, 9110)
        self.assertEqual(cfg.namespace_allowlist, ())
        self.assertEqual(cfg.token, "")

    def test_env_override(self):
        cfg = Config.from_env(
            {
                "K8S_MAX_ITEMS": "50",
                "K8S_NAMESPACE_ALLOWLIST": "default, monitoring",
                "K8S_MCP_TOKEN": "tok",
                "K8S_REQUEST_TIMEOUT": "3.5",
            }
        )
        self.assertEqual(cfg.max_items, 50)
        self.assertEqual(cfg.namespace_allowlist, ("default", "monitoring"))
        self.assertEqual(cfg.token, "tok")
        self.assertEqual(cfg.timeout_seconds, 3.5)


class TestNamespace(unittest.TestCase):
    def test_allowlist(self):
        cfg = Config(namespace_allowlist=("default", "monitoring"))
        self.assertTrue(namespace_allowed(cfg, "default"))
        self.assertFalse(namespace_allowed(cfg, "kube-system"))

    def test_empty_allowlist_allows_all(self):
        cfg = Config()
        self.assertTrue(namespace_allowed(cfg, "kube-system"))

    def test_check_namespace_denied(self):
        cfg = Config(namespace_allowlist=("default",))
        with self.assertRaises(AppError) as cm:
            check_namespace(cfg, "prod")
        self.assertEqual(cm.exception.code, ErrorCode.FORBIDDEN_NAMESPACE)


class TestTruncate(unittest.TestCase):
    def test_items_truncated(self):
        out, total, cut = truncate_items(list(range(10)), 3)
        self.assertEqual(out, [0, 1, 2])
        self.assertEqual(total, 10)
        self.assertTrue(cut)

    def test_items_not_truncated(self):
        out, total, cut = truncate_items([1, 2], 100)
        self.assertEqual(total, 2)
        self.assertFalse(cut)

    def test_logs_keep_tail(self):
        text, cut = truncate_logs("abcdef", 3)
        self.assertEqual(text, "def")
        self.assertTrue(cut)

    def test_logs_short(self):
        text, cut = truncate_logs("abc", 3)
        self.assertEqual(text, "abc")
        self.assertFalse(cut)

    def test_tail_lines_validation(self):
        self.assertEqual(validate_tail_lines(100, 500), 100)
        for bad in (0, -1, 501, "100", True, None):
            with self.assertRaises(AppError) as cm:
                validate_tail_lines(bad, 500)
            self.assertEqual(cm.exception.code, ErrorCode.INVALID_ARGUMENT)


class TestCompact(unittest.TestCase):
    def test_compact_pod(self):
        pod = NS(
            metadata=NS(
                name="web-1", namespace="default",
                creation_timestamp=NOW - timedelta(seconds=120),
            ),
            spec=NS(node_name="node-1", containers=[NS(name="web"), NS(name="sidecar")]),
            status=NS(
                phase="Running",
                pod_ip="10.0.0.5",
                container_statuses=[
                    NS(
                        name="web", image="nginx:1.25", ready=True, restart_count=0,
                        state=NS(running=NS(), waiting=None, terminated=None),
                    ),
                    NS(
                        name="sidecar", image="busybox:1.36", ready=False, restart_count=7,
                        state=NS(running=None, waiting=NS(reason="CrashLoopBackOff"), terminated=None),
                    ),
                ],
            ),
        )
        c = compact_pod(pod)
        self.assertEqual(c["name"], "web-1")
        self.assertEqual(c["ready"], "1/2")
        self.assertEqual(c["restarts"], 7)
        self.assertEqual(c["node"], "node-1")
        self.assertEqual(c["containers"][1]["state"], "waiting:CrashLoopBackOff")
        self.assertGreaterEqual(c["age_seconds"], 120)
        self.assertTrue(pod_is_problem(pod))

    def test_healthy_pod_not_problem(self):
        pod = NS(
            metadata=NS(name="ok", namespace="default", creation_timestamp=NOW),
            spec=NS(node_name="node-1", containers=[NS(name="c")]),
            status=NS(
                phase="Running", pod_ip="10.0.0.6",
                container_statuses=[
                    NS(
                        name="c", image="img", ready=True, restart_count=0,
                        state=NS(running=NS(), waiting=None, terminated=None),
                    )
                ],
            ),
        )
        self.assertFalse(pod_is_problem(pod))

    def test_compact_node(self):
        node = NS(
            metadata=NS(
                name="node-1",
                labels={"node-role.kubernetes.io/control-plane": "", "kubernetes.io/hostname": "node-1"},
                creation_timestamp=NOW,
            ),
            spec=NS(unschedulable=None),
            status=NS(
                conditions=[NS(type="Ready", status="True")],
                node_info=NS(kubelet_version="v1.30.0"),
                addresses=[NS(type="InternalIP", address="172.16.11.250")],
                allocatable={"cpu": "8", "memory": "32Gi", "pods": "110"},
            ),
        )
        c = compact_node(node)
        self.assertEqual(c["status"], "Ready")
        self.assertEqual(c["roles"], "control-plane")
        self.assertEqual(c["version"], "v1.30.0")
        self.assertEqual(c["internal_ip"], "172.16.11.250")
        self.assertEqual(c["cpu"], "8")
        self.assertEqual(c["memory"], "32Gi")
        self.assertTrue(c["schedulable"])

    def test_compact_deployment(self):
        dep = NS(
            metadata=NS(name="api", namespace="prod", creation_timestamp=NOW),
            spec=NS(template=NS(spec=NS(containers=[NS(image="api:1.2.0")]))),
            status=NS(replicas=3, ready_replicas=2, available_replicas=2, updated_replicas=3),
        )
        c = compact_deployment(dep)
        self.assertEqual(c["desired"], 3)
        self.assertEqual(c["ready"], 2)
        self.assertEqual(c["images"], ["api:1.2.0"])
        self.assertTrue(deployment_unavailable(dep))

    def test_compact_namespace(self):
        ns = NS(
            metadata=NS(name="default", creation_timestamp=NOW),
            status=NS(phase="Active"),
        )
        c = compact_namespace(ns)
        self.assertEqual(c["name"], "default")
        self.assertEqual(c["status"], "Active")


class TestEvents(unittest.TestCase):
    def setUp(self):
        self.events = [
            _ev("default", "Normal", "Pulled", "pulled image", NOW - timedelta(minutes=5)),
            _ev("default", "Warning", "BackOff", "back-off restarting", NOW - timedelta(minutes=1)),
            _ev("kube-system", "Warning", "FailedMount", "mount failed", NOW),
        ]

    def test_warnings_only_and_allowlist(self):
        items, total, cut = select_events(
            self.events, warnings_only=True, allowlist=("default",), limit=10
        )
        self.assertEqual(total, 1)
        self.assertFalse(cut)
        self.assertEqual(items[0]["reason"], "BackOff")
        self.assertEqual(items[0]["object"], "Pod/web-1")

    def test_sorted_desc_and_limit(self):
        items, total, cut = select_events(self.events, limit=2)
        self.assertEqual(total, 3)
        self.assertTrue(cut)
        self.assertEqual(items[0]["reason"], "FailedMount")
        self.assertEqual(items[1]["reason"], "BackOff")

    def test_compact_event_last_seen(self):
        c = compact_event(self.events[0])
        self.assertEqual(c["namespace"], "default")
        self.assertEqual(c["type"], "Normal")
        self.assertEqual(c["count"], 1)
        self.assertTrue(c["last_seen"])


class TestCircuitBreaker(unittest.TestCase):
    def test_open_and_half_open(self):
        b = CircuitBreaker(threshold=3, reset_seconds=0.05)
        self.assertTrue(b.allow())
        b.record_failure()
        b.record_failure()
        self.assertTrue(b.allow())
        b.record_failure()
        self.assertFalse(b.allow())          # 打开
        time.sleep(0.06)
        self.assertTrue(b.allow())           # 半开放一个
        b.record_success()
        self.assertTrue(b.allow())           # 恢复


class _FakeApiError(Exception):
    def __init__(self, status: int, message: str = ""):
        super().__init__(message or f"HTTP {status}")
        self.status = status
        self.body = f'{{"message": "{message}"}}' if message else ""


class _FakeTimeout(Exception):
    pass


_FakeTimeout.__name__ = "ReadTimeoutError"


class TestErrorMapping(unittest.TestCase):
    def setUp(self):
        self.client = K8sClient(Config(timeout_seconds=1))

    def test_403_permission_denied_no_breaker(self):
        err = self.client._translate(_FakeApiError(403, "forbidden"))
        self.assertEqual(err.code, ErrorCode.PERMISSION_DENIED)
        self.assertEqual(self.client.breaker._failures, 0)

    def test_404_not_found(self):
        err = self.client._translate(_FakeApiError(404, "not found"))
        self.assertEqual(err.code, ErrorCode.NOT_FOUND)

    def test_500_upstream_and_counts_failure(self):
        err = self.client._translate(_FakeApiError(500, "boom"))
        self.assertEqual(err.code, ErrorCode.UPSTREAM_ERROR)
        self.assertEqual(self.client.breaker._failures, 1)

    def test_timeout(self):
        err = self.client._translate(_FakeTimeout("read timed out"))
        self.assertEqual(err.code, ErrorCode.TIMEOUT)
        self.assertEqual(self.client.breaker._failures, 1)


class TestServerEnvelope(unittest.TestCase):
    def setUp(self):
        from k8s_mcp import server

        self.server = server
        self._old_cfg, self._old_client, self._old_gateway = (
            server._cfg,
            server._client,
            server._gateway,
        )
        server._cfg = Config()
        server._client = NS()
        server._gateway = None

    def tearDown(self):
        self.server._cfg = self._old_cfg
        self.server._client = self._old_client
        self.server._gateway = self._old_gateway

    def test_ok_envelope(self):
        out = self.server._run(
            "list_nodes", lambda cfg, c: ({"items": [1, 2]}, {"truncated": False})
        )
        self.assertTrue(out["ok"])
        self.assertEqual(out["data"]["items"], [1, 2])
        self.assertEqual(out["meta"]["rows"], 2)
        self.assertFalse(out["meta"]["truncated"])
        self.assertTrue(out["meta"]["request_id"])

    def test_error_envelope(self):
        def boom(cfg, c):
            raise AppError(ErrorCode.FORBIDDEN_NAMESPACE, "namespace 不允许")

        out = self.server._run("list_pods", boom)
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"]["code"], "FORBIDDEN_NAMESPACE")
        self.assertTrue(out["request_id"])


class DecodeKubeconfigTest(unittest.TestCase):
    SAMPLE = "apiVersion: v1\nkind: Config\nclusters:\n- name: c\n"

    def test_raw_yaml(self):
        from k8s_mcp.core import _decode_kubeconfig

        data = _decode_kubeconfig(self.SAMPLE)
        self.assertEqual(data["kind"], "Config")

    def test_base64_yaml(self):
        import base64

        from k8s_mcp.core import _decode_kubeconfig

        encoded = base64.b64encode(self.SAMPLE.encode()).decode()
        data = _decode_kubeconfig(encoded)
        self.assertEqual(data["kind"], "Config")

    def test_config_reads_data_env(self):
        cfg = Config.from_env({"K8S_KUBECONFIG_DATA": "x"})
        self.assertEqual(cfg.kubeconfig_data, "x")

    def test_invalid_yaml_rejected(self):
        from k8s_mcp.core import _decode_kubeconfig

        with self.assertRaises(AppError) as ctx:
            _decode_kubeconfig("::: not yaml :::\n\t[")
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_ARGUMENT)


if __name__ == "__main__":
    unittest.main(verbosity=2)
