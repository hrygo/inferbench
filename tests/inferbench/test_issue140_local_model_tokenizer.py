"""Issue #140 acceptance: path-style models must validate local tokenizer visibility offline."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.application.engine_capabilities import tokenizer_prerequisite_error
from inferbench.domain import LoadGenEngine, LoadMode, StageSpec
from inferbench.ports.runner import CommandResult


class _MockExternalRunner:
    def __init__(self) -> None:
        self.last_argv: tuple[str, ...] = ()
        self.last_env: dict[str, str] = {}
        self.invocations: list[tuple[str, ...]] = []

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
        self.invocations.append(self.last_argv)
        if cwd:
            (Path(cwd) / "sglang_bench_result.json").write_text(
                '{"num_prompts": 2, "completed": 2, "duration": 1.0, "p95_ttft_ms": 120.0}',
                encoding="utf-8",
            )
        return CommandResult(argv=self.last_argv, returncode=0, stdout="ok", stderr="")


def _make_local_model_dir(root: Path, *, with_tokenizer: bool) -> Path:
    model_dir = root / "model-dir"
    model_dir.mkdir(parents=True, exist_ok=True)
    if with_tokenizer:
        (model_dir / "tokenizer_config.json").write_text("{}", encoding="utf-8")
    return model_dir


class LocalModelTokenizerPrerequisiteTest(unittest.TestCase):
    def test_invalid_local_model_path_auto_routes_to_httpx_without_network(self) -> None:
        spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["context_length_ladder"],
            engine="auto",
            model="/nonexistent/models_local/model-dir",
            available_engines={"sglang_bench", "httpx"},
        )
        decision = spec["metadata"]["engine_decisions"]["context_length_ladder"]
        self.assertEqual(decision["engine"], "httpx")
        self.assertIn("sglang_bench:missing tokenizer configuration", decision["reason"])
        self.assertIn("/nonexistent/models_local/model-dir", decision["reason"])
        self.assertIn("tokenizer_path", decision["reason"])
        self.assertIn("engine='httpx'", decision["reason"])
        self.assertEqual([stage["engine"] for stage in spec["stages"]], ["httpx"] * 4)

    def test_local_model_directory_without_tokenizer_files_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            model_dir = _make_local_model_dir(Path(td), with_tokenizer=False)
            error = tokenizer_prerequisite_error(
                "sglang_bench", {}, model=str(model_dir)
            )
            self.assertIsNotNone(error)
            self.assertIn("missing tokenizer configuration", error or "")
            with self.assertRaisesRegex(ValueError, "engine='httpx'") as ctx:
                compose_experiment_spec(
                    node_id="node-1",
                    atom_ids=["context_length_ladder"],
                    engine="sglang_bench",
                    model=str(model_dir),
                    available_engines={"sglang_bench", "httpx"},
                )
            self.assertIn("tokenizer_path", str(ctx.exception))

    def test_valid_local_model_directory_is_preferred_and_passed_as_tokenizer(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            model_dir = _make_local_model_dir(Path(td), with_tokenizer=True)
            spec = compose_experiment_spec(
                node_id="node-1",
                atom_ids=["context_length_ladder"],
                engine="auto",
                model=str(model_dir),
                available_engines={"sglang_bench", "httpx"},
            )
            self.assertEqual(spec["metadata"]["resolved_engines"]["context_length_ladder"], "sglang_bench")

            runner = _MockExternalRunner()
            router = build_default_loadgen_router(runner)
            stage = StageSpec(
                seq_no=1,
                stage_name="local-model-sglang",
                node_id="node-1",
                profile="long_context",
                load_mode=LoadMode.LOCAL_AGENT,
                engine=LoadGenEngine.SGLANG_BENCH,
                model=str(model_dir),
                concurrency=1,
                num_requests=2,
            )
            with tempfile.TemporaryDirectory() as work:
                res = router.run(stage, work_dir=Path(work))
            self.assertEqual(res.normalized.engine, LoadGenEngine.SGLANG_BENCH)
            argv = list(runner.last_argv)
            self.assertIn("--tokenizer", argv)
            self.assertEqual(argv[argv.index("--tokenizer") + 1], str(model_dir.resolve()))
            self.assertEqual(runner.last_env.get("HF_HUB_OFFLINE"), "1")
            self.assertEqual(runner.last_env.get("TRANSFORMERS_OFFLINE"), "1")

    def test_adapter_rejects_invisible_local_model_before_launch(self) -> None:
        runner = _MockExternalRunner()
        router = build_default_loadgen_router(runner)
        for engine in (LoadGenEngine.SGLANG_BENCH, LoadGenEngine.VLLM_BENCH):
            stage = StageSpec(
                seq_no=1,
                stage_name="missing-local-model",
                node_id="node-1",
                profile="long_context",
                load_mode=LoadMode.LOCAL_AGENT,
                engine=engine,
                model="/nonexistent/models_local/model-dir",
                concurrency=1,
                num_requests=1,
            )
            with tempfile.TemporaryDirectory() as work:
                with self.assertRaisesRegex(ValueError, "requires a tokenizer") as ctx:
                    router.run(stage, work_dir=Path(work))
            self.assertIn("tokenizer_path", str(ctx.exception))
            self.assertIn("engine='httpx'", str(ctx.exception))
            self.assertFalse(
                any("--base-url" in cmd for cmd in runner.invocations),
                "tokenizer guard must fail before launching the benchmark process",
            )


if __name__ == "__main__":
    unittest.main()
