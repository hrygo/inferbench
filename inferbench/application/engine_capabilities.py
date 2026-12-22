"""Engine semantic capability matrix and strict auto-routing decisions for atomic experiments."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Collection, Mapping

from inferbench.domain.models import AtomSpec, LoadGenEngine


@dataclass(frozen=True)
class EngineCapabilitySpec:
    """Declared semantic and telemetry capabilities of one load-generation engine."""

    engine: str
    supported_profiles: tuple[str, ...]
    supported_traffic_patterns: tuple[str, ...]
    telemetry_level: str  # "per_request" | "aggregate"
    semantic_completeness: str  # "full" | "generic_subset"
    known_limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "supported_profiles": list(self.supported_profiles),
            "supported_traffic_patterns": list(self.supported_traffic_patterns),
            "telemetry_level": self.telemetry_level,
            "semantic_completeness": self.semantic_completeness,
            "known_limitations": list(self.known_limitations),
        }


@dataclass(frozen=True)
class AtomEngineCapability:
    """Evaluation of whether a specific engine preserves an atom's full semantics."""

    atom_id: str
    engine: str
    semantic_scope: str  # "full" | "generic"
    telemetry_level: str  # "per_request" | "aggregate"
    can_auto_route: bool
    missing_patterns: tuple[str, ...] = ()
    reason: str = ""
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "engine": self.engine,
            "semantic_scope": self.semantic_scope,
            "telemetry_level": self.telemetry_level,
            "can_auto_route": self.can_auto_route,
            "missing_patterns": list(self.missing_patterns),
            "reason": self.reason,
            "limitations": list(self.limitations),
        }


@dataclass(frozen=True)
class EngineResolutionDecision:
    """Resolved engine selection for an atom with explicit reason and semantic scope."""

    atom_id: str
    requested_engine: str
    engine: str
    semantic_scope: str  # "full" | "generic"
    telemetry_level: str  # "per_request" | "aggregate"
    reason: str
    limitations: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "atom_id": self.atom_id,
            "requested_engine": self.requested_engine,
            "engine": self.engine,
            "semantic_scope": self.semantic_scope,
            "telemetry_level": self.telemetry_level,
            "reason": self.reason,
            "limitations": list(self.limitations),
        }


ATOM_REQUIRED_TRAFFIC_PATTERNS: dict[str, tuple[str, ...]] = {
    "env_probe_and_liveness": ("node_agent_probe",),
    "baseline_smoke": ("single_turn_uniform",),
    "prefix_cold_warm_pair": ("prefix_cold_warm", "per_request_traces"),
    "prefix_ratio_matrix": ("prefix_ratio_matrix",),
    "coding_multiturn_session": ("coding_multiturn", "tool_pause_pacing", "per_request_traces"),
    "coding_branching_tree": ("coding_branching_tree", "per_request_traces"),
    "spec_decode_code_edit": ("spec_decode_code_edit",),
    "prefill_decode_interference": ("pd_interference_mixed", "template_split_traces"),
    "context_length_ladder": ("context_length_ladder",),
    "goodput_concurrency_sweep": ("goodput_slo",),
    "tool_call_structured_gate": ("tool_call_schema_gate", "response_capture"),
    "intel_5d_eval": ("intel_question_bank", "response_capture"),
    "heavy_tail_trace_replay": ("heavy_tail_stratified",),
    "reasoning_cot_asymmetric": ("reasoning_cot_asymmetric", "reasoning_usage_split"),
    "kv_cache_eviction_thrash": ("kv_eviction_pool_rotation",),
    "rag_shared_knowledge_qa": ("rag_shared_doc_blocks", "cold_warm_split"),
    "poisson_burst_arrival": ("poisson_burst_multiplier",),
    "structured_json_constrained": ("structured_json_schema_gate", "response_capture"),
    "soak_endurance_stability": ("soak_duration_rolling_windows", "circuit_breaker_retry"),
}

_PROFILE_TO_ATOM_ID: dict[str, str] = {
    "env_probe": "env_probe_and_liveness",
    "smoke": "baseline_smoke",
    "prefix_cold_warm": "prefix_cold_warm_pair",
    "prefix_ratio_matrix": "prefix_ratio_matrix",
    "coding_long_horizon": "coding_multiturn_session",
    "coding_branching_tree": "coding_branching_tree",
    "spec_decode_code_edit": "spec_decode_code_edit",
    "prefill_decode_interference": "prefill_decode_interference",
    "long_context": "context_length_ladder",
    "ab": "goodput_concurrency_sweep",
    "tool_call_gate": "tool_call_structured_gate",
    "intel": "intel_5d_eval",
    "heavy_tail_replay": "heavy_tail_trace_replay",
    "reasoning_cot_asymmetric": "reasoning_cot_asymmetric",
    "kv_cache_eviction_thrash": "kv_cache_eviction_thrash",
    "rag_shared_knowledge_qa": "rag_shared_knowledge_qa",
    "poisson_burst_arrival": "poisson_burst_arrival",
    "structured_json_constrained": "structured_json_constrained",
    "soak_endurance": "soak_endurance_stability",
}

_ALL_HTTPX_PATTERNS: tuple[str, ...] = tuple(
    sorted({pat for pats in ATOM_REQUIRED_TRAFFIC_PATTERNS.values() for pat in pats})
)

_ALL_HTTPX_PROFILES: tuple[str, ...] = tuple(sorted(_PROFILE_TO_ATOM_ID.keys()))

ENGINE_CAPABILITY_MATRIX: dict[str, EngineCapabilitySpec] = {
    LoadGenEngine.HTTPX.value: EngineCapabilitySpec(
        engine=LoadGenEngine.HTTPX.value,
        supported_profiles=_ALL_HTTPX_PROFILES,
        supported_traffic_patterns=_ALL_HTTPX_PATTERNS,
        telemetry_level="per_request",
        semantic_completeness="full",
        known_limitations=(
            "Single-process Python asyncio ceiling at extreme concurrency unless worker_processes > 1.",
        ),
    ),
    LoadGenEngine.EVALSCOPE.value: EngineCapabilitySpec(
        engine=LoadGenEngine.EVALSCOPE.value,
        supported_profiles=("smoke", "long_context", "sla_autotune", "throughput_sweep"),
        supported_traffic_patterns=("single_turn_uniform", "context_length_ladder"),
        telemetry_level="aggregate",
        semantic_completeness="generic_subset",
        known_limitations=(
            "Produces aggregate summary only (no per-request traces or template_id split).",
            "Does not construct prefix-ratio matrices, RAG shared blocks, heavy-tail strata, branching coding trees, P/D interference, CoT split, or JSON/tool schema validation.",
        ),
    ),
    LoadGenEngine.SGLANG_BENCH.value: EngineCapabilitySpec(
        engine=LoadGenEngine.SGLANG_BENCH.value,
        supported_profiles=("long_context", "throughput_sweep"),
        supported_traffic_patterns=("context_length_ladder",),
        telemetry_level="aggregate",
        semantic_completeness="generic_subset",
        known_limitations=(
            "Portable bundle supports random-ids uniform traffic only and outputs aggregate metrics without per-request traces.",
            "Does not construct prefix-ratio matrices, RAG shared blocks, heavy-tail strata, burst multipliers, or schema/intel validation.",
        ),
    ),
    LoadGenEngine.VLLM_BENCH.value: EngineCapabilitySpec(
        engine=LoadGenEngine.VLLM_BENCH.value,
        supported_profiles=("long_context", "ab", "throughput_sweep"),
        supported_traffic_patterns=("context_length_ladder", "goodput_slo"),
        telemetry_level="aggregate",
        semantic_completeness="generic_subset",
        known_limitations=(
            "Requires native Torch/accelerator stack (not bundled in generic portable kit) and outputs aggregate metrics without per-request traces.",
            "Does not construct prefix-ratio matrices, RAG shared blocks, heavy-tail strata, burst multipliers, or schema/intel validation.",
        ),
    ),
}


def get_engine_capability(engine: str) -> EngineCapabilitySpec:
    eng = LoadGenEngine(str(engine).strip().lower()).value
    return ENGINE_CAPABILITY_MATRIX[eng]


def evaluate_atom_engine_capability(atom: AtomSpec, engine: str) -> AtomEngineCapability:
    """Evaluate semantic compatibility between an AtomSpec and a LoadGenEngine."""

    eng = LoadGenEngine(str(engine).strip().lower()).value
    spec = ENGINE_CAPABILITY_MATRIX[eng]

    if atom.atom_id == "env_probe_and_liveness" or all(t.profile == "env_probe" for t in atom.stage_templates):
        if eng == LoadGenEngine.HTTPX.value:
            return AtomEngineCapability(
                atom_id=atom.atom_id,
                engine=eng,
                semantic_scope="full",
                telemetry_level="per_request",
                can_auto_route=True,
                reason="Built-in NodeAgent env_probe executes directly via httpx/control transport.",
            )
        return AtomEngineCapability(
            atom_id=atom.atom_id,
            engine=eng,
            semantic_scope="generic",
            telemetry_level=spec.telemetry_level,
            can_auto_route=False,
            missing_patterns=("node_agent_probe",),
            reason=f"External engine {eng!r} cannot execute NodeAgent env_probe.",
            limitations=spec.known_limitations,
        )

    required_patterns = ATOM_REQUIRED_TRAFFIC_PATTERNS.get(atom.atom_id, ("custom_atomic_traffic",))
    supported_patterns = set(spec.supported_traffic_patterns)
    missing_patterns = tuple(p for p in required_patterns if p not in supported_patterns)
    supported_profiles = set(spec.supported_profiles)
    missing_profiles = tuple(
        sorted({t.profile for t in atom.stage_templates if t.profile not in supported_profiles})
    )

    if not missing_patterns and not missing_profiles:
        return AtomEngineCapability(
            atom_id=atom.atom_id,
            engine=eng,
            semantic_scope="full",
            telemetry_level=spec.telemetry_level,
            can_auto_route=True,
            reason=f"Engine {eng!r} satisfies all required traffic patterns ({', '.join(required_patterns)}) for {atom.atom_id}.",
            limitations=spec.known_limitations if eng != LoadGenEngine.HTTPX.value else (),
        )

    detail_parts: list[str] = []
    if missing_patterns:
        detail_parts.append(f"unsupported patterns={','.join(missing_patterns)}")
    if missing_profiles:
        detail_parts.append(f"unsupported profiles={','.join(missing_profiles)}")
    return AtomEngineCapability(
        atom_id=atom.atom_id,
        engine=eng,
        semantic_scope="generic",
        telemetry_level=spec.telemetry_level,
        can_auto_route=False,
        missing_patterns=missing_patterns,
        reason=(
            f"Engine {eng!r} only runs generic benchmark parameters for {atom.atom_id} "
            f"({'; '.join(detail_parts)})."
        ),
        limitations=spec.known_limitations,
    )


def evaluate_profile_engine_capability(
    profile: str,
    engine: str,
    *,
    atom_id: str | None = None,
) -> AtomEngineCapability:
    """Evaluate semantic scope for a standalone StageSpec (used by PlanExperimentUseCase)."""

    eng = LoadGenEngine(str(engine).strip().lower()).value
    spec = ENGINE_CAPABILITY_MATRIX[eng]
    resolved_atom = str(atom_id or "").strip() or _PROFILE_TO_ATOM_ID.get(str(profile).strip(), "")
    if not resolved_atom:
        if eng == LoadGenEngine.HTTPX.value or profile in spec.supported_profiles:
            return AtomEngineCapability(
                atom_id=profile,
                engine=eng,
                semantic_scope="full",
                telemetry_level=spec.telemetry_level,
                can_auto_route=True,
                reason=f"Engine {eng!r} supports profile {profile!r}.",
            )
        return AtomEngineCapability(
            atom_id=profile,
            engine=eng,
            semantic_scope="generic",
            telemetry_level=spec.telemetry_level,
            can_auto_route=False,
            reason=f"Engine {eng!r} runs profile {profile!r} in generic benchmark mode.",
            limitations=spec.known_limitations,
        )

    required_patterns = ATOM_REQUIRED_TRAFFIC_PATTERNS.get(resolved_atom, ())
    supported_patterns = set(spec.supported_traffic_patterns)
    missing_patterns = tuple(p for p in required_patterns if p not in supported_patterns)
    if not missing_patterns and (eng == LoadGenEngine.HTTPX.value or profile in spec.supported_profiles):
        return AtomEngineCapability(
            atom_id=resolved_atom,
            engine=eng,
            semantic_scope="full",
            telemetry_level=spec.telemetry_level,
            can_auto_route=True,
            reason=f"Engine {eng!r} satisfies full semantics for {resolved_atom} ({profile}).",
        )
    return AtomEngineCapability(
        atom_id=resolved_atom,
        engine=eng,
        semantic_scope="generic",
        telemetry_level=spec.telemetry_level,
        can_auto_route=False,
        missing_patterns=missing_patterns,
        reason=(
            f"Engine {eng!r} lacks full atomic semantics for {resolved_atom} "
            f"(missing={','.join(missing_patterns) or profile}); degraded to generic scope."
        ),
        limitations=spec.known_limitations,
    )


def resolve_atom_engine_decision(
    atom: AtomSpec,
    *,
    requested_engine: str = "auto",
    available_engines: Collection[str] | None = None,
) -> EngineResolutionDecision:
    """Resolve the execution engine for an atom with strict semantic auto-routing."""

    if atom.atom_id == "env_probe_and_liveness" or all(t.profile == "env_probe" for t in atom.stage_templates):
        return EngineResolutionDecision(
            atom_id=atom.atom_id,
            requested_engine=str(requested_engine or "auto").strip().lower(),
            engine=LoadGenEngine.HTTPX.value,
            semantic_scope="full",
            telemetry_level="per_request",
            reason="env_probe stages always execute via built-in NodeAgent/httpx transport.",
        )

    req = str(requested_engine or "auto").strip().lower()
    if req != "auto":
        cap = evaluate_atom_engine_capability(atom, req)
        return EngineResolutionDecision(
            atom_id=atom.atom_id,
            requested_engine=req,
            engine=cap.engine,
            semantic_scope=cap.semantic_scope,
            telemetry_level=cap.telemetry_level,
            reason=(
                f"Explicitly requested {cap.engine!r}: {cap.reason}"
                if cap.semantic_scope == "full"
                else f"Explicitly requested {cap.engine!r} (degraded to generic): {cap.reason}"
            ),
            limitations=cap.limitations,
        )

    avail_set = {str(e).strip().lower() for e in (available_engines or ())}
    skipped_reasons: list[str] = []
    for cand in atom.preferred_engines:
        cand_norm = LoadGenEngine(str(cand).strip().lower()).value
        cap = evaluate_atom_engine_capability(atom, cand_norm)
        if not cap.can_auto_route:
            skipped_reasons.append(f"{cand_norm}:generic_only")
            continue
        if cand_norm == LoadGenEngine.HTTPX.value or cand_norm in avail_set:
            reason = cap.reason
            if skipped_reasons:
                reason = f"{reason} Skipped non-semantic candidates: {', '.join(skipped_reasons)}."
            return EngineResolutionDecision(
                atom_id=atom.atom_id,
                requested_engine="auto",
                engine=cand_norm,
                semantic_scope=cap.semantic_scope,
                telemetry_level=cap.telemetry_level,
                reason=reason,
                limitations=cap.limitations,
            )
        skipped_reasons.append(f"{cand_norm}:unavailable")

    fb = LoadGenEngine(atom.fallback_engine).value
    fb_cap = evaluate_atom_engine_capability(atom, fb)
    suffix = f" Skipped candidates: {', '.join(skipped_reasons)}." if skipped_reasons else ""
    return EngineResolutionDecision(
        atom_id=atom.atom_id,
        requested_engine="auto",
        engine=fb,
        semantic_scope=fb_cap.semantic_scope,
        telemetry_level=fb_cap.telemetry_level,
        reason=f"Auto-routed to fallback {fb!r} to preserve atomic semantics.{suffix}",
        limitations=fb_cap.limitations,
    )


def build_atom_engine_matrix(atoms: Mapping[str, AtomSpec]) -> dict[str, dict[str, dict[str, Any]]]:
    """Return full {atom_id: {engine: capability_dict}} matrix across all atoms and engines."""

    return {
        atom_id: {
            engine: evaluate_atom_engine_capability(atom, engine).to_dict()
            for engine in ENGINE_CAPABILITY_MATRIX
        }
        for atom_id, atom in atoms.items()
    }
