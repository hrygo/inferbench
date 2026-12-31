"""Issue #215 offline verification suite: ISL/OSL variance, /tokenize calibration & snowball sessions."""

from __future__ import annotations

import asyncio
import json
import math
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import patch

from inferbench.adapters.analysis.comparability_guard import (
    COMPARABILITY_CALIBRATION_MISMATCH,
    ComparabilityGuard,
    ComparabilityStatus,
)
from inferbench.adapters.loadgen.causal_scheduler import (
    execute_causal_sessions_httpx,
    execute_causal_sessions_urllib,
)
from inferbench.adapters.loadgen.external.evalscope_adapter import EvalScopeAdapter
from inferbench.adapters.loadgen.external.sglang_bench_adapter import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.vllm_bench_adapter import VLLMBenchAdapter
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen, PlannedRequest
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.profiles.coding_long_horizon import (
    build_coding_long_horizon_requests,
)
from inferbench.adapters.loadgen.token_calibration import (
    calibrate_stage_spec,
    extract_tokenize_count,
)
from inferbench.adapters.loadgen.transport_common import partition_requests_lpt
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.application.study_execution import ExperimentStudyRunner
from inferbench.domain.execution_policy import ExecutionPolicy
from inferbench.domain.models import LoadGenEngine, RequestTraceRecord, StageSpec
from inferbench.domain.study import ArmRole, Study, StudyArm, StudySuiteSpec


def _stub_endpoint(host: str = "mock-llm.invalid", port: int = 8000, suffix: str = "") -> str:
    scheme = "http"
    return f"{scheme}://{host}:{port}{suffix}"


def _make_ok_trace(req: PlannedRequest, *, prompt_tokens: int | None = None) -> RequestTraceRecord:
    return RequestTraceRecord(
        req_id=req.req_id,
        ts_start_ns=1_000_000,
        ts_end_ns=12_000_000,
        template_id=req.template_id,
        prompt_sha256="sha",
        prompt_tokens=prompt_tokens if prompt_tokens is not None else req.prompt_tokens_est,
        completion_tokens=int(req.payload.get("max_tokens") or 16),
        ttft_ms=8.0,
        tpot_ms=4.0,
        itl_ms=4.0,
        e2e_ms=11.0,
        finish_reason="stop",
        http_status=200,
        worker_url=req.worker_url,
        token_count_source="usage",
        prompt_token_source="usage",
    )


class TestWorkloadRealismIssue215(unittest.TestCase):
    # ------------------------------------------------------------------
    # 1. ExecutionPolicy, StudySuiteSpec & ISL/OSL Variance Sampling
    # ------------------------------------------------------------------
    def test_execution_policy_and_suite_spec_validation_and_checksum_compat(self) -> None:
        default_suite = StudySuiteSpec(atoms=["baseline_smoke"])
        legacy_dict = default_suite.to_dict()
        self.assertNotIn("input_range_ratio", legacy_dict)
        self.assertNotIn("output_range_ratio", legacy_dict)
        self.assertNotIn("prompt_length_calibration", legacy_dict)
        self.assertNotIn("context_growth_mode", legacy_dict)

        tuned_suite = StudySuiteSpec(
            atoms=["baseline_smoke"],
            input_range_ratio=0.35,
            output_range_ratio=0.25,
            prompt_length_calibration="auto",
            context_growth_mode="snowball",
        )
        self.assertNotEqual(default_suite.suite_checksum, tuned_suite.suite_checksum)
        restored = StudySuiteSpec.from_dict(tuned_suite.to_dict())
        self.assertEqual(restored, tuned_suite)

        for bad in (
            {"input_range_ratio": -0.1},
            {"output_range_ratio": 0.99},
            {"input_range_ratio": True},
            {"chars_per_token_override": 0.1},
            {"prompt_length_calibration": "magic"},
            {"context_growth_mode": "infinite"},
        ):
            with self.assertRaises(ValueError):
                ExecutionPolicy.from_mapping(bad, strict=True)

        runner = ExperimentStudyRunner(
            repo=None,
            plan=lambda *_a, **_k: {},
            confirm=lambda *_a, **_k: {},
            get_job=lambda _j: {},
        )
        study = Study(
            study_id="STU-215",
            name="realism",
            suite_spec=tuned_suite,
            common_invariants={"chars_per_token_override": 2.75},
        )
        arm = StudyArm(
            arm_id="A0",
            study_id="STU-215",
            wave_id="W1",
            label="base",
            role=ArmRole.CONTROL,
            service_id="svc-1",
        )
        compose_kw = runner._build_compose_kwargs(study, arm)
        pol = compose_kw["execution_policy"]
        self.assertEqual(pol["input_range_ratio"], 0.35)
        self.assertEqual(pol["output_range_ratio"], 0.25)
        self.assertEqual(pol["prompt_length_calibration"], "auto")
        self.assertEqual(pol["context_growth_mode"], "snowball")
        self.assertEqual(pol["chars_per_token_override"], 2.75)

        composed = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["baseline_smoke", "coding_multiturn_session"],
            execution_policy=pol,
            strict_policy=True,
        )
        st_extra = composed["stages"][0]["extra_params"]
        self.assertEqual(st_extra["input_range_ratio"], 0.35)
        self.assertEqual(st_extra["output_range_ratio"], 0.25)
        self.assertEqual(st_extra["prompt_length_calibration"], "auto")
        self.assertEqual(st_extra["context_growth_mode"], "snowball")

    def test_isl_osl_range_ratio_bounds_determinism_and_prefix_preservation(self) -> None:
        for profile in ("smoke", "ab", "prefix_cold_warm", "poisson_burst_arrival", "disaggregated_pd_transfer"):
            builder = BUILTIN_PROFILES[profile]
            base_spec = StageSpec(
                seq_no=1,
                stage_name=f"st_{profile}",
                node_id="n1",
                profile=profile,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=4,
                num_requests=40,
                prompt_tokens=1000,
                max_tokens=200,
                extra_params={
                    "seed": 123,
                    "phase": "warm",
                    "input_range_ratio": 0.4,
                    "output_range_ratio": 0.5,
                },
            )
            reqs_a = builder(base_spec)
            reqs_b = builder(base_spec)
            self.assertEqual([r.prompt_tokens_est for r in reqs_a], [r.prompt_tokens_est for r in reqs_b])
            self.assertEqual(
                [r.payload["max_tokens"] for r in reqs_a],
                [r.payload["max_tokens"] for r in reqs_b],
            )
            in_vals = [r.prompt_tokens_est for r in reqs_a]
            out_vals = [int(r.payload["max_tokens"]) for r in reqs_a]
            self.assertGreater(len(set(in_vals)), 5, profile)
            self.assertGreater(len(set(out_vals)), 5, profile)
            for v in in_vals:
                self.assertGreaterEqual(v, 600, profile)
                self.assertLessEqual(v, 1400, profile)
            if profile != "disaggregated_pd_transfer":
                for v in out_vals:
                    self.assertGreaterEqual(v, 100, profile)
                    self.assertLessEqual(v, 300, profile)
            if profile == "prefix_cold_warm":
                first_msg = reqs_a[0].payload["messages"][0]["content"]
                second_msg = reqs_a[1].payload["messages"][0]["content"]
                self.assertEqual(first_msg[:512], second_msg[:512])

    # ------------------------------------------------------------------
    # 2. External Engine Range-Ratio CLI Forwarding
    # ------------------------------------------------------------------
    def test_external_adapters_forward_range_ratios_safely(self) -> None:
        vllm = VLLMBenchAdapter(runner=None)  # type: ignore[arg-type]
        sgl = SGLangBenchAdapter(runner=None)  # type: ignore[arg-type]
        evs = EvalScopeAdapter(runner=None)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as td:
            tok_dir = Path(td) / "tok"
            tok_dir.mkdir()
            out_dir = Path(td) / "out"
            out_dir.mkdir()

            default_spec = StageSpec(
                seq_no=1,
                stage_name="s0",
                node_id="n1",
                profile="long_context",
                engine=LoadGenEngine.VLLM_BENCH,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=4,
                num_requests=8,
                prompt_tokens=2048,
                max_tokens=256,
                extra_params={"tokenizer_path": str(tok_dir)},
            )
            self.assertNotIn("--random-range-ratio", vllm.build_command(default_spec, out_dir=out_dir))
            self.assertNotIn("--random-range-ratio", sgl.build_command(default_spec, out_dir=out_dir))

            asym_spec = StageSpec(
                seq_no=1,
                stage_name="s1",
                node_id="n1",
                profile="long_context",
                engine=LoadGenEngine.SGLANG_BENCH,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=4,
                num_requests=8,
                prompt_tokens=2048,
                max_tokens=256,
                extra_params={
                    "tokenizer_path": str(tok_dir),
                    "input_range_ratio": 0.2,
                    "output_range_ratio": 0.45,
                },
            )
            vllm_cmd = vllm.build_command(asym_spec, out_dir=out_dir)
            self.assertEqual(vllm_cmd[vllm_cmd.index("--random-range-ratio") + 1], "0.45")
            (out_dir / "vllm_bench_result.json").write_text(
                json.dumps({"num_prompts": 8, "completed": 8, "duration": 1.0, "output_throughput": 120.0}),
                encoding="utf-8",
            )
            vllm_norm = vllm.parse_output(asym_spec, stdout="", out_dir=out_dir, wall_sec=1.0)
            self.assertEqual(vllm_norm.extra.get("effective_random_range_ratio"), 0.45)
            vllm_warns = vllm_norm.extra.get("warnings")
            self.assertTrue(isinstance(vllm_warns, list) and len(vllm_warns) == 1)

            sgl_cmd = sgl.build_command(asym_spec, out_dir=out_dir)
            self.assertEqual(sgl_cmd[sgl_cmd.index("--random-range-ratio") + 1], "0.55")
            (out_dir / "sglang_bench_result.jsonl").write_text(
                json.dumps({"num_prompts": 8, "completed": 8, "duration": 1.0, "output_throughput": 120.0}),
                encoding="utf-8",
            )
            sgl_norm = sgl.parse_output(asym_spec, stdout="", out_dir=out_dir, wall_sec=1.0)
            self.assertEqual(sgl_norm.extra.get("effective_random_range_ratio"), 0.45)
            self.assertEqual(sgl_norm.extra.get("sglang_cli_random_range_ratio"), 0.55)
            sgl_warns = sgl_norm.extra.get("warnings")
            self.assertTrue(isinstance(sgl_warns, list) and len(sgl_warns) == 2)

            ev_spec = StageSpec(
                seq_no=1,
                stage_name="ev1",
                node_id="n1",
                profile="long_context",
                engine=LoadGenEngine.EVALSCOPE,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=4,
                num_requests=10,
                prompt_tokens=1000,
                max_tokens=200,
                extra_params={
                    "dataset": "random",
                    "tokenizer_path": str(tok_dir),
                    "input_range_ratio": 0.25,
                    "output_range_ratio": 0.5,
                },
            )
            ev_cmd = evs.build_command(ev_spec, out_dir=out_dir)
            self.assertEqual(ev_cmd[ev_cmd.index("--min-prompt-length") + 1], "750")
            self.assertEqual(ev_cmd[ev_cmd.index("--max-prompt-length") + 1], "1250")
            self.assertEqual(ev_cmd[ev_cmd.index("--min-tokens") + 1], "100")
            self.assertEqual(ev_cmd[ev_cmd.index("--max-tokens") + 1], "300")

    # ------------------------------------------------------------------
    # 3. Zero-Dependency /tokenize Calibration & ComparabilityGuard
    # ------------------------------------------------------------------
    def test_tokenize_calibration_accuracy_fallbacks_and_loopback(self) -> None:
        self.assertEqual(extract_tokenize_count('{"count": 321, "tokens": [1, 2]}'), 321)
        self.assertEqual(extract_tokenize_count('{"tokens": [10, 20, 30, 40]}'), 4)
        self.assertIsNone(extract_tokenize_count("not-json"))

        seen_calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []
        true_cpt = 2.6

        def _fake_tokenize(
            url: str,
            body: dict[str, Any],
            headers: dict[str, str],
            _timeout: float,
        ) -> tuple[int, str]:
            seen_calls.append((url, body, headers))
            if "prompt" in body:
                if body.get("model") == "needs-text-field":
                    return 422, '{"detail":"prompt not allowed, expected text"}'
                txt = str(body["prompt"])
            else:
                txt = str(body.get("text") or "")
            tok_n = max(1, int(round(len(txt) / true_cpt)))
            return 200, json.dumps({"count": tok_n})

        spec = StageSpec(
            seq_no=1,
            stage_name="cal_smoke",
            node_id="n1",
            profile="smoke",
            model="needs-text-field",
            target_urls=(_stub_endpoint(suffix="/v1/chat/completions"),),
            concurrency=2,
            num_requests=8,
            prompt_tokens=2000,
            max_tokens=64,
            extra_params={
                "prompt_length_calibration": "auto",
                "api_key": "tok-secret-1",
            },
        )
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES, tokenize_post_fn=_fake_tokenize)
        with tempfile.TemporaryDirectory() as td:
            with patch.object(
                engine,
                "_execute_requests",
                side_effect=lambda planned, **_kw: (
                    [
                        _make_ok_trace(
                            r,
                            prompt_tokens=max(
                                1,
                                int(round(len(r.payload["messages"][0]["content"]) / true_cpt)) + 6,
                            ),
                        )
                        for r in planned
                    ],
                    {"transport": "httpx_async"},
                ),
            ):
                res = engine.run(spec, work_dir=Path(td))

        self.assertEqual(seen_calls[0][0], _stub_endpoint(suffix="/tokenize"))
        self.assertEqual(seen_calls[0][2].get("Authorization"), "Bearer tok-secret-1")
        cal_meta = res.normalized.extra.get("token_calibration")
        assert isinstance(cal_meta, dict)
        self.assertEqual(cal_meta["source"], "server_tokenize")
        self.assertAlmostEqual(float(cal_meta["chars_per_token"]), true_cpt, delta=0.05)
        audit = res.normalized.extra.get("token_length_audit")
        assert isinstance(audit, dict)
        self.assertLess(abs(float(audit["prompt_token_drift_pct"])), 5.0)
        self.assertNotIn("prompt_token_drift_warning", res.normalized.extra)

        for err_fn, dom, exp_cpt in (
            (lambda *_a: (404, "not found"), "code", 3.0),
            (lambda *_a: (_ for _ in ()).throw(TimeoutError("timed out")), "cjk", 1.8),
        ):
            fb_spec = StageSpec(
                seq_no=1,
                stage_name="fb",
                node_id="n1",
                profile="smoke",
                model="m",
                target_urls=(_stub_endpoint(),),
                prompt_tokens=512,
                extra_params={"prompt_length_calibration": "auto", "corpus_domain": dom},
            )
            updated, meta = calibrate_stage_spec(
                fb_spec,
                resolved_profile="smoke",
                post_json_fn=err_fn,
                timeout_sec=0.5,
            )
            assert meta is not None
            self.assertEqual(meta["source"], "domain_heuristic")
            self.assertEqual(meta["chars_per_token"], exp_cpt)
            self.assertEqual(updated.extra_params["_calibrated_chars_per_token"], exp_cpt)

        class _TokenizeHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                if self.path != "/tokenize":
                    self.send_response(404)
                    self.end_headers()
                    return
                text = str(body.get("prompt") or body.get("text") or "")
                out = json.dumps({"count": max(1, int(round(len(text) / 3.2)))}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *_args: object) -> None:
                return

        loopback = "127.0.0.1"
        try:
            srv = ThreadingHTTPServer((loopback, 0), _TokenizeHandler)
        except PermissionError:
            srv = None
        if srv is not None:
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                port = int(srv.server_address[1])
                live_spec = StageSpec(
                    seq_no=1,
                    stage_name="live_tok",
                    node_id="n1",
                    profile="smoke",
                    model="m",
                    target_urls=(_stub_endpoint(host=loopback, port=port, suffix="/v1"),),
                    prompt_tokens=1024,
                    extra_params={"prompt_length_calibration": "auto"},
                )
                _, live_meta = calibrate_stage_spec(live_spec, resolved_profile="smoke")
                assert live_meta is not None
                self.assertEqual(live_meta["source"], "server_tokenize")
                self.assertAlmostEqual(float(live_meta["chars_per_token"]), 3.2, delta=0.05)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_comparability_guard_emits_calibration_mismatch_warning(self) -> None:
        guard = ComparabilityGuard()
        base_common = {
            "suite_checksum": "chk-1",
            "hardware_class_fingerprint": "hw-1",
            "semantic_scope": "full",
        }
        res_legacy = guard.compare(base_common, dict(base_common), arm_id="A1")
        self.assertEqual(res_legacy.status, ComparabilityStatus.MATCH)
        self.assertEqual(res_legacy.warnings, ())

        b_ok = {
            **base_common,
            "stages": [{"metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.0}}}}],
        }
        c_ok = {
            **base_common,
            "stages": [{"metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.1}}}}],
        }
        self.assertEqual(guard.compare(b_ok, c_ok, arm_id="A1").warnings, ())

        c_drift = {
            **base_common,
            "stages": [{"metrics": {"extra": {"token_calibration": {"source": "domain_heuristic", "chars_per_token": 3.5}}}}],
        }
        res_warn = guard.compare(b_ok, c_drift, arm_id="A2")
        self.assertEqual(res_warn.status, ComparabilityStatus.MATCH)
        codes = [w.code for w in res_warn.warnings]
        self.assertIn(COMPARABILITY_CALIBRATION_MISMATCH, codes)

    # ------------------------------------------------------------------
    # 4. True Snowball Multi-Turn Sessions & Semaphore-Decoupled Scheduler
    # ------------------------------------------------------------------
    def test_coding_long_horizon_snowball_prefix_extension_and_fixed_budget_default(self) -> None:
        def_spec = StageSpec(
            seq_no=1,
            stage_name="lh_def",
            node_id="n1",
            profile="coding_long_horizon",
            model="m",
            target_urls=(_stub_endpoint(),),
            concurrency=2,
            num_requests=8,
            prompt_tokens=4096,
            max_tokens=128,
            extra_params={"sessions": 2, "turns_per_user": 4},
        )
        def_reqs = build_coding_long_horizon_requests(def_spec)
        self.assertTrue(all(len(r.payload["messages"]) == 1 for r in def_reqs))
        self.assertTrue(all(r.prompt_tokens_est == 4096 for r in def_reqs))

        snow_spec = StageSpec(
            seq_no=1,
            stage_name="lh_snow",
            node_id="n1",
            profile="coding_long_horizon",
            model="m",
            target_urls=(_stub_endpoint(),),
            concurrency=2,
            num_requests=12,
            prompt_tokens=4096,
            max_tokens=128,
            extra_params={
                "sessions": 3,
                "turns_per_user": 4,
                "context_growth_mode": "snowball",
                "session_prefix_mode": "per_session",
                "shared_system_tokens": 512,
            },
        )
        snow_reqs = build_coding_long_horizon_requests(snow_spec)
        by_sess: dict[str, list[PlannedRequest]] = {}
        for r in snow_reqs:
            by_sess.setdefault(r.user_id, []).append(r)
        self.assertEqual(len(by_sess), 3)
        for uid, turns in by_sess.items():
            self.assertEqual([r.turn_idx for r in turns], [0, 1, 2, 3], uid)
            ests = [r.prompt_tokens_est for r in turns]
            self.assertEqual(ests, sorted(ests), uid)
            self.assertEqual(len(set(ests)), 4, uid)
            for idx in range(1, len(turns)):
                prev_msgs = turns[idx - 1].payload["messages"]
                cur_msgs = turns[idx].payload["messages"]
                self.assertEqual(len(cur_msgs), len(prev_msgs) + 2)
                self.assertEqual(cur_msgs[: len(prev_msgs)], prev_msgs)
                self.assertEqual(cur_msgs[len(prev_msgs)]["role"], "assistant")
                self.assertEqual(cur_msgs[-1]["role"], "user")

    def test_causal_scheduler_releases_http_slots_during_tool_pause_and_cancels_cleanly(self) -> None:
        spec = StageSpec(
            seq_no=1,
            stage_name="causal_decoupled",
            node_id="n1",
            profile="coding_long_horizon",
            model="m",
            target_urls=(_stub_endpoint(),),
            concurrency=2,
            num_requests=12,
            prompt_tokens=512,
            max_tokens=32,
            extra_params={
                "sessions": 6,
                "turns_per_user": 2,
                "tool_pause_ms": 120,
                "context_growth_mode": "snowball",
            },
        )
        planned = build_coding_long_horizon_requests(spec)

        active = 0
        peak_active = 0
        session_events: dict[str, list[tuple[int, float, float]]] = {}

        async def _run_async() -> float:
            nonlocal active, peak_active
            t0 = time.monotonic()

            async def _fake_http(_seq: int, req: PlannedRequest) -> bool:
                nonlocal active, peak_active
                active += 1
                peak_active = max(peak_active, active)
                s_t = time.monotonic() - t0
                await asyncio.sleep(0.015)
                e_t = time.monotonic() - t0
                active -= 1
                session_events.setdefault(req.user_id, []).append((req.turn_idx, s_t, e_t))
                return True

            await execute_causal_sessions_httpx(
                planned,
                conc=2,
                single_stream=False,
                stop_ev=threading.Event(),
                local_stop=threading.Event(),
                dispatch_http_fn=_fake_http,
            )
            current = asyncio.current_task()
            leftover = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            self.assertEqual(leftover, [])
            return time.monotonic() - t0

        elapsed = asyncio.run(_run_async())
        self.assertEqual(peak_active, 2)
        self.assertEqual(sum(len(v) for v in session_events.values()), 12)
        for uid, evs in session_events.items():
            self.assertEqual([e[0] for e in evs], [0, 1], uid)
            self.assertGreaterEqual(evs[1][1] - evs[0][2], 0.09, uid)
        self.assertLess(elapsed, 0.34)

        async def _run_abort() -> float:
            stop_ev = threading.Event()
            ab_spec = StageSpec(
                seq_no=1,
                stage_name="abort_test",
                node_id="n1",
                profile="coding_long_horizon",
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=2,
                num_requests=8,
                prompt_tokens=256,
                max_tokens=16,
                extra_params={"sessions": 4, "turns_per_user": 2, "tool_pause_ms": 2000},
            )
            ab_reqs = build_coding_long_horizon_requests(ab_spec)
            calls = 0

            async def _abort_on_second(_seq: int, _req: PlannedRequest) -> bool:
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.005)
                if calls >= 3:
                    stop_ev.set()
                return True

            t0 = time.monotonic()
            await execute_causal_sessions_httpx(
                ab_reqs,
                conc=2,
                single_stream=False,
                stop_ev=stop_ev,
                local_stop=threading.Event(),
                dispatch_http_fn=_abort_on_second,
            )
            current = asyncio.current_task()
            leftover = [t for t in asyncio.all_tasks() if t is not current and not t.done()]
            self.assertEqual(leftover, [])
            return time.monotonic() - t0

        self.assertLess(asyncio.run(_run_abort()), 0.35)

        urllib_seen: dict[str, list[int]] = {}
        u_lock = threading.Lock()

        def _u_turn(req: PlannedRequest) -> bool:
            time.sleep(0.005)
            with u_lock:
                urllib_seen.setdefault(req.user_id, []).append(req.turn_idx)
            return True

        execute_causal_sessions_urllib(
            planned[:8],
            conc=2,
            single_stream=False,
            stop_ev=threading.Event(),
            local_stop=threading.Event(),
            dispatch_barrier_fn=lambda _r: True,
            dispatch_turn_fn=_u_turn,
        )
        for uid, t_list in urllib_seen.items():
            self.assertEqual(t_list, sorted(t_list), uid)

    # ------------------------------------------------------------------
    # 5. Multiprocess Pre-Pool Warmup & Variance-Aware LPT Sharding
    # ------------------------------------------------------------------
    def test_multiprocess_pre_pool_warmup_and_lpt_sharding(self) -> None:
        stub_url = _stub_endpoint()
        uniform_reqs = [
            PlannedRequest(
                req_id=f"u_{i}",
                template_id="t",
                worker_url=stub_url,
                payload={"max_tokens": 64},
                prompt_tokens_est=512,
            )
            for i in range(5)
        ]
        u_chunks, u_strat = partition_requests_lpt(uniform_reqs, 2)
        self.assertEqual(u_strat, "contiguous")
        self.assertEqual([[r.req_id for r in c] for c in u_chunks], [["u_0", "u_1", "u_2"], ["u_3", "u_4"]])

        skewed_weights = [40_000, 40_000, 1_000, 1_000, 1_000, 1_000]
        skewed_reqs = [
            PlannedRequest(
                req_id=f"sk_{i}",
                template_id="t",
                worker_url=stub_url,
                payload={"max_tokens": 64},
                prompt_tokens_est=w,
            )
            for i, w in enumerate(skewed_weights)
        ]
        lpt_chunks, lpt_strat = partition_requests_lpt(skewed_reqs, 2)
        self.assertEqual(lpt_strat, "lpt")
        shard_loads = [sum(r.prompt_tokens_est for r in c) for c in lpt_chunks]
        self.assertEqual(shard_loads, [42_000, 42_000])
        self.assertEqual(sorted(r.req_id for c in lpt_chunks for r in c), [f"sk_{i}" for i in range(6)])

        engine = HttpxAsyncLoadGen({}, worker_processes=2)
        spec = StageSpec(
            seq_no=1,
            stage_name="mp_warmup",
            node_id="n1",
            profile="smoke",
            model="m",
            target_urls=(stub_url,),
            concurrency=4,
            num_requests=6,
            prompt_tokens=1024,
            max_tokens=64,
            extra_params={"worker_processes": 2, "warmup_requests": 2},
        )
        warmup_batches: list[int] = []

        class _FakeMPPool:
            def __init__(self, max_workers: int) -> None:
                if not warmup_batches:
                    raise AssertionError("Pre-pool warmup did not complete before ProcessPoolExecutor")
                self.max_workers = max_workers

            def __enter__(self) -> _FakeMPPool:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def map(self, _fn: object, items: list[tuple[list[PlannedRequest], int, float, str]]):
                return [([_make_ok_trace(r) for r in shard], {"transport": "fake_shard"}) for shard, _, _, _ in items]

        with (
            patch.object(
                engine,
                "_run_pre_pool_warmup",
                side_effect=lambda wreqs, **_kw: (warmup_batches.append(len(wreqs)) or 0.012),
            ),
            patch("inferbench.adapters.loadgen.httpx_engine.ProcessPoolExecutor", _FakeMPPool),
        ):
            traces, meta = engine._execute_requests(skewed_reqs, spec=spec, stop_ev=threading.Event())

        self.assertEqual(warmup_batches, [2])
        self.assertEqual(len(traces), 6)
        self.assertEqual(meta["worker_processes"], 2)
        self.assertTrue(str(meta["transport"]).endswith("_multiprocess"))
        self.assertEqual(meta["warmup_requests"], 2)
        self.assertEqual(meta["shard_partition_strategy"], "lpt")
        self.assertNotIn("multiprocess_downgraded_reason", meta)
        self.assertFalse(math.isnan(float(meta["warmup_sec"])))

    # ------------------------------------------------------------------
    # 6. EGM Post-Review Hardening Regressions ([1]-[10])
    # ------------------------------------------------------------------
    def test_study_suite_spec_from_dict_rejects_bool_and_non_finite_ratios(self) -> None:
        for bad_payload in (
            {"atoms": ["baseline_smoke"], "input_range_ratio": False},
            {"atoms": ["baseline_smoke"], "input_range_ratio": True},
            {"atoms": ["baseline_smoke"], "output_range_ratio": False},
            {"atoms": ["baseline_smoke"], "input_range_ratio": float("nan")},
            {"atoms": ["baseline_smoke"], "output_range_ratio": float("inf")},
        ):
            with self.assertRaises(ValueError):
                StudySuiteSpec.from_dict(bad_payload)

    def test_seed_zero_distinct_from_default_and_ofat_rng_streams_decoupled(self) -> None:
        for profile in ("smoke", "coding_long_horizon", "prefix_cold_warm", "conversation_replay"):
            builder = BUILTIN_PROFILES[profile]
            spec_s0 = StageSpec(
                seq_no=1,
                stage_name="s0",
                node_id="n1",
                profile=profile,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=2,
                num_requests=12,
                prompt_tokens=1024,
                max_tokens=200,
                extra_params={"seed": 0, "input_range_ratio": 0.4, "output_range_ratio": 0.4},
            )
            spec_s42 = StageSpec(
                seq_no=1,
                stage_name="s42",
                node_id="n1",
                profile=profile,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=2,
                num_requests=12,
                prompt_tokens=1024,
                max_tokens=200,
                extra_params={"seed": 42, "input_range_ratio": 0.4, "output_range_ratio": 0.4},
            )
            self.assertNotEqual(
                [r.payload["max_tokens"] for r in builder(spec_s0)],
                [r.payload["max_tokens"] for r in builder(spec_s42)],
                profile,
            )

            # OFAT invariance: changing input_range_ratio must NOT shift output max_tokens draws
            spec_in0 = StageSpec(
                seq_no=1,
                stage_name="ofat_a",
                node_id="n1",
                profile=profile,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=2,
                num_requests=16,
                prompt_tokens=1024,
                max_tokens=256,
                extra_params={
                    "seed": 77,
                    "input_range_ratio": 0.0,
                    "output_range_ratio": 0.45,
                    "context_growth_mode": "snowball",
                },
            )
            spec_in45 = StageSpec(
                seq_no=1,
                stage_name="ofat_b",
                node_id="n1",
                profile=profile,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=2,
                num_requests=16,
                prompt_tokens=1024,
                max_tokens=256,
                extra_params={
                    "seed": 77,
                    "input_range_ratio": 0.45,
                    "output_range_ratio": 0.45,
                    "context_growth_mode": "snowball",
                },
            )
            self.assertEqual(
                [r.payload["max_tokens"] for r in builder(spec_in0)],
                [r.payload["max_tokens"] for r in builder(spec_in45)],
                profile,
            )

        # CJK byte-fallback density < 1.0 (e.g. 0.75) and seed=0 sample in token_calibration
        seen_prompts: list[str] = []

        def _cjk_tok(_u: str, body: dict[str, Any], _h: dict[str, str], _t: float) -> tuple[int, str]:
            txt = str(body.get("prompt") or "")
            seen_prompts.append(txt)
            return 200, json.dumps({"count": int(round(len(txt) / 0.75))})

        cal_s0, meta_s0 = calibrate_stage_spec(
            StageSpec(
                seq_no=1,
                stage_name="cjk0",
                node_id="n1",
                profile="smoke",
                model="m",
                target_urls=(_stub_endpoint(),),
                prompt_tokens=512,
                extra_params={"prompt_length_calibration": "auto", "corpus_domain": "cjk", "seed": 0},
            ),
            resolved_profile="smoke",
            post_json_fn=_cjk_tok,
        )
        _, _ = calibrate_stage_spec(
            StageSpec(
                seq_no=1,
                stage_name="cjk42",
                node_id="n1",
                profile="smoke",
                model="m",
                target_urls=(_stub_endpoint(),),
                prompt_tokens=512,
                extra_params={"prompt_length_calibration": "auto", "corpus_domain": "cjk", "seed": 42},
            ),
            resolved_profile="smoke",
            post_json_fn=_cjk_tok,
        )
        assert meta_s0 is not None
        self.assertAlmostEqual(float(meta_s0["chars_per_token"]), 0.75, delta=0.02)
        self.assertAlmostEqual(float(cal_s0.extra_params["_calibrated_chars_per_token"]), 0.75, delta=0.02)
        self.assertNotEqual(seen_prompts[0], seen_prompts[1])

    def test_conversation_replay_calibration_and_branching_tree_downward_slice(self) -> None:
        replay_builder = BUILTIN_PROFILES["conversation_replay"]
        rep_def = replay_builder(
            StageSpec(
                seq_no=1,
                stage_name="rep_4",
                node_id="n1",
                profile="conversation_replay",
                model="m",
                target_urls=(_stub_endpoint(),),
                num_requests=8,
                prompt_tokens=1200,
                max_tokens=200,
                extra_params={"seed": 11, "sessions": 2, "turns_per_session": 4, "output_range_ratio": 0.5},
            )
        )
        rep_cal = replay_builder(
            StageSpec(
                seq_no=1,
                stage_name="rep_1_5",
                node_id="n1",
                profile="conversation_replay",
                model="m",
                target_urls=(_stub_endpoint(),),
                num_requests=8,
                prompt_tokens=1200,
                max_tokens=200,
                extra_params={
                    "seed": 11,
                    "sessions": 2,
                    "turns_per_session": 4,
                    "_calibrated_chars_per_token": 1.5,
                    "output_range_ratio": 0.5,
                },
            )
        )
        def_chars = sum(len(m["content"]) for r in rep_def for m in r.payload["messages"])
        cal_chars = sum(len(m["content"]) for r in rep_cal for m in r.payload["messages"])
        self.assertLess(cal_chars, def_chars * 0.6)
        self.assertGreater(len({int(r.payload["max_tokens"]) for r in rep_cal}), 2)

        tree_builder = BUILTIN_PROFILES["coding_branching_tree"]
        fixed_tree = tree_builder(
            StageSpec(
                seq_no=1,
                stage_name="tree_fix",
                node_id="n1",
                profile="coding_branching_tree",
                model="m",
                target_urls=(_stub_endpoint(),),
                num_requests=16,
                prompt_tokens=4000,
                max_tokens=128,
                extra_params={"branch_factor": 2, "branch_depth": 3, "seed": 19},
            )
        )
        varied_tree = tree_builder(
            StageSpec(
                seq_no=1,
                stage_name="tree_var",
                node_id="n1",
                profile="coding_branching_tree",
                model="m",
                target_urls=(_stub_endpoint(),),
                num_requests=16,
                prompt_tokens=4000,
                max_tokens=128,
                extra_params={"branch_factor": 2, "branch_depth": 3, "seed": 19, "input_range_ratio": 0.5},
            )
        )
        shrunk_leaves = [
            (len(v.payload["messages"][0]["content"]), len(f.payload["messages"][0]["content"]))
            for f, v in zip(fixed_tree, varied_tree, strict=True)
            if v.turn_idx == 2 and v.prompt_tokens_est < 3600
        ]
        self.assertTrue(shrunk_leaves)
        for v_len, f_len in shrunk_leaves:
            self.assertLess(v_len, f_len)

    def test_causal_scheduler_fail_closed_exception_and_open_loop_pacing_decoupling(self) -> None:
        spec = StageSpec(
            seq_no=1,
            stage_name="causal_err",
            node_id="n1",
            profile="coding_long_horizon",
            model="m",
            target_urls=(_stub_endpoint(),),
            concurrency=2,
            num_requests=8,
            prompt_tokens=256,
            max_tokens=16,
            extra_params={"sessions": 4, "turns_per_user": 2, "tool_pause_ms": 3000},
        )
        planned = build_coding_long_horizon_requests(spec)

        # 1) httpx causal worker exception cancels sibling tasks & timers immediately
        async def _boom_httpx(seq: int, _req: PlannedRequest) -> bool:
            if seq >= 1:
                raise RuntimeError("strict_routing_abort")
            await asyncio.sleep(0.5)
            return True

        t0 = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "strict_routing_abort"):
            asyncio.run(
                execute_causal_sessions_httpx(
                    planned,
                    conc=2,
                    single_stream=False,
                    stop_ev=threading.Event(),
                    local_stop=threading.Event(),
                    dispatch_http_fn=_boom_httpx,
                )
            )
        self.assertLess(time.monotonic() - t0, 0.35)

        # 2) urllib causal worker exception aborts ThreadPool without waiting 3s timers
        u_calls = 0
        u_lock = threading.Lock()

        def _boom_urllib(_req: PlannedRequest) -> bool:
            nonlocal u_calls
            with u_lock:
                u_calls += 1
                cur = u_calls
            if cur == 2:
                raise RuntimeError("urllib_routing_abort")
            time.sleep(0.05)
            return True

        t1 = time.monotonic()
        with self.assertRaisesRegex(RuntimeError, "urllib_routing_abort"):
            execute_causal_sessions_urllib(
                planned,
                conc=2,
                single_stream=False,
                stop_ev=threading.Event(),
                local_stop=threading.Event(),
                dispatch_barrier_fn=lambda _r: True,
                dispatch_turn_fn=_boom_urllib,
            )
        self.assertLess(time.monotonic() - t1, 0.45)

        # 3) open-loop pre_http_pace_fn sleeps outside http_sem
        pace_active = 0
        peak_pace = 0
        http_active = 0
        peak_http = 0

        async def _run_paced() -> None:
            nonlocal pace_active, peak_pace, http_active, peak_http
            short_reqs = build_coding_long_horizon_requests(
                StageSpec(
                    seq_no=1,
                    stage_name="paced",
                    node_id="n1",
                    profile="coding_long_horizon",
                    model="m",
                    target_urls=(_stub_endpoint(),),
                    concurrency=1,
                    num_requests=4,
                    prompt_tokens=256,
                    max_tokens=16,
                    extra_params={"sessions": 4, "turns_per_user": 1},
                )
            )

            async def _pacer(_seq: int) -> bool:
                nonlocal pace_active, peak_pace
                pace_active += 1
                peak_pace = max(peak_pace, pace_active)
                await asyncio.sleep(0.06)
                pace_active -= 1
                return True

            async def _http(_seq: int, _req: PlannedRequest) -> bool:
                nonlocal http_active, peak_http
                http_active += 1
                peak_http = max(peak_http, http_active)
                await asyncio.sleep(0.005)
                http_active -= 1
                return True

            # Use conc=2 with 4 sessions so pacer concurrency (4) exceeds http_sem (2)
            await execute_causal_sessions_httpx(
                short_reqs,
                conc=2,
                single_stream=False,
                stop_ev=threading.Event(),
                local_stop=threading.Event(),
                dispatch_http_fn=_http,
                pre_http_pace_fn=_pacer,
                max_pace_workers=8,
            )

        asyncio.run(_run_paced())
        self.assertGreater(peak_pace, 2)
        self.assertLessEqual(peak_http, 2)

    def test_urllib_causal_respects_streaming_trace_writer_and_multistage_calibration_guard(self) -> None:
        import gzip
        import io

        from inferbench.adapters.loadgen.resilience import StreamingTraceWriter
        from inferbench.adapters.loadgen.urllib_transport import execute_urllib

        sse_payload = (
            'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
            'data: {"choices":[{"delta":{},"finish_reason":"stop"}],'
            '"usage":{"prompt_tokens":32,"completion_tokens":1}}\n\n'
            "data: [DONE]\n\n"
        ).encode("utf-8")

        class _SSEHandler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                _ = self.rfile.read(int(self.headers.get("Content-Length") or "0"))
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(sse_payload)))
                self.end_headers()
                self.wfile.write(sse_payload)

            def log_message(self, *_args: object) -> None:
                return

        def _assert_streaming_causal(target_url: str) -> None:
            c_spec = StageSpec(
                seq_no=1,
                stage_name="u_causal",
                node_id="n1",
                profile="coding_long_horizon",
                model="m",
                target_urls=(target_url,),
                concurrency=2,
                num_requests=4,
                prompt_tokens=128,
                max_tokens=8,
                extra_params={"sessions": 2, "turns_per_user": 2},
            )
            c_reqs = build_coding_long_horizon_requests(c_spec)
            with tempfile.TemporaryDirectory() as td:
                trace_path = Path(td) / "traces.jsonl.gz"
                with StreamingTraceWriter(trace_path) as writer:
                    mem_traces, _ = execute_urllib(
                        c_reqs,
                        spec=c_spec,
                        stop_ev=threading.Event(),
                        trace_writer=writer,
                    )
                self.assertEqual(mem_traces, [])
                with gzip.open(trace_path, "rt", encoding="utf-8") as gz_fh:
                    lines = [ln for ln in gz_fh.read().splitlines() if ln.strip()]
                self.assertEqual(len(lines), 4)

        loopback = "127.0.0.1"
        try:
            srv = ThreadingHTTPServer((loopback, 0), _SSEHandler)
        except PermissionError:
            srv = None
        if srv is not None:
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                port = int(srv.server_address[1])
                _assert_streaming_causal(_stub_endpoint(host=loopback, port=port))
            finally:
                srv.shutdown()
                srv.server_close()
        else:
            class _FakeSSEResp(io.BytesIO):
                status = 200

            with patch(
                "inferbench.adapters.loadgen.urllib_transport.urllib.request.urlopen",
                side_effect=lambda *_a, **_kw: _FakeSSEResp(sse_payload),
            ):
                _assert_streaming_causal(_stub_endpoint())

        # Multi-stage calibration comparison & NaN guard
        runner = ExperimentStudyRunner(
            repo=None,
            plan=lambda *_a, **_k: {},
            confirm=lambda *_a, **_k: {},
            get_job=lambda _j: {},
        )
        study = Study(study_id="STU-M", name="m", suite_spec=StudySuiteSpec(atoms=["baseline_smoke"]))
        arm = StudyArm(arm_id="A1", study_id="STU-M", wave_id="W1", label="a1", role=ArmRole.CHALLENGER, service_id="s1")
        base_raw = {
            "suite_checksum": study.suite_spec.suite_checksum,
            "hardware_class_fingerprint": "hw-1",
            "semantic_scope": "full",
            "stages": [
                {"stage_name": "01_code", "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.0}}}},
                {"stage_name": "02_cjk", "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 1.6}}}},
            ],
        }
        cand_raw = {
            "suite_checksum": study.suite_spec.suite_checksum,
            "hardware_class_fingerprint": "hw-1",
            "semantic_scope": "full",
            "stages": [
                {"stage_name": "01_code", "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.02}}}},
                {"stage_name": "02_cjk", "metrics": {"extra": {"token_calibration": {"source": "domain_heuristic", "chars_per_token": 1.8}}}},
            ],
        }
        b_enriched = runner._enrich_summary(base_raw, study, arm)
        c_enriched = runner._enrich_summary(cand_raw, study, arm)
        self.assertIn("02_cjk", b_enriched["extra"]["token_calibration_by_stage"])

        guard = ComparabilityGuard()
        res_stage2 = guard.compare(b_enriched, c_enriched, arm_id="A1")
        self.assertTrue(any(w.code == COMPARABILITY_CALIBRATION_MISMATCH and "02_cjk" in w.message for w in res_stage2.warnings))

        nan_cand = {
            "suite_checksum": study.suite_spec.suite_checksum,
            "hardware_class_fingerprint": "hw-1",
            "semantic_scope": "full",
            "token_calibration": {"source": "server_tokenize", "chars_per_token": float("nan")},
        }
        res_nan = guard.compare(b_enriched, nan_cand, arm_id="A1")
        self.assertTrue(
            any(
                w.code == COMPARABILITY_CALIBRATION_MISMATCH and "invalid prompt token calibration" in w.message
                for w in res_nan.warnings
            )
        )

    def test_web_ui_tune_modal_exposes_prompt_calibration_and_zero_override(self) -> None:
        import shutil
        import subprocess

        repo_root = Path(__file__).resolve().parents[2]
        js_path = repo_root / "inferbench" / "interfaces" / "web_ui" / "app-compose-tune.js"
        js_src = js_path.read_text(encoding="utf-8")
        self.assertIn('id="ov-prompt-cal"', js_src)
        self.assertIn("prompt_length_calibration", js_src)
        self.assertLessEqual(len(js_src.splitlines()), 800)

        node_bin = shutil.which("node")
        if not node_bin:
            return
        harness = f"""
const fs = require("fs");
const vm = require("vm");
const elems = new Map();
const sandbox = {{
  state: {{ engine: "auto", atomOverrides: {{}} }},
  ui: {{ qpRecipe: {{ value: "" }} }},
  UTILITY_SINGLE_STAGE_ATOMS: new Set(["env_probe_and_liveness", "cache_cleanup"]),
  esc: (v) => String(v ?? ""),
  $: (id) => elems.get(id) || null,
  getCompatibleEnginesForAtom: () => ["httpx"],
  getAvailableEnginesForMode: () => new Set(["httpx"]),
  resolveAutoEngineForAtom: () => "httpx",
}};
vm.createContext(sandbox);
vm.runInContext(fs.readFileSync({json.dumps(str(js_path))}, "utf8"), sandbox);
const atom = {{
  atom_id: "baseline_smoke",
  stage_templates: [{{ extra_params: {{ input_range_ratio: 0.2 }} }}],
}};
const draft = {{ engine: "", extra: {{ input_range_ratio: 0.2 }}, stages: [] }};
const html = sandbox.buildSharedFieldsHtml(atom, draft);
if (!html.includes('id="ov-prompt-cal"')) throw new Error("missing ov-prompt-cal");
elems.set("ov-prompt-cal", {{ value: "auto" }});
elems.set("ov-in-range", {{ value: "0" }});
elems.set("ov-out-range", {{ value: "0.35" }});
sandbox.readSharedFieldsIntoDraft(atom, draft);
const compact = sandbox.buildCompactSharedExtra(atom, draft);
if (compact.prompt_length_calibration !== "auto") throw new Error("cal not serialized");
if (compact.input_range_ratio !== 0) throw new Error("explicit 0 override lost");
if (compact.output_range_ratio !== 0.35) throw new Error("out ratio mismatch");
"""
        proc = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    # ------------------------------------------------------------------
    # 7. Round-2 Goldfish Regressions ([R2-1]-[R2-5])
    # ------------------------------------------------------------------
    def test_round2_urllib_state_lock_no_deadlock_and_pause_local_stop(self) -> None:
        spec = StageSpec(
            seq_no=1,
            stage_name="r2_urllib_race",
            node_id="n1",
            profile="coding_long_horizon",
            model="m",
            target_urls=(_stub_endpoint(),),
            concurrency=4,
            num_requests=4,
            prompt_tokens=128,
            max_tokens=16,
            extra_params={"sessions": 4, "turns_per_user": 1},
        )
        planned = build_coding_long_horizon_requests(spec)
        race_errors: list[BaseException] = []

        def _exercise_race() -> None:
            try:
                for _ in range(20):
                    execute_causal_sessions_urllib(
                        planned,
                        conc=4,
                        single_stream=False,
                        stop_ev=threading.Event(),
                        local_stop=threading.Event(),
                        dispatch_barrier_fn=lambda _r: True,
                        dispatch_turn_fn=lambda _r: True,
                    )
            except BaseException as exc:  # pragma: no cover - captured for assertion
                race_errors.append(exc)

        th = threading.Thread(target=_exercise_race, daemon=True)
        th.start()
        th.join(timeout=3.0)
        self.assertFalse(th.is_alive(), "execute_causal_sessions_urllib deadlocked on state_lock")
        self.assertEqual(race_errors, [])

        # Non-exception early abort (ok_cont=False) cancels pending timers promptly
        multi_turn = build_coding_long_horizon_requests(
            StageSpec(
                seq_no=1,
                stage_name="r2_urllib_early_stop",
                node_id="n1",
                profile="coding_long_horizon",
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=2,
                num_requests=8,
                prompt_tokens=128,
                max_tokens=16,
                extra_params={"sessions": 4, "turns_per_user": 2, "tool_pause_ms": 3000},
            )
        )
        seen_calls = 0
        c_lock = threading.Lock()

        def _stop_false(_r: PlannedRequest) -> bool:
            nonlocal seen_calls
            with c_lock:
                seen_calls += 1
                cur = seen_calls
            return cur < 2

        t0 = time.monotonic()
        execute_causal_sessions_urllib(
            multi_turn,
            conc=2,
            single_stream=False,
            stop_ev=threading.Event(),
            local_stop=threading.Event(),
            dispatch_barrier_fn=lambda _r: True,
            dispatch_turn_fn=_stop_false,
        )
        self.assertLess(time.monotonic() - t0, 0.45)

        # Contiguous pause wakes promptly on local_stop without waiting 3s tool_pause_ms
        local_stop = threading.Event()
        waker = threading.Timer(0.03, local_stop.set)
        waker.daemon = True
        t1 = time.monotonic()
        waker.start()
        try:
            execute_causal_sessions_urllib(
                multi_turn[:2],
                conc=1,
                single_stream=True,
                stop_ev=threading.Event(),
                local_stop=local_stop,
                dispatch_barrier_fn=lambda _r: True,
                dispatch_turn_fn=lambda _r: True,
            )
        finally:
            waker.cancel()
        self.assertLess(time.monotonic() - t1, 0.45)

    def test_round2_httpx_early_abort_cancels_sleeping_pacer_and_cleans_slots(self) -> None:
        from inferbench.adapters.loadgen import httpx_transport

        reqs = build_coding_long_horizon_requests(
            StageSpec(
                seq_no=1,
                stage_name="r2_httpx_pace_abort",
                node_id="n1",
                profile="coding_long_horizon",
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=2,
                num_requests=3,
                prompt_tokens=128,
                max_tokens=16,
                extra_params={"sessions": 3, "turns_per_user": 1},
            )
        )

        async def _run_non_exc_abort() -> float:
            async def _pace(seq: int) -> bool:
                if seq >= 1:
                    await asyncio.sleep(5.0)
                return True

            async def _http(_seq: int, _req: PlannedRequest) -> bool:
                await asyncio.sleep(0.01)
                return False

            t0 = time.monotonic()
            await execute_causal_sessions_httpx(
                reqs,
                conc=2,
                single_stream=False,
                stop_ev=threading.Event(),
                local_stop=threading.Event(),
                dispatch_http_fn=_http,
                pre_http_pace_fn=_pace,
                max_pace_workers=4,
            )
            cur = asyncio.current_task()
            leftover = [t for t in asyncio.all_tasks() if t is not cur and not t.done()]
            self.assertEqual(leftover, [])
            return time.monotonic() - t0

        self.assertLess(asyncio.run(_run_non_exc_abort()), 0.35)

        # End-to-end execute_httpx causal + open-loop schedule abort cleans paced_slots without 5s hang
        class _DummyTimeout:
            def __init__(self, **_kw: object) -> None:
                pass

        class _DummyLimits:
            def __init__(self, **_kw: object) -> None:
                pass

        class _DummyClient:
            def __init__(self, **_kw: object) -> None:
                pass

            async def __aenter__(self) -> _DummyClient:
                return self

            async def __aexit__(self, *_args: object) -> None:
                return None

        class _DummyHttpxMod:
            Timeout = _DummyTimeout
            Limits = _DummyLimits
            AsyncClient = _DummyClient

        ol_spec = StageSpec(
            seq_no=1,
            stage_name="r2_ol_causal",
            node_id="n1",
            profile="coding_long_horizon",
            model="m",
            target_urls=(_stub_endpoint(),),
            concurrency=2,
            num_requests=6,
            prompt_tokens=128,
            max_tokens=16,
            extra_params={
                "sessions": 3,
                "turns_per_user": 2,
                "request_rate": 0.2,
                "arrival_process": "uniform",
            },
        )
        ol_reqs = build_coding_long_horizon_requests(ol_spec)
        stop_ev = threading.Event()

        async def _fake_send_one(_client: Any, req: PlannedRequest, *_a: Any, **_kw: Any) -> tuple[RequestTraceRecord, int]:
            stop_ev.set()
            return _make_ok_trace(req), 0

        t_ol = time.monotonic()
        with patch.object(httpx_transport, "send_one_httpx", side_effect=_fake_send_one):
            traces, _meta = asyncio.run(
                httpx_transport.execute_httpx(
                    ol_reqs,
                    httpx2_mod=_DummyHttpxMod,
                    spec=ol_spec,
                    stop_ev=stop_ev,
                )
            )
        self.assertLess(time.monotonic() - t_ol, 0.45)
        self.assertGreaterEqual(len(traces), 1)

    def test_round2_resolve_seed_edge_cases_and_sglang_extreme_ratio_clamp(self) -> None:
        from inferbench.adapters.loadgen.profiles._common import resolve_seed

        smoke_builder = BUILTIN_PROFILES["smoke"]
        ref_spec = StageSpec(
            seq_no=1,
            stage_name="s_ref",
            node_id="n1",
            profile="smoke",
            model="m",
            target_urls=(_stub_endpoint(),),
            num_requests=10,
            prompt_tokens=512,
            max_tokens=128,
            extra_params={"seed": 42, "input_range_ratio": 0.4, "output_range_ratio": 0.4},
        )
        ref_max = [r.payload["max_tokens"] for r in smoke_builder(ref_spec)]

        for fallback_seed in ("", "   ", False, True, "not-an-int", None):
            sp = StageSpec(
                seq_no=1,
                stage_name="s_fb",
                node_id="n1",
                profile="smoke",
                model="m",
                target_urls=(_stub_endpoint(),),
                num_requests=10,
                prompt_tokens=512,
                max_tokens=128,
                extra_params={
                    "seed": fallback_seed,
                    "input_range_ratio": 0.4,
                    "output_range_ratio": 0.4,
                    "prompt_length_calibration": "auto",
                },
            )
            self.assertEqual(resolve_seed(sp, 42), 42)
            self.assertEqual([r.payload["max_tokens"] for r in smoke_builder(sp)], ref_max)
            _, cal_meta = calibrate_stage_spec(
                sp,
                resolved_profile="smoke",
                post_json_fn=lambda _u, _b, _h, _t: (200, '{"count": 200}'),
            )
            self.assertIsNotNone(cal_meta)

        sp_zero_int = StageSpec(
            seq_no=1,
            stage_name="s_0",
            node_id="n1",
            profile="smoke",
            model="m",
            target_urls=(_stub_endpoint(),),
            num_requests=10,
            prompt_tokens=512,
            max_tokens=128,
            extra_params={"seed": 0, "input_range_ratio": 0.4, "output_range_ratio": 0.4},
        )
        sp_zero_str = StageSpec(
            seq_no=1,
            stage_name="s_0_str",
            node_id="n1",
            profile="smoke",
            model="m",
            target_urls=(_stub_endpoint(),),
            num_requests=10,
            prompt_tokens=512,
            max_tokens=128,
            extra_params={"seed": "0", "input_range_ratio": 0.4, "output_range_ratio": 0.4},
        )
        self.assertEqual(resolve_seed(sp_zero_int, 42), 0)
        self.assertEqual(resolve_seed(sp_zero_str, 42), 0)
        zero_max = [r.payload["max_tokens"] for r in smoke_builder(sp_zero_int)]
        self.assertEqual(zero_max, [r.payload["max_tokens"] for r in smoke_builder(sp_zero_str)])
        self.assertNotEqual(zero_max, ref_max)

        sgl = SGLangBenchAdapter(runner=None)  # type: ignore[arg-type]
        with tempfile.TemporaryDirectory() as td:
            tok_dir = Path(td) / "tok"
            tok_dir.mkdir()
            out_dir = Path(td) / "out"
            out_dir.mkdir()
            extreme_spec = StageSpec(
                seq_no=1,
                stage_name="s_ext",
                node_id="n1",
                profile="long_context",
                engine=LoadGenEngine.SGLANG_BENCH,
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=2,
                num_requests=4,
                prompt_tokens=1024,
                max_tokens=128,
                extra_params={
                    "tokenizer_path": str(tok_dir),
                    "input_range_ratio": 0.95,
                    "output_range_ratio": 0.95,
                },
            )
            cmd = sgl.build_command(extreme_spec, out_dir=out_dir)
            self.assertEqual(cmd[cmd.index("--random-range-ratio") + 1], "0.05")

    def test_round2_trace_replay_calibration_and_stage_key_disambiguation(self) -> None:
        replay_builder = BUILTIN_PROFILES["conversation_replay"]
        trace_records = [
            {"session_id": "tr_s1", "prompt_tokens": 300, "max_tokens": 48},
            {"session_id": "tr_s1", "prompt_tokens": 500, "max_tokens": 48},
        ]
        tr_def = replay_builder(
            StageSpec(
                seq_no=1,
                stage_name="tr_def",
                node_id="n1",
                profile="conversation_replay",
                model="m",
                target_urls=(_stub_endpoint(),),
                num_requests=6,
                prompt_tokens=400,
                max_tokens=48,
                extra_params={"trace_records": trace_records, "repeat": True, "seed": 7},
            )
        )
        tr_cal = replay_builder(
            StageSpec(
                seq_no=1,
                stage_name="tr_cal",
                node_id="n1",
                profile="conversation_replay",
                model="m",
                target_urls=(_stub_endpoint(),),
                num_requests=6,
                prompt_tokens=400,
                max_tokens=48,
                extra_params={
                    "trace_records": trace_records,
                    "repeat": True,
                    "seed": 7,
                    "_calibrated_chars_per_token": 1.5,
                },
            )
        )
        tr_def_chars = sum(len(m["content"]) for r in tr_def for m in r.payload["messages"])
        tr_cal_chars = sum(len(m["content"]) for r in tr_cal for m in r.payload["messages"])
        self.assertLess(tr_cal_chars, tr_def_chars * 0.5)
        self.assertEqual(len(tr_cal[2].payload["messages"]), 2)

        runner = ExperimentStudyRunner(
            repo=None,
            plan=lambda *_a, **_k: {},
            confirm=lambda *_a, **_k: {},
            get_job=lambda _j: {},
        )
        study = Study(study_id="STU-R2", name="r2", suite_spec=StudySuiteSpec(atoms=["baseline_smoke"]))
        arm = StudyArm(arm_id="A1", study_id="STU-R2", wave_id="W1", label="a1", role=ArmRole.CHALLENGER, service_id="s1")
        guard = ComparabilityGuard()

        # Case 1: seq_no == 0 preserved when stage_name is empty/absent
        b_seq0 = runner._enrich_summary(
            {
                "suite_checksum": study.suite_spec.suite_checksum,
                "hardware_class_fingerprint": "hw-1",
                "semantic_scope": "full",
                "stages": [
                    {"stage_name": "", "seq_no": 0, "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.0}}}},
                    {"stage_name": "", "seq_no": 1, "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.0}}}},
                ],
            },
            study,
            arm,
        )
        c_seq0 = runner._enrich_summary(
            {
                "suite_checksum": study.suite_spec.suite_checksum,
                "hardware_class_fingerprint": "hw-1",
                "semantic_scope": "full",
                "stages": [
                    {"stage_name": "", "seq_no": 0, "metrics": {"extra": {"token_calibration": {"source": "domain_heuristic", "chars_per_token": 1.8}}}},
                    {"stage_name": "", "seq_no": 1, "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.0}}}},
                ],
            },
            study,
            arm,
        )
        self.assertIn("0", b_enriched_map := b_seq0["extra"]["token_calibration_by_stage"])
        self.assertIn("1", b_enriched_map)
        res_seq0 = guard.compare(b_seq0, c_seq0, arm_id="A1")
        self.assertTrue(any(w.code == COMPARABILITY_CALIBRATION_MISMATCH and "stage 0 " in w.message for w in res_seq0.warnings))

        # Case 2: duplicate stage_name entries disambiguated with #{idx} (first stage drift not masked)
        b_dup = runner._enrich_summary(
            {
                "suite_checksum": study.suite_spec.suite_checksum,
                "hardware_class_fingerprint": "hw-1",
                "semantic_scope": "full",
                "stages": [
                    {"stage_name": "dup_probe", "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.0}}}},
                    {"stage_name": "dup_probe", "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.0}}}},
                ],
            },
            study,
            arm,
        )
        c_dup = runner._enrich_summary(
            {
                "suite_checksum": study.suite_spec.suite_checksum,
                "hardware_class_fingerprint": "hw-1",
                "semantic_scope": "full",
                "stages": [
                    {"stage_name": "dup_probe", "metrics": {"extra": {"token_calibration": {"source": "domain_heuristic", "chars_per_token": 1.8}}}},
                    {"stage_name": "dup_probe", "metrics": {"extra": {"token_calibration": {"source": "server_tokenize", "chars_per_token": 3.0}}}},
                ],
            },
            study,
            arm,
        )
        self.assertIn("dup_probe", b_dup["extra"]["token_calibration_by_stage"])
        self.assertIn("dup_probe#1", b_dup["extra"]["token_calibration_by_stage"])
        res_dup = guard.compare(b_dup, c_dup, arm_id="A1")
        self.assertTrue(any(w.code == COMPARABILITY_CALIBRATION_MISMATCH and "stage dup_probe " in w.message for w in res_dup.warnings))

    def test_tokenize_cache_redirect_block_cjk_lang_and_snowball_context_cap(self) -> None:
        from inferbench.adapters.loadgen.token_calibration import (
            clear_tokenize_calibration_cache,
            infer_profile_corpus_domain,
        )

        # 1) corpus_lang="zh-CN" auto-selects "cjk" domain heuristic
        zh_spec = StageSpec(
            seq_no=1,
            stage_name="zh_cal",
            node_id="n1",
            profile="smoke",
            model="m",
            target_urls=(_stub_endpoint(),),
            prompt_tokens=512,
            extra_params={"prompt_length_calibration": "auto", "corpus_lang": "zh-CN"},
        )
        self.assertEqual(infer_profile_corpus_domain("smoke", zh_spec), "cjk")
        _, zh_meta = calibrate_stage_spec(
            zh_spec,
            resolved_profile="smoke",
            post_json_fn=lambda *_a: (404, "not found"),
        )
        assert zh_meta is not None
        self.assertEqual(zh_meta["domain"], "cjk")
        self.assertEqual(zh_meta["chars_per_token"], 1.8)

        # 2) In-memory opener check: TTL cache avoids redundant HTTP probes across stages,
        #    and _NoRedirectHandler blocks HTTP 302 without leaking Authorization headers.
        import email.message
        import io
        import urllib.error
        import urllib.request

        from inferbench.adapters.loadgen import token_calibration as tc_mod

        self.assertIsNone(
            tc_mod._NoRedirectHandler().redirect_request(None, None, 302, "Found", {}, "http://evil.invalid")
        )
        clear_tokenize_calibration_cache()
        tok_hits = 0

        class _FakeResp:
            def __init__(self, status: int, data: bytes) -> None:
                self.status = status
                self._fp = io.BytesIO(data)

            def read(self, n: int = -1) -> bytes:
                return self._fp.read(n)

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_e: object) -> None:
                self._fp.close()

        class _FakeOpener:
            def open(self, req: urllib.request.Request, timeout: float = 2.0) -> _FakeResp:
                nonlocal tok_hits
                _ = timeout
                if "/redir/" in req.full_url:
                    hdrs = email.message.Message()
                    hdrs["Location"] = "http://evil.invalid/steal"
                    raise urllib.error.HTTPError(req.full_url, 302, "Found", hdrs, io.BytesIO(b""))
                tok_hits += 1
                return _FakeResp(200, b'{"count": 240}')

        with patch.object(tc_mod, "_TOKENIZE_OPENER", _FakeOpener()):
            s_cache = StageSpec(
                seq_no=1,
                stage_name="s_c1",
                node_id="n1",
                profile="smoke",
                model="m-cache",
                target_urls=(_stub_endpoint(),),
                prompt_tokens=1024,
                extra_params={"prompt_length_calibration": "auto", "api_key": "sec-k"},
            )
            _, m1 = calibrate_stage_spec(s_cache, resolved_profile="smoke")
            _, m2 = calibrate_stage_spec(s_cache, resolved_profile="smoke")
            assert m1 is not None and m2 is not None
            self.assertEqual(tok_hits, 1)
            self.assertNotIn("cached", m1)
            self.assertTrue(m2.get("cached"))

            s_redir = StageSpec(
                seq_no=2,
                stage_name="s_redir",
                node_id="n1",
                profile="smoke",
                model="m-redir",
                target_urls=(_stub_endpoint(suffix="/redir"),),
                prompt_tokens=1024,
                extra_params={"prompt_length_calibration": "auto", "api_key": "sec-k"},
            )
            _, m_redir = calibrate_stage_spec(s_redir, resolved_profile="smoke")
            assert m_redir is not None
            self.assertEqual(m_redir["source"], "domain_heuristic")
            self.assertEqual(m_redir["fallback_reason"], "HTTP_302")
        clear_tokenize_calibration_cache()

        # 3) Snowball mode safely handles invalid turn_delta_tokens and clamps to max_context_tokens
        capped_reqs = build_coding_long_horizon_requests(
            StageSpec(
                seq_no=1,
                stage_name="lh_cap",
                node_id="n1",
                profile="coding_long_horizon",
                model="m",
                target_urls=(_stub_endpoint(),),
                concurrency=1,
                num_requests=6,
                prompt_tokens=512,
                max_tokens=64,
                extra_params={
                    "sessions": 1,
                    "turns_per_user": 6,
                    "context_growth_mode": "snowball",
                    "turn_delta_tokens": "not-a-number",
                    "max_context_tokens": 900,
                },
            )
        )
        self.assertEqual(len(capped_reqs), 6)
        for req in capped_reqs:
            msgs = req.payload["messages"]
            self.assertEqual(msgs[0]["role"], "system")
            self.assertEqual(msgs[-1]["role"], "user")
            for m_idx in range(1, len(msgs)):
                expected_role = "user" if m_idx % 2 == 1 else "assistant"
                self.assertEqual(msgs[m_idx]["role"], expected_role)
            self.assertLessEqual(req.prompt_tokens_est, 900)


if __name__ == "__main__":
    unittest.main()
