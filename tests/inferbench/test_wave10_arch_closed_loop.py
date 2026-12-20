"""Wave 10 closed-loop architecture tests: P0-A..D & P1-A..D verification (offline, zero socket.bind)."""

from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any

from inferbench.adapters.analysis.bundle_ingestor import BundleIngestor
from inferbench.adapters.analysis.perf_comparator import PerfComparator
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles.intel import build_intel_requests
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.sqlite_repo import SqliteExperimentRepo
from inferbench.application.orchestrator import AutonomousRunUseCase
from inferbench.domain.models import (
    Arch,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    Node,
    NormalizedBenchResult,
    RequestTraceRecord,
    StageSpec,
    TelemetrySample,
    Vendor,
)
from inferbench.interfaces.composition import build_analyze_bundle_use_case
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult


class _TripTransport:
    """Fake transport that triggers HBM >= 95% on the second metrics poll when trip_hbm=True."""

    def __init__(self, *, trip_hbm: bool = True) -> None:
        self.calls = 0
        self.trip_hbm = trip_hbm

    def health(self, node: Node) -> dict[str, Any]:
        return {"ok": True}

    def capabilities(self, node: Node) -> Any:
        raise NotImplementedError

    def collect_metrics(self, node: Node, *, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
        self.calls += 1
        hbm = 96.5 if (self.trip_hbm and self.calls >= 2) else 72.0
        return TelemetrySample(
            ts_ns=1700000000_000_000_000 + self.calls * 1_000_000_000,
            node_id=node.node_id,
            vendor=node.vendor,
            hbm_peak_pct=hbm,
            engine_retracted_total=0,
        )

    def collect_preflight(self, node: Node) -> bytes:
        return b""

    def acquire_lease(self, node: Node, *, run_id: str, idempotency_key: str, ttl_sec: int) -> dict[str, Any]:
        return {"ok": True}

    def renew_lease(self, node: Node, *, run_id: str, ttl_sec: int) -> dict[str, Any]:
        return {"ok": True}

    def release_lease(self, node: Node, *, run_id: str) -> dict[str, Any]:
        return {"ok": True}

    def start_local_bench(self, node: Node, *, job_id: str, run_id: str, spec: StageSpec) -> dict[str, Any]:
        return {"ok": True, "job_id": job_id}

    def get_local_bench_status(self, node: Node, *, job_id: str) -> dict[str, Any]:
        return {
            "status": "completed",
            "result": {
                "model": "DeepSeek-V4-Flash",
                "concurrency": 2,
                "total_requests": 2,
                "ok_count": 2,
                "error_count": 0,
                "wall_sec": 1.0,
                "ttft_p95_ms": 120.0,
                "tpot_p95_ms": 18.0,
                "agg_output_tps": 95.0,
                "hbm_peak_pct": 70.0,
            },
            "traces": [
                {
                    "req_id": "loc_1",
                    "ts_start_ns": 100,
                    "ts_end_ns": 200,
                    "template_id": "ab_0",
                    "prompt_sha256": "abc",
                    "prompt_tokens": 512,
                    "completion_tokens": 64,
                    "ttft_ms": 110.0,
                    "tpot_ms": 16.0,
                    "e2e_ms": 500.0,
                    "http_status": 200,
                    "finish_reason": "stop",
                }
            ],
        }

    def stop_local_bench(self, node: Node, *, job_id: str) -> bool:
        return True


class _BlockingLoadGen:
    """Fake loadgen that blocks until stop() is called by the 1Hz live safety gate."""

    def __init__(self) -> None:
        self.stop_event = threading.Event()
        self.stopped_job_ids: list[str] = []

    @property
    def engine_name(self) -> LoadGenEngine:
        return LoadGenEngine.HTTPX

    def supports(self, profile: str) -> bool:
        return True

    def stop(self, job_id: str) -> bool:
        self.stopped_job_ids.append(job_id)
        self.stop_event.set()
        return True

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "") -> LoadGenExecutionResult:
        self.stop_event.wait(timeout=3.0)
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=LoadMode.REMOTE,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=1,
                ok_count=0,
                error_count=1,
                wall_sec=0.2,
            ),
            traces=(),
        )


class TestWave10ArchClosedLoop(unittest.TestCase):
    def test_sse_events_monotonic_seq_past_200_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td))
            for i in range(250):
                svc._publish_event({"type": "tick", "i": i})
            batch1 = svc.events_since(after_seq=0, limit=500)
            self.assertEqual(len(batch1), 250)
            last_seq = batch1[-1]["seq"]
            self.assertEqual(last_seq, 250)

            svc._publish_event({"type": "tick", "i": 250})
            batch2 = svc.events_since(after_seq=last_seq, limit=200)
            self.assertEqual(len(batch2), 1)
            self.assertEqual(batch2[0]["seq"], 251)

    def test_live_1hz_hbm_redline_trips_and_stops_stage_mid_flight(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = SqliteExperimentRepo(root / "control.db")
            artifacts = LocalArtifactStore(root / "artifacts")
            repo.upsert_node(
                Node(node_id="node-4", hostname="node-4", host_ip="203.0.113.234", arch=Arch.X86_64, vendor=Vendor.HYGON)
            )
            exp = Experiment(experiment_id="exp_live", name="Live HBM Trip", status=ExperimentStatus.DRAFT)
            plan = ExperimentPlan(
                plan_id="plan_live",
                experiment_id="exp_live",
                plan_version=1,
                stages=(StageSpec(seq_no=1, stage_name="s1", node_id="node-4", profile="ab"),),
                estimated_duration_sec=60,
                checksum_sha256="h1",
                created_at="2026-12-19T00:00:00Z",
            )
            repo.create_experiment(exp, plan)

            blocker = _BlockingLoadGen()
            events: list[dict[str, Any]] = []
            uc = AutonomousRunUseCase(
                repo=repo,
                artifacts=artifacts,
                transport=_TripTransport(trip_hbm=True),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: blocker}),
                max_retries=0,
                telemetry_interval_sec=0.05,
                event_callback=events.append,
            )
            run = uc.confirm_and_run("exp_live", expected_version=1, idempotency_key="idem_live")
            self.assertEqual(run.status, ExperimentStatus.FAILED)
            self.assertTrue(blocker.stopped_job_ids)
            self.assertTrue(any(e.get("type") == "safety_gate_tripped" and "HBM_REDLINE" in e.get("reason", "") for e in events))

    def test_local_agent_traces_and_multistage_summary_flow_to_zone_b(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            transport = _TripTransport(trip_hbm=False)
            svc = ControlPlaneService(state_dir=root / "state", transport=transport)
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            planned = svc.plan_experiment(
                {
                    "name": "Local Agent Closed Loop",
                    "stages": [
                        {
                            "stage_name": "s1_local",
                            "node_id": "node-4",
                            "profile": "ab",
                            "load_mode": "local_agent",
                            "engine": "httpx",
                        }
                    ],
                }
            )
            exp_id = planned["experiment"]["experiment_id"]
            run = svc.orchestrator.confirm_and_run(exp_id, expected_version=1, idempotency_key="idem_loc_1")
            self.assertEqual(run.status, ExperimentStatus.COMPLETED)
            self.assertEqual(run.summary["ok_count"], 2)
            self.assertEqual(run.summary["ttft_p95_ms"], 120.0)
            traces_gz = Path(run.artifact_dir) / "requests.jsonl.gz"
            self.assertTrue(traces_gz.is_file())
            import gzip
            with gzip.open(traces_gz, "rt", encoding="utf-8") as fh:
                self.assertIn("loc_1", fh.read())

            export_rec = svc.create_export({"experiment_ids": [exp_id]})
            report, _ = build_analyze_bundle_use_case().execute(Path(export_rec["archive_path"]), out_dir=root / "out")
            self.assertEqual(report.overall_verdict, "PASS")
            self.assertEqual(len(report.perf_comparisons), 1)
            self.assertEqual(report.perf_comparisons[0]["ttft_p95_ms"], 120.0)
            self.assertEqual(report.perf_comparisons[0]["agg_output_tps"], 95.0)

            # PerfComparator also handles nested-only legacy summary dicts
            nested_only = {"stages": [{"metrics": {"ok_count": 4, "ttft_p95_ms": 210.0, "agg_output_tps": 80.0}}]}
            ev = PerfComparator().evaluate_run_summary("r_nested", nested_only)
            self.assertEqual(ev["ttft_p95_ms"], 210.0)
            self.assertEqual(ev["agg_output_tps"], 80.0)

    def test_intel_and_tp_probe_archives_flow_to_zone_b_scoring_and_triage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec_intel = StageSpec(seq_no=1, stage_name="s_intel", node_id="node-4", profile="intel", num_requests=5)
            planned_intel = build_intel_requests(spec_intel)
            self.assertEqual({r.extra["dimension"] for r in planned_intel}, {"general", "agentic", "multineedle", "parity", "coding"})

            captured = {
                planned_intel[0].req_id: "391",
                planned_intel[1].req_id: '{"name": "get_node_status", "arguments": {"node_id": "node-4"}}',
                planned_intel[2].req_id: "BW1100-48C, TP4-NO-DSPARK, KV-1024",
                planned_intel[3].req_id: "PARITY_OK_001",
                planned_intel[4].req_id: "```python\ndef add_ints(a, b):\n    return a + b\n```",
            }
            traces = [
                RequestTraceRecord(
                    req_id=r.req_id,
                    ts_start_ns=1,
                    ts_end_ns=2,
                    template_id=r.template_id,
                    prompt_sha256="sha",
                    prompt_tokens=10,
                    completion_tokens=10,
                    http_status=200,
                )
                for r in planned_intel
            ]
            intel_tar = HttpxAsyncLoadGen._write_eval_archive(
                spec=spec_intel,
                planned=planned_intel,
                traces=traces,
                captured=captured,
                work_dir=root,
                job_id="run_intel_1",
            )
            self.assertIsNotNone(intel_tar)

            spec_probe = StageSpec(
                seq_no=2,
                stage_name="s_probe",
                node_id="node-4",
                profile="standard",
                extra_params={"sub_profile": "tp_quality_probe"},
            )
            probe_traces = [
                RequestTraceRecord(
                    req_id=planned_intel[0].req_id,
                    ts_start_ns=1,
                    ts_end_ns=2,
                    template_id="tp_probe",
                    prompt_sha256="sha",
                    prompt_tokens=10,
                    completion_tokens=0,
                    http_status=200,
                    content_empty=True,
                    tag_leak_flag=True,
                )
            ]
            probe_tar = HttpxAsyncLoadGen._write_eval_archive(
                spec=spec_probe,
                planned=planned_intel[:1],
                traces=probe_traces,
                captured={planned_intel[0].req_id: "</think>"},
                work_dir=root,
                job_id="run_probe_1",
            )
            self.assertIsNotNone(probe_tar)

            # Package both into a legacy/v2 archive and run AnalyzeBundleUseCase
            import tarfile

            bundle_path = root / "handback_eval.tar.gz"
            with tarfile.open(bundle_path, "w:gz") as tar:
                assert intel_tar is not None and probe_tar is not None
                tar.add(intel_tar, arcname=intel_tar.name)
                tar.add(probe_tar, arcname=probe_tar.name)

            ingested = BundleIngestor().ingest(bundle_path, work_dir=root / "extract")
            self.assertEqual(len(ingested.intel_tars), 1)
            self.assertEqual(len(ingested.probe_tars), 1)

            report, _ = build_analyze_bundle_use_case().execute(bundle_path, out_dir=root / "analysis")
            self.assertEqual(len(report.intel_scores), 1)
            self.assertEqual(report.intel_scores[0]["passed"], 5)
            self.assertEqual(len(report.tp_quality_triages), 1)
            self.assertEqual(report.tp_quality_triages[0]["status"], "ISSUES_FOUND")

    def test_web_ui_and_systemd_security_hardening(self) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        app_js = "\n".join(p.read_text(encoding="utf-8") for p in sorted((repo_root / "inferbench" / "interfaces" / "web_ui").glob("app*.js")))
        self.assertIn("X-Cluster-Token", app_js)
        self.assertIn("data-abort", app_js)
        self.assertIn("escapeHtml", app_js)

        ctrl_tmpl = (repo_root / "deploy" / "systemd" / "inferbench-control.service.tmpl").read_text(encoding="utf-8")
        agent_tmpl = (repo_root / "deploy" / "systemd" / "inferbench-agent.service.tmpl").read_text(encoding="utf-8")
        self.assertIn("EnvironmentFile=-/etc/inferbench/control.env", ctrl_tmpl)
        self.assertNotIn("__CLUSTER_TOKEN__", ctrl_tmpl)
        self.assertIn("EnvironmentFile=-/etc/inferbench/agent.env", agent_tmpl)
        self.assertNotIn("__CLUSTER_TOKEN__", agent_tmpl)

    def test_out_of_the_box_env_autoload_doctor_bootstrap_and_quickstart(self) -> None:
        import contextlib
        import io
        import json
        import os
        import tarfile

        from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
        from inferbench.interfaces.cli.control_client import ControlPlaneHttpClient
        from inferbench.interfaces.cli.main import main as cli_main

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Auto-load dsh-client.env without manual `source`
            env_file = root / "dsh-client.env"
            ctrl_host = "203.0.113.230"
            env_file.write_text(
                f"INFERBENCH_CONTROL_URL=http://{ctrl_host}:8800\nINFERBENCH_CLUSTER_TOKEN=tok_auto_99\n",
                encoding="utf-8",
            )
            old_url = os.environ.pop("INFERBENCH_CONTROL_URL", None)
            old_tok = os.environ.pop("INFERBENCH_CLUSTER_TOKEN", None)
            try:
                client = ControlPlaneHttpClient(env_file=env_file)
                self.assertEqual(client.base_url, f"http://{ctrl_host}:8800")
                self.assertEqual(client.cluster_token, "tok_auto_99")
            finally:
                if old_url is not None:
                    os.environ["INFERBENCH_CONTROL_URL"] = old_url
                if old_tok is not None:
                    os.environ["INFERBENCH_CLUSTER_TOKEN"] = old_tok

            # 2. `inferbench doctor` offline structured check
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["doctor", "--env-file", str(root / "missing.env")])
            self.assertEqual(rc, 0)
            doc_out = json.loads(buf.getvalue())
            check_names = {c["check"] for c in doc_out["checks"]}
            self.assertTrue({"python_runtime", "core_dependencies", "client_env", "skills_and_contract", "external_toolchains", "control_plane"} <= check_names)

            # 3. One-line self-extracting bootstrap command with node_id & host_ip
            svc = ControlPlaneService(state_dir=root / "state", cluster_token="tok_bs")
            bs = svc.build_bootstrap_command(
                {
                    "control_url": f"http://{ctrl_host}:8800",
                    "kit_tar": "inferbench-offline-kit-x86_64-20261219.tar.gz",
                    "node_id": "node-4",
                    "host_ip": "203.0.113.234",
                    "vendor": "hygon",
                    "port": 8810,
                }
            )
            self.assertIn("tar -xzf inferbench-offline-kit-x86_64-20261219.tar.gz deploy/bootstrap-agent.sh &&", bs["command"])
            self.assertIn("--node-id node-4", bs["command"])
            self.assertIn("--host-ip 203.0.113.234", bs["command"])

            # 4. OfflineKitBuilder bundles QUICKSTART.md & records it in kit_manifest.json
            built = OfflineKitBuilder(repo_root).build(arches=("x86_64",), output_dir=root / "kits")
            with tarfile.open(built[0].archive_path, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("QUICKSTART.md", names)
                qs_member = tar.extractfile("QUICKSTART.md")
                assert qs_member is not None
                self.assertIn("inferbench doctor", qs_member.read().decode("utf-8"))
                mf_member = tar.extractfile("kit_manifest.json")
                assert mf_member is not None
                mf = json.loads(mf_member.read().decode("utf-8"))
                self.assertEqual(mf.get("quickstart"), "QUICKSTART.md")

            # 5. install-control.sh token preservation & health rollback
            install_sh = (repo_root / "deploy" / "install-control.sh").read_text(encoding="utf-8")
            self.assertIn("rollback_control", install_sh)
            self.assertIn("inferbench doctor", install_sh)
            self.assertIn("control.env", install_sh)

    def test_unattended_stale_node_reconciliation_presets_e2e_and_skills_sync(self) -> None:
        import contextlib
        import io
        import json
        from datetime import datetime, timedelta, timezone

        from inferbench.application.fleet import FleetService
        from inferbench.application.presets import PRESET_NAMES, build_preset_spec
        from inferbench.domain.models import NodeStatus
        from inferbench.interfaces.cli.control_client import ControlApiError, ControlPlaneHttpClient
        from inferbench.interfaces.cli.main import main as cli_main

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Stale node heartbeat reconciliation (>90s -> OFFLINE)
            repo = SqliteExperimentRepo(root / "fleet.db")
            fleet = FleetService(repo)
            now = datetime.now(timezone.utc)
            stale_ts = (now - timedelta(seconds=180)).isoformat(timespec="seconds")
            fresh_ts = (now - timedelta(seconds=10)).isoformat(timespec="seconds")
            repo.upsert_node(
                Node(
                    node_id="hg-stale",
                    hostname="hg-stale",
                    host_ip="203.0.113.231",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    last_seen_at=stale_ts,
                    status=NodeStatus.ONLINE,
                )
            )
            repo.upsert_node(
                Node(
                    node_id="hg-fresh",
                    hostname="hg-fresh",
                    host_ip="203.0.113.232",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    last_seen_at=fresh_ts,
                    status=NodeStatus.ONLINE,
                )
            )
            nodes_by_id = {n.node_id: n for n in fleet.reconcile_stale_nodes(stale_after_sec=90, now_utc=now)}
            self.assertEqual(nodes_by_id["hg-stale"].status, NodeStatus.OFFLINE)
            self.assertEqual(nodes_by_id["hg-fresh"].status, NodeStatus.ONLINE)

            # 2. All 5 built-in presets plan cleanly & CLI `init-spec` writes valid JSON
            svc = ControlPlaneService(state_dir=root / "ctrl")
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            for preset in PRESET_NAMES:
                spec = build_preset_spec(preset=preset, node_id="node-4")
                planned = svc.plan_experiment(spec)
                self.assertEqual(planned["experiment"]["status"], "DRAFT")

            spec_out = root / "s1_plan.json"
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["init-spec", "--preset", "s1_acceptance", "--node-id", "node-4", "--output", str(spec_out)])
            self.assertEqual(rc, 0)
            self.assertEqual(len(json.loads(spec_out.read_text(encoding="utf-8"))["stages"]), 3)

            # 3. Unattended run_e2e_unattended loop (preflight -> confirm -> chunked wait + transient 502 retry -> export -> download)
            class _FakeUnattendedClient(ControlPlaneHttpClient):
                def __init__(self) -> None:
                    ctrl_host = "203.0.113.230"
                    self.base_url = f"http://{ctrl_host}:8800"
                    self.cluster_token = "tok"
                    self.actor = "dsh_agent"
                    self.timeout_sec = 30.0
                    self.wait_calls = 0
                    self.export_polls = 0

                def collect_preflight(self, node_id: str) -> dict[str, Any]:
                    return {"node_id": node_id, "archive": f"s0_{node_id}_raw.tar.gz"}

                def confirm_experiment(self, experiment_id: str, *, expected_version: int, idempotency_key: str) -> dict[str, Any]:
                    return {"experiment_id": experiment_id, "job_id": "job_auto_1", "status": "running"}

                def wait_job(self, job_id: str, *, max_wait: float = 90.0) -> dict[str, Any]:
                    self.wait_calls += 1
                    if self.wait_calls == 1:
                        return {"job_id": job_id, "status": "running"}
                    if self.wait_calls == 2:
                        raise ControlApiError(502, "transient gateway blip")
                    return {"job_id": job_id, "run_id": "run_auto_1", "status": "completed"}

                def get_run(self, run_id: str) -> dict[str, Any]:
                    return {"run": {"run_id": run_id, "summary": {"overall_verdict": "PASS"}}}

                def create_export(self, payload: dict[str, Any], *, async_mode: bool = False) -> dict[str, Any]:
                    return {"export_id": "exp_pkg_1", "status": "running", "filename": "handback_auto.tar.gz"}

                def get_export(self, export_id: str) -> dict[str, Any]:
                    self.export_polls += 1
                    return {"export_id": export_id, "status": "completed", "filename": "handback_auto.tar.gz"}

                def download_export(self, export_id: str, output_path: Path) -> Path:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_bytes(b"fake-tar-gz")
                    return output_path

            fake = _FakeUnattendedClient()
            res = fake.run_e2e_unattended(
                experiment_id="exp_auto_1",
                expected_version=1,
                idempotency_key="idem_auto_1",
                preflight_nodes=("node-4",),
                output_dir=root / "handback",
                chunk_wait_sec=10.0,
                export_poll_interval_sec=0.05,
            )
            self.assertEqual(res["status"], "completed")
            self.assertEqual(res["overall_verdict"], "PASS")
            self.assertEqual(fake.wait_calls, 3)
            self.assertTrue(Path(res["bundle_path"]).is_file())
            self.assertIn("analyze --archive", res["zone_b_analyze_cmd"])

            # 4. Agent Skills & tool_contract.json closed-loop alignment
            contract = json.loads((repo_root / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json").read_text(encoding="utf-8"))
            self.assertEqual(contract.get("client_env_autoload"), "/etc/inferbench/dsh-client.env")
            self.assertTrue(any("run-e2e" in h for h in contract.get("cli_ootb_helpers", [])))
            op_skill = (repo_root / ".agents" / "skills" / "inferbench-operator" / "SKILL.md").read_text(encoding="utf-8")
            self.assertIn("inferbench doctor", op_skill)
            self.assertIn("inferbench init-spec", op_skill)
            self.assertIn("inferbench api run-e2e", op_skill)

    def test_audit_regressions_job_status_presets_stale_plan_and_quickstart_flags(self) -> None:
        import tarfile
        from datetime import datetime, timedelta, timezone

        from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
        from inferbench.application.presets import build_preset_spec
        from inferbench.domain.models import NodeStatus

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # P0-2: tp_quality_probe & long_context presets survive ControlPlaneService.plan_experiment()
            svc = ControlPlaneService(state_dir=root / "ctrl", transport=_TripTransport(trip_hbm=True))
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            tp_plan = svc.plan_experiment(build_preset_spec(preset="tp_quality_probe", node_id="node-4"))
            self.assertEqual(tp_plan["plan"]["stages"][0]["extra_params"]["sub_profile"], "tp_quality_probe")
            lc_plan = svc.plan_experiment(build_preset_spec(preset="long_context", node_id="node-4"))
            self.assertEqual(lc_plan["plan"]["stages"][0]["prompt_tokens"], 32768)

            # P0-1: confirm_experiment_async maps FAILED run to job.status == "failed" & exposes top-level run_id
            svc_fail = ControlPlaneService(state_dir=root / "ctrl_fail", transport=_TripTransport(trip_hbm=True))
            svc_fail.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            svc_fail.orchestrator._telemetry_interval = 0.05
            svc_fail.orchestrator._max_retries = 0
            svc_fail.orchestrator._router = LoadGenRouter({LoadGenEngine.HTTPX: _BlockingLoadGen()})
            p_fail = svc_fail.plan_experiment(build_preset_spec(preset="ab", node_id="node-4"))
            job = svc_fail.confirm_experiment_async(
                p_fail["experiment"]["experiment_id"],
                expected_version=1,
                idempotency_key="idem_fail_map",
            )
            waited = svc_fail.wait_job(job["job_id"], max_wait_sec=5.0)
            self.assertEqual(waited["status"], "failed")
            self.assertTrue(waited.get("run_id"))

            # P1-1: plan_experiment reconciles stale (>90s) nodes directly without prior list_nodes()
            stale_ts = (datetime.now(timezone.utc) - timedelta(seconds=180)).isoformat(timespec="seconds")
            svc.repo.upsert_node(
                Node(
                    node_id="hg-dead",
                    hostname="hg-dead",
                    host_ip="203.0.113.239",
                    arch=Arch.X86_64,
                    vendor=Vendor.HYGON,
                    last_seen_at=stale_ts,
                    status=NodeStatus.ONLINE,
                )
            )
            with self.assertRaises(ValueError):
                svc.plan_experiment(build_preset_spec(preset="ab", node_id="hg-dead"))

            # P1-2: QUICKSTART.md uses exact CLI flags (--archive, --output-dir, --experiment-id)
            built = OfflineKitBuilder(repo_root).build(arches=("x86_64",), output_dir=root / "kits")
            with tarfile.open(built[0].archive_path, "r:gz") as tar:
                qs_member = tar.extractfile("QUICKSTART.md")
                assert qs_member is not None
                qs = qs_member.read().decode("utf-8")
                self.assertIn("--archive handback.tar.gz --output-dir", qs)
                self.assertIn("--experiment-id <EXP_ID>", qs)
                self.assertIn("inferbench api run-e2e", qs)
                self.assertNotIn("--bundle", qs)
                self.assertNotIn("--experiment-ids", qs)

    def test_egm_journey_zero_friction_all_p0_p1_fixes(self) -> None:
        import contextlib
        import io
        import json
        import os

        from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES
        from inferbench.application.presets import build_preset_spec
        from inferbench.interfaces.cli.control_client import ControlPlaneHttpClient
        from inferbench.interfaces.cli.main import main as cli_main

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            node_ip = "203.0.113.234"
            loopback = "127.0.0.1"

            # P0-1: plan_experiment auto-resolves target_urls for remote (node.host_ip), local_agent (loopback), & listening_ports
            svc = ControlPlaneService(state_dir=root / "ctrl")
            svc.register_node(
                {
                    "node_id": "node-4",
                    "host_ip": node_ip,
                    "vendor": "hygon",
                    "capabilities": {"listening_ports": [8000, 8001]},
                }
            )
            remote_plan = svc.plan_experiment(build_preset_spec(preset="ab", node_id="node-4", target_port=8000))
            self.assertEqual(remote_plan["plan"]["stages"][0]["target_urls"], [f"http://{node_ip}:8000"])

            local_plan = svc.plan_experiment(
                build_preset_spec(preset="ab", node_id="node-4", load_mode="local_agent", target_port=8001)
            )
            self.assertEqual(local_plan["plan"]["stages"][0]["target_urls"], [f"http://{loopback}:8001"])

            auto_multi = svc.plan_experiment(
                {"name": "Auto multi-port", "stages": [{"stage_name": "s1", "node_id": "node-4", "profile": "ab"}]}
            )
            self.assertEqual(
                auto_multi["plan"]["stages"][0]["target_urls"],
                [f"http://{node_ip}:8000", f"http://{node_ip}:8001"],
            )

            # P0-2: long_context is registered & unknown httpx profile is rejected at plan time
            self.assertIn("long_context", BUILTIN_PROFILES)
            with self.assertRaises(ValueError):
                svc.plan_experiment(
                    {"name": "Bad profile", "stages": [{"stage_name": "s1", "node_id": "node-4", "profile": "no_such_profile"}]}
                )

            # P0-3 & P1-3: install-control.sh supports --dsh-group & doctor detects unreadable env file
            install_sh = (repo_root / "deploy" / "install-control.sh").read_text(encoding="utf-8")
            self.assertIn("--dsh-group", install_sh)
            self.assertIn("SUDO_USER", install_sh)
            locked_env = root / "locked.env"
            locked_env.write_text("INFERBENCH_CONTROL_URL=x\n", encoding="utf-8")
            os.chmod(locked_env, 0o000)
            try:
                old_url = os.environ.pop("INFERBENCH_CONTROL_URL", None)
                try:
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = cli_main(["doctor", "--env-file", str(locked_env)])
                    doc_res = json.loads(buf.getvalue())
                    env_chk = next(c for c in doc_res["checks"] if c["check"] == "client_env")
                    if os.geteuid() != 0:
                        self.assertEqual(rc, 1)
                        self.assertEqual(env_chk["status"], "FAIL")
                        self.assertFalse(env_chk["detail"]["env_file_readable"])
                        self.assertIn("chgrp", env_chk["detail"]["remediation"])
                finally:
                    if old_url is not None:
                        os.environ["INFERBENCH_CONTROL_URL"] = old_url
            finally:
                os.chmod(locked_env, 0o600)

            # P0-4: run_e2e_unattended timeout -> in_progress + resume_cmd, then --resume-job-id finishes without re-confirming
            class _FakeResumeClient(ControlPlaneHttpClient):
                def __init__(self) -> None:
                    self.base_url = f"http://{node_ip}:8800"
                    self.cluster_token = "tok"
                    self.actor = "dsh_agent"
                    self.timeout_sec = 30.0
                    self.confirm_calls = 0
                    self.waits = 0

                def confirm_experiment(self, experiment_id: str, *, expected_version: int, idempotency_key: str) -> dict[str, Any]:
                    self.confirm_calls += 1
                    return {"experiment_id": experiment_id, "job_id": "job_res_1", "status": "running"}

                def get_job(self, job_id: str) -> dict[str, Any]:
                    return {"job_id": job_id, "status": "running"}

                def wait_job(self, job_id: str, *, max_wait: float = 90.0) -> dict[str, Any]:
                    import time

                    self.waits += 1
                    if self.waits == 1:
                        time.sleep(0.6)
                        return {"job_id": job_id, "status": "running"}
                    return {
                        "job_id": job_id,
                        "run_id": "run_res_1",
                        "status": "completed",
                        "run": {"run_id": "run_res_1", "summary": {"overall_verdict": "PASS"}},
                    }

                def create_export(self, payload: dict[str, Any], *, async_mode: bool = False) -> dict[str, Any]:
                    return {"export_id": "exp_res_1", "status": "completed", "filename": "resumed.tar.gz"}

                def download_export(self, export_id: str, output_path: Path) -> Path:
                    output_path.parent.mkdir(parents=True, exist_ok=True)
                    output_path.write_bytes(b"ok")
                    return output_path

            rc_client = _FakeResumeClient()
            part1 = rc_client.run_e2e_unattended(
                experiment_id="exp_res",
                expected_version=1,
                idempotency_key="idem_res",
                output_dir=root / "hb",
                chunk_wait_sec=1.0,
                total_timeout_sec=0.5,
            )
            self.assertEqual(part1["status"], "in_progress")
            self.assertIn("--resume-job-id job_res_1", part1["resume_cmd"])
            self.assertEqual(rc_client.confirm_calls, 1)

            part2 = rc_client.run_e2e_unattended(
                experiment_id="exp_res",
                resume_job_id="job_res_1",
                output_dir=root / "hb",
                chunk_wait_sec=5.0,
                total_timeout_sec=10.0,
            )
            self.assertEqual(rc_client.confirm_calls, 1)  # never re-confirmed
            self.assertEqual(part2["status"], "completed")
            self.assertEqual(part2["overall_verdict"], "PASS")
            self.assertTrue(Path(part2["bundle_path"]).is_file())

            # P1-1 & P1-2: init-spec --target-url multi-endpoint & Web UI quick-plan/preflight controls
            multi_spec = root / "multi.json"
            buf2 = io.StringIO()
            with contextlib.redirect_stdout(buf2):
                rc2 = cli_main(
                    [
                        "init-spec",
                        "--preset",
                        "ab",
                        "--node-id",
                        "node-4",
                        "--target-url",
                        f"http://{node_ip}:8000",
                        "--target-url",
                        f"http://{node_ip}:8001",
                        "--output",
                        str(multi_spec),
                    ]
                )
            self.assertEqual(rc2, 0)
            self.assertEqual(
                json.loads(multi_spec.read_text(encoding="utf-8"))["stages"][0]["target_urls"],
                [f"http://{node_ip}:8000", f"http://{node_ip}:8001"],
            )
            idx_html = (repo_root / "inferbench" / "interfaces" / "web_ui" / "index.html").read_text(encoding="utf-8")
            app_js = "\n".join(p.read_text(encoding="utf-8") for p in sorted((repo_root / "inferbench" / "interfaces" / "web_ui").glob("app*.js")))
            self.assertIn("btn-quick-plan", idx_html)
            self.assertIn("data-preflight", app_js)

    def test_wave13_concurrency_security_and_memory_bounds(self) -> None:
        import time

        from inferbench.application.presets import build_preset_spec
        from inferbench.interfaces.agent_api.app import NodeAgentService

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ctrl_host = "203.0.113.230"

            # SEC-2: build_bootstrap_command safely quotes shell metacharacters
            svc = ControlPlaneService(
                state_dir=root / "ctrl",
                transport=_TripTransport(trip_hbm=False),
                max_cached_jobs=2,
                max_cached_exports=2,
            )
            bs = svc.build_bootstrap_command(
                {
                    "control_url": f"http://{ctrl_host}:8800",
                    "cluster_token": "tok; rm -rf /",
                    "kit_tar": "kit $(id).tar.gz",
                    "node_id": "node-4;whoami",
                }
            )
            self.assertIn("'tok; rm -rf /'", bs["command"])
            self.assertIn("'kit $(id).tar.gz'", bs["command"])
            self.assertIn("'node-4;whoami'", bs["command"])

            # SEC-1: confirm_experiment_async deduplicates same (experiment_id, idempotency_key)
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            svc.orchestrator._telemetry_interval = 0.05
            svc.orchestrator._max_retries = 0
            blocker = _BlockingLoadGen()
            svc.orchestrator._router = LoadGenRouter({LoadGenEngine.HTTPX: blocker})
            p1 = svc.plan_experiment(build_preset_spec(preset="ab", node_id="node-4"))
            exp_id = p1["experiment"]["experiment_id"]
            j1 = svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="idem_dup_1")
            j2 = svc.confirm_experiment_async(exp_id, expected_version=1, idempotency_key="idem_dup_1")
            self.assertEqual(j1["job_id"], j2["job_id"])
            blocker.stop_event.set()
            svc.wait_job(j1["job_id"], max_wait_sec=5.0)

            # MEM-1 (ControlPlaneService): bounded _jobs & _exports caches with transparent SQLite fallback
            job_ids: list[str] = [j1["job_id"]]
            for i in range(4):
                pi = svc.plan_experiment(build_preset_spec(preset="ab", node_id="node-4"))
                ji = svc.confirm_experiment_async(
                    pi["experiment"]["experiment_id"],
                    expected_version=1,
                    idempotency_key=f"idem_cap_{i}",
                )
                svc.wait_job(ji["job_id"], max_wait_sec=5.0)
                job_ids.append(ji["job_id"])
            self.assertLessEqual(len(svc._jobs), 2)
            # Evicted earliest job is still transparently readable from SQLite
            reloaded = svc.get_job(job_ids[0])
            self.assertEqual(reloaded["job_id"], job_ids[0])

            exp_ids: list[str] = []
            for _ in range(4):
                er = svc.create_export({"experiment_ids": [exp_id]})
                exp_ids.append(er["export_id"])
            self.assertLessEqual(len(svc._exports), 2)
            self.assertEqual(svc.get_export(exp_ids[0])["export_id"], exp_ids[0])

            # SEC-3, MEM-1 (NodeAgentService), CONC-1
            class _QuickLoadGen:
                @property
                def engine_name(self) -> LoadGenEngine:
                    return LoadGenEngine.HTTPX

                def supports(self, profile: str) -> bool:
                    return True

                def stop(self, job_id: str) -> bool:
                    return True

                def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "") -> LoadGenExecutionResult:
                    work_dir.mkdir(parents=True, exist_ok=True)
                    (work_dir / "marker.txt").write_text(job_id, encoding="utf-8")
                    return LoadGenExecutionResult(
                        normalized=NormalizedBenchResult(
                            engine=LoadGenEngine.HTTPX,
                            profile=spec.profile,
                            load_mode=LoadMode.LOCAL_AGENT,
                            model=spec.model,
                            concurrency=1,
                            total_requests=1,
                            ok_count=1,
                            error_count=0,
                            wall_sec=0.01,
                        ),
                        traces=(),
                    )

            class _StubCollector:
                def capabilities(self) -> Any:
                    raise NotImplementedError

                def collect(self, *, node_id: str, metrics_urls: tuple[str, ...] = ()) -> TelemetrySample:
                    return TelemetrySample(ts_ns=1, node_id=node_id, vendor=Vendor.HYGON)

                def preflight(self, *, node_id: str, output_dir: Path) -> Path:
                    raise NotImplementedError

            agent_work = root / "agent_work"
            agent = NodeAgentService(
                node_id="node-4",
                cluster_token="tok_agent",
                collector=_StubCollector(),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: _QuickLoadGen()}),
                work_root=agent_work,
                max_retained_jobs=2,
            )
            agent.acquire_lease(run_id="run_a1", idempotency_key="ik_a1", holder="ctrl", ttl_sec=120)

            # SEC-3: reject path traversal job_id
            with self.assertRaises(ValueError):
                agent.start_local_bench(job_id="../escape", run_id="run_a1", spec_dict={"profile": "ab"})

            # MEM-1: evict oldest terminal jobs & delete their job_dir on disk
            for i in range(4):
                jid = f"job_mem_{i}"
                agent.start_local_bench(job_id=jid, run_id="run_a1", spec_dict={"profile": "ab"})
                for _ in range(50):
                    if agent.get_local_bench(jid)["status"] != "running":
                        break
                    time.sleep(0.02)
            self.assertLessEqual(len(agent._jobs), 2)
            self.assertFalse((agent_work / "jobs" / "job_mem_0").exists())

            # CONC-1: stop_local_bench stops only target job without releasing active run lease
            block_agent_lg = _BlockingLoadGen()
            agent2 = NodeAgentService(
                node_id="node-4",
                cluster_token="tok_agent",
                collector=_StubCollector(),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: block_agent_lg}),
                work_root=root / "agent_work_2",
            )
            agent2.acquire_lease(run_id="run_c1", idempotency_key="ik_c1", holder="ctrl", ttl_sec=120)
            agent2.start_local_bench(job_id="job_stop_1", run_id="run_c1", spec_dict={"profile": "ab"})
            stop_res = agent2.stop_local_bench("job_stop_1")
            self.assertTrue(stop_res["stopped"])
            self.assertIn("job_stop_1", block_agent_lg.stopped_job_ids)
            self.assertIsNotNone(agent2.health()["active_lease"])
            self.assertEqual(agent2.health()["active_lease"]["run_id"], "run_c1")

    def test_wave14_final_audit_hardening(self) -> None:
        import json

        from inferbench.adapters.storage.sqlite_repo import OptimisticLockError
        from inferbench.application.presets import build_preset_spec

        repo_root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            svc = ControlPlaneService(state_dir=root / "ctrl", transport=_TripTransport(trip_hbm=False))
            svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
            planned = svc.plan_experiment(build_preset_spec(preset="ab", node_id="node-4"))
            exp_id = planned["experiment"]["experiment_id"]

            # API-1: synchronous pre-validation rejects missing experiment & stale version without creating junk jobs
            with self.assertRaises(KeyError):
                svc.confirm_experiment_async("exp_missing", expected_version=1, idempotency_key="ik_missing")
            with self.assertRaises(OptimisticLockError):
                svc.confirm_experiment_async(exp_id, expected_version=99, idempotency_key="ik_stale")
            self.assertEqual(len(svc.repo.list_jobs()), 0)

            # DEPLOY-1: atomic upgrade restarts services rather than `enable --now`
            install_sh = (repo_root / "deploy" / "install-control.sh").read_text(encoding="utf-8")
            bootstrap_sh = (repo_root / "deploy" / "bootstrap-agent.sh").read_text(encoding="utf-8")
            self.assertIn("systemctl restart inferbench-control.service", install_sh)
            self.assertNotIn("systemctl enable --now inferbench-control.service", install_sh)
            self.assertIn("systemctl restart inferbench-agent.service", bootstrap_sh)
            self.assertNotIn("systemctl enable --now inferbench-agent.service", bootstrap_sh)

            # OPS-1: control plane systemd template enforces MemoryMax & KillMode=control-group
            ctrl_tmpl = (repo_root / "deploy" / "systemd" / "inferbench-control.service.tmpl").read_text(encoding="utf-8")
            self.assertIn("MemoryMax=4G", ctrl_tmpl)
            self.assertIn("KillMode=control-group", ctrl_tmpl)

            # CONTRACT-1: tool_contract.json includes long_context profile
            contract = json.loads((repo_root / "inferbench" / "interfaces" / "dsh_skills" / "tool_contract.json").read_text(encoding="utf-8"))
            plan_tool = next(t for t in contract["tools"] if t["name"] == "plan_experiment")
            prof_enum = plan_tool["input_schema"]["properties"]["stages"]["items"]["properties"]["profile"]["enum"]
            self.assertIn("long_context", prof_enum)

            # SEC-4 & SSE-1: export path containment & SSE keepalive present in route handlers
            exp_routes = (repo_root / "inferbench" / "interfaces" / "control_api" / "routes_experiments.py").read_text(encoding="utf-8")
            out_routes = (repo_root / "inferbench" / "interfaces" / "control_api" / "routes_exports.py").read_text(encoding="utf-8")
            self.assertIn(": keepalive\\n\\n", exp_routes)
            self.assertIn("is_relative_to", out_routes)


if __name__ == "__main__":
    unittest.main()
