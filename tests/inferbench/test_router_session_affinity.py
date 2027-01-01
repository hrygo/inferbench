"""Unit and end-to-end simulation tests for sgl-router session_aware KV-cache affinity."""

from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
from inferbench.adapters.loadgen.profiles.router_session_affinity import (
    build_router_session_affinity_requests,
)
from inferbench.adapters.storage.service_sqlite_repo import SqliteServiceRepo
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.atom_catalog import (
    ATOM_CATALOG,
    SCENARIO_RECIPES,
    compose_experiment_spec,
    resolve_atom_engine,
)
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.domain.inference_service import (
    InferenceService,
    ServiceMember,
    ServiceSource,
    TargetKind,
)
from inferbench.domain.models import (
    Arch,
    Node,
    NodeCapabilities,
    NodeStatus,
    StageSpec,
    Vendor,
)
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.control_api.schemas import ExperimentComposeRequest, model_to_dict

CUSTOM_HEADER = "x-deepseek-harness-session-id"


class _MockSessionAwareRouter:
    """Simulates sgl-router --policy session_aware --session-id-header <custom> over N workers."""

    def __init__(self, *, header_name: str = CUSTOM_HEADER, num_workers: int = 4) -> None:
        self.header_name = header_name.lower()
        self.num_workers = num_workers
        self.lock = threading.Lock()
        self.session_to_worker: dict[str, int] = {}
        self.worker_prefixes: list[set[str]] = [set() for _ in range(num_workers)]
        self.rr_cursor = 0
        self.received_headers: list[dict[str, str]] = []
        self.in_flight_by_session: dict[str, int] = {}
        self.overlap_detected = False
        self.turn_order_by_session: dict[str, list[int]] = {}
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    def start(self) -> str:
        router = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                # Gateway hides /server_info and /get_server_info
                self.send_response(404)
                self.end_headers()

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                payload = json.loads(raw.decode("utf-8"))
                hdrs = {k.lower(): v for k, v in self.headers.items()}
                content = str((payload.get("messages") or [{}])[-1].get("content") or "")
                # Identify session prefix block (first line contains unique session salt)
                first_line = content.splitlines()[0] if content else ""
                turn_idx = -1
                for line in content.splitlines():
                    if line.startswith("# Turn "):
                        try:
                            turn_idx = int(line.split("# Turn ", 1)[1].strip())
                        except ValueError:
                            turn_idx = -1
                        break

                session_hdr_val = hdrs.get(router.header_name, "").strip()
                with router.lock:
                    router.received_headers.append(hdrs)
                    if first_line:
                        cur_in = router.in_flight_by_session.get(first_line, 0)
                        if cur_in > 0:
                            router.overlap_detected = True
                        router.in_flight_by_session[first_line] = cur_in + 1
                        router.turn_order_by_session.setdefault(first_line, []).append(turn_idx)

                    if session_hdr_val:
                        if session_hdr_val not in router.session_to_worker:
                            router.session_to_worker[session_hdr_val] = len(router.session_to_worker) % router.num_workers
                        worker_idx = router.session_to_worker[session_hdr_val]
                    else:
                        # Avoid artificial modulo resonance when concurrency == num_workers:
                        # spread unpinned requests across distinct workers per session turn.
                        worker_idx = (router.rr_cursor + max(0, turn_idx)) % router.num_workers
                        router.rr_cursor += 1

                    cache_hit = first_line in router.worker_prefixes[worker_idx]
                    router.worker_prefixes[worker_idx].add(first_line)

                # Simulate realistic cold vs warm prefill TTFT gap
                time.sleep(0.005 if cache_hit else 0.035)

                with router.lock:
                    if first_line:
                        router.in_flight_by_session[first_line] = max(
                            0, router.in_flight_by_session.get(first_line, 1) - 1
                        )

                prompt_tokens = 1000
                cached_tokens = 850 if cache_hit else 0
                frames = [
                    {
                        "id": "chatcmpl-test",
                        "choices": [{"index": 0, "delta": {"content": "ok"}, "finish_reason": None}],
                    },
                    {
                        "id": "chatcmpl-test",
                        "choices": [{"index": 0, "delta": {"content": "!"}, "finish_reason": "stop"}],
                        "usage": {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": 2,
                            "total_tokens": prompt_tokens + 2,
                            "prompt_tokens_details": {"cached_tokens": cached_tokens},
                        },
                    },
                ]
                body = "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"
                raw_out = body.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(raw_out)))
                self.end_headers()
                self.wfile.write(raw_out)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.base_url = f"http://127.0.0.1:{port}"
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


class RouterSessionAffinityTest(unittest.TestCase):
    def test_profile_zero_confounding_prefixes_and_modes(self) -> None:
        sticky_spec = StageSpec(
            seq_no=1,
            stage_name="01_router_session_sticky",
            node_id="node-gw",
            profile="router_session_affinity",
            model="DeepSeek-V4-Flash",
            concurrency=8,
            num_requests=32,
            prompt_tokens=1024,
            max_tokens=32,
            extra_params={"affinity_mode": "sticky", "turns_per_session": 4},
        )
        reqs = build_router_session_affinity_requests(sticky_spec)
        self.assertEqual(len(reqs), 32)
        first_lines_by_session: dict[str, set[str]] = {}
        for r in reqs:
            self.assertTrue(r.user_id.startswith("rsa_sticky_s"))
            content = str(r.payload["messages"][0]["content"])
            first_line = content.splitlines()[0]
            first_lines_by_session.setdefault(r.user_id, set()).add(first_line)
            self.assertEqual(r.is_cold, r.turn_idx == 0)
        # 8 sessions, each session shares its own base prefix across turns, zero cross-session sharing
        self.assertEqual(len(first_lines_by_session), 8)
        all_prefixes = [next(iter(v)) for v in first_lines_by_session.values()]
        self.assertTrue(all(len(v) == 1 for v in first_lines_by_session.values()))
        self.assertEqual(len(set(all_prefixes)), 8)

        # Unpinned omit_header leaves user_id empty while retaining session_group for turn ordering
        omit_spec = StageSpec(
            seq_no=2,
            stage_name="02_router_session_unpinned",
            node_id="node-gw",
            profile="router_session_affinity",
            model="DeepSeek-V4-Flash",
            concurrency=8,
            num_requests=32,
            prompt_tokens=1024,
            max_tokens=32,
            extra_params={"affinity_mode": "unpinned", "unpinned_mode": "omit_header", "turns_per_session": 4},
        )
        omit_reqs = build_router_session_affinity_requests(omit_spec)
        self.assertTrue(all(r.user_id == "" for r in omit_reqs))
        self.assertEqual(len({str(r.extra.get("session_group")) for r in omit_reqs}), 8)

        # Unpinned random_session emits distinct user_id on every request
        rand_spec = StageSpec(
            seq_no=3,
            stage_name="03_router_session_unpinned_rand",
            node_id="node-gw",
            profile="router_session_affinity",
            model="DeepSeek-V4-Flash",
            concurrency=8,
            num_requests=16,
            prompt_tokens=1024,
            max_tokens=32,
            extra_params={"affinity_mode": "unpinned", "unpinned_mode": "random_session", "turns_per_session": 4},
        )
        rand_reqs = build_router_session_affinity_requests(rand_spec)
        self.assertEqual(len({r.user_id for r in rand_reqs}), 16)

    def test_compose_defaults_to_single_stage_and_supports_ablation_toggle(self) -> None:
        atom = ATOM_CATALOG["router_session_affinity_kv"]
        self.assertEqual(atom.category, "kv_cache")
        self.assertEqual(
            resolve_atom_engine(atom, requested_engine="auto", available_engines={"sglang_bench", "evalscope", "httpx"}),
            "httpx",
        )
        self.assertIn("router_session_kv_ablation", SCENARIO_RECIPES)

        # 1. Atom alone defaults to single sticky stage sized for 4-8 workers
        single = compose_experiment_spec(
            node_id="node-gw",
            atom_ids=["router_session_affinity_kv"],
            target_urls=["http://203.0.113.10:30000"],
            routing_overrides={"session_id_header": CUSTOM_HEADER},
        )
        self.assertEqual(len(single["stages"]), 1)
        st = single["stages"][0]
        self.assertEqual(st["stage_name"], "01_router_session_sticky")
        self.assertEqual(st["concurrency"], 16)
        self.assertEqual(st["num_requests"], 64)
        self.assertEqual(st["extra_params"]["session_id_header"], CUSTOM_HEADER)
        self.assertEqual(st["extra_params"]["dp_routing_owner"], "external_router")
        self.assertTrue(st["extra_params"]["ordered_by_session"])

        # 2. Atom with include_unpinned_control=True appends omit_header unpinned stage
        ablation = compose_experiment_spec(
            node_id="node-gw",
            atom_ids=["router_session_affinity_kv"],
            target_urls=["http://203.0.113.10:30000"],
            routing_overrides={"session_id_header": CUSTOM_HEADER},
            overrides={
                "router_session_affinity_kv": {
                    "include_unpinned_control": True,
                    "extra_params": {"sessions": 12, "turns_per_session": 3},
                }
            },
        )
        self.assertEqual(len(ablation["stages"]), 2)
        s_sticky, s_unpinned = ablation["stages"]
        self.assertEqual(s_sticky["num_requests"], 36)
        self.assertEqual(s_sticky["extra_params"]["session_id_header"], CUSTOM_HEADER)
        self.assertEqual(s_unpinned["stage_name"], "02_router_session_unpinned")
        self.assertEqual(s_unpinned["num_requests"], 36)
        self.assertEqual(s_unpinned["extra_params"]["affinity_mode"], "unpinned")
        self.assertEqual(s_unpinned["extra_params"]["unpinned_mode"], "omit_header")
        self.assertEqual(s_unpinned["extra_params"]["session_id_header"], "")
        self.assertEqual(s_unpinned["extra_params"]["routing_mode"], "disabled")
        self.assertEqual(s_unpinned["extra_params"]["wire_mode"], "none")
        self.assertEqual(s_unpinned["extra_params"]["routing_sensitivity"], "stateless_load")

        # 3. Recipe defaults to 2-stage ablation (plus env_probe + smoke = 4 stages)
        recipe_full = compose_experiment_spec(
            node_id="node-gw",
            recipe_id="router_session_kv_ablation",
            target_urls=["http://203.0.113.10:30000"],
            routing_overrides={"session_id_header": CUSTOM_HEADER},
        )
        self.assertEqual(len(recipe_full["stages"]), 4)
        self.assertIn("router_session_sticky", recipe_full["stages"][2]["stage_name"])
        self.assertIn("router_session_unpinned", recipe_full["stages"][3]["stage_name"])

        # 4. Recipe can be overridden back to single sticky stage via overrides
        recipe_single = compose_experiment_spec(
            node_id="node-gw",
            recipe_id="router_session_kv_ablation",
            target_urls=["http://203.0.113.10:30000"],
            overrides={"router_session_affinity_kv": {"include_unpinned_control": False}},
        )
        self.assertEqual(len(recipe_single["stages"]), 3)
        self.assertIn("router_session_sticky", recipe_single["stages"][2]["stage_name"])

    def test_schema_cli_and_service_plan_preserve_custom_session_header(self) -> None:
        # Pydantic schema retains routing_overrides & topology_auto
        req = ExperimentComposeRequest(
            node_id="node-gw",
            atom_ids=["router_session_affinity_kv"],
            topology_auto=True,
            routing_overrides={"session_id_header": CUSTOM_HEADER},
        )
        d = model_to_dict(req)
        self.assertEqual(d["routing_overrides"]["session_id_header"], CUSTOM_HEADER)
        self.assertTrue(d["topology_auto"])

        # CLI parser accepts --session-id-header and --overrides-json on `inferbench compose`
        parser = build_parser()
        args = parser.parse_args(
            [
                "compose",
                "--node-id",
                "node-gw",
                "--atom",
                "router_session_affinity_kv",
                "--session-id-header",
                CUSTOM_HEADER,
                "--overrides-json",
                '{"router_session_affinity_kv":{"include_unpinned_control":true}}',
            ]
        )
        self.assertEqual(args.session_id_header, CUSTOM_HEADER)
        self.assertIn("include_unpinned_control", args.overrides_json)

        # Service-targeted plan preserves custom header on sticky stage & omits it on unpinned stage
        with TemporaryDirectory() as td:
            db = Path(td) / "test.db"
            repo = SqliteExperimentRepo(db)
            svc_repo = SqliteServiceRepo(db)
            repo.upsert_node(
                Node(
                    node_id="node-gw",
                    hostname="gw.example.invalid",
                    host_ip="203.0.113.10",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    card_count=8,
                    status=NodeStatus.ONLINE,
                    capabilities=NodeCapabilities(
                        arch=Arch.X86_64,
                        vendor=Vendor.HYGON,
                        listening_ports=(30000,),
                        allowed_target_hosts=("203.0.113.10",),
                    ),
                )
            )
            svc_repo.upsert_service(
                InferenceService(
                    service_id="svc_router01",
                    display_name="sgl-router-gw",
                    source=ServiceSource.EXTERNAL_GATEWAY,
                    target_kind=TargetKind.ROUTER,
                    entry_urls=("http://203.0.113.10:30000",),
                    models=("DeepSeek-V4-Flash",),
                    architecture="router_gateway",
                    dp_routing_owner="external_router",
                    routing_wire_protocol="session_header",
                    members=(ServiceMember(node_id="node-gw", role="router"),),
                )
            )
            spec = compose_experiment_spec(
                node_id="",
                service_id="svc_router01",
                atom_ids=["router_session_affinity_kv"],
                routing_overrides={"session_id_header": CUSTOM_HEADER},
                overrides={"router_session_affinity_kv": {"include_unpinned_control": True}},
            )
            plan_uc = PlanExperimentUseCase(
                repo,
                service_repo=svc_repo,
                known_profiles=frozenset(BUILTIN_PROFILES),
            )
            stages = [StageSpec.from_dict(s) for s in spec["stages"]]
            planned = plan_uc.execute(name=spec["name"], stages=stages)
            st_sticky, st_unpinned = planned.plan.stages
            self.assertEqual(st_sticky.extra_params["routing_policy"]["session_id_header"], CUSTOM_HEADER)
            self.assertEqual(st_sticky.extra_params["routing_policy"]["routing_mode"], "session_header_only")
            self.assertEqual(st_sticky.extra_params["routing_sensitivity"], "session_affinity_required")

            self.assertEqual(st_unpinned.extra_params["routing_policy"]["routing_mode"], "disabled")
            self.assertEqual(st_unpinned.extra_params["routing_policy"]["wire_mode"], "none")
            self.assertEqual(st_unpinned.extra_params["routing_policy"]["session_id_header"], "")
            self.assertEqual(st_unpinned.extra_params["routing_sensitivity"], "stateless_load")

    def test_e2e_mock_sgl_router_sticky_vs_unpinned_and_turn_ordering(self) -> None:
        router = _MockSessionAwareRouter(header_name=CUSTOM_HEADER, num_workers=8)
        try:
            base_url = router.start()
        except PermissionError:
            self.skipTest("loopback TCP socket bind is blocked in sandbox")
        try:
            engine = HttpxAsyncLoadGen(BUILTIN_PROFILES)
            with TemporaryDirectory() as td:
                spec_dict = compose_experiment_spec(
                    node_id="node-gw",
                    atom_ids=["router_session_affinity_kv"],
                    target_urls=[base_url],
                    routing_overrides={"session_id_header": CUSTOM_HEADER},
                    overrides={
                        "router_session_affinity_kv": {
                            "include_unpinned_control": True,
                            "concurrency": 4,
                            "prompt_tokens": 512,
                            "max_tokens": 16,
                            "extra_params": {"sessions": 8, "turns_per_session": 4},
                        }
                    },
                )
                sticky_stage = StageSpec.from_dict(spec_dict["stages"][0])
                unpinned_stage = StageSpec.from_dict(spec_dict["stages"][1])

                res_sticky = engine.run(sticky_stage, work_dir=Path(td) / "sticky")
                sticky_hdrs = list(router.received_headers)
                self.assertEqual(len(sticky_hdrs), 32)
                self.assertTrue(all(CUSTOM_HEADER in h for h in sticky_hdrs))
                self.assertFalse(router.overlap_detected, "same-session turns must execute strictly sequentially")
                for turns in router.turn_order_by_session.values():
                    self.assertEqual(turns, [0, 1, 2, 3])

                # Sticky warm turns should achieve high hit rate and 100% consistency
                norm_s = res_sticky.normalized
                self.assertEqual(norm_s.ok_count, 32)
                self.assertIsNotNone(norm_s.cache_hit_rate)
                self.assertGreater(norm_s.extra["warm_cache_hit_rate"], 0.80)
                self.assertEqual(norm_s.extra["warm_hit_consistency"], 1.0)
                self.assertGreater(norm_s.extra["cold_vs_warm_speedup"], 1.5)
                self.assertTrue(all(t.cache_hit_tokens is not None for t in res_sticky.traces))

                # Reset header log and run unpinned omit_header control stage
                router.received_headers.clear()
                router.turn_order_by_session.clear()
                router.overlap_detected = False
                res_unpinned = engine.run(unpinned_stage, work_dir=Path(td) / "unpinned")
                unpinned_hdrs = list(router.received_headers)
                self.assertEqual(len(unpinned_hdrs), 32)
                self.assertTrue(
                    all(CUSTOM_HEADER not in h and "x-session-id" not in h for h in unpinned_hdrs),
                    "omit_header control must not send custom or default session headers",
                )
                self.assertFalse(router.overlap_detected)

                norm_u = res_unpinned.normalized
                self.assertEqual(norm_u.ok_count, 32)
                # Across 4 workers with RR and 8 sessions, warm turns miss heavily vs sticky
                self.assertLess(norm_u.extra["warm_cache_hit_rate"], norm_s.extra["warm_cache_hit_rate"])

                # Verify orchestrator cross-stage atomic_insights synthesis
                summary = AutonomousRunUseCase._build_run_summary(
                    aborted=False,
                    overall_ok=True,
                    stage_summaries=[
                        {
                            "stage_name": sticky_stage.stage_name,
                            "gate_verdict": "PASS",
                            "metrics": norm_s.to_dict(),
                        },
                        {
                            "stage_name": unpinned_stage.stage_name,
                            "gate_verdict": "PASS",
                            "metrics": norm_u.to_dict(),
                        },
                    ],
                    primary_stage=sticky_stage,
                )
                insights = summary["atomic_insights"]
                self.assertGreater(insights["router_session_warm_cache_hit_rate"], 0.80)
                self.assertEqual(insights["router_session_warm_hit_consistency"], 1.0)
                self.assertGreater(insights["router_affinity_ttft_speedup"], 1.2)
                self.assertGreater(insights["router_affinity_cache_hit_gain"], 0.3)
        finally:
            router.stop()

    def test_web_ui_covers_router_session_controls_and_insights(self) -> None:
        web_ui = Path(__file__).resolve().parents[2] / "inferbench" / "interfaces" / "web_ui"
        index_html = (web_ui / "index.html").read_text(encoding="utf-8")
        compose_js = (web_ui / "app-compose.js").read_text(encoding="utf-8")
        compose_helpers_js = (web_ui / "app-compose-helpers.js").read_text(encoding="utf-8")
        compose_router_js = (web_ui / "app-compose-router.js").read_text(encoding="utf-8")
        compose_tune_js = (web_ui / "app-compose-tune.js").read_text(encoding="utf-8")
        core_js = (web_ui / "app-core.js").read_text(encoding="utf-8")
        runs_helpers_js = (web_ui / "app-runs-helpers.js").read_text(encoding="utf-8")
        styles_css = (web_ui / "styles.css").read_text(encoding="utf-8")

        for token in (
            'id="router-session-bar"',
            'id="rsa-session-header"',
            'data-rsa-header="x-deepseek-harness-session-id"',
            'id="rsa-stage-mode-group"',
            'id="rsa-unpinned-mode"',
            'app-compose-router.js',
        ):
            self.assertIn(token, index_html)

        compose_bundle = compose_js + "\n" + compose_helpers_js + "\n" + compose_router_js + "\n" + compose_tune_js
        for token in (
            "hasRouterSessionAtomSelected",
            "getRouterSessionConfig",
            "router_session_kv_ablation",
            "router_session_unpinned",
            "routing_overrides",
            "include_unpinned_control",
        ):
            self.assertIn(token, compose_bundle)

        for key in (
            "router_session_warm_cache_hit_rate",
            "router_session_warm_hit_consistency",
            "router_affinity_ttft_speedup",
            "router_affinity_cache_hit_gain",
        ):
            self.assertIn(key, runs_helpers_js)
        self.assertIn("signed_rate", core_js)
        self.assertIn(".router-session-bar", styles_css)
        self.assertIn(".insight-chip.is-bad", styles_css)
        self.assertNotIn(".router-session-grid { grid-template-columns: 1fr; }", styles_css)
        self.assertIn("buildCompactRouterSessionExtra", compose_bundle)
        self.assertIn("isValidRsaHeaderToken", compose_bundle)

    def test_rfc9110_header_validation_and_cli_empty_header_override(self) -> None:
        from inferbench.adapters.loadgen.dp_routing_wire import inject_session_header
        from inferbench.domain.routing_policy import DPRoutingPolicy, validate_session_id_header
        from inferbench.interfaces.cli.cmd_atoms import cmd_compose

        self.assertEqual(validate_session_id_header(""), "")
        self.assertEqual(validate_session_id_header("  X-Custom_Session.1  "), "X-Custom_Session.1")

        for bad_hdr in (
            "X-Session-Id\r\nX-Injected: 1",
            "X-Session-Id\r\n",
            "X-Session-Id\nEvil: true",
            "X-Session\x00Id",
            "X Session Id",
            "X-Session:Id",
            "X-Session/Id",
            "a" * 129,
        ):
            with self.subTest(bad_hdr=bad_hdr):
                with self.assertRaises(ValueError):
                    validate_session_id_header(bad_hdr)
                with self.assertRaises(ValueError):
                    DPRoutingPolicy(session_id_header=bad_hdr)
                with self.assertRaises(ValueError):
                    inject_session_header({}, "sess-1", bad_hdr)
                with self.assertRaises((ValueError, TypeError)):
                    ExperimentComposeRequest(
                        node_id="node-gw",
                        atom_ids=["router_session_affinity_kv"],
                        routing_overrides={"session_id_header": bad_hdr},
                    )
                with self.assertRaises((ValueError, TypeError)):
                    ExperimentComposeRequest(
                        node_id="node-gw",
                        atom_ids=["router_session_affinity_kv"],
                        overrides={"router_session_affinity_kv": {"extra_params": {"session_id_header": bad_hdr}}},
                    )

        with self.assertRaises(ValueError):
            inject_session_header({}, "sess-1\r\nEvil: 1", "X-Session-Id")

        parser = build_parser()
        with TemporaryDirectory() as td:
            out_empty = Path(td) / "empty.json"
            args_empty = parser.parse_args(
                [
                    "compose",
                    "--node-id",
                    "node-gw",
                    "--atom",
                    "router_session_affinity_kv",
                    "--session-id-header",
                    "",
                    "--output",
                    str(out_empty),
                ]
            )
            self.assertEqual(args_empty.session_id_header, "")
            self.assertEqual(cmd_compose(args_empty), 0)
            composed_empty = json.loads(out_empty.read_text(encoding="utf-8"))
            self.assertEqual(composed_empty["stages"][0]["extra_params"]["session_id_header"], "")

            args_bad = parser.parse_args(
                [
                    "compose",
                    "--node-id",
                    "node-gw",
                    "--atom",
                    "router_session_affinity_kv",
                    "--session-id-header",
                    "Bad Header: 1",
                ]
            )
            with self.assertRaises(ValueError):
                cmd_compose(args_bad)

        args_unset = parser.parse_args(
            ["compose", "--node-id", "node-gw", "--atom", "router_session_affinity_kv"]
        )
        self.assertIsNone(args_unset.session_id_header)

    def test_duration_sec_rejected_or_clamped_on_router_session_affinity(self) -> None:
        from inferbench.adapters.loadgen.runtime_routing import prepare_runtime_executor
        from inferbench.adapters.loadgen.transport_common import (
            finalize_execution_meta,
            init_execution_context,
        )

        proto = "http"
        ep = f"{proto}://203.0.113.10:30000"
        with self.assertRaises(ValueError):
            compose_experiment_spec(
                node_id="node-gw",
                atom_ids=["router_session_affinity_kv"],
                target_urls=[ep],
                overrides={"router_session_affinity_kv": {"duration_sec": 60}},
                strict_policy=True,
            )

        non_strict = compose_experiment_spec(
            node_id="node-gw",
            atom_ids=["router_session_affinity_kv"],
            target_urls=[ep],
            overrides={"router_session_affinity_kv": {"stages": [{"duration_sec": 900, "concurrency": 4, "num_requests": 16}]}},
            strict_policy=False,
        )
        st = non_strict["stages"][0]
        self.assertNotIn("duration_sec", st["extra_params"])
        self.assertEqual(st["estimated_duration_sec"], 180)
        self.assertTrue(any("duration_sec=900 is unsupported" in w for w in non_strict["warnings"]))

        direct_spec = StageSpec(
            seq_no=1,
            stage_name="01_router_session_sticky",
            node_id="node-gw",
            profile="router_session_affinity",
            model="DeepSeek-V4-Flash",
            concurrency=4,
            num_requests=16,
            prompt_tokens=512,
            max_tokens=16,
            target_urls=(ep,),
            extra_params={"duration_sec": 45, "turns_per_session": 4},
        )
        planned = build_router_session_affinity_requests(direct_spec)
        ctx = init_execution_context(
            planned,
            spec=direct_spec,
            checkpoint_store=None,
            default_timeout_sec=30.0,
        )
        self.assertEqual(ctx.duration_sec, 0.0)
        self.assertEqual(ctx.duration_ignored_reason, "causal_or_dual_stream_stage")
        meta = finalize_execution_meta(
            transport="httpx2",
            ctx=ctx,
            prepared=prepare_runtime_executor(direct_spec, planned, allow_gate0=False),
            warmup_sec=0.0,
            measurement_wall_sec=1.0,
            stream_options_fallback_count=0,
            total_comp_tokens=32,
            reasoning_tokens=0,
            acc=None,
        )
        self.assertEqual(meta["duration_ignored_reason"], "causal_or_dual_stream_stage")

    def test_ordered_by_session_cold_fail_exclusion_truncation_warning_and_stage_pairing(self) -> None:
        from inferbench.adapters.loadgen.sse_aggregation import aggregate_bench_result
        from inferbench.adapters.loadgen.sse_metrics import LiveAccumulator
        from inferbench.application.insight_extractors import extract_router_session_affinity_insights
        from inferbench.domain.models import RequestTraceRecord

        unordered_spec = StageSpec(
            seq_no=1,
            stage_name="01_router_session_sticky",
            node_id="node-gw",
            profile="router_session_affinity",
            model="DeepSeek-V4-Flash",
            concurrency=4,
            num_requests=8,
            prompt_tokens=512,
            max_tokens=16,
            extra_params={"turns_per_session": 2, "ordered_by_session": False},
        )
        unordered_reqs = build_router_session_affinity_requests(unordered_spec)
        self.assertTrue(all(r.causal_group_key == "" for r in unordered_reqs))

        ordered_spec = StageSpec(
            seq_no=1,
            stage_name="01_router_session_sticky",
            node_id="node-gw",
            profile="router_session_affinity",
            model="DeepSeek-V4-Flash",
            concurrency=2,
            num_requests=4,
            prompt_tokens=1000,
            max_tokens=16,
            extra_params={"sessions": 2, "turns_per_session": 2},
        )
        planned = build_router_session_affinity_requests(ordered_spec)
        by_st = {(r.user_id, r.turn_idx): r for r in planned}
        s0_id, s1_id = sorted({r.user_id for r in planned})
        traces = [
            RequestTraceRecord(
                req_id=by_st[(s0_id, 0)].req_id,
                template_id="rsa",
                prompt_sha256="sha-s0-t0",
                ts_start_ns=1_000_000,
                ts_end_ns=20_000_000,
                http_status=503,
                error_code="HTTP_503",
                prompt_tokens=1000,
                completion_tokens=0,
                turn_idx=0,
            ),
            RequestTraceRecord(
                req_id=by_st[(s0_id, 1)].req_id,
                template_id="rsa",
                prompt_sha256="sha-s0-t1",
                ts_start_ns=25_000_000,
                ts_end_ns=125_000_000,
                ttft_ms=90.0,
                tpot_ms=5.0,
                e2e_ms=100.0,
                http_status=200,
                prompt_tokens=1000,
                completion_tokens=16,
                cache_hit_tokens=0,
                turn_idx=1,
            ),
            RequestTraceRecord(
                req_id=by_st[(s1_id, 0)].req_id,
                template_id="rsa",
                prompt_sha256="sha-s1-t0",
                ts_start_ns=1_000_000,
                ts_end_ns=95_000_000,
                ttft_ms=80.0,
                tpot_ms=5.0,
                e2e_ms=94.0,
                http_status=200,
                prompt_tokens=1000,
                completion_tokens=16,
                cache_hit_tokens=0,
                turn_idx=0,
            ),
            RequestTraceRecord(
                req_id=by_st[(s1_id, 1)].req_id,
                template_id="rsa",
                prompt_sha256="sha-s1-t1",
                ts_start_ns=100_000_000,
                ts_end_ns=125_000_000,
                ttft_ms=12.0,
                tpot_ms=5.0,
                e2e_ms=25.0,
                http_status=200,
                prompt_tokens=1000,
                completion_tokens=16,
                cache_hit_tokens=850,
                turn_idx=1,
            ),
        ]
        agg = aggregate_bench_result(spec=ordered_spec, traces=traces, wall_sec=0.2, meta={}, planned=planned)
        self.assertEqual(agg.extra["warm_turns_excluded_cold_failed"], 1)
        self.assertAlmostEqual(agg.extra["warm_cache_hit_rate"], 0.85, places=4)
        self.assertEqual(agg.extra["warm_hit_consistency"], 1.0)
        self.assertAlmostEqual(agg.extra["warm_turn_ttft_p95_ms"], 12.0, places=2)

        acc = LiveAccumulator(total_est=4, duration_sec=0.0, window_sec=60.0, progress_cb=None)
        acc.record(traces[3])
        trunc_agg = aggregate_bench_result(
            spec=ordered_spec,
            traces=[],
            wall_sec=0.2,
            meta={"traces_truncated_from_ram": 100},
            planned=planned,
            stream_stats=acc,
        )
        self.assertEqual(trunc_agg.extra["kv_cache_usage_skipped_reason"], "stream_stats_truncated_or_soak")
        self.assertIn("kv_cache_usage_warning", trunc_agg.extra)
        self.assertTrue(any("MAX_IN_MEMORY_TRACES" in w for w in trunc_agg.extra["warnings"]))

        insights = extract_router_session_affinity_insights(
            [
                {
                    "stage_name": "01_router_session_sticky_c4",
                    "metrics": {
                        "ttft_p95_ms": 20.0,
                        "extra": {
                            "warm_turn_ttft_p95_ms": 10.0,
                            "warm_cache_hit_rate": 0.85,
                            "warm_hit_consistency": 1.0,
                        },
                    },
                },
                {
                    "stage_name": "02_router_session_unpinned_c4",
                    "metrics": {
                        "ttft_p95_ms": 45.0,
                        "extra": {
                            "warm_turn_ttft_p95_ms": 40.0,
                            "warm_cache_hit_rate": 0.20,
                        },
                    },
                },
                {
                    "stage_name": "03_router_session_sticky_c32",
                    "metrics": {
                        "ttft_p95_ms": 90.0,
                        "extra": {
                            "warm_turn_ttft_p95_ms": 80.0,
                            "warm_cache_hit_rate": 0.80,
                            "warm_hit_consistency": 0.95,
                        },
                    },
                },
            ]
        )
        self.assertIn("router_session_duplicate_stages_warning", insights)
        self.assertAlmostEqual(insights["router_affinity_ttft_speedup"], 4.0, places=3)
        self.assertAlmostEqual(insights["router_affinity_cache_hit_gain"], 0.65, places=4)


if __name__ == "__main__":
    unittest.main()
