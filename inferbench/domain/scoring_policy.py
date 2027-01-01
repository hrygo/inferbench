"""Pure domain models, invariants, and scenario presets for Scorecard v2 (stdlib only, zero I/O)."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from inferbench.domain.policies import HBM_LIVE_ABORT_PCT, TTFT_HARD_TIMEOUT_MS

RAM_LIVE_ABORT_PCT_MAX = 92.0
ERROR_RATE_HARD_MAX = 0.05

PRESET_ALIASES: dict[str, str] = {
    "realtime_chat": "interactive_chat",
    "throughput_cost": "throughput_first",
    "long_ctx_thinking": "long_context_reasoning",
    "quality_lossless": "quality_locked",
}

WEIGHT_METRIC_ALIASES: dict[str, str] = {
    "goodput": "goodput_tok_s_per_gpu",
    "ttft_p95": "ttft_p95_ms",
    "tpot_p95": "s2b_tpot_p95_ms",
    "tpot_p95_ms": "s2b_tpot_p95_ms",
    "hbm_headroom": "hbm_headroom_pct",
    "cache_hit_rate": "cache_hit_rate",
    "itl_p99": "itl_p99_ms",
    "quality_score": "quality_score_pct",
    "efficiency": "efficiency_tok_s_per_gpu",
}


class EvidenceGrade(StrEnum):
    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    EXPLORATORY = "EXPLORATORY"
    UNTRUSTED = "UNTRUSTED"


class ScorecardDecision(StrEnum):
    PENDING = "PENDING"
    CLEAR_WINNER = "CLEAR_WINNER"
    TRADEOFF_WINNER = "TRADEOFF_WINNER"
    DUAL_POOL_COMPLEMENTARY = "DUAL_POOL_COMPLEMENTARY"
    EXPLORATORY_LEAD = "EXPLORATORY_LEAD"
    EQUIVALENT = "EQUIVALENT"
    NO_VIABLE_CANDIDATE = "NO_VIABLE_CANDIDATE"


def decision_to_canonical_verdict(decision: ScorecardDecision | str) -> str:
    """Map 6-way Scorecard v2 decision losslessly to legacy SQLite 4-way CHECK enum."""
    key = decision.value if isinstance(decision, ScorecardDecision) else str(decision or "PENDING").upper()
    if key in (ScorecardDecision.CLEAR_WINNER.value, ScorecardDecision.TRADEOFF_WINNER.value, "SINGLE_WINNER"):
        return "SINGLE_WINNER"
    if key == ScorecardDecision.DUAL_POOL_COMPLEMENTARY.value:
        return "DUAL_POOL_COMPLEMENTARY"
    if key == ScorecardDecision.PENDING.value:
        return "PENDING"
    return "INCONCLUSIVE"


def _finite_float(name: str, value: Any, *, lo: float | None = None, hi: float | None = None) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a finite number, not bool")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a finite number, got {value!r}") from exc
    if not math.isfinite(num):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if lo is not None and num < lo:
        raise ValueError(f"{name} must be >= {lo}, got {num}")
    if hi is not None and num > hi:
        raise ValueError(f"{name} must be <= {hi}, got {num}")
    return num


@dataclass(frozen=True)
class SloBand:
    """Green/yellow SLO contract band for one metric with explicit enforcement semantics."""

    green: float
    yellow: float
    direction: str = "minimize"
    enforcement: str = "hard_gate"
    soft_penalty_points: float = 0.0
    non_inferiority_margin_pct: float = 0.0

    def __post_init__(self) -> None:
        g = _finite_float("slo_band.green", self.green)
        y = _finite_float("slo_band.yellow", self.yellow)
        direction = str(self.direction or "minimize").strip().lower()
        if direction not in ("minimize", "maximize"):
            raise ValueError(f"slo_band.direction must be minimize or maximize, got {self.direction!r}")
        if direction == "minimize" and g > y:
            raise ValueError(f"minimize slo_band requires green ({g}) <= yellow ({y})")
        if direction == "maximize" and g < y:
            raise ValueError(f"maximize slo_band requires green ({g}) >= yellow ({y})")
        enf = str(self.enforcement or "hard_gate").strip().lower()
        if enf not in ("hard_gate", "soft_penalty", "diagnostic"):
            raise ValueError(f"invalid slo_band.enforcement: {self.enforcement!r}")
        pen = _finite_float("slo_band.soft_penalty_points", self.soft_penalty_points, lo=0.0, hi=50.0)
        nim = _finite_float("slo_band.non_inferiority_margin_pct", self.non_inferiority_margin_pct, lo=0.0, hi=100.0)
        object.__setattr__(self, "green", g)
        object.__setattr__(self, "yellow", y)
        object.__setattr__(self, "direction", direction)
        object.__setattr__(self, "enforcement", enf)
        object.__setattr__(self, "soft_penalty_points", pen)
        object.__setattr__(self, "non_inferiority_margin_pct", nim)

    def to_dict(self) -> dict[str, Any]:
        return {
            "green": self.green,
            "yellow": self.yellow,
            "direction": self.direction,
            "enforcement": self.enforcement,
            "soft_penalty_points": self.soft_penalty_points,
            "non_inferiority_margin_pct": self.non_inferiority_margin_pct,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SloBand:
        return cls(
            green=data["green"],
            yellow=data.get("yellow", data["green"]),
            direction=str(data.get("direction", "minimize")),
            enforcement=str(data.get("enforcement", "hard_gate")),
            soft_penalty_points=data.get("soft_penalty_points", 0.0),
            non_inferiority_margin_pct=data.get("non_inferiority_margin_pct", 0.0),
        )


@dataclass(frozen=True)
class ScoringDimensionSpec:
    """One weighted or guardrail-only dimension in a ScoringPolicy."""

    metric: str
    label: str
    direction: str = "maximize"
    weight: float = 0.0
    scale_k: float = 0.35
    slo_band: SloBand | None = None
    unit: str = ""
    bounded: bool = False

    def __post_init__(self) -> None:
        metric = str(self.metric or "").strip()
        if not metric:
            raise ValueError("dimension.metric must be non-empty")
        direction = str(self.direction or "maximize").strip().lower()
        if direction not in ("maximize", "minimize"):
            raise ValueError(f"dimension.direction must be maximize or minimize, got {self.direction!r}")
        weight = _finite_float(f"dimension[{metric}].weight", self.weight, lo=0.0, hi=100.0)
        scale_k = _finite_float(f"dimension[{metric}].scale_k", self.scale_k, lo=0.05, hi=5.0)
        object.__setattr__(self, "metric", metric)
        object.__setattr__(self, "label", str(self.label or metric))
        object.__setattr__(self, "direction", direction)
        object.__setattr__(self, "weight", weight)
        object.__setattr__(self, "scale_k", scale_k)
        object.__setattr__(self, "unit", str(self.unit or ""))
        object.__setattr__(self, "bounded", bool(self.bounded))

    def to_dict(self) -> dict[str, Any]:
        return {
            "metric": self.metric,
            "label": self.label,
            "direction": self.direction,
            "weight": round(self.weight, 4),
            "scale_k": self.scale_k,
            "slo_band": self.slo_band.to_dict() if self.slo_band is not None else None,
            "unit": self.unit,
            "bounded": self.bounded,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ScoringDimensionSpec:
        raw_band = data.get("slo_band")
        band = SloBand.from_dict(raw_band) if isinstance(raw_band, Mapping) else None
        return cls(
            metric=str(data["metric"]),
            label=str(data.get("label") or data["metric"]),
            direction=str(data.get("direction", "maximize")),
            weight=data.get("weight", 0.0),
            scale_k=data.get("scale_k", 0.35),
            slo_band=band,
            unit=str(data.get("unit", "")),
            bounded=bool(data.get("bounded", False)),
        )


@dataclass(frozen=True)
class PlatformInvariants:
    """Tighten-only physical safety floor that scenario presets may never loosen."""

    hbm_live_abort_pct_max: float = HBM_LIVE_ABORT_PCT
    ram_live_abort_pct_max: float = RAM_LIVE_ABORT_PCT_MAX
    error_rate_hard_max: float = ERROR_RATE_HARD_MAX
    ttft_hard_timeout_ms: float = TTFT_HARD_TIMEOUT_MS
    require_valid_execution: bool = True
    p0_quality_gates: Mapping[str, float | int] = field(default_factory=dict)
    retracted_delta_max: int | None = None

    def __post_init__(self) -> None:
        hbm = _finite_float("platform_invariants.hbm_live_abort_pct_max", self.hbm_live_abort_pct_max, lo=10.0, hi=HBM_LIVE_ABORT_PCT)
        ram = _finite_float("platform_invariants.ram_live_abort_pct_max", self.ram_live_abort_pct_max, lo=10.0, hi=RAM_LIVE_ABORT_PCT_MAX)
        err = _finite_float("platform_invariants.error_rate_hard_max", self.error_rate_hard_max, lo=0.0, hi=ERROR_RATE_HARD_MAX)
        ttft = _finite_float("platform_invariants.ttft_hard_timeout_ms", self.ttft_hard_timeout_ms, lo=1000.0, hi=TTFT_HARD_TIMEOUT_MS)
        qg_raw = dict(self.p0_quality_gates or {})
        qg: dict[str, float | int] = {}
        for k, v in qg_raw.items():
            if v is None:
                continue
            if str(k) in ("empty_content_count_max", "tag_leak_count_max", "ufffd_count_max"):
                num = _finite_float(f"p0_quality_gates.{k}", v, lo=0.0, hi=0.0)
                qg[str(k)] = int(num)
            else:
                qg[str(k)] = _finite_float(f"p0_quality_gates.{k}", v)
        ret_max = None
        if self.retracted_delta_max is not None:
            ret_num = _finite_float("platform_invariants.retracted_delta_max", self.retracted_delta_max, lo=0.0, hi=0.0)
            ret_max = int(ret_num)
        object.__setattr__(self, "hbm_live_abort_pct_max", hbm)
        object.__setattr__(self, "ram_live_abort_pct_max", ram)
        object.__setattr__(self, "error_rate_hard_max", err)
        object.__setattr__(self, "ttft_hard_timeout_ms", ttft)
        object.__setattr__(self, "require_valid_execution", bool(self.require_valid_execution))
        object.__setattr__(self, "p0_quality_gates", MappingProxyType(qg))
        object.__setattr__(self, "retracted_delta_max", ret_max)

    def to_dict(self) -> dict[str, Any]:
        return {
            "hbm_live_abort_pct_max": self.hbm_live_abort_pct_max,
            "ram_live_abort_pct_max": self.ram_live_abort_pct_max,
            "error_rate_hard_max": self.error_rate_hard_max,
            "ttft_hard_timeout_ms": self.ttft_hard_timeout_ms,
            "require_valid_execution": self.require_valid_execution,
            "p0_quality_gates": dict(self.p0_quality_gates),
            "retracted_delta_max": self.retracted_delta_max,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> PlatformInvariants:
        src = dict(data or {})
        return cls(
            hbm_live_abort_pct_max=src.get("hbm_live_abort_pct_max", HBM_LIVE_ABORT_PCT),
            ram_live_abort_pct_max=src.get("ram_live_abort_pct_max", RAM_LIVE_ABORT_PCT_MAX),
            error_rate_hard_max=src.get("error_rate_hard_max", ERROR_RATE_HARD_MAX),
            ttft_hard_timeout_ms=src.get("ttft_hard_timeout_ms", TTFT_HARD_TIMEOUT_MS),
            require_valid_execution=bool(src.get("require_valid_execution", True)),
            p0_quality_gates=dict(src.get("p0_quality_gates") or {}),
            retracted_delta_max=src.get("retracted_delta_max"),
        )


def _canonical_extra_dimension(metric: str, weight: float, band: SloBand | None) -> ScoringDimensionSpec:
    catalog: dict[str, tuple[str, str, str, bool]] = {
        "goodput_tok_s_per_gpu": ("单卡有效吞吐", "maximize", "tok/s/GPU", False),
        "ttft_p95_ms": ("首字延迟 TTFT P95", "minimize", "ms", False),
        "s2b_tpot_p95_ms": ("生成延迟 TPOT P95", "minimize", "ms", False),
        "itl_p99_ms": ("抖动 ITL P99", "minimize", "ms", False),
        "cache_hit_rate": ("前缀缓存命中率", "maximize", "ratio", True),
        "quality_score_pct": ("质量基准保持率", "maximize", "%", True),
        "hbm_headroom_pct": ("显存安全余量", "maximize", "%", True),
        "efficiency_tok_s_per_gpu": ("单卡能效吞吐", "maximize", "tok/s/GPU", False),
    }
    lbl, direction, unit, bounded = catalog.get(metric, (metric, "maximize", "", False))
    return ScoringDimensionSpec(metric, lbl, direction, weight, 0.35, band, unit, bounded)


def _translate_slo_targets(
    raw_targets: Mapping[str, Any] | None, violation_mode: str | None
) -> tuple[dict[str, dict[str, Any]], float | None, float | None]:
    if not isinstance(raw_targets, Mapping) or not raw_targets:
        return {}, None, None
    vmode = str(violation_mode or "").strip().lower()
    enf_override = "soft_penalty" if vmode == "soft_penalty" else ("hard_gate" if vmode == "hard_veto" else "")
    out: dict[str, dict[str, Any]] = {}
    ttft_green: float | None = None
    tpot_green: float | None = None
    for raw_m, raw_b in raw_targets.items():
        if not isinstance(raw_b, Mapping):
            continue
        metric = WEIGHT_METRIC_ALIASES.get(str(raw_m).strip(), str(raw_m).strip())
        if "green_max" in raw_b or "yellow_max" in raw_b:
            g = _finite_float(f"slo_targets.{metric}.green_max", raw_b.get("green_max", raw_b.get("yellow_max", 0.0)), lo=0.0)
            y = _finite_float(f"slo_targets.{metric}.yellow_max", raw_b.get("yellow_max", g), lo=0.0)
            band_d: dict[str, Any] = {"green": g, "yellow": y, "direction": "minimize"}
        elif "green_min" in raw_b or "yellow_min" in raw_b:
            hi_cap = 1.0 if (metric == "cache_hit_rate" or metric.endswith("_rate")) else None
            g = _finite_float(f"slo_targets.{metric}.green_min", raw_b.get("green_min", raw_b.get("yellow_min", 0.0)), lo=0.0, hi=hi_cap)
            y = _finite_float(f"slo_targets.{metric}.yellow_min", raw_b.get("yellow_min", g), lo=0.0, hi=hi_cap)
            band_d = {"green": g, "yellow": y, "direction": "maximize"}
        else:
            band_d = dict(raw_b)
        if enf_override:
            band_d["enforcement"] = enf_override
            if enf_override == "soft_penalty" and "soft_penalty_points" not in band_d:
                band_d["soft_penalty_points"] = 6.0
        out[metric] = band_d
        if metric == "ttft_p95_ms" and "green" in band_d:
            ttft_green = float(band_d["green"])
        elif metric == "s2b_tpot_p95_ms" and "green" in band_d:
            tpot_green = float(band_d["green"])
    return out, ttft_green, tpot_green


@dataclass(frozen=True)
class ScoringPolicy:
    """Declarative, hashable Scorecard v2 policy combining invariants, SLO contract, and utility weights."""

    preset_id: str
    name: str
    description: str = ""
    mode: str = "weighted_utility"
    dimensions: tuple[ScoringDimensionSpec, ...] = ()
    stage_weights: Mapping[str, float] = field(default_factory=dict)
    goodput_slo_ttft_p95_ms: float | None = 2000.0
    goodput_slo_tpot_p95_ms: float | None = 50.0
    max_error_rate: float = 0.0
    noise_floor_pct: float = 3.0
    score_lead_threshold: float = 3.0
    multiplicity_correction: str = "holm_bonferroni"
    guardrail_violation_mode: str = "hard_veto"
    platform_invariants: PlatformInvariants = field(default_factory=PlatformInvariants)
    version: int = 2

    def __post_init__(self) -> None:
        mode = str(self.mode or "weighted_utility").strip().lower()
        if mode not in ("weighted_utility", "strict_pareto"):
            raise ValueError(f"scoring_policy.mode must be weighted_utility or strict_pareto, got {self.mode!r}")
        mult = str(self.multiplicity_correction or "holm_bonferroni").strip().lower()
        if mult not in ("holm_bonferroni", "none"):
            raise ValueError(f"invalid multiplicity_correction: {self.multiplicity_correction!r}")
        gvm = str(self.guardrail_violation_mode or "hard_veto").strip().lower()
        if gvm not in ("hard_veto", "soft_penalty"):
            raise ValueError(f"invalid guardrail_violation_mode: {self.guardrail_violation_mode!r}")
        inv = self.platform_invariants if isinstance(self.platform_invariants, PlatformInvariants) else PlatformInvariants.from_dict(self.platform_invariants)
        err = _finite_float("scoring_policy.max_error_rate", self.max_error_rate, lo=0.0, hi=inv.error_rate_hard_max)
        ttft_slo = None if self.goodput_slo_ttft_p95_ms is None else _finite_float("goodput_slo_ttft_p95_ms", self.goodput_slo_ttft_p95_ms, lo=1.0, hi=inv.ttft_hard_timeout_ms)
        tpot_slo = None if self.goodput_slo_tpot_p95_ms is None else _finite_float("goodput_slo_tpot_p95_ms", self.goodput_slo_tpot_p95_ms, lo=1.0, hi=10_000.0)
        nf = _finite_float("scoring_policy.noise_floor_pct", self.noise_floor_pct, lo=0.0, hi=50.0)
        slt = _finite_float("scoring_policy.score_lead_threshold", self.score_lead_threshold, lo=0.0, hi=40.0)
        dims = tuple(d if isinstance(d, ScoringDimensionSpec) else ScoringDimensionSpec.from_dict(d) for d in self.dimensions)
        if mode == "weighted_utility" and not any(d.weight > 0 for d in dims):
            raise ValueError("weighted_utility scoring_policy requires at least one dimension with weight > 0")
        sw = {str(k): _finite_float(f"stage_weights[{k}]", v, lo=0.0, hi=100.0) for k, v in dict(self.stage_weights or {}).items() if str(k).strip()}
        raw_pid = str(self.preset_id or "custom").strip()
        pid = PRESET_ALIASES.get(raw_pid, raw_pid)
        object.__setattr__(self, "preset_id", pid)
        object.__setattr__(self, "name", str(self.name or pid))
        object.__setattr__(self, "description", str(self.description or ""))
        object.__setattr__(self, "mode", mode)
        object.__setattr__(self, "dimensions", dims)
        object.__setattr__(self, "stage_weights", MappingProxyType(sw))
        object.__setattr__(self, "goodput_slo_ttft_p95_ms", ttft_slo)
        object.__setattr__(self, "goodput_slo_tpot_p95_ms", tpot_slo)
        object.__setattr__(self, "max_error_rate", err)
        object.__setattr__(self, "noise_floor_pct", nf)
        object.__setattr__(self, "score_lead_threshold", slt)
        object.__setattr__(self, "multiplicity_correction", mult)
        object.__setattr__(self, "guardrail_violation_mode", gvm)
        object.__setattr__(self, "platform_invariants", inv)
        object.__setattr__(self, "version", int(self.version or 2))

    def canonical_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "preset_id": self.preset_id,
            "mode": self.mode,
            "dimensions": [d.to_dict() for d in self.dimensions],
            "stage_weights": dict(sorted(self.stage_weights.items())),
            "goodput_slo_ttft_p95_ms": self.goodput_slo_ttft_p95_ms,
            "goodput_slo_tpot_p95_ms": self.goodput_slo_tpot_p95_ms,
            "max_error_rate": self.max_error_rate,
            "noise_floor_pct": self.noise_floor_pct,
            "score_lead_threshold": self.score_lead_threshold,
            "multiplicity_correction": self.multiplicity_correction,
            "platform_invariants": self.platform_invariants.to_dict(),
        }
        if self.guardrail_violation_mode != "hard_veto":
            payload["guardrail_violation_mode"] = self.guardrail_violation_mode
        return payload

    @property
    def policy_sha256(self) -> str:
        blob = json.dumps(self.canonical_payload(), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.canonical_payload(),
            "name": self.name,
            "description": self.description,
            "guardrail_violation_mode": self.guardrail_violation_mode,
            "policy_sha256": self.policy_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | ScoringPolicy | None) -> ScoringPolicy:
        if isinstance(data, ScoringPolicy):
            return data
        src = dict(data or {})
        declared_shas = [(k, str(src.get(k) or "").strip()) for k in ("policy_sha256", "scoring_policy_sha256") if str(src.get(k) or "").strip()]
        raw_pid = str(src.get("preset_id") or "").strip()
        preset_id = PRESET_ALIASES.get(raw_pid, raw_pid)
        if preset_id and preset_id != "custom" and preset_id not in SCORING_PRESETS and "dimensions" not in src:
            raise ValueError(f"Unknown scoring_policy.preset_id {raw_pid!r}; supported={['custom', *PRESET_ORDER]}")
        if "dimensions" in src and isinstance(src["dimensions"], (list, tuple)):
            policy = cls(
                preset_id=preset_id or "custom",
                name=str(src.get("name") or preset_id or "自定义策略"),
                description=str(src.get("description") or ""),
                mode=str(src.get("mode") or "weighted_utility"),
                dimensions=tuple(ScoringDimensionSpec.from_dict(d) for d in src["dimensions"]),
                stage_weights=dict(src.get("stage_weights") or {}),
                goodput_slo_ttft_p95_ms=src.get("goodput_slo_ttft_p95_ms", 2000.0),
                goodput_slo_tpot_p95_ms=src.get("goodput_slo_tpot_p95_ms", 50.0),
                max_error_rate=src.get("max_error_rate", 0.0),
                noise_floor_pct=src.get("noise_floor_pct", 3.0),
                score_lead_threshold=src.get("score_lead_threshold", 3.0),
                multiplicity_correction=str(src.get("multiplicity_correction") or "holm_bonferroni"),
                guardrail_violation_mode=str(src.get("guardrail_violation_mode") or "hard_veto"),
                platform_invariants=PlatformInvariants.from_dict(src.get("platform_invariants")),
                version=int(src.get("version") or 2),
            )
            for sha_key, sha_val in declared_shas:
                if sha_val != policy.policy_sha256:
                    raise ValueError(f"{sha_key} does not match canonical scoring policy")
            return policy

        base_id = (
            preset_id
            if preset_id in SCORING_PRESETS
            else ("strict_pareto" if str(src.get("mode") or "").lower() == "strict_pareto" else "interactive_chat")
        )
        base = SCORING_PRESETS[base_id]
        raw_weights = dict(src.get("weights") or {}) if isinstance(src.get("weights"), Mapping) else {}
        norm_weights: dict[str, float] = {}
        if raw_weights:
            mapped_vals = {
                WEIGHT_METRIC_ALIASES.get(str(k).strip(), str(k).strip()): _finite_float(f"weights.{k}", v, lo=0.0, hi=100.0)
                for k, v in raw_weights.items()
            }
            w_sum = sum(mapped_vals.values())
            is_unit_ratio = all(v <= 1.0 for v in mapped_vals.values()) and w_sum <= 1.5
            if is_unit_ratio and "slo_targets" in src and not (0.99 <= w_sum <= 1.01):
                raise ValueError(f"scoring_policy.weights must sum to 1.0 (tolerance 0.01), got {w_sum:.4f}")
            scale = 100.0 if (0.0 < w_sum <= 1.05 and is_unit_ratio) else 1.0
            norm_weights = {mk: round(mv * scale, 4) for mk, mv in mapped_vals.items()}

        slo_from_targets, tgt_ttft, tgt_tpot = _translate_slo_targets(src.get("slo_targets"), src.get("guardrail_violation_mode"))
        slo_overrides = {**slo_from_targets, **(dict(src.get("slo_overrides") or {}) if isinstance(src.get("slo_overrides"), Mapping) else {})}
        mode_val = str(src.get("mode") or base.mode).strip().lower()
        dims: list[ScoringDimensionSpec] = []
        if mode_val != "strict_pareto":
            seen_metrics: set[str] = set()
            for d in base.dimensions:
                seen_metrics.add(d.metric)
                w = norm_weights.get(d.metric, 0.0 if norm_weights else d.weight)
                band = d.slo_band
                if d.metric in slo_overrides and isinstance(slo_overrides[d.metric], Mapping):
                    ov = slo_overrides[d.metric]
                    base_band = band.to_dict() if band is not None else {"green": 0.0, "yellow": 0.0, "direction": d.direction, "enforcement": "hard_gate"}
                    band = SloBand.from_dict({**base_band, **ov})
                dims.append(ScoringDimensionSpec(d.metric, d.label, d.direction, w, d.scale_k, band, d.unit, d.bounded))
            for mk, mw in norm_weights.items():
                if mk not in seen_metrics and (mw > 0 or mk in slo_overrides):
                    ov_band = SloBand.from_dict(slo_overrides[mk]) if isinstance(slo_overrides.get(mk), Mapping) else None
                    dims.append(_canonical_extra_dimension(mk, mw, ov_band))

        ttft_slo = src["goodput_slo_ttft_p95_ms"] if "goodput_slo_ttft_p95_ms" in src else base.goodput_slo_ttft_p95_ms
        if "goodput_slo_ttft_p95_ms" not in src and tgt_ttft is not None and not (base_id == "offline_batch" and tgt_ttft >= 30000.0):
            ttft_slo = min(tgt_ttft, TTFT_HARD_TIMEOUT_MS)
        tpot_slo = src["goodput_slo_tpot_p95_ms"] if "goodput_slo_tpot_p95_ms" in src else base.goodput_slo_tpot_p95_ms
        if "goodput_slo_tpot_p95_ms" not in src and tgt_tpot is not None:
            tpot_slo = tgt_tpot

        eff_pid = "custom" if preset_id == "custom" else base.preset_id
        eff_name = str(src.get("name") or ("自定义策略" if eff_pid == "custom" else base.name))
        policy = cls(
            preset_id=eff_pid,
            name=eff_name,
            description=str(src.get("description") or base.description),
            mode=mode_val,
            dimensions=tuple(dims),
            stage_weights=dict(src["stage_weights"]) if isinstance(src.get("stage_weights"), Mapping) else dict(base.stage_weights),
            goodput_slo_ttft_p95_ms=ttft_slo,
            goodput_slo_tpot_p95_ms=tpot_slo,
            max_error_rate=src.get("max_error_rate", base.max_error_rate),
            noise_floor_pct=src.get("noise_floor_pct", base.noise_floor_pct),
            score_lead_threshold=src.get("score_lead_threshold", base.score_lead_threshold),
            multiplicity_correction=str(src.get("multiplicity_correction") or base.multiplicity_correction),
            guardrail_violation_mode=str(src.get("guardrail_violation_mode") or base.guardrail_violation_mode),
            platform_invariants=PlatformInvariants.from_dict(src["platform_invariants"]) if "platform_invariants" in src else base.platform_invariants,
            version=int(src.get("version") or base.version),
        )
        for sha_key, sha_val in declared_shas:
            if sha_val != policy.policy_sha256:
                raise ValueError(f"{sha_key} does not match canonical scoring policy")
        return policy


SCORING_PRESETS: dict[str, ScoringPolicy] = {
    "interactive_chat": ScoringPolicy(
        preset_id="interactive_chat",
        name="实时对话交互",
        description="适用于在线助手、客服与 IDE 补全，TTFT 与 TPOT 双重低延迟优先并纳入主显著性判定。",
        mode="weighted_utility",
        dimensions=(
            ScoringDimensionSpec("goodput_tok_s_per_gpu", "单卡有效吞吐", "maximize", 30.0, 0.35, None, "tok/s/GPU"),
            ScoringDimensionSpec("ttft_p95_ms", "首字延迟 TTFT P95", "minimize", 30.0, 0.35, SloBand(800.0, 1500.0, "minimize", "hard_gate"), "ms"),
            ScoringDimensionSpec("s2b_tpot_p95_ms", "生成延迟 TPOT P95", "minimize", 25.0, 0.35, SloBand(35.0, 45.0, "minimize", "hard_gate"), "ms"),
            ScoringDimensionSpec("itl_p99_ms", "抖动 ITL P99", "minimize", 10.0, 0.35, SloBand(100.0, 120.0, "minimize", "soft_penalty", 6.0), "ms"),
            ScoringDimensionSpec("hbm_headroom_pct", "显存安全余量", "maximize", 5.0, 0.35, SloBand(15.0, 8.0, "maximize", "diagnostic"), "%", bounded=True),
        ),
        goodput_slo_ttft_p95_ms=800.0,
        goodput_slo_tpot_p95_ms=35.0,
        max_error_rate=0.0,
    ),
    "throughput_first": ScoringPolicy(
        preset_id="throughput_first",
        name="高吞吐成本优先",
        description="适用于内部 API 池、摘要与翻译高并发服务，重单卡有效吞吐与显存安全边际。",
        mode="weighted_utility",
        dimensions=(
            ScoringDimensionSpec("goodput_tok_s_per_gpu", "单卡有效吞吐", "maximize", 60.0, 0.35, None, "tok/s/GPU"),
            ScoringDimensionSpec("s2b_tpot_p95_ms", "生成延迟 TPOT P95", "minimize", 15.0, 0.35, SloBand(50.0, 70.0, "minimize", "hard_gate"), "ms"),
            ScoringDimensionSpec("ttft_p95_ms", "首字延迟 TTFT P95", "minimize", 10.0, 0.35, SloBand(2500.0, 5000.0, "minimize", "soft_penalty", 6.0), "ms"),
            ScoringDimensionSpec("hbm_headroom_pct", "显存安全余量", "maximize", 15.0, 0.35, SloBand(18.0, 10.0, "maximize", "diagnostic"), "%", bounded=True),
        ),
        goodput_slo_ttft_p95_ms=2500.0,
        goodput_slo_tpot_p95_ms=50.0,
        max_error_rate=0.0,
    ),
    "long_context_reasoning": ScoringPolicy(
        preset_id="long_context_reasoning",
        name="长上下文 / 思考",
        description="适用于 64K–256K RAG 与深度思考模型，解除 2000ms TTFT 硬编码限制并重视前缀缓存命中。",
        mode="weighted_utility",
        dimensions=(
            ScoringDimensionSpec("goodput_tok_s_per_gpu", "单卡有效吞吐", "maximize", 35.0, 0.35, None, "tok/s/GPU"),
            ScoringDimensionSpec("ttft_p95_ms", "首字延迟 TTFT P95", "minimize", 25.0, 0.35, SloBand(8000.0, 15000.0, "minimize", "hard_gate"), "ms"),
            ScoringDimensionSpec("cache_hit_rate", "前缀缓存命中率", "maximize", 20.0, 0.35, SloBand(0.85, 0.75, "maximize", "soft_penalty", 5.0), "ratio", bounded=True),
            ScoringDimensionSpec("s2b_tpot_p95_ms", "生成延迟 TPOT P95", "minimize", 15.0, 0.35, SloBand(45.0, 60.0, "minimize", "hard_gate"), "ms"),
            ScoringDimensionSpec("hbm_headroom_pct", "显存安全余量", "maximize", 5.0, 0.35, SloBand(15.0, 8.0, "maximize", "diagnostic"), "%", bounded=True),
        ),
        goodput_slo_ttft_p95_ms=8000.0,
        goodput_slo_tpot_p95_ms=45.0,
        max_error_rate=0.0,
    ),
    "offline_batch": ScoringPolicy(
        preset_id="offline_batch",
        name="离线批处理",
        description="适用于批量打标、离线评测与 ETL 推理，TTFT 仅作诊断，宽松 TPOT 与 0.1% 错误容忍换取极限吞吐。",
        mode="weighted_utility",
        dimensions=(
            ScoringDimensionSpec("goodput_tok_s_per_gpu", "单卡有效吞吐", "maximize", 80.0, 0.35, None, "tok/s/GPU"),
            ScoringDimensionSpec("efficiency_tok_s_per_gpu", "单卡能效吞吐", "maximize", 15.0, 0.35, None, "tok/s/GPU"),
            ScoringDimensionSpec("hbm_headroom_pct", "显存安全余量", "maximize", 5.0, 0.35, SloBand(12.0, 8.0, "maximize", "diagnostic"), "%", bounded=True),
            ScoringDimensionSpec("s2b_tpot_p95_ms", "生成延迟 TPOT P95", "minimize", 0.0, 0.35, SloBand(100.0, 150.0, "minimize", "hard_gate"), "ms"),
            ScoringDimensionSpec("ttft_p95_ms", "首字延迟 TTFT P95", "minimize", 0.0, 0.35, SloBand(30000.0, 60000.0, "minimize", "diagnostic"), "ms"),
        ),
        goodput_slo_ttft_p95_ms=None,
        goodput_slo_tpot_p95_ms=100.0,
        max_error_rate=0.001,
    ),
    "quality_locked": ScoringPolicy(
        preset_id="quality_locked",
        name="质量无损调优",
        description="适用于量化、投机解码与草稿模型对比，强制启用 P0 质量门禁且基准退化 > 0.5pp 一票否决。",
        mode="weighted_utility",
        dimensions=(
            ScoringDimensionSpec("goodput_tok_s_per_gpu", "单卡有效吞吐", "maximize", 45.0, 0.35, None, "tok/s/GPU"),
            ScoringDimensionSpec("quality_score_pct", "质量基准保持率", "maximize", 25.0, 0.35, SloBand(99.5, 99.0, "maximize", "hard_gate", 0.0, 0.5), "%", bounded=True),
            ScoringDimensionSpec("ttft_p95_ms", "首字延迟 TTFT P95", "minimize", 15.0, 0.35, SloBand(2000.0, 3500.0, "minimize", "soft_penalty", 6.0), "ms"),
            ScoringDimensionSpec("s2b_tpot_p95_ms", "生成延迟 TPOT P95", "minimize", 15.0, 0.35, SloBand(45.0, 55.0, "minimize", "hard_gate"), "ms"),
        ),
        goodput_slo_ttft_p95_ms=2000.0,
        goodput_slo_tpot_p95_ms=45.0,
        max_error_rate=0.0,
        platform_invariants=PlatformInvariants(
            p0_quality_gates={
                "empty_content_count_max": 0,
                "tag_leak_count_max": 0,
                "ufffd_count_max": 0,
                "lcb45_delta_vs_quality_anchor_min": -0.005,
            }
        ),
    ),
    "strict_pareto": ScoringPolicy(
        preset_id="strict_pareto",
        name="严苛帕累托（兼容）",
        description="100% 兼容历史 GuardrailPolicy 默认红黄绿线与纯帕累托支配裁决规则，不做标量加权。",
        mode="strict_pareto",
        dimensions=(),
        goodput_slo_ttft_p95_ms=2000.0,
        goodput_slo_tpot_p95_ms=50.0,
        max_error_rate=0.0,
        multiplicity_correction="none",
    ),
}

PRESET_ORDER: tuple[str, ...] = (
    "interactive_chat",
    "throughput_first",
    "long_context_reasoning",
    "offline_batch",
    "quality_locked",
    "strict_pareto",
)


def recommend_scoring_preset(atoms: Iterable[str] | None) -> tuple[str, str]:
    """Recommend the best Scorecard v2 preset ID and Chinese rationale for selected workload atoms."""
    tokens = [str(a or "").strip().lower() for a in (atoms or ()) if str(a or "").strip()]
    joined = " ".join(tokens)
    if any(k in joined for k in ("intel", "parity", "tool_call", "structured_json", "quality", "spec_decode")):
        return "quality_locked", "检测到质量/一致性/投机解码评测负载，推荐「质量无损调优」并强制质量非劣效硬门禁。"
    if any(k in joined for k in ("long_context", "context_length", "64k", "128k", "256k", "snowball", "reasoning", "rag", "coding_long")):
        return "long_context_reasoning", "检测到长上下文/思考型负载，推荐「长上下文 / 思考」并解除 2000ms TTFT 硬编码限制。"
    if any(k in joined for k in ("batch", "offline", "throughput", "concurrency_sweep", "heavy_tail", "saturation", "max_capacity")):
        return "throughput_first", "检测到高并发吞吐/压测扫描负载，推荐「高吞吐成本优先」聚焦单卡有效吞吐与显存边际。"
    return "interactive_chat", "默认推荐「实时对话交互」，综合平衡单卡吞吐、首字 TTFT 与生成 TPOT（TTFT 纳入主显著性判定）。"


def list_scoring_presets(atoms: Iterable[str] | None = None) -> dict[str, Any]:
    """Return canonical preset catalog plus optional workload-aware recommendation."""
    rec_id, rec_reason = recommend_scoring_preset(atoms) if atoms else ("interactive_chat", "默认对话交互场景预设。")
    return {
        "presets": [SCORING_PRESETS[pid].to_dict() for pid in PRESET_ORDER],
        "recommended_preset_id": rec_id,
        "recommendation_reason": rec_reason,
    }


__all__ = [
    "ERROR_RATE_HARD_MAX",
    "PRESET_ALIASES",
    "PRESET_ORDER",
    "RAM_LIVE_ABORT_PCT_MAX",
    "SCORING_PRESETS",
    "WEIGHT_METRIC_ALIASES",
    "EvidenceGrade",
    "PlatformInvariants",
    "ScorecardDecision",
    "ScoringDimensionSpec",
    "ScoringPolicy",
    "SloBand",
    "decision_to_canonical_verdict",
    "list_scoring_presets",
    "recommend_scoring_preset",
]
