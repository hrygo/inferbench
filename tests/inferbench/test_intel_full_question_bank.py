"""Exhaustive validation of the 500-question built-in intelligence bank."""

from __future__ import annotations

import ast
import csv
import json
import re
import tarfile
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from inferbench.adapters.analysis.evidence_sanitizer import sanitize_intel_records
from inferbench.adapters.analysis.intel_graders import grade_general_item
from inferbench.adapters.analysis.intel_scorer import IntelSandboxScorer
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles.intel import (
    _BUILTIN_SUITE,
    build_intel_requests,
)
from inferbench.adapters.loadgen.profiles.intel_bank import (
    INTEL_FULL_QUESTION_COUNT,
    INTEL_FULL_SUITE_VERSION,
    build_intel_bank,
    load_imported_questions,
)
from inferbench.domain import LoadGenEngine, LoadMode, StageSpec
from inferbench.domain.intelligence import (
    INTEL_DIMENSION_LABELS,
    INTEL_DIMENSIONS,
    INTEL_SOURCE_SUITE_LABELS,
    INTEL_UNIFIED_SOURCE_SUITE,
    normalize_intel_dimension,
)

SHA = "c" * 64
_ALLOWED_HUMANEVAL_IMPORTS = {"copy", "math", "random", "string"}
_DETERMINISTIC_GRADERS = {
    "mc_letter",
    "exact_int",
    "approx_float",
    "exact_text",
    "strict_json",
}


def _full_bank() -> list[dict[str, Any]]:
    return build_intel_bank(_BUILTIN_SUITE, question_set="full")


def _stage_spec(
    *,
    num_requests: int = 30,
    question_set: str | None = None,
    dimensions: list[str] | str | None = None,
    dataset_path: str | None = None,
) -> StageSpec:
    extra_params: dict[str, Any] = {}
    if question_set is not None:
        extra_params["question_set"] = question_set
    if dimensions is not None:
        extra_params["dimensions"] = dimensions
    if dataset_path is not None:
        extra_params["dataset_path"] = dataset_path
    return StageSpec(
        seq_no=1,
        stage_name="intel_full",
        node_id="node-4",
        profile="intel",
        load_mode=LoadMode.REMOTE,
        engine=LoadGenEngine.HTTPX,
        target_urls=("http://127.0.0.1:30000",),
        concurrency=4,
        num_requests=num_requests,
        prompt_tokens=2048,
        max_tokens=512,
        extra_params=extra_params,
    )


def _reference_answer(item: dict[str, Any]) -> str:
    grader = item["grader_type"]
    expected = item["expected"]
    if grader == "mc_letter":
        prefix_text = "答案：" if item["lang"] == "zh" else "Answer: "
        return f"{prefix_text}{expected}"
    if grader == "strict_json":
        return json.dumps(expected, ensure_ascii=False, sort_keys=True)
    if grader == "approx_float":
        return f"{float(expected['value']):.6f}"
    return str(expected)


def test_full_bank_has_500_unique_questions_with_readable_taxonomy() -> None:
    bank = _full_bank()
    assert INTEL_FULL_QUESTION_COUNT == 500
    assert len(bank) == 500
    assert len({item["id"] for item in bank}) == 500
    assert len({item["prompt"] for item in bank}) == 500

    assert Counter(item["grader_type"] for item in bank) == {
        "mc_letter": 200,
        "humaneval_exec": 164,
        "exact_int": 103,
        "exact_text": 10,
        "strict_json": 16,
        "py_exec": 6,
        "approx_float": 1,
    }
    assert Counter(item["dimension"] for item in bank) == {
        "general_reasoning": 6,
        "tool_planning": 8,
        "context_retrieval": 8,
        "deterministic_execution": 8,
        "code_generation": 170,
        "math_word_problems": 100,
        "chinese_subject_knowledge": 100,
        "multidisciplinary_subject_knowledge": 100,
    }
    assert Counter(item["source_suite"] for item in bank) == {INTEL_UNIFIED_SOURCE_SUITE: 500}
    assert Counter(item["source_version"] for item in bank) == {INTEL_FULL_SUITE_VERSION: 500}
    assert Counter(item["lang"] for item in bank) == {"en": 400, "zh": 100}
    assert {item["suite_version"] for item in bank} == {INTEL_FULL_SUITE_VERSION}

    for item in bank:
        assert re.fullmatch(r"intel_\d{3}", item["id"])
        assert item["prompt"]
        assert item["dimension"] in INTEL_DIMENSIONS
        assert item["dimension"] in INTEL_DIMENSION_LABELS
        assert item["source_suite"] in INTEL_SOURCE_SUITE_LABELS
        assert item["category"]
        assert item["difficulty"]
        assert item["grader_type"]
        assert item["source_version"] == INTEL_FULL_SUITE_VERSION
    assert [item["id"] for item in bank] == [f"intel_{i:03d}" for i in range(1, 501)]


def test_imported_questions_are_folded_into_the_unified_bank() -> None:
    bank = load_imported_questions()
    assert len(bank) == 464
    assert Counter(item["source_suite"] for item in bank) == {INTEL_UNIFIED_SOURCE_SUITE: 464}
    assert Counter(item["source_version"] for item in bank) == {INTEL_FULL_SUITE_VERSION: 464}
    assert Counter(item["dimension"] for item in bank) == {
        "code_generation": 164,
        "math_word_problems": 100,
        "chinese_subject_knowledge": 100,
        "multidisciplinary_subject_knowledge": 100,
    }
    assert all(item["category"] for item in bank)


def test_every_question_structure_and_reference_answer_is_unambiguous() -> None:
    bank = _full_bank()
    for item in bank:
        grader = item["grader_type"]
        expected = item["expected"]
        prompt = item["prompt"]
        assert item["category"] not in {"", "other", "unknown", "misc"}
        if grader in _DETERMINISTIC_GRADERS:
            answer = _reference_answer(item)
            ok, reason, coded = grade_general_item(answer, grader, expected)
            assert ok, f"{item['id']}: {reason}"
            assert not coded
            if grader == "mc_letter":
                want = str(expected).strip().upper()
                assert len(want) == 1 and want in "ABCDEFGHIJ"
                assert re.search(rf"(?m)^\s*{want}[.)、]\s+", prompt)
                if item["lang"] == "zh":
                    assert "答案：X" in prompt
                else:
                    assert "Answer: X" in prompt
                wrong = "B" if want == "A" else "A"
                wrong_answer = ("答案：" if item["lang"] == "zh" else "Answer: ") + wrong
                assert not grade_general_item(wrong_answer, grader, expected)[0]
                explanation_only = f"解析中提到了选项 {want}，但没有给出最终选项。\n\n以上。"
                assert not grade_general_item(explanation_only, grader, expected)[0]
                assert not grade_general_item(f"Answer: {want}\n说明还在继续。", grader, expected)[0]
            elif grader == "exact_int":
                target = int(expected)
                wrong = str(target + 1)
                assert not grade_general_item(wrong, grader, expected)[0]
                formatted = f"**{target:,}**"
                assert grade_general_item(formatted, grader, expected)[0]
            elif grader == "approx_float":
                target = float(expected["value"])
                tolerance = float(expected.get("tol", 0.05))
                assert grade_general_item(f"{target + 2 * tolerance:.6f}", grader, expected)[0] is False
            elif grader == "strict_json":
                assert not grade_general_item('{"unexpected": true}', grader, expected)[0]
            elif grader == "exact_text":
                assert not grade_general_item("WRONG_ANSWER", grader, expected)[0]
            continue

        if grader == "py_exec":
            assert isinstance(expected, dict)
            assert re.fullmatch(r"[A-Za-z_]\w*", expected["func_name"])
            assert expected["tests"]
            assert f"def {expected['func_name']}(" in prompt
            for args, _wanted in expected["tests"]:
                assert isinstance(args, list)
            continue

        if grader == "humaneval_exec":
            assert isinstance(expected, dict)
            entry_point = expected["entry_point"]
            test_code = expected["test"]
            prefix = expected["prompt_prefix"]
            combined = prefix + "\n" + test_code
            ast.parse(combined)
            prefix_tree = ast.parse(prefix)
            test_tree = ast.parse(test_code)
            prefix_functions = {
                node.name for node in prefix_tree.body if isinstance(node, ast.FunctionDef)
            }
            test_functions = {
                node.name for node in test_tree.body if isinstance(node, ast.FunctionDef)
            }
            assert entry_point in prefix_functions
            assert "check" in test_functions
            assert entry_point in prompt
            assert "```python" in prompt
            imports: set[str] = set()
            for node in ast.walk(test_tree):
                if isinstance(node, ast.Import):
                    imports.update(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.add(node.module.split(".")[0])
            assert imports <= _ALLOWED_HUMANEVAL_IMPORTS
            assert not re.search(
                r"\b(?:urllib|requests|socket|subprocess|time\.sleep|open\s*\(|eval\s*\(|exec\s*\()",
                test_code,
            )
            continue

        raise AssertionError(f"Unhandled grader type for {item['id']}: {grader}")


def test_every_multiple_choice_prompt_has_ordered_unique_options() -> None:
    multiple_choice = [item for item in _full_bank() if item["grader_type"] == "mc_letter"]
    assert len(multiple_choice) == 200

    for item in multiple_choice:
        labels = re.findall(r"(?m)^\s*([A-Z])[.)、]\s+", item["prompt"])
        expected = str(item["expected"]).strip().upper()

        assert labels, f"{item['id']}: no option labels detected"
        assert labels == list("ABCDEFGHIJ")[: len(labels)], (
            f"{item['id']}: option labels must be unique and ordered from A, got {labels}"
        )
        assert expected in labels, f"{item['id']}: expected {expected} missing from {labels}"

        if item["dimension"] == "chinese_subject_knowledge":
            assert labels == ["A", "B", "C", "D"]
        elif item["dimension"] == "multidisciplinary_subject_knowledge":
            assert 3 <= len(labels) <= 10


def test_six_supplemental_answers_are_independently_verified() -> None:
    categories = {
        "canary_rollback_precedence",
        "replay_mismatch_tie_break",
        "superseding_configuration_ledger",
        "filtered_shard_aggregation",
        "state_machine_digit_transform",
        "ranked_tie_break_sort",
    }
    bank = [item for item in _full_bank() if item["category"] in categories]
    assert len(bank) == 6
    assert {item["suite_version"] for item in bank} == {INTEL_FULL_SUITE_VERSION}
    assert {item["source_suite"] for item in bank} == {INTEL_UNIFIED_SOURCE_SUITE}
    by_category = {item["category"]: item for item in bank}
    assert set(by_category) == categories

    assert by_category["canary_rollback_precedence"]["expected"] == {
        "tool": "rollback_canary",
        "arguments": {"shard": "s-a", "percent": 100},
    }
    assert by_category["replay_mismatch_tie_break"]["expected"] == {
        "tool": "inspect_stage",
        "arguments": {"stage": "decode", "mismatches": 5},
    }
    assert by_category["superseding_configuration_ledger"]["expected"] == {
        "canary_pct": 35,
        "replicas": 6,
        "timeout_ms": 750,
    }
    assert by_category["filtered_shard_aggregation"]["expected"] == {
        "total_requests": 1500,
        "failed_requests": 24,
        "highest_p95_shard": "south",
    }

    x = 3
    for token in ["A", "B", "C", "A", "B", "A", "C"]:
        if token == "A":
            x = 2 * x + 1
        elif token == "B":
            x = x * x - 5
        elif x % 2 == 0:
            x //= 2
        else:
            x = 3 * x - 1
    descending_digits = int("".join(sorted(str(x), reverse=True)))
    assert by_category["state_machine_digit_transform"]["expected"] == descending_digits + sum(
        int(ch) for ch in str(x)
    )

    records = [
        ("alpha", 12),
        ("beta", 8),
        ("delta", 8),
        ("echo", 5),
        ("gamma", 12),
        ("theta", 12),
    ]
    ranked = sorted((name, score) for name, score in records if score >= 8)
    ranked.sort(key=lambda pair: (-pair[1], pair[0]))
    assert by_category["ranked_tie_break_sort"]["expected"] == ",".join(
        f"{name}={rank}" for rank, (name, _score) in enumerate(ranked, start=1)
    )

    for item in bank:
        ok, reason, _coded = grade_general_item(
            _reference_answer(item), item["grader_type"], item["expected"]
        )
        assert ok, f"{item['id']}: {reason}"


def test_selection_modes_are_deterministic_stratified_and_fail_closed() -> None:
    full_requests = build_intel_requests(_stage_spec(num_requests=500, question_set="full"))
    assert len(full_requests) == 500
    assert len({req.extra["case_id"] for req in full_requests}) == 500
    assert {req.extra["suite_version"] for req in full_requests} == {INTEL_FULL_SUITE_VERSION}
    assert {req.extra["source_suite"] for req in full_requests} == {INTEL_UNIFIED_SOURCE_SUITE}
    assert {req.extra["dimension"] for req in full_requests} == set(INTEL_DIMENSIONS)
    for req in full_requests:
        assert req.payload["temperature"] == 0.0
        assert "expected" not in req.payload
        assert "grader_type" not in req.payload
        assert req.extra["dimension"] in INTEL_DIMENSIONS

    quick = build_intel_requests(_stage_spec(num_requests=30, question_set="full"))
    quick_repeat = build_intel_requests(_stage_spec(num_requests=30, question_set="full"))
    assert [req.extra["case_id"] for req in quick] == [req.extra["case_id"] for req in quick_repeat]
    assert len({req.extra["case_id"] for req in quick}) == 30
    assert {req.extra["dimension"] for req in quick} == set(INTEL_DIMENSIONS)
    assert {req.extra["source_suite"] for req in quick} == {INTEL_UNIFIED_SOURCE_SUITE}
    assert {req.extra["suite_version"] for req in quick} == {INTEL_FULL_SUITE_VERSION}
    default_quick = build_intel_requests(_stage_spec(num_requests=30))
    assert [req.extra["case_id"] for req in default_quick] == [
        req.extra["case_id"] for req in quick
    ]

    filtered = build_intel_requests(
        _stage_spec(num_requests=10, question_set="full", dimensions=["math", "coding"])
    )
    assert {req.extra["dimension"] for req in filtered} == {
        "math_word_problems",
        "code_generation",
    }
    assert normalize_intel_dimension("coding") == "code_generation"

    with pytest.raises(ValueError, match="Unknown question_set"):
        build_intel_requests(_stage_spec(num_requests=1, question_set="unknown"))
    for legacy_set in ("core", "omlx", "supplement"):
        with pytest.raises(ValueError, match="Unknown question_set"):
            build_intel_requests(_stage_spec(num_requests=1, question_set=legacy_set))
    with pytest.raises(ValueError, match="Unknown intelligence dimension"):
        build_intel_requests(_stage_spec(num_requests=1, question_set="full", dimensions=["bogus"]))
    with pytest.raises(ValueError, match="exceeds"):
        build_intel_requests(_stage_spec(num_requests=501, question_set="full"))
    with pytest.raises(ValueError, match="cannot be combined"):
        build_intel_requests(
            _stage_spec(num_requests=1, question_set="full", dataset_path="/tmp/ignored.jsonl")
        )


def test_external_dataset_override_remains_supported() -> None:
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "external.jsonl"
        path.write_text(
            json.dumps(
                {
                    "id": "ext_1",
                    "dimension": "general_reasoning",
                    "difficulty": "easy",
                    "category": "external_probe",
                    "prompt": "Reply with 7.",
                    "grader_type": "exact_int",
                    "expected": 7,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        requests = build_intel_requests(
            _stage_spec(num_requests=2, dataset_path=str(path))
        )
    assert len(requests) == 2
    assert [req.extra["case_id"] for req in requests] == ["ext_1", "ext_1"]
    assert requests[0].extra["dimension"] == "general_reasoning"


def test_eval_archive_preserves_source_and_language_metadata() -> None:
    spec = _stage_spec(num_requests=30, question_set="full")
    requests = build_intel_requests(spec)
    with tempfile.TemporaryDirectory() as td:
        archive = HttpxAsyncLoadGen._write_eval_archive(
            spec=spec,
            planned=requests,
            traces=[],
            captured={},
            work_dir=Path(td),
            job_id="job_intel_full",
        )
        assert archive is not None
        with tarfile.open(archive, "r:*") as tar:
            member = tar.getmember("intel_results.jsonl")
            handle = tar.extractfile(member)
            assert handle is not None
            records = [json.loads(line) for line in handle.read().decode("utf-8").splitlines()]
    assert len(records) == 30
    assert {record["suite_version"] for record in records} == {INTEL_FULL_SUITE_VERSION}
    for record in records:
        for key in (
            "source_suite",
            "source_version",
            "lang",
            "dimension",
            "category",
            "grader_type",
            "expected",
            "difficulty",
        ):
            assert key in record


def test_scorer_reports_all_dimensions_suites_and_difficulties() -> None:
    records: list[dict[str, Any]] = []
    for item in _full_bank():
        if item["grader_type"] not in _DETERMINISTIC_GRADERS:
            continue
        records.append(
            {
                "case_id": item["id"],
                "dimension": item["dimension"],
                "source_suite": item["source_suite"],
                "source_version": item["source_version"],
                "difficulty": item["difficulty"],
                "category": item["category"],
                "suite_version": item["suite_version"],
                "grader_type": item["grader_type"],
                "expected": item["expected"],
                "answer": _reference_answer(item),
                "http_status": 200,
                "ok": True,
                "finish_reason": "stop",
            }
        )
    humaneval_item = next(
        item
        for item in _full_bank()
        if item["grader_type"] == "humaneval_exec"
        and "(HumanEval/53)" in item["prompt"]
    )
    records.append(
        {
            "case_id": humaneval_item["id"],
            "dimension": humaneval_item["dimension"],
            "source_suite": humaneval_item["source_suite"],
            "source_version": humaneval_item["source_version"],
            "difficulty": humaneval_item["difficulty"],
            "category": humaneval_item["category"],
            "suite_version": humaneval_item["suite_version"],
            "grader_type": humaneval_item["grader_type"],
            "expected": humaneval_item["expected"],
            "answer": "```python\ndef add(x, y):\n    return x + y\n```",
            "http_status": 200,
            "ok": True,
            "finish_reason": "stop",
        }
    )

    scored = IntelSandboxScorer(code_timeout_sec=5.0).score_intel_records(records, source_sha256=SHA)
    assert scored["total_count"] == len(records)
    assert scored["passed_count"] == len(records)
    assert scored["pass_rate"] == 1.0
    assert scored["verdict"] == "PASS"
    assert scored["suite_versions"] == [INTEL_FULL_SUITE_VERSION]
    assert scored["dimension_labels"] == {
        key: INTEL_DIMENSION_LABELS[key] for key in sorted(INTEL_DIMENSION_LABELS)
    }
    assert scored["suite_breakdown"] == {
        INTEL_UNIFIED_SOURCE_SUITE: {
            "total": len(records),
            "passed": len(records),
            "pass_rate": 1.0,
        }
    }
    assert scored["suite_labels"] == {
        INTEL_UNIFIED_SOURCE_SUITE: INTEL_SOURCE_SUITE_LABELS[INTEL_UNIFIED_SOURCE_SUITE]
    }
    assert scored["difficulty_breakdown"]["mixed"]["pass_rate"] == 1.0
    assert scored["difficulty_breakdown"]["hard"]["pass_rate"] == 1.0


def test_code_grader_is_isolated_seeded_and_requires_test_completion() -> None:
    humaneval_items = [
        item for item in _full_bank() if item["grader_type"] == "humaneval_exec"
    ]
    by_task = {
        re.search(r"\(HumanEval/(\d+)\)", item["prompt"]).group(1): item
        for item in humaneval_items
    }
    assert len(humaneval_items) == len(by_task) == 164

    decode_cyclic = by_task["38"]
    decode_answer = """```python
def decode_cyclic(s):
    groups = []
    for i in range(0, len(s), 3):
        group = s[i:i + 3]
        groups.append(group[-1] + group[:-1] if len(group) == 3 else group)
    return "".join(groups)
```"""
    assert grade_general_item(decode_answer, "humaneval_exec", decode_cyclic["expected"])[0]

    find_zero = by_task["32"]
    find_zero_answer = """```python
def find_zero(xs):
    lo, hi = -100.0, 100.0
    for _ in range(200):
        mid = (lo + hi) / 2
        value = poly(xs, mid)
        if value == 0:
            return mid
        if poly(xs, lo) * value <= 0:
            hi = mid
        else:
            lo = mid
    return (lo + hi) / 2
```"""
    assert grade_general_item(find_zero_answer, "humaneval_exec", find_zero["expected"])[0]

    decode_shift = by_task["50"]
    guarded_answer = """```python
def decode_shift(s):
    return "".join(chr(((ord(ch) - 5 - ord("a")) % 26) + ord("a")) for ch in s)

if __name__ == "__main__":
    raise RuntimeError("main guard must not execute during grading")
```"""
    assert grade_general_item(guarded_answer, "humaneval_exec", decode_shift["expected"])[0]

    add_item = by_task["53"]
    add_answer = "```python\ndef add(x, y):\n    return x + y\n```"
    for _ in range(2):
        ok, reason, coded = grade_general_item(
            add_answer, "humaneval_exec", add_item["expected"], code_timeout_sec=5.0
        )
        assert ok and coded and reason == "passed_humaneval:add"

    assert not grade_general_item("", "humaneval_exec", add_item["expected"])[0]
    bad_syntax = "```python\ndef add(x, y):\n    return ???\n```"
    syntax_ok, syntax_reason, _ = grade_general_item(bad_syntax, "humaneval_exec", add_item["expected"])
    assert not syntax_ok
    assert "SyntaxError" in syntax_reason or "invalid syntax" in syntax_reason

    wrong = "```python\ndef add(x, y):\n    return x - y\n```"
    assert not grade_general_item(wrong, "humaneval_exec", add_item["expected"])[0]

    hanging = "```python\ndef add(x, y):\n    while True:\n        pass\n```"
    ok, reason, _ = grade_general_item(
        hanging, "humaneval_exec", add_item["expected"], code_timeout_sec=0.2
    )
    assert not ok and reason == "timeout"

    premature_exit = "```python\nimport sys\nsys.exit(0)\ndef add(x, y):\n    return x + y\n```"
    ok, reason, _ = grade_general_item(
        premature_exit, "humaneval_exec", add_item["expected"], code_timeout_sec=5.0
    )
    assert not ok and reason == "incomplete_execution"


def test_legacy_records_are_scored_in_semantic_dimensions_and_unified_suite() -> None:
    records = [
        {
            "suite": "general",
            "case_id": "legacy_cmmlu",
            "category": "omlx_cmmlu",
            "grader_type": "mc_letter",
            "expected": "D",
            "answer": "答案：D",
            "http_status": 200,
            "ok": True,
        },
        {
            "suite": "general",
            "case_id": "legacy_he",
            "category": "omlx_humaneval",
            "grader_type": "humaneval_exec",
            "expected": {
                "entry_point": "square",
                "prompt_prefix": "def square(x: int) -> int:\n    \"\"\"Return x squared.\"\"\"\n",
                "test": "def check(candidate):\n    assert candidate(3) == 9\n",
            },
            "answer": "```python\ndef square(x):\n    return x * x\n```",
            "http_status": 200,
            "ok": True,
        },
    ]
    scored = IntelSandboxScorer(code_timeout_sec=5.0).score_intel_records(records, source_sha256=SHA)
    assert scored["total_count"] == 2
    assert scored["passed_count"] == 2
    assert scored["dimensions"] == {
        "chinese_subject_knowledge": {"total": 1, "passed": 1, "pass_rate": 1.0},
        "code_generation": {"total": 1, "passed": 1, "pass_rate": 1.0},
    }
    assert scored["suite_breakdown"] == {
        INTEL_UNIFIED_SOURCE_SUITE: {"total": 2, "passed": 2, "pass_rate": 1.0}
    }


def test_numeric_and_multiple_choice_graders_accept_only_unambiguous_final_answers() -> None:
    assert grade_general_item("**$2.00**", "exact_int", 2)[0]
    assert grade_general_item("**14,000**", "exact_int", 14000)[0]
    assert grade_general_item("#### 18", "exact_int", 18)[0]
    assert grade_general_item("Final answer: 45.00", "exact_int", 45)[0]
    assert not grade_general_item("Final answer: 44", "exact_int", 45)[0]
    assert not grade_general_item("", "exact_int", 45)[0]

    for answer in ("解析略。\n\n答案：D", "解析略。\n\n答案：**D**.", "Reasoning.\nAnswer: (D)", "Reasoning.\n\\boxed{D}"):
        ok, reason, coded = grade_general_item(answer, "mc_letter", "D")
        assert ok and not coded, f"{answer!r}: {reason}"
    assert not grade_general_item("解析中提到选项 D，但没有给出最终选择。", "mc_letter", "D")[0]
    assert not grade_general_item("Option D looks right.\nDone.", "mc_letter", "D")[0]
    assert not grade_general_item("Answer: D because it is longest", "mc_letter", "D")[0]
    assert not grade_general_item("答案：C", "mc_letter", "D")[0]
    assert not grade_general_item("Answer: D", "mc_letter", "not-a-letter")[0]


def test_truncated_or_empty_records_never_count_as_passed() -> None:
    records = [
        {
            "case_id": "truncated_but_numeric",
            "dimension": "math_word_problems",
            "source_suite": INTEL_UNIFIED_SOURCE_SUITE,
            "grader_type": "exact_int",
            "expected": 4,
            "answer": "4",
            "http_status": 200,
            "ok": True,
            "finish_reason": "length",
            "truncated": True,
            "difficulty": "mixed",
            "suite_version": INTEL_FULL_SUITE_VERSION,
        },
        {
            "case_id": "empty_answer",
            "dimension": "tool_planning",
            "source_suite": INTEL_UNIFIED_SOURCE_SUITE,
            "grader_type": "strict_json",
            "expected": {"tool": "get_status", "arguments": {}},
            "answer": "   ",
            "http_status": 200,
            "ok": True,
            "finish_reason": "stop",
            "difficulty": "hard",
            "suite_version": INTEL_FULL_SUITE_VERSION,
        },
    ]
    scored = IntelSandboxScorer().score_intel_records(records, source_sha256=SHA)
    assert scored["total_count"] == 2
    assert scored["passed_count"] == 0
    assert scored["truncated_count"] == 1
    assert scored["empty_content_count"] == 1
    assert scored["verdict"] == "FAIL"
    assert scored["dimensions"]["math_word_problems"] == {"total": 1, "passed": 0, "pass_rate": 0.0}
    assert scored["dimensions"]["tool_planning"] == {"total": 1, "passed": 0, "pass_rate": 0.0}


def test_sanitizer_preserves_semantic_source_fields_and_infers_legacy_dimension() -> None:
    payload = {
        "records": [
            {
                "suite": "general",
                "probe_id": "legacy_1",
                "category": "omlx_cmmlu",
                "source_suite": "omlx_cmmlu",
                "source_version": "omlx-cmmlu-v1",
                "lang": "zh",
                "grader_type": "mc_letter",
                "expected": "D",
                "answer": "答案：D",
                "http_status": 200,
                "ok": True,
            }
        ]
    }
    sanitized = sanitize_intel_records(payload)
    record = sanitized["records"][0]
    assert record["case_id"] == "legacy_1"
    assert record["dimension"] == "chinese_subject_knowledge"
    assert record["source_suite"] == INTEL_UNIFIED_SOURCE_SUITE
    assert record["source_version"] == "omlx-cmmlu-v1"
    assert record["lang"] == "zh"
    scored = IntelSandboxScorer().score_intel_records(sanitized["records"], source_sha256=SHA)
    assert scored["passed_count"] == 1
    assert scored["suite_breakdown"] == {
        INTEL_UNIFIED_SOURCE_SUITE: {"total": 1, "passed": 1, "pass_rate": 1.0}
    }


def test_documented_question_tables_match_all_500_exported_questions() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    table_dir = repo_root / "docs" / "architecture" / "inference-optimization"
    csv_path = table_dir / "intel-question-bank-500.csv"
    md_path = table_dir / "intel-question-bank-500.md"
    with csv_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    bank = _full_bank()
    assert len(rows) == len(bank) == 500
    assert [row["题号"] for row in rows] == [item["id"] for item in bank]
    assert [row["题目全文"] for row in rows] == [item["prompt"] for item in bank]
    for row, item in zip(rows, bank, strict=True):
        assert row["题库标识"] == item["source_suite"]
        assert row["题库"] == INTEL_SOURCE_SUITE_LABELS[item["source_suite"]]
        assert row["维度标识"] == item["dimension"]
        assert row["维度"] == INTEL_DIMENSION_LABELS[item["dimension"]]
        assert row["类别"] == item["category"]
        assert row["判分器"] == item["grader_type"]
        assert json.loads(row["标准答案或测试"]) == item["expected"]
    markdown_rows = [
        line for line in md_path.read_text(encoding="utf-8").splitlines()
        if re.match(r"^\| \d+ \| ", line)
    ]
    assert len(markdown_rows) == 500
