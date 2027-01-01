"""Resolve Stage-A/Gate-0 routing into a per-shard RoutingExecutor."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from inferbench.adapters.loadgen.dp_routing_executor import RoutingExecutor
from inferbench.adapters.loadgen.dp_shard_coordinator import merge_shard_metrics
from inferbench.domain.routing_policy import (
    ROUTING_SENSITIVITIES,
    DPRoutingPolicy,
    ShardRoutingContext,
    normalize_entry_urls,
    normalize_legacy_routing_inputs,
    policy_from_stage_extra,
    validate_session_id_header,
)
from inferbench.ports.routing_probe import RoutingProbePort

_LEGACY_OFF = frozenset({"off", "none", "disabled", "false", "0"})
_LEGACY_VALID_WIRE = frozenset({"json_body", "http_header"})


@dataclass
class PreparedRouting:
    executor: RoutingExecutor
    policy: DPRoutingPolicy
    routing_sensitivity: str
    resolution_source: str
    warnings: list[str]
    legacy: bool = False
    shard_context: ShardRoutingContext | None = None
    gate0_probe: dict[str, Any] | None = None


def _default_probe() -> RoutingProbePort:
    from inferbench.adapters.loadgen import dp_routing_probe as probe_mod

    return probe_mod.HttpRoutingProbe()


def stage_routing_sensitivity(spec: Any, extra: Mapping[str, Any]) -> str:
    explicit = str(extra.get("routing_sensitivity") or "").strip().lower()
    if explicit in ROUTING_SENSITIVITIES:
        return explicit
    from inferbench.domain.routing_classification import (
        ATOM_ROUTING_SENSITIVITY,
        PROFILE_TO_ATOM_ID,
    )

    atom_id = str(extra.get("atom_id") or "").strip()
    if not atom_id:
        atom_id = PROFILE_TO_ATOM_ID.get(str(getattr(spec, "profile", "") or "").strip(), "")
    return ATOM_ROUTING_SENSITIVITY.get(atom_id, "stateless_load")


def _effective_sensitivity(spec: Any, extra: Mapping[str, Any], *, legacy: bool) -> str:
    if legacy:
        explicit = str(extra.get("routing_sensitivity") or "").strip().lower()
        return explicit if explicit in ROUTING_SENSITIVITIES else "stateless_load"
    return stage_routing_sensitivity(spec, extra)


def _spec_urls(spec: Any, planned: Sequence[Any]) -> tuple[str, ...]:
    raw = getattr(spec, "target_urls", ()) or ()
    urls = normalize_entry_urls([str(u) for u in raw if str(u).strip()])
    if urls:
        return urls
    for req in planned:
        wu = req.get("worker_url") if isinstance(req, Mapping) else getattr(req, "worker_url", "")
        if str(wu or "").strip():
            return normalize_entry_urls([str(wu)])
    return ()


def _apply_gate0(
    policy: DPRoutingPolicy,
    *,
    extra: Mapping[str, Any],
    spec: Any,
    planned: Sequence[Any],
    probe: RoutingProbePort,
    allow_gate0: bool,
) -> tuple[DPRoutingPolicy, str, list[str], dict[str, Any] | None]:
    source = str(extra.get("routing_resolution_source") or "").strip().lower() or "service_topology"
    warnings: list[str] = []
    gate0_info: dict[str, Any] | None = None
    if not allow_gate0 or source in ("user_override", "gate0_probe"):
        return policy, source, warnings, gate0_info
    if extra.get("routing_topology_auto") is False:
        return policy, source, warnings, gate0_info
    should_probe = (
        policy.dp_routing_owner == "client_routed" and policy.effective_dp_size > 1
    ) or bool(extra.get("gate0_probe", False))
    if not should_probe:
        return policy, source, warnings, gate0_info
    urls = _spec_urls(spec, planned)
    if not urls:
        return policy, source, warnings, gate0_info
    api_key = str(extra.get("api_key") or "").strip()
    timeout_sec = float(extra.get("gate0_probe_timeout_sec", 3.0) or 3.0)
    engine_hint = str(extra.get("serving_engine") or extra.get("inference_engine") or "").strip()
    try:
        result = probe.probe(
            urls[0],
            api_key=api_key,
            timeout_sec=timeout_sec,
            engine=engine_hint,
            wire_mode=policy.wire_mode,
        )
    except Exception as exc:  # defensive: probe failure never breaks load generation
        warnings.append(f"Gate-0 routing probe failed ({type(exc).__name__}); preserving Stage-A policy")
        return policy, source, warnings, {"error": type(exc).__name__}
    gate0_info = {
        "reachable": bool(result.reachable),
        "status_code": result.status_code,
        "detection_source": result.detection_source,
        "skipped_due_auth": bool(result.skipped_due_auth),
        "effective_dp_size": int(result.effective_dp_size),
        "attn_dp_size": int(result.attn_dp_size),
        "wire_mode_declared": bool(getattr(result, "wire_mode_declared", False)),
    }
    if result.skipped_due_auth:
        warnings.append(
            "Gate-0 management endpoint returned 401/403; preserving Stage-A static routing policy"
        )
        return policy, source, warnings, gate0_info
    if not result.reachable:
        warnings.append("Gate-0 routing probe unreachable; preserving Stage-A static routing policy")
        return policy, source, warnings, gate0_info
    warnings.extend(str(w) for w in result.warnings if str(w).strip())
    new_policy = policy
    new_source = "gate0_probe"
    live_dp = max(1, int(result.effective_dp_size or 1))
    live_attn = max(1, int(result.attn_dp_size or 1))
    if result.conflict or live_dp <= 1:
        if result.conflict or (policy.effective_dp_size != live_dp and policy.effective_dp_size > 1):
            warnings.append(
                f"topology drift: Stage-A effective_dp_size={policy.effective_dp_size} vs live={live_dp}; "
                "routing frozen safely"
            )
        new_policy = replace(
            policy,
            effective_dp_size=max(1, live_dp),
            attn_dp_size=live_attn,
            dp_routing_owner="none" if (live_dp <= 1 and not result.conflict) else "unknown",
            routing_mode="disabled",
            wire_mode="none",
        )
    elif live_dp != policy.effective_dp_size or live_attn != policy.attn_dp_size:
        warnings.append(
            f"topology drift: Stage-A effective_dp_size={policy.effective_dp_size} vs live={live_dp}; "
            "Gate-0 live value overrides this run only"
        )
        new_policy = replace(policy, effective_dp_size=live_dp, attn_dp_size=live_attn)
    # Only adopt a declared wire protocol when it is compatible with current routing.
    declared_wire = str(result.wire_mode or "").strip().lower()
    wire_declared = bool(getattr(result, "wire_mode_declared", False))
    if (
        new_policy.injects_dp_rank
        and wire_declared
        and declared_wire in ("json_body", "http_header")
        and source != "user_override"
        and new_policy.wire_mode != declared_wire
    ):
        new_policy = replace(new_policy, wire_mode=declared_wire)
    if new_policy.injects_dp_rank and not wire_declared and not bool(extra.get("gate0_wire_probe", False)):
        warnings.append(
            f"Gate-0 server did not declare routing_wire_protocol; preserving Stage-A wire_mode="
            f"{new_policy.wire_mode} (set gate0_wire_probe=true for an opt-in active wire probe)"
        )
    if bool(extra.get("gate0_wire_probe", False)) and new_policy.injects_dp_rank and not wire_declared:
        try:
            wire, wire_warnings = probe.probe_wire_mode(
                urls[0],
                model=str(getattr(spec, "model", "") or ""),
                api_key=api_key,
                timeout_sec=timeout_sec,
                preferred=new_policy.wire_mode,
            )
            warnings.extend(str(w) for w in wire_warnings if str(w).strip())
            if wire in ("json_body", "http_header"):
                new_policy = replace(new_policy, wire_mode=wire)
            elif wire == "none":
                warnings.append("Gate-0 wire probe found no accepted routing wire protocol; preserving Stage-A wire mode")
        except Exception as exc:
            warnings.append(f"Gate-0 wire probe failed ({type(exc).__name__}); preserving Stage-A wire mode")
    return new_policy, new_source, warnings, gate0_info


def _legacy_policy(
    spec: Any,
    planned: Sequence[Any],
    extra: Mapping[str, Any],
    *,
    probe: RoutingProbePort,
    allow_gate0: bool,
) -> tuple[DPRoutingPolicy, str, list[str], dict[str, Any] | None]:
    warnings: list[str] = []
    gate0_info: dict[str, Any] | None = None
    try:
        overrides, legacy_warnings = normalize_legacy_routing_inputs(extra)
        warnings.extend(legacy_warnings)
    except ValueError as exc:
        raise ValueError(f"Legacy routing configuration conflict: {exc}") from exc
    raw_mode = str(extra.get("dp_rank_mode") or "").strip().lower()
    if str(getattr(spec, "profile", "")) in ("env_probe", "cache_cleanup"):
        return DPRoutingPolicy(), "service_topology", warnings, None
    if "session_id_header" in extra:
        raw_sh = extra.get("session_id_header")
        session_header = "" if (raw_sh is None or raw_sh is False) else validate_session_id_header(raw_sh)
    else:
        session_header = validate_session_id_header(overrides.get("session_id_header", "X-Session-Id"))
    has_session_key = any(
        str((r.get("user_id") if isinstance(r, Mapping) else getattr(r, "user_id", "")) or "").strip()
        for r in planned
    )
    explicit_keys = any(
        k in extra and extra.get(k) not in (None, "")
        for k in (
            "dp_size",
            "dp_rank_mode",
            "is_gateway",
            "dp_rank_wire_mode",
            "routing_mode",
            "wire_mode",
            "dp_routing_owner",
            "session_id_header",
        )
    )
    if not has_session_key and not explicit_keys:
        return DPRoutingPolicy(session_id_header=session_header), "service_topology", warnings, None
    owner_override = str(overrides.get("dp_routing_owner") or "").strip().lower()
    explicit_disabled = (
        raw_mode in _LEGACY_OFF
        or (overrides.get("routing_mode") == "disabled" and overrides.get("wire_mode") == "none")
        or (overrides.get("routing_mode") == "disabled" and not owner_override)
    )
    if explicit_disabled:
        return (
            DPRoutingPolicy(
                dp_routing_owner=owner_override or "unknown",
                effective_dp_size=1,
                routing_mode="disabled",
                wire_mode="none",
                session_id_header=session_header,
                routing_fallback_mode="best_effort",
            ),
            "user_override",
            warnings,
            None,
        )
    if owner_override == "external_router" or raw_mode == "gateway" or bool(overrides.get("topology_auto", True)) and str(extra.get("is_gateway") or "").strip().lower() in ("1", "true", "yes", "on"):
        return (
            DPRoutingPolicy(
                dp_routing_owner="external_router",
                effective_dp_size=1,
                routing_mode="session_header_only",
                wire_mode="session_header",
                session_id_header=session_header,
                routing_fallback_mode="best_effort",
            ),
            "user_override",
            warnings,
            None,
        )
    wire_override = str(overrides.get("wire_mode") or "").strip().lower()
    if raw_mode in _LEGACY_VALID_WIRE:
        wire_override = raw_mode
    if wire_override == "header":
        wire_override = "http_header"
    if wire_override not in _LEGACY_VALID_WIRE:
        wire_override = ""
    explicit_dp = 0
    try:
        if overrides.get("effective_dp_size") not in (None, ""):
            explicit_dp = int(overrides["effective_dp_size"])
    except (TypeError, ValueError):
        explicit_dp = 0
    if explicit_dp > 1:
        policy = DPRoutingPolicy(
            dp_routing_owner="client_routed",
            effective_dp_size=explicit_dp,
            routing_mode="hash_modulo",
            wire_mode=wire_override or "json_body",
            url_routing_mode="single",
            session_id_header=session_header,
            routing_fallback_mode="best_effort",
        )
        return policy, "user_override", warnings, None
    if explicit_dp == 1:
        return DPRoutingPolicy(session_id_header=session_header), "user_override", warnings, None
    if not allow_gate0:
        return DPRoutingPolicy(session_id_header=session_header), "service_topology", warnings, None
    urls = _spec_urls(spec, planned)
    if not urls:
        return DPRoutingPolicy(session_id_header=session_header), "safe_default", warnings, None
    try:
        result = probe.probe(
            urls[0],
            api_key=str(extra.get("api_key") or "").strip(),
            timeout_sec=float(extra.get("request_timeout_sec", 3.0) or 3.0),
            engine=str(extra.get("serving_engine") or extra.get("inference_engine") or "").strip(),
            wire_mode=wire_override,
        )
    except Exception as exc:
        warnings.append(f"legacy DP probe failed ({type(exc).__name__}); using passive session-header mode")
        result = None
    if result is not None:
        gate0_info = {
            "reachable": bool(result.reachable),
            "status_code": result.status_code,
            "detection_source": result.detection_source,
            "effective_dp_size": int(result.effective_dp_size),
            "attn_dp_size": int(result.attn_dp_size),
        }
        warnings.extend(str(w) for w in result.warnings if str(w).strip())
    if result is not None and result.reachable and not result.skipped_due_auth:
        if result.conflict:
            warnings.append("topology dp conflict during Gate-0 probe; DP rank injection disabled")
            return (
                DPRoutingPolicy(
                    dp_routing_owner="unknown",
                    effective_dp_size=1,
                    routing_mode="disabled",
                    wire_mode="none",
                    session_id_header=session_header,
                    routing_fallback_mode="best_effort",
                ),
                "gate0_probe",
                warnings,
                gate0_info,
            )
        if int(result.effective_dp_size) > 1:
            return (
                DPRoutingPolicy(
                    dp_routing_owner="client_routed",
                    effective_dp_size=int(result.effective_dp_size),
                    routing_mode="hash_modulo",
                    wire_mode=wire_override or "json_body",
                    url_routing_mode="single",
                    session_id_header=session_header,
                    routing_fallback_mode="best_effort",
                ),
                "gate0_probe",
                warnings,
                gate0_info,
            )
        # Direct single-DP legacy endpoint: old client still forwarded the session header.
        return (
            DPRoutingPolicy(
                dp_routing_owner="none",
                effective_dp_size=1,
                routing_mode="disabled",
                wire_mode="session_header",
                session_id_header=session_header,
                routing_fallback_mode="best_effort",
            ),
            "gate0_probe",
            warnings,
            gate0_info,
        )
    # Probe unavailable or management-auth denied: legacy passive gateway behavior.
    return (
        DPRoutingPolicy(
            dp_routing_owner="external_router",
            effective_dp_size=1,
            routing_mode="session_header_only",
            wire_mode="session_header",
            session_id_header=session_header,
            routing_fallback_mode="best_effort",
        ),
        "safe_default",
        warnings,
        gate0_info,
    )


def prepare_runtime_executor(
    spec: Any,
    planned: Sequence[Any],
    *,
    shard_context: ShardRoutingContext | None = None,
    probe: RoutingProbePort | None = None,
    allow_gate0: bool = True,
) -> PreparedRouting:
    extra = dict(getattr(spec, "extra_params", {}) or {})
    probe_impl = probe if probe is not None else _default_probe()
    if shard_context is not None:
        policy = shard_context.policy
        routing_sensitivity = str(
            extra.get("routing_sensitivity") or ("stateless_load" if shard_context is not None else "stateless_load")
        ).strip().lower()
        if routing_sensitivity not in ROUTING_SENSITIVITIES:
            routing_sensitivity = "stateless_load"
        # Worker shards carry a pre-resolved policy; never probe again unless explicitly requested.
        source = str(extra.get("routing_resolution_source") or "gate0_probe")
        executor = RoutingExecutor(
            policy,
            shard_context=replace(shard_context, policy=policy),
            routing_sensitivity=routing_sensitivity,
            passthrough_session_header=bool(extra.get("routing_legacy", False)),
        )
        executor.validate_planned(planned)
        return PreparedRouting(
            executor=executor,
            policy=policy,
            routing_sensitivity=routing_sensitivity,
            resolution_source=source,
            warnings=list(extra.get("routing_warnings") or ()),
            legacy=not bool(extra.get("routing_policy")),
            shard_context=replace(shard_context, policy=policy),
            gate0_probe=None,
        )
    stage_policy = policy_from_stage_extra(extra)
    legacy = stage_policy is None
    if stage_policy is not None:
        routing_sensitivity = _effective_sensitivity(spec, extra, legacy=False)
        policy, source, warnings, gate0_info = _apply_gate0(
            stage_policy,
            extra=extra,
            spec=spec,
            planned=planned,
            probe=probe_impl,
            allow_gate0=allow_gate0,
        )
    else:
        routing_sensitivity = _effective_sensitivity(spec, extra, legacy=True)
        policy, source, warnings, gate0_info = _legacy_policy(
            spec, planned, extra, probe=probe_impl, allow_gate0=allow_gate0
        )
    urls = normalize_entry_urls(list(getattr(spec, "target_urls", ()) or ()))
    legacy_passthrough = (
        legacy
        and bool(str(policy.session_id_header or "").strip())
        and not (
            source == "user_override"
            and policy.routing_mode == "disabled"
            and policy.wire_mode == "none"
        )
    )
    executor = RoutingExecutor(
        policy,
        urls=urls if (len(urls) > 1 and not legacy) else None,
        routing_sensitivity=routing_sensitivity,
        passthrough_session_header=legacy_passthrough,
    )
    executor.validate_planned(planned)
    base_warnings = list(extra.get("routing_warnings") or ())
    return PreparedRouting(
        executor=executor,
        policy=policy,
        routing_sensitivity=routing_sensitivity,
        resolution_source=source,
        warnings=base_warnings + warnings,
        legacy=legacy,
        gate0_probe=gate0_info,
    )


def attach_routing_metadata(
    meta: dict[str, Any],
    prepared: PreparedRouting,
    *,
    shard_metas: Sequence[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Attach standardized top-level routing metrics plus the dp_rank_routing block."""
    out = dict(meta)
    policy = prepared.policy
    exec_snapshot = prepared.executor.stage_metrics()
    explicit_shards = shard_metas is not None
    shard_sources = tuple(shard_metas) if explicit_shards else (prepared.executor.shard_metrics(),)
    merged = merge_shard_metrics(shard_sources, effective_dp_size=policy.effective_dp_size)
    injected_total = sum(int(m.get("injected_count", 0) or 0) for m in shard_sources)
    routed_completed = int((merged.get("dp_skew") or {}).get("routed_completed", 0) or 0)
    merged["injected_count"] = injected_total
    merged["routed_completed"] = routed_completed
    merged["unrouted_completed"] = sum(int(m.get("unrouted_completed", 0) or 0) for m in shard_sources)
    if not explicit_shards:
        # Preserve descriptive policy fields historically exposed at top level by
        # the single-process snapshot; aggregated counters take precedence.
        merged = {**exec_snapshot, **merged}
    out.update(merged)
    out["routing_shards"] = [dict(m) for m in shard_sources]
    nested = prepared.executor.routing_metadata()
    nested.update(
        {
            "resolution_source": prepared.resolution_source,
            "warnings": list(prepared.warnings),
            "injected_count": int(out.get("injected_count", nested.get("injected_count", 0)) or 0),
            "fallback_count": int(out.get("dp_rank_fallback_count", nested.get("fallback_count", 0)) or 0),
            "dp_rank_fallback_count": int(out.get("dp_rank_fallback_count", 0) or 0),
            "url_route_fallback_count": int(out.get("url_route_fallback_count", 0) or 0),
            "routing_retry_overhead_ms": float(out.get("routing_retry_overhead_ms", 0.0) or 0.0),
            "dp_rank_distribution": dict(out.get("dp_rank_distribution") or {}),
            "tainted": bool(out.get("tainted", False)),
            "routing_degraded": bool(out.get("routing_degraded", False)),
            "effective_dp_size": int(policy.effective_dp_size),
        }
    )
    nested.update(
        {
            "dp_skew": dict(out.get("dp_skew") or {}),
            "routing_skew": dict(out.get("routing_skew") or {}),
            "shards_tainted": list(out.get("shards_tainted") or []),
            "shards_fallback_count": int(out.get("shards_fallback_count", 0) or 0),
            "aborted_shards": list(out.get("aborted_shards") or []),
            "taint_reasons": list(out.get("taint_reasons") or []),
            "routed_completed": int(out.get("routed_completed", 0) or 0),
            "unrouted_completed": int(out.get("unrouted_completed", 0) or 0),
        }
    )
    if bool(out.get("disabled_after_rejection", False)) or bool(out.get("dp_rank_fallback_count", 0)):
        nested["disabled_after_rejection"] = bool(out.get("disabled_after_rejection", nested.get("disabled_after_rejection", False)))
    out["dp_rank_routing"] = nested
    out["dp_rank_fallback_count"] = int(out.get("dp_rank_fallback_count", 0) or 0)
    out["url_route_fallback_count"] = int(out.get("url_route_fallback_count", 0) or 0)
    out["routing_retry_overhead_ms"] = round(float(out.get("routing_retry_overhead_ms", 0.0) or 0.0), 3)
    out["dp_rank_distribution"] = {
        str(k): int(v) for k, v in dict(out.get("dp_rank_distribution") or {}).items()
    }
    out["routing_sensitivity"] = prepared.routing_sensitivity
    out["routing_resolution_source"] = prepared.resolution_source
    out["routing_warnings"] = list(prepared.warnings)
    out["routing_degraded"] = bool(out.get("routing_degraded", False))
    out["tainted"] = bool(out.get("tainted", False))
    out["dp_routing_owner"] = policy.dp_routing_owner
    out["effective_dp_size"] = int(policy.effective_dp_size)
    gate0_info = prepared.gate0_probe or {}
    probe_attn = (
        gate0_info.get("attn_dp_size")
        if gate0_info.get("reachable") and not gate0_info.get("skipped_due_auth")
        else None
    )
    out["attn_dp_size"] = max(
        1,
        int(
            probe_attn
            if probe_attn is not None
            else getattr(policy, "attn_dp_size", 1) or 1
        ),
    )
    if prepared.gate0_probe is not None:
        out["gate0_probe"] = dict(prepared.gate0_probe)
    return out
