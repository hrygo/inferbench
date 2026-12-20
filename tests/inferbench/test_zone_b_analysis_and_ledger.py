"""WS-2C unit tests: BundleIngestor (v1 + legacy), S0 auditor, perf comparator, intel scorer & /tuning v2 bridge."""

from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.export import ExportScope, HandbackV2Exporter
from inferbench.adapters.packaging.offline_kit_builder import OfflineKitBuilder
from inferbench.adapters.storage import LocalArtifactStore, SqliteExperimentRepo
from inferbench.domain import (
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    Run,
    StageSpec,
)
from inferbench.interfaces.composition import (
    build_analyze_bundle_use_case,
    build_sync_to_ledger_use_case,
)


class TestZoneBAnalysisAndLedger(unittest.TestCase):
    def _build_sample_export(self, root: Path) -> Path:
        repo = SqliteExperimentRepo(root / "state.db")
        arts = LocalArtifactStore(root / "artifacts")
        exp = Experiment(experiment_id="exp_zb", name="Zone B Test", created_at="2026-12-19T12:00:00Z")
        plan = ExperimentPlan(
            plan_id="plan_zb",
            experiment_id="exp_zb",
            plan_version=1,
            stages=(StageSpec(seq_no=1, stage_name="ab", node_id="node-4", profile="ab"),),
            estimated_duration_sec=60,
            checksum_sha256="1234",
            created_at="2026-12-19T12:00:00Z",
        )
        repo.create_experiment(exp, plan)
        rdir = arts.init_run_dir("exp_zb", "run_zb_1")

        # Create a nested preflight_raw.tar.gz inside run artifacts
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as t:
            data = b"Linux node-4 ok\n"
            info = tarfile.TarInfo(name="node-4_raw/uname.txt")
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
        arts.write_raw_bytes(rdir, "node-4_raw.tar.gz", buf.getvalue())

        run = Run(
            run_id="run_zb_1",
            experiment_id="exp_zb",
            plan_id="plan_zb",
            idempotency_key="idem_zb_1",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            status=ExperimentStatus.COMPLETED,
            artifact_dir=str(rdir),
            summary={
                "ok_count": 30,
                "error_count": 0,
                "ttft_p95_ms": 12000.0,
                "tpot_p95_ms": 31.5,
                "agg_output_tps": 280.0,
                "hbm_peak_pct": 85.0,
                "retracted_delta": 0,
            },
            started_at="2026-12-19T12:01:00Z",
            ended_at="2026-12-19T12:02:00Z",
        )
        repo.create_run(run)
        archive, _ = HandbackV2Exporter(repo, arts).export_to_tar(
            ExportScope(experiment_ids=("exp_zb",)), output_dir=root / "exports"
        )
        return archive

    def test_analyze_bundle_renders_md_html_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self._build_sample_export(root)
            report, files = build_analyze_bundle_use_case().execute(archive, out_dir=root / "reports")
            self.assertEqual(report.overall_verdict, "PASS")
            self.assertGreaterEqual(len(report.s0_audits), 1)
            self.assertGreaterEqual(len(report.perf_comparisons), 1)
            self.assertTrue(files["md"].is_file())
            self.assertTrue(files["html"].is_file())
            self.assertTrue(files["json"].is_file())

    def test_sync_ledger_exports_versioned_contract_without_portal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = self._build_sample_export(root)
            contract_file = root / "handback" / "tuning-run-ingest.json"
            uc = build_sync_to_ledger_use_case()
            dry = uc.execute(archive, dry_run=True, file_path=contract_file, resource_id="node:node-4")
            self.assertTrue(dry["ok"])
            self.assertEqual(dry["mode"], "contract_file")
            self.assertFalse(dry["written"])
            self.assertFalse(contract_file.exists())

            exported = uc.execute(archive, dry_run=False, file_path=contract_file, resource_id="node:node-4")
            self.assertTrue(exported["ok"])
            self.assertEqual(exported["contract_version"], "tuning-run-ingest/v1")
            self.assertEqual(exported["exported_count"], 1)
            self.assertTrue(contract_file.is_file())
            payload = json.loads(contract_file.read_text(encoding="utf-8"))
            self.assertEqual(payload["contract_version"], "tuning-run-ingest/v1")
            document = payload["documents"][0]
            self.assertEqual(document["source_run_id"], "run_zb_1")
            self.assertEqual(document["dedupe_key"], "inferbench:run_zb_1")
            self.assertEqual(document["source"], "inferbench")

    def test_offline_quickstart_documents_contract_export(self) -> None:
        quickstart = OfflineKitBuilder._render_quickstart(
            arch="x86_64",
            kit_filename="inferbench-kit.tar.gz",
        )
        self.assertIn(
            "sync-ledger --archive handback.tar.gz --ledger-output-dir ./ledger_contract",
            quickstart,
        )
        self.assertIn("tuning-run-ingest/v1", quickstart)
        self.assertNotIn("tuning_ledger_cli.py", quickstart)

    def test_sync_ledger_contract_preserves_atomic_insights_without_portal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = SqliteExperimentRepo(root / "state.db")
            arts = LocalArtifactStore(root / "artifacts")
            exp = Experiment(experiment_id="exp_at", name="Atomic Ledger Test", created_at="2026-12-20T00:00:00Z")
            plan = ExperimentPlan(
                plan_id="plan_at",
                experiment_id="exp_at",
                plan_version=1,
                stages=(StageSpec(seq_no=1, stage_name="prefix_cold", node_id="node-0", profile="prefix_cold_warm"),),
                estimated_duration_sec=30,
                checksum_sha256="abcd",
                created_at="2026-12-20T00:00:00Z",
            )
            repo.create_experiment(exp, plan)
            rdir = arts.init_run_dir("exp_at", "run_at_1")
            run = Run(
                run_id="run_at_1",
                experiment_id="exp_at",
                plan_id="plan_at",
                idempotency_key="idem_at_1",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.HTTPX,
                status=ExperimentStatus.COMPLETED,
                artifact_dir=str(rdir),
                summary={
                    "ok_count": 8,
                    "error_count": 0,
                    "ttft_p95_ms": 420.0,
                    "tpot_p95_ms": 12.5,
                    "agg_output_tps": 180.0,
                    "atomic_insights": {
                        "cold_vs_warm_speedup": 2.45,
                        "single_stream_tps_max": 98.4,
                        "best_goodput_rps": 14.2,
                        "bg_decode_itl_p95_ms": 15.1,
                        "burst_prefill_ttft_p95_ms": 610.0,
                        "tool_call_valid_rate": 1.0,
                        "goodput_stages": [
                            {"stage": "prefix_cold", "rps": 14.2, "sla_pass": True}
                        ],
                    },
                },
                started_at="2026-12-20T00:01:00Z",
                ended_at="2026-12-20T00:02:00Z",
            )
            repo.create_run(run)
            archive, _ = HandbackV2Exporter(repo, arts).export_to_tar(
                ExportScope(experiment_ids=("exp_at",)), output_dir=root / "exports"
            )
            contract_file = root / "handback" / "tuning-run-ingest.json"
            uc = build_sync_to_ledger_use_case()
            res = uc.execute(archive, dry_run=False, file_path=contract_file, resource_id="node:node-0")
            self.assertEqual(res["mode"], "contract_file")
            self.assertEqual(res["contract_version"], "tuning-run-ingest/v1")
            self.assertEqual(res["exported_count"], 1)

            payload = json.loads(contract_file.read_text(encoding="utf-8"))
            metrics = payload["documents"][0]["metrics"]
            insights = metrics["atomic_insights"]
            self.assertEqual(insights["cold_vs_warm_speedup"], 2.45)
            self.assertEqual(insights["best_goodput_rps"], 14.2)
            self.assertEqual(insights["bg_decode_itl_p95_ms"], 15.1)
            self.assertEqual(insights["tool_call_valid_rate"], 1.0)
            self.assertEqual(
                insights["goodput_stages"],
                [{"stage": "prefix_cold", "rps": 14.2, "sla_pass": True}],
            )
            self.assertEqual(metrics["cold_vs_warm_speedup"], 2.45)
            self.assertEqual(metrics["best_goodput_rps"], 14.2)


if __name__ == "__main__":
    unittest.main()
