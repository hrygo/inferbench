"""Tests for flexible batch experiment snapshot export (API, service, CLI, round-trip)."""

from __future__ import annotations

import json
import tarfile
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from inferbench.domain.models import (
    ActorKind,
    ExperimentStatus,
    GateVerdict,
    LoadGenEngine,
    LoadMode,
    Run,
    RunStage,
    StageStatus,
)
from inferbench.domain.study import Study, StudyArm, StudyTrack, StudyWave
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService

_SCHEME = "http"
_TARGET_URL = f"{_SCHEME}://192.0.2.20:8000"


def _add_experiment_with_run(
    svc: ControlPlaneService,
    *,
    name: str,
    node_id: str,
    run_id: str,
    status: ExperimentStatus = ExperimentStatus.COMPLETED,
    started_at: datetime | None = None,
    origin: str = "local",
) -> str:
    planned = svc.plan_experiment(
        {
            "name": name,
            "description": f"batch test {name}",
            "stages": [
                {
                    "stage_name": "smoke_c4",
                    "node_id": node_id,
                    "profile": "smoke",
                    "model": "DeepSeek-V4",
                    "concurrency": 4,
                    "num_requests": 4,
                    "target_urls": [_TARGET_URL],
                }
            ],
        },
        actor=ActorKind.HUMAN,
    )
    exp_id = planned["experiment"]["experiment_id"]
    plan_id = planned["plan"]["plan_id"]
    ts_dt = started_at or datetime.now(timezone.utc)
    ts_iso = ts_dt.isoformat(timespec="seconds")

    run_dir = svc.artifacts.init_run_dir(exp_id, run_id)
    verdict = "PASS" if status == ExperimentStatus.COMPLETED else "FAIL"
    summary = {
        "overall_verdict": verdict,
        "total_requests": 4,
        "ok_count": 4 if verdict == "PASS" else 0,
        "ttft_p95_ms": 95.0,
        "tpot_p95_ms": 14.0,
        "agg_output_tps": 280.0,
        "wall_sec": 6.0,
        "stages": [
            {
                "seq_no": 1,
                "stage_name": "smoke_c4",
                "node_id": node_id,
                "status": status.value,
                "gate_verdict": verdict,
                "metrics": {"ttft_p95_ms": 95.0, "tpot_p95_ms": 14.0, "agg_output_tps": 280.0},
            }
        ],
    }
    svc.artifacts.write_json(run_dir, "plan.json", planned["plan"])
    svc.artifacts.write_json(run_dir, "result_summary.json", summary)

    stage_status = StageStatus.COMPLETED if status == ExperimentStatus.COMPLETED else StageStatus.FAILED
    gate_verdict = GateVerdict.PASS if status == ExperimentStatus.COMPLETED else GateVerdict.FAIL
    run = Run(
        run_id=run_id,
        experiment_id=exp_id,
        plan_id=plan_id,
        idempotency_key=f"idem_{run_id}",
        load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.HTTPX,
        status=status,
        artifact_dir=str(run_dir),
        summary=summary,
        started_at=ts_iso,
        ended_at=ts_iso,
    )
    svc.repo.create_run(run)
    svc.repo.upsert_run_stage(
        RunStage(
            stage_id=f"stg_{run_id}",
            run_id=run_id,
            seq_no=1,
            stage_name="smoke_c4",
            node_id=node_id,
            status=stage_status,
            gate_verdict=gate_verdict,
            metrics=summary["stages"][0]["metrics"],
            started_at=ts_iso,
            ended_at=ts_iso,
        )
    )
    for next_st in (ExperimentStatus.CONFIRMED, ExperimentStatus.RUNNING, status):
        exp = svc.repo.get_experiment(exp_id)
        svc.repo.transition_experiment(
            exp_id,
            expected_version=exp.resource_version,
            new_status=next_st,
        )
    if origin != "local":
        with svc.repo._connect() as conn:  # noqa: SLF001 - test fixture setup
            conn.execute(
                "UPDATE experiments SET origin = ?, import_meta_json = ? WHERE experiment_id = ?",
                (origin, json.dumps({"source_export_id": "exp_foreign"}), exp_id),
            )
    return exp_id


def _seed_batch_workspace(base_dir: Path) -> dict[str, object]:
    svc = ControlPlaneService(state_dir=base_dir / "state")
    for nid, host, ip in (
        ("node-a", "alpha.local", "192.0.2.20"),
        ("node-b", "beta.local", "192.0.2.21"),
    ):
        svc.register_node(
            {
                "node_id": nid,
                "hostname": host,
                "host_ip": ip,
                "agent_port": 8810,
                "vendor": "nvidia",
                "card_count": 8,
            }
        )

    now = datetime.now(timezone.utc)
    e_recent_ok = _add_experiment_with_run(
        svc,
        name="重点-本周基线",
        node_id="node-a",
        run_id="run_recent_ok",
        status=ExperimentStatus.COMPLETED,
        started_at=now - timedelta(days=2),
        origin="local",
    )
    e_old_ok = _add_experiment_with_run(
        svc,
        name="历史-两周前压测",
        node_id="node-b",
        run_id="run_old_ok",
        status=ExperimentStatus.COMPLETED,
        started_at=now - timedelta(days=15),
        origin="local",
    )
    e_failed = _add_experiment_with_run(
        svc,
        name="失败实验-node-b",
        node_id="node-b",
        run_id="run_failed",
        status=ExperimentStatus.FAILED,
        started_at=now - timedelta(days=1),
        origin="local",
    )
    e_imported = _add_experiment_with_run(
        svc,
        name="外部导入快照实验",
        node_id="node-a",
        run_id="run_imported",
        status=ExperimentStatus.COMPLETED,
        started_at=now - timedelta(days=3),
        origin="imported",
    )
    e_arm_a = _add_experiment_with_run(
        svc,
        name="ABN-Arm-A",
        node_id="node-a",
        run_id="run_arm_a",
        status=ExperimentStatus.COMPLETED,
        started_at=now - timedelta(days=1),
        origin="local",
    )
    e_arm_b = _add_experiment_with_run(
        svc,
        name="ABN-Arm-B",
        node_id="node-b",
        run_id="run_arm_b",
        status=ExperimentStatus.COMPLETED,
        started_at=now - timedelta(days=1),
        origin="local",
    )

    study = Study(study_id="std_abn_001", name="KV Cache A/B 对照")
    track = StudyTrack(track_id="trk_001", study_id=study.study_id, seq_no=1, name="main")
    wave = StudyWave(wave_id="wav_001", track_id=track.track_id, wave_no=1, name="wave-1")
    arm_a = StudyArm(
        arm_id="arm_a",
        study_id=study.study_id,
        wave_id=wave.wave_id,
        seq_no=1,
        label="A",
        experiment_id=e_arm_a,
    )
    arm_b = StudyArm(
        arm_id="arm_b",
        study_id=study.study_id,
        wave_id=wave.wave_id,
        seq_no=2,
        label="B",
        experiment_id=e_arm_b,
    )
    svc.study_repo.create_study(study, [track], [wave], [arm_a, arm_b])

    app = create_control_fastapi_app(svc)
    client = TestClient(app)
    return {
        "svc": svc,
        "client": client,
        "now": now,
        "e_recent_ok": e_recent_ok,
        "e_old_ok": e_old_ok,
        "e_failed": e_failed,
        "e_imported": e_imported,
        "e_arm_a": e_arm_a,
        "e_arm_b": e_arm_b,
        "study_id": study.study_id,
    }


def _read_exported_exp_ids(archive_path: Path) -> set[str]:
    exp_ids: set[str] = set()
    with tarfile.open(archive_path, "r:gz") as tf:
        for m in tf.getmembers():
            if m.name.endswith("/experiment.json"):
                fh = tf.extractfile(m)
                assert fh is not None
                rec = json.loads(fh.read().decode("utf-8"))
                exp_obj = rec.get("experiment") if isinstance(rec.get("experiment"), dict) else rec
                exp_ids.add(str(exp_obj["experiment_id"]))
    return exp_ids


class TestBatchExport(unittest.TestCase):
    def test_explicit_experiment_ids_and_dry_run_no_side_effect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _seed_batch_workspace(Path(tmp))
            client: TestClient = ctx["client"]  # type: ignore[assignment]
            svc: ControlPlaneService = ctx["svc"]  # type: ignore[assignment]
            exports_dir = svc.state_dir / "exports"

            selected = [ctx["e_recent_ok"], ctx["e_old_ok"]]
            dry = client.post("/v1/exports", json={"experiment_ids": selected, "dry_run": True})
            self.assertEqual(dry.status_code, 200, dry.text)
            body = dry.json()
            self.assertTrue(body["dry_run"])
            self.assertEqual(body["experiment_count"], 2)
            self.assertEqual(body["run_count"], 2)
            self.assertEqual({e["experiment_id"] for e in body["experiments"]}, set(selected))
            if exports_dir.exists():
                self.assertEqual(list(exports_dir.glob("*.tar.gz")), [])

            res = client.post("/v1/exports", json={"experiment_ids": selected})
            self.assertEqual(res.status_code, 200, res.text)
            out = res.json()
            self.assertEqual(out["experiment_count"], 2)
            self.assertEqual(out["run_count"], 2)
            self.assertEqual(_read_exported_exp_ids(Path(out["archive_path"])), set(selected))

    def test_study_ids_export_and_roundtrip_import(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ctx = _seed_batch_workspace(base)
            client: TestClient = ctx["client"]  # type: ignore[assignment]

            missing = client.post("/v1/exports", json={"study_ids": ["std_nonexistent"]})
            self.assertEqual(missing.status_code, 404)

            res = client.post("/v1/exports", json={"study_ids": [ctx["study_id"]]})
            self.assertEqual(res.status_code, 200, res.text)
            out = res.json()
            self.assertEqual(out["experiment_count"], 2)
            self.assertEqual(out["run_count"], 2)
            self.assertEqual(
                _read_exported_exp_ids(Path(out["archive_path"])),
                {ctx["e_arm_a"], ctx["e_arm_b"]},
            )

            # Round-trip re-import into an isolated fresh control plane via HTTP API
            dst = ControlPlaneService(state_dir=base / "dst_state")
            dst_client = TestClient(create_control_fastapi_app(dst))
            imp_resp = dst_client.post(
                "/v1/exports/import",
                content=Path(out["archive_path"]).read_bytes(),
                headers={"Content-Type": "application/gzip"},
            )
            self.assertEqual(imp_resp.status_code, 200, imp_resp.text)
            imported = imp_resp.json()
            self.assertEqual(imported["imported_experiment_count"], 2)
            self.assertEqual(imported["imported_run_count"], 2)
            dst_exps = dst.repo.list_experiments(origin="imported")
            self.assertEqual({e.experiment_id for e in dst_exps}, {ctx["e_arm_a"], ctx["e_arm_b"]})

    def test_time_range_recent_days_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _seed_batch_workspace(Path(tmp))
            client: TestClient = ctx["client"]  # type: ignore[assignment]
            now: datetime = ctx["now"]  # type: ignore[assignment]

            week = client.post("/v1/exports", json={"recent_days": 7, "dry_run": True})
            self.assertEqual(week.status_code, 200, week.text)
            ids = {e["experiment_id"] for e in week.json()["experiments"]}
            self.assertIn(ctx["e_recent_ok"], ids)
            self.assertNotIn(ctx["e_old_ok"], ids)

            # Custom since/until selecting only the 15-day-old experiment
            since = (now - timedelta(days=20)).isoformat(timespec="seconds")
            until = (now - timedelta(days=10)).isoformat(timespec="seconds")
            window = client.post("/v1/exports", json={"since": since, "until": until, "dry_run": True})
            self.assertEqual(window.status_code, 200, window.text)
            self.assertEqual(
                {e["experiment_id"] for e in window.json()["experiments"]},
                {ctx["e_old_ok"]},
            )

            # Invalid time inputs -> 400
            self.assertEqual(
                client.post("/v1/exports", json={"recent_days": 7, "since": since}).status_code,
                400,
            )
            self.assertEqual(
                client.post("/v1/exports", json={"since": until, "until": since}).status_code,
                400,
            )
            self.assertEqual(
                client.post("/v1/exports", json={"since": "not-a-timestamp"}).status_code,
                400,
            )

    def test_origin_status_node_and_study_arm_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ctx = _seed_batch_workspace(Path(tmp))
            client: TestClient = ctx["client"]  # type: ignore[assignment]

            only_imported = client.post("/v1/exports", json={"origin": "imported", "dry_run": True})
            self.assertEqual(only_imported.status_code, 200)
            self.assertEqual(
                {e["experiment_id"] for e in only_imported.json()["experiments"]},
                {ctx["e_imported"]},
            )

            only_failed = client.post("/v1/exports", json={"statuses": ["FAILED"], "dry_run": True})
            self.assertEqual(only_failed.status_code, 200)
            self.assertEqual(
                {e["experiment_id"] for e in only_failed.json()["experiments"]},
                {ctx["e_failed"]},
            )

            node_a_local_no_arms = client.post(
                "/v1/exports",
                json={
                    "node_ids": ["node-a"],
                    "origin": "local",
                    "include_study_arms": False,
                    "dry_run": True,
                },
            )
            self.assertEqual(node_a_local_no_arms.status_code, 200, node_a_local_no_arms.text)
            self.assertEqual(
                {e["experiment_id"] for e in node_a_local_no_arms.json()["experiments"]},
                {ctx["e_recent_ok"]},
            )

            # Empty filtered match on real export -> HTTP 400 (never silently exports all)
            empty_real = client.post(
                "/v1/exports",
                json={"origin": "imported", "statuses": ["FAILED"]},
            )
            self.assertEqual(empty_real.status_code, 400)

    def test_cli_export_argument_parsing(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "api",
                "export",
                "--experiment-id",
                "exp_1",
                "--study-id",
                "std_1",
                "--recent-days",
                "7",
                "--origin",
                "local",
                "--status",
                "COMPLETED",
                "--node-id",
                "node-a",
                "--exclude-study-arms",
                "--dry-run",
            ]
        )
        self.assertEqual(args.experiment_id, ["exp_1"])
        self.assertEqual(args.study_id, ["std_1"])
        self.assertEqual(args.recent_days, 7)
        self.assertEqual(args.origin, "local")
        self.assertEqual(args.status, ["COMPLETED"])
        self.assertEqual(args.node_id, ["node-a"])
        self.assertTrue(args.exclude_study_arms)
        self.assertTrue(args.dry_run)


if __name__ == "__main__":
    unittest.main()
