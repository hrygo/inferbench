"""Allowlist-only metadata extractors for runtime configs, versions, and host baselines."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

_SGLANG_RUNTIME_KEYS = frozenset({
    "tp_size",
    "dp_size",
    "ep_size",
    "model_path",
    "served_model_name",
    "kv_cache_dtype",
    "mem_fraction_static",
    "speculative_algorithm",
})
_SERVER_CODE_RE = re.compile(r"(?<![A-Za-z0-9])((?:HG|AS)-\d+)(?![A-Za-z0-9])", re.IGNORECASE)
_MEM_LINE_RE = re.compile(r"(?im)^Mem:\s+(\d+)\s+")
_HCU_INDEX_RE = re.compile(r"(?m)^\s*HCU\[(\d+)\]\s*:")
_PYTHON_INFO_RE = re.compile(r'python_info\{[^}]*\bversion="([^"]+)"')
_CACHE_CONFIG_RE = re.compile(r"vllm:cache_config_info\{([^}]*)\}")
_PROM_LABEL_RE = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)="([^"]*)"')
_SPEC_COUNTER_RES = {
    "num_drafts_total": re.compile(r"(?m)^vllm:spec_decode_num_drafts_total\{[^}]*\}\s+([0-9eE.+-]+)"),
    "num_draft_tokens_total": re.compile(r"(?m)^vllm:spec_decode_num_draft_tokens_total\{[^}]*\}\s+([0-9eE.+-]+)"),
    "num_accepted_tokens_total": re.compile(r"(?m)^vllm:spec_decode_num_accepted_tokens_total\{[^}]*\}\s+([0-9eE.+-]+)"),
}
_PLACEHOLDER_VALUES = frozenset({"", "unknown", "missing"})
_POSITIVE_INT_FIELDS = frozenset({"card_count", "context_length"})


def is_sglang_server_info(payload: Any) -> bool:
    """Return True when a JSON mapping matches SGLang /get_server_info runtime shape."""
    if not isinstance(payload, Mapping):
        return False
    return bool(_SGLANG_RUNTIME_KEYS.intersection(payload.keys()))


def extract_server_code(text: str) -> str:
    match = _SERVER_CODE_RE.search(str(text or ""))
    return match.group(1).upper() if match else ""


def _present(key: str, value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in _PLACEHOLDER_VALUES
    if key in _POSITIVE_INT_FIELDS and isinstance(value, (int, float)) and not isinstance(value, bool):
        return value > 0
    return True


def merge_metadata_dict(
    base: Mapping[str, Any],
    overlay: Mapping[str, Any],
    *,
    prefer_overlay: bool = True,
) -> dict[str, Any]:
    """Merge metadata mappings field-by-field without letting empties erase real values."""
    merged = {str(k): v for k, v in base.items()}
    for raw_key, new_val in overlay.items():
        key = str(raw_key)
        if not _present(key, new_val):
            continue
        old_val = merged.get(key)
        if isinstance(old_val, Mapping) and isinstance(new_val, Mapping):
            merged[key] = merge_metadata_dict(old_val, new_val, prefer_overlay=prefer_overlay)
            continue
        if not _present(key, old_val) or prefer_overlay:
            merged[key] = new_val
    return merged


def _copy_if_present(source: Mapping[str, Any], mapping: Mapping[str, tuple[str, ...]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for target, candidates in mapping.items():
        for src_key in candidates:
            if src_key in source and source[src_key] not in (None, ""):
                out[target] = source[src_key]
                break
    return out


def extract_sglang_server_info(payload: Mapping[str, Any], member_name: str = "") -> dict[str, Any]:
    """Extract allowlisted stack/config/server_code from SGLang /get_server_info JSON."""
    stack = _copy_if_present(
        payload,
        {
            "engine_version": ("version", "sglang_version"),
            "model_name": ("served_model_name", "model_name"),
            "model_path": ("model_path",),
        },
    )
    if stack or is_sglang_server_info(payload):
        stack.setdefault("engine_name", "sglang")
    config = _copy_if_present(
        payload,
        {
            "served_model_name": ("served_model_name", "model_name"),
            "tp_size": ("tp_size",),
            "dp_size": ("dp_size",),
            "ep_size": ("ep_size",),
            "pp_size": ("pp_size",),
            "context_length": ("context_length", "max_model_len"),
            "kv_cache_dtype": ("kv_cache_dtype",),
            "chunked_prefill_size": ("chunked_prefill_size",),
            "max_running_requests": ("max_running_requests",),
            "mem_fraction_static": ("mem_fraction_static",),
            "cuda_graph_max_bs": ("cuda_graph_max_bs", "cuda_graph_max_bs_decode"),
            "chat_template": ("chat_template",),
            "reasoning_parser": ("reasoning_parser",),
            "tool_call_parser": ("tool_call_parser",),
            "speculative_algorithm": ("speculative_algorithm",),
            "speculative_num_draft_tokens": ("speculative_num_draft_tokens",),
            "speculative_block_size": ("speculative_block_size", "speculative_dspark_block_size"),
            "moe_a2a_backend": ("moe_a2a_backend",),
        },
    )
    out: dict[str, Any] = {}
    if stack:
        out["stack"] = stack
    if config:
        out["config"] = config
    server_code = extract_server_code(member_name)
    if server_code:
        out["hw_observation"] = {"server_code": server_code}
    return out


def extract_models_info(payload: Any, member_name: str = "") -> dict[str, Any]:
    """Extract allowlisted stack/config fields from OpenAI /v1/models JSON."""
    if not isinstance(payload, Mapping):
        return {}
    data = payload.get("data")
    first = data[0] if isinstance(data, list) and data and isinstance(data[0], Mapping) else None
    if not first:
        return {}
    stack = _copy_if_present(
        first,
        {
            "engine_name": ("owned_by",),
            "model_name": ("id",),
            "model_path": ("root",),
        },
    )
    config = _copy_if_present(
        first,
        {
            "served_model_name": ("id",),
            "context_length": ("max_model_len",),
        },
    )
    out: dict[str, Any] = {}
    if stack:
        out["stack"] = stack
    if config:
        out["config"] = config
    server_code = extract_server_code(member_name)
    if server_code:
        out["hw_observation"] = {"server_code": server_code}
    return out


def extract_host_baseline_text(text: str, member_name: str = "") -> dict[str, Any]:
    """Extract numeric RAM/card counts and server_code from host_baseline_*.txt without keeping raw text."""
    hw: dict[str, Any] = {}
    header_code = ""
    for line in text.splitlines()[:5]:
        if "===" in line:
            header_code = extract_server_code(line)
            if header_code:
                break
    server_code = header_code or extract_server_code(member_name)
    if server_code:
        hw["server_code"] = server_code
    mem_match = _MEM_LINE_RE.search(text)
    if mem_match:
        ram_mib = int(mem_match.group(1))
        if ram_mib > 0:
            hw["ram_gb"] = round(ram_mib / 1024.0, 1)
    hcu_indices = set(_HCU_INDEX_RE.findall(text))
    if hcu_indices:
        hw["card_count"] = len(hcu_indices)
    return {"hw_observation": hw} if hw else {}


def extract_prometheus_meta_text(text: str, member_name: str = "") -> dict[str, Any]:
    """Extract allowlisted version/cache/spec-decode fields from Prometheus metrics text."""
    out: dict[str, Any] = {}
    py_match = _PYTHON_INFO_RE.search(text)
    if py_match:
        out["stack"] = {"python_version": py_match.group(1)}
    cache_match = _CACHE_CONFIG_RE.search(text)
    if cache_match:
        labels = dict(_PROM_LABEL_RE.findall(cache_match.group(1)))
        cfg: dict[str, Any] = {}
        if labels.get("cache_dtype"):
            cfg["kv_cache_dtype"] = labels["cache_dtype"]
        if labels.get("gpu_memory_utilization"):
            try:
                cfg["mem_fraction_static"] = float(labels["gpu_memory_utilization"])
            except ValueError:
                pass
        if cfg:
            out["config"] = cfg
    counters: dict[str, float] = {}
    for key, regex in _SPEC_COUNTER_RES.items():
        match = regex.search(text)
        if match:
            try:
                counters[key] = float(match.group(1))
            except ValueError:
                continue
    if counters:
        draft_tok = counters.get("num_draft_tokens_total")
        accepted = counters.get("num_accepted_tokens_total")
        if draft_tok and draft_tok > 0 and accepted is not None:
            counters["accept_rate"] = round(accepted / draft_tok, 4)
        out["spec_decode_counters_json"] = counters
    server_code = extract_server_code(member_name)
    if server_code and out:
        out["hw_observation"] = {"server_code": server_code}
    return out
