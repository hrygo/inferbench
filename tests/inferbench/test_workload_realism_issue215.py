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
            for adapter, fname in ((vllm, "vllm_bench_result.json"), (sgl, "sglang_bench_result.jsonl")):
                cmd = adapter.build_command(asym_spec, out_dir=out_dir)
                self.assertIn("--random-range-ratio", cmd)
                val = cmd[cmd.index("--random-range-ratio") + 1]
                self.assertEqual(val, "0.45")
                self.assertNotIn("{", val)
                (out_dir / fname).write_text(
                    json.dumps({"num_prompts": 8, "completed": 8, "duration": 1.0, "output_throughput": 120.0}),
                    encoding="utf-8",
                )
                norm = adapter.parse_output(asym_spec, stdout="", out_dir=out_dir, wall_sec=1.0)
                self.assertEqual(norm.extra.get("effective_random_range_ratio"), 0.45)
                warnings = norm.extra.get("warnings")
                self.assertTrue(isinstance(warnings, list) and len(warnings) == 1)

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


if __name__ == "__main__":
    unittest.main()
