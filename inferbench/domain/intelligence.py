"""Canonical taxonomy for the unified intelligence evaluation question bank."""

from __future__ import annotations

from collections.abc import Mapping

# The original five capability dimensions remain first for stable report ordering.
INTEL_CORE_DIMENSIONS: tuple[str, ...] = (
    "general_reasoning",
    "tool_planning",
    "context_retrieval",
    "deterministic_execution",
    "code_generation",
)

INTEL_DIMENSIONS: tuple[str, ...] = (
    *INTEL_CORE_DIMENSIONS,
    "math_word_problems",
    "chinese_subject_knowledge",
    "multidisciplinary_subject_knowledge",
)

INTEL_DIMENSION_LABELS: dict[str, str] = {
    "general_reasoning": "通用推理",
    "tool_planning": "工具规划",
    "context_retrieval": "上下文检索",
    "deterministic_execution": "确定性执行",
    "code_generation": "代码生成",
    "math_word_problems": "数学应用题",
    "chinese_subject_knowledge": "中文学科知识",
    "multidisciplinary_subject_knowledge": "多学科知识",
}

INTEL_UNIFIED_SOURCE_SUITE = "builtin_intelligence_500"

INTEL_SOURCE_SUITE_LABELS: dict[str, str] = {
    INTEL_UNIFIED_SOURCE_SUITE: "内置智能题库 500 题",
}

_INTEL_DIMENSION_ALIASES: dict[str, str] = {
    "general": "general_reasoning",
    "reasoning": "general_reasoning",
    "agentic": "tool_planning",
    "tool_routing": "tool_planning",
    "multineedle": "context_retrieval",
    "multi_needle": "context_retrieval",
    "parity": "deterministic_execution",
    "deterministic_output": "deterministic_execution",
    "coding": "code_generation",
    "code": "code_generation",
    "math": "math_word_problems",
    "math_reasoning": "math_word_problems",
    "gsm8k": "math_word_problems",
    "omlx_gsm8k": "math_word_problems",
    "omlx-gsm8k-v1": "math_word_problems",
    "grade_school_math_word_problems": "math_word_problems",
    "chinese_knowledge": "chinese_subject_knowledge",
    "cmmlu": "chinese_subject_knowledge",
    "omlx_cmmlu": "chinese_subject_knowledge",
    "omlx-cmmlu-v1": "chinese_subject_knowledge",
    "chinese_general_knowledge": "chinese_subject_knowledge",
    "multidisciplinary_knowledge": "multidisciplinary_subject_knowledge",
    "mmlu_pro": "multidisciplinary_subject_knowledge",
    "omlx_mmlu_pro": "multidisciplinary_subject_knowledge",
    "omlx-mmlu-pro-v1": "multidisciplinary_subject_knowledge",
    "advanced_multidisciplinary_knowledge": "multidisciplinary_subject_knowledge",
    "omlx_humaneval": "code_generation",
    "omlx-humaneval-v1": "code_generation",
    "program_synthesis": "code_generation",
}

_INTEL_SOURCE_SUITE_ALIASES: dict[str, str] = {
    INTEL_UNIFIED_SOURCE_SUITE: INTEL_UNIFIED_SOURCE_SUITE,
    "builtin-500-v1": INTEL_UNIFIED_SOURCE_SUITE,
    "builtin_core_5d": INTEL_UNIFIED_SOURCE_SUITE,
    "builtin-5d-v3": INTEL_UNIFIED_SOURCE_SUITE,
    "builtin_stability_supplement": INTEL_UNIFIED_SOURCE_SUITE,
    "builtin-supplement-v1": INTEL_UNIFIED_SOURCE_SUITE,
    "humaneval_program_synthesis": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx_humaneval": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx-humaneval-v1": INTEL_UNIFIED_SOURCE_SUITE,
    "gsm8k_math_word_problems": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx_gsm8k": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx-gsm8k-v1": INTEL_UNIFIED_SOURCE_SUITE,
    "cmmlu_chinese_subject_knowledge": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx_cmmlu": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx-cmmlu-v1": INTEL_UNIFIED_SOURCE_SUITE,
    "mmlu_pro_multidisciplinary_knowledge": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx_mmlu_pro": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx-mmlu-pro-v1": INTEL_UNIFIED_SOURCE_SUITE,
    "omlx_464": INTEL_UNIFIED_SOURCE_SUITE,
    "general": INTEL_UNIFIED_SOURCE_SUITE,
    "agentic": INTEL_UNIFIED_SOURCE_SUITE,
    "multineedle": INTEL_UNIFIED_SOURCE_SUITE,
    "parity": INTEL_UNIFIED_SOURCE_SUITE,
    "coding": INTEL_UNIFIED_SOURCE_SUITE,
    "program_synthesis": INTEL_UNIFIED_SOURCE_SUITE,
    "grade_school_math_word_problems": INTEL_UNIFIED_SOURCE_SUITE,
    "chinese_general_knowledge": INTEL_UNIFIED_SOURCE_SUITE,
    "advanced_multidisciplinary_knowledge": INTEL_UNIFIED_SOURCE_SUITE,
}

# Legacy identifiers remain only as dimension hints for old archives; they are
# never exposed as source-suite classification names.
INTEL_SOURCE_SUITE_DIMENSIONS: dict[str, str] = {
    "builtin_core_5d": "general_reasoning",
    "builtin_stability_supplement": "general_reasoning",
    "humaneval_program_synthesis": "code_generation",
    "omlx_humaneval": "code_generation",
    "omlx-humaneval-v1": "code_generation",
    "program_synthesis": "code_generation",
    "gsm8k_math_word_problems": "math_word_problems",
    "omlx_gsm8k": "math_word_problems",
    "omlx-gsm8k-v1": "math_word_problems",
    "grade_school_math_word_problems": "math_word_problems",
    "cmmlu_chinese_subject_knowledge": "chinese_subject_knowledge",
    "omlx_cmmlu": "chinese_subject_knowledge",
    "omlx-cmmlu-v1": "chinese_subject_knowledge",
    "chinese_general_knowledge": "chinese_subject_knowledge",
    "mmlu_pro_multidisciplinary_knowledge": "multidisciplinary_subject_knowledge",
    "omlx_mmlu_pro": "multidisciplinary_subject_knowledge",
    "omlx-mmlu-pro-v1": "multidisciplinary_subject_knowledge",
    "advanced_multidisciplinary_knowledge": "multidisciplinary_subject_knowledge",
}


def normalize_intel_dimension(value: object, *, default: str = "general_reasoning") -> str:
    """Map legacy and synonym names onto the canonical dimension identifier."""
    raw = str(value or "").strip().lower()
    if not raw:
        return default
    return _INTEL_DIMENSION_ALIASES.get(raw, raw)


def normalize_intel_source_suite(value: object) -> str:
    """Map every built-in benchmark identifier onto the unified question bank."""
    raw = str(value or "").strip().lower()
    if not raw:
        return "unknown"
    return _INTEL_SOURCE_SUITE_ALIASES.get(raw, raw)


def infer_intel_dimension(
    record: Mapping[str, object],
    *,
    default: str = "general_reasoning",
) -> str:
    """Resolve a record dimension, including legacy archives without ``dimension``."""
    explicit = record.get("dimension")
    if explicit not in (None, ""):
        explicit_raw = str(explicit).strip().lower()
        normalized_explicit = normalize_intel_dimension(explicit, default=default)
        if normalized_explicit != "general_reasoning" or explicit_raw not in {"general", "reasoning"}:
            return normalized_explicit

    for field in ("source_suite", "category", "suite"):
        raw = record.get(field)
        if raw in (None, ""):
            continue
        normalized_dimension = normalize_intel_dimension(raw, default="")
        if normalized_dimension in INTEL_DIMENSIONS:
            return normalized_dimension
        mapped_source = INTEL_SOURCE_SUITE_DIMENSIONS.get(str(raw).strip().lower())
        if mapped_source:
            return mapped_source
    return default


def infer_intel_source_suite(record: Mapping[str, object]) -> str:
    """Resolve a record source suite onto the unified built-in bank."""
    for field in ("source_suite", "suite", "category"):
        raw = record.get(field)
        if raw not in (None, ""):
            normalized = normalize_intel_source_suite(raw)
            if normalized != "unknown":
                return normalized
    return "unknown"
