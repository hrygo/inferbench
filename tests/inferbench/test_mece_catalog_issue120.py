"""Issue #120 tests: 100% MECE catalog, real embedding/rerank HTTP, parity logprobs, PD transfer, SLO knee, multi-LoRA."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from inferbench.adapters.collectors.engine_prom import parse_prometheus_text
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles import (
    BUILTIN_PROFILES,
    DEPRECATED_PROFILE_ALIASES,
    resolve_profile_name,
)
from inferbench.application.atom_catalog import (
    ATOM_CATALOG,
    ATOM_CATEGORIES,
    SCENARIO_RECIPES,
    compose_experiment_spec,
)
from inferbench.application.insight_extractors import extract_atomic_insights
from inferbench.domain.models import LoadGenEngine, LoadMode, StageSpec, TelemetrySample, Vendor
from inferbench.interfaces.control_api.service import ControlPlaneService


class _StubTransport:
    def health(self, node: Any) -> dict[str, Any]:
        return {"status": "ok", "node_id": node.node_id}

    def probe_models(self, node: Any, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        return {"node_id": node.node_id, "ports": list(ports), "models": ["base-model"]}

    def collect_preflight(self, node: Any) -> bytes:
        return b""

    def acquire_lease(self, node: Any, *, run_id: str, idempotency_key: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True}

    def renew_lease(self, node: Any, *, run_id: str, ttl_sec: int = 600) -> dict[str, Any]:
        return {"ok": True}

    def release_lease(self, node: Any, *, run_id: str) -> dict[str, Any]:
        return {"ok": True}

    def collect_metrics(self, node: Any, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        return TelemetrySample(
            ts_ns=time.time_ns(),
            node_id=node.node_id,
            vendor=Vendor.HYGON,
            hbm_peak_pct=40.0,
            host_ram_pct=25.0,
            engine_retracted_total=0,
        )


class _MeceMockServer:
    """Mock HTTP server supporting /chat/completions (with logprobs), /v1/embeddings, and /v1/rerank."""

    def __init__(self, *, drift_second_pair: bool = False, hang_burst: bool = False, slo_knee_rps: float = 0.0) -> None:
        self.paths_called: list[str] = []
        self.models_called: list[str] = []
        self.payloads: list[tuple[str, dict[str, Any]]] = []
        self._seen_prompts: dict[str, int] = {}
        self._lock = threading.Lock()
        self._drift = drift_second_pair
        self._hang_burst = hang_burst
        self._slo_knee_rps = slo_knee_rps
        self._recent_ts: list[float] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, _fmt: str, *_args: object) -> None:
                return

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                with outer._lock:
                    outer.paths_called.append(self.path)
                    outer.models_called.append(str(payload.get("model") or ""))
                    outer.payloads.append((self.path, payload))

                if self.path == "/v1/embeddings":
                    inputs = payload.get("input") or []
                    body = json.dumps(
                        {
                            "object": "list",
                            "data": [{"object": "embedding", "index": i, "embedding": [0.1, 0.2]} for i in range(len(inputs))],
                            "usage": {"prompt_tokens": 48, "total_tokens": 48},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    return

                if self.path == "/v1/rerank":
                    docs = payload.get("documents") or []
                    body = json.dumps(
                        {
                            "results": [{"index": i, "relevance_score": 0.9 - i * 0.05} for i in range(len(docs))],
                            "usage": {"total_tokens": 52},
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    self.wfile.flush()
                    return

                prompt_text = " ".join(
                    str(m.get("content") or "") for m in (payload.get("messages") or []) if isinstance(m, dict)
                )
                with outer._lock:
                    occ = outer._seen_prompts.get(prompt_text, 0)
                    outer._seen_prompts[prompt_text] = occ + 1
                    now = time.monotonic()
                    outer._recent_ts.append(now)

                # Simulate rate-dependent TTFT for SLO knee convergence test.
                if outer._slo_knee_rps > 0:
                    req_rate_hint = float(payload.get("model", "0").split(":rps=")[-1]) if ":rps=" in str(payload.get("model", "")) else 0.0
                    _ = req_rate_hint
                    # Measure observed rate from timestamps in the last 0.4s window.
                    with outer._lock:
                        window = [t for t in outer._recent_ts if now - t <= 0.4]
                        obs_rps = len(window) / 0.4 if len(window) >= 2 else 0.0
                    if obs_rps > outer._slo_knee_rps:
                        time.sleep(0.18)
                    else:
                        time.sleep(0.005)

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()

                if outer._hang_burst and "Parity burst probe" in prompt_text:
                    # Simulate a hung burst completion (no tokens, empty finish_reason).
                    self.wfile.write(b"data: [DONE]\n\n")
                    self.wfile.flush()
                    return

                if payload.get("logprobs"):
                    drifted = outer._drift and occ >= 1
                    tok = "52" if drifted else "51"
                    top = (
                        [{"token": "52", "logprob": -0.05}, {"token": "51", "logprob": -3.2}]
                        if drifted
                        else [{"token": "51", "logprob": -0.05}, {"token": "52", "logprob": -3.2}]
                    )
                    ev = {
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": tok},
                                "logprobs": {"content": [{"token": tok, "logprob": -0.05, "top_logprobs": top}]},
                                "finish_reason": "stop",
                            }
                        ]
                    }
                    usage_ev = {"choices": [], "usage": {"prompt_tokens": 32, "completion_tokens": 1}}
                    self.wfile.write(
                        f"data: {json.dumps(ev)}\n\ndata: {json.dumps(usage_ev)}\n\ndata: [DONE]\n\n".encode("utf-8")
                    )
                    self.wfile.flush()
                    return

                events = [
                    {"choices": [{"index": 0, "delta": {"content": "ok "}, "finish_reason": None}]},
                    {"choices": [{"index": 0, "delta": {"content": "done"}, "finish_reason": "stop"}]},
                    {"choices": [], "usage": {"prompt_tokens": 64, "completion_tokens": 2}},
                ]
                self.wfile.write(
                    ("".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n").encode("utf-8")
                )
                self.wfile.flush()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2)


class MeceCatalogIssue120Test(unittest.TestCase):
    def test_mece_100_percent_bijection(self) -> None:
        atom_profiles = {t.profile for a in ATOM_CATALOG.values() for t in a.stage_templates}
        self.assertEqual(len(BUILTIN_PROFILES), 25)
        self.assertEqual(len(ATOM_CATALOG), 27)
        self.assertEqual(len(SCENARIO_RECIPES), 9)
        self.assertIn("pd_disaggregation", ATOM_CATEGORIES)
        self.assertEqual(set(BUILTIN_PROFILES) | {"env_probe", "cache_cleanup"}, atom_profiles)
        self.assertTrue(set(DEPRECATED_PROFILE_ALIASES).isdisjoint(BUILTIN_PROFILES))
        for old, canonical in DEPRECATED_PROFILE_ALIASES.items():
            self.assertIn(canonical, BUILTIN_PROFILES, old)
            resolved, warning = resolve_profile_name(old)
            self.assertEqual(resolved, canonical)
            self.assertIsNotNone(warning)

    def test_deprecated_profile_aliases_resolve_with_warning(self) -> None:
        srv = _MeceMockServer()
        try:
            with tempfile.TemporaryDirectory() as td:
                svc = ControlPlaneService(state_dir=Path(td), transport=_StubTransport())
                svc.register_node(
                    {
                        "node_id": "node-1",
                        "host_ip": "127.0.0.1",
                        "vendor": "hygon",
                        "arch": "x86_64",
                        "card_count": 8,
                        "capabilities": {"arch": "x86_64", "vendor": "hygon", "listening_ports": [8000]},
                    }
                )
                for old, canonical in DEPRECATED_PROFILE_ALIASES.items():
                    res = svc.plan_experiment(
                        {
                            "name": f"dep-{old}",
                            "stages": [
                                {
                                    "stage_name": f"s_{old}",
                                    "node_id": "node-1",
                                    "profile": old,
                                    "model": "base-model",
                                    "target_urls": [srv.url],
                                    "concurrency": 2,
                                    "num_requests": 4,
                                    "prompt_tokens": 128,
                                    "max_tokens": 16,
                                }
                            ],
                        }
                    )
                    self.assertTrue(any("deprecated profile" in w and canonical in w for w in res["warnings"]))

                engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
                spec = StageSpec(
                    seq_no=1,
                    stage_name="dep_zipf",
                    node_id="node-1",
                    profile="prefix_cache_zipf",
                    load_mode=LoadMode.REMOTE,
                    engine=LoadGenEngine.HTTPX,
                    target_urls=(srv.url,),
                    model="base-model",
                    concurrency=2,
                    num_requests=4,
                    prompt_tokens=128,
                    max_tokens=16,
                )
                run_res = engine.run(spec, work_dir=Path(td))
                self.assertEqual(run_res.normalized.ok_count, 4)
                self.assertEqual(run_res.normalized.extra["deprecated_profile_alias"]["canonical"], "kv_cache_eviction_thrash")
        finally:
            srv.close()

    def test_conversation_trace_replay_atom_and_causal_routing(self) -> None:
        atom = ATOM_CATALOG["conversation_trace_replay"]
        self.assertEqual(atom.category, "trace_replay")
        self.assertEqual(atom.routing_sensitivity, "session_affinity_required")
        reqs = BUILTIN_PROFILES["conversation_replay"](
            StageSpec(
                seq_no=1,
                stage_name="conv",
                node_id="node-1",
                profile="conversation_replay",
                model="base-model",
                concurrency=4,
                num_requests=8,
                prompt_tokens=512,
                max_tokens=64,
                target_urls=("http://127.0.0.1:30000",),
                extra_params={"sessions": 2, "turns": 4},
            )
        )
        self.assertEqual(len(reqs), 8)
        self.assertTrue(all(r.causal_group_key for r in reqs))

    def test_numeric_logprob_parity_identical_and_drifted_and_burst_hang(self) -> None:
        srv_ok = _MeceMockServer(drift_second_pair=False, hang_burst=False)
        srv_bad = _MeceMockServer(drift_second_pair=True, hang_burst=True)
        try:
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            with tempfile.TemporaryDirectory() as td:
                spec_ok = StageSpec(
                    seq_no=1,
                    stage_name="parity_ok",
                    node_id="node-1",
                    profile="parity",
                    model="base-model",
                    concurrency=2,
                    num_requests=8,
                    prompt_tokens=64,
                    max_tokens=16,
                    target_urls=(srv_ok.url,),
                    extra_params={"deterministic_samples": 4, "burst_samples": 4},
                )
                res_ok = engine.run(spec_ok, work_dir=Path(td))
                pm_ok = res_ok.normalized.extra["parity_metrics"]
                self.assertEqual(pm_ok["deterministic_match_rate"], 1.0)
                self.assertEqual(pm_ok["top5_logprob_kl_p95"], 0.0)
                self.assertEqual(pm_ok["burst_hang_count"], 0)
                self.assertEqual(pm_ok["logprobs_observed_requests"], 4)

                spec_bad = StageSpec(
                    seq_no=1,
                    stage_name="parity_bad",
                    node_id="node-1",
                    profile="parity",
                    model="base-model",
                    concurrency=2,
                    num_requests=8,
                    prompt_tokens=64,
                    max_tokens=16,
                    target_urls=(srv_bad.url,),
                    extra_params={"deterministic_samples": 4, "burst_samples": 4},
                )
                res_bad = engine.run(spec_bad, work_dir=Path(td))
                pm_bad = res_bad.normalized.extra["parity_metrics"]
                self.assertEqual(pm_bad["deterministic_match_rate"], 0.0)
                self.assertGreater(pm_bad["top5_logprob_kl_p95"], 0.0)
                self.assertEqual(pm_bad["burst_hang_count"], 4)
                insights = extract_atomic_insights([{"stage_name": "parity_bad", "metrics": res_bad.normalized.to_dict()}])
                self.assertEqual(insights["burst_hang_count"], 4)
        finally:
            srv_ok.close()
            srv_bad.close()

    def test_embedding_rerank_real_http_endpoints(self) -> None:
        srv = _MeceMockServer()
        try:
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            with tempfile.TemporaryDirectory() as td:
                spec = StageSpec(
                    seq_no=1,
                    stage_name="emb_rerank",
                    node_id="node-1",
                    profile="embedding_rerank",
                    model="embed-model",
                    concurrency=2,
                    num_requests=6,
                    prompt_tokens=128,
                    max_tokens=1,
                    target_urls=(srv.url,),
                    extra_params={"mode": "mixed", "batch_size": 2, "rerank_docs": 4},
                )
                res = engine.run(spec, work_dir=Path(td))
                self.assertEqual(res.normalized.ok_count, 6)
                self.assertEqual(srv.paths_called.count("/v1/embeddings"), 3)
                self.assertEqual(srv.paths_called.count("/v1/rerank"), 3)
                self.assertNotIn("/v1/chat/completions", srv.paths_called)
                summary = res.normalized.extra["embedding_rerank_summary"]
                self.assertEqual(summary["embedding"]["ok_count"], 3)
                self.assertEqual(summary["rerank"]["ok_count"], 3)
                for path, payload in srv.payloads:
                    if path == "/v1/embeddings":
                        self.assertIsInstance(payload.get("input"), list)
                    elif path == "/v1/rerank":
                        self.assertIn("query", payload)
                        self.assertIsInstance(payload.get("documents"), list)
        finally:
            srv.close()

    def test_disaggregated_pd_transfer_and_prom_metrics(self) -> None:
        spec = compose_experiment_spec(
            recipe_id="pd_disaggregated_tuning",
            node_id="node-1",
            model="base-model",
            target_urls=("http://127.0.0.1:30000",),
            available_engines={"httpx"},
        )
        stage_names = [s["stage_name"] for s in spec["stages"]]
        self.assertTrue(any("pd_kv_transfer" in s for s in stage_names))
        self.assertTrue(any("pd_decode_pool" in s for s in stage_names))
        self.assertTrue(any("slo_knee_finder" in s for s in stage_names))
        self.assertIn("8 维统一 500 题", SCENARIO_RECIPES["reasoning_model_eval"].description)

        prom = "\n".join(
            [
                "sglang:kv_transfer_time_seconds_sum 2.5",
                "sglang:kv_transfer_time_seconds_count 10",
            ]
        )
        snap = parse_prometheus_text(prom)
        self.assertEqual(snap.kv_transfer_time_avg_ms, 250.0)

    def test_slo_knee_point_finder_binary_convergence(self) -> None:
        srv = _MeceMockServer(slo_knee_rps=6.0)
        try:
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            with tempfile.TemporaryDirectory() as td:
                spec = StageSpec(
                    seq_no=1,
                    stage_name="slo_knee",
                    node_id="node-1",
                    profile="slo_knee_point_finder",
                    model="base-model",
                    concurrency=4,
                    num_requests=6,
                    prompt_tokens=128,
                    max_tokens=16,
                    target_urls=(srv.url,),
                    extra_params={
                        "slo_ttft_ms": 100.0,
                        "slo_tpot_ms": 100.0,
                        "slo_attainment_min": 0.90,
                        "rate_bounds": [2.0, 12.0],
                        "max_iterations": 5,
                        "probe_requests_per_step": 3,
                    },
                )
                res = engine.run(spec, work_dir=Path(td))
                search = res.normalized.extra["slo_knee_search"]
                self.assertGreaterEqual(search["iterations"], 3)
                self.assertEqual(len(search["scan_trajectory"]), search["iterations"])
                self.assertEqual(search["status"], "budget_exhausted")
                self.assertFalse(search["converged"])
                self.assertEqual(res.normalized.total_requests, len(res.traces))
                self.assertGreater(search["max_goodput_rps"], 0.0)
                self.assertGreaterEqual(search["knee_request_rate_rps"], 2.0)
                self.assertLessEqual(search["knee_request_rate_rps"], 12.0)
        finally:
            srv.close()

    def test_multi_lora_adapter_switch_uniform_and_zipf(self) -> None:
        srv = _MeceMockServer()
        try:
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            adapters = ["lora-alpha", "lora-beta", "lora-gamma"]
            with tempfile.TemporaryDirectory() as td:
                for strategy in ("uniform", "zipf"):
                    srv.models_called.clear()
                    spec = StageSpec(
                        seq_no=1,
                        stage_name=f"lora_{strategy}",
                        node_id="node-1",
                        profile="multi_lora_adapter_switch",
                        model="base-model",
                        concurrency=2,
                        num_requests=12,
                        prompt_tokens=128,
                        max_tokens=16,
                        target_urls=(srv.url,),
                        extra_params={"lora_models": adapters, "selection_strategy": strategy},
                    )
                    res = engine.run(spec, work_dir=Path(td))
                    self.assertEqual(res.normalized.ok_count, 12)
                    self.assertTrue(set(srv.models_called).issubset(set(adapters)))
                    self.assertIn("lora_adapter_breakdown", res.normalized.extra)
                    self.assertIn("lora_switch_jitter_ms", res.normalized.extra)
                    if strategy == "uniform":
                        self.assertEqual(set(res.normalized.extra["lora_adapter_breakdown"].keys()), set(adapters))
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
