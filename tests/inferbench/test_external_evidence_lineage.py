"""Issue #22 tests: external engine per-request evidence normalization and aggregate/generic downgrade."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping, Sequence

from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.adapters.analysis.report_renderer import ReportRenderer
from inferbench.adapters.loadgen.external.evalscope_adapter import EvalScopeAdapter
from inferbench.adapters.loadgen.external.sglang_bench_adapter import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.toolchain import ExternalToolchain, ToolAvailability, ToolInvocation
from inferbench.adapters.loadgen.external.vllm_bench_adapter import VLLMBenchAdapter
from inferbench.domain.models import GateVerdict, LoadGenEngine, LoadMode, StageSpec
from inferbench.domain.policies import evaluate_safety_gates
from inferbench.ports.analysis import AnalysisReport
from inferbench.ports.runner import CommandResult


class _FakeToolchain(ExternalToolchain):
    def __init__(self) -> None:
        super().__init__(cache_ttl_sec=0.0)

    def availability(self, engine: LoadGenEngine, runner: Any) -> ToolAvailability:
        return ToolAvailability(
            engine=engine,
            available=True,
            version="1.0.0",
            source="bundled",
            executable=("fake",),
            version_matches_pin=True,
            bundle_kind="portable",
        )

    def invocation(self, engine: LoadGenEngine) -> ToolInvocation:
        return ToolInvocation(engine=engine, argv_prefix=("fake",), env={}, source="bundled")


class _ScriptedRunner:
    def __init__(self, writer_fn: Any) -> None:
        self._writer_fn = writer_fn
        self.last_argv: list[str] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 60.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        self.last_argv = list(argv)
        if cwd:
            self._writer_fn(Path(cwd), list(argv))
        return CommandResult(
            argv=tuple(argv),
            returncode=0,
            stdout="",
            stderr="",
        )

    def run_job(
        self,
        argv: Sequence[str],
        *,
        job_id: str,
        timeout_sec: float = 60.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        return self.run(argv, timeout_sec=timeout_sec, cwd=cwd, env=env)


class ExternalEvidenceLineageTest(unittest.TestCase):
    def test_vllm_detailed_arrays_normalize_to_per_request_traces(self) -> None:
        def _write(out_dir: Path, argv: list[str]) -> None:
            self.assertIn("--save-detailed", argv)
            (out_dir / "vllm_bench_result.json").write_text(
                json.dumps(
                    {
                        "completed": 3,
                        "failed": 0,
                        "num_prompts": 3,
                        "duration": 1.2,
                        "median_ttft_ms": 40.0,
                        "p95_ttft_ms": 130000.0,
                        "p95_tpot_ms": 18.0,
                        "output_throughput": 120.0,
                        "ttfts": [0.04, 0.05, 125.0],
                        "input_lens": [128, 128, 256],
                        "output_lens": [16, 16, 16],
                        "e2els": [0.35, 0.40, 125.5],
                        "itls": [[0.015, 0.02], [0.018, 0.02], [0.02, 0.025]],
                        "errors": ["", "", ""],
                    }
                ),
                encoding="utf-8",
            )

        adapter = VLLMBenchAdapter(runner=_ScriptedRunner(_write), toolchain=_FakeToolchain())
        spec = StageSpec(
            seq_no=1,
            stage_name="vllm_detailed",
            node_id="n1",
            profile="smoke",
            engine=LoadGenEngine.VLLM_BENCH,
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=3,
            extra_params={"allow_tokenizer_download": True},
        )
        with tempfile.TemporaryDirectory() as td:
            res = adapter.run(spec, work_dir=Path(td), job_id="j-vllm")
        self.assertEqual(len(res.traces), 3)
        self.assertEqual(res.normalized.extra["telemetry_level"], "per_request")
        self.assertEqual(res.normalized.extra["trace_source"], "vllm_bench_detailed")
        self.assertEqual(res.normalized.ttft_gt_120s_count, 1)
        self.assertEqual(res.traces[0].token_count_source, "vllm_bench_detailed")
        self.assertEqual(res.traces[2].ttft_ms, 125000.0)
        gate = evaluate_safety_gates(res.normalized)
        self.assertEqual(gate.verdict, GateVerdict.FAIL)

    def test_evalscope_jsonl_request_log_normalizes_traces(self) -> None:
        def _write(out_dir: Path, _argv: list[str]) -> None:
            (out_dir / "benchmark_summary.json").write_text(
                json.dumps(
                    {
                        "Success Requests": 2,
                        "Failed Requests": 0,
                        "Total Requests": 2,
                        "Test Duration (s)": 0.5,
                        "Output Throughput (tok/s)": 95.0,
                    }
                ),
                encoding="utf-8",
            )
            (out_dir / "benchmark_data.jsonl").write_text(
                "\n".join(
                    [
                        json.dumps({"request_id": "ev_1", "ttft_ms": 25.0, "tpot_ms": 10.0, "latency_ms": 180.0, "prompt_tokens": 64, "completion_tokens": 16}),
                        json.dumps({"request_id": "ev_2", "ttft_ms": 30.0, "tpot_ms": 11.0, "latency_ms": 195.0, "prompt_tokens": 64, "completion_tokens": 16}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )

        adapter = EvalScopeAdapter(runner=_ScriptedRunner(_write), toolchain=_FakeToolchain())
        spec = StageSpec(
            seq_no=1,
            stage_name="ev_traces",
            node_id="n1",
            profile="smoke",
            engine=LoadGenEngine.EVALSCOPE,
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=2,
        )
        with tempfile.TemporaryDirectory() as td:
            res = adapter.run(spec, work_dir=Path(td), job_id="j-ev")
        self.assertEqual(len(res.traces), 2)
        self.assertEqual(res.normalized.extra["telemetry_level"], "per_request")
        self.assertEqual(res.normalized.extra["trace_source"], "evalscope_request_log")
        self.assertEqual(res.normalized.ttft_gt_120s_count, 0)

    def test_aggregate_only_external_engine_marks_unsupported_and_never_fabricates_zero(self) -> None:
        def _write(out_dir: Path, _argv: list[str]) -> None:
            (out_dir / "sglang_bench_result.jsonl").write_text(
                json.dumps(
                    {
                        "completed": 4,
                        "failed": 0,
                        "num_prompts": 4,
                        "duration": 1.0,
                        "median_ttft_ms": 30.0,
                        "p95_ttft_ms": 50.0,
                        "p95_tpot_ms": 15.0,
                        "output_throughput": 210.0,
                    }
                )
                + "\n",
                encoding="utf-8",
            )

        adapter = SGLangBenchAdapter(runner=_ScriptedRunner(_write), toolchain=_FakeToolchain())
        spec = StageSpec(
            seq_no=1,
            stage_name="sg_agg",
            node_id="n1",
            profile="prefix_ratio_matrix",
            engine=LoadGenEngine.SGLANG_BENCH,
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=4,
            extra_params={"allow_tokenizer_download": True},
        )
        with tempfile.TemporaryDirectory() as td:
            res = adapter.run(spec, work_dir=Path(td), job_id="j-sg")

        self.assertEqual(res.traces, ())
        self.assertEqual(res.normalized.extra["telemetry_level"], "aggregate")
        self.assertEqual(res.normalized.extra["semantic_scope"], "generic")
        self.assertIsNone(res.normalized.retracted_delta)
        self.assertIsNone(res.normalized.ttft_gt_120s_count)
        self.assertIsNone(res.normalized.empty_content_count)
        self.assertIsNone(res.normalized.tag_leak_count)
        unsup = res.normalized.extra["unsupported_metrics"]
        self.assertEqual(unsup["tool_call_valid_rate"]["status"], "unsupported")
        self.assertEqual(unsup["ttft_gt_120s_count"]["status"], "unsupported")

        gate = evaluate_safety_gates(res.normalized)
        self.assertEqual(gate.verdict, GateVerdict.WARN)
        self.assertEqual(gate.recommendation, "GENERIC_ONLY")
        check_names = {c.name for c in gate.checks}
        self.assertNotIn("ttft_gt_120s_count", check_names)
        self.assertNotIn("retracted_delta", check_names)

        comp = PerfComparator()
        evaluated = comp.evaluate_run_summary(
            "run_sg_agg",
            {
                "engine": LoadGenEngine.SGLANG_BENCH.value,
                "profile": "prefix_ratio_matrix",
                "load_mode": LoadMode.REMOTE.value,
                "model": "m",
                "concurrency": 2,
                "total_requests": 4,
                "ok_count": 4,
                "error_count": 0,
                "wall_sec": 1.0,
                "ttft_p95_ms": 50.0,
                "tpot_p95_ms": 15.0,
                "agg_output_tps": 210.0,
                "retracted_delta": None,
                "ttft_gt_120s_count": None,
                "semantic_scope": "generic",
                "telemetry_level": "aggregate",
                "unsupported_metrics": unsup,
            },
        )
        self.assertEqual(evaluated["verdict"], "WARN")
        self.assertEqual(evaluated["semantic_scope"], "generic")
        self.assertEqual(evaluated["telemetry_level"], "aggregate")
        self.assertIsNone(evaluated["retracted_delta"])
        self.assertIn("unsupported_metrics", evaluated)

        renderer = ReportRenderer()
        report = AnalysisReport(
            title="Test",
            generated_at="2026-12-22T00:00:00Z",
            bundle_format="v1",
            overall_verdict="WARN",
            perf_comparisons=(evaluated,),
        )
        md = renderer.render_markdown(report)
        html_out = renderer.render_html(report)
        self.assertIn("scope=generic", md)
        self.assertIn("telemetry=aggregate", md)
        self.assertIn("generic", html_out)
        self.assertIn("aggregate", html_out)

    def test_detailed_traces_guard_nan_inf_negative_e2e_and_preserve_unobserved_none(self) -> None:
        def _write(out_dir: Path, _argv: list[str]) -> None:
            (out_dir / "vllm_bench_result.json").write_text(
                json.dumps(
                    {
                        "completed": 2,
                        "failed": 1,
                        "num_prompts": 3,
                        "duration": 1.0,
                        "output_throughput": 50.0,
                        "ttfts": [None, float("nan"), None],
                        "input_lens": [64, 64, 64],
                        "output_lens": [8, 8, 0],
                        "e2els": [-0.5, float("inf"), 0.2],
                        "errors": ["", "", "timeout"],
                    }
                ),
                encoding="utf-8",
            )

        adapter = VLLMBenchAdapter(runner=_ScriptedRunner(_write), toolchain=_FakeToolchain())
        spec = StageSpec(
            seq_no=1,
            stage_name="vllm_nan_guard",
            node_id="n1",
            profile="smoke",
            engine=LoadGenEngine.VLLM_BENCH,
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=3,
            extra_params={"allow_tokenizer_download": True},
        )
        with tempfile.TemporaryDirectory() as td:
            res = adapter.run(spec, work_dir=Path(td), job_id="j-vllm-nan")
        self.assertEqual(len(res.traces), 3)
        self.assertGreaterEqual(res.traces[0].ts_end_ns, res.traces[0].ts_start_ns)
        self.assertIsNone(res.normalized.retracted_delta)
        self.assertIsNone(res.normalized.ttft_gt_120s_count)
        self.assertIn("retracted_delta", res.normalized.extra["unsupported_metrics"])
        self.assertIn("ttft_gt_120s_count", res.normalized.extra["unsupported_metrics"])

    def test_mixed_stage_aggregation_and_report_rendering_do_not_fabricate_zero(self) -> None:
        comp = PerfComparator()
        evaluated = comp.evaluate_run_summary(
            "run_mixed",
            {
                "stages": [
                    {
                        "metrics": {
                            "engine": LoadGenEngine.HTTPX.value,
                            "profile": "smoke",
                            "load_mode": LoadMode.REMOTE.value,
                            "model": "m",
                            "concurrency": 2,
                            "total_requests": 4,
                            "ok_count": 4,
                            "error_count": 0,
                            "wall_sec": 1.0,
                            "ttft_p95_ms": 40.0,
                            "tpot_p95_ms": 12.0,
                            "agg_output_tps": 100.0,
                            "retracted_delta": 0,
                            "ttft_gt_120s_count": 0,
                            "extra": {
                                "semantic_scope": "workload_faithful",
                                "telemetry_level": "per_request",
                            },
                        }
                    },
                    {
                        "metrics": {
                            "engine": LoadGenEngine.SGLANG_BENCH.value,
                            "profile": "smoke",
                            "load_mode": LoadMode.REMOTE.value,
                            "model": "m",
                            "concurrency": 2,
                            "total_requests": 4,
                            "ok_count": 4,
                            "error_count": 0,
                            "wall_sec": 1.0,
                            "ttft_p95_ms": 50.0,
                            "tpot_p95_ms": 15.0,
                            "agg_output_tps": 110.0,
                            "retracted_delta": None,
                            "ttft_gt_120s_count": None,
                            "extra": {
                                "semantic_scope": "generic",
                                "telemetry_level": "aggregate",
                                "unsupported_metrics": {
                                    "retracted_delta": {"status": "unsupported", "reason": "not observed"},
                                },
                            },
                        }
                    },
                ]
            },
        )
        self.assertEqual(evaluated["telemetry_level"], "mixed")
        self.assertEqual(evaluated["semantic_scope"], "generic")
        self.assertIsNone(evaluated["retracted_delta"])
        self.assertIn("retracted_delta", evaluated["unsupported_metrics"])

        renderer = ReportRenderer()
        report = AnalysisReport(
            title="Mixed Test",
            generated_at="2026-12-22T00:00:00Z",
            bundle_format="v1",
            overall_verdict="WARN",
            perf_comparisons=(evaluated,),
        )
        md = renderer.render_markdown(report)
        html_out = renderer.render_html(report)
        self.assertIn("Unsupported=", md)
        self.assertNotIn("Atomic Insights: Unsupported=", md)
        self.assertIn("generic / mixed", html_out)
        self.assertIn("Unsupported (1 metrics)", html_out)


if __name__ == "__main__":
    unittest.main()
