"""Offline unit tests for Issue #119 industry best-practice atomic upgrades."""

from __future__ import annotations

import json
import statistics
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from inferbench.adapters.collectors.engine_prom import parse_prometheus_text
from inferbench.adapters.loadgen.external.sglang_bench_adapter import SGLangBenchAdapter
from inferbench.adapters.loadgen.external.vllm_bench_adapter import VLLMBenchAdapter
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.profiles.atomic_profiles import (
    build_coding_branching_tree_requests,
    build_heavy_tail_replay_requests,
    build_spec_decode_code_edit_requests,
    build_tool_call_gate_requests,
)
from inferbench.adapters.loadgen.profiles.extended_profiles import (
    build_kv_cache_eviction_thrash_requests,
    build_poisson_burst_arrival_requests,
    build_rag_shared_knowledge_qa_requests,
    build_structured_json_constrained_requests,
)
from inferbench.adapters.loadgen.resilience import PoissonPacer
from inferbench.adapters.loadgen.sse_metrics import (
    accumulate_tool_call_deltas,
    ordered_tool_calls,
    parse_sse_frame,
)
from inferbench.adapters.loadgen.validators import (
    validate_json_schema_responses,
    validate_tool_call_responses,
)
from inferbench.domain.models import LoadGenEngine, NormalizedBenchResult, StageSpec
from inferbench.domain.policies import evaluate_env_probe_gate


def _spec(profile: str, **overrides: object) -> StageSpec:
    defaults: dict[str, object] = {
        "seq_no": 1,
        "stage_name": f"st_{profile}",
        "node_id": "n1",
        "profile": profile,
        "model": "test-model",
        "concurrency": 4,
        "num_requests": 8,
        "prompt_tokens": 512,
        "max_tokens": 64,
        "target_urls": ("http://127.0.0.1:8000",),
    }
    defaults.update(overrides)
    return StageSpec(**defaults)  # type: ignore[arg-type]


class TestIssue119BestPractices(unittest.TestCase):
    def test_native_tool_calls_sse_and_validator(self) -> None:
        native_reqs = build_tool_call_gate_requests(_spec("tool_call_gate", num_requests=2))
        self.assertIn("tools", native_reqs[0].payload)
        self.assertEqual(native_reqs[0].payload["tool_choice"], "required")

        fallback_reqs = build_tool_call_gate_requests(
            _spec("tool_call_gate", num_requests=2, extra_params={"use_native_tools": False})
        )
        self.assertNotIn("tools", fallback_reqs[0].payload)

        acc: dict[int, dict[str, object]] = {}
        f1 = parse_sse_frame(
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function",'
            '"function":{"name":"read_file","arguments":"{\\"path\\": \\"a.py\\","}}]}}]}'
        )
        f2 = parse_sse_frame(
            'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
            '"function":{"arguments":"\\"start_line\\":1,\\"end_line\\":10}"}}]}}]}'
        )
        assert f1 is not None and f2 is not None
        accumulate_tool_call_deltas(acc, f1.tool_calls)
        accumulate_tool_call_deltas(acc, f2.tool_calls)
        calls = ordered_tool_calls(acc)
        res = validate_tool_call_responses(
            {
                "ok": json.dumps({"__native_tool_calls__": calls}),
                "bad": json.dumps(
                    {
                        "__native_tool_calls__": [
                            {"function": {"name": "unknown_tool", "arguments": "{}"}}
                        ]
                    }
                ),
            }
        )
        self.assertEqual(res["native_tool_call_count"], 2)
        self.assertEqual(res["native_tool_call_valid_rate"], 0.5)

    def test_json_schema_default_and_recursive_validator(self) -> None:
        strict_reqs = build_structured_json_constrained_requests(
            _spec("structured_json_constrained", num_requests=2)
        )
        self.assertEqual(strict_reqs[0].payload["response_format"]["type"], "json_schema")
        self.assertTrue(strict_reqs[0].payload["response_format"]["json_schema"]["strict"])

        obj_reqs = build_structured_json_constrained_requests(
            _spec("structured_json_constrained", num_requests=2, extra_params={"use_json_schema": False})
        )
        self.assertEqual(obj_reqs[0].payload["response_format"], {"type": "json_object"})

        res = validate_json_schema_responses(
            {
                "ok": json.dumps(
                    {
                        "summary": "ok",
                        "severity": "low",
                        "findings": [{"id": "f1", "component": "kv", "risk": "low"}],
                        "actions": ["scale"],
                    }
                ),
                "bad_finding": json.dumps(
                    {
                        "summary": "ok",
                        "severity": "low",
                        "findings": [{"id": "", "component": "kv", "risk": "low"}],
                        "actions": ["scale"],
                    }
                ),
                "bad_action": json.dumps(
                    {
                        "summary": "ok",
                        "severity": "low",
                        "findings": [],
                        "actions": [123],
                    }
                ),
            }
        )
        self.assertEqual(res["valid_schema_count"], 1)
        self.assertAlmostEqual(res["schema_valid_rate"], 0.3333, places=3)

    def test_poisson_gamma_burstiness_and_decoupled_length(self) -> None:
        reqs = build_poisson_burst_arrival_requests(
            _spec("poisson_burst_arrival", num_requests=20, prompt_tokens=1024)
        )
        self.assertEqual({r.prompt_tokens_est for r in reqs}, {1024})

        def _sample_cv(burstiness: float) -> float:
            clock = [0.0]
            pacer = PoissonPacer(10.0, seed=7, burstiness=burstiness, clock=lambda: clock[0])
            gaps = [pacer.reserve_delay() for _ in range(300)]
            return statistics.pstdev(gaps) / max(1e-6, statistics.mean(gaps))

        self.assertGreater(_sample_cv(0.3), _sample_cv(4.0))

    def test_dual_stream_pd_interference_overlaps(self) -> None:
        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                _ = self.rfile.read(length)
                time.sleep(0.03)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                events = [
                    'data: {"choices":[{"delta":{"content":"a"}}]}\n\n',
                    'data: {"choices":[{"delta":{"content":"b"},"finish_reason":"stop"}]}\n\n',
                    'data: {"choices":[],"usage":{"prompt_tokens":64,"completion_tokens":2}}\n\n',
                    "data: [DONE]\n\n",
                ]
                self.wfile.write("".join(events).encode("utf-8"))
                self.wfile.flush()

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            spec = _spec(
                "prefill_decode_interference",
                target_urls=(url,),
                concurrency=4,
                num_requests=8,
                prompt_tokens=256,
                extra_params={"bg_prompt_tokens": 128, "burst_prompt_tokens": 256, "burst_interval_sec": 0.01},
            )
            with tempfile.TemporaryDirectory() as td:
                res = HttpxAsyncLoadGen(BUILTIN_PROFILES).run(spec, work_dir=Path(td))
            self.assertGreater(res.normalized.extra.get("interference_overlap_ratio", 0.0), 0.0)
            self.assertIn("itl_p99_ms", res.normalized.extra["template_breakdown"]["bg_decode"])
        finally:
            srv.shutdown()
            srv.server_close()
            th.join(timeout=2)

    def test_branching_tree_spec_decode_rag_kv_and_heavy_tail_trace(self) -> None:
        tree_reqs = build_coding_branching_tree_requests(
            _spec("coding_branching_tree", num_requests=12, extra_params={"branch_factor": 3, "branch_depth": 3})
        )
        self.assertTrue(tree_reqs[0].extra.get("root_warmup_barrier"))
        self.assertEqual({r.extra["depth_idx"] for r in tree_reqs}, {0, 1, 2})

        spec_reqs = build_spec_decode_code_edit_requests(
            _spec("spec_decode_code_edit", num_requests=3, prompt_tokens=256)
        )
        self.assertNotEqual(
            spec_reqs[0].payload["messages"][0]["content"],
            spec_reqs[1].payload["messages"][0]["content"],
        )

        rag_reqs = build_rag_shared_knowledge_qa_requests(
            _spec(
                "rag_shared_knowledge_qa",
                num_requests=16,
                prompt_tokens=512,
                extra_params={"doc_blocks": 4, "doc_distribution": "zipf"},
            )
        )
        self.assertTrue(all(r.user_id == f"rag_doc_{r.extra['doc_idx']:02d}" for r in rag_reqs))

        kv_reqs = build_kv_cache_eviction_thrash_requests(
            _spec(
                "kv_cache_eviction_thrash",
                num_requests=20,
                prompt_tokens=512,
                extra_params={"pool_count": 4, "pool_distribution": "zipf"},
            )
        )
        self.assertTrue(all(r.extra["pool_distribution"] == "zipf" for r in kv_reqs))

        with tempfile.TemporaryDirectory() as td:
            trace_file = Path(td) / "mooncake.jsonl"
            trace_file.write_text(
                "\n".join(
                    [
                        json.dumps({"input_length": 1024, "output_length": 32}),
                        json.dumps({"input_length": 20480, "output_length": 64}),
                        json.dumps({"input_length": 45000, "output_length": 16}),
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            ht_reqs = build_heavy_tail_replay_requests(
                _spec("heavy_tail_replay", num_requests=3, extra_params={"trace_path": str(trace_file)})
            )
            self.assertEqual([r.prompt_tokens_est for r in ht_reqs], [1024, 20480, 45000])

    def test_engine_prom_parses_spec_decode_metrics(self) -> None:
        snap = parse_prometheus_text(
            "sglang:spec_accept_length 3.25\nsglang:spec_accept_rate 0.72\n"
        )
        self.assertEqual(snap.spec_accept_length, 3.25)
        self.assertEqual(snap.spec_accept_rate, 0.72)

    def test_env_probe_gate_checks_target_model_loaded(self) -> None:
        res = NormalizedBenchResult(
            engine=LoadGenEngine.HTTPX,
            profile="env_probe",
            load_mode="remote",  # type: ignore[arg-type]
            model="wanted-model",
            concurrency=1,
            total_requests=1,
            ok_count=0,
            error_count=1,
            wall_sec=0.05,
            extra={
                "models_probe": {"models": ["other-model"]},
                "require_model_loaded": True,
                "target_model": "wanted-model",
                "loaded_models": ["other-model"],
                "target_model_loaded": False,
            },
        )
        ev = evaluate_env_probe_gate(res)
        self.assertEqual(ev.verdict.value, "FAIL")
        checks = {c.name: c for c in ev.checks}
        self.assertFalse(checks["env_probe_model_availability"].passed)

    def test_external_adapters_forward_burstiness_prefix_and_warmups(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tok_dir = Path(td) / "tok"
            tok_dir.mkdir()
            spec = _spec(
                "long_context",
                prompt_tokens=4096,
                extra_params={
                    "tokenizer_path": str(tok_dir),
                    "burstiness": 0.5,
                    "shared_prefix_ratio": 0.5,
                    "warmup_requests": 3,
                },
            )
            v_cmd = VLLMBenchAdapter(runner=None).build_command(spec, out_dir=Path(td))  # type: ignore[arg-type]
            s_cmd = SGLangBenchAdapter(runner=None).build_command(spec, out_dir=Path(td))  # type: ignore[arg-type]
        for cmd in (v_cmd, s_cmd):
            self.assertIn("--burstiness", cmd)
            self.assertIn("0.5", cmd)
            self.assertIn("--random-prefix-len", cmd)
            self.assertIn("2048", cmd)
            self.assertIn("--num-warmups", cmd)
            self.assertIn("3", cmd)


if __name__ == "__main__":
    unittest.main()
