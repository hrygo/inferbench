"""Reuse-first Atomic Experiment Catalog & Composable Scenario Builder (Design v1.4 MECE).

Provides 25 MECE atomic experiments across 10 tuning dimensions and 8 pre-built
scenario recipes tailored for LLM inference optimization (with focus on long-horizon
coding agents, disaggregated P/D, SLO knee search, and multi-LoRA switching). Supports
`engine="auto"` resolution that prefers mature external engines (`evalscope`,
`sglang_bench`, `vllm_bench`) when available and gracefully falls back to the
zero-dependency built-in `httpx` runner.
"""

from __future__ import annotations

import re
from dataclasses import replace as _replace
from typing import Any, Collection, Mapping, Sequence

from inferbench.application.atom_catalog_extended import EXTENDED_SCENARIO_RECIPES
from inferbench.application.atom_catalog_validation import collect_stage_semantic_warnings
from inferbench.application.atom_definitions import ATOM_CATALOG
from inferbench.application.atom_definitions import ATOM_CATEGORIES as ATOM_CATEGORIES
from inferbench.application.engine_capabilities import ENGINE_CAPABILITY_MATRIX as ENGINE_CAPABILITY_MATRIX
from inferbench.application.engine_capabilities import AtomEngineCapability as AtomEngineCapability
from inferbench.application.engine_capabilities import EngineCapabilitySpec as EngineCapabilitySpec
from inferbench.application.engine_capabilities import EngineResolutionDecision as EngineResolutionDecision
from inferbench.application.engine_capabilities import build_atom_engine_matrix as build_atom_engine_matrix
from inferbench.application.engine_capabilities import (
    evaluate_atom_engine_capability as evaluate_atom_engine_capability,
)
from inferbench.application.engine_capabilities import resolve_atom_engine_decision, tokenizer_prerequisite_error
from inferbench.domain.atom_registry import ATOM_DECLARATIONS
from inferbench.domain.execution_policy import KNOWN_EXECUTION_POLICY_KEYS, ExecutionPolicy
from inferbench.domain.models import AtomSpec, LoadGenEngine, LoadMode, ScenarioRecipe
from inferbench.domain.policies import resolve_acceptance_criteria

SCENARIO_RECIPES: dict[str, ScenarioRecipe] = {
    "quick_onboarding_check": ScenarioRecipe(
        recipe_id="quick_onboarding_check",
        title="新实例快速上线体检 (Quick Onboarding Check)",
        description="环境探测探活 → 基准冒烟 → 结构化工具调用门禁，3 分钟确认新部署服务可用且无格式退化。",
        atom_ids=("env_probe_and_liveness", "baseline_smoke", "tool_call_structured_gate"),
        target_use_case="新节点接入、发版后冒烟与日常巡检",
    ),
    "coding_agent_full_suite": ScenarioRecipe(
        recipe_id="coding_agent_full_suite",
        title="长程编码 Agent 全套调优验证 (Coding Agent Full Suite)",
        description="覆盖环境探活、冒烟、冷热前缀缓存对拍、多轮工具停顿会话、树形代码库分支、工具调用门禁与统一 500 题智能评测（默认 30 题分层抽样）。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "prefix_cold_warm_pair",
            "coding_multiturn_session",
            "coding_branching_tree",
            "tool_call_structured_gate",
            "intel_5d_eval",
        ),
        target_use_case="长程编码场景核心性能与质量验收",
    ),
    "speculative_rollout_gate": ScenarioRecipe(
        recipe_id="speculative_rollout_gate",
        title="投机解码上线门禁 (Speculative Rollout Gate)",
        description="验证 MTP/EAGLE 投机解码在代码编辑负载的加速收益与高并发退化拐点，同时守住工具调用与统一智能基线。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "spec_decode_code_edit",
            "tool_call_structured_gate",
            "intel_5d_eval",
        ),
        target_use_case="MTP / EAGLE-3 投机解码开关与 batch 阈值调优",
    ),
    "long_ctx_chunked_tuning": ScenarioRecipe(
        recipe_id="long_ctx_chunked_tuning",
        title="长上下文与 Chunked Prefill 调优 (Long-Context & Chunked Tuning)",
        description="逐级探测 4K→64K 上下文拐点、P/D 混合干扰与重尾回放，定位最佳 chunked-prefill-size 与显存水位。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "context_length_ladder",
            "prefill_decode_interference",
            "heavy_tail_trace_replay",
        ),
        target_use_case="长上下文防 OOM 与 Chunked Prefill 调参",
    ),
    "production_goodput_sizing": ScenarioRecipe(
        recipe_id="production_goodput_sizing",
        title="生产容量与 Goodput 定容 (Production Goodput Sizing)",
        description="结合前缀复用率矩阵、SLO Goodput 并发扫描与重尾 Trace 回放，测定单机最大合规并发与容量基线。",
        atom_ids=(
            "env_probe_and_liveness",
            "baseline_smoke",
            "prefix_ratio_matrix",
            "goodput_concurrency_sweep",
            "heavy_tail_trace_replay",
        ),
        target_use_case="集群扩容定容与 SLA 并发上限标定",
    ),
    **EXTENDED_SCENARIO_RECIPES,
}

if set(ATOM_CATALOG) != set(ATOM_DECLARATIONS):
    missing_decl = sorted(set(ATOM_CATALOG) - set(ATOM_DECLARATIONS))
    extra_decl = sorted(set(ATOM_DECLARATIONS) - set(ATOM_CATALOG))
    raise RuntimeError(
        f"ATOM_CATALOG and ATOM_DECLARATIONS diverged: missing={missing_decl}, extra={extra_decl}"
    )

ATOM_CATALOG = {
    _aid: _replace(
        _spec,
        routing_sensitivity=ATOM_DECLARATIONS[_aid].routing_sensitivity,
        required_traffic_patterns=ATOM_DECLARATIONS[_aid].required_traffic_patterns,
        response_validator=ATOM_DECLARATIONS[_aid].response_validator,
        insight_extractor=ATOM_DECLARATIONS[_aid].insight_extractor,
        capture_responses=ATOM_DECLARATIONS[_aid].capture_responses,
    )
    for _aid, _spec in ATOM_CATALOG.items()
}


def get_atom(atom_id: str) -> AtomSpec:
    if atom_id not in ATOM_CATALOG:
        raise ValueError(f"Unknown atom_id {atom_id!r}; supported={sorted(ATOM_CATALOG)}")
    return ATOM_CATALOG[atom_id]


def get_recipe(recipe_id: str) -> ScenarioRecipe:
    if recipe_id not in SCENARIO_RECIPES:
        raise ValueError(f"Unknown recipe_id {recipe_id!r}; supported={sorted(SCENARIO_RECIPES)}")
    return SCENARIO_RECIPES[recipe_id]


def list_atoms(*, category: str | None = None) -> list[dict[str, Any]]:
    items = list(ATOM_CATALOG.values())
    if category:
        items = [a for a in items if a.category == category]
    return [a.to_dict() for a in items]


def list_recipes() -> list[dict[str, Any]]:
    return [r.to_dict() for r in SCENARIO_RECIPES.values()]


def resolve_atom_engine(
    atom: AtomSpec,
    *,
    requested_engine: str = "auto",
    available_engines: Collection[str] | None = None,
) -> str:
    """Resolve the execution engine for an atom with strict semantic auto-routing."""
    return resolve_atom_engine_decision(
        atom,
        requested_engine=requested_engine,
        available_engines=available_engines,
    ).engine


_INTENSITY_SCALES: dict[str, float] = {
    "single_stream": 0.5,
    "quick": 0.5,
    "standard": 1.0,
    "heavy": 2.0,
}

CONCURRENCY_SWEEPABLE_ATOMS: frozenset[str] = frozenset(
    {
        "baseline_smoke",
        "goodput_concurrency_sweep",
        "context_length_ladder",
        "prefix_cold_warm_pair",
        "reasoning_cot_asymmetric",
        "coding_multiturn_session",
        "coding_branching_tree",
        "spec_decode_code_edit",
    }
)

_ORTHOGONAL_MULTI_TEMPLATE_ATOMS: frozenset[str] = frozenset(
    {"prefix_cold_warm_pair", "context_length_ladder"}
)

_PURE_CONCURRENCY_LADDER_ATOMS: frozenset[str] = frozenset(
    {"goodput_concurrency_sweep", "spec_decode_code_edit"}
)

_CONCURRENCY_STAGE_SUFFIX = re.compile(r"_c\d+$")


_KNOWN_EXECUTION_POLICY_KEYS: frozenset[str] = KNOWN_EXECUTION_POLICY_KEYS

_ALLOWED_STAGE_OVERRIDE_KEYS: frozenset[str] = frozenset(
    {
        "concurrency",
        "num_requests",
        "prompt_tokens",
        "max_tokens",
        "engine",
        "model",
        "estimated_duration_sec",
        "extra_params",
        "context_lengths",
        "concurrency_steps",
        "prefix_ratios",
    }
)


def _normalize_execution_policy(
    raw: dict[str, Any] | None,
    *,
    recipe_id: str | None = None,
    strict: bool = False,
    warnings_out: list[str] | None = None,
) -> dict[str, Any]:
    return ExecutionPolicy.from_mapping(
        raw,
        recipe_id=recipe_id,
        strict=strict,
        warnings_out=warnings_out,
    ).to_dict()


def _record_override_issue(msg: str, *, strict: bool, warnings_out: list[str]) -> None:
    if strict:
        raise ValueError(msg)
    warnings_out.append(msg)


def _parse_positive_int_steps(raw: Any) -> list[int] | None:
    if not isinstance(raw, (list, tuple)) or not raw:
        return None
    out: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if isinstance(item, bool):
            return None
        try:
            val = int(item)
        except (TypeError, ValueError):
            return None
        if val <= 0:
            return None
        if val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _validate_override_fields(
    ov_key: str,
    ov_dict: Mapping[str, Any],
    *,
    strict: bool,
    warnings_out: list[str],
) -> None:
    unknown = sorted(k for k in ov_dict if k not in _ALLOWED_STAGE_OVERRIDE_KEYS)
    if unknown:
        _record_override_issue(
            f"Unknown override fields for {ov_key!r}: {', '.join(unknown)}; "
            f"supported={sorted(_ALLOWED_STAGE_OVERRIDE_KEYS)}",
            strict=strict,
            warnings_out=warnings_out,
        )
    if "concurrency_steps" in ov_dict:
        target_aid = ov_key.split(".", 1)[0]
        if "." in ov_key or target_aid not in CONCURRENCY_SWEEPABLE_ATOMS:
            _record_override_issue(
                f"concurrency_steps is only supported on top-level sweepable atoms "
                f"{sorted(CONCURRENCY_SWEEPABLE_ATOMS)}, got {ov_key!r}",
                strict=strict,
                warnings_out=warnings_out,
            )
        elif _parse_positive_int_steps(ov_dict["concurrency_steps"]) is None:
            _record_override_issue(
                f"concurrency_steps for {ov_key!r} must be a non-empty list of positive integers, "
                f"got {ov_dict['concurrency_steps']!r}",
                strict=strict,
                warnings_out=warnings_out,
            )


def _scaled_step_requests(tmpl: Any, c: int) -> int:
    if c == 1 and tmpl.concurrency > 1:
        turns = int((tmpl.extra_params or {}).get("turns_per_user", 0) or 0)
        target = max(4, turns * 2) if turns > 0 else 4
        return max(tmpl.min_requests, min(tmpl.num_requests, target))
    return max(tmpl.num_requests, c * 2)


def _expand_atom_stage_templates(
    atom: AtomSpec,
    atom_ov: dict[str, Any],
    *,
    single_stream_mode: bool = False,
    has_stage_overrides: bool = False,
) -> list[Any]:
    """Expand dynamic ladder/sweep grids when caller supplies grid overrides."""
    templates = list(atom.stage_templates)
    if not templates:
        return templates
    base = templates[0]
    if atom.atom_id == "context_length_ladder" and isinstance(atom_ov.get("context_lengths"), (list, tuple)):
        raw_lens = [max(256, int(v)) for v in atom_ov.pop("context_lengths") if int(v) > 0]
        if raw_lens:
            expanded = []
            for ptok in raw_lens:
                label = f"{ptok // 1024}k" if ptok >= 1024 and ptok % 1024 == 0 else str(ptok)
                conc = 1 if ptok >= 65536 else (2 if ptok >= 32768 else base.concurrency)
                expanded.append(
                    _replace(
                        base,
                        stage_suffix=f"ctx_{label}",
                        stage_label=f"{label.upper()} 上下文",
                        prompt_tokens=ptok,
                        concurrency=conc,
                    )
                )
            templates = expanded
    had_concurrency_steps = False
    if atom.atom_id in CONCURRENCY_SWEEPABLE_ATOMS and "concurrency_steps" in atom_ov:
        raw_steps = _parse_positive_int_steps(atom_ov.pop("concurrency_steps"))
        if raw_steps:
            had_concurrency_steps = True
            atom_ov.pop("concurrency", None)
            if atom.atom_id in _ORTHOGONAL_MULTI_TEMPLATE_ATOMS:
                if len(raw_steps) == 1:
                    c = raw_steps[0]
                    return [
                        _replace(
                            t,
                            concurrency=c,
                            num_requests=(
                                _scaled_step_requests(t, c)
                                if "num_requests" not in atom_ov
                                else t.num_requests
                            ),
                            allow_concurrency_scaling=False,
                        )
                        for t in templates
                    ]
                out: list[Any] = []
                for step_idx, c in enumerate(raw_steps):
                    c_label = "单路 c=1" if c == 1 else f"并发 {c}"
                    for t in templates:
                        extra_p = dict(t.extra_params)
                        if atom.atom_id == "prefix_cold_warm_pair" and step_idx > 0:
                            extra_p["_step_seed_offset"] = step_idx * 10007
                        out.append(
                            _replace(
                                t,
                                stage_suffix=f"{t.stage_suffix}_c{c}",
                                stage_label=f"{t.stage_label or t.stage_suffix} · {c_label}",
                                concurrency=c,
                                num_requests=_scaled_step_requests(t, c),
                                allow_concurrency_scaling=False,
                                extra_params=extra_p,
                            )
                        )
                return out
            base = templates[0]
            prefix = (
                base.stage_suffix.rsplit("_c", 1)[0]
                if _CONCURRENCY_STAGE_SUFFIX.search(base.stage_suffix)
                else base.stage_suffix
            )
            return [
                _replace(
                    base,
                    stage_suffix=f"{prefix}_c{c}",
                    stage_label="单路 (c=1)" if c == 1 else f"并发 {c}",
                    concurrency=c,
                    num_requests=_scaled_step_requests(base, c),
                    allow_concurrency_scaling=False,
                )
                for c in raw_steps
            ]
    if atom.atom_id == "prefix_ratio_matrix" and isinstance(atom_ov.get("prefix_ratios"), (list, tuple)):
        raw_ratios = [min(0.95, max(0.0, float(v))) for v in atom_ov.pop("prefix_ratios")]
        if raw_ratios:
            return [
                _replace(
                    base,
                    stage_suffix=f"prefix_ratio_{int(round(r * 100))}",
                    stage_label=f"{int(round(r * 100))}% 前缀复用",
                    extra_params={**base.extra_params, "shared_prefix_ratio": r},
                )
                for r in raw_ratios
            ]
    if (
        single_stream_mode
        and not had_concurrency_steps
        and "concurrency" not in atom_ov
        and not has_stage_overrides
        and atom.atom_id in _PURE_CONCURRENCY_LADDER_ATOMS
    ):
        base = templates[0]
        prefix = (
            base.stage_suffix.rsplit("_c", 1)[0]
            if _CONCURRENCY_STAGE_SUFFIX.search(base.stage_suffix)
            else base.stage_suffix
        )
        return [
            _replace(
                base,
                stage_suffix=f"{prefix}_c1",
                stage_label="单路 (c=1)",
                concurrency=1,
                num_requests=_scaled_step_requests(base, 1),
                allow_concurrency_scaling=False,
            )
        ]
    return templates


def compose_experiment_spec(
    *,
    node_id: str,
    service_id: str = "",
    isolation_policy: str = "",
    atom_ids: Sequence[str] | None = None,
    recipe_id: str | None = None,
    model: str = "DeepSeek-V4-Flash",
    load_mode: str = "remote",
    engine: str = "auto",
    target_port: int = 8000,
    target_urls: Sequence[str] = (),
    name: str | None = None,
    description: str = "",
    available_engines: Collection[str] | None = None,
    overrides: dict[str, dict[str, Any]] | None = None,
    intensity: str = "standard",
    concurrency_scale: float | None = None,
    sample_scale: float | None = None,
    execution_policy: dict[str, Any] | None = None,
    strict_policy: bool = False,
    acceptance_criteria: Mapping[str, Any] | None = None,
    topology_auto: bool = True,
    routing_overrides: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose a plan_experiment()-compatible spec from atom_ids and/or a scenario recipe."""

    if not str(node_id or "").strip() and not str(service_id or "").strip():
        raise ValueError("compose_experiment_spec requires node_id or service_id")
    LoadMode(load_mode)
    if engine != "auto":
        LoadGenEngine(engine)

    intensity_key = str(intensity or "standard").strip().lower()
    if intensity_key not in _INTENSITY_SCALES:
        raise ValueError(f"Unsupported intensity {intensity!r}; supported={sorted(_INTENSITY_SCALES)}")
    scale = _INTENSITY_SCALES[intensity_key]
    is_single_stream_mode = intensity_key == "single_stream"
    eff_conc_scale = max(0.1, float(concurrency_scale)) if concurrency_scale is not None else scale
    eff_sample_scale = max(0.1, float(sample_scale)) if sample_scale is not None else scale
    compose_warnings: list[str] = []
    policy = _normalize_execution_policy(
        execution_policy,
        recipe_id=recipe_id,
        strict=strict_policy,
        warnings_out=compose_warnings,
    )
    resolved_criteria = resolve_acceptance_criteria(acceptance_criteria)
    criteria_dict = resolved_criteria.to_dict()
    criteria_diff = resolved_criteria.diff_from_standard()
    from inferbench.domain.routing_policy import normalize_legacy_routing_inputs

    routing_input = dict(routing_overrides or {})
    routing_input["topology_auto"] = bool(topology_auto)
    resolved_routing_overrides, routing_warnings = normalize_legacy_routing_inputs(routing_input)
    compose_warnings.extend(routing_warnings)

    selected_ids: list[str] = []
    recipe_obj: ScenarioRecipe | None = None
    if recipe_id:
        recipe_obj = get_recipe(recipe_id)
        selected_ids.extend(recipe_obj.atom_ids)
    if atom_ids:
        for aid in atom_ids:
            aid_clean = str(aid).strip()
            if aid_clean and aid_clean not in selected_ids:
                selected_ids.append(aid_clean)

    if not selected_ids:
        raise ValueError("compose_experiment_spec requires non-empty recipe_id or atom_ids")

    atoms = [get_atom(aid) for aid in selected_ids]
    urls = [str(u).strip() for u in target_urls if str(u).strip()]
    ov_map = overrides or {}
    selected_id_set = set(selected_ids)
    for ov_key, ov_val in ov_map.items():
        if not isinstance(ov_val, Mapping):
            continue
        _validate_override_fields(ov_key, ov_val, strict=strict_policy, warnings_out=compose_warnings)
        target_aid = ov_key.split(".", 1)[0]
        if target_aid not in selected_id_set:
            _record_override_issue(
                f"Override target {ov_key!r} does not match any selected atom: {selected_ids}",
                strict=strict_policy,
                warnings_out=compose_warnings,
            )

    stages: list[dict[str, Any]] = []
    resolved_engines: dict[str, str] = {}
    engine_decisions: dict[str, dict[str, Any]] = {}
    seq = 1
    for atom in atoms:
        atom_ov = dict(ov_map.get(atom.atom_id) or {})
        raw_atom_engine = atom_ov.pop("engine", None)
        requested_atom_engine = engine
        if raw_atom_engine is not None and str(raw_atom_engine).strip():
            requested_atom_engine = str(raw_atom_engine).strip().lower()
            if requested_atom_engine != "auto":
                LoadGenEngine(requested_atom_engine)
        atom_extra_ov = dict(atom_ov.pop("extra_params", {}) or {})
        raw_steps_peek = atom_ov.get("concurrency_steps")
        has_explicit_steps = (
            atom.atom_id in CONCURRENCY_SWEEPABLE_ATOMS
            and _parse_positive_int_steps(raw_steps_peek) is not None
        )
        has_stage_overrides = any(k.startswith(f"{atom.atom_id}.") for k in ov_map)
        effective_templates = _expand_atom_stage_templates(
            atom,
            atom_ov,
            single_stream_mode=(is_single_stream_mode and concurrency_scale is None),
            has_stage_overrides=has_stage_overrides,
        )
        valid_suffixes = {t.stage_suffix for t in effective_templates}
        for ov_key in ov_map:
            if ov_key.startswith(f"{atom.atom_id}."):
                suffix = ov_key.split(".", 1)[1]
                if suffix not in valid_suffixes:
                    _record_override_issue(
                        f"Unknown stage_suffix {suffix!r} for atom {atom.atom_id!r}; "
                        f"supported={sorted(valid_suffixes)}",
                        strict=strict_policy,
                        warnings_out=compose_warnings,
                    )
        prerequisite_errors: dict[str, str] = {}
        for candidate_engine in (LoadGenEngine.SGLANG_BENCH.value, LoadGenEngine.VLLM_BENCH.value):
            for tmpl in effective_templates:
                stage_ov_peek = ov_map.get(f"{atom.atom_id}.{tmpl.stage_suffix}") or {}
                extra_for_prereq = dict(tmpl.extra_params)
                extra_for_prereq.update(atom_extra_ov)
                if isinstance(stage_ov_peek.get("extra_params"), Mapping):
                    extra_for_prereq.update(stage_ov_peek["extra_params"])
                detail = tokenizer_prerequisite_error(
                    candidate_engine,
                    extra_for_prereq,
                    model=str(stage_ov_peek.get("model", atom_ov.get("model", model))),
                )
                if detail:
                    prerequisite_errors[candidate_engine] = detail
                    break
        decision = resolve_atom_engine_decision(
            atom,
            requested_engine=requested_atom_engine,
            available_engines=available_engines,
            engine_prerequisite_errors=prerequisite_errors,
        )
        resolved_eng = decision.engine
        resolved_engines[atom.atom_id] = resolved_eng
        engine_decisions[atom.atom_id] = decision.to_dict()

        for tmpl in effective_templates:
            stage_ov_key = f"{atom.atom_id}.{tmpl.stage_suffix}"
            stage_ov = dict(ov_map.get(stage_ov_key) or {})
            stage_extra_ov = dict(stage_ov.pop("extra_params", {}) or {})
            merged_ov = {**atom_ov, **stage_ov}
            extra = dict(tmpl.extra_params)
            extra.update(atom_extra_ov)
            extra.update(stage_extra_ov)
            extra.setdefault("atom_id", atom.atom_id)
            extra.setdefault("atom_category", atom.category)
            is_utility = tmpl.profile in ("env_probe", "cache_cleanup")
            if atom.response_validator:
                extra.setdefault("response_validator", atom.response_validator)
            if atom.capture_responses:
                extra.setdefault("capture_responses", True)
            extra["semantic_scope"] = "full" if is_utility else decision.semantic_scope
            extra["engine_selection_reason"] = decision.reason
            extra["telemetry_level"] = "per_request" if is_utility else decision.telemetry_level
            extra["execution_policy"] = dict(policy)
            if criteria_diff:
                extra["acceptance_criteria"] = dict(criteria_dict)
            for flat_key in (
                "warmup_requests",
                "transient_retry_max",
                "circuit_breaker_threshold",
                "worker_processes",
                "hbm_abort_pct",
                "retracted_delta_abort_max",
                "request_timeout_sec",
                "read_timeout_sec",
                "ignore_eos",
                "temperature",
                "seed",
                "disable_thinking",
                "chat_template_kwargs",
                "warmup_use_cache_salt",
                "allow_fallback_httpx",
            ):
                if flat_key in policy:
                    extra.setdefault(flat_key, policy[flat_key])
            step_seed_offset = int(extra.pop("_step_seed_offset", 0) or 0)
            if step_seed_offset and "seed" not in stage_extra_ov:
                base_seed = int(extra.get("seed", 42) or 42)
                extra["seed"] = base_seed + step_seed_offset
            if policy.get("flush_cache_between_stages") and "seed" not in atom_extra_ov and "seed" not in stage_extra_ov:
                base_seed = int(extra.get("seed", 42) or 42)
                extra["seed"] = base_seed + seq * 1009
            if "request_rate" in policy and "request_rate" not in atom_extra_ov and "request_rate" not in stage_extra_ov and not is_utility:
                extra["request_rate"] = policy["request_rate"]
            if "slo_ttft_ms" in policy:
                extra["slo_ttft_ms"] = policy["slo_ttft_ms"]
            if "slo_tpot_ms" in policy:
                extra["slo_tpot_ms"] = policy["slo_tpot_ms"]
            if ("slo_ttft_ms" in policy or "slo_tpot_ms" in policy) and (
                "goodput" in extra or tmpl.profile in ("goodput_sweep", "goodput")
            ):
                eff_ttft = int(round(float(extra.get("slo_ttft_ms", 2000.0))))
                eff_tpot = int(round(float(extra.get("slo_tpot_ms", 50.0))))
                extra["goodput"] = f"ttft:{eff_ttft} tpot:{eff_tpot}"
            if tmpl.profile == "soak_endurance":
                if "duration_sec" not in atom_extra_ov and "duration_sec" not in stage_extra_ov and "soak_duration_sec" in policy:
                    extra["duration_sec"] = int(policy["soak_duration_sec"])
                dur = int(extra.get("duration_sec", tmpl.estimated_duration_sec) or 300)
                if "window_sec" not in atom_extra_ov and "window_sec" not in stage_extra_ov:
                    extra["window_sec"] = 300 if dur >= 7200 else (120 if dur >= 1200 else 60)
            if not urls and target_port:
                extra.setdefault("target_port", int(target_port))
            extra["routing_sensitivity"] = atom.routing_sensitivity
            for _rk, _rv in resolved_routing_overrides.items():
                extra.setdefault(_rk, _rv)

            is_probe = tmpl.profile in ("env_probe", "cache_cleanup")
            def_conc = (
                tmpl.concurrency
                if (is_probe or has_explicit_steps)
                else (
                    1
                    if (is_single_stream_mode and concurrency_scale is None)
                    else (
                        tmpl.concurrency
                        if not tmpl.allow_concurrency_scaling
                        else max(1, int(round(tmpl.concurrency * eff_conc_scale)))
                    )
                )
            )
            def_reqs = (
                tmpl.num_requests
                if (is_probe or (has_explicit_steps and sample_scale is None))
                else (
                    max(
                        tmpl.min_requests,
                        min(4, tmpl.num_requests),
                        int(round(tmpl.num_requests * eff_sample_scale)),
                    )
                    if (is_single_stream_mode and sample_scale is None)
                    else max(tmpl.min_requests, int(round(tmpl.num_requests * eff_sample_scale)))
                )
            )
            effective_concurrency = max(1, int(merged_ov.get("concurrency", def_conc)))
            if not is_probe and effective_concurrency == 1:
                extra["single_stream"] = True
                if (
                    tmpl.profile == "coding_long_horizon"
                    and "tool_pause_ms" not in atom_extra_ov
                    and "tool_pause_ms" not in stage_extra_ov
                ):
                    extra["tool_pause_ms"] = 0
            stage_suffix = tmpl.stage_suffix
            if _CONCURRENCY_STAGE_SUFFIX.search(stage_suffix):
                stage_suffix = f"{stage_suffix.rsplit('_c', 1)[0]}_c{effective_concurrency}"
            est_dur = int(merged_ov.get("estimated_duration_sec", tmpl.estimated_duration_sec))
            if tmpl.profile == "cache_cleanup":
                est_dur += int(policy.get("cache_cleanup_cooldown_sec", 0) or 0)
            if tmpl.profile == "soak_endurance" and "duration_sec" in extra:
                est_dur = max(est_dur, int(extra["duration_sec"]))

            st: dict[str, Any] = {
                "seq_no": seq,
                "stage_name": f"{seq:02d}_{stage_suffix}",
                "atom_title": atom.title,
                "node_id": "" if service_id else node_id,
                "profile": tmpl.profile,
                "load_mode": load_mode,
                "engine": LoadGenEngine.HTTPX.value if is_probe else resolved_eng,
                "model": str(merged_ov.get("model", model)),
                "concurrency": effective_concurrency,
                "num_requests": max(1, int(merged_ov.get("num_requests", def_reqs))),
                "prompt_tokens": int(merged_ov.get("prompt_tokens", tmpl.prompt_tokens)),
                "max_tokens": int(merged_ov.get("max_tokens", tmpl.max_tokens)),
                "estimated_duration_sec": max(1, est_dur),
                "extra_params": extra,
            }
            if tmpl.stage_label:
                st["stage_label"] = tmpl.stage_label
            if service_id:
                st["service_id"] = service_id
            if isolation_policy:
                st["isolation_policy"] = isolation_policy
            if urls:
                st["target_urls"] = list(urls)
            stages.append(st)
            seq += 1

    compose_warnings.extend(collect_stage_semantic_warnings(stages))
    target_label = service_id or node_id
    default_name = (
        f"{recipe_obj.recipe_id}-{target_label}"
        if recipe_obj is not None
        else f"composed-{'-'.join(selected_ids[:3])}-{target_label}"
    )
    default_desc = (
        recipe_obj.description
        if recipe_obj is not None
        else f"Composed atomic experiment ({len(selected_ids)} atoms): {', '.join(selected_ids)}"
    )
    routing_payload = {
        "topology_auto": bool(resolved_routing_overrides.get("topology_auto", True)),
        "explicit_overrides": {
            k: v for k, v in resolved_routing_overrides.items() if k != "topology_auto"
        },
    }
    out = {
        "name": name or default_name,
        "description": description or default_desc,
        "notes": (
            f"composed_atoms={','.join(selected_ids)}; "
            f"recipe={recipe_obj.recipe_id if recipe_obj else 'custom'}; "
            f"engine_mode={engine}; intensity={intensity_key}; "
            f"failure_policy={policy['failure_policy']}"
            + (f"; criteria=custom({len(criteria_diff)})" if criteria_diff else "")
            + ("; ignore_criteria=true" if policy.get("ignore_acceptance_criteria") else "")
        ),
        "stages": stages,
        "metadata": {
            "recipe_id": recipe_obj.recipe_id if recipe_obj else None,
            "atom_ids": selected_ids,
            "resolved_engines": resolved_engines,
            "engine_decisions": engine_decisions,
            "semantic_scope": (
                "generic"
                if any(d.get("semantic_scope") == "generic" for d in engine_decisions.values())
                else "full"
            ),
            "intensity": intensity_key,
            "execution_policy": policy,
            "acceptance_criteria": criteria_dict,
            "acceptance_criteria_overrides": criteria_diff,
        },
    }
    out["target"] = {"node_id": str(node_id or ""), "service_id": str(service_id or "")}
    out["routing"] = routing_payload
    out["warnings"] = list(compose_warnings)
    return out
