"""HTTP adapter for clearing KV / prefix caches across SGLang, vLLM, and unknown engines."""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from inferbench.domain.cache_cleanup import (
    CacheCleanupEndpointResult,
    CacheCleanupStatus,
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
    if "sglang" in low or "sgl" == low:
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
    ) -> tuple[int | None, str, str]:
        """Return ``(http_status, body_text, error_text)`` without raising on HTTP/network errors."""
        headers = {"User-Agent": self._user_agent}
        data: bytes | None = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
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
    ) -> tuple[int | None, float | None, list[dict[str, Any]], float | None]:
        status, text, err = self._http_call(
            "GET",
            f"{origin}/metrics",
            timeout_sec=min(timeout_sec, 15.0),
            max_bytes=_MAX_METRICS_BYTES,
        )
        if err or status != 200:
            return status, None, [], None
        evictable_total, series = parse_kv_evictable_tokens(text)
        kv_pct = parse_kv_cache_usage_pct(text)
        return status, evictable_total, series, kv_pct

    def flush_target(
        self,
        target_url: str,
        *,
        engine_hint: str = "",
        verify_metrics: bool = True,
        timeout_sec: float = 30.0,
    ) -> CacheCleanupEndpointResult:
        t0 = time.monotonic()
        origin = normalize_engine_origin(target_url)
        hint = _normalize_engine_hint(engine_hint)

        if hint == "mindie":
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine="mindie",
                status=CacheCleanupStatus.UNSUPPORTED,
                endpoint_path="",
                http_status=None,
                metrics_verified=False if verify_metrics else None,
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                error=ErrorEnvelope(
                    layer=ErrorLayer.TARGET_LLM,
                    code="CACHE_CLEANUP_UNSUPPORTED",
                    message=f"Engine mindie at {origin} does not expose an online prefix/KV cache flush endpoint.",
                    retryable=False,
                    hint="Use prefix salt rotation or restart the MindIE instance between arms when strict cold isolation is required.",
                ),
            )

        evict_before: float | None = None
        series_before: list[dict[str, Any]] = []
        kv_before: float | None = None
        if verify_metrics:
            _ms, evict_before, series_before, kv_before = self._read_metrics_snapshot(
                origin,
                timeout_sec=timeout_sec,
            )

        if hint == "sglang":
            probes = (("sglang", "/flush_cache"),)
        elif hint == "vllm":
            probes = (("vllm", "/reset_prefix_cache"),)
        else:
            probes = (("sglang", "/flush_cache"), ("vllm", "/reset_prefix_cache"))

        chosen_engine = hint or "unknown"
        chosen_path = ""
        flush_status: int | None = None
        flush_body = ""
        flush_err = ""

        for idx, (eng, path) in enumerate(probes):
            chosen_engine = eng
            chosen_path = path
            flush_status, flush_body, flush_err = self._http_call(
                "POST",
                f"{origin}{path}",
                payload={},
                timeout_sec=timeout_sec,
            )
            if flush_err:
                break
            if flush_status is not None and 200 <= flush_status < 300:
                break
            # In auto mode, fall through to vLLM only on method/not-found style responses.
            if idx + 1 < len(probes) and flush_status in _UNSUPPORTED_HTTP_CODES:
                continue
            break

        preview = redact_text(flush_body)[:200] if flush_body else ""
        if flush_err:
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine=chosen_engine,
                status=CacheCleanupStatus.FAILED,
                endpoint_path=chosen_path,
                http_status=None,
                evictable_tokens_before=evict_before,
                kv_usage_pct_before=kv_before,
                metrics_verified=False if verify_metrics else None,
                series_before=tuple(series_before),
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                response_preview=preview,
                error=ErrorEnvelope(
                    layer=ErrorLayer.TARGET_LLM,
                    code="CACHE_CLEANUP_UNREACHABLE",
                    message=f"Failed to reach {origin}{chosen_path}: {redact_text(flush_err)}",
                    retryable=True,
                    hint="Verify target inference service reachability or switch load_mode to local_agent.",
                ),
            )

        if flush_status in _UNSUPPORTED_HTTP_CODES:
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine=hint or "unknown",
                status=CacheCleanupStatus.UNSUPPORTED,
                endpoint_path=chosen_path,
                http_status=flush_status,
                evictable_tokens_before=evict_before,
                kv_usage_pct_before=kv_before,
                metrics_verified=False if verify_metrics else None,
                series_before=tuple(series_before),
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                response_preview=preview,
                error=ErrorEnvelope(
                    layer=ErrorLayer.TARGET_LLM,
                    code="CACHE_CLEANUP_UNSUPPORTED",
                    message=f"Target {origin} rejected cache cleanup ({chosen_path} returned HTTP {flush_status}).",
                    retryable=False,
                    hint="Target engine may not expose cache flush APIs or an upstream gateway blocks management paths; try local_agent mode or warn_and_continue.",
                ),
            )

        if flush_status is not None and 300 <= flush_status < 400:
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine=chosen_engine,
                status=CacheCleanupStatus.FAILED,
                endpoint_path=chosen_path,
                http_status=flush_status,
                evictable_tokens_before=evict_before,
                kv_usage_pct_before=kv_before,
                metrics_verified=False if verify_metrics else None,
                series_before=tuple(series_before),
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                response_preview=preview,
                error=ErrorEnvelope(
                    layer=ErrorLayer.TARGET_LLM,
                    code="CACHE_CLEANUP_REDIRECT_BLOCKED",
                    message=(
                        f"Target {origin}{chosen_path} returned HTTP {flush_status}; "
                        "HTTP redirects are blocked for security."
                    ),
                    retryable=False,
                    hint="Configure the final direct inference engine URL without HTTP redirects.",
                ),
            )

        if flush_status is None or not (200 <= flush_status < 300):
            return CacheCleanupEndpointResult(
                target_url=origin,
                engine=chosen_engine,
                status=CacheCleanupStatus.FAILED,
                endpoint_path=chosen_path,
                http_status=flush_status,
                evictable_tokens_before=evict_before,
                kv_usage_pct_before=kv_before,
                metrics_verified=False if verify_metrics else None,
                series_before=tuple(series_before),
                duration_sec=round(max(0.001, time.monotonic() - t0), 3),
                response_preview=preview,
                error=ErrorEnvelope(
                    layer=ErrorLayer.TARGET_LLM,
                    code=f"CACHE_CLEANUP_HTTP_{flush_status or 'ERR'}",
                    message=f"Target {origin}{chosen_path} returned HTTP {flush_status}.",
                    retryable=(flush_status is not None and flush_status >= 500),
                    hint="Inspect inference server logs; ensure no active requests are pinning KV cache blocks.",
                ),
            )

        evict_after: float | None = None
        series_after: list[dict[str, Any]] = []
        kv_after: float | None = None
        metrics_verified: bool | None = None
        result_status = CacheCleanupStatus.OK
        err_env: ErrorEnvelope | None = None

        if verify_metrics:
            after_status, evict_after, series_after, kv_after = self._read_metrics_snapshot(
                origin,
                timeout_sec=timeout_sec,
            )
            if chosen_engine == "sglang":
                if after_status == 200 and evict_after is not None:
                    metrics_verified = evict_after == 0.0
                    if not metrics_verified:
                        result_status = CacheCleanupStatus.FAILED
                        err_env = ErrorEnvelope(
                            layer=ErrorLayer.TARGET_LLM,
                            code="CACHE_CLEANUP_METRICS_NOT_ZERO",
                            message=(
                                f"SGLang {origin}/flush_cache returned HTTP {flush_status}, "
                                f"but kv_evictable_tokens remains {evict_after:g} (expected 0)."
                            ),
                            retryable=True,
                            hint="Wait for in-flight requests to drain or increase cache_cleanup_cooldown_sec before retrying.",
                        )
                else:
                    metrics_verified = False
            else:
                # For vLLM or other engines, treat successful /metrics read as observed snapshot.
                metrics_verified = after_status == 200 and (evict_after is not None or kv_after is not None)

        return CacheCleanupEndpointResult(
            target_url=origin,
            engine=chosen_engine,
            status=result_status,
            endpoint_path=chosen_path,
            http_status=flush_status,
            evictable_tokens_before=evict_before,
            evictable_tokens_after=evict_after,
            kv_usage_pct_before=kv_before,
            kv_usage_pct_after=kv_after,
            metrics_verified=metrics_verified,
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
                )
            )
        return results
