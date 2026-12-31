"""Bounded local-K8s simulation contract tests: metrics, TTL renewal, local agent & export recovery."""

from __future__ import annotations

import importlib.util
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.loadgen.sse_metrics import accumulate_tool_call_deltas, ordered_tool_calls
from inferbench.adapters.loadgen.validators import validate_tool_call_responses
from inferbench.domain.models import (
    ErrorEnvelope,
    ErrorLayer,
    ExperimentStatus,
    GateVerdict,
    LoadGenEngine,
    LoadMode,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
)
from inferbench.interfaces.agent_api import AgentLeaseWatchdog, NodeAgentService
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult
from inferbench.ports.transport import NodeTransportError
from tests.inferbench.test_application_usecases import _FakeLoadGen, _FakeTransport


class _MetricsTransport(_FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.retracted_running = 0

    def collect_metrics(self, node: Any, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        self.metrics_calls += 1
        self.metrics_urls_seen.append(metrics_urls)
        if self.metrics_calls > 1 and metrics_urls:
            self.retracted_running += 1
        return TelemetrySample(
            ts_ns=time.time_ns(),
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_peak_pct=82.0,
            engine_retracted_total=self.retracted_running,
            engine_cache_hit_rate=0.91,
        )


class _UnreachableTransport(_FakeTransport):
    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int) -> Any:
        raise NodeTransportError(
            ErrorEnvelope(layer=ErrorLayer.NODE_AGENT, code="AGENT_UNREACHABLE", message="node is unreachable")
        )


class _BlockingLocalTransport(_FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def start_local_bench(
        self,
        node: Any,
        *,
        job_id: str,
        spec: StageSpec,
        run_id: str = "",
    ) -> dict[str, Any]:
        self.local_bench_run_ids.append(run_id)
        self.started.set()
        return {"ok": True, "job_id": job_id, "status": "running"}

    def get_local_bench_status(self, node: Any, *, job_id: str) -> dict[str, Any]:
        self.release.wait(timeout=3.0)
        return super().get_local_bench_status(node, job_id=job_id)


class _BlockingEngine:
    engine_name = LoadGenEngine.HTTPX

    def __init__(self) -> None:
        self.stop_event = threading.Event()

    def supports(self, profile: str) -> bool:
        return True

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        self.stop_event.wait(timeout=3.0)
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=LoadMode.LOCAL_AGENT,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=0,
                error_count=0,
                wall_sec=0.1,
            )
        )

    def stop(self, job_id: str) -> bool:
        self.stop_event.set()
        return True


class TestBoundedSimulation(unittest.TestCase):
    def _service(self, root: Path, transport: _FakeTransport, engine: Any) -> ControlPlaneService:
        return ControlPlaneService(
            state_dir=root,
            transport=transport,
            loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: engine}),
        )

    def test_engine_metrics_are_collected_and_drive_safety_gate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transport = _MetricsTransport()
            svc = self._service(Path(td), transport, _FakeLoadGen())
            svc.register_node(
                {"node_id": "NODE-4", "host_ip": "inferbench-agent-node4", "arch": "x86_64", "vendor": "hygon"}
            )
            metrics_url = "http://mock-llm:30000/metrics"
            planned = svc.plan_experiment(
                {
                    "name": "metrics-gate",
                    "stages": [
                        {
                            "stage_name": "metrics",
                            "node_id": "NODE-4",
                            "profile": "ab",
                            "target_urls": ["http://inferbench-agent-node4:30000"],
                            "extra_params": {"metrics_urls": [metrics_url]},
                        }
                    ],
                }
            )
            job = svc.wait_job(
                svc.confirm_experiment_async(
                    planned["experiment"]["experiment_id"],
                    expected_version=planned["experiment"]["resource_version"],
                    idempotency_key="metrics-gate-1",
                )["job_id"],
                max_wait_sec=5.0,
            )
            self.assertEqual(job["status"], "failed")
            self.assertEqual(job["run"]["status"], ExperimentStatus.FAILED.value)
            stage = job["run"]["summary"]["stages"][0]
            self.assertEqual(stage["gate_verdict"], GateVerdict.FAIL.value)
            self.assertEqual(stage["metrics"]["retracted_delta"], 1)
            self.assertEqual(stage["metrics"]["cache_hit_rate"], 0.91)
            self.assertTrue(transport.metrics_urls_seen)
            self.assertTrue(all(urls == (metrics_url,) for urls in transport.metrics_urls_seen))

    def test_confirm_route_returns_502_when_agent_lease_unreachable_and_keeps_draft(self) -> None:
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("fastapi test client unavailable")
        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        with tempfile.TemporaryDirectory() as td:
            svc = self._service(Path(td), _UnreachableTransport(), _FakeLoadGen())
            svc.register_node(
                {"node_id": "NODE-4", "host_ip": "inferbench-agent-node4", "arch": "x86_64", "vendor": "hygon"}
            )
            client = TestClient(create_control_fastapi_app(svc))
            exp = client.post(
                "/v1/experiments/plan",
                json={"name": "unreachable", "stages": [{"stage_name": "s1", "node_id": "NODE-4", "profile": "ab"}]},
            ).json()["experiment"]
            response = client.post(
                f"/v1/experiments/{exp['experiment_id']}/confirm",
                headers={"If-Match": str(exp["resource_version"]), "Idempotency-Key": "unreachable-1"},
            )
            self.assertEqual(response.status_code, 502, response.text)
            self.assertIn("unreachable", response.text)
            detail = svc.get_experiment(exp["experiment_id"])
            self.assertEqual(detail["experiment"]["status"], "DRAFT")
            self.assertFalse(detail["runs"])
            self.assertIsNone(svc.repo.get_lease("NODE-4"))

    def test_local_agent_run_id_and_control_lease_are_renewed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            transport = _BlockingLocalTransport()
            router = LoadGenRouter({LoadGenEngine.HTTPX: _FakeLoadGen()})
            svc = ControlPlaneService(state_dir=Path(td), transport=transport, loadgen_router=router)
            svc.register_node(
                {"node_id": "NODE-4", "host_ip": "inferbench-agent-node4", "arch": "x86_64", "vendor": "hygon"}
            )
            planned = svc.plan_experiment(
                {
                    "name": "local-ttl",
                    "stages": [
                        {
                            "stage_name": "local",
                            "node_id": "NODE-4",
                            "profile": "ab",
                            "load_mode": "local_agent",
                            "target_urls": ["http://127.0.0.1:30000"],
                            "concurrency": 1,
                            "num_requests": 1,
                            "max_tokens": 8,
                        }
                    ],
                }
            )
            exp_id = planned["experiment"]["experiment_id"]
            run_result: list[Any] = []

            def _go() -> None:
                try:
                    run_result.append(
                        svc.orchestrator.confirm_and_run(
                            exp_id,
                            expected_version=1,
                            idempotency_key="local-ttl-1",
                            lease_ttl_sec=3,
                        )
                    )
                except Exception as exc:  # pragma: no cover - assertion below reports it
                    run_result.append(exc)

            with patch.object(
                svc.service_repo,
                "renew_lease_scopes",
                wraps=svc.service_repo.renew_lease_scopes,
            ) as renew_spy:
                worker = threading.Thread(target=_go, daemon=True)
                worker.start()
                self.assertTrue(transport.started.wait(timeout=3.0))
                time.sleep(1.15)
                transport.release.set()
                worker.join(timeout=3.0)
                self.assertGreaterEqual(renew_spy.call_count, 1)
            self.assertEqual(len(run_result), 1)
            self.assertNotIsInstance(run_result[0], Exception)
            self.assertEqual(getattr(run_result[0], "status", None), ExperimentStatus.COMPLETED)
            self.assertTrue(transport.renewed)
            self.assertEqual(transport.local_bench_run_ids, [run_result[0].run_id])
            self.assertIsNone(svc.repo.get_lease("NODE-4"))

    def test_confirm_route_accepts_bounded_lease_ttl_header(self) -> None:
        try:
            from fastapi.testclient import TestClient
        except ImportError:
            self.skipTest("fastapi test client unavailable")
        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td), cluster_token="tok")
            svc.register_node(
                {"node_id": "NODE-4", "host_ip": "inferbench-agent-node4", "arch": "x86_64", "vendor": "hygon"}
            )
            client = TestClient(create_control_fastapi_app(svc))
            planned = client.post(
                "/v1/experiments/plan",
                headers={"X-Cluster-Token": "tok"},
                json={
                    "name": "ttl-header",
                    "stages": [{"stage_name": "s1", "node_id": "NODE-4", "profile": "ab"}],
                },
            ).json()
            exp = planned["experiment"]
            captured: dict[str, Any] = {}
            original = svc.confirm_experiment_async

            def _capture(experiment_id: str, **kwargs: Any) -> dict[str, Any]:
                captured.update(kwargs)
                return {"job_id": "job_test", "status": "running", "experiment_id": experiment_id}

            svc.confirm_experiment_async = _capture  # type: ignore[method-assign]
            resp = client.post(
                f"/v1/experiments/{exp['experiment_id']}/confirm",
                headers={
                    "X-Cluster-Token": "tok",
                    "If-Match": str(exp["resource_version"]),
                    "Idempotency-Key": "ttl-header-1",
                    "X-Lease-TTL-Seconds": "5",
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            self.assertEqual(captured["lease_ttl_sec"], 5)
            svc.confirm_experiment_async = original  # type: ignore[method-assign]
            bad = client.post(
                f"/v1/experiments/{exp['experiment_id']}/confirm",
                headers={
                    "X-Cluster-Token": "tok",
                    "If-Match": str(exp["resource_version"]),
                    "Idempotency-Key": "ttl-header-bad",
                    "X-Lease-TTL-Seconds": "1",
                },
            )
            self.assertEqual(bad.status_code, 400, bad.text)

    def test_watchdog_expired_takeover_and_auto_reap(self) -> None:
        wd = AgentLeaseWatchdog("node-4")
        wd.acquire(run_id="run_a", idempotency_key="ik1", holder="ctrl", ttl_sec=5)
        stopped: list[str] = []
        wd.register_job(job_id="job_1", run_id="run_a", stop_fn=lambda: (stopped.append("job_1") or True))
        wd._lease_deadline_mono = time.monotonic() - 1.0
        wd._timer_expire("run_a")
        self.assertEqual(stopped, ["job_1"])
        self.assertIsNone(wd.current_lease())

        wd.acquire(run_id="run_b", idempotency_key="ik2", holder="ctrl", ttl_sec=5)
        wd._lease_deadline_mono = time.monotonic() - 1.0
        lease = wd.acquire(run_id="run_c", idempotency_key="ik3", holder="ctrl", ttl_sec=5)
        self.assertEqual(lease.run_id, "run_c")
        with self.assertRaises(KeyError):
            wd.renew(run_id="run_missing", ttl_sec=5)

    def test_agent_local_bench_requires_its_lease_and_release_aborts_job(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            from inferbench.adapters.collectors import HygonCollector
            from tests.inferbench.test_agent_lease_and_api import _StubRunner

            engine = _BlockingEngine()
            svc = NodeAgentService(
                node_id="node-4",
                cluster_token="tok",
                collector=HygonCollector(_StubRunner()),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: engine}),
                work_root=Path(td),
            )
            spec = {
                "stage_name": "local",
                "profile": "ab",
                "load_mode": "local_agent",
                "target_urls": ["http://mock-llm:30000"],
                "concurrency": 1,
                "num_requests": 1,
                "max_tokens": 8,
            }
            with self.assertRaises(RuntimeError):
                svc.start_local_bench(job_id="job_x", run_id="run_x", spec_dict=spec)
            svc.acquire_lease(run_id="run_x", idempotency_key="ik", holder="ctrl", ttl_sec=5)
            svc.start_local_bench(job_id="job_x", run_id="run_x", spec_dict=spec)
            time.sleep(0.05)
            self.assertTrue(svc.release_lease(run_id="run_x")["released"])
            self.assertEqual(svc.get_local_bench("job_x")["status"], "aborted")

    def test_orphaned_running_export_is_reconciled_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            svc1 = ControlPlaneService(state_dir=state_dir)
            record = {
                "export_id": "export_orphan_1",
                "status": "running",
                "filename": "",
                "archive_path": "",
                "file_count": 0,
                "error": None,
            }
            svc1.repo.upsert_export("export_orphan_1", record, updated_at="2026-12-19T00:00:00+00:00")

            svc2 = ControlPlaneService(state_dir=state_dir)
            self.assertEqual(svc2.reconcile_orphaned_exports(), ["export_orphan_1"])
            reconciled = svc2.get_export("export_orphan_1")
            self.assertEqual(reconciled["status"], "failed")
            self.assertIn("restarted", reconciled["error"])
            self.assertEqual(svc2.reconcile_orphaned_exports(), [])


class TestMockLLMServer(unittest.TestCase):
    def test_openai_contract_and_fault_injection(self) -> None:
        server_path = Path(__file__).resolve().parents[2] / "deploy" / "k8s" / "mock_llm_server.py"
        spec = importlib.util.spec_from_file_location(f"mock_llm_server_{time.time_ns()}", server_path)
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        mock_server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mock_server)

        server = ThreadingHTTPServer(("127.0.0.1", 0), mock_server.MockLLMHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_address[1]}"

        def chat_request(model: str, *, include_usage: bool = False, content: str = "test") -> urllib.request.Request:
            payload = {
                "model": model,
                "messages": [{"role": "user", "content": content}],
                "max_tokens": 2,
                "stream": True,
                "stream_options": {"include_usage": include_usage},
            }
            return urllib.request.Request(
                f"{base}/v1/chat/completions",
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )

        try:
            with urllib.request.urlopen(f"{base}/v1/models", timeout=5) as response:
                models = json.load(response)
            self.assertEqual(models["object"], "list")
            model_ids = {item["id"] for item in models["data"]}
            self.assertIn("mock-model", model_ids)
            self.assertIn("DeepSeek-V4-Flash", model_ids)

            with self.assertRaises(urllib.error.HTTPError) as raised:
                urllib.request.urlopen(chat_request("mock-error"), timeout=5)
            self.assertEqual(raised.exception.code, 503)
            error_body = json.loads(raised.exception.read().decode("utf-8"))
            self.assertIn("injected", error_body["error"]["message"])

            with urllib.request.urlopen(chat_request("DeepSeek-V4-Flash", include_usage=True), timeout=5) as response:
                stream = response.read().decode("utf-8")
            self.assertIn("chat.completion.chunk", stream)
            self.assertIn('"usage"', stream)
            self.assertIn("[DONE]", stream)

            def usage_from_stream(body: str) -> dict[str, Any]:
                for line in body.splitlines():
                    if not line.startswith("data: ") or line == "data: [DONE]":
                        continue
                    event = json.loads(line[len("data: ") :])
                    if isinstance(event.get("usage"), dict):
                        return event["usage"]
                raise AssertionError("stream did not include a usage event")

            cold_content = (
                "# Repo Snapshot seed=42 salt=cold-unique-0 domain=code\n"
                "# Task 0\nReview SchedulerQueue and return a concise patch:"
            )
            with urllib.request.urlopen(
                chat_request("DeepSeek-V4-Flash", include_usage=True, content=cold_content), timeout=5
            ) as response:
                cold_tokens = usage_from_stream(response.read().decode("utf-8"))["prompt_tokens_details"]["cached_tokens"]
            self.assertEqual(cold_tokens, 0)
            warm_content = cold_content.replace("cold-unique-0", "shared-root")
            with urllib.request.urlopen(
                chat_request("DeepSeek-V4-Flash", include_usage=True, content=warm_content), timeout=5
            ) as response:
                warm_usage = usage_from_stream(response.read().decode("utf-8"))
            self.assertGreater(warm_usage["prompt_tokens_details"]["cached_tokens"], 0)
            self.assertLessEqual(
                warm_usage["prompt_tokens_details"]["cached_tokens"], warm_usage["prompt_tokens"]
            )

            native_request = urllib.request.Request(
                f"{base}/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "DeepSeek-V4-Flash",
                        "messages": [{"role": "user", "content": "Call read_file for models.py"}],
                        "max_tokens": 32,
                        "stream": True,
                        "tools": [{"type": "function", "function": {"name": "read_file"}}],
                        "tool_choice": "required",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(native_request, timeout=5) as response:
                native_stream = response.read().decode("utf-8")
            tool_acc: dict[int, dict[str, Any]] = {}
            finish_reasons: list[str] = []
            for line in native_stream.splitlines():
                if not line.startswith("data: ") or line == "data: [DONE]":
                    continue
                event = json.loads(line[len("data: ") :])
                choice = event["choices"][0]
                if choice["delta"].get("tool_calls"):
                    accumulate_tool_call_deltas(tool_acc, choice["delta"]["tool_calls"])
                if choice.get("finish_reason"):
                    finish_reasons.append(choice["finish_reason"])
            self.assertEqual(finish_reasons, ["tool_calls"])
            native_calls = ordered_tool_calls(tool_acc)
            validation = validate_tool_call_responses({"req": json.dumps({"__native_tool_calls__": native_calls})})
            self.assertEqual(validation["native_tool_call_valid_rate"], 1.0)
            self.assertEqual(
                json.loads(native_calls[0]["function"]["arguments"]),
                {"path": "models.py", "start_line": 1, "end_line": 80},
            )

            with urllib.request.urlopen(chat_request("mock-retract"), timeout=5) as response:
                response.read()
            with urllib.request.urlopen(f"{base}/metrics", timeout=5) as response:
                metrics = response.read().decode("utf-8")
            self.assertIn("sglang:num_retracted_reqs 1", metrics)
            self.assertIn("sglang:cache_hit_rate 0.91", metrics)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
