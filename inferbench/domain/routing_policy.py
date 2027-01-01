"""Pure domain policy, derivation and math for topology-aware DP request routing.

Zero I/O: this module never opens sockets, files or reads configuration.  All
runtime probes live behind the RoutingProbePort adapter contract.
"""

from __future__ import annotations

import re
import zlib
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit, urlunsplit

from inferbench.domain.topology import compute_effective_dp_size

DP_ROUTING_OWNERS = ("none", "client_routed", "service_internal", "external_router", "unknown")
ROUTING_MODES = ("disabled", "hash_modulo", "round_robin", "session_header_only")
WIRE_MODES = ("none", "json_body", "http_header", "session_header")
URL_ROUTING_MODES = ("single", "round_robin", "crc32_session_route")
ROUTING_FALLBACK_MODES = ("strict", "best_effort")
ROUTING_SENSITIVITIES = ("session_affinity_required", "stateless_load", "functional_only")

SENSITIVITY_DEFAULT_FALLBACK: dict[str, str] = {
    "session_affinity_required": "strict",
    "stateless_load": "best_effort",
    "functional_only": "best_effort",
}

_LEGACY_DISABLED_MODES = frozenset({"off", "none", "disabled", "false", "0"})
_LEGACY_WIRE_MODES = frozenset({"json_body", "http_header"})
_RFC9110_HEADER_TOKEN_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,128}$")
_HEADER_CONTROL_CHARS = ("\r", "\n", "\x00")


def validate_session_id_header(raw: Any, *, allow_empty: bool = True) -> str:
    """Validate an HTTP session/routing header name as an RFC 9110 token (or '' when disabled)."""
    if raw is None:
        if allow_empty:
            return ""
        raise ValueError("session_id_header cannot be None")
    if not isinstance(raw, str):
        raise ValueError(f"session_id_header must be a string, got {type(raw).__name__}")
    if any(ch in raw for ch in _HEADER_CONTROL_CHARS):
        raise ValueError("session_id_header must not contain CR, LF, or NUL control characters")
    val = raw.strip()
    if val == "":
        if allow_empty:
            return ""
        raise ValueError("session_id_header must be a non-empty RFC 9110 HTTP header token")
    if not _RFC9110_HEADER_TOKEN_RE.fullmatch(val):
        raise ValueError(
            f"Invalid session_id_header {raw!r}: must be a valid RFC 9110 HTTP header token (1..128 chars)"
        )
    return val


def _pick(value: Any, allowed: Sequence[str], default: str) -> str:
    norm = str(value or "").strip().lower()
    return norm if norm in allowed else default


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class DPRoutingPolicy:
    """Frozen execution parameters for one stage (no provenance / telemetry)."""

    dp_routing_owner: str = "unknown"
    effective_dp_size: int = 1
    attn_dp_size: int = 1
    routing_mode: str = "disabled"
    wire_mode: str = "none"
    url_routing_mode: str = "single"
    hash_algorithm: str = "crc32"
    dp_rank_body_key: str = "routed_dp_rank"
    dp_rank_header: str = "X-Data-Parallel-Rank"
    session_id_header: str = "X-Session-Id"
    routing_fallback_mode: str = "best_effort"

    def __post_init__(self) -> None:
        object.__setattr__(self, "effective_dp_size", max(1, int(self.effective_dp_size or 1)))
        object.__setattr__(self, "attn_dp_size", max(1, int(self.attn_dp_size or 1)))
        object.__setattr__(self, "dp_routing_owner", _pick(self.dp_routing_owner, DP_ROUTING_OWNERS, "unknown"))
        object.__setattr__(self, "routing_mode", _pick(self.routing_mode, ROUTING_MODES, "disabled"))
        object.__setattr__(self, "wire_mode", _pick(self.wire_mode, WIRE_MODES, "none"))
        object.__setattr__(self, "url_routing_mode", _pick(self.url_routing_mode, URL_ROUTING_MODES, "single"))
        object.__setattr__(self, "routing_fallback_mode", _pick(self.routing_fallback_mode, ROUTING_FALLBACK_MODES, "best_effort"))
        object.__setattr__(self, "hash_algorithm", "crc32")
        if not str(self.dp_rank_body_key or "").strip():
            object.__setattr__(self, "dp_rank_body_key", "routed_dp_rank")
        if self.dp_rank_header is None or (isinstance(self.dp_rank_header, str) and self.dp_rank_header == ""):
            object.__setattr__(self, "dp_rank_header", "X-Data-Parallel-Rank")
        else:
            object.__setattr__(
                self,
                "dp_rank_header",
                validate_session_id_header(self.dp_rank_header, allow_empty=False),
            )
        if self.session_id_header is None:
            object.__setattr__(self, "session_id_header", "X-Session-Id")
        else:
            object.__setattr__(
                self,
                "session_id_header",
                validate_session_id_header(self.session_id_header, allow_empty=True),
            )

    @property
    def injects_dp_rank(self) -> bool:
        return (
            self.routing_mode in ("hash_modulo", "round_robin")
            and self.wire_mode in ("json_body", "http_header")
            and self.effective_dp_size > 1
        )

    @property
    def injects_session_header(self) -> bool:
        return self.routing_mode == "session_header_only" or self.wire_mode == "session_header"

    def to_dict(self) -> dict[str, Any]:
        return {
            "dp_routing_owner": self.dp_routing_owner,
            "effective_dp_size": int(self.effective_dp_size),
            "attn_dp_size": int(self.attn_dp_size),
            "routing_mode": self.routing_mode,
            "wire_mode": self.wire_mode,
            "url_routing_mode": self.url_routing_mode,
            "hash_algorithm": self.hash_algorithm,
            "dp_rank_body_key": self.dp_rank_body_key,
            "dp_rank_header": self.dp_rank_header,
            "session_id_header": self.session_id_header,
            "routing_fallback_mode": self.routing_fallback_mode,
            "injects_dp_rank": self.injects_dp_rank,
            "injects_session_header": self.injects_session_header,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> DPRoutingPolicy:
        raw = dict(data or {})
        return cls(
            dp_routing_owner=str(raw.get("dp_routing_owner") or "unknown"),
            effective_dp_size=int(raw.get("effective_dp_size") or 1),
            attn_dp_size=int(raw.get("attn_dp_size") or 1),
            routing_mode=str(raw.get("routing_mode") or "disabled"),
            wire_mode=str(raw.get("wire_mode") or "none"),
            url_routing_mode=str(raw.get("url_routing_mode") or "single"),
            hash_algorithm="crc32",
            dp_rank_body_key=str(raw.get("dp_rank_body_key") or "routed_dp_rank"),
            dp_rank_header=str(raw.get("dp_rank_header") or "X-Data-Parallel-Rank"),
            session_id_header=raw.get("session_id_header", "X-Session-Id"),
            routing_fallback_mode=str(raw.get("routing_fallback_mode") or "best_effort"),
        )


@dataclass(frozen=True)
class ResolvedRoutingDecision:
    """Stage-A static routing decision plus provenance and warnings."""

    policy: DPRoutingPolicy
    resolution_source: str = "service_topology"
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.policy.to_dict(),
            "resolution_source": self.resolution_source,
            "warnings": list(self.warnings),
            "policy": self.policy.to_dict(),
        }


@dataclass(frozen=True)
class ShardRoutingContext:
    """Immutable, spawn-picklable routing context sent to a worker shard."""

    policy: DPRoutingPolicy
    shard_id: int = 0
    num_shards: int = 1
    sorted_urls: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy.to_dict(),
            "shard_id": int(self.shard_id),
            "num_shards": int(self.num_shards),
            "sorted_urls": list(self.sorted_urls),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ShardRoutingContext:
        urls = tuple(str(u) for u in (data.get("sorted_urls") or ()) if str(u).strip())
        return cls(
            policy=DPRoutingPolicy.from_dict(data.get("policy") or {}),
            shard_id=max(0, int(data.get("shard_id") or 0)),
            num_shards=max(1, int(data.get("num_shards") or 1)),
            sorted_urls=urls,
        )


def normalize_entry_url(url: str) -> str:
    raw = str(url or "").strip()
    if not raw:
        return ""
    parts = urlsplit(raw)
    if not parts.scheme or not parts.netloc:
        return raw.rstrip("/")
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    default_port = 80 if scheme == "http" else 443 if scheme == "https" else None
    netloc = host
    if parts.port is not None and parts.port != default_port:
        netloc = f"{host}:{parts.port}"
    path = parts.path.rstrip("/")
    return urlunsplit((scheme, netloc, path, parts.query, parts.fragment)) or raw


def normalize_entry_urls(urls: Sequence[str] | None) -> tuple[str, ...]:
    cleaned = {normalize_entry_url(str(u)) for u in (urls or ()) if str(u or "").strip()}
    cleaned.discard("")
    return tuple(sorted(cleaned))


def canonical_crc32(session_key: str) -> int:
    return zlib.crc32(str(session_key).encode("utf-8")) & 0xFFFFFFFF


def crc32_session_route(session_key: str, sorted_urls: Sequence[str]) -> str:
    urls = tuple(sorted_urls or ())
    if not urls:
        return ""
    return urls[canonical_crc32(session_key) % len(urls)]


def compute_dp_rank(session_key: str, dp_size: int) -> int:
    return canonical_crc32(session_key) % max(1, int(dp_size))


def shard_offset_round_robin(
    *, shard_id: int, local_seq: int, num_shards: int, effective_dp_size: int
) -> int:
    """Cross-shard collision-free round-robin rank: (shard_id + seq * shards) % dp."""
    shards = max(1, int(num_shards))
    dp = max(1, int(effective_dp_size))
    return (max(0, int(shard_id)) + max(0, int(local_seq)) * shards) % dp


def rr_rank(shard_id: int, local_seq: int, num_shards: int, effective_dp_size: int) -> int:
    """Positional-friendly alias for shard_offset_round_robin()."""
    return shard_offset_round_robin(
        shard_id=shard_id, local_seq=local_seq, num_shards=num_shards, effective_dp_size=effective_dp_size
    )


def _normalize_overrides(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in (raw or {}).items():
        if value is None:
            continue
        skey = str(key)
        if skey == "session_id_header":
            out[skey] = validate_session_id_header(value, allow_empty=True)
            continue
        if skey == "dp_rank_header":
            if isinstance(value, str) and value == "":
                continue
            out[skey] = validate_session_id_header(value, allow_empty=False)
            continue
        if value == "":
            continue
        out[skey] = value
    return out


def normalize_legacy_routing_inputs(extra: Mapping[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
    """Normalize deprecated dp_rank_mode / dp_rank_wire_mode once at the input boundary."""
    src = dict(extra or {})
    warnings: list[str] = []
    out: dict[str, Any] = {}
    if "topology_auto" in src:
        out["topology_auto"] = _truthy(src.get("topology_auto"))
    for key in (
        "routing_mode", "wire_mode", "routing_fallback_mode", "url_routing_mode",
        "dp_routing_owner", "effective_dp_size", "dp_rank_body_key", "dp_rank_header",
        "session_id_header", "hash_algorithm",
    ):
        if key == "session_id_header" and key in src and src.get(key) is not None:
            out[key] = validate_session_id_header(src[key], allow_empty=True)
        elif key == "dp_rank_header" and src.get(key) not in (None, ""):
            out[key] = validate_session_id_header(src[key], allow_empty=False)
        elif src.get(key) not in (None, ""):
            out[key] = src[key]

    if "dp_rank_mode" in src and str(src.get("dp_rank_mode") or "").strip():
        raw_mode = str(src.get("dp_rank_mode") or "").strip().lower()
        warnings.append(
            "dp_rank_mode is deprecated; use routing_mode / topology_auto explicit routing overrides"
        )
        if raw_mode == "auto":
            if out.get("topology_auto") is False:
                raise ValueError("conflicting routing inputs: dp_rank_mode='auto' with topology_auto=false")
            out.setdefault("topology_auto", True)
        elif raw_mode == "gateway":
            if out.get("dp_routing_owner") not in (None, "", "external_router"):
                raise ValueError("conflicting routing inputs: dp_rank_mode='gateway' vs explicit dp_routing_owner")
            out["dp_routing_owner"] = "external_router"
        elif raw_mode in _LEGACY_DISABLED_MODES:
            if out.get("routing_mode") not in (None, "", "disabled"):
                raise ValueError("conflicting routing inputs: dp_rank_mode disables routing but routing_mode is set")
            out["routing_mode"] = "disabled"
            out["wire_mode"] = "none"
        elif raw_mode in _LEGACY_WIRE_MODES or raw_mode == "header":
            wire = "http_header" if raw_mode == "header" else raw_mode
            if out.get("wire_mode") not in (None, "", wire):
                raise ValueError("conflicting routing inputs: dp_rank_mode wire and explicit wire_mode differ")
            out["wire_mode"] = wire
        else:
            warnings.append(f"ignored unknown deprecated dp_rank_mode={raw_mode!r}")
    if "dp_rank_wire_mode" in src and str(src.get("dp_rank_wire_mode") or "").strip():
        raw_wire = str(src.get("dp_rank_wire_mode") or "").strip().lower()
        warnings.append("dp_rank_wire_mode is deprecated; use wire_mode")
        if raw_wire == "header":
            raw_wire = "http_header"
        if raw_wire in _LEGACY_WIRE_MODES:
            if out.get("wire_mode") not in (None, "", raw_wire):
                raise ValueError("conflicting routing inputs: dp_rank_wire_mode and wire_mode differ")
            out["wire_mode"] = raw_wire
    if _truthy(src.get("is_gateway")):
        if out.get("dp_routing_owner") not in (None, "", "external_router"):
            raise ValueError("conflicting routing inputs: is_gateway=true vs explicit dp_routing_owner")
        out["dp_routing_owner"] = "external_router"
    if src.get("dp_size") not in (None, ""):
        try:
            explicit_dp = int(src.get("dp_size"))
        except (TypeError, ValueError):
            explicit_dp = 0
        if explicit_dp > 0:
            out["effective_dp_size"] = explicit_dp
            if explicit_dp > 1:
                out.setdefault("dp_routing_owner", "client_routed")
    return out, warnings


def resolve_routing_policy(
    *,
    routing_sensitivity: str = "stateless_load",
    dp_routing_owner: str = "unknown",
    effective_dp_size: int = 1,
    attn_dp_size: int = 1,
    routing_wire_protocol: str = "none",
    entry_urls: Sequence[str] = (),
    explicit_overrides: Mapping[str, Any] | None = None,
    target_kind: str = "direct",
    architecture: str = "",
) -> ResolvedRoutingDecision:
    """Resolve the offline (Stage-A) DP routing decision from service metadata."""
    warnings: list[str] = []
    sensitivity = _pick(routing_sensitivity, ROUTING_SENSITIVITIES, "stateless_load")
    if str(routing_sensitivity or "").strip().lower() not in ROUTING_SENSITIVITIES:
        warnings.append(
            f"unknown routing_sensitivity={routing_sensitivity!r}; defaulted to stateless_load"
        )
    overrides = _normalize_overrides(explicit_overrides)
    explicit_owner = str(overrides.get("dp_routing_owner") or "").strip().lower()
    if explicit_owner in DP_ROUTING_OWNERS:
        owner = explicit_owner
    else:
        owner = _pick(dp_routing_owner, DP_ROUTING_OWNERS, "unknown")
    wire_protocol = _pick(routing_wire_protocol, WIRE_MODES, "none")
    if target_kind in ("gateway", "router") or str(architecture).lower() in ("pd_disaggregated", "router_gateway"):
        # Gateway/router roles are authoritative over persisted probe output;
        # only an explicit per-stage owner override may opt out.
        if not explicit_owner:
            owner = "external_router"

    try:
        eff = int(overrides.get("effective_dp_size", effective_dp_size) or 1)
    except (TypeError, ValueError):
        eff = 1
    eff = max(1, eff)
    try:
        attn = int(attn_dp_size or 1)
    except (TypeError, ValueError):
        attn = 1
    if eff > 1 and attn > 1 and eff != attn:
        resolved_dp = compute_effective_dp_size(dp_size=eff, attn_dp_size=attn)
        warnings.extend(resolved_dp.warnings)
        if resolved_dp.conflict:
            eff = resolved_dp.effective_dp_size
            owner = "unknown"
    attn = max(1, attn)

    override_keys = {
        "routing_mode", "wire_mode", "routing_fallback_mode", "url_routing_mode",
        "dp_routing_owner", "effective_dp_size", "dp_rank_body_key", "dp_rank_header",
        "session_id_header",
    }
    has_override = any(k in overrides for k in override_keys)
    topology_auto = overrides.get("topology_auto", True)
    if isinstance(topology_auto, str):
        topology_auto = _truthy(topology_auto)
    if topology_auto is False and not has_override:
        warnings.append(
            "topology_auto=false without explicit routing overrides; routing stays disabled"
        )

    affinity = sensitivity == "session_affinity_required"
    fallback = SENSITIVITY_DEFAULT_FALLBACK.get(sensitivity, "best_effort")

    if topology_auto is False and not has_override:
        routing_mode, wire_mode = "disabled", "none"
    elif owner == "client_routed" and eff > 1:
        routing_mode = "hash_modulo" if affinity else "round_robin"
        if wire_protocol in ("json_body", "http_header"):
            wire_mode = wire_protocol
        else:
            wire_mode = "json_body"
        if affinity:
            fallback = "strict"
    elif owner == "service_internal" and eff > 1:
        routing_mode = "session_header_only" if affinity else "disabled"
        wire_mode = "session_header" if affinity else "none"
    elif owner == "external_router":
        routing_mode = "session_header_only" if affinity else "disabled"
        wire_mode = "session_header" if affinity else "none"
    else:
        routing_mode, wire_mode = "disabled", "none"

    override_wire = overrides.get("wire_mode")
    if override_wire is not None:
        wire_mode = _pick(override_wire, WIRE_MODES, wire_mode)
    override_mode = overrides.get("routing_mode")
    if override_mode is not None:
        routing_mode = _pick(override_mode, ROUTING_MODES, routing_mode)
    if overrides.get("routing_fallback_mode") is not None:
        fallback = _pick(overrides["routing_fallback_mode"], ROUTING_FALLBACK_MODES, fallback)

    urls = normalize_entry_urls(entry_urls)
    if len(urls) <= 1:
        url_mode = "single"
    else:
        url_mode = "crc32_session_route" if affinity else "round_robin"
        if overrides.get("url_routing_mode") is not None:
            url_mode = _pick(overrides["url_routing_mode"], URL_ROUTING_MODES, url_mode)

    if owner == "unknown":
        if affinity:
            warnings.append(
                "routing_sensitivity=session_affinity_required but dp_routing_owner is unknown; "
                "strong warning: routing frozen to disabled/none (safe default), rediscover topology first"
            )
        else:
            warnings.append(
                "dp_routing_owner is unknown; routing frozen to disabled/none (safe default), rediscover topology first"
            )
    if eff > 1 and owner == "unknown":
        warnings.append(
            f"effective_dp_size={eff} with dp_routing_owner=unknown; service needs rediscovery"
        )

    policy = DPRoutingPolicy(
        dp_routing_owner=owner,
        effective_dp_size=eff,
        attn_dp_size=attn,
        routing_mode=routing_mode,
        wire_mode=wire_mode,
        url_routing_mode=url_mode,
        hash_algorithm="crc32",
        dp_rank_body_key=str(overrides.get("dp_rank_body_key") or "routed_dp_rank"),
        dp_rank_header=str(overrides.get("dp_rank_header") or "X-Data-Parallel-Rank"),
        session_id_header=overrides.get("session_id_header", "X-Session-Id"),
        routing_fallback_mode=fallback,
    )

    if has_override or topology_auto is False:
        source = "user_override"
    elif owner == "unknown":
        source = "safe_default"
    elif len(urls) > 1:
        source = "multi_endpoint"
    else:
        source = "service_topology"
    return ResolvedRoutingDecision(policy=policy, resolution_source=source, warnings=tuple(warnings))


def policy_from_stage_extra(extra: Mapping[str, Any] | None) -> DPRoutingPolicy | None:
    """Return a persisted Stage-A policy if the stage carries one."""
    raw = (extra or {}).get("routing_policy")
    if isinstance(raw, Mapping):
        return DPRoutingPolicy.from_dict(raw)
    return None
