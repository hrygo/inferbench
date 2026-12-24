"""Agent version drift planning and rollout orchestration for no-SSH OTA."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from typing import Any

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.application.agent_upgrade_runtime import AgentUpgradeRuntimeMixin
from inferbench.application.agent_upgrade_support import (
    _TERMINAL_NODE_VALUES,
    AgentUpgradeError,
    _now_iso,
    _sanitize_tail,
    node_is_co_located,
    node_payload,
    normalize_upgrade_request,
    packages_by_arch,
    request_hash,
)
from inferbench.domain.models import Node, NodeStatus
from inferbench.domain.protocol import generate_id
from inferbench.domain.upgrade import (
    ACTIVE_ROLLOUT_STATUSES,
    UpgradeNodeStatus,
    UpgradeNodeTask,
    UpgradeRollout,
    UpgradeRolloutStatus,
)
from inferbench.domain.versioning import compare_versions, parse_semver
from inferbench.ports.errors import NodeUpgradeBusyError
from inferbench.ports.storage import ExperimentRepoPort
from inferbench.ports.transport import NodeTransportError, NodeTransportPort

logger = logging.getLogger(__name__)


class AgentUpgradeService(AgentUpgradeRuntimeMixin):
    """Control-side OTA planner and rollout state machine."""

    def __init__(
        self,
        repo: ExperimentRepoPort,
        transport: NodeTransportPort,
        *,
        package_catalog_fn: Callable[[], Iterable[Mapping[str, Any]]],
        node_busy_fn: Callable[[str], bool] | None = None,
        platform_upgrade_active_fn: Callable[[], bool] | None = None,
        event_callback: Callable[[dict[str, Any]], None] | None = None,
        auto_start_workers: bool = True,
        poll_interval_sec: float = 1.0,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.repo = repo
        self.transport = transport
        self._package_catalog_fn = package_catalog_fn
        self._node_busy_fn = node_busy_fn or self._default_node_busy
        self._platform_upgrade_active_fn = platform_upgrade_active_fn
        self._event_callback = event_callback
        self._auto_start_workers = bool(auto_start_workers)
        self._poll_interval_sec = max(0.05, float(poll_interval_sec))
        self._sleep = sleep_fn
        self._locks_guard = threading.Lock()
        self._rollout_locks: dict[str, threading.RLock] = {}
        self._workers: dict[str, threading.Thread] = {}
        self._wake_events: dict[str, threading.Event] = {}
        self._stop_event = threading.Event()

    def _default_node_busy(self, node_id: str) -> bool:
        get_lease = getattr(self.repo, "get_lease", None)
        return bool(callable(get_lease) and get_lease(node_id) is not None)

    def _emit(self, event_type: str, **payload: Any) -> None:
        if self._event_callback is None:
            return
        try:
            self._event_callback({"type": event_type, **payload})
        except Exception:  # pragma: no cover - UI event delivery must never break OTA
            logger.exception("Failed to publish upgrade event %s", event_type)

    def _rollout_lock(self, rollout_id: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._rollout_locks.get(rollout_id)
            if lock is None:
                lock = threading.RLock()
                self._rollout_locks[rollout_id] = lock
            return lock

    def _packages_by_arch(self, target_version: str) -> dict[str, dict[str, Any]]:
        return packages_by_arch(self._package_catalog_fn(), target_version)

    @staticmethod
    def _node_payload(node: Node, target_version: str, package: Mapping[str, Any] | None) -> dict[str, Any]:
        return node_payload(node, target_version, package)

    def _busy_nodes(self, nodes: Iterable[Node]) -> set[str]:
        busy: set[str] = set()
        for node in nodes:
            try:
                if self._node_busy_fn(node.node_id):
                    busy.add(node.node_id)
            except Exception:
                busy.add(node.node_id)
        return busy

    def plan(
        self,
        *,
        target_version: str | None = None,
        allow_downgrade: bool = False,
    ) -> dict[str, Any]:
        target = str(target_version or __version__).strip()
        parse_semver(target)
        packages = self._packages_by_arch(target)
        nodes = self.repo.list_nodes()
        busy = self._busy_nodes(nodes)
        rows: list[dict[str, Any]] = []
        counts: dict[str, int] = {
            "total": len(nodes),
            "eligible": 0,
            "up_to_date": 0,
            "ahead": 0,
            "co_located": 0,
            "offline": 0,
            "blocked": 0,
            "busy": 0,
        }
        for node in nodes:
            pkg = packages.get(node.arch.value)
            row = self._node_payload(node, target, pkg)
            row["busy"] = node.node_id in busy
            row["selectable"] = row["classification"] == "eligible" or (
                row["classification"] == "ahead"
                and bool(allow_downgrade)
                and pkg is not None
            )
            counts[row["classification"]] = counts.get(row["classification"], 0) + 1
            if row["busy"]:
                counts["busy"] += 1
            rows.append(row)
        return {
            "control_version": __version__,
            "target_version": target,
            "protocol_version": PROTOCOL_VERSION,
            "packages": [packages[key] for key in sorted(packages)],
            "nodes": rows,
            "summary": counts,
            "allow_downgrade": bool(allow_downgrade),
        }

    def _normalize_request(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return normalize_upgrade_request(payload)

    @staticmethod
    def _request_hash(request: Mapping[str, Any]) -> str:
        return request_hash(request)

    def create_rollout(
        self,
        payload: Mapping[str, Any],
        *,
        actor_name: str = "",
        idempotency_key: str = "",
        allow_during_platform_upgrade: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        if (
            not allow_during_platform_upgrade
            and self._platform_upgrade_active_fn is not None
            and self._platform_upgrade_active_fn()
        ):
            raise AgentUpgradeError(
                "PLATFORM_UPGRADE_IN_PROGRESS",
                "Cannot start Agent OTA rollout while a Control Plane platform upgrade is active",
                status_code=409,
            )
        try:
            request = self._normalize_request(payload)
        except (TypeError, ValueError) as exc:
            raise AgentUpgradeError("INVALID_REQUEST", str(exc), status_code=422) from exc
        request_hash = self._request_hash(request)
        key = str(idempotency_key or "").strip()
        if key:
            existing = self.repo.get_upgrade_rollout_by_idempotency_key(key)
            if existing is not None:
                if existing.request_hash != request_hash:
                    raise AgentUpgradeError(
                        "IDEMPOTENCY_CONFLICT",
                        "Idempotency-Key was already used with a different payload",
                    )
                return self._detail(existing), False

        target = request["target_version"]
        packages = self._packages_by_arch(target)
        all_nodes = {node.node_id: node for node in self.repo.list_nodes()}
        selected_ids = list(request["node_ids"])
        if not selected_ids and request["all_outdated"]:
            for node in all_nodes.values():
                row = self._node_payload(node, target, packages.get(node.arch.value))
                if row["classification"] == "eligible" or (
                    row["classification"] == "ahead" and request["allow_downgrade"]
                ):
                    selected_ids.append(node.node_id)
        if not selected_ids:
            raise AgentUpgradeError(
                "NO_UPGRADE_TARGETS",
                "No target nodes were selected and no outdated eligible nodes were found",
                status_code=422,
            )
        for node_id in selected_ids:
            if node_id not in all_nodes:
                raise AgentUpgradeError("NODE_NOT_FOUND", f"Node not found: {node_id}", status_code=404)
            active = self.repo.find_active_upgrade_rollout_for_node(node_id)
            if active is not None:
                raise AgentUpgradeError(
                    "NODE_UPGRADE_IN_PROGRESS",
                    f"Node {node_id} is already reserved by rollout {active.rollout_id}",
                )

        now = _now_iso()
        rollout_id = generate_id("upg")
        tasks: list[UpgradeNodeTask] = []
        for node_id in selected_ids:
            node = all_nodes[node_id]
            pkg = packages.get(node.arch.value)
            status = UpgradeNodeStatus.PENDING.value
            phase_message = ""
            if node_is_co_located(node):
                raise AgentUpgradeError(
                    "CO_LOCATED_CONTROL_HOST",
                    f"Node {node_id} is co-located with the control plane and must follow control upgrades",
                )
            if node.status != NodeStatus.ONLINE:
                status = UpgradeNodeStatus.SKIPPED.value
                phase_message = "node_offline"
            else:
                try:
                    cmp = compare_versions(node.agent_version, target)
                except ValueError:
                    cmp = -1
                if cmp == 0:
                    status = UpgradeNodeStatus.SKIPPED.value
                    phase_message = "already_up_to_date"
                elif cmp > 0 and not request["allow_downgrade"]:
                    raise AgentUpgradeError(
                        "DOWNGRADE_NOT_ALLOWED",
                        f"Node {node_id} runs ahead version {node.agent_version}; set allow_downgrade=true",
                        status_code=422,
                    )
                elif pkg is None:
                    status = UpgradeNodeStatus.SKIPPED.value
                    phase_message = "package_unavailable"
            tasks.append(
                UpgradeNodeTask(
                    task_id=generate_id("upt"),
                    rollout_id=rollout_id,
                    node_id=node_id,
                    arch=node.arch.value,
                    from_version=node.agent_version,
                    to_version=target,
                    package_name=str((pkg or {}).get("filename") or ""),
                    package_sha256=str((pkg or {}).get("sha256") or ""),
                    status=status,
                    phase_message=phase_message,
                    updated_at=now,
                    finished_at=now if status in _TERMINAL_NODE_VALUES else None,
                )
            )
        initial_terminal = all(task.status in _TERMINAL_NODE_VALUES for task in tasks)
        rollout = UpgradeRollout(
            rollout_id=rollout_id,
            target_version=target,
            status=UpgradeRolloutStatus.COMPLETED.value if initial_terminal else UpgradeRolloutStatus.RUNNING.value,
            canary_first=bool(request["canary_first"]),
            max_concurrency=int(request["max_concurrency"]),
            busy_policy=str(request["busy_policy"]),
            drain_timeout_sec=int(request["drain_timeout_sec"]),
            failure_threshold=int(request["failure_threshold"]),
            allow_downgrade=bool(request["allow_downgrade"]),
            actor_name=str(actor_name or ""),
            created_at=now,
            updated_at=now,
            finished_at=now if initial_terminal else None,
            idempotency_key=key,
            request_hash=request_hash,
        )
        try:
            self.repo.create_upgrade_rollout(rollout, tasks)
        except NodeUpgradeBusyError as exc:
            raise AgentUpgradeError("NODE_UPGRADE_IN_PROGRESS", str(exc)) from exc
        self._emit("upgrade_rollout_started", rollout_id=rollout_id, target_version=target)
        if not initial_terminal and self._auto_start_workers:
            self._ensure_worker(rollout_id)
        return self._detail(rollout), True

    def get_rollout(self, rollout_id: str) -> dict[str, Any]:
        rollout = self.repo.get_upgrade_rollout(rollout_id)
        if rollout is None:
            raise KeyError(f"Upgrade rollout not found: {rollout_id}")
        return self._detail(rollout)

    def list_rollouts(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        rows = self.repo.list_upgrade_rollouts(limit=limit, offset=offset)
        return {
            "rollouts": [self._detail(row, include_tasks=False) for row in rows],
            "limit": max(1, min(500, int(limit))),
            "offset": max(0, int(offset)),
        }

    def _detail(self, rollout: UpgradeRollout, *, include_tasks: bool = True) -> dict[str, Any]:
        tasks = self.repo.list_upgrade_node_tasks(rollout.rollout_id)
        counts = {key: 0 for key in ("pending", "draining", "downloading", "installing", "verifying", "succeeded", "rolled_back", "skipped", "failed", "cancelled")}
        for task in tasks:
            counts[task.status] = counts.get(task.status, 0) + 1
        summary = {
            "total": len(tasks),
            "pending": counts["pending"],
            "in_flight": counts["draining"] + counts["downloading"] + counts["installing"] + counts["verifying"],
            "succeeded": counts["succeeded"],
            "failed": counts["failed"],
            "rolled_back": counts["rolled_back"],
            "skipped": counts["skipped"],
            "cancelled": counts["cancelled"],
            **rollout.summary,
        }
        data = rollout.to_dict(tasks=tasks if include_tasks else None)
        data["summary"] = summary
        if not include_tasks:
            data["tasks"] = []
        return data

    def action(self, rollout_id: str, action: str, *, actor_name: str = "") -> dict[str, Any]:
        normalized = str(action or "").strip().lower()
        if normalized not in {"pause", "resume", "cancel", "retry-failed"}:
            raise AgentUpgradeError(
                "INVALID_ROLLOUT_ACTION",
                f"Unsupported rollout action: {action}",
                status_code=422,
            )
        lock = self._rollout_lock(rollout_id)
        with lock:
            rollout = self.repo.get_upgrade_rollout(rollout_id)
            if rollout is None:
                raise KeyError(f"Upgrade rollout not found: {rollout_id}")
            tasks = self.repo.list_upgrade_node_tasks(rollout_id)
            now = _now_iso()
            if normalized == "pause":
                if rollout.status != UpgradeRolloutStatus.RUNNING.value:
                    raise AgentUpgradeError("INVALID_ROLLOUT_STATE", "Only running rollouts can be paused")
                summary = {**rollout.summary, "pause_reason": "manual_pause"}
                updated = self.repo.update_upgrade_rollout(
                    rollout_id,
                    status=UpgradeRolloutStatus.PAUSED.value,
                    updated_at=now,
                    summary=summary,
                )
                self._emit("upgrade_rollout_paused", rollout_id=rollout_id, reason="manual_pause")
                return self._detail(updated)
            if normalized == "resume":
                if rollout.status != UpgradeRolloutStatus.PAUSED.value:
                    raise AgentUpgradeError("INVALID_ROLLOUT_STATE", "Only paused rollouts can be resumed")
                summary = {key: value for key, value in rollout.summary.items() if key != "pause_reason"}
                updated = self.repo.update_upgrade_rollout(
                    rollout_id,
                    status=UpgradeRolloutStatus.RUNNING.value,
                    updated_at=now,
                    summary=summary,
                )
                self._wake(rollout_id)
                if self._auto_start_workers:
                    self._ensure_worker(rollout_id)
                return self._detail(updated)
            if normalized == "cancel":
                if rollout.status not in {
                    UpgradeRolloutStatus.RUNNING.value,
                    UpgradeRolloutStatus.PAUSED.value,
                }:
                    raise AgentUpgradeError(
                        "INVALID_ROLLOUT_STATE",
                        "Only running or paused rollouts can be cancelled",
                    )
                for task in tasks:
                    if task.status in {"pending", "draining"}:
                        cancelled = replace(
                            task,
                            status=UpgradeNodeStatus.CANCELLED.value,
                            phase_message="cancelled_by_operator",
                            updated_at=now,
                            finished_at=now,
                        )
                        self.repo.upsert_upgrade_node_task(cancelled)
                        self.repo.release_node_draining_rollout(task.node_id, rollout_id)
                updated = self.repo.update_upgrade_rollout(
                    rollout_id,
                    status=UpgradeRolloutStatus.CANCELLING.value,
                    updated_at=now,
                )
                self._wake(rollout_id)
                if self._auto_start_workers:
                    self._ensure_worker(rollout_id)
                return self._detail(updated)

            if rollout.status not in {
                UpgradeRolloutStatus.PAUSED.value,
                UpgradeRolloutStatus.PARTIAL_FAILED.value,
                UpgradeRolloutStatus.COMPLETED.value,
            }:
                raise AgentUpgradeError(
                    "INVALID_ROLLOUT_STATE",
                    "retry-failed requires a paused, partial_failed, or completed rollout",
                )
            retryable = {
                UpgradeNodeStatus.FAILED.value,
                UpgradeNodeStatus.ROLLED_BACK.value,
                UpgradeNodeStatus.SKIPPED.value,
            }
            targets = [task for task in tasks if task.status in retryable]
            if not targets:
                raise AgentUpgradeError("INVALID_ROLLOUT_STATE", "Rollout has no failed or skipped tasks to retry")
            for task in targets:
                active = self.repo.find_active_upgrade_rollout_for_node(task.node_id)
                if active is not None and active.rollout_id != rollout_id:
                    raise AgentUpgradeError(
                        "NODE_UPGRADE_IN_PROGRESS",
                        f"Node {task.node_id} is already reserved by rollout {active.rollout_id}",
                    )
            for task in targets:
                reset = replace(
                    task,
                    upgrade_id=generate_id("upg"),
                    attempt_count=task.attempt_count + 1,
                    status=UpgradeNodeStatus.PENDING.value,
                    phase_message="retry_queued",
                    rolled_back=False,
                    output_tail="",
                    started_at=None,
                    updated_at=now,
                    finished_at=None,
                )
                self.repo.upsert_upgrade_node_task(reset)
                self.repo.release_node_draining_rollout(task.node_id, rollout_id)
            summary = {key: value for key, value in rollout.summary.items() if key != "pause_reason"}
            updated = self.repo.update_upgrade_rollout(
                rollout_id,
                status=UpgradeRolloutStatus.RUNNING.value,
                updated_at=now,
                summary=summary,
            )
            self._wake(rollout_id)
            if self._auto_start_workers:
                self._ensure_worker(rollout_id)
            return self._detail(updated)

    def reconcile_orphaned_upgrade_rollouts(self) -> list[str]:
        reconciled: list[str] = []
        active = self.repo.list_upgrade_rollouts_by_status(
            [item.value for item in ACTIVE_ROLLOUT_STATUSES]
        )
        for rollout in active:
            lock = self._rollout_lock(rollout.rollout_id)
            with lock:
                now = _now_iso()
                tasks = self.repo.list_upgrade_node_tasks(rollout.rollout_id)
                for task in tasks:
                    if task.status in _TERMINAL_NODE_VALUES:
                        continue
                    updated = task
                    if task.status == UpgradeNodeStatus.DRAINING.value:
                        self.repo.release_node_draining_rollout(task.node_id, rollout.rollout_id)
                        updated = replace(
                            task,
                            status=UpgradeNodeStatus.FAILED.value,
                            phase_message="control_restarted_during_drain",
                            updated_at=now,
                            finished_at=now,
                        )
                    elif task.status in {
                        UpgradeNodeStatus.DOWNLOADING.value,
                        UpgradeNodeStatus.INSTALLING.value,
                        UpgradeNodeStatus.VERIFYING.value,
                    }:
                        updated = self._reconcile_task_after_restart(task, rollout, now)
                    if updated != task:
                        self.repo.upsert_upgrade_node_task(updated)
                        if updated.status in _TERMINAL_NODE_VALUES:
                            self.repo.release_node_draining_rollout(task.node_id, rollout.rollout_id)
                            self._emit(
                                "upgrade_node_updated",
                                rollout_id=rollout.rollout_id,
                                node_id=updated.node_id,
                                status=updated.status,
                                phase_message=updated.phase_message,
                            )
                tasks = self.repo.list_upgrade_node_tasks(rollout.rollout_id)
                if all(task.status in _TERMINAL_NODE_VALUES for task in tasks):
                    final_status = (
                        UpgradeRolloutStatus.CANCELLED.value
                        if rollout.status == UpgradeRolloutStatus.CANCELLING.value
                        else (
                            UpgradeRolloutStatus.PARTIAL_FAILED.value
                            if any(
                                task.status
                                in {UpgradeNodeStatus.FAILED.value, UpgradeNodeStatus.ROLLED_BACK.value}
                                for task in tasks
                            )
                            else UpgradeRolloutStatus.COMPLETED.value
                        )
                    )
                    self.repo.update_upgrade_rollout(
                        rollout.rollout_id,
                        status=final_status,
                        updated_at=now,
                        finished_at=now,
                    )
                reconciled.append(rollout.rollout_id)
                if self._auto_start_workers:
                    self._ensure_worker(rollout.rollout_id)
        return reconciled

    def _reconcile_task_after_restart(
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
        try:
            status = self.transport.get_self_upgrade_status(node)
        except NodeTransportError:
            status = {}
        same = str(status.get("upgrade_id") or "") == task.upgrade_id
        state = str(status.get("status") or "idle").strip().lower()
        if task.status == UpgradeNodeStatus.DOWNLOADING.value:
            if not same:
                return replace(
                    task,
                    status=UpgradeNodeStatus.FAILED.value,
                    phase_message="control_restarted_during_download",
                    updated_at=now,
                    finished_at=now,
                )
            if state in {"downloading", "installing"}:
                return replace(
                    task,
                    status=UpgradeNodeStatus.INSTALLING.value if state == "installing" else task.status,
                    phase_message=state,
                    updated_at=now,
                )
        try:
            health = self.transport.health(node)
            if (
                bool(health.get("ok") is True or health.get("status") in {"ok", "healthy"})
                and str(health.get("agent_version") or health.get("version") or "") == rollout.target_version
            ):
                return replace(
                    task,
                    status=UpgradeNodeStatus.SUCCEEDED.value,
                    phase_message="reconciled_after_restart",
                    updated_at=now,
                    finished_at=now,
                )
        except NodeTransportError:
            pass
        if same and state == "rolled_back":
            return replace(
                task,
                status=UpgradeNodeStatus.ROLLED_BACK.value,
                phase_message=str(status.get("error_code") or "rolled_back"),
                rolled_back=True,
                output_tail=_sanitize_tail(status.get("output_tail")),
                updated_at=now,
                finished_at=now,
            )
        if same and state == "failed":
            return replace(
                task,
                status=UpgradeNodeStatus.FAILED.value,
                phase_message=str(status.get("error_code") or "failed"),
                output_tail=_sanitize_tail(status.get("output_tail")),
                updated_at=now,
                finished_at=now,
            )
        if same and state in {"downloading", "installing"}:
            return replace(
                task,
                status=UpgradeNodeStatus.INSTALLING.value if state == "installing" else task.status,
                phase_message=state,
                updated_at=now,
            )
        return replace(
            task,
            status=UpgradeNodeStatus.FAILED.value,
            phase_message="control_restarted_during_install",
            updated_at=now,
            finished_at=now,
        )

    def _ensure_worker(self, rollout_id: str) -> None:
        with self._locks_guard:
            existing = self._workers.get(rollout_id)
            if existing is not None and existing.is_alive():
                return
            wake = self._wake_events.setdefault(rollout_id, threading.Event())
            wake.clear()
            worker = threading.Thread(
                target=self._worker_loop,
                args=(rollout_id,),
                name=f"inferbench-upgrade-{rollout_id}",
                daemon=True,
            )
            self._workers[rollout_id] = worker
            worker.start()

    def _wake(self, rollout_id: str) -> None:
        with self._locks_guard:
            event = self._wake_events.get(rollout_id)
            if event is not None:
                event.set()

    def _worker_loop(self, rollout_id: str) -> None:
        event = self._wake_events.setdefault(rollout_id, threading.Event())
        while not self._stop_event.is_set():
            try:
                detail = self.advance_rollout(rollout_id)
                if detail is None:
                    break
                if detail.get("status") in {
                    UpgradeRolloutStatus.COMPLETED.value,
                    UpgradeRolloutStatus.PARTIAL_FAILED.value,
                    UpgradeRolloutStatus.CANCELLED.value,
                }:
                    break
            except Exception:  # pragma: no cover - keep a rollout observable after transient failures
                logger.exception("Upgrade worker failed for rollout %s", rollout_id)
            event.wait(self._poll_interval_sec)
            event.clear()
            self._sleep(0.001)
        with self._locks_guard:
            if self._workers.get(rollout_id) is threading.current_thread():
                self._workers.pop(rollout_id, None)

    def shutdown(self) -> None:
        self._stop_event.set()
        with self._locks_guard:
            events = list(self._wake_events.values())
        for event in events:
            event.set()


__all__ = ["AgentUpgradeError", "AgentUpgradeService"]
