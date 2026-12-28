"""Offline regression tests for single-stream (concurrency=1) coding & benchmark atoms."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.analysis.report_renderer import ReportRenderer
from inferbench.adapters.loadgen import httpx_engine, httpx_transport
from inferbench.adapters.loadgen.external.base import _apply_external_evidence_lineage
from inferbench.adapters.loadgen.external.evalscope_adapter import EvalScopeAdapter
from inferbench.adapters.loadgen.external.sglang_bench_adapter import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.vllm_bench_adapter import VLLMBenchAdapter
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen, PlannedRequest
from inferbench.adapters.loadgen.profiles.atomic_profiles import (
    build_coding_branching_tree_requests,
    build_prefix_cold_warm_requests,
)
from inferbench.adapters.loadgen.profiles.coding_long_horizon import build_coding_long_horizon_requests
from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator, aggregate_bench_result
from inferbench.application.atom_catalog import (
    ATOM_CATALOG,
    CONCURRENCY_SWEEPABLE_ATOMS,
    compose_experiment_spec,
)
from inferbench.application.insight_extractors import (
    extract_cold_warm_speedup,
    extract_single_stream_tps,
)
from inferbench.domain.models import (
    LoadGenEngine,
    LoadMode,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
)
from inferbench.interfaces.cli.main import main as cli_main
from inferbench.ports.analysis import AnalysisReport

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"
_TARGET_URL = "http://127.0.0.1:8000"

TARGET_8_ATOMS = (
    "baseline_smoke",
    "goodput_concurrency_sweep",
    "context_length_ladder",
    "prefix_cold_warm_pair",
    "reasoning_cot_asymmetric",
    "coding_multiturn_session",
    "coding_branching_tree",
    "spec_decode_code_edit",
)


class TestSingleStreamComposition(unittest.TestCase):
    def test_single_stream_intensity_across_all_8_atoms_and_recipes(self) -> None:
        self.assertEqual(CONCURRENCY_SWEEPABLE_ATOMS, frozenset(TARGET_8_ATOMS))

        spec = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=TARGET_8_ATOMS,
            intensity="single_stream",
            engine="httpx",
        )
        stages = spec["stages"]
        for st in stages:
            self.assertEqual(st["concurrency"], 1, st["stage_name"])
            self.assertTrue(st["extra_params"].get("single_stream"), st["stage_name"])

        by_atom: dict[str, list[dict[str, Any]]] = {}
        for st in stages:
            by_atom.setdefault(st["extra_params"]["atom_id"], []).append(st)

        # Pure concurrency ladder atoms fold into a single c=1 stage.
        self.assertEqual(len(by_atom["goodput_concurrency_sweep"]), 1)
        self.assertTrue(by_atom["goodput_concurrency_sweep"][0]["stage_name"].endswith("_goodput_c1"))
        self.assertEqual(len(by_atom["spec_decode_code_edit"]), 1)
        self.assertTrue(by_atom["spec_decode_code_edit"][0]["stage_name"].endswith("_spec_c1"))

        # Multi-template orthogonal atoms keep all sub-stages locked to c=1.
        self.assertEqual(len(by_atom["prefix_cold_warm_pair"]), 2)
        self.assertEqual(len(by_atom["context_length_ladder"]), 4)

        # coding_multiturn_session defaults tool_pause_ms=0 at c=1, preserving explicit override.
        self.assertEqual(by_atom["coding_multiturn_session"][0]["extra_params"]["tool_pause_ms"], 0)
        custom_pause = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("coding_multiturn_session",),
            intensity="single_stream",
            overrides={"coding_multiturn_session": {"extra_params": {"tool_pause_ms": 180}}},
        )
        self.assertEqual(custom_pause["stages"][0]["extra_params"]["tool_pause_ms"], 180)

        # Full recipes keep env_probe untouched and lock all benchmark stages to c=1.
        for rid in ("coding_agent_full_suite", "production_goodput_sizing"):
            r_spec = compose_experiment_spec(
                node_id="node-ss",
                recipe_id=rid,
                intensity="single_stream",
                engine="httpx",
            )
            self.assertEqual(r_spec["stages"][0]["profile"], "env_probe")
            for st in r_spec["stages"][1:]:
                self.assertEqual(st["concurrency"], 1, f"{rid}:{st['stage_name']}")
                self.assertTrue(st["extra_params"].get("single_stream"))

    def test_concurrency_steps_expansion_and_heavy_lock(self) -> None:
        # spec_c1 stays c=1 under heavy intensity and preserves stage_label.
        spec_heavy = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("spec_decode_code_edit",),
            intensity="heavy",
            engine="httpx",
        )
        self.assertEqual(spec_heavy["stages"][0]["concurrency"], 1)
        self.assertEqual(spec_heavy["stages"][0]["stage_label"], "低并发档")
        self.assertEqual(ATOM_CATALOG["spec_decode_code_edit"].stage_templates[0].allow_concurrency_scaling, False)

        # All 8 atoms support concurrency_steps=[1, 4] even under intensity="heavy".
        for atom_id in TARGET_8_ATOMS:
            composed = compose_experiment_spec(
                node_id="node-ss",
                atom_ids=(atom_id,),
                intensity="heavy",
                engine="httpx",
                overrides={atom_id: {"concurrency_steps": [1, 4]}},
            )
            concs = [st["concurrency"] for st in composed["stages"]]
            if atom_id == "prefix_cold_warm_pair":
                self.assertEqual(concs, [1, 1, 4, 4])
                phases = [st["extra_params"]["phase"] for st in composed["stages"]]
                self.assertEqual(phases, ["cold", "warm", "cold", "warm"])
            elif atom_id == "context_length_ladder":
                self.assertEqual(concs, [1, 1, 1, 1, 4, 4, 4, 4])
            else:
                self.assertEqual(concs, [1, 4], atom_id)
            self.assertTrue(composed["stages"][0]["extra_params"].get("single_stream"), atom_id)

        # context_lengths combines with concurrency_steps cleanly.
        combo = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("context_length_ladder",),
            intensity="single_stream",
            engine="httpx",
            overrides={"context_length_ladder": {"context_lengths": [4096, 16384], "concurrency_steps": [1, 4]}},
        )
        self.assertEqual(
            [(s["prompt_tokens"], s["concurrency"]) for s in combo["stages"]],
            [(4096, 1), (16384, 1), (4096, 4), (16384, 4)],
        )

        # Single-element concurrency_steps=[1] preserves orthogonal stage suffixes.
        pcw_c1 = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("prefix_cold_warm_pair",),
            intensity="heavy",
            overrides={"prefix_cold_warm_pair": {"concurrency_steps": [1]}},
        )
        self.assertEqual(
            [s["stage_name"] for s in pcw_c1["stages"]],
            ["01_prefix_cold", "02_prefix_warm"],
        )
        self.assertEqual([s["concurrency"] for s in pcw_c1["stages"]], [1, 1])

        # Explicitly passing concurrency_steps under single_stream keeps all steps instead of folding.
        gp_steps = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("goodput_concurrency_sweep",),
            intensity="single_stream",
            overrides={"goodput_concurrency_sweep": {"concurrency_steps": [1, 4]}},
        )
        self.assertEqual([s["concurrency"] for s in gp_steps["stages"]], [1, 4])

    def test_review_fixes_override_precedence_seed_isolation_and_single_high_conc(self) -> None:
        # [1] Conflicting top-level concurrency alongside concurrency_steps must not collapse steps.
        ov_steps = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("coding_multiturn_session",),
            intensity="standard",
            overrides={"coding_multiturn_session": {"concurrency": 6, "concurrency_steps": [1, 4]}},
        )
        self.assertEqual([s["concurrency"] for s in ov_steps["stages"]], [1, 4])
        self.assertTrue(ov_steps["stages"][0]["extra_params"].get("single_stream"))
        self.assertEqual(ov_steps["stages"][0]["extra_params"].get("tool_pause_ms"), 0)

        # [3] prefix_cold_warm_pair concurrency_steps=[1, 4] isolates seeds per concurrency step
        # while keeping cold/warm paired on the same seed, and never leaks _step_seed_offset.
        pcw = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("prefix_cold_warm_pair",),
            intensity="standard",
            overrides={"prefix_cold_warm_pair": {"concurrency_steps": [1, 4]}},
        )
        c1_cold, c1_warm, c4_cold, c4_warm = pcw["stages"]
        for st in pcw["stages"]:
            self.assertNotIn("_step_seed_offset", st["extra_params"])
        s_c1_cold = c1_cold["extra_params"].get("seed", 42)
        s_c1_warm = c1_warm["extra_params"].get("seed", 42)
        s_c4_cold = c4_cold["extra_params"].get("seed", 42)
        s_c4_warm = c4_warm["extra_params"].get("seed", 42)
        self.assertEqual(s_c1_cold, s_c1_warm)
        self.assertEqual(s_c4_cold, s_c4_warm)
        self.assertNotEqual(s_c1_cold, s_c4_cold)
        r_c1 = build_prefix_cold_warm_requests(
            StageSpec(
                seq_no=1,
                stage_name=c1_cold["stage_name"],
                node_id="node-ss",
                profile="prefix_cold_warm",
                model="m",
                concurrency=1,
                num_requests=2,
                prompt_tokens=256,
                max_tokens=16,
                target_urls=(_TARGET_URL,),
                extra_params=c1_cold["extra_params"],
            )
        )
        r_c4 = build_prefix_cold_warm_requests(
            StageSpec(
                seq_no=3,
                stage_name=c4_cold["stage_name"],
                node_id="node-ss",
                profile="prefix_cold_warm",
                model="m",
                concurrency=4,
                num_requests=2,
                prompt_tokens=256,
                max_tokens=16,
                target_urls=(_TARGET_URL,),
                extra_params=c4_cold["extra_params"],
            )
        )
        p_c1 = {r.payload["messages"][0]["content"] for r in r_c1}
        p_c4 = {r.payload["messages"][0]["content"] for r in r_c4}
        self.assertTrue(p_c1.isdisjoint(p_c4))

        # [3] extract_cold_warm_speedup does not mismatch c=1 cold against c=4 warm when c=4 cold_count==0.
        cw_res = extract_cold_warm_speedup(
            [
                {
                    "stage_name": "01_prefix_cold_c1",
                    "metrics": {
                        "ttft_cold_p95_ms": 1000.0,
                        "extra": {"cold_warm_evidence": {"cold_count": 4, "warm_count": 0}},
                    },
                },
                {
                    "stage_name": "02_prefix_warm_c1",
                    "metrics": {
                        "ttft_warm_p95_ms": 250.0,
                        "extra": {"cold_warm_evidence": {"cold_count": 0, "warm_count": 4}},
                    },
                },
                {
                    "stage_name": "03_prefix_cold_c4",
                    "metrics": {
                        "ttft_cold_p95_ms": 9999.0,
                        "extra": {"cold_warm_evidence": {"cold_count": 0, "warm_count": 4}},
                    },
                },
                {
                    "stage_name": "04_prefix_warm_c4",
                    "metrics": {
                        "ttft_warm_p95_ms": 100.0,
                        "extra": {"cold_warm_evidence": {"cold_count": 0, "warm_count": 4}},
                    },
                },
            ]
        )
        self.assertEqual(cw_res["cold_vs_warm_speedup"], 4.0)

        # [3] Single-element high concurrency_steps=[16] scales num_requests for all templates.
        ctx_16 = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("context_length_ladder",),
            intensity="standard",
            overrides={"context_length_ladder": {"concurrency_steps": [16]}},
        )
        for st in ctx_16["stages"]:
            self.assertEqual(st["concurrency"], 16)
            self.assertGreaterEqual(st["num_requests"], 32, st["stage_name"])


class TestSingleStreamExecutionSemantics(unittest.TestCase):
    def test_coding_long_horizon_single_stream_session_order(self) -> None:
        spec = StageSpec(
            seq_no=1,
            stage_name="01_coding_c1",
            node_id="node-ss",
            profile="coding_long_horizon",
            model="m",
            concurrency=1,
            num_requests=8,
            prompt_tokens=256,
            max_tokens=32,
            target_urls=(_TARGET_URL,),
            extra_params={"turns_per_user": 4, "tool_pause_ms": 0},
        )
        reqs = build_coding_long_horizon_requests(spec)
        self.assertEqual(
            [(r.user_id, r.turn_idx) for r in reqs],
            [
                ("coding_session_000", 0),
                ("coding_session_000", 1),
                ("coding_session_000", 2),
                ("coding_session_000", 3),
                ("coding_session_001", 0),
                ("coding_session_001", 1),
                ("coding_session_001", 2),
                ("coding_session_001", 3),
            ],
        )
        self.assertTrue(all(r.extra.get("single_stream") is True for r in reqs))

        # Explicit sessions splits evenly and still runs each session continuously.
        spec_explicit = StageSpec(
            seq_no=1,
            stage_name="01_coding_c1_explicit",
            node_id="node-ss",
            profile="coding_long_horizon",
            model="m",
            concurrency=1,
            num_requests=5,
            prompt_tokens=256,
            max_tokens=32,
            target_urls=(_TARGET_URL,),
            extra_params={"sessions": 2, "turns_per_user": 4},
        )
        reqs_explicit = build_coding_long_horizon_requests(spec_explicit)
        self.assertEqual(
            [(r.user_id, r.turn_idx) for r in reqs_explicit],
            [
                ("coding_session_000", 0),
                ("coding_session_000", 1),
                ("coding_session_000", 2),
                ("coding_session_001", 0),
                ("coding_session_001", 1),
            ],
        )

    def test_urllib_causal_worker_drains_session_and_branch_without_interleaving(self) -> None:
        order: list[str] = []
        order_lock = threading.Lock()

        class _FakeResp:
            status = 200

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":4}}\n'
                yield b"data: [DONE]\n"

        def _make_urlopen(tag_map: dict[str, str]):
            def _fake_urlopen(http_req: Any, timeout: float = 10.0) -> _FakeResp:
                body = json.loads(http_req.data.decode("utf-8"))
                content = body["messages"][0]["content"]
                with order_lock:
                    order.append(tag_map[content])
                return _FakeResp()

            return _fake_urlopen

        coding_spec = StageSpec(
            seq_no=1,
            stage_name="01_coding_c1",
            node_id="node-ss",
            profile="coding_long_horizon",
            model="m",
            concurrency=1,
            num_requests=6,
            prompt_tokens=128,
            max_tokens=16,
            target_urls=(_TARGET_URL,),
            extra_params={"turns_per_user": 3, "tool_pause_ms": 0},
        )
        coding_reqs = build_coding_long_horizon_requests(coding_spec)
        coding_tags = {r.payload["messages"][0]["content"]: f"{r.user_id}:t{r.turn_idx}" for r in coding_reqs}
        orig_urlopen = httpx_engine.urllib.request.urlopen
        httpx_engine.urllib.request.urlopen = _make_urlopen(coding_tags)  # type: ignore[assignment]
        try:
            engine = HttpxAsyncLoadGen({"coding_long_horizon": build_coding_long_horizon_requests})
            traces, _meta = engine._execute_urllib(
                coding_reqs,
                spec=coding_spec,
                stop_ev=threading.Event(),
            )
        finally:
            httpx_engine.urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]
        self.assertEqual(len(traces), 6)
        self.assertEqual(
            order,
            [
                "coding_session_000:t0",
                "coding_session_000:t1",
                "coding_session_000:t2",
                "coding_session_001:t0",
                "coding_session_001:t1",
                "coding_session_001:t2",
            ],
        )

        # Branching tree runs root barrier first, then finishes each branch before moving on.
        order.clear()
        tree_spec = StageSpec(
            seq_no=1,
            stage_name="01_tree_c1",
            node_id="node-ss",
            profile="coding_branching_tree",
            model="m",
            concurrency=1,
            num_requests=6,
            prompt_tokens=128,
            max_tokens=16,
            target_urls=(_TARGET_URL,),
            extra_params={"branch_factor": 2, "branch_depth": 3},
        )
        tree_reqs = build_coding_branching_tree_requests(tree_spec)
        tree_tags = {r.payload["messages"][0]["content"]: r.req_id for r in tree_reqs}
        httpx_engine.urllib.request.urlopen = _make_urlopen(tree_tags)  # type: ignore[assignment]
        try:
            engine = HttpxAsyncLoadGen({"coding_branching_tree": build_coding_branching_tree_requests})
            traces, _meta = engine._execute_urllib(
                tree_reqs,
                spec=tree_spec,
                stop_ev=threading.Event(),
            )
        finally:
            httpx_engine.urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]
        self.assertEqual(len(traces), 6)
        self.assertEqual(order[0], "tree_b0_d0_000")
        # After root barrier, remaining requests for branch 1 finish continuously and branch 0 finishes continuously.
        groups_after_root = [rid.split("_")[1] for rid in order[1:]]
        transitions = sum(1 for a, b in zip(groups_after_root, groups_after_root[1:], strict=False) if a != b)
        self.assertEqual(transitions, 1, order)

    def test_httpx_causal_worker_drains_session_without_interleaving(self) -> None:
        order: list[str] = []

        class _FakeStreamResp:
            status_code = 200

            async def __aenter__(self) -> _FakeStreamResp:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":3}}'
                yield "data: [DONE]"

        class _FakeAsyncClient:
            def __init__(self, timeout: Any = None, limits: Any = None) -> None:
                pass

            async def __aenter__(self) -> _FakeAsyncClient:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            def stream(self, method: str, url: str, json: dict[str, Any], headers: dict[str, str]) -> _FakeStreamResp:
                order.append(json["messages"][0]["content"])
                return _FakeStreamResp()

        class _FakeHttpx2:
            Timeout = staticmethod(lambda **kw: kw)
            Limits = staticmethod(lambda **kw: kw)
            AsyncClient = _FakeAsyncClient

        planned = [
            PlannedRequest(
                req_id=f"{sess}_t{turn}",
                template_id="coding_long_horizon_snowball",
                worker_url=_TARGET_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": f"{sess}:t{turn}"}]},
                prompt_tokens_est=128,
                user_id=sess,
                turn_idx=turn,
                causal_group_key=sess,
            )
            for turn in range(3)
            for sess in ("s0", "s1")
        ]
        spec = StageSpec(
            seq_no=1,
            stage_name="01_coding_c1",
            node_id="node-ss",
            profile="coding_long_horizon",
            model="m",
            concurrency=1,
            num_requests=6,
            target_urls=(_TARGET_URL,),
        )
        traces, _meta = asyncio.run(
            httpx_transport.execute_httpx(
                planned,
                httpx2_mod=_FakeHttpx2,
                spec=spec,
                stop_ev=threading.Event(),
            )
        )
        self.assertEqual(len(traces), 6)
        self.assertEqual(order, ["s0:t0", "s0:t1", "s0:t2", "s1:t0", "s1:t1", "s1:t2"])

    def test_multi_concurrency_causal_workers_preserve_round_robin_interleaving(self) -> None:
        # [2] When concurrency > 1 and sessions > concurrency, both transports interleave turns.
        httpx_order: list[str] = []

        class _FakeStreamResp:
            status_code = 200

            async def __aenter__(self) -> _FakeStreamResp:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            async def aiter_lines(self):
                yield 'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":2}}'
                yield "data: [DONE]"

        class _FakeAsyncClient:
            def __init__(self, timeout: Any = None, limits: Any = None) -> None:
                pass

            async def __aenter__(self) -> _FakeAsyncClient:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

            def stream(self, method: str, url: str, json: dict[str, Any], headers: dict[str, str]) -> _FakeStreamResp:
                httpx_order.append(json["messages"][0]["content"])
                return _FakeStreamResp()

        class _FakeHttpx2:
            Timeout = staticmethod(lambda **kw: kw)
            Limits = staticmethod(lambda **kw: kw)
            AsyncClient = _FakeAsyncClient

        planned = [
            PlannedRequest(
                req_id=f"{sess}_t{turn}",
                template_id="coding_long_horizon_snowball",
                worker_url=_TARGET_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": f"{sess}:t{turn}"}]},
                prompt_tokens_est=64,
                user_id=sess,
                turn_idx=turn,
                causal_group_key=sess,
            )
            for turn in range(3)
            for sess in ("s0", "s1", "s2", "s3")
        ]
        spec = StageSpec(
            seq_no=1,
            stage_name="01_coding_c2",
            node_id="node-ss",
            profile="coding_long_horizon",
            model="m",
            concurrency=2,
            num_requests=12,
            target_urls=(_TARGET_URL,),
        )
        traces, _meta = asyncio.run(
            httpx_transport.execute_httpx(
                planned,
                httpx2_mod=_FakeHttpx2,
                spec=spec,
                stop_ev=threading.Event(),
            )
        )
        self.assertEqual(len(traces), 12)
        self.assertEqual({item.split(":")[0] for item in httpx_order[:4]}, {"s0", "s1", "s2", "s3"})
        self.assertTrue(all(item.endswith(":t0") for item in httpx_order[:4]), httpx_order)

        urllib_order: list[str] = []
        u_lock = threading.Lock()
        barrier = threading.Barrier(2, timeout=2.0)

        class _FakeResp:
            status = 200

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":2}}\n'
                yield b"data: [DONE]\n"

        def _fake_urlopen(http_req: Any, timeout: float = 10.0) -> _FakeResp:
            body = json.loads(http_req.data.decode("utf-8"))
            tag = body["messages"][0]["content"]
            with u_lock:
                urllib_order.append(tag)
                count = len(urllib_order)
            if count <= 2:
                with contextlib.suppress(threading.BrokenBarrierError):
                    barrier.wait()
            return _FakeResp()

        orig_urlopen = httpx_engine.urllib.request.urlopen
        httpx_engine.urllib.request.urlopen = _fake_urlopen  # type: ignore[assignment]
        try:
            engine = HttpxAsyncLoadGen({"coding_long_horizon": lambda _s: planned})
            u_traces, _meta = engine._execute_urllib(
                planned,
                spec=spec,
                stop_ev=threading.Event(),
            )
        finally:
            httpx_engine.urllib.request.urlopen = orig_urlopen  # type: ignore[assignment]
        self.assertEqual(len(u_traces), 12)
        self.assertEqual({item.split(":")[0] for item in urllib_order[:4]}, {"s0", "s1", "s2", "s3"})
        self.assertTrue(all(item.endswith(":t0") for item in urllib_order[:4]), urllib_order)


class TestSingleStreamMetricsAndAdapters(unittest.TestCase):
    def test_httpx_aggregate_and_insight_extractor_and_report(self) -> None:
        spec = StageSpec(
            seq_no=1,
            stage_name="01_coding_c1",
            node_id="node-ss",
            profile="coding_long_horizon",
            concurrency=1,
            num_requests=2,
            prompt_tokens=2000,
            max_tokens=100,
        )
        traces = [
            RequestTraceRecord(
                req_id="r1",
                ts_start_ns=1_000_000_000,
                ts_end_ns=3_000_000_000,
                template_id="coding_long_horizon_snowball",
                prompt_sha256="a",
                prompt_tokens=2000,
                completion_tokens=100,
                ttft_ms=500.0,
                tpot_ms=20.0,
                itl_ms=20.0,
                e2e_ms=2000.0,
            ),
            RequestTraceRecord(
                req_id="r2",
                ts_start_ns=4_000_000_000,
                ts_end_ns=6_000_000_000,
                template_id="coding_long_horizon_snowball",
                prompt_sha256="b",
                prompt_tokens=2000,
                completion_tokens=100,
                ttft_ms=250.0,
                tpot_ms=25.0,
                itl_ms=25.0,
                e2e_ms=2000.0,
            ),
        ]
        norm = HttpxAsyncLoadGen._aggregate(spec=spec, traces=traces, wall_sec=5.0, meta={})
        self.assertEqual(norm.single_stream_tps, 45.0)
        ss = norm.extra["single_stream_summary"]
        self.assertEqual(ss["concurrency"], 1)
        self.assertEqual(ss["decode_tps"], 45.0)
        self.assertEqual(ss["e2e_output_tps"], 40.0)
        self.assertEqual(ss["active_output_tps"], 50.0)
        self.assertEqual(ss["prefill_tps_p50"], 6000.0)
        self.assertEqual(ss["ttft_p50_ms"], 375.0)
        self.assertEqual(ss["tpot_p50_ms"], 22.5)

        # extract_single_stream_tps prefers concurrency=1 stage over higher-concurrency stage.
        insights = extract_single_stream_tps(
            [
                {
                    "stage_name": "01_spec_c1",
                    "metrics": {
                        "concurrency": 1,
                        "single_stream_tps": 45.0,
                        "extra": {"single_stream_summary": {"prefill_tps_p50": 6000.0}},
                    },
                },
                {
                    "stage_name": "02_spec_c8",
                    "metrics": {
                        "concurrency": 8,
                        "single_stream_tps": 99.0,
                    },
                },
            ]
        )
        self.assertEqual(insights["single_stream_tps_max"], 45.0)
        self.assertEqual(insights["single_stream_prefill_tps_max"], 6000.0)

        report = AnalysisReport(
            title="Single Stream Report",
            generated_at="2026-12-28T00:00:00+00:00",
            bundle_format="inferbench.mirror.v2",
            perf_comparisons=(
                {
                    "run_id": "run_ss_01",
                    "verdict": "PASS",
                    "ttft_p95_ms": 500.0,
                    "tpot_p95_ms": 25.0,
                    "agg_output_tps": 40.0,
                    "atomic_insights": insights,
                },
            ),
            overall_verdict="PASS",
        )
        md = ReportRenderer().render_markdown(report)
        html = ReportRenderer().render_html(report)
        # [5] Single-insight report uses ': ' separator without stray leading comma.
        self.assertIn("Atomic Insights: SingleStream=45.0 tok/s", md)
        self.assertNotIn("Atomic Insights:,", md)
        self.assertIn("<strong>Atomic Insights</strong>: SingleStream=45.0 tok/s", html)
        self.assertNotIn("</strong>,", html)

    def test_live_accumulator_active_output_tps_not_inflated_above_reservoir_cap(self) -> None:
        # [4] 12,000 requests exceed BoundedReservoir(10_000); total_e2e_ms prevents 1.2x inflation.
        spec = StageSpec(
            seq_no=1,
            stage_name="01_soak_c1",
            node_id="node-ss",
            profile="soak_endurance",
            concurrency=1,
            num_requests=12_000,
            prompt_tokens=1000,
            max_tokens=100,
        )
        acc = LiveAccumulator(duration_sec=0.0, window_sec=60.0, total_est=12_000, progress_cb=None)
        for i in range(12_000):
            acc.record(
                RequestTraceRecord(
                    req_id=f"r_{i}",
                    ts_start_ns=i * 2_000_000_000,
                    ts_end_ns=i * 2_000_000_000 + 2_000_000_000,
                    template_id="soak",
                    prompt_sha256="a",
                    prompt_tokens=1000,
                    completion_tokens=100,
                    ttft_ms=250.0,
                    tpot_ms=20.0,
                    itl_ms=20.0,
                    e2e_ms=2000.0,
                )
            )
        norm = aggregate_bench_result(spec=spec, traces=[], wall_sec=24_000.0, meta={}, stream_stats=acc)
        ss = norm.extra["single_stream_summary"]
        self.assertEqual(ss["active_output_tps"], 50.0)
        self.assertEqual(ss["e2e_output_tps"], 50.0)
        self.assertEqual(ss["prefill_tps_p50"], 4000.0)

    def test_external_adapters_emit_single_stream_metrics(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            spec = StageSpec(
                seq_no=1,
                stage_name="01_ext_c1",
                node_id="node-ss",
                profile="long_context",
                model="m",
                concurrency=1,
                num_requests=2,
                prompt_tokens=1024,
                max_tokens=128,
                target_urls=(_TARGET_URL,),
                extra_params={"allow_tokenizer_download": True},
            )

            ev_summary = {
                "Success Requests": 2,
                "Failed Requests": 0,
                "Total Requests": 2,
                "Test Duration (s)": 4.0,
                "Output Throughput (tok/s)": 50.0,
                "Average time per output token (ms)": 20.0,
            }
            ev_norm = EvalScopeAdapter(runner=None).parse_output(  # type: ignore[arg-type]
                spec, stdout=json.dumps(ev_summary), out_dir=out_dir, wall_sec=4.0
            )
            ev_final = _apply_external_evidence_lineage(ev_norm, spec=spec, traces=(), trace_source="")
            self.assertEqual(ev_final.single_stream_tps, 50.0)
            self.assertEqual(ev_final.extra["single_stream_summary"]["decode_tps"], 50.0)

            sg_summary = {
                "completed": 2,
                "failed": 0,
                "num_prompts": 2,
                "duration": 4.0,
                "output_throughput": 42.0,
                "median_tpot_ms": 25.0,
                "median_ttft_ms": 300.0,
            }
            sg_norm = SGLangBenchAdapter(runner=None).parse_output(  # type: ignore[arg-type]
                spec, stdout=json.dumps(sg_summary), out_dir=out_dir, wall_sec=4.0
            )
            sg_traces = (
                RequestTraceRecord(
                    req_id="sg_0",
                    ts_start_ns=1,
                    ts_end_ns=2,
                    template_id="long_context",
                    prompt_sha256="",
                    prompt_tokens=1024,
                    completion_tokens=100,
                    ttft_ms=300.0,
                    tpot_ms=20.0,
                ),
            )
            sg_final = _apply_external_evidence_lineage(
                sg_norm, spec=spec, traces=sg_traces, trace_source="sglang_bench_detailed"
            )
            self.assertEqual(sg_final.single_stream_tps, 50.0)
            self.assertEqual(sg_final.extra["single_stream_summary"]["concurrency"], 1)

            vl_summary = {
                "completed": 2,
                "failed": 0,
                "num_prompts": 2,
                "duration": 4.0,
                "output_throughput": 33.3,
            }
            vl_norm = VLLMBenchAdapter(runner=None).parse_output(  # type: ignore[arg-type]
                spec, stdout=json.dumps(vl_summary), out_dir=out_dir, wall_sec=4.0
            )
            vl_final = _apply_external_evidence_lineage(vl_norm, spec=spec, traces=(), trace_source="")
            self.assertEqual(vl_final.single_stream_tps, 33.3)
            self.assertEqual(vl_final.extra["single_stream_summary"]["e2e_output_tps"], 33.3)
            self.assertIsInstance(
                _apply_external_evidence_lineage(
                    NormalizedBenchResult(
                        engine=LoadGenEngine.VLLM_BENCH,
                        profile="long_context",
                        load_mode=LoadMode.REMOTE,
                        model="m",
                        concurrency=1,
                        total_requests=1,
                        ok_count=1,
                        error_count=0,
                        wall_sec=1.0,
                        tpot_p50_ms=40.0,
                    ),
                    spec=spec,
                    traces=(),
                    trace_source="",
                ).single_stream_tps,
                float,
            )

            # [5] ok_count==0 must yield single_stream_tps=None even when throughput=0.0 is present.
            zero_ok_ev = EvalScopeAdapter(runner=None).parse_output(  # type: ignore[arg-type]
                spec,
                stdout=json.dumps(
                    {
                        "Success Requests": 0,
                        "Failed Requests": 2,
                        "Total Requests": 2,
                        "Test Duration (s)": 1.0,
                        "Output Throughput (tok/s)": 0.0,
                    }
                ),
                out_dir=out_dir,
                wall_sec=1.0,
            )
            self.assertIsNone(zero_ok_ev.single_stream_tps)
            self.assertIsNone(
                _apply_external_evidence_lineage(zero_ok_ev, spec=spec, traces=(), trace_source="").single_stream_tps
            )

            zero_ok_sg = SGLangBenchAdapter(runner=None).parse_output(  # type: ignore[arg-type]
                spec,
                stdout=json.dumps(
                    {
                        "completed": 0,
                        "failed": 2,
                        "num_prompts": 2,
                        "duration": 1.0,
                        "output_throughput": 0.0,
                        "median_tpot_ms": 25.0,
                    }
                ),
                out_dir=out_dir,
                wall_sec=1.0,
            )
            self.assertIsNone(zero_ok_sg.single_stream_tps)

            # [5] vllm_bench total_token_throughput (includes prompt tokens) must not populate single_stream_tps.
            vl_total_only = VLLMBenchAdapter(runner=None).parse_output(  # type: ignore[arg-type]
                spec,
                stdout=json.dumps(
                    {
                        "completed": 2,
                        "failed": 0,
                        "num_prompts": 2,
                        "duration": 4.0,
                        "total_token_throughput": 1200.0,
                    }
                ),
                out_dir=out_dir,
                wall_sec=4.0,
            )
            self.assertIsNone(vl_total_only.single_stream_tps)
            vl_total_only_final = _apply_external_evidence_lineage(
                vl_total_only, spec=spec, traces=(), trace_source=""
            )
            self.assertIsNone(vl_total_only_final.single_stream_tps)
            self.assertIsNone(vl_total_only_final.extra["single_stream_summary"]["e2e_output_tps"])
            self.assertNotIn("agg_tps_includes_input", vl_total_only_final.extra)

            # [R2-3] per-request branch must also withhold e2e_output_tps when agg_tps_includes_input is True.
            vl_total_pr = _apply_external_evidence_lineage(
                vl_total_only,
                spec=spec,
                traces=sg_traces,
                trace_source="vllm_bench_detailed",
            )
            self.assertEqual(vl_total_pr.single_stream_tps, 50.0)
            self.assertEqual(vl_total_pr.extra["single_stream_summary"]["decode_tps"], 50.0)
            self.assertIsNone(vl_total_pr.extra["single_stream_summary"]["e2e_output_tps"])

    def test_round2_httpx_guard_probe_filter_templates_and_catalog_validation(self) -> None:
        # [R2-1] worker_processes=4 with concurrency=1 must stay single-process.
        gen = HttpxAsyncLoadGen({}, worker_processes=4)
        planned = [
            PlannedRequest(
                req_id="r0",
                template_id="t0",
                worker_url=_TARGET_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                prompt_tokens_est=8,
            ),
            PlannedRequest(
                req_id="r1",
                template_id="t1",
                worker_url=_TARGET_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "yo"}]},
                prompt_tokens_est=8,
            ),
        ]
        orig_mp = gen._execute_multiprocess
        orig_sp = gen._execute_single_process
        try:
            def _fail_mp(*args: Any, **kwargs: Any) -> Any:
                raise AssertionError("_execute_multiprocess must not be called for c=1 or single_stream")

            gen._execute_multiprocess = _fail_mp  # type: ignore[method-assign]
            gen._execute_single_process = lambda *a, **kw: ([], {})  # type: ignore[method-assign]

            spec_c1 = StageSpec(
                seq_no=1,
                stage_name="01_c1",
                node_id="node-ss",
                profile="long_context",
                concurrency=1,
                num_requests=2,
                extra_params={"worker_processes": 4},
            )
            _, meta_c1 = gen._execute_requests(planned, spec=spec_c1, stop_ev=threading.Event())
            self.assertEqual(meta_c1["worker_processes"], 1)

            spec_ss = StageSpec(
                seq_no=2,
                stage_name="02_ss",
                node_id="node-ss",
                profile="long_context",
                concurrency=2,
                num_requests=2,
                extra_params={"worker_processes": 4, "single_stream": True},
            )
            _, meta_ss = gen._execute_requests(planned, spec=spec_ss, stop_ev=threading.Event())
            self.assertEqual(meta_ss["worker_processes"], 1)
        finally:
            gen._execute_multiprocess = orig_mp  # type: ignore[method-assign]
            gen._execute_single_process = orig_sp  # type: ignore[method-assign]

        # [R2-2] env_probe / cache_cleanup at c=1 must not hide multi-concurrency single_stream_tps_max.
        for probe_profile in ("env_probe", "cache_cleanup"):
            insights = extract_single_stream_tps(
                [
                    {
                        "stage_name": f"01_{probe_profile}",
                        "metrics": {
                            "profile": probe_profile,
                            "concurrency": 1,
                            "single_stream_tps": None,
                            "extra": {"probe_type": probe_profile},
                        },
                    },
                    {
                        "stage_name": "02_baseline_c8",
                        "metrics": {
                            "profile": "baseline",
                            "concurrency": 8,
                            "single_stream_tps": 48.0,
                        },
                    },
                ]
            )
            self.assertEqual(insights.get("single_stream_tps_max"), 48.0, probe_profile)

        # [R2-6] Report templates tolerate tool_call_valid_rate=None and render 0.0 numeric insights.
        report = AnalysisReport(
            title="Round 2 Report",
            generated_at="2026-12-28T00:00:00+00:00",
            bundle_format="inferbench.mirror.v2",
            perf_comparisons=(
                {
                    "run_id": "run_r2_01",
                    "verdict": "PASS",
                    "ttft_p95_ms": 500.0,
                    "tpot_p95_ms": 25.0,
                    "agg_output_tps": 40.0,
                    "atomic_insights": {
                        "best_goodput_rps": 0.0,
                        "tool_call_valid_rate": None,
                    },
                },
            ),
            overall_verdict="PASS",
        )
        md = ReportRenderer().render_markdown(report)
        html = ReportRenderer().render_html(report)
        for rendered in (md, html):
            self.assertIn("Goodput=0.0 rps", rendered)
            self.assertNotIn("ToolCallValid=", rendered)

        # [R2-7] Invalid concurrency_steps rejected cleanly; atom-level seed keeps step offset isolation.
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="node-ss",
                atom_ids=("baseline_smoke",),
                strict_policy=True,
                overrides={"baseline_smoke": {"concurrency_steps": [None]}},
            )
        warn_spec = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("baseline_smoke",),
            strict_policy=False,
            overrides={"baseline_smoke": {"concurrency_steps": [None]}},
        )
        self.assertTrue(any("concurrency_steps" in w for w in warn_spec["warnings"]))

        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="node-ss",
                atom_ids=("tool_call_structured_gate",),
                strict_policy=True,
                overrides={"tool_call_structured_gate": {"concurrency_steps": [1]}},
            )
        non_sweep_warn = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("tool_call_structured_gate",),
            strict_policy=False,
            overrides={"tool_call_structured_gate": {"concurrency_steps": [1]}},
        )
        self.assertTrue(any("concurrency_steps" in w for w in non_sweep_warn["warnings"]))

        cw_spec = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("prefix_cold_warm_pair",),
            intensity="standard",
            engine="httpx",
            overrides={
                "prefix_cold_warm_pair": {
                    "concurrency_steps": [1, 4],
                    "extra_params": {"seed": 99},
                }
            },
        )
        by_conc: dict[int, set[int]] = {}
        for st in cw_spec["stages"]:
            by_conc.setdefault(st["concurrency"], set()).add(st["extra_params"]["seed"])
        self.assertEqual(by_conc[1], {99})
        self.assertEqual(by_conc[4], {10106})

    def test_round3_dual_stream_stays_sequential_under_single_stream(self) -> None:
        from unittest.mock import patch

        from inferbench.adapters.loadgen import urllib_transport

        planned = [
            PlannedRequest(
                req_id="bg_0",
                template_id="bg_decode",
                worker_url=_TARGET_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "bg0"}]},
                prompt_tokens_est=16,
                extra={"stream_role": "bg_decode"},
            ),
            PlannedRequest(
                req_id="bg_1",
                template_id="bg_decode",
                worker_url=_TARGET_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "bg1"}]},
                prompt_tokens_est=16,
                extra={"stream_role": "bg_decode"},
            ),
            PlannedRequest(
                req_id="burst_0",
                template_id="burst_prefill",
                worker_url=_TARGET_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "bp0"}]},
                prompt_tokens_est=128,
                extra={"stream_role": "burst_prefill"},
            ),
            PlannedRequest(
                req_id="burst_1",
                template_id="burst_prefill",
                worker_url=_TARGET_URL,
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "bp1"}]},
                prompt_tokens_est=128,
                extra={"stream_role": "burst_prefill"},
            ),
        ]

        class _FakeAsyncClient:
            def __init__(self, timeout: Any = None, limits: Any = None) -> None:
                pass

            async def __aenter__(self) -> _FakeAsyncClient:
                return self

            async def __aexit__(self, *args: object) -> None:
                return None

        class _FakeHttpx2:
            Timeout = staticmethod(lambda **kw: kw)
            Limits = staticmethod(lambda **kw: kw)
            AsyncClient = _FakeAsyncClient

        for conc, extra_p, expected_max in (
            (1, {}, 1),
            (2, {"single_stream": True}, 1),
            (2, {}, 2),
        ):
            active = 0
            max_active = 0

            async def _fake_send(client: Any, req: PlannedRequest, *args: Any, **kwargs: Any) -> tuple[RequestTraceRecord, int]:
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                try:
                    await asyncio.sleep(0.02)
                finally:
                    active -= 1
                return (
                    RequestTraceRecord(
                        req_id=req.req_id,
                        ts_start_ns=1,
                        ts_end_ns=2,
                        template_id=req.template_id,
                        prompt_sha256="a",
                        prompt_tokens=req.prompt_tokens_est,
                        completion_tokens=4,
                        http_status=200,
                    ),
                    0,
                )

            spec = StageSpec(
                seq_no=1,
                stage_name=f"01_pd_c{conc}",
                node_id="node-ss",
                profile="prefill_decode_interference",
                model="m",
                concurrency=conc,
                num_requests=4,
                target_urls=(_TARGET_URL,),
                extra_params={**extra_p, "burst_interval_sec": 0.0},
            )
            with patch.object(httpx_transport, "send_one_httpx", side_effect=_fake_send):
                traces, _ = asyncio.run(
                    httpx_transport.execute_httpx(
                        planned,
                        httpx2_mod=_FakeHttpx2,
                        spec=spec,
                        stop_ev=threading.Event(),
                    )
                )
            self.assertEqual(len(traces), 4)
            self.assertEqual(max_active, expected_max, f"httpx conc={conc} extra={extra_p}")

        class _FakeResp:
            status = 200

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def __iter__(self):
                yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}],"usage":{"completion_tokens":2}}\n'
                yield b"data: [DONE]\n"

        for conc, extra_p, expected_max in (
            (1, {}, 1),
            (2, {"single_stream": True}, 1),
            (2, {}, 2),
        ):
            lock = threading.Lock()
            active = 0
            max_active = 0

            def _fake_urlopen(http_req: Any, timeout: float = 10.0, _lock: threading.Lock = lock) -> _FakeResp:
                nonlocal active, max_active
                with _lock:
                    active += 1
                    max_active = max(max_active, active)
                try:
                    import time

                    time.sleep(0.03)
                finally:
                    with _lock:
                        active -= 1
                return _FakeResp()

            spec = StageSpec(
                seq_no=1,
                stage_name=f"01_pd_u_c{conc}",
                node_id="node-ss",
                profile="prefill_decode_interference",
                model="m",
                concurrency=conc,
                num_requests=4,
                target_urls=(_TARGET_URL,),
                extra_params={**extra_p, "burst_interval_sec": 0.0},
            )
            with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
                traces, _ = urllib_transport.execute_urllib(
                    planned,
                    spec=spec,
                    stop_ev=threading.Event(),
                )
            self.assertEqual(len(traces), 4)
            self.assertEqual(max_active, expected_max, f"urllib conc={conc} extra={extra_p}")


class TestSingleStreamCliApiAndWebUi(unittest.TestCase):
    def test_cli_single_stream_flag(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(
                ["compose", "--node-id", "node-ss", "--atom", "coding_multiturn_session", "--single-stream"]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["metadata"]["intensity"], "single_stream")
        self.assertEqual(payload["stages"][0]["concurrency"], 1)
        self.assertEqual(payload["stages"][0]["extra_params"]["tool_pause_ms"], 0)
        self.assertTrue(payload["stages"][0]["extra_params"]["single_stream"])

    def test_control_api_compose_forwards_single_stream_and_scales(self) -> None:
        from fastapi.testclient import TestClient

        from inferbench.interfaces.control_api import ControlPlaneService
        from inferbench.interfaces.control_api.app import create_control_fastapi_app

        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                cluster_token="admin-tok",
                auto_start_fleet_observer=False,
            )
            svc.register_node({"node_id": "node-ss", "host_ip": "203.0.113.10"})
            client = TestClient(create_control_fastapi_app(svc))
            resp = client.post(
                "/v1/experiments/compose",
                headers={"X-Cluster-Token": "admin-tok", "X-Actor": "dsh_agent"},
                json={
                    "node_id": "node-ss",
                    "atom_ids": ["goodput_concurrency_sweep", "coding_multiturn_session"],
                    "intensity": "single_stream",
                    "sample_scale": 0.5,
                    "strict_policy": True,
                    "create_draft": False,
                },
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            data = resp.json()["composed_spec"]
            self.assertEqual(data["metadata"]["intensity"], "single_stream")
            self.assertEqual(len(data["stages"]), 2)
            self.assertTrue(all(s["concurrency"] == 1 for s in data["stages"]))
            self.assertEqual(data["stages"][1]["extra_params"]["tool_pause_ms"], 0)

            bad_resp = client.post(
                "/v1/experiments/compose",
                headers={"X-Cluster-Token": "admin-tok", "X-Actor": "dsh_agent"},
                json={
                    "node_id": "node-ss",
                    "atom_ids": ["baseline_smoke"],
                    "strict_policy": True,
                    "create_draft": False,
                    "overrides": {"baseline_smoke": {"concurrency_steps": [None]}},
                },
            )
            self.assertEqual(bad_resp.status_code, 400, bad_resp.text)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI tests")
    def test_web_ui_single_stream_controls_and_stage_card(self) -> None:
        html = (_WEB_UI / "index.html").read_text(encoding="utf-8")
        self.assertIn('name="intensity_choice" value="single_stream"', html)
        self.assertIn("单路 c=1", html)

        harness = r"""
const fs = require("fs");
const vm = require("vm");
const files = process.argv.slice(2).map((p) => fs.readFileSync(p, "utf8")).join("\n");
const elements = new Map();
function makeEl(id, val = "") {
  const listeners = {};
  const el = {
    id,
    value: String(val),
    hidden: false,
    innerHTML: "",
    textContent: "",
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(evt, fn) { listeners[evt] = fn; },
    click() { if (listeners.click) listeners.click(); },
  };
  elements.set(id, el);
  return el;
}
const panel = makeEl("atom-override-panel");
const bpPreview = makeEl("blueprint-preview");
const bpStats = makeEl("blueprint-stats");
const bpStatStages = makeEl("bp-stat-stages");
const bpStatDuration = makeEl("bp-stat-duration");
const bpStatMode = makeEl("bp-stat-mode");
const bpSummary = makeEl("blueprint-summary");
const bpWarnings = makeEl("blueprint-warnings");
const context = {
  console, Number, Math, String, Array, Object, JSON, Set, Map,
  $: (id) => elements.get(id) || null,
  esc: (v) => String(v == null ? "" : v),
  pad2: (n) => String(n).padStart(2, "0"),
  formatNumber: (v, d = 1) => Number(v).toFixed(d),
  formatDuration: (s) => String(s || 0) + "s",
  formatStageMetric: (k, v) => String(v),
  formatInsightValue: (v, kind) => (kind === "tps" ? Number(v).toFixed(1) + " tok/s" : String(v)),
  INSIGHT_DEFS: [["single_stream_tps_max", "单流峰值速度", "tps", "单并发生成速率"]],
  parseTargetUrls: () => [],
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t),
  freshFlow: () => ({}),
  showToast: () => {},
  expBadge: (s) => String(s),
  gateTone: () => "completed",
  parseErrorEnvelope: () => null,
  STAGE_METRICS: [["ttft_p95_ms", "TTFT P95"], ["tpot_p95_ms", "TPOT P95"]],
  ui: {
    atomOverridePanel: panel,
    blueprintPreview: bpPreview,
    blueprintStats: bpStats,
    bpStatStages,
    bpStatDuration,
    bpStatMode,
    blueprintSummary: bpSummary,
    blueprintWarnings: bpWarnings,
    qpRecipe: { value: "" },
    qpModel: { value: "m" },
    qpName: makeEl("qp-name"),
    qpTarget: { value: "" },
    loadModeGroup: { querySelectorAll: () => [] },
    loadModeHint: makeEl("load-mode-hint"),
    engineGroup: { querySelectorAll: () => [] },
    intensityGroup: null,
    journeyStrategyNote: makeEl("journey-strategy-note"),
    composeStatus: makeEl("compose-status"),
    detailPanel: { open: false },
  },
  state: {
    loadMode: "remote",
    engine: "httpx",
    selectedNode: "n1",
    selectedAtoms: ["goodput_concurrency_sweep", "prefix_cold_warm_pair"],
    nodes: [{ node_id: "n1", status: "online", host_ip: "203.0.113.10", capabilities: { listening_ports: [8000] } }],
    atomOverrides: {},
  },
  catalogCache: {
    atoms: [
      {
        atom_id: "goodput_concurrency_sweep",
        title: "Goodput SLO 并发扫描",
        stage_templates: [
          { stage_suffix: "goodput_c4", stage_label: "低并发档", profile: "ab", concurrency: 4, num_requests: 12, prompt_tokens: 4096, max_tokens: 256, estimated_duration_sec: 90 },
          { stage_suffix: "goodput_c12", stage_label: "中并发档", profile: "ab", concurrency: 12, num_requests: 24, prompt_tokens: 4096, max_tokens: 256, estimated_duration_sec: 120 },
        ],
      },
      {
        atom_id: "prefix_cold_warm_pair",
        title: "前缀缓存冷热对拍",
        stage_templates: [
          { stage_suffix: "prefix_cold", stage_label: "冷缓存阶段", profile: "prefix_cold_warm", concurrency: 4, num_requests: 16, min_requests: 8, allow_concurrency_scaling: false, prompt_tokens: 16384, max_tokens: 128, estimated_duration_sec: 90 },
          { stage_suffix: "prefix_warm", stage_label: "热缓存阶段", profile: "prefix_cold_warm", concurrency: 4, num_requests: 16, min_requests: 8, allow_concurrency_scaling: false, prompt_tokens: 16384, max_tokens: 128, estimated_duration_sec: 90 },
        ],
      },
      {
        atom_id: "coding_multiturn_session",
        title: "长程编码多轮会话",
        stage_templates: [
          { stage_suffix: "coding_multiturn", profile: "coding_long_horizon", concurrency: 6, num_requests: 24, min_requests: 4, prompt_tokens: 12288, max_tokens: 384, estimated_duration_sec: 180, extra_params: { turns_per_user: 4, tool_pause_ms: 250 } },
        ],
      },
      {
        atom_id: "context_length_ladder",
        title: "上下文长度阶梯",
        stage_templates: [
          { stage_suffix: "ctx_4k", profile: "long_context", concurrency: 4, num_requests: 8, prompt_tokens: 4096, max_tokens: 256 },
          { stage_suffix: "ctx_16k", profile: "long_context", concurrency: 4, num_requests: 8, prompt_tokens: 16384, max_tokens: 256 },
          { stage_suffix: "ctx_32k", profile: "long_context", concurrency: 2, num_requests: 4, prompt_tokens: 32768, max_tokens: 256 },
          { stage_suffix: "ctx_64k", profile: "long_context", concurrency: 1, num_requests: 2, prompt_tokens: 65536, max_tokens: 256 },
        ],
      },
    ],
  },
};
const intensityRadios = ["single_stream", "quick", "standard", "heavy"].map((v) => ({ value: v, checked: v === "standard" }));
context.ui.intensityGroup = { querySelectorAll: () => intensityRadios };
context.renderNodeSelect = () => {};
context.renderRecipeCards = () => {};
context.renderAtomCards = () => {};
context.updateAtomSummary = () => {};
context.syncJourney = () => {};
context.setView = () => {};
context.setFeedback = () => {};
context.setScenarioMode = () => {};
context.applyExecutionPolicyInputs = () => {};
context.applyCriteriaInputs = () => {};
context.getStandardCriteria = () => ({});
context.readAcceptanceCriteriaOverrides = () => ({});
context.syncPolicyUi = () => {};
vm.createContext(context);
vm.runInContext(
  files + "\n;globalThis.__t = { setIntensity: (v) => { composeIntensity = v; }, getIntensity: () => composeIntensity, renderExecutionBlueprint, setEditing: (id) => { editingOverrideAtomId = id; }, renderAtomOverridePanel, renderStageCard, renderInsightsSection, syncJourneyStrategyNote, cloneExperimentToCompose };",
  context,
);
context.__t.setIntensity("single_stream");
context.__t.syncJourneyStrategyNote();
if (!context.ui.journeyStrategyNote.textContent.includes("单路 c=1")) {
  throw new Error("missing single stream strategy note: " + context.ui.journeyStrategyNote.textContent);
}
context.__t.renderExecutionBlueprint();
if (bpStatStages.textContent !== "3") {
  throw new Error("expected 3 preview stages (goodput folded + cold/warm), got " + bpStatStages.textContent);
}
if (!bpPreview.innerHTML.includes("01_goodput_c1") || !bpPreview.innerHTML.includes("c=1")) {
  throw new Error("expected folded c=1 blueprint preview: " + bpPreview.innerHTML);
}

// Verify override panel in standard mode omits untouched tool_pause_ms default.
context.__t.setIntensity("standard");
elements.clear();
for (const [id, val] of [
  ["ov-conc", 6], ["ov-reqs", 24], ["ov-ptok", 12288], ["ov-mtok", 384], ["ov-rate", ""],
  ["ov-conc-steps", "1, 4"], ["ov-sessions", 2], ["ov-tool-pause", 250],
  ["ov-prefix-mode", "shared_root"], ["ov-prefix-ratio", 0.65], ["ov-sys-tokens", 0], ["ov-turns", 4],
]) {
  makeEl(id, val);
}
makeEl("btn-ov-close");
makeEl("btn-ov-reset");
const btnSS = makeEl("btn-ov-single-stream");
const btnApply = makeEl("btn-ov-apply");
context.__t.setEditing("coding_multiturn_session");
context.__t.renderAtomOverridePanel();
if (!panel.innerHTML.includes("并发阶梯") || !panel.innerHTML.includes("设为单路 (c=1)") || !panel.innerHTML.includes("工具停顿")) {
  throw new Error("missing single-stream override controls: " + panel.innerHTML);
}
btnApply.click();
const ov = context.state.atomOverrides.coding_multiturn_session;
if (!ov || JSON.stringify(ov.concurrency_steps) !== "[1,4]" || ov.concurrency !== undefined || ov.num_requests !== undefined || ov.extra_params.sessions !== 2 || ov.extra_params.tool_pause_ms !== undefined) {
  throw new Error("unexpected override payload: " + JSON.stringify(ov));
}
btnSS.click();
if (elements.get("ov-conc").value !== "1" || elements.get("ov-conc-steps").value !== "" || elements.get("ov-reqs").value !== "8" || elements.get("ov-tool-pause").value !== "0") {
  throw new Error("single-stream button did not reset fields: reqs=" + elements.get("ov-reqs").value);
}

// [R2-4] Pure concurrency ladder single-stream button sets concurrency_steps="1" (not concurrency=1).
elements.clear();
for (const [id, val] of [
  ["ov-conc", 4], ["ov-reqs", 12], ["ov-ptok", 4096], ["ov-mtok", 256], ["ov-rate", ""],
  ["ov-conc-steps", ""],
]) {
  makeEl(id, val);
}
makeEl("btn-ov-close");
makeEl("btn-ov-reset");
const btnGpSS = makeEl("btn-ov-single-stream");
const btnGpApply = makeEl("btn-ov-apply");
context.__t.setEditing("goodput_concurrency_sweep");
context.__t.renderAtomOverridePanel();
btnGpSS.click();
if (elements.get("ov-conc-steps").value !== "1") {
  throw new Error("goodput single-stream button did not set concurrency_steps=1");
}
btnGpApply.click();
const gpOv = context.state.atomOverrides.goodput_concurrency_sweep;
if (!gpOv || JSON.stringify(gpOv.concurrency_steps) !== "[1]" || gpOv.concurrency !== undefined) {
  throw new Error("goodput single-stream override invalid: " + JSON.stringify(gpOv));
}

// [1] Multi-template context_length_ladder override must omit unchanged prompt_tokens / concurrency.
elements.clear();
for (const [id, val] of [
  ["ov-conc", 4], ["ov-reqs", 8], ["ov-ptok", 4096], ["ov-mtok", 256], ["ov-rate", ""],
  ["ov-conc-steps", "1, 4"],
]) {
  makeEl(id, val);
}
makeEl("btn-ov-close");
makeEl("btn-ov-reset");
makeEl("btn-ov-single-stream");
const btnApplyCtx = makeEl("btn-ov-apply");
context.__t.setEditing("context_length_ladder");
context.__t.renderAtomOverridePanel();
btnApplyCtx.click();
const ctxOv = context.state.atomOverrides.context_length_ladder;
if (!ctxOv || JSON.stringify(ctxOv.concurrency_steps) !== "[1,4]" || ctxOv.prompt_tokens !== undefined || ctxOv.concurrency !== undefined) {
  throw new Error("context_length_ladder override clobbered multi-template fields: " + JSON.stringify(ctxOv));
}

// [R2-4] Re-opening override panel after a prior concurrency=1 override must not keep sticky concurrency when reset to default 4.
context.state.atomOverrides.context_length_ladder = { concurrency: 1 };
elements.clear();
for (const [id, val] of [
  ["ov-conc", 4], ["ov-reqs", 8], ["ov-ptok", 4096], ["ov-mtok", 256], ["ov-rate", ""],
  ["ov-conc-steps", ""],
]) {
  makeEl(id, val);
}
makeEl("btn-ov-close");
makeEl("btn-ov-reset");
makeEl("btn-ov-single-stream");
const btnApplyCtx2 = makeEl("btn-ov-apply");
context.__t.setEditing("context_length_ladder");
context.__t.renderAtomOverridePanel();
btnApplyCtx2.click();
const ctxOv2 = context.state.atomOverrides.context_length_ladder;
if (!ctxOv2 || ctxOv2.concurrency !== undefined) {
  throw new Error("sticky concurrency leaked on second override apply: " + JSON.stringify(ctxOv2));
}

// [R3-2] In single_stream mode, editing unrelated fields must preserve concurrency=1 and tool_pause_ms=0.
context.__t.setIntensity("single_stream");
delete context.state.atomOverrides.coding_multiturn_session;
elements.clear();
for (const [id, val] of [
  ["ov-conc", 1], ["ov-reqs", 12], ["ov-ptok", 12288], ["ov-mtok", 512], ["ov-rate", ""],
  ["ov-conc-steps", ""], ["ov-sessions", ""], ["ov-tool-pause", 0],
  ["ov-prefix-mode", "shared_root"], ["ov-prefix-ratio", 0.65], ["ov-sys-tokens", 0], ["ov-turns", 4],
]) {
  makeEl(id, val);
}
makeEl("btn-ov-close");
makeEl("btn-ov-reset");
makeEl("btn-ov-single-stream");
const btnApplyCodingSs = makeEl("btn-ov-apply");
context.__t.setEditing("coding_multiturn_session");
context.__t.renderAtomOverridePanel();
if (!panel.innerHTML.includes('id="ov-conc" type="number" min="1" max="512" value="1"') || !panel.innerHTML.includes('id="ov-reqs" type="number" min="1" max="50000" value="12"') || !panel.innerHTML.includes('id="ov-tool-pause" type="number" min="0" max="5000" step="50" value="0"')) {
  throw new Error("single_stream coding panel did not prefill effective defaults: " + panel.innerHTML);
}
btnApplyCodingSs.click();
const codingSsOv = context.state.atomOverrides.coding_multiturn_session;
if (!codingSsOv || codingSsOv.concurrency !== undefined || codingSsOv.num_requests !== undefined || codingSsOv.extra_params.tool_pause_ms !== undefined || codingSsOv.max_tokens !== 512) {
  throw new Error("single_stream unrelated edit clobbered defaults: " + JSON.stringify(codingSsOv));
}

// Explicit tool_pause_ms change from 0 to 250 in single_stream mode must be emitted.
elements.get("ov-tool-pause").value = "250";
context.__t.setEditing("coding_multiturn_session");
context.__t.renderAtomOverridePanel();
btnApplyCodingSs.click();
const codingSsExplicitTp = context.state.atomOverrides.coding_multiturn_session;
if (!codingSsExplicitTp || codingSsExplicitTp.extra_params.tool_pause_ms !== 250) {
  throw new Error("explicit tool_pause_ms=250 not emitted in single_stream mode: " + JSON.stringify(codingSsExplicitTp));
}

delete context.state.atomOverrides.prefix_cold_warm_pair;
elements.clear();
for (const [id, val] of [
  ["ov-conc", 1], ["ov-reqs", 8], ["ov-ptok", 8192], ["ov-mtok", 128], ["ov-rate", ""],
  ["ov-conc-steps", ""],
]) {
  makeEl(id, val);
}
makeEl("btn-ov-close");
makeEl("btn-ov-reset");
makeEl("btn-ov-single-stream");
const btnApplyCwSs = makeEl("btn-ov-apply");
context.__t.setEditing("prefix_cold_warm_pair");
context.__t.renderAtomOverridePanel();
btnApplyCwSs.click();
const cwSsOv = context.state.atomOverrides.prefix_cold_warm_pair;
if (!cwSsOv || cwSsOv.concurrency !== undefined || cwSsOv.num_requests !== undefined || cwSsOv.prompt_tokens !== 8192) {
  throw new Error("single_stream prefix_cold_warm_pair unrelated edit clobbered defaults: " + JSON.stringify(cwSsOv));
}

// [6] & [R2-5] cloneExperimentToCompose restores single_stream / heavy from plan.notes without metadata.
context.__t.cloneExperimentToCompose({
  experiment: { name: "ss-exp" },
  plan: {
    metadata: { intensity: "single_stream" },
    stages: [{ profile: "coding_long_horizon", concurrency: 1, engine: "httpx", extra_params: { atom_id: "coding_multiturn_session", single_stream: true } }],
  },
});
if (context.__t.getIntensity() !== "single_stream" || !intensityRadios.find((r) => r.value === "single_stream").checked) {
  throw new Error("clone did not restore single_stream intensity");
}
context.__t.cloneExperimentToCompose({
  experiment: { name: "ss-notes-exp" },
  plan: {
    notes: "Composed from atoms=['coding_multiturn_session']; intensity=single_stream; engine=httpx",
    stages: [{ profile: "coding_long_horizon", concurrency: 1, engine: "httpx", extra_params: { atom_id: "coding_multiturn_session" } }],
  },
});
if (context.__t.getIntensity() !== "single_stream" || !intensityRadios.find((r) => r.value === "single_stream").checked) {
  throw new Error("clone did not restore single_stream intensity from plan.notes");
}
context.__t.cloneExperimentToCompose({
  experiment: { name: "heavy-notes-exp" },
  plan: {
    notes: "Composed from atoms=['coding_multiturn_session']; intensity=heavy; engine=httpx",
    stages: [{ profile: "coding_long_horizon", concurrency: 12, engine: "httpx", extra_params: { atom_id: "coding_multiturn_session" } }],
  },
});
if (context.__t.getIntensity() !== "heavy" || !intensityRadios.find((r) => r.value === "heavy").checked) {
  throw new Error("clone did not restore heavy intensity from plan.notes");
}
context.__t.cloneExperimentToCompose({
  experiment: { name: "std-exp" },
  plan: {
    stages: [
      { profile: "cache_cleanup", concurrency: 1, engine: "httpx", extra_params: { atom_id: "cache_cleanup" } },
      { profile: "coding_long_horizon", concurrency: 6, engine: "httpx", extra_params: { atom_id: "coding_multiturn_session" } },
    ],
  },
});
if (context.__t.getIntensity() !== "standard" || !intensityRadios.find((r) => r.value === "standard").checked) {
  throw new Error("clone did not reset intensity back to standard");
}

// [R2-6] renderInsightsSection renders single_stream_prefill_tps_max with localized label and tok/s unit.
const insightsHtml = context.__t.renderInsightsSection({ single_stream_prefill_tps_max: 5120.5 }, {}, null, []);
if (!insightsHtml.includes("单流首字吞吐") || !insightsHtml.includes("5120.5 tok/s")) {
  throw new Error("missing localized single_stream_prefill_tps_max insight: " + insightsHtml);
}

const cardHtml = context.__t.renderStageCard(
  {
    seq_no: 1,
    stage_name: "01_coding_c1",
    status: "COMPLETED",
    metrics: { concurrency: 1, single_stream_tps: 45.2, ttft_p95_ms: 300, tpot_p95_ms: 22, extra: { single_stream_summary: { prefill_tps_p50: 5120.5 } } },
  },
  null,
  { ttft: 300, tps: 45 },
  { collapsible: true },
);
if (!cardHtml.includes("单流解码 45.2 tok/s") || !cardHtml.includes("Prefill 5120.5 tok/s")) {
  throw new Error("stage card missing single-stream metrics: " + cardHtml);
}
process.stdout.write(JSON.stringify({ codingOv: ov, ctxOv, gpOv, cwSsOv }));
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "single_stream_ui_harness.js"
            script.write_text(harness, encoding="utf-8")
            result = subprocess.run(
                [
                    "node",
                    str(script),
                    str(_WEB_UI / "app-blueprint.js"),
                    str(_WEB_UI / "app-compose-helpers.js"),
                    str(_WEB_UI / "app-compose.js"),
                    str(_WEB_UI / "app-runs-helpers.js"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        emitted = json.loads(result.stdout)
        # End-to-end contract: UI-emitted overrides passed directly into compose_experiment_spec.
        coding_spec = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("coding_multiturn_session",),
            intensity="standard",
            overrides={"coding_multiturn_session": emitted["codingOv"]},
        )
        self.assertEqual([s["concurrency"] for s in coding_spec["stages"]], [1, 4])
        self.assertEqual(
            [s["extra_params"]["tool_pause_ms"] for s in coding_spec["stages"]],
            [0, 250],
        )
        cw_ss_spec = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("prefix_cold_warm_pair",),
            intensity="single_stream",
            engine="httpx",
            overrides={"prefix_cold_warm_pair": emitted["cwSsOv"]},
        )
        self.assertEqual(len(cw_ss_spec["stages"]), 2)
        self.assertTrue(all(s["concurrency"] == 1 for s in cw_ss_spec["stages"]))
        self.assertTrue(all(s["prompt_tokens"] == 8192 for s in cw_ss_spec["stages"]))
        ctx_spec = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("context_length_ladder",),
            intensity="standard",
            engine="httpx",
            overrides={"context_length_ladder": emitted["ctxOv"]},
        )
        self.assertEqual(
            [(s["prompt_tokens"], s["concurrency"]) for s in ctx_spec["stages"]],
            [
                (4096, 1), (16384, 1), (32768, 1), (65536, 1),
                (4096, 4), (16384, 4), (32768, 4), (65536, 4),
            ],
        )
        gp_spec = compose_experiment_spec(
            node_id="node-ss",
            atom_ids=("goodput_concurrency_sweep",),
            intensity="standard",
            engine="httpx",
            overrides={"goodput_concurrency_sweep": emitted["gpOv"]},
        )
        self.assertEqual(len(gp_spec["stages"]), 1)
        self.assertTrue(gp_spec["stages"][0]["stage_name"].endswith("_goodput_c1"))
        self.assertEqual(gp_spec["stages"][0]["concurrency"], 1)


if __name__ == "__main__":
    unittest.main()
