"""Protocol negotiation, state-machine transition tables, and deterministic ID/checksum helpers."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any

from inferbench import PROTOCOL_VERSION
from inferbench.domain.models import ExperimentStatus, StageStatus

# Allowed experiment state transitions (Plan -> Confirm -> Unattended Execution)
EXPERIMENT_TRANSITIONS: dict[ExperimentStatus, frozenset[ExperimentStatus]] = {
    ExperimentStatus.DRAFT: frozenset({ExperimentStatus.CONFIRMED, ExperimentStatus.ABORTED}),
    ExperimentStatus.CONFIRMED: frozenset({ExperimentStatus.RUNNING, ExperimentStatus.ABORTED}),
    ExperimentStatus.RUNNING: frozenset({
        ExperimentStatus.COMPLETED,
        ExperimentStatus.FAILED,
        ExperimentStatus.ABORTED,
    }),
    # A Study arm owns exactly one Experiment. Its follow-up Retry and S4 Runs
    # reopen that same Experiment while keeping the immutable Run history intact.
    ExperimentStatus.COMPLETED: frozenset({ExperimentStatus.RUNNING}),
    ExperimentStatus.FAILED: frozenset({ExperimentStatus.RUNNING}),
    ExperimentStatus.ABORTED: frozenset(),
}

STAGE_TRANSITIONS: dict[StageStatus, frozenset[StageStatus]] = {
    StageStatus.PENDING: frozenset({StageStatus.RUNNING, StageStatus.SKIPPED, StageStatus.ABORTED}),
    StageStatus.RUNNING: frozenset({
        StageStatus.COMPLETED,
        StageStatus.FAILED,
        StageStatus.ABORTED,
    }),
    StageStatus.COMPLETED: frozenset(),
    StageStatus.FAILED: frozenset({StageStatus.RUNNING}),  # retry transition
    StageStatus.SKIPPED: frozenset(),
    StageStatus.ABORTED: frozenset(),
}


def can_transition_experiment(current: ExperimentStatus, target: ExperimentStatus) -> bool:
    return target in EXPERIMENT_TRANSITIONS.get(current, frozenset())


def assert_experiment_transition(current: ExperimentStatus, target: ExperimentStatus) -> None:
    if not can_transition_experiment(current, target):
        raise ValueError(f"Illegal experiment status transition: {current.value} -> {target.value}")


def can_transition_stage(current: StageStatus, target: StageStatus) -> bool:
    return target in STAGE_TRANSITIONS.get(current, frozenset())


def assert_stage_transition(current: StageStatus, target: StageStatus) -> None:
    if not can_transition_stage(current, target):
        raise ValueError(f"Illegal stage status transition: {current.value} -> {target.value}")


def parse_protocol_version(version: str) -> tuple[int, int]:
    parts = (version or "").strip().split(".")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Invalid protocol_version format: {version!r} (expected 'MAJOR.MINOR')")
    return int(parts[0]), int(parts[1])


def is_protocol_compatible(peer_version: str, local_version: str = PROTOCOL_VERSION) -> bool:
    """Major version must match; minor version differences are backward compatible."""
    try:
        peer_major, _ = parse_protocol_version(peer_version)
        local_major, _ = parse_protocol_version(local_version)
    except ValueError:
        return False
    return peer_major == local_major


def canonical_json_sha256(obj: Any) -> str:
    payload = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def generate_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"
