"""Bundled external toolchain, capability probes, fail-closed planning and cancellation."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Mapping, Sequence
from unittest import mock

from inferbench.adapters.collectors import AscendCollector, HygonCollector
from inferbench.adapters.loadgen import build_default_loadgen_router
from inferbench.adapters.loadgen.external.native_addon import (
    VERIFIED_VLLM_ADDON_MATRIX,
    build_native_addon_manifest_file,
)
from inferbench.adapters.loadgen.external.toolchain import (
    EXTERNAL_TOOL_SPECS,
    ExternalToolchain,
    bundled_tool_problem,
)
from inferbench.adapters.runner import SubprocessCommandRunner
from inferbench.adapters.storage import SqliteExperimentRepo
from inferbench.application.fleet import FleetService
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.domain import (
    Arch,
    LoadGenEngine,
    LoadMode,
    NodeCapabilities,
    StageSpec,
    Vendor,
)
from inferbench.interfaces.control_api.service import ControlPlaneService
from inferbench.ports.runner import CommandResult


class _FakeRunner:
    def __init__(self, responses: dict[tuple[str, ...], CommandResult]) -> None:
        self._responses = responses

    def run(
        self,
        argv: Sequence[str],
        *,
        timeout_sec: float = 5.0,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        max_output_bytes: int = 1_048_576,
    ) -> CommandResult:
        key = tuple(argv)
        return self._responses.get(
            key,
            CommandResult(argv=key, returncode=127, stdout="", stderr="not found"),
        )


def _write_metadata(tool_dir: Path, distribution: str, version: str) -> None:
    meta = tool_dir / f"{distribution}-{version}.dist-info" / "METADATA"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(f"Metadata-Version: 2.1\nName: {distribution}\nVersion: {version}\n", encoding="utf-8")


def _write_script(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# -*- coding: utf-8 -*-\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _write_spec_metadata(tool_dir: Path, engine: LoadGenEngine) -> None:
    spec = EXTERNAL_TOOL_SPECS[engine]
    _write_metadata(tool_dir, spec.distribution, spec.version)
    for requirement in spec.bundle_requirements:
        dependency = requirement.split("==", 1)[0].split(">=", 1)[0].strip()
        _write_metadata(tool_dir, dependency, "1.0.0")


def _build_bundled_toolchain(root: Path) -> ExternalToolchain:
    runtime_python = root / "_runtime" / "bin" / "python3"
    runtime_python.parent.mkdir(parents=True, exist_ok=True)
    runtime_python.symlink_to(sys.executable)

    evalscope = root / "evalscope"
    _write_spec_metadata(evalscope, LoadGenEngine.EVALSCOPE)
    (evalscope / "evalscope" / "perf").mkdir(parents=True, exist_ok=True)
    (evalscope / "evalscope" / "__init__.py").write_text(
        "raise RuntimeError('portable launcher imported evalscope.__init__')\n",
        encoding="utf-8",
    )
    (evalscope / "evalscope" / "perf" / "__init__.py").write_text("", encoding="utf-8")
    (evalscope / "evalscope" / "perf" / "main.py").write_text(
        """
import json
import sys
from pathlib import Path

args = sys.argv[1:]
if "--help" in args:
    print("evalscope perf 1.16.0")
    raise SystemExit(0)
if "--outputs-dir" in args:
    out = Path(args[args.index("--outputs-dir") + 1]) / "inferbench" / "parallel_2_number_4"
    out.mkdir(parents=True, exist_ok=True)
    (out / "benchmark_summary.json").write_text(json.dumps({
        "Test Duration (s)": 12.5,
        "Total Requests": 4,
        "Success Requests": 4,
        "Failed Requests": 0,
        "Output Throughput (tok/s)": 512.5,
        "KV Cache Hit Rate (%)": 91.0,
    }), encoding="utf-8")
    (out / "benchmark_percentile.json").write_text(json.dumps([
        {"Percentiles": "50%", "TTFT (ms)": 200.0, "TPOT (ms)": 25.0, "ITL (ms)": 20.0, "Latency (s)": 1.0},
        {"Percentiles": "95%", "TTFT (ms)": 900.0, "TPOT (ms)": 40.0, "ITL (ms)": 35.0, "Latency (s)": 2.5},
        {"Percentiles": "99%", "TTFT (ms)": 1100.0, "TPOT (ms)": 45.0, "ITL (ms)": 40.0, "Latency (s)": 3.0},
    ]), encoding="utf-8")
    raise SystemExit(0)
raise SystemExit(2)
""",
        encoding="utf-8",
    )

    sglang = root / "sglang_bench"
    _write_spec_metadata(sglang, LoadGenEngine.SGLANG_BENCH)
    (sglang / "sglang" / "benchmark").mkdir(parents=True, exist_ok=True)
    (sglang / "sglang" / "srt" / "utils").mkdir(parents=True, exist_ok=True)
    (sglang / "sglang" / "benchmark" / "datasets").mkdir(parents=True, exist_ok=True)
    (sglang / "sglang" / "__init__.py").write_text(
        "raise RuntimeError('portable launcher imported sglang.__init__')\n",
        encoding="utf-8",
    )
    (sglang / "sglang" / "srt" / "utils" / "__init__.py").write_text(
        "raise RuntimeError('portable launcher imported sglang.srt.utils.__init__')\n",
        encoding="utf-8",
    )
    (sglang / "sglang" / "benchmark" / "datasets" / "__init__.py").write_text(
        "raise RuntimeError('portable launcher imported datasets.__init__')\n",
        encoding="utf-8",
    )
    (sglang / "sglang" / "benchmark" / "datasets" / "common.py").write_text(
        "class DatasetRow:\n    pass\n",
        encoding="utf-8",
    )
    (sglang / "sglang" / "benchmark" / "datasets" / "random.py").write_text(
        "class RandomDataset:\n"
        "    @classmethod\n"
        "    def from_args(cls, args):\n"
        "        return cls()\n"
        "    def load(self, tokenizer, model_id=None):\n"
        "        return []\n",
        encoding="utf-8",
    )
    (sglang / "sglang" / "benchmark" / "__init__.py").write_text("", encoding="utf-8")
    (sglang / "sglang" / "benchmark" / "server_traffic.py").write_text(
        """
import json
import sys
from pathlib import Path

if "--help" in sys.argv:
    print("sglang 1.0.1")
    raise SystemExit(0)
out = Path(sys.argv[sys.argv.index("--output-file") + 1])
out.parent.mkdir(parents=True, exist_ok=True)
out.write_text(json.dumps({
    "num_prompts": 4,
    "completed": 4,
    "duration": 7.5,
    "median_ttft_ms": 210.0,
    "p95_ttft_ms": 910.0,
    "p95_tpot_ms": 39.0,
    "output_throughput": 500.0,
}) + "\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )

    vllm = root / "vllm_bench"
    _write_spec_metadata(vllm, LoadGenEngine.VLLM_BENCH)
    build_native_addon_manifest_file(VERIFIED_VLLM_ADDON_MATRIX[0], vllm)
    _write_script(
        vllm / "bin" / "vllm",
        """
import json
import sys
from pathlib import Path

args = sys.argv[1:]
if args[:2] == ["bench", "--help"]:
    print("vllm bench 0.35.0")
    raise SystemExit(0)
if args[:2] != ["bench", "serve"]:
    raise SystemExit(2)
result_dir = Path(args[args.index("--result-dir") + 1])
filename = args[args.index("--result-filename") + 1]
result_dir.mkdir(parents=True, exist_ok=True)
(result_dir / filename).write_text(json.dumps({
    "num_prompts": 4,
    "completed": 4,
    "duration": 8.0,
    "median_ttft_ms": 220.0,
    "p95_ttft_ms": 920.0,
    "p95_tpot_ms": 38.0,
    "output_throughput": 480.0,
}), encoding="utf-8")
""",
    )
    return ExternalToolchain(root=root)


class TestBundledExternalToolchain(unittest.TestCase):
    def test_default_root_finds_toolchains_next_to_release_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            release = Path(td) / "releases" / "20261222_000000"
            toolchains = release / "toolchains"
            toolchains.mkdir(parents=True)
            (release / "pyproject.toml").write_text("[project]\nname = \"inferbench\"\n", encoding="utf-8")
            fake_module = release / "inferbench" / "adapters" / "loadgen" / "external" / "toolchain.py"
            fake_module.parent.mkdir(parents=True)
            with (
                mock.patch.dict(
                    os.environ,
                    {"INFERBENCH_TOOLCHAIN_ROOT": "", "INFERBENCH_TOOLCHAIN_PYTHON": ""},
                    clear=False,
                ),
                mock.patch(
                    "inferbench.adapters.loadgen.external.toolchain.__file__",
                    str(fake_module),
                ),
            ):
                chain = ExternalToolchain()
            self.assertEqual(chain.root, toolchains.resolve())

    def test_bundled_tools_are_discovered_and_executed_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "toolchains"
            chain = _build_bundled_toolchain(root)
            runner = SubprocessCommandRunner()

            with mock.patch(
                "inferbench.adapters.loadgen.external.native_addon.probe_native_addon_compatibility",
                return_value={"compatible": True, "status": "ok", "failed_checks": [], "checks": [], "remediation": ""},
            ):
                detected = chain.detect(runner)
            self.assertTrue(all(item.available for item in detected.values()))
            for engine, item in detected.items():
                self.assertEqual(item.source, "bundled")
                self.assertEqual(item.version, EXTERNAL_TOOL_SPECS[engine].version)
                self.assertTrue(item.version_matches_pin)
                self.assertEqual(item.bundle_kind, EXTERNAL_TOOL_SPECS[engine].bundle_kind)

            router = build_default_loadgen_router(runner, toolchain=chain)
            specs = (
                (LoadGenEngine.EVALSCOPE, "sla_autotune"),
                (LoadGenEngine.SGLANG_BENCH, "throughput_sweep"),
                (LoadGenEngine.VLLM_BENCH, "throughput_sweep"),
            )
            for idx, (engine, profile) in enumerate(specs):
                spec = StageSpec(
                    seq_no=idx + 1,
                    stage_name=f"bundled-{engine.value}",
                    node_id="node-4",
                    profile=profile,
                    load_mode=LoadMode.REMOTE,
                    engine=engine,
                    target_urls=("http://127.0.0.1:30000/v1/chat/completions",),
                    concurrency=2,
                    num_requests=4,
                    extra_params=(
                        {"allow_tokenizer_download": True}
                        if engine in (LoadGenEngine.SGLANG_BENCH, LoadGenEngine.VLLM_BENCH)
                        else {}
                    ),
                )
                with tempfile.TemporaryDirectory() as work:
                    res = router.run(spec, work_dir=Path(work), job_id=f"job-{engine.value}")
                self.assertEqual(res.normalized.engine, engine)
                self.assertEqual(res.normalized.ok_count, 4)
                self.assertIsNotNone(res.normalized.ttft_p95_ms)
                self.assertEqual(res.extra_metadata["tool_source"], "bundled")

    def test_bundled_tool_problem_reports_missing_client_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "toolchains"
            _build_bundled_toolchain(root)
            evalscope = root / "evalscope"
            self.assertEqual(bundled_tool_problem(evalscope, LoadGenEngine.EVALSCOPE), "")
            shutil.rmtree(evalscope / "modelscope-1.0.0.dist-info")
            problem = bundled_tool_problem(evalscope, LoadGenEngine.EVALSCOPE)
            self.assertIn("missing bundled dependency modelscope", problem)


class TestExternalCapabilitiesAndPlanning(unittest.TestCase):
    def test_hygon_and_ascend_report_versions(self) -> None:
        sglang_python = shutil.which("python3") or sys.executable
        runner = _FakeRunner(
            {
                ("evalscope", "perf", "--help"): CommandResult(
                    argv=("evalscope", "perf", "--help"), returncode=0, stdout="evalscope 1.16.0", stderr=""
                ),
                (sglang_python, "-m", "sglang.benchmark.server_traffic", "--help"): CommandResult(
                    argv=("python3",), returncode=0, stdout="sglang 1.0.1", stderr=""
                ),
                ("vllm", "bench", "--help"): CommandResult(
                    argv=("vllm", "bench", "--help"), returncode=0, stdout="vllm 0.35.0", stderr=""
                ),
                ("hy-smi", "--showmeminfo", "vram"): CommandResult(
                    argv=("hy-smi",), returncode=0, stdout="", stderr=""
                ),
                ("npu-smi", "info"): CommandResult(
                    argv=("npu-smi", "info"), returncode=0, stdout="", stderr=""
                ),
            }
        )
        with tempfile.TemporaryDirectory() as td:
            chain = ExternalToolchain(root=Path(td) / "no-toolchains")
            hygon = HygonCollector(runner, toolchain=chain).capabilities()
            ascend = AscendCollector(runner, toolchain=chain).capabilities()
        self.assertEqual(set(hygon.external_runners), {"evalscope", "sglang_bench", "vllm_bench"})
        self.assertEqual(hygon.external_runner_versions["evalscope"], "1.16.0")
        self.assertEqual(ascend.external_runners, hygon.external_runners)
        self.assertEqual(ascend.external_runner_versions["sglang_bench"], "1.0.1")

    def test_local_agent_plan_fails_closed_when_external_runner_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = SqliteExperimentRepo(Path(td) / "state.db")
            FleetService(repo).register_node(
                node_id="node-6",
                hostname="node-6",
                host_ip="203.0.113.70",
                arch=Arch.AARCH64,
                vendor=Vendor.ASCEND,
                capabilities=NodeCapabilities(
                    arch=Arch.AARCH64,
                    vendor=Vendor.ASCEND,
                    external_runners=("evalscope",),
                    external_runner_versions={"evalscope": "1.16.0"},
                ),
            )
            planner = PlanExperimentUseCase(repo)
            with self.assertRaisesRegex(ValueError, "not bundled or installed"):
                planner.execute(
                    name="missing external tool",
                    stages=[
                        StageSpec(
                            seq_no=1,
                            stage_name="local-vllm",
                            node_id="node-6",
                            profile="throughput_sweep",
                            load_mode=LoadMode.LOCAL_AGENT,
                            engine=LoadGenEngine.VLLM_BENCH,
                        )
                    ],
                )

    def test_remote_external_plan_fails_closed_when_control_tool_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            router = build_default_loadgen_router(
                _FakeRunner({}),
                toolchain=ExternalToolchain(root=Path(td) / "no-toolchains"),
            )
            service = ControlPlaneService(state_dir=Path(td) / "state", loadgen_router=router)
            service.register_node(
                {
                    "node_id": "node-4",
                    "host_ip": "203.0.113.234",
                    "arch": "x86_64",
                    "vendor": "hygon",
                    "capabilities": {
                        "arch": "x86_64",
                        "vendor": "hygon",
                        "external_runners": ["evalscope"],
                    },
                }
            )
            with self.assertRaisesRegex(ValueError, "unavailable on the Control Plane"):
                service.plan_experiment(
                    {
                        "name": "remote missing tool",
                        "stages": [
                            {
                                "stage_name": "remote-vllm",
                                "node_id": "node-4",
                                "profile": "throughput_sweep",
                                "load_mode": "remote",
                                "engine": "vllm_bench",
                            }
                        ],
                    }
                )


class TestCancellableExternalProcess(unittest.TestCase):
    def test_subprocess_job_can_be_cancelled_by_job_id(self) -> None:
        runner = SubprocessCommandRunner()
        holder: dict[str, CommandResult] = {}

        def run() -> None:
            holder["result"] = runner.run_job(
                (sys.executable, "-c", "import time; time.sleep(30)"),
                job_id="job-cancel",
                timeout_sec=30,
            )

        thread = threading.Thread(target=run)
        thread.start()
        stopped = False
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if runner.stop("job-cancel"):
                stopped = True
                break
            time.sleep(0.02)
        thread.join(timeout=3.0)
        self.assertTrue(stopped)
        self.assertFalse(thread.is_alive())
        self.assertFalse(holder["result"].ok)

    def test_external_adapter_run_without_job_id_falls_back_to_runner_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "toolchains"
            chain = _build_bundled_toolchain(root)
            router = build_default_loadgen_router(SubprocessCommandRunner(), toolchain=chain)
            spec = StageSpec(
                seq_no=1,
                stage_name="default-job-id",
                node_id="node-4",
                profile="throughput_sweep",
                load_mode=LoadMode.REMOTE,
                engine=LoadGenEngine.EVALSCOPE,
                target_urls=("http://127.0.0.1:30000/v1/chat/completions",),
                concurrency=2,
                num_requests=4,
            )
            res = router.run(spec, work_dir=Path(td) / "work")
            self.assertEqual(res.normalized.ok_count, 4)


if __name__ == "__main__":
    unittest.main()
