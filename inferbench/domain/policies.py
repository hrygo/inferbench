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

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "recommendation": self.recommendation,
            "checks": [c.to_dict() for c in self.checks],
        }


def evaluate_safety_gates(result: NormalizedBenchResult) -> GateEvaluation:
    """Evaluate single-run fail-closed safety guardrails using only observed metrics."""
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
