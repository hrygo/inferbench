"""HTTP adapter for clearing KV / prefix caches across SGLang, vLLM, and unknown engines."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from inferbench.domain.cache_cleanup import (
    CacheCleanupEndpointResult,
    CacheCleanupStatus,
    ColdVerificationStatus,
    parse_hicache_host_used_tokens,
    parse_kv_cache_usage_pct,
    parse_kv_evictable_tokens,
)
from inferbench.domain.models import ErrorEnvelope, ErrorLayer
from inferbench.domain.policies import redact_text

__all__ = ["HttpEngineCacheCleaner", "normalize_engine_origin"]

_UNSUPPORTED_HTTP_CODES = frozenset({403, 404, 405, 501})
_MAX_METRICS_BYTES = 2 * 1024 * 1024
_MAX_FLUSH_RESPONSE_BYTES = 64 * 1024


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Block HTTP 3xx redirects so host whitelists cannot be bypassed."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def normalize_engine_origin(url: str) -> str:
    """Normalize an inference endpoint URL down to ``scheme://netloc`` without trailing slash."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return raw.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc, "", "", ""))


def _normalize_engine_hint(engine_hint: str) -> str:
    low = str(engine_hint or "").strip().lower()
    if "sglang" in low or low == "sgl":
        return "sglang"
    if "vllm" in low:
        return "vllm"
    if "mindie" in low:
        return "mindie"
    return ""


class HttpEngineCacheCleaner:
    """Calls engine-native cache flush endpoints over stdlib ``urllib.request``."""

    def __init__(self, *, user_agent: str = "inferbench-cache-cleaner/1.0") -> None:
        self._user_agent = user_agent
        self._opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirectHandler(),
        )

    def _http_call(
        self,
        method: str,
        url: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout_sec: float = 30.0,
        max_bytes: int = _MAX_FLUSH_RESPONSE_BYTES,
        extra_headers: Mapping[str, str] | None = None,
    ) -> tuple[int | None, str, str]:
        """Return ``(http_status, body_text, error_text)`` without raising on HTTP/network errors."""
        req_headers: dict[str, str] = {"User-Agent": self._user_agent}
        if extra_headers:
            for k, v in extra_headers.items():
                if str(k).strip() and v is not None:
                    req_headers[str(k).strip()] = str(v)
        data: bytes | None = None
        if payload is not None:
            req_headers.setdefault("Content-Type", "application/json")
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout_sec) as resp:  # noqa: S310
                body = resp.read(max_bytes).decode("utf-8", errors="replace")
                return int(resp.status), body, ""
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read(max_bytes).decode("utf-8", errors="replace")
            except Exception:
                body = str(exc)
            return int(exc.code), body, ""
        except Exception as exc:
            return None, "", str(exc)

    def _read_metrics_snapshot(
        self,
        origin: str,
        *,
        timeout_sec: float,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[int | None, float | None, float | None, list[dict[str, Any]], float | None]:
        status, text, err = self._http_call(
            "GET",
            f"{origin}/metrics",
            timeout_sec=min(timeout_sec, 15.0),
            max_bytes=_MAX_METRICS_BYTES,
            extra_headers=headers,
        )
        if err or status != 200:
            return status, None, None, [], None
        evictable_total, evict_series = parse_kv_evictable_tokens(text)
        hicache_total, hicache_series = parse_hicache_host_used_tokens(text)
        kv_pct = parse_kv_cache_usage_pct(text)
        return status, evictable_total, hicache_total, [*evict_series, *hicache_series], kv_pct

    def flush_target(
        self,
        target_url: str,
        *,
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
        headers: Mapping[str, str] | None = None,
    ) -> CacheCleanupEndpointResult:
        t0 = time.monotonic()
        origin = normalize_engine_origin(target_url)
        hint = _normalize_engine_hint(engine_hint)
        unverified_or_off = (
            ColdVerificationStatus.UNVERIFIABLE
            if verify_metrics
            else ColdVerificationStatus.NOT_REQUESTED
        )

        if hint == "mindie":
            err = ErrorEnvelope(
                layer=ErrorLayer.TARGET_LLM,
                code="CACHE_CLEANUP_UNSUPPORTED",
                message=f"Engine mindie at {origin} does not expose an online prefix/KV cache flush endpoint.",
                retryable=False,
                hint="Use prefix salt rotation or restart the MindIE instance between arms when strict cold isolation is required.",
            )
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine="mindie",
                status=CacheCleanupStatus.UNSUPPORTED,
                flush_status=CacheCleanupStatus.UNSUPPORTED,
                cold_verification_status=unverified_or_off,
                verification_basis="none",
                verification_reason="ENGINE_FLUSH_UNSUPPORTED" if verify_metrics else "VERIFICATION_NOT_REQUESTED",
                verification_detail=err.message if verify_metrics else "Cold-state verification was not requested.",
                endpoint_path="",
                http_status=None,
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                error=err,
            )

        evict_before: float | None = None
        hicache_before: float | None = None
        series_before: list[dict[str, Any]] = []
        kv_before: float | None = None
        if verify_metrics:
            _ms, evict_before, hicache_before, series_before, kv_before = self._read_metrics_snapshot(
                origin,
                timeout_sec=timeout_sec,
                headers=headers,
            )

        if hint == "sglang":
            probes = (("sglang", "/flush_cache"),)
        elif hint == "vllm":
            probes = (("vllm", "/reset_prefix_cache"),)
        else:
            probes = (("sglang", "/flush_cache"), ("vllm", "/reset_prefix_cache"))

        chosen_engine = hint or "unknown"
        chosen_path = ""
        http_code: int | None = None
        flush_body = ""
        flush_err = ""

        for idx, (eng, path) in enumerate(probes):
            chosen_engine = eng
            chosen_path = path
            http_code, flush_body, flush_err = self._http_call(
                "POST",
                f"{origin}{path}",
                payload={},
                timeout_sec=timeout_sec,
                extra_headers=headers,
            )
            if flush_err:
                break
            if http_code is not None and 200 <= http_code < 300:
                break
            # In auto mode, fall through to vLLM only on method/not-found style responses.
            if idx + 1 < len(probes) and http_code in _UNSUPPORTED_HTTP_CODES:
                continue
            break

        preview = redact_text(flush_body)[:200] if flush_body else ""
        if flush_err:
            err = ErrorEnvelope(
                layer=ErrorLayer.TARGET_LLM,
                code="CACHE_CLEANUP_UNREACHABLE",
                message=f"Failed to reach {origin}{chosen_path}: {redact_text(flush_err)}",
                retryable=True,
                hint="Verify target inference service reachability or switch load_mode to local_agent.",
            )
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine=chosen_engine,
                status=CacheCleanupStatus.FAILED,
                flush_status=CacheCleanupStatus.FAILED,
                cold_verification_status=unverified_or_off,
                verification_basis="none",
                verification_reason="FLUSH_HTTP_FAILED" if verify_metrics else "VERIFICATION_NOT_REQUESTED",
                verification_detail=err.message,
                endpoint_path=chosen_path,
                http_status=None,
                evictable_tokens_before=evict_before,
                hicache_host_tokens_before=hicache_before,
                kv_usage_pct_before=kv_before,
                series_before=tuple(series_before),
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                response_preview=preview,
                error=err,
            )

        if http_code in _UNSUPPORTED_HTTP_CODES:
            err = ErrorEnvelope(
                layer=ErrorLayer.TARGET_LLM,
                code="CACHE_CLEANUP_UNSUPPORTED",
                message=f"Target {origin} rejected cache cleanup ({chosen_path} returned HTTP {http_code}).",
                retryable=False,
                hint="Target engine may not expose cache flush APIs or an upstream gateway blocks management paths; try local_agent mode or warn_and_continue.",
            )
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine=hint or "unknown",
                status=CacheCleanupStatus.UNSUPPORTED,
                flush_status=CacheCleanupStatus.UNSUPPORTED,
                cold_verification_status=unverified_or_off,
                verification_basis="none",
                verification_reason="ENGINE_FLUSH_UNSUPPORTED" if verify_metrics else "VERIFICATION_NOT_REQUESTED",
                verification_detail=err.message,
                endpoint_path=chosen_path,
                http_status=http_code,
                evictable_tokens_before=evict_before,
                hicache_host_tokens_before=hicache_before,
                kv_usage_pct_before=kv_before,
                series_before=tuple(series_before),
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                response_preview=preview,
                error=err,
            )

        if http_code is not None and 300 <= http_code < 400:
            err = ErrorEnvelope(
                layer=ErrorLayer.TARGET_LLM,
                code="CACHE_CLEANUP_REDIRECT_BLOCKED",
                message=(
                    f"Target {origin}{chosen_path} returned HTTP {http_code}; "
                    "HTTP redirects are blocked for security."
                ),
                retryable=False,
                hint="Configure the final direct inference engine URL without HTTP redirects.",
            )
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine=chosen_engine,
                status=CacheCleanupStatus.FAILED,
                flush_status=CacheCleanupStatus.FAILED,
                cold_verification_status=unverified_or_off,
                verification_basis="none",
                verification_reason="FLUSH_HTTP_FAILED" if verify_metrics else "VERIFICATION_NOT_REQUESTED",
                verification_detail=err.message,
                endpoint_path=chosen_path,
                http_status=http_code,
                evictable_tokens_before=evict_before,
                hicache_host_tokens_before=hicache_before,
                kv_usage_pct_before=kv_before,
                series_before=tuple(series_before),
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                response_preview=preview,
                error=err,
            )

        if http_code is None or not (200 <= http_code < 300):
            err = ErrorEnvelope(
                layer=ErrorLayer.TARGET_LLM,
                code=f"CACHE_CLEANUP_HTTP_{http_code or 'ERR'}",
                message=f"Target {origin}{chosen_path} returned HTTP {http_code}.",
                retryable=(http_code is not None and http_code >= 500),
                hint="Inspect inference server logs; ensure no active requests are pinning KV cache blocks.",
            )
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine=chosen_engine,
                status=CacheCleanupStatus.FAILED,
                flush_status=CacheCleanupStatus.FAILED,
                cold_verification_status=unverified_or_off,
                verification_basis="none",
                verification_reason="FLUSH_HTTP_FAILED" if verify_metrics else "VERIFICATION_NOT_REQUESTED",
                verification_detail=err.message,
                endpoint_path=chosen_path,
                http_status=http_code,
                evictable_tokens_before=evict_before,
                hicache_host_tokens_before=hicache_before,
                kv_usage_pct_before=kv_before,
                series_before=tuple(series_before),
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                response_preview=preview,
                error=err,
            )

        # HTTP 2xx: the flush management endpoint itself accepted the request.
        mm_note = ""
        if chosen_engine == "vllm":
            mm_code, _mm_body, mm_err = self._http_call(
                "POST",
                f"{origin}/reset_mm_cache",
                payload={},
                timeout_sec=min(timeout_sec, 10.0),
                extra_headers=headers,
            )
            if not mm_err and mm_code is not None and 200 <= mm_code < 300:
                mm_note = " and /reset_mm_cache"
        evict_after: float | None = None
        hicache_after: float | None = None
        series_after: list[dict[str, Any]] = []
        kv_after: float | None = None
        result_status = CacheCleanupStatus.OK
        cold_status = ColdVerificationStatus.NOT_REQUESTED
        v_basis = "none"
        v_reason = "VERIFICATION_NOT_REQUESTED"
        v_detail = "Cold-state verification was not requested (verify_metrics=False)."
        err_env: ErrorEnvelope | None = None

        if verify_metrics:
            after_status, evict_after, hicache_after, series_after, kv_after = self._read_metrics_snapshot(
                origin,
                timeout_sec=timeout_sec,
                headers=headers,
            )
            if chosen_engine == "sglang":
                evict_rem = evict_after is not None and evict_after > 0.0
                hicache_rem = hicache_after is not None and hicache_after > 0.0
                if after_status != 200:
                    cold_status = ColdVerificationStatus.UNVERIFIABLE
                    v_reason = "METRICS_UNAVAILABLE"
                    v_detail = (
                        f"SGLang {origin}{chosen_path} returned HTTP {http_code}, "
                        f"but /metrics returned {after_status or 'unreachable'}; cold state cannot be verified."
                    )
                elif evict_rem or hicache_rem:
                    result_status = CacheCleanupStatus.FAILED
                    cold_status = ColdVerificationStatus.FAILED
                    v_basis = "prometheus_evictable_zero"
                    if evict_rem and hicache_rem:
                        v_reason = "SGLANG_EVICTABLE_REMAINING"
                        rem_desc = (
                            f"kv_evictable_tokens remains {evict_after:g} "
                            f"and Host HiCache tokens remain {hicache_after:g} (expected 0)"
                        )
                        rem_hint = (
                            "Wait for in-flight requests to drain and ensure SGLang hierarchical cache "
                            "is flushed or idle before cold-cache benchmarking."
                        )
                    elif evict_rem:
                        v_reason = "SGLANG_EVICTABLE_REMAINING"
                        rem_desc = f"kv_evictable_tokens remains {evict_after:g} (expected 0)"
                        rem_hint = "Wait for in-flight requests to drain or increase cache_cleanup_cooldown_sec before retrying."
                    else:
                        v_reason = "SGLANG_HICACHE_REMAINING"
                        rem_desc = f"Host HiCache tokens remain {hicache_after:g} (expected 0)"
                        rem_hint = "Ensure SGLang hierarchical cache is flushed or idle before cold-cache benchmarking."
                    err_env = ErrorEnvelope(
                        layer=ErrorLayer.TARGET_LLM,
                        code="CACHE_CLEANUP_METRICS_NOT_ZERO",
                        message=f"SGLang {origin}{chosen_path} returned HTTP {http_code}, but {rem_desc}.",
                        retryable=True,
                        hint=rem_hint,
                    )
                    v_detail = err_env.message
                elif evict_after is None:
                    cold_status = ColdVerificationStatus.UNVERIFIABLE
                    v_reason = "METRICS_EVICTABLE_MISSING"
                    v_detail = (
                        f"SGLang {origin}{chosen_path} returned HTTP {http_code}, "
                        "but /metrics did not expose evictable KV token gauges; cold state cannot be verified."
                    )
                else:
                    cold_status = ColdVerificationStatus.VERIFIED
                    v_basis = "prometheus_evictable_zero"
                    v_reason = "SGLANG_EVICTABLE_ZERO"
                    hicache_note = (
                        " and Host HiCache tokens reached 0"
                        if hicache_after is not None
                        else ""
                    )
                    v_detail = (
                        f"SGLang {origin}{chosen_path} returned HTTP {http_code}; "
                        f"evictable KV tokens reached 0{hicache_note}."
                    )
            elif chosen_engine == "vllm":
                cold_status = ColdVerificationStatus.UNVERIFIABLE
                v_basis = "none"
                v_reason = "VLLM_METRICS_NON_AUTHORITATIVE"
                kv_note = (
                    f" (observed kv_cache_usage_perc={kv_after:g}%)"
                    if kv_after is not None
                    else (f" (/metrics HTTP {after_status})" if after_status is not None else " (/metrics unreachable)")
                )
                v_detail = (
                    f"vLLM {origin}{chosen_path}{mm_note} returned HTTP {http_code}, "
                    "but Prometheus kv_cache_usage_perc / monotonic prefix_cache_hits_total "
                    f"cannot prove target prefix eviction{kv_note}; run dedicated same-prefix probe for cold proof."
                )
            else:
                cold_status = ColdVerificationStatus.UNVERIFIABLE
                v_basis = "none"
                v_reason = "METRICS_UNAVAILABLE" if after_status != 200 else "COLD_STATE_UNVERIFIABLE"
                v_detail = (
                    f"Engine {chosen_engine} {origin}{chosen_path} returned HTTP {http_code}, "
                    "but no authoritative cold-eviction metric is available."
                )

        return CacheCleanupEndpointResult(
            target_url=origin,
            engine=chosen_engine,
            status=result_status,
            flush_status=CacheCleanupStatus.OK,
            cold_verification_status=cold_status,
            verification_basis=v_basis,
            verification_reason=v_reason,
            verification_detail=v_detail,
            endpoint_path=chosen_path,
            http_status=http_code,
            evictable_tokens_before=evict_before,
            evictable_tokens_after=evict_after,
            hicache_host_tokens_before=hicache_before,
            hicache_host_tokens_after=hicache_after,
            kv_usage_pct_before=kv_before,
            kv_usage_pct_after=kv_after,
            series_before=tuple(series_before),
            series_after=tuple(series_after),
            duration_sec=round(max(0.001, time.monotonic() - t0), 3),
            response_preview=preview,
            error=err_env,
        )

    def flush_targets(
        self,
        target_urls: Sequence[str],
        *,
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
        headers: Mapping[str, str] | None = None,
    ) -> list[CacheCleanupEndpointResult]:
        seen: set[str] = set()
        results: list[CacheCleanupEndpointResult] = []
        for raw_url in target_urls:
            origin = normalize_engine_origin(raw_url)
            if not origin or origin in seen:
                continue
            seen.add(origin)
            results.append(
                self.flush_target(
                    origin,
                    engine_hint=engine_hint,
                    verify_metrics=verify_metrics,
                    timeout_sec=timeout_sec,
                    headers=headers,
                )
            )
        return results
