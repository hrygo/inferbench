"""Registry of all built-in custom benchmark profiles."""

from inferbench.adapters.loadgen.httpx_engine import ProfileBuilder
from inferbench.adapters.loadgen.profiles.ab import build_ab_requests
from inferbench.adapters.loadgen.profiles.atomic_profiles import (
    build_coding_branching_tree_requests,
    build_heavy_tail_replay_requests,
    build_prefill_decode_interference_requests,
    build_prefix_cold_warm_requests,
    build_prefix_ratio_matrix_requests,
    build_spec_decode_code_edit_requests,
    build_tool_call_gate_requests,
)
from inferbench.adapters.loadgen.profiles.coding_long_horizon import build_coding_long_horizon_requests
from inferbench.adapters.loadgen.profiles.conversation_replay import build_conversation_replay_requests
from inferbench.adapters.loadgen.profiles.extended_profiles import (
    build_kv_cache_eviction_thrash_requests,
    build_poisson_burst_arrival_requests,
    build_rag_shared_knowledge_qa_requests,
    build_reasoning_cot_asymmetric_requests,
    build_soak_endurance_requests,
    build_structured_json_constrained_requests,
)
from inferbench.adapters.loadgen.profiles.intel import build_intel_requests
from inferbench.adapters.loadgen.profiles.parity import build_parity_requests
from inferbench.adapters.loadgen.profiles.router_session_affinity import (
    build_router_session_affinity_requests,
)
from inferbench.adapters.loadgen.profiles.standard import build_standard_requests
from inferbench.adapters.loadgen.profiles.zipf_multiturn import build_zipf_multiturn_requests

BUILTIN_PROFILES: dict[str, ProfileBuilder] = {
    "ab": build_ab_requests,
    "coding_long_horizon": build_coding_long_horizon_requests,
    "conversation_replay": build_conversation_replay_requests,
    "prefix_cache_zipf": build_zipf_multiturn_requests,
    "parity": build_parity_requests,
    "intel": build_intel_requests,
    "smoke": build_standard_requests,
    "embedding_rerank": build_standard_requests,
    "soak": build_standard_requests,
    "tp_quality_probe": build_standard_requests,
    "long_context": build_standard_requests,
    # Design v1.2 atomic profiles (thin gap profiles + httpx zero-dep fallbacks)
    "prefix_cold_warm": build_prefix_cold_warm_requests,
    "prefix_ratio_matrix": build_prefix_ratio_matrix_requests,
    "coding_branching_tree": build_coding_branching_tree_requests,
    "spec_decode_code_edit": build_spec_decode_code_edit_requests,
    "prefill_decode_interference": build_prefill_decode_interference_requests,
    "tool_call_gate": build_tool_call_gate_requests,
    "heavy_tail_replay": build_heavy_tail_replay_requests,
    # Design v1.3 extended best-practice profiles
    "reasoning_cot_asymmetric": build_reasoning_cot_asymmetric_requests,
    "kv_cache_eviction_thrash": build_kv_cache_eviction_thrash_requests,
    "rag_shared_knowledge_qa": build_rag_shared_knowledge_qa_requests,
    "poisson_burst_arrival": build_poisson_burst_arrival_requests,
    "structured_json_constrained": build_structured_json_constrained_requests,
    "soak_endurance": build_soak_endurance_requests,
    "router_session_affinity": build_router_session_affinity_requests,
}

__all__ = ["BUILTIN_PROFILES"]
