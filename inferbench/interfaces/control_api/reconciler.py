"""Bounded in-memory record cache with LRU-like eviction for non-running entries."""

from __future__ import annotations

from typing import Any, Callable


def prune_non_running_cache(cache: dict[str, dict[str, Any]], max_size: int) -> None:
    """Evict oldest non-running entries until len(cache) <= max_size."""
    if len(cache) <= max_size:
        return
    removable = [k for k, v in cache.items() if v.get("status") != "running"]
    while len(cache) > max_size and removable:
        cache.pop(removable.pop(0), None)


def find_persisted_job_by_idempotency(
    jobs: list[dict[str, Any]],
    *,
    experiment_id: str,
    idempotency_key: str,
) -> dict[str, Any] | None:
    for rec in jobs:
        if rec.get("experiment_id") == experiment_id and rec.get("idempotency_key") == idempotency_key:
            return rec
    return None


def release_agent_leases_async(
    targets: list[tuple[Any, str]],
    release_fn: Callable[..., Any],
) -> None:
    import threading

    def _run() -> None:
        for node, run_id in targets:
            try:
                release_fn(node, run_id=run_id)
            except Exception:
                pass

    if targets:
        threading.Thread(target=_run, daemon=True, name="inferbench-orphan-release").start()
