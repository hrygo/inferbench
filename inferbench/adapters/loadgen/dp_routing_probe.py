"""Gate-0 HTTP routing probe adapter (stdlib only, redirects never followed)."""

from __future__ import annotations

import http.client
import json
import time
from dataclasses import dataclass, replace
from typing import Any
from urllib.parse import urlsplit

from inferbench.domain.routing_policy import WIRE_MODES, compute_effective_dp_size
from inferbench.ports.routing_probe import RoutingProbeResult

_VALID_WIRE = frozenset(WIRE_MODES)


@dataclass(frozen=True)
class EngineProbeDescriptor:
    engine: str
    metadata_paths: tuple[str, ...] = ("/server_info", "/get_server_info")
    owner_when_multi: str = "unknown"
    wire_when_multi: str = "none"
    management_header_name: str = ""


ENGINE_PROBE_DESCRIPTORS: dict[str, EngineProbeDescriptor] = {
    "sglang": EngineProbeDescriptor("sglang", owner_when_multi="client_routed", wire_when_multi="json_body"),
    "sglang_bench": EngineProbeDescriptor("sglang_bench", owner_when_multi="client_routed", wire_when_multi="json_body"),
    "vllm": EngineProbeDescriptor("vllm", owner_when_multi="service_internal", wire_when_multi="session_header"),
    "vllm_bench": EngineProbeDescriptor("vllm_bench", owner_when_multi="service_internal", wire_when_multi="session_header"),
    "mindie": EngineProbeDescriptor("mindie", owner_when_multi="service_internal", wire_when_multi="session_header"),
    "unknown": EngineProbeDescriptor("unknown"),
}


def descriptor_for(engine: str) -> EngineProbeDescriptor:
    norm = str(engine or "").strip().lower()
    if norm in ENGINE_PROBE_DESCRIPTORS:
        return ENGINE_PROBE_DESCRIPTORS[norm]
    for key, desc in ENGINE_PROBE_DESCRIPTORS.items():
        if key != "unknown" and norm.startswith(key):
            return desc
    return ENGINE_PROBE_DESCRIPTORS["unknown"]


def _positive_int(val: Any, default: int = 1) -> int:
    if isinstance(val, bool) or val is None:
        return default
    try:
        n = int(val)
    except (TypeError, ValueError):
        return default
    return n if n >= 1 else default


def _connection(parts: Any, timeout_sec: float) -> http.client.HTTPConnection:
    host = parts.hostname or ""
    if not host:
        raise ValueError("missing host")
    if parts.scheme == "https":
        return http.client.HTTPSConnection(host, parts.port or 443, timeout=timeout_sec)
    return http.client.HTTPConnection(host, parts.port or 80, timeout=timeout_sec)


def _http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
    timeout_sec: float = 3.0,
) -> tuple[int | None, dict[str, str], bytes]:
    raw = str(base_url or "").strip()
    if not raw:
        return (None, {}, b"")
    parts = urlsplit(raw if "://" in raw else "http://" + raw)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return (None, {}, b"")
    conn: http.client.HTTPConnection | None = None
    try:
        req_headers = {"Accept": "application/json"}
        req_headers.update(headers or {})
        conn = _connection(parts, timeout_sec)
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw_body = resp.read(262144)
        resp_headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
        return (int(resp.status), resp_headers, raw_body if isinstance(raw_body, bytes) else b"")
    except (http.client.HTTPException, TimeoutError, OSError, ValueError):
        return (None, {}, b"")
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass


def _auth_headers(api_key: str) -> dict[str, str]:
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


class HttpRoutingProbe:
    """Implements RoutingProbePort using GET /server_info -> /get_server_info."""

    def __init__(self, *, request_fn: Any | None = None) -> None:
        self._request_fn = request_fn

    def _get(self, base_url: str, path: str, headers: dict[str, str], timeout_sec: float) -> tuple[int | None, dict[str, str], bytes]:
        if self._request_fn is not None:
            result = self._request_fn(base_url, "GET", path, headers=headers, timeout_sec=timeout_sec)
            if isinstance(result, tuple) and len(result) >= 2:
                status, body = result[0], result[1]
                raw = body if isinstance(body, (bytes, bytearray)) else str(body or "").encode("utf-8")
                return (status, {}, bytes(raw))
        return _http_request(base_url, "GET", path, headers=headers, timeout_sec=timeout_sec)

    def probe(
        self,
        base_url: str,
        *,
        api_key: str = "",
        timeout_sec: float = 3.0,
        engine: str = "",
        wire_mode: str = "",
        verify_cross_rank_isolation: bool = False,
    ) -> RoutingProbeResult:
        desc = descriptor_for(engine)
        headers = _auth_headers(api_key)
        paths = desc.metadata_paths or ("/server_info", "/get_server_info")
        last_status: int | None = None
        for idx, path in enumerate(paths):
            if idx > 0 and last_status not in (404, 405, 501, None):
                break
            status, _resp_headers, raw = self._get(base_url, path, headers, timeout_sec)
            last_status = status
            if status in (401, 403):
                return RoutingProbeResult(
                    reachable=True,
                    status_code=status,
                    detection_source="unknown",
                    skipped_due_auth=True,
                    warnings=(
                        f"management endpoint {path} returned HTTP {status}; preserving Stage-A static routing policy",
                    ),
                )
            if status != 200:
                continue
            try:
                info = json.loads(raw.decode("utf-8", errors="replace"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                info = None
            if not isinstance(info, dict):
                continue
            legacy = path == "/get_server_info"
            if legacy:
                dp_res = compute_effective_dp_size(info.get("dp_size"), 1, legacy=True)
                attn = 1
            else:
                raw_attn = info.get("attn_dp_size")
                dp_res = compute_effective_dp_size(
                    _positive_int(info.get("dp_size"), 1),
                    _positive_int(raw_attn, 1) if raw_attn is not None else 1,
                )
                attn = dp_res.attn_dp_size
            eff = dp_res.effective_dp_size
            owner = "none" if eff <= 1 else desc.owner_when_multi
            declared_wire = str(
                info.get("routing_wire_protocol") or info.get("wire_mode") or info.get("wire_protocol") or ""
            ).strip().lower()
            declared_ok = False
            if eff <= 1:
                wire = "none"
            else:
                declared_ok = bool(declared_wire and declared_wire in _VALID_WIRE)
                if declared_ok:
                    wire = declared_wire
                elif wire_mode and str(wire_mode).strip().lower() in _VALID_WIRE:
                    wire = str(wire_mode).strip().lower()
                else:
                    wire = desc.wire_when_multi
            result = RoutingProbeResult(
                reachable=True,
                status_code=200,
                dp_routing_owner=owner,
                effective_dp_size=eff,
                attn_dp_size=attn,
                wire_mode=wire,
                wire_mode_declared=declared_ok,
                detection_source="get_server_info" if legacy else "server_info",
                warnings=tuple(dp_res.warnings),
                conflict=bool(dp_res.conflict),
            )
            if verify_cross_rank_isolation:
                return self._verify_cross_rank(result, base_url, info, api_key, timeout_sec)
            return result
        return RoutingProbeResult(
            reachable=False,
            status_code=last_status,
            dp_routing_owner="unknown",
            effective_dp_size=1,
            attn_dp_size=1,
            wire_mode="none",
            detection_source="unknown",
        )

    def _post_probe(
        self, base_url: str, payload: dict[str, Any], headers: dict[str, str], timeout_sec: float
    ) -> tuple[int | None, Any]:
        body = json.dumps(payload).encode("utf-8")
        if self._request_fn is not None:
            try:
                out = self._request_fn(
                    base_url, "POST", "/v1/chat/completions", headers=headers, body=body, timeout_sec=timeout_sec
                )
            except TypeError:
                return (None, {})
            except (OSError, TimeoutError, ValueError):
                return (None, {})
            if isinstance(out, tuple) and len(out) == 2:
                status, raw = out
            elif isinstance(out, tuple) and len(out) >= 3:
                status, raw = out[0], out[2]
            else:
                return (None, {})
            if isinstance(raw, (dict, list)):
                return (int(status) if status is not None else None, raw)
            try:
                return (int(status) if status is not None else None, json.loads(bytes(raw).decode("utf-8", "replace")))
            except (TypeError, ValueError, json.JSONDecodeError):
                return (int(status) if status is not None else None, {})
        status, _h, raw = _http_request(base_url, "POST", "/v1/chat/completions", headers=headers, body=body, timeout_sec=timeout_sec)
        try:
            return (status, json.loads(raw.decode("utf-8", "replace")))
        except (ValueError, AttributeError):
            return (status, {})

    @staticmethod
    def _cache_ratio(payload: Any) -> float | None:
        if not isinstance(payload, dict):
            return None
        for container_key in ("meta_info",):
            sub = payload.get(container_key)
            if isinstance(sub, dict):
                merged = dict(payload)
                merged.update(sub)
                payload = merged
                break
        usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
        cached = payload.get("cached_tokens")
        total = payload.get("prompt_tokens")
        for key in ("prompt_tokens_details", "input_tokens_details"):
            details = usage.get(key)
            if isinstance(details, dict) and cached is None:
                cached = details.get("cached_tokens")
        if cached is None:
            for key in ("cached_tokens", "prompt_cache_hit_tokens"):
                value = usage.get(key)
                if value is not None:
                    cached = value
                    break
        if cached is None:
            value = payload.get("cache_hit_tokens")
            if value is not None:
                cached = value
        if total is None:
            for key in ("prompt_tokens", "input_tokens"):
                value = usage.get(key)
                if value is not None:
                    total = value
                    break
        try:
            if cached is not None and total not in (None, 0):
                return float(cached) / float(total)
            if payload.get("cache_hit_rate") is not None:
                return float(payload["cache_hit_rate"])
        except (TypeError, ValueError, ZeroDivisionError):
            return None
        return None

    def _verify_cross_rank(
        self, base: RoutingProbeResult, base_url: str, info: dict[str, Any], api_key: str, timeout_sec: float
    ) -> RoutingProbeResult:
        if base.effective_dp_size < 2 or base.dp_routing_owner != "client_routed":
            return replace(base, cross_rank_isolation_ok=True, cross_rank_detail="no cross-rank routing applicable")
        wire = base.wire_mode
        if wire not in ("json_body", "http_header"):
            return replace(
                base, conflict=True, cross_rank_isolation_ok=False,
                cross_rank_detail=f"cross-rank probe requires explicit client-routed wire, got {wire}",
                warnings=base.warnings + ("cross-rank isolation not proven",),
            )
        model = str(info.get("served_model_name") or info.get("model_path") or info.get("model") or "probe")
        nonce = f"{time.time_ns()}-{abs(hash(base_url)) % 9973}"
        prefix = ("cross-rank-isolation-probe " * 48) + nonce
        ratios: list[float | None] = []
        for rank in (0, 1, 0):
            headers = {"Content-Type": "application/json", **_auth_headers(api_key)}
            payload: dict[str, Any] = {
                "model": model, "messages": [{"role": "user", "content": prefix}],
                "max_tokens": 1, "stream": False, "temperature": 0,
            }
            if wire == "json_body":
                payload["routed_dp_rank"] = rank
            else:
                headers["X-Data-Parallel-Rank"] = str(rank)
            status, data = self._post_probe(base_url.rstrip("/"), payload, headers, timeout_sec)
            if status is None or not (200 <= status < 300):
                return replace(
                    base, conflict=True, cross_rank_isolation_ok=False,
                    cross_rank_detail=f"cross-rank probe inference failed for rank {rank} (status={status})",
                    warnings=base.warnings + ("cross-rank isolation not proven",),
                )
            ratios.append(self._cache_ratio(data))
        miss, hit = ratios[1], ratios[2]
        ok = miss is not None and hit is not None and miss < 0.1 and hit >= 0.5
        detail = f"rank0->rank1 miss={miss} ; rank1->rank0 hit={hit}"
        return replace(
            base, conflict=base.conflict or not ok, cross_rank_isolation_ok=ok, cross_rank_detail=detail,
            warnings=base.warnings if ok else base.warnings + ("cross-rank isolation negative control failed",),
        )

    def probe_wire_mode(
        self,
        base_url: str,
        *,
        model: str = "",
        api_key: str = "",
        timeout_sec: float = 3.0,
        preferred: str = "json_body",
        rejected_wire_modes: tuple[str, ...] = (),
    ) -> tuple[str, tuple[str, ...]]:
        """Minimal max_tokens=1 request probing accepted client-routing wire protocol."""
        warnings: list[str] = []
        pref = str(preferred or "json_body").strip().lower()
        if pref not in ("json_body", "http_header"):
            pref = "json_body"
        order = [pref] + [w for w in ("json_body", "http_header") if w != pref]
        order = [w for w in order if w not in (rejected_wire_modes or ())]
        parts = urlsplit(str(base_url or "").strip())
        if not parts.hostname:
            return ("none", ("routing wire probe skipped: invalid URL",))
        base = f"{parts.scheme}://{parts.netloc}" if parts.scheme else ""
        if not base:
            return ("none", ("routing wire probe skipped: missing scheme",))
        base_auth = _auth_headers(api_key)
        for mode in order:
            headers = {"Content-Type": "application/json", **base_auth}
            payload: dict[str, Any] = {
                "model": model or "probe",
                "messages": [{"role": "user", "content": "ping"}],
                "max_tokens": 1,
                "stream": False,
            }
            if mode == "json_body":
                payload["routed_dp_rank"] = 0
            else:
                headers["X-Data-Parallel-Rank"] = "0"
            raw_body = json.dumps(payload).encode("utf-8")
            status, _h, raw = _http_request(
                base,
                "POST",
                "/v1/chat/completions",
                headers=headers,
                body=raw_body,
                timeout_sec=timeout_sec,
            )
            if status is not None and 200 <= status < 300:
                return (mode, tuple(warnings))
            if status in (401, 403):
                warnings.append(f"inference endpoint returned HTTP {status}; stopping active wire probing")
                return ("none", tuple(warnings))
            if status is not None and 400 <= status < 600:
                body_text = raw[:2048].decode("utf-8", errors="replace")
                from inferbench.adapters.loadgen.dp_routing_wire import classify_routing_rejection

                if classify_routing_rejection(status, body_text):
                    warnings.append(f"routing wire mode {mode} rejected by backend (HTTP {status})")
                    continue
            warnings.append(f"routing wire probe failed for {mode} (status={status})")
            return ("none", tuple(warnings))
        return ("none", tuple(warnings))


def probe_server_info(
    base_url: str,
    *,
    api_key: str = "",
    timeout_sec: float = 3.0,
    engine: str = "",
) -> RoutingProbeResult:
    return HttpRoutingProbe().probe(base_url, api_key=api_key, timeout_sec=timeout_sec, engine=engine)
