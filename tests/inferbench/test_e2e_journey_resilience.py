"""Tests for end-to-end journey resilience optimizations."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from inferbench.adapters.transport.http_node_client import HttpNodeClient
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.domain.inference_service import (
    InferenceService,
    IsolationPolicy,
    ServiceMember,
    ServiceSource,
    TargetKind,
)
from inferbench.domain.models import (
    Arch,
    GateVerdict,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeCapabilities,
    NodeStatus,
    NormalizedBenchResult,
    StageSpec,
    StageStatus,
    TelemetrySample,
    Vendor,
)
from inferbench.domain.policies import evaluate_safety_gates
from inferbench.domain.targeting import validate_service_stage_target
from inferbench.interfaces.agent_api.app import NodeAgentService
from inferbench.interfaces.control_api.service import ControlPlaneService


def _url(scheme: str, host: str, port: int | None = None, path: str = "") -> str:
    port_part = f":{port}" if port is not None else ""
    return f"{scheme}://{host}{port_part}{path}"


def _node(node_id: str = "node-a", host_ip: str = "203.0.113.10") -> Node:
    return Node(
        node_id=node_id,
        hostname=node_id,
        host_ip=host_ip,
        agent_port=8810,
        arch=Arch.X86_64,
        vendor=Vendor.HYGON,
        card_count=8,
        status=NodeStatus.ONLINE,
    )


class TestE2EJourneyResilience(unittest.TestCase):
    def test_validate_service_stage_target_allows_unregistered_url_and_keeps_lock_check(self) -> None:
        svc = InferenceService(
            service_id="svc_gw",
            display_name="Gateway",
            source=ServiceSource.EXTERNAL_GATEWAY,
            target_kind=TargetKind.GATEWAY,
            entry_urls=(_url("https", "gw-a.example.invalid", path="/v1"),),
            members=(),
        )
        validate_service_stage_target(
            service=svc,
            locked_node_ids=set(),
            target_urls=(_url("https", "gw-b.example.invalid", 8443, "/v1"),),
            stage_name="s1",
        )
        with self.assertRaises(ValueError):
            validate_service_stage_target(
                service=svc,
                locked_node_ids=set(),
                target_urls=(_url("ftp", "invalid.example.invalid", path="/v1"),),
                stage_name="s1",
            )

        pd_url = _url("http", "203.0.113.10", 8000)
        pd_svc = InferenceService(
            service_id="svc_pd",
            display_name="PD",
            source=ServiceSource.DISCOVERED,
            target_kind=TargetKind.ROUTER,
            entry_urls=(pd_url,),
            members=(
                ServiceMember(node_id="node-a", role="prefill", physical_device_indices=(0, 1)),
                ServiceMember(node_id="node-b", role="decode", physical_device_indices=(0, 1)),
            ),
        )
        with self.assertRaises(ValueError):
            validate_service_stage_target(
                service=pd_svc,
                locked_node_ids={"node-a"},
                target_urls=(pd_url,),
            )

    def test_metrics_urls_cap_raised_to_64(self) -> None:
        target = _url("http", "203.0.113.10", 8000, "/v1")
        urls_16 = tuple(_url("http", "203.0.113.10", 9000 + i, "/metrics") for i in range(16))
        spec_16 = StageSpec(
            seq_no=1,
            stage_name="s1",
            node_id="node-a",
            profile="ab",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            target_urls=(target,),
            extra_params={"metrics_urls": list(urls_16)},
        )
        self.assertEqual(AutonomousRunUseCase._metrics_urls(spec_16), urls_16)

        urls_65 = tuple(_url("http", "203.0.113.10", 9000 + i, "/metrics") for i in range(65))
        spec_65 = StageSpec(
            seq_no=1,
            stage_name="s1",
            node_id="node-a",
            profile="ab",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            target_urls=(target,),
            extra_params={"metrics_urls": list(urls_65)},
        )
        with self.assertRaises(ValueError):
            AutonomousRunUseCase._metrics_urls(spec_65)

    def test_local_agent_device_scoped_auto_downgrades_with_warning(self) -> None:
        entry = _url("http", "203.0.113.10", 8000, "/v1")
        with tempfile.TemporaryDirectory() as td:
            ctrl = ControlPlaneService(state_dir=Path(td), cluster_token="tok")
            ctrl.repo.upsert_node(_node("node-a", "203.0.113.10"))
            ctrl.create_service(
                {
                    "service_id": "svc_ds",
                    "display_name": "Scoped Svc",
                    "source": "composite",
                    "target_kind": "direct",
                    "isolation_policy": IsolationPolicy.DEVICE_SCOPED.value,
                    "entry_urls": [entry],
                    "members": [{"node_id": "node-a", "role": "unified", "physical_device_indices": [0, 1]}],
                }
            )
            planned = ctrl.plan_experiment(
                {
                    "name": "downgrade-check",
                    "stages": [
                        {
                            "stage_name": "s1",
                            "service_id": "svc_ds",
                            "profile": "ab",
                            "model": "test-model",
                            "load_mode": LoadMode.LOCAL_AGENT.value,
                            "target_urls": [entry],
                        }
                    ],
                }
            )
            warnings = planned["warnings"]
            self.assertTrue(any("exclusive_nodes" in w for w in warnings), warnings)

    def test_evaluate_safety_gates_warns_instead_of_fail_when_metrics_missing(self) -> None:
        res = NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX,
            profile="ab",
            load_mode=LoadMode.REMOTE,
            model="test-model",
            concurrency=1,
            total_requests=10,
            ok_count=10,
            error_count=0,
            wall_sec=1.0,
            ttft_p95_ms=100.0,
            tpot_p95_ms=20.0,
            agg_output_tps=50.0,
            retracted_delta=None,
            ttft_gt_120s_count=None,
        )
        ev = evaluate_safety_gates(res)
        self.assertEqual(ev.verdict, GateVerdict.WARN)
        self.assertEqual(ev.recommendation, "MISSING_SAFETY_METRICS")

    def test_orchestrator_degrades_telemetry_errors_and_completes_stage(self) -> None:
        target = _url("http", "203.0.113.10", 8000, "/v1")
        with tempfile.TemporaryDirectory() as td:
            ctrl = ControlPlaneService(state_dir=Path(td), cluster_token="tok")
            ctrl.repo.upsert_node(_node("node-a", "203.0.113.10"))

            def _fail_metrics(*_args: object, **_kwargs: object) -> TelemetrySample:
                raise RuntimeError("HTTP 400 on /v1/collect/metrics")

            def _fake_run(req: object, **_kwargs: object) -> object:
                return SimpleNamespace(
                    normalized=NormalizedBenchResult(
                        engine=LoadGenEngine.HTTPX,
                        profile=req.profile,  # type: ignore[attr-defined]
                        load_mode=LoadMode.REMOTE,
                        model=req.model,  # type: ignore[attr-defined]
                        concurrency=req.concurrency,  # type: ignore[attr-defined]
                        total_requests=1,
                        ok_count=1,
                        error_count=0,
                        wall_sec=0.1,
                        ttft_p95_ms=42.0,
                        tpot_p95_ms=8.0,
                        agg_output_tps=100.0,
                    ),
                    traces=(),
                )

            ctrl.transport.collect_metrics = _fail_metrics  # type: ignore[method-assign]
            ctrl.transport.acquire_lease = lambda *a, **kw: None  # type: ignore[method-assign]
            ctrl.transport.renew_lease = lambda *a, **kw: None  # type: ignore[method-assign]
            ctrl.transport.release_lease = lambda *a, **kw: None  # type: ignore[method-assign]
            ctrl.router.run = _fake_run  # type: ignore[method-assign]

            planned = ctrl.plan_experiment(
                {
                    "name": "tel-degrade-check",
                    "stages": [
                        {
                            "stage_name": "s1",
                            "node_id": "node-a",
                            "profile": "ab",
                            "model": "test-model",
                            "target_urls": [target],
                            "concurrency": 1,
                            "num_requests": 1,
                        }
                    ],
                }
            )
            exp_id = planned["experiment"]["experiment_id"]
            ver = planned["experiment"]["resource_version"]
            run = ctrl.orchestrator.confirm_and_run(
                exp_id,
                expected_version=ver,
                idempotency_key="idem_tel_degrade_1",
            )
            stages = ctrl.repo.list_run_stages(run.run_id)
            self.assertEqual(len(stages), 1)
            self.assertEqual(stages[0].status, StageStatus.COMPLETED)

    def test_probe_models_explicit_port_uses_topology_and_host_ip_fallback(self) -> None:
        class _StubCollector:
            def capabilities(self) -> NodeCapabilities:
                return NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, card_count=8, listening_ports=())

            def collect(self, **kwargs: object) -> object:
                raise NotImplementedError

            def preflight(self, **kwargs: object) -> Path:
                raise NotImplementedError

        topo_ep = _url("http", "198.51.100.5", 8000, "/v1")
        with tempfile.TemporaryDirectory() as td:
            agent = NodeAgentService(
                node_id="node-a",
                cluster_token="tok",
                collector=_StubCollector(),  # type: ignore[arg-type]
                loadgen_router=None,  # type: ignore[arg-type]
                work_root=Path(td),
                host_ip="203.0.113.10",
            )
            agent._topo_cache = (
                999999999.0,
                {
                    "services": [
                        {
                            "instance_id": "node-a:vllm:8000",
                            "engine": "vllm",
                            "pid": 1234,
                            "endpoints": [
                                {
                                    "url": topo_ep,
                                    "port": 8000,
                                    "kind": "openai_api",
                                    "is_loadgen_target": True,
                                }
                            ],
                        }
                    ]
                },
            )
            seen_urls: list[str] = []

            def _fetch_topo(url: str, timeout: float) -> dict[str, object]:
                del timeout
                seen_urls.append(url)
                return {"data": [{"id": "topo-model"}]}

            res_topo = agent.probe_models(ports=(8000,), fetch_json=_fetch_topo)
            self.assertEqual(seen_urls, [f"{topo_ep}/models"])
            self.assertEqual(res_topo["models"], ["topo-model"])

            fallback_urls: list[str] = []

            def _fetch_fallback(url: str, timeout: float) -> dict[str, object]:
                del timeout
                fallback_urls.append(url)
                if "127.0.0.1" in url:
                    raise ConnectionError("refused")
                return {"data": [{"id": "fallback-model"}]}

            res_fb = agent.probe_models(ports=(8001,), fetch_json=_fetch_fallback)
            self.assertEqual(
                fallback_urls,
                [
                    _url("http", "127.0.0.1", 8001, "/v1/models"),
                    _url("http", "203.0.113.10", 8001, "/v1/models"),
                ],
            )
            self.assertEqual(res_fb["models"], ["fallback-model"])

    def test_http_node_client_bypasses_system_proxy(self) -> None:
        client = HttpNodeClient(cluster_token="tok")
        node = _node("node-a", "203.0.113.10")
        with mock.patch("urllib.request.build_opener") as mock_build:
            mock_opener = mock.MagicMock()
            mock_resp = mock.MagicMock()
            mock_resp.__enter__.return_value = mock_resp
            mock_resp.read.return_value = b'{"ok": true}'
            mock_opener.open.return_value = mock_resp
            mock_build.return_value = mock_opener
            res = client.health(node)
        self.assertTrue(res["ok"])
        handlers = mock_build.call_args.args
        self.assertEqual(len(handlers), 1)
        self.assertEqual(handlers[0].proxies, {})


if __name__ == "__main__":
    unittest.main()
