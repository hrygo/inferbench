"""SGLang static rule pack and runtime fingerprint/cache driver."""

from __future__ import annotations

import json
import math
import urllib.error
import urllib.request
from typing import Any, Mapping

from inferbench.domain.study import PreflightCheck, RuleFinding

CANONICAL_TO_NATIVE = {
    "cuda_graph_max_bs": "cuda_graph_max_bs_decode",
    "speculative_block_size": "speculative_dspark_block_size",
}
NATIVE_TO_CANONICAL = {v: k for k, v in CANONICAL_TO_NATIVE.items()}
FINGERPRINT_KEYS = (
    "tp_size",
    "dp_size",
    "ep_size",
    "enable_dp_attention",
    "chunked_prefill_size",
    "schedule_policy",
    "speculative_algorithm",
    "speculative_block_size",
    "max_running_requests",
    "cuda_graph_max_bs",
    "schedule_conservativeness",
    "load_balance_method",
    "model_path",
    "kv_cache_dtype",
)


def normalize_server_info(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    out = dict(raw or {})
    for native, canonical in NATIVE_TO_CANONICAL.items():
        if native in out and canonical not in out:
            out[canonical] = out[native]
    return out


def merge_effective_params(
    cli_params: Mapping[str, Any] | None, effective_server_info: Mapping[str, Any] | None
) -> dict[str, Any]:
    """Merge CLI intent over effective server values; explicit null disables inherited derived knobs."""
    cli = dict(cli_params or {})
    merged = normalize_server_info(effective_server_info)
    merged.update(cli)
    if "speculative_algorithm" in cli and cli.get("speculative_algorithm") is None:
        for key in ("speculative_block_size", "speculative_dspark_block_size", "speculative_algorithm"):
            merged.pop(key, None)
    return merged


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (TypeError, ValueError):
        return default


class SGLangValidationRule:
    engine = "sglang"

    def validate_static(self, cli_params: dict[str, Any], effective_server_info: dict[str, Any]) -> list[RuleFinding]:
        cli = dict(cli_params or {})
        effective = normalize_server_info(effective_server_info)
        merged = merge_effective_params(cli, effective)
        findings: list[RuleFinding] = []
        dp_size = max(1, _int(merged.get("dp_size"), 1))
        enable_dp = bool(merged.get("enable_dp_attention"))
        mrr = merged.get("max_running_requests")
        cuda_graph_max_bs = merged.get("cuda_graph_max_bs")
        speculative_algorithm = merged.get("speculative_algorithm")
        if speculative_algorithm is None:
            spec_multiplier = 1
        else:
            spec_multiplier = _int(merged.get("speculative_block_size"), 0) + 1
        if mrr is not None:
            per_rank = math.ceil(_int(mrr) / dp_size) if enable_dp else _int(mrr)
            if cuda_graph_max_bs is not None and per_rank * spec_multiplier > _int(cuda_graph_max_bs):
                findings.append(
                    RuleFinding(
                        "error",
                        "CUDA_GRAPH_SLOT_EXCEEDED",
                        "",
                        f"per-rank CUDA Graph slots {per_rank * spec_multiplier} exceed cuda_graph_max_bs {cuda_graph_max_bs}",
                    )
                )
            if enable_dp and per_rank * spec_multiplier > 128:
                findings.append(
                    RuleFinding(
                        "error",
                        "DEEP_EP_TOKEN_LIMIT_EXCEEDED",
                        "",
                        f"per-rank DeepEP token budget {per_rank * spec_multiplier} exceeds 128",
                    )
                )
        if enable_dp:
            cli_chunk = cli.get("chunked_prefill_size")
            eff_chunk = effective.get("chunked_prefill_size")
            if cli_chunk is not None and eff_chunk is not None and _int(cli_chunk) != _int(eff_chunk) * dp_size:
                findings.append(
                    RuleFinding(
                        "error",
                        "DP_CHUNK_SCALE_MISMATCH",
                        "",
                        f"chunked_prefill_size {cli_chunk} must equal effective {eff_chunk} * dp_size {dp_size}",
                    )
                )
            findings.append(
                RuleFinding(
                    "warning",
                    "DP_CONSERVATIVENESS_SCALED",
                    "",
                    "enable_dp_attention automatically scales schedule_conservativeness by 0.3",
                )
            )
        if "speculative_algorithm" in cli and cli.get("speculative_algorithm") is None:
            leftovers = [
                k
                for k in ("speculative_block_size", "cuda_graph_max_bs")
                if k in effective and effective.get(k) is not None and k == "speculative_block_size"
            ]
            for key in leftovers:
                findings.append(
                    RuleFinding(
                        "info",
                        "SPECULATIVE_INHERITANCE_CLEARED",
                        "",
                        f"{key} cleared from effective fingerprint because speculative_algorithm is null",
                    )
                )
        return findings


class SGLangRuntimeDriver:
    engine = "sglang"

    def __init__(self, request_fn: Any | None = None, *, timeout_sec: float = 10.0) -> None:
        self._request_fn = request_fn
        self.timeout_sec = timeout_sec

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
            with urllib.request.urlopen(req, timeout=self.timeout_sec) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                try:
                    return resp.status, json.loads(raw) if raw else {}
                except Exception:
                    return resp.status, raw
        except urllib.error.HTTPError as exc:
            return exc.code, None
        except Exception:
            return None, None

    def probe_fingerprint(self, endpoint: str) -> dict[str, Any]:
        base = str(endpoint).rstrip("/")
        for path in ("/get_server_info", "/server_info"):
            status, body = self._request("GET", base + path)
            if status == 200 and isinstance(body, Mapping):
                normalized = normalize_server_info(body)
                return {k: normalized[k] for k in FINGERPRINT_KEYS if k in normalized} | {"_reachable": True}
        return {"_reachable": False}

    def flush_and_verify_cache(self, endpoint: str) -> PreflightCheck:
        base = str(endpoint).rstrip("/")
        status, body = self._request("POST", base + "/flush_cache", {})
        if status is None or not (200 <= status < 300):
            return PreflightCheck("flush_cache", False, "CACHE_NOT_FLUSHED", f"POST /flush_cache returned {status}")
        remaining = None
        if isinstance(body, Mapping):
            for key in (
                "cached_tokens",
                "kv_cache_used_tokens",
                "evictable_tokens",
                "cache_tokens_remaining",
                "remaining_kv_tokens",
            ):
                if key in body:
                    remaining = body[key]
                    break
            nested = body.get("cache") or body.get("data")
            if remaining is None and isinstance(nested, Mapping):
                for key in ("cached_tokens", "kv_cache_used_tokens", "evictable_tokens"):
                    if key in nested:
                        remaining = nested[key]
                        break
        if remaining is None:
            status2, info = self._request("GET", base + "/get_server_info")
            if status2 == 200 and isinstance(info, Mapping):
                for key in ("cached_tokens", "kv_cache_used_tokens", "evictable_tokens", "num_cached_tokens"):
                    if key in info:
                        remaining = info[key]
                        break
        if remaining is not None:
            try:
                amount = float(remaining)
                ok = not isinstance(remaining, bool) and math.isfinite(amount) and amount == 0.0
            except (TypeError, ValueError, OverflowError):
                ok = False
            if not ok:
                return PreflightCheck("flush_cache", False, "CACHE_NOT_FLUSHED", f"evictable KV remains {remaining}")
        else:
            return PreflightCheck("flush_cache", False, "CACHE_FLUSH_UNVERIFIED", "cache flush did not report remaining KV usage")
        return PreflightCheck("flush_cache", True, "", "cache flush accepted")

    def extract_metrics(self, payload: dict[str, Any]) -> dict[str, Any]:
        src = normalize_server_info(payload)
        return {k: src[k] for k in FINGERPRINT_KEYS if k in src}
