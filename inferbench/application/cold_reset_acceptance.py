"""Standalone single-replica same-prefix cold-reset regression & no-flush negative control."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from inferbench.domain.cache_cleanup import (
    CacheCleanupStatus,
    ColdVerificationStatus,
    extract_usage_cached_tokens,
    extract_usage_prompt_tokens,
)
from inferbench.ports.cache_cleanup import ColdResetReplicaProbePort, EngineCacheCleanerPort

__all__ = [
    "ColdResetAcceptanceConfig",
    "ColdResetAcceptanceReport",
    "ColdResetAcceptanceUseCase",
    "ColdResetStepRecord",
    "MIN_COLD_RESET_PREFIX_TOKENS",
    "build_deterministic_cold_reset_prefix",
]

MIN_COLD_RESET_PREFIX_TOKENS = 2048
DEFAULT_COLD_RESET_PREFIX_TOKENS = 2560
DEFAULT_COLD_MAX_RATIO = 0.05
DEFAULT_HOT_MIN_RATIO = 0.80

_VOCAB_WORDS: tuple[str, ...] = (
    "alpha",
    "bravo",
    "charlie",
    "delta",
    "echo",
    "foxtrot",
    "golf",
    "hotel",
    "india",
    "juliet",
    "kilo",
    "lima",
    "mike",
    "november",
    "oscar",
    "papa",
    "quebec",
    "romeo",
    "sierra",
    "tango",
    "uniform",
    "victor",
    "whiskey",
    "xray",
    "yankee",
    "zulu",
)


def build_deterministic_cold_reset_prefix(
    *,
    seed_tag: str = "inferbench-issue202-cold-reset-v1",
    target_tokens: int = DEFAULT_COLD_RESET_PREFIX_TOKENS,
) -> str:
    """Build ONE deterministic long prefix ``P`` (``>= 2048`` tokens) reused verbatim across all steps."""
    if int(target_tokens) < MIN_COLD_RESET_PREFIX_TOKENS:
        raise ValueError(
            f"Cold-reset acceptance requires target_tokens >= {MIN_COLD_RESET_PREFIX_TOKENS}, got {target_tokens}"
        )
    tag = str(seed_tag or "inferbench-issue202-cold-reset-v1").strip()
    digest = hashlib.sha256(tag.encode("utf-8")).digest()
    words: list[str] = ["diagnostic", "prefix", "anchor"]
    # Emit space-separated English words so standard BPE tokenizers yield >= target_tokens tokens.
    word_count = int(target_tokens) + 128
    for idx in range(word_count):
        w_idx = (idx * 7 + digest[idx % len(digest)]) % len(_VOCAB_WORDS)
        words.append(_VOCAB_WORDS[w_idx])
        if idx % 16 == 15:
            words.append(f"section{idx // 16}")
    words.append("Summarize in one token:")
    return " ".join(words)


@dataclass(frozen=True)
class ColdResetAcceptanceConfig:
    """Parameters governing standalone single-replica same-prefix cold-reset verification."""

    target_url: str
    model: str = ""
    engine_hint: str = ""
    seed_tag: str = "inferbench-issue202-cold-reset-v1"
    target_prefix_tokens: int = DEFAULT_COLD_RESET_PREFIX_TOKENS
    min_prompt_tokens: int = MIN_COLD_RESET_PREFIX_TOKENS
    cold_max_ratio: float = DEFAULT_COLD_MAX_RATIO
    hot_min_ratio: float = DEFAULT_HOT_MIN_RATIO
    timeout_sec: float = 30.0
    confirmed_single_rank_routing: bool = False
    headers: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not str(self.target_url or "").strip():
            raise ValueError("target_url is required")
        if int(self.target_prefix_tokens) < MIN_COLD_RESET_PREFIX_TOKENS:
            raise ValueError(
                f"target_prefix_tokens must be >= {MIN_COLD_RESET_PREFIX_TOKENS}, got {self.target_prefix_tokens}"
            )
        if int(self.min_prompt_tokens) < MIN_COLD_RESET_PREFIX_TOKENS:
            raise ValueError(
                f"min_prompt_tokens must be >= {MIN_COLD_RESET_PREFIX_TOKENS}, got {self.min_prompt_tokens}"
            )
        if not (
            math.isfinite(self.cold_max_ratio)
            and math.isfinite(self.hot_min_ratio)
            and 0.0 <= self.cold_max_ratio < self.hot_min_ratio <= 1.0
        ):
            raise ValueError(
                "Thresholds must satisfy 0.0 <= cold_max_ratio < hot_min_ratio <= 1.0; "
                f"got cold_max_ratio={self.cold_max_ratio}, hot_min_ratio={self.hot_min_ratio}"
            )


@dataclass(frozen=True)
class ColdResetStepRecord:
    """Telemetry receipt for one step of the 5-step cold-reset protocol."""

    step_no: int
    step_name: str
    passed: bool
    prefix_sha256: str
    prompt_tokens: int | None = None
    cached_tokens: int | None = None
    hit_ratio: float | None = None
    expected_bound: str = ""
    observed_worker_id: str = ""
    observed_dp_rank: str = ""
    http_status: int | None = None
    diagnostic_elapsed_ms: float | None = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_no": self.step_no,
            "step_name": self.step_name,
            "passed": self.passed,
            "prefix_sha256": self.prefix_sha256,
            "prompt_tokens": self.prompt_tokens,
            "cached_tokens": self.cached_tokens,
            "hit_ratio": self.hit_ratio,
            "expected_bound": self.expected_bound,
            "observed_worker_id": self.observed_worker_id,
            "observed_dp_rank": self.observed_dp_rank,
            "http_status": self.http_status,
            "diagnostic_elapsed_ms": self.diagnostic_elapsed_ms,
            "latency_used_for_verdict": False,
            "note": self.note,
        }


@dataclass(frozen=True)
class ColdResetAcceptanceReport:
    """Structured verdict for dedicated single-replica same-prefix cold-reset acceptance."""

    verdict: ColdVerificationStatus
    reason: str
    detail: str
    verification_basis: str
    prefix_sha256: str
    thresholds: dict[str, Any]
    replica_metadata: dict[str, Any]
    flush_receipt: dict[str, Any] | None = None
    steps: tuple[ColdResetStepRecord, ...] = ()

    @property
    def passed(self) -> bool:
        return self.verdict == ColdVerificationStatus.VERIFIED

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value,
            "passed": self.passed,
            "reason": self.reason,
            "detail": self.detail,
            "verification_basis": self.verification_basis,
            "prefix_sha256": self.prefix_sha256,
            "thresholds": dict(self.thresholds),
            "replica_metadata": dict(self.replica_metadata),
            "flush_receipt": dict(self.flush_receipt) if self.flush_receipt is not None else None,
            "steps": [s.to_dict() for s in self.steps],
        }


class ColdResetAcceptanceUseCase:
    """Executes the 5-step single-prefix cold-reset + no-flush negative-control protocol.

    Protocol (single deterministic prefix ``P``, ``>= 2048`` tokens, never rotated):
      1. Warm-up & confirm hot (``hit_ratio >= hot_min_ratio``)
      2. Flush cache via ``EngineCacheCleanerPort``
      3. Replay 1 with same ``P`` -> verify cold (``hit_ratio <= cold_max_ratio``)
      4. Replay 2 with same ``P`` -> verify re-warmed (``hit_ratio >= hot_min_ratio``)
      5. No-flush negative control with same ``P`` -> verify remains hot (``hit_ratio >= hot_min_ratio``)
    """

    def __init__(
        self,
        *,
        cleaner: EngineCacheCleanerPort,
        probe: ColdResetReplicaProbePort,
    ) -> None:
        self._cleaner = cleaner
        self._probe = probe

    def execute(
        self,
        config: ColdResetAcceptanceConfig,
        *,
        custom_prefix: str | None = None,
    ) -> ColdResetAcceptanceReport:
        prefix_text = (
            custom_prefix
            if custom_prefix is not None
            else build_deterministic_cold_reset_prefix(
                seed_tag=config.seed_tag,
                target_tokens=config.target_prefix_tokens,
            )
        )
        prefix_sha = hashlib.sha256(prefix_text.encode("utf-8")).hexdigest()
        thresholds = {
            "min_prompt_tokens": config.min_prompt_tokens,
            "cold_max_ratio": config.cold_max_ratio,
            "hot_min_ratio": config.hot_min_ratio,
            "evidence_source": "server_usage_cached_tokens",
            "ttft_used_as_evidence": False,
        }
        meta = dict(
            self._probe.inspect_replica(
                config.target_url,
                engine_hint=config.engine_hint,
                timeout_sec=min(config.timeout_sec, 15.0),
                headers=config.headers,
            )
            or {}
        )
        if not meta.get("reachable"):
            return ColdResetAcceptanceReport(
                verdict=ColdVerificationStatus.UNVERIFIABLE,
                reason="REPLICA_UNREACHABLE",
                detail=f"Target replica {config.target_url!r} was unreachable during metadata inspection.",
                verification_basis="none",
                prefix_sha256=prefix_sha,
                thresholds=thresholds,
                replica_metadata=meta,
            )

        dp_size = int(meta.get("effective_dp_size") or 1)
        dp_deterministic = bool(meta.get("dp_routing_deterministic")) or config.confirmed_single_rank_routing
        if dp_size > 1 and not dp_deterministic:
            return ColdResetAcceptanceReport(
                verdict=ColdVerificationStatus.UNVERIFIABLE,
                reason="ROUTING_RANK_UNCONFIRMED",
                detail=(
                    f"Target replica reports effective_dp_size={dp_size} without deterministic "
                    "single-rank routing confirmation; cross-rank routing could mimic cold misses."
                ),
                verification_basis="none",
                prefix_sha256=prefix_sha,
                thresholds=thresholds,
                replica_metadata=meta,
            )

        eff_model = str(config.model or meta.get("default_model") or "").strip()
        if not eff_model:
            models = meta.get("models")
            if isinstance(models, list) and models:
                eff_model = str(models[0]).strip()
        if not eff_model:
            return ColdResetAcceptanceReport(
                verdict=ColdVerificationStatus.UNVERIFIABLE,
                reason="MODEL_ID_MISSING",
                detail="No model ID provided and /v1/models did not return a loaded model.",
                verification_basis="none",
                prefix_sha256=prefix_sha,
                thresholds=thresholds,
                replica_metadata=meta,
            )
        meta["selected_model"] = eff_model
        eff_engine = str(config.engine_hint or meta.get("engine") or "").strip()

        seen_workers: set[str] = set()
        seen_ranks: set[str] = set()
        if str(meta.get("observed_worker_id") or "").strip():
            seen_workers.add(str(meta["observed_worker_id"]).strip())
        if str(meta.get("observed_dp_rank") or "").strip():
            seen_ranks.add(str(meta["observed_dp_rank"]).strip())

        steps: list[ColdResetStepRecord] = []
        flush_receipt: dict[str, Any] | None = None

        def _abort(
            verdict: ColdVerificationStatus,
            reason: str,
            detail: str,
            *,
            basis: str = "none",
        ) -> ColdResetAcceptanceReport:
            return ColdResetAcceptanceReport(
                verdict=verdict,
                reason=reason,
                detail=detail,
                verification_basis=basis,
                prefix_sha256=prefix_sha,
                thresholds=thresholds,
                replica_metadata=meta,
                flush_receipt=flush_receipt,
                steps=tuple(steps),
            )

        def _probe_once(
            step_no: int,
            step_name: str,
            expected_bound: str,
        ) -> tuple[ColdResetStepRecord | None, ColdResetAcceptanceReport | None]:
            resp = dict(
                self._probe.send_prefix_probe(
                    config.target_url,
                    model=eff_model,
                    prefix_text=prefix_text,
                    timeout_sec=config.timeout_sec,
                    headers=config.headers,
                )
                or {}
            )
            w_id = str(resp.get("observed_worker_id") or "").strip()
            r_id = str(resp.get("observed_dp_rank") or "").strip()
            if w_id:
                seen_workers.add(w_id)
            if r_id:
                seen_ranks.add(r_id)
            if len(seen_workers) > 1 or len(seen_ranks) > 1:
                rec = ColdResetStepRecord(
                    step_no=step_no,
                    step_name=step_name,
                    passed=False,
                    prefix_sha256=prefix_sha,
                    observed_worker_id=w_id,
                    observed_dp_rank=r_id,
                    http_status=resp.get("http_status"),
                    diagnostic_elapsed_ms=resp.get("elapsed_ms"),
                    expected_bound=expected_bound,
                    note=f"worker/rank drift detected: workers={sorted(seen_workers)}, ranks={sorted(seen_ranks)}",
                )
                steps.append(rec)
                return None, _abort(
                    ColdVerificationStatus.UNVERIFIABLE,
                    "ROUTING_WORKER_DRIFT_DETECTED",
                    f"Observed multiple workers/ranks across same-prefix steps (workers={sorted(seen_workers)}, ranks={sorted(seen_ranks)}).",
                )

            if not resp.get("ok"):
                rec = ColdResetStepRecord(
                    step_no=step_no,
                    step_name=step_name,
                    passed=False,
                    prefix_sha256=prefix_sha,
                    observed_worker_id=w_id,
                    observed_dp_rank=r_id,
                    http_status=resp.get("http_status"),
                    diagnostic_elapsed_ms=resp.get("elapsed_ms"),
                    expected_bound=expected_bound,
                    note=str(resp.get("error") or "HTTP error"),
                )
                steps.append(rec)
                return None, _abort(
                    ColdVerificationStatus.UNVERIFIABLE,
                    "PROBE_HTTP_FAILED",
                    f"Step {step_no} ({step_name}) HTTP probe failed: {resp.get('error')}",
                )

            usage = resp.get("usage") if isinstance(resp.get("usage"), Mapping) else None
            pt = resp.get("prompt_tokens")
            if pt is None:
                pt = extract_usage_prompt_tokens(usage)
            ct = resp.get("cached_tokens")
            if ct is None:
                ct = extract_usage_cached_tokens(usage)

            if pt is None or int(pt) <= 0:
                rec = ColdResetStepRecord(
                    step_no=step_no,
                    step_name=step_name,
                    passed=False,
                    prefix_sha256=prefix_sha,
                    prompt_tokens=pt,
                    cached_tokens=ct,
                    observed_worker_id=w_id,
                    observed_dp_rank=r_id,
                    http_status=resp.get("http_status"),
                    diagnostic_elapsed_ms=resp.get("elapsed_ms"),
                    expected_bound=expected_bound,
                    note="usage.prompt_tokens missing",
                )
                steps.append(rec)
                return None, _abort(
                    ColdVerificationStatus.UNVERIFIABLE,
                    "USAGE_PROMPT_TOKENS_MISSING",
                    f"Step {step_no} ({step_name}) response did not include usage.prompt_tokens.",
                )

            if ct is None:
                rec = ColdResetStepRecord(
                    step_no=step_no,
                    step_name=step_name,
                    passed=False,
                    prefix_sha256=prefix_sha,
                    prompt_tokens=int(pt),
                    cached_tokens=None,
                    observed_worker_id=w_id,
                    observed_dp_rank=r_id,
                    http_status=resp.get("http_status"),
                    diagnostic_elapsed_ms=resp.get("elapsed_ms"),
                    expected_bound=expected_bound,
                    note="usage cached_tokens missing",
                )
                steps.append(rec)
                return None, _abort(
                    ColdVerificationStatus.UNVERIFIABLE,
                    "USAGE_CACHED_TOKENS_MISSING",
                    f"Step {step_no} ({step_name}) response usage did not expose cached_tokens; TTFT fallback is forbidden.",
                )

            if int(pt) < config.min_prompt_tokens:
                rec = ColdResetStepRecord(
                    step_no=step_no,
                    step_name=step_name,
                    passed=False,
                    prefix_sha256=prefix_sha,
                    prompt_tokens=int(pt),
                    cached_tokens=int(ct),
                    hit_ratio=round(int(ct) / int(pt), 6),
                    observed_worker_id=w_id,
                    observed_dp_rank=r_id,
                    http_status=resp.get("http_status"),
                    diagnostic_elapsed_ms=resp.get("elapsed_ms"),
                    expected_bound=expected_bound,
                    note=f"prompt_tokens={pt} < min_prompt_tokens={config.min_prompt_tokens}",
                )
                steps.append(rec)
                return None, _abort(
                    ColdVerificationStatus.UNVERIFIABLE,
                    "PREFIX_BELOW_MIN_TOKENS",
                    f"Server tokenized prefix P to {pt} tokens (< required {config.min_prompt_tokens}).",
                )

            ratio = round(int(ct) / int(pt), 6)
            return (
                ColdResetStepRecord(
                    step_no=step_no,
                    step_name=step_name,
                    passed=True,
                    prefix_sha256=prefix_sha,
                    prompt_tokens=int(pt),
                    cached_tokens=int(ct),
                    hit_ratio=ratio,
                    expected_bound=expected_bound,
                    observed_worker_id=w_id,
                    observed_dp_rank=r_id,
                    http_status=resp.get("http_status"),
                    diagnostic_elapsed_ms=resp.get("elapsed_ms"),
                ),
                None,
            )

        # Step 1a: seed prefix P into replica prefix cache
        seed_rec, err_rep = _probe_once(1, "1a_warmup_seed", "seed_prefix_P")
        if err_rep is not None:
            return err_rep
        assert seed_rec is not None
        steps.append(seed_rec)

        # Step 1b: confirm hot before flush (hit_ratio >= hot_min_ratio)
        hot_bound = f"hit_ratio >= {config.hot_min_ratio}"
        hot_rec, err_rep = _probe_once(1, "1b_confirm_hot_before_flush", hot_bound)
        if err_rep is not None:
            return err_rep
        assert hot_rec is not None
        assert hot_rec.hit_ratio is not None
        if hot_rec.hit_ratio < config.hot_min_ratio:
            steps.append(
                ColdResetStepRecord(
                    **{
                        **hot_rec.__dict__,
                        "passed": False,
                        "note": f"hit_ratio={hot_rec.hit_ratio} < hot_min_ratio={config.hot_min_ratio}",
                    }
                )
            )
            return _abort(
                ColdVerificationStatus.UNVERIFIABLE,
                "PREFIX_CACHE_INACTIVE",
                (
                    f"Pre-flush warm confirmation hit_ratio={hot_rec.hit_ratio:.4f} "
                    f"is below hot_min_ratio={config.hot_min_ratio:.2f}; prefix cache is inactive or unobservable."
                ),
            )
        steps.append(hot_rec)

        # Step 2: invoke engine cache flush endpoint
        flush_results = self._cleaner.flush_targets(
            [config.target_url],
            engine_hint=eff_engine,
            verify_metrics=True,
            timeout_sec=config.timeout_sec,
            headers=config.headers,
        )
        if not flush_results:
            return _abort(
                ColdVerificationStatus.UNVERIFIABLE,
                "FLUSH_SKIPPED",
                "Cache cleaner returned no endpoint results.",
            )
        flush_ep = flush_results[0]
        flush_receipt = flush_ep.to_dict()
        eff_flush = flush_ep.flush_status or flush_ep.status
        flush_passed = eff_flush == CacheCleanupStatus.OK
        steps.append(
            ColdResetStepRecord(
                step_no=2,
                step_name="2_flush_cache",
                passed=flush_passed,
                prefix_sha256=prefix_sha,
                expected_bound="flush_status == ok",
                http_status=flush_ep.http_status,
                diagnostic_elapsed_ms=round(flush_ep.duration_sec * 1000.0, 2),
                note=f"flush_status={eff_flush.value} cold_metrics={flush_ep.cold_verification_status.value if flush_ep.cold_verification_status else ''}",
            )
        )
        if eff_flush == CacheCleanupStatus.UNSUPPORTED:
            return _abort(
                ColdVerificationStatus.UNVERIFIABLE,
                "ENGINE_FLUSH_UNSUPPORTED",
                flush_ep.verification_detail or "Target engine does not expose an online cache flush API.",
            )
        if eff_flush != CacheCleanupStatus.OK:
            return _abort(
                ColdVerificationStatus.FAILED,
                "FLUSH_ENDPOINT_FAILED",
                flush_ep.verification_detail or f"Cache flush HTTP call failed with status={eff_flush.value}.",
                basis="dedicated_same_prefix_usage_probe",
            )

        # Step 3: Replay 1 with exact same prefix P -> must observe cold hit_ratio <= cold_max_ratio
        cold_bound = f"hit_ratio <= {config.cold_max_ratio}"
        cold_rec, err_rep = _probe_once(3, "3_replay_1_verify_cold_after_flush", cold_bound)
        if err_rep is not None:
            return err_rep
        assert cold_rec is not None
        assert cold_rec.hit_ratio is not None
        if cold_rec.hit_ratio > config.cold_max_ratio:
            steps.append(
                ColdResetStepRecord(
                    **{
                        **cold_rec.__dict__,
                        "passed": False,
                        "note": (
                            f"residual cache hit after flush: hit_ratio={cold_rec.hit_ratio} "
                            f"> cold_max_ratio={config.cold_max_ratio}"
                        ),
                    }
                )
            )
            return _abort(
                ColdVerificationStatus.FAILED,
                "RESIDUAL_HIT_AFTER_FLUSH",
                (
                    f"Flush endpoint returned HTTP {flush_ep.http_status}, but replaying the same prefix P "
                    f"still hit {cold_rec.cached_tokens}/{cold_rec.prompt_tokens} tokens "
                    f"(hit_ratio={cold_rec.hit_ratio:.4f} > cold_max_ratio={config.cold_max_ratio:.2f})."
                ),
                basis="dedicated_same_prefix_usage_probe",
            )
        steps.append(cold_rec)

        if flush_ep.cold_verification_status == ColdVerificationStatus.FAILED:
            return _abort(
                ColdVerificationStatus.FAILED,
                flush_ep.verification_reason or "CACHE_CLEANUP_METRICS_NOT_ZERO",
                flush_ep.verification_detail,
                basis="prometheus_evictable_zero+dedicated_same_prefix_usage_probe",
            )

        # Step 4: Replay 2 with exact same prefix P -> must re-warm (hit_ratio >= hot_min_ratio)
        rewarm_rec, err_rep = _probe_once(4, "4_replay_2_rewarm_after_flush", hot_bound)
        if err_rep is not None:
            return err_rep
        assert rewarm_rec is not None
        assert rewarm_rec.hit_ratio is not None
        if rewarm_rec.hit_ratio < config.hot_min_ratio:
            steps.append(
                ColdResetStepRecord(
                    **{
                        **rewarm_rec.__dict__,
                        "passed": False,
                        "note": f"rewarm hit_ratio={rewarm_rec.hit_ratio} < hot_min_ratio={config.hot_min_ratio}",
                    }
                )
            )
            return _abort(
                ColdVerificationStatus.UNVERIFIABLE,
                "REWARM_AFTER_FLUSH_FAILED",
                (
                    f"Post-flush replay 2 failed to re-warm prefix P "
                    f"(hit_ratio={rewarm_rec.hit_ratio:.4f} < hot_min_ratio={config.hot_min_ratio:.2f})."
                ),
            )
        steps.append(rewarm_rec)

        # Step 5: Negative control (NO flush) with exact same prefix P -> must remain hot
        neg_rec, err_rep = _probe_once(5, "5_negative_control_no_flush_replay", hot_bound)
        if err_rep is not None:
            return err_rep
        assert neg_rec is not None
        assert neg_rec.hit_ratio is not None
        if neg_rec.hit_ratio < config.hot_min_ratio:
            steps.append(
                ColdResetStepRecord(
                    **{
                        **neg_rec.__dict__,
                        "passed": False,
                        "note": (
                            f"no-flush negative control lost hot state: "
                            f"hit_ratio={neg_rec.hit_ratio} < hot_min_ratio={config.hot_min_ratio}"
                        ),
                    }
                )
            )
            return _abort(
                ColdVerificationStatus.UNVERIFIABLE,
                "NEGATIVE_CONTROL_NOT_HOT",
                (
                    f"No-flush negative control dropped to hit_ratio={neg_rec.hit_ratio:.4f} "
                    f"(< hot_min_ratio={config.hot_min_ratio:.2f}); cache eviction cannot be attributed to flush."
                ),
            )
        steps.append(neg_rec)

        basis = (
            "prometheus_evictable_zero+dedicated_same_prefix_usage_probe"
            if flush_ep.cold_verification_status == ColdVerificationStatus.VERIFIED
            else "dedicated_same_prefix_usage_probe"
        )
        return ColdResetAcceptanceReport(
            verdict=ColdVerificationStatus.VERIFIED,
            reason="SAME_PREFIX_COLD_RESET_VERIFIED",
            detail=(
                f"Verified cold reset on {meta.get('target_url')} ({meta.get('engine')} {meta.get('engine_version')}): "
                f"hot={hot_rec.hit_ratio:.4f} -> flush HTTP {flush_ep.http_status} -> "
                f"cold={cold_rec.hit_ratio:.4f} -> rewarm={rewarm_rec.hit_ratio:.4f} -> "
                f"no-flush control={neg_rec.hit_ratio:.4f}."
            ),
            verification_basis=basis,
            prefix_sha256=prefix_sha,
            thresholds=thresholds,
            replica_metadata=meta,
            flush_receipt=flush_receipt,
            steps=tuple(steps),
        )
