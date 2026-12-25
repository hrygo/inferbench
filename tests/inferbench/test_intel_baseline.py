from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path

from inferbench.adapters.loadgen.profiles.intel import _BUILTIN_SUITE
from inferbench.adapters.loadgen.profiles.intel_bank import INTEL_SUITE_VERSION, build_intel_bank
from inferbench.domain.intelligence import INTEL_UNIFIED_SOURCE_SUITE

BASELINE_DIR = Path(__file__).resolve().parents[2] / "docs" / "architecture" / "inference-optimization"


def _load_baseline() -> dict:
    return json.loads((BASELINE_DIR / "intel-baseline.json").read_text(encoding="utf-8"))


def test_intel_baseline_locks_unified_500_question_bank() -> None:
    baseline = _load_baseline()
    bank = build_intel_bank(_BUILTIN_SUITE, question_set="full")
    canonical = json.dumps(
        bank,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(canonical).hexdigest()

    assert baseline["schema"] == "inferbench.intelligence-baseline.v1"
    assert baseline["status"] == "active"
    assert baseline["question_bank"]["id"] == INTEL_UNIFIED_SOURCE_SUITE
    assert baseline["question_bank"]["version"] == INTEL_SUITE_VERSION
    assert baseline["question_bank"]["count"] == len(bank) == 500
    assert baseline["question_bank"]["content_sha256"] == digest
    assert baseline["evaluation"]["scorer_version"] == "v2.4"
    assert baseline["evaluation"]["thinking_budget"] == 256
    assert baseline["result"]["passed"] == 456
    assert baseline["result"]["total"] == 500
    assert baseline["result"]["pass_rate"] == 0.912
    assert baseline["result"]["intel_score"] == 91.2
    assert baseline["result"]["verdict"] == "WARN"
    assert baseline["result"]["http_ok_count"] == 500
    assert baseline["result"]["truncated_count"] == 0
    assert baseline["result"]["empty_content_count"] == 0
    assert baseline["result"]["think_tag_leak_count"] == 0

    for section_name, expected_size in (
        ("dimensions", 8),
        ("difficulty_breakdown", 4),
        ("graders", 7),
        ("categories", 40),
    ):
        section = baseline[section_name]
        assert len(section) == expected_size
        assert sum(int(item["total"]) for item in section.values()) == 500
        assert sum(int(item["passed"]) for item in section.values()) == 456


def test_intel_baseline_case_results_are_complete_and_body_free() -> None:
    baseline = _load_baseline()
    csv_path = BASELINE_DIR / baseline["question_bank"]["case_results"]
    with csv_path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle)
        assert reader.fieldnames == [
            "case_id",
            "dimension",
            "category",
            "difficulty",
            "grader_type",
            "passed",
            "http_ok",
            "truncated",
            "finish_reason",
            "completion_tokens",
            "reasoning_tokens",
            "elapsed_sec",
        ]
        rows = list(reader)

    assert len(rows) == 500
    assert [row["case_id"] for row in rows] == [f"intel_{index:03d}" for index in range(1, 501)]
    assert sum(int(row["passed"]) for row in rows) == baseline["result"]["passed"]
    assert all(row["http_ok"] == "1" for row in rows)
    assert all(row["truncated"] == "0" for row in rows)

    report = (BASELINE_DIR / "intel-baseline.md").read_text(encoding="utf-8")
    assert "intel-500-qwen4-omlx-20261222" in report
    assert "456/500" in report
