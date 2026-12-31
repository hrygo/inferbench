"""Reuse-first Atomic Experiment Catalog & Composable Scenario Builder (Design v1.2).

Provides 13 high-value atomic experiments across 7 tuning dimensions and 5 pre-built
scenario recipes tailored for LLM inference optimization (with focus on long-horizon
coding agents). Supports `engine="auto"` resolution that prefers mature external
engines (`evalscope`, `sglang_bench`, `vllm_bench`) when available and gracefully
falls back to the zero-dependency built-in `httpx` runner.
"""

from __future__ import annotations

from dataclasses import replace as _replace
from typing import Any, Collection, Mapping, Sequence

from inferbench.application.atom_catalog_extended import EXTENDED_SCENARIO_RECIPES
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
from inferbench.application.engine_capabilities import resolve_atom_engine_decision
from inferbench.domain.models import AtomSpec, AtomStageTemplate, LoadGenEngine, LoadMode, ScenarioRecipe
from inferbench.domain.routing_classification import ATOM_ROUTING_SENSITIVITY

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

ATOM_CATALOG = {
    _aid: _replace(_spec, routing_sensitivity=ATOM_ROUTING_SENSITIVITY[_aid])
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
    "quick": 0.5,
    "standard": 1.0,
    "heavy": 2.0,
}


def _normalize_execution_policy(
    raw: dict[str, Any] | None,
    *,
    recipe_id: str | None = None,
) -> dict[str, Any]:
    src = dict(raw or {})
    default_failure = "continue_on_failure" if recipe_id == "soak_24h_unattended" else "fail_fast"
    failure_policy = str(src.get("failure_policy") or default_failure).strip().lower()
    if failure_policy not in ("fail_fast", "continue_on_failure"):
        failure_policy = default_failure
    policy: dict[str, Any] = {"failure_policy": failure_policy}
    int_bounds = (
        ("max_stage_retries", 0, 5),
        ("warmup_requests", 0, 16),
        ("transient_retry_max", 0, 5),
        ("circuit_breaker_threshold", 3, 100),
        ("worker_processes", 1, 8),
        ("soak_duration_sec", 60, 86400),
    )
    for key, lo, hi in int_bounds:
        if src.get(key) is not None and str(src.get(key)).strip() != "":
            policy[key] = max(lo, min(hi, int(src[key])))
    if src.get("hbm_abort_pct") is not None and str(src.get("hbm_abort_pct")).strip() != "":
        policy["hbm_abort_pct"] = max(70.0, min(99.0, float(src["hbm_abort_pct"])))
    if src.get("request_rate") is not None and str(src.get("request_rate")).strip() != "":
        rr = float(src["request_rate"])
        if rr > 0:
            policy["request_rate"] = round(rr, 3)
    if src.get("slo_ttft_ms") is not None and str(src.get("slo_ttft_ms")).strip() != "":
        policy["slo_ttft_ms"] = max(50.0, float(src["slo_ttft_ms"]))
    if src.get("slo_tpot_ms") is not None and str(src.get("slo_tpot_ms")).strip() != "":
        policy["slo_tpot_ms"] = max(5.0, float(src["slo_tpot_ms"]))
    if recipe_id == "soak_24h_unattended":
        policy.setdefault("soak_duration_sec", 86400)
        policy.setdefault("transient_retry_max", 2)
        policy.setdefault("circuit_breaker_threshold", 15)
        policy.setdefault("warmup_requests", 2)
    return policy


def _parse_optional_bool(val: Any) -> bool | None:
    if val is None:
        return None
    if isinstance(val, bool):
        return val
    norm = str(val).strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    return None


def _expand_atom_stage_templates(
    atom: AtomSpec,
    *,
    recipe_id: str | None,
    atom_ov: dict[str, Any],
    atom_extra_ov: dict[str, Any],
) -> tuple[AtomStageTemplate, ...]:
    templates = list(atom.stage_templates)
    if atom.atom_id != "router_session_affinity_kv" or not templates:
        return tuple(templates)
    raw_flag = atom_ov.pop("include_unpinned_control", None)
    if raw_flag is None:
        raw_flag = atom_extra_ov.pop("include_unpinned_control", None)
    parsed = _parse_optional_bool(raw_flag)
    include_control = (recipe_id == "router_session_kv_ablation") if parsed is None else parsed
    if not include_control:
        return tuple(templates)
    base = templates[0]
    unpinned_mode = str(atom_extra_ov.get("unpinned_mode") or "omit_header").strip().lower()
    if unpinned_mode not in ("omit_header", "random_session"):
        raise ValueError(
            f"Unsupported unpinned_mode {unpinned_mode!r}; supported=['omit_header', 'random_session']"
        )
    ctrl_extra = dict(base.extra_params)
    ctrl_extra.update(
        {
            "affinity_mode": "unpinned",
            "unpinned_mode": unpinned_mode,
            "routing_sensitivity": "stateless_load",
            "seed": 271,
        }
    )
    if unpinned_mode == "omit_header":
        ctrl_extra.update(
            {
                "dp_routing_owner": "external_router",
                "routing_mode": "disabled",
                "wire_mode": "none",
                "session_id_header": "",
            }
        )
    else:
        ctrl_extra.update(
            {
                "dp_routing_owner": "external_router",
                "routing_mode": "session_header_only",
                "wire_mode": "session_header",
            }
        )
    templates.append(
        AtomStageTemplate(
            stage_suffix="router_session_unpinned",
            profile=base.profile,
            concurrency=base.concurrency,
            num_requests=base.num_requests,
            prompt_tokens=base.prompt_tokens,
            max_tokens=base.max_tokens,
            estimated_duration_sec=base.estimated_duration_sec,
            extra_params=ctrl_extra,
        )
    )
    return tuple(templates)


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
    execution_policy: dict[str, Any] | None = None,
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
    policy = _normalize_execution_policy(execution_policy, recipe_id=recipe_id)
    from inferbench.domain.routing_policy import normalize_legacy_routing_inputs

    routing_input = dict(routing_overrides or {})
    routing_input["topology_auto"] = bool(topology_auto)
    resolved_routing_overrides, routing_warnings = normalize_legacy_routing_inputs(routing_input)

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

    stages: list[dict[str, Any]] = []
    resolved_engines: dict[str, str] = {}
    engine_decisions: dict[str, dict[str, Any]] = {}
    seq = 1
    for atom in atoms:
        decision = resolve_atom_engine_decision(
            atom,
            requested_engine=engine,
            available_engines=available_engines,
        )
        resolved_eng = decision.engine
        resolved_engines[atom.atom_id] = resolved_eng
        engine_decisions[atom.atom_id] = decision.to_dict()
        atom_ov = dict(ov_map.get(atom.atom_id) or {})
        atom_extra_ov = dict(atom_ov.pop("extra_params", {}) or {})
        stage_templates = _expand_atom_stage_templates(
            atom,
            recipe_id=recipe_id,
            atom_ov=atom_ov,
            atom_extra_ov=atom_extra_ov,
        )

        for tmpl in stage_templates:
            is_unpinned_omit = (
                tmpl.profile == "router_session_affinity"
                and str(tmpl.extra_params.get("affinity_mode", "")).strip().lower() == "unpinned"
                and str(tmpl.extra_params.get("unpinned_mode", "omit_header")).strip().lower() == "omit_header"
            )
            extra = dict(tmpl.extra_params)
            if is_unpinned_omit:
                extra.update(
                    {
                        k: v
                        for k, v in atom_extra_ov.items()
                        if k not in ("affinity_mode", "session_id_header", "routing_mode", "wire_mode", "seed")
                    }
                )
            else:
                extra.update(atom_extra_ov)
            extra.setdefault("atom_id", atom.atom_id)
            extra.setdefault("atom_category", atom.category)
            extra["semantic_scope"] = "full" if tmpl.profile == "env_probe" else decision.semantic_scope
            extra["engine_selection_reason"] = decision.reason
            extra["telemetry_level"] = "per_request" if tmpl.profile == "env_probe" else decision.telemetry_level
            extra["execution_policy"] = dict(policy)
            for flat_key in (
                "warmup_requests",
                "transient_retry_max",
                "circuit_breaker_threshold",
                "worker_processes",
                "hbm_abort_pct",
            ):
                if flat_key in policy:
                    extra.setdefault(flat_key, policy[flat_key])
            if "request_rate" in policy and "request_rate" not in atom_extra_ov and tmpl.profile != "env_probe":
                extra["request_rate"] = policy["request_rate"]
            if "slo_ttft_ms" in policy:
                extra["slo_ttft_ms"] = policy["slo_ttft_ms"]
            if "slo_tpot_ms" in policy:
                extra["slo_tpot_ms"] = policy["slo_tpot_ms"]
            if tmpl.profile == "soak_endurance":
                if "duration_sec" not in atom_extra_ov and "soak_duration_sec" in policy:
                    extra["duration_sec"] = int(policy["soak_duration_sec"])
                dur = int(extra.get("duration_sec", tmpl.estimated_duration_sec) or 300)
                if "window_sec" not in atom_extra_ov:
                    extra["window_sec"] = 300 if dur >= 7200 else (120 if dur >= 1200 else 60)
            if not urls and target_port:
                extra.setdefault("target_port", int(target_port))
            extra.setdefault("routing_sensitivity", atom.routing_sensitivity)
            for _rk, _rv in resolved_routing_overrides.items():
                if is_unpinned_omit and _rk in ("session_id_header", "routing_mode", "wire_mode"):
                    continue
                extra.setdefault(_rk, _rv)

            is_probe = tmpl.profile == "env_probe"
            def_conc = tmpl.concurrency if is_probe else max(1, int(round(tmpl.concurrency * scale)))
            def_reqs = tmpl.num_requests if is_probe else max(1, int(round(tmpl.num_requests * scale)))
            if (
                tmpl.profile == "router_session_affinity"
                and "num_requests" not in atom_ov
                and ("sessions" in atom_extra_ov or "turns_per_session" in atom_extra_ov)
            ):
                eff_sessions = max(1, int(extra.get("sessions") or atom_ov.get("concurrency", def_conc)))
                eff_turns = max(1, int(extra.get("turns_per_session") or 4))
                def_reqs = eff_sessions * eff_turns
            est_dur = int(atom_ov.get("estimated_duration_sec", tmpl.estimated_duration_sec))
            if tmpl.profile == "soak_endurance" and "duration_sec" in extra:
                est_dur = max(est_dur, int(extra["duration_sec"]))

            st: dict[str, Any] = {
                "seq_no": seq,
                "stage_name": f"{seq:02d}_{tmpl.stage_suffix}",
                "node_id": "" if service_id else node_id,
                "profile": tmpl.profile,
                "load_mode": load_mode,
                "engine": LoadGenEngine.HTTPX.value if is_probe else resolved_eng,
                "model": str(atom_ov.get("model", model)),
                "concurrency": max(1, int(atom_ov.get("concurrency", def_conc))),
                "num_requests": max(1, int(atom_ov.get("num_requests", def_reqs))),
                "prompt_tokens": int(atom_ov.get("prompt_tokens", tmpl.prompt_tokens)),
                "max_tokens": int(atom_ov.get("max_tokens", tmpl.max_tokens)),
                "estimated_duration_sec": max(1, est_dur),
                "extra_params": extra,
            }
            if service_id:
                st["service_id"] = service_id
            if isolation_policy:
                st["isolation_policy"] = isolation_policy
            if urls:
                st["target_urls"] = list(urls)
            stages.append(st)
            seq += 1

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
        },
    }
    out["target"] = {"node_id": str(node_id or ""), "service_id": str(service_id or "")}
    out["routing"] = routing_payload
    out["warnings"] = list(routing_warnings)
    return out
