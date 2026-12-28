"""WS-1D unit tests: external runner adapters (evalscope, sglang_bench, vllm_bench) normalization."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.domain import LoadGenEngine, LoadMode, StageSpec
from inferbench.ports.runner import CommandResult


class _MockExternalRunner:
    def __init__(
        self,
        json_payload: dict[str, object],
        filename: str = "summary.json",
        *,
        extra_files: dict[str, dict[str, object]] | None = None,
    ) -> None:
        self._payload = json_payload
        self._filename = filename
        self._extra_files = extra_files or {}
        self.last_argv: tuple[str, ...] = ()
        self.last_env: dict[str, str] = {}

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> CommandResult:
        self.last_argv = tuple(argv)
        self.last_env = dict(env or {})
        if cwd:
            for name, payload in self._extra_files.items():
                (Path(cwd) / name).write_text(json.dumps(payload), encoding="utf-8")
            (Path(cwd) / self._filename).write_text(json.dumps(self._payload), encoding="utf-8")
        return CommandResult(argv=self.last_argv, returncode=0, stdout="ok", stderr="")


class TestExternalLoadGenAdapters(unittest.TestCase):
    def test_evalscope_normalization(self) -> None:
        runner = _MockExternalRunner(
            {
                "succeed_requests": 20,
                "failed_requests": 0,
                "ttft_p50_s": 0.45,
                "ttft_p95_s": 1.25,
                "tpot_p95_s": 0.031,
                "output_tokens_per_second": 412.5,
                "prefix_cache_hit_rate": 0.78,
                "total_time_s": 15.2,
            }
        )
        router = build_default_loadgen_router(runner)
        spec = StageSpec(
            seq_no=1,
            stage_name="evalscope_sla",
            node_id="node-4",
            profile="sla_autotune",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.EVALSCOPE,
            concurrency=8,
            num_requests=20,
        )
        with tempfile.TemporaryDirectory() as td:
            res = router.run(spec, work_dir=Path(td))
            self.assertEqual(res.normalized.engine, LoadGenEngine.EVALSCOPE)
            self.assertEqual(res.normalized.ok_count, 20)
            self.assertAlmostEqual(res.normalized.ttft_p95_ms or 0.0, 1250.0)
            self.assertAlmostEqual(res.normalized.tpot_p95_ms or 0.0, 31.0)
            self.assertAlmostEqual(res.normalized.agg_output_tps or 0.0, 412.5)
            self.assertIn("--sla-auto-tune", runner.last_argv)
            self.assertIn("--no-test-connection", runner.last_argv)
            self.assertIn("--prompt", runner.last_argv)
            self.assertNotIn("openqa", runner.last_argv)
            self.assertEqual(runner.last_env.get("HF_HUB_OFFLINE"), "1")

    def test_sglang_and_vllm_normalization(self) -> None:
        for engine, payload in (
            (
                LoadGenEngine.SGLANG_BENCH,
                {
                    "num_prompts": 16,
                    "completed": 16,
                    "duration": 10.5,
                    "median_ttft_ms": 320.0,
                    "p95_ttft_ms": 880.0,
                    "p95_tpot_ms": 28.4,
                    "output_throughput": 510.2,
                },
            ),
            (
                LoadGenEngine.VLLM_BENCH,
                {
                    "num_prompts": 16,
                    "completed": 15,
                    "duration": 12.0,
                    "median_ttft_ms": 400.0,
                    "p95_ttft_ms": 950.0,
                    "p95_tpot_ms": 33.1,
                    "output_throughput": 420.0,
                },
            ),
        ):
            runner = _MockExternalRunner(payload)
            router = build_default_loadgen_router(runner)
            spec = StageSpec(
                seq_no=1,
                stage_name="ext_bench",
                node_id="node-6",
                profile="throughput_sweep",
                engine=engine,
                concurrency=4,
                num_requests=16,
                extra_params={"allow_tokenizer_download": True},
            )
            with tempfile.TemporaryDirectory() as td:
                res = router.run(spec, work_dir=Path(td))
                self.assertEqual(res.normalized.engine, engine)
                self.assertEqual(res.normalized.total_requests, 16)
                self.assertIsNotNone(res.normalized.ttft_p95_ms)
                self.assertGreater(len(res.raw_output_files), 0)
                if engine == LoadGenEngine.SGLANG_BENCH:
                    self.assertIn("random-ids", runner.last_argv)
                    self.assertIn("--ready-check-timeout-sec", runner.last_argv)
                else:
                    self.assertEqual(runner.last_argv[:3], ("vllm", "bench", "serve"))
                    self.assertIn("--dataset-name", runner.last_argv)
                    self.assertIn("--random-input-len", runner.last_argv)
                    self.assertEqual(runner.last_argv.count("vllm"), 1)

    def test_sglang_and_vllm_reject_missing_tokenizer_before_runner_launch(self) -> None:
        for engine in (LoadGenEngine.SGLANG_BENCH, LoadGenEngine.VLLM_BENCH):
            runner = _MockExternalRunner({"completed": 1})
            router = build_default_loadgen_router(runner)
            spec = StageSpec(
                seq_no=1,
                stage_name="need-tokenizer",
                node_id="node-6",
                profile="throughput_sweep",
                engine=engine,
                concurrency=1,
                num_requests=1,
            )
            with tempfile.TemporaryDirectory() as td, self.assertRaisesRegex(ValueError, "requires a tokenizer"):
                router.run(spec, work_dir=Path(td))

    def test_zero_completions_are_not_rewritten_as_success(self) -> None:
        for engine, payload, filename in (
            (
                LoadGenEngine.SGLANG_BENCH,
                {"completed": 0, "duration": 3.0, "output_throughput": 0.0},
                "sglang_bench_result.json",
            ),
            (
                LoadGenEngine.VLLM_BENCH,
                {
                    "num_prompts": 4,
                    "completed": 0,
                    "failed": 4,
                    "duration": 3.0,
                    "output_throughput": 0.0,
                    "p95_e2el_ms": 2500.0,
                },
                "vllm_bench_result.json",
            ),
        ):
            runner = _MockExternalRunner(
                payload,
                filename,
                extra_files={"00_arguments.json": {"model": "wrong-file"}},
            )
            router = build_default_loadgen_router(runner)
            spec = StageSpec(
                seq_no=1,
                stage_name="zero_success",
                node_id="node-6",
                profile="throughput_sweep",
                engine=engine,
                concurrency=2,
                num_requests=4,
                extra_params={"allow_tokenizer_download": True},
            )
            with tempfile.TemporaryDirectory() as td:
                res = router.run(spec, work_dir=Path(td))
            self.assertEqual(res.normalized.ok_count, 0)
            self.assertEqual(res.normalized.total_requests, 4)
            self.assertEqual(res.normalized.error_count, 4)
            if engine == LoadGenEngine.VLLM_BENCH:
                self.assertEqual(res.normalized.e2e_p95_ms, 2500.0)

    def test_external_adapter_tokenizer_and_dataset_guards(self) -> None:
        runner = _MockExternalRunner({"num_prompts": 1, "completed": 1})
        router = build_default_loadgen_router(runner)
        with tempfile.TemporaryDirectory() as td:
            tokenizer_dir = Path(td) / "tokenizer"
            tokenizer_dir.mkdir()
            for engine in (
                LoadGenEngine.EVALSCOPE,
                LoadGenEngine.SGLANG_BENCH,
                LoadGenEngine.VLLM_BENCH,
            ):
                spec = StageSpec(
                    seq_no=1,
                    stage_name="guarded",
                    node_id="node-4",
                    profile="throughput_sweep",
                    engine=engine,
                    concurrency=1,
                    num_requests=1,
                    extra_params={"tokenizer_path": str(tokenizer_dir)},
                )
                with tempfile.TemporaryDirectory() as work:
                    router.run(spec, work_dir=Path(work))
                self.assertIn(str(tokenizer_dir.resolve()), runner.last_argv)

            missing = Path(td) / "missing-tokenizer"
            spec = StageSpec(
                seq_no=1,
                stage_name="missing-tokenizer",
                node_id="node-4",
                profile="throughput_sweep",
                engine=LoadGenEngine.SGLANG_BENCH,
                concurrency=1,
                num_requests=1,
                extra_params={"tokenizer_path": str(missing)},
            )
            with tempfile.TemporaryDirectory() as work:
                with self.assertRaisesRegex(ValueError, "not an existing local directory"):
                    router.run(spec, work_dir=Path(work))

            download = StageSpec(
                seq_no=1,
                stage_name="allowed-download",
                node_id="node-4",
                profile="throughput_sweep",
                engine=LoadGenEngine.SGLANG_BENCH,
                concurrency=1,
                num_requests=1,
                extra_params={
                    "tokenizer_path": "org/model-tokenizer",
                    "allow_tokenizer_download": "true",
                },
            )
            with tempfile.TemporaryDirectory() as work:
                router.run(download, work_dir=Path(work))
            self.assertIn("org/model-tokenizer", runner.last_argv)
            self.assertNotIn("HF_HUB_OFFLINE", runner.last_env)

            evalscope = StageSpec(
                seq_no=1,
                stage_name="remote-dataset",
                node_id="node-4",
                profile="throughput_sweep",
                engine=LoadGenEngine.EVALSCOPE,
                concurrency=1,
                num_requests=1,
                extra_params={"dataset": "openqa"},
            )
            with tempfile.TemporaryDirectory() as work:
                with self.assertRaisesRegex(ValueError, "allow_dataset_download"):
                    router.run(evalscope, work_dir=Path(work))


if __name__ == "__main__":
    unittest.main()
