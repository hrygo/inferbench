"""Gateway-aware automatic DP-rank routing for direct model-server load generation.

Policy summary:
- Gateway target (explicit ``is_gateway=true`` / ``dp_rank_mode="gateway"`` / ``"off"``,
  or ``GET <origin>/get_server_info`` is blocked/403/404/unreachable):
  do NOT inject ``routed_dp_rank`` or ``x-data-parallel-rank``; forward ``X-Session-Id``
  (configurable via ``session_id_header``) so the AI gateway can enforce session affinity.
- Direct model server (``GET <origin>/get_server_info`` returns HTTP 200 JSON with
  ``dp_size > 1``, or explicit ``extra_params["dp_size"] > 1``):
  inject deterministic ``zlib.crc32(session_key.encode("utf-8")) % dp_size`` using
  ``json_body`` (``routed_dp_rank``) or ``http_header`` (``x-data-parallel-rank``).
"""

from __future__ import annotations

import http.client
import json
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

ProbeFn = Callable[..., tuple[bool, int]]

_DISABLED_MODES = frozenset({"off", "none", "gateway", "disabled", "false", "0"})
_VALID_WIRE_MODES = frozenset({"json_body", "http_header"})
_REJECTION_STATUSES = frozenset({400, 409, 422, 503})
_REJECTION_TOKENS = ("dproutingunavailable", "routed_dp_rank", "x-data-parallel-rank")


@dataclass(frozen=True)
class DPRoutingPolicy:
    """Resolved per-stage DP-rank routing decision."""

    mode: str
    target_kind: str  # "disabled" | "gateway" | "direct_single_dp" | "direct_multi_dp"
    detected_dp_size: int
    wire_mode: str  # "none" | "json_body" | "http_header"
    session_id_header: str

    def to_metadata(self, *, injected_count: int = 0, fallback_count: int = 0, disabled: bool = False) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "target_kind": self.target_kind,
            "detected_dp_size": int(self.detected_dp_size),
            "wire_mode": self.wire_mode,
            "session_id_header": self.session_id_header,
            "injected_count": int(injected_count),
            "fallback_count": int(fallback_count),
            "disabled_after_rejection": bool(disabled),
        }


def compute_dp_rank(session_key: str, dp_size: int) -> int:
    """Return a deterministic DP rank in ``[0, dp_size - 1]``."""
    size = max(1, int(dp_size))
    return zlib.crc32(session_key.encode("utf-8")) % size


def _origin_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def probe_server_dp_size(
    base_url: str,
    *,
    api_key: str = "",
    timeout_sec: float = 3.0,
) -> tuple[bool, int]:
    """Probe ``GET <origin>/get_server_info`` and return ``(is_direct_server, dp_size)``."""
    raw_url = str(base_url or "").strip()
    if not raw_url:
        return (False, 1)
    parts = urlsplit(raw_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return (False, 1)
    headers: dict[str, str] = {}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    conn_cls = http.client.HTTPSConnection if parts.scheme == "https" else http.client.HTTPConnection
    conn: http.client.HTTPConnection | None = None
    try:
        conn = conn_cls(parts.hostname, port, timeout=timeout_sec)
        conn.request("GET", "/get_server_info", headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            return (False, 1)
        raw = resp.read(262144)
    except (http.client.HTTPException, TimeoutError, OSError, ValueError):
        return (False, 1)
    finally:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return (False, 1)
    if not isinstance(data, dict):
        return (False, 1)
    raw_dp = data.get("dp_size")
    if raw_dp is None:
        return (True, 1)
    if isinstance(raw_dp, bool):
        return (False, 1)
    try:
        dp_size = int(raw_dp)
    except (TypeError, ValueError):
        return (False, 1)
    if dp_size < 1:
        return (False, 1)
    return (True, dp_size)


def _as_truthy(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if val is None:
        return False
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def _normalize_session_header(extra: Mapping[str, Any]) -> str:
    if "session_id_header" not in extra:
        return "X-Session-Id"
    raw = extra.get("session_id_header")
    if raw is None or raw is False:
        return ""
    return str(raw).strip()


def resolve_dp_routing(
    target_urls: Sequence[str],
    extra_params: Mapping[str, Any] | None = None,
    *,
    api_key: str = "",
    probe_fn: ProbeFn | None = None,
) -> DPRoutingPolicy:
    """Resolve the DP-rank routing policy for a stage."""
    extra = extra_params or {}
    session_header = _normalize_session_header(extra)
    raw_mode = str(extra.get("dp_rank_mode") or "auto").strip().lower()
    raw_wire = str(extra.get("dp_rank_wire_mode") or "").strip().lower()
    wire_override = raw_wire if raw_wire in _VALID_WIRE_MODES else ""

    if _as_truthy(extra.get("is_gateway")) or raw_mode in _DISABLED_MODES:
        target_kind = "gateway" if (_as_truthy(extra.get("is_gateway")) or raw_mode == "gateway") else "disabled"
        return DPRoutingPolicy(
            mode="off" if raw_mode in _DISABLED_MODES else raw_mode,
            target_kind=target_kind,
            detected_dp_size=1,
            wire_mode="none",
            session_id_header=session_header,
        )

    if raw_mode in _VALID_WIRE_MODES:
        effective_wire = raw_mode
    else:
        effective_wire = wire_override or "json_body"

    raw_explicit_dp = extra.get("dp_size")
    if raw_explicit_dp is not None and not isinstance(raw_explicit_dp, bool):
        try:
            explicit_dp = int(raw_explicit_dp)
        except (TypeError, ValueError):
            explicit_dp = 0
        if explicit_dp > 1:
            return DPRoutingPolicy(
                mode=raw_mode,
                target_kind="direct_multi_dp",
                detected_dp_size=explicit_dp,
                wire_mode=effective_wire,
                session_id_header=session_header,
            )
        if explicit_dp == 1:
            return DPRoutingPolicy(
                mode=raw_mode,
                target_kind="direct_single_dp",
                detected_dp_size=1,
                wire_mode="none",
                session_id_header=session_header,
            )

    if not target_urls:
        return DPRoutingPolicy(
            mode=raw_mode,
            target_kind="gateway",
            detected_dp_size=1,
            wire_mode="none",
            session_id_header=session_header,
        )

    probe = probe_fn if probe_fn is not None else probe_server_dp_size
    is_direct, dp_size = probe(str(target_urls[0]), api_key=api_key)
    if not is_direct:
        return DPRoutingPolicy(
            mode=raw_mode,
            target_kind="gateway",
            detected_dp_size=1,
            wire_mode="none",
            session_id_header=session_header,
        )
    if dp_size <= 1:
        return DPRoutingPolicy(
            mode=raw_mode,
            target_kind="direct_single_dp",
            detected_dp_size=1,
            wire_mode="none",
            session_id_header=session_header,
        )
    return DPRoutingPolicy(
        mode=raw_mode,
        target_kind="direct_multi_dp",
        detected_dp_size=dp_size,
        wire_mode=effective_wire,
        session_id_header=session_header,
    )


def apply_dp_routing(
    body: dict[str, Any],
    headers: Mapping[str, str],
    *,
    policy: DPRoutingPolicy,
    session_key: str,
    disabled: bool = False,
) -> tuple[dict[str, Any], dict[str, str], bool]:
    """Return ``(body_copy, headers_copy, injected_dp)`` with session header and optional DP rank."""
    out_body = dict(body)
    out_headers = dict(headers)
    key = str(session_key or "").strip()
    if policy.session_id_header and key:
        out_headers.setdefault(policy.session_id_header, key)

    if (
        disabled
        or not key
        or policy.target_kind != "direct_multi_dp"
        or policy.detected_dp_size <= 1
        or policy.wire_mode not in _VALID_WIRE_MODES
    ):
        return (out_body, out_headers, False)

    rank = compute_dp_rank(key, policy.detected_dp_size)
    if policy.wire_mode == "json_body":
        out_body["routed_dp_rank"] = rank
    else:
        out_headers["x-data-parallel-rank"] = str(rank)
    return (out_body, out_headers, True)


def is_dp_routing_rejection(http_status: int, err_body: str) -> bool:
    """Return True when the backend explicitly rejects DP-rank routing."""
    if http_status not in _REJECTION_STATUSES:
        return False
    lowered = str(err_body or "").lower()
    if not lowered:
        return http_status == 503 and "dproutingunavailable" in lowered
    return any(tok in lowered for tok in _REJECTION_TOKENS)
