"""WS-1D unit tests: external runner adapters (evalscope, sglang_bench, vllm_bench) normalization."""

from __future__ import annotations

import gzip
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

    def test_evalscope_multistage_same_load_and_retry_isolate_output_dirs(self) -> None:
        """Issue #204: multi-stage same parallel/number and stage retries must never collide on benchmark_data.db."""

        class _StrictEvalScopeRunner:
            def __init__(self, *, fail_calls: set[int] | None = None) -> None:
                self.calls = 0
                self.fail_calls = set(fail_calls or ())
                self.out_dirs: list[Path] = []

            def run(
                self,
                argv: Sequence[str],
                *,
                timeout_sec: float = 5.0,
                cwd: str | None = None,
                env: Mapping[str, str] | None = None,
                max_output_bytes: int = 1_048_576,
            ) -> CommandResult:
                _ = (timeout_sec, cwd, env, max_output_bytes)
                arg_list = list(argv)
                if "--outputs-dir" not in arg_list:
                    return CommandResult(argv=tuple(argv), returncode=0, stdout="evalscope 1.16.0", stderr="")
                self.calls += 1
                idx = self.calls

                def _flag(name: str, default: str = "") -> str:
                    return arg_list[arg_list.index(name) + 1] if name in arg_list else default

                out_dir = Path(_flag("--outputs-dir"))
                self.out_dirs.append(out_dir)
                run_name = _flag("--name", "inferbench")
                parallel = _flag("--parallel", "1")
                number = _flag("--number", "1")
                db_dir = out_dir / run_name / f"parallel_{parallel}_number_{number}"
                db_dir.mkdir(parents=True, exist_ok=True)
                db_path = db_dir / "benchmark_data.db"
                if db_path.exists():
                    return CommandResult(
                        argv=tuple(argv),
                        returncode=1,
                        stdout="",
                        stderr=f"FileExistsError: The database file already exists: {db_path}",
                    )
                db_path.write_text(f"db-call-{idx}", encoding="utf-8")
                if idx in self.fail_calls:
                    return CommandResult(
                        argv=tuple(argv),
                        returncode=1,
                        stdout="",
                        stderr=f"simulated transient failure on call {idx}",
                    )
                (db_dir / "benchmark_summary.json").write_text(
                    json.dumps(
                        {
                            "Success Requests": int(number),
                            "Failed Requests": 0,
                            "Total Requests": int(number),
                            "Output Throughput (tok/s)": 100.0 * idx,
                            "Test Duration (s)": 1.0,
                        }
                    ),
                    encoding="utf-8",
                )
                (db_dir / "benchmark_data.jsonl").write_text(
                    json.dumps(
                        {
                            "request_id": f"call_{idx}_req_0",
                            "ttft_ms": 10.0 * idx,
                            "tpot_ms": 5.0,
                            "latency_ms": 50.0,
                            "prompt_tokens": 64,
                            "completion_tokens": 16,
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                return CommandResult(argv=tuple(argv), returncode=0, stdout=f"ok-{idx}", stderr="")

        # 1. Context-length ladder: two stages sharing concurrency=4, num_requests=8 in the same run_dir.
        runner = _StrictEvalScopeRunner()
        router = build_default_loadgen_router(runner)
        s1 = StageSpec(
            seq_no=1,
            stage_name="node-4_ctx_4k",
            node_id="node-4",
            profile="long_context",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.EVALSCOPE,
            concurrency=4,
            num_requests=8,
            prompt_tokens=4096,
            max_tokens=192,
        )
        s2 = StageSpec(
            seq_no=2,
            stage_name="node-4_ctx_16k",
            node_id="node-4",
            profile="long_context",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.EVALSCOPE,
            concurrency=4,
            num_requests=8,
            prompt_tokens=16384,
            max_tokens=192,
        )
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            r1 = router.run(s1, work_dir=work_dir, job_id="run_1_1_0")
            r2 = router.run(s2, work_dir=work_dir, job_id="run_1_2_0")

            self.assertEqual(len(runner.out_dirs), 2)
            self.assertNotEqual(runner.out_dirs[0], runner.out_dirs[1])
            self.assertEqual(runner.out_dirs[0].name, "stage_01_node-4_ctx_4k")
            self.assertEqual(runner.out_dirs[1].name, "stage_02_node-4_ctx_16k")
            self.assertAlmostEqual(r1.normalized.agg_output_tps or 0.0, 100.0)
            self.assertAlmostEqual(r2.normalized.agg_output_tps or 0.0, 200.0)
            # Traces from stage 1 must not leak into stage 2.
            self.assertEqual([t.req_id for t in r1.traces], ["call_1_req_0"])
            self.assertEqual([t.req_id for t in r2.traces], ["call_2_req_0"])
            self.assertEqual((runner.out_dirs[0] / "stdout.log").read_text(encoding="utf-8"), "ok-1")
            self.assertEqual((runner.out_dirs[1] / "stdout.log").read_text(encoding="utf-8"), "ok-2")

        # 2. Retry of the same stage after a failed attempt that already created benchmark_data.db.
        retry_runner = _StrictEvalScopeRunner(fail_calls={1})
        retry_router = build_default_loadgen_router(retry_runner)
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            with self.assertRaisesRegex(RuntimeError, "simulated transient failure on call 1"):
                retry_router.run(s1, work_dir=work_dir, job_id="run_2_1_0")
            r_retry = retry_router.run(s1, work_dir=work_dir, job_id="run_2_1_1")
            self.assertEqual(retry_runner.out_dirs[0].name, "stage_01_node-4_ctx_4k")
            self.assertEqual(retry_runner.out_dirs[1].name, "stage_01_node-4_ctx_4k_attempt_2")
            self.assertAlmostEqual(r_retry.normalized.agg_output_tps or 0.0, 200.0)
            self.assertIn(
                "simulated transient failure on call 1",
                (retry_runner.out_dirs[0] / "stderr.log").read_text(encoding="utf-8"),
            )

    def test_external_output_dir_sanitizes_stage_name_and_isolates_sglang_vllm(self) -> None:
        for engine, filename in (
            (LoadGenEngine.SGLANG_BENCH, "sglang_bench_result.jsonl"),
            (LoadGenEngine.VLLM_BENCH, "vllm_bench_result.json"),
        ):
            runner = _MockExternalRunner(
                {"num_prompts": 2, "completed": 2, "duration": 1.0, "output_throughput": 88.0},
                filename=filename,
            )
            router = build_default_loadgen_router(runner)
            spec_a = StageSpec(
                seq_no=1,
                stage_name="../../escape/ctx_4k",
                node_id="node-6",
                profile="long_context",
                engine=engine,
                concurrency=2,
                num_requests=2,
                extra_params={"allow_tokenizer_download": True},
            )
            spec_b = StageSpec(
                seq_no=2,
                stage_name="ctx_16k",
                node_id="node-6",
                profile="long_context",
                engine=engine,
                concurrency=2,
                num_requests=2,
                extra_params={"allow_tokenizer_download": True},
            )
            with tempfile.TemporaryDirectory() as td:
                work_dir = Path(td)
                res_a = router.run(spec_a, work_dir=work_dir)
                res_b = router.run(spec_b, work_dir=work_dir)
                engine_root = (work_dir / "external_raw" / engine.value).resolve()
                dir_a = res_a.raw_output_files[0].parent.resolve()
                dir_b = res_b.raw_output_files[0].parent.resolve()
                self.assertTrue(dir_a.is_relative_to(engine_root))
                self.assertTrue(dir_b.is_relative_to(engine_root))
                self.assertNotEqual(dir_a, dir_b)
                self.assertEqual(dir_a.name, "stage_01_escape_ctx_4k")
                self.assertEqual(dir_b.name, "stage_02_ctx_16k")
                self.assertEqual(
                    res_a.extra_metadata["external_out_dir"],
                    f"external_raw/{engine.value}/stage_01_escape_ctx_4k",
                )
                self.assertEqual(
                    res_b.extra_metadata["external_out_dir"],
                    f"external_raw/{engine.value}/stage_02_ctx_16k",
                )

    def test_external_output_dir_ascii_slug_and_cleanup_on_build_command_error(self) -> None:
        runner = _MockExternalRunner(
            {"num_prompts": 2, "completed": 2, "duration": 1.0, "output_throughput": 50.0},
            filename="sglang_bench_result.jsonl",
        )
        router = build_default_loadgen_router(runner)
        spec_unicode = StageSpec(
            seq_no=1,
            stage_name="长上下文",
            node_id="node-6",
            profile="long_context",
            engine=LoadGenEngine.SGLANG_BENCH,
            concurrency=2,
            num_requests=2,
            extra_params={"allow_tokenizer_download": True},
        )
        spec_missing_tok = StageSpec(
            seq_no=2,
            stage_name="ctx_bad",
            node_id="node-6",
            profile="long_context",
            engine=LoadGenEngine.SGLANG_BENCH,
            concurrency=2,
            num_requests=2,
        )
        with tempfile.TemporaryDirectory() as td:
            work_dir = Path(td)
            res = router.run(spec_unicode, work_dir=work_dir)
            self.assertEqual(
                res.extra_metadata["external_out_dir"],
                "external_raw/sglang_bench/stage_01_stage",
            )
            with self.assertRaisesRegex(ValueError, "requires a tokenizer"):
                router.run(spec_missing_tok, work_dir=work_dir)
            engine_root = work_dir / "external_raw" / LoadGenEngine.SGLANG_BENCH.value
            self.assertEqual(sorted(p.name for p in engine_root.iterdir()), ["stage_01_stage"])

    def test_orchestrator_remote_evalscope_retry_and_multistage_job_ids_and_dirs(self) -> None:
        from inferbench.adapters.storage.artifact_store import LocalArtifactStore
        from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
        from inferbench.application.orchestrator import AutonomousRunUseCase
        from inferbench.application.planning import PlanExperimentUseCase
        from inferbench.domain import (
            ActorKind,
            Arch,
            ErrorEnvelope,
            ErrorLayer,
            ExperimentStatus,
            Lease,
            Node,
            NodeCapabilities,
            TelemetrySample,
            Vendor,
        )
        from inferbench.ports.transport import NodeTransportError

        class _JobRecordingEvalScopeRunner:
            def __init__(self) -> None:
                self.calls = 0
                self.job_ids: list[str] = []
                self.out_dirs: list[Path] = []

            def run(
                self,
                argv: Sequence[str],
                *,
                timeout_sec: float = 5.0,
                cwd: str | None = None,
                env: Mapping[str, str] | None = None,
                max_output_bytes: int = 1_048_576,
            ) -> CommandResult:
                _ = (timeout_sec, cwd, env, max_output_bytes)
                return CommandResult(argv=tuple(argv), returncode=0, stdout="evalscope 1.16.0", stderr="")

            def run_job(
                self,
                argv: Sequence[str],
                *,
                job_id: str,
                timeout_sec: float = 5.0,
                cwd: str | None = None,
                env: Mapping[str, str] | None = None,
                max_output_bytes: int = 1_048_576,
            ) -> CommandResult:
                _ = (timeout_sec, cwd, env, max_output_bytes)
                arg_list = list(argv)
                self.calls += 1
                idx = self.calls
                self.job_ids.append(job_id)

                def _flag(name: str, default: str = "") -> str:
                    return arg_list[arg_list.index(name) + 1] if name in arg_list else default

                out_dir = Path(_flag("--outputs-dir"))
                self.out_dirs.append(out_dir)
                db_dir = out_dir / _flag("--name", "inferbench") / (
                    f"parallel_{_flag('--parallel', '1')}_number_{_flag('--number', '1')}"
                )
                db_dir.mkdir(parents=True, exist_ok=True)
                db_path = db_dir / "benchmark_data.db"
                if db_path.exists():
                    return CommandResult(
                        argv=tuple(argv),
                        returncode=1,
                        stdout="",
                        stderr=f"FileExistsError: The database file already exists: {db_path}",
                    )
                db_path.write_text(f"db-{idx}", encoding="utf-8")
                if idx == 1:
                    raise NodeTransportError(
                        ErrorEnvelope(
                            layer=ErrorLayer.TARGET_LLM,
                            code="TRANSIENT_FAILURE",
                            message="simulated transient failure on attempt 1",
                            retryable=True,
                        )
                    )
                (db_dir / "benchmark_summary.json").write_text(
                    json.dumps(
                        {
                            "Success Requests": 8,
                            "Failed Requests": 0,
                            "Total Requests": 8,
                            "Output Throughput (tok/s)": 100.0 * idx,
                            "Test Duration (s)": 1.0,
                        }
                    ),
                    encoding="utf-8",
                )
                (db_dir / "benchmark_data.jsonl").write_text(
                    json.dumps(
                        {
                            "request_id": f"orch_call_{idx}_req_0",
                            "ttft_ms": 10.0 * idx,
                            "tpot_ms": 5.0,
                            "latency_ms": 50.0,
                            "prompt_tokens": 64,
                            "completion_tokens": 16,
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                return CommandResult(argv=tuple(argv), returncode=0, stdout=f"ok-{idx}", stderr="")

        class _MinimalRemoteTransport:
            def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
                _ = metrics_urls
                return TelemetrySample(
                    ts_ns=1_000_000_000,
                    node_id=node.node_id,
                    vendor=node.vendor,
                    hbm_peak_pct=40.0,
                    host_ram_pct=30.0,
                )

            def acquire_lease(
                self,
                node: Node,
                *,
                run_id: str,
                idempotency_key: str,
                ttl_sec: int,
                device_scope: object = None,
            ) -> Lease:
                _ = (ttl_sec, device_scope)
                return Lease(
                    node_id=node.node_id,
                    run_id=run_id,
                    idempotency_key=idempotency_key,
                    holder="test",
                    acquired_at="2026-12-29T00:00:00+00:00",
                    expires_at="2099-01-01T00:00:00+00:00",
                )

            def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int, device_scope: object = None) -> Lease:
                return self.acquire_lease(
                    node,
                    run_id=run_id,
                    idempotency_key="renew",
                    ttl_sec=ttl_sec,
                    device_scope=device_scope,
                )

            def release_lease(self, node: Node, *, run_id: str, device_scope: object = None) -> bool:
                _ = (node, run_id, device_scope)
                return True

        with tempfile.TemporaryDirectory() as td:
            repo = SqliteExperimentRepo(Path(td) / "inferbench.db")
            artifacts = LocalArtifactStore(Path(td) / "artifacts")
            node = Node(
                node_id="node-4",
                hostname="node-4.example.invalid",
                host_ip="203.0.113.4",
                arch=Arch.X86_64,
                vendor=Vendor.HYGON,
                capabilities=NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, listening_ports=(8000,)),
            )
            repo.upsert_node(node)
            runner = _JobRecordingEvalScopeRunner()
            router = build_default_loadgen_router(runner)
            planner = PlanExperimentUseCase(repo=repo)
            orch = AutonomousRunUseCase(
                repo=repo,
                artifacts=artifacts,
                transport=_MinimalRemoteTransport(),  # type: ignore[arg-type]
                loadgen_router=router,
                max_retries=1,
            )
            stages = [
                StageSpec(
                    seq_no=1,
                    stage_name="node-4_ctx_4k",
                    node_id="node-4",
                    profile="long_context",
                    load_mode=LoadMode.REMOTE,
                    engine=LoadGenEngine.EVALSCOPE,
                    model="mock-model",
                    target_urls=("http://203.0.113.4:8000",),
                    concurrency=4,
                    num_requests=8,
                    prompt_tokens=4096,
                    max_tokens=192,
                ),
                StageSpec(
                    seq_no=2,
                    stage_name="node-4_ctx_16k",
                    node_id="node-4",
                    profile="long_context",
                    load_mode=LoadMode.REMOTE,
                    engine=LoadGenEngine.EVALSCOPE,
                    model="mock-model",
                    target_urls=("http://203.0.113.4:8000",),
                    concurrency=4,
                    num_requests=8,
                    prompt_tokens=16384,
                    max_tokens=192,
                ),
            ]
            planned = planner.execute(name="ctx_ladder_evalscope", stages=stages, actor=ActorKind.HUMAN)
            run = orch.confirm_and_run(
                planned.experiment.experiment_id,
                expected_version=planned.experiment.resource_version,
                idempotency_key="idem_pr205_e2e",
                actor=ActorKind.HUMAN,
            )
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)
            self.assertEqual(
                runner.job_ids,
                [f"{run.run_id}_1_0", f"{run.run_id}_1_1", f"{run.run_id}_2_0"],
            )
            self.assertEqual(
                [p.name for p in runner.out_dirs],
                [
                    "stage_01_node-4_ctx_4k",
                    "stage_01_node-4_ctx_4k_attempt_2",
                    "stage_02_node-4_ctx_16k",
                ],
            )
            run_dir = artifacts.init_run_dir(planned.experiment.experiment_id, run.run_id)
            with gzip.open(run_dir / "requests.jsonl.gz", "rt", encoding="utf-8") as fh:
                trace_lines = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual([t["req_id"] for t in trace_lines], ["orch_call_2_req_0", "orch_call_3_req_0"])


if __name__ == "__main__":
    unittest.main()
