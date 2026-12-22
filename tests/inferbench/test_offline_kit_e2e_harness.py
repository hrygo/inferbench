"""Tests for Issue #20 offline kit E2E acceptance harness (pinned versions, schema, timeout, cancel/orphan-free)."""

from __future__ import annotations

import json
import re
import socket
import sys
import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.loadgen.external.toolchain import EXTERNAL_TOOL_SPECS, PORTABLE_TOOL_ENGINES
from inferbench.adapters.packaging.offline_kit_e2e import (
    ControlledOpenAIServer,
    _write_offline_mock_tokenizer,
    run_offline_kit_e2e,
    validate_normalized_schema,
    verify_cancellation_zero_orphans,
    verify_kit_manifest_and_pins,
)
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
from inferbench.domain.models import LoadGenEngine, LoadMode, NormalizedBenchResult


def _can_bind_loopback() -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return True
    except OSError:
        return False


def _write_dist_info(tool_dir: Path, dist_name: str, version: str) -> None:
    norm = dist_name.replace("-", "_")
    info = tool_dir / f"{norm}-{version}.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n", encoding="utf-8")


def _materialize_fake_bundled_kit(kit_root: Path, *, evalscope_ver: str = "1.16.0", sglang_ver: str = "1.0.1") -> None:
    """Create a minimal portable bundled kit directory matching OfflineKitBuilder layout."""

    tc_root = kit_root / "toolchains"
    for engine, ver in (
        (LoadGenEngine.EVALSCOPE, evalscope_ver),
        (LoadGenEngine.SGLANG_BENCH, sglang_ver),
    ):
        spec = EXTERNAL_TOOL_SPECS[engine]
        tdir = tc_root / engine.value
        tdir.mkdir(parents=True, exist_ok=True)
        _write_dist_info(tdir, spec.distribution, ver)
        for req in spec.bundle_requirements:
            dep = re.split(r"[<>=!~;\s]", req, maxsplit=1)[0]
            _write_dist_info(tdir, dep, "1.0.0")

    # Minimal evalscope.perf.main entrypoint that hits the controlled SSE server
    ev_perf = tc_root / "evalscope" / "evalscope" / "perf"
    ev_perf.mkdir(parents=True, exist_ok=True)
    (ev_perf / "main.py").write_text(
        """
import json, sys, urllib.request, urllib.error
from pathlib import Path

args = sys.argv[1:]
if "--help" in args:
    print("usage: evalscope perf")
    raise SystemExit(0)
if "--version" in args:
    print("1.16.0")
    raise SystemExit(0)

def _arg(flag, default=""):
    return args[args.index(flag) + 1] if flag in args else default

url = _arg("--url")
out_dir = Path(_arg("--outputs-dir", "."))
num = int(_arg("--number", "2"))
ok = 0
err = 0
for _ in range(num):
    req = urllib.request.Request(
        url,
        data=json.dumps({"model": "e2e-test-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
            ok += 1
    except Exception:
        err += 1

out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "benchmark_summary.json").write_text(json.dumps({
    "Success Requests": ok,
    "Failed Requests": err,
    "Total Requests": num,
    "Test Duration (s)": 0.25,
    "Output Throughput (tok/s)": 128.0 if ok else 0.0,
}), encoding="utf-8")
(out_dir / "benchmark_percentile.json").write_text(json.dumps([
    {"Percentiles": "50%", "TTFT (ms)": 18.0, "TPOT (ms)": 5.0},
    {"Percentiles": "95%", "TTFT (ms)": 24.0, "TPOT (ms)": 7.0},
]), encoding="utf-8")
raise SystemExit(0 if ok > 0 and err == 0 else 1)
""".lstrip(),
        encoding="utf-8",
    )

    # Minimal sglang.benchmark.server_traffic + datasets stubs for portable_launcher
    sg_bench = tc_root / "sglang_bench" / "sglang" / "benchmark"
    (sg_bench / "datasets").mkdir(parents=True, exist_ok=True)
    (sg_bench / "datasets" / "common.py").write_text("class DatasetRow: pass\n", encoding="utf-8")
    (sg_bench / "datasets" / "random.py").write_text(
        "class RandomDataset:\n"
        "    @classmethod\n"
        "    def from_args(cls, args): return cls()\n"
        "    def load(self, **kw): return []\n",
        encoding="utf-8",
    )
    (sg_bench / "server_traffic.py").write_text(
        """
import json, sys, urllib.request
from pathlib import Path

args = sys.argv[1:]
if "--help" in args:
    print("usage: sglang.benchmark.server_traffic")
    raise SystemExit(0)

def _arg(flag, default=""):
    return args[args.index(flag) + 1] if flag in args else default

base_url = _arg("--base-url").rstrip("/")
out_file = Path(_arg("--output-file", "sglang_bench_result.jsonl"))
num = int(_arg("--num-prompts", "2"))
ok = 0
err = 0
for _ in range(num):
    req = urllib.request.Request(
        f"{base_url}/v1/chat/completions",
        data=json.dumps({"model": "e2e-test-model", "stream": True, "messages": [{"role": "user", "content": "hi"}]}).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            resp.read()
            ok += 1
    except Exception:
        err += 1

out_file.parent.mkdir(parents=True, exist_ok=True)
out_file.write_text(json.dumps({
    "completed": ok,
    "failed": err,
    "num_prompts": num,
    "duration": 0.25,
    "median_ttft_ms": 15.0,
    "p95_ttft_ms": 22.0,
    "median_tpot_ms": 4.5,
    "p95_tpot_ms": 6.5,
    "output_throughput": 140.0 if ok else 0.0,
}) + "\\n", encoding="utf-8")
raise SystemExit(0 if ok > 0 and err == 0 else 1)
""".lstrip(),
        encoding="utf-8",
    )

    (kit_root / "kit_manifest.json").write_text(
        json.dumps(
            {
                "kit": "inferbench-offline-kit",
                "arch": "aarch64",
                "external_tools_ready": True,
                "bundled_external_tools": ["evalscope", "sglang_bench"],
            },
            indent=2,
        ),
        encoding="utf-8",
    )


class OfflineKitE2EHarnessTest(unittest.TestCase):
    def test_verify_kit_manifest_and_pinned_versions_pass_and_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ok_kit = Path(td) / "ok_kit"
            _materialize_fake_bundled_kit(ok_kit)
            checks, versions = verify_kit_manifest_and_pins(ok_kit, engines=PORTABLE_TOOL_ENGINES)
            self.assertTrue(all(c.passed for c in checks), [c.to_dict() for c in checks])
            self.assertEqual(versions["evalscope"], "1.16.0")
            self.assertEqual(versions["sglang_bench"], "1.0.1")

            bad_kit = Path(td) / "bad_kit"
            _materialize_fake_bundled_kit(bad_kit, evalscope_ver="1.15.0")
            bad_checks, _ = verify_kit_manifest_and_pins(bad_kit, engines=PORTABLE_TOOL_ENGINES)
            ev_check = next(c for c in bad_checks if c.name == "pinned_version_evalscope")
            self.assertFalse(ev_check.passed)

    def test_validate_normalized_schema_enforces_required_metrics(self) -> None:
        good = NormalizedBenchResult(
            engine=LoadGenEngine.EVALSCOPE,
            profile="smoke",
            load_mode=LoadMode.REMOTE,
            model="m",
            concurrency=2,
            total_requests=4,
            ok_count=4,
            error_count=0,
            wall_sec=1.2,
            ttft_p50_ms=20.0,
            tpot_p50_ms=5.0,
            agg_output_tps=120.0,
        )
        ok, _ = validate_normalized_schema(LoadGenEngine.EVALSCOPE, good)
        self.assertTrue(ok)

        bad = NormalizedBenchResult(
            engine=LoadGenEngine.SGLANG_BENCH,
            profile="smoke",
            load_mode=LoadMode.REMOTE,
            model="m",
            concurrency=2,
            total_requests=4,
            ok_count=0,
            error_count=4,
            wall_sec=1.2,
            agg_output_tps=0.0,
        )
        ok_bad, detail = validate_normalized_schema(LoadGenEngine.SGLANG_BENCH, bad)
        self.assertFalse(ok_bad)
        self.assertIn("ok_count", detail)

    def test_cancellation_terminates_process_group_with_zero_orphans(self) -> None:
        """Spawn a parent + grandchild subprocess tree, cancel mid-flight, assert 0 surviving PIDs."""

        with tempfile.TemporaryDirectory() as td:
            wd = Path(td)
            runner = SubprocessCommandRunner(kill_grace_sec=0.5)
            child_script = (
                "import os, subprocess, sys, time\n"
                "pid_file = os.environ['INFERBENCH_E2E_PID_FILE']\n"
                "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                "with open(pid_file, 'w', encoding='utf-8') as f:\n"
                "    f.write(f'{os.getpid()}\\n{gc.pid}\\n')\n"
                "time.sleep(60)\n"
            )
            check = verify_cancellation_zero_orphans(
                runner=runner,
                argv=[sys.executable, "-c", child_script],
                work_dir=wd,
                cancel_after_sec=0.35,
            )
            self.assertTrue(check.passed, check.to_dict())
            self.assertEqual(check.metrics["survivor_pids"], [])

    def test_timeout_kills_process_group_cleanly(self) -> None:
        runner = SubprocessCommandRunner(kill_grace_sec=0.3)
        res = runner.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout_sec=0.4)
        self.assertTrue(res.timed_out)
        self.assertFalse(res.ok)

    def test_offline_mock_tokenizer_and_get_model_info(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tok_dir = _write_offline_mock_tokenizer(Path(td) / "mock_tokenizer")
            tok_data = json.loads((tok_dir / "tokenizer.json").read_text(encoding="utf-8"))
            cfg_data = json.loads((tok_dir / "tokenizer_config.json").read_text(encoding="utf-8"))
            self.assertGreaterEqual(len(tok_data["model"]["vocab"]), 1024)
            self.assertEqual(cfg_data["tokenizer_class"], "PreTrainedTokenizerFast")

        if _can_bind_loopback():
            import urllib.request

            srv = ControlledOpenAIServer(mode="ok")
            try:
                with urllib.request.urlopen(f"{srv.base_url}/get_model_info", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(body["model_path"], "e2e-test-model")
                    self.assertTrue(body["is_generation"])
            finally:
                srv.close()

    @unittest.skipUnless(_can_bind_loopback(), "loopback TCP socket bind is blocked in sandbox")
    def test_full_e2e_harness_against_controlled_sse_server(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kit_root = Path(td) / "kit"
            _materialize_fake_bundled_kit(kit_root)
            report = run_offline_kit_e2e(kit_dir=kit_root, engines=PORTABLE_TOOL_ENGINES)
            self.assertTrue(report.passed, json.dumps(report.to_dict(), indent=2))
            check_names = {c.name for c in report.checks}
            for eng in ("evalscope", "sglang_bench"):
                self.assertIn(f"e2e_ok_{eng}", check_names)
                self.assertIn(f"fault_missing_service_{eng}", check_names)
                self.assertIn(f"fault_http_4xx_{eng}", check_names)
                self.assertIn(f"fault_http_5xx_{eng}", check_names)
                self.assertIn(f"fault_timeout_{eng}", check_names)
                self.assertIn(f"fault_cancel_{eng}", check_names)


if __name__ == "__main__":
    unittest.main()
