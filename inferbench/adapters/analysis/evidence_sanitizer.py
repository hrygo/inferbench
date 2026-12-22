"""Whitelist-only normalization of untrusted benchmark payloads for the evidence vault."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from inferbench.domain.calculators import percentile
from inferbench.domain.intelligence import infer_intel_dimension, normalize_intel_source_suite
from inferbench.domain.policies import redact_text

PERF_SCALAR_FIELDS = frozenset({
    "schema", "created_at", "label", "profile", "suite_name", "stage_name", "concurrency",
    "ok_count", "total_count", "error_count", "wall_sec", "wall_tps", "agg_output_tps",
    "output_tps", "ttft_p50_ms", "ttft_p95_ms", "ttft_avg_ms", "tpot_p50_ms", "tpot_p95_ms",
    "cold_ttft_avg_ms", "warm_ttft_p50_ms", "warm_tpot_p50_ms", "avg_prompt_tokens",
    "avg_output_tokens", "med_output_tokens", "cache_hit_rate", "warm_cache_hit_rate",
    "token_events_zero_count", "h1_tpot_p50_ms", "h2_tpot_p50_ms", "finish_reason_json",
    "errors_summary_json", "server_code", "engine", "engine_name", "engine_version",
    "model", "model_name", "model_path", "python_version", "torch_version", "version_status",
})
CONFIG_FIELDS = frozenset({
    "served_model_name", "tp_size", "dp_size", "ep_size", "pp_size", "context_length",
    "kv_cache_dtype", "chunked_prefill_size", "max_running_requests", "mem_fraction_static",
    "cuda_graph_max_bs", "chat_template", "reasoning_parser", "tool_call_parser",
    "speculative_algorithm", "speculative_num_draft_tokens", "speculative_block_size",
    "moe_a2a_backend", "argv_sanitized_json", "env_sanitized_json",
})
STACK_FIELDS = frozenset({
    "engine_name", "engine_version", "image_ref", "image_digest", "python_version",
    "torch_version", "runtime_sdk", "runtime_sdk_version", "model_name", "model_path",
    "model_quant", "version_status", "extra_versions_json",
})
OBSERVATION_FIELDS = frozenset({
    "server_code", "hardware_spec_id", "catalog_version", "observed_vendor", "observed_model",
    "card_count", "vram_per_card_gb", "total_vram_gb", "cpu_model", "cpu_cores", "ram_gb",
    "interconnect_type", "os_release", "kernel_version", "driver_version", "firmware_version",
    "topology_json", "captured_at",
})
RAW_REQUEST_FIELDS = frozenset({
    "ok", "finish_reason", "ttft_ms", "tpot_ms", "ttfc_ms", "itl_p50_ms", "itl_p95_ms",
    "itl_p99_ms", "e2e_ms", "prompt_tokens", "completion_tokens", "cached_tokens",
    "token_events", "req_idx", "turn", "is_revisit",
})
INTEL_RECORD_FIELDS = frozenset({
    "suite", "dimension", "expected", "tests", "needles", "expected_needles", "answer", "output",
    "raw_response", "http_status", "ok", "error", "truncated", "finish_reason", "max_logprob_diff",
    "exact_match", "run1", "run2", "run_idx", "target_tokens", "case_id", "probe_id", "grader_type",
    "category", "difficulty", "suite_version", "source_suite", "source_version", "lang",
    "tool_calls", "reasoning_content",
    "completion_tokens", "problem",
})
_PROBLEM_ALLOW_FIELDS = frozenset({
    "question_id", "difficulty", "starter_code", "public_test_cases", "metadata",
})
_SENSITIVE_CONFIG_KEYS = frozenset({
    "argv", "argv_sanitized_json", "command_line", "cmdline", "env", "env_sanitized_json",
})
_ENV_ALLOW_RE = re.compile(
    r"^(?:CUDA|NCCL|NVIDIA|HIP|ROCR|HSA|ASCEND|PYTHON|OMP|MKL|TOKENIZERS|SGLANG|VLLM|"
    r"TRANSFORMERS|MODEL)_?[A-Z0-9_]*$|^(?:HF_HOME|PATH|LD_LIBRARY_PATH)$"
)
_SENSITIVE_FLAG_RE = re.compile(
    r"(?i)^--?(?:api[-_]?key|auth[-_]?token|access[-_]?token|refresh[-_]?token|hf[-_]?token|"
    r"cluster[-_]?token|password|passwd|secret|credential|private[-_]?key)(?:=(.*))?$"
)
_SENSITIVE_NAME_RE = re.compile(
    r"(?i)(?:^|[^a-z0-9])(?:api[_-]?key|auth[_-]?token|access[_-]?token|refresh[_-]?token|"
    r"hf[_-]?token|cluster[_-]?token|password|passwd|secret|credential|private[_-]?key)(?:$|[^a-z0-9])"
)


def _normalized_key(key: Any) -> str:
    return re.sub(r"[^a-z0-9]", "", str(key).lower())


def _safe_scalar(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return redact_text(value)
    return None


def _safe_tree(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(key): _safe_tree(item) for key, item in value.items() if _normalized_key(key) not in {"password", "passwd", "apikey", "accesstoken", "authtoken", "secret", "credential"}}
    if isinstance(value, list):
        return [_safe_tree(item) for item in value]
    return _safe_scalar(value)


def secret_scan_view(value: Any) -> Any:
    """Mask command/environment containers that are intentionally sanitized before scanning."""
    if isinstance(value, Mapping):
        view: dict[str, Any] = {}
        for key, item in value.items():
            if str(key) in _SENSITIVE_CONFIG_KEYS or _normalized_key(key) in {_normalized_key(name) for name in _SENSITIVE_CONFIG_KEYS}:
                view[str(key)] = "[SANITIZED]"
            else:
                view[str(key)] = secret_scan_view(item)
        return view
    if isinstance(value, list):
        return [secret_scan_view(item) for item in value]
    return value


def sanitize_command_args(value: Any) -> list[str]:
    if isinstance(value, str):
        raw_args = value.split()
    elif isinstance(value, (list, tuple)):
        raw_args = [str(item) for item in value]
    else:
        return []
    sanitized: list[str] = []
    redact_next = False
    for raw in raw_args[:512]:
        match = _SENSITIVE_FLAG_RE.match(raw)
        if match:
            flag = raw.split("=", 1)[0]
            sanitized.append(f"{flag}=[REDACTED]" if "=" in raw else flag)
            redact_next = "=" not in raw
            continue
        if redact_next:
            sanitized.append("[REDACTED]")
            redact_next = False
            continue
        sanitized.append(redact_text(raw)[:2048])
    return sanitized


def sanitize_environment(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    sanitized: dict[str, str] = {}
    for key, item in sorted(value.items(), key=lambda pair: str(pair[0])):
        name = str(key)
        if not _ENV_ALLOW_RE.fullmatch(name):
            continue
        if _SENSITIVE_NAME_RE.search(name):
            sanitized[name] = "[REDACTED]"
            continue
        rendered = redact_text(str(item))
        sanitized[name] = "[REDACTED]" if "***REDACTED***" in rendered else rendered[:4096]
    return sanitized


def sanitize_config(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key in sorted(CONFIG_FIELDS):
        if key in value and key not in {"argv_sanitized_json", "env_sanitized_json"}:
            scalar = _safe_scalar(value[key])
            if scalar is not None:
                out[key] = scalar
    if "cuda_graph_max_bs" not in out and value.get("cuda_graph_max_bs_decode") is not None:
        scalar = _safe_scalar(value["cuda_graph_max_bs_decode"])
        if scalar is not None:
            out["cuda_graph_max_bs"] = scalar
    if "speculative_block_size" not in out and value.get("speculative_dspark_block_size") is not None:
        scalar = _safe_scalar(value["speculative_dspark_block_size"])
        if scalar is not None:
            out["speculative_block_size"] = scalar
    argv = value.get("argv_sanitized_json") or value.get("argv") or value.get("cmdline") or value.get("command_line")
    if argv is not None:
        out["argv_sanitized_json"] = sanitize_command_args(argv)
    env = value.get("env_sanitized_json") or value.get("env")
    if env is not None:
        out["env_sanitized_json"] = sanitize_environment(env)
    return out


def sanitize_stack(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key in sorted(STACK_FIELDS):
        if key not in value:
            continue
        item = value[key]
        if key == "extra_versions_json" and isinstance(item, Mapping):
            out[key] = _safe_tree(item)
            continue
        scalar = _safe_scalar(item)
        if scalar is not None:
            out[key] = scalar
    return out


def sanitize_observation(value: Any) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, Any] = {}
    for key in sorted(OBSERVATION_FIELDS):
        if key not in value:
            continue
        item = value[key]
        if key == "topology_json" and isinstance(item, Mapping):
            out[key] = _safe_tree(item)
            continue
        scalar = _safe_scalar(item)
        if scalar is not None:
            out[key] = scalar
    return out


def _sanitize_raw_requests(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    rows: list[dict[str, Any]] = []
    for item in value[:100_000]:
        if not isinstance(item, Mapping):
            continue
        row = {
            key: _safe_scalar(item[key])
            for key in sorted(RAW_REQUEST_FIELDS)
            if key in item and _safe_scalar(item[key]) is not None
        }
        if row:
            rows.append(row)
    return rows


def _sanitize_perf_stage(stage: Mapping[str, Any]) -> dict[str, Any]:
    out = {key: _safe_scalar(stage[key]) for key in sorted(PERF_SCALAR_FIELDS) if key in stage and _safe_scalar(stage[key]) is not None}
    metrics = stage.get("metrics")
    if isinstance(metrics, Mapping):
        out["metrics"] = _sanitize_perf_stage(metrics)
    raw_requests = stage.get("raw_requests")
    if isinstance(raw_requests, list):
        sanitized_requests = _sanitize_raw_requests(raw_requests)
        if sanitized_requests:
            out["raw_requests"] = sanitized_requests
    return out


def sanitize_perf_payload(payload: Any) -> dict[str, Any]:
    if isinstance(payload, list):
        source: Mapping[str, Any] = {"stages": payload}
    elif isinstance(payload, Mapping):
        source = payload
    else:
        return {}
    out = {key: _safe_scalar(source[key]) for key in sorted(PERF_SCALAR_FIELDS) if key in source and _safe_scalar(source[key]) is not None}
    if isinstance(source.get("stages"), list):
        out["stages"] = [_sanitize_perf_stage(item) for item in source["stages"] if isinstance(item, Mapping)]
    if isinstance(source.get("raw_requests"), list):
        sanitized_requests = _sanitize_raw_requests(source["raw_requests"])
        if sanitized_requests:
            out["raw_requests"] = sanitized_requests
    if isinstance(source.get("config"), Mapping):
        out["config"] = sanitize_config(source["config"])
    if isinstance(source.get("instance_config"), Mapping):
        out["instance_config"] = sanitize_config(source["instance_config"])
    if isinstance(source.get("stack"), Mapping):
        out["stack"] = sanitize_stack(source["stack"])
    if isinstance(source.get("sw_stack"), Mapping):
        out["sw_stack"] = sanitize_stack(source["sw_stack"])
    if isinstance(source.get("server_info"), Mapping):
        out["server_info"] = sanitize_observation(source["server_info"])
    if isinstance(source.get("hw_observation"), Mapping):
        out["hw_observation"] = sanitize_observation(source["hw_observation"])
    stack_source = dict(out.get("stack") or {})
    for target, candidates in {
        "engine_name": ("engine_name", "engine"),
        "engine_version": ("engine_version",),
        "model_name": ("model_name", "model"),
        "model_path": ("model_path",),
        "python_version": ("python_version",),
        "torch_version": ("torch_version",),
        "version_status": ("version_status",),
    }.items():
        value = next((source.get(key) for key in candidates if source.get(key) not in (None, "")), None)
        if value is not None and target not in stack_source:
            stack_source[target] = value
    stack = sanitize_stack(stack_source)
    if stack:
        out["stack"] = stack
    observation_source = dict(out.get("hw_observation") or {})
    for target, candidates in {
        "server_code": ("server_code",),
        "observed_vendor": ("observed_vendor", "vendor"),
        "observed_model": ("observed_model", "gpu_model"),
        "captured_at": ("captured_at", "created_at"),
    }.items():
        value = next((source.get(key) for key in candidates if source.get(key) not in (None, "")), None)
        if value is not None and target not in observation_source:
            observation_source[target] = value
    hw_observation = sanitize_observation(observation_source)
    if hw_observation:
        out["hw_observation"] = hw_observation
    config_source = dict(out.get("config") or {})
    for target, candidates in {
        "served_model_name": ("served_model_name", "model"),
        "tp_size": ("tp_size",),
        "dp_size": ("dp_size",),
        "ep_size": ("ep_size",),
        "pp_size": ("pp_size",),
        "speculative_algorithm": ("speculative_algorithm",),
        "speculative_num_draft_tokens": ("speculative_num_draft_tokens",),
    }.items():
        value = next((source.get(key) for key in candidates if source.get(key) not in (None, "")), None)
        if value is not None and target not in config_source:
            config_source[target] = value
    config = sanitize_config(config_source)
    if config:
        out["config"] = config
    return out


_INTEL_TREE_FIELDS = frozenset({"expected", "expected_needles", "tests", "needles", "tool_calls"})


def _extract_openai_response(raw_response: Any) -> dict[str, Any]:
    """Extract allowlisted answer/reasoning/tool_calls/usage from an OpenAI chat response dict."""
    if not isinstance(raw_response, Mapping):
        return {}
    extracted: dict[str, Any] = {}
    choices = raw_response.get("choices")
    ch0 = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], Mapping) else {}
    msg = ch0.get("message") if isinstance(ch0.get("message"), Mapping) else {}
    if "content" in msg and msg.get("content") is not None:
        extracted["answer"] = redact_text(str(msg.get("content")))
    elif ch0:
        extracted["answer"] = ""
    reasoning = msg.get("reasoning_content")
    if isinstance(reasoning, str) and reasoning:
        extracted["reasoning_content"] = redact_text(reasoning)
    tool_calls = msg.get("tool_calls")
    if isinstance(tool_calls, list) and tool_calls:
        extracted["tool_calls"] = _safe_tree(tool_calls)
    if ch0.get("finish_reason") is not None:
        fr = _safe_scalar(ch0.get("finish_reason"))
        if fr is not None:
            extracted["finish_reason"] = fr
    usage = raw_response.get("usage")
    if isinstance(usage, Mapping) and usage.get("completion_tokens") is not None:
        ct = _safe_scalar(usage.get("completion_tokens"))
        if ct is not None:
            extracted["completion_tokens"] = ct
    return extracted


def _sanitize_problem(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    out: dict[str, Any] = {}
    for key in sorted(_PROBLEM_ALLOW_FIELDS):
        if key not in value:
            continue
        item = _safe_tree(value[key])
        if item is not None or value[key] is None:
            out[key] = item
    return out or None


def sanitize_intel_records(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        return {"suite_name": "unknown", "records": []}
    records: list[dict[str, Any]] = []
    for raw in payload.get("records") if isinstance(payload.get("records"), list) else []:
        if not isinstance(raw, Mapping):
            continue
        record: dict[str, Any] = {}
        for key in sorted(INTEL_RECORD_FIELDS):
            if key not in raw or key == "raw_response":
                continue
            if key == "problem":
                problem = _sanitize_problem(raw[key])
                if problem is not None:
                    record[key] = problem
                continue
            value = _safe_tree(raw[key]) if key in _INTEL_TREE_FIELDS else _safe_scalar(raw[key])
            if value is not None or raw[key] is None:
                record[key] = value
        raw_resp = raw.get("raw_response")
        if isinstance(raw_resp, Mapping):
            for ext_key, ext_val in _extract_openai_response(raw_resp).items():
                if ext_key == "answer" and "answer" in record:
                    continue
                if ext_key == "tool_calls" and record.get("tool_calls"):
                    continue
                if ext_key not in record or record[ext_key] is None:
                    record[ext_key] = ext_val
        elif raw_resp is not None and "answer" not in record:
            safe_resp = _safe_scalar(raw_resp)
            if safe_resp is not None:
                record["answer"] = safe_resp
        if "case_id" not in record and "probe_id" in record:
            record["case_id"] = record.pop("probe_id")
        else:
            record.pop("probe_id", None)
        if "dimension" not in record and "suite" in record:
            record["dimension"] = infer_intel_dimension(record)
        if "source_suite" in record and record["source_suite"]:
            record["source_suite"] = normalize_intel_source_suite(record["source_suite"])
        records.append(record)
    return {"suite_name": str(payload.get("suite_name") or "unknown"), "records": records}


def _number(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def metrics_from_raw_requests(requests: list[Any], wall_sec: float | None) -> dict[str, Any]:
    rows = [item for item in requests if isinstance(item, Mapping)]
    if not rows:
        return {}
    ok_rows = [
        item
        for item in rows
        if item.get("ok") is True
        or ("ok" not in item and item.get("error") in (None, "") and str(item.get("finish_reason") or "").lower() != "error")
    ]
    ttft = [_number(item.get("ttft_ms", item.get("ttfc_ms"))) for item in ok_rows]
    tpot = [_number(item.get("tpot_ms")) for item in ok_rows]
    prompts = [_number(item.get("prompt_tokens")) for item in ok_rows]
    completions = [_number(item.get("completion_tokens")) for item in ok_rows]
    finish_reasons: dict[str, int] = defaultdict(int)
    for item in rows:
        finish_reasons[str(item.get("finish_reason") or "unknown")] += 1
    valid_ttft = [value for value in ttft if value is not None]
    valid_tpot = [value for value in tpot if value is not None]
    valid_prompts = [value for value in prompts if value is not None]
    valid_completions = [value for value in completions if value is not None]
    completion_total = sum(valid_completions)
    return {
        "ok_count": len(ok_rows),
        "total_count": len(rows),
        "error_count": len(rows) - len(ok_rows),
        "ttft_p50_ms": percentile(valid_ttft, 50),
        "ttft_p95_ms": percentile(valid_ttft, 95),
        "ttft_avg_ms": sum(valid_ttft) / len(valid_ttft) if valid_ttft else None,
        "tpot_p50_ms": percentile(valid_tpot, 50),
        "tpot_p95_ms": percentile(valid_tpot, 95),
        "wall_tps": completion_total / wall_sec if wall_sec and wall_sec > 0 else None,
        "avg_prompt_tokens": sum(valid_prompts) / len(valid_prompts) if valid_prompts else None,
        "avg_output_tokens": sum(valid_completions) / len(valid_completions) if valid_completions else None,
        "med_output_tokens": percentile(valid_completions, 50),
        "token_events_zero_count": sum(1 for item in ok_rows if _number(item.get("token_events")) == 0),
        "finish_reason": dict(sorted(finish_reasons.items())),
    }


_ROUND_CONTEXT_FIELDS = (
    "campaign_id",
    "arm_code",
    "round_code",
    "round_scope",
    "suite_name",
    "stage_name",
    "concurrency",
    "processor_version",
    "formula_version",
    "started_at",
    "ended_at",
    "declared_variations_json",
    "spec_decode_counters_json",
    "spec_rank_metrics_json",
)
_ROUND_TOKEN_RE = re.compile(r"(?:^|_)(r\d+(?:_[a-z0-9]+)?)$", flags=re.IGNORECASE)


def round_and_arm_from_path(base: Path, path: Path) -> tuple[str, str]:
    """Infer ``(arm_code, round_code)`` from archive-relative paths with or without ``rounds/``."""
    parts = path.relative_to(base).parts
    lowered = [part.lower() for part in parts]
    parent_parts = parts[:-1]
    if "rounds" in lowered:
        index = lowered.index("rounds")
        after = parts[index + 1 :]
        if after:
            if after[0].lower().startswith("arm_") and len(after) >= 2:
                arm = after[0]
                round_candidate = after[1]
            else:
                round_candidate = after[0]
                arm = next((part for part in after[1:-1] if part.lower().startswith("arm_")), "")
        else:
            arm, round_candidate = "", path.stem
    else:
        arm_idx: int | None = None
        arm = ""
        for idx in range(len(parent_parts) - 1, -1, -1):
            if parent_parts[idx].lower().startswith("arm_"):
                arm_idx = idx
                arm = parent_parts[idx]
                break
        round_candidate = next(
            (part for part in reversed(parent_parts) if _ROUND_TOKEN_RE.search(part)),
            "",
        )
        if not round_candidate:
            if arm_idx is not None and arm_idx > 0:
                round_candidate = parent_parts[arm_idx - 1]
            elif len(parts) >= 2:
                round_candidate = parts[-2]
            else:
                round_candidate = path.stem
    if not arm:
        match = re.search(r"(arm_[a-z0-9]+)", path.name, flags=re.IGNORECASE)
        arm = match.group(1) if match else ""
    round_match = _ROUND_TOKEN_RE.search(round_candidate)
    round_code = round_match.group(1).lower() if round_match else round_candidate
    return arm, round_code


def extract_round_context(rel: str, payload: Any, meta: Mapping[str, Any]) -> dict[str, Any]:
    """Extract allowlisted round metadata before whitelist payload pruning (``meta`` wins)."""
    context: dict[str, Any] = {}
    for source in (payload if isinstance(payload, Mapping) else {}, meta):
        for key in _ROUND_CONTEXT_FIELDS:
            raw = source.get(key)
            if raw in (None, ""):
                continue
            if isinstance(raw, (Mapping, list)):
                context[key] = _safe_tree(raw)
            else:
                safe = _safe_scalar(raw)
                if safe is not None:
                    context[key] = safe
    context["member_path"] = rel
    return context


def sanitize_evidence_payload(role: str, payload: Any) -> Any:
    normalized = str(role or "").strip().lower()
    if normalized in {"perf_source", "perf_only", "full"}:
        return sanitize_perf_payload(payload)
    if normalized in {"intel_source", "ext_intel_only"}:
        return sanitize_intel_records(payload)
    if normalized in {"instance_config", "config"}:
        return sanitize_config(payload)
    if normalized in {"sw_stack", "stack"}:
        return sanitize_stack(payload)
    if normalized in {"hw_observation", "server_info"}:
        return sanitize_observation(payload)
    if normalized in {"server_info_runtime", "models_info", "host_baseline", "engine_metrics_meta"} and isinstance(payload, Mapping):
        sanitized: dict[str, Any] = {}
        if isinstance(payload.get("stack"), Mapping):
            stack = sanitize_stack(payload["stack"])
            if stack:
                sanitized["stack"] = stack
        if isinstance(payload.get("config"), Mapping):
            cfg = sanitize_config(payload["config"])
            if cfg:
                sanitized["config"] = cfg
        if isinstance(payload.get("hw_observation"), Mapping):
            hw = sanitize_observation(payload["hw_observation"])
            if hw:
                sanitized["hw_observation"] = hw
        if isinstance(payload.get("spec_decode_counters_json"), Mapping):
            sanitized["spec_decode_counters_json"] = _safe_tree(payload["spec_decode_counters_json"])
        return sanitized
    if normalized == "s0_preflight_summary" and isinstance(payload, Mapping):
        summary: dict[str, Any] = {
            "member_count": int(payload.get("member_count") or 0),
            "members": [
                {"path": Path(str(item.get("path") or "")).name, "byte_size": int(item.get("byte_size") or 0), "sha256": str(item.get("sha256") or "")}
                for item in payload.get("members", [])
                if isinstance(item, Mapping)
            ][:500],
        }
        for section, fn in (("hw_observation", sanitize_observation), ("stack", sanitize_stack), ("config", sanitize_config)):
            if isinstance(payload.get(section), Mapping):
                cleaned = fn(payload[section])
                if cleaned:
                    summary[section] = cleaned
        return summary
    return {}
