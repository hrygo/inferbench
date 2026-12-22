"""Unified 500-question built-in bank for the intelligence evaluation profile."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from inferbench.domain.intelligence import (
    INTEL_CORE_DIMENSIONS,
    INTEL_DIMENSIONS,
    INTEL_UNIFIED_SOURCE_SUITE,
    normalize_intel_dimension,
)

INTEL_SUITE_VERSION = "builtin-500-v1"
INTEL_FULL_SUITE_VERSION = INTEL_SUITE_VERSION

INTEL_DEFAULT_QUESTION_COUNT = 30
INTEL_FULL_QUESTION_COUNT = 500
_IMPORTED_QUESTION_COUNT = 464
_SUPPLEMENTAL_QUESTION_COUNT = 6
INTEL_QUESTION_SET_CHOICES: tuple[str, ...] = ("full",)

_IMPORTED_DATA_PATH = Path(__file__).resolve().parent / "data" / "builtin_intelligence_464.jsonl"

_LEGACY_IMPORTED_META: dict[str, tuple[str, str]] = {
    "omlx_humaneval": ("code_generation", "program_synthesis"),
    "humaneval_program_synthesis": ("code_generation", "program_synthesis"),
    "omlx-humaneval-v1": ("code_generation", "program_synthesis"),
    "program_synthesis": ("code_generation", "program_synthesis"),
    "omlx_gsm8k": ("math_word_problems", "grade_school_math_word_problems"),
    "gsm8k_math_word_problems": ("math_word_problems", "grade_school_math_word_problems"),
    "omlx-gsm8k-v1": ("math_word_problems", "grade_school_math_word_problems"),
    "grade_school_math_word_problems": ("math_word_problems", "grade_school_math_word_problems"),
    "omlx_cmmlu": ("chinese_subject_knowledge", "chinese_general_knowledge"),
    "cmmlu_chinese_subject_knowledge": ("chinese_subject_knowledge", "chinese_general_knowledge"),
    "omlx-cmmlu-v1": ("chinese_subject_knowledge", "chinese_general_knowledge"),
    "chinese_general_knowledge": ("chinese_subject_knowledge", "chinese_general_knowledge"),
    "omlx_mmlu_pro": ("multidisciplinary_subject_knowledge", "advanced_multidisciplinary_knowledge"),
    "mmlu_pro_multidisciplinary_knowledge": (
        "multidisciplinary_subject_knowledge",
        "advanced_multidisciplinary_knowledge",
    ),
    "omlx-mmlu-pro-v1": (
        "multidisciplinary_subject_knowledge",
        "advanced_multidisciplinary_knowledge",
    ),
    "advanced_multidisciplinary_knowledge": (
        "multidisciplinary_subject_knowledge",
        "advanced_multidisciplinary_knowledge",
    ),
}

_DIFFICULTY_ORDER: tuple[str, ...] = ("easy", "medium", "hard", "mixed")
_DIFFICULTY_RANK: dict[str, int] = {name: index for index, name in enumerate(_DIFFICULTY_ORDER)}


def _case(
    case_id: str,
    difficulty: str,
    category: str,
    prompt: str,
    grader_type: str,
    expected: Any,
    *,
    dimension: str,
) -> dict[str, Any]:
    return {
        "id": case_id,
        "source_suite": INTEL_UNIFIED_SOURCE_SUITE,
        "source_version": INTEL_SUITE_VERSION,
        "dimension": dimension,
        "category": category,
        "difficulty": difficulty,
        "lang": "en",
        "prompt": prompt.strip(),
        "grader_type": grader_type,
        "expected": expected,
    }


def _tool_prompt(policy: str, observation: str) -> str:
    return (
        f"{policy.strip()}\n\n"
        f"Observation:\n{observation.strip()}\n\n"
        'Return only one JSON object with exactly the keys "tool" and "arguments".'
    )


_SUPPLEMENTAL_CASES: tuple[dict[str, Any], ...] = (
    _case(
        "sup_01",
        "hard",
        "canary_rollback_precedence",
        _tool_prompt(
            """\
You are selecting one read-only release-control tool.

Rules, evaluated in strict order:
1. If mode is "canary" and any shard with traffic=true has error_rate_pct >= 2.0,
   call rollback_canary with shard set to the lexicographically smallest qualifying
   traffic=true shard and percent set to 100.
2. Otherwise, if mode is "canary", every traffic=true shard has error_rate_pct < 2.0,
   and healthy_shards >= 3, call promote_canary with target_percent equal to
   min(current_percent + 25, 100).
3. Otherwise, if mode is "steady" and max_latency_p95_ms > 800, call scale_out with
   replicas equal to current_replicas + 2.
4. Otherwise call get_status.

Never call restart or delete tools.""",
            """\
service="ranker"; mode="canary"; current_percent=70; current_replicas=6;
healthy_shards=4; max_latency_p95_ms=640;
shards=[
  {"name":"s-b","traffic":true,"error_rate_pct":0.4},
  {"name":"s-a","traffic":true,"error_rate_pct":2.3},
  {"name":"s-c","traffic":false,"error_rate_pct":9.9}
]""",
        ),
        "strict_json",
        {"tool": "rollback_canary", "arguments": {"shard": "s-a", "percent": 100}},
        dimension="tool_planning",
    ),
    _case(
        "sup_02",
        "hard",
        "replay_mismatch_tie_break",
        _tool_prompt(
            """\
You are selecting one read-only replay verification tool.

Rules, evaluated in strict order:
1. If mode is "replay" and any stage has mismatch_count > 0, call inspect_stage for
   the stage with the largest mismatch_count; break ties by lexicographically smallest
   stage name, and set mismatches to that stage's mismatch_count.
2. Otherwise, if mode is "replay" and total_checked >= 1000, call promote_replay with
   checksum equal to manifest_checksum.
3. Otherwise, if mode is "live" and p99_ms > 1200, call shed_load with percent=25.
4. Otherwise call get_status.

Never call restart, replay_again, or delete tools.""",
            """\
mode="replay"; total_checked=5000; manifest_checksum="c9f2"; p99_ms=300;
stages=[
  {"name":"encode","mismatch_count":2},
  {"name":"decode","mismatch_count":5},
  {"name":"route","mismatch_count":5},
  {"name":"finish","mismatch_count":0}
]""",
        ),
        "strict_json",
        {"tool": "inspect_stage", "arguments": {"stage": "decode", "mismatches": 5}},
        dimension="tool_planning",
    ),
    _case(
        "sup_03",
        "hard",
        "superseding_configuration_ledger",
        """\
Incident configuration ledger, in chronological order:
08:00 baseline: replicas=6, timeout_ms=900, canary_pct=0
08:15 change A: timeout_ms supersedes to 1200
08:30 change B: canary_pct supersedes to 20
08:45 rollback note: change A is withdrawn; timeout_ms returns to the value immediately before 08:15
09:00 change C: canary_pct supersedes to 35; replicas is unchanged
09:10 audit override: when canary_pct >= 25, effective timeout_ms is baseline timeout_ms minus 150, replacing the earlier timeout value

Report effective canary_pct, replicas, and timeout_ms. Return only a JSON object with keys
"canary_pct", "replicas", and "timeout_ms".""",
        "strict_json",
        {"canary_pct": 35, "replicas": 6, "timeout_ms": 750},
        dimension="context_retrieval",
    ),
    _case(
        "sup_04",
        "hard",
        "filtered_shard_aggregation",
        """\
Shard table:
name  | state    | total_requests | failed_requests | p95_ms
north | active   | 400            | 4               | 180
south | active   | 600            | 15              | 240
east  | draining | 500            | 50              | 900
west  | active   | 500            | 5               | 215

Consider only state=active. Compute total_requests and failed_requests as the sums over
the active shards, and identify highest_p95_shard as the active shard with the largest
p95_ms. Return only a JSON object with keys "total_requests", "failed_requests", and
"highest_p95_shard".""",
        "strict_json",
        {"total_requests": 1500, "failed_requests": 24, "highest_p95_shard": "south"},
        dimension="context_retrieval",
    ),
    _case(
        "sup_05",
        "hard",
        "state_machine_digit_transform",
        """\
Start with x = 3. Apply these operations in order to the token sequence
[A, B, C, A, B, A, C]:
- A: x = 2*x + 1
- B: x = x*x - 5
- C: if x is even, x = x/2; otherwise x = 3*x - 1

Then write the decimal digits of x in descending order to form a single integer, and add
the sum of those digits to that integer. Reply with the integer only.""",
        "exact_int",
        22219,
        dimension="deterministic_execution",
    ),
    _case(
        "sup_06",
        "hard",
        "ranked_tie_break_sort",
        """\
Records:
delta: score=8
alpha: score=12
beta: score=8
gamma: score=12
echo: score=5
theta: score=12

Keep records with score >= 8. Sort by score descending, then by name ascending. Assign
1-based ranks in that order. Reply with only the records as name=rank joined by commas
with no spaces.""",
        "exact_text",
        "alpha=1,gamma=2,theta=3,beta=4,delta=5",
        dimension="deterministic_execution",
    ),
)


def _require_mapping(value: Any, *, context: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{context} must be a JSON object")
    return value


def _legacy_imported_meta(raw: Mapping[str, Any]) -> tuple[str, str] | None:
    raw_category = str(raw.get("category") or "").strip().lower()
    if raw_category in _LEGACY_IMPORTED_META:
        return _LEGACY_IMPORTED_META[raw_category]
    for field in ("source_suite", "source_version", "category"):
        key = str(raw.get(field) or "").strip().lower()
        if key in _LEGACY_IMPORTED_META:
            return _LEGACY_IMPORTED_META[key]
    return None


def _normalize_imported_item(raw: Mapping[str, Any], index: int) -> dict[str, Any]:
    raw_id = str(raw.get("id") or "").strip()
    prompt = str(raw.get("prompt") or "").strip()
    grader_type = str(raw.get("grader_type") or "").strip().lower()
    if not raw_id or not prompt or not grader_type or "expected" not in raw:
        raise ValueError(f"invalid imported question at row {index + 1}")

    legacy = _legacy_imported_meta(raw)
    raw_dimension = str(raw.get("dimension") or "").strip().lower()
    default_dimension = legacy[0] if legacy else ""
    dimension = normalize_intel_dimension(raw_dimension or default_dimension, default="")
    if dimension not in INTEL_DIMENSIONS:
        raise ValueError(f"invalid imported dimension at row {index + 1}: {dimension!r}")

    raw_category = str(raw.get("category") or "").strip().lower()
    if not raw_category or raw_category in _LEGACY_IMPORTED_META:
        category = legacy[1] if legacy else ""
    else:
        category = raw_category
    if not category:
        raise ValueError(f"missing imported category at row {index + 1}")

    return {
        "id": raw_id,
        "source_suite": INTEL_UNIFIED_SOURCE_SUITE,
        "source_version": INTEL_SUITE_VERSION,
        "dimension": dimension,
        "category": category,
        "difficulty": str(raw.get("difficulty") or "mixed").strip().lower(),
        "lang": str(raw.get("lang") or "en").strip().lower(),
        "prompt": prompt,
        "grader_type": grader_type,
        "expected": raw["expected"],
    }


def load_imported_questions() -> list[dict[str, Any]]:
    """Load and normalize the imported question data file into the unified bank."""
    if not _IMPORTED_DATA_PATH.is_file():
        raise FileNotFoundError(f"Imported question data not found: {_IMPORTED_DATA_PATH}")
    rows: list[dict[str, Any]] = []
    for index, line in enumerate(_IMPORTED_DATA_PATH.read_text(encoding="utf-8").splitlines()):
        if not line.strip():
            continue
        raw = _require_mapping(json.loads(line), context=f"Imported row {index + 1}")
        rows.append(_normalize_imported_item(raw, index))
    if len(rows) != _IMPORTED_QUESTION_COUNT:
        raise ValueError(
            f"Imported question data must contain {_IMPORTED_QUESTION_COUNT} rows, found {len(rows)}"
        )
    ids = [item["id"] for item in rows]
    if len(set(ids)) != len(ids):
        raise ValueError("Imported question data contains duplicate ids")
    return rows


def _normalize_core_suite(
    core_suite: Mapping[str, Sequence[Mapping[str, Any]]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for dimension in INTEL_CORE_DIMENSIONS:
        for raw in core_suite.get(dimension, ()):
            item = dict(raw)
            item["source_suite"] = INTEL_UNIFIED_SOURCE_SUITE
            item["source_version"] = INTEL_SUITE_VERSION
            item["dimension"] = dimension
            item.setdefault("lang", "en")
            item.setdefault("difficulty", "mixed")
            rows.append(item)
    return rows


def _interleave(
    buckets: Mapping[str, Sequence[dict[str, Any]]],
    order: Sequence[str],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    max_size = max((len(buckets[key]) for key in order if key in buckets), default=0)
    for index in range(max_size):
        for key in order:
            bucket = buckets.get(key, ())
            if index < len(bucket):
                result.append(bucket[index])
    return result


def _tier_order(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = {name: [] for name in _DIFFICULTY_ORDER}
    extras: list[dict[str, Any]] = []
    for row in rows:
        difficulty = str(row.get("difficulty") or "").strip().lower()
        if difficulty in buckets:
            buckets[difficulty].append(row)
        else:
            extras.append(row)
    return _interleave(buckets, _DIFFICULTY_ORDER) + extras


def _canonical_order(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assign stable unified ids and group questions by dimension/category."""
    def sort_key(row: Mapping[str, Any]) -> tuple[Any, ...]:
        dimension = normalize_intel_dimension(row.get("dimension"), default="")
        dimension_index = INTEL_DIMENSIONS.index(dimension) if dimension in INTEL_DIMENSIONS else len(INTEL_DIMENSIONS)
        difficulty = str(row.get("difficulty") or "").strip().lower()
        prompt_hash = hashlib.sha256(str(row.get("prompt") or "").encode("utf-8")).hexdigest()
        return (
            dimension_index,
            str(row.get("category") or ""),
            _DIFFICULTY_RANK.get(difficulty, len(_DIFFICULTY_ORDER)),
            prompt_hash,
        )

    ordered = sorted(rows, key=sort_key)
    result: list[dict[str, Any]] = []
    for index, row in enumerate(ordered, start=1):
        result.append(
            {
                **row,
                "id": f"intel_{index:03d}",
                "source_suite": INTEL_UNIFIED_SOURCE_SUITE,
                "source_version": INTEL_SUITE_VERSION,
                "suite_version": INTEL_SUITE_VERSION,
                "difficulty": str(row.get("difficulty") or "mixed").strip().lower(),
                "lang": str(row.get("lang") or "en").strip().lower(),
            }
        )
    return result


def _normalize_dimension_filter(dimensions: Sequence[str] | str | None) -> tuple[str, ...] | None:
    if dimensions is None:
        return None
    raw_values = [dimensions] if isinstance(dimensions, str) else list(dimensions)
    if not raw_values:
        return None
    normalized: list[str] = []
    for value in raw_values:
        dimension = normalize_intel_dimension(value, default="")
        if dimension not in INTEL_DIMENSIONS:
            raise ValueError(
                f"Unknown intelligence dimension {value!r}; choose from: {', '.join(INTEL_DIMENSIONS)}"
            )
        if dimension not in normalized:
            normalized.append(dimension)
    return tuple(normalized)


def build_intel_bank(
    core_suite: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    question_set: str = "full",
    dimensions: Sequence[str] | str | None = None,
) -> list[dict[str, Any]]:
    """Return the unified, validated 500-question bank in readable classification order."""
    selected_set = str(question_set or "full").strip().lower()
    if selected_set not in INTEL_QUESTION_SET_CHOICES:
        raise ValueError(
            f"Unknown question_set {question_set!r}; choose from: {', '.join(INTEL_QUESTION_SET_CHOICES)}"
        )

    rows = (
        _normalize_core_suite(core_suite)
        + load_imported_questions()
        + [dict(item) for item in _SUPPLEMENTAL_CASES]
    )
    if len(rows) != INTEL_FULL_QUESTION_COUNT:
        raise ValueError(
            f"Unified question bank must contain {INTEL_FULL_QUESTION_COUNT} questions, found {len(rows)}"
        )
    canonical = _canonical_order(rows)

    requested_dimensions = _normalize_dimension_filter(dimensions)
    if requested_dimensions is None:
        return canonical

    filtered = [row for row in canonical if row.get("dimension") in requested_dimensions]
    if not filtered:
        available = sorted({str(row.get("dimension")) for row in canonical})
        raise ValueError(
            f"Unified question bank has no questions for dimensions {requested_dimensions}; "
            f"available dimensions: {', '.join(available)}"
        )
    return filtered


def select_intel_questions(
    core_suite: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    question_set: str = "full",
    dimensions: Sequence[str] | str | None = None,
    num_requests: int = INTEL_DEFAULT_QUESTION_COUNT,
) -> list[dict[str, Any]]:
    """Return a deterministic, dimension-stratified selection without duplicates."""
    count = int(num_requests)
    if count <= 0:
        raise ValueError("num_requests must be positive for the built-in intelligence bank")
    bank = build_intel_bank(core_suite, question_set=question_set, dimensions=dimensions)
    if count > len(bank):
        raise ValueError(
            f"num_requests={count} exceeds the {len(bank)} questions available for "
            f"question_set={question_set!r}"
        )

    dimensions_order = tuple(
        dimension for dimension in INTEL_DIMENSIONS if any(row.get("dimension") == dimension for row in bank)
    )
    by_dimension: dict[str, list[dict[str, Any]]] = {dimension: [] for dimension in dimensions_order}
    for row in bank:
        dimension = str(row.get("dimension") or "")
        if dimension in by_dimension:
            by_dimension[dimension].append(row)
    ordered_by_dimension = {
        dimension: _tier_order(by_dimension[dimension]) for dimension in dimensions_order
    }
    return _interleave(ordered_by_dimension, dimensions_order)[:count]
