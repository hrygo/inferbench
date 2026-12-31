"""Domain records for Agent OTA rollout planning and per-node attempts."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any


class UpgradeRolloutStatus(StrEnum):
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    PARTIAL_FAILED = "partial_failed"
    CANCELLED = "cancelled"


class UpgradeNodeStatus(StrEnum):
    PENDING = "pending"
    DRAINING = "draining"
    DOWNLOADING = "downloading"
    INSTALLING = "installing"
    VERIFYING = "verifying"
    SUCCEEDED = "succeeded"
    ROLLED_BACK = "rolled_back"
    SKIPPED = "skipped"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL_NODE_UPGRADE_STATUSES = frozenset(
    {
        UpgradeNodeStatus.SUCCEEDED,
        UpgradeNodeStatus.ROLLED_BACK,
        UpgradeNodeStatus.SKIPPED,
        UpgradeNodeStatus.FAILED,
        UpgradeNodeStatus.CANCELLED,
    }
)
ACTIVE_ROLLOUT_STATUSES = frozenset(
    {
        UpgradeRolloutStatus.RUNNING,
        UpgradeRolloutStatus.PAUSED,
        UpgradeRolloutStatus.CANCELLING,
    }
)


@dataclass(frozen=True)
class UpgradeRollout:
    rollout_id: str
    target_version: str
    status: str = UpgradeRolloutStatus.RUNNING.value
    canary_first: bool = True
    max_concurrency: int = 2
    busy_policy: str = "skip"
    drain_timeout_sec: int = 1800
    failure_threshold: int = 1
    allow_downgrade: bool = False
    actor_name: str = ""
    created_at: str = ""
    updated_at: str = ""
    finished_at: str | None = None
    summary: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str = ""
    request_hash: str = ""

    def to_dict(self, *, tasks: list[UpgradeNodeTask] | None = None) -> dict[str, Any]:
        data = asdict(self)
        data.pop("idempotency_key", None)
        data.pop("request_hash", None)
        if tasks is not None:
            data["tasks"] = [task.to_dict() for task in tasks]
        return data


@dataclass(frozen=True)
class UpgradeNodeTask:
    task_id: str
    rollout_id: str
    node_id: str
    upgrade_id: str = ""
    attempt_count: int = 0
    arch: str = ""
    from_version: str = ""
    to_version: str = ""
    package_name: str = ""
    package_sha256: str = ""
    status: str = UpgradeNodeStatus.PENDING.value
    phase_message: str = ""
    rolled_back: bool = False
    output_tail: str = ""
    started_at: str | None = None
    updated_at: str = ""
    finished_at: str | None = None

    @property
    def terminal(self) -> bool:
        return self.status in {item.value for item in TERMINAL_NODE_UPGRADE_STATUSES}

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
