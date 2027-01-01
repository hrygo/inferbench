"""WS-1B unit tests: SubprocessCommandRunner, Hygon/Ascend collectors, Prometheus parser, process fingerprints & preflight."""

from __future__ import annotations

import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Mapping, Sequence

from inferbench.adapters.collectors import (
    AscendCollector,
    HygonCollector,
    extract_inference_flags,
    parse_prometheus_text,
    redact_cmdline,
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

    def test_hygon_collector_parses_vram_sensors_and_handles_timeout(self) -> None:
        sample_out = (
            "DCU[0] : VRAM Total Memory (B): 154618822656\n"
            "DCU[0] : VRAM Total Used Memory (B): 123695058124\n"
            "DCU[0] : DCU use (%): 78\n"
            "DCU[1] : VRAM Total Memory (B): 154618822656\n"
            "DCU[1] : VRAM Total Used Memory (B): 139156940390\n"
            "DCU[1] : DCU use (%): 82\n"
        )
        sensor_out = (
            "DCU[0] : Temperature (Sensor edge) (C): 64.0\n"
            "DCU[0] : Average Graphics Package Power (W): 285.5\n"
            "DCU[0] : sclk clock level: 1 (1500MHz)\n"
            "DCU[1] : Temperature (Sensor edge) (C): 71.5\n"
            "DCU[1] : Average Graphics Package Power (W): 310.0\n"
            "DCU[1] : sclk clock level: 1 (1450MHz)\n"
        )
        runner = FakeCommandRunner(
            {
                ("hy-smi", "--showmeminfo", "vram", "--showuse"): CommandResult(
                    argv=("hy-smi",), returncode=0, stdout=sample_out, stderr=""
                ),
                ("hy-smi", "--showtemp", "--showpower", "--showclocks"): CommandResult(
                    argv=("hy-smi",), returncode=0, stdout=sensor_out, stderr=""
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
        self.assertAlmostEqual(sample.card_util_min_pct or 0.0, 78.0, places=1)
        self.assertAlmostEqual(sample.card_util_max_pct or 0.0, 82.0, places=1)
        self.assertAlmostEqual(sample.card_util_imbalance_pct or 0.0, 4.0, places=1)
        self.assertAlmostEqual(sample.card_temp_max_c or 0.0, 71.5, places=1)
        self.assertAlmostEqual(sample.card_power_total_w or 0.0, 595.5, places=1)
        self.assertAlmostEqual(sample.card_clock_avg_mhz or 0.0, 1475.0, places=1)
        self.assertTrue(sample.hw_health_ok)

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

    def test_ascend_collector_parses_npu_smi_and_health_sensors(self) -> None:
        npu_out = (
            "| 0  910B3  | OK | 45  110.2 | 0000:C1:00.0 | 85  1200 / 15000  52428 / 65536 |\n"
            "| 1  910B3  | OK | 44  108.0 | 0000:C2:00.0 | 75  1100 / 15000  45875 / 65536 |\n"
        )
        runner = FakeCommandRunner(
            {
                ("npu-smi", "info"): CommandResult(argv=("npu-smi", "info"), returncode=0, stdout=npu_out, stderr=""),
                ("npu-smi", "info", "-l"): CommandResult(
                    argv=("npu-smi", "info", "-l"), returncode=0, stdout="Total: 2", stderr=""
                ),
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
        self.assertAlmostEqual(sample.card_util_min_pct or 0.0, 75.0, places=1)
        self.assertAlmostEqual(sample.card_util_max_pct or 0.0, 85.0, places=1)
        self.assertAlmostEqual(sample.card_util_imbalance_pct or 0.0, 10.0, places=1)
        self.assertAlmostEqual(sample.card_temp_max_c or 0.0, 45.0, places=1)
        self.assertAlmostEqual(sample.card_power_total_w or 0.0, 218.2, places=1)
        self.assertTrue(sample.hw_health_ok)

        # Standard `Power(W) Temp(C)` order + Warning health detection
        warn_out = (
            "| 0  910B3  | OK      | 92.4 44 | 0000:C1:00.0 | 60  1000 / 15000  32768 / 65536 |\n"
            "| 1  910B3  | Warning | 105.6 78 | 0000:C2:00.0 | 40  1000 / 15000  32768 / 65536 |\n"
        )
        warn_sample = AscendCollector(
            FakeCommandRunner({("npu-smi", "info"): CommandResult(argv=("npu-smi", "info"), returncode=0, stdout=warn_out, stderr="")})
        ).collect(node_id="node-6")
        self.assertFalse(warn_sample.hw_health_ok)
        self.assertAlmostEqual(warn_sample.card_temp_max_c or 0.0, 78.0, places=1)
        self.assertAlmostEqual(warn_sample.card_power_total_w or 0.0, 198.0, places=1)

    def test_prometheus_parser_sglang_vllm_kv_counters_and_latency(self) -> None:
        sglang_prom = (
            "# HELP sglang:num_retracted_reqs retracted\n"
            'sglang:num_retracted_reqs{tp_rank="0"} 2\n'
            'sglang:num_retracted_reqs{tp_rank="1"} 1\n'
            'sglang:cache_hit_rate{tp_rank="0"} 0.80\n'
            'sglang:cache_hit_rate{tp_rank="1"} 0.95\n'
            'sglang:token_usage{tp_rank="0"} 0.62\n'
            'sglang:token_usage{tp_rank="1"} 0.74\n'
            "sglang:num_queue_reqs 4\n"
            "sglang:num_running_reqs 12\n"
            'sglang:prefill_effective_tokens_total{mode="input"} 10000\n'
            'sglang:prefill_effective_tokens_total{mode="device_hit"} 18000\n'
            'sglang:prefill_effective_tokens_total{mode="host_hit"} 2000\n'
            "sglang:hicache_host_used_tokens 65536\n"
            "sglang:load_back_tokens_total 4096\n"
            "sglang:queue_time_seconds_sum 1.5\n"
            "sglang:queue_time_seconds_count 10\n"
        )
        snap = parse_prometheus_text(sglang_prom)
        self.assertEqual(snap.retracted_total, 3)
        self.assertAlmostEqual(snap.cache_hit_rate or 0.0, 0.875)
        self.assertEqual(snap.queue_depth, 4)
        self.assertEqual(snap.running_requests, 12)
        self.assertAlmostEqual(snap.kv_cache_usage_pct or 0.0, 68.0, places=1)
        self.assertEqual(snap.prompt_tokens_total, 30000)
        self.assertEqual(snap.cached_tokens_total, 20000)
        self.assertEqual(snap.hicache_host_used_tokens, 65536)
        self.assertEqual(snap.hicache_load_back_tokens_total, 4096)
        self.assertAlmostEqual(snap.queue_time_avg_ms or 0.0, 150.0, places=1)

        vllm_prom = (
            "vllm:num_preemptions_total 5\n"
            "vllm:kv_cache_usage_perc 0.725\n"
            "vllm:prompt_tokens_total 50000\n"
            "vllm:prompt_tokens_cached_total 35000\n"
            "vllm:request_queue_time_seconds_sum 0.4\n"
            "vllm:request_queue_time_seconds_count 20\n"
            "vllm:request_prefill_time_seconds_sum 1.2\n"
            "vllm:request_prefill_time_seconds_count 20\n"
            "vllm:request_decode_time_seconds_sum 24.0\n"
            "vllm:request_decode_time_seconds_count 20\n"
        )
        vsnap = parse_prometheus_text(vllm_prom)
        self.assertEqual(vsnap.retracted_total, 5)
        self.assertAlmostEqual(vsnap.kv_cache_usage_pct or 0.0, 72.5, places=1)
        self.assertEqual(vsnap.prompt_tokens_total, 50000)
        self.assertEqual(vsnap.cached_tokens_total, 35000)
        self.assertAlmostEqual(vsnap.queue_time_avg_ms or 0.0, 20.0, places=1)
        self.assertAlmostEqual(vsnap.prefill_time_avg_ms or 0.0, 60.0, places=1)
        self.assertAlmostEqual(vsnap.decode_time_avg_ms or 0.0, 1200.0, places=1)

    def test_cmdline_redaction_and_inference_flag_extraction(self) -> None:
        raw_cmd = [
            "python3",
            "-m",
            "sglang.launch_server",
            "--model-path",
            "/models/DeepSeek-V4-Flash",
            "--tp-size",
            "8",
            "--mem-fraction-static=0.88",
            "--enable-metrics",
            "--enable-hierarchical-cache",
            "--api-key",
            "sk-super-secret-value",
            "--hf-token=hf_abcdef123456",
        ]
        redacted = redact_cmdline(raw_cmd)
        joined = " ".join(redacted)
        self.assertNotIn("sk-super-secret-value", joined)
        self.assertNotIn("hf_abcdef123456", joined)
        self.assertIn("***REDACTED***", joined)

        engine_hint, flags = extract_inference_flags(redacted)
        self.assertEqual(engine_hint, "sglang")
        self.assertEqual(flags["--model-path"], "/models/DeepSeek-V4-Flash")
        self.assertEqual(flags["--tp-size"], "8")
        self.assertEqual(flags["--mem-fraction-static"], "0.88")
        self.assertEqual(flags["--enable-metrics"], "true")
        self.assertEqual(flags["--enable-hierarchical-cache"], "true")
        self.assertNotIn("--api-key", flags)

    def test_preflight_redaction_and_p1_sections(self) -> None:
        runner = FakeCommandRunner(
            {
                ("uname", "-a"): CommandResult(
                    argv=("uname", "-a"), returncode=0, stdout="Linux node-4 Bearer secret_token_1234567890", stderr=""
                ),
                ("dmesg", "--level=err,crit,alert,emerg"): CommandResult(
                    argv=("dmesg",),
                    returncode=0,
                    stdout=(
                        "benign unrelated driver info\n"
                        "NVRM: Xid (PCI:0000:c1:00.0): 48, An uncorrectable double bit error\n"
                        "Out of memory: Killed process 4242 (python3)\n"
                    ),
                    stderr="",
                ),
                ("chronyc", "tracking"): CommandResult(
                    argv=("chronyc", "tracking"), returncode=0, stdout="System time : 0.000123 seconds fast", stderr=""
                ),
                ("hccn_tool", "-i", "0", "-link", "-g"): CommandResult(
                    argv=("hccn_tool",), returncode=0, stdout="link status: UP", stderr=""
                ),
            }
        )
        with tempfile.TemporaryDirectory() as td:
            tar_path = HygonCollector(runner).preflight(node_id="node-4", output_dir=Path(td))
            self.assertTrue(tar_path.is_file())
            with tarfile.open(tar_path, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("node-4_raw/chronyc.txt", names)
                self.assertIn("node-4_raw/timedatectl.txt", names)
                self.assertIn("node-4_raw/kernel_hw_errors.txt", names)
                self.assertIn("node-4_raw/net_stats.txt", names)
                self.assertIn("node-4_raw/rdma_link.txt", names)
                uname_body = tar.extractfile("node-4_raw/uname.txt").read().decode("utf-8")  # type: ignore[union-attr]
                self.assertNotIn("secret_token_1234567890", uname_body)
                self.assertIn("***REDACTED***", uname_body)
                kerr_body = tar.extractfile("node-4_raw/kernel_hw_errors.txt").read().decode("utf-8")  # type: ignore[union-attr]
                self.assertNotIn("benign unrelated", kerr_body)
                self.assertIn("Xid", kerr_body)
                self.assertIn("Out of memory", kerr_body)

            ascend_tar = AscendCollector(runner).preflight(node_id="node-6", output_dir=Path(td))
            with tarfile.open(ascend_tar, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("node-6_raw/ascend_hccn.txt", names)
                self.assertIn("node-6_raw/ascend_board.txt", names)
                hccn_body = tar.extractfile("node-6_raw/ascend_hccn.txt").read().decode("utf-8")  # type: ignore[union-attr]
                self.assertIn("link status: UP", hccn_body)

    def test_hygon_collector_parses_json_with_mib_units_and_warning_prefix(self) -> None:
        json_out = (
            "WARNING: ignored option --showclocks\n"
            '{"card0": {"Device ID": "0x55b7", "Card Series": "Z100L", '
            '"Average Graphics Package Power (W)": "38.0", '
            '"Temperature (Sensor edge) (C)": "38.0", '
            '"Temperature (Sensor junction) (C)": "41.0", '
            '"Temperature (Sensor mem) (C)": "39.0", '
            '"DCU use (%)": "0.0", '
            '"vram Total Memory (MiB)": "32752", '
            '"vram Total Used Memory (MiB)": "16376", '
            '"sclk clock level (MHz)": "1500"}, '
            '"card1": {"Average Graphics Package Power (W)": "38.0", '
            '"Temperature (Sensor edge) (C)": "42.0", '
            '"DCU use (%)": "50.0", '
            '"vram Total Memory (MiB)": "32752", '
            '"vram Total Used Memory (MiB)": "8190"}}'
        )
        runner = FakeCommandRunner(
            {
                ("hy-smi", "--showmeminfo", "vram", "--showuse", "--showtemp", "--showpower", "--showclocks", "--json"): (
                    CommandResult(argv=("hy-smi",), returncode=1, stdout=json_out, stderr="")
                ),
            }
        )
        sample = HygonCollector(runner).collect(node_id="node-json")
        self.assertEqual(sample.collector_status, "ok")
        self.assertEqual(sample.collector_error, "")
        self.assertEqual(len(sample.cards), 2)
        self.assertAlmostEqual(sample.hbm_peak_pct or 0.0, 50.0, places=1)
        self.assertAlmostEqual(sample.hbm_total_gib or 0.0, 63.97, places=1)
        self.assertAlmostEqual(sample.card_util_avg_pct or 0.0, 25.0, places=1)
        self.assertAlmostEqual(sample.card_util_min_pct or 0.0, 0.0, places=1)
        self.assertAlmostEqual(sample.card_util_max_pct or 0.0, 50.0, places=1)
        self.assertAlmostEqual(sample.card_temp_max_c or 0.0, 42.0, places=1)
        self.assertAlmostEqual(sample.card_power_total_w or 0.0, 76.0, places=1)
        self.assertAlmostEqual(sample.card_clock_avg_mhz or 0.0, 1500.0, places=1)
        self.assertEqual(sample.cards[0].temp_c, 41.0)
        self.assertAlmostEqual(sample.cards[1].hbm_pct or 0.0, 25.0, places=1)

    def test_hygon_collector_parses_hcu_mib_text_and_groups_sensors_per_card(self) -> None:
        text_out = (
            "HCU[0] : vram Total Memory (MiB): 147440\n"
            "HCU[0] : vram Total Used Memory (MiB): 14744\n"
            "HCU[0] : DCU use (%): 10\n"
            "HCU[1] : vram Total Memory (MiB): 147440\n"
            "HCU[1] : vram Total Used Memory (MiB): 73720\n"
            "HCU[1] : DCU use (%): 60\n"
        )
        sensor_out = (
            "HCU[0] : Temperature (Sensor edge) (C): 38.0\n"
            "HCU[0] : Temperature (Sensor junction) (C): 41.0\n"
            "HCU[0] : Average Graphics Package Power (W): 38.0\n"
            "HCU[1] : Temperature (Sensor edge) (C): 50.0\n"
            "HCU[1] : Average Graphics Package Power (W): 60.0\n"
        )
        runner = FakeCommandRunner(
            {
                ("hy-smi", "--showmeminfo", "vram"): CommandResult(
                    argv=("hy-smi",), returncode=0, stdout=text_out, stderr=""
                ),
                ("hy-smi", "--showmeminfo", "vram", "--showuse"): CommandResult(
                    argv=("hy-smi",), returncode=0, stdout=text_out, stderr=""
                ),
                ("hy-smi", "--showtemp", "--showpower", "--showclocks"): CommandResult(
                    argv=("hy-smi",), returncode=0, stdout=sensor_out, stderr=""
                ),
            }
        )
        collector = HygonCollector(runner)
        caps = collector.capabilities()
        self.assertEqual(caps.card_count, 2)
        self.assertAlmostEqual(caps.hbm_per_card_gib, 143.98, places=2)

        sample = collector.collect(node_id="node-hcu")
        self.assertEqual(sample.collector_status, "ok")
        self.assertEqual(len(sample.cards), 2)
        self.assertAlmostEqual(sample.cards[0].hbm_pct or 0.0, 10.0, places=1)
        self.assertAlmostEqual(sample.cards[1].hbm_pct or 0.0, 50.0, places=1)
        self.assertEqual(sample.cards[0].temp_c, 41.0)
        self.assertEqual(sample.cards[1].temp_c, 50.0)
        self.assertAlmostEqual(sample.card_temp_max_c or 0.0, 50.0, places=1)
        self.assertAlmostEqual(sample.card_power_total_w or 0.0, 98.0, places=1)

    def test_hygon_collector_reports_missing_driver_and_unrecognized_output(self) -> None:
        missing = HygonCollector(FakeCommandRunner({}), driver_bin="hy-smi").collect(node_id="node-missing")
        self.assertEqual(missing.collector_status, "error")
        self.assertIn("hy-smi", missing.collector_error)
        self.assertIn("/usr/local/hyhal/bin", missing.collector_error)
        self.assertIn("INFERBENCH_HY_SMI_BIN", missing.collector_error)
        self.assertIsNone(missing.hbm_peak_pct)
        self.assertEqual(missing.cards, ())

        runner = FakeCommandRunner(
            {
                ("hy-smi", "--showmeminfo", "vram", "--showuse"): CommandResult(
                    argv=("hy-smi",), returncode=0, stdout="no accelerators found\n", stderr=""
                ),
            }
        )
        invalid = HygonCollector(runner, driver_bin="hy-smi").collect(node_id="node-empty")
        self.assertEqual(invalid.collector_status, "error")
        self.assertIn("未返回可识别的加速卡指标", invalid.collector_error)

    def test_resolve_hy_smi_bin_prefers_explicit_env_then_path(self) -> None:
        from unittest import mock

        from inferbench.adapters.collectors.hy_smi import HY_SMI_BIN_ENV, resolve_hy_smi_bin

        with mock.patch.dict("os.environ", {HY_SMI_BIN_ENV: "/custom/hy-smi"}, clear=False):
            self.assertEqual(resolve_hy_smi_bin(), "/custom/hy-smi")
        with (
            mock.patch.dict("os.environ", {HY_SMI_BIN_ENV: ""}, clear=False),
            mock.patch(
                "inferbench.adapters.collectors.hy_smi.shutil.which",
                return_value="/usr/local/bin/hy-smi",
            ),
        ):
            self.assertEqual(resolve_hy_smi_bin(), "/usr/local/bin/hy-smi")

    def test_resolve_hy_smi_bin_falls_back_to_usr_local_hyhal(self) -> None:
        from unittest import mock

        from inferbench.adapters.collectors.hy_smi import HY_SMI_BIN_ENV, resolve_hy_smi_bin

        target = "/usr/local/hyhal/bin/hy-smi"
        with (
            mock.patch.dict("os.environ", {HY_SMI_BIN_ENV: ""}, clear=False),
            mock.patch("inferbench.adapters.collectors.hy_smi.shutil.which", return_value=None),
            mock.patch("pathlib.Path.is_file", new=lambda self: str(self) == target),
            mock.patch(
                "inferbench.adapters.collectors.hy_smi.os.access",
                side_effect=lambda path, mode: str(path) == target,
            ),
        ):
            self.assertEqual(resolve_hy_smi_bin(), target)

    def test_ascend_collector_parses_real_two_row_910b3_output(self) -> None:
        real_npu_out = (
            "+------------------------------------------------------------------------------------------------+\n"
            "| npu-smi 25.2.0                 Version: 25.2.0                                                 |\n"
            "+---------------------------+---------------+----------------------------------------------------+\n"
            "| NPU     Name              | Health        | Power(W)    Temp(C)           Hugepages-Usage(page)|\n"
            "| Chip                      | Bus-Id        | AICore(%)   Memory-Usage(MB)  HBM-Usage(MB)        |\n"
            "+===========================+===============+====================================================+\n"
            "| 0       910B3             | OK            | 111.7       39                0    / 0             |\n"
            "| 0                         | 0000:C1:00.0  | 0           0    / 0          32484/ 65536         |\n"
            "+===========================+===============+====================================================+\n"
            "| 1       910B3             | OK            | 317.6       51                0    / 0             |\n"
            "| 0                         | 0000:C2:00.0  | 100         0    / 0          49656/ 65536         |\n"
            "+===========================+===============+====================================================+\n"
        )
        runner = FakeCommandRunner(
            {
                ("npu-smi", "info"): CommandResult(
                    argv=("npu-smi", "info"), returncode=0, stdout=real_npu_out, stderr=""
                ),
                ("npu-smi", "info", "-l"): CommandResult(
                    argv=("npu-smi", "info", "-l"), returncode=0, stdout="Total Count : 2", stderr=""
                ),
            }
        )
        col = AscendCollector(runner, driver_bin="npu-smi")
        self.assertTrue(col.probe())
        caps = col.capabilities()
        self.assertEqual(caps.card_model, "Ascend 910B3")
        self.assertEqual(caps.card_count, 2)
        self.assertAlmostEqual(caps.hbm_per_card_gib, 64.0, places=1)

        sample = col.collect(node_id="as-070")
        self.assertEqual(sample.collector_status, "ok")
        self.assertEqual(sample.collector_error, "")
        self.assertEqual(len(sample.cards), 2)
        self.assertAlmostEqual(sample.card_util_min_pct or 0.0, 0.0, places=1)
        self.assertAlmostEqual(sample.card_util_max_pct or 0.0, 100.0, places=1)
        self.assertAlmostEqual(sample.card_util_avg_pct or 0.0, 50.0, places=1)
        self.assertAlmostEqual(sample.card_util_imbalance_pct or 0.0, 100.0, places=1)
        self.assertAlmostEqual(sample.hbm_peak_pct or 0.0, 75.77, places=1)
        self.assertAlmostEqual(sample.card_temp_max_c or 0.0, 51.0, places=1)
        self.assertAlmostEqual(sample.card_power_total_w or 0.0, 429.3, places=1)
        self.assertTrue(sample.hw_health_ok)

    def test_ascend_collector_reports_missing_driver_and_unrecognized_output(self) -> None:
        missing = AscendCollector(FakeCommandRunner({}), driver_bin="npu-smi").collect(node_id="as-missing")
        self.assertEqual(missing.collector_status, "error")
        self.assertIn("npu-smi", missing.collector_error)
        self.assertIn("INFERBENCH_NPU_SMI_BIN", missing.collector_error)

        empty_runner = FakeCommandRunner(
            {
                ("npu-smi", "info"): CommandResult(
                    argv=("npu-smi", "info"), returncode=0, stdout="no devices found\n", stderr=""
                )
            }
        )
        empty = AscendCollector(empty_runner, driver_bin="npu-smi").collect(node_id="as-empty")
        self.assertEqual(empty.collector_status, "error")
        self.assertIn("未返回可识别的加速卡指标", empty.collector_error)

    def test_nvidia_collector_parses_csv_handles_na_and_errors(self) -> None:
        from unittest import mock

        from inferbench.adapters.collectors import NvidiaCollector
        from inferbench.domain import Arch

        query_argv = (
            "nvidia-smi",
            "--query-gpu=index,name,memory.used,memory.total,utilization.gpu,temperature.gpu,power.draw,clocks.current.graphics,ecc.errors.uncorrected.volatile.total",
            "--format=csv,noheader,nounits",
        )
        csv_out = (
            "0, NVIDIA H100 80GB HBM3, 40960, 81920, 82, 64, 420.5, 1980, 0\n"
            "1, NVIDIA H100 80GB HBM3, [N/A], 81920, 46, 58, [Not Supported], 1830, [N/A]\n"
        )
        runner = FakeCommandRunner(
            {
                ("nvidia-smi", "-L"): CommandResult(
                    argv=("nvidia-smi", "-L"), returncode=0, stdout="GPU 0: NVIDIA H100", stderr=""
                ),
                query_argv: CommandResult(argv=query_argv, returncode=0, stdout=csv_out, stderr=""),
            }
        )
        col = NvidiaCollector(runner, driver_bin="nvidia-smi")
        self.assertTrue(col.probe())
        with mock.patch("platform.machine", return_value="aarch64"):
            caps = col.capabilities()
        self.assertEqual(caps.arch, Arch.AARCH64)
        self.assertEqual(caps.vendor, Vendor.NVIDIA)
        self.assertEqual(caps.card_model, "NVIDIA H100 80GB HBM3")
        self.assertEqual(caps.card_count, 2)
        self.assertAlmostEqual(caps.hbm_per_card_gib, 80.0, places=1)

        sample = col.collect(node_id="nv-01")
        self.assertEqual(sample.vendor, Vendor.NVIDIA)
        self.assertEqual(sample.collector_status, "ok")
        self.assertEqual(sample.collector_error, "")
        self.assertEqual(len(sample.cards), 2)
        self.assertAlmostEqual(sample.hbm_peak_pct or 0.0, 50.0, places=1)
        self.assertIsNone(sample.cards[1].hbm_used_gib)
        self.assertIsNone(sample.cards[1].power_w)
        self.assertTrue(sample.cards[0].health_ok)
        self.assertIsNone(sample.cards[1].health_ok)
        self.assertAlmostEqual(sample.card_util_avg_pct or 0.0, 64.0, places=1)
        self.assertAlmostEqual(sample.card_util_imbalance_pct or 0.0, 36.0, places=1)
        self.assertAlmostEqual(sample.card_temp_max_c or 0.0, 64.0, places=1)
        self.assertAlmostEqual(sample.card_power_total_w or 0.0, 420.5, places=1)
        self.assertAlmostEqual(sample.card_clock_avg_mhz or 0.0, 1905.0, places=1)
        self.assertTrue(sample.hw_health_ok)

        ecc_fault_out = "0, NVIDIA H100 80GB HBM3, 40960, 81920, 82, 64, 420.5, 1980, 2\n"
        ecc_sample = NvidiaCollector(
            FakeCommandRunner({query_argv: CommandResult(argv=query_argv, returncode=0, stdout=ecc_fault_out, stderr="")}),
            driver_bin="nvidia-smi",
        ).collect(node_id="nv-ecc")
        self.assertFalse(ecc_sample.cards[0].health_ok)
        self.assertFalse(ecc_sample.hw_health_ok)

        missing = NvidiaCollector(FakeCommandRunner({}), driver_bin="nvidia-smi").collect(node_id="nv-missing")
        self.assertEqual(missing.collector_status, "error")
        self.assertIn("INFERBENCH_NVIDIA_SMI_BIN", missing.collector_error)

        timeout_sample = NvidiaCollector(
            FakeCommandRunner(
                {
                    query_argv: CommandResult(
                        argv=query_argv, returncode=None, stdout="", stderr="", timed_out=True, error="timeout"
                    )
                }
            ),
            driver_bin="nvidia-smi",
        ).collect(node_id="nv-timeout")
        self.assertEqual(timeout_sample.collector_status, "timeout")

        with tempfile.TemporaryDirectory() as td:
            nv_tar = NvidiaCollector(runner, driver_bin="nvidia-smi").preflight(node_id="nv-01", output_dir=Path(td))
            with tarfile.open(nv_tar, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("nv-01_raw/nvidia_list.txt", names)
                self.assertIn("nv-01_raw/nvidia_smi.txt", names)
                self.assertIn("nv-01_raw/nvidia_topo.txt", names)

    def test_cross_vendor_numa_interconnect_and_preflight_completeness(self) -> None:
        from inferbench.adapters.collectors.device_attribution import probe_device_numa_nodes
        from inferbench.adapters.collectors.env_topology import _infer_interconnect

        runner = FakeCommandRunner(
            {
                ("npu-smi", "info", "-t", "topo"): CommandResult(
                    argv=("npu-smi", "info", "-t", "topo"),
                    returncode=0,
                    stdout="NPU0  NUMA Node: 0\nNPU1  NUMA Node: 1\n",
                    stderr="",
                ),
            }
        )
        numa_map = probe_device_numa_nodes(vendor="ascend", card_count=2, runner=runner)
        self.assertEqual(numa_map, {0: 0, 1: 1})

        warnings: list[str] = []
        self.assertEqual(_infer_interconnect("unknown_vendor", runner, warnings), "unknown")

        with tempfile.TemporaryDirectory() as td:
            hg_tar = HygonCollector(runner).preflight(node_id="hg-01", output_dir=Path(td))
            with tarfile.open(hg_tar, "r:gz") as tar:
                names = set(tar.getnames())
                self.assertIn("hg-01_raw/hy_smi_topo.txt", names)
                self.assertIn("hg-01_raw/hy_smi_pids.txt", names)

    def test_prometheus_timestamps_vllm_v1_mindie_and_weighted_aggregation(self) -> None:
        from unittest import mock

        from inferbench.adapters.collectors.engine_prom import aggregate_engine_metrics

        prom_a = (
            "vllm:num_requests_waiting 2 1734900000000\n"
            "vllm:num_requests_running 8 1734900000000\n"
            "vllm:prefix_cache_hits_total 9000 1734900000000\n"
            "vllm:prefix_cache_queries_total 10000 1734900000000\n"
            "vllm:prompt_tokens_total 10000 1734900000000\n"
            "vllm:prompt_tokens_cached_total 9000 1734900000000\n"
            "vllm:request_queue_time_seconds_sum 1.0 1734900000000\n"
            "vllm:request_queue_time_seconds_count 100 1734900000000\n"
        )
        prom_b = (
            "vllm:num_requests_waiting 1\n"
            "vllm:num_requests_running 2\n"
            "vllm:prompt_tokens_total 1000\n"
            "vllm:prompt_tokens_cached_total 100\n"
            "vllm:request_queue_time_seconds_sum 1.0\n"
            "vllm:request_queue_time_seconds_count 1\n"
        )
        snap_a = parse_prometheus_text(prom_a)
        self.assertEqual(snap_a.queue_depth, 2)
        self.assertEqual(snap_a.running_requests, 8)
        self.assertAlmostEqual(snap_a.cache_hit_rate or 0.0, 0.9, places=4)
        self.assertAlmostEqual(snap_a.queue_time_avg_ms or 0.0, 10.0, places=2)

        by_key = {"endpoint-a": snap_a, "endpoint-b": parse_prometheus_text(prom_b)}
        with mock.patch(
            "inferbench.adapters.collectors.engine_prom.fetch_engine_metrics",
            side_effect=lambda url, **kw: by_key[url],
        ):
            combined = aggregate_engine_metrics(("endpoint-a", "endpoint-b"))
        self.assertAlmostEqual(combined.queue_time_avg_ms or 0.0, 19.8, places=1)
        self.assertAlmostEqual(combined.cache_hit_rate or 0.0, 0.8273, places=3)

        mindie_prom = (
            "mindie_num_requests_waiting 3\n"
            "mindie_num_requests_running 6\n"
            "npu_cache_usage_perc 0.64\n"
        )
        msnap = parse_prometheus_text(mindie_prom)
        self.assertEqual(msnap.queue_depth, 3)
        self.assertEqual(msnap.running_requests, 6)
        self.assertAlmostEqual(msnap.kv_cache_usage_pct or 0.0, 64.0, places=1)

    def test_k8s_safe_env_extraction_accelerator_tokens_and_engine_health_fallbacks(self) -> None:
        import json

        from inferbench.adapters.collectors.inference_discovery import (
            _probe_instance_endpoints,
            analyze_inference_process,
        )
        from inferbench.adapters.collectors.k8s_workloads import discover_k8s_inference_workloads

        hcu_res = "vendor/hcu"
        mig_res = "vendor/mig-1g.10gb"
        pods_payload = {
            "items": [
                {
                    "metadata": {
                        "name": "mindie-prefill-0",
                        "namespace": "ai-infer",
                        "uid": "uid-mindie-0",
                        "labels": {"inferbench.io/discovery-node-id": "as-070"},
                    },
                    "spec": {
                        "nodeName": "as-070",
                        "containers": [
                            {
                                "name": "mindie",
                                "image": "mindie-image:2.0",
                                "args": ["--http-port=1025"],
                                "env": [
                                    {"name": "ASCEND_RT_VISIBLE_DEVICES", "value": "0,1"},
                                    {"name": "MINDIE_ROLE", "value": "prefill"},
                                    {"name": "API_SECRET_KEY", "value": "super-secret"},
                                ],
                                "resources": {"limits": {hcu_res: "2", mig_res: "1"}},
                            }
                        ],
                    },
                    "status": {"phase": "Running", "podIP": "10.244.0.10"},
                }
            ]
        }

        def fake_api_get(path: str, timeout: float) -> tuple[int, str]:
            if path.endswith("/pods"):
                return 200, json.dumps(pods_payload)
            return 200, json.dumps({"items": []})

        res = discover_k8s_inference_workloads(
            node_id="as-070",
            namespace="ai-infer",
            watch_ports=(1025,),
            api_get=fake_api_get,
        )
        self.assertEqual(len(res.workloads), 1)
        ctr = res.workloads[0].container
        self.assertEqual(ctr.ext.get("env"), {"ASCEND_RT_VISIBLE_DEVICES": "0,1", "MINDIE_ROLE": "prefill"})
        self.assertIn(f"k8s:{hcu_res}:0", ctr.allocated_devices)
        self.assertIn(f"k8s:{mig_res}:0", ctr.allocated_devices)

        triton_inst = analyze_inference_process(
            node_id="nv-01",
            host_ip="10.0.0.1",
            port=8000,
            pid=1234,
            process_name="tritonserver",
            raw_cmdline=["tritonserver", "--http-port=8000", "--metrics-port=8002"],
        )

        def fake_http(url: str, timeout: float) -> tuple[int, str]:
            if url.endswith("/v2/health/ready"):
                return 200, "OK"
            if ":8002/metrics" in url:
                return 200, "nv_inference_request_success 42\n"
            return 404, "not found"

        probed = _probe_instance_endpoints(triton_inst, "10.0.0.1", fake_http)
        self.assertEqual(probed.health_status, "healthy")
        self.assertTrue(any(ep.kind == "health" and ep.path == "/v2/health/ready" for ep in probed.endpoints))
        metrics_eps = [ep for ep in probed.endpoints if ep.kind == "metrics"]
        self.assertEqual(len(metrics_eps), 1)
        self.assertEqual(metrics_eps[0].port, 8002)
        self.assertEqual(metrics_eps[0].metrics_format, "trtllm")

    def test_vllm_v1_prefix_cache_query_weighted_aggregation_and_ascend_arch(self) -> None:
        from unittest import mock

        from inferbench.adapters.collectors.engine_prom import aggregate_engine_metrics
        from inferbench.domain import Arch

        # vLLM v1 instances emitting prefix_cache_hits/queries without prompt_tokens_total
        snap_1 = parse_prometheus_text(
            "vllm:prefix_cache_hits_total 900\nvllm:prefix_cache_queries_total 1000\n"
        )
        snap_2 = parse_prometheus_text(
            "vllm:prefix_cache_hits_total 10\nvllm:prefix_cache_queries_total 100\n"
        )
        by_key = {"v1-a": snap_1, "v1-b": snap_2}
        with mock.patch(
            "inferbench.adapters.collectors.engine_prom.fetch_engine_metrics",
            side_effect=lambda url, **kw: by_key[url],
        ):
            agg = aggregate_engine_metrics(("v1-a", "v1-b"))
        # Query-weighted: (900 + 10) / (1000 + 100) = 910 / 1100 = 0.8273 (not unweighted 0.5)
        self.assertAlmostEqual(agg.cache_hit_rate or 0.0, 0.8273, places=3)

        runner = FakeCommandRunner(
            {
                ("npu-smi", "info"): CommandResult(
                    argv=("npu-smi", "info"),
                    returncode=0,
                    stdout="| 0 910B3 | OK | 45 110.2 | 0000:C1:00.0 | 85 1200 / 15000 32768 / 65536 |\n",
                    stderr="",
                )
            }
        )
        with mock.patch("platform.machine", return_value="x86_64"):
            self.assertEqual(AscendCollector(runner, driver_bin="npu-smi").capabilities().arch, Arch.X86_64)
        with mock.patch("platform.machine", return_value="aarch64"):
            self.assertEqual(AscendCollector(runner, driver_bin="npu-smi").capabilities().arch, Arch.AARCH64)

    def test_preflight_captures_timestamped_kfd_oom_and_redacts(self) -> None:
        dmesg_out = (
            "[Tue Dec 30 09:00:01 2026] benign unrelated kernel message\n"
            "[Tue Dec 30 10:15:22 2026] Memory cgroup out of memory: Killed process 8812 (python3) Bearer secret_tok_9876543210\n"
            "[Tue Dec 30 10:15:23 2026] kfd kfd: amdgpu: Process 8812 evicted queues due to memory pressure\n"
            "[Tue Dec 30 10:15:24 2026] hycu 0000:c1:00.0: ring gfx_0.0.0 timeout, triggering GPU reset\n"
        )
        runner = FakeCommandRunner(
            {
                ("dmesg", "-T", "--level=warn,err,crit,alert,emerg"): CommandResult(
                    argv=("dmesg", "-T", "--level=warn,err,crit,alert,emerg"),
                    returncode=0,
                    stdout=dmesg_out,
                    stderr="",
                ),
            }
        )
        with tempfile.TemporaryDirectory() as td:
            tar_path = HygonCollector(runner).preflight(node_id="node-sim-1", output_dir=Path(td))
            with tarfile.open(tar_path, "r:gz") as tar:
                kerr = tar.extractfile("node-sim-1_raw/kernel_hw_errors.txt").read().decode("utf-8")  # type: ignore[union-attr]
        self.assertNotIn("benign unrelated", kerr)
        self.assertNotIn("secret_tok_9876543210", kerr)
        self.assertIn("***REDACTED***", kerr)
        self.assertIn("[Tue Dec 30 10:15:22 2026]", kerr)
        self.assertIn("Memory cgroup out of memory", kerr)
        self.assertIn("kfd kfd: amdgpu: Process 8812 evicted", kerr)
        self.assertIn("hycu 0000:c1:00.0: ring gfx_0.0.0 timeout", kerr)


if __name__ == "__main__":
    unittest.main()
