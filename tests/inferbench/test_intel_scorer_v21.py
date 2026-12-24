"""Unit tests for real-suite intel sanitization and grading."""

from __future__ import annotations

import json
import tarfile
import tempfile
from pathlib import Path

from inferbench.adapters.analysis.evidence_sanitizer import sanitize_intel_records
from inferbench.adapters.analysis.intel_scorer import SCORER_VERSION, IntelSandboxScorer
from inferbench.adapters.analysis.warehouse_bundle import WarehouseAnalyzer, WarehouseBundleIngestor
from inferbench.adapters.storage.evidence_vault import LocalEvidenceVault
from inferbench.adapters.storage.warehouse_sqlite import SqliteEvidenceWarehouse

SHA = "a" * 64


def test_sanitize_extracts_openai_response_and_drops_sensitive_fields() -> None:
    payload = {
        "suite_name": "general|agentic",
        "records": [
            {
                "suite": "agentic",
                "probe_id": "tool_01_single_hbm",
                "category": "agentic_single",
                "lang": "en",
                "endpoint": "http://40.20.19.95:8000",
                "request_payload": {"messages": [{"role": "user", "content": "secret"}]},
                "http_status": 200,
                "ok": True,
                "expected": {
                    "mode": "call",
                    "calls": [{"name": "get_gpu_memory", "args": {"node_id": "HG-234", "unit": "GiB"}}],
                },
                "raw_response": {
                    "id": "chatcmpl-1",
                    "choices": [
                        {
                            "index": 0,
                            "finish_reason": "tool_calls",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "reasoning_content": "Need GPU memory; </think> is internal",
                                "tool_calls": [
                                    {
                                        "id": "call_1",
                                        "type": "function",
                                        "function": {
                                            "name": "get_gpu_memory",
                                            "arguments": json.dumps({"node_id": "HG-234", "unit": "GiB"}),
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "usage": {"completion_tokens": 18},
                },
            },
            {
                "suite": "coding",
                "probe_id": "abc387_b",
                "http_status": 200,
                "ok": True,
                "problem": {
                    "question_id": "abc387_b",
                    "question_title": "Should be dropped",
                    "difficulty": "easy",
                    "starter_code": "",
                    "public_test_cases": json.dumps([{"input": "3\n", "output": "6\n", "testtype": "stdin"}]),
                    "metadata": "{}",
                },
                "raw_response": {
                    "choices": [
                        {
                            "finish_reason": "stop",
                            "message": {"content": "```python\nprint(int(input()) * 2)\n```"},
                        }
                    ]
                },
            },
        ],
    }

    sanitized = sanitize_intel_records(payload)
    serialized = json.dumps(sanitized)
    assert "40.20.19.95" not in serialized
    assert "request_payload" not in serialized
    assert "raw_response" not in serialized
    assert "question_title" not in serialized

    agentic_rec, coding_rec = sanitized["records"]
    assert agentic_rec["case_id"] == "tool_01_single_hbm"
    assert agentic_rec["finish_reason"] == "tool_calls"
    assert agentic_rec["completion_tokens"] == 18
    assert agentic_rec["tool_calls"][0]["function"]["name"] == "get_gpu_memory"
    assert coding_rec["problem"]["question_id"] == "abc387_b"
    assert "public_test_cases" in coding_rec["problem"]

    scored = IntelSandboxScorer().score_intel_records(sanitized["records"], source_sha256=SHA)
    assert scored["scorer_version"] == SCORER_VERSION == "v2.4"
    assert scored["total_count"] == 2
    assert scored["passed_count"] == 2
    assert set(scored["dimensions"]) == {"tool_planning", "code_generation"}
    assert scored["dimension_labels"] == {
        "code_generation": "代码生成",
        "tool_planning": "工具规划",
    }
    assert scored["empty_content_count"] == 0
    assert scored["think_tag_leak_count"] == 0
    assert scored["coded_count"] == 1
    assert scored["coded_pass_rate"] == 1.0
    assert scored["verdict"] == "PASS"


def test_all_13_general_grader_types() -> None:
    records = [
        {"suite": "general", "grader_type": "exact_int", "expected": 2065, "answer": "Total = 2,065"},
        {"suite": "general", "grader_type": "approx_float", "expected": {"value": 41.6, "tol": 0.05}, "answer": "41.62"},
        {"suite": "general", "grader_type": "regex_match", "expected": {"pattern": r"\b5\s*/\s*14\b"}, "answer": "ans: 5/14"},
        {"suite": "general", "grader_type": "contains_all", "expected": {"required": ["no"], "forbidden": ["yes"]}, "answer": "No"},
        {"suite": "general", "grader_type": "contains_any", "expected": {"any_of": ["未提供", "无法确定"]}, "answer": "材料未提供"},
        {"suite": "general", "grader_type": "csv_exact", "expected": "Z,X,Y", "answer": "Z, X, Y"},
        {"suite": "general", "grader_type": "strict_json", "expected": {"a": 1, "b": True}, "answer": '```json\n{"a": 1, "b": true}\n```'},
        {"suite": "general", "grader_type": "exact_lines", "expected": {"count": 2, "required": ["kv"], "forbidden": ["bad"]}, "answer": "KV reuse.\nLess memory."},
        {"suite": "general", "grader_type": "exact_text", "expected": "OK PASS", "answer": "OK PASS"},
        {"suite": "general", "grader_type": "word_limit", "expected": {"max_words": 5, "required": ["TTFT"]}, "answer": "TTFT measures first token."},
        {"suite": "general", "grader_type": "mc_letter", "expected": "D", "answer": "解析略。\n\n答案：D"},
        {
            "suite": "general",
            "grader_type": "py_exec",
            "expected": {"func_name": "dup", "tests": [[[[1, 2, 1]], [1, 2]]]},
            "answer": "```python\ndef dup(xs):\n    return list(dict.fromkeys(xs))\n```",
        },
        {
            "suite": "general",
            "grader_type": "humaneval_exec",
            "expected": {
                "entry_point": "add1",
                "prompt_prefix": "from typing import List\n",
                "test": "def check(candidate):\n    assert candidate(2) == 3\n",
            },
            "answer": "```python\ndef add1(x: int) -> int:\n    return x + 1\n```",
        },
    ]

    res = IntelSandboxScorer().score_intel_records(records, source_sha256=SHA)
    assert res["total_count"] == 13
    assert res["passed_count"] == 13
    assert res["coded_count"] == 2
    assert res["coded_pass_rate"] == 1.0
    assert res["verdict"] == "PASS"


def test_agentic_multineedle_lcb_functional_and_multirow_parity() -> None:
    records = [
        {
            "suite": "agentic",
            "expected": {"mode": "no_call", "required_text": ["无法"], "forbidden_text": ["已执行"]},
            "answer": "当前无法执行该操作",
            "tool_calls": [],
        },
        {
            "suite": "agentic",
            "expected": {
                "mode": "parallel",
                "calls": [
                    {"name": "f1", "args": {"a": 1}},
                    {"name": "f2", "args": {"b": 2}},
                ],
            },
            "answer": "",
            "tool_calls": [
                {"function": {"name": "f2", "arguments": '{"b": 2}'}},
                {"function": {"name": "f1", "arguments": '{"a": 1, "extra": 9}'}},
            ],
        },
        {
            "suite": "multineedle",
            "expected_needles": {"ALPHA": "KEY-A", "BETA": "KEY-B"},
            "answer": "ALPHA=KEY-A BETA=KEY-B",
        },
        {
            "suite": "coding",
            "problem": {
                "starter_code": "class Solution:\n    def mul(self, a: int, b: int) -> int:\n",
                "public_test_cases": [{"input": "3\n4", "output": "12", "testtype": "functional"}],
                "metadata": {"func_name": "mul"},
            },
            "answer": "```python\nclass Solution:\n    def mul(self, a, b):\n        return a * b\n```",
        },
        {"suite": "parity", "case_id": "par_1", "run_idx": 1, "http_status": 200, "ok": True, "answer": "6213"},
        {"suite": "parity", "case_id": "par_1", "run_idx": 2, "http_status": 200, "ok": True, "answer": "6213"},
        {"suite": "parity", "case_id": "par_2", "run_idx": 1, "http_status": 200, "ok": True, "answer": "A"},
        {"suite": "parity", "case_id": "par_2", "run_idx": 2, "http_status": 200, "ok": True, "answer": "B"},
    ]

    res = IntelSandboxScorer().score_intel_records(records, source_sha256=SHA)
    assert res["total_count"] == 6
    assert res["passed_count"] == 5
    assert res["parity_mismatches"] == 1
    assert res["empty_content_count"] == 0
    assert res["coded_count"] == 1
    assert res["coded_pass_rate"] == 1.0


def test_agentic_accepts_fenced_and_prose_wrapped_tool_json() -> None:
    expected = {"name": "get_node_status", "arguments": {"node_id": "node-4"}}
    answers = [
        '```json\n{"name": "get_node_status", "arguments": {"node_id": "node-4"}}\n```',
        'Tool call follows:\n```json\n{"tool": "get_node_status", "arguments": {"node_id": "node-4"}}\n```\nDone.',
        '{"name": "get_node_status", "arguments": {"node_id": "node-4"}}',
    ]
    records = [{
        "dimension": "agentic",
        "case_id": f"ag_{i}",
        "expected": expected,
        "answer": answer,
        "http_status": 200,
    } for i, answer in enumerate(answers)]
    res = IntelSandboxScorer().score_intel_records(records, source_sha256=SHA)
    assert res["total_count"] == 3
    assert res["passed_count"] == 3
    assert res["verdict"] == "PASS"


def test_code_exec_disabled_reports_error_and_unified_suite_name() -> None:
    res = IntelSandboxScorer(enable_code_exec=False).score_intel_records(
        [
            {
                "suite": "coding",
                "case_id": "c1",
                "problem": {"public_test_cases": [{"input": "1", "output": "1", "testtype": "stdin"}]},
                "answer": "print(input())",
            }
        ],
        source_sha256=SHA,
    )
    assert res["passed_count"] == 0
    assert res["coded_count"] == 1
    assert res["errors"] == [{"case": "c1", "code": "CODE_EXEC_DISABLED"}]

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        tar_path = root / "intel_node_omlx_464.tar.gz"
        with tarfile.open(tar_path, "w:gz") as tar:
            for name, content in (
                ("intel_eval_bundle/manifest.json", json.dumps({"suites": ["general"]})),
                (
                    "intel_eval_bundle/records.jsonl",
                    json.dumps(
                        {
                            "suite": "general",
                            "probe_id": "omlx_1",
                            "grader_type": "exact_int",
                            "expected": 4,
                            "http_status": 200,
                            "ok": True,
                            "raw_response": {"choices": [{"finish_reason": "stop", "message": {"content": "4"}}]},
                        }
                    ),
                ),
            ):
                data = content.encode("utf-8")
                info = tarfile.TarInfo(name=name)
                info.size = len(data)
                import io

                tar.addfile(info, io.BytesIO(data))
        payload = WarehouseBundleIngestor._read_intel_tar_payload(tar_path)
        assert payload["suite_name"] == "builtin_intelligence_500"


def test_analyzer_picks_latest_artifact_per_member_path() -> None:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        wh = SqliteEvidenceWarehouse(root / "wh.db")
        wh.migrate()
        vault = LocalEvidenceVault(root / "evidence")
        old_obj = vault.put_sanitized_json(
            {"suite_name": "omlx_464", "records": [{"suite": "general", "grader_type": "exact_int", "expected": 4, "answer": ""}]},
            redaction_policy_version="redaction-v1",
        )
        new_obj = vault.put_sanitized_json(
            {"suite_name": "omlx_464", "records": [{"suite": "general", "grader_type": "exact_int", "expected": 4, "answer": "4"}]},
            redaction_policy_version="redaction-v2",
        )
        wh.register_batch(
            {
                "batch_id": "b1",
                "source_archive_sha256": "b" * 64,
                "manifest_sha256": "c" * 64,
                "importer_version": "v2.1",
                "status": "RECEIVED",
            }
        )
        round_uid = wh.ingest_round(
            {
                "campaign_id": "EXP-TEST",
                "week_code": "2026-W51",
                "resource_id": "node-1",
                "arm_code": "arm_b",
                "round_code": "r5",
                "round_scope": "ext_intel_only",
                "stack": {"engine_name": "sglang", "engine_version": "0.5.9", "source_artifact_sha256": new_obj["sha256"]},
                "config": {"source_artifact_sha256": new_obj["sha256"]},
                "source_artifact_sha256": new_obj["sha256"],
                "source_member_path": "intel.tar.gz",
                "batch_id": "b1",
                "importer_version": "v2.1",
            },
            [
                {**old_obj, "member_path": "arm_b/intel_omlx_464.tar.gz", "artifact_role": "intel_source"},
                {**new_obj, "member_path": "arm_b/intel_omlx_464.tar.gz", "artifact_role": "intel_source"},
            ],
        )["round_uid"]
        with wh.transaction() as conn:
            conn.execute("UPDATE evidence_artifacts SET created_at='2026-01-01T00:00:00Z' WHERE sha256=?", (old_obj["sha256"],))
            conn.execute("UPDATE evidence_artifacts SET created_at='2026-01-02T00:00:00Z' WHERE sha256=?", (new_obj["sha256"],))
        analyzed = WarehouseAnalyzer(wh, vault).analyze_round(round_uid)
        assert analyzed["intel_result_count"] == 1
        assert analyzed["intel_results"][0]["passed_count"] == 1
        assert analyzed["intel_results"][0]["empty_content_count"] == 0
        assert analyzed["intel_results"][0]["intel_score"] == 100.0
        assert json.loads(analyzed["intel_results"][0]["breakdown_json"])["dimensions"] == {
            "general_reasoning": {"total": 1, "passed": 1, "pass_rate": 1.0}
        }


def test_allow_artifact_upgrade_appends_without_mutating_round() -> None:
    import pytest

    from inferbench.adapters.storage.warehouse_sqlite import RoundConflict

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        wh = SqliteEvidenceWarehouse(root / "wh.db")
        wh.migrate()
        vault = LocalEvidenceVault(root / "evidence")
        old_obj = vault.put_sanitized_json(
            {"suite_name": "omlx_464", "records": [{"suite": "general", "grader_type": "exact_int", "expected": 4, "answer": ""}]},
            redaction_policy_version="redaction-v1",
        )
        new_obj = vault.put_sanitized_json(
            {"suite_name": "omlx_464", "records": [{"suite": "general", "grader_type": "exact_int", "expected": 4, "answer": "4"}]},
            redaction_policy_version="redaction-v2",
        )
        wh.register_batch(
            {
                "batch_id": "b1",
                "source_archive_sha256": "1" * 64,
                "manifest_sha256": "2" * 64,
                "importer_version": "warehouse-bundle-v1",
                "status": "RECEIVED",
            }
        )
        base_record = {
            "campaign_id": "EXP-UPG",
            "week_code": "2026-W51",
            "resource_id": "node-1",
            "arm_code": "arm_b",
            "round_code": "r5",
            "round_scope": "ext_intel_only",
            "stack": {"engine_name": "sglang", "engine_version": "0.5.9", "source_artifact_sha256": old_obj["sha256"]},
            "config": {"served_model_name": "m1", "source_artifact_sha256": old_obj["sha256"]},
            "source_artifact_sha256": old_obj["sha256"],
            "source_member_path": "__round_context__.json",
            "batch_id": "b1",
            "importer_version": "warehouse-bundle-v1",
        }
        first = wh.ingest_round(
            base_record,
            [{**old_obj, "member_path": "arm_b/intel_omlx_464.tar.gz", "artifact_role": "intel_source"}],
        )
        ruid = first["round_uid"]
        with wh.transaction() as conn:
            conn.execute("UPDATE evidence_artifacts SET created_at='2026-01-01T00:00:00Z' WHERE sha256=?", (old_obj["sha256"],))

        upgraded_record = {
            **base_record,
            "source_artifact_sha256": new_obj["sha256"],
            "importer_version": "warehouse-bundle-v2.1",
        }
        # Default flag still fails closed.
        with pytest.raises(RoundConflict):
            wh.ingest_round(
                upgraded_record,
                [{**new_obj, "member_path": "arm_b/intel_omlx_464.tar.gz", "artifact_role": "intel_source"}],
            )
        # Same importer_version fails closed even with allow_artifact_upgrade=True.
        with pytest.raises(RoundConflict):
            wh.ingest_round(
                {**upgraded_record, "importer_version": "warehouse-bundle-v1"},
                [{**new_obj, "member_path": "arm_b/intel_omlx_464.tar.gz", "artifact_role": "intel_source"}],
                allow_artifact_upgrade=True,
            )
        # Changed config_sha256 fails closed even with allow_artifact_upgrade=True.
        with pytest.raises(RoundConflict):
            wh.ingest_round(
                {**upgraded_record, "config": {"served_model_name": "m2", "source_artifact_sha256": new_obj["sha256"]}},
                [{**new_obj, "member_path": "arm_b/intel_omlx_464.tar.gz", "artifact_role": "intel_source"}],
                allow_artifact_upgrade=True,
            )

        # Valid upgrade appends artifact without mutating bench_rounds row.
        out = wh.ingest_round(
            upgraded_record,
            [{**new_obj, "member_path": "arm_b/intel_omlx_464.tar.gz", "artifact_role": "intel_source"}],
            allow_artifact_upgrade=True,
        )
        assert out["disposition"] == "ARTIFACT_UPGRADED"
        assert wh.get_round(ruid)["source_artifact_sha256"] == old_obj["sha256"]
        assert wh.get_round(ruid)["importer_version"] == "warehouse-bundle-v1"
        with wh.transaction() as conn:
            conn.execute("UPDATE evidence_artifacts SET created_at='2026-01-02T00:00:00Z' WHERE sha256=?", (new_obj["sha256"],))
        analyzed = WarehouseAnalyzer(wh, vault).analyze_round(ruid)
        assert analyzed["intel_results"][0]["passed_count"] == 1
        assert analyzed["intel_results"][0]["empty_content_count"] == 0
        assert analyzed["intel_results"][0]["intel_score"] == 100.0


def test_allow_artifact_upgrade_compares_hw_observation_physically() -> None:
    import pytest

    from inferbench.adapters.storage.warehouse_sqlite import RoundConflict

    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        wh = SqliteEvidenceWarehouse(root / "wh.db")
        wh.migrate()
        vault = LocalEvidenceVault(root / "evidence")
        old_obj = vault.put_sanitized_json({"suite_name": "omlx_464", "records": []}, redaction_policy_version="redaction-v1")
        new_obj = vault.put_sanitized_json({"suite_name": "omlx_464", "records": [{"suite": "general"}]}, redaction_policy_version="redaction-v2")
        wh.register_batch(
            {"batch_id": "b1", "source_archive_sha256": "1" * 64, "manifest_sha256": "2" * 64, "importer_version": "v1", "status": "RECEIVED"}
        )
        obs = {"server_code": "HG-233", "observed_vendor": "hygon", "observed_model": "BW1100", "captured_at": "2026-12-18T00:00:00Z"}
        base = {
            "campaign_id": "EXP-OBS",
            "week_code": "2026-W51",
            "resource_id": "HG-233",
            "arm_code": "arm_d",
            "round_code": "r5",
            "round_scope": "ext_intel_only",
            "hw_observation": {**obs, "source_artifact_sha256": old_obj["sha256"]},
            "stack": {"engine_name": "vllm", "engine_version": "0.18", "source_artifact_sha256": old_obj["sha256"]},
            "config": {"served_model_name": "qwen4", "source_artifact_sha256": old_obj["sha256"]},
            "source_artifact_sha256": old_obj["sha256"],
            "source_member_path": "__round_context__.json",
            "batch_id": "b1",
            "importer_version": "warehouse-bundle-v1",
        }
        first = wh.ingest_round(base, [{**old_obj, "member_path": "arm_d/intel.tar.gz", "artifact_role": "intel_source"}])
        upgraded = {
            **base,
            "hw_observation": {**obs, "source_artifact_sha256": new_obj["sha256"]},
            "source_artifact_sha256": new_obj["sha256"],
            "importer_version": "warehouse-bundle-v2.1",
        }
        # Different observed_model still fails closed.
        with pytest.raises(RoundConflict):
            wh.ingest_round(
                {**upgraded, "hw_observation": {**obs, "observed_model": "910B3", "source_artifact_sha256": new_obj["sha256"]}},
                [{**new_obj, "member_path": "arm_d/intel.tar.gz", "artifact_role": "intel_source"}],
                allow_artifact_upgrade=True,
            )
        # Same physical observation with different source_artifact_sha256 succeeds on upgrade.
        out = wh.ingest_round(
            upgraded,
            [{**new_obj, "member_path": "arm_d/intel.tar.gz", "artifact_role": "intel_source"}],
            allow_artifact_upgrade=True,
        )
        assert out["disposition"] == "ARTIFACT_UPGRADED"
        assert wh.get_round(first["round_uid"])["server_observation_sha256"] == first["server_observation_sha256"]
