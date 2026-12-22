"""Wave 7 tests: offline analysis parity (IntelSandboxScorer, S0Auditor AST/ab-plan, TPQualityTriage archive)."""

from __future__ import annotations

import io
import json
import tarfile
import tempfile
import unittest
from pathlib import Path

from inferbench.adapters.analysis.intel_scorer import IntelSandboxScorer
from inferbench.adapters.analysis.s0_auditor import S0Auditor
from inferbench.adapters.analysis.tp_quality_triage import TPQualityTriageEngine


class TestWave7Parity(unittest.TestCase):
    def test_intel_scorer_five_dimensions(self) -> None:
        records = [
            {"dimension": "general", "answer": "The answer is 42.", "expected": "42"},
            {
                "dimension": "agentic",
                "answer": json.dumps({"name": "get_weather", "arguments": {"city": "Seoul"}}),
                "expected": {"name": "get_weather", "arguments": {"city": "Seoul"}},
            },
            {
                "dimension": "multineedle",
                "answer": "Key A is alpha-99 and Key B is beta-77.",
                "needles": ["alpha-99", "beta-77"],
            },
            {"dimension": "parity", "exact_match": True, "max_logprob_diff": 0.01},
            {
                "dimension": "coding",
                "answer": "```python\ndef add(a, b):\n    return a + b\n```",
                "tests": "assert add(2, 3) == 5",
            },
        ]
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / "intel_5d.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tar:
                data = ("\n".join(json.dumps(r) for r in records) + "\n").encode("utf-8")
                info = tarfile.TarInfo(name="intel_raw/results.jsonl")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))

            res = IntelSandboxScorer().score_intel_bundle(tar_path)
            self.assertEqual(res["total"], 5)
            self.assertEqual(res["passed"], 5)
            self.assertEqual(res["pass_rate"], 1.0)
            self.assertEqual(res["parity_mismatches"], 0)
            self.assertEqual(res["max_logprob_diff"], 0.01)

    def test_s0_auditor_dspark_ast_and_emit_ab_plan(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / "node-4_raw.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tar:
                src = b"depth = 5\n"
                info = tarfile.TarInfo(name="node-4_raw/dspark_tp.py")
                info.size = len(src)
                tar.addfile(info, io.BytesIO(src))

            auditor = S0Auditor()
            audit = auditor.audit_preflight_tar(tar_path)
            self.assertTrue(any("dspark_tp AST" in w for w in audit["warnings"]))
            ab = auditor.emit_ab_plan(audit)
            self.assertEqual(ab["baseline_2xtp4"]["total_concurrency"], 10)
            self.assertEqual(ab["candidate_1xtp8"]["total_concurrency"], 10)

    def test_tp_quality_triage_probe_archive(self) -> None:
        records = [
            {"max_logprob_diff": 0.12, "tag_leak_flag": True},
            {"suite": "niah", "passed": False},
            {"suite": "niah", "passed": True},
        ]
        with tempfile.TemporaryDirectory() as td:
            tar_path = Path(td) / "tp_probe.tar.gz"
            with tarfile.open(tar_path, "w:gz") as tar:
                data = ("\n".join(json.dumps(r) for r in records) + "\n").encode("utf-8")
                info = tarfile.TarInfo(name="probe/records.jsonl")
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))

            res = TPQualityTriageEngine().triage_probe_archive(tar_path)
            self.assertEqual(res["status"], "ISSUES_FOUND")
            self.assertTrue(any("H1_LOGPROB_DRIFT" in f for f in res["findings"]))
            self.assertTrue(any("H2_TEMPLATE_OR_REASONING_LEAK" in f for f in res["findings"]))
            self.assertTrue(any("H4_LONG_CONTEXT_ATTENTION_DEGRADATION" in f for f in res["findings"]))


if __name__ == "__main__":
    unittest.main()
