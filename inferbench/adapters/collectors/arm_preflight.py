"""Unified arm preflight adapter: cooldown, fingerprint, Gate-0, flush cache."""

from __future__ import annotations

import hashlib
import json
import math
import shutil
import subprocess
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from inferbench.adapters.engines.sglang_rules import SGLangRuntimeDriver, merge_effective_params, normalize_server_info
from inferbench.domain.routing_classification import ATOM_ROUTING_SENSITIVITY
from inferbench.domain.study import PreflightCheck, StudyArm


def _sha256(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    ).hexdigest()


class ArmPreflight:
    def __init__(
        self,
        *,
        routing_probe: Any | None = None,
        runtime_drivers: Mapping[str, Any] | None = None,
        residual_by_node: Mapping[str, float] | Callable[[str], float] | None = None,
        command_runner: Callable[[list[str]], Any] | None = None,
        warmup_fn: Callable[[str, str, int], Any] | None = None,
        atom_routing_sensitivities: Mapping[str, str] | None = None,
    ) -> None:
        self.routing_probe = routing_probe
        self.runtime_drivers = dict(runtime_drivers or {})
        self.runtime_drivers.setdefault("sglang", SGLangRuntimeDriver())
        self.residual_by_node = residual_by_node
        self.command_runner = command_runner
        self.warmup_fn = warmup_fn
        self.atom_routing_sensitivities = {**ATOM_ROUTING_SENSITIVITY, **dict(atom_routing_sensitivities or {})}

    def _probe_residual_pct(self, node_id: str) -> float | None:
        if callable(self.residual_by_node):
            return float(self.residual_by_node(node_id))
        if isinstance(self.residual_by_node, Mapping):
            value = self.residual_by_node.get(node_id)
            return float(value) if value is not None else None
        if shutil.which("nvidia-smi"):
            cmd = ["nvidia-smi", "--query-gpu=memory.used,memory.total", "--format=csv,noheader,nounits"]
            try:
                out = (
                    subprocess.run(cmd, capture_output=True, text=True, timeout=5, check=False)
                    .stdout.strip()
                    .splitlines()
                )
                ratios = [
                    float(line.split(",")[0]) / max(float(line.split(",")[1]), 1.0) * 100.0
                    for line in out
                    if "," in line
                ]
                return max(ratios) if ratios else None
            except Exception:
                return None
        return None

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
        return self.runtime_drivers.get(str(engine or "sglang").lower())

    def assert_arm_fingerprint(self, endpoint: str, engine: str, expected: dict[str, Any]) -> PreflightCheck:
        driver = self._driver(engine)
        if driver is None:
            return PreflightCheck(
                "assert_arm", False, "PREFLIGHT_DRIVER_MISSING", "no runtime driver registered for fingerprint assert"
            )
        actual = driver.probe_fingerprint(endpoint)
        if not isinstance(actual, Mapping) or actual.get("_reachable") is not True:
            return PreflightCheck(
                "assert_arm", False, "PREFLIGHT_PARAM_DRIFT", "engine endpoint unreachable for fingerprint assert"
            )
        expected_norm = normalize_server_info(merge_effective_params({}, expected or {}))
        actual_norm = normalize_server_info(actual)
        mismatches: list[str] = []
        for key, want in expected_norm.items():
            if key.startswith("_"):
                continue
            got = actual_norm.get(key)
            if got is None:
                mismatches.append(f"{key}: expected {want!r} got missing")
            elif got != want:
                mismatches.append(f"{key}: expected {want!r} got {got!r}")
        for key, got in actual_norm.items():
            if not str(key).startswith("_") and key not in expected_norm:
                mismatches.append(f"{key}: unexpected actual value {got!r}")
        if mismatches:
            return PreflightCheck("assert_arm", False, "PREFLIGHT_PARAM_DRIFT", "; ".join(mismatches))
        return PreflightCheck("assert_arm", True, "", "fingerprint " + _sha256(actual_norm))

    def flush_and_verify_cache(self, endpoint: str, engine: str) -> PreflightCheck:
        driver = self._driver(engine)
        if driver is None:
            return PreflightCheck("flush_cache", False, "CACHE_NOT_FLUSHED", "no runtime driver registered")
        return driver.flush_and_verify_cache(endpoint)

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
        engine = arm.engine if isinstance(arm, StudyArm) else str(arm.get("engine", "sglang"))
        expected = merge_effective_params(
            arm.cli_params if isinstance(arm, StudyArm) else dict(arm.get("cli_params") or {}),
            arm.effective_server_info if isinstance(arm, StudyArm) else dict(arm.get("effective_server_info") or {}),
        )
        checks: list[PreflightCheck] = []
        cooldown = self.check_cooldown(node_ids)
        checks.append(cooldown)
        if not cooldown.passed:
            return checks
        checks.append(self.assert_arm_fingerprint(endpoint, engine, expected))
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
            result = None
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
        flush = self.flush_and_verify_cache(endpoint, engine)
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
