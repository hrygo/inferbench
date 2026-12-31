"""Pure-domain Single Source of Truth (SSOT) for built-in atomic experiment metadata.

Keeping static atom declarations in ``domain/`` lets ``domain``, ``application``,
and ``adapters`` derive routing sensitivity, profile-to-atom mapping, required
traffic patterns, response validators, and insight extractors from one table
without violating Clean Architecture dependency boundaries.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class AtomDeclaration:
    """Declarative domain metadata for a single built-in atomic experiment."""

    atom_id: str
    primary_profile: str
    routing_sensitivity: str
    required_traffic_patterns: tuple[str, ...]
    response_validator: str = ""
    insight_extractor: str = ""
    capture_responses: bool = False
    eval_archive: bool = False


_DECLARATIONS: tuple[AtomDeclaration, ...] = (
    AtomDeclaration(
        atom_id="env_probe_and_liveness",
        primary_profile="env_probe",
        routing_sensitivity="functional_only",
        required_traffic_patterns=("node_agent_probe",),
    ),
    AtomDeclaration(
        atom_id="cache_cleanup",
        primary_profile="cache_cleanup",
        routing_sensitivity="functional_only",
        required_traffic_patterns=("engine_cache_cleanup",),
    ),
    AtomDeclaration(
        atom_id="baseline_smoke",
        primary_profile="smoke",
        routing_sensitivity="functional_only",
        required_traffic_patterns=("single_turn_uniform",),
        insight_extractor="single_stream_tps",
    ),
    AtomDeclaration(
        atom_id="prefix_cold_warm_pair",
        primary_profile="prefix_cold_warm",
        routing_sensitivity="session_affinity_required",
        required_traffic_patterns=("prefix_cold_warm", "per_request_traces"),
        insight_extractor="cold_warm_speedup",
    ),
    AtomDeclaration(
        atom_id="prefix_ratio_matrix",
        primary_profile="prefix_ratio_matrix",
        routing_sensitivity="session_affinity_required",
        required_traffic_patterns=("prefix_ratio_matrix",),
    ),
    AtomDeclaration(
        atom_id="coding_multiturn_session",
        primary_profile="coding_long_horizon",
        routing_sensitivity="session_affinity_required",
        required_traffic_patterns=("coding_multiturn", "tool_pause_pacing", "per_request_traces"),
        insight_extractor="single_stream_tps",
    ),
    AtomDeclaration(
        atom_id="coding_branching_tree",
        primary_profile="coding_branching_tree",
        routing_sensitivity="session_affinity_required",
        required_traffic_patterns=("coding_branching_tree", "per_request_traces"),
        insight_extractor="cold_warm_speedup",
    ),
    AtomDeclaration(
        atom_id="spec_decode_code_edit",
        primary_profile="spec_decode_code_edit",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("spec_decode_code_edit",),
        insight_extractor="single_stream_tps",
    ),
    AtomDeclaration(
        atom_id="prefill_decode_interference",
        primary_profile="prefill_decode_interference",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("pd_interference_mixed", "template_split_traces"),
        insight_extractor="pd_interference",
    ),
    AtomDeclaration(
        atom_id="context_length_ladder",
        primary_profile="long_context",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("context_length_ladder",),
        insight_extractor="single_stream_tps",
    ),
    AtomDeclaration(
        atom_id="goodput_concurrency_sweep",
        primary_profile="ab",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("goodput_slo",),
        insight_extractor="goodput",
    ),
    AtomDeclaration(
        atom_id="tool_call_structured_gate",
        primary_profile="tool_call_gate",
        routing_sensitivity="functional_only",
        required_traffic_patterns=("tool_call_schema_gate", "response_capture"),
        response_validator="tool_call",
        insight_extractor="validation_and_reasoning",
        capture_responses=True,
        eval_archive=True,
    ),
    AtomDeclaration(
        atom_id="intel_5d_eval",
        primary_profile="intel",
        routing_sensitivity="functional_only",
        required_traffic_patterns=("intel_question_bank", "response_capture"),
        capture_responses=True,
        eval_archive=True,
    ),
    AtomDeclaration(
        atom_id="heavy_tail_trace_replay",
        primary_profile="heavy_tail_replay",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("heavy_tail_stratified",),
    ),
    AtomDeclaration(
        atom_id="reasoning_cot_asymmetric",
        primary_profile="reasoning_cot_asymmetric",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("reasoning_cot_asymmetric", "reasoning_usage_split"),
        insight_extractor="validation_and_reasoning",
    ),
    AtomDeclaration(
        atom_id="kv_cache_eviction_thrash",
        primary_profile="kv_cache_eviction_thrash",
        routing_sensitivity="session_affinity_required",
        required_traffic_patterns=("kv_eviction_pool_rotation",),
    ),
    AtomDeclaration(
        atom_id="rag_shared_knowledge_qa",
        primary_profile="rag_shared_knowledge_qa",
        routing_sensitivity="session_affinity_required",
        required_traffic_patterns=("rag_shared_doc_blocks", "cold_warm_split"),
        insight_extractor="cold_warm_speedup",
    ),
    AtomDeclaration(
        atom_id="poisson_burst_arrival",
        primary_profile="poisson_burst_arrival",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("poisson_burst_multiplier",),
    ),
    AtomDeclaration(
        atom_id="structured_json_constrained",
        primary_profile="structured_json_constrained",
        routing_sensitivity="functional_only",
        required_traffic_patterns=("structured_json_schema_gate", "response_capture"),
        response_validator="json_schema",
        insight_extractor="validation_and_reasoning",
        capture_responses=True,
    ),
    AtomDeclaration(
        atom_id="soak_endurance_stability",
        primary_profile="soak_endurance",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("soak_duration_rolling_windows", "circuit_breaker_retry"),
        insight_extractor="soak",
    ),
    AtomDeclaration(
        atom_id="conversation_trace_replay",
        primary_profile="conversation_replay",
        routing_sensitivity="session_affinity_required",
        required_traffic_patterns=("conversation_trace_replay", "per_request_traces"),
    ),
    AtomDeclaration(
        atom_id="numeric_logprob_parity",
        primary_profile="parity",
        routing_sensitivity="functional_only",
        required_traffic_patterns=("numeric_logprob_parity", "response_capture"),
        response_validator="parity",
        insight_extractor="parity",
        capture_responses=True,
    ),
    AtomDeclaration(
        atom_id="embedding_rerank_throughput",
        primary_profile="embedding_rerank",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("embedding_rerank_protocol",),
        insight_extractor="embedding_rerank",
    ),
    AtomDeclaration(
        atom_id="disaggregated_pd_transfer",
        primary_profile="disaggregated_pd_transfer",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("disaggregated_pd_transfer", "template_split_traces"),
        insight_extractor="pd_disaggregation",
    ),
    AtomDeclaration(
        atom_id="slo_knee_point_finder",
        primary_profile="slo_knee_point_finder",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("slo_knee_adaptive_search", "goodput_slo"),
        insight_extractor="slo_knee",
    ),
    AtomDeclaration(
        atom_id="multi_lora_adapter_switch",
        primary_profile="multi_lora_adapter_switch",
        routing_sensitivity="stateless_load",
        required_traffic_patterns=("multi_lora_adapter_switch", "template_split_traces"),
        insight_extractor="multi_lora",
    ),
    AtomDeclaration(
        atom_id="router_session_affinity_kv",
        primary_profile="router_session_affinity",
        routing_sensitivity="session_affinity_required",
        required_traffic_patterns=("router_session_affinity", "session_ordered_multiturn", "per_request_traces"),
        insight_extractor="router_session_affinity",
    ),
)

ATOM_DECLARATIONS: Mapping[str, AtomDeclaration] = MappingProxyType(
    {decl.atom_id: decl for decl in _DECLARATIONS}
)


def derive_atom_routing_sensitivity() -> dict[str, str]:
    """Return ``{atom_id: routing_sensitivity}`` derived from ``ATOM_DECLARATIONS``."""
    return {decl.atom_id: decl.routing_sensitivity for decl in _DECLARATIONS}


def derive_profile_to_atom_id() -> dict[str, str]:
    """Return ``{primary_profile: atom_id}`` derived from ``ATOM_DECLARATIONS``."""
    return {decl.primary_profile: decl.atom_id for decl in _DECLARATIONS}


def derive_atom_required_traffic_patterns() -> dict[str, tuple[str, ...]]:
    """Return ``{atom_id: required_traffic_patterns}`` derived from ``ATOM_DECLARATIONS``."""
    return {decl.atom_id: decl.required_traffic_patterns for decl in _DECLARATIONS}


def derive_capture_profiles() -> frozenset[str]:
    """Return the set of primary profiles that require response capture."""
    return frozenset(decl.primary_profile for decl in _DECLARATIONS if decl.capture_responses)


def derive_eval_archive_profiles() -> frozenset[str]:
    """Return the set of primary profiles that write an eval/probe archive."""
    return frozenset(decl.primary_profile for decl in _DECLARATIONS if decl.eval_archive)


__all__ = [
    "ATOM_DECLARATIONS",
    "AtomDeclaration",
    "derive_atom_required_traffic_patterns",
    "derive_atom_routing_sensitivity",
    "derive_capture_profiles",
    "derive_eval_archive_profiles",
    "derive_profile_to_atom_id",
]
