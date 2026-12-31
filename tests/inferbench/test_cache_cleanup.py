"""Unit & integration tests for Issue #174 inter-arm / inter-stage engine cache cleanup."""

from __future__ import annotations

import http.server
import json
import os
import socketserver
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.transport.engine_cache_cleaner import HttpEngineCacheCleaner
from inferbench.application.atom_catalog import ATOM_CATALOG, compose_experiment_spec
from inferbench.application.cache_cleanup import CacheCleanupLeaseConflictError
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.domain.cache_cleanup import (
    CACHE_CLEANUP_ATOM_ID,
    CACHE_CLEANUP_PROFILE,
    CacheCleanupEndpointResult,
    CacheCleanupFailurePolicy,
    CacheCleanupMode,
    CacheCleanupPolicy,
    CacheCleanupStatus,
    parse_kv_cache_usage_pct,
    parse_kv_evictable_tokens,
    should_run_cache_cleanup,
)
from inferbench.domain.execution_policy import ExecutionPolicy
from inferbench.domain.inference_service import (
    InferenceService,
    IsolationPolicy,
    ServiceMember,
    ServiceSource,
    TargetKind,
)
from inferbench.domain.models import (
    ActorKind,
    Arch,
    ErrorEnvelope,
    ErrorLayer,
    ExperimentStatus,
    Lease,
    Node,
    NodeCapabilities,
    NormalizedBenchResult,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.agent_api.app import NodeAgentService, create_agent_fastapi_app
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.errors import LeaseConflictError
from inferbench.ports.loadgen import LoadGenExecutionResult


class _MockEngineServer:
    """Lightweight local HTTP mock engine supporting SGLang/vLLM/unsupported behaviors."""

    def __init__(self, *, mode: str = "sglang_ok") -> None:
        self.mode = mode
        self.calls: list[tuple[str, str]] = []
        self._flushed = False
        parent = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: Any) -> None:
                return

            def do_GET(self) -> None:  # noqa: N802
                parent.calls.append(("GET", self.path))
                if self.path == "/metrics":
                    if parent.mode == "sglang_ok":
                        val = 0.0 if parent._flushed else 512000.0
                        body = (
                            "# HELP sglang:num_evictable_tokens Evictable tokens\n"
                            f'sglang:num_evictable_tokens{{dp_rank="0"}} {val}\n'
                            f'sglang:num_evictable_tokens{{dp_rank="1"}} {val}\n'
                        )
                    elif parent.mode == "sglang_not_zero":
                        val = 12288.0 if parent._flushed else 512000.0
                        body = f'sglang:num_evictable_tokens{{dp_rank="0"}} {val}\n'
                    elif parent.mode == "vllm_ok":
                        pct = 0.0 if parent._flushed else 0.64
                        body = f"vllm:gpu_cache_usage_perc {pct}\n"
                    else:
                        self.send_response(404)
                        self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain")
                    self.end_headers()
                    self.wfile.write(body.encode("utf-8"))
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                content_len = int(self.headers.get("Content-Length", "0") or "0")
                if content_len:
                    _ = self.rfile.read(content_len)
                parent.calls.append(("POST", self.path))
                if parent.mode in ("sglang_ok", "sglang_not_zero") and self.path == "/flush_cache":
                    parent._flushed = True
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b"Cache flushed.\n")
                    return
                if parent.mode == "vllm_ok" and self.path == "/reset_prefix_cache":
                    parent._flushed = True
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok"}')
                    return
                if parent.mode == "http_500":
                    self.send_response(500)
                    self.end_headers()
                    self.wfile.write(b"internal error")
                    return
                self.send_response(404)
                self.end_headers()
                self.wfile.write(b"Not Found")

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
        self.port = self._httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


class _FakeTransport:
    def __init__(self, *, flush_status: CacheCleanupStatus = CacheCleanupStatus.OK) -> None:
        self.flush_calls: list[dict[str, Any]] = []
        self.flush_status = flush_status

    def health(self, node: Node) -> dict[str, Any]:
        return {"status": "ok", "node_id": node.node_id}

    def capabilities(self, node: Node) -> NodeCapabilities:
        return node.capabilities or NodeCapabilities(arch=node.arch, vendor=node.vendor)

    def collect_preflight(self, node: Node) -> bytes:
        return b""

    def probe_models(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        return {"models": ["DeepSeek-V4-Flash"]}

    def probe_processes(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        return {"processes": []}

    def probe_topology(self, node: Node, *, refresh: bool = False) -> dict[str, Any]:
        return {"node_id": node.node_id, "services": []}

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(
            ts_ns=1_000_000_000,
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_peak_pct=42.0,
            host_ram_pct=35.0,
        )

    def telemetry_history(self, node: Node, **kwargs: Any) -> dict[str, Any]:
        return {"samples": []}

    def telemetry_status(self, node: Node) -> dict[str, Any]:
        return {"running": False}

    def start_telemetry_sampler(self, node: Node, **kwargs: Any) -> dict[str, Any]:
        return {"running": True}

    def stop_telemetry_sampler(self, node: Node) -> dict[str, Any]:
        return {"running": False}

    def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int, device_scope: Any = None) -> Lease:
        return Lease(
            node_id=node.node_id,
            run_id=run_id,
            idempotency_key=idempotency_key,
            holder="test",
            acquired_at="2026-12-28T00:00:00+00:00",
            expires_at="2026-12-28T01:00:00+00:00",
        )

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> Lease:
        return self.acquire_lease(node, run_id=run_id, idempotency_key=run_id, ttl_sec=ttl_sec)

    def release_lease(self, node: Node, *, run_id: str) -> bool:
        return True

    def start_local_bench(self, node: Node, *, job_id: str, spec: StageSpec, run_id: str = "") -> dict[str, Any]:
        return {"job_id": job_id, "status": "running"}

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
        return {"job_id": job_id, "status": "completed"}

    def stop_local_bench(self, node: Node, *, job_id: str) -> bool:
        return True

    def flush_engine_cache(
        self,
        node: Node,
        *,
        target_urls: tuple[str, ...],
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        self.flush_calls.append(
            {
                "node_id": node.node_id,
                "target_urls": list(target_urls),
                "engine_hint": engine_hint,
                "verify_metrics": verify_metrics,
            }
        )
        return {
            "node_id": node.node_id,
            "results": [
                CacheCleanupEndpointResult(
                    target_url=u,
                    engine=engine_hint or "sglang",
                    status=self.flush_status,
                    endpoint_path="/flush_cache",
                    http_status=200 if self.flush_status == CacheCleanupStatus.OK else 404,
                    evictable_tokens_before=2048.0 if self.flush_status == CacheCleanupStatus.OK else None,
                    evictable_tokens_after=0.0 if self.flush_status == CacheCleanupStatus.OK else None,
                    metrics_verified=self.flush_status == CacheCleanupStatus.OK,
                    duration_sec=0.02,
                ).to_dict()
                for u in target_urls
            ],
        }


class _FakeCleaner:
    def __init__(self, status: CacheCleanupStatus = CacheCleanupStatus.OK) -> None:
        self.status = status
        self.calls: list[dict[str, Any]] = []

    def flush_targets(
        self,
        target_urls: Any,
        *,
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
        headers: Any = None,
    ) -> list[CacheCleanupEndpointResult]:
        urls = list(target_urls)
        self.calls.append({"target_urls": urls, "engine_hint": engine_hint, "verify_metrics": verify_metrics})
        err = None
        if self.status != CacheCleanupStatus.OK:
            err = ErrorEnvelope(
                layer=ErrorLayer.TARGET_LLM,
                code="CACHE_CLEANUP_UNSUPPORTED" if self.status == CacheCleanupStatus.UNSUPPORTED else "CACHE_CLEANUP_FAILED",
                message="mock cleanup non-ok",
                retryable=False,
            )
        return [
            CacheCleanupEndpointResult(
                target_url=u,
                engine=engine_hint or "sglang",
                status=self.status,
                endpoint_path="/flush_cache",
                http_status=200 if self.status == CacheCleanupStatus.OK else 404,
                evictable_tokens_before=4096.0 if self.status == CacheCleanupStatus.OK else None,
                evictable_tokens_after=0.0 if self.status == CacheCleanupStatus.OK else None,
                metrics_verified=self.status == CacheCleanupStatus.OK,
                duration_sec=0.01,
                error=err,
            )
            for u in urls
        ]


class _FakeLoadGenRouter:
    def __init__(self) -> None:
        self.executed_stages: list[str] = []

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str, progress_cb: Any = None) -> LoadGenExecutionResult:
        self.executed_stages.append(spec.stage_name)
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=spec.engine,
                profile=spec.profile,
                load_mode=spec.load_mode,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                ttft_p50_ms=30.0,
                ttft_p95_ms=50.0,
                tpot_p50_ms=12.0,
                tpot_p95_ms=18.0,
                agg_output_tps=120.0,
                wall_sec=0.5,
            ),
            traces=(),
        )


class TestCacheCleanupDomain(unittest.TestCase):
    def test_policy_clamping_and_parsing(self) -> None:
        pol = CacheCleanupPolicy.from_mapping(
            {
                "cache_cleanup_mode": "between_atoms",
                "cache_cleanup_on_failure": "fail_fast",
                "cache_cleanup_verify_metrics": "false",
                "cache_cleanup_cooldown_sec": 999,
                "cache_cleanup_timeout_sec": 0.1,
            }
        )
        self.assertEqual(pol.mode, CacheCleanupMode.BETWEEN_ATOMS)
        self.assertEqual(pol.on_failure, CacheCleanupFailurePolicy.FAIL_FAST)
        self.assertFalse(pol.verify_metrics)
        self.assertEqual(pol.cooldown_sec, 120)
        self.assertEqual(pol.timeout_sec, 1.0)

    def test_metrics_parsers(self) -> None:
        sglang_text = (
            "# HELP sglang:num_evictable_tokens\n"
            'sglang:num_evictable_tokens{dp_rank="0"} 1024\n'
            'sglang:num_evictable_tokens{dp_rank="1"} 2048\n'
        )
        total, series = parse_kv_evictable_tokens(sglang_text)
        self.assertEqual(total, 3072.0)
        self.assertEqual(len(series), 2)

        vllm_text = "vllm:gpu_cache_usage_perc 0.425\n"
        self.assertEqual(parse_kv_cache_usage_pct(vllm_text), 42.5)

    def test_should_run_cache_cleanup_modes_and_dedup(self) -> None:
        probe = StageSpec(seq_no=1, stage_name="01_env_probe", node_id="n1", profile="env_probe")
        explicit = StageSpec(seq_no=2, stage_name="02_cache_cleanup", node_id="n1", profile=CACHE_CLEANUP_PROFILE)
        cold = StageSpec(
            seq_no=3,
            stage_name="03_prefix_cold",
            node_id="n1",
            profile="prefix_cold_warm",
            extra_params={"atom_id": "prefix_cold_warm_pair", "phase": "cold"},
        )
        warm = StageSpec(
            seq_no=4,
            stage_name="04_prefix_warm",
            node_id="n1",
            profile="prefix_cold_warm",
            extra_params={"atom_id": "prefix_cold_warm_pair", "phase": "warm"},
        )
        sweep = StageSpec(
            seq_no=5,
            stage_name="05_sweep",
            node_id="n1",
            profile="ab",
            extra_params={"atom_id": "goodput_concurrency_sweep"},
        )

        # Deduplicate right after explicit cache_cleanup atom.
        pol_stages = CacheCleanupPolicy(mode=CacheCleanupMode.BETWEEN_STAGES)
        ok, reason = should_run_cache_cleanup(pol_stages, prev_stage=explicit, curr_stage=cold)
        self.assertFalse(ok)
        self.assertEqual(reason, "skipped_after_explicit_cleanup")

        # between_atoms triggers before an initial cold stage after env_probe, skips non-cold initial
        # stages and intra-atom cold->warm, and triggers on atom change warm->sweep.
        pol_atoms = CacheCleanupPolicy(mode=CacheCleanupMode.BETWEEN_ATOMS)
        self.assertTrue(should_run_cache_cleanup(pol_atoms, prev_stage=probe, curr_stage=cold)[0])
        self.assertFalse(should_run_cache_cleanup(pol_atoms, prev_stage=probe, curr_stage=sweep)[0])
        self.assertFalse(should_run_cache_cleanup(pol_atoms, prev_stage=cold, curr_stage=warm)[0])
        self.assertTrue(should_run_cache_cleanup(pol_atoms, prev_stage=warm, curr_stage=sweep)[0])

        # between_stages triggers on initial probe->cold (not probe->non-cold) and cold->warm.
        self.assertTrue(should_run_cache_cleanup(pol_stages, prev_stage=probe, curr_stage=cold)[0])
        self.assertFalse(should_run_cache_cleanup(pol_stages, prev_stage=probe, curr_stage=sweep)[0])
        self.assertTrue(should_run_cache_cleanup(pol_stages, prev_stage=cold, curr_stage=warm)[0])

        # before_cold_stage triggers only on cold stage.
        pol_cold = CacheCleanupPolicy(mode=CacheCleanupMode.BEFORE_COLD_STAGE)
        self.assertTrue(should_run_cache_cleanup(pol_cold, prev_stage=None, curr_stage=cold)[0])
        self.assertFalse(should_run_cache_cleanup(pol_cold, prev_stage=cold, curr_stage=warm)[0])


class TestHttpEngineCacheCleaner(unittest.TestCase):
    def test_sglang_flush_and_metrics_zero_verified(self) -> None:
        srv = _MockEngineServer(mode="sglang_ok")
        try:
            cleaner = HttpEngineCacheCleaner()
            res = cleaner.flush_targets([f"{srv.base_url}/v1/chat/completions"], engine_hint="sglang")
            self.assertEqual(len(res), 1)
            r0 = res[0]
            self.assertEqual(r0.status, CacheCleanupStatus.OK)
            self.assertEqual(r0.evictable_tokens_before, 1024000.0)
            self.assertEqual(r0.evictable_tokens_after, 0.0)
            self.assertTrue(r0.metrics_verified)
        finally:
            srv.close()

    def test_sglang_metrics_not_zero_fails(self) -> None:
        srv = _MockEngineServer(mode="sglang_not_zero")
        try:
            res = HttpEngineCacheCleaner().flush_targets([srv.base_url], engine_hint="sglang", verify_metrics=True)
            self.assertEqual(res[0].status, CacheCleanupStatus.FAILED)
            self.assertFalse(res[0].metrics_verified)
            self.assertIsNotNone(res[0].error)
            self.assertEqual(res[0].error.code, "CACHE_CLEANUP_METRICS_NOT_ZERO")
        finally:
            srv.close()

    def test_auto_probe_falls_back_to_vllm_reset_prefix_cache(self) -> None:
        srv = _MockEngineServer(mode="vllm_ok")
        try:
            res = HttpEngineCacheCleaner().flush_targets([srv.base_url], engine_hint="", verify_metrics=True)
            self.assertEqual(res[0].status, CacheCleanupStatus.OK)
            self.assertEqual(res[0].engine, "vllm")
            self.assertEqual(res[0].endpoint_path, "/reset_prefix_cache")
            self.assertEqual(res[0].kv_usage_pct_before, 64.0)
            self.assertEqual(res[0].kv_usage_pct_after, 0.0)
        finally:
            srv.close()

    def test_mindie_and_404_return_unsupported(self) -> None:
        res_mindie = HttpEngineCacheCleaner().flush_targets(["http://127.0.0.1:1025"], engine_hint="mindie")
        self.assertEqual(res_mindie[0].status, CacheCleanupStatus.UNSUPPORTED)
        self.assertEqual(res_mindie[0].error.code, "CACHE_CLEANUP_UNSUPPORTED")

        srv = _MockEngineServer(mode="unsupported_404")
        try:
            res_404 = HttpEngineCacheCleaner().flush_targets([srv.base_url], engine_hint="", verify_metrics=False)
            self.assertEqual(res_404[0].status, CacheCleanupStatus.UNSUPPORTED)
            self.assertEqual(res_404[0].http_status, 404)
        finally:
            srv.close()

    def test_http_500_returns_failed(self) -> None:
        srv = _MockEngineServer(mode="http_500")
        try:
            res = HttpEngineCacheCleaner().flush_targets([srv.base_url], engine_hint="sglang", verify_metrics=False)
            self.assertEqual(res[0].status, CacheCleanupStatus.FAILED)
            self.assertEqual(res[0].http_status, 500)
        finally:
            srv.close()

    def test_redirect_is_blocked_and_target_not_hit(self) -> None:
        victim_hits = 0

        class _VictimHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                nonlocal victim_hits
                victim_hits += 1
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"hit")

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        victim = socketserver.TCPServer(("127.0.0.1", 0), _VictimHandler)
        v_port = victim.server_address[1]
        v_thread = threading.Thread(target=victim.serve_forever, daemon=True)
        v_thread.start()

        class _RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{v_port}/flush_cache")
                self.end_headers()

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        redir = socketserver.TCPServer(("127.0.0.1", 0), _RedirectHandler)
        r_port = redir.server_address[1]
        r_thread = threading.Thread(target=redir.serve_forever, daemon=True)
        r_thread.start()
        try:
            res = HttpEngineCacheCleaner().flush_targets(
                [f"http://127.0.0.1:{r_port}"],
                engine_hint="sglang",
                verify_metrics=False,
            )
            self.assertEqual(res[0].status, CacheCleanupStatus.FAILED)
            self.assertEqual(res[0].http_status, 302)
            self.assertIsNotNone(res[0].error)
            self.assertEqual(res[0].error.code, "CACHE_CLEANUP_REDIRECT_BLOCKED")
            self.assertEqual(victim_hits, 0)
        finally:
            redir.shutdown()
            redir.server_close()
            victim.shutdown()
            victim.server_close()

    def test_proxy_env_is_bypassed_and_response_is_bounded(self) -> None:
        oversized = b"x" * (128 * 1024)

        class _BigHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                self.send_response(200)
                self.send_header("Content-Length", str(len(oversized)))
                self.end_headers()
                self.wfile.write(oversized)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        big = socketserver.TCPServer(("127.0.0.1", 0), _BigHandler)
        b_port = big.server_address[1]
        b_thread = threading.Thread(target=big.serve_forever, daemon=True)
        b_thread.start()
        try:
            with mock.patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}):
                cleaner = HttpEngineCacheCleaner()
                status, body, err = cleaner._http_call(
                    "POST",
                    f"http://127.0.0.1:{b_port}/flush_cache",
                    payload={},
                    timeout_sec=5.0,
                )
            self.assertEqual(err, "")
            self.assertEqual(status, 200)
            self.assertEqual(len(body), 64 * 1024)
        finally:
            big.shutdown()
            big.server_close()


class TestAgentAndControlApiFlush(unittest.TestCase):
    def test_agent_flush_endpoint_enforces_whitelist_and_flushes_loopback(self) -> None:
        from fastapi.testclient import TestClient

        srv = _MockEngineServer(mode="sglang_ok")
        try:
            with tempfile.TemporaryDirectory() as td:
                class _DummyCollector:
                    def collect(self, *, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
                        return TelemetrySample(ts_ns=1, node_id=node_id, vendor=Vendor.HYGON)

                agent_svc = NodeAgentService(
                    node_id="n-local",
                    cluster_token="tok-123",
                    collector=_DummyCollector(),  # type: ignore[arg-type]
                    loadgen_router=object(),  # type: ignore[arg-type]
                    work_root=Path(td),
                )
                app = create_agent_fastapi_app(agent_svc)
                client = TestClient(app)

                # Reject external host to prevent SSRF.
                r_bad = client.post(
                    "/v1/engine/flush-cache",
                    headers={"X-Cluster-Token": "tok-123"},
                    json={"target_urls": ["http://203.0.113.99:8000"]},
                )
                self.assertEqual(r_bad.status_code, 400)

                # Allow loopback mock engine.
                r_ok = client.post(
                    "/v1/engine/flush-cache",
                    headers={"X-Cluster-Token": "tok-123"},
                    json={"target_urls": [srv.base_url], "engine_hint": "sglang", "verify_metrics": True},
                )
                self.assertEqual(r_ok.status_code, 200, r_ok.text)
                body = r_ok.json()
                self.assertEqual(body["results"][0]["status"], "ok")
                self.assertEqual(body["results"][0]["evictable_tokens_after"], 0.0)
        finally:
            srv.close()

    def test_control_api_service_and_node_flush_with_lease_conflict(self) -> None:
        from fastapi.testclient import TestClient

        with tempfile.TemporaryDirectory() as td:
            transport = _FakeTransport()
            cleaner = _FakeCleaner(status=CacheCleanupStatus.OK)
            svc = ControlPlaneService(
                state_dir=Path(td),
                cluster_token="admin-tok",
                transport=transport,  # type: ignore[arg-type]
                cache_cleaner=cleaner,
            )
            node = Node(
                node_id="node-a",
                hostname="node-a.example.invalid",
                host_ip="203.0.113.10",
                capabilities=NodeCapabilities(
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    listening_ports=(8000,),
                ),
            )
            svc.repo.upsert_node(node)
            svc.service_repo.upsert_service(
                InferenceService(
                    service_id="svc-dp4",
                    display_name="DeepSeek DP4",
                    source=ServiceSource.COMPOSITE,
                    target_kind=TargetKind.DIRECT,
                    entry_urls=("http://203.0.113.10:8000",),
                    models=("DeepSeek-V4-Flash",),
                    members=(ServiceMember(node_id="node-a"),),
                    discovered_snapshot={"engine": "sglang"},
                    isolation_policy=IsolationPolicy.EXCLUSIVE_NODES,
                )
            )
            app = create_control_fastapi_app(svc)
            client = TestClient(app)
            hdrs = {"X-Cluster-Token": "admin-tok"}

            # Remote node flush
            r_node = client.post("/v1/nodes/node-a/flush-cache", headers=hdrs, json={"load_mode": "remote"})
            self.assertEqual(r_node.status_code, 200, r_node.text)
            self.assertEqual(r_node.json()["status"], "ok")
            self.assertEqual(len(cleaner.calls), 1)

            # Local-agent service flush
            r_svc = client.post("/v1/services/svc-dp4/flush-cache", headers=hdrs, json={"load_mode": "local_agent"})
            self.assertEqual(r_svc.status_code, 200, r_svc.text)
            self.assertEqual(r_svc.json()["status"], "ok")
            self.assertEqual(len(transport.flush_calls), 1)
            self.assertEqual(transport.flush_calls[0]["engine_hint"], "sglang")

            # Active lease must return 409 Conflict
            svc.repo.acquire_lease(
                Lease(
                    node_id="node-a",
                    run_id="run_busy",
                    idempotency_key="idem_busy",
                    holder="alice",
                    acquired_at="2026-12-28T00:00:00+00:00",
                    expires_at="2099-01-01T00:00:00+00:00",
                )
            )
            r_conflict = client.post("/v1/services/svc-dp4/flush-cache", headers=hdrs, json={})
            self.assertEqual(r_conflict.status_code, 409)
            detail = r_conflict.json()["detail"]
            self.assertEqual(detail["code"], "CACHE_CLEANUP_LEASE_CONFLICT")
            self.assertEqual(detail["lease"]["node_id"], "node-a")
            self.assertEqual(detail["lease"]["run_id"], "run_busy")
            with self.assertRaises(CacheCleanupLeaseConflictError):
                svc.flush_node_cache("node-a")

            # Release active lease and confirm manual flush writes an audit event.
            svc.repo.release_lease("node-a", run_id="run_busy")
            r_ok_again = client.post("/v1/services/svc-dp4/flush-cache", headers=hdrs, json={"load_mode": "remote"})
            self.assertEqual(r_ok_again.status_code, 200, r_ok_again.text)
            audits = svc.repo.list_audit_events(target_id="svc-dp4")
            self.assertTrue(any(ev.action == "flush_engine_cache" for ev in audits))

            # Expired legacy lease row must NOT permanently block manual flush.
            with svc.repo._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO leases "
                    "(node_id, run_id, idempotency_key, holder, owner_name, experiment_id, acquired_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        "node-a",
                        "run_expired",
                        "idem_expired",
                        "bob",
                        "bob",
                        "exp_old",
                        "2000-01-01T00:00:00+00:00",
                        "2000-01-01T01:00:00+00:00",
                    ),
                )
            r_expired = client.post("/v1/nodes/node-a/flush-cache", headers=hdrs, json={"load_mode": "remote"})
            self.assertEqual(r_expired.status_code, 200, r_expired.text)

            # External gateway with load_mode=local_agent must return 422 ErrorEnvelope (not 500).
            svc.service_repo.upsert_service(
                InferenceService(
                    service_id="svc-gw",
                    display_name="Gateway",
                    source=ServiceSource.EXTERNAL_GATEWAY,
                    target_kind=TargetKind.GATEWAY,
                    entry_urls=("http://198.51.100.10:8000",),
                    models=("DeepSeek-V4-Flash",),
                    members=(),
                    isolation_policy=IsolationPolicy.EXCLUSIVE_NODES,
                )
            )
            r_gw = client.post("/v1/services/svc-gw/flush-cache", headers=hdrs, json={"load_mode": "local_agent"})
            self.assertEqual(r_gw.status_code, 422, r_gw.text)
            self.assertEqual(r_gw.json()["detail"]["code"], "CACHE_CLEANUP_INVALID_REQUEST")

            # Synchronous manual endpoint rejects cooldown_sec > 30.
            r_cd = client.post("/v1/nodes/node-a/flush-cache", headers=hdrs, json={"cooldown_sec": 31})
            self.assertEqual(r_cd.status_code, 422, r_cd.text)

            # Short exclusive lease is held while flush executes and released afterward.
            observed_conflict = False

            class _LeaseCheckingCleaner(_FakeCleaner):
                def flush_targets(
                    self,
                    target_urls: Any,
                    *,
                    engine_hint: str = "",
                    verify_metrics: bool = True,
                    timeout_sec: float = 30.0,
                    headers: Any = None,
                ) -> list[CacheCleanupEndpointResult]:
                    nonlocal observed_conflict
                    try:
                        svc.repo.acquire_lease(
                            Lease(
                                node_id="node-a",
                                run_id="concurrent_run",
                                idempotency_key="idem_concurrent",
                                holder="carol",
                                acquired_at="2026-12-28T00:00:00+00:00",
                                expires_at="2099-01-01T00:00:00+00:00",
                            )
                        )
                    except LeaseConflictError:
                        observed_conflict = True
                    return super().flush_targets(
                        target_urls,
                        engine_hint=engine_hint,
                        verify_metrics=verify_metrics,
                        timeout_sec=timeout_sec,
                    )

            svc.cache_cleanup._cleaner = _LeaseCheckingCleaner(status=CacheCleanupStatus.OK)
            r_held = client.post("/v1/nodes/node-a/flush-cache", headers=hdrs, json={"load_mode": "remote"})
            self.assertEqual(r_held.status_code, 200, r_held.text)
            self.assertTrue(observed_conflict)
            self.assertIsNone(svc.repo.get_lease("node-a"))


class TestOrchestratorCacheCleanup(unittest.TestCase):
    def _setup_env(
        self,
        td: str,
        *,
        cleaner_status: CacheCleanupStatus = CacheCleanupStatus.OK,
    ) -> tuple[SqliteExperimentRepo, LocalArtifactStore, PlanExperimentUseCase, AutonomousRunUseCase, _FakeCleaner, _FakeLoadGenRouter, list[dict[str, Any]]]:
        repo = SqliteExperimentRepo(Path(td) / "ib.db")
        artifacts = LocalArtifactStore(Path(td) / "artifacts")
        node = Node(
            node_id="n1",
            hostname="n1.example.invalid",
            host_ip="203.0.113.11",
            capabilities=NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, listening_ports=(8000,)),
        )
        repo.upsert_node(node)
        planner = PlanExperimentUseCase(repo)
        cleaner = _FakeCleaner(status=cleaner_status)
        router = _FakeLoadGenRouter()
        events: list[dict[str, Any]] = []
        orch = AutonomousRunUseCase(
            repo=repo,
            artifacts=artifacts,
            transport=_FakeTransport(),  # type: ignore[arg-type]
            loadgen_router=router,  # type: ignore[arg-type]
            cache_cleaner=cleaner,
            event_callback=events.append,
        )
        return repo, artifacts, planner, orch, cleaner, router, events

    def test_explicit_cache_cleanup_atom_and_between_atoms_dedup(self) -> None:
        self.assertIn(CACHE_CLEANUP_ATOM_ID, ATOM_CATALOG)
        with tempfile.TemporaryDirectory() as td:
            repo, artifacts, planner, orch, cleaner, router, events = self._setup_env(td)
            spec = compose_experiment_spec(
                node_id="n1",
                atom_ids=["baseline_smoke", CACHE_CLEANUP_ATOM_ID, "goodput_concurrency_sweep"],
                load_mode="remote",
                engine="httpx",
                execution_policy={
                    "cache_cleanup_mode": "between_atoms",
                    "cache_cleanup_on_failure": "warn_and_continue",
                    "cache_cleanup_verify_metrics": True,
                    "cache_cleanup_cooldown_sec": 0,
                },
            )
            planned = planner.execute(
                name=spec["name"],
                stages=[StageSpec.from_dict(s) for s in spec["stages"]],
                description=spec.get("description", ""),
                actor=ActorKind.HUMAN,
            )
            run = orch.confirm_and_run(
                planned.experiment.experiment_id,
                expected_version=planned.experiment.resource_version,
                idempotency_key="idem_explicit",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)
            # Only the explicit cache_cleanup stage ran (deduplicated before sweep).
            self.assertEqual(len(cleaner.calls), 1)
            self.assertEqual(len(run.summary.get("cache_cleanups") or []), 1)
            self.assertEqual(run.summary["cache_cleanups"][0]["trigger"], "stage_atom")
            self.assertTrue(any(ev.get("type") == "cache_cleanup_completed" for ev in events))
            self.assertEqual(len(router.executed_stages), 4)

    def test_auto_between_atoms_warn_and_continue_vs_fail_fast(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # 1) warn_and_continue on unsupported engine keeps running subsequent atoms.
            _repo, _artifacts, planner, orch, cleaner, router, events = self._setup_env(
                td,
                cleaner_status=CacheCleanupStatus.UNSUPPORTED,
            )
            spec_warn = compose_experiment_spec(
                node_id="n1",
                atom_ids=["baseline_smoke", "prefix_cold_warm_pair"],
                load_mode="remote",
                engine="httpx",
                execution_policy={
                    "cache_cleanup_mode": "between_atoms",
                    "cache_cleanup_on_failure": "warn_and_continue",
                },
            )
            planned_warn = planner.execute(
                name=spec_warn["name"],
                stages=[StageSpec.from_dict(s) for s in spec_warn["stages"]],
                description=spec_warn.get("description", ""),
                actor=ActorKind.HUMAN,
            )
            run_warn = orch.confirm_and_run(
                planned_warn.experiment.experiment_id,
                expected_version=planned_warn.experiment.resource_version,
                idempotency_key="idem_warn",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(run_warn.status, ExperimentStatus.COMPLETED)
            self.assertEqual(len(cleaner.calls), 1)
            self.assertEqual(len(router.executed_stages), 3)
            self.assertTrue(any(ev.get("type") == "cache_cleanup_warning" for ev in events))

        with tempfile.TemporaryDirectory() as td2:
            # 2) fail_fast on failed cleanup aborts before next atom starts.
            _repo2, _artifacts2, planner2, orch2, cleaner2, router2, events2 = self._setup_env(
                td2,
                cleaner_status=CacheCleanupStatus.FAILED,
            )
            spec_fail = compose_experiment_spec(
                node_id="n1",
                atom_ids=["baseline_smoke", "prefix_cold_warm_pair"],
                load_mode="remote",
                engine="httpx",
                execution_policy={
                    "cache_cleanup_mode": "between_atoms",
                    "cache_cleanup_on_failure": "fail_fast",
                },
            )
            planned_fail = planner2.execute(
                name=spec_fail["name"],
                stages=[StageSpec.from_dict(s) for s in spec_fail["stages"]],
                description=spec_fail.get("description", ""),
                actor=ActorKind.HUMAN,
            )
            run_fail = orch2.confirm_and_run(
                planned_fail.experiment.experiment_id,
                expected_version=planned_fail.experiment.resource_version,
                idempotency_key="idem_fail",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(run_fail.status, ExperimentStatus.FAILED)
            self.assertEqual(len(cleaner2.calls), 1)
            # Only baseline_smoke ran; prefix_cold_warm_pair was blocked.
            self.assertEqual(len(router2.executed_stages), 1)
            self.assertEqual(run_fail.summary["error"]["type"], "CacheCleanupError")
            self.assertTrue(any(ev.get("type") == "cache_cleanup_failed" for ev in events2))
            ckpt_path = (
                _artifacts2.init_run_dir(planned_fail.experiment.experiment_id, run_fail.run_id)
                / "checkpoint.json"
            )
            self.assertTrue(ckpt_path.is_file())
            ckpt = json.loads(ckpt_path.read_text(encoding="utf-8"))
            self.assertEqual(len(ckpt.get("cache_cleanups") or []), 1)
            self.assertEqual(ckpt["cache_cleanups"][0]["status"], "failed")

    def test_explicit_cache_cleanup_fail_fast_not_bypassed_by_continue_or_ignore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _repo, _artifacts, planner, orch, cleaner, router, events = self._setup_env(
                td,
                cleaner_status=CacheCleanupStatus.FAILED,
            )
            spec = compose_experiment_spec(
                node_id="n1",
                atom_ids=["baseline_smoke", CACHE_CLEANUP_ATOM_ID, "prefix_cold_warm_pair"],
                load_mode="remote",
                engine="httpx",
                execution_policy={
                    "failure_policy": "continue_on_failure",
                    "ignore_acceptance_criteria": True,
                    "cache_cleanup_mode": "off",
                    "cache_cleanup_on_failure": "fail_fast",
                },
            )
            planned = planner.execute(
                name=spec["name"],
                stages=[StageSpec.from_dict(s) for s in spec["stages"]],
                description=spec.get("description", ""),
                actor=ActorKind.HUMAN,
            )
            run = orch.confirm_and_run(
                planned.experiment.experiment_id,
                expected_version=planned.experiment.resource_version,
                idempotency_key="idem_explicit_ff",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(run.status, ExperimentStatus.FAILED)
            self.assertEqual(run.summary["error"]["type"], "CacheCleanupError")
            self.assertEqual(len(cleaner.calls), 1)
            # Only baseline_smoke ran; prefix_cold_warm_pair was blocked.
            self.assertEqual(len(router.executed_stages), 1)
            self.assertTrue(any(ev.get("type") == "cache_cleanup_started" for ev in events))
            self.assertTrue(any(ev.get("type") == "cache_cleanup_failed" for ev in events))

    def test_execution_policy_strict_validation_for_cache_cleanup(self) -> None:
        ep = ExecutionPolicy.from_mapping(
            {
                "cache_cleanup_mode": "between_atoms",
                "cache_cleanup_on_failure": "fail_fast",
                "cache_cleanup_verify_metrics": False,
                "cache_cleanup_cooldown_sec": 15,
                "cache_cleanup_timeout_sec": 45.0,
            },
            strict=True,
        )
        d = ep.to_dict()
        self.assertEqual(d["cache_cleanup_mode"], "between_atoms")
        self.assertEqual(d["cache_cleanup_on_failure"], "fail_fast")
        self.assertFalse(d["cache_cleanup_verify_metrics"])
        self.assertEqual(d["cache_cleanup_cooldown_sec"], 15)
        self.assertEqual(d["cache_cleanup_timeout_sec"], 45.0)
        with self.assertRaises(ValueError):
            ExecutionPolicy.from_mapping({"cache_cleanup_mode": "invalid_mode"}, strict=True)


if __name__ == "__main__":
    unittest.main()
