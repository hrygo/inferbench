"""Domain policies: SLA gates, unattended retry/circuit-breaker rules, clock skew & redaction."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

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

# Default unattended orchestrator retry & circuit breaker policy
DEFAULT_MAX_STAGE_RETRIES = 2
DEFAULT_RETRY_BACKOFF_SEC = (5.0, 15.0, 30.0)
MAX_WAIT_SECONDS = 95
NODE_HEARTBEAT_TIMEOUT_SEC = 90

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("openai_sk_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{16,}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+(?!\*\*\*)[A-Za-z0-9._~+/=-]{12,}")),
    ("cluster_token", re.compile(r"(?i)(X-Cluster-Token[\"']?\s*[:=]\s*[\"']?)(?!\*\*\*|REDACTED)([^\"'\s,}\]]{8,})")),
    (
        "kv_secret",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|AUTH_TOKEN|ACCESS_TOKEN|HF_TOKEN|SECRET_KEY|PASSWORD|PASSWD|CLUSTER_TOKEN|DATABASE_URL))\b[\"']?\s*[:=]\s*[\"']?(?!\*\*\*|REDACTED|null|\"\"|''|\s*$)(?:postgres(?:ql)?://[^/\s:@]+:[^/\s@]+@|[A-Za-z0-9._~+/=-]{8,})"
        ),
    ),
    ("dsn_password", re.compile(r"://[^/\s:@]+:(?!\*\*\*)[^/\s@]{4,}@")),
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


@dataclass(frozen=True)
class GateEvaluation:
    verdict: GateVerdict
    checks: tuple[GateCheck, ...]
    recommendation: str = ""
    p0_safety: GateEvaluation | None = None
    p1_slo: GateEvaluation | None = None

    def to_dict(self) -> dict[str, Any]:
        out = {
            "verdict": self.verdict.value,
            "recommendation": self.recommendation,
            "checks": [c.to_dict() for c in self.checks],
        }
        if self.p0_safety is not None:
            out["p0_safety"] = self.p0_safety.to_dict()
        if self.p1_slo is not None:
            out["p1_slo"] = self.p1_slo.to_dict()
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

    def __init__(self, p0_safety_floor: Any = None, p0_quality_gates: Any = None,
                 p1_slo_targets: dict[str, dict[str, float]] | None = None,
                 noise_floor_pct: float = 3.0, **kwargs: Any) -> None:
        floor = dict(p0_safety_floor or {})
        def pick(name: str, default: Any) -> Any:
            return kwargs[name] if name in kwargs else floor.get(name, default)
        object.__setattr__(self, "error_count_max", int(pick("error_count_max", 0)))
        object.__setattr__(self, "retracted_delta_max", int(pick("retracted_delta_max", 0)))
        object.__setattr__(self, "ttft_gt_120s_count_max", int(pick("ttft_gt_120s_count_max", 0)))
        object.__setattr__(self, "hbm_peak_pct_max", float(pick("hbm_peak_pct_max", 92.0)))
        object.__setattr__(self, "ram_peak_pct_max", float(pick("ram_peak_pct_max", 85.0)))
        if self.error_count_max > 0 or self.retracted_delta_max > 0 or self.ttft_gt_120s_count_max > 0:
            raise ValueError("P0 safety floor cannot be loosened")
        if self.hbm_peak_pct_max > HBM_PEAK_PCT_LIMIT or self.ram_peak_pct_max > RAM_PEAK_PCT_LIMIT:
            raise ValueError("P0 safety floor cannot be loosened")
        quality = p0_quality_gates if p0_quality_gates is not None else kwargs.get("quality_gates")
        if quality is not None:
            quality = {str(k): v for k, v in dict(quality).items() if v is not None}
        for flat in ("tag_leak_count_max", "ufffd_count_max", "empty_content_count_max", "dp_accept_spread_max", "lcb45_delta_vs_quality_anchor_min"):
            if flat in kwargs:
                if quality is None:
                    quality = {}
                if kwargs[flat] is not None:
                    quality[flat] = kwargs[flat]
        if quality is not None:
            if int(quality.get("tag_leak_count_max", 0)) > 0 or int(quality.get("empty_content_count_max", 0)) > 0 or int(quality.get("ufffd_count_max", 0)) > 0:
                raise ValueError("P0 quality integer ceilings cannot be loosened above zero")
        object.__setattr__(self, "quality_gates", quality)
        defaults = {
            "s2b_tpot_p95_ms": {"green_max": 45.0, "yellow_max": 50.0},
            "s2b_hot_cache_hit_rate": {"green_min": 0.90, "yellow_min": 0.85},
            "s3_short_ttft_p95_regression_pct": {"yellow_max": 20.0},
        }
        merged = {k: dict(v) for k, v in defaults.items()}
        for key, val in (p1_slo_targets or {}).items():
            merged[str(key)] = dict(val) if isinstance(val, dict) else {"green_max": float(val)}
        object.__setattr__(self, "p1_slo_targets", merged)
        object.__setattr__(self, "noise_floor_pct", float(noise_floor_pct))

    @property
    def p0_safety_floor(self) -> dict[str, Any]:
        return {"error_count_max": self.error_count_max, "retracted_delta_max": self.retracted_delta_max,
                "ttft_gt_120s_count_max": self.ttft_gt_120s_count_max, "hbm_peak_pct_max": self.hbm_peak_pct_max,
                "ram_peak_pct_max": self.ram_peak_pct_max}

    @property
    def p0_quality_gates(self) -> dict[str, Any] | None:
        return self.quality_gates

    def to_dict(self) -> dict[str, Any]:
        return {"p0_safety_floor": self.p0_safety_floor, "p0_quality_gates": dict(self.quality_gates or {}),
                "p1_slo_targets": self.p1_slo_targets, "noise_floor_pct": self.noise_floor_pct}

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> GuardrailPolicy:
        src = dict(data or {})
        return cls(p0_safety_floor=src.get("p0_safety_floor"), p0_quality_gates=src.get("p0_quality_gates"),
                   p1_slo_targets=src.get("p1_slo_targets"), noise_floor_pct=float(src.get("noise_floor_pct", 3.0)))


def evaluate_safety_gates(result: NormalizedBenchResult, policy: GuardrailPolicy | None = None) -> GateEvaluation:
    """Evaluate single-run fail-closed safety guardrails using only observed metrics."""
    if policy is not None:
        return _evaluate_guardrail_policy(result, policy)
    checks: list[GateCheck] = [
        GateCheck(
            name="error_count",
            passed=result.error_count == 0,
            actual=result.error_count,
            threshold="== 0",
        ),
    ]
    if result.retracted_delta is not None:
        checks.append(
            GateCheck(
                name="retracted_delta",
                passed=result.retracted_delta == 0,
                actual=result.retracted_delta,
                threshold="== 0",
            )
        )
    if result.ttft_gt_120s_count is not None:
        checks.append(
            GateCheck(
                name="ttft_gt_120s_count",
                passed=result.ttft_gt_120s_count == 0,
                actual=result.ttft_gt_120s_count,
                threshold="== 0",
            )
        )
    if result.hbm_peak_pct is not None:
        checks.append(
            GateCheck(
                name="hbm_peak_pct",
                passed=result.hbm_peak_pct <= HBM_PEAK_PCT_LIMIT,
                actual=round(result.hbm_peak_pct, 2),
                threshold=f"<= {HBM_PEAK_PCT_LIMIT}%",
            )
        )
    if result.ram_peak_pct is not None:
        checks.append(
            GateCheck(
                name="ram_peak_pct",
                passed=result.ram_peak_pct <= RAM_PEAK_PCT_LIMIT,
                actual=round(result.ram_peak_pct, 2),
                threshold=f"<= {RAM_PEAK_PCT_LIMIT}%",
            )
        )
    if result.tpot_p95_ms is not None:
        checks.append(
            GateCheck(
                name="tpot_p95_ms",
                passed=result.tpot_p95_ms <= TPOT_P95_MS_LIMIT,
                actual=round(result.tpot_p95_ms, 2),
                threshold=f"<= {TPOT_P95_MS_LIMIT} ms",
            )
        )

    semantic_scope = str((result.extra or {}).get("semantic_scope") or "").strip().lower()
    is_generic_scope = semantic_scope == "generic"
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
                checks.append(
                    GateCheck(
                        name=metric_name,
                        passed=False,
                        actual="unavailable",
                        threshold="observed",
                        detail="Required safety metric was not observed for a full semantic-scope run",
                    )
                )

    safety_ok = all(c.passed for c in checks if c.name != "atomic_semantic_scope")
    if not safety_ok:
        return GateEvaluation(
            verdict=GateVerdict.FAIL,
            checks=tuple(checks),
            recommendation="FAIL_GUARDRAIL",
        )
    if is_generic_scope:
        return GateEvaluation(
            verdict=GateVerdict.WARN,
            checks=tuple(checks),
            recommendation="GENERIC_ONLY",
        )
    return GateEvaluation(
        verdict=GateVerdict.PASS,
        checks=tuple(checks),
        recommendation="PASS",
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
    for metric_name, limit in (("retracted_delta", policy.retracted_delta_max), ("ttft_gt_120s_count", policy.ttft_gt_120s_count_max)):
        add_max(metric_name, getattr(result, metric_name), limit, required=full_scope)
    add_max("hbm_peak_pct", result.hbm_peak_pct, policy.hbm_peak_pct_max, required=full_scope)
    add_max("ram_peak_pct", result.ram_peak_pct, policy.ram_peak_pct_max, required=full_scope)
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
    p1_checks: list[GateCheck] = []
    level = "GREEN"
    for metric, band in policy.p1_slo_targets.items():
        actual = extra.get(metric)
        if actual is None and metric == "s2b_tpot_p95_ms":
            actual = result.tpot_p95_ms
        if actual is None and metric == "s2b_hot_cache_hit_rate":
            actual = result.cache_hit_rate
        if actual is None:
            continue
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
    if not p1_checks and policy.p1_slo_targets:
        level = "PENDING"
    p1_verdict = {"GREEN": GateVerdict.PASS, "YELLOW": GateVerdict.WARN, "RED": GateVerdict.FAIL}.get(level, GateVerdict.PENDING)
    p1_eval = GateEvaluation(p1_verdict, tuple(p1_checks), f"P1_{level}")
    checks = tuple(p0 + p1_checks)
    if not p0_ok:
        return GateEvaluation(GateVerdict.FAIL, checks, "FAIL_GUARDRAIL", p0_eval, p1_eval)
    overall = GateVerdict.PASS if level == "GREEN" else GateVerdict.WARN
    return GateEvaluation(overall, checks, f"PASS_{level}", p0_eval, p1_eval)


def evaluate_s1_topology_ab(
    baseline: NormalizedBenchResult,
    candidate: NormalizedBenchResult,
) -> GateEvaluation:
    """Evaluate the 6 fail-closed S1 topology A/B gates (1xTP8 candidate vs 2xTP4 baseline)."""
    checks: list[GateCheck] = [
        GateCheck("error_count", candidate.error_count == 0, candidate.error_count, "== 0"),
        GateCheck("retracted_delta", candidate.retracted_delta == 0, candidate.retracted_delta, "== 0"),
        GateCheck("ttft_gt_120s_count", candidate.ttft_gt_120s_count == 0, candidate.ttft_gt_120s_count, "== 0"),
        GateCheck(
            "hbm_peak_pct",
            candidate.hbm_peak_pct is not None and candidate.hbm_peak_pct <= HBM_PEAK_PCT_LIMIT,
            candidate.hbm_peak_pct,
            f"<= {HBM_PEAK_PCT_LIMIT}%",
        ),
    ]

    ttft_ok = (
        baseline.ttft_p95_ms is not None
        and baseline.ttft_p95_ms > 0
        and candidate.ttft_p95_ms is not None
        and candidate.ttft_p95_ms <= baseline.ttft_p95_ms * S1_TTFT_IMPROVEMENT_RATIO
    )
    checks.append(
        GateCheck(
            "ttft_p95_ms_vs_baseline",
            ttft_ok,
            candidate.ttft_p95_ms,
            f"<= {S1_TTFT_IMPROVEMENT_RATIO}x baseline ({baseline.ttft_p95_ms} ms)",
        )
    )

    tpot_ok = (
        baseline.tpot_p95_ms is not None
        and baseline.tpot_p95_ms > 0
        and candidate.tpot_p95_ms is not None
        and candidate.tpot_p95_ms <= baseline.tpot_p95_ms * S1_TPOT_REGRESSION_RATIO
        and candidate.tpot_p95_ms <= TPOT_P95_MS_LIMIT
    )
    checks.append(
        GateCheck(
            "tpot_p95_ms_vs_baseline",
            tpot_ok,
            candidate.tpot_p95_ms,
            f"<= {S1_TPOT_REGRESSION_RATIO}x baseline AND <= {TPOT_P95_MS_LIMIT} ms",
        )
    )

    all_ok = all(c.passed for c in checks)
    return GateEvaluation(
        verdict=GateVerdict.PASS if all_ok else GateVerdict.FAIL,
        checks=tuple(checks),
        recommendation="ADOPT_CANDIDATE" if all_ok else "KEEP_BASELINE",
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
    out = re.sub(r"(://[^/\s:@]+:)(?!\*\*\*)[^/\s@]{4,}(@)", r"\1***REDACTED***\2", out)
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
