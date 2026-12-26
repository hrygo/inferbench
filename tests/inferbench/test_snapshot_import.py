"""End-to-end and security tests for symmetric handback_v2 snapshot import."""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import tarfile
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from inferbench.domain.inference_service import (
    InferenceService,
    ServiceMember,
    ServiceSource,
    TargetKind,
)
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
from inferbench.interfaces.cli.control_client import ControlPlaneHttpClient
from inferbench.interfaces.cli.main import build_parser
from inferbench.interfaces.control_api.app import create_control_fastapi_app
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.export import (
    SnapshotImportConflictError,
    SnapshotImportValidationError,
)

_SCHEME = "http"
_TARGET_URL = f"{_SCHEME}://192.0.2.10:8000"
_LOCAL_URL = f"{_SCHEME}://127.0.0.1:8800"


def _seed_exportable_service(base_dir: Path) -> tuple[ControlPlaneService, str, str, Path]:
    svc = ControlPlaneService(state_dir=base_dir / "src_state")
    svc.register_node(
        {
            "node_id": "node-alpha",
            "hostname": "alpha.local",
            "host_ip": "192.0.2.10",
            "agent_port": 8810,
            "vendor": "nvidia",
            "card_count": 8,
        }
    )
    planned = svc.plan_experiment(
        {
            "name": "DeepSeek-V4 离线快照回归",
            "description": "snapshot round-trip test",
            "stages": [
                {
                    "stage_name": "smoke_c4",
                    "node_id": "node-alpha",
                    "profile": "smoke",
                    "model": "DeepSeek-V4-Flash",
                    "concurrency": 4,
                    "num_requests": 8,
                    "target_urls": [_TARGET_URL],
                }
            ],
        },
        actor=ActorKind.HUMAN,
    )
    exp_id = planned["experiment"]["experiment_id"]
    plan_id = planned["plan"]["plan_id"]
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    run_id = "run_snap_001"
    run_dir = svc.artifacts.init_run_dir(exp_id, run_id)
    summary = {
        "overall_verdict": "PASS",
        "total_requests": 8,
        "ok_count": 8,
        "ttft_p95_ms": 120.5,
        "tpot_p95_ms": 18.2,
        "agg_output_tps": 312.4,
        "wall_sec": 12.5,
        "stages": [
            {
                "seq_no": 1,
                "stage_name": "smoke_c4",
                "node_id": "node-alpha",
                "status": "COMPLETED",
                "gate_verdict": "PASS",
                "metrics": {
                    "ttft_p95_ms": 120.5,
                    "tpot_p95_ms": 18.2,
                    "agg_output_tps": 312.4,
                    "ok_count": 8,
                    "error_count": 0,
                },
            }
        ],
    }
    svc.artifacts.write_json(run_dir, "plan.json", planned["plan"])
    svc.artifacts.write_json(run_dir, "result_summary.json", summary)
    with gzip.open(run_dir / "telemetry.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts_ns": 1700000000000000000,
                    "node_id": "node-alpha",
                    "vendor": "nvidia",
                    "hbm_peak_pct": 62.5,
                    "card_util_avg_pct": 88.0,
                    "host_ram_pct": 41.0,
                }
            )
            + "\n"
        )
    with gzip.open(run_dir / "requests.jsonl.gz", "wt", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "stage_name": "smoke_c4",
                    "ok": True,
                    "ttft_ms": 115.0,
                    "tpot_ms": 17.8,
                    "output_tokens": 64,
                }
            )
            + "\n"
        )

    run = Run(
        run_id=run_id,
        experiment_id=exp_id,
        plan_id=plan_id,
        idempotency_key="idem_snap_001",
        load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.HTTPX,
        status=ExperimentStatus.COMPLETED,
        artifact_dir=str(run_dir),
        summary=summary,
        started_at=now,
        ended_at=now,
    )
    svc.repo.create_run(run)
    svc.repo.upsert_run_stage(
        RunStage(
            stage_id="rs_snap_001",
            run_id=run_id,
            seq_no=1,
            stage_name="smoke_c4",
            node_id="node-alpha",
            status=StageStatus.COMPLETED,
            gate_verdict=GateVerdict.PASS,
            metrics=summary["stages"][0]["metrics"],
            started_at=now,
            ended_at=now,
        )
    )
    svc.repo.transition_experiment(exp_id, expected_version=1, new_status=ExperimentStatus.CONFIRMED, confirmed_at=now)
    svc.repo.transition_experiment(exp_id, expected_version=2, new_status=ExperimentStatus.RUNNING)
    svc.repo.transition_experiment(exp_id, expected_version=3, new_status=ExperimentStatus.COMPLETED, finished_at=now)

    preflight_dir = svc.artifacts.root_dir / "_preflight"
    preflight_dir.mkdir(parents=True, exist_ok=True)
    (preflight_dir / "node-alpha_raw.tar.gz").write_bytes(b"preflight-sample-bytes")

    exported = svc.create_export({"experiment_ids": [exp_id], "include_handback_compat": True}, actor=ActorKind.HUMAN)
    archive_path = Path(exported["archive_path"])
    return svc, exp_id, run_id, archive_path


def _build_custom_tar(path: Path, entries: list[tuple[str, bytes, int | None]]) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, data, tar_type in entries:
            info = tarfile.TarInfo(name=name)
            if tar_type is not None:
                info.type = tar_type
                info.linkname = "/etc/passwd"
                info.size = 0
                tf.addfile(info)
            else:
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
    return path


class TestSnapshotImport(unittest.TestCase):
    def test_roundtrip_export_import_telemetry_and_reexport(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _src, exp_id, run_id, archive_path = _seed_exportable_service(root)

            dst = ControlPlaneService(state_dir=root / "dst_state")
            res = dst.import_snapshot_archive(archive_path, actor=ActorKind.HUMAN, conflict_policy="skip")
            self.assertEqual(res["imported_experiment_count"], 1)
            self.assertEqual(res["skipped_experiment_count"], 0)
            self.assertEqual(res["imported_run_count"], 1)
            self.assertEqual(res["imported_stages_count"], 1)
            self.assertGreaterEqual(res["restored_artifact_files"], 4)
            self.assertEqual(res["restored_preflight_files"], 1)
            self.assertEqual(res["imported_experiments"], [exp_id])

            exps = dst.list_experiments()
            self.assertEqual(len(exps), 1)
            self.assertEqual(exps[0]["experiment_id"], exp_id)
            self.assertEqual(exps[0]["status"], "COMPLETED")

            detail = dst.get_experiment(exp_id)
            self.assertIsNotNone(detail["plan"])
            self.assertEqual(len(detail["runs"]), 1)
            self.assertEqual(detail["runs"][0]["run_id"], run_id)
            self.assertTrue(
                Path(detail["runs"][0]["artifact_dir"]).resolve().is_relative_to(dst.artifacts.root_dir.resolve())
            )
            self.assertEqual(len(detail["stages"]), 1)
            self.assertEqual(dst.repo.list_plan_targets(experiment_id=exp_id), [])

            tele = dst.get_run_telemetry(run_id)
            self.assertEqual(tele["telemetry_source"], "artifact")
            self.assertEqual(len(tele["samples"]), 1)
            self.assertAlmostEqual(tele["samples"][0]["hbm_peak_pct"], 62.5)

            self.assertTrue((dst.artifacts.root_dir / "_preflight" / "node-alpha_raw.tar.gz").is_file())

            # Re-export from the offline analysis instance must succeed cleanly.
            reexported = dst.create_export({"experiment_ids": [exp_id]}, actor=ActorKind.HUMAN)
            self.assertTrue(Path(reexported["archive_path"]).is_file())

    def test_conflict_policy_skip_and_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _src, exp_id, _run_id, archive_path = _seed_exportable_service(root)
            dst = ControlPlaneService(state_dir=root / "dst_state")
            first = dst.import_snapshot_archive(archive_path, actor=ActorKind.HUMAN, conflict_policy="skip")
            self.assertEqual(first["imported_experiment_count"], 1)

            second = dst.import_snapshot_archive(archive_path, actor=ActorKind.HUMAN, conflict_policy="skip")
            self.assertEqual(second["imported_experiment_count"], 0)
            self.assertEqual(second["skipped_experiment_count"], 1)
            self.assertEqual(second["imported_run_count"], 0)
            self.assertEqual(second["skipped_run_count"], 1)
            self.assertEqual(second["skipped_experiments"], [exp_id])

            with self.assertRaises(SnapshotImportConflictError):
                dst.import_snapshot_archive(archive_path, actor=ActorKind.HUMAN, conflict_policy="error")

    def test_security_and_integrity_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dst = ControlPlaneService(state_dir=root / "dst_state")

            # 1. Missing manifest.json
            no_manifest = _build_custom_tar(root / "no_manifest.tar.gz", [("README.txt", b"hi", None)])
            with self.assertRaises(SnapshotImportValidationError):
                dst.import_snapshot_archive(no_manifest)

            # 2. Wrong schema_version
            bad_schema = _build_custom_tar(
                root / "bad_schema.tar.gz",
                [("manifest.json", json.dumps({"schema_version": "other.v9", "files": []}).encode(), None)],
            )
            with self.assertRaises(SnapshotImportValidationError):
                dst.import_snapshot_archive(bad_schema)

            # 3. SHA-256 mismatch
            payload = b'{"experiment_id": "exp_1"}'
            manifest = {
                "schema_version": "inferbench.export.v1",
                "files": [
                    {
                        "path": "experiments/exp_1/experiment.json",
                        "size": len(payload),
                        "sha256": hashlib.sha256(b"different").hexdigest(),
                    }
                ],
            }
            bad_hash = _build_custom_tar(
                root / "bad_hash.tar.gz",
                [
                    ("manifest.json", json.dumps(manifest).encode(), None),
                    ("experiments/exp_1/experiment.json", payload, None),
                ],
            )
            with self.assertRaises(SnapshotImportValidationError):
                dst.import_snapshot_archive(bad_hash)

            # 4. Path traversal
            traversal = _build_custom_tar(root / "traversal.tar.gz", [("../evil.txt", b"x", None)])
            with self.assertRaises(SnapshotImportValidationError):
                dst.import_snapshot_archive(traversal)

            # 5. Symlink member
            symlink = _build_custom_tar(root / "symlink.tar.gz", [("experiments/link", b"", tarfile.SYMTYPE)])
            with self.assertRaises(SnapshotImportValidationError):
                dst.import_snapshot_archive(symlink)

    def test_http_route_import_snapshot_and_auth(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _src, exp_id, _run_id, archive_path = _seed_exportable_service(root)
            dst = ControlPlaneService(state_dir=root / "dst_state", cluster_token="test-secret-token")
            app = create_control_fastapi_app(dst)
            client = TestClient(app)
            raw = archive_path.read_bytes()
            headers = {
                "X-Cluster-Token": "test-secret-token",
                "X-Actor": "human",
                "Content-Type": "application/octet-stream",
            }

            # Missing auth -> 401
            unauth = client.post("/v1/exports/import?filename=snap.tar.gz", content=raw)
            self.assertEqual(unauth.status_code, 401)

            # Empty body -> 400
            empty = client.post("/v1/exports/import?filename=snap.tar.gz", headers=headers, content=b"")
            self.assertEqual(empty.status_code, 400)

            # Corrupted bytes -> 400
            bad = client.post("/v1/exports/import?filename=snap.tar.gz", headers=headers, content=b"not-a-tar-gz")
            self.assertEqual(bad.status_code, 400)

            # Valid import -> 200
            ok = client.post(
                f"/v1/exports/import?filename={archive_path.name}&conflict_policy=skip",
                headers=headers,
                content=raw,
            )
            self.assertEqual(ok.status_code, 200, ok.text)
            body = ok.json()
            self.assertEqual(body["imported_experiment_count"], 1)
            self.assertEqual(body["imported_experiments"], [exp_id])

            # Duplicate with conflict_policy=error -> 409
            dup = client.post(
                f"/v1/exports/import?filename={archive_path.name}&conflict_policy=error",
                headers=headers,
                content=raw,
            )
            self.assertEqual(dup.status_code, 409)

            # Verify experiment is immediately visible via GET /v1/experiments
            listed = client.get("/v1/experiments", headers={"X-Cluster-Token": "test-secret-token"})
            self.assertEqual(listed.status_code, 200)
            self.assertEqual([e["experiment_id"] for e in listed.json()], [exp_id])

    def test_cli_parser_and_client_import_snapshot(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "api",
                "import-snapshot",
                "--file",
                "/tmp/handback_v2_sample.tar.gz",
                "--conflict-policy",
                "error",
                "--filename",
                "sample.tar.gz",
            ]
        )
        self.assertEqual(args.api_action, "import-snapshot")
        self.assertEqual(args.file, "/tmp/handback_v2_sample.tar.gz")
        self.assertEqual(args.conflict_policy, "error")
        self.assertEqual(args.filename, "sample.tar.gz")

        client = ControlPlaneHttpClient(base_url=_LOCAL_URL, cluster_token="tok")
        with patch.object(client, "upload_file_stream", return_value={"imported_experiment_count": 1}) as mocked:
            res = client.import_snapshot("/tmp/handback_v2_sample.tar.gz", conflict_policy="error", filename="sample.tar.gz")
            self.assertEqual(res["imported_experiment_count"], 1)
            mocked.assert_called_once()
            path_arg = mocked.call_args[0][0]
            self.assertTrue(path_arg.startswith("/v1/exports/import?"))
            self.assertIn("conflict_policy=error", path_arg)
            self.assertIn("filename=sample.tar.gz", path_arg)

    def test_origin_tagging_filtering_and_confirm_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _src, remote_exp_id, _run_id, archive_path = _seed_exportable_service(root)

            dst = ControlPlaneService(state_dir=root / "dst_state", cluster_token="tok-origin")
            dst.register_node(
                {
                    "node_id": "node-local",
                    "hostname": "local.box",
                    "host_ip": "192.0.2.30",
                    "agent_port": 8810,
                    "vendor": "hygon",
                    "card_count": 4,
                }
            )
            local_planned = dst.plan_experiment(
                {
                    "name": "本机新建实验",
                    "stages": [
                        {
                            "stage_name": "smoke_local",
                            "node_id": "node-local",
                            "profile": "smoke",
                            "model": "DeepSeek-V4-Flash",
                            "concurrency": 2,
                            "num_requests": 4,
                            "target_urls": [_TARGET_URL],
                        }
                    ],
                },
                actor=ActorKind.HUMAN,
            )
            local_exp_id = local_planned["experiment"]["experiment_id"]
            self.assertEqual(local_planned["experiment"]["origin"], "local")

            app = create_control_fastapi_app(dst)
            client = TestClient(app)
            hdrs = {"X-Cluster-Token": "tok-origin", "X-Actor": "human"}

            imp = client.post(
                "/v1/exports/import?filename=remote_completed.tar.gz&conflict_policy=skip",
                headers={**hdrs, "Content-Type": "application/octet-stream"},
                content=archive_path.read_bytes(),
            )
            self.assertEqual(imp.status_code, 200, imp.text)

            all_exps = client.get("/v1/experiments", headers=hdrs).json()
            local_exps = client.get("/v1/experiments?origin=local", headers=hdrs).json()
            imported_exps = client.get("/v1/experiments?origin=imported", headers=hdrs).json()
            self.assertEqual(len(all_exps), 2)
            self.assertEqual([e["experiment_id"] for e in local_exps], [local_exp_id])
            self.assertEqual([e["experiment_id"] for e in imported_exps], [remote_exp_id])
            self.assertEqual(imported_exps[0]["origin"], "imported")
            self.assertEqual(imported_exps[0]["import_meta"]["source_filename"], "remote_completed.tar.gz")
            self.assertTrue(imported_exps[0]["import_meta"]["import_id"])
            self.assertTrue(imported_exps[0]["import_meta"]["imported_at"])

            # Craft a valid archive containing an imported DRAFT experiment to verify confirm guard.
            draft_exp_id = "exp_imported_draft_01"
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            draft_exp_bytes = json.dumps(
                {
                    "experiment": {
                        "experiment_id": draft_exp_id,
                        "name": "外部导入草稿",
                        "description": "",
                        "status": "DRAFT",
                        "resource_version": 1,
                        "created_by": "human",
                        "created_at": now,
                    },
                    "plan": {
                        "plan_id": "plan_imported_draft_01",
                        "experiment_id": draft_exp_id,
                        "plan_version": 1,
                        "stages": [
                            {
                                "seq_no": 1,
                                "stage_name": "smoke_c2",
                                "node_id": "node-alpha",
                                "profile": "smoke",
                                "model": "DeepSeek-V4-Flash",
                                "concurrency": 2,
                                "num_requests": 4,
                                "target_urls": [_TARGET_URL],
                            }
                        ],
                        "created_at": now,
                    },
                }
            ).encode("utf-8")
            draft_manifest = {
                "schema_version": "inferbench.export.v1",
                "export_id": "exp_draft_bundle_01",
                "generated_at": now,
                "files": [
                    {
                        "path": f"experiments/{draft_exp_id}/experiment.json",
                        "size": len(draft_exp_bytes),
                        "sha256": hashlib.sha256(draft_exp_bytes).hexdigest(),
                    },
                ],
            }
            draft_tar = _build_custom_tar(
                root / "remote_draft.tar.gz",
                [
                    ("manifest.json", json.dumps(draft_manifest).encode("utf-8"), None),
                    (f"experiments/{draft_exp_id}/experiment.json", draft_exp_bytes, None),
                ],
            )
            imp_draft = client.post(
                "/v1/exports/import?filename=remote_draft.tar.gz&conflict_policy=skip",
                headers={**hdrs, "Content-Type": "application/octet-stream"},
                content=draft_tar.read_bytes(),
            )
            self.assertEqual(imp_draft.status_code, 200, imp_draft.text)
            self.assertEqual(dst.repo.list_plan_targets(experiment_id=draft_exp_id), [])
            confirm_resp = client.post(
                f"/v1/experiments/{draft_exp_id}/confirm",
                headers={**hdrs, "If-Match": "1", "Idempotency-Key": "idem-block-1"},
            )
            self.assertEqual(confirm_resp.status_code, 400)
            self.assertIn("imported", confirm_resp.text.lower())

    def test_environment_snapshot_export_fallback_redaction_and_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, exp_id, run_id, _orig_archive = _seed_exportable_service(root)
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            src.repo.upsert_node_topology(
                "node-alpha",
                schema_version="inferbench.topology.v1",
                revision_no=1,
                fingerprint="fp_alpha_001",
                collected_at=now,
                received_at=now,
                snapshot={
                    "schema_version": "inferbench.topology.v1",
                    "node_id": "node-alpha",
                    "vendor": "nvidia",
                    "collected_at": now,
                    "hardware": {"card_count": 8, "chip_model": "H100-SXM5-80GB"},
                    "services": [
                        {
                            "instance_id": "inst_sglang_1",
                            "engine": "sglang",
                            "models": ["DeepSeek-V4-Flash"],
                            "bind_host": "192.0.2.10",
                            "listen_ports": [8000],
                            "role": "standalone",
                            "parallelism": {"tp": 8, "dp": 1, "pp": 1},
                            "key_flags": {"tp-size": "8", "mem-fraction-static": "0.88"},
                            "runtime_config": {"quantization": "fp8", "max_running_requests": 256},
                            "ext": {
                                "launch_cmdline": [
                                    "python",
                                    "-m",
                                    "sglang.launch_server",
                                    "--tp",
                                    "8",
                                    "--api-key=sk-secret99999999999999",
                                ],
                                "safe_env": {
                                    "SGLANG_ALLOW_OVERWRITE_LONGER_CONTEXT_LEN": "1",
                                    "CUDA_VISIBLE_DEVICES": "0,1,2,3,4,5,6,7",
                                    "OPENAI_API_KEY": "sk-should-be-dropped-123456",
                                },
                            },
                        }
                    ],
                    "containers": [{"name": "sglang-v4", "image": "lmsysorg/sglang:v0.4.6"}],
                },
                summary={"service_count": 1},
            )
            src.service_repo.upsert_service(
                InferenceService(
                    service_id="svc_alpha_v4",
                    display_name="Alpha DeepSeek V4",
                    source=ServiceSource.DISCOVERED,
                    target_kind=TargetKind.DIRECT,
                    entry_urls=(_TARGET_URL,),
                    models=("DeepSeek-V4-Flash",),
                    members=(ServiceMember(node_id="node-alpha", instance_id="inst_sglang_1"),),
                )
            )

            exported = src.create_export({"experiment_ids": [exp_id]}, actor=ActorKind.HUMAN)
            archive_path = Path(exported["archive_path"])

            dst = ControlPlaneService(state_dir=root / "dst_state", cluster_token="tok-env")
            app = create_control_fastapi_app(dst)
            client = TestClient(app)
            hdrs = {"X-Cluster-Token": "tok-env", "X-Actor": "human"}

            imp = client.post(
                f"/v1/exports/import?filename={archive_path.name}",
                headers={**hdrs, "Content-Type": "application/octet-stream"},
                content=archive_path.read_bytes(),
            )
            self.assertEqual(imp.status_code, 200, imp.text)

            # Local control-plane topology/nodes/services must remain untouched (0 pollution).
            self.assertEqual(dst.list_nodes(), [])
            self.assertEqual(dst.service_repo.list_services(), [])
            self.assertIsNone(dst.repo.get_node_topology("node-alpha"))

            detail = client.get(f"/v1/experiments/{exp_id}", headers=hdrs).json()
            env_snap = detail.get("environment_snapshot")
            self.assertIsNotNone(env_snap)
            self.assertEqual(env_snap["schema_version"], "inferbench.env_snapshot.v1")
            self.assertEqual(env_snap["capture_timing"], "at_export")
            self.assertEqual(len(env_snap["nodes"]), 1)
            self.assertEqual(env_snap["nodes"][0]["node_id"], "node-alpha")
            self.assertEqual(len(env_snap["services"]), 1)
            self.assertEqual(env_snap["services"][0]["service_id"], "svc_alpha_v4")
            self.assertEqual(len(env_snap["service_instances"]), 1)
            svc_inst = env_snap["service_instances"][0]
            self.assertEqual(svc_inst["engine"], "sglang")
            self.assertEqual(svc_inst["parallelism"]["tp"], 8)
            joined_cmd = " ".join(svc_inst["launch_cmdline"])
            self.assertIn("***REDACTED***", joined_cmd)
            self.assertNotIn("sk-secret99999999999999", joined_cmd)
            self.assertNotIn("OPENAI_API_KEY", svc_inst["safe_env"])
            self.assertEqual(svc_inst["safe_env"]["CUDA_VISIBLE_DEVICES"], "0,1,2,3,4,5,6,7")

            run_env = client.get(f"/v1/runs/{run_id}/environment", headers=hdrs)
            self.assertEqual(run_env.status_code, 200)
            self.assertEqual(run_env.json()["environment_snapshot"]["capture_timing"], "at_export")

    def test_environment_snapshot_at_run_start_preserved_on_export(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src, exp_id, run_id, _orig_archive = _seed_exportable_service(root)
            run_dir = Path(src.repo.get_run(run_id).artifact_dir)
            src.artifacts.write_json(
                run_dir,
                "environment_snapshot.json",
                {
                    "schema_version": "inferbench.env_snapshot.v1",
                    "capture_timing": "at_run_start",
                    "captured_at": "2026-12-25T00:00:00+00:00",
                    "nodes": [{"node_id": "node-alpha", "vendor": "nvidia", "card_count": 8}],
                    "services": [],
                },
            )
            exported = src.create_export({"experiment_ids": [exp_id]}, actor=ActorKind.HUMAN)
            dst = ControlPlaneService(state_dir=root / "dst_state")
            dst.import_snapshot_archive(Path(exported["archive_path"]), actor=ActorKind.HUMAN)
            detail = dst.get_experiment(exp_id)
            self.assertEqual(detail["environment_snapshot"]["capture_timing"], "at_run_start")

    def test_backwards_compat_bundle_without_environment_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _src, exp_id, run_id, archive_path = _seed_exportable_service(root)
            legacy_tar = root / "legacy_no_env.tar.gz"
            entries: list[tuple[str, bytes, int | None]] = []
            manifest_files: list[dict[str, object]] = []
            with tarfile.open(archive_path, "r:gz") as tf:
                for member in tf.getmembers():
                    if not member.isfile() or member.name == "manifest.json":
                        continue
                    if member.name.endswith("environment_snapshot.json"):
                        continue
                    data = tf.extractfile(member).read()
                    entries.append((member.name, data, None))
                    manifest_files.append(
                        {
                            "path": member.name,
                            "size": len(data),
                            "sha256": hashlib.sha256(data).hexdigest(),
                        }
                    )
            manifest = {
                "schema_version": "inferbench.export.v1",
                "export_id": "exp_legacy_001",
                "generated_at": "2026-12-20T00:00:00+00:00",
                "files": manifest_files,
            }
            entries.insert(0, ("manifest.json", json.dumps(manifest).encode("utf-8"), None))
            _build_custom_tar(legacy_tar, entries)

            dst = ControlPlaneService(state_dir=root / "dst_state", cluster_token="tok-leg")
            app = create_control_fastapi_app(dst)
            client = TestClient(app)
            hdrs = {"X-Cluster-Token": "tok-leg", "X-Actor": "human"}

            imp = client.post(
                "/v1/exports/import?filename=legacy.tar.gz",
                headers={**hdrs, "Content-Type": "application/octet-stream"},
                content=legacy_tar.read_bytes(),
            )
            self.assertEqual(imp.status_code, 200, imp.text)
            detail = client.get(f"/v1/experiments/{exp_id}", headers=hdrs).json()
            self.assertEqual(detail["experiment"]["origin"], "imported")
            self.assertIsNone(detail["environment_snapshot"])
            env_resp = client.get(f"/v1/runs/{run_id}/environment", headers=hdrs)
            self.assertEqual(env_resp.status_code, 200)
            self.assertIsNone(env_resp.json()["environment_snapshot"])
            missing_resp = client.get("/v1/runs/run_does_not_exist/environment", headers=hdrs)
            self.assertEqual(missing_resp.status_code, 404)

    def test_pr_review_hardening_regressions(self) -> None:
        from urllib.parse import quote

        from inferbench.adapters.collectors.device_attribution import filter_safe_env
        from inferbench.domain.env_snapshot import redact_cmdline

        # 1. Two-token CLI secret flags & non-standard secret env suffixes
        redacted = redact_cmdline(
            [
                "python",
                "-m",
                "vllm.entrypoints.openai.api_server",
                "--tp",
                "8",
                "--api-key",
                "my-custom-internal-token-999",
                "--cluster-token=inline-cluster-secret",
            ]
        )
        self.assertEqual(redacted[5], "--api-key")
        self.assertEqual(redacted[6], "***REDACTED***")
        self.assertEqual(redacted[7], "--cluster-token=***REDACTED***")
        self.assertNotIn("my-custom-internal-token-999", " ".join(redacted))

        safe_env = filter_safe_env(
            {
                "VLLM_USE_V1": "1",
                "VLLM_DB_DSN": "postgres://user:pw@host/db",
                "SGLANG_CERT_PATH": "/etc/ssl/private.pem",
                "RAY_ADMIN_PWD": "s3cr3t",
                "CUDA_VISIBLE_DEVICES": "0,1",
            }
        )
        self.assertEqual(safe_env, {"VLLM_USE_V1": "1", "CUDA_VISIBLE_DEVICES": "0,1"})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _src, exp_id, _run_id, archive_path = _seed_exportable_service(root)
            dst = ControlPlaneService(state_dir=root / "dst_state", cluster_token="tok-hard")
            app = create_control_fastapi_app(dst)
            client = TestClient(app)
            hdrs = {
                "X-Cluster-Token": "tok-hard",
                "X-Actor": "human",
                "Content-Type": "application/octet-stream",
            }

            # 2. Chinese/non-ASCII filename query param succeeds cleanly
            cn_name = "集群快照_回归.tar.gz"
            cn_resp = client.post(
                f"/v1/exports/import?conflict_policy=skip&filename={quote(cn_name)}",
                headers=hdrs,
                content=archive_path.read_bytes(),
            )
            self.assertEqual(cn_resp.status_code, 200, cn_resp.text)
            self.assertEqual(cn_resp.json()["filename"], cn_name)
            detail = client.get(f"/v1/experiments/{exp_id}", headers={"X-Cluster-Token": "tok-hard"}).json()
            self.assertEqual(detail["experiment"]["import_meta"]["source_filename"], cn_name)

            # 3. Empty sha256 in manifest.json must be rejected (400)
            payload = b'{"experiment": {"experiment_id": "exp_empty_sha"}}'
            empty_sha_manifest = {
                "schema_version": "inferbench.export.v1",
                "files": [{"path": "experiments/exp_empty_sha/experiment.json", "size": len(payload), "sha256": ""}],
            }
            empty_sha_tar = _build_custom_tar(
                root / "empty_sha.tar.gz",
                [
                    ("manifest.json", json.dumps(empty_sha_manifest).encode("utf-8"), None),
                    ("experiments/exp_empty_sha/experiment.json", payload, None),
                ],
            )
            r_empty_sha = client.post("/v1/exports/import?filename=empty_sha.tar.gz", headers=hdrs, content=empty_sha_tar.read_bytes())
            self.assertEqual(r_empty_sha.status_code, 400)

            # 4. Malformed non-scalar numeric field returns 400 (not 500)
            bad_num_exp = json.dumps(
                {"experiment": {"experiment_id": "exp_bad_num", "resource_version": ["not-an-int"]}}
            ).encode("utf-8")
            bad_num_manifest = {
                "schema_version": "inferbench.export.v1",
                "files": [
                    {
                        "path": "experiments/exp_bad_num/experiment.json",
                        "size": len(bad_num_exp),
                        "sha256": hashlib.sha256(bad_num_exp).hexdigest(),
                    }
                ],
            }
            bad_num_tar = _build_custom_tar(
                root / "bad_num.tar.gz",
                [
                    ("manifest.json", json.dumps(bad_num_manifest).encode("utf-8"), None),
                    ("experiments/exp_bad_num/experiment.json", bad_num_exp, None),
                ],
            )
            r_bad_num = client.post("/v1/exports/import?filename=bad_num.tar.gz", headers=hdrs, content=bad_num_tar.read_bytes())
            self.assertEqual(r_bad_num.status_code, 400)

            # 5. Hardlink member rejected
            hardlink_tar = _build_custom_tar(
                root / "hardlink.tar.gz",
                [("experiments/hardlink", b"", tarfile.LNKTYPE)],
            )
            with self.assertRaises(SnapshotImportValidationError):
                dst.import_snapshot_archive(hardlink_tar)

            # 6. DRAFT experiment with a run referencing a different plan_id leaves zero plan_targets
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            draft_id = "exp_draft_multiplan"
            draft_exp_bytes = json.dumps(
                {
                    "experiment": {
                        "experiment_id": draft_id,
                        "name": "外部多版本草稿",
                        "status": "DRAFT",
                        "resource_version": 1,
                        "created_by": "human",
                        "created_at": now,
                    },
                    "plan": {
                        "plan_id": "plan_v1_draft",
                        "experiment_id": draft_id,
                        "plan_version": 1,
                        "stages": [
                            {
                                "seq_no": 1,
                                "stage_name": "s1",
                                "node_id": "node-alpha",
                                "profile": "smoke",
                                "model": "DeepSeek-V4-Flash",
                                "concurrency": 1,
                                "num_requests": 2,
                                "target_urls": [_TARGET_URL],
                            }
                        ],
                        "created_at": now,
                    },
                }
            ).encode("utf-8")
            draft_run_bytes = json.dumps(
                {
                    "run": {
                        "run_id": "run_draft_v2",
                        "experiment_id": draft_id,
                        "plan_id": "plan_v2_draft",
                        "idempotency_key": "idem_draft_v2",
                        "status": "COMPLETED",
                        "started_at": now,
                        "ended_at": now,
                    },
                    "stages": [],
                }
            ).encode("utf-8")
            draft_manifest = {
                "schema_version": "inferbench.export.v1",
                "export_id": "exp_draft_mp",
                "generated_at": now,
                "files": [
                    {
                        "path": f"experiments/{draft_id}/experiment.json",
                        "size": len(draft_exp_bytes),
                        "sha256": hashlib.sha256(draft_exp_bytes).hexdigest(),
                    },
                    {
                        "path": f"experiments/{draft_id}/runs/run_draft_v2/run.json",
                        "size": len(draft_run_bytes),
                        "sha256": hashlib.sha256(draft_run_bytes).hexdigest(),
                    },
                ],
            }
            draft_mp_tar = _build_custom_tar(
                root / "draft_mp.tar.gz",
                [
                    ("manifest.json", json.dumps(draft_manifest).encode("utf-8"), None),
                    (f"experiments/{draft_id}/experiment.json", draft_exp_bytes, None),
                    (f"experiments/{draft_id}/runs/run_draft_v2/run.json", draft_run_bytes, None),
                ],
            )
            res_mp = dst.import_snapshot_archive(draft_mp_tar, actor=ActorKind.HUMAN)
            self.assertEqual(res_mp["imported_run_count"], 1)
            self.assertEqual(dst.repo.list_plan_targets(experiment_id=draft_id), [])


if __name__ == "__main__":
    unittest.main()
