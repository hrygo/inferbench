"""Issue #102 acceptance: context_length_ladder auto fallback without a tokenizer.

The production prerequisite checks landed separately; these regressions pin the
end-user contract: a tokenizer-less auto compose must not pick sglang_bench/vllm_bench
and the resulting four stages must execute on a usable fallback engine, while an
explicit tokenizer-dependent engine request fails early with an actionable message.
"""

from __future__ import annotations

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from inferbench.adapters.loadgen.external.evalscope_adapter import EvalScopeAdapter
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.domain.models import ExperimentStatus, LoadGenEngine, StageSpec
from inferbench.interfaces.control_api.service import ControlPlaneService
from tests.inferbench.test_all_atomic_experiments import _AtomicMockSSE, _AtomicTransport


class _HttpxOnlyRouter(LoadGenRouter):
    """Report only the built-in httpx engine as available, delegating execution to it."""

    def availability(self, engine_type: LoadGenEngine) -> Any:
        available = engine_type == LoadGenEngine.HTTPX
        return SimpleNamespace(
            available=available,
            version="builtin" if available else "",
            source="builtin" if available else "",
            detail="" if available else "runner toolchain is not installed in this test",
        )


def _register_test_node(svc: ControlPlaneService) -> None:
    svc.register_node(
        {
            "node_id": "node-test",
            "hostname": "node-test",
            "host_ip": "127.0.0.1",
            "agent_port": 8810,
            "arch": "x86_64",
            "vendor": "hygon",
            "card_count": 8,
        }
    )


def _httpx_only_service(state_dir: Path, transport: _AtomicTransport) -> ControlPlaneService:
    router = _HttpxOnlyRouter({LoadGenEngine.HTTPX: HttpxAsyncLoadGen(BUILTIN_PROFILES)})
    return ControlPlaneService(
        state_dir=state_dir,
        transport=transport,  # type: ignore[arg-type]
        loadgen_router=router,  # type: ignore[arg-type]
    )


class ContextLengthLadderTokenizerPrerequisiteTest(unittest.TestCase):
    def test_auto_compose_skips_tokenizer_engines_and_executes_all_four_stages(self) -> None:
        server = _AtomicMockSSE()
        try:
            with tempfile.TemporaryDirectory() as td:
                svc = _httpx_only_service(Path(td), _AtomicTransport())
                _register_test_node(svc)
                composed = svc.compose_experiment(
                    {
                        "node_id": "node-test",
                        "atom_ids": ["context_length_ladder"],
                        "engine": "auto",
                        "model": "DeepSeek-V4-Flash",
                        "target_urls": [server.url],
                        "overrides": {"context_length_ladder": {"num_requests": 2, "max_tokens": 16}},
                        "create_draft": True,
                    }
                )

                spec = composed["composed_spec"]
                decision = spec["metadata"]["engine_decisions"]["context_length_ladder"]
                self.assertEqual(decision["engine"], "httpx")
                self.assertIn("sglang_bench:missing tokenizer configuration", decision["reason"])
                self.assertIn("tokenizer_path", decision["reason"])
                self.assertEqual(decision["semantic_scope"], "full")
                self.assertEqual(decision["telemetry_level"], "per_request")

                stages = spec["stages"]
                self.assertEqual(
                    [stage["stage_name"] for stage in stages],
                    ["01_ctx_4k", "02_ctx_16k", "03_ctx_32k", "04_ctx_64k"],
                )
                self.assertEqual(
                    [stage["prompt_tokens"] for stage in stages],
                    [4096, 16384, 32768, 65536],
                )
                self.assertEqual([stage["engine"] for stage in stages], ["httpx"] * 4)
                self.assertTrue(
                    all(stage["extra_params"]["telemetry_level"] == "per_request" for stage in stages)
                )

                experiment = composed["experiment"]
                run = svc.orchestrator.confirm_and_run(
                    experiment["experiment_id"],
                    expected_version=int(experiment["resource_version"]),
                    idempotency_key="issue-102-context-ladder-fallback",
                )
                summary = run.summary or {}
                self.assertEqual(run.status, ExperimentStatus.COMPLETED, summary.get("error"))
                self.assertEqual(len(summary.get("stages") or []), 4)
                for stage in summary.get("stages") or []:
                    metrics = stage.get("metrics") or {}
                    self.assertEqual(stage["status"], "COMPLETED")
                    self.assertEqual(metrics.get("error_count"), 0)
                    self.assertEqual(metrics.get("ok_count"), 2)
                    self.assertIsNotNone(metrics.get("ttft_p95_ms"))

                self.assertGreaterEqual(server.call_count, 8)
                trace_path = (
                    svc.artifacts_dir / experiment["experiment_id"] / run.run_id / "requests.jsonl.gz"
                )
                self.assertTrue(trace_path.is_file(), "httpx fallback must record per-request traces")
                with gzip.open(trace_path, "rt", encoding="utf-8") as fh:
                    traces = [json.loads(line) for line in fh if line.strip()]
                self.assertGreaterEqual(len(traces), 8)
                self.assertTrue(all(trace.get("http_status") == 200 for trace in traces))
        finally:
            server.close()

    def test_auto_compose_falls_back_to_httpx_when_only_tokenizer_engines_are_installed(self) -> None:
        spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["context_length_ladder"],
            engine="auto",
            available_engines={"sglang_bench", "vllm_bench", "httpx"},
        )
        self.assertEqual(spec["metadata"]["resolved_engines"]["context_length_ladder"], "httpx")
        self.assertEqual([stage["engine"] for stage in spec["stages"]], ["httpx"] * 4)
        self.assertEqual(len(spec["stages"]), 4)
        reason = spec["metadata"]["engine_decisions"]["context_length_ladder"]["reason"]
        self.assertIn("sglang_bench:missing tokenizer configuration", reason)
        self.assertIn("vllm_bench:missing tokenizer configuration", reason)
        self.assertIn("evalscope:unavailable", reason)

    def test_auto_selected_evalscope_stages_need_no_tokenizer(self) -> None:
        spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["context_length_ladder"],
            engine="auto",
            available_engines={"sglang_bench", "vllm_bench", "evalscope", "httpx"},
        )
        self.assertEqual(spec["metadata"]["resolved_engines"]["context_length_ladder"], "evalscope")
        adapter = object.__new__(EvalScopeAdapter)
        with tempfile.TemporaryDirectory() as td:
            for stage in spec["stages"]:
                stage_spec = StageSpec.from_dict(stage)
                argv = adapter.build_command(stage_spec, out_dir=Path(td) / stage_spec.stage_name)
                self.assertIn("--prompt", argv)
                self.assertNotIn("--tokenizer-path", argv)
                self.assertNotIn("--dataset", argv)

    def test_explicit_tokenizer_engines_without_tokenizer_are_rejected_before_draft_creation(self) -> None:
        server = _AtomicMockSSE()
        try:
            with tempfile.TemporaryDirectory() as td:
                svc = _httpx_only_service(Path(td), _AtomicTransport())
                _register_test_node(svc)
                for engine in ("sglang_bench", "vllm_bench"):
                    with self.assertRaisesRegex(ValueError, "tokenizer_path") as ctx:
                        svc.compose_experiment(
                            {
                                "node_id": "node-test",
                                "atom_ids": ["context_length_ladder"],
                                "engine": engine,
                                "model": "DeepSeek-V4-Flash",
                                "target_urls": [server.url],
                                "create_draft": True,
                            }
                        )
                    message = str(ctx.exception)
                    self.assertIn(f"Engine '{engine}'", message)
                    self.assertIn("allow_tokenizer_download", message)
                    self.assertIn("engine='httpx'", message)
                self.assertEqual(svc.repo.list_experiments(), [])
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
