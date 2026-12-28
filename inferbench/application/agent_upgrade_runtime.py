"""Rollout scheduling and per-task execution for Control Plane Agent OTA."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any

from inferbench.application.agent_upgrade_support import (
    _ACTIVE_TASK_VALUES,
    _IN_FLIGHT_VALUES,
    _TERMINAL_NODE_VALUES,
    _now_iso,
    _parse_ts,
    _sanitize_tail,
)
from inferbench.domain.models import NodeStatus
from inferbench.domain.protocol import generate_id
from inferbench.domain.upgrade import (
    UpgradeNodeStatus,
    UpgradeNodeTask,
    UpgradeRollout,
    UpgradeRolloutStatus,
)
from inferbench.ports.storage import ExperimentRepoPort
from inferbench.ports.transport import NodeTransportError, NodeTransportPort


class AgentUpgradeRuntimeMixin:
    """Scheduling pass and task execution methods mixed into AgentUpgradeService.

    The host class owns persistent repositories, transport access and the
    rollout lock map; this mixin only implements the rollout state machine.
    """

    repo: ExperimentRepoPort
    transport: NodeTransportPort
    _node_busy_fn: Callable[[str], bool]
    _package_catalog_fn: Callable[[], Iterable[Mapping[str, Any]]]

    def _rollout_lock(self, rollout_id: str) -> Any:  # pragma: no cover - provided by host
        raise NotImplementedError

    def _emit(self, event_type: str, **payload: Any) -> None:  # pragma: no cover - provided by host
        raise NotImplementedError

    def _packages_by_arch(self, target_version: str) -> dict[str, dict[str, Any]]:  # pragma: no cover
        raise NotImplementedError

    def advance_rollout(self, rollout_id: str) -> dict[str, Any] | None:
        """Execute one idempotent scheduling/polling pass for a rollout."""

        lock = self._rollout_lock(rollout_id)
        with lock:
            rollout = self.repo.get_upgrade_rollout(rollout_id)
            if rollout is None:
                return None
            if rollout.status in {
                UpgradeRolloutStatus.COMPLETED.value,
                UpgradeRolloutStatus.PARTIAL_FAILED.value,
                UpgradeRolloutStatus.CANCELLED.value,
            }:
                return self._detail(rollout)
            tasks = self.repo.list_upgrade_node_tasks(rollout_id)
            now = _now_iso()

            for task in list(tasks):
                if task.status in _ACTIVE_TASK_VALUES:
                    updated = self._poll_active_task(task, rollout, now)
                    if updated != task:
                        self._persist_task_update(updated, previous=task)
            tasks = self.repo.list_upgrade_node_tasks(rollout_id)

            for task in list(tasks):
                if task.status != UpgradeNodeStatus.DRAINING.value:
                    continue
                if rollout.status != UpgradeRolloutStatus.RUNNING.value:
                    # Pausing and cancelling stop new dispatch immediately;
                    # in-flight work keeps converging through the poll loop.
                    continue
                if self._node_busy_fn(task.node_id):
                    if self._elapsed_sec(task.started_at or task.updated_at) >= rollout.drain_timeout_sec:
                        skipped = replace(
                            task,
                            status=UpgradeNodeStatus.SKIPPED.value,
                            phase_message="drain_timeout_node_still_busy",
                            updated_at=now,
                            finished_at=now,
                        )
                        self._persist_task_update(skipped, previous=task)
                        self.repo.release_node_draining_rollout(task.node_id, rollout_id)
                    else:
                        self._persist_task_update(replace(task, updated_at=now), previous=task)
                    continue
                updated = self._start_task(task, rollout, now)
                if updated != task:
                    self._persist_task_update(updated, previous=task)

            tasks = self.repo.list_upgrade_node_tasks(rollout_id)
            rollout = self.repo.get_upgrade_rollout(rollout_id) or rollout
            if all(task.status in _TERMINAL_NODE_VALUES for task in tasks):
                final_status = (
                    UpgradeRolloutStatus.CANCELLED.value
                    if rollout.status == UpgradeRolloutStatus.CANCELLING.value
                    else (
                        UpgradeRolloutStatus.PARTIAL_FAILED.value
                        if any(
                            task.status
                            in {
                                UpgradeNodeStatus.FAILED.value,
                                UpgradeNodeStatus.ROLLED_BACK.value,
                            }
                            for task in tasks
                        )
                        else UpgradeRolloutStatus.COMPLETED.value
                    )
                )
                updated_rollout = self.repo.update_upgrade_rollout(
                    rollout_id,
                    status=final_status,
                    updated_at=now,
                    finished_at=now,
                )
                self._emit(
                    "upgrade_rollout_completed",
                    rollout_id=rollout_id,
                    status=final_status,
                )
                return self._detail(updated_rollout)

            if rollout.status != UpgradeRolloutStatus.RUNNING.value:
                return self._detail(rollout)

            canary_active = False
            canary_succeeded = any(task.status == UpgradeNodeStatus.SUCCEEDED.value for task in tasks)
            if rollout.canary_first and not canary_succeeded:
                failed = next(
                    (
                        task
                        for task in tasks
                        if task.status
                        in {UpgradeNodeStatus.FAILED.value, UpgradeNodeStatus.ROLLED_BACK.value}
                    ),
                    None,
                )
                if failed is not None:
                    summary = {**rollout.summary, "pause_reason": "canary_failed"}
                    updated_rollout = self.repo.update_upgrade_rollout(
                        rollout_id,
                        status=UpgradeRolloutStatus.PAUSED.value,
                        updated_at=now,
                        summary=summary,
                    )
                    self._emit("upgrade_rollout_paused", rollout_id=rollout_id, reason="canary_failed")
                    return self._detail(updated_rollout)
                if any(task.status in _IN_FLIGHT_VALUES for task in tasks):
                    canary_active = True

            failed_count = sum(
                1
                for task in tasks
                if task.status in {UpgradeNodeStatus.FAILED.value, UpgradeNodeStatus.ROLLED_BACK.value}
            )
            if failed_count >= rollout.failure_threshold:
                summary = {**rollout.summary, "pause_reason": "failure_threshold"}
                updated_rollout = self.repo.update_upgrade_rollout(
                    rollout_id,
                    status=UpgradeRolloutStatus.PAUSED.value,
                    updated_at=now,
                    summary=summary,
                )
                self._emit("upgrade_rollout_paused", rollout_id=rollout_id, reason="failure_threshold")
                return self._detail(updated_rollout)

            pending = [task for task in tasks if task.status == UpgradeNodeStatus.PENDING.value]
            if rollout.canary_first and not canary_succeeded:
                if canary_active:
                    return self._detail(rollout)
                for task in pending:
                    updated = self._start_task(task, rollout, now)
                    if updated != task:
                        self._persist_task_update(updated, previous=task)
                    # A failed canary must not allow the next pending node to
                    # start in the same scheduling pass.  Skipped canaries are
                    # deliberately advanced to the next eligible node.
                    if updated.status in {
                        UpgradeNodeStatus.FAILED.value,
                        UpgradeNodeStatus.ROLLED_BACK.value,
                    }:
                        break
                    if updated.status in _IN_FLIGHT_VALUES:
                        break
            else:
                occupied = sum(
                    1
                    for task in tasks
                    if task.status in _IN_FLIGHT_VALUES
                )
                dispatched_failures = 0
                for task in pending:
                    if occupied >= rollout.max_concurrency:
                        break
                    updated = self._start_task(task, rollout, now)
                    if updated != task:
                        self._persist_task_update(updated, previous=task)
                    if updated.status in _IN_FLIGHT_VALUES:
                        occupied += 1
                    elif updated.status in {
                        UpgradeNodeStatus.FAILED.value,
                        UpgradeNodeStatus.ROLLED_BACK.value,
                    }:
                        dispatched_failures += 1
                        if dispatched_failures >= rollout.failure_threshold:
                            break
            tasks = self.repo.list_upgrade_node_tasks(rollout_id)
            current = self.repo.get_upgrade_rollout(rollout_id) or rollout
            if current.status == UpgradeRolloutStatus.RUNNING.value:
                canary_succeeded = any(
                    task.status == UpgradeNodeStatus.SUCCEEDED.value for task in tasks
                )
                failed_tasks = [
                    task
                    for task in tasks
                    if task.status
                    in {UpgradeNodeStatus.FAILED.value, UpgradeNodeStatus.ROLLED_BACK.value}
                ]
                if current.canary_first and not canary_succeeded and failed_tasks:
                    summary = {**current.summary, "pause_reason": "canary_failed"}
                    paused = self.repo.update_upgrade_rollout(
                        rollout_id,
                        status=UpgradeRolloutStatus.PAUSED.value,
                        updated_at=now,
                        summary=summary,
                    )
                    self._emit(
                        "upgrade_rollout_paused",
                        rollout_id=rollout_id,
                        reason="canary_failed",
                    )
                    return self._detail(paused)
                if len(failed_tasks) >= current.failure_threshold:
                    summary = {**current.summary, "pause_reason": "failure_threshold"}
                    paused = self.repo.update_upgrade_rollout(
                        rollout_id,
                        status=UpgradeRolloutStatus.PAUSED.value,
                        updated_at=now,
                        summary=summary,
                    )
                    self._emit(
                        "upgrade_rollout_paused",
                        rollout_id=rollout_id,
                        reason="failure_threshold",
                    )
                    return self._detail(paused)
            return self._detail(current)

    def _persist_task_update(self, task: UpgradeNodeTask, *, previous: UpgradeNodeTask) -> None:
        self.repo.upsert_upgrade_node_task(task)
        if task.status in _TERMINAL_NODE_VALUES:
            self.repo.release_node_draining_rollout(task.node_id, task.rollout_id)
            event = {
                "rollout_id": task.rollout_id,
                "node_id": task.node_id,
                "upgrade_id": task.upgrade_id,
                "status": task.status,
                "phase_message": task.phase_message,
                "rolled_back": task.rolled_back,
            }
            self._emit("upgrade_node_updated", **event)
        elif task.status != previous.status or task.phase_message != previous.phase_message:
            self._emit(
                "upgrade_node_updated",
                rollout_id=task.rollout_id,
                node_id=task.node_id,
                upgrade_id=task.upgrade_id,
                status=task.status,
                phase_message=task.phase_message,
                rolled_back=task.rolled_back,
            )

    def _start_task(
        self,
        task: UpgradeNodeTask,
        rollout: UpgradeRollout,
        now: str,
    ) -> UpgradeNodeTask:
        node = self.repo.get_node(task.node_id)
        if node is None:
            return replace(
                task,
                status=UpgradeNodeStatus.FAILED.value,
                phase_message="node_not_found",
                updated_at=now,
                finished_at=now,
            )
        caps = node.capabilities
        roles = tuple(caps.roles) if caps is not None else ()
        if (caps is not None and (caps.is_control_host or caps.co_located)) or "control" in {
            role.strip().lower() for role in roles
        }:
            return replace(
                task,
                status=UpgradeNodeStatus.SKIPPED.value,
                phase_message="co_located_control_host",
                updated_at=now,
                finished_at=now,
            )
        if node.status != NodeStatus.ONLINE:
            return replace(
                task,
                status=UpgradeNodeStatus.SKIPPED.value,
                phase_message="node_offline",
                updated_at=now,
                finished_at=now,
            )
        busy = bool(self._node_busy_fn(task.node_id))
        if busy:
            if rollout.busy_policy == "skip":
                return replace(
                    task,
                    status=UpgradeNodeStatus.SKIPPED.value,
                    phase_message="node_busy",
                    updated_at=now,
                    finished_at=now,
                )
            if not self.repo.acquire_node_draining_rollout(task.node_id, rollout.rollout_id):
                node_now = self.repo.get_node(task.node_id)
                if node_now is None or node_now.draining_rollout_id != rollout.rollout_id:
                    return replace(
                        task,
                        status=UpgradeNodeStatus.SKIPPED.value,
                        phase_message="node_draining_by_other_rollout",
                        updated_at=now,
                        finished_at=now,
                    )
            return replace(
                task,
                status=UpgradeNodeStatus.DRAINING.value,
                phase_message="waiting_for_active_lease",
                started_at=task.started_at or now,
                updated_at=now,
            )

        pkg = self._package_for_task(task, rollout.target_version)
        if pkg is None:
            return replace(
                task,
                status=UpgradeNodeStatus.SKIPPED.value,
                phase_message="package_unavailable",
                updated_at=now,
                finished_at=now,
            )
        upgrade_id = task.upgrade_id
        if not upgrade_id:
            upgrade_id = generate_id("upg")
        attempt_count = task.attempt_count
        if attempt_count == 0:
            attempt_count = 1
        payload = {
            "upgrade_id": upgrade_id,
            "package_id": str(pkg.get("package_id") or ""),
            "expected_sha256": str(pkg.get("sha256") or task.package_sha256),
            "target_version": rollout.target_version,
            "size_bytes": int(pkg.get("size_bytes") or 0),
            "allow_downgrade": bool(rollout.allow_downgrade),
        }
        try:
            self.transport.start_self_upgrade(node, payload)
        except NodeTransportError as exc:
            code = str(getattr(exc.envelope, "code", "") or "")
            if code in {"AGENT_BUSY", "UPGRADE_IN_PROGRESS"}:
                if rollout.busy_policy == "skip":
                    return replace(
                        task,
                        upgrade_id=upgrade_id,
                        attempt_count=attempt_count,
                        status=UpgradeNodeStatus.SKIPPED.value,
                        phase_message="agent_busy",
                        updated_at=now,
                        finished_at=now,
                    )
                if not self.repo.acquire_node_draining_rollout(task.node_id, rollout.rollout_id):
                    node_now = self.repo.get_node(task.node_id)
                    if node_now is None or node_now.draining_rollout_id != rollout.rollout_id:
                        return replace(
                            task,
                            status=UpgradeNodeStatus.SKIPPED.value,
                            phase_message="node_draining_by_other_rollout",
                            updated_at=now,
                            finished_at=now,
                        )
                return replace(
                    task,
                    upgrade_id="",
                    status=UpgradeNodeStatus.DRAINING.value,
                    phase_message="agent_busy_retry",
                    started_at=task.started_at or now,
                    updated_at=now,
                )
            if code == "CO_LOCATED_CONTROL_HOST":
                return replace(
                    task,
                    status=UpgradeNodeStatus.SKIPPED.value,
                    phase_message=code.lower(),
                    updated_at=now,
                    finished_at=now,
                )
            return replace(
                task,
                upgrade_id=upgrade_id,
                attempt_count=attempt_count,
                status=UpgradeNodeStatus.FAILED.value,
                phase_message=_sanitize_tail(code or getattr(exc.envelope, "message", str(exc)), limit=256),
                updated_at=now,
                finished_at=now,
            )
        return replace(
            task,
            upgrade_id=upgrade_id,
            attempt_count=attempt_count,
            arch=node.arch.value,
            from_version=node.agent_version,
            to_version=rollout.target_version,
            package_name=str(pkg.get("filename") or task.package_name),
            package_sha256=str(pkg.get("sha256") or task.package_sha256),
            status=UpgradeNodeStatus.DOWNLOADING.value,
            phase_message="accepted_by_agent",
            started_at=task.started_at or now,
            updated_at=now,
            finished_at=None,
        )

    def _package_for_task(self, task: UpgradeNodeTask, target_version: str) -> dict[str, Any] | None:
        if task.package_name and task.package_sha256:
            for raw in self._package_catalog_fn():
                pkg = dict(raw) if isinstance(raw, Mapping) else {}
                if (
                    str(pkg.get("filename") or "") == task.package_name
                    and str(pkg.get("sha256") or "") == task.package_sha256
                ):
                    return pkg
        return self._packages_by_arch(target_version).get(task.arch)

    def _poll_active_task(
        self,
        task: UpgradeNodeTask,
        rollout: UpgradeRollout,
        now: str,
    ) -> UpgradeNodeTask:
        node = self.repo.get_node(task.node_id)
        if node is None:
            return replace(
                task,
                status=UpgradeNodeStatus.FAILED.value,
                phase_message="node_not_found",
                updated_at=now,
                finished_at=now,
            )
        timeout_sec = 180 if task.status == UpgradeNodeStatus.VERIFYING.value else 600
        try:
            status = self.transport.get_self_upgrade_status(node)
        except NodeTransportError as exc:
            if self._elapsed_sec(task.updated_at or task.started_at) >= timeout_sec:
                return replace(
                    task,
                    status=UpgradeNodeStatus.FAILED.value,
                    phase_message=_sanitize_tail(getattr(exc.envelope, "code", "verify_timeout"), limit=256),
                    updated_at=now,
                    finished_at=now,
                )
            return task
        agent_status = str(status.get("status") or "idle").strip().lower()
        same_attempt = str(status.get("upgrade_id") or "") == task.upgrade_id
        error_code = str(status.get("error_code") or "").strip()
        output_tail = _sanitize_tail(status.get("output_tail") or task.output_tail)
        if same_attempt and agent_status in {"downloading", "installing"}:
            mapped_status = (
                UpgradeNodeStatus.INSTALLING.value
                if agent_status == "installing"
                else UpgradeNodeStatus.DOWNLOADING.value
            )
            return replace(
                task,
                status=mapped_status,
                phase_message=str(status.get("error_code") or agent_status),
                output_tail=output_tail,
                updated_at=now if mapped_status != task.status else task.updated_at,
            )
        if same_attempt and agent_status == "failed" and error_code == "AGENT_BUSY":
            if rollout.busy_policy == "skip":
                return replace(
                    task,
                    status=UpgradeNodeStatus.SKIPPED.value,
                    phase_message="agent_busy",
                    output_tail=output_tail,
                    updated_at=now,
                    finished_at=now,
                )
            if rollout.status != UpgradeRolloutStatus.RUNNING.value:
                # A paused/cancelling rollout must still converge in-flight
                # attempts; it cannot create a new draining wait after the
                # operator has stopped scheduling.
                return replace(
                    task,
                    status=UpgradeNodeStatus.FAILED.value,
                    phase_message="agent_busy",
                    output_tail=output_tail,
                    updated_at=now,
                    finished_at=now,
                )
            if not self.repo.acquire_node_draining_rollout(task.node_id, rollout.rollout_id):
                node_now = self.repo.get_node(task.node_id)
                if node_now is None or node_now.draining_rollout_id != rollout.rollout_id:
                    return replace(
                        task,
                        status=UpgradeNodeStatus.SKIPPED.value,
                        phase_message="node_draining_by_other_rollout",
                        output_tail=output_tail,
                        updated_at=now,
                        finished_at=now,
                    )
            return replace(
                task,
                upgrade_id="",
                status=UpgradeNodeStatus.DRAINING.value,
                phase_message="agent_busy_retry",
                output_tail=output_tail,
                updated_at=now,
                finished_at=None,
            )
        if same_attempt and agent_status == "rolled_back":
            return replace(
                task,
                status=UpgradeNodeStatus.ROLLED_BACK.value,
                phase_message=_sanitize_tail(status.get("error_code") or "agent_rolled_back", limit=256),
                rolled_back=True,
                output_tail=output_tail,
                updated_at=now,
                finished_at=now,
            )
        if same_attempt and agent_status == "failed":
            return replace(
                task,
                status=UpgradeNodeStatus.FAILED.value,
                phase_message=_sanitize_tail(error_code or "agent_upgrade_failed", limit=256),
                output_tail=output_tail,
                updated_at=now,
                finished_at=now,
            )

        # ``succeeded`` and lost state both require an independent health/version check.
        if same_attempt and agent_status in {"succeeded", "idle"} or not same_attempt or agent_status == "succeeded":
            try:
                health = self.transport.health(node)
                healthy = bool(health.get("ok") is True or health.get("status") in {"ok", "healthy"})
                agent_version = str(health.get("agent_version") or health.get("version") or "")
                if healthy and agent_version == rollout.target_version:
                    return replace(
                        task,
                        status=UpgradeNodeStatus.SUCCEEDED.value,
                        phase_message="verified",
                        output_tail=output_tail,
                        updated_at=now,
                        finished_at=now,
                    )
            except NodeTransportError:
                pass
        if self._elapsed_sec(task.updated_at or task.started_at) >= timeout_sec:
            return replace(
                task,
                status=UpgradeNodeStatus.FAILED.value,
                phase_message="verify_timeout",
                output_tail=output_tail,
                updated_at=now,
                finished_at=now,
            )
        return replace(
            task,
            status=UpgradeNodeStatus.VERIFYING.value,
            phase_message=(
                str(status.get("error_code") or "awaiting_agent_state")
                if same_attempt
                else "waiting_for_matching_agent_state"
            ),
            output_tail=output_tail,
            updated_at=now if task.status != UpgradeNodeStatus.VERIFYING.value else task.updated_at,
        )

    @staticmethod
    def _elapsed_sec(raw: str | None) -> float:
        start = _parse_ts(raw)
        if start is None:
            return 0.0
        return max(0.0, (datetime.now(timezone.utc) - start).total_seconds())


__all__ = ["AgentUpgradeRuntimeMixin"]
