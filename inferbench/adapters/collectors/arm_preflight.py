"""Unified arm preflight adapter: online idle cooldown, multi-engine fingerprint, Gate-0, cache cleanup."""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any
from urllib.parse import urlparse

from inferbench.adapters.engines.sglang_rules import SGLangRuntimeDriver, merge_effective_params, normalize_server_info
from inferbench.adapters.engines.vllm_rules import (
    VLLMRuntimeDriver,
    merge_vllm_effective_params,
    normalize_vllm_server_info,
)
from inferbench.domain.routing_classification import ATOM_ROUTING_SENSITIVITY
from inferbench.domain.study import PreflightCheck, StudyArm, compute_projected_arm_fingerprint
from inferbench.domain.topology import parse_openai_models_payload

_NON_SGLANG_ENGINES = ("mindie", "mock", "openai", "trtllm")


def _sha256(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str).encode("utf-8")
    ).hexdigest()


def _validate_http_url(url: str) -> str:
    text = str(url or "").strip().rstrip("/")
    if not text:
        return ""
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Unsupported preflight endpoint scheme or host: {url!r}")
    return text


class OpenAICompatibleRuntimeDriver:
    """Lightweight fingerprint driver for MindIE / Mock / OpenAI-compatible engines."""

    def __init__(self, engine: str = "openai", *, timeout_sec: float = 5.0) -> None:
        self.engine = str(engine or "openai").lower()
        self.timeout_sec = float(timeout_sec)
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def probe_fingerprint(self, endpoint: str, *, topology_info: Mapping[str, Any] | None = None) -> dict[str, Any]:
        info: dict[str, Any] = {"_reachable": False, "_engine": self.engine}
        if isinstance(topology_info, Mapping):
            for k in ("pid", "started_at", "health_status"):
                if topology_info.get(k) is not None:
                    info[f"_{k}"] = topology_info.get(k)
            cli_args = topology_info.get("cli_params") or topology_info.get("parsed_args")
            if isinstance(cli_args, Mapping):
                info.update({str(k): v for k, v in cli_args.items() if not str(k).startswith("_")})
            if topology_info.get("model_id") or topology_info.get("model"):
                info.setdefault("model_id", str(topology_info.get("model_id") or topology_info.get("model")))
            if topology_info.get("health_status") == "healthy":
                info["_reachable"] = True
        clean = str(endpoint or "").strip().rstrip("/")
        if not clean:
            return info
        try:
            clean = _validate_http_url(clean)
            req = urllib.request.Request(f"{clean}/v1/models", method="GET")
            with self._opener.open(req, timeout=self.timeout_sec) as resp:  # noqa: S310
                raw = json.loads(resp.read(256_000).decode("utf-8", errors="replace"))
            valid, models = parse_openai_models_payload(raw)
            info["_reachable"] = bool(valid)
            if valid and models:
                info["model_id"] = str(models[0])
                info["model"] = str(models[0])
                info["_models"] = list(models)
        except Exception:
            info["_reachable"] = False
        return info

    def flush_and_verify_cache(self, endpoint: str) -> PreflightCheck:
        return PreflightCheck(
            "flush_cache",
            True,
            "CACHE_CLEANUP_UNSUPPORTED",
            f"engine {self.engine} does not expose a generic direct cache flush without CacheCleanupService",
        )


class ArmPreflight:
    def __init__(
        self,
        *,
        routing_probe: Any | None = None,
        runtime_drivers: Mapping[str, Any] | None = None,
        residual_by_node: Mapping[str, float] | Callable[[str], float | None] | None = None,
        command_runner: Callable[[list[str]], Any] | None = None,
        warmup_fn: Callable[[str, str, int], Any] | None = None,
        atom_routing_sensitivities: Mapping[str, str] | None = None,
        service_idle_checker: Callable[[str, Sequence[int], Mapping[str, Any] | None], Mapping[str, Any] | None] | None = None,
        service_topology_lookup: Callable[[str], Mapping[str, Any] | None] | None = None,
        cache_cleanup_service: Any | None = None,
    ) -> None:
        self.routing_probe = routing_probe
        self.runtime_drivers = dict(runtime_drivers or {})
        self.runtime_drivers.setdefault("sglang", SGLangRuntimeDriver())
        self.runtime_drivers.setdefault("vllm", VLLMRuntimeDriver())
        for eng in _NON_SGLANG_ENGINES:
            self.runtime_drivers.setdefault(eng, OpenAICompatibleRuntimeDriver(eng))
        self.residual_by_node = residual_by_node
        self.command_runner = command_runner
        self.warmup_fn = warmup_fn
        self.atom_routing_sensitivities = {**ATOM_ROUTING_SENSITIVITY, **dict(atom_routing_sensitivities or {})}
        self.service_idle_checker = service_idle_checker
        self.service_topology_lookup = service_topology_lookup
        self.cache_cleanup_service = cache_cleanup_service

    def _probe_residual_pct(self, node_id: str) -> float | None:
        if callable(self.residual_by_node):
            val = self.residual_by_node(node_id)
            return float(val) if val is not None else None
        if isinstance(self.residual_by_node, Mapping):
            value = self.residual_by_node.get(node_id)
            return float(value) if value is not None else None
        return None

    def check_online_idle(
        self,
        node_ids: Sequence[str],
        *,
        device_indices: Sequence[int] = (),
        hbm_limit_pct: float = 95.0,
        service_scopes_by_node: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> PreflightCheck:
        if not node_ids:
            return PreflightCheck("cooldown", False, "COOLDOWN_UNKNOWN", "at least one target node is required")
        if self.service_idle_checker is None:
            return self.check_cooldown(node_ids)
        violations: list[str] = []
        unknown: list[str] = []
        scopes = service_scopes_by_node or {}
        for node_id in node_ids:
            node_scope = scopes.get(str(node_id))
            try:
                snap = self.service_idle_checker(str(node_id), device_indices, node_scope)
            except TypeError as exc:
                accepts_three = False
                try:
                    params = list(inspect.signature(self.service_idle_checker).parameters.values())
                    accepts_three = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params) or len(params) >= 3
                except (TypeError, ValueError):
                    accepts_three = False
                if accepts_three:
                    raise exc
                snap = self.service_idle_checker(str(node_id), device_indices)  # type: ignore[call-arg]
            if not isinstance(snap, Mapping):
                unknown.append(str(node_id))
                continue
            if snap.get("stale"):
                unknown.append(f"{node_id}(stale)")
                continue
            if snap.get("lease_busy") or snap.get("reason") in ("lease_conflict", "node_draining"):
                violations.append(f"{node_id}({snap.get('reason') or 'lease_busy'})")
                continue
            engine_scope = str(snap.get("engine_scope") or "")
            if snap.get("idle") is False:
                reason = str(snap.get("reason") or "busy")
                if reason in ("node_missing", "node_offline", "stale"):
                    unknown.append(f"{node_id}({reason})")
                elif reason == "engine_busy":
                    running = int(snap.get("engine_running_requests") or 0)
                    queued = int(snap.get("engine_queue_depth") or 0)
                    detail = f"engine_busy,scope={engine_scope or 'node'},running={running},queue={queued}"
                    violations.append(f"{node_id}({detail})")
                else:
                    violations.append(f"{node_id}({reason})")
                continue
            running = int(snap.get("engine_running_requests") or 0)
            queued = int(snap.get("engine_queue_depth") or 0)
            hbm_pct = snap.get("hbm_peak_pct")
            if running > 0 or queued > 0:
                violations.append(
                    f"{node_id}(running={running},queue={queued},scope={engine_scope or 'node'})"
                )
            elif hbm_pct is not None and float(hbm_pct) >= hbm_limit_pct:
                violations.append(f"{node_id}(hbm={float(hbm_pct):.1f}%)")
        if violations:
            return PreflightCheck("cooldown", False, "COOLDOWN_SERVICE_BUSY", "online service busy: " + ", ".join(violations))
        if unknown:
            return PreflightCheck("cooldown", False, "COOLDOWN_UNKNOWN", "telemetry snapshot unavailable: " + ", ".join(unknown))
        return PreflightCheck("cooldown", True, "", f"online service idle on {', '.join(str(n) for n in node_ids)}")

    def check_cooldown(self, node_ids: Sequence[str], *, max_residual_vram_pct: float = 1.0) -> PreflightCheck:
        if not node_ids:
            return PreflightCheck("cooldown", False, "COOLDOWN_UNKNOWN", "at least one target node is required")
        violations: list[str] = []
        unknown: list[str] = []
        for node_id in node_ids:
            pct = self._probe_residual_pct(str(node_id))
            if pct is None or not math.isfinite(pct) or pct < 0 or pct > 100:
                unknown.append(str(node_id))
            elif pct >= max_residual_vram_pct:
                violations.append(f"{node_id}={pct:.2f}%")
        if violations:
            return PreflightCheck(
                "cooldown", False, "COOLDOWN_RESIDUAL_VRAM", "residual VRAM above threshold: " + ", ".join(violations)
            )
        if unknown:
            return PreflightCheck(
                "cooldown", False, "COOLDOWN_UNKNOWN", "residual VRAM unavailable: " + ", ".join(unknown)
            )
        return PreflightCheck("cooldown", True, "", f"all nodes below {max_residual_vram_pct}%")

    def _driver(self, engine: str) -> Any:
        key = str(engine or "sglang").lower()
        return self.runtime_drivers.get(key)

    def _resolve_topology(self, service_id: str) -> dict[str, Any]:
        if not service_id or self.service_topology_lookup is None:
            return {}
        try:
            data = self.service_topology_lookup(service_id)
            return dict(data) if isinstance(data, Mapping) else {}
        except Exception:
            return {}

    def _effective_engine(self, arm_engine: str, topo_info: Mapping[str, Any]) -> str:
        topo_eng = str(topo_info.get("engine") or "").strip().lower()
        if topo_eng and topo_eng != "unknown":
            return topo_eng
        return str(arm_engine or "sglang").strip().lower()

    def _probe_raw(self, endpoint: str, engine: str, topo_info: Mapping[str, Any]) -> dict[str, Any]:
        driver = self._driver(engine)
        if driver is None:
            return {"_reachable": False}
        try:
            raw = driver.probe_fingerprint(endpoint, topology_info=topo_info)
        except TypeError:
            raw = driver.probe_fingerprint(endpoint)
        return dict(raw) if isinstance(raw, Mapping) else {"_reachable": False}

    def assert_arm_fingerprint(
        self, endpoint: str, engine: str, expected: dict[str, Any], *, topo_info: Mapping[str, Any] | None = None
    ) -> PreflightCheck:
        driver = self._driver(engine)
        if driver is None:
            return PreflightCheck(
                "assert_arm", False, "PREFLIGHT_DRIVER_MISSING", "no runtime driver registered for fingerprint assert"
            )
        actual = self._probe_raw(endpoint, engine, topo_info or {})
        if actual.get("_reachable") is not True:
            return PreflightCheck(
                "assert_arm", False, "PREFLIGHT_PARAM_DRIFT", "engine endpoint unreachable for fingerprint assert"
            )
        eng_low = str(engine or "").lower()
        if eng_low == "vllm":
            expected_norm = normalize_vllm_server_info(merge_vllm_effective_params({}, expected or {}))
            actual_norm = normalize_vllm_server_info(actual)
        else:
            expected_norm = normalize_server_info(merge_effective_params({}, expected or {}))
            actual_norm = normalize_server_info(actual)
        is_sglang = eng_low == "sglang"
        mismatches: list[str] = []
        unobservable: list[str] = []
        for key, want in expected_norm.items():
            if key.startswith("_"):
                continue
            got = actual_norm.get(key)
            if got is None:
                if is_sglang:
                    mismatches.append(f"{key}: expected {want!r} got missing")
                else:
                    unobservable.append(key)
            elif got != want:
                mismatches.append(f"{key}: expected {want!r} got {got!r}")
        if is_sglang:
            for key, got in actual_norm.items():
                if not str(key).startswith("_") and key not in expected_norm:
                    mismatches.append(f"{key}: unexpected actual value {got!r}")
        if mismatches:
            return PreflightCheck("assert_arm", False, "PREFLIGHT_PARAM_DRIFT", "; ".join(mismatches))
        note = "fingerprint " + _sha256(actual_norm)
        if unobservable:
            note += f" (UNOBSERVABLE_BY_ENGINE: {', '.join(sorted(unobservable))})"
        return PreflightCheck("assert_arm", True, "", note)

    def flush_and_verify_cache(self, endpoint: str, engine: str, *, service_id: str = "", load_mode: str = "remote") -> PreflightCheck:
        if self.cache_cleanup_service is not None and service_id:
            try:
                from inferbench.domain.cache_cleanup import (
                    CacheCleanupPolicy,
                    CacheCleanupStatus,
                    ColdVerificationStatus,
                )

                summary = self.cache_cleanup_service.flush_for_service(
                    service_id,
                    target_urls=[endpoint] if endpoint else (),
                    engine_hint=engine,
                    load_mode=load_mode,
                    policy=CacheCleanupPolicy(),
                    check_lease=False,
                )
                status = getattr(summary, "status", None) or getattr(summary, "overall_status", None)
                flush_status = getattr(summary, "flush_status", None) or status
                cold_status = getattr(summary, "cold_verification_status", None)
                v_reason = str(getattr(summary, "verification_reason", "") or "")
                v_detail = str(getattr(summary, "verification_detail", "") or "")
                if status == CacheCleanupStatus.UNSUPPORTED:
                    return PreflightCheck(
                        "flush_cache", True, "CACHE_CLEANUP_UNSUPPORTED",
                        f"online cache flush unsupported for engine={engine}; prefix cache residue possible",
                    )
                if cold_status == ColdVerificationStatus.FAILED:
                    return PreflightCheck(
                        "flush_cache", False, "CACHE_NOT_FLUSHED",
                        v_detail or f"cache flush left residual KV/HiCache tokens ({v_reason or 'FAILED'})",
                    )
                if status in (CacheCleanupStatus.OK, CacheCleanupStatus.SKIPPED):
                    if cold_status == ColdVerificationStatus.UNVERIFIABLE:
                        flush_val = getattr(flush_status, "value", flush_status)
                        return PreflightCheck(
                            "flush_cache", True, "CACHE_COLD_UNVERIFIABLE",
                            f"cache flush={flush_val} but cold state unverifiable ({v_reason or 'UNVERIFIABLE'})",
                        )
                    reason_note = f" cold_verification=verified ({v_reason})" if cold_status == ColdVerificationStatus.VERIFIED else ""
                    return PreflightCheck("flush_cache", True, "", f"cache cleanup status={status.value}{reason_note}")
                return PreflightCheck(
                    "flush_cache", True, "CACHE_NOT_FLUSHED",
                    f"cache cleanup returned {getattr(status, 'value', status)} ({v_reason or 'FLUSH_FAILED'}); continuing with warning",
                )
            except Exception as exc:
                return PreflightCheck("flush_cache", True, "CACHE_CLEANUP_UNSUPPORTED", f"cache cleanup skipped: {exc}")
        driver = self._driver(engine)
        if driver is None:
            return PreflightCheck("flush_cache", False, "CACHE_NOT_FLUSHED", "no runtime driver registered")
        return driver.flush_and_verify_cache(endpoint)

    def probe_arm_readonly(
        self,
        arm: StudyArm | Mapping[str, Any],
        *,
        endpoint: str = "",
        node_ids: Sequence[str] = (),
        service_meta: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Side-effect-free probe returning observed fingerprint, diff, and unobservable keys."""
        service_id = arm.service_id if isinstance(arm, StudyArm) else str(arm.get("service_id") or "")
        topo_info = dict(service_meta or {}) or self._resolve_topology(service_id)
        arm_engine = arm.engine if isinstance(arm, StudyArm) else str(arm.get("engine", "sglang"))
        engine = self._effective_engine(arm_engine, topo_info)
        cli = arm.cli_params if isinstance(arm, StudyArm) else dict(arm.get("cli_params") or {})
        eff = arm.effective_server_info if isinstance(arm, StudyArm) else dict(arm.get("effective_server_info") or {})
        if engine == "vllm":
            expected = merge_vllm_effective_params(cli, eff)
            expected_norm = normalize_vllm_server_info(expected)
            actual = self._probe_raw(endpoint, engine, topo_info)
            reachable = actual.get("_reachable") is True
            actual_norm = normalize_vllm_server_info(actual) if reachable else {}
        else:
            expected = merge_effective_params(cli, eff)
            expected_norm = normalize_server_info(expected)
            actual = self._probe_raw(endpoint, engine, topo_info)
            reachable = actual.get("_reachable") is True
            actual_norm = normalize_server_info(actual) if reachable else {}
        param_diff: dict[str, dict[str, Any]] = {}
        unobservable: list[str] = []
        if reachable:
            for key, want in expected_norm.items():
                if key.startswith("_"):
                    continue
                got = actual_norm.get(key)
                if got is None:
                    unobservable.append(key)
                    if engine == "sglang":
                        param_diff[key] = {"expected": want, "actual": None}
                elif got != want:
                    param_diff[key] = {"expected": want, "actual": got}
        model_id = str(actual_norm.get("model_id") or topo_info.get("model_id") or cli.get("model") or "")
        obs_fp = compute_projected_arm_fingerprint(actual_norm, arm, model_id=model_id, engine=engine) if reachable else ""
        exp_fp = compute_projected_arm_fingerprint(expected_norm, arm, model_id=model_id, engine=engine)
        checks: list[PreflightCheck] = []
        if service_id and self.service_idle_checker is not None:
            dev_idx = list(topo_info.get("device_indices") or ())
            checks.append(
                self.check_online_idle(
                    node_ids,
                    device_indices=dev_idx,
                    service_scopes_by_node=topo_info.get("member_engine_scopes") or {},
                )
            )
        checks.append(
            PreflightCheck(
                "reachability",
                reachable,
                "" if reachable else "NODE_UNAVAILABLE",
                f"endpoint={endpoint or 'none'} engine={engine} model={model_id or 'unknown'}",
            )
        )
        if reachable:
            checks.append(
                PreflightCheck(
                    "assert_arm",
                    len(param_diff) == 0,
                    "" if not param_diff else "PREFLIGHT_PARAM_DRIFT",
                    "parameters match" if not param_diff else f"drift keys: {', '.join(sorted(param_diff))}",
                )
            )
        passed = reachable and not param_diff and all(c.passed for c in checks if c.name != "cooldown" or service_id)
        return {
            "passed": passed,
            "reachable": reachable,
            "checks": [c.to_dict() for c in checks],
            "observed_server_info": {k: v for k, v in actual_norm.items() if not str(k).startswith("_")},
            "observed_fingerprint_hash": obs_fp,
            "expected_fingerprint_hash": exp_fp,
            "param_diff": param_diff,
            "unobservable_keys": sorted(unobservable),
        }

    def requires_gate0(self, arm: StudyArm | Mapping[str, Any], *, atoms: Sequence[str] | None = None) -> bool:
        if isinstance(arm, StudyArm):
            policy = arm.routing_policy
            owner = policy.dp_routing_owner if policy else "unknown"
            sensitivity = arm.routing_sensitivity_override or ""
            selected_atoms = list(atoms if atoms is not None else arm.lightweight_atoms)
        else:
            policy = arm.get("routing_policy") or {}
            owner = policy.get("dp_routing_owner", "unknown")
            sensitivity = str(arm.get("routing_sensitivity_override") or "")
            selected_atoms = list(atoms if atoms is not None else arm.get("lightweight_atoms") or [])
        if owner != "client_routed":
            return False
        if sensitivity == "session_affinity_required":
            return True
        return any(self.atom_routing_sensitivities.get(a) == "session_affinity_required" for a in selected_atoms)

    def run_preflight(
        self,
        arm: StudyArm | Mapping[str, Any],
        *,
        node_ids: Sequence[str] = (),
        endpoint: str = "",
        dry_run: bool = False,
        atoms: Sequence[str] | None = None,
    ) -> list[PreflightCheck]:
        if dry_run:
            return [PreflightCheck("dry_run", True, "", "dry-run preflight has no side effects")]
        service_id = arm.service_id if isinstance(arm, StudyArm) else str(arm.get("service_id") or "")
        topo_info = self._resolve_topology(service_id)
        arm_engine = arm.engine if isinstance(arm, StudyArm) else str(arm.get("engine", "sglang"))
        engine = self._effective_engine(arm_engine, topo_info)
        arm_cli = arm.cli_params if isinstance(arm, StudyArm) else dict(arm.get("cli_params") or {})
        arm_eff = arm.effective_server_info if isinstance(arm, StudyArm) else dict(arm.get("effective_server_info") or {})
        expected = (
            merge_vllm_effective_params(arm_cli, arm_eff)
            if engine == "vllm"
            else merge_effective_params(arm_cli, arm_eff)
        )
        checks: list[PreflightCheck] = []
        if service_id and self.service_idle_checker is not None:
            cooldown = self.check_online_idle(
                node_ids,
                device_indices=list(topo_info.get("device_indices") or ()),
                service_scopes_by_node=topo_info.get("member_engine_scopes") or {},
            )
        else:
            cooldown = self.check_cooldown(node_ids)
        checks.append(cooldown)
        if not cooldown.passed:
            return checks
        checks.append(self.assert_arm_fingerprint(endpoint, engine, expected, topo_info=topo_info))
        if not checks[-1].passed:
            return checks
        if self.requires_gate0(arm, atoms=atoms):
            if self.routing_probe is None:
                checks.append(
                    PreflightCheck(
                        "gate0",
                        False,
                        "GATE0_PROTOCOL_MISMATCH",
                        "RoutingProbePort is required for client_routed session affinity",
                    )
                )
                return checks
            probe = self.routing_probe
            try:
                result = probe.probe(endpoint, engine=engine, verify_cross_rank_isolation=True)
            except TypeError:
                result = probe.probe(endpoint, engine=engine)
            data = result.to_dict() if hasattr(result, "to_dict") else dict(result or {})
            owner = str(data.get("dp_routing_owner") or "unknown")
            good = (
                data.get("reachable") is True
                and not bool(data.get("conflict"))
                and data.get("cross_rank_isolation_ok") is True
                and owner == "client_routed"
            )
            checks.append(
                PreflightCheck(
                    "gate0",
                    good,
                    "" if good else "GATE0_PROTOCOL_MISMATCH",
                    f"owner={owner} effective_dp_size={data.get('effective_dp_size')}",
                )
            )
            if not good:
                return checks
        flush = self.flush_and_verify_cache(endpoint, engine, service_id=service_id)
        checks.append(flush)
        if not flush.passed:
            return checks
        if self.warmup_fn is not None:
            try:
                warm = self.warmup_fn(endpoint, engine, int(atoms is not None))
                if isinstance(warm, PreflightCheck):
                    checks.append(warm)
                else:
                    checks.append(PreflightCheck("warmup", False, "WARMUP_FAILED", "warmup returned invalid result"))
            except Exception as exc:
                checks.append(PreflightCheck("warmup", False, "WARMUP_FAILED", str(exc)))
        else:
            checks.append(PreflightCheck("warmup", True, "", "warmup delegated to executor"))
        return checks


__all__ = ["ArmPreflight", "OpenAICompatibleRuntimeDriver", "compute_projected_arm_fingerprint"]
