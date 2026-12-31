"""Offline analysis bundles, v2 publication guidance and retired CLI contracts."""

from __future__ import annotations

import io
import tarfile
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from inferbench.adapters.export import MirrorExporter, MirrorExportScope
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
from inferbench.interfaces.cli.main import main as cli_main
from inferbench.interfaces.composition import build_analyze_bundle_use_case


class TestOfflineAnalysisAndLedger(unittest.TestCase):
    def _build_sample_export(self, root: Path) -> Path:
        repo = SqliteExperimentRepo(root / "state.db")
        arts = LocalArtifactStore(root / "artifacts")
        exp = Experiment(experiment_id="exp_offline", name="Offline Analysis Test", created_at="2026-12-19T12:00:00Z")
        plan = ExperimentPlan(
            plan_id="plan_offline",
            experiment_id="exp_offline",
            plan_version=1,
            stages=(StageSpec(seq_no=1, stage_name="ab", node_id="node-4", profile="ab"),),
            estimated_duration_sec=60,
            checksum_sha256="1234",
            created_at="2026-12-19T12:00:00Z",
        )
        repo.create_experiment(exp, plan)
        rdir = arts.init_run_dir("exp_offline", "run_offline_1")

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
            experiment_id="exp_offline",
            plan_id="plan_offline",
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
        archive, _ = MirrorExporter(repo, artifact_root=arts._root).export_to_tar(
            MirrorExportScope(mode="experiments", experiment_ids=("exp_offline",)), output_dir=root / "exports"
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

    def test_offline_quickstart_documents_warehouse_and_v2_publication(self) -> None:
        quickstart = OfflineKitBuilder._render_quickstart(
            arch="x86_64",
            kit_filename="inferbench-kit.tar.gz",
        )
        self.assertIn("warehouse ingest --db ./var/inferbench_warehouse.db", quickstart)
        self.assertIn("publication export --db ./var/inferbench_warehouse.db", quickstart)
        self.assertIn("tuning-evidence-publication/v2", quickstart)
        self.assertNotIn("sync-ledger", quickstart)
        self.assertNotIn("tuning-run-ingest/v1", quickstart)
        self.assertNotIn("tuning_ledger_cli.py", quickstart)

    def test_retired_ledger_cli_commands_fail_closed(self) -> None:
        retired = (
            ["sync-ledger", "--archive", "handback.tar.gz"],
            ["analyze", "--archive", "handback.tar.gz", "--output-dir", "out", "--ingest-ledger"],
        )
        for argv in retired:
            with self.subTest(argv=argv), redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    cli_main(argv)


if __name__ == "__main__":
    unittest.main()
