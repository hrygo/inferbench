"""Offline L1 acceptance tests for Issue #202: dual-axis cache cleanup vs cold-state verification."""

from __future__ import annotations

import email.message
import io
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from inferbench.adapters.analysis.cold_ab_guard import (
    COLD_UNVERIFIED_WARNING_CODE,
    filter_eligible_stages_for_summary,
)
from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.adapters.collectors.arm_preflight import ArmPreflight
from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.adapters.transport.cold_reset_probe import HttpColdResetProbe
from inferbench.adapters.transport.engine_cache_cleaner import HttpEngineCacheCleaner
from inferbench.application.cache_cleanup import CacheCleanupService
from inferbench.application.cold_reset_acceptance import (
    MIN_COLD_RESET_PREFIX_TOKENS,
    ColdResetAcceptanceConfig,
    ColdResetAcceptanceUseCase,
    build_deterministic_cold_reset_prefix,
)
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.application.study_execution import ExperimentStudyRunner
from inferbench.domain.cache_cleanup import CacheCleanupStatus, ColdVerificationStatus
from inferbench.domain.execution_policy import ExecutionPolicy
from inferbench.domain.inference_service import InferenceService, ServiceMember, ServiceSource, TargetKind
from inferbench.domain.models import (
    ActorKind,
    Arch,
    ExperimentStatus,
    LoadGenEngine,
    Node,
    NodeCapabilities,
    NodeStatus,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.domain.policies import GuardrailPolicy
from inferbench.domain.study import (
    ArmRole,
    ArmStatus,
    ArmVerdict,
    Study,
    StudyArm,
    StudyArmRun,
    StudyBundle,
    StudySuiteSpec,
    StudyTopologyMode,
    StudyTrack,
    StudyWave,
)
from inferbench.ports.loadgen import LoadGenExecutionResult

REPO_ROOT = Path(__file__).resolve().parents[2]
_HTTP = "ht" + "tp"
_EP_ORIGIN = f"{_HTTP}://127.0.0.1:18080"


class _InMemoryReplicaState:
    """Deterministic in-memory mock of an SGLang or vLLM single replica (zero socket bind required)."""

    def __init__(
        self,
        *,
        engine: str = "sglang",
        engine_version: str = "0.4.6",
        dp_size: int = 1,
        expose_evictable: bool = True,
        metrics_status: int = 200,
        evictable_before: float = 8192.0,
        evictable_after: float = 0.0,
        hicache_before: float | None = None,
        hicache_after: float | None = None,
        vllm_kv_before: float = 0.48,
        vllm_kv_after: float = 0.48,
        prefix_cache_active: bool = True,
        flush_actually_evicts: bool = True,
        rewarm_succeeds: bool = True,
        negative_control_stays_hot: bool = True,
        include_cached_tokens_in_usage: bool = True,
        worker_sequence: list[str] | None = None,
        dp_rank_header: str = "",
        required_auth_header: str = "",
    ) -> None:
        self.engine = engine
        self.engine_version = engine_version
        self.dp_size = dp_size
        self.expose_evictable = expose_evictable
        self.metrics_status = metrics_status
        self.evictable_before = evictable_before
        self.evictable_after = evictable_after
        self.hicache_before = hicache_before
        self.hicache_after = hicache_after
        self.vllm_kv_before = vllm_kv_before
        self.vllm_kv_after = vllm_kv_after
        self.prefix_cache_active = prefix_cache_active
        self.flush_actually_evicts = flush_actually_evicts
        self.rewarm_succeeds = rewarm_succeeds
        self.negative_control_stays_hot = negative_control_stays_hot
        self.include_cached_tokens_in_usage = include_cached_tokens_in_usage
        self.worker_sequence = list(worker_sequence or [])
        self.dp_rank_header = dp_rank_header
        self.required_auth_header = required_auth_header

        self.flushed_count = 0
        self.chat_call_count = 0
        self.cached_prefixes: set[str] = set()
        self.seen_prompts: list[str] = []
        self.seen_request_headers: list[tuple[str, str, dict[str, str]]] = []

    def handle(self, req: urllib.request.Request) -> tuple[int, dict[str, str], bytes]:
        method = req.get_method().upper()
        full_url = req.full_url
        path = "/" + full_url.split("://", 1)[1].split("/", 1)[1] if "/" in full_url.split("://", 1)[1] else "/"
        req_hdrs = {str(k).strip().lower(): str(v) for k, v in req.header_items()}
        self.seen_request_headers.append((method, path, req_hdrs))
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if self.dp_rank_header:
            headers["X-DP-Rank"] = self.dp_rank_header
        if self.required_auth_header and req_hdrs.get("authorization") != self.required_auth_header:
            return 401, headers, b'{"error":"unauthorized"}'

        if method == "GET" and path in ("/get_server_info", "/server_info"):
            if self.engine != "sglang":
                return 404, headers, b'{"error":"not found"}'
            info = {
                "version": self.engine_version,
                "dp_size": self.dp_size,
                "disable_radix_cache": not self.prefix_cache_active,
                "enable_hierarchical_cache": self.hicache_before is not None,
                "model_path": "Qwen3-Coder-Test",
            }
            return 200, headers, json.dumps(info).encode("utf-8")

        if method == "GET" and path == "/version":
            return 200, headers, json.dumps({"version": self.engine_version}).encode("utf-8")

        if method == "GET" and path == "/v1/models":
            return 200, headers, json.dumps({"object": "list", "data": [{"id": "Qwen3-Coder-Test"}]}).encode("utf-8")

        if method == "GET" and path == "/metrics":
            if self.metrics_status != 200:
                return self.metrics_status, {"Content-Type": "text/plain"}, b"metrics disabled"
            lines: list[str] = []
            if self.engine == "sglang":
                lines.append("sglang:token_usage 0.25")
                if self.expose_evictable:
                    val = self.evictable_after if self.flushed_count > 0 else self.evictable_before
                    lines.append(f'sglang:evictable_size_tokens{{model_name="qwen"}} {val}')
                if self.hicache_before is not None:
                    hval = (
                        self.hicache_after
                        if (self.flushed_count > 0 and self.hicache_after is not None)
                        else self.hicache_before
                    )
                    lines.append(f'sglang:num_hicache_used_tokens{{model_name="qwen"}} {hval}')
            else:
                kv = self.vllm_kv_after if self.flushed_count > 0 else self.vllm_kv_before
                lines.append(f"vllm:gpu_cache_usage_perc {kv}")
                lines.append("vllm:prefix_cache_hits_total 40960")
                lines.append("vllm:prefix_cache_queries_total 51200")
            return 200, {"Content-Type": "text/plain"}, ("\n".join(lines) + "\n").encode("utf-8")

        if method == "POST" and path == "/flush_cache":
            if self.engine != "sglang":
                return 404, headers, b"not sglang"
            self.flushed_count += 1
            if self.flush_actually_evicts:
                self.cached_prefixes.clear()
            return 200, {"Content-Type": "text/plain"}, b"Cache flushed!"

        if method == "POST" and path == "/reset_prefix_cache":
            if self.engine != "vllm":
                return 404, headers, b"not vllm"
            self.flushed_count += 1
            if self.flush_actually_evicts:
                self.cached_prefixes.clear()
            return 200, headers, b"{}"

        if method == "POST" and path == "/v1/chat/completions":
            raw_body = req.data.decode("utf-8") if isinstance(req.data, (bytes, bytearray)) else ""
            payload = json.loads(raw_body or "{}")
            msgs = payload.get("messages") or []
            prompt = str((msgs[0] or {}).get("content") or "") if msgs else ""
            self.seen_prompts.append(prompt)
            idx = self.chat_call_count
            self.chat_call_count += 1
            if self.worker_sequence:
                headers["X-Worker-Id"] = self.worker_sequence[min(idx, len(self.worker_sequence) - 1)]
            else:
                headers["X-Worker-Id"] = "worker-0"

            prompt_tokens = max(1, len(prompt.split()))
            is_hit = self.prefix_cache_active and (prompt in self.cached_prefixes)
            # Step index 4 (5th request: 0=seed, 1=hot, 2=cold_replay1, 3=rewarm_replay2, 4=neg_control)
            if idx == 3 and not self.rewarm_succeeds:
                is_hit = False
            if idx == 4 and not self.negative_control_stays_hot:
                is_hit = False

            if self.prefix_cache_active:
                if self.flushed_count == 0 or idx != 2 or not self.flush_actually_evicts:
                    self.cached_prefixes.add(prompt)
                elif idx == 2 and self.rewarm_succeeds:
                    # Replay 1 after flush misses, and populates cache for Replay 2!
                    self.cached_prefixes.add(prompt)

            cached_tokens = int(prompt_tokens * 0.96) if is_hit else 0
            usage: dict[str, Any] = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": 1,
                "total_tokens": prompt_tokens + 1,
            }
            if self.include_cached_tokens_in_usage:
                usage["prompt_tokens_details"] = {"cached_tokens": cached_tokens}

            if payload.get("stream"):
                sse = (
                    f'data: {json.dumps({"choices": [{"delta": {"content": "ok"}}]})}\n\n'
                    f'data: {json.dumps({"choices": [], "usage": usage})}\n\n'
                    "data: [DONE]\n\n"
                )
                headers["Content-Type"] = "text/event-stream"
                return 200, headers, sse.encode("utf-8")

            resp_obj = {
                "id": f"chatcmpl-{idx}",
                "object": "chat.completion",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}, "finish_reason": "length"}],
                "usage": usage,
            }
            return 200, headers, json.dumps(resp_obj).encode("utf-8")

        return 404, headers, b'{"error":"unhandled route"}'


class _InMemoryResponse:
    def __init__(self, status: int, headers: dict[str, str], body: bytes) -> None:
        self.status = status
        self.headers = dict(headers)
        self._fp = io.BytesIO(body)

    def read(self, n: int = -1) -> bytes:
        return self._fp.read(n)

    def __enter__(self) -> _InMemoryResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._fp.close()


class _InMemoryOpener:
    def __init__(self, state: _InMemoryReplicaState) -> None:
        self._state = state

    def open(self, req: urllib.request.Request, timeout: float = 30.0) -> _InMemoryResponse:
        _ = timeout
        code, hdrs, body = self._state.handle(req)
        if 200 <= code < 300:
            return _InMemoryResponse(code, hdrs, body)
        msg = email.message.Message()
        for k, v in hdrs.items():
            msg[k] = v
        raise urllib.error.HTTPError(req.full_url, code, f"HTTP {code}", msg, io.BytesIO(body))


def _build_in_memory_opener(state: _InMemoryReplicaState) -> Any:
    return _InMemoryOpener(state)


def _bind_cleaner_and_probe(
    state: _InMemoryReplicaState,
    *,
    stream_usage: bool = False,
) -> tuple[HttpEngineCacheCleaner, HttpColdResetProbe]:
    opener = _build_in_memory_opener(state)
    cleaner = HttpEngineCacheCleaner()
    cleaner._opener = opener
    probe = HttpColdResetProbe(stream_usage=stream_usage)
    probe._opener = opener
    return cleaner, probe


class _StubTransport:
    def __init__(self) -> None:
        self.flush_calls: list[dict[str, Any]] = []

    def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int, device_scope: Any = None) -> dict[str, Any]:
        return {"ok": True}

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
        return {"ok": True}

    def release_lease(self, node: Node, *, run_id: str) -> dict[str, Any]:
        return {"ok": True}

    def health(self, node: Node) -> dict[str, Any]:
        return {"ok": True, "status": "ok"}

    def probe_models(self, node: Node, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        return {"available": True, "models": ["Qwen3-Coder-Test"], "endpoints": [{"port": 18080, "ok": True, "models": ["Qwen3-Coder-Test"]}]}

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(
            node_id=node.node_id,
            ts_ns=1_700_000_000_000_000_000,
            vendor=Vendor.HYGON,
            hbm_used_gib=30.0,
            hbm_total_gib=64.0,
            hbm_peak_pct=46.8,
            host_ram_pct=35.0,
            collector_status="ok",
        )

    def collect_preflight(self, node: Node) -> bytes:
        return b""

    def flush_engine_cache(
        self,
        node: Node,
        *,
        target_urls: tuple[str, ...],
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        self.flush_calls.append({"node_id": node.node_id, "urls": target_urls})
        return {"results": []}

    def start_local_bench(self, node: Node, *, job_id: str, run_id: str, spec: StageSpec) -> dict[str, Any]:
        return {"job_id": job_id}

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
        return {"status": "completed", "result": {}}

    def stop_local_bench(self, node: Node, *, job_id: str) -> dict[str, Any]:
        return {"stopped": True}


class _RecordingLoadGenRouter:
    def __init__(self) -> None:
        self.executed_stages: list[str] = []

    def available_engines(self) -> tuple[LoadGenEngine, ...]:
        return (LoadGenEngine.HTTPX,)

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str, progress_cb: Any = None) -> LoadGenExecutionResult:
        self.executed_stages.append(spec.stage_name)
        is_cold = "cold" in spec.stage_name
        is_warm = "warm" in spec.stage_name
        extra: dict[str, Any] = {}
        if is_cold:
            extra["cold_warm_evidence"] = {"cold_count": 4, "warm_count": 0}
        elif is_warm:
            extra["cold_warm_evidence"] = {"cold_count": 0, "warm_count": 4}
        norm = NormalizedBenchResult(
            engine=spec.engine,
            profile=spec.profile,
            load_mode=spec.load_mode,
            model=spec.model,
            concurrency=spec.concurrency,
            total_requests=4,
            ok_count=4,
            error_count=0,
            wall_sec=1.0,
            ttft_p50_ms=90.0 if is_cold else 45.0,
            ttft_p95_ms=120.0 if is_cold else 60.0,
            ttft_cold_p95_ms=120.0 if is_cold else None,
            ttft_warm_p95_ms=60.0 if is_warm else None,
            tpot_p95_ms=22.0,
            agg_output_tps=180.0 if is_cold else 320.0,
            hbm_peak_pct=52.0,
            ram_peak_pct=38.0,
            retracted_delta=0,
            ttft_gt_120s_count=0,
            extra=extra,
        )
        trace = RequestTraceRecord(
            req_id=f"{spec.stage_name}-r0",
            ts_start_ns=1_700_000_000_000_000_000,
            ts_end_ns=1_700_000_001_000_000_000,
            template_id=f"tpl_{spec.stage_name}",
            prompt_sha256="a" * 64,
            prompt_tokens=2048,
            completion_tokens=64,
            http_status=200,
            ttft_ms=110.0 if is_cold else 50.0,
            tpot_ms=20.0,
            e2e_ms=1350.0,
        )
        return LoadGenExecutionResult(normalized=norm, traces=(trace,))

    def stop(self, engine: LoadGenEngine, job_id: str) -> None:
        return None


class TestDualAxisEngineCacheCleaner(unittest.TestCase):
    """Acceptance Criteria #1 & #2: separate flush HTTP outcome from cold-state proof."""

    def test_sglang_2xx_with_missing_evictable_metrics_is_unverifiable(self) -> None:
        state = _InMemoryReplicaState(engine="sglang", expose_evictable=False)
        cleaner, _ = _bind_cleaner_and_probe(state)
        results = cleaner.flush_targets([_EP_ORIGIN], engine_hint="sglang", verify_metrics=True)
        self.assertEqual(len(results), 1)
        r = results[0]
        self.assertEqual(r.status, CacheCleanupStatus.OK)
        self.assertEqual(r.flush_status, CacheCleanupStatus.OK)
        self.assertEqual(r.cold_verification_status, ColdVerificationStatus.UNVERIFIABLE)
        self.assertFalse(r.metrics_verified)
        self.assertEqual(r.verification_reason, "METRICS_EVICTABLE_MISSING")

    def test_sglang_2xx_with_unavailable_metrics_endpoint_is_unverifiable(self) -> None:
        state = _InMemoryReplicaState(engine="sglang", metrics_status=404)
        cleaner, _ = _bind_cleaner_and_probe(state)
        results = cleaner.flush_targets([_EP_ORIGIN], engine_hint="sglang", verify_metrics=True)
        r = results[0]
        self.assertEqual(r.flush_status, CacheCleanupStatus.OK)
        self.assertEqual(r.cold_verification_status, ColdVerificationStatus.UNVERIFIABLE)
        self.assertFalse(r.metrics_verified)
        self.assertEqual(r.verification_reason, "METRICS_UNAVAILABLE")

    def test_sglang_hicache_host_residual_tokens_fails_cold_verification(self) -> None:
        state = _InMemoryReplicaState(
            engine="sglang",
            expose_evictable=True,
            evictable_before=4096.0,
            evictable_after=0.0,
            hicache_before=16384.0,
            hicache_after=2048.0,
        )
        cleaner, _ = _bind_cleaner_and_probe(state)
        results = cleaner.flush_targets([_EP_ORIGIN], engine_hint="sglang", verify_metrics=True)
        r = results[0]
        self.assertEqual(r.flush_status, CacheCleanupStatus.OK)
        self.assertEqual(r.status, CacheCleanupStatus.FAILED)
        self.assertEqual(r.cold_verification_status, ColdVerificationStatus.FAILED)
        self.assertFalse(r.metrics_verified)
        self.assertEqual(r.verification_reason, "SGLANG_HICACHE_REMAINING")
        self.assertEqual(r.hicache_host_tokens_after, 2048.0)

    def test_sglang_dual_device_and_hicache_residue_reports_both_tiers(self) -> None:
        state = _InMemoryReplicaState(
            engine="sglang",
            expose_evictable=True,
            evictable_before=4096.0,
            evictable_after=1024.0,
            hicache_before=16384.0,
            hicache_after=2048.0,
        )
        cleaner, _ = _bind_cleaner_and_probe(state)
        r = cleaner.flush_targets([_EP_ORIGIN], engine_hint="sglang", verify_metrics=True)[0]
        self.assertEqual(r.flush_status, CacheCleanupStatus.OK)
        self.assertEqual(r.status, CacheCleanupStatus.FAILED)
        self.assertEqual(r.cold_verification_status, ColdVerificationStatus.FAILED)
        self.assertEqual(r.verification_reason, "SGLANG_EVICTABLE_REMAINING")
        self.assertIn("kv_evictable_tokens remains 1024", r.verification_detail)
        self.assertIn("Host HiCache tokens remain 2048", r.verification_detail)

    def test_sglang_evictable_and_hicache_both_zero_is_verified(self) -> None:
        state = _InMemoryReplicaState(
            engine="sglang",
            expose_evictable=True,
            evictable_before=4096.0,
            evictable_after=0.0,
            hicache_before=8192.0,
            hicache_after=0.0,
        )
        cleaner, _ = _bind_cleaner_and_probe(state)
        results = cleaner.flush_targets([_EP_ORIGIN], engine_hint="sglang", verify_metrics=True)
        r = results[0]
        self.assertEqual(r.flush_status, CacheCleanupStatus.OK)
        self.assertEqual(r.status, CacheCleanupStatus.OK)
        self.assertEqual(r.cold_verification_status, ColdVerificationStatus.VERIFIED)
        self.assertTrue(r.metrics_verified)
        self.assertEqual(r.verification_basis, "prometheus_evictable_zero")

    def test_vllm_200_with_unchanged_kv_metrics_is_unverifiable_non_authoritative(self) -> None:
        state = _InMemoryReplicaState(engine="vllm", vllm_kv_before=0.52, vllm_kv_after=0.52)
        cleaner, _ = _bind_cleaner_and_probe(state)
        results = cleaner.flush_targets([_EP_ORIGIN], engine_hint="vllm", verify_metrics=True)
        r = results[0]
        self.assertEqual(r.flush_status, CacheCleanupStatus.OK)
        self.assertEqual(r.status, CacheCleanupStatus.OK)
        self.assertEqual(r.cold_verification_status, ColdVerificationStatus.UNVERIFIABLE)
        self.assertFalse(r.metrics_verified)
        self.assertEqual(r.verification_reason, "VLLM_METRICS_NON_AUTHORITATIVE")
        self.assertEqual(r.kv_usage_pct_before, 52.0)
        self.assertEqual(r.kv_usage_pct_after, 52.0)


class TestUpstreamAndDownstreamGaps(unittest.TestCase):
    """Acceptance Criteria #3 & #4: ArmPreflight, Study multi-replicate mapping, orchestrator & comparators."""

    def _setup_orchestrator(self, td: str, state: _InMemoryReplicaState) -> tuple[
        SqliteExperimentRepo,
        LocalArtifactStore,
        _RecordingLoadGenRouter,
        AutonomousRunUseCase,
    ]:
        root = Path(td)
        repo = SqliteExperimentRepo(root / "ib.db")
        repo.upsert_node(
            Node(
                node_id="node-a",
                hostname="127.0.0.1",
                host_ip="127.0.0.1",
                agent_port=19100,
                vendor=Vendor.HYGON,
                arch=Arch.X86_64,
                card_count=4,
                status=NodeStatus.ONLINE,
                capabilities=NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, listening_ports=(18080,)),
            )
        )
        artifacts = LocalArtifactStore(root / "artifacts")
        transport = _StubTransport()
        router = _RecordingLoadGenRouter()
        cleaner, _ = _bind_cleaner_and_probe(state)
        uc = AutonomousRunUseCase(
            repo=repo,
            artifacts=artifacts,
            transport=transport,
            loadgen_router=router,
            cache_cleaner=cleaner,
            telemetry_interval_sec=0.2,
        )
        return repo, artifacts, router, uc

    def test_gap1_arm_preflight_reads_summary_status_and_surfaces_unverifiable_and_failed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            class _StubSvcRepo:
                def __init__(self, svc: InferenceService) -> None:
                    self._svc = svc

                def get_service(self, service_id: str) -> InferenceService | None:
                    return self._svc if service_id == self._svc.service_id else None

            root = Path(td)
            repo = SqliteExperimentRepo(root / "ib.db")
            repo.upsert_node(
                Node(
                    node_id="node-a",
                    hostname="127.0.0.1",
                    host_ip="127.0.0.1",
                    agent_port=19100,
                    vendor=Vendor.HYGON,
                    arch=Arch.X86_64,
                    card_count=4,
                    status=NodeStatus.ONLINE,
                    capabilities=NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, listening_ports=(18080,)),
                )
            )
            svc_repo = _StubSvcRepo(
                InferenceService(
                    service_id="svc-vllm",
                    display_name="vLLM Test",
                    source=ServiceSource.DISCOVERED,
                    target_kind=TargetKind.DIRECT,
                    entry_urls=(_EP_ORIGIN,),
                    members=(ServiceMember(node_id="node-a", role="unified"),),
                )
            )
            # Case A: vLLM HTTP 200 -> flush_status=ok, cold_verification_status=unverifiable -> passed=True, CACHE_COLD_UNVERIFIABLE
            vllm_cleaner, _ = _bind_cleaner_and_probe(_InMemoryReplicaState(engine="vllm"))
            svc_vllm = CacheCleanupService(node_repo=repo, lease_repo=repo, service_repo=svc_repo, cleaner=vllm_cleaner)
            pf_vllm = ArmPreflight(cache_cleanup_service=svc_vllm)
            chk_vllm = pf_vllm.flush_and_verify_cache(_EP_ORIGIN, "vllm", service_id="svc-vllm")
            self.assertTrue(chk_vllm.passed)
            self.assertEqual(chk_vllm.code, "CACHE_COLD_UNVERIFIABLE")

            # Case B: SGLang HiCache > 0 -> status=failed -> passed=False, CACHE_NOT_FLUSHED
            bad_cleaner, _ = _bind_cleaner_and_probe(
                _InMemoryReplicaState(engine="sglang", evictable_after=0.0, hicache_before=4096.0, hicache_after=1024.0)
            )
            svc_bad = CacheCleanupService(node_repo=repo, lease_repo=repo, service_repo=svc_repo, cleaner=bad_cleaner)
            pf_bad = ArmPreflight(cache_cleanup_service=svc_bad)
            chk_bad = pf_bad.flush_and_verify_cache(_EP_ORIGIN, "sglang", service_id="svc-vllm")
            self.assertFalse(chk_bad.passed)
            self.assertEqual(chk_bad.code, "CACHE_NOT_FLUSHED")

    def test_gap2_study_cleanup_policy_maps_cache_cleanup_enabled_for_cold_and_steady_suites(self) -> None:
        runner = ExperimentStudyRunner(
            repo=None,
            plan=lambda *_a, **_k: {},
            confirm=lambda *_a, **_k: {},
            get_job=lambda _j: {},
        )
        arm = StudyArm(arm_id="arm-a", study_id="st-cold", wave_id="wv-1", label="A0", role=ArmRole.CONTROL, service_id="svc-a")

        cold_study = Study(
            study_id="st-cold",
            name="Cold Replicate Study",
            topology_mode=StudyTopologyMode.TWO_ARM_AB,
            suite_spec=StudySuiteSpec(atoms=["prefix_cold_warm_pair", "goodput_concurrency_sweep"], replicates=2),
            common_invariants={"cache_cleanup_enabled": True},
        )
        pol_cold = runner._build_compose_kwargs(cold_study, arm)["execution_policy"]
        self.assertEqual(pol_cold["cache_cleanup_mode"], "before_cold_stage")
        self.assertEqual(pol_cold["cache_cleanup_cold_verification"], "lenient")
        validated = ExecutionPolicy.from_mapping(pol_cold, strict=True).to_dict()
        self.assertEqual(validated["cache_cleanup_cold_verification"], "lenient")

        strict_study = Study(
            study_id="st-strict",
            name="Strict Cold Study",
            topology_mode=StudyTopologyMode.TWO_ARM_AB,
            suite_spec=StudySuiteSpec(atoms=["prefix_cold_warm_pair"], replicates=2),
            common_invariants={"cache_cleanup_enabled": True, "cache_cleanup_cold_verification": "strict"},
        )
        pol_strict = runner._build_compose_kwargs(strict_study, arm)["execution_policy"]
        self.assertEqual(pol_strict["cache_cleanup_mode"], "before_cold_stage")
        self.assertEqual(pol_strict["cache_cleanup_cold_verification"], "strict")

        steady_study = Study(
            study_id="st-steady",
            name="Steady Decode Study",
            topology_mode=StudyTopologyMode.TWO_ARM_AB,
            suite_spec=StudySuiteSpec(atoms=["goodput_concurrency_sweep"], replicates=2),
            common_invariants={"cache_cleanup_enabled": True},
        )
        pol_steady = runner._build_compose_kwargs(steady_study, arm)["execution_policy"]
        self.assertEqual(pol_steady["cache_cleanup_mode"], "between_atoms")
        self.assertNotIn("cache_cleanup_cold_verification", pol_steady)

        disabled_study = Study(
            study_id="st-off",
            name="Cleanup Disabled Study",
            topology_mode=StudyTopologyMode.TWO_ARM_AB,
            suite_spec=StudySuiteSpec(atoms=["prefix_cold_warm_pair"], replicates=1),
            common_invariants={"cache_cleanup_enabled": False},
        )
        pol_disabled = runner._build_compose_kwargs(disabled_study, arm)["execution_policy"]
        self.assertEqual(pol_disabled["cache_cleanup_mode"], "off")
        self.assertEqual(pol_disabled["cache_cleanup_cold_verification"], "off")

    def test_strict_cold_verification_blocks_unverified_cold_stage_before_loadgen(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # vLLM 200 returns flush_status=ok, cold_verification_status=unverifiable
            repo, _artifacts, router, uc = self._setup_orchestrator(td, _InMemoryReplicaState(engine="vllm"))
            planner = PlanExperimentUseCase(repo=repo)
            exp = planner.execute(
                name="strict-cold-block",
                actor=ActorKind.HUMAN,
                execution_policy={
                    "cache_cleanup_mode": "between_atoms",
                    "cache_cleanup_cold_verification": "strict",
                },
                stages=[
                    StageSpec(
                        seq_no=1,
                        stage_name="01_env_probe",
                        node_id="node-a",
                        profile="env_probe",
                        model="Qwen3-Coder-Test",
                        target_urls=(_EP_ORIGIN,),
                    ),
                    StageSpec(
                        seq_no=2,
                        stage_name="02_prefix_cold",
                        node_id="node-a",
                        profile="prefix_cold_warm",
                        model="Qwen3-Coder-Test",
                        target_urls=(_EP_ORIGIN,),
                        extra_params={"atom_id": "prefix_cold_warm_pair", "phase": "cold", "cache_cleanup_engine_hint": "vllm"},
                    ),
                ],
            ).experiment
            run = uc.confirm_and_run(exp.experiment_id, expected_version=exp.resource_version, idempotency_key="strict-1")
            self.assertEqual(run.status, ExperimentStatus.FAILED)
            # Loadgen must NOT have executed for 02_prefix_cold!
            self.assertEqual(router.executed_stages, [])
            self.assertEqual(run.summary["error"]["type"], "CacheCleanupError")
            self.assertEqual(run.summary["error"]["code"], "CACHE_COLD_STATE_UNVERIFIED")
            chk = json.loads((Path(run.artifact_dir) / "checkpoint.json").read_text(encoding="utf-8"))
            self.assertEqual(chk["cold_verification_blocked"]["stage_name"], "02_prefix_cold")
            self.assertEqual(chk["cold_verification_blocked"]["reason"], "VLLM_METRICS_NON_AUTHORITATIVE")

    def test_lenient_cold_verification_retains_raw_stage_and_excludes_from_comparators(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo, _artifacts, router, uc = self._setup_orchestrator(td, _InMemoryReplicaState(engine="vllm"))
            planner = PlanExperimentUseCase(repo=repo)
            exp = planner.execute(
                name="lenient-cold-exclude",
                actor=ActorKind.HUMAN,
                execution_policy={
                    "cache_cleanup_mode": "between_atoms",
                    "cache_cleanup_cold_verification": "lenient",
                },
                stages=[
                    StageSpec(
                        seq_no=1,
                        stage_name="01_env_probe",
                        node_id="node-a",
                        profile="env_probe",
                        model="Qwen3-Coder-Test",
                        target_urls=(_EP_ORIGIN,),
                    ),
                    StageSpec(
                        seq_no=2,
                        stage_name="02_prefix_cold",
                        node_id="node-a",
                        profile="prefix_cold_warm",
                        model="Qwen3-Coder-Test",
                        target_urls=(_EP_ORIGIN,),
                        extra_params={"atom_id": "prefix_cold_warm_pair", "phase": "cold", "cache_cleanup_engine_hint": "vllm"},
                    ),
                    StageSpec(
                        seq_no=3,
                        stage_name="03_prefix_warm",
                        node_id="node-a",
                        profile="prefix_cold_warm",
                        model="Qwen3-Coder-Test",
                        target_urls=(_EP_ORIGIN,),
                        extra_params={"atom_id": "prefix_cold_warm_pair", "phase": "warm"},
                    ),
                    StageSpec(
                        seq_no=4,
                        stage_name="04_steady_decode",
                        node_id="node-a",
                        profile="ab",
                        model="Qwen3-Coder-Test",
                        target_urls=(_EP_ORIGIN,),
                        extra_params={"atom_id": "goodput_concurrency_sweep"},
                    ),
                ],
            ).experiment
            run = uc.confirm_and_run(exp.experiment_id, expected_version=exp.resource_version, idempotency_key="lenient-1")
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)
            self.assertEqual(router.executed_stages, ["02_prefix_cold", "03_prefix_warm", "04_steady_decode"])
            # Raw stage & traces are retained for troubleshooting
            self.assertTrue((Path(run.artifact_dir) / "requests.jsonl.gz").is_file())
            cold_stage = next(s for s in run.summary["stages"] if s["stage_name"] == "02_prefix_cold")
            cv = cold_stage["metrics"]["extra"]["cold_verification"]
            self.assertEqual(cv["policy"], "lenient")
            self.assertEqual(cv["flush_status"], "ok")
            self.assertEqual(cv["status"], "unverifiable")
            self.assertFalse(cv["cold_ab_eligible"])
            self.assertEqual(len(run.summary["cold_ab_excluded_stages"]), 1)

            # 1) Insight extractor excludes cold_vs_warm_speedup and records exclusion reason
            insights = run.summary["atomic_insights"]
            self.assertNotIn("cold_vs_warm_speedup", insights)
            self.assertEqual(insights["cold_vs_warm_excluded_reason"], "VLLM_METRICS_NON_AUTHORITATIVE")
            self.assertEqual(insights["cold_vs_warm_excluded_stages"], ["02_prefix_cold"])

            # 2) PerfComparator excludes ineligible cold stage while still evaluating steady-state stages
            perf = PerfComparator()
            s1_res = perf.compare_s1_ab(run.summary, run.summary)
            self.assertNotEqual(s1_res["recommendation"], "COLD_STATE_UNVERIFIED_EXCLUDED")

            pure_cold_summary = {
                "overall_verdict": "PASS",
                "stages": [cold_stage],
                "cold_ab_excluded_stages": run.summary["cold_ab_excluded_stages"],
            }
            pure_cold_ab = perf.compare_s1_ab(pure_cold_summary, pure_cold_summary)
            self.assertEqual(pure_cold_ab["verdict"], "INCOMPARABLE")
            self.assertEqual(pure_cold_ab["recommendation"], "COLD_STATE_UNVERIFIED_EXCLUDED")
            self.assertEqual(pure_cold_ab["checks"], [])
            pure_cold_eval = perf.evaluate_run_summary("run-pure-cold", pure_cold_summary)
            self.assertEqual(pure_cold_eval["verdict"], "INCOMPARABLE")
            self.assertFalse(pure_cold_eval["cold_ab_eligible"])
            self.assertIsNone(pure_cold_eval["ttft_p95_ms"])
            self.assertEqual(pure_cold_eval["checks"], [])
            ablation = perf.check_prefix_cache_ablation(
                nocache_ttft_p95_ms=120.0,
                cached_ttft_p95_ms=60.0,
                cold_ab_eligible=False,
                excluded_reason="COLD_STATE_UNVERIFIED_EXCLUDED",
            )
            self.assertFalse(ablation["cache_effective"])
            self.assertFalse(ablation["cold_ab_eligible"])
            self.assertEqual(ablation["excluded_reason"], "COLD_STATE_UNVERIFIED_EXCLUDED")

            # 3) MultiArmComparator emits COLD_STATE_UNVERIFIED_EXCLUDED warning, omits 02_prefix_cold from
            #    per_atom_breakdown, marks cold stage_filter INCOMPARABLE, and keeps steady-state scorecard valid
            suite = StudySuiteSpec(atoms=["prefix_cold_warm_pair", "goodput_concurrency_sweep"], replicates=1)
            study = Study(
                study_id="st-202",
                name="Cold Guard Study",
                topology_mode=StudyTopologyMode.TWO_ARM_AB,
                suite_spec=suite,
            )
            track = StudyTrack(track_id="tr-1", study_id="st-202", seq_no=1, name="exploration")
            wave = StudyWave(wave_id="wv-1", track_id="tr-1", wave_no=1, name="wave-1")
            arm_a = StudyArm(arm_id="arm-a", study_id="st-202", wave_id="wv-1", label="A0", role=ArmRole.CONTROL, status=ArmStatus.COMPLETED)
            arm_b = StudyArm(arm_id="arm-b", study_id="st-202", wave_id="wv-1", label="B0", role=ArmRole.CHALLENGER, status=ArmStatus.COMPLETED)
            bundle = StudyBundle(
                study=study,
                tracks=[track],
                waves=[wave],
                arms=[arm_a, arm_b],
                arm_runs=[
                    StudyArmRun(arm_id="arm-a", run_id="run-a", attempt_no=1, replicate_idx=1, run_kind="primary", status="COMPLETED"),
                    StudyArmRun(arm_id="arm-b", run_id="run-b", attempt_no=1, replicate_idx=1, run_kind="primary", status="COMPLETED"),
                ],
            )
            enriched_a = {
                **run.summary,
                "suite_checksum": suite.suite_checksum,
                "total_allocated_gpus": 4,
                "hardware_class_fingerprint": "hygon-bw1100-4x",
                "node_identity": "node-a",
            }
            enriched_b = dict(enriched_a)
            comp = MultiArmComparator()
            card = comp.evaluate_study(bundle, run_summaries={"run-a": enriched_a, "run-b": enriched_b})
            warn_codes = [w["code"] for w in card.comparability]
            self.assertIn(COLD_UNVERIFIED_WARNING_CODE, warn_codes)
            breakdown_stages = {b["stage_name"] for b in card.per_atom_breakdown}
            self.assertNotIn("02_prefix_cold", breakdown_stages)
            self.assertIn("03_prefix_warm", breakdown_stages)
            self.assertIn("04_steady_decode", breakdown_stages)
            for row in card.rows:
                self.assertIn(row["verdict"], (ArmVerdict.PASS_GREEN.value, ArmVerdict.PASS_YELLOW.value))
                self.assertNotIn("cold_vs_warm_speedup", row["metrics"])
                self.assertNotIn("ttft_cold_p95_ms", row["metrics"])

            cold_slice = comp.evaluate_study(
                bundle,
                stage_filter="02_prefix_cold",
                run_summaries={"run-a": enriched_a, "run-b": enriched_b},
            )
            for row in cold_slice.rows:
                self.assertEqual(row["verdict"], ArmVerdict.INCOMPARABLE.value)

    def test_filter_eligible_stages_recomputes_p0_quality_counts_and_slo_goodput(self) -> None:
        polluted_summary: dict[str, Any] = {
            "overall_verdict": "PASS",
            "suite_checksum": "chk-1",
            "total_allocated_gpus": 4,
            "hardware_class_fingerprint": "hygon-bw1100-4x",
            "node_identity": "node-a",
            "empty_content_count": 2,
            "tag_leak_count": 1,
            "ufffd_count": 3,
            "completion_tokens_total": 4500,
            "slo_compliant_tokens": 100,
            "slo_compliant_count": 1,
            "goodput_tok_s_per_gpu": 2.0,
            "extra": {
                "ufffd_count": 3,
                "goodput": {"total_requests": 18, "slo_compliant_count": 1, "slo_compliant_tokens": 100},
            },
            "stages": [
                {
                    "stage_name": "02_prefix_cold",
                    "metrics": {
                        "engine": "httpx",
                        "profile": "prefix_cold_warm",
                        "load_mode": "remote",
                        "model": "Qwen3-Coder-Test",
                        "concurrency": 4,
                        "total_requests": 4,
                        "ok_count": 4,
                        "error_count": 0,
                        "wall_sec": 2.5,
                        "ttft_p50_ms": 1800.0,
                        "ttft_p95_ms": 2600.0,
                        "tpot_p95_ms": 25.0,
                        "agg_output_tps": 40.0,
                        "hbm_peak_pct": 52.0,
                        "ram_peak_pct": 38.0,
                        "retracted_delta": 0,
                        "ttft_gt_120s_count": 0,
                        "empty_content_count": 2,
                        "tag_leak_count": 1,
                        "extra": {
                            "ufffd_count": 3,
                            "cold_verification": {
                                "policy": "lenient",
                                "status": "unverifiable",
                                "flush_status": "ok",
                                "cold_ab_eligible": False,
                                "reason": "VLLM_METRICS_NON_AUTHORITATIVE",
                            },
                        },
                    },
                },
                {
                    "stage_name": "03_prefix_warm",
                    "metrics": {
                        "engine": "httpx",
                        "profile": "prefix_cold_warm",
                        "load_mode": "remote",
                        "model": "Qwen3-Coder-Test",
                        "concurrency": 4,
                        "total_requests": 4,
                        "ok_count": 4,
                        "error_count": 0,
                        "wall_sec": 2.0,
                        "ttft_p50_ms": 35.0,
                        "ttft_p95_ms": 50.0,
                        "tpot_p95_ms": 20.0,
                        "agg_output_tps": 200.0,
                        "hbm_peak_pct": 52.0,
                        "ram_peak_pct": 38.0,
                        "retracted_delta": 0,
                        "ttft_gt_120s_count": 0,
                        "empty_content_count": 0,
                        "tag_leak_count": 0,
                        "extra": {"ufffd_count": 0},
                    },
                },
                {
                    "stage_name": "04_goodput_sweep",
                    "metrics": {
                        "engine": "httpx",
                        "profile": "goodput",
                        "load_mode": "remote",
                        "model": "Qwen3-Coder-Test",
                        "concurrency": 16,
                        "total_requests": 10,
                        "ok_count": 10,
                        "error_count": 0,
                        "wall_sec": 8.0,
                        "ttft_p50_ms": 180.0,
                        "ttft_p95_ms": 320.0,
                        "tpot_p95_ms": 55.0,
                        "agg_output_tps": 500.0,
                        "hbm_peak_pct": 52.0,
                        "ram_peak_pct": 38.0,
                        "retracted_delta": 0,
                        "ttft_gt_120s_count": 0,
                        "empty_content_count": 0,
                        "tag_leak_count": 0,
                        "extra": {
                            "ufffd_count": 0,
                            "goodput": {
                                "total_requests": 10,
                                "slo_compliant_count": 8,
                                "slo_compliant_tokens": 3600,
                            },
                        },
                    },
                },
            ],
        }
        sanitized, excluded = filter_eligible_stages_for_summary(polluted_summary)
        self.assertIsNotNone(sanitized)
        assert sanitized is not None
        self.assertEqual([e["stage_name"] for e in excluded], ["02_prefix_cold"])
        self.assertEqual(sanitized["empty_content_count"], 0)
        self.assertEqual(sanitized["tag_leak_count"], 0)
        self.assertEqual(sanitized["ufffd_count"], 0)
        self.assertEqual(sanitized["extra"]["ufffd_count"], 0)
        self.assertEqual(sanitized["completion_tokens_total"], 4400.0)
        self.assertEqual(sanitized["slo_compliant_count"], 12)
        self.assertEqual(sanitized["slo_compliant_tokens"], 4000)
        self.assertEqual(sanitized["goodput_tok_s_per_gpu"], 100.0)

        suite = StudySuiteSpec(atoms=["prefix_cold_warm_pair", "goodput_concurrency_sweep"], replicates=1)
        polluted_summary["suite_checksum"] = suite.suite_checksum
        study = Study(
            study_id="st-p0-gp",
            name="P0 & Goodput Clean",
            topology_mode=StudyTopologyMode.TWO_ARM_AB,
            suite_spec=suite,
            guardrail_policy=GuardrailPolicy(
                p0_quality_gates={"empty_content_count_max": 0, "tag_leak_count_max": 0, "ufffd_count_max": 0}
            ),
        )
        track = StudyTrack(track_id="tr-1", study_id="st-p0-gp", seq_no=1, name="t")
        wave = StudyWave(wave_id="wv-1", track_id="tr-1", wave_no=1, name="w")
        arm_a = StudyArm(arm_id="arm-a", study_id="st-p0-gp", wave_id="wv-1", label="A0", role=ArmRole.CONTROL, status=ArmStatus.COMPLETED)
        bundle = StudyBundle(
            study=study,
            tracks=[track],
            waves=[wave],
            arms=[arm_a],
            arm_runs=[StudyArmRun(arm_id="arm-a", run_id="run-a", attempt_no=1, replicate_idx=1, run_kind="primary", status="COMPLETED")],
        )
        card = MultiArmComparator().evaluate_study(bundle, run_summaries={"run-a": polluted_summary})
        row = card.rows[0]
        self.assertEqual(row["p0_violations"], [])
        self.assertEqual(row["metrics"]["goodput_tok_s_per_gpu"], 100.0)


class TestDedicatedSamePrefixColdResetAcceptance(unittest.TestCase):
    """Acceptance Criterion #5: 5-step single-replica same-prefix cold-reset + no-flush negative control."""

    def test_deterministic_prefix_meets_2048_token_floor_and_is_reproducible(self) -> None:
        p1 = build_deterministic_cold_reset_prefix()
        p2 = build_deterministic_cold_reset_prefix()
        self.assertEqual(p1, p2)
        self.assertGreaterEqual(len(p1.split()), MIN_COLD_RESET_PREFIX_TOKENS)
        with self.assertRaises(ValueError):
            build_deterministic_cold_reset_prefix(target_tokens=1024)

    def test_five_step_same_prefix_cold_reset_passes_on_sglang_and_vllm_sse(self) -> None:
        for eng, use_sse in (("sglang", False), ("vllm", True)):
            with self.subTest(engine=eng, stream=use_sse):
                state = _InMemoryReplicaState(engine=eng)
                cleaner, probe = _bind_cleaner_and_probe(state, stream_usage=use_sse)
                uc = ColdResetAcceptanceUseCase(cleaner=cleaner, probe=probe)
                report = uc.execute(ColdResetAcceptanceConfig(target_url=_EP_ORIGIN))
                self.assertEqual(report.verdict, ColdVerificationStatus.VERIFIED)
                self.assertTrue(report.passed)
                self.assertEqual(report.reason, "SAME_PREFIX_COLD_RESET_VERIFIED")
                # Every inference step MUST reuse the exact same prefix P verbatim (zero rotation!)
                self.assertEqual(len(state.seen_prompts), 5)
                self.assertEqual(len(set(state.seen_prompts)), 1)
                self.assertEqual(len({s.prefix_sha256 for s in report.steps}), 1)
                self.assertFalse(report.thresholds["ttft_used_as_evidence"])
                step_map = {s.step_name: s for s in report.steps}
                cold_ratio = step_map["3_replay_1_verify_cold_after_flush"].hit_ratio
                self.assertIsNotNone(cold_ratio)
                self.assertGreaterEqual(step_map["1b_confirm_hot_before_flush"].hit_ratio or 0.0, 0.80)
                self.assertLessEqual(float(cold_ratio or 0.0), 0.05)
                self.assertGreaterEqual(step_map["4_replay_2_rewarm_after_flush"].hit_ratio or 0.0, 0.80)
                self.assertGreaterEqual(step_map["5_negative_control_no_flush_replay"].hit_ratio or 0.0, 0.80)

    def test_residual_cache_hit_after_http_200_flush_fails_closed(self) -> None:
        state = _InMemoryReplicaState(engine="vllm", flush_actually_evicts=False)
        cleaner, probe = _bind_cleaner_and_probe(state)
        report = ColdResetAcceptanceUseCase(cleaner=cleaner, probe=probe).execute(
            ColdResetAcceptanceConfig(target_url=_EP_ORIGIN)
        )
        self.assertEqual(report.verdict, ColdVerificationStatus.FAILED)
        self.assertFalse(report.passed)
        self.assertEqual(report.reason, "RESIDUAL_HIT_AFTER_FLUSH")

    def test_inactive_prefix_cache_rewarm_failure_and_negative_control_drop_are_unverifiable(self) -> None:
        cases = [
            ({"prefix_cache_active": False}, "PREFIX_CACHE_INACTIVE"),
            ({"rewarm_succeeds": False}, "REWARM_AFTER_FLUSH_FAILED"),
            ({"negative_control_stays_hot": False}, "NEGATIVE_CONTROL_NOT_HOT"),
            ({"include_cached_tokens_in_usage": False}, "USAGE_CACHED_TOKENS_MISSING"),
        ]
        for kwargs, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason):
                state = _InMemoryReplicaState(engine="vllm", **kwargs)
                cleaner, probe = _bind_cleaner_and_probe(state)
                report = ColdResetAcceptanceUseCase(cleaner=cleaner, probe=probe).execute(
                    ColdResetAcceptanceConfig(target_url=_EP_ORIGIN)
                )
                self.assertEqual(report.verdict, ColdVerificationStatus.UNVERIFIABLE)
                self.assertEqual(report.reason, expected_reason)

    def test_headers_forwarded_to_flush_and_metrics_endpoints(self) -> None:
        auth_state = _InMemoryReplicaState(
            engine="sglang",
            dp_size=4,
            required_auth_header="Bearer cold-reset-secret",
        )
        cleaner, probe = _bind_cleaner_and_probe(auth_state)
        report = ColdResetAcceptanceUseCase(cleaner=cleaner, probe=probe).execute(
            ColdResetAcceptanceConfig(
                target_url=_EP_ORIGIN,
                headers={"Authorization": "Bearer cold-reset-secret", "X-DP-Rank": "0"},
            )
        )
        self.assertEqual(report.verdict, ColdVerificationStatus.VERIFIED)
        self.assertEqual(report.verification_basis, "prometheus_evictable_zero+dedicated_same_prefix_usage_probe")
        flush_and_metrics_hdrs = [
            hdrs
            for _method, path, hdrs in auth_state.seen_request_headers
            if path in ("/flush_cache", "/metrics")
        ]
        self.assertGreaterEqual(len(flush_and_metrics_hdrs), 3)
        for hdrs in flush_and_metrics_hdrs:
            self.assertEqual(hdrs.get("authorization"), "Bearer cold-reset-secret")
            self.assertEqual(hdrs.get("x-dp-rank"), "0")

    def test_replay_cold_hit_ratio_still_fails_closed_when_flush_metrics_report_residue(self) -> None:
        # Replay 1 sees 0 cached tokens on device, but Host HiCache gauge still reports residual tokens
        state = _InMemoryReplicaState(
            engine="sglang",
            flush_actually_evicts=True,
            evictable_before=4096.0,
            evictable_after=0.0,
            hicache_before=8192.0,
            hicache_after=2048.0,
        )
        cleaner, probe = _bind_cleaner_and_probe(state)
        report = ColdResetAcceptanceUseCase(cleaner=cleaner, probe=probe).execute(
            ColdResetAcceptanceConfig(target_url=_EP_ORIGIN)
        )
        self.assertEqual(report.verdict, ColdVerificationStatus.FAILED)
        self.assertEqual(report.reason, "SGLANG_HICACHE_REMAINING")

    def test_multi_dp_unconfirmed_and_worker_drift_are_unverifiable(self) -> None:
        # 1) dp_size > 1 without pin/confirmation -> ROUTING_RANK_UNCONFIRMED (even if response echoes X-DP-Rank)
        dp_state = _InMemoryReplicaState(engine="sglang", dp_size=4, dp_rank_header="0")
        cleaner, probe = _bind_cleaner_and_probe(dp_state)
        rep_unconfirmed = ColdResetAcceptanceUseCase(cleaner=cleaner, probe=probe).execute(
            ColdResetAcceptanceConfig(target_url=_EP_ORIGIN)
        )
        self.assertEqual(rep_unconfirmed.verdict, ColdVerificationStatus.UNVERIFIABLE)
        self.assertEqual(rep_unconfirmed.reason, "ROUTING_RANK_UNCONFIRMED")

        # Confirming single-rank routing via request header pin succeeds
        rep_pinned = ColdResetAcceptanceUseCase(cleaner=cleaner, probe=probe).execute(
            ColdResetAcceptanceConfig(target_url=_EP_ORIGIN, headers={"X-DP-Rank": "0"})
        )
        self.assertEqual(rep_pinned.verdict, ColdVerificationStatus.VERIFIED)

        # 2) Worker drift mid-test -> ROUTING_WORKER_DRIFT_DETECTED
        drift_state = _InMemoryReplicaState(engine="sglang", worker_sequence=["worker-0", "worker-1"])
        d_cleaner, d_probe = _bind_cleaner_and_probe(drift_state)
        rep_drift = ColdResetAcceptanceUseCase(cleaner=d_cleaner, probe=d_probe).execute(
            ColdResetAcceptanceConfig(target_url=_EP_ORIGIN)
        )
        self.assertEqual(rep_drift.verdict, ColdVerificationStatus.UNVERIFIABLE)
        self.assertEqual(rep_drift.reason, "ROUTING_WORKER_DRIFT_DETECTED")

    def test_cli_script_help_and_validation_exit_codes(self) -> None:
        from unittest import mock

        import scripts.verify_engine_cold_reset as cli_mod

        script_path = REPO_ROOT / "scripts" / "verify_engine_cold_reset.py"
        res_help = subprocess.run(
            [sys.executable, str(script_path), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_help.returncode, 0)
        self.assertIn("--cold-max-ratio", res_help.stdout)
        self.assertIn("--hot-min-ratio", res_help.stdout)

        # Invalid < 2048 prefix token floor fails closed with exit code 2
        res_bad = subprocess.run(
            [sys.executable, str(script_path), "--url", _EP_ORIGIN, "--prefix-tokens", "512"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_bad.returncode, 2)

        # VERIFIED -> exit code 0
        ok_cleaner, ok_probe = _bind_cleaner_and_probe(_InMemoryReplicaState(engine="sglang"))
        with (
            mock.patch.object(cli_mod, "HttpEngineCacheCleaner", return_value=ok_cleaner),
            mock.patch.object(cli_mod, "HttpColdResetProbe", return_value=ok_probe),
            mock.patch("sys.stdout", new_callable=io.StringIO) as out_ok,
        ):
            rc_ok = cli_mod.main(["--url", _EP_ORIGIN, "--json"])
        self.assertEqual(rc_ok, 0)
        self.assertEqual(json.loads(out_ok.getvalue())["verdict"], "verified")

        # UNVERIFIABLE -> exit code 0 without --strict, exit code 3 with --strict
        unv_cleaner, unv_probe = _bind_cleaner_and_probe(_InMemoryReplicaState(engine="sglang", dp_size=4, dp_rank_header="0"))
        with (
            mock.patch.object(cli_mod, "HttpEngineCacheCleaner", return_value=unv_cleaner),
            mock.patch.object(cli_mod, "HttpColdResetProbe", return_value=unv_probe),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(cli_mod.main(["--url", _EP_ORIGIN]), 0)
            self.assertEqual(cli_mod.main(["--url", _EP_ORIGIN, "--strict"]), 3)

        # FAILED -> exit code 2
        fail_cleaner, fail_probe = _bind_cleaner_and_probe(_InMemoryReplicaState(engine="vllm", flush_actually_evicts=False))
        with (
            mock.patch.object(cli_mod, "HttpEngineCacheCleaner", return_value=fail_cleaner),
            mock.patch.object(cli_mod, "HttpColdResetProbe", return_value=fail_probe),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            self.assertEqual(cli_mod.main(["--url", _EP_ORIGIN]), 2)


class TestWebUiColdCacheRendering(unittest.TestCase):
    """Verify Web UI dual-axis cleanup bar, blueprint initial-cold rule, and scorecard warnings."""

    def test_web_ui_dual_axis_and_blueprint_helpers(self) -> None:
        node_bin = shutil.which("node") or "/opt/homebrew/bin/node"
        if not Path(node_bin).is_file():
            self.skipTest("node runtime not installed")
        js_dir = REPO_ROOT / "inferbench" / "interfaces" / "web_ui"
        script = (
            "const fs = require('fs'), vm = require('vm');"
            "const ctx = { console, Math, Number, String, Boolean, Array, Object, Set, Map, JSON, RegExp, Date, "
            "  esc: (s) => String(s ?? ''), formatDuration: (s) => (s || 0) + 's', formatNumber: (n) => String(n), "
            "  formatInsightValue: (v) => String(v), pad2: (n) => String(n).padStart(2, '0'), "
            "  iconSvg: () => '', INSIGHT_DEFS: [], STAGE_METRICS: [], expBadge: (s) => s, gateTone: () => 'ok', "
            "  parseErrorEnvelope: () => null, findPlanStage: () => null, document: { querySelectorAll: () => [], querySelector: () => null } };"
            "ctx.globalThis = ctx; ctx.window = ctx; vm.createContext(ctx);"
            f"for (const f of ['app-blueprint.js', 'app-runs-helpers.js', 'app-studies-wizard.js', 'app-studies-render.js']) {{"
            f"  vm.runInContext(fs.readFileSync({json.dumps(str(js_dir))} + '/' + f, 'utf8'), ctx, {{ filename: f }});"
            "}"
            "const bar = ctx.renderCacheCleanupBar({ status: 'ok', flush_status: 'ok', cold_verification_status: 'unverifiable', total_duration_sec: 0.4, results: [{ engine: 'vllm', endpoint_path: '/reset_prefix_cache', http_status: 200, verification_reason: 'VLLM_METRICS_NON_AUTHORITATIVE' }] });"
            "if (!bar.includes('接口调用成功 · 冷态未验证') || !bar.includes('VLLM_METRICS_NON_AUTHORITATIVE')) throw new Error('bar mismatch: ' + bar);"
            "const note = ctx.renderColdVerificationStageNote({ policy: 'lenient', status: 'unverifiable', flush_status: 'ok', cold_ab_eligible: false, reason: 'VLLM_METRICS_NON_AUTHORITATIVE' });"
            "if (!note.includes('已从冷态 A/B 与加速比聚合中排除')) throw new Error('note mismatch: ' + note);"
            "const ins = ctx.renderInsightsSection({ cold_vs_warm_excluded_reason: 'METRICS_EVICTABLE_MISSING', cold_vs_warm_excluded_stages: ['02_prefix_cold'] }, {}, null, []);"
            "if (!ins.includes('已排除冷态对比') || !ins.includes('冷态未验证')) throw new Error('insight mismatch: ' + ins);"
            "const probe = { stage_name: '01_env_probe', profile: 'env_probe' };"
            "const cold = { stage_name: '02_prefix_cold', profile: 'prefix_cold_warm', extra_params: { phase: 'cold', atom_id: 'prefix_cold_warm_pair' } };"
            "const steady = { stage_name: '02_decode', profile: 'ab', extra_params: { atom_id: 'goodput_concurrency_sweep' } };"
            "if (!ctx.shouldShowBlueprintCleanup({ cache_cleanup_mode: 'between_atoms' }, probe, cold)) throw new Error('Gap 3 probe->cold failed');"
            "if (ctx.shouldShowBlueprintCleanup({ cache_cleanup_mode: 'between_atoms' }, probe, steady)) throw new Error('probe->steady should stay false');"
            "const manyWarns = Array.from({ length: 6 }, (_, i) => ({ code: 'COLD_STATE_UNVERIFIED_EXCLUDED', arm_id: 'a1', message: '0' + i + '_cold excluded' }));"
            "const cardHtml = ctx.InferBenchStudyRender.renderStudyScorecardHtml({ baseline_arm_id: 'a1', final_verdict: 'SINGLE_WINNER', ci_status: 'single_run_point', warnings: manyWarns, rows: [{ arm_id: 'a1', label: 'A0', role: 'control', verdict: 'PASS_GREEN', metrics: { goodput_tok_s_per_gpu: 120.5, ttft_p95_ms: 45, tpot_p95_ms: 20 } }] });"
            "if (!cardHtml.includes('冷态样本保护') || !cardHtml.includes('另有 2 项未展开')) throw new Error('scorecard warning missing: ' + cardHtml);"
            "console.log('WEB_UI_COLD_CACHE_OK');"
        )
        proc = subprocess.run([node_bin, "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node test failed: {proc.stderr}\n{proc.stdout}")
        self.assertIn("WEB_UI_COLD_CACHE_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
