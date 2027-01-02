"""vLLM static rule pack and runtime fingerprint/cache driver."""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlparse

from inferbench.domain.study import PreflightCheck, RuleFinding
from inferbench.domain.topology import parse_openai_models_payload

VLLM_CANONICAL_ALIASES = {
    "tp_size": "tensor_parallel_size",
    "dp_size": "data_parallel_size",
    "ep_size": "expert_parallel_size",
}

VLLM_FINGERPRINT_KEYS = (
    "tensor_parallel_size",
    "data_parallel_size",
    "enable_expert_parallel",
    "moe_backend",
    "attention_backend",
    "kv_cache_dtype",
    "indexer_kv_dtype",
    "num_speculative_tokens",
    "speculative_method",
    "index_share_for_mtp_iteration",
    "use_replayssm",
    "ple_cpu_offload",
    "max_num_batched_tokens",
    "max_num_seqs",
    "gpu_memory_utilization",
    "max_model_len",
    "decode_cudagraph_capture_request_sizes",
    "router_cache_threshold",
    "model_id",
)

_UNSUPPORTED_HTTP_CODES = frozenset({403, 404, 405, 501})


def _maybe_json_mapping(raw: Any) -> Mapping[str, Any] | None:
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            parsed = json.loads(raw)
        except ValueError:
            return None
        return parsed if isinstance(parsed, Mapping) else None
    return None


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 1 or not number.is_integer():
        return None
    return int(number)


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        return None
    return int(number)


def _validate_http_url(url: str) -> str:
    text = str(url or "").strip().rstrip("/")
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported preflight endpoint scheme or host: {url!r}")
    return text


def normalize_vllm_server_info(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    out = dict(raw or {})
    for alias, canonical in VLLM_CANONICAL_ALIASES.items():
        if alias in out and canonical not in out:
            out[canonical] = out[alias]

    spec_cfg = _maybe_json_mapping(out.get("speculative_config"))
    if spec_cfg is not None:
        if "num_speculative_tokens" in spec_cfg and "num_speculative_tokens" not in out:
            out["num_speculative_tokens"] = spec_cfg["num_speculative_tokens"]
        if "method" in spec_cfg and "speculative_method" not in out:
            out["speculative_method"] = spec_cfg["method"]
        if "index_share_for_mtp_iteration" in spec_cfg and "index_share_for_mtp_iteration" not in out:
            out["index_share_for_mtp_iteration"] = bool(spec_cfg["index_share_for_mtp_iteration"])

    engram_cfg = _maybe_json_mapping(out.get("engram_config"))
    if engram_cfg is not None and "cpu_offload" in engram_cfg and "ple_cpu_offload" not in out:
        out["ple_cpu_offload"] = bool(engram_cfg["cpu_offload"])

    comp_cfg = _maybe_json_mapping(out.get("compilation_config"))
    if comp_cfg is not None and "decode_cudagraph_capture_request_sizes" not in out:
        sizes = comp_cfg.get("decode_cudagraph_capture_request_sizes") or comp_cfg.get("cudagraph_capture_sizes")
        if isinstance(sizes, Sequence) and not isinstance(sizes, (str, bytes)):
            out["decode_cudagraph_capture_request_sizes"] = list(sizes)

    attn_cfg = _maybe_json_mapping(out.get("attention_config"))
    if attn_cfg is not None and "indexer_kv_dtype" in attn_cfg and "indexer_kv_dtype" not in out:
        out["indexer_kv_dtype"] = attn_cfg["indexer_kv_dtype"]
    if "attention_config.indexer_kv_dtype" in out and "indexer_kv_dtype" not in out:
        out["indexer_kv_dtype"] = out["attention_config.indexer_kv_dtype"]

    return out


def merge_vllm_effective_params(
    cli_params: Mapping[str, Any] | None, effective_server_info: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Merge CLI intent over effective server values; explicit 0/null disables inherited MTP knobs."""
    cli_raw = dict(cli_params or {})
    cli = normalize_vllm_server_info(cli_raw)
    merged = normalize_vllm_server_info(effective_server_info)
    merged.update(cli)
    spec_disabled = (
        ("num_speculative_tokens" in cli and cli.get("num_speculative_tokens") in (None, 0))
        or ("speculative_config" in cli_raw and cli_raw.get("speculative_config") is None)
    )
    if spec_disabled:
        for key in ("num_speculative_tokens", "speculative_method", "index_share_for_mtp_iteration", "speculative_config"):
            merged.pop(key, None)
        if cli.get("num_speculative_tokens") == 0:
            merged["num_speculative_tokens"] = 0
    return merged


class VLLMValidationRule:
    engine = "vllm"

    def validate_static(self, cli_params: dict[str, Any], effective_server_info: dict[str, Any]) -> list[RuleFinding]:
        merged = merge_vllm_effective_params(cli_params, effective_server_info)
        findings: list[RuleFinding] = []

        tp_int: int | None = None
        if "tensor_parallel_size" in merged and merged.get("tensor_parallel_size") is not None:
            tp_raw = merged.get("tensor_parallel_size")
            tp_int = _positive_int(tp_raw)
            if tp_int is None:
                findings.append(
                    RuleFinding("error", "INVALID_NUMERIC_PARAM", "", f"tensor_parallel_size must be a positive integer, got {tp_raw!r}")
                )

        seqs_int: int | None = None
        if "max_num_seqs" in merged and merged.get("max_num_seqs") is not None:
            seqs_raw = merged.get("max_num_seqs")
            seqs_int = _positive_int(seqs_raw)
            if seqs_int is None:
                findings.append(
                    RuleFinding("error", "INVALID_NUMERIC_PARAM", "", f"max_num_seqs must be a positive integer, got {seqs_raw!r}")
                )

        if "max_num_batched_tokens" in merged and merged.get("max_num_batched_tokens") is not None:
            batched_raw = merged.get("max_num_batched_tokens")
            if _positive_int(batched_raw) is None:
                findings.append(
                    RuleFinding(
                        "error",
                        "INVALID_NUMERIC_PARAM",
                        "",
                        f"max_num_batched_tokens must be a positive integer, got {batched_raw!r}",
                    )
                )

        if "gpu_memory_utilization" in merged and merged.get("gpu_memory_utilization") is not None:
            util_raw = merged.get("gpu_memory_utilization")
            util_ok = False
            if not isinstance(util_raw, bool):
                try:
                    util_f = float(util_raw)
                    util_ok = math.isfinite(util_f) and 0.0 < util_f <= 1.0
                except (TypeError, ValueError, OverflowError):
                    util_ok = False
            if not util_ok:
                findings.append(
                    RuleFinding(
                        "error",
                        "INVALID_NUMERIC_PARAM",
                        "",
                        f"gpu_memory_utilization must be in (0.0, 1.0], got {util_raw!r}",
                    )
                )

        spec_int: int | None = None
        if "num_speculative_tokens" in merged and merged.get("num_speculative_tokens") is not None:
            spec_raw = merged.get("num_speculative_tokens")
            spec_int = _non_negative_int(spec_raw)
            if spec_int is None:
                findings.append(
                    RuleFinding(
                        "error",
                        "INVALID_NUMERIC_PARAM",
                        "",
                        f"num_speculative_tokens must be a non-negative integer, got {spec_raw!r}",
                    )
                )

        buckets_raw = merged.get("decode_cudagraph_capture_request_sizes")
        if buckets_raw is not None:
            if not isinstance(buckets_raw, Sequence) or isinstance(buckets_raw, (str, bytes)) or len(buckets_raw) == 0:
                findings.append(
                    RuleFinding(
                        "error",
                        "INVALID_NUMERIC_PARAM",
                        "",
                        f"decode_cudagraph_capture_request_sizes must be a non-empty integer list, got {buckets_raw!r}",
                    )
                )
            else:
                parsed_buckets = [_positive_int(item) for item in buckets_raw]
                if any(b is None for b in parsed_buckets):
                    findings.append(
                        RuleFinding(
                            "error",
                            "INVALID_NUMERIC_PARAM",
                            "",
                            f"decode_cudagraph_capture_request_sizes entries must be positive integers, got {buckets_raw!r}",
                        )
                    )
                elif seqs_int is not None:
                    max_bucket = max(b for b in parsed_buckets if b is not None)
                    if seqs_int > max_bucket:
                        findings.append(
                            RuleFinding(
                                "error",
                                "CUDA_GRAPH_SLOT_EXCEEDED",
                                "",
                                f"max_num_seqs {seqs_int} exceeds max decode CUDA Graph capture bucket {max_bucket}",
                            )
                        )

        n_kv_raw = merged.get("num_key_value_heads")
        if n_kv_raw is not None and tp_int is not None:
            n_kv_int = _positive_int(n_kv_raw)
            if n_kv_int is not None and tp_int > n_kv_int:
                findings.append(
                    RuleFinding(
                        "warning",
                        "VLLM_KV_HEAD_REPLICATION",
                        "",
                        f"tensor_parallel_size {tp_int} exceeds num_key_value_heads {n_kv_int}, triggering physical KV head replication",
                    )
                )

        if spec_int is not None and spec_int >= 1 and merged.get("use_replayssm") is False:
            findings.append(
                RuleFinding(
                    "warning",
                    "VLLM_MTP_WITHOUT_REPLAYSSM",
                    "",
                    "speculative decoding with use_replayssm=False multiplies hybrid SSM/GDN slot memory by K+1",
                )
            )

        if merged.get("ple_cpu_offload") is True:
            engram_cfg = _maybe_json_mapping(merged.get("engram_config")) or {}
            if not bool(engram_cfg.get("dp_shared_memory")):
                findings.append(
                    RuleFinding(
                        "warning",
                        "VLLM_PLE_CPU_OFFLOAD_WARN",
                        "",
                        "ple_cpu_offload=True allocates multi-tens-of-GiB host RAM per worker and risks cgroup OOM without dp_shared_memory",
                    )
                )

        return findings


class VLLMRuntimeDriver:
    engine = "vllm"

    def __init__(self, request_fn: Any | None = None, *, timeout_sec: float = 10.0) -> None:
        self._request_fn = request_fn
        self.timeout_sec = float(timeout_sec)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method: str, url: str, payload: dict[str, Any] | None = None) -> tuple[int | None, Any]:
        if self._request_fn is not None:
            out = None
            for args in ((method, url, payload), (method, url, payload, self.timeout_sec), (method, url)):
                try:
                    out = self._request_fn(*args)
                    break
                except TypeError:
                    continue
            if out is None:
                return None, None
            if isinstance(out, tuple):
                status, body = out[0], out[1] if len(out) > 1 else b""
                if isinstance(body, (bytes, bytearray)):
                    body = body.decode("utf-8", errors="replace")
                if isinstance(body, str):
                    try:
                        body = json.loads(body)
                    except Exception:
                        pass
                return status, body
            return 200, out

        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            with self._opener.open(req, timeout=self.timeout_sec) as resp:  # noqa: S310
                raw = resp.read(256_000).decode("utf-8", errors="replace")
                try:
                    return int(resp.status), json.loads(raw) if raw else {}
                except Exception:
                    return int(resp.status), raw
        except urllib.error.HTTPError as exc:
            return int(exc.code), None
        except Exception:
            return None, None

    def probe_fingerprint(self, endpoint: str, *, topology_info: Mapping[str, Any] | None = None) -> dict[str, Any]:
        info: dict[str, Any] = {"_reachable": False, "_engine": self.engine}
        if isinstance(topology_info, Mapping):
            for key in ("pid", "started_at", "health_status"):
                if topology_info.get(key) is not None:
                    info[f"_{key}"] = topology_info.get(key)
            cli_args = topology_info.get("cli_params") or topology_info.get("parsed_args")
            if isinstance(cli_args, Mapping):
                normalized_cli = normalize_vllm_server_info(cli_args)
                info.update({str(k): v for k, v in normalized_cli.items() if not str(k).startswith("_")})
            if topology_info.get("model_id") or topology_info.get("model"):
                info.setdefault("model_id", str(topology_info.get("model_id") or topology_info.get("model")))
            if topology_info.get("health_status") == "healthy":
                info["_reachable"] = True

        clean = str(endpoint or "").strip().rstrip("/")
        if not clean:
            return info
        try:
            clean = _validate_http_url(clean)
        except ValueError:
            info["_reachable"] = False
            return info
        status, raw = self._request("GET", f"{clean}/v1/models")
        if status == 200 and isinstance(raw, Mapping):
            valid, models = parse_openai_models_payload(dict(raw))
            info["_reachable"] = bool(valid)
            if valid and models:
                info["model_id"] = str(models[0])
                info["model"] = str(models[0])
                info["_models"] = list(models)
        else:
            info["_reachable"] = False
        return info

    def flush_and_verify_cache(self, endpoint: str) -> PreflightCheck:
        base = str(endpoint or "").strip().rstrip("/")
        if not base:
            return PreflightCheck("flush_cache", False, "CACHE_NOT_FLUSHED", "empty vLLM endpoint")
        status, _ = self._request("POST", base + "/reset_prefix_cache", {})
        if status in _UNSUPPORTED_HTTP_CODES:
            return PreflightCheck(
                "flush_cache",
                True,
                "CACHE_CLEANUP_UNSUPPORTED",
                f"POST /reset_prefix_cache returned {status} (export VLLM_SERVER_DEV_MODE=1 on worker or target direct workers)",
            )
        if status is None or not (200 <= status < 300):
            return PreflightCheck("flush_cache", False, "CACHE_NOT_FLUSHED", f"POST /reset_prefix_cache returned {status}")

        mm_status, _ = self._request("POST", base + "/reset_mm_cache", {})
        mm_note = " + /reset_mm_cache" if (mm_status is not None and 200 <= mm_status < 300) else ""
        return PreflightCheck("flush_cache", True, "", f"vLLM /reset_prefix_cache{mm_note} accepted")

    def extract_metrics(self, payload: dict[str, Any]) -> dict[str, Any]:
        src = normalize_vllm_server_info(payload)
        return {k: src[k] for k in VLLM_FINGERPRINT_KEYS if k in src}


__all__ = [
    "VLLM_FINGERPRINT_KEYS",
    "VLLMRuntimeDriver",
    "VLLMValidationRule",
    "merge_vllm_effective_params",
    "normalize_vllm_server_info",
]
