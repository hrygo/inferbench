"""Wave 6 hardening tests: ControlPlaneService APIs, S0 auditor, CLI compare & ulimit helper."""

from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from inferbench.adapters.analysis.s0_auditor import S0Auditor
from inferbench.adapters.loadgen.httpx_engine import check_open_file_limit
from inferbench.adapters.loadgen.router import LoadGenRouter
from inferbench.domain import ActorKind, LoadGenEngine, LoadMode, NormalizedBenchResult, StageSpec
from inferbench.interfaces.cli.main import main as cli_main
from inferbench.interfaces.control_api import ControlPlaneService
from inferbench.ports.loadgen import LoadGenExecutionResult
from tests.inferbench.test_application_usecases import _FakeTransport


class _QuickLoadGen:
    engine_name = LoadGenEngine.HTTPX

    def supports(self, profile: str) -> bool:
        return True

    def run(self, spec: StageSpec, *, work_dir: Path, job_id: str = "", progress_cb: object = None) -> LoadGenExecutionResult:
        return LoadGenExecutionResult(
            normalized=NormalizedBenchResult(
                engine=LoadGenEngine.HTTPX,
                profile=spec.profile,
                load_mode=LoadMode.REMOTE,
                model=spec.model,
                concurrency=spec.concurrency,
                total_requests=spec.num_requests,
                ok_count=spec.num_requests,
                error_count=0,
                wall_sec=1.0,
                ttft_p95_ms=1000.0,
                tpot_p95_ms=20.0,
                agg_output_tps=500.0,
                hbm_peak_pct=70.0,
                retracted_delta=0,
            )
        )

    def stop(self, job_id: str) -> bool:
        return True


class TestWave6Hardening(unittest.TestCase):
    def test_control_service_bootstrap_run_abort_and_async_export(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            svc = ControlPlaneService(
                state_dir=Path(td),
                cluster_token="tok_w6",
                transport=_FakeTransport(),
                loadgen_router=LoadGenRouter({LoadGenEngine.HTTPX: _QuickLoadGen()}),
            )
            try:
                svc.register_node({"node_id": "node-4", "host_ip": "203.0.113.234", "vendor": "hygon"})
                boot = svc.build_bootstrap_command({"control_url": "203.0.113.230:8800", "kit_tar": "kit.tar.gz"})
                self.assertIn("bootstrap-agent.sh", boot["command"])

                p1 = svc.plan_experiment(
                    {"name": "Abort Me", "stages": [{"stage_name": "s1", "node_id": "node-4", "profile": "ab"}]},
                    actor=ActorKind.DSH_AGENT,
                )
                aborted = svc.abort_experiment(p1["experiment"]["experiment_id"], actor=ActorKind.HUMAN)
                self.assertEqual(aborted["status"], "ABORTED")

                p2 = svc.plan_experiment(
                    {"name": "Run & Export", "stages": [{"stage_name": "s1", "node_id": "node-4", "profile": "ab"}]},
                    actor=ActorKind.HUMAN,
                )
                job = svc.confirm_experiment_async(
                    p2["experiment"]["experiment_id"], expected_version=1, idempotency_key="idem_w6_1"
                )
                waited = svc.wait_job(job["job_id"], max_wait_sec=10.0)
                self.assertEqual(waited["status"], "completed")
                run_id = waited["run"]["run_id"]
                run_detail = svc.get_run(run_id)
                self.assertEqual(run_detail["run"]["run_id"], run_id)

                exp_job = svc.create_mirror_export_async(
                    {"mode": "experiments", "experiment_ids": [p2["experiment"]["experiment_id"]]}
                )
                self.assertIn("export_id", exp_job)
                import time

                for _ in range(50):
                    cur = svc.get_export(exp_job["export_id"])
                    if cur["status"] in ("completed", "failed"):
                        break
                    time.sleep(0.05)
                self.assertEqual(cur["status"], "completed")
                self.assertTrue(Path(cur["archive_path"]).is_file())
            finally:
                svc.shutdown()

    def test_s0_auditor_iommu_kv_dspark_and_template(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / "node-4_raw.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tar:
                samples = {
                    "node-4_raw/cmdline.txt": "BOOT_IMAGE=/vmlinuz ro quiet\n",
                    "node-4_raw/metrics.txt": "kv_bytes_per_token=4096\n--speculative-eagle-topk 5\n",
                }
                for name, body in samples.items():
                    data = body.encode("utf-8")
                    info = tarfile.TarInfo(name=name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))

            auditor = S0Auditor()
            audit = auditor.audit_preflight_tar(tar_path)
            self.assertEqual(audit["kv_bytes_per_token"], 4096.0)
            self.assertEqual(audit["status"], "PASS")
            self.assertEqual(len(audit["warnings"]), 2)
            md = auditor.render_markdown(audit)
            self.assertIn("4096.0", md)

    def test_s0_auditor_detects_kernel_oom_and_kfd_events(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / "node-sim_raw.tar.gz"
            kerr = (
                "[Tue Dec 30 10:15:22 2026] Memory cgroup out of memory: Killed process 8812 (python3)\n"
                "[Tue Dec 30 10:15:23 2026] kfd kfd: amdgpu: Process 8812 evicted queues\n"
                "[Tue Dec 30 10:15:24 2026] hycu 0000:c1:00.0: GPU reset begin\n"
                "\n--- STDERR ---\n"
                "dmesg: ignored kfd stderr noise\n"
            )
            with tarfile.open(tar_path, "w:gz") as tar:
                for name, body in {
                    "node-sim_raw/cmdline.txt": "BOOT_IMAGE=/vmlinuz iommu=pt\n",
                    "node-sim_raw/kernel_hw_errors.txt": kerr,
                }.items():
                    data = body.encode("utf-8")
                    info = tarfile.TarInfo(name=name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))

            auditor = S0Auditor()
            audit = auditor.audit_preflight_tar(tar_path)
            self.assertEqual(audit["status"], "PASS")
            ke = audit["kernel_events"]
            self.assertEqual(ke["oom_count"], 1)
            self.assertEqual(ke["kfd_driver_count"], 2)
            self.assertEqual(len(ke["oom_samples"]), 1)
            self.assertEqual(len(ke["kfd_samples"]), 2)
            self.assertTrue(any("Kernel OOM/Killed process" in w for w in audit["warnings"]))
            self.assertTrue(any("Hygon/KFD driver events" in w for w in audit["warnings"]))
            md = auditor.render_markdown(audit)
            self.assertIn("内核 OOM / KFD 日志摘录", md)
            self.assertIn("Memory cgroup out of memory", md)
            self.assertIn("evicted queues", md)

    def test_cli_compare_and_ulimit_check(self) -> None:
        limit_info = check_open_file_limit(65535)
        self.assertIn("soft", limit_info)
        with tempfile.TemporaryDirectory() as td:
            base = Path(td) / "base.json"
            cand = Path(td) / "cand.json"
            base.write_text(
                json.dumps(
                    {
                        "concurrency": 10,
                        "total_requests": 10,
                        "ok_count": 10,
                        "error_count": 0,
                        "ttft_p95_ms": 10000.0,
                        "tpot_p95_ms": 30.0,
                        "hbm_peak_pct": 80.0,
                        "retracted_delta": 0,
                    }
                ),
                encoding="utf-8",
            )
            cand.write_text(
                json.dumps(
                    {
                        "concurrency": 10,
                        "total_requests": 10,
                        "ok_count": 10,
                        "error_count": 0,
                        "ttft_p95_ms": 7000.0,
                        "tpot_p95_ms": 32.0,
                        "hbm_peak_pct": 85.0,
                        "retracted_delta": 0,
                    }
                ),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["compare", "--baseline", str(base), "--candidate", str(cand)])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(buf.getvalue())["verdict"], "PASS")


if __name__ == "__main__":
    unittest.main()
