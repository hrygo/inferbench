"""Wave 10 closed-loop architecture tests: control-plane, local-agent, and offline analysis flows."""

from __future__ import annotations

import json
import tempfile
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
    Node,
    RequestTraceRecord,
    StageSpec,
    Vendor,
)
from inferbench.interfaces.composition import build_analyze_bundle_use_case
from inferbench.interfaces.control_api.service import ControlPlaneService
from tests.inferbench.wave10_support import _BlockingLoadGen, _TripTransport


class TestWave10ArchClosedLoop(unittest.TestCase):
    def test_sse_event_default_limit_is_100_and_custom_limit_is_clamped(self) -> None:
        from inferbench.interfaces.control_api.routes_experiments import _parse_event_limit

        self.assertEqual(_parse_event_limit(None), 100)
        self.assertEqual(_parse_event_limit(""), 100)
        self.assertEqual(_parse_event_limit("25"), 25)
        self.assertEqual(_parse_event_limit("0"), 1)
        self.assertEqual(_parse_event_limit("999"), 200)
        self.assertEqual(_parse_event_limit("\u00b2"), 100)
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(state_dir=Path(td))
            for i in range(150):
                svc._publish_event({"type": "tick", "i": i})
            batch = svc.events_since(after_seq=0)
            self.assertEqual(len(batch), 100)
            # since() returns the most recent page in ascending seq order.
            self.assertEqual((batch[0]["seq"], batch[-1]["seq"]), (51, 150))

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
                stages=(
                    StageSpec(
                        seq_no=1,
                        stage_name="s1",
                        node_id="node-4",
                        profile="ab",
                        extra_params={"hbm_abort_pct": 95.0},
                    ),
                ),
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

    def test_live_hbm_and_retracted_warn_only_by_default_and_retracted_opt_in_aborts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = SqliteExperimentRepo(root / "control.db")
            artifacts = LocalArtifactStore(root / "artifacts")
            repo.upsert_node(
                Node(node_id="node-4", hostname="node-4", host_ip="203.0.113.234", arch=Arch.X86_64, vendor=Vendor.HYGON)
            )
            # 1. Default policy: HBM 96.5% + retracted delta=2 warn only and do NOT abort stage mid-flight.
            exp_warn = Experiment(experiment_id="exp_warn", name="Warn Only", status=ExperimentStatus.DRAFT)
            plan_warn = ExperimentPlan(
                plan_id="plan_warn",
                experiment_id="exp_warn",
                plan_version=1,
                stages=(
                    StageSpec(
                        seq_no=1,
                        stage_name="s1",
                        node_id="node-4",
                        profile="ab",
                        extra_params={"acceptance_criteria": {"retracted_delta_max": 2}},
                    ),
                ),
                estimated_duration_sec=60,
                checksum_sha256="hw",
                created_at="2026-12-19T00:00:00Z",
            )
            repo.create_experiment(exp_warn, plan_warn)
            blocker_warn = _BlockingLoadGen(max_wait_sec=0.25, ok_on_timeout=True)
            warn_events: list[dict[str, Any]] = []
            uc_warn = AutonomousRunUseCase(
                repo=repo,
                artifacts=artifacts,
                transport=_TripTransport(trip_hbm=True, trip_retracted=True),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: blocker_warn}),
                max_retries=0,
                telemetry_interval_sec=0.05,
                event_callback=warn_events.append,
            )
            run_warn = uc_warn.confirm_and_run("exp_warn", expected_version=1, idempotency_key="idem_warn")
            self.assertEqual(run_warn.status, ExperimentStatus.COMPLETED)
            self.assertEqual(blocker_warn.stopped_job_ids, [])
            warn_stages = repo.list_run_stages(run_warn.run_id)
            self.assertIsNone(warn_stages[0].error)
            self.assertTrue(any(e.get("type") == "hbm_high_water" for e in warn_events))
            self.assertTrue(any(e.get("type") == "retracted_warn" for e in warn_events))
            self.assertFalse(any(e.get("type") == "safety_gate_tripped" for e in warn_events))

            # 2. Explicit retracted_abort_delta=2 trips LIVE_SAFETY_GATE_TRIPPED and stops stage.
            exp_ret = Experiment(experiment_id="exp_ret", name="Retracted Opt-In", status=ExperimentStatus.DRAFT)
            plan_ret = ExperimentPlan(
                plan_id="plan_ret",
                experiment_id="exp_ret",
                plan_version=1,
                stages=(
                    StageSpec(
                        seq_no=1,
                        stage_name="s1",
                        node_id="node-4",
                        profile="ab",
                        extra_params={"retracted_abort_delta": 2},
                    ),
                ),
                estimated_duration_sec=60,
                checksum_sha256="hr",
                created_at="2026-12-19T00:00:00Z",
            )
            repo.create_experiment(exp_ret, plan_ret)
            blocker_ret = _BlockingLoadGen()
            ret_events: list[dict[str, Any]] = []
            uc_ret = AutonomousRunUseCase(
                repo=repo,
                artifacts=artifacts,
                transport=_TripTransport(trip_hbm=False, trip_retracted=True),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: blocker_ret}),
                max_retries=0,
                telemetry_interval_sec=0.05,
                event_callback=ret_events.append,
            )
            run_ret = uc_ret.confirm_and_run("exp_ret", expected_version=1, idempotency_key="idem_ret")
            self.assertEqual(run_ret.status, ExperimentStatus.FAILED)
            self.assertTrue(blocker_ret.stopped_job_ids)
            self.assertTrue(
                any(e.get("type") == "safety_gate_tripped" and "RETRACTED_DELTA:2" in e.get("reason", "") for e in ret_events)
            )

    def test_local_agent_traces_and_multistage_summary_flow_to_offline_analysis(self) -> None:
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

    def test_intel_and_tp_probe_archives_flow_to_offline_scoring_and_triage(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec_intel = StageSpec(seq_no=1, stage_name="s_intel", node_id="node-4", profile="intel", num_requests=5)
            planned_intel = build_intel_requests(spec_intel)
            self.assertEqual(
                {r.extra["dimension"] for r in planned_intel},
                {
                    "general_reasoning",
                    "tool_planning",
                    "context_retrieval",
                    "deterministic_execution",
                    "code_generation",
                },
            )

            captured = {}
            for req in planned_intel:
                expected = req.extra["expected"]
                if req.extra["grader_type"] == "py_exec":
                    answer = (
                        "```python\n"
                        "def rotate_right(values, k):\n"
                        "    if not values:\n"
                        "        return []\n"
                        "    k %= len(values)\n"
                        "    if k == 0:\n"
                        "        return list(values)\n"
                        "    return list(values[-k:]) + list(values[:-k])\n"
                        "```"
                    )
                elif req.extra["grader_type"] == "approx_float":
                    answer = str(expected["value"])
                elif isinstance(expected, dict):
                    answer = json.dumps(expected)
                else:
                    answer = str(expected)
                captured[req.req_id] = answer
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


if __name__ == "__main__":
    unittest.main()
