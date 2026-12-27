"""WS-1A unit tests: SQLite WAL repo, optimistic locks, exclusive leases, artifact store & scoped export."""

from __future__ import annotations

import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from inferbench import EXPORT_SCHEMA_VERSION
from inferbench.adapters.export import MirrorExportScope, MirrorExporter, SecretLeakBlockedError
from inferbench.adapters.storage import (
    LeaseConflictError,
    LocalArtifactStore,
    OptimisticLockError,
    SqliteExperimentRepo,
)
from inferbench.domain import (
    ActorKind,
    Arch,
    AuditEvent,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    GateVerdict,
    Lease,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeCapabilities,
    RequestTraceRecord,
    Run,
    RunStage,
    StageSpec,
    StageStatus,
    TelemetrySample,
    Vendor,
)


class TestStorageAndExport(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = SqliteExperimentRepo(self.root / "state.db")
        self.artifacts = LocalArtifactStore(self.root / "artifacts")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_node_upsert_and_list(self) -> None:
        node = Node(
            node_id="node-4",
            hostname="node-4",
            host_ip="203.0.113.234",
            capabilities=NodeCapabilities(arch=Arch.X86_64, vendor=Vendor.HYGON, card_count=8, external_runners=("evalscope",)),
        )
        self.repo.upsert_node(node)
        loaded = self.repo.get_node("node-4")
        self.assertIsNotNone(loaded)
        assert loaded is not None
        self.assertEqual(loaded.host_ip, "203.0.113.234")
        self.assertEqual(loaded.capabilities.external_runners if loaded.capabilities else (), ("evalscope",))

    def test_experiment_optimistic_lock_and_state_transitions(self) -> None:
        exp = Experiment(
            experiment_id="exp_001",
            name="S1 TP8 vs 2xTP4",
            created_by=ActorKind.DSH_AGENT,
            created_at="2026-12-19T12:00:00Z",
        )
        plan = ExperimentPlan(
            plan_id="plan_001",
            experiment_id="exp_001",
            plan_version=1,
            stages=(StageSpec(seq_no=1, stage_name="s1_ab", node_id="node-4", profile="ab"),),
            estimated_duration_sec=300,
            checksum_sha256="abc123",
            created_at="2026-12-19T12:00:00Z",
        )
        self.repo.create_experiment(exp, plan)

        # Wrong version raises OptimisticLockError
        with self.assertRaises(OptimisticLockError):
            self.repo.transition_experiment(
                "exp_001", expected_version=99, new_status=ExperimentStatus.CONFIRMED
            )

        confirmed = self.repo.transition_experiment(
            "exp_001",
            expected_version=1,
            new_status=ExperimentStatus.CONFIRMED,
            confirmed_at="2026-12-19T12:01:00Z",
        )
        self.assertEqual(confirmed.status, ExperimentStatus.CONFIRMED)
        self.assertEqual(confirmed.resource_version, 2)

        latest_plan = self.repo.get_latest_plan("exp_001")
        self.assertIsNotNone(latest_plan)
        assert latest_plan is not None
        self.assertEqual(len(latest_plan.stages), 1)

    def test_exclusive_lease_conflict_and_expiry(self) -> None:
        lease1 = Lease(
            node_id="node-4",
            run_id="run_1",
            idempotency_key="idem_1",
            holder="ctrl",
            acquired_at="2099-12-19T12:00:00Z",
            expires_at="2099-12-19T12:10:00Z",
        )
        self.repo.acquire_lease(lease1)

        lease_conflict = Lease(
            node_id="node-4",
            run_id="run_2",
            idempotency_key="idem_2",
            holder="ctrl",
            acquired_at="2099-12-19T12:05:00Z",
            expires_at="2099-12-19T12:15:00Z",
        )
        with self.assertRaises(LeaseConflictError):
            self.repo.acquire_lease(lease_conflict)

        # Expired lease purge allows takeover
        purged = self.repo.purge_expired_leases("2099-12-19T12:11:00Z")
        self.assertEqual(purged, 1)
        self.repo.acquire_lease(lease_conflict)
        self.assertEqual(self.repo.get_lease("node-4").run_id, "run_2")  # type: ignore[union-attr]

    def test_scoped_export_redaction_and_compat_view(self) -> None:
        exp = Experiment(experiment_id="exp_export", name="Export Test", created_at="2026-12-19T12:00:00Z")
        plan = ExperimentPlan(
            plan_id="plan_export",
            experiment_id="exp_export",
            plan_version=1,
            stages=(StageSpec(seq_no=1, stage_name="bench", node_id="node-4", profile="ab"),),
            estimated_duration_sec=60,
            checksum_sha256="deadbeef",
            created_at="2026-12-19T12:00:00Z",
        )
        self.repo.create_experiment(exp, plan)

        rdir = self.artifacts.init_run_dir("exp_export", "run_export_1")
        self.artifacts.append_request_traces(
            rdir,
            [
                RequestTraceRecord(
                    req_id="req_1",
                    ts_start_ns=1,
                    ts_end_ns=2,
                    template_id="tpl_256k",
                    prompt_sha256="aaa",
                    prompt_tokens=250000,
                    completion_tokens=256,
                    ttft_ms=11000.0,
                    tpot_ms=30.0,
                )
            ],
        )
        self.artifacts.append_telemetry(
            rdir,
            [TelemetrySample(ts_ns=1, node_id="node-4", vendor=Vendor.HYGON, hbm_peak_pct=82.5)],
        )
        # Write a log containing a secret to verify redaction
        self.artifacts.write_raw_bytes(rdir, "debug.log", b"Bearer super_secret_token_123456\n")

        run = Run(
            run_id="run_export_1",
            experiment_id="exp_export",
            plan_id="plan_export",
            idempotency_key="idem_export_1",
            load_mode=LoadMode.REMOTE,
            engine=LoadGenEngine.HTTPX,
            status=ExperimentStatus.COMPLETED,
            artifact_dir=str(rdir),
            summary={"ttft_p95_ms": 11000.0, "tpot_p95_ms": 30.0, "error_count": 0},
            started_at="2026-12-19T12:01:00Z",
            ended_at="2026-12-19T12:02:00Z",
        )
        self.repo.create_run(run)
        self.repo.upsert_run_stage(
            RunStage(
                stage_id="stg_1",
                run_id="run_export_1",
                seq_no=1,
                stage_name="bench",
                node_id="node-4",
                status=StageStatus.COMPLETED,
                gate_verdict=GateVerdict.PASS,
            )
        )
        self.repo.append_audit_event(
            AuditEvent(
                event_id="ev_1",
                ts="2026-12-19T12:02:00Z",
                actor=ActorKind.HUMAN,
                action="confirm",
                target_type="experiment",
                target_id="exp_export",
            )
        )

        exporter = MirrorExporter(self.repo, artifact_root=self.artifacts._root)
        # Strict mode blocks secret leak
        with self.assertRaises(SecretLeakBlockedError):
            exporter.export_to_tar(
                MirrorExportScope(mode="experiments", experiment_ids=("exp_export",), auto_redact=False),
                output_dir=self.root / "exports_strict",
            )

        archive_path, manifest = exporter.export_to_tar(
            MirrorExportScope(mode="experiments", experiment_ids=("exp_export",), node_ids=("node-4",), auto_redact=True),
            output_dir=self.root / "exports",
        )
        self.assertTrue(archive_path.is_file())
        self.assertEqual(manifest["schema_version"], "inferbench.mirror.v2")

        with tarfile.open(archive_path, "r:gz") as tar:
            names = set(tar.getnames())
            self.assertIn("header.json", names)
            self.assertIn("manifest.json", names)
            self.assertIn("experiments/exp_export/experiment.json", names)
            self.assertIn("experiments/exp_export/runs/run_export_1/run.json", names)
            self.assertNotIn("handback_compat/handback_index.json", names)
            debug_bytes = tar.extractfile("experiments/exp_export/runs/run_export_1/debug.log").read()  # type: ignore[union-attr]
            self.assertNotIn(b"super_secret_token_123456", debug_bytes)
            self.assertIn(b"***REDACTED***", debug_bytes)

            m_obj = json.loads(tar.extractfile("manifest.json").read().decode("utf-8"))  # type: ignore[union-attr]
            self.assertEqual(m_obj["schema_version"], "inferbench.mirror.v2")


if __name__ == "__main__":
    unittest.main()
