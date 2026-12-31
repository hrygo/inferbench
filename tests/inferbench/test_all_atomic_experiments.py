"""Exhaustive contract and closed-loop tests for all 19 atomic experiments."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.application.atom_catalog import ATOM_CATALOG
from inferbench.domain.models import (
    ExperimentStatus,
    LoadGenEngine,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.control_api.service import ControlPlaneService


class _AtomicHTTPServer(ThreadingHTTPServer):
    # Keep the in-process mock from throttling legitimate 8-24 way concurrency.
    request_queue_size = 256


class _AtomicMockSSE:
    """Threaded OpenAI-compatible SSE target with deterministic profile-specific replies."""

    def __init__(self) -> None:
        self.call_count = 0
        self._lock = threading.Lock()
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                with outer._lock:
                    outer.call_count += 1
                if self.path.endswith("/v1/embeddings"):
                    inputs = payload.get("input") or []
                    body = json.dumps(
                        {
                            "object": "list",
                            "data": [{"object": "embedding", "index": i, "embedding": [0.1, 0.2]} for i in range(len(inputs))],
                            "usage": {"prompt_tokens": 64, "total_tokens": 64},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    return
                if self.path.endswith("/v1/rerank"):
                    docs = payload.get("documents") or []
                    body = json.dumps(
                        {
                            "results": [{"index": i, "relevance_score": 0.9 - i * 0.05} for i in range(len(docs))],
                            "usage": {"total_tokens": 64},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    return
                if not self.path.endswith("/chat/completions"):
                    self.send_response(404)
                    self.end_headers()
                    return
                text = " ".join(
                    str(message.get("content") or "")
                    for message in (payload.get("messages") or [])
                    if isinstance(message, dict)
                )

                # Make the cold/warm ablation deterministic enough for insight extraction.
                if "cold-unique" in text:
                    time.sleep(0.012)
                elif "shared-root" in text and "# Task" in text:
                    time.sleep(0.002)
                else:
                    time.sleep(0.0005)

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                if payload.get("tools"):
                    chunks = [
                        {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "id": "call_0",
                                    "type": "function",
                                    "function": {"name": "read_file", "arguments": '{"path": "models.py", '},
                                }
                            ]
                        },
                        {
                            "tool_calls": [
                                {
                                    "index": 0,
                                    "function": {"arguments": '"start_line": 1, "end_line": 80}'},
                                }
                            ]
                        },
                    ]
                elif "tool router" in text or '"tool"' in text:
                    chunks = [
                        {"content": '{"tool": '},
                        {"content": '"read_file", '},
                        {"content": '"arguments": {"path": "models.py"}}'},
                    ]
                elif "exact schema" in text:
                    chunks = [
                        {
                            "content": (
                                '{"summary":"ok","severity":"low",'
                                '"findings":[{"id":"f1","component":"kv_cache","risk":"low"}],'
                                '"actions":["monitor"]}'
                            )
                        }
                    ]
                elif "Think carefully step by step" in text:
                    chunks = [
                        {"reasoning_content": "step 1; "},
                        {"reasoning_content": "step 2; "},
                        {"content": "final answer; "},
                        {"content": "done"},
                    ]
                else:
                    chunks = [{"content": "tok0 "}, {"content": "tok1 "}, {"content": "tok2"}]

                events = []
                for idx, chunk in enumerate(chunks):
                    event = {
                        "choices": [
                            {
                                "index": 0,
                                "delta": chunk,
                                "finish_reason": "stop" if idx == len(chunks) - 1 else None,
                            }
                        ]
                    }
                    if payload.get("logprobs") and chunk.get("content"):
                        event["choices"][0]["logprobs"] = {
                            "content": [
                                {
                                    "token": chunk["content"],
                                    "logprob": -0.05,
                                    "top_logprobs": [
                                        {"token": chunk["content"], "logprob": -0.05},
                                        {"token": "alt", "logprob": -3.1},
                                    ],
                                }
                            ]
                        }
                    events.append(f"data: {json.dumps(event)}\n\n")
                cached_tokens = 96 if ("shared-root" in text and "# Task" in text) else 0
                usage_event = {
                    "choices": [],
                    "usage": {
                        "prompt_tokens": 128,
                        "completion_tokens": len(chunks),
                        "prompt_tokens_details": {"cached_tokens": cached_tokens},
                    },
                }
                reasoning_deltas = sum(1 for chunk in chunks if chunk.get("reasoning_content"))
                if reasoning_deltas:
                    usage_event["usage"]["completion_tokens_details"] = {"reasoning_tokens": reasoning_deltas}
                events.append(f"data: {json.dumps(usage_event)}\n\n")
                events.append("data: [DONE]\n\n")
                # Write one deterministic response so CI scheduler jitter between chunks
                # cannot inflate token-to-token timing past the TPOT safety gate.
                self.wfile.write("".join(events).encode("utf-8"))
                self.wfile.flush()

        self._server = _AtomicHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class _AtomicTransport:
    """Minimal node transport for env_probe and telemetry collection."""

    def __init__(self) -> None:
        self.health_calls = 0
        self.probe_models_calls = 0

    def health(self, node: Any) -> dict[str, Any]:
        self.health_calls += 1
        return {"status": "ok", "node_id": node.node_id}

    def probe_models(self, node: Any, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        self.probe_models_calls += 1
        return {"node_id": node.node_id, "ports": list(ports), "models": ["DeepSeek-V4-Flash"]}

    def collect_preflight(self, node: Any) -> bytes:
        return b"fake-preflight-tar-gz"

    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True, "run_id": run_id, "ttl_sec": ttl_sec}

    def renew_lease(self, node: Any, *, run_id: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True, "run_id": run_id, "ttl_sec": ttl_sec}

    def release_lease(self, node: Any, *, run_id: str) -> dict[str, Any]:
        return {"ok": True, "run_id": run_id}

    def collect_metrics(self, node: Any, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(
            ts_ns=time.time_ns(),
            node_id=node.node_id,
            vendor=Vendor.HYGON,
            hbm_peak_pct=42.0,
            host_ram_pct=31.0,
            engine_retracted_total=0,
            engine_cache_hit_rate=0.91,
        )


def _stage_spec(template: Any, atom_id: str) -> StageSpec:
    return StageSpec(
        seq_no=1,
        stage_name=f"test_{atom_id}",
        node_id="node-test",
        profile=template.profile,
        model="DeepSeek-V4-Flash",
        concurrency=template.concurrency,
        num_requests=template.num_requests,
        prompt_tokens=template.prompt_tokens,
        max_tokens=min(template.max_tokens, 64) if template.max_tokens else 0,
        target_urls=("http://127.0.0.1:30000",),
        extra_params=dict(template.extra_params),
        estimated_duration_sec=template.estimated_duration_sec,
    )


def _prompt_text(req: Any) -> str:
    return "\n".join(
        str(message.get("content") or "")
        for message in (req.payload.get("messages") or [])
        if isinstance(message, dict)
    )


def _estimated_prompt_tokens(req: Any) -> int:
    messages = req.payload.get("messages")
    if messages is None:
        messages = req.payload.get("prompt", "")
    return max(1, len(json.dumps(messages, ensure_ascii=False)) // 4)


class AllAtomicExperimentsTest(unittest.TestCase):
    def test_catalog_profiles_match_declared_counts_lengths_and_shapes(self) -> None:
        fixed_size_profiles = {
            "ab",
            "coding_branching_tree",
            "coding_long_horizon",
            "disaggregated_pd_transfer",
            "kv_cache_eviction_thrash",
            "long_context",
            "multi_lora_adapter_switch",
            "prefix_cold_warm",
            "prefix_ratio_matrix",
            "rag_shared_knowledge_qa",
            "reasoning_cot_asymmetric",
            "slo_knee_point_finder",
            "smoke",
            "spec_decode_code_edit",
            "structured_json_constrained",
            "tool_call_gate",
        }

        planned_by_atom: dict[str, list[list[Any]]] = {}
        for atom_id, atom in ATOM_CATALOG.items():
            planned_by_atom[atom_id] = []
            for template in atom.stage_templates:
                if template.profile in ("env_probe", "cache_cleanup"):
                    continue
                self.assertIn(template.profile, BUILTIN_PROFILES)
                spec = _stage_spec(template, atom_id)
                requests = BUILTIN_PROFILES[template.profile](spec)
                planned_by_atom[atom_id].append(requests)
                expected_count = 64 if template.profile == "soak_endurance" else spec.num_requests
                self.assertEqual(len(requests), expected_count, f"{atom_id}:{template.profile}")
                self.assertTrue(all(req.req_id and req.payload for req in requests))
                if template.profile in fixed_size_profiles:
                    for req in requests:
                        ratio = _estimated_prompt_tokens(req) / max(1, spec.prompt_tokens)
                        self.assertGreaterEqual(ratio, 0.90, f"{atom_id}:{template.profile}:{ratio}")
                        self.assertLessEqual(ratio, 1.10, f"{atom_id}:{template.profile}:{ratio}")

        self.assertEqual(len(ATOM_CATALOG), 27)
        self.assertEqual(sum(len(atom.stage_templates) for atom in ATOM_CATALOG.values()), 38)

        # Cold -> Warm pair must preserve a high shared-prefix ratio without treating cold as warm.
        cold_reqs, warm_reqs = planned_by_atom["prefix_cold_warm_pair"]
        self.assertTrue(all(req.is_cold for req in cold_reqs))
        self.assertTrue(all(not req.is_cold for req in warm_reqs))
        shared = os.path.commonprefix([_prompt_text(warm_reqs[0]), _prompt_text(warm_reqs[1])])
        self.assertGreaterEqual(len(shared) / len(_prompt_text(warm_reqs[0])), 0.75)

        # 0/50/85% ratio matrix must expose all three tags and preserve the declared ratios.
        ratio_tags = {req.template_id for reqs in planned_by_atom["prefix_ratio_matrix"] for req in reqs}
        self.assertEqual(ratio_tags, {"prefix_ratio_0", "prefix_ratio_50", "prefix_ratio_85"})

        # Multi-user coding session must honor 24 requests = 6 users x 4 turns.
        multi_reqs = planned_by_atom["coding_multiturn_session"][0]
        user_counts = Counter(req.user_id for req in multi_reqs)
        self.assertEqual(len(user_counts), 6)
        self.assertEqual(set(user_counts.values()), {4})
        self.assertEqual({req.turn_idx for req in multi_reqs}, {0, 1, 2, 3})
        self.assertTrue(all(req.extra.get("tool_pause_ms") == 250 for req in multi_reqs))
        shared_session = os.path.commonprefix([_prompt_text(multi_reqs[0]), _prompt_text(multi_reqs[1])])
        self.assertGreaterEqual(len(shared_session) / len(_prompt_text(multi_reqs[0])), 0.50)

        # Branching tree must exercise all four branches while sharing the root context.
        branch_reqs = planned_by_atom["coding_branching_tree"][0]
        self.assertEqual(len({req.extra["branch_id"] for req in branch_reqs}), 4)
        self.assertEqual(sum(1 for req in branch_reqs if req.template_id == "coding_tree_root"), 1)

        # P/D interference must keep the configured 75/25 stream split and token buckets.
        interference = planned_by_atom["prefill_decode_interference"][0]
        self.assertEqual(
            Counter(req.template_id for req in interference),
            {"bg_decode": 12, "burst_prefill": 4},
        )
        for req in interference:
            expected_tokens = 1024 if req.template_id == "bg_decode" else 24576
            self.assertEqual(req.prompt_tokens_est, expected_tokens)
            actual_ratio = _estimated_prompt_tokens(req) / expected_tokens
            self.assertGreaterEqual(actual_ratio, 0.90)
            self.assertLessEqual(actual_ratio, 1.10)

        # Context ladder must actually grow 4K -> 16K -> 32K -> 64K.
        ladder = ATOM_CATALOG["context_length_ladder"]
        self.assertEqual([t.prompt_tokens for t in ladder.stage_templates], [4096, 16384, 32768, 65536])

        # Goodput sweep must scan the declared concurrency ladder under explicit SLO thresholds.
        goodput = ATOM_CATALOG["goodput_concurrency_sweep"]
        self.assertEqual([t.concurrency for t in goodput.stage_templates], [4, 12, 24])
        self.assertTrue(all(t.extra_params.get("slo_ttft_ms") == 2000.0 for t in goodput.stage_templates))
        self.assertTrue(all(t.extra_params.get("slo_tpot_ms") == 50.0 for t in goodput.stage_templates))

        # Unified intelligence evaluation must remain a 30-question, 8-dimension snapshot by default.
        intel = planned_by_atom["intel_5d_eval"][0]
        self.assertEqual(len(intel), 30)
        self.assertEqual(len({req.extra["dimension"] for req in intel}), 8)
        self.assertTrue(all("expected" not in req.payload and "grader_type" not in req.payload for req in intel))

        # Heavy-tail replay must stratify deterministically to 90/8/2 (with one tail floor for small runs).
        heavy_tail = planned_by_atom["heavy_tail_trace_replay"][0]
        self.assertEqual(
            Counter(req.template_id for req in heavy_tail),
            {
                "heavy_tail_normal": 22,
                "heavy_tail_medium_long": 2,
                "heavy_tail_tail_gt40k": 1,
            },
        )
        expected_bucket_tokens = {
            "heavy_tail_normal": 8192,
            "heavy_tail_medium_long": 20480,
            "heavy_tail_tail_gt40k": 40960,
        }
        for req in heavy_tail:
            self.assertEqual(req.prompt_tokens_est, expected_bucket_tokens[req.template_id])

        # KV eviction and RAG must each rotate through their declared working-set pools.
        eviction = planned_by_atom["kv_cache_eviction_thrash"][0]
        eviction_by_pool = Counter(req.template_id for req in eviction)
        self.assertEqual(set(eviction_by_pool), {"kv_pool_0", "kv_pool_1", "kv_pool_2"})
        self.assertEqual(set(eviction_by_pool.values()), {8})
        self.assertEqual(sum(1 for req in eviction if req.is_cold), 3)

        rag = planned_by_atom["rag_shared_knowledge_qa"][0]
        self.assertEqual(
            Counter(req.template_id for req in rag),
            {"rag_doc_0": 8, "rag_doc_1": 8},
        )
        self.assertEqual(sum(1 for req in rag if req.is_cold), 2)

        # Poisson open-loop profile must preserve its steady/burst cadence.
        poisson = planned_by_atom["poisson_burst_arrival"][0]
        self.assertEqual(
            Counter(req.template_id for req in poisson),
            {"poisson_steady": 29, "poisson_burst": 3},
        )

        # Structured output must carry strict json_schema response_format, and soak must rotate all four buckets.
        structured = planned_by_atom["structured_json_constrained"][0]
        self.assertTrue(
            all(
                (req.payload.get("response_format") or {}).get("type") == "json_schema"
                for req in structured
            )
        )
        soak = planned_by_atom["soak_endurance_stability"][0]
        self.assertEqual(
            Counter(req.template_id for req in soak),
            {
                "soak_short_chat": 16,
                "soak_shared_prefix": 16,
                "soak_long_ctx": 16,
                "soak_code_gen": 16,
            },
        )

        # Router session affinity must default to 16 independent sticky sessions x 4 turns.
        rsa = planned_by_atom["router_session_affinity_kv"][0]
        self.assertEqual(len(rsa), 64)
        self.assertEqual(len({req.user_id for req in rsa}), 16)
        self.assertEqual(
            Counter(req.template_id for req in rsa),
            {"sticky_turn_0_cold": 16, "sticky_turn_warm": 48},
        )

    def test_all_19_atoms_execute_closed_loop_and_emit_insights(self) -> None:
        server = _AtomicMockSSE()
        transport = _AtomicTransport()
        try:
            with tempfile.TemporaryDirectory() as td:
                router = LoadGenRouter({LoadGenEngine.HTTPX: HttpxAsyncLoadGen(BUILTIN_PROFILES)})
                svc = ControlPlaneService(
                    state_dir=Path(td),
                    transport=transport,  # type: ignore[arg-type]
                    loadgen_router=router,
                )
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

                overrides: dict[str, dict[str, Any]] = {}
                for atom_id in ATOM_CATALOG:
                    ov: dict[str, Any] = {"max_tokens": 16, "num_requests": 4}
                    if atom_id == "coding_multiturn_session":
                        ov["num_requests"] = 8
                    elif atom_id == "context_length_ladder":
                        ov["num_requests"] = 2
                    elif atom_id == "prefill_decode_interference":
                        ov["num_requests"] = 8
                    elif atom_id == "intel_5d_eval":
                        ov["num_requests"] = 8
                    elif atom_id == "heavy_tail_trace_replay":
                        ov["num_requests"] = 10
                        ov["extra_params"] = {"request_rate": 50.0}
                    elif atom_id == "poisson_burst_arrival":
                        ov["num_requests"] = 8
                        ov["extra_params"] = {"request_rate": 50.0}
                    elif atom_id == "slo_knee_point_finder":
                        ov["num_requests"] = 4
                        ov["extra_params"] = {
                            "probe_requests_per_step": 4,
                            "rate_bounds": [20.0, 60.0],
                        }
                    elif atom_id == "soak_endurance_stability":
                        ov["num_requests"] = 8
                        ov["extra_params"] = {
                            "duration_sec": 2,
                            "window_sec": 5,
                            "request_rate": 50.0,
                            "warmup_requests": 0,
                        }
                    overrides[atom_id] = ov

                composed = svc.compose_experiment(
                    {
                        "name": "all-19-atomic",
                        "node_id": "node-test",
                        "atom_ids": list(ATOM_CATALOG),
                        "engine": "httpx",
                        "model": "DeepSeek-V4-Flash",
                        "target_urls": [server.url],
                        "overrides": overrides,
                        "create_draft": True,
                    }
                )
                self.assertEqual(
                    len(composed["plan"]["stages"]),
                    sum(len(atom.stage_templates) for atom in ATOM_CATALOG.values()),
                )
                self.assertEqual(
                    {stage["extra_params"]["atom_id"] for stage in composed["plan"]["stages"]},
                    set(ATOM_CATALOG),
                )

                experiment = composed["experiment"]
                run = svc.orchestrator.confirm_and_run(
                    experiment["experiment_id"],
                    expected_version=int(experiment["resource_version"]),
                    idempotency_key="all-19-atomic-e2e",
                )
                summary = run.summary or {}
                self.assertEqual(
                    run.status,
                    ExperimentStatus.COMPLETED,
                    {
                        "error": summary.get("error"),
                        "failed_stages": [
                            {
                                "stage": stage.get("stage_name"),
                                "status": stage.get("status"),
                                "gate_verdict": stage.get("gate_verdict"),
                                "error_count": (stage.get("metrics") or {}).get("error_count"),
                                "tpot_p95_ms": (stage.get("metrics") or {}).get("tpot_p95_ms"),
                            }
                            for stage in (summary.get("stages") or [])
                            if stage.get("status") != "COMPLETED" or stage.get("gate_verdict") == "FAIL"
                        ],
                    },
                )
                self.assertEqual(summary.get("overall_verdict"), "PASS")
                self.assertEqual(summary.get("error_count"), 0)
                stages = summary.get("stages") or []
                self.assertEqual(len(stages), len(composed["plan"]["stages"]))
                self.assertTrue(all(stage.get("status") == "COMPLETED" for stage in stages))
                self.assertTrue(all((stage.get("metrics") or {}).get("error_count", 0) == 0 for stage in stages))

                insights = summary.get("atomic_insights") or {}
                self.assertGreater(insights.get("cold_vs_warm_speedup", 0.0), 0.0)
                self.assertIsNotNone(insights.get("bg_decode_itl_p95_ms"))
                self.assertIsNotNone(insights.get("bg_decode_itl_p99_ms"))
                self.assertIsNotNone(insights.get("burst_prefill_ttft_p95_ms"))
                self.assertIsNotNone(insights.get("interference_overlap_ratio"))
                self.assertEqual(insights.get("tool_call_valid_rate"), 1.0)
                self.assertEqual(insights.get("native_tool_call_valid_rate"), 1.0)
                self.assertEqual(insights.get("schema_valid_rate"), 1.0)
                self.assertGreater(insights.get("reasoning_tokens_ratio", 0.0), 0.0)
                self.assertIn("truncation_rate", insights)
                self.assertGreater(insights.get("best_goodput_rps", 0.0), 0.0)
                self.assertTrue(insights.get("soak_windows"))
                self.assertIsInstance(insights.get("soak_drift"), dict)

                self.assertGreaterEqual(transport.health_calls, 1)
                self.assertGreaterEqual(transport.probe_models_calls, 1)
                self.assertGreater(server.call_count, 100)
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
