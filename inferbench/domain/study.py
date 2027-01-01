"""Pure domain model for native multi-arm A/B/N studies (stdlib only, zero I/O)."""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from datetime import datetime, timezone
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Mapping

from inferbench.domain.execution_policy import ExecutionPolicy
from inferbench.domain.models import LoadGenEngine, LoadMode
from inferbench.domain.policies import GuardrailPolicy
from inferbench.domain.routing_policy import DPRoutingPolicy
from inferbench.domain.scoring_policy import ScoringPolicy
from inferbench.domain.study_suite_overrides import (
    canonicalize_atom_overrides,
    freeze_json_value,
    thaw_json_value,
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
def new_study_id(prefix: str = "STU") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12].upper()}"
class StudyTopologyMode(StrEnum):
    TWO_ARM_AB = "two_arm_ab"
    MULTI_ARM_MATRIX = "multi_arm_matrix"
    OFAT_ORTHOGONAL = "ofat_orthogonal"
    MULTI_TRACK_TOURNAMENT = "multi_track_tournament"
class StudyStatus(StrEnum):
    DRAFT = "DRAFT"
    PREFLIGHT = "PREFLIGHT"
    RUNNING = "RUNNING"
    WAITING_GATE = "WAITING_GATE"
    ANALYZING = "ANALYZING"
    COMPLETED = "COMPLETED"
    PROMOTED = "PROMOTED"
    ROLLED_BACK = "ROLLED_BACK"
    FAILED = "FAILED"
    ABORTED = "ABORTED"
    ARCHIVED = "ARCHIVED"
class PendingGateKind(StrEnum):
    NONE = "none"
    ARM_SWITCH = "arm_switch"
    WAVE_APPROVAL = "wave_approval"
    TRACK_WINNER = "track_winner"
    WAIVER_REQUIRED = "waiver_required"
    S4_FALLBACK = "s4_fallback"
class TrackStatus(StrEnum):
    DRAFT = "DRAFT"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"
class WaveStatus(StrEnum):
    DRAFT = "DRAFT"
    PROPOSED = "PROPOSED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    SKIPPED = "SKIPPED"
    FAILED = "FAILED"
    ABORTED = "ABORTED"
class ArmStatus(StrEnum):
    PENDING = "PENDING"
    SWITCHING = "SWITCHING"
    PREFLIGHT = "PREFLIGHT"
    BLOCKED = "BLOCKED"
    EXECUTING = "EXECUTING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    ABORTED = "ABORTED"
class ArmRole(StrEnum):
    CONTROL = "control"
    CHALLENGER = "challenger"
    QUALITY_ANCHOR = "quality_anchor"
    FINALIST = "finalist"
class ArmSwitchMode(StrEnum):
    MANUAL_GATE = "manual_gate"
    MANAGED_K8S = "managed_k8s"
    MANAGED_SSH = "managed_ssh"
class HardwareAlignmentMode(StrEnum):
    SAME_HOST_SERIAL = "same_host_serial"
    PARALLEL_EXPLORE_SERIAL_FINALS = "parallel_explore_serial_finals"
    MATCHED_NODE_PARALLEL = "matched_node_parallel"
class ArmVerdict(StrEnum):
    PENDING = "PENDING"
    PASS_GREEN = "PASS_GREEN"
    PASS_YELLOW = "PASS_YELLOW"
    DISQUALIFIED = "DISQUALIFIED"
    INCOMPARABLE = "INCOMPARABLE"
class StudyFinalVerdict(StrEnum):
    PENDING = "PENDING"
    SINGLE_WINNER = "SINGLE_WINNER"
    DUAL_POOL_COMPLEMENTARY = "DUAL_POOL_COMPLEMENTARY"
    INCONCLUSIVE = "INCONCLUSIVE"
class PublicationStatus(StrEnum):
    UNSEALED = "UNSEALED"
    SEALED = "SEALED"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"
class S4VerificationStatus(StrEnum):
    NOT_REQUIRED = "NOT_REQUIRED"
    PENDING = "PENDING"
    PASSED = "PASSED"
    FAILED = "FAILED"
class WaiverCode(StrEnum):
    COMPARABILITY_SUITE_MISMATCH = "COMPARABILITY_SUITE_MISMATCH"
    COMPARABILITY_ENV_MISMATCH = "COMPARABILITY_ENV_MISMATCH"
    GENERIC_SCOPE_OVERRIDE = "GENERIC_SCOPE_OVERRIDE"
    FINALS_WINDOW_EXPIRED = "FINALS_WINDOW_EXPIRED"
STUDY_TRANSITIONS: dict[StudyStatus, frozenset[StudyStatus]] = {
    StudyStatus.DRAFT: frozenset({StudyStatus.PREFLIGHT, StudyStatus.RUNNING, StudyStatus.ANALYZING, StudyStatus.ABORTED, StudyStatus.ARCHIVED}),
    StudyStatus.PREFLIGHT: frozenset({StudyStatus.RUNNING, StudyStatus.WAITING_GATE, StudyStatus.FAILED, StudyStatus.ABORTED}),
    StudyStatus.RUNNING: frozenset({StudyStatus.WAITING_GATE, StudyStatus.ANALYZING, StudyStatus.FAILED, StudyStatus.ABORTED}),
    StudyStatus.WAITING_GATE: frozenset({StudyStatus.PREFLIGHT, StudyStatus.RUNNING, StudyStatus.ANALYZING, StudyStatus.FAILED, StudyStatus.ABORTED}),
    StudyStatus.ANALYZING: frozenset({StudyStatus.COMPLETED, StudyStatus.WAITING_GATE, StudyStatus.FAILED, StudyStatus.ABORTED}),
    StudyStatus.COMPLETED: frozenset({StudyStatus.RUNNING, StudyStatus.PROMOTED, StudyStatus.WAITING_GATE, StudyStatus.ARCHIVED}),
    StudyStatus.PROMOTED: frozenset({StudyStatus.ROLLED_BACK, StudyStatus.ARCHIVED}),
    StudyStatus.FAILED: frozenset({StudyStatus.ARCHIVED}),
    StudyStatus.ABORTED: frozenset({StudyStatus.ARCHIVED}),
    StudyStatus.ROLLED_BACK: frozenset({StudyStatus.ARCHIVED}),
    StudyStatus.ARCHIVED: frozenset(),
}
ARM_TRANSITIONS: dict[ArmStatus, frozenset[ArmStatus]] = {
    ArmStatus.PENDING: frozenset({ArmStatus.SWITCHING, ArmStatus.PREFLIGHT, ArmStatus.COMPLETED, ArmStatus.SKIPPED, ArmStatus.ABORTED}),
    ArmStatus.SWITCHING: frozenset({ArmStatus.PREFLIGHT, ArmStatus.ABORTED, ArmStatus.SKIPPED}),
    ArmStatus.PREFLIGHT: frozenset({ArmStatus.PENDING, ArmStatus.EXECUTING, ArmStatus.BLOCKED, ArmStatus.ABORTED}),
    ArmStatus.BLOCKED: frozenset({ArmStatus.SWITCHING, ArmStatus.PREFLIGHT, ArmStatus.SKIPPED, ArmStatus.ABORTED}),
    ArmStatus.EXECUTING: frozenset({ArmStatus.PENDING, ArmStatus.COMPLETED, ArmStatus.FAILED, ArmStatus.ABORTED}),
    ArmStatus.FAILED: frozenset({ArmStatus.SWITCHING, ArmStatus.PREFLIGHT, ArmStatus.SKIPPED, ArmStatus.ABORTED}),
    ArmStatus.COMPLETED: frozenset(),
    ArmStatus.SKIPPED: frozenset(),
    ArmStatus.ABORTED: frozenset(),
}
TRACK_TRANSITIONS: dict[TrackStatus, frozenset[TrackStatus]] = {
    TrackStatus.DRAFT: frozenset({TrackStatus.RUNNING, TrackStatus.COMPLETED, TrackStatus.SKIPPED, TrackStatus.FAILED, TrackStatus.ABORTED}),
    TrackStatus.RUNNING: frozenset({TrackStatus.COMPLETED, TrackStatus.SKIPPED, TrackStatus.FAILED, TrackStatus.ABORTED}),
    TrackStatus.COMPLETED: frozenset(),
    TrackStatus.SKIPPED: frozenset(),
    TrackStatus.FAILED: frozenset(),
    TrackStatus.ABORTED: frozenset(),
}
WAVE_TRANSITIONS: dict[WaveStatus, frozenset[WaveStatus]] = {
    WaveStatus.DRAFT: frozenset({WaveStatus.PROPOSED, WaveStatus.RUNNING, WaveStatus.SKIPPED, WaveStatus.ABORTED}),
    WaveStatus.PROPOSED: frozenset({WaveStatus.RUNNING, WaveStatus.SKIPPED, WaveStatus.ABORTED}),
    WaveStatus.RUNNING: frozenset({WaveStatus.COMPLETED, WaveStatus.FAILED, WaveStatus.SKIPPED, WaveStatus.ABORTED}),
    WaveStatus.COMPLETED: frozenset(),
    WaveStatus.SKIPPED: frozenset(),
    WaveStatus.FAILED: frozenset(),
    WaveStatus.ABORTED: frozenset(),
}
def can_study_transition(old: StudyStatus, new: StudyStatus) -> bool:
    return new in STUDY_TRANSITIONS.get(old, frozenset())
def assert_study_transition(old: StudyStatus, new: StudyStatus) -> None:
    if old != new and not can_study_transition(old, new):
        raise ValueError(f"Illegal study status transition: {old.value} -> {new.value}")
def can_arm_transition(old: ArmStatus, new: ArmStatus) -> bool:
    return new in ARM_TRANSITIONS.get(old, frozenset())
def assert_arm_transition(old: ArmStatus, new: ArmStatus) -> None:
    if old != new and not can_arm_transition(old, new):
        raise ValueError(f"Illegal arm status transition: {old.value} -> {new.value}")
def can_track_transition(old: TrackStatus, new: TrackStatus) -> bool:
    return new in TRACK_TRANSITIONS.get(old, frozenset())
def assert_track_transition(old: TrackStatus, new: TrackStatus) -> None:
    if old != new and not can_track_transition(old, new):
        raise ValueError(f"Illegal track status transition: {old.value} -> {new.value}")
def can_wave_transition(old: WaveStatus, new: WaveStatus) -> bool:
    return new in WAVE_TRANSITIONS.get(old, frozenset())
def assert_wave_transition(old: WaveStatus, new: WaveStatus) -> None:
    if old != new and not can_wave_transition(old, new):
        raise ValueError(f"Illegal wave status transition: {old.value} -> {new.value}")
@dataclass(frozen=True)
class StudySuiteSpec:
    atoms: list[str] = field(default_factory=list)
    ignore_eos_perf: bool = True
    max_tokens_by_atom: dict[str, int] = field(default_factory=dict)
    rounds_by_atom: dict[str, int] = field(default_factory=dict)
    replicates: int = 1
    warmup_requests: int = 8
    prompt_seed: int = 20261222
    telemetry_t1_enabled: bool = True
    telemetry_interval_sec: int = 5
    steady_state_window_mode: str = "off"
    steady_state_trim_pct: float = 0.0
    open_loop_unbounded: bool = False
    input_range_ratio: float = 0.0
    output_range_ratio: float = 0.0
    prompt_length_calibration: str = "off"
    context_growth_mode: str = "fixed_budget"
    scoring_metric_basis: str = "full_span"
    recipe_id: str = ""
    atom_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    intensity: str = "standard"
    engine: str = "auto"
    load_mode: str = "remote"
    execution_policy: dict[str, Any] = field(default_factory=dict)
    def __post_init__(self) -> None:
        if self.replicates < 1:
            raise ValueError("replicates must be >= 1")
        if self.warmup_requests < 0:
            raise ValueError("warmup_requests must be >= 0")
        from inferbench.domain.steady_state import validate_steady_state_config

        v_mode, v_trim = validate_steady_state_config(
            self.steady_state_window_mode if self.steady_state_window_mode is not None else "off",
            self.steady_state_trim_pct if self.steady_state_trim_pct is not None else 0.0,
        )
        ss_mode = v_mode or "off"
        trim_val = 0.0 if v_trim is None else v_trim
        for fname, raw_r in (("input_range_ratio", self.input_range_ratio), ("output_range_ratio", self.output_range_ratio)):
            if isinstance(raw_r, bool):
                raise ValueError(f"{fname} must be a finite float in [0.0, 0.95]")
            try:
                r_val = float(0.0 if raw_r is None else raw_r)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"{fname} must be a finite float in [0.0, 0.95], got {raw_r!r}") from exc
            if not math.isfinite(r_val) or not (0.0 <= r_val <= 0.95):
                raise ValueError(f"{fname} must be in [0.0, 0.95], got {raw_r!r}")
            object.__setattr__(self, fname, round(r_val, 4))
        cal_mode = str(self.prompt_length_calibration or "off").strip().lower()
        if cal_mode not in ("off", "auto"):
            raise ValueError(f"prompt_length_calibration must be 'off' or 'auto', got {self.prompt_length_calibration!r}")
        growth_mode = str(self.context_growth_mode or "fixed_budget").strip().lower()
        if growth_mode not in ("fixed_budget", "snowball"):
            raise ValueError(
                f"context_growth_mode must be 'fixed_budget' or 'snowball', got {self.context_growth_mode!r}"
            )
        metric_basis = str(self.scoring_metric_basis or "full_span").strip().lower()
        if metric_basis not in ("full_span", "steady_state"):
            raise ValueError(
                f"scoring_metric_basis must be 'full_span' or 'steady_state', got {self.scoring_metric_basis!r}"
            )
        recipe_val = str(self.recipe_id or "").strip()
        intensity_val = str(self.intensity or "standard").strip().lower()
        if intensity_val not in ("single_stream", "quick", "standard", "heavy"):
            raise ValueError(f"intensity must be one of single_stream/quick/standard/heavy, got {self.intensity!r}")
        engine_val = str(self.engine or "auto").strip().lower()
        if engine_val != "auto":
            LoadGenEngine(engine_val)
        load_mode_val = LoadMode(str(self.load_mode or "remote").strip().lower()).value
        clean_overrides = canonicalize_atom_overrides(self.atom_overrides)
        raw_ep = dict(self.execution_policy or {}) if isinstance(self.execution_policy, Mapping) else None
        if self.execution_policy and raw_ep is None:
            raise ValueError("execution_policy must be a mapping")
        clean_ep: dict[str, Any] = {}
        if raw_ep:
            validated_ep = ExecutionPolicy.from_mapping(raw_ep, strict=True).to_dict()
            for key in sorted(raw_ep):
                if key == "retracted_abort_delta" and "retracted_delta_abort_max" in validated_ep:
                    clean_ep["retracted_delta_abort_max"] = validated_ep["retracted_delta_abort_max"]
                elif key == "cache_cleanup_enabled" and "cache_cleanup_mode" in validated_ep:
                    clean_ep["cache_cleanup_mode"] = validated_ep["cache_cleanup_mode"]
                elif key in validated_ep:
                    clean_ep[key] = validated_ep[key]
        object.__setattr__(self, "atoms", tuple(self.atoms))
        object.__setattr__(self, "max_tokens_by_atom", MappingProxyType(dict(self.max_tokens_by_atom)))
        object.__setattr__(self, "rounds_by_atom", MappingProxyType(dict(self.rounds_by_atom)))
        object.__setattr__(self, "steady_state_window_mode", ss_mode)
        object.__setattr__(self, "steady_state_trim_pct", trim_val)
        object.__setattr__(self, "open_loop_unbounded", bool(self.open_loop_unbounded))
        object.__setattr__(self, "prompt_length_calibration", cal_mode)
        object.__setattr__(self, "context_growth_mode", growth_mode)
        object.__setattr__(self, "scoring_metric_basis", metric_basis)
        object.__setattr__(self, "recipe_id", recipe_val)
        object.__setattr__(self, "atom_overrides", freeze_json_value(clean_overrides))
        object.__setattr__(self, "intensity", intensity_val)
        object.__setattr__(self, "engine", engine_val)
        object.__setattr__(self, "load_mode", load_mode_val)
        object.__setattr__(self, "execution_policy", freeze_json_value(clean_ep))
    def checksum_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "atoms": list(self.atoms),
            "ignore_eos_perf": self.ignore_eos_perf,
            "max_tokens_by_atom": dict(self.max_tokens_by_atom),
            "rounds_by_atom": dict(self.rounds_by_atom),
            "prompt_seed": self.prompt_seed,
            "warmup_requests": self.warmup_requests,
            "telemetry_t1_enabled": self.telemetry_t1_enabled,
            "telemetry_interval_sec": self.telemetry_interval_sec,
        }
        if self.steady_state_window_mode != "off":
            payload["steady_state_window_mode"] = self.steady_state_window_mode
        if self.steady_state_trim_pct > 0.0:
            payload["steady_state_trim_pct"] = self.steady_state_trim_pct
        if self.open_loop_unbounded:
            payload["open_loop_unbounded"] = True
        if self.input_range_ratio > 0.0:
            payload["input_range_ratio"] = self.input_range_ratio
        if self.output_range_ratio > 0.0:
            payload["output_range_ratio"] = self.output_range_ratio
        if self.prompt_length_calibration != "off":
            payload["prompt_length_calibration"] = self.prompt_length_calibration
        if self.context_growth_mode != "fixed_budget":
            payload["context_growth_mode"] = self.context_growth_mode
        if self.scoring_metric_basis != "full_span":
            payload["scoring_metric_basis"] = self.scoring_metric_basis
        if self.atom_overrides:
            payload["atom_overrides"] = thaw_json_value(self.atom_overrides)
        if self.intensity != "standard":
            payload["intensity"] = self.intensity
        if self.engine != "auto":
            payload["engine"] = self.engine
        if self.load_mode != "remote":
            payload["load_mode"] = self.load_mode
        if self.execution_policy:
            payload["execution_policy"] = thaw_json_value(self.execution_policy)
        return payload
    @property
    def suite_checksum(self) -> str:
        blob = json.dumps(self.checksum_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()
    def subset_checksum(self, atoms: list[str]) -> str:
        payload = self.checksum_payload()
        allowed = {str(a) for a in atoms}
        payload["atoms"] = list(atoms)
        if "atom_overrides" in payload:
            filtered = {k: v for k, v in payload["atom_overrides"].items() if k.split(".", 1)[0] in allowed}
            if filtered:
                payload["atom_overrides"] = filtered
            else:
                payload.pop("atom_overrides", None)
        blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()
    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "atoms": list(self.atoms), "ignore_eos_perf": self.ignore_eos_perf,
            "max_tokens_by_atom": dict(self.max_tokens_by_atom),
            "rounds_by_atom": dict(self.rounds_by_atom), "replicates": self.replicates,
            "warmup_requests": self.warmup_requests, "prompt_seed": self.prompt_seed,
            "telemetry_t1_enabled": self.telemetry_t1_enabled,
            "telemetry_interval_sec": self.telemetry_interval_sec,
            "suite_checksum": self.suite_checksum,
        }
        if self.steady_state_window_mode != "off":
            out["steady_state_window_mode"] = self.steady_state_window_mode
        if self.steady_state_trim_pct > 0.0:
            out["steady_state_trim_pct"] = self.steady_state_trim_pct
        if self.open_loop_unbounded:
            out["open_loop_unbounded"] = True
        if self.input_range_ratio > 0.0:
            out["input_range_ratio"] = self.input_range_ratio
        if self.output_range_ratio > 0.0:
            out["output_range_ratio"] = self.output_range_ratio
        if self.prompt_length_calibration != "off":
            out["prompt_length_calibration"] = self.prompt_length_calibration
        if self.context_growth_mode != "fixed_budget":
            out["context_growth_mode"] = self.context_growth_mode
        if self.scoring_metric_basis != "full_span":
            out["scoring_metric_basis"] = self.scoring_metric_basis
        if self.recipe_id:
            out["recipe_id"] = self.recipe_id
        if self.atom_overrides:
            out["atom_overrides"] = thaw_json_value(self.atom_overrides)
        if self.intensity != "standard":
            out["intensity"] = self.intensity
        if self.engine != "auto":
            out["engine"] = self.engine
        if self.load_mode != "remote":
            out["load_mode"] = self.load_mode
        if self.execution_policy:
            out["execution_policy"] = thaw_json_value(self.execution_policy)
        return out
    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> StudySuiteSpec:
        src = dict(data or {})
        spec = cls(
            atoms=[str(a) for a in src.get("atoms", [])],
            ignore_eos_perf=bool(src.get("ignore_eos_perf", True)),
            max_tokens_by_atom={str(k): int(v) for k, v in (src.get("max_tokens_by_atom") or {}).items()},
            rounds_by_atom={str(k): int(v) for k, v in (src.get("rounds_by_atom") or {}).items()},
            replicates=int(src.get("replicates", 1)),
            warmup_requests=int(src.get("warmup_requests", 8)),
            prompt_seed=int(src.get("prompt_seed", 20261222)),
            telemetry_t1_enabled=bool(src.get("telemetry_t1_enabled", True)),
            telemetry_interval_sec=int(src.get("telemetry_interval_sec", 5)),
            steady_state_window_mode=str(src.get("steady_state_window_mode", "off") or "off"),
            steady_state_trim_pct=float(src.get("steady_state_trim_pct", 0.0) or 0.0),
            open_loop_unbounded=bool(src.get("open_loop_unbounded", False)),
            input_range_ratio=0.0 if src.get("input_range_ratio") is None else src["input_range_ratio"],
            output_range_ratio=0.0 if src.get("output_range_ratio") is None else src["output_range_ratio"],
            prompt_length_calibration=str(src.get("prompt_length_calibration", "off") or "off"),
            context_growth_mode=str(src.get("context_growth_mode", "fixed_budget") or "fixed_budget"),
            scoring_metric_basis=str(src.get("scoring_metric_basis", "full_span") or "full_span"),
            recipe_id=str(src.get("recipe_id") or ""),
            atom_overrides=src.get("atom_overrides") or {},
            intensity=str(src.get("intensity") or "standard"),
            engine=str(src.get("engine") or "auto"),
            load_mode=str(src.get("load_mode") or "remote"),
            execution_policy=src.get("execution_policy") or {},
        )
        declared = src.get("suite_checksum")
        if declared is not None and str(declared) != spec.suite_checksum:
            raise ValueError("suite_checksum does not match canonical suite spec")
        return spec
@dataclass(frozen=True)
class RoutingSplitPolicy:
    split_concurrency_c_star: int
    low_concurrency_arm_id: str
    high_concurrency_arm_id: str
    hysteresis_band: int = 2
    fallback_arm_id: str = ""
@dataclass(frozen=True)
class ParetoAxisSpec:
    metric: str
    direction: str = "maximize"
    slo_threshold: float | None = None
    unit: str = ""
    def __post_init__(self) -> None:
        if self.direction not in ("maximize", "minimize"):
            raise ValueError("pareto axis direction must be maximize or minimize")
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ParetoAxisSpec:
        return cls(metric=str(data["metric"]), direction=str(data.get("direction", "maximize")), slo_threshold=data.get("slo_threshold"), unit=str(data.get("unit", "")))
DEFAULT_PARETO_AXES: tuple[ParetoAxisSpec, ...] = (
    ParetoAxisSpec("goodput_tok_s_per_gpu", "maximize", unit="tok/s/gpu"),
    ParetoAxisSpec("s2b_tpot_p95_ms", "minimize", 45.0, "ms"),
)
@dataclass(frozen=True)
class ComparabilityPolicy:
    require_same_suite_checksum: bool = True
    require_same_hardware_class_fingerprint: bool = True
    forbid_mixed_semantic_scope: bool = True
    finals_max_window_hours: int = 24
@dataclass(frozen=True)
class TrackPolicy:
    require_same_host_same_window_hours: float | None = None
    inherit_track_winners: list[str] = field(default_factory=list)
    post_winner_verification: list[str] = field(default_factory=list)
@dataclass(frozen=True)
class SpawnRuleSpec:
    when: dict[str, Any] = field(default_factory=dict)
    propose_arms: list[dict[str, Any]] = field(default_factory=list)
    def to_dict(self) -> dict[str, Any]:
        return {"when": dict(self.when), "propose_arms": [dict(a) for a in self.propose_arms]}
    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SpawnRuleSpec:
        return cls(when=dict(data.get("when") or {}), propose_arms=[dict(a) for a in (data.get("propose_arms") or [])])
@dataclass(frozen=True)
class Study:
    study_id: str
    name: str
    description: str = ""
    origin: str = "local"
    mirror_batch_id: str = ""
    topology_mode: StudyTopologyMode = StudyTopologyMode.TWO_ARM_AB
    status: StudyStatus = StudyStatus.DRAFT
    pending_gate_kind: PendingGateKind = PendingGateKind.NONE
    pending_target_id: str | None = None
    gate_token_hash: str | None = None
    gate_opened_at: str = ""
    auto_resume_if_idle: bool = False
    resource_version: int = 1
    owner_name: str = ""
    default_switch_mode: ArmSwitchMode = ArmSwitchMode.MANUAL_GATE
    hardware_alignment: HardwareAlignmentMode = HardwareAlignmentMode.SAME_HOST_SERIAL
    common_invariants: dict[str, Any] = field(default_factory=dict)
    suite_spec: StudySuiteSpec = field(default_factory=StudySuiteSpec)
    guardrail_policy: GuardrailPolicy = field(default_factory=GuardrailPolicy)
    scoring_policy: ScoringPolicy | None = None
    comparability_policy: ComparabilityPolicy = field(default_factory=ComparabilityPolicy)
    pareto_axes: list[ParetoAxisSpec] = field(default_factory=list)
    final_verdict_type: StudyFinalVerdict = StudyFinalVerdict.PENDING
    winner_arm_ids: list[str] = field(default_factory=list)
    routing_split_policy: RoutingSplitPolicy | None = None
    verdict_rationale: str = ""
    rollback_baseline_arm_id: str | None = None
    s4_verification_status: S4VerificationStatus = S4VerificationStatus.NOT_REQUIRED
    publication_status: PublicationStatus = PublicationStatus.UNSEALED
    sealed_summary_sha256: str | None = None
    supersedes_summary_sha256: str | None = None
    publish_idempotency_key: str | None = None
    published_at: str | None = None
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    finished_at: str | None = None
    @property
    def suite_checksum(self) -> str:
        return self.suite_spec.suite_checksum
    @property
    def scoring_policy_sha256(self) -> str | None:
        return self.scoring_policy.policy_sha256 if self.scoring_policy is not None else None
    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for f in fields(self):
            v = getattr(self, f.name)
            out[f.name] = _j(v)
        out["suite_checksum"] = self.suite_checksum
        out["scoring_policy_sha256"] = self.scoring_policy_sha256
        return out
    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Study:
        d = dict(data)
        return cls(
            study_id=str(d["study_id"]), name=str(d.get("name", "")), description=str(d.get("description", "")),
            origin=str(d.get("origin") or "local"), mirror_batch_id=str(d.get("mirror_batch_id") or ""),
            topology_mode=StudyTopologyMode(str(d.get("topology_mode", "two_arm_ab"))),
            status=StudyStatus(str(d.get("status", "DRAFT"))),
            pending_gate_kind=PendingGateKind(str(d.get("pending_gate_kind", "none"))),
            pending_target_id=d.get("pending_target_id"), gate_token_hash=d.get("gate_token_hash"),
            gate_opened_at=str(d.get("gate_opened_at") or ""),
            auto_resume_if_idle=bool(d.get("auto_resume_if_idle", False)),
            resource_version=int(d.get("resource_version", 1)), owner_name=str(d.get("owner_name", "")),
            default_switch_mode=ArmSwitchMode(str(d.get("default_switch_mode", "manual_gate"))),
            hardware_alignment=HardwareAlignmentMode(str(d.get("hardware_alignment", "same_host_serial"))),
            common_invariants=dict(d.get("common_invariants") or {}),
            suite_spec=StudySuiteSpec.from_dict(d.get("suite_spec")),
            guardrail_policy=GuardrailPolicy.from_dict(d.get("guardrail_policy")),
            scoring_policy=ScoringPolicy.from_dict(d["scoring_policy"]) if d.get("scoring_policy") else None,
            comparability_policy=ComparabilityPolicy(**{k: v for k, v in dict(d.get("comparability_policy") or {}).items() if k in {f.name for f in fields(ComparabilityPolicy)}}),
            pareto_axes=[ParetoAxisSpec.from_dict(x) for x in (d.get("pareto_axes") or [])],
            final_verdict_type=StudyFinalVerdict(str(d.get("final_verdict_type", "PENDING"))),
            winner_arm_ids=list(d.get("winner_arm_ids") or []),
            routing_split_policy=RoutingSplitPolicy(**d["routing_split_policy"]) if d.get("routing_split_policy") else None,
            verdict_rationale=str(d.get("verdict_rationale", "")), rollback_baseline_arm_id=d.get("rollback_baseline_arm_id"),
            s4_verification_status=S4VerificationStatus(str(d.get("s4_verification_status", "NOT_REQUIRED"))),
            publication_status=PublicationStatus(str(d.get("publication_status", "UNSEALED"))),
            sealed_summary_sha256=d.get("sealed_summary_sha256"), supersedes_summary_sha256=d.get("supersedes_summary_sha256"),
            publish_idempotency_key=d.get("publish_idempotency_key"), published_at=d.get("published_at"),
            created_at=str(d.get("created_at") or utc_now()), updated_at=str(d.get("updated_at") or utc_now()), finished_at=d.get("finished_at"),
        )
@dataclass(frozen=True)
class StudyTrack:
    track_id: str
    study_id: str
    seq_no: int
    name: str
    track_kind: str = "exploration"
    status: TrackStatus = TrackStatus.DRAFT
    winner_arm_id: str | None = None
    policy: TrackPolicy = field(default_factory=TrackPolicy)
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    def to_dict(self) -> dict[str, Any]:
        return _j_fields(self)
@dataclass(frozen=True)
class StudyWave:
    wave_id: str
    track_id: str
    wave_no: int
    name: str
    status: WaveStatus = WaveStatus.DRAFT
    spawn_rules: list[SpawnRuleSpec] = field(default_factory=list)
    created_at: str = field(default_factory=utc_now)
    updated_at: str = field(default_factory=utc_now)
    def to_dict(self) -> dict[str, Any]:
        return _j_fields(self)
@dataclass(frozen=True)
class StudyArm:
    arm_id: str
    study_id: str
    wave_id: str
    seq_no: int = 1
    label: str = ""
    role: ArmRole = ArmRole.CHALLENGER
    status: ArmStatus = ArmStatus.PENDING
    switch_mode: ArmSwitchMode | None = None
    parent_arm_id: str | None = None
    parent_ref: dict[str, Any] | None = None
    service_id: str = ""
    engine: str = "sglang"
    cli_params: dict[str, Any] = field(default_factory=dict)
    effective_server_info: dict[str, Any] = field(default_factory=dict)
    routing_policy: DPRoutingPolicy | None = None
    routing_sensitivity_override: str | None = None
    lightweight_atoms: list[str] = field(default_factory=list)
    backfill_run_id: str | None = None
    purpose: str = ""
    expected_goal: str = ""
    experiment_id: str | None = None
    preflight_report: dict[str, Any] = field(default_factory=dict)
    verdict: ArmVerdict = ArmVerdict.PENDING
    verdict_detail: dict[str, Any] = field(default_factory=dict)
    retry_count: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    updated_at: str = field(default_factory=utc_now)
    def to_dict(self) -> dict[str, Any]:
        return _j_fields(self)
@dataclass(frozen=True)
class StudyArmRun:
    arm_id: str
    run_id: str
    attempt_no: int = 1
    replicate_idx: int = 1
    run_kind: str = "primary"
    status: str = "RUNNING"
    is_active: bool = True
    created_at: str = field(default_factory=utc_now)
    def to_dict(self) -> dict[str, Any]:
        return _j_fields(self)
@dataclass(frozen=True)
class StudyWaiver:
    waiver_id: str
    study_id: str
    arm_id: str | None
    waiver_code: WaiverCode
    reason: str
    actor_name: str
    created_at: str = field(default_factory=utc_now)
    def to_dict(self) -> dict[str, Any]:
        return _j_fields(self)
@dataclass(frozen=True)
class StudyBundle:
    study: Study
    tracks: list[StudyTrack] = field(default_factory=list)
    waves: list[StudyWave] = field(default_factory=list)
    arms: list[StudyArm] = field(default_factory=list)
    arm_runs: list[StudyArmRun] = field(default_factory=list)
    waivers: list[StudyWaiver] = field(default_factory=list)
    def find_arm(self, ref: str) -> StudyArm | None:
        for arm in self.arms:
            if arm.arm_id == ref or arm.label == ref:
                return arm
        return None
    def find_track(self, ref: str) -> StudyTrack | None:
        for track in self.tracks:
            if track.track_id == ref or track.name == ref:
                return track
        return None
    def arm_runs_for(self, arm_id: str) -> list[StudyArmRun]:
        return [r for r in self.arm_runs if r.arm_id == arm_id]
    def to_dict(self) -> dict[str, Any]:
        return {
            "study": self.study.to_dict(),
            "resource_version": self.study.resource_version,
            "tracks": [t.to_dict() for t in self.tracks], "waves": [w.to_dict() for w in self.waves],
            "arms": [a.to_dict() for a in self.arms], "arm_runs": [r.to_dict() for r in self.arm_runs],
            "waivers": [w.to_dict() for w in self.waivers],
        }
@dataclass(frozen=True)
class PreflightCheck:
    name: str
    passed: bool
    code: str = ""
    detail: str = ""
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
@dataclass(frozen=True)
class RuleFinding:
    severity: str
    code: str
    arm_label: str
    message: str
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
@dataclass(frozen=True)
class SwitchResult:
    switched: bool
    endpoint: str = ""
    fingerprint_hash: str = ""
    message: str = ""
MIN_REPLICATE_BOOTSTRAP = 3


@dataclass(frozen=True)
class StudyScorecard:
    study_id: str
    baseline_arm_id: str | None
    rows: list[dict[str, Any]] = field(default_factory=list)
    comparability: list[dict[str, Any]] = field(default_factory=list)
    pareto_views: list[dict[str, Any]] = field(default_factory=list)
    final_verdict: str = "PENDING"
    ci_status: str = "not_available"
    verdict_detail: dict[str, Any] = field(default_factory=dict)
    per_atom_breakdown: list[dict[str, Any]] = field(default_factory=list)
    scoring_policy: dict[str, Any] | None = None
    scoring_summary: dict[str, Any] = field(default_factory=dict)
    is_simulation: bool = False
    def to_dict(self) -> dict[str, Any]:
        return {
            "study_id": self.study_id, "baseline_arm_id": self.baseline_arm_id, "rows": list(self.rows),
            "comparability": list(self.comparability), "pareto_views": list(self.pareto_views),
            "final_verdict": self.final_verdict, "ci_status": self.ci_status, "verdict_detail": dict(self.verdict_detail),
            "per_atom_breakdown": list(self.per_atom_breakdown),
            "scoring_policy": dict(self.scoring_policy) if self.scoring_policy is not None else None,
            "scoring_summary": dict(self.scoring_summary),
            "is_simulation": bool(self.is_simulation),
        }
    def __getitem__(self, key: str) -> Any:
        return self.to_dict()[key]
def _j(value: Any) -> Any:
    if isinstance(value, StrEnum):
        return value.value
    if isinstance(value, list):
        return [_j(v) for v in value]
    if isinstance(value, tuple):
        return [_j(v) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _j(v) for k, v in value.items()}
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return _j(to_dict())
    if is_dataclass(value) and not isinstance(value, type):
        return _j_fields(value)
    return value
def _j_fields(value: Any) -> dict[str, Any]:
    return {f.name: _j(getattr(value, f.name)) for f in fields(value)}
def compute_projected_arm_fingerprint(
    observed_info: Mapping[str, Any] | None,
    arm: StudyArm | Mapping[str, Any],
    *,
    model_id: str = "",
    engine: str = "",
) -> str:
    """Compute canonical SHA-256 over baseline identity + explicitly declared arm parameter keys."""
    cli = arm.cli_params if isinstance(arm, StudyArm) else dict(arm.get("cli_params") or {})
    eff = arm.effective_server_info if isinstance(arm, StudyArm) else dict(arm.get("effective_server_info") or {})
    obs = dict(observed_info or {})
    eff_engine = str(engine or (arm.engine if isinstance(arm, StudyArm) else arm.get("engine", "")) or "").strip().lower()
    eff_model = str(model_id or cli.get("model") or eff.get("model_id") or obs.get("model_id") or "").strip()
    declared_keys = sorted(k for k in (set(cli) | set(eff)) if not str(k).startswith("_"))
    projected: dict[str, Any] = {k: obs.get(k) for k in declared_keys}
    payload = {"_engine": eff_engine, "_model_id": eff_model, "declared": projected}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
__all__ = [name for name in dir() if not name.startswith("_")]
