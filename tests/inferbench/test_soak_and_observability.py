"""Tests for v1.3 extended atomic profiles, 24h soak resilience, live observer, and telemetry API."""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from inferbench.adapters.loadgen.external.base import normalize_base_url
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.resilience import (
    BoundedReservoir,
    CircuitBreaker,
    PoissonPacer,
    RollingSoakTracker,
    StreamingTraceWriter,
    is_retryable_failure,
)
from inferbench.application.atom_catalog import (
    ATOM_CATALOG,
    SCENARIO_RECIPES,
    compose_experiment_spec,
)
from inferbench.application.live_observer import LiveRunTracker
from inferbench.domain.models import (
    LoadGenEngine,
    LoadMode,
    RequestTraceRecord,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService


class _MockSSEServer:
    """Tiny local OpenAI-compatible SSE server supporting flaky retries & JSON responses."""

    def __init__(self, *, fail_first_n: int = 0, always_503: bool = False, json_mode: bool = False) -> None:
        self.fail_first_n = fail_first_n
        self.always_503 = always_503
        self.json_mode = json_mode
        self.calls = 0
        self.lock = threading.Lock()
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                _ = self.rfile.read(length)
                with parent.lock:
                    parent.calls += 1
                    idx = parent.calls
                if parent.always_503 or idx <= parent.fail_first_n:
                    self.send_response(503)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":"busy"}')
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if parent.json_mode:
                    payload = json.dumps(
                        {
                            "summary": "HBM healthy",
                            "severity": "low",
                            "findings": [{"id": "F1", "component": "kv", "risk": "none"}],
                            "actions": ["keep monitoring"],
                        }
                    )
                    chunks = [payload]
                else:
                    chunks = ["hello ", "world"]
                for ch in chunks:
                    body = json.dumps({"choices": [{"delta": {"content": ch}}]})
                    self.wfile.write(f"data: {body}\n\n".encode("utf-8"))
                self.wfile.write(b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n')
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

        self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self._srv.server_address[1]
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._srv.shutdown()
        self._srv.server_close()


class TestExtendedAtomsAndComposition(unittest.TestCase):
    def test_new_profiles_build_requests(self) -> None:
        new_profiles = (
            "reasoning_cot_asymmetric",
            "kv_cache_eviction_thrash",
            "rag_shared_knowledge_qa",
            "poisson_burst_arrival",
            "structured_json_constrained",
            "soak_endurance",
        )
        for prof in new_profiles:
            self.assertIn(prof, BUILTIN_PROFILES)
            spec = StageSpec(
                seq_no=1,
                stage_name=f"01_{prof}",
                node_id="n1",
                profile=prof,
                model="test-m",
                concurrency=4,
                num_requests=8,
                prompt_tokens=1024,
                max_tokens=128,
                target_urls=("http://127.0.0.1:8000",),
            )
            reqs = BUILTIN_PROFILES[prof](spec)
            self.assertGreaterEqual(len(reqs), 8, prof)
            self.assertTrue(all(r.req_id and r.payload for r in reqs), prof)
            if prof == "structured_json_constrained":
                self.assertEqual(reqs[0].payload.get("chat_template_kwargs"), {"enable_thinking": False})

    def test_compose_intensity_policy_and_24h_soak_defaults(self) -> None:
        self.assertIn("reasoning_model_eval", SCENARIO_RECIPES)
        self.assertIn("soak_24h_unattended", SCENARIO_RECIPES)
        self.assertIn("soak_endurance_stability", ATOM_CATALOG)

        heavy = compose_experiment_spec(
            node_id="n1",
            atom_ids=["baseline_smoke"],
            intensity="heavy",
            execution_policy={"failure_policy": "continue_on_failure", "max_stage_retries": 3, "hbm_abort_pct": 93},
        )
        st = heavy["stages"][0]
        self.assertEqual(st["concurrency"], 4)
        self.assertEqual(st["num_requests"], 8)
        self.assertEqual(st["extra_params"]["execution_policy"]["failure_policy"], "continue_on_failure")
        self.assertEqual(st["extra_params"]["hbm_abort_pct"], 93.0)

        heavy_ladder = compose_experiment_spec(
            node_id="n1",
            atom_ids=["spec_decode_code_edit", "goodput_concurrency_sweep"],
            engine="httpx",
            intensity="heavy",
        )
        self.assertEqual(
            [(s["stage_name"], s["concurrency"]) for s in heavy_ladder["stages"]],
            [
                ("01_spec_c2", 2),
                ("02_spec_c16", 16),
                ("03_spec_c32", 32),
                ("04_goodput_c8", 8),
                ("05_goodput_c24", 24),
                ("06_goodput_c48", 48),
            ],
        )

        overridden = compose_experiment_spec(
            node_id="n1",
            atom_ids=["spec_decode_code_edit"],
            engine="httpx",
            overrides={"spec_decode_code_edit": {"concurrency": 7}},
        )
        self.assertEqual(
            [(s["stage_name"], s["concurrency"]) for s in overridden["stages"]],
            [("01_spec_c7", 7), ("02_spec_c7", 7), ("03_spec_c7", 7)],
        )

        soak_spec = compose_experiment_spec(node_id="n1", recipe_id="soak_24h_unattended")
        soak_stage = next(s for s in soak_spec["stages"] if s["profile"] == "soak_endurance")
        self.assertEqual(soak_stage["extra_params"]["duration_sec"], 86400)
        self.assertEqual(soak_stage["extra_params"]["window_sec"], 300)
        self.assertEqual(soak_stage["estimated_duration_sec"], 86400)
        self.assertEqual(soak_spec["metadata"]["execution_policy"]["failure_policy"], "continue_on_failure")

        custom_dur = compose_experiment_spec(
            node_id="n1",
            recipe_id="soak_24h_unattended",
            overrides={"soak_endurance_stability": {"extra_params": {"duration_sec": 300}}},
        )
        cs = next(s for s in custom_dur["stages"] if s["profile"] == "soak_endurance")
        self.assertEqual(cs["extra_params"]["duration_sec"], 300)
        self.assertEqual(cs["estimated_duration_sec"], 300)

    def test_kv_eviction_pool_count_expansion_and_per_session_coding_prefixes(self) -> None:
        evict_spec = StageSpec(
            seq_no=1,
            stage_name="01_kv_eviction_20",
            node_id="n1",
            profile="kv_cache_eviction_thrash",
            model="deepseek-v4-flash",
            concurrency=20,
            num_requests=40,
            prompt_tokens=2048,
            max_tokens=128,
            target_urls=("http://127.0.0.1:8000", "http://127.0.0.1:8001"),
            extra_params={"pool_count": 20, "shared_prefix_ratio": 0.90},
        )
        evict_reqs = BUILTIN_PROFILES["kv_cache_eviction_thrash"](evict_spec)
        self.assertEqual(len(evict_reqs), 40)
        self.assertEqual(len({r.template_id for r in evict_reqs}), 20)
        self.assertEqual(sum(1 for r in evict_reqs if r.is_cold), 20)
        # Same pool across turns keeps identical user_id, worker_url, and long shared prefix.
        pool0 = [r for r in evict_reqs if r.template_id == "kv_pool_0"]
        pool1 = [r for r in evict_reqs if r.template_id == "kv_pool_1"]
        self.assertEqual(len(pool0), 2)
        self.assertEqual(pool0[0].user_id, "kve_pool_00")
        self.assertEqual(pool0[1].user_id, "kve_pool_00")
        self.assertEqual(pool0[0].worker_url, pool0[1].worker_url)
        c0_a = pool0[0].payload["messages"][0]["content"]
        c0_b = pool0[1].payload["messages"][0]["content"]
        c1_a = pool1[0].payload["messages"][0]["content"]
        self.assertEqual(c0_a[:6000], c0_b[:6000])
        self.assertNotEqual(c0_a[:256], c1_a[:256])

        # pool_count clamps cleanly at 64.
        clamped_spec = StageSpec(
            seq_no=1,
            stage_name="01_kv_eviction_clamp",
            node_id="n1",
            profile="kv_cache_eviction_thrash",
            model="deepseek-v4-flash",
            concurrency=16,
            num_requests=80,
            prompt_tokens=512,
            max_tokens=64,
            target_urls=("http://127.0.0.1:8000",),
            extra_params={"pool_count": 128},
        )
        clamped_reqs = BUILTIN_PROFILES["kv_cache_eviction_thrash"](clamped_spec)
        self.assertEqual(len({r.template_id for r in clamped_reqs}), 64)

        # coding_long_horizon per_session mode: shared system prefix + per-session unique long prefix.
        coding_spec = StageSpec(
            seq_no=2,
            stage_name="02_coding_per_session",
            node_id="n1",
            profile="coding_long_horizon",
            model="deepseek-v4-flash",
            concurrency=8,
            num_requests=24,
            prompt_tokens=4096,
            max_tokens=128,
            target_urls=("http://127.0.0.1:8000",),
            extra_params={
                "turns_per_user": 3,
                "session_prefix_mode": "per_session",
                "shared_prefix_ratio": 0.90,
                "shared_system_tokens": 256,
            },
        )
        coding_reqs = BUILTIN_PROFILES["coding_long_horizon"](coding_spec)
        self.assertEqual(len(coding_reqs), 24)
        self.assertTrue(all(r.template_id == "coding_long_horizon_per_session" for r in coding_reqs))
        s0 = [r for r in coding_reqs if r.user_id == "coding_session_000"]
        s1 = [r for r in coding_reqs if r.user_id == "coding_session_001"]
        self.assertEqual(len(s0), 3)
        s0_t0 = s0[0].payload["messages"][0]["content"]
        s0_t1 = s0[1].payload["messages"][0]["content"]
        s1_t0 = s1[0].payload["messages"][0]["content"]
        # Shared system prefix (256 tokens ~= 1024 chars) matches across sessions,
        # while the per-session root immediately following diverges across sessions.
        self.assertEqual(s0_t0[:1000], s1_t0[:1000])
        self.assertNotEqual(s0_t0[1024:1400], s1_t0[1024:1400])
        # Same session across turns shares its full ~90% prefix (~14700 chars).
        self.assertEqual(s0_t0[:14000], s0_t1[:14000])

        # Verify compose_experiment_spec forwards extra_params overrides cleanly.
        composed = compose_experiment_spec(
            node_id="n1",
            atom_ids=["kv_cache_eviction_thrash", "coding_multiturn_session"],
            overrides={
                "kv_cache_eviction_thrash": {
                    "concurrency": 16,
                    "num_requests": 32,
                    "extra_params": {"pool_count": 16, "shared_prefix_ratio": 0.9},
                },
                "coding_multiturn_session": {
                    "concurrency": 8,
                    "num_requests": 24,
                    "extra_params": {
                        "session_prefix_mode": "per_session",
                        "shared_prefix_ratio": 0.9,
                        "shared_system_tokens": 4096,
                        "turns_per_user": 3,
                    },
                },
            },
        )
        kv_stage = composed["stages"][0]
        cm_stage = composed["stages"][1]
        self.assertEqual(kv_stage["extra_params"]["pool_count"], 16)
        self.assertEqual(kv_stage["extra_params"]["shared_prefix_ratio"], 0.9)
        self.assertEqual(cm_stage["extra_params"]["session_prefix_mode"], "per_session")
        self.assertEqual(cm_stage["extra_params"]["shared_system_tokens"], 4096)
        self.assertEqual(cm_stage["extra_params"]["turns_per_user"], 3)


class TestResiliencePrimitives(unittest.TestCase):
    def test_retry_classifier_and_circuit_breaker(self) -> None:
        self.assertTrue(is_retryable_failure(503, "HTTP_503"))
        self.assertTrue(is_retryable_failure(0, "ReadTimeout"))
        self.assertFalse(is_retryable_failure(400, "HTTP_400"))
        self.assertFalse(is_retryable_failure(0, "ABORTED"))

        cb = CircuitBreaker(threshold=3)
        self.assertFalse(cb.record_failure())
        cb.record_success()
        self.assertEqual(cb.consecutive_failures, 0)
        self.assertFalse(cb.record_failure())
        self.assertFalse(cb.record_failure())
        self.assertTrue(cb.record_failure())
        self.assertTrue(cb.tripped)

    def test_reservoir_pacer_soak_tracker_and_writer(self) -> None:
        res = BoundedReservoir(capacity=50)
        for i in range(500):
            res.add(float(i))
        self.assertEqual(res.count, 500)
        self.assertEqual(len(res.values), 50)
        self.assertIsNotNone(res.pct(95.0))

        pacer = PoissonPacer(10.0, seed=7, burst_multiplier=3.0, burst_every=5)
        self.assertGreaterEqual(pacer.reserve_delay(), 0.0)

        tracker = RollingSoakTracker(window_sec=10.0)
        for i in range(4):
            tr = RequestTraceRecord(
                req_id=f"r{i}", ts_start_ns=0, ts_end_ns=0, template_id="t",
                prompt_sha256="x", prompt_tokens=10, completion_tokens=5,
                ttft_ms=100.0, tpot_ms=10.0, http_status=200,
            )
            tracker.record(tr)
        wins, summary = tracker.finalize()
        self.assertEqual(len(wins), 1)
        self.assertEqual(summary["stability_verdict"], "STABLE")

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "traces.jsonl.gz"
            w = StreamingTraceWriter(p, flush_every=10, max_in_memory=50)
            for i in range(60):
                w.append(
                    RequestTraceRecord(
                        req_id=f"s{i}", ts_start_ns=0, ts_end_ns=0, template_id="t",
                        prompt_sha256="x", prompt_tokens=1, completion_tokens=1, http_status=200,
                    )
                )
            retained, dropped = w.close()
            self.assertEqual(len(retained), 50)
            self.assertEqual(dropped, 10)
            self.assertTrue(p.is_file())

    def test_url_normalization(self) -> None:
        self.assertEqual(normalize_base_url("http://10.0.0.1:8000/v1/chat/completions"), "http://10.0.0.1:8000")
        self.assertEqual(normalize_base_url("http://10.0.0.1:8000/v1"), "http://10.0.0.1:8000")
        self.assertEqual(
            normalize_base_url("http://10.0.0.1:8000", include_chat_path=True),
            "http://10.0.0.1:8000/v1/chat/completions",
        )


class TestLoadGenAndObservabilityIntegration(unittest.TestCase):
    def test_httpx_transient_retry_recovers_from_503(self) -> None:
        srv = _MockSSEServer(fail_first_n=1)
        try:
            eng = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            spec = StageSpec(
                seq_no=1, stage_name="01_smoke", node_id="n1", profile="smoke",
                model="m", concurrency=1, num_requests=1, prompt_tokens=16, max_tokens=16,
                target_urls=(srv.url,),
                extra_params={"transient_retry_max": 2, "read_timeout_sec": 10.0},
            )
            with tempfile.TemporaryDirectory() as td:
                res = eng.run(spec, work_dir=Path(td), job_id="j_retry")
            self.assertEqual(res.normalized.ok_count, 1)
            self.assertEqual(res.normalized.error_count, 0)
            self.assertGreaterEqual(srv.calls, 2)
        finally:
            srv.close()

    def test_httpx_circuit_breaker_trips(self) -> None:
        srv = _MockSSEServer(always_503=True)
        try:
            eng = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            spec = StageSpec(
                seq_no=1, stage_name="01_smoke", node_id="n1", profile="smoke",
                model="m", concurrency=1, num_requests=10, prompt_tokens=16, max_tokens=16,
                target_urls=(srv.url,),
                extra_params={"transient_retry_max": 0, "circuit_breaker_threshold": 2},
            )
            with tempfile.TemporaryDirectory() as td:
                res = eng.run(spec, work_dir=Path(td), job_id="j_cb")
            self.assertTrue(res.normalized.extra.get("circuit_breaker_tripped"))
            self.assertLessEqual(srv.calls, 3)
        finally:
            srv.close()

    def test_structured_json_schema_validation(self) -> None:
        srv = _MockSSEServer(json_mode=True)
        try:
            eng = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            spec = StageSpec(
                seq_no=1, stage_name="01_json", node_id="n1", profile="structured_json_constrained",
                model="m", concurrency=2, num_requests=2, prompt_tokens=64, max_tokens=64,
                target_urls=(srv.url,),
            )
            with tempfile.TemporaryDirectory() as td:
                res = eng.run(spec, work_dir=Path(td), job_id="j_json")
            sv = res.normalized.extra.get("schema_validation")
            self.assertIsNotNone(sv)
            self.assertEqual(sv["schema_valid_rate"], 1.0)
        finally:
            srv.close()

    def test_live_observer_snapshot_and_telemetry_api(self) -> None:
        tracker = LiveRunTracker(max_runs=4)
        tracker.init_run("run_1", "exp_1", [StageSpec(seq_no=1, stage_name="01_s", node_id="n1", profile="smoke", model="m")])
        tracker.record_telemetry("run_1", {"ts_ns": 1_000_000_000, "hbm_peak_pct": 55.0, "cpu_util_pct": 42.5})
        snap = tracker.snapshot("run_1")
        self.assertIsNotNone(snap)
        self.assertEqual(snap["latest_telemetry"]["hbm_peak_pct"], 55.0)
        self.assertEqual(snap["latest_telemetry"]["cpu_util_pct"], 42.5)
        self.assertNotIn("host_cpu_pct", snap["latest_telemetry"])

        with tempfile.TemporaryDirectory() as td:
            from fastapi.testclient import TestClient

            from inferbench.domain.models import ExperimentStatus, Run

            svc = ControlPlaneService(state_dir=Path(td) / "cp", cluster_token="tok_t")
            svc.register_node({"node_id": "n1", "host_ip": "127.0.0.1", "vendor": "hygon", "arch": "x86_64"})
            planned = svc.compose_experiment({"node_id": "n1", "atom_ids": ["baseline_smoke"], "create_draft": True})
            exp_id = planned["experiment"]["experiment_id"]
            plan_id = planned["plan"]["plan_id"]
            run = Run(
                run_id="run_tel", experiment_id=exp_id, plan_id=plan_id,
                idempotency_key="idem_tel", load_mode=LoadMode.REMOTE, engine=LoadGenEngine.HTTPX,
                status=ExperimentStatus.COMPLETED, artifact_dir=str(Path(td) / "art"),
            )
            svc.repo.create_run(run)
            svc.telemetry_store.insert_node_samples(
                [
                    (
                        TelemetrySample(
                            ts_ns=(100 + i) * 1_000_000_000,
                            node_id="n1",
                            vendor=Vendor.HYGON,
                            hbm_peak_pct=40.0 + i,
                            host_ram_pct=30.0,
                            cpu_util_pct=25.0 + i,
                        ),
                        {"node_id": "n1", "source_mode": "experiment", "run_id": "run_tel", "seq_no": 1},
                    )
                    for i in range(50)
                ]
            )
            client = TestClient(create_control_fastapi_app(svc))
            r = client.get("/v1/runs/run_tel/telemetry?limit=12", headers={"X-Cluster-Token": "tok_t"})
            self.assertEqual(r.status_code, 200)
            data = r.json()
            self.assertEqual(data["granularity"], "raw")
            self.assertEqual(len(data["samples"]), 12)
            self.assertEqual(data["samples"][0]["hbm_peak_pct"], 40.0)
            self.assertEqual(data["samples"][-1]["hbm_peak_pct"], 89.0)
            self.assertEqual(data["samples"][0]["cpu_util_pct"], 25.0)
            self.assertNotIn("host_cpu_pct", data["samples"][0])
            self.assertIn("progress_series", data)
            self.assertIn("stage_bands", data)
            self.assertIn("annotations", data)


if __name__ == "__main__":
    unittest.main()
