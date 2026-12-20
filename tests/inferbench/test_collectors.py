"""WS-1B unit tests: SubprocessCommandRunner, Hygon/Ascend collectors, Prometheus parser & preflight."""

from __future__ import annotations

import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

from inferbench.adapters.collectors import (
    AscendCollector,
    HygonCollector,
    parse_prometheus_text,
)
from inferbench.adapters.runner import SubprocessCommandRunner
from inferbench.domain import Vendor
from inferbench.ports.runner import CommandResult


class FakeCommandRunner:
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
        if key in self._responses:
            return self._responses[key]
        return CommandResult(argv=key, returncode=127, stdout="", stderr="not found")


class TestCollectors(unittest.TestCase):
    def test_subprocess_runner_ok_and_timeout(self) -> None:
        runner = SubprocessCommandRunner()
        res_ok = runner.run(("python3", "-c", "print('hello')"), timeout_sec=5.0)
        self.assertTrue(res_ok.ok)
        self.assertEqual(res_ok.stdout.strip(), "hello")

        res_to = runner.run(("python3", "-c", "import time; time.sleep(5)"), timeout_sec=0.2)
        self.assertFalse(res_to.ok)
        self.assertTrue(res_to.timed_out)

    def test_hygon_collector_parses_vram_and_handles_timeout(self) -> None:
        sample_out = (
            "DCU[0] : VRAM Total Memory (B): 154618822656\n"
            "DCU[0] : VRAM Total Used Memory (B): 123695058124\n"
            "DCU[0] : DCU use (%): 78\n"
            "DCU[1] : VRAM Total Memory (B): 154618822656\n"
            "DCU[1] : VRAM Total Used Memory (B): 139156940390\n"
            "DCU[1] : DCU use (%): 82\n"
        )
        runner = FakeCommandRunner(
            {
                ("hy-smi", "--showmeminfo", "vram", "--showuse"): CommandResult(
                    argv=("hy-smi",), returncode=0, stdout=sample_out, stderr=""
                ),
                ("hy-smi", "--version"): CommandResult(argv=("hy-smi",), returncode=0, stdout="1.0", stderr=""),
            }
        )
        col = HygonCollector(runner)
        self.assertTrue(col.probe())
        sample = col.collect(node_id="node-4")
        self.assertEqual(sample.vendor, Vendor.HYGON)
        self.assertEqual(sample.collector_status, "ok")
        self.assertAlmostEqual(sample.hbm_peak_pct or 0.0, 90.0, places=1)
        self.assertAlmostEqual(sample.card_util_avg_pct or 0.0, 80.0, places=1)

        # Timeout must report collector_status="timeout" rather than silent 0
        to_runner = FakeCommandRunner(
            {
                ("hy-smi", "--showmeminfo", "vram", "--showuse"): CommandResult(
                    argv=("hy-smi",), returncode=None, stdout="", stderr="", timed_out=True, error="timeout"
                )
            }
        )
        sample_to = HygonCollector(to_runner).collect(node_id="node-4")
        self.assertEqual(sample_to.collector_status, "timeout")
        self.assertIsNone(sample_to.hbm_peak_pct)

    def test_ascend_collector_parses_npu_smi(self) -> None:
        npu_out = (
            "| 0  910B3  | OK | 45  110.2 | 0000:C1:00.0 | 85  1200 / 15000  52428 / 65536 |\n"
            "| 1  910B3  | OK | 44  108.0 | 0000:C2:00.0 | 75  1100 / 15000  45875 / 65536 |\n"
        )
        runner = FakeCommandRunner(
            {
                ("npu-smi", "info"): CommandResult(argv=("npu-smi", "info"), returncode=0, stdout=npu_out, stderr=""),
                ("npu-smi", "info", "-l"): CommandResult(argv=("npu-smi", "info", "-l"), returncode=0, stdout="Total: 2", stderr=""),
            }
        )
        col = AscendCollector(runner)
        self.assertTrue(col.probe())
        caps = col.capabilities()
        self.assertEqual(caps.card_count, 2)
        self.assertAlmostEqual(caps.hbm_per_card_gib, 64.0, places=1)

        sample = col.collect(node_id="node-6")
        self.assertEqual(sample.collector_status, "ok")
        self.assertAlmostEqual(sample.hbm_peak_pct or 0.0, 80.0, places=1)
        self.assertAlmostEqual(sample.card_util_avg_pct or 0.0, 80.0, places=1)

    def test_prometheus_parser_and_preflight_redaction(self) -> None:
        prom_text = (
            "# HELP sglang:num_retracted_reqs retracted\n"
            'sglang:num_retracted_reqs{tp="0"} 2\n'
            'sglang:num_retracted_reqs{tp="1"} 1\n'
            "sglang:cache_hit_rate 0.875\n"
            "sglang:num_queue_reqs 4\n"
        )
        snap = parse_prometheus_text(prom_text)
        self.assertEqual(snap.retracted_total, 3)
        self.assertAlmostEqual(snap.cache_hit_rate or 0.0, 0.875)
        self.assertEqual(snap.queue_depth, 4)

        runner = FakeCommandRunner(
            {
                ("uname", "-a"): CommandResult(
                    argv=("uname", "-a"), returncode=0, stdout="Linux node-4 Bearer secret_token_1234567890", stderr=""
                )
            }
        )
        with tempfile.TemporaryDirectory() as td:
            tar_path = HygonCollector(runner).preflight(node_id="node-4", output_dir=Path(td))
            self.assertTrue(tar_path.is_file())
            with tarfile.open(tar_path, "r:gz") as tar:
                uname_body = tar.extractfile("node-4_raw/uname.txt").read().decode("utf-8")  # type: ignore[union-attr]
                self.assertNotIn("secret_token_1234567890", uname_body)
                self.assertIn("***REDACTED***", uname_body)


if __name__ == "__main__":
    unittest.main()
