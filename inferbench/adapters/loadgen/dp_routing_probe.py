"""Gate-0 HTTP routing probe adapter (stdlib only, redirects never followed)."""

from __future__ import annotations

import http.client
import json
from dataclasses import dataclass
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
            return RoutingProbeResult(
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
        return RoutingProbeResult(
            reachable=False,
            status_code=last_status,
            dp_routing_owner="unknown",
            effective_dp_size=1,
            attn_dp_size=1,
            wire_mode="none",
            detection_source="unknown",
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
