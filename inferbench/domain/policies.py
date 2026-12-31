"""Domain policies: SLA gates, unattended retry/circuit-breaker rules, clock skew & redaction."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, fields
from types import MappingProxyType
from typing import Any

from inferbench.domain.memory_policy import attribute_memory_pct, describe_memory_attribution
from inferbench.domain.models import GateVerdict, NormalizedBenchResult

# Hardware & SLA hard guardrails (binary GiB basis)
HBM_PEAK_PCT_LIMIT = 92.0
HBM_LIVE_ABORT_PCT = 95.0
RAM_PEAK_PCT_LIMIT = 85.0
TPOT_P95_MS_LIMIT = 45.0
TTFT_HARD_TIMEOUT_MS = 120_000.0
CLOCK_SKEW_WARN_MS = 100.0

# S1 Topology A/B (1xTP8 vs 2xTP4) relative thresholds
S1_TTFT_IMPROVEMENT_RATIO = 0.85
S1_TPOT_REGRESSION_RATIO = 1.15

# Profiles whose documented purpose is to intentionally provoke KV-cache eviction and
# retraction.  Their retracted_delta is recorded for diagnosis, not treated as a
# zero-tolerance failure, unless a caller opts back into strict gating.
EVICTION_INTENT_PROFILES = frozenset({"kv_cache_eviction_thrash"})


def retractions_expected_enabled(setting: bool | None, profile: str) -> bool:
    """Resolve tri-state retraction policy (None = infer from experiment intent)."""
    if setting is not None:
        return bool(setting)
    return str(profile or "").strip().lower() in EVICTION_INTENT_PROFILES

# Default unattended orchestrator retry & circuit breaker policy
DEFAULT_MAX_STAGE_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SEC = (5.0, 15.0, 30.0)
MAX_WAIT_SECONDS = 95
NODE_HEARTBEAT_TIMEOUT_SEC = 90

_VALID_TCP_PORT_RE = r"(?:[1-9]\d{0,3}|[1-5]\d{4}|6[0-4]\d{3}|65[0-4]\d{2}|655[0-2]\d|6553[0-5])"
_IPV4_DOTTED_RE = r"(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(?:\.(?:25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}"
_SGLANG_WORKER_HOST_RE = (
    r"(?:\[[0-9A-Fa-f:]+\]"
    r"|" + _IPV4_DOTTED_RE + r"|(?i:localhost)"
    r"|[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+"
    r"|[A-Za-z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*-\d+)"
)
_SGLANG_DP_WORKER_URL_EXEMPT_RE = (
    r"(?i:https?)://"
    + _SGLANG_WORKER_HOST_RE
    + r":"
    + _VALID_TCP_PORT_RE
    + r"@(?:0|[1-9]\d{0,2})(?=$|[/\?#\s,'\"\)\]\};])"
)
_DSN_PASSWORD_RE: re.Pattern[str] = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(?!" + _SGLANG_DP_WORKER_URL_EXEMPT_RE + r")"
    r"((?:[A-Za-z][A-Za-z0-9+.-]*://|://)(?!\[[^\]/\s@]+\]:)[^/\s:@'\"()\[\]{};]*:)"
    r"(?!\*\*\*)[^/\s@]{4,}(@)"
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{16,}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+(?!\*\*\*)[A-Za-z0-9._~+/=-]{12,}")),
    ("cluster_token", re.compile(r"(?i)(X-Cluster-Token[\"']?\s*[:=]\s*[\"']?)(?!\*\*\*|REDACTED)([^\"'\s,}\]]{8,})")),
    (
        "kv_secret",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|HF_TOKEN|SECRET_KEY|PASSWORD|PASSWD|CLUSTER_TOKEN|DATABASE_URL))\b[\"']?\s*[:=]\s*[\"']?(?!\*\*\*|REDACTED|null|\"\"|''|\s*$)(?:postgres(?:ql)?://[^/\s:@]*:[^/\s@]+@|[A-Za-z0-9._~+/=-]{8,})"
        ),
    ),
    ("dsn_password", _DSN_PASSWORD_RE),
)

# Guardrail: forbid raw 256K prompt body fields in request traces
FORBIDDEN_TRACE_BODY_KEYS = frozenset({
    "prompt",
    "raw_prompt",
    "messages",
    "prompt_text",
    "input_text",
    "response_text",
})


@dataclass(frozen=True)
class GateCheck:
    name: str
    passed: bool
    actual: Any
    threshold: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "passed": self.passed,
            "actual": self.actual,
            "threshold": self.threshold,
            "detail": self.detail,
        }


def _parse_int_criterion(name: str, value: Any, *, lo: int = 0, hi: int = 1_000_000) -> int:
    if isinstance(value, bool):
        raise ValueError(f"Acceptance criterion {name!r} must be an integer, got bool")
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Acceptance criterion {name!r} must be an integer, got {value!r}") from exc
    if float(value) != float(parsed):
        raise ValueError(f"Acceptance criterion {name!r} must be an integer, got {value!r}")
    if parsed < lo or parsed > hi:
        raise ValueError(f"Acceptance criterion {name!r} must be in [{lo}, {hi}], got {parsed}")
    return parsed


def _parse_float_criterion(name: str, value: Any, *, lo: float, hi: float) -> float:
    if isinstance(value, bool):
        raise ValueError(f"Acceptance criterion {name!r} must be a number, got bool")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Acceptance criterion {name!r} must be a number, got {value!r}") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"Acceptance criterion {name!r} must be finite, got {value!r}")
    if parsed < lo or parsed > hi:
        raise ValueError(f"Acceptance criterion {name!r} must be in [{lo}, {hi}], got {parsed}")
    return round(parsed, 4)


def _parse_bool_criterion(name: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in ("1", "true", "yes", "on"):
            return True
        if lowered in ("0", "false", "no", "off", ""):
            return False
    raise ValueError(f"Acceptance criterion {name!r} must be a boolean, got {value!r}")


@dataclass(frozen=True)
class AcceptanceCriteria:
    """Per-experiment acceptance gate thresholds layered on top of standard defaults."""

    error_count_max: int = 0
    retracted_delta_max: int = 0
    ttft_gt_120s_max: int = 0
    hbm_peak_pct_limit: float = HBM_PEAK_PCT_LIMIT
    ram_peak_pct_limit: float = RAM_PEAK_PCT_LIMIT
    tpot_p95_ms_limit: float = TPOT_P95_MS_LIMIT
    ttft_p95_ms_limit: float | None = None
    min_agg_output_tps: float | None = None
    s1_ttft_improvement_ratio: float = S1_TTFT_IMPROVEMENT_RATIO
    s1_tpot_regression_ratio: float = S1_TPOT_REGRESSION_RATIO
    expected_retractions: bool | None = None

    @classmethod
    def standard(cls) -> AcceptanceCriteria:
        return cls()

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_count_max": self.error_count_max,
            "retracted_delta_max": self.retracted_delta_max,
            "ttft_gt_120s_max": self.ttft_gt_120s_max,
            "hbm_peak_pct_limit": self.hbm_peak_pct_limit,
            "ram_peak_pct_limit": self.ram_peak_pct_limit,
            "tpot_p95_ms_limit": self.tpot_p95_ms_limit,
            "ttft_p95_ms_limit": self.ttft_p95_ms_limit,
            "min_agg_output_tps": self.min_agg_output_tps,
            "s1_ttft_improvement_ratio": self.s1_ttft_improvement_ratio,
            "s1_tpot_regression_ratio": self.s1_tpot_regression_ratio,
            "expected_retractions": self.expected_retractions,
        }

    def diff_from_standard(self) -> dict[str, dict[str, Any]]:
        std = self.standard().to_dict()
        cur = self.to_dict()
        return {
            key: {"standard": std[key], "effective": cur[key]}
            for key in std
            if cur[key] != std[key]
        }

    @property
    def is_custom(self) -> bool:
        return bool(self.diff_from_standard())


def resolve_acceptance_criteria(
    overrides: Mapping[str, Any] | AcceptanceCriteria | None = None,
) -> AcceptanceCriteria:
    """Resolve effective acceptance criteria by layering overrides onto standard defaults."""
    if overrides is None:
        return AcceptanceCriteria.standard()
    if isinstance(overrides, AcceptanceCriteria):
        return overrides
    if not isinstance(overrides, Mapping):
        raise ValueError("acceptance_criteria must be a mapping or AcceptanceCriteria")

    defaults = AcceptanceCriteria.standard()

    def _present(key: str) -> bool:
        return key in overrides and overrides[key] is not None and str(overrides[key]).strip() != ""

    return AcceptanceCriteria(
        error_count_max=(
            _parse_int_criterion("error_count_max", overrides["error_count_max"], lo=0, hi=100_000)
            if _present("error_count_max")
            else defaults.error_count_max
        ),
        retracted_delta_max=(
            _parse_int_criterion("retracted_delta_max", overrides["retracted_delta_max"], lo=0, hi=100_000)
            if _present("retracted_delta_max")
            else defaults.retracted_delta_max
        ),
        ttft_gt_120s_max=(
            _parse_int_criterion("ttft_gt_120s_max", overrides["ttft_gt_120s_max"], lo=0, hi=100_000)
            if _present("ttft_gt_120s_max")
            else defaults.ttft_gt_120s_max
        ),
        hbm_peak_pct_limit=(
            _parse_float_criterion("hbm_peak_pct_limit", overrides["hbm_peak_pct_limit"], lo=10.0, hi=100.0)
            if _present("hbm_peak_pct_limit")
            else defaults.hbm_peak_pct_limit
        ),
        ram_peak_pct_limit=(
            _parse_float_criterion("ram_peak_pct_limit", overrides["ram_peak_pct_limit"], lo=10.0, hi=100.0)
            if _present("ram_peak_pct_limit")
            else defaults.ram_peak_pct_limit
        ),
        tpot_p95_ms_limit=(
            _parse_float_criterion("tpot_p95_ms_limit", overrides["tpot_p95_ms_limit"], lo=1.0, hi=10_000.0)
            if _present("tpot_p95_ms_limit")
            else defaults.tpot_p95_ms_limit
        ),
        ttft_p95_ms_limit=(
            _parse_float_criterion("ttft_p95_ms_limit", overrides["ttft_p95_ms_limit"], lo=1.0, hi=600_000.0)
            if _present("ttft_p95_ms_limit")
            else None
        ),
        min_agg_output_tps=(
            _parse_float_criterion("min_agg_output_tps", overrides["min_agg_output_tps"], lo=0.1, hi=1_000_000.0)
            if _present("min_agg_output_tps")
            else None
        ),
        s1_ttft_improvement_ratio=(
            _parse_float_criterion(
                "s1_ttft_improvement_ratio", overrides["s1_ttft_improvement_ratio"], lo=0.1, hi=5.0
            )
            if _present("s1_ttft_improvement_ratio")
            else defaults.s1_ttft_improvement_ratio
        ),
        s1_tpot_regression_ratio=(
            _parse_float_criterion(
                "s1_tpot_regression_ratio", overrides["s1_tpot_regression_ratio"], lo=0.1, hi=5.0
            )
            if _present("s1_tpot_regression_ratio")
            else defaults.s1_tpot_regression_ratio
        ),
        expected_retractions=(
            None
            if "expected_retractions" in overrides
            and (overrides["expected_retractions"] is None or str(overrides["expected_retractions"]).strip() == "")
            else _parse_bool_criterion("expected_retractions", overrides["expected_retractions"])
            if "expected_retractions" in overrides
            else False
            if _present("retracted_delta_max")
            else defaults.expected_retractions
        ),
    )


@dataclass(frozen=True)
class GateEvaluation:
    verdict: GateVerdict
    checks: tuple[GateCheck, ...]
    recommendation: str = ""
    p0_safety: GateEvaluation | None = None
    p1_slo: GateEvaluation | None = None
    criteria: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "verdict": self.verdict.value,
            "recommendation": self.recommendation,
            "checks": [c.to_dict() for c in self.checks],
        }
        if self.p0_safety is not None:
            out["p0_safety"] = self.p0_safety.to_dict()
        if self.p1_slo is not None:
            out["p1_slo"] = self.p1_slo.to_dict()
        if self.criteria:
            out["criteria"] = dict(self.criteria)
        return out


@dataclass(frozen=True, init=False)
class GuardrailPolicy:
    """Structured, tighten-only guardrail policy (YAML canonical shape)."""

    error_count_max: int
    retracted_delta_max: int
    ttft_gt_120s_count_max: int
    hbm_peak_pct_max: float
    ram_peak_pct_max: float
    quality_gates: dict[str, float | int] | None
    p1_slo_targets: dict[str, dict[str, float]]
    noise_floor_pct: float
    expected_retractions: bool | None

    @staticmethod
    def _comparable(value: Any) -> Any:
        if isinstance(value, MappingProxyType):
            return {str(k): GuardrailPolicy._comparable(v) for k, v in value.items()}
        if isinstance(value, dict):
            return {str(k): GuardrailPolicy._comparable(v) for k, v in value.items()}
        return value

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, GuardrailPolicy):
            return NotImplemented
        return all(
            self._comparable(getattr(self, f.name)) == self._comparable(getattr(other, f.name))
            for f in fields(self)
        )

    def __init__(self, p0_safety_floor: Any = None, p0_quality_gates: Any = None,
                 p1_slo_targets: dict[str, dict[str, float]] | None = None,
                 noise_floor_pct: float = 3.0, expected_retractions: Any = None, **kwargs: Any) -> None:
        def number(name: str, value: Any, *, integer: bool = False, minimum: float | None = None,
                   maximum: float | None = None) -> float | int:
            if isinstance(value, bool):
                raise ValueError(f"{name} must be a finite number, not bool")
            try:
                num = float(value)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"{name} must be a finite number") from exc
            if not math.isfinite(num):
                raise ValueError(f"{name} must be finite")
            if integer:
                if not num.is_integer():
                    raise ValueError(f"{name} must be an integer")
                num = int(num)
            if minimum is not None and num < minimum:
                raise ValueError(f"{name} must be >= {minimum}")
            if maximum is not None and num > maximum:
                raise ValueError(f"{name} must be <= {maximum}")
            return num

        def freeze(value: Any) -> Any:
            if isinstance(value, dict):
                return MappingProxyType({str(k): freeze(v) for k, v in value.items()})
            return value

        if p0_safety_floor is not None and not isinstance(p0_safety_floor, dict):
            raise ValueError("p0_safety_floor must be an object")
        floor = dict(p0_safety_floor or {})
        def pick(name: str, default: Any) -> Any:
            return kwargs[name] if name in kwargs else floor.get(name, default)
        object.__setattr__(self, "error_count_max", int(number("error_count_max", pick("error_count_max", 0), integer=True, minimum=0, maximum=0)))
        object.__setattr__(self, "retracted_delta_max", int(number("retracted_delta_max", pick("retracted_delta_max", 0), integer=True, minimum=0, maximum=0)))
        object.__setattr__(self, "ttft_gt_120s_count_max", int(number("ttft_gt_120s_count_max", pick("ttft_gt_120s_count_max", 0), integer=True, minimum=0, maximum=0)))
        object.__setattr__(self, "hbm_peak_pct_max", float(number("hbm_peak_pct_max", pick("hbm_peak_pct_max", 92.0), minimum=0.0, maximum=HBM_PEAK_PCT_LIMIT)))
        object.__setattr__(self, "ram_peak_pct_max", float(number("ram_peak_pct_max", pick("ram_peak_pct_max", 85.0), minimum=0.0, maximum=RAM_PEAK_PCT_LIMIT)))
        if self.error_count_max > 0 or self.retracted_delta_max > 0 or self.ttft_gt_120s_count_max > 0:
            raise ValueError("P0 safety floor cannot be loosened")
        if self.hbm_peak_pct_max > HBM_PEAK_PCT_LIMIT or self.ram_peak_pct_max > RAM_PEAK_PCT_LIMIT:
            raise ValueError("P0 safety floor cannot be loosened")
        quality = p0_quality_gates if p0_quality_gates is not None else kwargs.get("quality_gates")
        if quality is not None and not isinstance(quality, dict):
            raise ValueError("p0_quality_gates must be an object")
        if quality is not None:
            quality = {str(k): v for k, v in dict(quality).items() if v is not None}
        for flat in ("tag_leak_count_max", "ufffd_count_max", "empty_content_count_max", "dp_accept_spread_max", "lcb45_delta_vs_quality_anchor_min"):
            if flat in kwargs:
                if quality is None:
                    quality = {}
                if kwargs[flat] is not None:
                    quality[flat] = kwargs[flat]
        if quality is not None:
            for count_key in ("tag_leak_count_max", "empty_content_count_max", "ufffd_count_max"):
                if count_key in quality:
                    number(count_key, quality[count_key], integer=True, minimum=0, maximum=0)
            for key in ("dp_accept_spread_max",):
                if key in quality:
                    number(key, quality[key], minimum=0.0, maximum=0.8)
            if "lcb45_delta_vs_quality_anchor_min" in quality:
                number("lcb45_delta_vs_quality_anchor_min", quality["lcb45_delta_vs_quality_anchor_min"], minimum=-1.0)
            for key, value in quality.items():
                if key in {"tag_leak_count_max", "empty_content_count_max", "ufffd_count_max", "dp_accept_spread_max", "lcb45_delta_vs_quality_anchor_min"}:
                    continue
                parsed = number(str(key), value, minimum=0.0 if str(key).endswith("_max") else None)
                quality[str(key)] = parsed
            quality = {str(k): v for k, v in quality.items()}
            if not quality:
                quality = None
        object.__setattr__(self, "quality_gates", freeze(quality) if quality is not None else None)
        defaults = {
            "s2b_tpot_p95_ms": {"green_max": 45.0, "yellow_max": 50.0},
            "s2b_hot_cache_hit_rate": {"green_min": 0.90, "yellow_min": 0.85},
            "s3_short_ttft_p95_regression_pct": {"green_max": 20.0, "yellow_max": 20.0},
        }
        merged = {k: dict(v) for k, v in defaults.items()}
        for raw_key, val in (p1_slo_targets or {}).items():
            key = str(raw_key)
            if not key.strip():
                raise ValueError("p1 SLO metric name must be non-empty")
            if isinstance(val, dict):
                band = dict(val)
                if not band:
                    raise ValueError(f"{key} SLO target cannot be empty")
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                default_band = defaults.get(key, {})
                higher_is_better = any(k.endswith("_min") for k in default_band) or key.endswith("_min") or key.endswith("_rate")
                band = {"green_min" if higher_is_better else "green_max": val}
            else:
                raise ValueError(f"{key} SLO target must be a numeric threshold or band")
            allowed = {"green_min", "yellow_min", "green_max", "yellow_max"}
            if set(band) - allowed:
                raise ValueError(f"{key} SLO target has unknown band keys")
            if any(k.endswith("_min") for k in band) and any(k.endswith("_max") for k in band):
                raise ValueError(f"{key} SLO target mixes min and max directions")
            for k, v in band.items():
                band[k] = float(number(f"{key}.{k}", v, minimum=0.0))
            effective = {**defaults.get(key, {}), **band}
            if any(k.endswith("_min") for k in effective) and any(k.endswith("_max") for k in effective):
                raise ValueError(f"{key} SLO target mixes min and max directions after defaults")
            if any(k.endswith("_min") for k in effective):
                green = float(effective.get("green_min", effective.get("yellow_min")))
                yellow = float(effective.get("yellow_min", green))
                if green < yellow:
                    raise ValueError(f"{key} min SLO requires green >= yellow")
            elif any(k.endswith("_max") for k in effective):
                green = float(effective.get("green_max", effective.get("yellow_max")))
                yellow = float(effective.get("yellow_max", green))
                if green > yellow:
                    raise ValueError(f"{key} max SLO requires green <= yellow")
            if key in defaults:
                base = defaults[key]
                if any(k.endswith("_min") for k in base):
                    base_green = float(base.get("green_min", base.get("yellow_min")))
                    base_yellow = float(base.get("yellow_min", base_green))
                    if green < base_green or yellow < base_yellow:
                        raise ValueError("P1 SLO targets cannot be loosened")
                else:
                    base_green = float(base.get("green_max", base.get("yellow_max")))
                    base_yellow = float(base.get("yellow_max", base_green))
                    if green > base_green or yellow > base_yellow:
                        raise ValueError("P1 SLO targets cannot be loosened")
            merged[key] = {**effective, **({"green_min": green, "yellow_min": yellow} if any(k.endswith("_min") for k in effective) else {"green_max": green, "yellow_max": yellow})}
        object.__setattr__(self, "p1_slo_targets", freeze(merged))
        object.__setattr__(self, "noise_floor_pct", float(number("noise_floor_pct", noise_floor_pct, minimum=0.0)))
        if expected_retractions is not None:
            expected_retractions = _parse_bool_criterion("expected_retractions", expected_retractions)
        object.__setattr__(self, "expected_retractions", expected_retractions)

    @property
    def p0_safety_floor(self) -> dict[str, Any]:
        return {"error_count_max": self.error_count_max, "retracted_delta_max": self.retracted_delta_max,
                "ttft_gt_120s_count_max": self.ttft_gt_120s_count_max, "hbm_peak_pct_max": self.hbm_peak_pct_max,
                "ram_peak_pct_max": self.ram_peak_pct_max}

    @property
    def p0_quality_gates(self) -> dict[str, Any] | None:
        return None if self.quality_gates is None else {k: dict(v) if isinstance(v, MappingProxyType) else v for k, v in self.quality_gates.items()}

    def to_dict(self) -> dict[str, Any]:
        return {"p0_safety_floor": self.p0_safety_floor, "p0_quality_gates": self.p0_quality_gates or {},
                "p1_slo_targets": {k: dict(v) for k, v in self.p1_slo_targets.items()}, "noise_floor_pct": self.noise_floor_pct,
                "expected_retractions": self.expected_retractions}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> GuardrailPolicy:
        src = dict(data or {})
        return cls(p0_safety_floor=src.get("p0_safety_floor"), p0_quality_gates=src.get("p0_quality_gates"),
                   p1_slo_targets=src.get("p1_slo_targets"), noise_floor_pct=float(src.get("noise_floor_pct", 3.0)),
                   expected_retractions=src.get("expected_retractions", None))


def _memory_gate_check(
    name: str,
    measured: float | None,
    *,
    baseline: float | None,
    static_reserved: float | None,
    limit: float,
    label: str,
    missing_passed: bool = True,
    missing_detail: str = "metric unavailable",
) -> GateCheck:
    attr = attribute_memory_pct(measured, baseline_pct=baseline, static_reserved_pct=static_reserved)
    if attr.pressure_pct is None:
        return GateCheck(name, missing_passed, measured, f"<= {limit}% live headroom", missing_detail)
    return GateCheck(
        name,
        attr.pressure_pct <= limit,
        round(attr.pressure_pct, 2),
        f"<= {limit}% live headroom",
        describe_memory_attribution(label, attr),
    )


def _retracted_delta_gate_check(actual: int | None, *, limit: int, expected: bool) -> GateCheck:
    """Record expected eviction retractions without turning them into a safety failure."""
    if expected:
        return GateCheck(
            name="retracted_delta",
            passed=True,
            actual=actual if actual is not None else "unavailable",
            threshold="observed (intentional eviction)",
            detail="Expected retraction metric is recorded for diagnosis, not treated as FAIL or abort",
        )
    return GateCheck(
        name="retracted_delta",
        passed=actual is not None and actual <= limit,
        actual=actual,
        threshold=f"<= {limit}" if limit > 0 else "== 0",
    )


def models_probe_available(probe: Mapping[str, Any] | None) -> bool:
    """Whether a node model-probe payload proves at least one OpenAI model is available."""
    if not isinstance(probe, Mapping) or probe.get("ok") is False:
        return False
    endpoints = probe.get("endpoints")
    if isinstance(endpoints, (list, tuple)):
        if endpoints:
            return any(
                isinstance(ep, Mapping)
                and ep.get("ok") is not False
                and bool(ep.get("models"))
                for ep in endpoints
            )
        return False
    models = probe.get("models")
    return isinstance(models, (list, tuple, set)) and len(models) > 0


def _agent_health_probe_ok(extra: Mapping[str, Any]) -> bool:
    if extra.get("agent_health_error"):
        return False
    health = extra.get("agent_health")
    if not isinstance(health, Mapping):
        return True
    if health.get("ok") is False:
        return False
    status = health.get("status")
    if status is None or status is True:
        return True
    return str(status).strip().lower() in ("ok", "healthy")


def evaluate_env_probe_gate(result: NormalizedBenchResult) -> GateEvaluation:
    """Lightweight liveness gate: connectivity/model availability/collector health only.

    Deliberately excludes workload saturation/latency/eviction gates: an env_probe stage
    performs no generation load and must not fail on ambient hardware or performance baselines.
    """
    extra = result.extra if isinstance(result.extra, Mapping) else {}
    connectivity_ok = int(result.error_count or 0) == 0 and int(result.ok_count or 0) >= 1
    checks: list[GateCheck] = [
        GateCheck(
            name="env_probe_connectivity",
            passed=connectivity_ok,
            actual={"error_count": result.error_count, "ok_count": result.ok_count},
            threshold="error_count == 0 and ok_count >= 1",
        )
    ]
    if extra.get("agent_health_error") or "agent_health" in extra:
        checks.append(
            GateCheck(
                name="env_probe_agent_health",
                passed=_agent_health_probe_ok(extra),
                actual=extra.get("agent_health", extra.get("agent_health_error")),
                threshold="status in {ok, healthy}",
            )
        )
    if "models_probe_error" in extra and extra.get("models_probe_error") is not None:
        checks.append(
            GateCheck(
                name="env_probe_model_availability",
                passed=False,
                actual=extra.get("models_probe_error") or "model probe failed",
                threshold=">= 1 model available",
            )
        )
    elif "models_probe" in extra:
        probe = extra.get("models_probe")
        avail = models_probe_available(probe if isinstance(probe, Mapping) else None)
        model_ok = avail and not (
            bool(extra.get("require_model_loaded")) and extra.get("target_model_loaded") is False
        )
        detail = ""
        if avail and not model_ok:
            detail = (
                f"target model {extra.get('target_model')!r} not found in loaded models "
                f"{extra.get('loaded_models')!r}"
            )
        checks.append(
            GateCheck(
                name="env_probe_model_availability",
                passed=model_ok,
                actual=probe,
                threshold="target model loaded" if extra.get("require_model_loaded") else ">= 1 model available",
                detail=detail,
            )
        )
    if "collector_status" in extra:
        status = str(extra.get("collector_status") or "").strip().lower()
        checks.append(
            GateCheck(
                name="env_probe_collector_health",
                passed=status in ("ok", "healthy"),
                actual=status or "unavailable",
                threshold="status in {ok, healthy}",
            )
        )
    all_ok = all(check.passed for check in checks)
    return GateEvaluation(
        verdict=GateVerdict.PASS if all_ok else GateVerdict.FAIL,
        checks=tuple(checks),
        recommendation="ENV_PROBE_PASS" if all_ok else "ENV_PROBE_FAIL",
        criteria={"gate_scope": "env_probe_liveness"},
    )


def evaluate_safety_gates(
    result: NormalizedBenchResult,
    policy: GuardrailPolicy | None = None,
    *,
    criteria: AcceptanceCriteria | Mapping[str, Any] | None = None,
) -> GateEvaluation:
    """Evaluate single-run fail-closed safety guardrails using standard or custom criteria.

    Note: ``env_probe`` performs no generation load, so it intentionally dispatches to
    :func:`evaluate_env_probe_gate` (liveness checks only) even when workload ``policy``
    or ``criteria`` are supplied.
    """
    if result.profile == "env_probe":
        return evaluate_env_probe_gate(result)
    if policy is not None:
        return _evaluate_guardrail_policy(result, policy)
    eff = resolve_acceptance_criteria(criteria)
    checks: list[GateCheck] = [
        GateCheck(
            name="error_count",
            passed=result.error_count <= eff.error_count_max,
            actual=result.error_count,
            threshold=f"<= {eff.error_count_max}" if eff.error_count_max > 0 else "== 0",
        ),
    ]
    if result.retracted_delta is not None:
        checks.append(
            _retracted_delta_gate_check(
                result.retracted_delta,
                limit=eff.retracted_delta_max,
                expected=retractions_expected_enabled(eff.expected_retractions, result.profile),
            )
        )
    if result.ttft_gt_120s_count is not None:
        checks.append(
            GateCheck(
                name="ttft_gt_120s_count",
                passed=result.ttft_gt_120s_count <= eff.ttft_gt_120s_max,
                actual=result.ttft_gt_120s_count,
                threshold=f"<= {eff.ttft_gt_120s_max}" if eff.ttft_gt_120s_max > 0 else "== 0",
            )
        )
    if result.hbm_peak_pct is not None:
        checks.append(_memory_gate_check(
            "hbm_peak_pct", result.hbm_peak_pct, baseline=result.hbm_baseline_pct,
            static_reserved=result.hbm_static_reserved_pct, limit=eff.hbm_peak_pct_limit, label="HBM",
        ))
    if result.ram_peak_pct is not None:
        checks.append(_memory_gate_check(
            "ram_peak_pct", result.ram_peak_pct, baseline=result.ram_baseline_pct,
            static_reserved=result.ram_static_reserved_pct, limit=eff.ram_peak_pct_limit, label="RAM",
        ))
    if result.tpot_p95_ms is not None:
        checks.append(
            GateCheck(
                name="tpot_p95_ms",
                passed=result.tpot_p95_ms <= eff.tpot_p95_ms_limit,
                actual=round(result.tpot_p95_ms, 2),
                threshold=f"<= {eff.tpot_p95_ms_limit} ms",
            )
        )
    if eff.ttft_p95_ms_limit is not None:
        checks.append(
            GateCheck(
                name="ttft_p95_ms",
                passed=result.ttft_p95_ms is not None and result.ttft_p95_ms <= eff.ttft_p95_ms_limit,
                actual=round(result.ttft_p95_ms, 2) if result.ttft_p95_ms is not None else "unavailable",
                threshold=f"<= {eff.ttft_p95_ms_limit} ms",
            )
        )
    if eff.min_agg_output_tps is not None:
        checks.append(
            GateCheck(
                name="agg_output_tps",
                passed=result.agg_output_tps is not None and result.agg_output_tps >= eff.min_agg_output_tps,
                actual=round(result.agg_output_tps, 2) if result.agg_output_tps is not None else "unavailable",
                threshold=f">= {eff.min_agg_output_tps} tok/s",
            )
        )

    semantic_scope = str((result.extra or {}).get("semantic_scope") or "").strip().lower()
    is_generic_scope = semantic_scope == "generic"
    unobserved_metrics: list[str] = []
    if is_generic_scope:
        checks.append(
            GateCheck(
                name="atomic_semantic_scope",
                passed=False,
                actual="generic",
                threshold="== full",
                detail="Generic external engine run cannot pass atomic semantic gate",
            )
        )
    else:
        for metric_name, metric_value in (
            ("retracted_delta", result.retracted_delta),
            ("ttft_gt_120s_count", result.ttft_gt_120s_count),
        ):
            if metric_value is None:
                unobserved_metrics.append(metric_name)
                checks.append(
                    GateCheck(
                        name=metric_name,
                        passed=False,
                        actual="unavailable",
                        threshold="observed",
                        detail="Safety metric was not observed; treated as warning instead of hard failure",
                    )
                )

    criteria_meta = eff.to_dict() if eff.is_custom else {}
    non_blocking = {"atomic_semantic_scope", *unobserved_metrics}
    safety_ok = all(c.passed for c in checks if c.name not in non_blocking)
    if not safety_ok:
        return GateEvaluation(
            verdict=GateVerdict.FAIL,
            checks=tuple(checks),
            recommendation="FAIL_GUARDRAIL",
            criteria=criteria_meta,
        )
    if is_generic_scope:
        return GateEvaluation(
            verdict=GateVerdict.WARN,
            checks=tuple(checks),
            recommendation="GENERIC_ONLY",
            criteria=criteria_meta,
        )
    if unobserved_metrics:
        return GateEvaluation(
            verdict=GateVerdict.WARN,
            checks=tuple(checks),
            recommendation="MISSING_SAFETY_METRICS",
            criteria=criteria_meta,
        )
    return GateEvaluation(
        verdict=GateVerdict.PASS,
        checks=tuple(checks),
        recommendation="PASS",
        criteria=criteria_meta,
    )


def _evaluate_guardrail_policy(result: NormalizedBenchResult, policy: GuardrailPolicy) -> GateEvaluation:
    """Two-dimensional P0 safety / P1 SLO evaluation without changing legacy no-policy behavior."""
    extra = result.extra or {}
    semantic_scope = str(extra.get("semantic_scope") or "").strip().lower()
    full_scope = semantic_scope != "generic"
    p0: list[GateCheck] = []
    def add_max(name: str, actual: float | int | None, limit: float | int, *, required: bool = True) -> None:
        if actual is None:
            p0.append(GateCheck(name, not required, actual, f"<= {limit}", "metric unavailable"))
        else:
            p0.append(GateCheck(name, float(actual) <= float(limit), actual, f"<= {limit}"))
    add_max("error_count", result.error_count, policy.error_count_max)
    expected_retractions = retractions_expected_enabled(policy.expected_retractions, result.profile)
    if expected_retractions:
        p0.append(
            _retracted_delta_gate_check(
                result.retracted_delta,
                limit=policy.retracted_delta_max,
                expected=True,
            )
        )
    else:
        add_max("retracted_delta", result.retracted_delta, policy.retracted_delta_max, required=full_scope)
    add_max("ttft_gt_120s_count", result.ttft_gt_120s_count, policy.ttft_gt_120s_count_max, required=full_scope)
    p0.append(
        _memory_gate_check(
            "hbm_peak_pct",
            result.hbm_peak_pct,
            baseline=result.hbm_baseline_pct,
            static_reserved=result.hbm_static_reserved_pct,
            limit=policy.hbm_peak_pct_max,
            label="HBM",
            missing_passed=not full_scope,
        )
    )
    p0.append(
        _memory_gate_check(
            "ram_peak_pct",
            result.ram_peak_pct,
            baseline=result.ram_baseline_pct,
            static_reserved=result.ram_static_reserved_pct,
            limit=policy.ram_peak_pct_max,
            label="RAM",
            missing_passed=not full_scope,
        )
    )
    if policy.quality_gates:
        q = policy.quality_gates
        for key, attr in (("empty_content_count", "empty_content_count"), ("tag_leak_count", "tag_leak_count")):
            gate_name = key + "_max"
            if gate_name in q and q[gate_name] is not None:
                add_max(key, getattr(result, attr), q[gate_name])
        if q.get("ufffd_count_max") is not None:
            add_max("ufffd_count", extra.get("ufffd_count"), q["ufffd_count_max"])
        if q.get("dp_accept_spread_max") is not None:
            add_max("dp_accept_spread", extra.get("dp_accept_spread"), q["dp_accept_spread_max"])
        if q.get("lcb45_delta_vs_quality_anchor_min") is not None:
            actual = extra.get("lcb45_delta_vs_quality_anchor")
            minimum = float(q["lcb45_delta_vs_quality_anchor_min"])
            p0.append(GateCheck("lcb45_delta_vs_quality_anchor", actual is not None and float(actual) >= minimum, actual, f">= {minimum}"))
    if not full_scope:
        p0.append(GateCheck("atomic_semantic_scope", False, semantic_scope or "generic", "== full"))
    p0_ok = all(c.passed for c in p0)
    p0_eval = GateEvaluation(GateVerdict.PASS if p0_ok else GateVerdict.FAIL, tuple(p0), "P0_PASS" if p0_ok else "FAIL_GUARDRAIL")
    _optional_suite_p1 = frozenset({"s2b_hot_cache_hit_rate", "s3_short_ttft_p95_regression_pct"})
    p1_checks: list[GateCheck] = []
    level = "GREEN"
    measured_p1 = 0
    missing_required_p1 = False
    for metric, band in policy.p1_slo_targets.items():
        actual = extra.get(metric)
        if actual is None and metric == "s2b_tpot_p95_ms":
            actual = result.tpot_p95_ms
        if actual is None:
            if metric in _optional_suite_p1:
                p1_checks.append(GateCheck(metric, True, None, "not_in_suite", "N/A"))
            else:
                p1_checks.append(GateCheck(metric, False, None, "not_measured", "PENDING"))
                missing_required_p1 = True
            continue
        measured_p1 += 1
        val = float(actual)
        if "green_max" in band or "yellow_max" in band:
            green = float(band.get("green_max", band.get("yellow_max")))
            yellow = float(band.get("yellow_max", green))
            state = "GREEN" if val <= green else ("YELLOW" if val <= yellow else "RED")
            threshold = f"green<= {green}, yellow<= {yellow}"
        else:
            green = float(band.get("green_min", band.get("yellow_min")))
            yellow = float(band.get("yellow_min", green))
            state = "GREEN" if val >= green else ("YELLOW" if val >= yellow else "RED")
            threshold = f"green>= {green}, yellow>= {yellow}"
        p1_checks.append(GateCheck(metric, state == "GREEN", actual, threshold, state))
        if state == "RED" or (state == "YELLOW" and level == "GREEN"):
            level = state
    if policy.p1_slo_targets and (missing_required_p1 or measured_p1 == 0) and level == "GREEN":
        level = "PENDING"
    p1_verdict = {"GREEN": GateVerdict.PASS, "YELLOW": GateVerdict.WARN, "RED": GateVerdict.FAIL}.get(level, GateVerdict.PENDING)
    p1_eval = GateEvaluation(p1_verdict, tuple(p1_checks), f"P1_{level}")
    checks = tuple(p0 + p1_checks)
    if not p0_ok:
        return GateEvaluation(GateVerdict.FAIL, checks, "FAIL_GUARDRAIL", p0_eval, p1_eval)
    if level == "RED":
        return GateEvaluation(GateVerdict.FAIL, checks, "FAIL_P1_SLO", p0_eval, p1_eval)
    if level in ("YELLOW", "PENDING"):
        return GateEvaluation(GateVerdict.WARN, checks, f"{level}_P1_SLO", p0_eval, p1_eval)
    return GateEvaluation(GateVerdict.PASS, checks, "PASS", p0_eval, p1_eval)


def evaluate_s1_topology_ab(
    baseline: NormalizedBenchResult,
    candidate: NormalizedBenchResult,
    *,
    criteria: AcceptanceCriteria | Mapping[str, Any] | None = None,
) -> GateEvaluation:
    """Evaluate the 6 fail-closed S1 topology A/B gates (1xTP8 candidate vs 2xTP4 baseline)."""
    eff = resolve_acceptance_criteria(criteria)
    checks: list[GateCheck] = [
        GateCheck(
            "error_count",
            candidate.error_count <= eff.error_count_max,
            candidate.error_count,
            f"<= {eff.error_count_max}" if eff.error_count_max > 0 else "== 0",
        ),
        _retracted_delta_gate_check(
            candidate.retracted_delta,
            limit=eff.retracted_delta_max,
            expected=retractions_expected_enabled(eff.expected_retractions, candidate.profile),
        ),
        GateCheck(
            "ttft_gt_120s_count",
            candidate.ttft_gt_120s_count is not None and candidate.ttft_gt_120s_count <= eff.ttft_gt_120s_max,
            candidate.ttft_gt_120s_count,
            f"<= {eff.ttft_gt_120s_max}" if eff.ttft_gt_120s_max > 0 else "== 0",
        ),
        _memory_gate_check(
            "hbm_peak_pct",
            candidate.hbm_peak_pct,
            baseline=candidate.hbm_baseline_pct,
            static_reserved=candidate.hbm_static_reserved_pct,
            limit=eff.hbm_peak_pct_limit,
            label="HBM",
            missing_passed=False,
        ),
    ]

    ttft_ok = (
        baseline.ttft_p95_ms is not None
        and baseline.ttft_p95_ms > 0
        and candidate.ttft_p95_ms is not None
        and candidate.ttft_p95_ms <= baseline.ttft_p95_ms * eff.s1_ttft_improvement_ratio
    )
    checks.append(
        GateCheck(
            "ttft_p95_ms_vs_baseline",
            ttft_ok,
            candidate.ttft_p95_ms,
            f"<= {eff.s1_ttft_improvement_ratio}x baseline ({baseline.ttft_p95_ms} ms)",
        )
    )

    tpot_ok = (
        baseline.tpot_p95_ms is not None
        and baseline.tpot_p95_ms > 0
        and candidate.tpot_p95_ms is not None
        and candidate.tpot_p95_ms <= baseline.tpot_p95_ms * eff.s1_tpot_regression_ratio
        and candidate.tpot_p95_ms <= eff.tpot_p95_ms_limit
    )
    checks.append(
        GateCheck(
            "tpot_p95_ms_vs_baseline",
            tpot_ok,
            candidate.tpot_p95_ms,
            f"<= {eff.s1_tpot_regression_ratio}x baseline AND <= {eff.tpot_p95_ms_limit} ms",
        )
    )

    all_ok = all(c.passed for c in checks)
    return GateEvaluation(
        verdict=GateVerdict.PASS if all_ok else GateVerdict.FAIL,
        checks=tuple(checks),
        recommendation="ADOPT_CANDIDATE" if all_ok else "KEEP_BASELINE",
        criteria=eff.to_dict() if eff.is_custom else {},
    )


def is_clock_skew_excessive(clock_skew_ms: float) -> bool:
    return abs(clock_skew_ms) > CLOCK_SKEW_WARN_MS


def scan_text_for_secrets(text: str) -> list[str]:
    """Return list of secret pattern names detected in text."""
    hits: list[str] = []
    for name, pat in _SECRET_PATTERNS:
        if pat.search(text):
            hits.append(name)
    return hits


def redact_text(text: str) -> str:
    """Apply defensive redaction to credentials, tokens, and DSN passwords."""
    out = re.sub(r"\bsk-[A-Za-z0-9_-]{16,}\b", "***REDACTED***", text)
    out = re.sub(r"\bhf_[A-Za-z0-9]{16,}\b", "***REDACTED***", out)
    out = re.sub(r"(?i)(\bBearer\s+)(?!\*\*\*)[A-Za-z0-9._~+/=-]{12,}", r"\1***REDACTED***", out)
    out = re.sub(
        r"(?i)(X-Cluster-Token[\"']?\s*[:=]\s*[\"']?)(?!\*\*\*|REDACTED)([^\"'\s,}\]]{8,})",
        r"\1***REDACTED***",
        out,
    )
    out = _DSN_PASSWORD_RE.sub(r"\1***REDACTED***\2", out)
    out = re.sub(
        r"(?i)(\b[A-Z0-9_]*(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|HF_TOKEN|SECRET_KEY|PASSWORD|PASSWD|CLUSTER_TOKEN|DATABASE_URL)\b[\"']?\s*[:=]\s*[\"']?)(?!\*\*\*|REDACTED|null|\"\"|'')([^\"'\s,}\]]+)",
        r"\1***REDACTED***",
        out,
    )
    return out


def assert_no_raw_prompt_body(record: dict[str, Any]) -> None:
    """Raise ValueError if a request trace dict contains raw 256K prompt/response bodies."""
    offending = FORBIDDEN_TRACE_BODY_KEYS.intersection(record.keys())
    if offending:
        raise ValueError(
            f"Raw prompt/response body fields are forbidden in request traces: {sorted(offending)}"
        )
