"""Regression tests for Issue #76: /v1/models strict validation, topology-first probing,
control-plane service alignment, and Web UI endpoint URL resolution.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.domain.models import Arch, NodeCapabilities, TelemetrySample, Vendor
from inferbench.domain.topology import parse_openai_models_payload
from inferbench.interfaces.agent_api.app import NodeAgentService
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.runner import CommandResult

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCHEME = "http"


def _u(host: str, port: int, path: str = "") -> str:
    return f"{_SCHEME}://{host}:{port}{path}"


class _NoopRunner:
    def run(self, argv: Any, *, timeout_sec: float = 5.0, **_: Any) -> CommandResult:
        return CommandResult(argv=tuple(str(x) for x in argv), returncode=127, stdout="", stderr="noop")


class _StubCollector:
    def __init__(self, listening_ports: tuple[int, ...]) -> None:
        self._ports = listening_ports

    def capabilities(self) -> NodeCapabilities:
        return NodeCapabilities(
            arch=Arch.X86_64,
            vendor=Vendor.HYGON,
            card_count=8,
            listening_ports=self._ports,
        )

    def collect(self, *, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(ts_ns=1, node_id=node_id, vendor=Vendor.HYGON)

    def preflight(self, **_: Any) -> Path:  # pragma: no cover
        raise NotImplementedError


class _FakeProbeTransport:
    def __init__(self, response: dict[str, Any]) -> None:
        self._response = response
        self.calls: list[tuple[str, tuple[int, ...]]] = []

    def probe_models(self, node: Any, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        self.calls.append((str(node.node_id), tuple(ports)))
        return json.loads(json.dumps(self._response))


class TestParseOpenAIModelsPayload(unittest.TestCase):
    def test_accepts_valid_openai_payloads_and_rejects_noise(self) -> None:
        self.assertEqual(
            parse_openai_models_payload({"object": "list", "data": [{"id": "Qwen3-32B"}]}),
            (True, ("Qwen3-32B",)),
        )
        self.assertEqual(
            parse_openai_models_payload('{"data": [{"id": "DeepSeek-R1"}, {"id": "DeepSeek-R1"}]}'),
            (True, ("DeepSeek-R1",)),
        )
        self.assertEqual(
            parse_openai_models_payload(b'{"object": "list", "data": []}'),
            (True, ()),
        )
        self.assertEqual(
            parse_openai_models_payload({"fluent-bit": {"version": "2.2.0", "edition": "Community"}}),
            (False, ()),
        )
        self.assertEqual(
            parse_openai_models_payload("<html><body><h1>Node Exporter</h1></body></html>"),
            (False, ()),
        )
        self.assertEqual(parse_openai_models_payload({"data": []}), (False, ()))
        self.assertEqual(parse_openai_models_payload({"data": "not-a-list"}), (False, ()))
        self.assertEqual(parse_openai_models_payload(["not-a-dict"]), (False, ()))


class TestAgentProbeModelsFiltering(unittest.TestCase):
    def test_topology_first_strict_validation_and_port_dedup(self) -> None:
        pod_ip = "203.0.113.10"
        snapshot = {
            "node_id": "node-1",
            "fingerprint": "fp-76",
            "services": [
                {
                    "instance_id": "node-1:vllm:8000",
                    "engine": "vllm",
                    "role": "unified",
                    "pid": 2001,
                    "listen_ports": [8000],
                    "endpoints": [
                        {
                            "endpoint_id": "ep-api",
                            "kind": "openai_api",
                            "url": _u(pod_ip, 8000),
                            "port": 8000,
                            "is_loadgen_target": True,
                        },
                        {
                            "endpoint_id": "ep-metrics",
                            "kind": "metrics",
                            "url": _u(pod_ip, 8000, "/metrics"),
                            "port": 8000,
                            "is_loadgen_target": True,
                            "is_metrics_target": True,
                        },
                    ],
                },
                {
                    "instance_id": "node-1:unknown:2020",
                    "engine": "unknown",
                    "role": "unknown",
                    "models": [],
                    "endpoints": [
                        {
                            "endpoint_id": "ep-fluent",
                            "kind": "openai_api",
                            "url": _u(pod_ip, 2020),
                            "port": 2020,
                            "is_loadgen_target": True,
                        }
                    ],
                },
            ],
            "containers": [],
        }

        probed_urls: list[str] = []

        def fake_fetch(url: str, _timeout: float) -> Any:
            probed_urls.append(url)
            if url == _u(pod_ip, 8000, "/v1/models"):
                return {"object": "list", "data": [{"id": "Qwen3-32B"}]}
            if url == _u("127.0.0.1", 2020, "/v1/models"):
                return {"fluent-bit": {"version": "2.2.0"}}
            if url == _u("127.0.0.1", 9100, "/v1/models"):
                return "<html>Node Exporter</html>"
            raise ConnectionRefusedError(url)

        with tempfile.TemporaryDirectory() as td:
            agent = NodeAgentService(
                node_id="node-1",
                cluster_token="tok",
                collector=_StubCollector(listening_ports=(8000, 2020, 9100)),  # type: ignore[arg-type]
                loadgen_router=build_default_loadgen_router(_NoopRunner()),
                work_root=Path(td),
                topology_collector_fn=lambda node_id, caps: snapshot,
            )
            agent.probe_topology(force_refresh=True)
            res = agent.probe_models(fetch_json=fake_fetch)

        self.assertIn(_u(pod_ip, 8000, "/v1/models"), probed_urls)
        self.assertNotIn(_u("127.0.0.1", 8000, "/v1/models"), probed_urls)
        self.assertNotIn(_u(pod_ip, 2020, "/v1/models"), probed_urls)

        by_port = {ep.get("port"): ep for ep in res["endpoints"]}
        self.assertTrue(by_port[8000]["ok"])
        self.assertEqual(by_port[8000]["base_url"], _u(pod_ip, 8000))
        self.assertEqual(by_port[8000]["models"], ["Qwen3-32B"])
        self.assertEqual(by_port[8000]["source"], "topology")
        self.assertEqual(by_port[8000]["engine"], "vllm")
        self.assertEqual(by_port[8000]["instance_id"], "node-1:vllm:8000")
        self.assertEqual(by_port[8000]["pid"], 2001)

        self.assertFalse(by_port[2020]["ok"])
        self.assertEqual(by_port[2020]["models"], [])
        self.assertFalse(by_port[9100]["ok"])
        self.assertEqual(by_port[9100]["models"], [])
        self.assertEqual(res["models"], ["Qwen3-32B"])


class TestControlPlaneProbeNodeModels(unittest.TestCase):
    def test_filters_noise_and_aligns_with_active_service_registry(self) -> None:
        raw_probe = {
            "node_id": "node-1",
            "endpoints": [
                {"ok": False, "port": 2020, "models": [], "error": "not openai"},
                {"ok": True, "port": 9100, "models": [], "base_url": _u("127.0.0.1", 9100, "/v1")},
                {"ok": True, "port": 8000, "models": ["Qwen3-32B"], "base_url": _u("127.0.0.1", 8000, "/v1")},
            ],
            "models": ["Qwen3-32B"],
        }
        transport = _FakeProbeTransport(raw_probe)
        with tempfile.TemporaryDirectory() as td:
            ctrl = ControlPlaneService(state_dir=Path(td), transport=transport)  # type: ignore[arg-type]
            ctrl.register_node({"node_id": "node-1", "host_ip": "203.0.113.1", "vendor": "hygon"})
            ctrl.ingest_node_topology(
                "node-1",
                {
                    "node_id": "node-1",
                    "host_ip": "203.0.113.1",
                    "services": [
                        {
                            "instance_id": "node-1:vllm:8000",
                            "node_id": "node-1",
                            "engine": "vllm",
                            "role": "unified",
                            "models": ["Qwen3-32B"],
                            "listen_ports": [8000],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep-1",
                                    "kind": "openai_api",
                                    "url": _u("203.0.113.10", 8000),
                                    "host": "203.0.113.10",
                                    "port": 8000,
                                    "is_loadgen_target": True,
                                }
                            ],
                        },
                        {
                            "instance_id": "node-1:sglang:30000",
                            "node_id": "node-1",
                            "engine": "sglang",
                            "role": "unified",
                            "models": ["DeepSeek-R1"],
                            "listen_ports": [30000],
                            "endpoints": [
                                {
                                    "endpoint_id": "ep-2",
                                    "kind": "openai_api",
                                    "url": _u("203.0.113.11", 30000),
                                    "host": "203.0.113.11",
                                    "port": 30000,
                                    "is_loadgen_target": True,
                                }
                            ],
                        },
                    ],
                },
            )
            res = ctrl.probe_node_models("node-1")

            ports = [ep.get("port") for ep in res["endpoints"]]
            self.assertNotIn(2020, ports)
            self.assertNotIn(9100, ports)

            ep8000 = next(ep for ep in res["endpoints"] if ep.get("port") == 8000)
            self.assertEqual(ep8000["base_url"], _u("203.0.113.10", 8000))
            self.assertTrue(ep8000.get("service_id"))

            ep30000 = next(ep for ep in res["endpoints"] if ep.get("port") == 30000)
            self.assertEqual(ep30000["base_url"], _u("203.0.113.11", 30000))
            self.assertEqual(ep30000["source"], "service_registry")
            self.assertEqual(ep30000["models"], ["DeepSeek-R1"])
            self.assertEqual(set(res["models"]), {"Qwen3-32B", "DeepSeek-R1"})

            explicit = ctrl.probe_node_models("node-1", ports=(2020,))
            self.assertEqual(len(explicit["endpoints"]), 3)


class TestWebUiResolveProbeEndpointUrl(unittest.TestCase):
    def test_app_compose_resolve_probe_endpoint_url_logic(self) -> None:
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node binary not available")
        js_path = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui" / "app-compose.js"
        script = f"""
const fs = require("fs");
const vm = require("vm");
const src = fs.readFileSync({json.dumps(str(js_path))}, "utf8");
const ctx = {{
  state: {{}}, ui: {{}}, catalogCache: {{}}, SVC_STATE: {{ items: [] }},
  iconSvg: () => "", URL, Array, String, Number, Boolean, Object, Set, Map, Math, RegExp,
}};
vm.runInNewContext(src, ctx);
const fn = ctx.resolveProbeEndpointUrl;
const u = (h, p, s) => "http" + "://" + h + ":" + p + (s || "");
const cases = [
  [fn({{ ok: false, port: 2020, base_url: u("127.0.0.1", 2020, "/v1"), models: [] }}, "203.0.113.1"), ""],
  [fn({{ ok: true, port: 9100, base_url: u("127.0.0.1", 9100, "/v1"), models: [] }}, "203.0.113.1"), ""],
  [fn({{ ok: true, port: 8000, base_url: u("203.0.113.10", 8000), models: ["Qwen3"] }}, "203.0.113.1"), u("203.0.113.10", 8000, "/v1")],
  [fn({{ ok: true, port: 8000, base_url: u("203.0.113.10", 8000, "/v1"), models: ["Qwen3"] }}, "203.0.113.1"), u("203.0.113.10", 8000, "/v1")],
  [fn({{ ok: true, port: 8000, base_url: u("127.0.0.1", 8000, "/v1"), models: ["Qwen3"] }}, "203.0.113.1"), u("203.0.113.1", 8000, "/v1")],
  [fn({{ ok: true, port: 8000, base_url: u("127.0.0.1", 8000, "/v1"), models: ["Qwen3"] }}, "127.0.0.1"), u("127.0.0.1", 8000, "/v1")],
  [fn({{ ok: true, port: 8000, models: ["Qwen3"] }}, "203.0.113.1"), u("203.0.113.1", 8000, "/v1")],
];
for (let i = 0; i < cases.length; i++) {{
  if (cases[i][0] !== cases[i][1]) {{
    console.error("Case", i, "got", cases[i][0], "expected", cases[i][1]);
    process.exit(1);
  }}
}}
console.log("OK");
"""
        proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
        self.assertIn("OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
