"""Contract tests for the local K8s simulator mock SMI commands."""

from __future__ import annotations

import unittest
from pathlib import Path

from inferbench.adapters.collectors import AscendCollector, HygonCollector
from inferbench.adapters.runner import SubprocessCommandRunner

ROOT = Path(__file__).resolve().parents[2]
K8S_DIR = ROOT / "deploy" / "k8s"


class TestK8sMockSmi(unittest.TestCase):
    def setUp(self) -> None:
        self.runner = SubprocessCommandRunner()
        self.hy_smi = K8S_DIR / "mock_hy_smi.py"
        self.npu_smi = K8S_DIR / "mock_npu_smi.py"

    def test_hygon_mock_is_healthy_through_the_real_collector(self) -> None:
        collector = HygonCollector(self.runner, driver_bin=str(self.hy_smi))
        caps = collector.capabilities()
        self.assertEqual((caps.card_count, caps.card_model), (8, "Hygon BW1100"))
        self.assertAlmostEqual(caps.hbm_per_card_gib, 144.0, places=1)
        sample = collector.collect(node_id="NODE-0")
        self.assertEqual(sample.collector_status, "ok")
        self.assertEqual(sample.collector_error, "")
        self.assertEqual(len(sample.cards), 8)
        self.assertIsNotNone(sample.hbm_peak_pct)
        self.assertGreater(sample.hbm_peak_pct or 0.0, 0.0)
        self.assertIsNotNone(sample.card_temp_max_c)
        self.assertIsNotNone(sample.card_power_total_w)
        self.assertTrue(sample.hw_health_ok)

    def test_ascend_mock_is_healthy_through_the_real_collector(self) -> None:
        collector = AscendCollector(self.runner, driver_bin=str(self.npu_smi))
        caps = collector.capabilities()
        self.assertEqual((caps.card_count, caps.card_model), (8, "Ascend 910B3"))
        self.assertAlmostEqual(caps.hbm_per_card_gib, 64.0, places=1)
        sample = collector.collect(node_id="NODE-6")
        self.assertEqual(sample.collector_status, "ok")
        self.assertEqual(sample.collector_error, "")
        self.assertEqual(len(sample.cards), 8)
        self.assertIsNotNone(sample.hbm_peak_pct)
        self.assertGreater(sample.hbm_peak_pct or 0.0, 0.0)
        self.assertIsNotNone(sample.card_temp_max_c)
        self.assertIsNotNone(sample.card_power_total_w)
        self.assertTrue(sample.hw_health_ok)

    def test_mock_smi_answers_topology_queries(self) -> None:
        hy_topo = self.runner.run((str(self.hy_smi), "--showtopo"), timeout_sec=5.0)
        self.assertTrue(hy_topo.ok)
        self.assertIn("XGMI", hy_topo.stdout)
        asc_topo = self.runner.run((str(self.npu_smi), "info", "-t", "topo"), timeout_sec=5.0)
        self.assertTrue(asc_topo.ok)
        self.assertIn("HCCS", asc_topo.stdout)

    def test_simulation_image_wires_both_mock_commands_for_every_agent(self) -> None:
        dockerfile = (K8S_DIR / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("COPY deploy/k8s/mock_hy_smi.py /opt/inferbench/mock-tools/hy-smi", dockerfile)
        self.assertIn("COPY deploy/k8s/mock_npu_smi.py /opt/inferbench/mock-tools/npu-smi", dockerfile)
        manifest = (K8S_DIR / "inferbench-local-k8s.yaml").read_text(encoding="utf-8")
        self.assertEqual(manifest.count("name: INFERBENCH_HY_SMI_BIN"), 8)
        self.assertEqual(manifest.count("name: INFERBENCH_NPU_SMI_BIN"), 8)
        self.assertEqual(manifest.count("/opt/inferbench/mock-tools/hy-smi"), 8)
        self.assertEqual(manifest.count("/opt/inferbench/mock-tools/npu-smi"), 8)
        self.assertEqual(manifest.count("- name: local-model-mock"), 8)
        self.assertIn('inferbench.io/model: "DeepSeek-V4-Flash"', manifest)


if __name__ == "__main__":
    unittest.main()
