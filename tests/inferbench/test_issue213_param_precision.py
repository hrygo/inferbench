"""Regression tests for Issue #213: atomic experiment parameter precision & cross-engine alignment."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import inferbench.adapters.loadgen.httpx_engine as httpx_engine
from inferbench.adapters.loadgen.external.evalscope_adapter import EvalScopeAdapter
from inferbench.adapters.loadgen.external.sglang_bench_adapter import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.vllm_bench_adapter import VLLMBenchAdapter
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen, PlannedRequest
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.profiles.atomic_profiles import build_prefix_cold_warm_requests
from inferbench.adapters.loadgen.profiles.conversation_replay import build_conversation_replay_requests
from inferbench.adapters.loadgen.profiles.extended_profiles import build_poisson_burst_arrival_requests
from inferbench.adapters.loadgen.resilience import PoissonPacer, is_burst_index
from inferbench.adapters.loadgen.transport_common import should_measure_event_loop_lag
from inferbench.application.atom_catalog import compose_experiment_spec
from inferbench.domain.models import RequestTraceRecord, StageSpec

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WEB_UI = _REPO_ROOT / "inferbench" / "interfaces" / "web_ui"


def _sse_frame(obj: dict[str, object]) -> str:
    return f"data: {json.dumps(obj, ensure_ascii=False)}"


class _CapturingStream:
    def __init__(self, lines: list[str], on_enter: object | None = None, on_exit: object | None = None) -> None:
        self._lines = lines
        self._on_enter = on_enter
        self._on_exit = on_exit
        self.status_code = 200

    async def __aenter__(self) -> _CapturingStream:
        if callable(self._on_enter):
            self._on_enter()
        return self

    async def __aexit__(self, *args: object) -> bool:
        if callable(self._on_exit):
            self._on_exit()
        return False

    async def aiter_lines(self):
        for line in self._lines:
            await asyncio.sleep(0.002)
            yield line


class _CapturingAsyncClient:
    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self.payloads: list[dict[str, object]] = []
        self.active = 0
        self.prime_active_at_entry: list[int] = []

    async def __aenter__(self) -> _CapturingAsyncClient:
        return self

    async def __aexit__(self, *args: object) -> bool:
        return False

    def stream(self, method: str, url: str, *, json: dict[str, object], headers: dict[str, str]) -> _CapturingStream:
        self.payloads.append(json)
        is_prime = "Prefix Cache Prime" in str(json)

        def _enter() -> None:
            if is_prime:
                self.prime_active_at_entry.append(self.active)
            self.active += 1

        def _exit() -> None:
            self.active -= 1

        return _CapturingStream(self._lines, on_enter=_enter, on_exit=_exit)


class _FakeUrllibSSEResponse:
    def __init__(self, body: bytes) -> None:
        self._lines = body.splitlines(keepends=True)
        self.status = 200

    def __enter__(self) -> _FakeUrllibSSEResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def __iter__(self):
        return iter(self._lines)


class _RecordingPool:
    recorded_concs: list[int] = []

    def __init__(self, max_workers: int) -> None:
        self.max_workers = max_workers
        type(self).recorded_concs = []

    def __enter__(self) -> _RecordingPool:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def submit(self, fn: object, task: tuple[object, ...]):
        shard, conc = task[0], int(task[1])  # type: ignore[arg-type]
        type(self).recorded_concs.append(conc)
        traces = [
            RequestTraceRecord(
                req_id=r.req_id,
                ts_start_ns=1,
                ts_end_ns=2,
                template_id=r.template_id,
                prompt_sha256="abc",
                prompt_tokens=r.prompt_tokens_est,
                completion_tokens=2,
                http_status=200,
                worker_url=r.worker_url,
                prompt_token_source="estimated",
            )
            for r in shard  # type: ignore[attr-defined]
        ]
        fut: asyncio.Future[object] | _DoneFuture = _DoneFuture(
            (
                traces,
                {
                    "transport": "fake",
                    "event_loop_lag": {
                        "samples": 5,
                        "lag_p50_ms": 10.0,
                        "lag_p95_ms": 35.0,
                        "lag_max_ms": 50.0,
                        "saturated": True,
                    },
                },
            )
        )
        return fut


class _DoneFuture:
    def __init__(self, value: object) -> None:
        self._value = value

    def result(self) -> object:
        return self._value

    def done(self) -> bool:
        return True

    def cancelled(self) -> bool:
        return False


class Issue213ParamPrecisionTests(unittest.TestCase):
    def test_finalize_trace_and_token_length_audit_with_drift_warning(self) -> None:
        req = PlannedRequest(
            req_id="tok_1",
            template_id="smoke",
            worker_url="http://127.0.0.1:8000",
            payload={},
            prompt_tokens_est=1000,
        )
        base = time.monotonic()
        trace_usage = HttpxAsyncLoadGen._finalize_trace(
            req=req,
            prompt_sha="sha",
            ts_start=1,
            t_start=base,
            first_token_t=base + 0.05,
            token_times=[base + 0.05, base + 0.10],
            content_chunks=["a", "b"],
            finish_reason="stop",
            http_status=200,
            err_code="",
            usage={"prompt_tokens": 1350, "completion_tokens": 42},
        )
        self.assertEqual(trace_usage.prompt_tokens, 1350)
        self.assertEqual(trace_usage.prompt_token_source, "usage")
        hydrated = RequestTraceRecord.from_dict(trace_usage.to_dict())
        self.assertEqual(hydrated.prompt_token_source, "usage")

        trace_est = HttpxAsyncLoadGen._finalize_trace(
            req=req,
            prompt_sha="sha2",
            ts_start=2,
            t_start=base,
            first_token_t=base + 0.05,
            token_times=[base + 0.05],
            content_chunks=["a"],
            finish_reason="stop",
            http_status=200,
            err_code="",
            usage=None,
        )
        self.assertEqual(trace_est.prompt_tokens, 1000)
        self.assertEqual(trace_est.prompt_token_source, "estimated")

        spec = StageSpec(
            seq_no=1,
            stage_name="s_audit",
            node_id="n1",
            profile="smoke",
            concurrency=1,
            num_requests=2,
            prompt_tokens=1000,
            max_tokens=64,
        )
        norm = HttpxAsyncLoadGen._aggregate(spec=spec, traces=[trace_usage, trace_est], wall_sec=1.0, meta={})
        audit = norm.extra["token_length_audit"]
        self.assertEqual(audit["target_prompt_tokens"], 1000)
        self.assertEqual(audit["prompt_token_source"], "mixed")
        self.assertEqual(audit["prompt_token_source_breakdown"], {"usage": 1, "estimated": 1})
        self.assertEqual(audit["prompt_token_drift_pct"], 35.0)
        self.assertIn("prompt_token_drift_warning", audit)
        self.assertEqual(norm.extra["prompt_token_drift_warning"], audit["prompt_token_drift_warning"])
        self.assertEqual(audit["actual_completion_tokens_p50"], 21.5)
        self.assertEqual(audit["actual_completion_tokens_mean"], 21.5)

        acc = httpx_engine._LiveAccumulator(total_est=2, duration_sec=0.0, window_sec=5.0, progress_cb=None)
        acc.record(trace_usage)
        norm_stream = HttpxAsyncLoadGen._aggregate(
            spec=spec, traces=[trace_usage], wall_sec=1.0, meta={}, stream_stats=acc
        )
        self.assertEqual(norm_stream.extra["token_length_audit"]["prompt_token_source"], "usage")
        self.assertEqual(norm_stream.extra["token_length_audit"]["prompt_token_drift_pct"], 35.0)

    def test_conversation_replay_fills_real_payload_and_honors_turns_key(self) -> None:
        small_spec = StageSpec(
            seq_no=1,
            stage_name="r_small",
            node_id="n1",
            profile="conversation_replay",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=6,
            prompt_tokens=256,
            max_tokens=64,
            extra_params={"seed": 11, "sessions": 1, "turns": 6},
        )
        large_spec = StageSpec(
            seq_no=1,
            stage_name="r_large",
            node_id="n1",
            profile="conversation_replay",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=6,
            prompt_tokens=2048,
            max_tokens=64,
            extra_params={"seed": 11, "sessions": 1, "turns": 6},
        )
        small_reqs = build_conversation_replay_requests(small_spec)
        large_reqs = build_conversation_replay_requests(large_spec)
        self.assertEqual([r.turn_idx for r in small_reqs], [0, 1, 2, 3, 4, 5])
        small_chars = sum(len(m["content"]) for m in small_reqs[-1].payload["messages"])
        large_chars = sum(len(m["content"]) for m in large_reqs[-1].payload["messages"])
        self.assertGreater(large_chars, small_chars * 4)
        self.assertGreaterEqual(large_chars, 4000)

        trace_spec = StageSpec(
            seq_no=1,
            stage_name="r_trace",
            node_id="n1",
            profile="conversation_replay",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=1,
            num_requests=2,
            prompt_tokens=1024,
            max_tokens=32,
            extra_params={
                "trace_records": [
                    {"session_id": "s1", "prompt_tokens": 512, "max_tokens": 32, "prefix_key": "pk1"},
                    {"session_id": "s1", "prompt_tokens": 1536, "max_tokens": 32, "prefix_key": "pk1"},
                ]
            },
        )
        t_reqs = build_conversation_replay_requests(trace_spec)
        c0 = sum(len(m["content"]) for m in t_reqs[0].payload["messages"])
        c1 = sum(len(m["content"]) for m in t_reqs[1].payload["messages"])
        self.assertGreaterEqual(c0, 1800)
        self.assertGreaterEqual(c1, 5600)
        self.assertGreater(c1, c0)

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "replay.jsonl"
            p.write_text(
                json.dumps({"session_id": "sj", "prompt_tokens": 1024, "max_tokens": 32}) + "\n",
                encoding="utf-8",
            )
            f_reqs = build_conversation_replay_requests(
                StageSpec(
                    seq_no=1,
                    stage_name="r_file",
                    node_id="n1",
                    profile="conversation_replay",
                    target_urls=("http://127.0.0.1:8000",),
                    concurrency=1,
                    num_requests=1,
                    prompt_tokens=1024,
                    max_tokens=32,
                    extra_params={"trace_path": str(p)},
                )
            )
            self.assertGreaterEqual(sum(len(m["content"]) for m in f_reqs[0].payload["messages"]), 3600)

    def test_prefix_warm_runs_serial_shared_prefix_prime_httpx_and_urllib(self) -> None:
        cold_spec = StageSpec(
            seq_no=1,
            stage_name="cold",
            node_id="n1",
            profile="prefix_cold_warm",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=4,
            prompt_tokens=512,
            max_tokens=32,
            extra_params={"phase": "cold", "shared_prefix_ratio": 0.8},
        )
        warm_spec = StageSpec(
            seq_no=2,
            stage_name="warm",
            node_id="n1",
            profile="prefix_cold_warm",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=2,
            num_requests=4,
            prompt_tokens=512,
            max_tokens=32,
            extra_params={"phase": "warm", "shared_prefix_ratio": 0.8, "warmup_requests": 1},
        )
        cold_reqs = build_prefix_cold_warm_requests(cold_spec)
        warm_reqs = build_prefix_cold_warm_requests(warm_spec)
        self.assertTrue(all(not r.extra.get("prefix_prime_barrier") for r in cold_reqs))
        self.assertTrue(all(r.extra.get("prefix_prime_barrier") is True for r in warm_reqs))
        shared_len = int(warm_reqs[0].extra["prefix_prime_chars"])
        shared_prefix = warm_reqs[0].payload["messages"][0]["content"][:shared_len]

        lines = [
            _sse_frame({"choices": [{"delta": {"content": "ok"}}]}),
            _sse_frame({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            _sse_frame({"choices": [], "usage": {"prompt_tokens": 512, "completion_tokens": 1}}),
            "data: [DONE]",
        ]
        client = _CapturingAsyncClient(lines)
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        with mock.patch.object(httpx_engine.httpx2, "AsyncClient", return_value=client):
            traces, meta = asyncio.run(engine._execute_httpx(warm_reqs, spec=warm_spec, stop_ev=threading.Event()))
        self.assertEqual(len(traces), 4)
        self.assertEqual(meta["prefix_prime_requests"], 1)
        self.assertIn("prefix_prime_sec", meta)
        # Order: 1 synthetic warmup -> 1 serial shared-prefix prime -> 4 measured requests
        self.assertEqual(len(client.payloads), 6)
        self.assertIn("inferbench warmup probe", str(client.payloads[0]))
        prime_content = str(client.payloads[1]["messages"][0]["content"])  # type: ignore[index]
        self.assertIn("Prefix Cache Prime", prime_content)
        self.assertTrue(prime_content.startswith(shared_prefix))
        self.assertEqual(client.prime_active_at_entry, [0])

        # Cold stage sends zero prime requests
        cold_client = _CapturingAsyncClient(lines)
        with mock.patch.object(httpx_engine.httpx2, "AsyncClient", return_value=cold_client):
            cold_traces, cold_meta = asyncio.run(
                engine._execute_httpx(cold_reqs, spec=cold_spec, stop_ev=threading.Event())
            )
        self.assertEqual(len(cold_traces), 4)
        self.assertNotIn("prefix_prime_requests", cold_meta)
        self.assertEqual(len(cold_client.payloads), 4)

        # urllib fallback path also executes the serial prefix prime barrier
        body = ("\n\n".join(lines) + "\n\n").encode("utf-8")
        seen_bodies: list[str] = []

        def _fake_urlopen(req: object, timeout: float = 10.0) -> _FakeUrllibSSEResponse:
            seen_bodies.append(req.data.decode("utf-8"))  # type: ignore[attr-defined]
            return _FakeUrllibSSEResponse(body)

        with mock.patch("urllib.request.urlopen", side_effect=_fake_urlopen):
            u_traces, u_meta = engine._execute_urllib(warm_reqs, spec=warm_spec, stop_ev=threading.Event())
        self.assertEqual(len(u_traces), 4)
        self.assertEqual(u_meta["prefix_prime_requests"], 1)
        self.assertEqual(len(seen_bodies), 6)
        self.assertIn("Prefix Cache Prime", seen_bodies[1])

    def test_multiprocess_divmod_concurrency_and_auto_lag_saturation_warning(self) -> None:
        engine = HttpxAsyncLoadGen({}, worker_processes=3)
        planned = [
            PlannedRequest(
                req_id=f"r_{i}",
                template_id="tpl",
                worker_url="http://127.0.0.1:8000",
                payload={"messages": [{"role": "user", "content": "hi"}]},
                prompt_tokens_est=4,
            )
            for i in range(9)
        ]
        spec = StageSpec(
            seq_no=1,
            stage_name="mp_divmod",
            node_id="n1",
            profile="smoke",
            concurrency=8,
            num_requests=9,
            extra_params={"worker_processes": 3},
        )
        with (
            mock.patch("inferbench.adapters.loadgen.httpx_engine.ProcessPoolExecutor", _RecordingPool),
            mock.patch("inferbench.adapters.loadgen.httpx_engine.as_completed", side_effect=lambda futs: list(futs)),
        ):
            traces, meta = engine._execute_requests(planned, spec=spec, stop_ev=threading.Event())
        self.assertEqual(len(traces), 9)
        self.assertEqual(_RecordingPool.recorded_concs, [3, 3, 2])
        self.assertEqual(sum(_RecordingPool.recorded_concs), 8)
        self.assertTrue(meta["event_loop_lag"]["saturated"])
        self.assertIn("client_saturation_warning", meta)

        self.assertTrue(should_measure_event_loop_lag(StageSpec(seq_no=1, stage_name="a", node_id="n", profile="smoke", concurrency=16)))
        self.assertTrue(
            should_measure_event_loop_lag(
                StageSpec(seq_no=1, stage_name="b", node_id="n", profile="smoke", concurrency=2, extra_params={"request_rate": 10.0})
            )
        )
        self.assertFalse(
            should_measure_event_loop_lag(
                StageSpec(
                    seq_no=1,
                    stage_name="c",
                    node_id="n",
                    profile="smoke",
                    concurrency=32,
                    extra_params={"measure_event_loop_lag": False},
                )
            )
        )

    def test_poisson_pacer_burst_phase_matches_template_labels(self) -> None:
        for window in (1, 3):
            spec = StageSpec(
                seq_no=1,
                stage_name="pois",
                node_id="n1",
                profile="poisson_burst_arrival",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=4,
                num_requests=25,
                prompt_tokens=512,
                max_tokens=32,
                extra_params={"burst_every": 10, "burst_window_requests": window, "burst_multiplier": 4.0},
            )
            reqs = build_poisson_burst_arrival_requests(spec)
            label_flags = [r.template_id == "poisson_burst" for r in reqs]
            pacer_flags = [is_burst_index(i, burst_every=10, burst_window=window) for i in range(25)]
            self.assertEqual(label_flags, pacer_flags)
            # Compare deterministic inter-arrival scaling between burst and steady indices
            clock = [0.0]

            def _now(c: list[float] = clock) -> float:
                return c[0]

            pacer = PoissonPacer(
                rate_rps=2.0,
                seed=7,
                burst_multiplier=100.0,
                burst_every=10,
                burst_window_requests=window,
                clock=_now,
            )
            pacer_no_burst = PoissonPacer(
                rate_rps=2.0,
                seed=7,
                burst_multiplier=1.0,
                burst_every=10,
                burst_window_requests=window,
                clock=_now,
            )
            delays_b = [pacer.reserve_delay() for _ in range(12)]
            delays_s = [pacer_no_burst.reserve_delay() for _ in range(12)]
            # First request whose inter-arrival gap is shortened is the trailing burst window index
            expected_burst = 10 - window
            self.assertEqual(delays_b[expected_burst + 1] < delays_s[expected_burst + 1], True)

    def test_cross_engine_ignore_eos_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td)
            base_extra = {"allow_tokenizer_download": True}
            sg_false = SGLangBenchAdapter(runner=None).build_command(  # type: ignore[arg-type]
                StageSpec(
                    seq_no=1, stage_name="sg", node_id="n", profile="long_context",
                    target_urls=("http://127.0.0.1:8000",), extra_params={**base_extra, "ignore_eos": False},
                ),
                out_dir=out_dir,
            )
            self.assertIn("--disable-ignore-eos", sg_false)
            sg_true = SGLangBenchAdapter(runner=None).build_command(  # type: ignore[arg-type]
                StageSpec(
                    seq_no=1, stage_name="sg", node_id="n", profile="long_context",
                    target_urls=("http://127.0.0.1:8000",), extra_params={**base_extra, "ignore_eos": True},
                ),
                out_dir=out_dir,
            )
            self.assertNotIn("--disable-ignore-eos", sg_true)
            (out_dir / "sglang_bench_result.json").write_text(json.dumps({"completed": 1, "num_prompts": 1}), encoding="utf-8")
            sg_norm = SGLangBenchAdapter(runner=None).parse_output(  # type: ignore[arg-type]
                StageSpec(seq_no=1, stage_name="sg", node_id="n", profile="long_context", extra_params={}),
                stdout="",
                out_dir=out_dir,
                wall_sec=1.0,
            )
            self.assertIs(sg_norm.extra["ignore_eos_effective"], True)
            self.assertIn("ignore_eos_note", sg_norm.extra)

            vl_true = VLLMBenchAdapter(runner=None).build_command(  # type: ignore[arg-type]
                StageSpec(
                    seq_no=1, stage_name="vl", node_id="n", profile="long_context",
                    target_urls=("http://127.0.0.1:8000",), extra_params={**base_extra, "ignore_eos": True},
                ),
                out_dir=out_dir,
            )
            self.assertIn("--ignore-eos", vl_true)
            vl_false = VLLMBenchAdapter(runner=None).build_command(  # type: ignore[arg-type]
                StageSpec(
                    seq_no=1, stage_name="vl", node_id="n", profile="long_context",
                    target_urls=("http://127.0.0.1:8000",), extra_params={**base_extra, "ignore_eos": False},
                ),
                out_dir=out_dir,
            )
            self.assertNotIn("--ignore-eos", vl_false)

            ev_true = EvalScopeAdapter(runner=None).build_command(  # type: ignore[arg-type]
                StageSpec(
                    seq_no=1, stage_name="ev", node_id="n", profile="smoke",
                    target_urls=("http://127.0.0.1:8000",), extra_params={"ignore_eos": True},
                ),
                out_dir=out_dir,
            )
            self.assertIn("--extra-args", ev_true)
            self.assertEqual(json.loads(ev_true[ev_true.index("--extra-args") + 1]), {"ignore_eos": True})

            ev_merged = EvalScopeAdapter(runner=None).build_command(  # type: ignore[arg-type]
                StageSpec(
                    seq_no=1, stage_name="ev", node_id="n", profile="smoke",
                    target_urls=("http://127.0.0.1:8000",),
                    extra_params={"ignore_eos": True, "extra_args": '{"temperature": 0.0}'},
                ),
                out_dir=out_dir,
            )
            self.assertEqual(
                json.loads(ev_merged[ev_merged.index("--extra-args") + 1]),
                {"ignore_eos": True, "temperature": 0.0},
            )

    def test_compose_emits_open_loop_and_causal_cap_warnings(self) -> None:
        spec = compose_experiment_spec(
            node_id="node-1",
            atom_ids=["poisson_burst_arrival", "coding_branching_tree"],
            engine="httpx",
            overrides={
                "poisson_burst_arrival": {"concurrency": 2, "extra_params": {"request_rate": 8.0}},
                "coding_branching_tree": {"concurrency": 8, "extra_params": {"branch_factor": 3}},
            },
        )
        warnings = spec["warnings"]
        self.assertTrue(any("open-loop request_rate=8" in w and "concurrency=2" in w for w in warnings), warnings)
        self.assertTrue(any("limits effective in-flight concurrency to <= 3" in w for w in warnings), warnings)

    @unittest.skipUnless(shutil.which("node"), "Node.js is required for Web UI behavior tests")
    def test_blueprint_renders_true_effective_parameter_semantics(self) -> None:
        harness = r"""
const fs = require("fs");
const vm = require("vm");
const bp = fs.readFileSync(process.argv[2], "utf8");
const context = {
  console, Number, Math, String, Array, Object, Map, Set, JSON,
  catalogCache: { atoms: [] },
  state: { atomOverrides: {} },
  esc: (v) => String(v == null ? "" : v),
  pad2: (n) => String(n).padStart(2, "0"),
  formatDuration: (s) => String(s) + "s",
  formatBoundedList: (items) => ({ text: items.join(","), fullText: items.join(",") }),
  iconSvg: () => "",
  cleanCatalogTitle: (t) => String(t || ""),
};
vm.createContext(context);
vm.runInContext(bp + "\n;globalThis.__api = { resolveBlueprintStageDisplay, blueprintParamText, blueprintStageTooltip };", context);
const api = context.__api;

const soak = api.resolveBlueprintStageDisplay({ profile: "soak_endurance", concurrency: 8, num_requests: 120, estimated_duration_sec: 300, extra_params: { duration_sec: 600 } });
if (api.blueprintParamText(soak) !== "c=8 · 时长=600s (种子池=64)") throw new Error("soak: " + api.blueprintParamText(soak));

const knee = api.resolveBlueprintStageDisplay({ profile: "slo_knee_point_finder", concurrency: 16, num_requests: 12, extra_params: { max_iterations: 5, probe_requests_per_step: 6 } });
if (api.blueprintParamText(knee) !== "c=16 · ≤5×6 req") throw new Error("knee: " + api.blueprintParamText(knee));

const tree = api.resolveBlueprintStageDisplay({ profile: "coding_branching_tree", concurrency: 8, num_requests: 12, extra_params: { branch_factor: 3 } });
if (api.blueprintParamText(tree) !== "c=8 (有效≤3) n=12") throw new Error("tree: " + api.blueprintParamText(tree));
if (!api.blueprintStageTooltip(tree, 1).includes("c=8 (有效≤3) n=12")) throw new Error("tooltip missing effective cap");

const normal = api.resolveBlueprintStageDisplay({ profile: "smoke", concurrency: 2, num_requests: 4 });
if (api.blueprintParamText(normal) !== "c=2 n=4") throw new Error("normal: " + api.blueprintParamText(normal));
process.stdout.write("OK");
"""
        with tempfile.TemporaryDirectory() as td:
            script = Path(td) / "bp213.js"
            script.write_text(harness, encoding="utf-8")
            res = subprocess.run(
                ["node", str(script), str(_WEB_UI / "app-blueprint.js")],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(res.stdout, "OK")

    def test_multiprocess_shard_worker_forwards_ignore_eos_and_body_flags(self) -> None:
        captured_Tasks: list[tuple[object, ...]] = []

        class _ExecutingShardPool:
            def __init__(self, max_workers: int) -> None:
                self.max_workers = max_workers

            def __enter__(self) -> _ExecutingShardPool:
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def submit(self, fn: object, task: tuple[object, ...]):
                captured_Tasks.append(task)
                return _DoneFuture(fn(task))  # type: ignore[operator]

        lines = [
            _sse_frame({"choices": [{"delta": {"content": "ok"}}]}),
            _sse_frame({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            _sse_frame({"choices": [], "usage": {"prompt_tokens": 16, "completion_tokens": 1}}),
            "data: [DONE]",
        ]
        client = _CapturingAsyncClient(lines)
        engine = HttpxAsyncLoadGen({}, worker_processes=2)
        planned = [
            PlannedRequest(
                req_id=f"mp_eos_{i}",
                template_id="smoke",
                worker_url="http://127.0.0.1:8000",
                payload={"model": "m", "stream": True, "messages": [{"role": "user", "content": "hi"}]},
                prompt_tokens_est=16,
            )
            for i in range(4)
        ]
        spec = StageSpec(
            seq_no=1,
            stage_name="mp_eos",
            node_id="n1",
            profile="smoke",
            concurrency=4,
            num_requests=4,
            extra_params={"worker_processes": 2, "ignore_eos": True, "disable_thinking": True},
        )
        with (
            mock.patch("inferbench.adapters.loadgen.httpx_engine.ProcessPoolExecutor", _ExecutingShardPool),
            mock.patch("inferbench.adapters.loadgen.httpx_engine.as_completed", side_effect=lambda futs: list(futs)),
            mock.patch.object(httpx_engine.httpx2, "AsyncClient", return_value=client),
        ):
            traces, meta = engine._execute_requests(planned, spec=spec, stop_ev=threading.Event())
        self.assertEqual(len(traces), 4)
        self.assertEqual(meta["worker_processes"], 2)
        self.assertEqual(len(client.payloads), 4)
        self.assertTrue(all(p.get("ignore_eos") is True for p in client.payloads))
        self.assertTrue(
            all((p.get("chat_template_kwargs") or {}).get("enable_thinking") is False for p in client.payloads)  # type: ignore[union-attr]
        )

    def test_token_audit_uses_planned_baseline_for_heterogeneous_and_skips_intel(self) -> None:
        from inferbench.adapters.loadgen.profiles.atomic_profiles import (
            build_prefill_decode_interference_requests,
        )

        pdi_spec = StageSpec(
            seq_no=1,
            stage_name="pdi",
            node_id="n1",
            profile="prefill_decode_interference",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=8,
            num_requests=16,
            prompt_tokens=24576,
            max_tokens=64,
            extra_params={"bg_prompt_tokens": 1024, "burst_prompt_tokens": 24576, "burst_ratio": 0.25},
        )
        planned = build_prefill_decode_interference_requests(pdi_spec)
        base_t = time.monotonic()
        exact_traces = [
            HttpxAsyncLoadGen._finalize_trace(
                req=req,
                prompt_sha="sha",
                ts_start=1 + idx,
                t_start=base_t,
                first_token_t=base_t + 0.01,
                token_times=[base_t + 0.01],
                content_chunks=["ok"],
                finish_reason="stop",
                http_status=200,
                err_code="",
                usage={"prompt_tokens": req.prompt_tokens_est, "completion_tokens": 4},
            )
            for idx, req in enumerate(planned)
        ]
        pdi_norm = HttpxAsyncLoadGen._aggregate(
            spec=pdi_spec, traces=exact_traces, wall_sec=1.0, meta={}, planned=planned
        )
        pdi_audit = pdi_norm.extra["token_length_audit"]
        self.assertEqual(pdi_audit["target_prompt_tokens"], 24576)
        self.assertEqual(pdi_audit["planned_prompt_tokens_mean"], 6912.0)
        self.assertEqual(pdi_audit["prompt_token_drift_pct"], 0.0)
        self.assertNotIn("prompt_token_drift_warning", pdi_audit)

        intel_spec = StageSpec(
            seq_no=1,
            stage_name="intel",
            node_id="n1",
            profile="intel",
            concurrency=1,
            num_requests=1,
            prompt_tokens=2048,
            max_tokens=64,
        )
        short_req = PlannedRequest(
            req_id="intel_0", template_id="intel", worker_url="http://127.0.0.1:8000", payload={}, prompt_tokens_est=96
        )
        short_tr = HttpxAsyncLoadGen._finalize_trace(
            req=short_req,
            prompt_sha="sha",
            ts_start=1,
            t_start=base_t,
            first_token_t=base_t + 0.01,
            token_times=[base_t + 0.01],
            content_chunks=["42"],
            finish_reason="stop",
            http_status=200,
            err_code="",
            usage={"prompt_tokens": 110, "completion_tokens": 2},
        )
        intel_norm = HttpxAsyncLoadGen._aggregate(
            spec=intel_spec, traces=[short_tr], wall_sec=1.0, meta={}, planned=[short_req]
        )
        self.assertIs(intel_norm.extra["token_length_audit"]["drift_check_skipped"], True)
        self.assertNotIn("prompt_token_drift_warning", intel_norm.extra)

    def test_multi_dp_prefix_prime_covers_ranks_preserves_seq_and_warns_on_failure(self) -> None:
        warm_dp_spec = StageSpec(
            seq_no=2,
            stage_name="warm_dp",
            node_id="n1",
            profile="prefix_cold_warm",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=4,
            num_requests=4,
            prompt_tokens=512,
            max_tokens=32,
            extra_params={
                "phase": "warm",
                "shared_prefix_ratio": 0.8,
                "warmup_requests": 1,
                "routing_policy": {
                    "effective_dp_size": 4,
                    "dp_routing_owner": "client_routed",
                    "routing_mode": "round_robin",
                    "wire_mode": "json_body",
                    "dp_rank_body_key": "data_parallel_rank",
                    "routing_fallback_mode": "best_effort",
                },
            },
        )
        warm_reqs = build_prefix_cold_warm_requests(warm_dp_spec)
        lines = [
            _sse_frame({"choices": [{"delta": {"content": "ok"}}]}),
            _sse_frame({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            _sse_frame({"choices": [], "usage": {"prompt_tokens": 512, "completion_tokens": 1}}),
            "data: [DONE]",
        ]
        client = _CapturingAsyncClient(lines)
        engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
        with mock.patch.object(httpx_engine.httpx2, "AsyncClient", return_value=client):
            traces, meta = asyncio.run(engine._execute_httpx(warm_reqs, spec=warm_dp_spec, stop_ev=threading.Event()))
        self.assertEqual(len(traces), 4)
        self.assertEqual(meta["prefix_prime_requests"], 4)
        self.assertEqual(meta["prefix_prime_ok_count"], 4)
        self.assertNotIn("prefix_prime_warning", meta)
        prime_ranks = [
            p.get("data_parallel_rank") for p in client.payloads if "Prefix Cache Prime" in str(p)
        ]
        self.assertEqual(prime_ranks, [0, 1, 2, 3])
        measured_ranks = [
            p.get("data_parallel_rank")
            for p in client.payloads
            if "Prefix Cache Prime" not in str(p) and "inferbench warmup probe" not in str(p)
        ]
        # Measured sequence must start cleanly at rank 0 despite 1 warmup + 4 primes
        self.assertEqual(sorted(measured_ranks), [0, 1, 2, 3])

        # Failing prime emits prefix_prime_warning
        class _FailingPrimeClient(_CapturingAsyncClient):
            def stream(self, method: str, url: str, *, json: dict[str, object], headers: dict[str, str]) -> _CapturingStream:
                st = super().stream(method, url, json=json, headers=headers)
                if "Prefix Cache Prime" in str(json):
                    st.status_code = 503
                return st

        fail_client = _FailingPrimeClient(lines)
        with mock.patch.object(httpx_engine.httpx2, "AsyncClient", return_value=fail_client):
            _ftr, fmeta = asyncio.run(engine._execute_httpx(warm_reqs, spec=warm_dp_spec, stop_ev=threading.Event()))
        self.assertEqual(fmeta["prefix_prime_ok_count"], 0)
        self.assertIn("prefix_prime_warning", fmeta)

        # String "false" disables prefix_prime_barrier consistently
        disabled_reqs = build_prefix_cold_warm_requests(
            StageSpec(
                seq_no=2,
                stage_name="warm_off",
                node_id="n1",
                profile="prefix_cold_warm",
                target_urls=("http://127.0.0.1:8000",),
                concurrency=2,
                num_requests=2,
                prompt_tokens=512,
                max_tokens=32,
                extra_params={"phase": "warm", "prefix_prime_barrier": "false"},
            )
        )
        self.assertTrue(all(not r.extra.get("prefix_prime_barrier") for r in disabled_reqs))

    def test_conversation_replay_repeat_compacts_bounded_history_and_evalscope_invalid_json(self) -> None:
        repeat_spec = StageSpec(
            seq_no=1,
            stage_name="r_rep",
            node_id="n1",
            profile="conversation_replay",
            target_urls=("http://127.0.0.1:8000",),
            concurrency=1,
            num_requests=6,
            prompt_tokens=1024,
            max_tokens=32,
            extra_params={
                "repeat": True,
                "trace_records": [
                    {"session_id": "s1", "prompt_tokens": 256, "max_tokens": 32},
                    {"session_id": "s1", "prompt_tokens": 768, "max_tokens": 32},
                ],
            },
        )
        reqs = build_conversation_replay_requests(repeat_spec)
        self.assertEqual([r.user_id for r in reqs], ["s1"] * 6)
        self.assertEqual([r.turn_idx for r in reqs], [0, 1, 2, 3, 4, 5])
        c_cycle0 = sum(len(m["content"]) for m in reqs[0].payload["messages"])
        c_cycle1 = sum(len(m["content"]) for m in reqs[2].payload["messages"])
        c_cycle2 = sum(len(m["content"]) for m in reqs[4].payload["messages"])
        # Bounded across repeat cycles instead of snowballing past 768*4 chars
        self.assertLess(abs(c_cycle1 - c_cycle0), 128)
        self.assertLess(abs(c_cycle2 - c_cycle0), 128)

        with tempfile.TemporaryDirectory() as td, self.assertRaisesRegex(ValueError, "valid JSON object"):
            EvalScopeAdapter(runner=None).build_command(  # type: ignore[arg-type]
                StageSpec(
                    seq_no=1,
                    stage_name="ev_bad",
                    node_id="n",
                    profile="smoke",
                    target_urls=("http://127.0.0.1:8000",),
                    extra_params={"extra_args": "{not-json}"},
                ),
                out_dir=Path(td),
            )


if __name__ == "__main__":
    unittest.main()
