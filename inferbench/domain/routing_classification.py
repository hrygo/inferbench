"""Static routing-sensitivity classification for built-in atoms and profiles (domain only)."""

from __future__ import annotations

ATOM_ROUTING_SENSITIVITY: dict[str, str] = {
    "env_probe_and_liveness": "functional_only",
    "baseline_smoke": "functional_only",
    "prefix_cold_warm_pair": "session_affinity_required",
    "prefix_ratio_matrix": "session_affinity_required",
    "coding_multiturn_session": "session_affinity_required",
    "coding_branching_tree": "session_affinity_required",
    "spec_decode_code_edit": "stateless_load",
    "prefill_decode_interference": "stateless_load",
    "context_length_ladder": "stateless_load",
    "goodput_concurrency_sweep": "stateless_load",
    "tool_call_structured_gate": "functional_only",
    "intel_5d_eval": "functional_only",
    "heavy_tail_trace_replay": "stateless_load",
    "reasoning_cot_asymmetric": "stateless_load",
    "kv_cache_eviction_thrash": "session_affinity_required",
    "rag_shared_knowledge_qa": "session_affinity_required",
    "poisson_burst_arrival": "stateless_load",
    "structured_json_constrained": "functional_only",
    "soak_endurance_stability": "stateless_load",
    "router_session_affinity_kv": "session_affinity_required",
}

PROFILE_TO_ATOM_ID: dict[str, str] = {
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
    "router_session_affinity": "router_session_affinity_kv",
}
