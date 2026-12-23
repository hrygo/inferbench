"""Shared routing executor: request preparation, rejection state machine and metrics."""

from __future__ import annotations

import inspect
import threading
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Callable

from inferbench.adapters.loadgen.dp_routing_wire import (
    apply_wire_routing,
    classify_routing_rejection,
)
from inferbench.domain.routing_policy import (
    DPRoutingPolicy,
    ShardRoutingContext,
    canonical_crc32,
    compute_dp_rank,
    normalize_entry_url,
    normalize_entry_urls,
    shard_offset_round_robin,
)


class MissingSessionKeyError(ValueError):
    """Raised when session affinity is required but a request carries no session_key."""


class RoutingAbortedError(RuntimeError):
    """Raised when strict routing rejections reach the abort threshold."""

    def __init__(self, message: str, *, shard_metrics: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.shard_metrics = dict(shard_metrics or {})


@dataclass
class RoutingAttempt:
    url: str
    body: dict[str, Any]
    headers: dict[str, str]
    injected_dp: bool = False
    injected_session: bool = False
    dp_rank: int | None = None
    session_key: str = ""
    url_index: int = 0
    url_count: int = 1
    logical_seq: int = 0
    url_fallbacks_used: int = 0
    dp_fallback_retry: bool = False
    fallback_active: bool = False
    unrouted: bool = False
    started_at: float = field(default_factory=time.monotonic)
    request: Any = None
    base_headers: Mapping[str, str] = field(default_factory=dict)


@dataclass
class RoutingOutcome:
    action: str  # done | retry_dp_fallback | retry_url_fallback | aborted
    retry_attempt: RoutingAttempt | None = None
    aborted: bool = False
    tainted: bool = False
    state: str = "ACTIVE"
    consecutive_rejections: int = 0
    routing_degraded: bool = False
    retry_overhead_ms: float = 0.0


@dataclass(frozen=True)
class RoutingResponse:
    status_code: int = 200
    error_body: str = ""
    payload: Any = None


def _extract_response(result: Any) -> RoutingResponse:
    if isinstance(result, RoutingResponse):
        return result
    if isinstance(result, tuple) and result:
        status = int(result[0] or 0)
        body = str(result[1]) if len(result) > 1 and result[1] is not None else ""
        return RoutingResponse(status_code=status, error_body=body)
    status = getattr(result, "status_code", None)
    if status is None:
        status = getattr(result, "http_status", None)
    if status is None:
        status = getattr(result, "status", 0)
    try:
        status_int = int(status or 0)
    except (TypeError, ValueError):
        status_int = 0
    body = ""
    for attr in ("error_body", "body", "text"):
        val = getattr(result, attr, None)
        if val is not None:
            body = bytes(val).decode("utf-8", errors="replace") if isinstance(val, (bytes, bytearray)) else str(val)
            break
    return RoutingResponse(status_code=status_int, error_body=body[:8192], payload=result)


class RoutingExecutor:
    """Per-shard routing state machine shared by the httpx and urllib transports."""

    def __init__(
        self,
        policy: DPRoutingPolicy | None,
        *,
        shard_context: ShardRoutingContext | None = None,
        urls: Sequence[str] | None = None,
        routing_sensitivity: str = "stateless_load",
        abort_threshold: int = 3,
        session_header: str | None = None,
        passthrough_session_header: bool = False,
    ) -> None:
        if shard_context is not None:
            policy = shard_context.policy
            shard_id = int(shard_context.shard_id)
            num_shards = max(1, int(shard_context.num_shards))
            url_list = list(shard_context.sorted_urls)
            explicit_urls = bool(url_list)
        else:
            shard_id = 0
            num_shards = 1
            url_list = list(normalize_entry_urls(urls or ()))
            explicit_urls = bool(urls)
        self.policy = policy or DPRoutingPolicy()
        self.shard_id = max(0, shard_id)
        self.num_shards = max(1, num_shards)
        self._urls: tuple[str, ...] = tuple(url_list)
        self._explicit_urls = explicit_urls
        self.routing_sensitivity = str(routing_sensitivity or "stateless_load").strip().lower()
        self.abort_threshold = max(1, int(abort_threshold))
        self._lock = threading.RLock()
        self.tainted = False
        self.taint_reason = ""
        self.consecutive_rejections = 0
        self.aborted = False
        self.fallback_active = False
        self.routing_degraded = False
        self.dp_rank_distribution: dict[str, int] = {}
        self.dp_rank_fallback_count = 0
        self.url_route_fallback_count = 0
        self.routing_retry_overhead_ms = 0.0
        self.injected_count = 0
        self.routed_completed = 0
        self.unrouted_completed = 0
        self._next_seq = 0
        self._rejection_emit_count = 0
        self.passthrough_session_header = bool(passthrough_session_header)
        if session_header is not None:
            self.policy = replace(self.policy, session_id_header=session_header)

    @property
    def state(self) -> str:
        if self.aborted:
            return "ABORTED"
        if self.fallback_active:
            return "DISABLED_FALLBACK"
        if self.tainted:
            return "TAINTED"
        return "ACTIVE"

    @property
    def legacy_target_kind(self) -> str:
        p = self.policy
        if p.dp_routing_owner in ("external_router",) or p.dp_routing_owner == "unknown":
            return "gateway"
        if p.injects_dp_rank and p.effective_dp_size > 1:
            return "direct_multi_dp"
        if p.effective_dp_size <= 1:
            return "direct_single_dp"
        return "gateway"

    def allocate_seq(self) -> int:
        with self._lock:
            seq = self._next_seq
            self._next_seq += 1
            return seq

    @staticmethod
    def _session_key(req: Any) -> str:
        if isinstance(req, Mapping):
            val = req.get("session_key") or req.get("user_id") or ""
            if not val and isinstance(req.get("extra"), Mapping):
                val = req["extra"].get("session_key") or ""
            return str(val or "").strip()
        val = getattr(req, "session_key", None) or getattr(req, "user_id", None) or ""
        extra = getattr(req, "extra", None)
        if not val and isinstance(extra, Mapping):
            val = extra.get("session_key") or ""
        return str(val or "").strip()

    def _requires_session_key(self) -> bool:
        p = self.policy
        return bool(
            p.injects_dp_rank
            or p.injects_session_header
            or p.url_routing_mode == "crc32_session_route"
            or (len(self._urls) > 1 and self.routing_sensitivity == "session_affinity_required")
        )

    def validate_planned(self, planned: Sequence[Any]) -> None:
        """Fail fast when session_affinity_required plans lack a session_key."""
        if self.routing_sensitivity != "session_affinity_required":
            return
        if not self._requires_session_key():
            return
        for req in planned:
            if not self._session_key(req):
                req_id = req.get("req_id") if isinstance(req, Mapping) else getattr(req, "req_id", "?")
                raise MissingSessionKeyError(
                    f"routing_sensitivity=session_affinity_required requires user_id/session_key for request {req_id!r}"
                )

    def _url_for_request(self, req: Any, key: str, seq: int, url_fallbacks_used: int) -> tuple[str, int, int]:
        urls = self._urls
        explicit = self._explicit_urls
        if not urls:
            raw = req.get("worker_url", "") if isinstance(req, Mapping) else getattr(req, "worker_url", "")
            urls = normalize_entry_urls([str(raw)]) if str(raw or "").strip() else ()
        n = len(urls)
        if n <= 1:
            if explicit and urls:
                return (urls[0], 0, 1)
            raw = req.get("worker_url", "") if isinstance(req, Mapping) else getattr(req, "worker_url", "")
            return (str(raw or (urls[0] if urls else "")), 0, 1)
        mode = self.policy.url_routing_mode
        if mode == "single":
            raw = req.get("worker_url", "") if isinstance(req, Mapping) else getattr(req, "worker_url", "")
            chosen = str(raw or (urls[0] if urls else ""))
            chosen_norm = normalize_entry_url(chosen)
            idx = urls.index(chosen_norm) if chosen_norm in urls else 0
            return (chosen, idx, 1)
        if mode == "crc32_session_route" and key:
            base_idx = canonical_crc32(key) % n
        elif mode == "round_robin":
            base_idx = shard_offset_round_robin(
                shard_id=self.shard_id, local_seq=seq, num_shards=self.num_shards, effective_dp_size=n
            )
        elif key:
            base_idx = canonical_crc32(key) % n
        else:
            base_idx = shard_offset_round_robin(
                shard_id=self.shard_id, local_seq=seq, num_shards=self.num_shards, effective_dp_size=n
            )
        idx = (base_idx + max(0, int(url_fallbacks_used))) % n
        return (urls[idx], idx, n)

    def prepare(
        self,
        req: Any,
        *,
        seq: int | None = None,
        headers: Mapping[str, str] | None = None,
        url_fallbacks_used: int = 0,
        dp_fallback_retry: bool = False,
    ) -> RoutingAttempt:
        with self._lock:
            if seq is None:
                seq = self.allocate_seq()
            key = self._session_key(req)
            if key and self.policy.injects_session_header and self.policy.session_id_header is not None:
                pass
            needs_key = self._requires_session_key()
            if self.routing_sensitivity == "session_affinity_required" and needs_key and not key:
                raise MissingSessionKeyError(
                    "routing_sensitivity=session_affinity_required requires user_id/session_key"
                )
            explicit_headers = dict(headers) if headers is not None else {}
            if headers is None:
                raw_h = req.get("headers") if isinstance(req, Mapping) else getattr(req, "headers", None)
                if isinstance(raw_h, Mapping):
                    explicit_headers = dict(raw_h)
            base_headers = dict(explicit_headers)
            payload = req.get("payload") if isinstance(req, Mapping) else getattr(req, "payload", None)
            body = dict(payload) if isinstance(payload, Mapping) else {}
            url, url_index, url_count = self._url_for_request(req, key, seq, url_fallbacks_used)
            fallback_active = bool(self.fallback_active)
            policy = self.policy
            rank: int | None = None
            if policy.injects_dp_rank and not fallback_active and not dp_fallback_retry:
                if policy.routing_mode == "hash_modulo":
                    if key:
                        rank = compute_dp_rank(key, policy.effective_dp_size)
                    elif self.routing_sensitivity == "session_affinity_required":
                        raise MissingSessionKeyError(
                            "session_affinity_required with hash_modulo requires a session_key"
                        )
                    else:
                        rank = shard_offset_round_robin(
                            shard_id=self.shard_id,
                            local_seq=seq,
                            num_shards=self.num_shards,
                            effective_dp_size=policy.effective_dp_size,
                        )
                elif policy.routing_mode == "round_robin":
                    rank = shard_offset_round_robin(
                        shard_id=self.shard_id,
                        local_seq=seq,
                        num_shards=self.num_shards,
                        effective_dp_size=policy.effective_dp_size,
                    )
            inject_session_header = bool(policy.injects_session_header or self.passthrough_session_header)
            if inject_session_header and not key and self.routing_sensitivity == "session_affinity_required":
                raise MissingSessionKeyError(
                    "session_affinity_required with session header injection requires a session_key"
                )
            body, out_headers, injected_dp, injected_session = apply_wire_routing(
                body,
                base_headers,
                wire_mode=policy.wire_mode if rank is not None else "none",
                rank=rank,
                session_key=key,
                inject_session=inject_session_header,
                session_id_header=str(policy.session_id_header or "X-Session-Id"),
                dp_rank_body_key=str(policy.dp_rank_body_key or "routed_dp_rank"),
                dp_rank_header=str(policy.dp_rank_header or "X-Data-Parallel-Rank"),
            )
            if injected_dp:
                self.injected_count += 1
            unrouted = bool(policy.injects_dp_rank and rank is None)
            return RoutingAttempt(
                url=url,
                body=body,
                headers=out_headers,
                injected_dp=injected_dp,
                injected_session=injected_session,
                dp_rank=rank,
                session_key=key,
                url_index=url_index,
                url_count=url_count,
                logical_seq=int(seq),
                url_fallbacks_used=max(0, int(url_fallbacks_used)),
                dp_fallback_retry=bool(dp_fallback_retry),
                fallback_active=fallback_active,
                unrouted=unrouted,
                request=req,
                base_headers=base_headers,
            )

    def on_response(
        self,
        attempt: RoutingAttempt,
        *,
        http_status: int,
        error_body: Any = "",
        elapsed_ms: float | None = None,
        url_fallbacks_used: int | None = None,
        track: bool = True,
    ) -> RoutingOutcome:
        with self._lock:
            status = int(http_status or 0)
            elapsed = (
                max(0.0, float(elapsed_ms))
                if elapsed_ms is not None
                else max(0.0, (time.monotonic() - attempt.started_at) * 1000.0)
            )
            if 200 <= status < 300:
                self.consecutive_rejections = 0
                if not track:
                    return RoutingOutcome(
                        action="done",
                        tainted=self.tainted,
                        state=self.state,
                        consecutive_rejections=0,
                        routing_degraded=self.routing_degraded,
                    )
                if attempt.dp_fallback_retry:
                    self.fallback_active = True
                    self.routing_degraded = True
                    self._bump_dist("unrouted")
                    self.unrouted_completed += 1
                elif attempt.fallback_active or attempt.unrouted:
                    self._bump_dist("unrouted")
                    self.unrouted_completed += 1
                elif attempt.injected_dp and attempt.dp_rank is not None:
                    self._bump_dist(str(attempt.dp_rank))
                    self.routed_completed += 1
                elif self.policy.injects_dp_rank:
                    self._bump_dist("unrouted")
                    self.unrouted_completed += 1
                return RoutingOutcome(
                    action="done",
                    tainted=self.tainted,
                    state=self.state,
                    consecutive_rejections=self.consecutive_rejections,
                    routing_degraded=self.routing_degraded,
                )
            if not track:
                return RoutingOutcome(
                    action="done",
                    tainted=self.tainted,
                    state=self.state,
                    consecutive_rejections=self.consecutive_rejections,
                    routing_degraded=self.routing_degraded,
                )
            rejection = bool(attempt.injected_dp) and classify_routing_rejection(status, error_body)
            if rejection and not attempt.dp_fallback_retry:
                if self.policy.routing_fallback_mode == "best_effort":
                    self.dp_rank_fallback_count += 1
                    self.routing_retry_overhead_ms += elapsed
                    self.routing_degraded = True
                    retry = self.prepare(
                        attempt.request,
                        seq=attempt.logical_seq,
                        headers=attempt.base_headers,
                        url_fallbacks_used=attempt.url_fallbacks_used,
                        dp_fallback_retry=True,
                    )
                    return RoutingOutcome(
                        action="retry_dp_fallback",
                        retry_attempt=retry,
                        tainted=self.tainted,
                        state=self.state,
                        consecutive_rejections=self.consecutive_rejections,
                        routing_degraded=self.routing_degraded,
                        retry_overhead_ms=round(elapsed, 3),
                    )
                self.consecutive_rejections += 1
                self.tainted = True
                self.taint_reason = "dp_routing_rejected"
                self.routing_degraded = True
                self._rejection_emit_count += 1
                if self.consecutive_rejections >= self.abort_threshold:
                    self.aborted = True
                    return RoutingOutcome(
                        action="aborted",
                        aborted=True,
                        tainted=True,
                        state=self.state,
                        consecutive_rejections=self.consecutive_rejections,
                        routing_degraded=True,
                        retry_overhead_ms=round(elapsed, 3),
                    )
                return RoutingOutcome(
                    action="done",
                    tainted=True,
                    state=self.state,
                    consecutive_rejections=self.consecutive_rejections,
                    routing_degraded=True,
                    retry_overhead_ms=round(elapsed, 3),
                )
            eligible_url_retry = (status == 0 or 500 <= status < 600) and not rejection
            used = attempt.url_fallbacks_used if url_fallbacks_used is None else max(0, int(url_fallbacks_used))
            if (
                eligible_url_retry
                and attempt.url_count > 1
                and self.policy.url_routing_mode != "single"
                and self.policy.routing_fallback_mode != "strict"
                and used < attempt.url_count - 1
            ):
                self.url_route_fallback_count += 1
                self.routing_retry_overhead_ms += elapsed
                retry = self.prepare(
                    attempt.request,
                    seq=attempt.logical_seq,
                    headers=attempt.base_headers,
                    url_fallbacks_used=used + 1,
                )
                return RoutingOutcome(
                    action="retry_url_fallback",
                    retry_attempt=retry,
                    tainted=self.tainted,
                    state=self.state,
                    consecutive_rejections=self.consecutive_rejections,
                    routing_degraded=self.routing_degraded,
                    retry_overhead_ms=round(elapsed, 3),
                )
            return RoutingOutcome(
                action="done",
                tainted=self.tainted,
                state=self.state,
                consecutive_rejections=self.consecutive_rejections,
                routing_degraded=self.routing_degraded,
            )

    def _bump_dist(self, key: str) -> None:
        self.dp_rank_distribution[key] = int(self.dp_rank_distribution.get(key, 0)) + 1

    def execute(
        self,
        req: Any,
        send: Callable[[RoutingAttempt], Any],
        *,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[Any, RoutingOutcome]:
        attempt = self.prepare(req, headers=headers)
        url_fallbacks_used = 0
        while True:
            result = send(attempt)
            resp = _extract_response(result)
            outcome = self.on_response(
                attempt,
                http_status=resp.status_code,
                error_body=resp.error_body,
                url_fallbacks_used=url_fallbacks_used,
            )
            if outcome.action in ("retry_dp_fallback", "retry_url_fallback") and outcome.retry_attempt is not None:
                attempt = outcome.retry_attempt
                url_fallbacks_used = attempt.url_fallbacks_used
                continue
            if outcome.action == "aborted":
                raise RoutingAbortedError(
                    "strict DP routing rejection abort threshold reached",
                    shard_metrics=self.shard_metrics(),
                )
            return result, outcome

    async def aexecute(
        self,
        req: Any,
        send: Callable[[RoutingAttempt], Any],
        *,
        headers: Mapping[str, str] | None = None,
    ) -> tuple[Any, RoutingOutcome]:
        attempt = self.prepare(req, headers=headers)
        url_fallbacks_used = 0
        while True:
            result = send(attempt)
            if inspect.isawaitable(result):
                result = await result
            resp = _extract_response(result)
            outcome = self.on_response(
                attempt,
                http_status=resp.status_code,
                error_body=resp.error_body,
                url_fallbacks_used=url_fallbacks_used,
            )
            if outcome.action in ("retry_dp_fallback", "retry_url_fallback") and outcome.retry_attempt is not None:
                attempt = outcome.retry_attempt
                url_fallbacks_used = attempt.url_fallbacks_used
                continue
            if outcome.action == "aborted":
                raise RoutingAbortedError(
                    "strict DP routing rejection abort threshold reached",
                    shard_metrics=self.shard_metrics(),
                )
            return result, outcome

    def shard_metrics(self) -> dict[str, Any]:
        with self._lock:
            return {
                "shard_id": self.shard_id,
                "dp_rank_distribution": dict(self.dp_rank_distribution),
                "dp_rank_fallback_count": int(self.dp_rank_fallback_count),
                "url_route_fallback_count": int(self.url_route_fallback_count),
                "routing_retry_overhead_ms": round(float(self.routing_retry_overhead_ms), 3),
                "tainted": bool(self.tainted),
                "taint_reason": self.taint_reason,
                "state": self.state,
                "fallback_active": bool(self.fallback_active),
                "aborted": bool(self.aborted),
                "routing_degraded": bool(self.routing_degraded),
                "routed_completed": int(self.routed_completed),
                "unrouted_completed": int(self.unrouted_completed),
                "injected_count": int(self.injected_count),
            }

    def routing_metadata(self) -> dict[str, Any]:
        with self._lock:
            p = self.policy
            policy_dict = p.to_dict()
            snapshot = self.shard_metrics()
            return {
                **policy_dict,
                "mode": p.routing_mode,
                "target_kind": self.legacy_target_kind,
                "detected_dp_size": int(p.effective_dp_size),
                "session_id_header": p.session_id_header,
                "routing_mode": p.routing_mode,
                "wire_mode": p.wire_mode,
                "injected_count": int(self.injected_count),
                "fallback_count": int(self.dp_rank_fallback_count),
                "disabled_after_rejection": bool(self.fallback_active),
                "dp_rank_fallback_count": snapshot["dp_rank_fallback_count"],
                "url_route_fallback_count": snapshot["url_route_fallback_count"],
                "routing_retry_overhead_ms": snapshot["routing_retry_overhead_ms"],
                "dp_rank_distribution": snapshot["dp_rank_distribution"],
                "tainted": snapshot["tainted"],
                "taint_reason": snapshot["taint_reason"],
                "routing_degraded": snapshot["routing_degraded"],
                "routing_sensitivity": self.routing_sensitivity,
            }

    def stage_metrics(self) -> dict[str, Any]:
        with self._lock:
            p = self.policy
            snap = self.shard_metrics()
            return {
                **self.routing_metadata(),
                "dp_rank_distribution": snap["dp_rank_distribution"],
                "dp_rank_fallback_count": snap["dp_rank_fallback_count"],
                "url_route_fallback_count": snap["url_route_fallback_count"],
                "routing_retry_overhead_ms": snap["routing_retry_overhead_ms"],
                "tainted": snap["tainted"],
                "taint_reason": snap["taint_reason"],
                "routing_degraded": snap["routing_degraded"],
                "routed_completed": snap["routed_completed"],
                "unrouted_completed": snap["unrouted_completed"],
                "dp_routing_owner": p.dp_routing_owner,
                "effective_dp_size": int(p.effective_dp_size),
            }
