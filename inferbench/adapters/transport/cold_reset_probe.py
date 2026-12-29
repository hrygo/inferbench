"""HTTP probe adapter for dedicated single-replica same-prefix cold-reset acceptance."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from collections.abc import Mapping
from typing import Any

from inferbench.adapters.transport.engine_cache_cleaner import (
    _NoRedirectHandler,
    normalize_engine_origin,
)
from inferbench.domain.cache_cleanup import (
    extract_usage_cached_tokens,
    extract_usage_prompt_tokens,
    parse_hicache_host_used_tokens,
    parse_kv_evictable_tokens,
)
from inferbench.domain.policies import redact_text
from inferbench.domain.topology import parse_openai_models_payload

__all__ = ["HttpColdResetProbe"]

_MAX_PROBE_BYTES = 2 * 1024 * 1024
_RANK_LABEL_RE = re.compile(r'(?:dp_rank|tp_rank|rank|worker_id)\s*=\s*"([^"]+)"')
_DP_RANK_LABEL_RE = re.compile(r'dp_rank\s*=\s*"([^"]+)"')
_WORKER_HEADER_KEYS = (
    "x-worker-id",
    "x-sglang-worker",
    "x-vllm-worker",
    "x-upstream-addr",
    "x-pod-name",
    "x-backend-server",
)
_DP_RANK_HEADER_KEYS = (
    "x-dp-rank",
    "x-sglang-dp-rank",
    "x-routed-dp-rank",
)


def _extract_worker_headers(headers: Mapping[str, str]) -> tuple[str, str]:
    low_map = {str(k).strip().lower(): str(v).strip() for k, v in headers.items() if str(v).strip()}
    worker_id = next((low_map[k] for k in _WORKER_HEADER_KEYS if k in low_map), "")
    dp_rank = next((low_map[k] for k in _DP_RANK_HEADER_KEYS if k in low_map), "")
    return worker_id, dp_rank


class HttpColdResetProbe:
    """Stdlib HTTP implementation of ``ColdResetReplicaProbePort`` (single request per probe step)."""

    def __init__(
        self,
        *,
        user_agent: str = "inferbench-cold-reset-probe/1.0",
        stream_usage: bool = False,
    ) -> None:
        self._user_agent = user_agent
        self._stream_usage = bool(stream_usage)
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def _request(
        self,
        method: str,
        url: str,
        *,
        payload: Mapping[str, Any] | None = None,
        timeout_sec: float = 15.0,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int | None, str, dict[str, str], str]:
        req_headers: dict[str, str] = {"User-Agent": self._user_agent}
        if extra_headers:
            for k, v in extra_headers.items():
                if str(k).strip() and v is not None:
                    req_headers[str(k).strip()] = str(v)
        data: bytes | None = None
        if payload is not None:
            req_headers.setdefault("Content-Type", "application/json")
            data = json.dumps(dict(payload)).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout_sec) as resp:  # noqa: S310
                body = resp.read(_MAX_PROBE_BYTES).decode("utf-8", errors="replace")
                resp_headers = {str(k): str(v) for k, v in resp.headers.items()}
                return int(resp.status), body, resp_headers, ""
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read(_MAX_PROBE_BYTES).decode("utf-8", errors="replace")
            except Exception:
                body = str(exc)
            resp_headers = {str(k): str(v) for k, v in (exc.headers.items() if exc.headers else ())}
            return int(exc.code), body, resp_headers, ""
        except Exception as exc:
            return None, "", {}, redact_text(str(exc))

    def inspect_replica(
        self,
        target_url: str,
        *,
        engine_hint: str = "",
        timeout_sec: float = 15.0,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        origin = normalize_engine_origin(target_url)
        hint_low = str(engine_hint or "").strip().lower()
        inferred_engine = (
            "sglang"
            if ("sgl" in hint_low)
            else ("vllm" if "vllm" in hint_low else ("mindie" if "mindie" in hint_low else ""))
        )
        engine_version = ""
        server_info: dict[str, Any] = {}
        observed_worker = ""
        observed_rank = ""

        # 1. Probe SGLang /get_server_info or /server_info
        for info_path in ("/get_server_info", "/server_info"):
            st, body, hdrs, err = self._request(
                "GET", f"{origin}{info_path}", timeout_sec=min(timeout_sec, 10.0), extra_headers=headers
            )
            w, r = _extract_worker_headers(hdrs)
            observed_worker = observed_worker or w
            observed_rank = observed_rank or r
            if not err and st == 200 and body:
                try:
                    parsed = json.loads(body)
                    if isinstance(parsed, Mapping):
                        server_info = dict(parsed)
                        inferred_engine = inferred_engine or "sglang"
                        engine_version = str(
                            parsed.get("version")
                            or parsed.get("sglang_version")
                            or parsed.get("engine_version")
                            or ""
                        ).strip()
                        break
                except ValueError:
                    pass

        # 2. Probe /version (exposed by vLLM and some OpenAI-compatible servers)
        if not engine_version:
            st_ver, body_ver, hdrs_ver, err_ver = self._request(
                "GET", f"{origin}/version", timeout_sec=min(timeout_sec, 8.0), extra_headers=headers
            )
            w, r = _extract_worker_headers(hdrs_ver)
            observed_worker = observed_worker or w
            observed_rank = observed_rank or r
            if not err_ver and st_ver == 200 and body_ver:
                try:
                    ver_json = json.loads(body_ver)
                    if isinstance(ver_json, Mapping) and ver_json.get("version"):
                        engine_version = str(ver_json["version"]).strip()
                        inferred_engine = inferred_engine or "vllm"
                except ValueError:
                    pass

        # 3. Probe /v1/models for reachability & default model ID
        st_m, body_m, hdrs_m, err_m = self._request(
            "GET", f"{origin}/v1/models", timeout_sec=min(timeout_sec, 10.0), extra_headers=headers
        )
        w, r = _extract_worker_headers(hdrs_m)
        observed_worker = observed_worker or w
        observed_rank = observed_rank or r
        reachable = False
        models: list[str] = []
        if not err_m and st_m == 200 and body_m:
            try:
                valid, parsed_models = parse_openai_models_payload(json.loads(body_m))
                reachable = bool(valid)
                models = [str(m) for m in parsed_models if str(m).strip()]
            except ValueError:
                reachable = False
        elif server_info:
            reachable = True

        # 4. Probe /metrics for engine family, DP ranks, and cache tier exposure
        st_prom, prom_text, _hdrs_prom, err_prom = self._request(
            "GET", f"{origin}/metrics", timeout_sec=min(timeout_sec, 10.0), extra_headers=headers
        )
        dp_ranks_in_metrics: set[str] = set()
        evictable_exposed = False
        hicache_exposed = False
        vllm_apc_exposed = False
        if not err_prom and st_prom == 200 and prom_text:
            low_prom = prom_text.lower()
            if not inferred_engine:
                if "sglang:" in low_prom:
                    inferred_engine = "sglang"
                elif "vllm:" in low_prom:
                    inferred_engine = "vllm"
            evict_val, _ = parse_kv_evictable_tokens(prom_text)
            hicache_val, _ = parse_hicache_host_used_tokens(prom_text)
            evictable_exposed = evict_val is not None
            hicache_exposed = hicache_val is not None or "hicache" in low_prom
            vllm_apc_exposed = "prefix_cache" in low_prom
            for m in _DP_RANK_LABEL_RE.finditer(prom_text):
                dp_ranks_in_metrics.add(m.group(1))

        dp_size = 1
        raw_dp = server_info.get("dp_size")
        if isinstance(raw_dp, (int, float)) and not isinstance(raw_dp, bool) and int(raw_dp) >= 1:
            dp_size = int(raw_dp)
        if len(dp_ranks_in_metrics) > dp_size:
            dp_size = len(dp_ranks_in_metrics)

        has_explicit_pin = bool(headers) and any(
            str(k).strip().lower() in {"x-dp-rank", "x-routed-dp-rank", "x-sglang-dp-rank", "x-session-id"}
            for k in (headers or {})
        )
        dp_routing_deterministic = dp_size <= 1 or has_explicit_pin or bool(observed_rank)

        eng_final = inferred_engine or "unknown"
        radix_enabled: bool | None = None
        if "disable_radix_cache" in server_info:
            radix_enabled = not bool(server_info.get("disable_radix_cache"))
        elif eng_final == "sglang":
            radix_enabled = True
        hicache_enabled = bool(
            server_info.get("enable_hierarchical_cache")
            or server_info.get("hicache_size")
            or hicache_exposed
        )
        apc_enabled: bool | None = (
            bool(server_info.get("enable_prefix_caching"))
            if "enable_prefix_caching" in server_info
            else (True if vllm_apc_exposed else None)
        )

        return {
            "target_url": origin,
            "reachable": reachable,
            "engine": eng_final,
            "engine_version": engine_version or "unknown",
            "models": models,
            "default_model": models[0] if models else str(server_info.get("model_path") or ""),
            "effective_dp_size": dp_size,
            "dp_routing_deterministic": dp_routing_deterministic,
            "observed_worker_id": observed_worker,
            "observed_dp_rank": observed_rank or (next(iter(dp_ranks_in_metrics)) if len(dp_ranks_in_metrics) == 1 else ""),
            "observed_metrics_dp_ranks": sorted(dp_ranks_in_metrics),
            "metrics_http_status": st_prom,
            "cache_tiers": {
                "radix_cache": radix_enabled,
                "automatic_prefix_caching": apc_enabled,
                "hicache_host": hicache_enabled,
                "evictable_gauge_exposed": evictable_exposed,
            },
        }

    @staticmethod
    def _parse_sse_usage(raw_sse: str) -> dict[str, Any] | None:
        latest_usage: dict[str, Any] | None = None
        for line in raw_sse.splitlines():
            s = line.strip()
            if not s.startswith("data:"):
                continue
            data_str = s[5:].strip()
            if not data_str or data_str == "[DONE]":
                continue
            try:
                chunk = json.loads(data_str)
            except ValueError:
                continue
            if isinstance(chunk, Mapping) and isinstance(chunk.get("usage"), Mapping):
                latest_usage = dict(chunk["usage"])
        return latest_usage

    def send_prefix_probe(
        self,
        target_url: str,
        *,
        model: str,
        prefix_text: str,
        timeout_sec: float = 30.0,
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """Dispatch exactly ONE deterministic inference request and extract server-reported usage."""
        origin = normalize_engine_origin(target_url)
        payload: dict[str, Any] = {
            "model": model,
            "messages": [{"role": "user", "content": prefix_text}],
            "max_tokens": 1,
            "temperature": 0,
            "stream": self._stream_usage,
        }
        if self._stream_usage:
            payload["stream_options"] = {"include_usage": True}

        t0 = time.monotonic()
        st, body, hdrs, err = self._request(
            "POST",
            f"{origin}/v1/chat/completions",
            payload=payload,
            timeout_sec=timeout_sec,
            extra_headers=headers,
        )
        elapsed_ms = round(max(0.001, (time.monotonic() - t0) * 1000.0), 2)
        worker_id, dp_rank = _extract_worker_headers(hdrs)
        if err or st is None or not (200 <= st < 300):
            return {
                "ok": False,
                "http_status": st,
                "elapsed_ms": elapsed_ms,
                "usage": None,
                "prompt_tokens": None,
                "cached_tokens": None,
                "observed_worker_id": worker_id,
                "observed_dp_rank": dp_rank,
                "error": err or f"HTTP {st}: {redact_text(body)[:200]}",
            }

        usage: dict[str, Any] | None = None
        if self._stream_usage:
            usage = self._parse_sse_usage(body)
        else:
            try:
                parsed = json.loads(body)
                if isinstance(parsed, Mapping) and isinstance(parsed.get("usage"), Mapping):
                    usage = dict(parsed["usage"])
            except ValueError:
                usage = self._parse_sse_usage(body)

        return {
            "ok": True,
            "http_status": st,
            "elapsed_ms": elapsed_ms,
            "usage": usage,
            "prompt_tokens": extract_usage_prompt_tokens(usage),
            "cached_tokens": extract_usage_cached_tokens(usage),
            "observed_worker_id": worker_id,
            "observed_dp_rank": dp_rank,
            "error": "",
        }
