"""Offline unit & integration tests for Reuse-First Atomic Experiments (Design v1.2, Phase 1-3)."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.adapters.loadgen.external.evalscope_adapter import EvalScopeAdapter
from inferbench.adapters.loadgen.external.sglang_bench_adapter import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.vllm_bench_adapter import VLLMBenchAdapter
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.application.atom_catalog import (
    ATOM_CATALOG,
    ATOM_CATEGORIES,
    SCENARIO_RECIPES,
    get_atom,
    list_atoms,
    list_recipes,
    resolve_atom_engine,
)
from inferbench.domain.models import (
    ActorKind,
    ExperimentStatus,
    LoadGenEngine,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult


class _FakeTransport:
    def __init__(self, *, healthy: bool = True, hbm_pct: float = 42.0) -> None:
        self.healthy = healthy
        self.hbm_pct = hbm_pct
        self.health_calls = 0
        self.probe_models_calls = 0
        self.preflight_calls = 0
        self.leases: dict[str, str] = {}

    def health(self, node: Any) -> dict[str, Any]:
        self.health_calls += 1
        return {"status": "ok" if self.healthy else "unhealthy", "node_id": node.node_id}

    def probe_models(self, node: Any, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        self.probe_models_calls += 1
        return {"node_id": node.node_id, "ports": list(ports), "models": ["DeepSeek-V4-Flash"]}

    def collect_preflight(self, node: Any) -> bytes:
        self.preflight_calls += 1
        return b"fake-tar-gz-bytes"

    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int = 600) -> dict[str, Any]:
        self.leases[node.node_id] = run_id
        return {"ok": True}

    def renew_lease(self, node: Any, *, run_id: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True}

    def release_lease(self, node: Any, *, run_id: str) -> dict[str, Any]:
        self.leases.pop(node.node_id, None)
        return {"ok": True}

    def collect_metrics(self, node: Any, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(
            ts_ns=1_000_000_000,
            node_id=node.node_id,
            vendor=Vendor.HYGON,
            hbm_peak_pct=self.hbm_pct,
            host_ram_pct=35.0,
            engine_retracted_total=0,
            engine_cache_hit_rate=0.72,
        )

    def start_local_bench(self, node: Any, *, job_id: str, run_id: str, spec: StageSpec) -> dict[str, Any]:
        return {"job_id": job_id, "status": "running"}

    def get_local_bench_status(self, node: Any, *, job_id: str) -> dict[str, Any]:
        return {"job_id": job_id, "status": "completed", "result": {"ok_count": 4, "total_requests": 4}}

    def stop_local_bench(self, node: Any, *, job_id: str) -> dict[str, Any]:
        return {"ok": True}


class _FakeLoadGenRouter:
    def __init__(self, *, available_engines: set[LoadGenEngine] | None = None) -> None:
        self._available = available_engines or {LoadGenEngine.HTTPX}
        self.run_calls: list[StageSpec] = []

    def availability(self, engine_type: LoadGenEngine) -> Any:
        class _Avail:
            def __init__(self, available: bool) -> None:
                self.available = available
                self.detail = "" if available else "not installed"

        return _Avail(engine_type in self._available)

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: Any = None) -> LoadGenExecutionResult:
        self.run_calls.append(spec)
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
                wall_sec=1.5,
                ttft_p50_ms=120.0,
                ttft_p95_ms=220.0,
                tpot_p95_ms=25.0,
                agg_output_tps=480.0,
            ),
            traces=(),
        )

    def stop(self, engine_type: LoadGenEngine, job_id: str) -> bool:
        return True


class AtomicExperimentsTest(unittest.TestCase):
    def test_catalog_completeness_and_recipes(self) -> None:
        self.assertEqual(len(ATOM_CATALOG), 25)
        self.assertEqual(len(SCENARIO_RECIPES), 8)
        self.assertGreaterEqual(len(ATOM_CATEGORIES), 11)
        for atom in ATOM_CATALOG.values():
            self.assertIn(atom.category, ATOM_CATEGORIES)
            self.assertGreaterEqual(len(atom.stage_templates), 1)
            for tmpl in atom.stage_templates:
                if tmpl.profile != "env_probe":
                    self.assertIn(tmpl.profile, BUILTIN_PROFILES, f"Missing profile {tmpl.profile}")
        for recipe in SCENARIO_RECIPES.values():
            self.assertEqual(recipe.atom_ids[0], "env_probe_and_liveness")
            self.assertEqual(recipe.atom_ids[1], "baseline_smoke")
            for aid in recipe.atom_ids:
                self.assertIn(aid, ATOM_CATALOG)
        self.assertEqual(len(list_atoms(category="kv_cache")), 4)
        self.assertEqual(len(list_recipes()), 8)

    def test_reuse_first_engine_auto_resolution(self) -> None:
        smoke = get_atom("baseline_smoke")
        ctx_ladder = get_atom("context_length_ladder")
        prefix_matrix = get_atom("prefix_ratio_matrix")
        env_probe = get_atom("env_probe_and_liveness")

        # When evalscope & sglang_bench are available, auto prefers them ONLY for semantically verified atoms
        self.assertEqual(
            resolve_atom_engine(smoke, requested_engine="auto", available_engines={"evalscope", "httpx"}),
            "evalscope",
        )
        self.assertEqual(
            resolve_atom_engine(ctx_ladder, requested_engine="auto", available_engines={"sglang_bench", "evalscope"}),
            "sglang_bench",
        )
        # Semantic-specialized atoms (such as prefix_ratio_matrix) stay on httpx under auto
        self.assertEqual(
            resolve_atom_engine(prefix_matrix, requested_engine="auto", available_engines={"sglang_bench", "evalscope"}),
            "httpx",
        )
        # When no external engine is available, auto falls back to httpx
        self.assertEqual(
            resolve_atom_engine(smoke, requested_engine="auto", available_engines={"httpx"}),
            "httpx",
        )
        # env_probe auto-routes to httpx; an explicit incompatible engine is rejected on all entry paths
        self.assertEqual(
            resolve_atom_engine(env_probe, requested_engine="auto", available_engines={"evalscope", "httpx"}),
            "httpx",
        )
        with self.assertRaisesRegex(ValueError, "only supports engine='httpx'"):
            resolve_atom_engine(env_probe, requested_engine="evalscope", available_engines={"evalscope"})

    def test_compose_experiment_spec_and_control_service(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_transport = _FakeTransport()
            fake_router = _FakeLoadGenRouter(available_engines={LoadGenEngine.HTTPX, LoadGenEngine.EVALSCOPE})
            svc = ControlPlaneService(
                state_dir=Path(td),
                transport=fake_transport,
                loadgen_router=fake_router,  # type: ignore[arg-type]
            )
            svc.register_node(
                {
                    "node_id": "node-4",
                    "host_ip": "203.0.113.234",
                    "vendor": "hygon",
                    "arch": "x86_64",
                    "card_count": 8,
                    "capabilities": {
                        "arch": "x86_64",
                        "vendor": "hygon",
                        "listening_ports": [8000],
                        "external_runners": ["evalscope"],
                    },
                }
            )
            catalog = svc.list_atom_catalog()
            self.assertEqual(len(catalog["atoms"]), 25)
            self.assertEqual(len(catalog["recipes"]), 8)
            self.assertIn("evalscope", catalog["control_available_engines"])

            # Preview-only compose does not create an experiment in SQLite
            preview = svc.compose_experiment(
                {
                    "node_id": "node-4",
                    "recipe_id": "quick_onboarding_check",
                    "engine": "auto",
                    "create_draft": False,
                }
            )
            self.assertNotIn("experiment", preview)
            self.assertEqual(preview["composed_spec"]["metadata"]["resolved_engines"]["baseline_smoke"], "evalscope")
            self.assertEqual(len(svc.list_experiments()), 0)

            # Real compose creates a DRAFT experiment with auto-resolved engines
            composed = svc.compose_experiment(
                {
                    "node_id": "node-4",
                    "recipe_id": "quick_onboarding_check",
                    "engine": "auto",
                    "create_draft": True,
                },
                actor=ActorKind.DSH_AGENT,
            )
            exp_id = composed["experiment"]["experiment_id"]
            self.assertEqual(composed["experiment"]["status"], "DRAFT")
            self.assertEqual(len(composed["plan"]["stages"]), 3)
            self.assertEqual(composed["plan"]["stages"][0]["profile"], "env_probe")
            self.assertEqual(composed["plan"]["stages"][1]["engine"], "evalscope")

            # Execute autonomously: stage 0 runs env_probe without loadgen, stage 1 & 2 run via router
            run = svc.orchestrator.confirm_and_run(
                exp_id,
                expected_version=1,
                idempotency_key="idem-atomic-001",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)
            self.assertEqual(fake_transport.health_calls, 1)
            self.assertEqual(fake_transport.probe_models_calls, 1)
            self.assertEqual(len(fake_router.run_calls), 2)
            self.assertNotIn("env_probe", [s.profile for s in fake_router.run_calls])

    def test_env_probe_failure_halts_downstream_stages(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            fake_transport = _FakeTransport(healthy=False)
            fake_router = _FakeLoadGenRouter()
            svc = ControlPlaneService(
                state_dir=Path(td),
                transport=fake_transport,
                loadgen_router=fake_router,  # type: ignore[arg-type]
            )
            svc.register_node({"node_id": "node-5", "host_ip": "203.0.113.235"})
            composed = svc.compose_experiment(
                {"node_id": "node-5", "atom_ids": ["env_probe_and_liveness", "baseline_smoke"], "engine": "httpx"}
            )
            run = svc.orchestrator.confirm_and_run(
                composed["experiment"]["experiment_id"],
                expected_version=1,
                idempotency_key="idem-fail-probe",
            )
            self.assertEqual(run.status, ExperimentStatus.FAILED)
            self.assertEqual(len(fake_router.run_calls), 0)

    def test_thin_gap_profiles_payload_generation(self) -> None:
        loopback = "127.0.0.1"
        target = f"http://{loopback}:8000"
        profiles_to_check = [
            ("prefix_cold_warm", {"phase": "cold", "shared_prefix_ratio": 0.85}),
            ("prefix_cold_warm", {"phase": "warm", "shared_prefix_ratio": 0.85}),
            ("prefix_ratio_matrix", {"shared_prefix_ratio": 0.5}),
            ("coding_branching_tree", {"branch_factor": 4}),
            ("spec_decode_code_edit", {}),
            ("prefill_decode_interference", {"bg_prompt_tokens": 512, "burst_prompt_tokens": 4096, "burst_ratio": 0.25}),
            ("tool_call_gate", {}),
            ("heavy_tail_replay", {"tail_prompt_tokens": 40960}),
            ("coding_long_horizon", {"turns_per_user": 4, "tool_pause_ms": 150}),
        ]
        for prof, extra in profiles_to_check:
            spec = StageSpec(
                seq_no=1,
                stage_name=f"test_{prof}",
                node_id="node-4",
                profile=prof,
                target_urls=(target,),
                concurrency=4,
                num_requests=8,
                prompt_tokens=1024,
                max_tokens=128,
                extra_params=extra,
            )
            reqs = BUILTIN_PROFILES[prof](spec)
            self.assertGreaterEqual(len(reqs), 4, f"Profile {prof} generated too few requests")
            if prof == "prefill_decode_interference":
                tids = {r.template_id for r in reqs}
                self.assertEqual(tids, {"bg_decode", "burst_prefill"})
            if prof == "coding_long_horizon":
                self.assertEqual(reqs[0].extra.get("tool_pause_ms"), 150)
            if prof == "tool_call_gate":
                self.assertEqual(reqs[0].payload.get("chat_template_kwargs"), {"enable_thinking": False})

    def test_prefix_warm_stage_warms_cache_before_measurement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                transport=_FakeTransport(),
                loadgen_router=_FakeLoadGenRouter(),  # type: ignore[arg-type]
            )
            svc.register_node({"node_id": "node-warm", "host_ip": "203.0.113.240"})
            composed = svc.compose_experiment(
                {
                    "node_id": "node-warm",
                    "atom_ids": ["prefix_cold_warm_pair"],
                    "engine": "httpx",
                    "create_draft": False,
                }
            )
            stages = composed["composed_spec"]["stages"]
            warm = [s for s in stages if s["extra_params"].get("phase") == "warm"]
            cold = [s for s in stages if s["extra_params"].get("phase") == "cold"]
            self.assertEqual(len(warm), 1)
            self.assertEqual(warm[0]["extra_params"].get("warmup_requests"), 2)
            self.assertEqual(len(cold), 1)
            self.assertIn(cold[0]["extra_params"].get("warmup_requests"), (None, 0))

    def test_external_adapter_passthrough_flags(self) -> None:
        loopback = "127.0.0.1"
        target = f"http://{loopback}:8000"
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            spec = StageSpec(
                seq_no=1,
                stage_name="pass_test",
                node_id="node-4",
                profile="heavy_tail_replay",
                target_urls=(target,),
                concurrency=8,
                num_requests=16,
                prompt_tokens=4096,
                max_tokens=256,
                extra_params={
                    "request_rate": 3.5,
                    "min_tokens": 64,
                    "goodput": "ttft:2000 tpot:50",
                    "allow_tokenizer_download": True,
                },
            )
            ev_cmd = EvalScopeAdapter(runner=None).build_command(spec, out_dir=out_dir)  # type: ignore[arg-type]
            self.assertIn("--rate", ev_cmd)
            self.assertIn("3.5", ev_cmd)
            self.assertIn("--min-tokens", ev_cmd)
            self.assertIn("64", ev_cmd)

            sg_cmd = SGLangBenchAdapter(runner=None).build_command(spec, out_dir=out_dir)  # type: ignore[arg-type]
            self.assertIn("--request-rate", sg_cmd)
            self.assertIn("3.5", sg_cmd)

            vl_cmd = VLLMBenchAdapter(runner=None).build_command(spec, out_dir=out_dir)  # type: ignore[arg-type]
            self.assertIn("--request-rate", vl_cmd)
            self.assertIn("--goodput", vl_cmd)
            self.assertIn("ttft:2000", vl_cmd)
            self.assertIn("tpot:50", vl_cmd)

    def test_perf_comparator_goodput_and_template_split(self) -> None:
        traces = [
            RequestTraceRecord(
                req_id="r1", ts_start_ns=1, ts_end_ns=2, template_id="prefix_cold",
                prompt_sha256="a", prompt_tokens=16384, completion_tokens=64,
                ttft_ms=1600.0, tpot_ms=30.0, itl_ms=28.0, e2e_ms=3500.0,
                cache_hit_tokens=0,
            ),
            RequestTraceRecord(
                req_id="r2", ts_start_ns=1, ts_end_ns=2, template_id="prefix_warm",
                prompt_sha256="b", prompt_tokens=16384, completion_tokens=64,
                ttft_ms=400.0, tpot_ms=28.0, itl_ms=26.0, e2e_ms=2100.0,
                cache_hit_tokens=12288,
            ),
            RequestTraceRecord(
                req_id="r3", ts_start_ns=1, ts_end_ns=2, template_id="bg_decode",
                prompt_sha256="c", prompt_tokens=1024, completion_tokens=64,
                ttft_ms=2500.0, tpot_ms=60.0, itl_ms=75.0, e2e_ms=6300.0,
            ),
        ]
        comp = PerfComparator()
        gp = comp.compute_goodput_metrics(traces, wall_sec=10.0, slo_ttft_ms=2000.0, slo_tpot_ms=50.0)
        self.assertEqual(gp["slo_compliant_count"], 2)
        self.assertAlmostEqual(gp["slo_attainment_rate"], 0.6667, places=4)
        self.assertAlmostEqual(gp["goodput_rps"], 0.2, places=3)

        by_tmpl = comp.aggregate_traces_by_template(traces)
        self.assertIn("bg_decode", by_tmpl)
        self.assertEqual(by_tmpl["bg_decode"]["itl_p95_ms"], 75.0)
        self.assertEqual(by_tmpl["prefix_warm"]["cold_vs_warm_speedup"], 4.0)
        no_evidence = comp.aggregate_traces_by_template(
            [
                {"req_id": "c", "template_id": "prefix_cold", "ttft_ms": 1600.0, "http_status": 200},
                {"req_id": "w", "template_id": "prefix_warm", "ttft_ms": 400.0, "http_status": 200},
            ]
        )
        self.assertNotIn("cold_vs_warm_speedup", no_evidence["prefix_warm"])

    def test_orchestrator_cold_warm_speedup_requires_cache_hit_evidence(self) -> None:
        from inferbench.application.orchestrator import AutonomousRunUseCase

        primary = StageSpec(
            seq_no=1, stage_name="01_prefix_cold", node_id="node-1",
            profile="prefix_cold_warm", concurrency=2, num_requests=4,
        )
        def stage(name: str, ttft: float, cold_count: int, warm_count: int) -> dict[str, Any]:
            metrics: dict[str, Any] = {
                "concurrency": 2, "total_requests": 4, "ok_count": 4, "error_count": 0,
                "wall_sec": 1.0, "ttft_p95_ms": ttft,
                "ttft_cold_p95_ms": ttft if "prefix_cold" in name else None,
                "ttft_warm_p95_ms": ttft if "prefix_warm" in name else None,
                "extra": {"cold_warm_evidence": {
                    "basis": "response_usage_cache_hit_tokens",
                    "cold_count": cold_count, "warm_count": warm_count, "unknown_count": 4 - cold_count - warm_count,
                }},
            }
            return {"stage_name": name, "status": "COMPLETED", "gate_verdict": "PASS", "metrics": metrics}
        without_evidence = AutonomousRunUseCase._build_run_summary(
            aborted=False, overall_ok=True,
            stage_summaries=[stage("01_prefix_cold", 1600.0, 0, 0), stage("02_prefix_warm", 400.0, 0, 0)],
            primary_stage=primary,
        )
        self.assertNotIn("cold_vs_warm_speedup", without_evidence.get("atomic_insights") or {})
        with_evidence = AutonomousRunUseCase._build_run_summary(
            aborted=False, overall_ok=True,
            stage_summaries=[stage("01_prefix_cold", 1600.0, 4, 0), stage("02_prefix_warm", 400.0, 0, 4)],
            primary_stage=primary,
        )
        self.assertEqual(with_evidence["atomic_insights"]["cold_vs_warm_speedup"], 4.0)

    def test_cli_parser_and_tool_contract_sync(self) -> None:
        parser = build_parser()
        args_atoms = parser.parse_args(["atoms", "list", "--category", "kv_cache"])
        self.assertEqual(args_atoms.command, "atoms")
        self.assertEqual(args_atoms.category, "kv_cache")

        args_comp = parser.parse_args(
            ["compose", "--node-id", "node-4", "--recipe", "coding_agent_full_suite", "--engine", "auto"]
        )
        self.assertEqual(args_comp.command, "compose")
        self.assertEqual(args_comp.recipe, "coding_agent_full_suite")

        args_api = parser.parse_args(
            ["api", "compose", "--node-id", "node-4", "--atom", "env_probe_and_liveness", "--preview-only"]
        )
        self.assertEqual(args_api.api_action, "compose")
        self.assertTrue(args_api.preview_only)

        contract_path = Path(__file__).resolve().parents[2] / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json"
        contract = json.loads(contract_path.read_text(encoding="utf-8"))
        tool_names = {t["name"] for t in contract["tools"]}
        self.assertIn("list_atoms", tool_names)
        self.assertIn("compose_experiment", tool_names)

        args_show = parser.parse_args(["atoms", "show", "prefix_cold_warm_pair"])
        self.assertEqual(args_show.atoms_command, "show")
        self.assertEqual(args_show.atom_id, "prefix_cold_warm_pair")

    def test_httpx_aggregate_atomic_metrics_and_tool_call_schema(self) -> None:
        from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen, PlannedRequest

        spec = StageSpec(
            seq_no=1,
            stage_name="tool_and_mixed",
            node_id="node-4",
            profile="tool_call_gate",
            concurrency=2,
            num_requests=3,
            extra_params={"slo_ttft_ms": 1000.0, "slo_tpot_ms": 40.0},
        )
        planned = [
            PlannedRequest(req_id="r1", template_id="bg_decode", worker_url="", payload={}, prompt_tokens_est=512, is_cold=True),
            PlannedRequest(req_id="r2", template_id="burst_prefill", worker_url="", payload={}, prompt_tokens_est=4096, is_cold=False),
            PlannedRequest(req_id="r3", template_id="bg_decode", worker_url="", payload={}, prompt_tokens_est=512, is_cold=False),
        ]
        traces = [
            RequestTraceRecord(
                req_id="r1", ts_start_ns=1_000_000_000, ts_end_ns=6_000_000_000, template_id="bg_decode",
                prompt_sha256="a", prompt_tokens=512, completion_tokens=50,
                ttft_ms=800.0, tpot_ms=25.0, itl_ms=22.0, e2e_ms=2000.0,
                cache_hit_tokens=0,
            ),
            RequestTraceRecord(
                req_id="r2", ts_start_ns=1_000_000_000, ts_end_ns=6_000_000_000, template_id="burst_prefill",
                prompt_sha256="b", prompt_tokens=4096, completion_tokens=50,
                ttft_ms=200.0, tpot_ms=20.0, itl_ms=19.0, e2e_ms=1200.0,
                cache_hit_tokens=3072,
            ),
            RequestTraceRecord(
                req_id="r3", ts_start_ns=1_000_000_000, ts_end_ns=6_000_000_000, template_id="bg_decode",
                prompt_sha256="c", prompt_tokens=512, completion_tokens=50,
                ttft_ms=1500.0, tpot_ms=50.0, itl_ms=65.0, e2e_ms=4000.0,
                cache_hit_tokens=256,
            ),
        ]
        captured = {
            "r1": '{"tool": "read_file", "arguments": {"path": "a.py"}}',
            "r2": '```json\n{"tool": "run_pytest", "arguments": {"verbose": true}}\n```',
            "r3": "not valid json",
        }
        norm = HttpxAsyncLoadGen._aggregate(
            spec=spec,
            traces=traces,
            wall_sec=5.0,
            meta={"transport": "mock"},
            planned=planned,
            captured_responses=captured,
        )
        self.assertEqual(norm.ttft_cold_p95_ms, 800.0)
        self.assertEqual(norm.extra["cold_warm_evidence"]["cold_count"], 1)
        self.assertEqual(norm.extra["cold_warm_evidence"]["warm_count"], 2)
        self.assertGreater(norm.single_stream_tps or 0.0, 20.0)
        self.assertEqual(norm.extra["goodput"]["slo_compliant_count"], 2)
        self.assertAlmostEqual(norm.extra["goodput"]["goodput_rps"], 0.4, places=3)
        self.assertIn("bg_decode", norm.extra["template_breakdown"])
        self.assertIn("burst_prefill", norm.extra["template_breakdown"])
        self.assertEqual(norm.extra["tool_call_validation"]["valid_schema_count"], 2)
        self.assertAlmostEqual(norm.extra["tool_call_validation"]["tool_call_valid_rate"], 0.6667, places=4)

    def test_closed_loop_atomic_insights_in_summary_and_report(self) -> None:
        from inferbench.adapters.analysis.report_renderer import ReportRenderer
        from inferbench.ports.analysis import AnalysisReport

        summary = {
            "overall_verdict": "PASS",
            "ok_count": 12,
            "error_count": 0,
            "wall_sec": 10.0,
            "ttft_p95_ms": 420.0,
            "tpot_p95_ms": 28.0,
            "agg_output_tps": 520.0,
            "atomic_insights": {
                "cold_vs_warm_speedup": 3.85,
                "best_goodput_rps": 4.2,
                "bg_decode_itl_p95_ms": 24.5,
                "tool_call_valid_rate": 0.95,
            },
        }
        evaluated = PerfComparator().evaluate_run_summary("run_atomic_001", summary)
        self.assertEqual(evaluated["atomic_insights"]["cold_vs_warm_speedup"], 3.85)
        report = AnalysisReport(
            title="Atomic Closed Loop",
            generated_at="2026-12-19T19:30:00+00:00",
            bundle_format="inferbench.export.v1",
            perf_comparisons=(evaluated,),
            overall_verdict="PASS",
        )
        md = ReportRenderer().render_markdown(report)
        self.assertIn("Cold/Warm=3.85x", md)
        self.assertIn("Goodput=4.2 rps", md)
        self.assertIn("BG ITL P95=24.5ms", md)
        self.assertIn("ToolCallValid=95.0%", md)


if __name__ == "__main__":
    unittest.main()
