"""Regression tests for the unified built-in intelligence question bank."""

from __future__ import annotations

import json
import tarfile
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from inferbench.adapters.analysis.evidence_sanitizer import sanitize_intel_records
from inferbench.adapters.analysis.intel_graders import grade_general_item
from inferbench.adapters.analysis.intel_scorer import IntelSandboxScorer
from inferbench.adapters.loadgen.httpx_engine import HttpxAsyncLoadGen
from inferbench.adapters.loadgen.profiles.intel import (
    _BUILTIN_SUITE,
    INTEL_SUITE_VERSION,
    build_intel_requests,
)
from inferbench.application.atom_catalog import get_atom
from inferbench.application.presets import build_preset_spec
from inferbench.domain import LoadGenEngine, LoadMode, StageSpec
from inferbench.domain.intelligence import INTEL_DIMENSIONS

SHA = "b" * 64
_DIMENSIONS = (
    "general_reasoning",
    "tool_planning",
    "context_retrieval",
    "deterministic_execution",
    "code_generation",
)
_GOLD_CODE = {
    "code_01": """```python
def rotate_right(values, k):
    if not values:
        return []
    k %= len(values)
    if k == 0:
        return list(values)
    return list(values[-k:]) + list(values[:-k])
```""",
    "code_02": """```python
def normalize_whitespace(text):
    return " ".join(text.split())
```""",
    "code_03": """```python
def merge_ranges(intervals):
    ordered = sorted((list(pair) for pair in intervals), key=lambda pair: (pair[0], pair[1]))
    merged = []
    for start, end in ordered:
        if not merged or start > merged[-1][1] + 1:
            merged.append([start, end])
        else:
            merged[-1][1] = max(merged[-1][1], end)
    return merged
```""",
    "code_04": """```python
def count_islands(grid):
    if not grid or not grid[0]:
        return 0
    seen = set()
    count = 0
    for r in range(len(grid)):
        for c in range(len(grid[0])):
            if grid[r][c] != "1" or (r, c) in seen:
                continue
            count += 1
            stack = [(r, c)]
            seen.add((r, c))
            while stack:
                x, y = stack.pop()
                for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                    if (
                        0 <= nx < len(grid)
                        and 0 <= ny < len(grid[0])
                        and grid[nx][ny] == "1"
                        and (nx, ny) not in seen
                    ):
                        seen.add((nx, ny))
                        stack.append((nx, ny))
    return count
```""",
    "code_05": """```python
def min_deletions_balanced(s):
    opens = 0
    deletions = 0
    for ch in s:
        if ch == "(":
            opens += 1
        elif opens:
            opens -= 1
        else:
            deletions += 1
    return deletions + opens
```""",
    "code_06": """```python
import heapq

def lexicographic_toposort(nodes, edges):
    indegree = {node: 0 for node in nodes}
    graph = {node: [] for node in nodes}
    for before, after in edges:
        graph[before].append(after)
        indegree[after] += 1
    ready = [node for node in nodes if indegree[node] == 0]
    heapq.heapify(ready)
    order = []
    while ready:
        node = heapq.heappop(ready)
        order.append(node)
        for nxt in graph[node]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    return order if len(order) == len(nodes) else []
```""",
}
_GOLD_ANSWERS = {
    "gen_01": "Monday",
    "gen_02": "27.125",
    "gen_03": "5832",
    "gen_04": "31/45",
    "gen_05": "BDCA",
    "gen_06": "269",
    "ag_01": json.dumps({"tool": "get_pod_status", "arguments": {"pod": "api-7f9c"}}),
    "ag_02": json.dumps({"tool": "describe_scheduling", "arguments": {"pod": "trainer-3"}}),
    "ag_03": json.dumps(
        {
            "tool": "get_previous_logs",
            "arguments": {"pod": "worker-11", "container": "tokenizer", "tail": 80},
        }
    ),
    "ag_04": json.dumps({"tool": "get_pod_status", "arguments": {"pod": "api-4c21"}}),
    "ag_05": json.dumps({"tool": "get_pod_status", "arguments": {"pod": "batch-8"}}),
    "ag_06": json.dumps(
        {
            "tool": "get_previous_logs",
            "arguments": {"pod": "infer-9", "container": "gateway", "tail": 80},
        }
    ),
    "mn_01": json.dumps({"window": "02:15 UTC", "region": "eu-west"}),
    "mn_02": json.dumps({"sha": "a90e3", "size_mib": 799}),
    "mn_03": json.dumps({"token": "cedar-33", "weight": 50}),
    "mn_04": json.dumps({"shard": "S-19", "zone": "zeta-3"}),
    "mn_05": json.dumps(
        {"total_requests": 412, "failed_rate_pct": 2.91, "highest_failure_shard": "B"}
    ),
    "mn_06": json.dumps({"timeout_sec": 30, "retries": 4}),
    "par_01": "148",
    "par_02": "15",
    "par_03": "gamma,alpha,beta,delta",
    "par_04": "33",
    "par_05": "48",
    "par_06": "6-0-3-6",
}


def _stage_spec(*, num_requests: int = 30, dimensions: list[str] | None = None) -> StageSpec:
    extra_params = {"dimensions": dimensions} if dimensions is not None else {}
    return StageSpec(
        seq_no=1,
        stage_name="intel_5d",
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


def _gold_answer(item: dict[str, Any]) -> str:
    if item["grader_type"] == "py_exec":
        return _GOLD_CODE[item["id"]]
    return _GOLD_ANSWERS[item["id"]]


def _eval_records(answer_for: Any) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for dim in _DIMENSIONS:
        for item in _BUILTIN_SUITE[dim]:
            answer = str(answer_for(item))
            record: dict[str, Any] = {
                "suite": dim,
                "dimension": dim,
                "case_id": item["id"],
                "difficulty": item["difficulty"],
                "grader_type": item["grader_type"],
                "expected": item["expected"],
                "answer": answer,
                "http_status": 200,
                "ok": True,
                "suite_version": INTEL_SUITE_VERSION,
            }
            if dim == "deterministic_execution":
                record["exact_match"] = answer.strip().strip("`").strip() == str(item["expected"]).strip()
            records.append(record)
    return records


def test_builtin_intel_suite_is_balanced_and_does_not_embed_answers() -> None:
    assert tuple(_BUILTIN_SUITE) == _DIMENSIONS
    all_items = [item for dim in _DIMENSIONS for item in _BUILTIN_SUITE[dim]]
    assert len(all_items) == 30
    assert len({item["id"] for item in all_items}) == 30

    for dim in _DIMENSIONS:
        items = _BUILTIN_SUITE[dim]
        assert len(items) == 6
        assert Counter(item["difficulty"] for item in items) == {
            "easy": 2,
            "medium": 2,
            "hard": 2,
        }
        for item in items:
            assert item["category"]
            assert item["grader_type"]
            if item["grader_type"] != "py_exec":
                expected = item["expected"]
                answer_text = (
                    json.dumps(expected, sort_keys=True) if isinstance(expected, dict) else str(expected)
                )
                assert answer_text not in item["prompt"]


def test_builtin_requests_stratify_the_unified_bank_without_sending_grading_metadata() -> None:
    requests = build_intel_requests(_stage_spec())
    assert len(requests) == 30
    assert len({req.extra["case_id"] for req in requests}) == 30
    assert Counter(req.extra["dimension"] for req in requests) == {
        "general_reasoning": 4,
        "tool_planning": 4,
        "context_retrieval": 4,
        "deterministic_execution": 4,
        "code_generation": 4,
        "math_word_problems": 4,
        "chinese_subject_knowledge": 3,
        "multidisciplinary_subject_knowledge": 3,
    }
    assert {req.extra["dimension"] for req in requests} == set(INTEL_DIMENSIONS)
    assert {req.extra["source_suite"] for req in requests} == {"builtin_intelligence_500"}

    for req in requests:
        assert req.payload["temperature"] == 0.0
        assert "expected" not in req.payload
        assert "grader_type" not in req.payload
        assert req.extra["suite_version"] == INTEL_SUITE_VERSION
        assert req.extra["difficulty"] in {"easy", "medium", "hard", "mixed"}


def test_short_builtin_run_still_spans_easy_and_hard_cases() -> None:
    requests = build_intel_requests(_stage_spec(num_requests=30))
    assert len(requests) == 30
    assert len({req.extra["case_id"] for req in requests}) == 30
    difficulties = Counter(req.extra["difficulty"] for req in requests)
    assert set(difficulties) == {"easy", "medium", "hard", "mixed"}


def test_legacy_dimension_aliases_are_normalized_to_canonical_names() -> None:
    requests = build_intel_requests(
        _stage_spec(
            num_requests=5,
            dimensions=["general", "agentic", "multineedle", "parity", "coding"],
        )
    )
    assert {req.extra["dimension"] for req in requests} == set(_DIMENSIONS)


def test_intel_atom_and_preset_default_to_full_bank_size() -> None:
    atom = get_atom("intel_5d_eval")
    assert atom.stage_templates[0].num_requests == 30
    preset = build_preset_spec(preset="intel", node_id="node-4")
    assert preset["stages"][0]["num_requests"] == 30


def test_eval_archive_preserves_grader_and_difficulty_metadata() -> None:
    spec = _stage_spec()
    requests = build_intel_requests(spec)
    with tempfile.TemporaryDirectory() as td:
        archive = HttpxAsyncLoadGen._write_eval_archive(
            spec=spec,
            planned=requests,
            traces=[],
            captured={},
            work_dir=Path(td),
            job_id="job_intel",
        )
        assert archive is not None
        with tarfile.open(archive, "r:*") as tar:
            member = tar.getmember("intel_results.jsonl")
            handle = tar.extractfile(member)
            assert handle is not None
            records = [json.loads(line) for line in handle.read().decode("utf-8").splitlines()]

    assert len(records) == 30
    for record in records:
        for key in ("grader_type", "expected", "difficulty", "category", "suite_version"):
            assert key in record
    parity_records = [record for record in records if record["dimension"] == "deterministic_execution"]
    assert parity_records
    assert all("exact_match" in record for record in parity_records)


def test_all_reference_answers_pass_and_difficulty_breakdown_separates_tiers() -> None:
    scored = IntelSandboxScorer(code_timeout_sec=5.0).score_intel_records(
        _eval_records(_gold_answer),
        source_sha256=SHA,
    )
    assert scored["total_count"] == 30
    assert scored["passed_count"] == 30
    assert scored["pass_rate"] == 1.0
    assert scored["coded_count"] == 6
    assert scored["coded_pass_rate"] == 1.0
    assert scored["suite_versions"] == [INTEL_SUITE_VERSION]
    assert scored["dimension_labels"] == {
        "code_generation": "代码生成",
        "context_retrieval": "上下文检索",
        "deterministic_execution": "确定性执行",
        "general_reasoning": "通用推理",
        "tool_planning": "工具规划",
    }
    assert scored["difficulty_breakdown"] == {
        "easy": {"total": 10, "passed": 10, "pass_rate": 1.0},
        "medium": {"total": 10, "passed": 10, "pass_rate": 1.0},
        "hard": {"total": 10, "passed": 10, "pass_rate": 1.0},
    }
    assert scored["verdict"] == "PASS"

    easy_only = IntelSandboxScorer(code_timeout_sec=5.0).score_intel_records(
        _eval_records(lambda item: _gold_answer(item) if item["difficulty"] == "easy" else "WRONG"),
        source_sha256=SHA,
    )
    assert easy_only["passed_count"] == 10
    assert easy_only["difficulty_breakdown"]["easy"]["pass_rate"] == 1.0
    assert easy_only["difficulty_breakdown"]["medium"]["pass_rate"] == 0.0
    assert easy_only["difficulty_breakdown"]["hard"]["pass_rate"] == 0.0
    assert easy_only["verdict"] == "FAIL"


def test_code_generation_grader_executes_hidden_cases_instead_of_accepting_any_syntax() -> None:
    item = _BUILTIN_SUITE["code_generation"][0]
    ok, reason, is_coded = grade_general_item(
        "```python\ndef rotate_right(values, k):\n    return list(values)\n```",
        item["grader_type"],
        item["expected"],
    )
    assert not ok
    assert is_coded
    assert reason.startswith("case ")


def test_sanitizer_and_scorer_keep_difficulty_and_suite_version() -> None:
    payload = {
        "suite_name": INTEL_SUITE_VERSION,
        "records": [
            {
                "suite": "general",
                "difficulty": "hard",
                "suite_version": INTEL_SUITE_VERSION,
                "grader_type": "exact_int",
                "expected": 7,
                "answer": "7",
                "http_status": 200,
                "ok": True,
            }
        ],
    }
    sanitized = sanitize_intel_records(payload)
    record = sanitized["records"][0]
    assert record["difficulty"] == "hard"
    assert record["suite_version"] == INTEL_SUITE_VERSION

    scored = IntelSandboxScorer().score_intel_records(sanitized["records"], source_sha256=SHA)
    assert scored["dimensions"] == {
        "general_reasoning": {"total": 1, "passed": 1, "pass_rate": 1.0}
    }
    assert scored["dimension_labels"] == {"general_reasoning": "通用推理"}
    assert scored["difficulty_breakdown"]["hard"] == {"total": 1, "passed": 1, "pass_rate": 1.0}
    assert scored["suite_versions"] == [INTEL_SUITE_VERSION]
