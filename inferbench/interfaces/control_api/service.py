"""ControlPlaneService: thread-safe facade over Fleet, Planning, AutonomousRun, Export & EventBus."""

from __future__ import annotations

import hmac
import logging
import os
import queue
import re
import threading
import time
import urllib.parse
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from typing import Any, Mapping

from inferbench import PROTOCOL_VERSION, __version__
from inferbench.adapters.analysis.comparability_guard import compute_hardware_class_fingerprint, extract_node_identity
from inferbench.adapters.analysis.multi_arm_comparator import MultiArmComparator
from inferbench.adapters.collectors.arm_preflight import ArmPreflight
from inferbench.adapters.engines.sglang_rules import SGLangValidationRule
from inferbench.adapters.engines.vllm_rules import VLLMValidationRule
from inferbench.adapters.ledger.publication_bridge import publish_study_adoption, publish_study_rollback
from inferbench.adapters.loadgen import LoadGenRouter, build_default_loadgen_router
from inferbench.adapters.loadgen.dp_routing_probe import HttpRoutingProbe
from inferbench.adapters.loadgen.profiles import BUILTIN_PROFILES, DEPRECATED_PROFILE_ALIASES
from inferbench.adapters.runner.subprocess_runner import SubprocessCommandRunner
from inferbench.adapters.storage.artifact_store import LocalArtifactStore
from inferbench.adapters.storage.mirror_stage_repo import SqliteMirrorStageRepo
from inferbench.adapters.storage.offline_snapshot_store import SqliteOfflineSnapshotStore
from inferbench.adapters.storage.service_sqlite_repo import SqliteServiceRepo
from inferbench.adapters.storage.sqlite_repo import OptimisticLockError, SqliteExperimentRepo
from inferbench.adapters.storage.study_revision_store import SqliteStudyRevisionStore
from inferbench.adapters.storage.study_sqlite_repo import StudySqliteRepo
from inferbench.adapters.storage.warehouse_revision import seal_study_revision
from inferbench.adapters.transport.engine_cache_cleaner import HttpEngineCacheCleaner
from inferbench.adapters.transport.http_node_client import HttpNodeClient
from inferbench.adapters.transport.ssh_deployer import (
    SshAgentDeployer,
    SshDeployRequest,
    resolve_agent_package,
)
from inferbench.application.agent_upgrade import AgentUpgradeService
from inferbench.application.cache_cleanup import CacheCleanupService
from inferbench.application.fleet import FleetService
from inferbench.application.inference_service_registry import InferenceServiceRegistry
from inferbench.application.orchestrator import AutonomousRunUseCase, RunReservation
from inferbench.application.planning import PlanExperimentUseCase
from inferbench.application.platform_upgrade import PlatformUpgradeService
from inferbench.application.service_leases import (
    acquire_agent_leases_ordered,
    build_plan_lease_scopes,
    release_agent_leases_reverse,
)
from inferbench.application.study_execution import ExperimentStudyRunner
from inferbench.application.study_gate_watcher import StudyGateWatcher
from inferbench.application.study_orchestrator import StudyOrchestrator
from inferbench.application.study_publication import StudyPublicationService
from inferbench.application.study_scheduler import StudyScheduler
from inferbench.application.study_service import StudyService
from inferbench.application.study_validator import StudyValidator
from inferbench.application.topology_service import TopologyService
from inferbench.application.wave_promoter import WavePromoter
from inferbench.domain.engine_scope import resolve_service_engine_usage
from inferbench.domain.inference_service import AUTHORITATIVE_DEVICE_SOURCES, IsolationPolicy, TargetKind
from inferbench.domain.models import (
    ActorKind,
    Arch,
    AuditEvent,
    Experiment,
    ExperimentStatus,
    LoadGenEngine,
    LoadMode,
    NodeCapabilities,
    StageSpec,
    Vendor,
)
from inferbench.domain.protocol import generate_id
from inferbench.domain.retention_policy import StorageRetentionPolicy
from inferbench.domain.study import StudyStatus
from inferbench.interfaces.composition import (
    build_export_mirror_use_case,
    build_fleet_observability_service,
    build_import_mirror_use_case,
    build_storage_garbage_collector,
    build_telemetry_store,
)
from inferbench.interfaces.control_api.auth import Principal, SseTicketStore, TokenAuthenticator
from inferbench.interfaces.control_api.enrollment import EnrollmentCodeStore, NodeTokenStore
from inferbench.interfaces.control_api.events import EventHub
from inferbench.interfaces.control_api.reconciler import (
    find_persisted_job_by_idempotency,
    prune_non_running_cache,
    release_agent_leases_async,
)
from inferbench.ports.export import (
    MirrorArchiveTooLargeError,
    MirrorExportScope,
    MirrorStageGoneError,
    MirrorValidationError,
)
from inferbench.ports.transport import NodeTransportPort

logger = logging.getLogger(__name__)


def _downsample_records(rows: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    cap = max(1, int(limit))
    if len(rows) <= cap:
        return rows
    if cap == 1:
        return [rows[-1]]
    step = (len(rows) - 1) / (cap - 1)
    return [rows[int(round(i * step))] for i in range(cap)]


class ControlPlaneService:
    """In-process & HTTP-backed facade for the control plane."""

    def __init__(
        self,
        *,
        state_dir: Path,
        cluster_token: str = "",
        user_tokens: Mapping[str, str] | None = None,
        users_file: Path | str | None = None,
        admin_name: str = "admin",
        transport: NodeTransportPort | None = None,
        loadgen_router: LoadGenRouter | None = None,
        ssh_deployer: SshAgentDeployer | None = None,
        cache_cleaner: Any = None,
        agent_verify_timeout_sec: float = 12.0,
        agent_verify_interval_sec: float = 1.0,
        max_cached_jobs: int = 200,
        max_cached_exports: int = 200,
        auto_start_fleet_observer: bool = False,
        telemetry_sync_interval_sec: float = 15.0,
        telemetry_maintenance_interval_sec: float = 300.0,
        study_runner: Any | None = None,
        study_lease_acquirer: Any | None = None,
        study_is_node_busy: Any | None = None,
        study_gate_token_ttl_sec: int = 900,
        study_gate_stable_match_count: int = 2,
        study_gate_resolver: Any | None = None,
        study_gate_probe: Any | None = None,
        study_gate_interval_sec: float = 10.0,
        study_gate_timeout_sec: float = 14400.0,
        study_gate_backoff_max_sec: float = 300.0,
        auto_start_study_gate_watcher: bool = False,
        upgrade_poll_interval_sec: float = 1.0,
        auto_start_upgrade_workers: bool = True,
        runtime_mode: str = "online",
        storage_retention_policy: StorageRetentionPolicy | None = None,
    ) -> None:
        self.runtime_mode = "offline" if str(runtime_mode or "").strip().lower() == "offline" else "online"
        if self.runtime_mode == "offline":
            auto_start_fleet_observer = False
            auto_start_study_gate_watcher = False
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.state_dir / "inferbench.db"
        self.telemetry_db_path = self.state_dir / "telemetry.db"
        self.artifacts_dir = self.state_dir / "artifacts"
        self.exports_dir = self.state_dir / "exports"
        self.exports_dir.mkdir(parents=True, exist_ok=True)
        self._tombstones_path = self.state_dir / "deleted_nodes.json"
        self.cluster_token = cluster_token
        self.user_tokens = dict(user_tokens or {})
        self.authenticator = TokenAuthenticator(
            cluster_token=cluster_token,
            user_tokens=self.user_tokens,
            users_file=users_file,
            admin_name=admin_name,
        )
        self.sse_tickets = SseTicketStore()
        self.enrollment_store = EnrollmentCodeStore(self.state_dir / "enrollment_codes.json")
        self.node_token_store = NodeTokenStore(self.state_dir / "node_tokens.json")
        self.auto_start_fleet_observer = bool(auto_start_fleet_observer)

        self.repo = SqliteExperimentRepo(self.db_path)
        self.telemetry_store = build_telemetry_store(self.telemetry_db_path)
        self.artifacts = LocalArtifactStore(self.artifacts_dir)
        self.transport = transport or HttpNodeClient(
            cluster_token=cluster_token,
            token_resolver=self.node_token_store.get_token,
        )
        set_resolver = getattr(self.transport, "set_token_resolver", None)
        if transport is not None and callable(set_resolver):
            set_resolver(self.node_token_store.get_token)
        self.cache_cleaner = cache_cleaner or HttpEngineCacheCleaner()
        self.router = loadgen_router or build_default_loadgen_router(SubprocessCommandRunner())
        self.ssh_deployer = ssh_deployer or SshAgentDeployer(self._default_agent_package_dirs())
        self._agent_verify_timeout_sec = max(0.0, float(agent_verify_timeout_sec))
        self._agent_verify_interval_sec = max(0.05, float(agent_verify_interval_sec))

        self.fleet = FleetService(self.repo)
        self.topology = TopologyService(self.repo)
        self.service_repo = SqliteServiceRepo(self.db_path)
        self.service_registry = InferenceServiceRegistry(
            self.service_repo,
            self.repo,
            self.topology,
        )
        self.planner = PlanExperimentUseCase(
            self.repo,
            service_repo=self.service_repo,
            control_engine_checker=self._check_control_engine,
            known_profiles=frozenset(BUILTIN_PROFILES) | frozenset(DEPRECATED_PROFILE_ALIASES),
            deprecated_profile_aliases=DEPRECATED_PROFILE_ALIASES,
        )
        self.mirror_repo = SqliteMirrorStageRepo(self.db_path, write_lock=self.repo.write_lock)
        self.mirror_store = SqliteOfflineSnapshotStore(
            catalog_db_path=self.db_path,
            state_dir=self.state_dir,
        )
        self.storage_retention_policy = storage_retention_policy or StorageRetentionPolicy.from_env(os.environ)
        self.mirror_exporter = build_export_mirror_use_case(
            self.repo,
            artifact_root=self.artifacts_dir,
            telemetry_db_path=self.telemetry_db_path,
            service_repo=self.service_repo,
            preflight_keep_per_node=self.storage_retention_policy.export_preflight_keep_per_node,
        )
        self.mirror_importer = build_import_mirror_use_case(
            self.repo,
            self.mirror_repo,
            self.mirror_store,
            artifact_root=self.artifacts_dir,
            telemetry_db_path=self.telemetry_db_path,
        )
        self.exporter = self.mirror_exporter
        self.importer = self.mirror_importer

        self._lock = threading.RLock()
        self._event_hub = EventHub(maxlen=500)
        self._max_cached_jobs = max(1, int(max_cached_jobs))
        self._max_cached_exports = max(1, int(max_cached_exports))
        self._jobs: dict[str, dict[str, Any]] = {}
        self._exports: dict[str, dict[str, Any]] = {}
        self._active_export_scopes: dict[str, dict[str, Any]] = {}
        self._deploys: dict[str, dict[str, Any]] = {}
        self._deploy_cancels: dict[str, threading.Event] = {}
        self._job_terminal_listeners: list[Callable[[str, dict[str, Any]], Any]] = []
        self._job_terminal_queue: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()
        self._job_terminal_thread = threading.Thread(
            target=self._run_job_terminal_dispatcher, daemon=True, name="ctrl-job-terminal"
        )
        self._job_terminal_thread.start()

        self.storage_gc = build_storage_garbage_collector(
            state_dir=self.state_dir,
            db_path=self.db_path,
            write_lock=self.repo.write_lock,
            policy=self.storage_retention_policy,
            cleanup_staging_fn=lambda now_iso, part_age: self.mirror_repo.cleanup_staging_dir(
                self.artifacts_dir / ".staging",
                now_iso=now_iso,
                part_max_age_sec=part_age,
            ),
            active_export_scopes_fn=self._list_active_export_scopes,
            on_export_expired=self._sync_expired_export_cache,
            list_offline_snapshots_fn=self.mirror_store.list_snapshots,
            delete_offline_snapshot_fn=self.mirror_store.delete_snapshot,
        )

        self.fleet_observer = build_fleet_observability_service(
            node_repo=self.repo,
            lease_repo=self.repo,
            telemetry_repo=self.telemetry_store,
            event_repo=self.telemetry_store,
            lifecycle_transport=self.transport,
            telemetry_transport=self.transport,
            sync_interval_sec=telemetry_sync_interval_sec,
            maintenance_interval_sec=telemetry_maintenance_interval_sec,
            event_callback=self._publish_event,
            storage_maintenance_fn=lambda: self.run_storage_gc(emit_event=True),
        )

        self.cache_cleanup = CacheCleanupService(
            node_repo=self.repo,
            lease_repo=self.repo,
            service_repo=self.service_repo,
            transport=self.transport,
            cleaner=self.cache_cleaner,
        )

        self.orchestrator = AutonomousRunUseCase(
            repo=self.repo,
            artifacts=self.artifacts,
            transport=self.transport,
            loadgen_router=self.router,
            telemetry_store=self.telemetry_store,
            service_repo=self.service_repo,
            cache_cleaner=self.cache_cleaner,
            event_callback=self._publish_event,
        )
        self.study_repo = StudySqliteRepo(self.repo)
        self.study_comparator = MultiArmComparator()
        self.study_validator = StudyValidator(
            {"sglang": SGLangValidationRule(), "vllm": VLLMValidationRule()}
        )
        self.study_runner = study_runner if study_runner is not None else ExperimentStudyRunner(
            self.study_repo, plan=self.plan_experiment, confirm=self.confirm_experiment_async, get_job=self.get_job,
            list_jobs=lambda: self.repo.list_jobs(),
            arm_metadata=self._study_arm_environment_metadata,
            verdict_evaluator=self._evaluate_study_arm_verdict,
            get_experiment=self.get_experiment,
            abort_experiment=self.abort_experiment,
            on_arm_run_terminal=lambda sid, _aid: self.study_scheduler.advance_study(sid, trigger="arm_run_finished"),
            event_callback=lambda event, data: self._publish_event({"event_type": event, **data}),
        )
        if hasattr(self.study_runner, "notify_job_terminal"):
            self.register_job_terminal_listener(self.study_runner.notify_job_terminal)
        effective_busy = study_is_node_busy or self._is_study_node_busy
        effective_target_resolver = study_gate_resolver or self._resolve_study_gate_target
        self.study_orchestrator = StudyOrchestrator(
            self.study_repo,
            preflight=ArmPreflight(
                routing_probe=HttpRoutingProbe(),
                cache_cleanup_service=self.cache_cleanup,
                service_idle_checker=self._check_study_node_idle,
                service_topology_lookup=self._lookup_study_service_topology,
            ),
            comparator=self.study_comparator,
            runner=self.study_runner,
            lease_releaser=self._release_study_leases,
            lease_acquirer=study_lease_acquirer,
            is_node_busy=effective_busy,
            target_resolver=effective_target_resolver,
            gate_token_ttl_sec=study_gate_token_ttl_sec,
            stable_match_count=study_gate_stable_match_count,
            event_callback=lambda event, data: self._publish_event({"event_type": event, **data}),
        )
        self.wave_promoter = WavePromoter(self.study_repo, comparator=self.study_comparator,
                                          lease_releaser=self._release_study_leases,
                                          event_callback=lambda event, data: self._publish_event({"event_type": event, **data}))
        self.study_service = StudyService(self.study_repo, comparator=self.study_comparator,
                                          validator=self.study_validator, orchestrator=self.study_orchestrator,
                                          promoter=self.wave_promoter, run_repo=self.repo,
                                          service_registry=self.service_registry)
        self.study_scheduler = StudyScheduler(
            self.study_repo,
            orchestrator=self.study_orchestrator,
            runner=self.study_runner,
            study_service=self.study_service,
            wave_promoter=self.wave_promoter,
            service_registry=self.service_registry,
            is_node_busy=effective_busy,
            target_resolver=effective_target_resolver,
            list_jobs=lambda: self.repo.list_jobs(),
            event_callback=lambda event, data: self._publish_event({"event_type": event, **data}),
        )
        self.study_publication = StudyPublicationService(
            self.study_repo, self.study_comparator, sealer=seal_study_revision,
            revision_store=SqliteStudyRevisionStore(self.db_path),
            publisher=partial(publish_study_adoption, receipt_db_path=self.state_dir / "study_publication_receipts.sqlite3"),
            rollback_publisher=partial(publish_study_rollback, receipt_db_path=self.state_dir / "study_publication_receipts.sqlite3"),
            event_callback=lambda event, data: self._publish_event({"event_type": event, **data}),
        )
        self.study_gate_watcher = StudyGateWatcher(
            self.study_repo, self.study_orchestrator,
            resolve_target=effective_target_resolver,
            probe_fingerprint=study_gate_probe or self._probe_study_gate_fingerprint,
            interval_sec=study_gate_interval_sec, timeout_sec=study_gate_timeout_sec,
            stable_match_count=study_gate_stable_match_count, max_backoff_sec=study_gate_backoff_max_sec,
            on_wake=lambda sid, trig: self.study_scheduler.advance_study(sid, trigger=trig),
            event_callback=lambda event, data: self._publish_event({"event_type": event, **data}),
        )
        self.auto_start_study_gate_watcher = bool(auto_start_study_gate_watcher)
        if self.auto_start_study_gate_watcher:
            self.study_gate_watcher.start()
        self.platform_upgrade = PlatformUpgradeService(
            state_dir=self.state_dir,
            cluster_token=cluster_token,
            upgrade_readiness_fn=self.upgrade_readiness,
            trigger_agent_ota_fn=lambda payload, actor_name, idemp_key: self.create_upgrade_rollout(
                payload,
                actor_name=actor_name,
                idempotency_key=idemp_key,
                allow_during_platform_upgrade=True,
            ),
            get_rollout_fn=self.get_upgrade_rollout,
            agent_packages_fn=lambda: self.ssh_deployer.list_packages(),
            event_callback=self._publish_event,
        )
        self.upgrade_service = AgentUpgradeService(
            self.repo,
            self.transport,
            package_catalog_fn=lambda: self.ssh_deployer.list_packages(),
            node_busy_fn=self._node_is_busy_for_upgrade,
            platform_upgrade_active_fn=self.platform_upgrade.is_active,
            event_callback=self._publish_event,
            auto_start_workers=auto_start_upgrade_workers,
            poll_interval_sec=upgrade_poll_interval_sec,
        )

    def list_installer_packages(self) -> dict[str, Any]:
        return self.platform_upgrade.list_installer_packages()

    def _record_platform_upgrade_audit(
        self,
        *,
        action: str,
        target_id: str,
        actor_name: str,
        detail: Mapping[str, Any],
    ) -> None:
        try:
            self.repo.append_audit_event(
                AuditEvent(
                    event_id=generate_id("ev"),
                    ts=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    actor=ActorKind.HUMAN,
                    action=action,
                    target_type="platform_upgrade",
                    target_id=target_id,
                    detail={"actor_name": str(actor_name or "human"), **dict(detail)},
                )
            )
        except Exception:
            pass

    def delete_installer_package(self, filename: str, *, actor_name: str = "human") -> dict[str, Any]:
        res = self.platform_upgrade.delete_installer_package(filename, actor_name=actor_name)
        self._record_platform_upgrade_audit(
            action="installer_package_deleted",
            target_id=str(res.get("filename") or filename),
            actor_name=actor_name,
            detail={"freed_bytes": res.get("freed_bytes", 0)},
        )
        return res

    async def save_installer_package_stream(
        self,
        filename: str,
        chunk_iter: Any,
        *,
        actor_name: str = "human",
        content_length: int | None = None,
        is_disconnected_fn: Any | None = None,
    ) -> dict[str, Any]:
        res = await self.platform_upgrade.save_installer_package_stream(
            filename,
            chunk_iter,
            actor_name=actor_name,
            content_length=content_length,
            is_disconnected_fn=is_disconnected_fn,
        )
        self._record_platform_upgrade_audit(
            action="installer_package_uploaded",
            target_id=str(res.get("filename") or filename),
            actor_name=actor_name,
            detail={
                "inferbench_version": res.get("inferbench_version"),
                "arch": res.get("arch"),
                "size_bytes": res.get("size_bytes", 0),
                "sha256": res.get("sha256", ""),
            },
        )
        return res

    def start_platform_upgrade(
        self,
        payload: Mapping[str, Any],
        *,
        actor_name: str = "human",
    ) -> dict[str, Any]:
        res = self.platform_upgrade.start_platform_upgrade(payload, actor_name=actor_name)
        self._record_platform_upgrade_audit(
            action="platform_upgrade_started",
            target_id=str(res.get("upgrade_id") or ""),
            actor_name=actor_name,
            detail={
                "package_filename": res.get("package_filename"),
                "from_version": res.get("from_version"),
                "target_version": res.get("target_version"),
                "auto_upgrade_agents": bool(res.get("auto_upgrade_agents")),
                "allow_downgrade": bool(res.get("allow_downgrade")),
            },
        )
        return res

    def finalize_platform_upgrade(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self.platform_upgrade.finalize_platform_upgrade(payload)

    def get_platform_upgrade_status(self) -> dict[str, Any]:
        return self.platform_upgrade.get_platform_upgrade_status()

    def reconcile_platform_upgrade_on_startup(self) -> dict[str, Any] | None:
        return self.platform_upgrade.reconcile_on_startup()

    def _node_is_busy_for_upgrade(self, node_id: str) -> bool:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.repo.purge_expired_leases(now_iso)
        self.service_repo.purge_expired_lease_scopes(now_iso)
        if self.repo.get_lease(node_id) is not None:
            return True
        return bool(self.service_repo.list_lease_scopes_for_node(node_id, now_iso=now_iso))

    def upgrade_plan(
        self,
        *,
        target_version: str | None = None,
        allow_downgrade: bool = False,
    ) -> dict[str, Any]:
        return self.upgrade_service.plan(
            target_version=target_version,
            allow_downgrade=allow_downgrade,
        )

    def create_upgrade_rollout(
        self,
        payload: Mapping[str, Any],
        *,
        actor_name: str = "",
        idempotency_key: str = "",
        allow_during_platform_upgrade: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        return self.upgrade_service.create_rollout(
            payload,
            actor_name=actor_name,
            idempotency_key=idempotency_key,
            allow_during_platform_upgrade=allow_during_platform_upgrade,
        )

    def list_upgrade_rollouts(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        return self.upgrade_service.list_rollouts(limit=limit, offset=offset)

    def get_upgrade_rollout(self, rollout_id: str) -> dict[str, Any]:
        return self.upgrade_service.get_rollout(rollout_id)

    def upgrade_rollout_action(
        self,
        rollout_id: str,
        action: str,
        *,
        actor_name: str = "",
    ) -> dict[str, Any]:
        return self.upgrade_service.action(rollout_id, action, actor_name=actor_name)

    def reconcile_orphaned_upgrade_rollouts(self) -> list[str]:
        return self.upgrade_service.reconcile_orphaned_upgrade_rollouts()

    def _resolve_study_gate_target(self, bundle: Any, arm: Any) -> tuple[str, str] | None:
        service_id = str(getattr(arm, "service_id", "") or "")
        if not service_id:
            return None
        try:
            service = self.service_registry.get_service(service_id)
        except KeyError:
            return None
        nodes = list(service.get("member_node_ids") or [])
        urls = list(service.get("effective_entry_urls") or service.get("entry_urls") or [])
        if not nodes or not urls:
            return None
        return str(nodes[0]), str(urls[0])

    def register_job_terminal_listener(self, cb: Callable[[str, dict[str, Any]], Any]) -> None:
        with self._lock:
            self._job_terminal_listeners.append(cb)

    def _run_job_terminal_dispatcher(self) -> None:
        while True:
            item = self._job_terminal_queue.get()
            if item is None:
                return
            job_id, snapshot = item
            with self._lock:
                listeners = list(self._job_terminal_listeners)
            for cb in listeners:
                try:
                    cb(job_id, snapshot)
                except Exception:
                    logger.debug("job terminal listener failed for %s", job_id, exc_info=True)

    def _is_study_node_busy(self, node_id: str) -> bool:
        return self._node_is_busy_for_upgrade(node_id)

    def _lookup_study_service_topology(self, service_id: str) -> dict[str, Any] | None:
        try:
            svc = self.service_registry.get_service(service_id)
        except KeyError:
            return None
        members = list(svc.get("members") or [])
        dev_indices: list[int] = []
        cli_params: dict[str, Any] = {}
        member_engine_scopes: dict[str, dict[str, list[str]]] = {}
        for m in members:
            if isinstance(m, Mapping):
                for d in m.get("physical_device_indices") or ():
                    try:
                        dev_indices.append(int(d))
                    except (TypeError, ValueError):
                        pass
                raw_cli = m.get("cli_params") or m.get("runtime_params")
                if isinstance(raw_cli, Mapping):
                    cli_params.update(raw_cli)
                member_node = str(m.get("node_id") or "").strip()
                if member_node:
                    scope = member_engine_scopes.setdefault(
                        member_node, {"metrics_urls": [], "instance_ids": []}
                    )
                    instance_id = str(m.get("instance_id") or "").strip()
                    if instance_id and instance_id not in scope["instance_ids"]:
                        scope["instance_ids"].append(instance_id)
                    for raw_url in m.get("metrics_urls") or ():
                        url = str(raw_url or "").strip()
                        if url and url not in scope["metrics_urls"]:
                            scope["metrics_urls"].append(url)
        return {
            "service_id": service_id,
            "engine": str(svc.get("engine") or "mock").lower(),
            "model_id": str(svc.get("model_id") or ""),
            "member_node_ids": list(svc.get("member_node_ids") or []),
            "entry_urls": list(svc.get("effective_entry_urls") or svc.get("entry_urls") or []),
            "health_status": str(svc.get("health_status") or svc.get("status") or "healthy"),
            "device_indices": sorted(set(dev_indices)),
            "member_engine_scopes": {
                nid: scope
                for nid, scope in member_engine_scopes.items()
                if scope["metrics_urls"] or scope["instance_ids"]
            },
            "cli_params": cli_params,
        }

    def _study_node_topology_snapshot(self, node_id: str) -> Mapping[str, Any] | None:
        try:
            topo = self.topology.get_node_topology(node_id)
        except Exception:
            logger.debug("Study topology lookup failed for %s", node_id, exc_info=True)
            return None
        snapshot = topo.get("snapshot") if isinstance(topo, Mapping) else None
        return snapshot if isinstance(snapshot, Mapping) else None

    def _check_study_node_idle(
        self, node_id: str, device_indices: Any = (), service_scope: Any = None
    ) -> dict[str, Any]:
        from inferbench.application.service_telemetry import slice_sample_for_devices
        from inferbench.domain.models import TelemetrySample

        node = self.repo.get_node(node_id)
        if node is None:
            return {"idle": False, "stale": True, "reason": "node_missing", "node_id": node_id}
        if str(getattr(node.status, "value", node.status) or "").lower() != "online":
            return {"idle": False, "stale": True, "reason": "node_offline", "node_id": node_id}
        if getattr(node, "draining_rollout_id", ""):
            return {"idle": False, "lease_busy": True, "reason": "node_draining", "node_id": node_id}
        if self._is_study_node_busy(node_id):
            return {"idle": False, "lease_busy": True, "reason": "lease_conflict", "node_id": node_id}

        now_ns = time.time_ns()
        fresh_window_ns = 60 * 1_000_000_000
        latest: Mapping[str, Any] | None = None
        try:
            snap = self.telemetry_store.get_node_snapshot(node_id)
            if isinstance(snap, Mapping):
                snap_ts = int(snap.get("ts_ns") or 0)
                snap_sample = snap.get("sample")
                if snap_ts > 0 and (now_ns - snap_ts) <= fresh_window_ns and isinstance(snap_sample, Mapping) and snap_sample:
                    latest = snap_sample
            if latest is None:
                res = self.telemetry_store.query_node_telemetry(
                    node_id,
                    since_ts_ns=max(0, now_ns - fresh_window_ns),
                    until_ts_ns=now_ns,
                    granularity="raw",
                    limit=5,
                )
                raw_samples = res.get("samples") if isinstance(res, Mapping) else None
                if isinstance(raw_samples, list) and raw_samples and isinstance(raw_samples[-1], Mapping):
                    latest = raw_samples[-1]
        except Exception:
            logger.debug("Study idle telemetry lookup failed for %s", node_id, exc_info=True)
            latest = None

        if latest is not None:
            usage = resolve_service_engine_usage(
                latest,
                node={"host_ip": node.host_ip, "hostname": node.hostname},
                scope=service_scope,
                topology_snapshot=(
                    self._study_node_topology_snapshot(node_id) if service_scope else None
                ),
            )
            engine_scope = "service" if usage.scoped else "node"
            if usage.scoped:
                running = int(usage.running_requests or 0)
                queued = int(usage.queue_depth or 0)
            else:
                running = int(latest.get("engine_running_requests") or 0)
                queued = int(latest.get("engine_queue_depth") or 0)
            engine_diag = {
                "engine_scope": engine_scope,
                "engine_fallback_reason": usage.fallback_reason,
                "matched_metrics_urls": list(usage.matched_metrics_urls),
                "matched_instance_ids": list(usage.matched_instance_ids),
                "unmatched_targets": list(usage.unmatched_targets),
            }
            dev_list: list[int] = []
            for raw_dev in device_indices or ():
                try:
                    dev_list.append(int(raw_dev))
                except (TypeError, ValueError):
                    pass
            dev_tuple = tuple(sorted(set(dev_list)))
            hbm_pct = float(latest.get("hbm_peak_pct") or latest.get("hbm_used_pct") or 0.0)
            if dev_tuple and isinstance(latest.get("cards"), list) and latest.get("cards"):
                scoped_hbm: float | None = None
                try:
                    parsed = TelemetrySample.from_dict(
                        latest,
                        defaults={"node_id": node_id, "vendor": node.vendor.value},
                    )
                    scoped_hbm, _scoped_util, _audit = slice_sample_for_devices(
                        parsed,
                        device_indices=dev_tuple,
                    )
                except (TypeError, ValueError):
                    scoped_hbm = None
                if scoped_hbm is None:
                    if running > 0 or queued > 0:
                        return {
                            "idle": False,
                            "stale": False,
                            "lease_busy": False,
                            "source": "telemetry",
                            "node_id": node_id,
                            "device_indices": list(dev_tuple),
                            "engine_running_requests": running,
                            "engine_queue_depth": queued,
                            **engine_diag,
                            "hbm_peak_pct": None,
                            "reason": "engine_busy",
                        }
                    return {
                        "idle": False,
                        "stale": True,
                        "lease_busy": False,
                        "source": "telemetry",
                        "node_id": node_id,
                        "device_indices": list(dev_tuple),
                        "engine_running_requests": running,
                        "engine_queue_depth": queued,
                        **engine_diag,
                        "hbm_peak_pct": None,
                        "reason": "device_telemetry_missing",
                    }
                hbm_pct = float(scoped_hbm)
            idle = running <= 0 and queued <= 0 and hbm_pct < 95.0
            return {
                "idle": idle,
                "stale": False,
                "lease_busy": False,
                "source": "telemetry",
                "node_id": node_id,
                "engine_running_requests": running,
                "engine_queue_depth": queued,
                **engine_diag,
                "hbm_peak_pct": hbm_pct,
                "reason": "" if idle else ("hbm_high" if hbm_pct >= 95.0 else "engine_busy"),
            }
        return {
            "idle": True,
            "stale": False,
            "lease_busy": False,
            "source": "lease_and_node_online",
            "node_id": node_id,
            "engine_running_requests": 0,
            "engine_queue_depth": 0,
            "hbm_peak_pct": 0.0,
        }

    def _study_arm_environment_metadata(self, arm: Any) -> dict[str, Any]:
        service_id = str(getattr(arm, "service_id", "") or "")
        if not service_id:
            return {}
        service = self.service_registry.get_service(service_id)
        node_ids = list(service.get("member_node_ids") or [])
        if not node_ids:
            return {}
        fingerprints: list[str | None] = []
        total_gpus = 0
        for m in service.get("members") or []:
            if isinstance(m, Mapping):
                devs = m.get("physical_device_indices") or ()
                total_gpus += len(devs)
        fallback_gpus = 0
        for node_id in node_ids:
            node = self.repo.get_node(node_id)
            if node is None:
                fingerprints.append(None)
                continue
            fields: dict[str, Any] = {"vendor": node.vendor.value}
            caps = node.capabilities
            count = int((caps.card_count if caps is not None else 0) or node.card_count or 0)
            fallback_gpus += count
            if count > 0:
                fields["card_count"] = count
            if caps is not None and caps.card_model:
                fields["card_model"] = caps.card_model
            if caps is not None and caps.hbm_per_card_gib > 0 and count > 0:
                fields["hbm_gib"] = round(float(caps.hbm_per_card_gib) * count, 6)
            fingerprints.append(compute_hardware_class_fingerprint(fields) if len(fields) >= 3 else None)
        metadata: dict[str, Any] = {"total_allocated_gpus": max(1, total_gpus or fallback_gpus)}
        if fingerprints and fingerprints[0] and len(set(fingerprints)) == 1:
            metadata["hardware_class_fingerprint"] = fingerprints[0]
        if len(node_ids) == 1:
            metadata["node_identity"] = extract_node_identity({"node_id": str(node_ids[0])})
        return metadata

    def _evaluate_study_arm_verdict(self, study: Any, arm: Any, summary: Mapping[str, Any]) -> str:
        bundle = self.study_repo.get_study(study.study_id)
        card = self.study_comparator.evaluate_study(
            bundle, baseline_arm_id=arm.arm_id, run_summaries={arm.arm_id: [dict(summary)]}
        )
        row = next((item for item in card.rows if item.get("arm_id") == arm.arm_id), None)
        if row is None:
            raise ValueError("comparator produced no row for completed Study arm")
        return str(row["verdict"])

    def _probe_study_gate_fingerprint(self, endpoint: str, arm: Any) -> dict[str, Any] | None:
        probe = self.study_orchestrator.preflight.probe_arm_readonly(arm, endpoint=endpoint)
        if not probe.get("reachable"):
            return None
        return probe

    def _release_study_leases(self, study_id: str, runs: Any) -> None:
        failures: list[str] = []
        for run in runs:
            run_id = getattr(run, "run_id", "")
            if not run_id:
                continue
            try:
                self.service_repo.release_lease_scopes(run_id)
            except Exception as exc:
                failures.append(f"scope release {run_id}: {exc}")
            for node in self.repo.list_nodes():
                lease = self.repo.get_lease(node.node_id)
                if lease is not None and lease.run_id == run_id:
                    try:
                        self.repo.release_lease(node.node_id, run_id=run_id)
                    except Exception as exc:
                        failures.append(f"lease release {node.node_id}/{run_id}: {exc}")
        if failures:
            raise RuntimeError("failed to release study leases: " + "; ".join(failures))

    def flush_service_cache(
        self,
        service_id: str,
        payload: dict[str, Any] | None = None,
        *,
        actor: ActorKind = ActorKind.HUMAN,
    ) -> dict[str, Any]:
        from inferbench.domain.cache_cleanup import CacheCleanupPolicy

        body = dict(payload or {})
        policy = CacheCleanupPolicy.from_mapping(body)
        summary = self.cache_cleanup.flush_for_service(
            service_id,
            target_urls=tuple(body.get("target_urls") or ()),
            engine_hint=str(body.get("engine_hint") or ""),
            load_mode=str(body.get("load_mode") or "remote"),
            policy=policy,
            check_lease=True,
        )
        out = summary.to_dict()
        out["service_id"] = service_id
        self._record_flush_audit_and_event(
            target_type="service",
            target_id=service_id,
            actor=actor,
            summary_dict=out,
        )
        return out

    def flush_node_cache(
        self,
        node_id: str,
        payload: dict[str, Any] | None = None,
        *,
        actor: ActorKind = ActorKind.HUMAN,
    ) -> dict[str, Any]:
        from inferbench.domain.cache_cleanup import CacheCleanupPolicy

        body = dict(payload or {})
        policy = CacheCleanupPolicy.from_mapping(body)
        raw_port = body.get("target_port")
        port_val = int(raw_port) if raw_port not in (None, "") else None
        summary = self.cache_cleanup.flush_for_node(
            node_id,
            target_urls=tuple(body.get("target_urls") or ()),
            target_port=port_val,
            engine_hint=str(body.get("engine_hint") or ""),
            load_mode=str(body.get("load_mode") or "remote"),
            policy=policy,
            check_lease=True,
        )
        out = summary.to_dict()
        out["node_id"] = node_id
        self._record_flush_audit_and_event(
            target_type="node",
            target_id=node_id,
            actor=actor,
            summary_dict=out,
        )
        return out

    def _record_flush_audit_and_event(
        self,
        *,
        target_type: str,
        target_id: str,
        actor: ActorKind,
        summary_dict: dict[str, Any],
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        try:
            self.repo.append_audit_event(
                AuditEvent(
                    event_id=generate_id("ev"),
                    ts=now_iso,
                    actor=actor,
                    action="flush_engine_cache",
                    target_type=target_type,
                    target_id=target_id,
                    detail={
                        "status": summary_dict.get("status"),
                        "overall_ok": summary_dict.get("overall_ok"),
                        "endpoint_count": summary_dict.get("endpoint_count"),
                        "load_mode": summary_dict.get("load_mode"),
                    },
                )
            )
        except Exception:
            pass
        ev_type = (
            "cache_cleanup_completed"
            if summary_dict.get("overall_ok")
            else (
                "cache_cleanup_warning"
                if summary_dict.get("on_failure") == "warn_and_continue"
                else "cache_cleanup_failed"
            )
        )
        self._publish_event(
            {
                "type": ev_type,
                "target_type": target_type,
                "target_id": target_id,
                "cache_cleanup": summary_dict,
            }
        )

    def authenticate_token(self, token: str | None) -> Principal | None:
        """Resolve a Control Plane access token without exposing the token value."""

        return self.authenticator.authenticate(token)

    def authenticate_node_token(self, token: str | None) -> str | None:
        """Resolve a per-node ``ibnode_`` token to its bound ``node_id``."""

        return self.node_token_store.authenticate_node_token(token)

    def verify_cluster_token(self, token: str | None) -> bool:
        """Constant-time check for the raw Control<->Agent cluster token."""

        candidate = str(token or "")
        expected = str(self.cluster_token or "")
        if not candidate or not expected:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))

    def create_enrollment_code(
        self,
        payload: dict[str, Any] | None = None,
        *,
        actor: Principal | None = None,
    ) -> dict[str, Any]:
        body = dict(payload or {})
        ttl_hours = int(body.get("ttl_hours", 24))
        max_uses = int(body.get("max_uses", 1))
        note = str(body.get("note") or "")
        created_by = actor.name if actor is not None else "admin"
        meta, plaintext = self.enrollment_store.create_code(
            ttl_hours=ttl_hours,
            max_uses=max_uses,
            note=note,
            created_by=created_by,
        )
        self._publish_event(
            {
                "type": "enrollment_code_created",
                "code_id": meta["code_id"],
                "max_uses": meta["max_uses"],
                "expires_at": meta["expires_at"],
                "actor": created_by,
            }
        )
        return {"code": plaintext, **meta}

    def list_enrollment_codes(self, *, include_inactive: bool = True) -> list[dict[str, Any]]:
        return self.enrollment_store.list_codes(include_inactive=include_inactive)

    def revoke_enrollment_code(
        self,
        code_id: str,
        *,
        actor: Principal | None = None,
    ) -> dict[str, Any]:
        meta = self.enrollment_store.revoke_code(code_id)
        self._publish_event(
            {
                "type": "enrollment_code_revoked",
                "code_id": meta["code_id"],
                "actor": actor.name if actor is not None else "admin",
            }
        )
        return meta

    def verify_enrollment_code(self, code: str | None) -> dict[str, Any] | None:
        return self.enrollment_store.verify_code(code)

    def enroll_node(self, code: str | None, payload: dict[str, Any]) -> dict[str, Any]:
        node_id = str(payload.get("node_id") or "").strip()
        host_ip = str(payload.get("host_ip") or "").strip()
        if not node_id:
            raise ValueError("node_id is required")
        if not host_ip:
            raise ValueError("host_ip is required")
        code_meta = self.enrollment_store.consume_code(code, node_id=node_id)
        reg_payload = dict(payload)
        reg_payload["allow_recreate"] = True
        node_dict = self.register_node(reg_payload)
        agent_token = self.node_token_store.issue_token(node_id, enrolled_via=code_meta["code_id"])
        self._publish_event(
            {
                "type": "node_enrolled",
                "node_id": node_id,
                "code_id": code_meta["code_id"],
            }
        )
        return {
            "node_id": node_id,
            "agent_token": agent_token,
            "node": node_dict,
            "enrollment": code_meta,
        }

    def list_users(self) -> list[dict[str, Any]]:
        return self.authenticator.user_store.list_users()

    def create_user(
        self,
        *,
        name: str,
        note: str = "",
        delivery: str = "inline",
        actor: Principal | None = None,
    ) -> dict[str, Any]:
        user, token = self.authenticator.user_store.create_user(name=name, role="user", note=note)
        self._publish_event({
            "type": "user_created",
            "actor": actor.name if actor else "admin",
            "user_id": user["user_id"],
            "name": user["name"],
            "role": user["role"],
        })
        if delivery == "file":
            tokens_dir = self.state_dir / "issued_tokens"
            tokens_dir.mkdir(parents=True, exist_ok=True)
            out_file = tokens_dir / f"{user['user_id']}.token"
            out_file.write_text(token + "\n", encoding="utf-8")
            try:
                os.chmod(out_file, 0o600)
            except OSError:
                pass
            return {"user": user, "delivery": "file", "token_file": str(out_file)}
        return {"user": user, "delivery": "inline", "token": token}

    def rotate_user_token(self, user_id: str, *, actor: Principal | None = None) -> dict[str, Any]:
        user, token = self.authenticator.user_store.rotate_user_token(user_id)
        self._publish_event({
            "type": "user_token_rotated",
            "actor": actor.name if actor else "admin",
            "user_id": user["user_id"],
            "name": user["name"],
            "role": user["role"],
        })
        return {"user": user, "token": token}

    def disable_user(self, user_id: str, *, actor: Principal | None = None) -> dict[str, Any]:
        user = self.authenticator.user_store.set_user_status(user_id, status="disabled", actor=actor)
        self._publish_event({
            "type": "user_disabled",
            "actor": actor.name if actor else "admin",
            "user_id": user["user_id"],
            "name": user["name"],
            "role": user["role"],
        })
        return {"user": user}

    def enable_user(self, user_id: str, *, actor: Principal | None = None) -> dict[str, Any]:
        user = self.authenticator.user_store.set_user_status(user_id, status="active", actor=actor)
        self._publish_event({
            "type": "user_enabled",
            "actor": actor.name if actor else "admin",
            "user_id": user["user_id"],
            "name": user["name"],
            "role": user["role"],
        })
        return {"user": user}

    def delete_user(self, user_id: str, *, actor: Principal | None = None) -> dict[str, Any]:
        user = self.authenticator.user_store.delete_user(user_id, actor=actor)
        self._publish_event({
            "type": "user_deleted",
            "actor": actor.name if actor else "admin",
            "user_id": user["user_id"],
            "name": user["name"],
            "role": user["role"],
        })
        return {"deleted": True, "user": user}

    def _load_tombstones(self) -> set[str]:
        import json as _json

        try:
            if self._tombstones_path.is_file():
                data = _json.loads(self._tombstones_path.read_text(encoding="utf-8"))
                if isinstance(data, list):
                    return {str(item) for item in data if str(item).strip()}
        except (OSError, ValueError):
            pass
        return set()

    def _save_tombstones(self, items: set[str]) -> None:
        import json as _json

        try:
            tmp = self._tombstones_path.with_suffix(".tmp")
            tmp.write_text(_json.dumps(sorted(items), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, self._tombstones_path)
        except OSError:
            pass

    def issue_sse_ticket(self, principal: Principal | None) -> dict[str, Any]:
        """Exchange an authenticated principal for a short-lived EventSource ticket."""

        if principal is None:
            raise PermissionError("Authentication required to issue an SSE ticket")
        return {**self.sse_tickets.issue(principal), "boot_id": self._event_hub.boot_id()}

    def authenticate_sse_ticket(self, ticket: str | None) -> Principal | None:
        """Resolve a short-lived SSE ticket; personal tokens never enter URLs."""

        return self.sse_tickets.redeem(ticket)

    def shutdown(self) -> None:
        """Stop background observability loops and release pooled mirror DB handles cleanly on exit."""
        self.upgrade_service.shutdown()
        self.study_gate_watcher.stop()
        close_runner = getattr(self.study_runner, "close", None)
        if close_runner is not None:
            close_runner()
        self._job_terminal_queue.put(None)
        if self._job_terminal_thread.is_alive():
            self._job_terminal_thread.join(timeout=2.0)
        self.fleet_observer.stop()
        close_telemetry = getattr(self.telemetry_store, "close", None)
        if callable(close_telemetry):
            close_telemetry()
        self.mirror_store.close()

    def _publish_event(self, payload: dict[str, Any]) -> None:
        def sanitize(value: Any) -> Any:
            if isinstance(value, dict):
                return {k: sanitize(v) for k, v in value.items() if k != "gate_token"}
            if isinstance(value, list):
                return [sanitize(v) for v in value]
            if isinstance(value, tuple):
                return tuple(sanitize(v) for v in value)
            if isinstance(value, str):
                return re.sub(
                    r"(?i)(--token(?:=|\s+))\S+|\bv1\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b",
                    lambda m: (m.group(1) + "<gate_token>") if m.group(1) else "<gate_token>",
                    value,
                )
            return value

        self._event_hub.publish(sanitize(dict(payload)))

    def _check_control_engine(self, engine: LoadGenEngine) -> tuple[bool, str]:
        availability = self.router.availability(engine)
        if availability is None:
            return True, ""
        return bool(availability.available), str(getattr(availability, "detail", ""))

    def recent_events(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._event_hub.recent(limit=limit)

    def events_since(self, after_seq: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        return self._event_hub.since(after_seq=after_seq, limit=limit)

    def events_current_seq(self) -> int:
        return self._event_hub.current_seq()

    def events_boot_id(self) -> str:
        return self._event_hub.boot_id()

    def health(self) -> dict[str, Any]:
        active_batch = self.mirror_store.get_active_snapshot()
        info: dict[str, Any] = {
            "status": "ok",
            "version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "runtime_mode": self.runtime_mode,
            "active_mirror_batch": active_batch,
            "node_count": len(self.repo.list_nodes()),
            "experiment_count": len(self.repo.list_experiments()),
        }
        advertised_url = os.environ.get("INFERBENCH_ADVERTISED_CONTROL_URL", "").strip()
        if advertised_url:
            info["control_url"] = advertised_url
        return info

    def upgrade_readiness(self) -> dict[str, Any]:
        """Read-only safety gate used by the control-plane installer."""

        running_experiments = [
            experiment.experiment_id
            for experiment in self.repo.list_experiments()
            if experiment.status in {ExperimentStatus.CONFIRMED, ExperimentStatus.RUNNING}
        ]
        active_rollouts = [
            rollout.rollout_id
            for rollout in self.repo.list_upgrade_rollouts_by_status(
                ("running", "paused", "cancelling")
            )
        ]
        with self._lock:
            active_deployments = [
                deploy_id
                for deploy_id, rec in self._deploys.items()
                if str(rec.get("status") or "").lower() == "running"
            ]
            mem_exports = list(self._exports.values())
        active_exports: list[str] = []
        for rec in [*self.repo.list_exports(status="running"), *mem_exports]:
            export_id = str(rec.get("export_id") or "")
            if export_id and str(rec.get("status") or "").lower() == "running" and export_id not in active_exports:
                active_exports.append(export_id)
        active_studies = [
            s.study_id
            for s in self.study_repo.list_studies()
            if s.status in {StudyStatus.PREFLIGHT, StudyStatus.RUNNING, StudyStatus.WAITING_GATE, StudyStatus.ANALYZING}
        ]
        incomplete_study_rollbacks = bool(
            getattr(self.study_repo, "has_incomplete_rollback_journal", lambda: False)()
        )
        active_platform_upgrade_id = self.platform_upgrade.active_upgrade_id()
        platform_upgrade_active = bool(active_platform_upgrade_id)
        ready = not any(
            (running_experiments, active_rollouts, active_deployments, active_exports, active_studies)
        ) and not incomplete_study_rollbacks and not platform_upgrade_active
        return {
            "ready": ready,
            "platform_upgrade_active": platform_upgrade_active,
            "active_platform_upgrade_id": active_platform_upgrade_id,
            "running_experiments": running_experiments,
            "active_rollouts": active_rollouts,
            "active_deployments": active_deployments,
            "active_exports": active_exports,
            "active_studies": active_studies,
            "incomplete_study_rollbacks": incomplete_study_rollbacks,
        }

    def register_node(self, payload: dict[str, Any]) -> dict[str, Any]:
        from inferbench.domain.protocol import is_protocol_compatible

        node_id = str(payload.get("node_id") or "").strip()
        host_ip = str(payload.get("host_ip") or "").strip()
        if not node_id:
            raise ValueError("node_id is required")
        if not host_ip:
            raise ValueError("host_ip is required")
        proto = str(payload.get("protocol_version") or PROTOCOL_VERSION).strip()
        if not is_protocol_compatible(PROTOCOL_VERSION, proto):
            raise ValueError(
                f"Incompatible protocol version: control={PROTOCOL_VERSION}, agent={proto}"
            )
        tombstones = self._load_tombstones()
        if node_id in tombstones:
            if payload.get("allow_recreate"):
                tombstones.discard(node_id)
                self._save_tombstones(tombstones)
            else:
                raise ValueError(f"Node {node_id} was removed; stop its agent or explicitly re-add it")
        agent_port = int(payload.get("agent_port", 8810))
        if not (1 <= agent_port <= 65535):
            raise ValueError("agent_port must be between 1 and 65535")
        card_count = int(payload.get("card_count", 8))
        if not (0 <= card_count <= 256):
            raise ValueError("card_count must be between 0 and 256")
        raw_hostname = payload.get("hostname")
        hostname = str(raw_hostname).strip() if raw_hostname is not None else ""
        if not hostname:
            hostname = node_id
        arch = Arch(str(payload.get("arch") or Arch.X86_64.value).strip())
        vendor = Vendor(str(payload.get("vendor") or Vendor.HYGON.value).strip())

        caps_raw = payload.get("capabilities")
        caps: NodeCapabilities | None = None
        if isinstance(caps_raw, dict):
            caps = NodeCapabilities.from_dict(
                caps_raw,
                defaults={
                    "arch": arch.value,
                    "vendor": vendor.value,
                    "card_count": card_count,
                },
            )
        node = self.fleet.register_node(
            node_id=node_id,
            hostname=hostname,
            host_ip=host_ip,
            agent_port=agent_port,
            arch=arch,
            vendor=vendor,
            card_count=card_count,
            capabilities=caps,
            protocol_version=str(payload.get("protocol_version") or PROTOCOL_VERSION),
            agent_version=str(payload.get("agent_version") or __version__),
        )
        self._publish_event({"type": "node_registered", "node_id": node.node_id})
        return node.to_dict()

    def heartbeat_node(self, node_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        peer_ns = payload.get("peer_wall_clock_ns")
        node = self.fleet.record_heartbeat(
            node_id,
            peer_wall_clock_ns=int(peer_ns) if peer_ns is not None else None,
            agent_version=payload.get("agent_version"),
        )
        self.fleet_observer.ingest_heartbeat_telemetry(
            node,
            latest_telemetry=payload.get("latest_telemetry"),
            sampler_status=payload.get("sampler_status"),
        )
        res = node.to_dict()
        topo_fp = payload.get("topology_fingerprint")
        res["topology_sync_needed"] = self.topology.needs_sync(
            node_id, str(topo_fp) if topo_fp is not None else None
        )
        return res

    def ingest_node_topology(
        self, node_id: str, payload: dict[str, Any], *, sync_services: bool = True
    ) -> dict[str, Any]:
        res = self.topology.ingest_snapshot(node_id, payload)
        if res.get("changed"):
            if sync_services:
                try:
                    res["services_sync"] = self.sync_services_from_topology()
                except Exception as exc:
                    res["services_sync"] = {"error": str(exc)}
            self._publish_event(
                {
                    "type": "topology_changed",
                    "node_id": node_id,
                    "revision_no": res.get("revision_no"),
                    "change_count": len(res.get("changes") or ()),
                }
            )
        return res

    def get_node_topology(self, node_id: str) -> dict[str, Any]:
        return self.topology.get_node_topology(node_id)

    def refresh_node_topology(self, node_id: str) -> dict[str, Any]:
        node = self.repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        raw = self.transport.probe_topology(node, refresh=True)
        return self.ingest_node_topology(node_id, raw)

    def get_global_topology(self) -> dict[str, Any]:
        return self.topology.build_global_topology()

    def _annotate_service_health(
        self,
        svc: dict[str, Any],
        topo_by_node: Mapping[str, Mapping[str, Any]],
        nodes_by_id: Mapping[str, Any],
    ) -> dict[str, Any]:
        from inferbench.application.topology_service import _freshness_state

        members = svc.get("members") or ()
        member_node_ids = sorted(
            {
                str(m.get("node_id") or "").strip()
                for m in members
                if isinstance(m, Mapping) and str(m.get("node_id") or "").strip()
            }
        )
        fresh_rank = {"fresh": 0, "aging": 1, "missing": 2, "stale": 3}
        worst_fresh = "fresh"
        has_offline = False
        has_degraded_node = False
        has_aging_node = False
        for nid in member_node_ids:
            node = nodes_by_id.get(nid)
            node_status = node.status.value if node is not None else "offline"
            if str(node_status).lower() != "online":
                has_offline = True
            rec = topo_by_node.get(nid)
            if rec and rec.get("snapshot"):
                nf, _ = _freshness_state(str(rec.get("received_at") or ""), node_status)
            else:
                nf = "missing"
            if fresh_rank.get(nf, 0) > fresh_rank.get(worst_fresh, 0):
                worst_fresh = nf
            if nf in ("stale", "missing"):
                has_degraded_node = True
            elif nf == "aging":
                has_aging_node = True

        svc_status = str(svc.get("status") or "").lower()
        if svc_status in ("stale", "archived") or has_offline or has_degraded_node:
            health = "degraded"
        elif has_aging_node:
            health = "warn"
        else:
            health = "healthy"
        out = dict(svc)
        out["freshness"] = worst_fresh
        out["health"] = health
        return out

    def list_services(
        self,
        *,
        source: str | None = None,
        target_kind: str | None = None,
        status: str | None = None,
        node_id: str | None = None,
    ) -> list[dict[str, Any]]:
        services = self.service_registry.list_services(
            source=source,
            target_kind=target_kind,
            status=status,
            node_id=node_id,
        )
        topo_by_node = {r["node_id"]: r for r in self.repo.list_node_topologies()}
        nodes_by_id = {n.node_id: n for n in self.fleet.list_nodes()}
        return [self._annotate_service_health(svc, topo_by_node, nodes_by_id) for svc in services]

    def get_service(self, service_id: str) -> dict[str, Any]:
        svc = self.service_registry.get_service(service_id)
        topo_by_node = {r["node_id"]: r for r in self.repo.list_node_topologies()}
        nodes_by_id = {n.node_id: n for n in self.fleet.list_nodes()}
        return self._annotate_service_health(svc, topo_by_node, nodes_by_id)

    def create_service(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self.service_registry.create_service(payload)
        self._publish_event({"type": "service_created", "service_id": res["service_id"]})
        return res

    def update_service(self, service_id: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        res = self.service_registry.update_service(service_id, payload)
        self._publish_event({"type": "service_updated", "service_id": service_id})
        return res

    def delete_service(self, service_id: str) -> dict[str, Any]:
        res = self.service_registry.delete_service(service_id)
        self._publish_event({"type": "service_deleted", "service_id": service_id, "archived": res["archived"]})
        return res

    def sync_services_from_topology(self) -> dict[str, Any]:
        res = self.service_registry.sync_from_global_topology()
        if (
            res.get("created")
            or res.get("updated")
            or res.get("marked_stale")
            or res.get("archived")
            or res.get("purged")
        ):
            self._publish_event({"type": "services_synced", **res})
        return res

    def rediscover_service(self, service_id: str, *, api_key: str = "") -> dict[str, Any]:
        """Synchronously re-probe member nodes and refresh persisted routing topology fields.

        The optional inference api_key is used only for the manual-URL probe of
        a service without node members. It is never persisted, logged, or
        echoed in response warnings.
        """
        import dataclasses as _dc
        from datetime import datetime, timezone

        svc = self.service_repo.get_service(service_id)
        if svc is None:
            raise KeyError(f"Service not found: {service_id}")
        warnings: list[str] = []
        probed = 0
        for nid in svc.member_node_ids():
            node = self.repo.get_node(nid)
            if node is None:
                warnings.append(f"node {nid} is not registered; kept previous routing metadata")
                continue
            try:
                raw = self.transport.probe_topology(node, refresh=True)
            except Exception as exc:
                code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                if code in (401, 403):
                    warnings.append(
                        f"management endpoint returned HTTP {code} for node {nid}; kept previous routing metadata"
                    )
                else:
                    warnings.append(f"topology probe failed for node {nid}: {type(exc).__name__}")
                continue
            if isinstance(raw, Mapping) and raw.get("error"):
                warnings.append(f"topology probe returned an error for node {nid}; kept previous routing metadata")
                continue
            try:
                self.ingest_node_topology(nid, raw, sync_services=False)
                probed += 1
            except Exception as exc:
                warnings.append(f"topology ingest failed for node {nid}: {type(exc).__name__}")
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        explicit_owner_raw = str((svc.user_overrides or {}).get("dp_routing_owner") or "").strip().lower()
        explicit_wire_raw = str((svc.user_overrides or {}).get("routing_wire_protocol") or "").strip().lower()
        explicit_owner = explicit_owner_raw if explicit_owner_raw in (
            "none", "client_routed", "service_internal", "external_router", "unknown"
        ) else ""
        explicit_wire = explicit_wire_raw if explicit_wire_raw in (
            "none", "json_body", "http_header", "session_header"
        ) else ""
        explicit_effective: int | None = None
        explicit_attn: int | None = None
        for _key, _slot in (("effective_dp_size", "effective"), ("attn_dp_size", "attn")):
            _raw = (svc.user_overrides or {}).get(_key)
            if _raw not in (None, ""):
                try:
                    _value = max(1, int(_raw))
                except (TypeError, ValueError):
                    _value = None
                if _value is not None and _slot == "effective":
                    explicit_effective = _value
                elif _value is not None:
                    explicit_attn = _value
        explicit_detection = str((svc.user_overrides or {}).get("dp_detection_source") or "").strip()
        explicit_discovered = str((svc.user_overrides or {}).get("discovered_at") or "").strip()
        gateway_like = svc.target_kind in (TargetKind.GATEWAY, TargetKind.ROUTER)

        def _locked_routing(owner_value: str, wire_value: str) -> tuple[str, str]:
            if gateway_like and not explicit_owner:
                return "external_router", "session_header"
            owner_out = explicit_owner or str(owner_value or "unknown")
            wire_out = explicit_wire or str(wire_value or "none")
            return owner_out, wire_out

        if probed:
            if svc.source.value == "discovered":
                self.service_registry.sync_from_global_topology()
            else:
                from inferbench.application.topology_service import derive_cluster_routing_metadata

                graph = self.topology.build_global_topology()
                by_id = {str(i.get("instance_id")): i for i in graph.get("instances") or ()}
                member_ids = tuple(m.instance_id for m in svc.members if m.instance_id)
                members = [by_id.get(str(i), {}) for i in member_ids if str(i) in by_id]
                if members:
                    meta = derive_cluster_routing_metadata(members, svc.architecture)
                    locked_owner, locked_wire = _locked_routing(
                        str(meta.get("dp_routing_owner") or svc.dp_routing_owner),
                        str(meta.get("routing_wire_protocol") or svc.routing_wire_protocol),
                    )
                    updated = _dc.replace(
                        svc,
                        dp_routing_owner=locked_owner,
                        effective_dp_size=explicit_effective or int(meta.get("effective_dp_size") or svc.effective_dp_size),
                        attn_dp_size=explicit_attn or int(meta.get("attn_dp_size") or svc.attn_dp_size),
                        routing_wire_protocol=locked_wire,
                        dp_detection_source=explicit_detection or str(meta.get("dp_detection_source") or svc.dp_detection_source),
                        discovered_at=explicit_discovered or meta.get("discovered_at") or now_iso,
                        updated_at=now_iso,
                    )
                    self.service_repo.upsert_service(updated)
                else:
                    warnings.append("no live topology instance matched this service; kept previous routing metadata")
        elif not svc.member_node_ids():
            # Manual endpoint service without node membership: probe its entry URL directly.
            try:
                from inferbench.adapters.loadgen.dp_routing_probe import HttpRoutingProbe

                urls = svc.effective_entry_urls()
                if urls:
                    engine_hint = str(
                        getattr(svc, "engine", "")
                        or (svc.discovered_snapshot or {}).get("engine")
                        or (svc.user_overrides or {}).get("engine")
                        or ""
                    ).strip()
                    if not engine_hint and str(svc.architecture or "").lower() in (
                        "sglang", "vllm", "mindie",
                    ):
                        engine_hint = str(svc.architecture)
                    pr = HttpRoutingProbe().probe(
                        urls[0],
                        timeout_sec=3.0,
                        engine=engine_hint,
                        api_key=str(api_key or ""),
                    )
                    if pr.reachable and not pr.skipped_due_auth and not pr.conflict:
                        owner = pr.dp_routing_owner
                        if owner in ("unknown", "none") and int(pr.effective_dp_size) > 1:
                            owner = svc.dp_routing_owner if svc.dp_routing_owner != "unknown" else "unknown"
                        locked_owner, locked_wire = _locked_routing(
                            owner,
                            str(pr.wire_mode if pr.wire_mode != "none" else svc.routing_wire_protocol),
                        )
                        updated = _dc.replace(
                            svc,
                            dp_routing_owner=locked_owner,
                            effective_dp_size=explicit_effective or int(pr.effective_dp_size),
                            attn_dp_size=explicit_attn or int(pr.attn_dp_size),
                            routing_wire_protocol=locked_wire,
                            dp_detection_source=explicit_detection or pr.detection_source or "server_info",
                            discovered_at=explicit_discovered or now_iso,
                            updated_at=now_iso,
                        )
                        self.service_repo.upsert_service(updated)
                        probed += 1
                    elif pr.skipped_due_auth:
                        warnings.append(
                            f"entry URL probe returned HTTP {pr.status_code}: manual URL services "
                            "store no inference credentials; pass optional api_key in this "
                            "rediscovery request (in memory only) or allow the management probe"
                        )
                    elif pr.conflict:
                        warnings.append(
                            "entry URL probe reported conflicting dp_size/attn_dp_size; "
                            "kept previous routing metadata"
                        )
                    else:
                        warnings.append(
                            "entry URL routing probe unavailable; kept previous routing metadata"
                        )
            except Exception as exc:
                warnings.append(f"entry URL routing probe failed: {type(exc).__name__}")
        try:
            res = self.service_registry.get_service(service_id)
        except KeyError:
            res = {
                **svc.to_dict(),
                "status": "purged",
                "effective_entry_urls": list(svc.effective_entry_urls()),
                "active_leases": [],
            }
            warnings.append("service had no discovered model and was purged during topology sync")
        res["rediscovery"] = {
            "performed": bool(probed),
            "probed_nodes": int(probed),
            "warnings": warnings,
        }
        self._publish_event({"type": "service_rediscovered", "service_id": service_id, "probed_nodes": probed})
        return res

    def list_topology_changes(self, *, node_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        return self.topology.list_changes(node_id=node_id, limit=limit)

    def refresh_all_topologies(self) -> dict[str, Any]:
        from concurrent.futures import ThreadPoolExecutor

        online = [n for n in self.repo.list_nodes() if str(n.status.value).lower() == "online"]
        results: list[dict[str, Any]] = []

        def _probe_one(node: Any) -> dict[str, Any]:
            try:
                raw = self.transport.probe_topology(node, refresh=True)
                ing = self.ingest_node_topology(node.node_id, raw, sync_services=False)
                return {"node_id": node.node_id, "ok": True, "changed": ing["changed"], "revision_no": ing["revision_no"]}
            except Exception as exc:
                return {"node_id": node.node_id, "ok": False, "error": str(exc)}

        if len(online) <= 1:
            results = [_probe_one(n) for n in online]
        else:
            with ThreadPoolExecutor(max_workers=min(8, len(online))) as pool:
                results = list(pool.map(_probe_one, online))
        services_sync: dict[str, Any] | None = None
        if any(r.get("ok") and r.get("changed") for r in results):
            try:
                services_sync = self.sync_services_from_topology()
            except Exception as exc:
                services_sync = {"error": str(exc)}
        graph = self.topology.build_global_topology()
        out: dict[str, Any] = {"refreshed": results, "summary": graph.get("summary", {})}
        if services_sync is not None:
            out["services_sync"] = services_sync
        return out

    def _default_agent_package_dirs(self) -> tuple[Path, ...]:
        candidates: list[Path] = []
        env_dirs = os.environ.get("INFERBENCH_AGENT_PACKAGES_DIR", "").strip()
        if env_dirs:
            for raw in env_dirs.split(os.pathsep):
                part = raw.strip()
                if part:
                    candidates.append(Path(part).expanduser())
        candidates.extend(
            [
                self.state_dir / "kits",
                Path("/opt/inferbench/kits"),
                Path(__file__).resolve().parents[3] / "dist" / "kits",
                Path.cwd() / "dist" / "kits",
            ]
        )
        dirs: list[Path] = []
        seen: set[Path] = set()
        for candidate in candidates:
            try:
                key = candidate.resolve()
            except (OSError, RuntimeError):
                key = candidate
            if key in seen:
                continue
            seen.add(key)
            dirs.append(candidate)
        return tuple(dirs)

    def list_agent_packages(self, *, arch: str | None = None) -> dict[str, Any]:
        return {
            "packages": self.ssh_deployer.list_packages(arch=arch),
            "search_dirs": [str(d) for d in self.ssh_deployer.search_dirs],
        }

    def get_agent_package_by_id(self, package_id: str) -> dict[str, Any] | None:
        clean = str(package_id or "").strip().lower()
        if len(clean) != 16 or any(ch not in "0123456789abcdef" for ch in clean):
            return None
        for pkg in self.ssh_deployer.list_packages():
            if str(pkg.get("package_id") or "").lower() == clean:
                return dict(pkg)
        return None

    def save_agent_package(
        self,
        filename: str,
        data: bytes,
        *,
        actor: ActorKind = ActorKind.HUMAN,
    ) -> dict[str, Any]:
        import re

        raw_name = Path(str(filename or "").replace("\\", "/")).name.strip()
        if not raw_name or raw_name in (".", ".."):
            raise ValueError("filename is required")
        low = raw_name.lower()
        if not (low.endswith(".run") or low.endswith(".tar.gz")):
            raise ValueError("Only .run or .tar.gz agent installer packages are supported")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", raw_name):
            raise ValueError("filename contains unsupported characters")
        if "inferbench" not in low:
            raw_name = f"inferbench-agent-{raw_name}"
        if not data:
            raise ValueError("Uploaded package is empty")
        max_bytes = 512 * 1024 * 1024
        if len(data) > max_bytes:
            raise ValueError(f"Uploaded package exceeds {max_bytes // (1024 * 1024)} MiB limit")

        target_dir = self.ssh_deployer.search_dirs[0] if self.ssh_deployer.search_dirs else (self.state_dir / "kits")
        target_dir.mkdir(parents=True, exist_ok=True)
        dest = (target_dir / raw_name).resolve()
        tmp = dest.with_suffix(dest.suffix + ".part")
        tmp.write_bytes(data)
        os.chmod(tmp, 0o755 if low.endswith(".run") else 0o644)
        os.replace(tmp, dest)
        st = dest.stat()
        pkg_arch = (
            "aarch64"
            if ("aarch64" in low or "arm64" in low)
            else ("x86_64" if ("x86_64" in low or "amd64" in low) else "unknown")
        )
        pkg_kind = "run" if low.endswith(".run") else "tar_gz"
        rec = {
            "filename": dest.name,
            "path": str(dest),
            "arch": pkg_arch,
            "kind": pkg_kind,
            "size_bytes": int(st.st_size),
            "mtime": float(st.st_mtime),
        }
        self._publish_event(
            {
                "type": "agent_package_uploaded",
                "filename": dest.name,
                "size_bytes": int(st.st_size),
                "actor": actor.value,
            }
        )
        return rec

    def resolve_agent_package_download(self, filename: str) -> tuple[Path, str]:
        import hashlib

        clean = Path(str(filename or "").replace("\\", "/")).name.strip()
        if not clean or clean in (".", ".."):
            raise ValueError("filename is required")
        for pkg in self.ssh_deployer.list_packages():
            if pkg.get("filename") == clean:
                path = Path(str(pkg["path"])).resolve()
                if path.is_file():
                    h = hashlib.sha256()
                    with path.open("rb") as fh:
                        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                            h.update(chunk)
                    return path, h.hexdigest()
        raise FileNotFoundError(f"Agent package not found: {clean}")

    def test_node_ssh(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.ssh_deployer.probe_host(
            ssh_host=str(payload.get("ssh_host") or "").strip(),
            ssh_port=int(payload.get("ssh_port", 22)),
            ssh_user=str(payload.get("ssh_user") or "").strip(),
            ssh_password=str(payload.get("ssh_password") or ""),
        )

    def _verify_deployed_agent(self, node_id: str) -> tuple[bool, str]:
        node = self.repo.get_node(node_id)
        if node is None:
            return False, "node not registered"
        deadline = time.monotonic() + self._agent_verify_timeout_sec
        last_err = ""
        while True:
            try:
                health_info = self.transport.health(node)
                agent_ver = str(health_info.get("agent_version") or health_info.get("version") or "") or None
                try:
                    caps = self.transport.capabilities(node)
                    self.fleet.register_node(
                        node_id=node.node_id,
                        hostname=node.hostname,
                        host_ip=node.host_ip,
                        agent_port=node.agent_port,
                        arch=node.arch,
                        vendor=node.vendor,
                        card_count=caps.card_count if caps.card_count > 0 else node.card_count,
                        capabilities=caps,
                        agent_version=agent_ver or node.agent_version,
                    )
                except Exception:
                    pass
                self.fleet.record_heartbeat(node.node_id, agent_version=agent_ver)
                return True, agent_ver or "ok"
            except Exception as exc:
                last_err = str(exc)
                if time.monotonic() >= deadline:
                    return False, last_err
                time.sleep(min(self._agent_verify_interval_sec, max(0.05, deadline - time.monotonic())))

    def start_node_agent_deploy(
        self,
        payload: dict[str, Any],
        *,
        actor: ActorKind = ActorKind.HUMAN,
    ) -> dict[str, Any]:
        node_id = str(payload.get("node_id") or "").strip()
        host_ip = str(payload.get("host_ip") or "").strip()
        ssh_host = str(payload.get("ssh_host") or host_ip).strip()
        ssh_user = str(payload.get("ssh_user") or "").strip()
        ssh_password = str(payload.get("ssh_password") or "")
        if not node_id:
            raise ValueError("node_id is required")
        if not host_ip:
            raise ValueError("host_ip is required")
        if not ssh_host:
            raise ValueError("ssh_host is required")
        if not ssh_user:
            raise ValueError("ssh_user is required")
        agent_port = int(payload.get("agent_port", 8810))
        if not (1 <= agent_port <= 65535):
            raise ValueError("agent_port must be between 1 and 65535")
        ssh_port = int(payload.get("ssh_port", 22))
        if not (1 <= ssh_port <= 65535):
            raise ValueError("ssh_port must be between 1 and 65535")
        card_count = int(payload.get("card_count", 8))
        if not (0 <= card_count <= 256):
            raise ValueError("card_count must be between 0 and 256")
        arch = Arch(str(payload.get("arch") or Arch.X86_64.value).strip())
        vendor = Vendor(str(payload.get("vendor") or Vendor.HYGON.value).strip())
        control_url = str(payload.get("control_url") or "").strip()
        if not control_url:
            raise ValueError("control_url is required to deploy agent")
        package_path = str(payload.get("package_path") or "").strip() or None
        remote_dir = str(payload.get("remote_dir") or "/tmp/inferbench-deploy").strip() or "/tmp/inferbench-deploy"
        auto_install = bool(payload.get("auto_install", True))
        is_root = ssh_user == "root"

        resolved_pkg = resolve_agent_package(
            self.ssh_deployer.search_dirs,
            arch=arch.value,
            explicit_path=package_path,
        )

        deploy_id = generate_id("dep")
        mode = "push_and_install" if (is_root and auto_install) else "push_only"
        rec: dict[str, Any] = {
            "deploy_id": deploy_id,
            "node_id": node_id,
            "host_ip": host_ip,
            "ssh_host": ssh_host,
            "ssh_port": ssh_port,
            "ssh_user": ssh_user,
            "is_root": is_root,
            "mode": mode,
            "status": "running",
            "phase": "locating_package",
            "installed": False,
            "agent_verified": False,
            "package_name": resolved_pkg.name,
            "remote_path": f"{remote_dir.rstrip('/')}/{resolved_pkg.name}",
            "manual_install_command": "",
            "message": "正在启动节点安装包推送任务…",
            "output_tail": "",
            "error": "",
        }
        with self._lock:
            self._deploys[deploy_id] = rec
            self._prune_cache_locked(self._deploys, 100)

        node_payload = {
            "node_id": node_id,
            "hostname": payload.get("hostname"),
            "host_ip": host_ip,
            "agent_port": agent_port,
            "arch": arch.value,
            "vendor": vendor.value,
            "card_count": card_count,
            "capabilities": payload.get("capabilities"),
            "allow_recreate": True,
        }
        deploy_req = SshDeployRequest(
            node_id=node_id,
            host_ip=host_ip,
            ssh_host=ssh_host,
            ssh_port=ssh_port,
            ssh_user=ssh_user,
            ssh_password=ssh_password,
            arch=arch.value,
            vendor=vendor.value,
            agent_port=agent_port,
            control_url=control_url,
            cluster_token=self.cluster_token,
            auto_install=auto_install,
            package_path=str(resolved_pkg),
            remote_dir=remote_dir,
        )
        cancel_event = threading.Event()
        with self._lock:
            self._deploy_cancels[deploy_id] = cancel_event
        self._publish_event(
            {"type": "node_deploy_started", "deploy_id": deploy_id, "node_id": node_id, "mode": mode, "actor": actor.value}
        )

        def _on_phase(phase: str) -> None:
            with self._lock:
                rec["phase"] = phase

        def _worker() -> None:
            try:
                result = self.ssh_deployer.deploy(
                    deploy_req,
                    on_phase=_on_phase,
                    cancel_event=cancel_event,
                )
                agent_verified = False
                final_message = result.message
                if result.status == "installed":
                    # SSH deploy writes the shared cluster_token into agent.env; revoke any
                    # prior per-node token so outbound health/lease calls authenticate cleanly.
                    self.node_token_store.revoke_node(node_id)
                    self.register_node(node_payload)
                    with self._lock:
                        rec["phase"] = "verifying_agent"
                        rec["message"] = "安装包已执行完成，正在验证目标节点 Agent 健康状态…"
                    agent_verified, _detail = self._verify_deployed_agent(node_id)
                    if agent_verified:
                        final_message = f"已通过 root 完成 Agent 安装并验证在线（{host_ip}:{agent_port} 健康检查通过）。"
                    else:
                        final_message = (
                            f"已通过 root 执行安装（{result.remote_path}），但暂未探测到 Agent {agent_port} 端口响应"
                            "（可能仍在启动或受防火墙限制），请稍后刷新节点状态。"
                        )
                with self._lock:
                    rec.update(result.to_dict())
                    rec["agent_verified"] = agent_verified
                    rec["message"] = final_message
                    rec["phase"] = "done" if result.status not in ("failed", "cancelled") else rec["phase"]
                ev_type = "node_deploy_completed" if result.status not in ("failed", "cancelled") else "node_deploy_failed"
                self._publish_event(
                    {
                        "type": ev_type,
                        "deploy_id": deploy_id,
                        "node_id": node_id,
                        "status": result.status,
                        "agent_verified": agent_verified,
                    }
                )
            except Exception as exc:
                safe_err = str(exc)
                for secret in (ssh_password, self.cluster_token):
                    if secret:
                        safe_err = safe_err.replace(secret, "***")
                with self._lock:
                    rec["status"] = "failed"
                    rec["message"] = "推送或安装 Agent 失败。"
                    rec["error"] = safe_err
                self._publish_event(
                    {"type": "node_deploy_failed", "deploy_id": deploy_id, "node_id": node_id, "status": "failed"}
                )
            finally:
                with self._lock:
                    self._deploy_cancels.pop(deploy_id, None)

        threading.Thread(target=_worker, daemon=True, name=f"ctrl-deploy-{deploy_id}").start()
        return dict(rec)

    def get_node_agent_deploy(self, deploy_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._deploys.get(deploy_id)
            if rec is None:
                raise KeyError(f"Deploy job not found: {deploy_id}")
            return dict(rec)

    def cancel_node_agent_deploy(self, deploy_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._deploys.get(deploy_id)
            if rec is None:
                raise KeyError(f"Deploy job not found: {deploy_id}")
            ev = self._deploy_cancels.get(deploy_id)
            if ev is not None:
                ev.set()
            if rec.get("status") == "running":
                rec["status"] = "cancelled"
                rec["message"] = "部署任务已取消。"
                rec["error"] = "cancelled"
            return dict(rec)

    def list_nodes(self) -> list[dict[str, Any]]:
        from inferbench.application.topology_service import _freshness_state

        snaps = {s["node_id"]: s for s in self.telemetry_store.list_node_snapshots()}
        topo_by_node = {r["node_id"]: r for r in self.repo.list_node_topologies()}
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.repo.purge_expired_leases(now_iso)
        self.service_repo.purge_expired_lease_scopes(now_iso)
        out: list[dict[str, Any]] = []
        for n in self.fleet.list_nodes():
            d = n.to_dict()
            lease = self.repo.get_lease(n.node_id)
            scopes = self.service_repo.list_lease_scopes_for_node(n.node_id, now_iso=now_iso)
            d["active_lease_scopes"] = [sc.to_dict() for sc in scopes]
            if lease is not None:
                d["active_lease"] = lease.to_dict()
                d["lease_holder"] = lease.owner_name or lease.holder
                d["lease_expires_at"] = lease.expires_at
                d["lock_state"] = "exclusive"
                d["lock_holder"] = d["lease_holder"]
                active_run_id = lease.run_id
            elif scopes:
                d["active_lease"] = scopes[0].to_dict()
                d["lease_holder"] = ", ".join(
                    sorted({sc.owner_name or sc.holder or "unknown" for sc in scopes})
                )
                d["lease_expires_at"] = max(sc.expires_at for sc in scopes)
                has_excl = any(sc.device_scope is None for sc in scopes)
                d["lock_state"] = "exclusive" if has_excl else "scoped"
                d["lock_holder"] = d["lease_holder"]
                active_run_id = scopes[0].run_id
            else:
                d["active_lease"] = None
                d["lease_holder"] = ""
                d["lease_expires_at"] = ""
                d["lock_state"] = "idle"
                d["lock_holder"] = ""
                active_run_id = ""
            plan_targets = self.repo.list_plan_targets(node_id=n.node_id)
            d["plan_reservations"] = plan_targets
            d["planned_by"] = sorted(
                {str(item.get("owner_name") or "unknown") for item in plan_targets}
            )
            snap = snaps.get(n.node_id)
            if snap:
                d["telemetry_summary"] = self.fleet_observer.build_node_summary(
                    snap,
                    active_run_id=active_run_id,
                )
            else:
                d["telemetry_summary"] = None
            topo_rec = topo_by_node.get(n.node_id)
            if topo_rec and topo_rec.get("snapshot"):
                freshness, age_sec = _freshness_state(str(topo_rec.get("received_at") or ""), n.status.value)
            else:
                freshness, age_sec = "missing", None
            d["freshness"] = freshness
            d["age_sec"] = age_sec
            hbm_peak = None
            if isinstance(d["telemetry_summary"], dict):
                raw_hbm = d["telemetry_summary"].get("hbm_peak_pct")
                if isinstance(raw_hbm, (int, float)) and not isinstance(raw_hbm, bool):
                    hbm_peak = float(raw_hbm)
            if str(n.status.value).lower() != "online":
                d["health"] = "offline"
            elif freshness in ("stale", "missing") or (hbm_peak is not None and hbm_peak >= 92.0):
                d["health"] = "degraded"
            elif freshness == "aging" or (hbm_peak is not None and hbm_peak >= 85.0):
                d["health"] = "warn"
            else:
                d["health"] = "healthy"
            out.append(d)
        return out

    def delete_node(self, node_id: str, *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        node = self.repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        self.repo.purge_expired_leases(now_iso)
        self.service_repo.purge_expired_lease_scopes(now_iso)
        active_lease = self.repo.get_lease(node_id)
        if active_lease is not None:
            owner = active_lease.owner_name or active_lease.holder or "unknown"
            raise ValueError(
                f"Node {node_id} currently holds an active lease for run {active_lease.run_id} "
                f"(owner={owner}, experiment={active_lease.experiment_id or 'unknown'}); "
                "abort or wait before removing."
            )
        active_scopes = self.service_repo.list_lease_scopes_for_node(node_id, now_iso=now_iso)
        if active_scopes:
            sc = active_scopes[0]
            owner = sc.owner_name or sc.holder or "unknown"
            scope_desc = f"devices={list(sc.device_scope)}" if sc.device_scope is not None else "exclusive"
            raise ValueError(
                f"Node {node_id} currently holds an active scoped lease for run {sc.run_id} "
                f"(owner={owner}, experiment={sc.experiment_id or 'unknown'}, scope={scope_desc}); "
                "abort or wait before removing."
            )
        self.fleet.delete_node(node_id)
        self.node_token_store.revoke_node(node_id)
        self.telemetry_store.delete_node_snapshot(node_id)
        tombstones = self._load_tombstones()
        tombstones.add(node_id)
        self._save_tombstones(tombstones)
        self._publish_event({"type": "node_deleted", "node_id": node_id, "actor": actor.value})
        return {"deleted": True, "node_id": node_id}

    def collect_node_preflight(self, node_id: str, *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        import hashlib

        node = self.repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        raw = self.transport.collect_preflight(node)
        safe_node = re.sub(r"[^A-Za-z0-9_.-]+", "_", node.node_id).strip(".") or "node"
        safe_ip = re.sub(r"[^A-Za-z0-9_.-]+", "_", node.host_ip).strip(".") or "host"
        # Every request gets its own immutable artifact; concurrent preflights must
        # never overwrite each other or expose a half-written archive to exporters.
        filename = f"{safe_node}_{safe_ip}_{generate_id('pf')}_raw.tar.gz"
        preflight_dir = self.artifacts_dir / "_preflight"
        preflight_dir.mkdir(parents=True, exist_ok=True)
        out_path = preflight_dir / filename
        tmp_path = preflight_dir / f".{filename}.tmp.{os.getpid()}.{threading.get_ident()}"
        try:
            with open(tmp_path, "wb") as fh:
                fh.write(raw)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, out_path)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        sha = hashlib.sha256(raw).hexdigest()
        self._publish_event(
            {
                "type": "preflight_collected",
                "node_id": node.node_id,
                "filename": filename,
                "size_bytes": len(raw),
                "actor": actor.value,
            }
        )
        return {
            "node_id": node.node_id,
            "filename": filename,
            "path": str(out_path),
            "size_bytes": len(raw),
            "sha256": sha,
        }

    @staticmethod
    def _normalize_probe_origin(url: str) -> str:
        raw = str(url or "").strip().rstrip("/")
        if raw.endswith("/v1"):
            raw = raw[:-3].rstrip("/")
        return raw.lower()

    def probe_node_models(self, node_id: str, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        node = self.repo.get_node(node_id)
        if node is None:
            raise KeyError(f"Node not found: {node_id}")
        res = dict(self.transport.probe_models(node, ports=ports))
        raw_endpoints = res.get("endpoints")
        if not isinstance(raw_endpoints, list):
            return res
        if ports:
            self.telemetry_store.upsert_node_snapshot(node_id, models=raw_endpoints)
            return res

        active_services = [
            svc
            for svc in self.service_registry.list_services(node_id=node_id, status="active")
            if isinstance(svc, Mapping) and (svc.get("models") or ())
        ]
        svc_by_origin: dict[str, Mapping[str, Any]] = {}
        svc_by_port: dict[int, Mapping[str, Any]] = {}
        for svc in active_services:
            for entry_url in svc.get("effective_entry_urls") or ():
                norm = self._normalize_probe_origin(str(entry_url))
                if norm:
                    svc_by_origin.setdefault(norm, svc)
                parsed_entry = urllib.parse.urlsplit(str(entry_url))
                if parsed_entry.port:
                    svc_by_port.setdefault(int(parsed_entry.port), svc)

        filtered: list[dict[str, Any]] = []
        seen_origins: set[str] = set()
        for ep in raw_endpoints:
            if not isinstance(ep, Mapping):
                continue
            ep_models = [str(m).strip() for m in (ep.get("models") or ()) if str(m).strip()]
            if not ep.get("ok") or not ep_models:
                continue
            item = dict(ep)
            item["models"] = ep_models
            base = str(item.get("base_url") or "").strip()
            norm = self._normalize_probe_origin(base)
            matched_svc = svc_by_origin.get(norm) if norm else None
            if matched_svc is None and item.get("port"):
                try:
                    matched_svc = svc_by_port.get(int(item["port"]))
                except (TypeError, ValueError):
                    matched_svc = None
            if matched_svc is not None:
                item.setdefault("service_id", str(matched_svc.get("service_id") or ""))
                item.setdefault("service_name", str(matched_svc.get("display_name") or ""))
                parsed_base = urllib.parse.urlsplit(base)
                if (parsed_base.hostname or "").lower() in ("127.0.0.1", "localhost", "::1", ""):
                    for candidate in matched_svc.get("effective_entry_urls") or ():
                        cand_url = str(candidate).strip().rstrip("/")
                        cand_host = (urllib.parse.urlsplit(cand_url).hostname or "").lower()
                        if cand_url and cand_host not in ("127.0.0.1", "localhost", "::1", ""):
                            item["base_url"] = cand_url
                            norm = self._normalize_probe_origin(cand_url)
                            break
            if norm and norm in seen_origins:
                continue
            if norm:
                seen_origins.add(norm)
            filtered.append(item)

        for svc in active_services:
            svc_models = [str(m).strip() for m in (svc.get("models") or ()) if str(m).strip()]
            if not svc_models:
                continue
            for entry_url in svc.get("effective_entry_urls") or ():
                cand_url = str(entry_url).strip().rstrip("/")
                norm = self._normalize_probe_origin(cand_url)
                if not cand_url or norm in seen_origins:
                    continue
                seen_origins.add(norm)
                parsed_cand = urllib.parse.urlsplit(cand_url)
                supp: dict[str, Any] = {
                    "ok": True,
                    "models": svc_models,
                    "base_url": cand_url,
                    "source": "service_registry",
                    "service_id": str(svc.get("service_id") or ""),
                    "service_name": str(svc.get("display_name") or ""),
                }
                if parsed_cand.port:
                    supp["port"] = int(parsed_cand.port)
                filtered.append(supp)

        discovered_models: list[str] = []
        for ep in filtered:
            for m in ep.get("models") or ():
                if m not in discovered_models:
                    discovered_models.append(m)
        res["endpoints"] = filtered
        res["models"] = discovered_models
        self.telemetry_store.upsert_node_snapshot(node_id, models=filtered)
        return res

    def get_observability_overview(self) -> dict[str, Any]:
        return self.fleet_observer.get_cluster_overview()

    def get_node_observability(self, node_id: str) -> dict[str, Any]:
        return self.fleet_observer.get_node_observability(node_id)

    def get_node_telemetry(
        self,
        node_id: str,
        *,
        window: str = "1h",
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 240,
    ) -> dict[str, Any]:
        return self.fleet_observer.get_node_telemetry(
            node_id,
            window=window,
            since_ts_ns=since_ts_ns,
            until_ts_ns=until_ts_ns,
            granularity=granularity,
            limit=limit,
        )

    def probe_node_processes(self, node_id: str, *, ports: tuple[int, ...] = ()) -> dict[str, Any]:
        return self.fleet_observer.probe_node_processes(node_id, ports=ports)

    def start_node_sampler(
        self,
        node_id: str,
        *,
        interval_sec: float | None = None,
        idle_interval_sec: float | None = None,
        metrics_urls: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        return self.fleet_observer.start_node_sampler(
            node_id,
            interval_sec=interval_sec,
            idle_interval_sec=idle_interval_sec,
            metrics_urls=metrics_urls,
        )

    def stop_node_sampler(self, node_id: str) -> dict[str, Any]:
        return self.fleet_observer.stop_node_sampler(node_id)

    def list_observability_events(
        self,
        *,
        node_id: str | None = None,
        run_id: str | None = None,
        experiment_id: str | None = None,
        severity: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        events = self.telemetry_store.query_observability_events(
            node_id=node_id,
            run_id=run_id,
            experiment_id=experiment_id,
            severity=severity,
            limit=limit,
        )
        return {"events": events, "count": len(events)}

    def _resolve_default_target_urls(
        self,
        *,
        node_id: str,
        load_mode: LoadMode,
        extra_params: dict[str, Any],
    ) -> tuple[str, ...]:
        node = self.repo.get_node(node_id)
        if node is None:
            return ()
        loopback = "127.0.0.1"
        host = loopback if load_mode == LoadMode.LOCAL_AGENT else (node.host_ip or loopback)
        raw_port = extra_params.get("target_port")
        ports: list[int] = []
        if raw_port is not None:
            try:
                p_int = int(raw_port)
                if 1 <= p_int <= 65535:
                    ports = [p_int]
            except (TypeError, ValueError):
                ports = []
        if not ports and node.capabilities is not None and node.capabilities.listening_ports:
            ports = [int(p) for p in node.capabilities.listening_ports if 1 <= int(p) <= 65535]
        if not ports:
            ports = [8000]
        return tuple(f"http://{host}:{p}" for p in ports)

    def plan_experiment(
        self,
        payload: dict[str, Any],
        *,
        actor: ActorKind = ActorKind.HUMAN,
        owner_name: str = "",
        experiment_id: str = "",
    ) -> dict[str, Any]:
        self.fleet.reconcile_stale_nodes()
        raw_stages = payload.get("stages") or []
        stages: list[StageSpec] = []
        for idx, s in enumerate(raw_stages, start=1):
            raw_seq_no = s.get("seq_no")
            raw_urls = s.get("target_urls")
            if raw_urls is None and s.get("target_base_url"):
                raw_urls = [str(s["target_base_url"])]
            extra = dict(s.get("extra_params", s.get("extra_args", {})))
            if s.get("sub_profile") and "sub_profile" not in extra:
                extra["sub_profile"] = str(s["sub_profile"])
            if s.get("target_port") and "target_port" not in extra:
                extra["target_port"] = int(s["target_port"])
            service_id = str(s.get("service_id") or "").strip()
            node_id = str(s.get("node_id") or "").strip()
            if not service_id and not node_id:
                raise ValueError(f"Stage {s.get('stage_name', idx)!r} requires either node_id or service_id")
            isolation_policy = str(s.get("isolation_policy") or "").strip()
            load_mode = LoadMode(str(s.get("load_mode", "remote")))
            resolved_urls = tuple(str(u) for u in (raw_urls or ()) if str(u).strip())
            if not resolved_urls and not service_id:
                resolved_urls = self._resolve_default_target_urls(
                    node_id=node_id,
                    load_mode=load_mode,
                    extra_params=extra,
                )
            stages.append(
                StageSpec(
                    seq_no=int(raw_seq_no) if raw_seq_no is not None else idx,
                    stage_name=str(s["stage_name"]),
                    node_id=node_id,
                    profile=str(s.get("profile", "ab")),
                    load_mode=load_mode,
                    engine=LoadGenEngine(str(s.get("engine", "httpx"))),
                    target_urls=resolved_urls,
                    model=str(s.get("model", "DeepSeek-V4-Flash")),
                    concurrency=int(s.get("concurrency", 4)),
                    num_requests=int(s.get("num_requests", 8)),
                    prompt_tokens=int(s.get("prompt_tokens", 4096)),
                    max_tokens=int(s.get("max_tokens", 256)),
                    extra_params=extra,
                    estimated_duration_sec=int(s.get("estimated_duration_sec", 60)),
                    service_id=service_id,
                    isolation_policy=isolation_policy,
                )
            )
        top_policy = payload.get("execution_policy")
        if not isinstance(top_policy, dict):
            meta = payload.get("metadata")
            top_policy = meta.get("execution_policy") if isinstance(meta, dict) and isinstance(meta.get("execution_policy"), dict) else None
        res = self.planner.execute(
            name=str(payload["name"]),
            stages=stages,
            description=str(payload.get("description", "")),
            actor=actor,
            owner_name=owner_name,
            notes=str(payload.get("notes", "")),
            experiment_id=experiment_id or None,
            execution_policy=top_policy,
        )
        target_nodes = sorted({nid for stage in res.plan.stages for nid in stage.effective_node_ids()})
        self._publish_event(
            {
                "type": "experiment_planned",
                "experiment_id": res.experiment.experiment_id,
                "actor": actor.value,
                "actor_name": res.experiment.owner_name,
                "target_nodes": target_nodes,
            }
        )
        return {
            "experiment": res.experiment.to_dict(),
            "plan": res.plan.to_dict(),
            "warnings": list(res.warnings),
        }

    def _detect_available_engines(self, *, node_id: str, load_mode: LoadMode) -> set[str]:
        available: set[str] = {LoadGenEngine.HTTPX.value}
        if load_mode == LoadMode.LOCAL_AGENT:
            node = self.repo.get_node(node_id)
            if node is not None and node.capabilities is not None:
                available.update(str(e).strip().lower() for e in node.capabilities.external_runners)
            return available
        for eng in (LoadGenEngine.EVALSCOPE, LoadGenEngine.SGLANG_BENCH, LoadGenEngine.VLLM_BENCH):
            ok, _detail = self._check_control_engine(eng)
            if ok:
                available.add(eng.value)
        return available

    def list_atom_catalog(self, *, category: str | None = None) -> dict[str, Any]:
        from inferbench.application.atom_catalog import (
            ATOM_CATALOG,
            ATOM_CATEGORIES,
            ENGINE_CAPABILITY_MATRIX,
            build_atom_engine_matrix,
            list_atoms,
            list_recipes,
        )
        from inferbench.domain.policies import AcceptanceCriteria

        control_engines = sorted(self._detect_available_engines(node_id="", load_mode=LoadMode.REMOTE))
        engine_details: dict[str, dict[str, Any]] = {
            LoadGenEngine.HTTPX.value: {"available": True, "version": __version__, "source": "builtin"}
        }
        for eng in (LoadGenEngine.EVALSCOPE, LoadGenEngine.SGLANG_BENCH, LoadGenEngine.VLLM_BENCH):
            av = self.router.availability(eng)
            if av is None:
                engine_details[eng.value] = {"available": False, "version": "", "source": "unregistered"}
            else:
                engine_details[eng.value] = {
                    "available": bool(getattr(av, "available", False)),
                    "version": str(getattr(av, "version", "") or ""),
                    "source": str(getattr(av, "source", "") or ""),
                }
        return {
            "categories": dict(ATOM_CATEGORIES),
            "atoms": list_atoms(category=category),
            "recipes": list_recipes(),
            "control_available_engines": control_engines,
            "control_engine_details": engine_details,
            "engine_capability_matrix": {
                eng: spec.to_dict() for eng, spec in ENGINE_CAPABILITY_MATRIX.items()
            },
            "atom_engine_matrix": build_atom_engine_matrix(ATOM_CATALOG),
            "standard_acceptance_criteria": AcceptanceCriteria.standard().to_dict(),
        }

    def compose_experiment(
        self,
        payload: dict[str, Any],
        *,
        actor: ActorKind = ActorKind.HUMAN,
        owner_name: str = "",
    ) -> dict[str, Any]:
        from inferbench.application.atom_catalog import compose_experiment_spec

        node_id = str(payload.get("node_id") or "").strip()
        service_id = str(payload.get("service_id") or "").strip()
        svc_display_name = ""
        if not node_id and not service_id:
            raise ValueError("node_id or service_id is required to compose an experiment")
        if service_id and not node_id:
            svc = self.service_repo.get_service(service_id)
            if svc is None:
                raise ValueError(f"Inference service not found: {service_id}")
            if svc.status == "archived":
                raise ValueError(f"Inference service is archived: {service_id}")
            svc_display_name = str(svc.display_name or "").strip()
            members = svc.member_node_ids()
            node_id = members[0] if members else ""
        elif service_id:
            svc = self.service_repo.get_service(service_id)
            if svc is not None:
                svc_display_name = str(svc.display_name or "").strip()
        load_mode_str = str(payload.get("load_mode") or "remote")
        load_mode = LoadMode(load_mode_str)
        available_engines = self._detect_available_engines(node_id=node_id, load_mode=load_mode)
        inferred_port = 8000
        if payload.get("target_port"):
            inferred_port = int(payload["target_port"])
        elif node_id:
            target_node = self.repo.get_node(node_id)
            if target_node and target_node.capabilities and target_node.capabilities.listening_ports:
                inferred_port = int(target_node.capabilities.listening_ports[0])
        spec = compose_experiment_spec(
            node_id=node_id,
            service_id=service_id,
            target_display_name=svc_display_name,
            isolation_policy=str(payload.get("isolation_policy") or "").strip(),
            atom_ids=payload.get("atom_ids") or None,
            recipe_id=payload.get("recipe_id") or None,
            model=str(payload.get("model") or "DeepSeek-V4-Flash"),
            load_mode=load_mode.value,
            engine=str(payload.get("engine") or "auto"),
            target_port=inferred_port,
            target_urls=tuple(payload.get("target_urls") or ()),
            name=payload.get("name") or None,
            description=str(payload.get("description") or ""),
            available_engines=available_engines,
            overrides=payload.get("overrides") or None,
            intensity=str(payload.get("intensity") or "standard"),
            concurrency_scale=(
                float(payload["concurrency_scale"])
                if payload.get("concurrency_scale") is not None and str(payload.get("concurrency_scale")).strip() != ""
                else None
            ),
            sample_scale=(
                float(payload["sample_scale"])
                if payload.get("sample_scale") is not None and str(payload.get("sample_scale")).strip() != ""
                else None
            ),
            execution_policy=payload.get("execution_policy") or None,
            strict_policy=bool(payload.get("strict_policy", False)),
            acceptance_criteria=payload.get("acceptance_criteria") or None,
            topology_auto=bool(payload.get("topology_auto", True)),
            routing_overrides=payload.get("routing_overrides") or None,
        )
        if not bool(payload.get("create_draft", True)):
            return {"composed_spec": spec}
        planned = self.plan_experiment(spec, actor=actor, owner_name=owner_name)
        return {"composed_spec": spec, **planned}

    def list_experiments(
        self,
        *,
        include_study_arms: bool = False,
        origin: str | None = None,
    ) -> list[dict[str, Any]]:
        eff_origin = str(origin or "").strip().lower() or None
        if eff_origin == "all":
            eff_origin = None
        out: list[dict[str, Any]] = []
        linked = self.study_repo.list_linked_experiment_ids() if hasattr(self, "study_repo") else set()
        exps = [
            exp for exp in self.repo.list_experiments(origin=eff_origin)
            if exp.experiment_id not in linked or include_study_arms
        ]
        latest_run_by_exp: dict[str, Any] = {}
        if exps:
            exp_ids = tuple(exp.experiment_id for exp in exps)
            for run in self.repo.list_runs(experiment_ids=exp_ids):
                latest_run_by_exp[run.experiment_id] = run
        for exp in exps:
            item = exp.to_dict()
            plan = self.repo.get_latest_plan(exp.experiment_id)
            item["target_nodes"] = (
                sorted({nid for stage in plan.stages for nid in stage.effective_node_ids()})
                if plan
                else []
            )
            latest_run = latest_run_by_exp.get(exp.experiment_id)
            if latest_run is not None:
                summary = latest_run.summary if isinstance(latest_run.summary, dict) else {}
                plan_model = plan.stages[0].model if (plan and plan.stages) else ""
                item["latest_run_id"] = latest_run.run_id
                item["model"] = str(summary.get("model") or plan_model or "")
                overall_verdict = str(summary.get("overall_verdict") or "")
                stages_raw = summary.get("stages") if isinstance(summary.get("stages"), list) else []
                has_stage_fail = any(
                    isinstance(st, dict) and str(st.get("gate_verdict") or "").upper() == "FAIL"
                    for st in stages_raw
                )
                ignore_criteria = bool(summary.get("ignore_acceptance_criteria"))
                if has_stage_fail and not ignore_criteria and overall_verdict.upper() != "ABORTED":
                    overall_verdict = "FAIL"
                item["overall_verdict"] = overall_verdict
                item["finished_at"] = str(
                    getattr(latest_run, "ended_at", "") or getattr(exp, "finished_at", "") or getattr(exp, "created_at", "") or ""
                )
                stage_names: list[str] = []
                metrics_preview: dict[str, float] = {}
                for st in stages_raw:
                    if not isinstance(st, dict):
                        continue
                    sn = str(st.get("stage_name") or st.get("profile") or "").strip()
                    if sn and sn not in stage_names and len(stage_names) < 4:
                        stage_names.append(sn)
                    if not metrics_preview:
                        src_m = st.get("metrics") if isinstance(st.get("metrics"), dict) else st
                        for mk in ("agg_output_tps", "ttft_p95_ms", "tpot_p95_ms"):
                            val = src_m.get(mk)
                            if isinstance(val, (int, float)) and not isinstance(val, bool):
                                metrics_preview[mk] = round(float(val), 2)
                if not stage_names and plan and plan.stages:
                    for ps in plan.stages:
                        sn = str(getattr(ps, "name", "") or getattr(ps, "profile", "") or "").strip()
                        if sn and sn not in stage_names and len(stage_names) < 4:
                            stage_names.append(sn)
                item["stage_names"] = stage_names
                if metrics_preview:
                    item["metrics_preview"] = metrics_preview
            out.append(item)
        return out

    def _load_run_environment_snapshot(self, run: Any) -> dict[str, Any] | None:
        import json as _json

        from inferbench.domain.env_snapshot import ENV_SNAPSHOT_FILENAME

        if run is None:
            return None
        candidates: list[Path] = []
        if getattr(run, "artifact_dir", ""):
            candidates.append(Path(str(run.artifact_dir)) / ENV_SNAPSHOT_FILENAME)
        candidates.append(self.artifacts_dir / run.experiment_id / run.run_id / ENV_SNAPSHOT_FILENAME)
        for path in candidates:
            try:
                if path.is_file():
                    data = _json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(data, dict):
                        return data
            except (OSError, ValueError):
                continue
        return None

    def get_run_environment(self, run_id: str) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        return {
            "run_id": run.run_id,
            "experiment_id": run.experiment_id,
            "environment_snapshot": self._load_run_environment_snapshot(run),
        }

    def get_experiment(self, experiment_id: str) -> dict[str, Any]:
        exp = self.repo.get_experiment(experiment_id)
        if exp is None:
            raise KeyError(f"Experiment not found: {experiment_id}")
        plan = self.repo.get_latest_plan(experiment_id)
        runs = self.repo.list_runs(experiment_ids=(experiment_id,))
        latest_run = runs[0] if runs else None
        stages = [s.to_dict() for s in self.repo.list_run_stages(latest_run.run_id)] if latest_run else []
        live = self.orchestrator.get_live_snapshot(latest_run.run_id) if latest_run else None
        env_snapshot = self._load_run_environment_snapshot(latest_run) if latest_run else None
        target_nodes = (
            sorted({nid for stage in plan.stages for nid in stage.effective_node_ids()})
            if plan
            else []
        )
        return {
            "experiment": exp.to_dict(),
            "plan": plan.to_dict() if plan else None,
            "target_nodes": target_nodes,
            "runs": [r.to_dict() for r in runs],
            "stages": stages,
            "live": live,
            "environment_snapshot": env_snapshot,
        }

    def get_run_telemetry(
        self,
        run_id: str,
        *,
        limit: int = 240,
        include_progress: bool = True,
        pad_sec: int = 0,
        stage_seq: int | None = None,
    ) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        cap = max(10, min(1000, int(limit)))
        pad = max(0, min(3600, int(pad_sec)))
        stages = self.repo.list_run_stages(run_id)
        if stage_seq is not None:
            stages = [s for s in stages if s.seq_no == stage_seq]
        node_id_set = {s.node_id for s in stages if s.node_id}
        plan = self.repo.get_latest_plan(run.experiment_id)
        if plan is not None:
            for ps in plan.stages:
                if stage_seq is None or ps.seq_no == stage_seq:
                    node_id_set.update(ps.effective_node_ids())
        node_ids = tuple(sorted(node_id_set))

        def _iso_to_ns(raw: str | None) -> int | None:
            if not raw:
                return None
            try:
                dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                return int(dt.timestamp() * 1_000_000_000)
            except ValueError:
                return None

        start_ns = _iso_to_ns(run.started_at)
        end_ns = _iso_to_ns(run.ended_at) or time.time_ns()
        if stage_seq is not None and stages:
            st_start = _iso_to_ns(stages[0].started_at)
            st_end = _iso_to_ns(stages[0].ended_at)
            if st_start is not None:
                start_ns = st_start
            if st_end is not None:
                end_ns = st_end

        since_ns: int | None = None
        until_ns: int | None = None
        if pad > 0 and start_ns is not None:
            since_ns = max(0, start_ns - pad * 1_000_000_000)
            until_ns = end_ns + pad * 1_000_000_000
        elif stage_seq is not None and start_ns is not None:
            since_ns = start_ns
            until_ns = end_ns

        telemetry_source = "sqlite"
        sqlite_failed = False
        try:
            samples = self.telemetry_store.query_run_telemetry(
                run_id,
                node_ids=node_ids,
                since_ts_ns=since_ns,
                until_ts_ns=until_ns,
                limit=cap,
            )
        except Exception as exc:
            logger.warning("Run telemetry SQLite query failed for %s: %s", run_id, exc)
            samples = []
            sqlite_failed = True
        if not samples:
            try:
                run_dir = self.artifacts_dir / run.experiment_id / run.run_id
                artifact_samples = self.artifacts.read_telemetry(run_dir)
            except Exception as exc:
                logger.warning("Run telemetry artifact fallback failed for %s: %s", run_id, exc)
                artifact_samples = []
            fallback_rows: list[dict[str, Any]] = []
            for sample in artifact_samples:
                ts_ns = int(sample.ts_ns or 0)
                if node_ids and sample.node_id not in node_ids:
                    continue
                if since_ns is not None and ts_ns < since_ns:
                    continue
                if until_ns is not None and ts_ns > until_ns:
                    continue
                row = sample.to_dict()
                if since_ns is not None:
                    row["elapsed_sec"] = round(max(0.0, (ts_ns - since_ns) / 1_000_000_000), 1)
                fallback_rows.append(row)
            fallback_rows.sort(key=lambda row: int(row.get("ts_ns") or 0))
            if fallback_rows:
                samples = _downsample_records(fallback_rows, cap)
                telemetry_source = "artifact"
            elif sqlite_failed:
                telemetry_source = "sqlite_error"
        progress_series: list[dict[str, Any]] = []
        if include_progress:
            progress_series = self.telemetry_store.query_run_progress(
                run_id,
                since_ts_ns=since_ns if stage_seq is not None else None,
                until_ts_ns=until_ns if stage_seq is not None else None,
                limit=cap,
            )
            if stage_seq is not None:
                progress_series = [p for p in progress_series if p.get("seq_no") == stage_seq]

        stage_bands = [
            {
                "stage_id": s.stage_id,
                "seq_no": s.seq_no,
                "stage_name": s.stage_name,
                "node_id": s.node_id,
                "status": s.status.value,
                "gate_verdict": s.gate_verdict.value,
                "started_at": s.started_at,
                "ended_at": s.ended_at,
                "started_ts_ns": _iso_to_ns(s.started_at),
                "ended_ts_ns": _iso_to_ns(s.ended_at),
            }
            for s in stages
        ]
        annotations = self.telemetry_store.query_observability_events(
            run_id=run_id,
            limit=120,
        )
        return {
            "run_id": run_id,
            "experiment_id": run.experiment_id,
            "status": run.status.value,
            "granularity": "raw",
            "pad_sec": pad,
            "telemetry_source": telemetry_source,
            "samples": samples,
            "progress_series": progress_series,
            "stage_bands": stage_bands,
            "annotations": annotations,
        }

    @staticmethod
    def _prune_cache_locked(cache: dict[str, dict[str, Any]], max_size: int) -> None:
        prune_non_running_cache(cache, max_size)

    @staticmethod
    def _require_experiment_control(
        exp: Experiment,
        principal: Principal | None,
        *,
        action: str,
    ) -> None:
        """Owner-or-admin guard for state-changing experiment actions.

        ``principal is None`` is reserved for trusted in-process callers; every HTTP
        route passes the authenticated principal.
        """

        if principal is None or principal.is_admin:
            return
        owner = str(exp.owner_name or "").strip()
        if owner and hmac.compare_digest(owner.encode("utf-8"), principal.name.encode("utf-8")):
            return
        raise PermissionError(
            f"Only the experiment owner ({owner or 'unknown'}) or an administrator may {action} this experiment"
        )

    def confirm_experiment_async(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        idempotency_key: str,
        actor: ActorKind = ActorKind.HUMAN,
        lease_ttl_sec: int = 600,
        principal: Principal | None = None,
        allow_terminal_existing: bool = False,
    ) -> dict[str, Any]:
        executor_name = str(principal.name if principal is not None else "").strip()
        with self._lock:
            exp = self.repo.get_experiment(experiment_id)
            if exp is None:
                raise KeyError(f"Experiment not found: {experiment_id}")
            if str(exp.origin or "local") == "imported":
                raise ValueError(
                    f"Imported experiment {experiment_id} is read-only for offline analysis and cannot be executed locally"
                )
            self._require_experiment_control(exp, principal, action="confirm")
            if idempotency_key:
                existing_run = self.repo.get_run_by_idempotency_key(idempotency_key)
                if existing_run is not None and existing_run.experiment_id != experiment_id:
                    raise ValueError("Idempotency-Key already belongs to another experiment; use a unique key")
                cached = find_persisted_job_by_idempotency(
                    list(self._jobs.values()),
                    experiment_id=experiment_id,
                    idempotency_key=idempotency_key,
                )
                if cached is not None:
                    return dict(cached)
                persisted = find_persisted_job_by_idempotency(
                    self.repo.list_jobs(),
                    experiment_id=experiment_id,
                    idempotency_key=idempotency_key,
                )
                if persisted is not None:
                    jid = str(persisted.get("job_id") or "")
                    if jid:
                        self._jobs[jid] = dict(persisted)
                        self._prune_cache_locked(self._jobs, self._max_cached_jobs)
                    return dict(persisted)

            terminal_retry = bool(
                allow_terminal_existing
                and exp.status in (ExperimentStatus.COMPLETED, ExperimentStatus.FAILED)
            )
            if terminal_retry:
                expected_version = exp.resource_version
            if exp.resource_version != expected_version:
                raise OptimisticLockError(
                    f"Version mismatch for {experiment_id}: expected {expected_version}, actual {exp.resource_version}"
                )
            if exp.status != ExperimentStatus.DRAFT and not terminal_retry:
                raise OptimisticLockError(
                    f"Experiment {experiment_id} is not DRAFT (current={exp.status.value})"
                )
            plan = self.repo.get_latest_plan(experiment_id)
            if plan is None:
                raise ValueError(f"No plan found for experiment {experiment_id}")
            now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
            self.repo.purge_expired_leases(now_iso)
            self.service_repo.purge_expired_lease_scopes(now_iso)
            target_node_ids = sorted({nid for stage in plan.stages for nid in stage.effective_node_ids()})

            # Acquire every control-plane lease scope atomically inside the confirm request
            # so a concurrent confirmation gets 409 here instead of a 200 job that fails later.
            run_id = generate_id("run")
            lease_holder = executor_name or str(exp.owner_name or actor.value or "control_plane")
            expires_iso = (datetime.now(timezone.utc) + timedelta(seconds=lease_ttl_sec)).isoformat(
                timespec="seconds"
            )
            target_nodes: list[Any] = []
            for node_id in target_node_ids:
                node = self.repo.get_node(node_id)
                if node is None:
                    raise ValueError(f"Node missing during confirm: {node_id}")
                if node.draining_rollout_id:
                    from inferbench.ports.errors import NodeDrainingError

                    raise NodeDrainingError(
                        f"Node {node_id} is draining for upgrade rollout "
                        f"{node.draining_rollout_id}; retry after the rollout finishes"
                    )
                target_nodes.append(node)

            effective_stages = []
            for st in plan.stages:
                if not st.service_id:
                    effective_stages.append(st)
                    continue
                live = self.service_repo.get_service(st.service_id)
                if live is None:
                    raise ValueError(f"Inference service not found during confirm: {st.service_id}")
                if live.status == "archived":
                    raise ValueError(f"Inference service is archived during confirm: {st.service_id}")
                safe_scoped = (
                    st.isolation_policy == IsolationPolicy.DEVICE_SCOPED.value
                    and live.topology_fingerprint == st.service_topology_fingerprint
                    and set(live.member_node_ids()) == set(st.member_node_ids)
                )
                if safe_scoped:
                    live_devices: dict[str, set[int]] = {}
                    for member in live.members:
                        src = (member.device_attribution_source or "unknown").strip().lower()
                        if not member.physical_device_indices or src not in AUTHORITATIVE_DEVICE_SOURCES:
                            safe_scoped = False
                            break
                        live_devices.setdefault(member.node_id, set()).update(member.physical_device_indices)
                    expected = {nid: tuple(sorted(devs)) for nid, devs in live_devices.items()}
                    planned = {nid: tuple(sorted(devs)) for nid, devs in st.member_devices.items()}
                    safe_scoped = safe_scoped and expected == planned
                if st.isolation_policy == IsolationPolicy.DEVICE_SCOPED.value and not safe_scoped:
                    effective_stages.append(
                        replace(st, isolation_policy=IsolationPolicy.EXCLUSIVE_NODES.value)
                    )
                else:
                    effective_stages.append(st)

            plan_scopes = build_plan_lease_scopes(
                effective_stages,
                run_id=run_id,
                experiment_id=experiment_id,
                idempotency_key=idempotency_key,
                holder=lease_holder,
                owner_name=lease_holder,
                acquired_at=now_iso,
                expires_at=expires_iso,
            )
            device_scopes = {sc.node_id: sc.device_scope for sc in plan_scopes}
            if plan_scopes:
                self.service_repo.acquire_lease_scopes(plan_scopes, now_iso=now_iso)
            acquired_nodes = [sc.node_id for sc in plan_scopes]

            job_id = generate_id("job")
            rec: dict[str, Any] = {
                "job_id": job_id,
                "experiment_id": experiment_id,
                "idempotency_key": idempotency_key,
                "status": "running",
                "run_id": run_id,
                "run": None,
                "error": None,
            }
            # Expose the in-flight reservation in memory so a concurrent duplicate with the
            # same idempotency key returns this job instead of hitting the lease we just took.
            # It is persisted only after every node agent has confirmed its lease.
            self._jobs[job_id] = rec
            self._prune_cache_locked(self._jobs, self._max_cached_jobs)

        # Agent HTTP calls can take seconds; keep them outside the service lock so other
        # users' job polling and event reads stay responsive.
        try:
            acquire_agent_leases_ordered(
                self.transport,
                target_nodes,
                run_id=run_id,
                idempotency_key=idempotency_key,
                ttl_sec=lease_ttl_sec,
                device_scopes=device_scopes,
            )
        except Exception:
            try:
                self.service_repo.release_lease_scopes(run_id)
            except Exception:
                pass
            for node_id in reversed(acquired_nodes):
                try:
                    self.repo.release_lease(node_id, run_id=run_id)
                except Exception:
                    pass
            with self._lock:
                # Drop the placeholder so a retry with the same idempotency key can run
                # again instead of replaying a job that never started.
                self._jobs.pop(job_id, None)
            raise

        reservation = RunReservation(
            run_id=run_id,
            lease_holder=lease_holder,
            idempotency_key=idempotency_key,
            lease_ttl_sec=lease_ttl_sec,
            target_node_ids=tuple(node.node_id for node in target_nodes),
            device_scopes=device_scopes,
        )
        with self._lock:
            self._persist_job(job_id, rec)

        def _release_reservation() -> None:
            release_agent_leases_reverse(self.transport, target_nodes, run_id=run_id)
            try:
                self.service_repo.release_lease_scopes(run_id)
            except Exception:
                pass
            for node_id in reversed(acquired_nodes):
                try:
                    self.repo.release_lease(node_id, run_id=run_id)
                except Exception:
                    pass

        def _worker() -> None:
            try:
                run = self.orchestrator.confirm_and_run(
                    experiment_id,
                    expected_version=expected_version,
                    idempotency_key=idempotency_key,
                    actor=actor,
                    lease_ttl_sec=lease_ttl_sec,
                    lease_holder=lease_holder,
                    reservation=reservation,
                    allow_terminal_existing=allow_terminal_existing,
                )
                if run.status == ExperimentStatus.COMPLETED:
                    job_status = "completed"
                elif run.status == ExperimentStatus.ABORTED:
                    job_status = "aborted"
                else:
                    job_status = "failed"
                with self._lock:
                    rec["status"] = job_status
                    rec["run_id"] = run.run_id
                    rec["run"] = run.to_dict()
                    self._persist_job(job_id, rec)
                    self._prune_cache_locked(self._jobs, self._max_cached_jobs)
                    snap = dict(rec)
                self._job_terminal_queue.put((job_id, snap))
            except Exception as exc:
                _release_reservation()
                with self._lock:
                    rec["status"] = "failed"
                    rec["error"] = str(exc)
                    self._persist_job(job_id, rec)
                    self._prune_cache_locked(self._jobs, self._max_cached_jobs)
                    snap = dict(rec)
                self._job_terminal_queue.put((job_id, snap))

        try:
            t = threading.Thread(target=_worker, daemon=True, name=f"ctrl-run-{job_id}")
            t.start()
        except Exception as exc:
            _release_reservation()
            with self._lock:
                rec["status"] = "failed"
                rec["error"] = str(exc)
                self._persist_job(job_id, rec)
                self._prune_cache_locked(self._jobs, self._max_cached_jobs)
            raise
        return dict(rec)

    def _persist_job(self, job_id: str, rec: dict[str, Any]) -> None:
        self.repo.upsert_job(
            job_id,
            rec,
            updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
        )

    def _persist_export(self, export_id: str, rec: dict[str, Any]) -> None:
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rec.setdefault("started_at", now_iso)
        rec["updated_at"] = now_iso
        self.repo.upsert_export(export_id, rec, updated_at=now_iso)

    def reconcile_orphaned_jobs(self) -> list[str]:
        """Fail closed on jobs left RUNNING by a previous Control Plane process.

        Called once on server startup, never from read-only CLI helpers that share the state dir.
        """
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        reconciled: list[str] = []
        agent_release_targets: list[tuple[Any, str]] = []
        for persisted in self.repo.list_jobs(status="running"):
            job_id = str(persisted.get("job_id") or "")
            if not job_id:
                continue
            experiment_id = str(persisted.get("experiment_id") or "")
            idempotency_key = str(persisted.get("idempotency_key") or "")
            message = "Control plane restarted before job completed"
            rec = dict(persisted)
            rec["status"] = "failed"
            rec["error"] = message
            self._persist_job(job_id, rec)

            run = self.repo.get_run_by_idempotency_key(idempotency_key) if idempotency_key else None
            plan = self.repo.get_latest_plan(experiment_id) if experiment_id else None
            if plan is not None:
                for stage in plan.stages:
                    for nid in stage.effective_node_ids():
                        lease = self.repo.get_lease(nid)
                        if lease is not None:
                            owned_by_run = run is not None and lease.run_id == run.run_id
                            owned_by_job = bool(idempotency_key) and lease.idempotency_key == idempotency_key
                            if owned_by_run or owned_by_job:
                                self.repo.release_lease(nid, run_id=lease.run_id)
                                self.service_repo.release_lease_scopes(lease.run_id, node_ids=(nid,))
                                node = self.repo.get_node(nid)
                                if node is not None:
                                    agent_release_targets.append((node, lease.run_id))
                        for sc in self.service_repo.list_lease_scopes_for_node(nid):
                            owned_by_run = run is not None and sc.run_id == run.run_id
                            owned_by_job = bool(idempotency_key) and sc.idempotency_key == idempotency_key
                            if owned_by_run or owned_by_job:
                                self.service_repo.release_lease_scopes(sc.run_id, node_ids=(nid,))
                                node = self.repo.get_node(nid)
                                if node is not None:
                                    agent_release_targets.append((node, sc.run_id))

            if run is not None and run.status == ExperimentStatus.RUNNING:
                summary = {
                    "overall_verdict": "FAIL",
                    "stage_count": 0,
                    "stages": [],
                    "error": {"type": "ControlPlaneRestartError", "message": message},
                }
                try:
                    self.repo.finish_run(run.run_id, status=ExperimentStatus.FAILED, summary=summary, ended_at=now_iso)
                except Exception:
                    pass
            if experiment_id:
                exp = self.repo.get_experiment(experiment_id)
                if exp is not None and exp.status in (ExperimentStatus.CONFIRMED, ExperimentStatus.RUNNING):
                    try:
                        self.repo.transition_experiment(
                            experiment_id,
                            expected_version=exp.resource_version,
                            new_status=ExperimentStatus.FAILED,
                            finished_at=now_iso,
                        )
                    except Exception:
                        pass
            self._publish_event({"type": "job_reconciled", "job_id": job_id, "experiment_id": experiment_id})
            reconciled.append(job_id)

        if agent_release_targets:
            self._release_agent_leases(agent_release_targets)
        return reconciled

    def recover_study_arm_executions(self) -> int:
        recover = getattr(self.study_runner, "recover", None)
        return int(recover()) if recover is not None else 0

    def reconcile_orphaned_exports(self) -> list[str]:
        """Fail closed on asynchronous exports interrupted by a Control Plane restart."""
        reconciled: list[str] = []
        for persisted in self.repo.list_exports(status="running"):
            export_id = str(persisted.get("export_id") or "")
            if not export_id:
                continue
            rec = dict(persisted)
            rec["status"] = "failed"
            rec["error"] = "Control plane restarted before export completed"
            with self._lock:
                self._exports[export_id] = rec
                self._persist_export(export_id, rec)
            self._publish_event(
                {"type": "export_reconciled", "export_id": export_id, "error": rec["error"]}
            )
            reconciled.append(export_id)
        return reconciled

    def _release_agent_leases(self, targets: list[tuple[Any, str]]) -> None:
        release_agent_leases_async(targets, self.transport.release_lease)

    def get_job(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            if job_id in self._jobs:
                return dict(self._jobs[job_id])
        persisted = self.repo.get_job(job_id)
        if persisted is None:
            raise KeyError(f"Job not found: {job_id}")
        with self._lock:
            self._jobs[job_id] = dict(persisted)
            self._prune_cache_locked(self._jobs, self._max_cached_jobs)
        return dict(persisted)

    def wait_job(self, job_id: str, *, max_wait_sec: float = 30.0) -> dict[str, Any]:
        deadline = time.monotonic() + max_wait_sec
        while time.monotonic() < deadline:
            st = self.get_job(job_id)
            if st["status"] in ("completed", "failed", "aborted"):
                return st
            time.sleep(0.05)
        return self.get_job(job_id)

    def get_run(self, run_id: str) -> dict[str, Any]:
        run = self.repo.get_run(run_id)
        if run is None:
            raise KeyError(f"Run not found: {run_id}")
        stages = self.repo.list_run_stages(run_id)
        return {"run": run.to_dict(), "stages": [s.to_dict() for s in stages]}

    def abort_experiment(
        self,
        experiment_id: str,
        *,
        actor: ActorKind = ActorKind.HUMAN,
        principal: Principal | None = None,
    ) -> dict[str, Any]:
        exp = self.repo.get_experiment(experiment_id)
        if exp is None:
            raise KeyError(f"Experiment not found: {experiment_id}")
        if str(exp.origin or "local") == "imported":
            raise ValueError(
                f"Imported experiment {experiment_id} is read-only for offline analysis and cannot be aborted"
            )
        self._require_experiment_control(exp, principal, action="abort")
        if exp.status == ExperimentStatus.ABORTED:
            return exp.to_dict()
        if exp.status in (ExperimentStatus.COMPLETED, ExperimentStatus.FAILED):
            raise ValueError(
                f"Experiment {experiment_id} already finished ({exp.status.value}); nothing to abort"
            )
        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        updated = self.repo.transition_experiment(
            experiment_id,
            expected_version=exp.resource_version,
            new_status=ExperimentStatus.ABORTED,
            finished_at=now_iso,
        )
        self.orchestrator.request_abort(experiment_id)
        actor_name = str(principal.name if principal is not None else exp.owner_name or actor.value)
        self._publish_event(
            {
                "type": "experiment_aborted",
                "experiment_id": experiment_id,
                "actor": actor.value,
                "actor_name": actor_name,
            }
        )
        return updated.to_dict()

    def build_bootstrap_command(self, payload: dict[str, Any]) -> dict[str, Any]:
        control_url = str(payload.get("control_url") or "")
        kit_tar = str(payload.get("kit_tar") or "inferbench-installer-x86_64.tar.gz")
        token_file = str(payload.get("token_file") or "")
        enroll_code = str(payload.get("enroll_code") or "").strip()
        download_from_control = bool(payload.get("download_from_control", False))
        node_id = str(payload["node_id"]) if payload.get("node_id") else None
        host_ip = str(payload["host_ip"]) if payload.get("host_ip") else None
        vendor = str(payload["vendor"]) if payload.get("vendor") else None
        port = int(payload["port"]) if payload.get("port") else None
        package_sha256: str | None = None
        if download_from_control and kit_tar and kit_tar != "auto":
            try:
                _pkg_path, package_sha256 = self.resolve_agent_package_download(kit_tar)
            except (FileNotFoundError, ValueError):
                package_sha256 = None
        cmd = self.fleet.build_bootstrap_command(
            control_url=control_url,
            kit_tar=kit_tar,
            token_file=token_file or None,
            enroll_code=enroll_code or None,
            download_from_control=download_from_control,
            package_sha256=package_sha256,
            node_id=node_id,
            host_ip=host_ip,
            vendor=vendor,
            port=port,
        )
        if enroll_code:
            token_setup_hint = (
                "命令已内嵌 24 小时节点注册码（仅限节点注册，不可调用管理接口）：直接复制到目标机执行即可，"
                "无需翻找或粘贴管理员主密钥。安装时会自动换发该节点专属 Token 并写入 600 权限的 agent.env。"
            )
        elif token_file:
            token_setup_hint = (
                f"{token_file} 是目标机上的 Token 文件路径：写入控制面 control.env（默认 "
                "/etc/inferbench/control.env）里的 INFERBENCH_CLUSTER_TOKEN 并 chmod 600 后执行命令，"
                "安装完成后请删除。"
            )
        else:
            token_setup_hint = (
                "执行命令后按提示粘贴管理员 Token（不回显）；无需手工创建 Token 文件。"
                "Token 即控制面 control.env 里的 INFERBENCH_CLUSTER_TOKEN（集群管理员 Token，非个人访问令牌），仅经标准输入传给安装脚本，"
                "不进入命令行或 shell 历史；安装完成后自动写入 600 权限的 agent.env。"
            )
        return {
            "command": cmd,
            "control_url": control_url,
            "kit_tar": kit_tar,
            "token_file": token_file or None,
            "enroll_code_embedded": bool(enroll_code),
            "download_from_control": download_from_control,
            "package_sha256": package_sha256,
            "token_transfer_required": not bool(enroll_code),
            "token_setup_hint": token_setup_hint,
            "node_id": node_id,
            "host_ip": host_ip,
            "vendor": vendor,
            "port": port,
        }

    # --- Unified Offline Mirror (inferbench.mirror.v2) ---

    def recover_mirror_zombie_tasks(self) -> dict[str, int]:
        """Reconcile interrupted mirror exports & committing stages on startup."""
        staging_dir = self.artifacts_dir / ".staging"
        return self.mirror_repo.recover_zombie_tasks(staging_dir=staging_dir)

    def _build_mirror_scope(self, payload: Mapping[str, Any]) -> MirrorExportScope:
        mode = str(payload.get("mode") or "recent_or_all").strip()
        if mode not in ("recent_or_all", "studies", "experiments", "cluster_metrics_only"):
            raise MirrorValidationError(f"Unsupported mirror export mode: {mode!r}")
        profile = str(payload.get("profile") or "standard").strip()
        if profile not in ("standard", "lightweight"):
            raise MirrorValidationError(f"Unsupported mirror export profile: {profile!r}")
        granularity = str(payload.get("metrics_granularity") or "auto").strip()
        if granularity not in ("auto", "raw", "rollup"):
            raise MirrorValidationError(f"Unsupported metrics_granularity: {granularity!r}")

        raw_origin = str(payload.get("origin") if payload.get("origin") is not None else "local").strip().lower()
        if raw_origin in ("", "all"):
            eff_origin: str | None = None
        elif raw_origin in ("local", "imported"):
            eff_origin = raw_origin
        else:
            raise MirrorValidationError(f"Unsupported origin filter: {raw_origin!r}")

        raw_recent = payload.get("recent_days")
        recent_days: int | None = None
        if raw_recent is not None and str(raw_recent).strip() != "":
            try:
                recent_days = int(raw_recent)
            except (TypeError, ValueError) as exc:
                raise MirrorValidationError(f"Invalid recent_days: {raw_recent!r}") from exc
            if not (1 <= recent_days <= 3650):
                raise MirrorValidationError("recent_days must be between 1 and 3650")
        elif payload.get("since") is None and mode == "recent_or_all":
            recent_days = 7

        def _tuple_str(key: str) -> tuple[str, ...]:
            return tuple(dict.fromkeys(str(x).strip() for x in (payload.get(key) or ()) if str(x).strip()))

        raw_statuses = tuple(s.upper() for s in _tuple_str("statuses"))
        valid_statuses = {st.value for st in ExperimentStatus}
        invalid_st = [s for s in raw_statuses if s not in valid_statuses]
        if invalid_st:
            raise MirrorValidationError(f"Unsupported status filter: {', '.join(invalid_st)}")

        def _opt_int_field(key: str) -> int | None:
            v = payload.get(key)
            if v is None or str(v).strip() == "":
                return None
            return int(v)

        sensitivity_mode = str(payload.get("sensitivity_mode") or "internal_raw").strip().lower()
        if sensitivity_mode not in ("internal_raw", "redacted"):
            raise MirrorValidationError(f"Unsupported sensitivity_mode: {sensitivity_mode!r}")

        return MirrorExportScope(
            mode=mode,
            profile=profile,
            bundle_label=str(payload.get("bundle_label") or "").strip(),
            experiment_ids=_tuple_str("experiment_ids"),
            exclude_experiment_ids=_tuple_str("exclude_experiment_ids"),
            study_ids=_tuple_str("study_ids"),
            node_ids=_tuple_str("node_ids"),
            since=str(payload.get("since") or "").strip() or None,
            until=str(payload.get("until") or "").strip() or None,
            recent_days=recent_days,
            origin=eff_origin,
            statuses=raw_statuses,
            include_cluster_state=bool(payload.get("include_cluster_state", True)),
            include_metrics=bool(payload.get("include_metrics", True)),
            include_experiments=bool(payload.get("include_experiments", True)) and mode != "cluster_metrics_only",
            include_preflight=bool(payload.get("include_preflight", True)) and profile != "lightweight",
            metrics_window=str(payload.get("metrics_window") or "24h").strip() or "24h",
            metrics_since_ns=_opt_int_field("metrics_since_ns"),
            metrics_until_ns=_opt_int_field("metrics_until_ns"),
            metrics_granularity=granularity,
            include_instance_wide_table=bool(payload.get("include_instance_wide_table", True)),
            auto_redact=bool(payload.get("auto_redact", True)),
            max_rate_gap_sec=float(payload.get("max_rate_gap_sec") or 120.0),
            sensitivity_mode=sensitivity_mode,
            include_offline_nodes=bool(payload.get("include_offline_nodes", False)),
            include_stale_services=bool(payload.get("include_stale_services", False)),
        )

    def preview_mirror_export(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        scope = self._build_mirror_scope(payload)
        preview = self.mirror_exporter.preview(scope)
        out = preview.to_dict()
        out["dry_run"] = True
        out["resolved_scope"] = scope.to_dict()
        return out

    def _execute_mirror_export_scope(
        self,
        scope: MirrorExportScope,
        *,
        actor: ActorKind,
        export_id: str | None = None,
        progress_cb: Any | None = None,
    ) -> dict[str, Any]:
        eff_export_id = str(export_id or generate_id("mirror"))
        scope_dict = scope.to_dict()
        with self._lock:
            self._active_export_scopes[eff_export_id] = scope_dict
            if eff_export_id not in self._exports:
                inflight_rec: dict[str, Any] = {
                    "export_id": eff_export_id,
                    "status": "running",
                    "progress_pct": 0,
                    "stage": "running",
                    "filename": "",
                    "archive_path": "",
                    "size_bytes": 0,
                    "file_count": 0,
                    "domains": list(scope.effective_domains()),
                    "counts": {},
                    "scope": scope_dict,
                }
                self._exports[eff_export_id] = inflight_rec
                self._prune_cache_locked(self._exports, self._max_cached_exports)
                self._persist_export(eff_export_id, inflight_rec)
        try:
            archive_path, manifest = self.mirror_exporter.execute(
                scope,
                output_dir=self.exports_dir,
                actor=actor,
                export_id=eff_export_id,
                progress_cb=progress_cb,
            )
            eid = str(manifest.get("export_id") or eff_export_id)
            counts = dict(manifest.get("counts") or {})
            rec: dict[str, Any] = {
                "export_id": eid,
                "status": "completed",
                "progress_pct": 100,
                "stage": "completed",
                "stage_label": "镜像打包完成",
                "schema_version": str(manifest.get("schema_version") or "inferbench.mirror.v2"),
                "filename": archive_path.name,
                "archive_path": str(archive_path),
                "size_bytes": int(archive_path.stat().st_size) if archive_path.is_file() else 0,
                "file_count": len(manifest.get("files") or ()),
                "domains": list(manifest.get("domains") or scope.effective_domains()),
                "counts": counts,
                "experiment_count": int(counts.get("experiments") or 0),
                "run_count": int(counts.get("runs") or 0),
                "study_count": int(counts.get("studies") or 0),
                "scope": scope_dict,
            }
            with self._lock:
                self._exports[eid] = rec
                self._prune_cache_locked(self._exports, self._max_cached_exports)
                self._persist_export(eid, rec)
        except Exception as exc:
            if export_id is None:
                with self._lock:
                    failed_rec = dict(self._exports.get(eff_export_id) or {"export_id": eff_export_id})
                    failed_rec["status"] = "failed"
                    failed_rec["error_code"] = getattr(exc, "error_code", "MIRROR_EXPORT_FAILED")
                    failed_rec["error_message"] = str(exc)
                    failed_rec["error"] = str(exc)
                    self._exports[eff_export_id] = failed_rec
                    self._persist_export(eff_export_id, failed_rec)
            raise
        finally:
            with self._lock:
                self._active_export_scopes.pop(eff_export_id, None)
        self._publish_event({"type": "mirror_export_created", "export_id": eid, "filename": archive_path.name})
        return dict(rec)

    def create_mirror_export(self, payload: Mapping[str, Any], *, actor: ActorKind = ActorKind.HUMAN) -> dict[str, Any]:
        scope = self._build_mirror_scope(payload)
        if bool(payload.get("dry_run")):
            return self.preview_mirror_export(payload)
        return self._execute_mirror_export_scope(scope, actor=actor)

    def create_mirror_export_async(
        self, payload: Mapping[str, Any], *, actor: ActorKind = ActorKind.HUMAN
    ) -> dict[str, Any]:
        scope = self._build_mirror_scope(payload)
        export_id = generate_id("mirror")
        rec: dict[str, Any] = {
            "export_id": export_id,
            "status": "running",
            "progress_pct": 0,
            "stage": "queued",
            "filename": "",
            "archive_path": "",
            "size_bytes": 0,
            "file_count": 0,
            "domains": list(scope.effective_domains()),
            "counts": {},
            "scope": scope.to_dict(),
            "error_code": None,
            "error_message": None,
            "error": None,
        }
        with self._lock:
            self._exports[export_id] = rec
            self._prune_cache_locked(self._exports, self._max_cached_exports)
            self._persist_export(export_id, rec)

        last_persist_pct = -1
        last_persist_stage = ""
        last_persist_ts = 0.0

        def _on_progress(pct: int, stage: str) -> None:
            nonlocal last_persist_pct, last_persist_stage, last_persist_ts
            now = time.monotonic()
            clamped_pct = max(0, min(100, int(pct)))
            stage_str = str(stage)
            with self._lock:
                rec["progress_pct"] = clamped_pct
                rec["stage"] = stage_str
                rec["stage_label"] = stage_str
                should_persist = (
                    clamped_pct in (0, 100)
                    or clamped_pct - last_persist_pct >= 2
                    or stage_str != last_persist_stage
                    or (now - last_persist_ts) >= 0.5
                )
                if should_persist:
                    last_persist_pct = clamped_pct
                    last_persist_stage = stage_str
                    last_persist_ts = now
                    self._persist_export(export_id, rec)

        def _worker() -> None:
            try:
                done = self._execute_mirror_export_scope(
                    scope,
                    actor=actor,
                    export_id=export_id,
                    progress_cb=_on_progress,
                )
                with self._lock:
                    rec.update(done)
                    self._exports[export_id] = rec
                    self._prune_cache_locked(self._exports, self._max_cached_exports)
                    self._persist_export(export_id, rec)
            except Exception as exc:
                with self._lock:
                    rec["status"] = "failed"
                    rec["error_code"] = getattr(exc, "error_code", "MIRROR_EXPORT_FAILED")
                    rec["error_message"] = str(exc)
                    rec["error"] = str(exc)
                    self._prune_cache_locked(self._exports, self._max_cached_exports)
                    self._persist_export(export_id, rec)

        threading.Thread(target=_worker, daemon=True, name=f"ctrl-mirror-{export_id}").start()
        return dict(rec)

    def get_mirror_export(self, export_id: str) -> dict[str, Any]:
        with self._lock:
            if export_id in self._exports:
                return dict(self._exports[export_id])
        persisted = self.repo.get_export(export_id)
        if persisted is None:
            raise KeyError(f"Mirror export not found: {export_id}")
        with self._lock:
            self._exports[export_id] = dict(persisted)
            self._prune_cache_locked(self._exports, self._max_cached_exports)
        return dict(persisted)

    # Alias for internal callers
    get_export = get_mirror_export

    async def stage_mirror_stream(
        self,
        chunk_iter: Any,
        *,
        filename: str = "",
        content_length: int | None = None,
    ) -> dict[str, Any]:
        import asyncio
        import hashlib

        max_bytes = 512 * 1024 * 1024
        if content_length is not None and content_length > max_bytes:
            raise MirrorArchiveTooLargeError(
                f"Uploaded mirror archive exceeds {max_bytes // (1024 * 1024)} MiB limit"
            )
        clean_name = Path(str(filename or "mirror.tar.gz").replace("\\", "/")).name.strip()
        if not clean_name or clean_name in (".", ".."):
            clean_name = "mirror.tar.gz"
        tmp_dir = self.artifacts_dir / ".staging"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        spool_path = tmp_dir / f".upload_{generate_id('up')}_{os.getpid()}.part"
        hasher = hashlib.sha256()
        total = 0
        try:
            with spool_path.open("wb") as fh:
                async for chunk in chunk_iter:
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        raise MirrorArchiveTooLargeError(
                            f"Uploaded mirror archive exceeds {max_bytes // (1024 * 1024)} MiB limit"
                        )
                    hasher.update(chunk)
                    fh.write(chunk)
            if total == 0:
                raise MirrorValidationError("Uploaded mirror archive is empty")
            digest = hasher.hexdigest()

            def _run_stage() -> dict[str, Any]:
                res = self.mirror_importer.stage_file(
                    spool_path,
                    filename=clean_name,
                    precomputed_sha256=digest,
                    consume_source=True,
                )
                return res.to_dict()

            return await asyncio.to_thread(_run_stage)
        finally:
            spool_path.unlink(missing_ok=True)

    async def stage_mirror_from_export(self, export_id: str) -> dict[str, Any]:
        """Server-side one-click staging of an existing completed local mirror export."""
        import asyncio

        rec = self.get_mirror_export(export_id)
        status = str(rec.get("status") or "")
        if status == "expired":
            raise MirrorStageGoneError(f"Mirror export expired and archive reclaimed: {export_id}")
        if status != "completed":
            raise MirrorValidationError(f"Mirror export not ready: {status}")
        exports_root = self.exports_dir.resolve()
        raw_archive = str(rec.get("archive_path") or "")
        if not raw_archive:
            self.expire_missing_mirror_export(export_id)
            raise MirrorStageGoneError(f"Mirror export expired and archive reclaimed: {export_id}")
        target = Path(raw_archive).resolve()
        if not target.is_relative_to(exports_root):
            raise KeyError(f"Mirror archive not found on disk: {export_id}")
        if not target.is_file():
            self.expire_missing_mirror_export(export_id)
            raise MirrorStageGoneError(f"Mirror export expired and archive reclaimed: {export_id}")

        def _stage() -> dict[str, Any]:
            staged = self.mirror_importer.stage_file(
                target,
                filename=target.name,
                precomputed_sha256=str(rec.get("sha256") or ""),
                consume_source=False,
            ).to_dict()
            sha = str(staged.get("archive_sha256") or "").strip()
            if sha and not rec.get("sha256"):
                with self._lock:
                    cur = dict(self._exports.get(export_id) or rec)
                    if str(cur.get("status") or "") == "completed":
                        cur["sha256"] = sha
                        self._exports[export_id] = cur
                        self._persist_export(export_id, cur)
            return staged

        return await asyncio.to_thread(_stage)

    def mirror_studies(self, batch_id: str) -> list[dict[str, Any]]:
        return self.mirror_store.list_studies(batch_id)

    def mirror_study(self, batch_id: str, study_id: str) -> dict[str, Any]:
        return self.mirror_store.get_study(batch_id, study_id)

    def mirror_study_scorecard(
        self, batch_id: str, study_id: str, *, baseline_arm_ref: str | None = None, stage_filter: str | None = None
    ) -> dict[str, Any]:
        return self.mirror_store.get_study_scorecard(
            batch_id, study_id, baseline_arm_ref=baseline_arm_ref, stage_filter=stage_filter
        )

    def commit_mirror_staged(
        self,
        staged_token: str,
        *,
        conflict_policy: str = "skip",
        actor: ActorKind = ActorKind.HUMAN,
        imported_by: str = "human",
    ) -> dict[str, Any]:
        result = self.mirror_importer.commit_staged(
            staged_token,
            conflict_policy=conflict_policy,
            runtime_mode=self.runtime_mode,
            imported_by=imported_by or actor.value,
        )
        payload = result.to_dict()
        self._publish_event(
            {
                "type": "mirror_batch_imported",
                "batch_id": result.batch_id,
                "source_export_id": result.source_export_id,
                "bundle_label": result.bundle_label,
                "counts": dict(result.counts),
                "actor": actor.value,
            }
        )
        return payload

    def delete_mirror_stage(self, staged_token: str) -> None:
        self.mirror_importer.delete_stage(staged_token)

    def list_mirrors(self, *, kind: str = "all", limit: int = 50) -> dict[str, Any]:
        eff_kind = str(kind or "all").strip().lower()
        if eff_kind not in ("all", "export", "import"):
            raise ValueError(f"Unsupported kind: {kind!r}")
        cap = max(1, min(200, int(limit)))
        items: list[dict[str, Any]] = []
        if eff_kind in ("all", "export"):
            seen_ids: set[str] = set()
            exports_root = self.exports_dir.resolve()
            with self._lock:
                mem_exports = list(self._exports.values())
            for raw in [*mem_exports, *self.repo.list_exports()]:
                eid = str(raw.get("export_id") or "")
                if not eid or eid in seen_ids:
                    continue
                seen_ids.add(eid)
                if str(raw.get("status") or "") == "completed":
                    raw_archive = str(raw.get("archive_path") or "")
                    if not raw_archive:
                        raw = self.expire_missing_mirror_export(eid)
                    else:
                        resolved_arc = Path(raw_archive).resolve()
                        if resolved_arc.is_relative_to(exports_root) and not resolved_arc.is_file():
                            raw = self.expire_missing_mirror_export(eid)
                status_str = str(raw.get("status") or "completed")
                scope = raw.get("scope") if isinstance(raw.get("scope"), dict) else {}
                items.append(
                    {
                        "kind": "export",
                        "id": eid,
                        "export_id": eid,
                        "status": status_str,
                        "progress_pct": int(raw.get("progress_pct") or (100 if status_str in ("completed", "expired") else 0)),
                        "stage_label": str(raw.get("stage_label") or raw.get("stage") or ""),
                        "started_at": str(raw.get("started_at") or raw.get("updated_at") or ""),
                        "updated_at": str(raw.get("updated_at") or ""),
                        "error_code": raw.get("error_code"),
                        "error_message": raw.get("error_message") or raw.get("error"),
                        "bundle_label": str(raw.get("bundle_label") or scope.get("bundle_label") or raw.get("filename") or eid),
                        "filename": str(raw.get("filename") or ""),
                        "size_bytes": int(raw.get("size_bytes") or 0),
                        "sha256": str(raw.get("sha256") or ""),
                        "download_url": f"/v1/mirrors/exports/{eid}/download" if status_str == "completed" else "",
                        "domains": list(raw.get("domains") or ()),
                        "counts": dict(raw.get("counts") or {}),
                        "is_active": False,
                    }
                )
        if eff_kind in ("all", "import"):
            for batch in self.mirror_store.list_snapshots()[:cap]:
                bid = str(batch.get("batch_id") or "")
                items.append(
                    {
                        "kind": "import",
                        "id": bid,
                        "batch_id": bid,
                        "status": "completed",
                        "progress_pct": 100,
                        "stage_label": "imported",
                        "started_at": str(batch.get("imported_at") or ""),
                        "updated_at": str(batch.get("imported_at") or ""),
                        "error_code": None,
                        "error_message": None,
                        "bundle_label": str(batch.get("bundle_label") or batch.get("filename") or bid),
                        "filename": str(batch.get("filename") or ""),
                        "source_generated_at": str(batch.get("source_generated_at") or ""),
                        "size_bytes": int(batch.get("size_bytes") or (batch.get("summary") or {}).get("total_uncompressed_bytes") or 0),
                        "sha256": str(batch.get("archive_sha256") or ""),
                        "download_url": "",
                        "domains": list(batch.get("domains") or ()),
                        "counts": dict(batch.get("counts") or batch.get("summary") or {}),
                        "is_active": bool(batch.get("is_active")),
                    }
                )
        def _sort_ts(row: Mapping[str, Any]) -> str:
            ts = str(row.get("updated_at") or row.get("started_at") or "").strip()
            if ts:
                return ts
            m = re.search(r"(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})", str(row.get("filename") or ""))
            return f"{m.group(1)}-{m.group(2)}-{m.group(3)}T{m.group(4)}:{m.group(5)}:{m.group(6)}" if m else ""

        items.sort(key=_sort_ts, reverse=True)
        sliced = items[:cap]
        active = self.mirror_store.get_active_snapshot()
        return {
            "items": sliced,
            "count": len(sliced),
            "active_batch_id": active["batch_id"] if active else None,
        }

    def list_mirror_batches(self, *, limit: int = 50, offset: int = 0) -> dict[str, Any]:
        cap = max(1, min(200, int(limit)))
        start = max(0, int(offset))
        all_batches = self.mirror_store.list_snapshots()
        batches = all_batches[start : start + cap]
        active = self.mirror_store.get_active_snapshot()
        return {
            "items": batches,
            "batches": batches,
            "count": len(batches),
            "active_batch_id": active["batch_id"] if active else None,
        }

    def get_mirror_batch(self, batch_id: str) -> dict[str, Any]:
        return self.mirror_store.get_snapshot(batch_id)

    def activate_mirror_batch(self, batch_id: str) -> dict[str, Any]:
        batch = self.mirror_store.set_active_snapshot(batch_id)
        self._publish_event({"type": "mirror_batch_activated", "batch_id": batch_id})
        return batch

    def delete_mirror_batch(self, batch_id: str) -> dict[str, Any]:
        self.mirror_store.get_snapshot(batch_id)
        self.repo.delete_imported_for_mirror_batch(batch_id)
        self.study_repo.delete_imported_for_mirror_batch(batch_id)
        del_res = self.mirror_store.delete_snapshot(batch_id)
        active_id = del_res.get("active_snapshot_id")
        self._publish_event({"type": "mirror_batch_deleted", "batch_id": batch_id, "active_batch_id": active_id})
        return {"deleted": True, "batch_id": batch_id, "active_batch_id": active_id}

    def query_mirror_instance_metrics(
        self,
        batch_id: str,
        *,
        service_id: str | None = None,
        role: str | None = None,
        node_id: str | None = None,
        q: str | None = None,
        sort: str | None = None,
        sort_by: str = "output_tok_s_avg",
        sort_dir: str = "desc",
        page: int = 1,
        page_size: int = 50,
    ) -> dict[str, Any]:
        self.mirror_store.get_snapshot(batch_id)
        if sort:
            sort_spec = str(sort).strip()
        else:
            sort_spec = f"{sort_by}:{sort_dir}" if ":" not in str(sort_by or "") else str(sort_by)
        return self.mirror_store.query_instance_metrics(
            batch_id,
            service_id=service_id,
            node_id=node_id,
            role=role,
            q=q,
            sort=sort_spec,
            page=page,
            page_size=page_size,
        )

    def query_mirror_instance_series(
        self,
        batch_id: str,
        instance_id: str,
        *,
        service_id: str | None = None,
        node_id: str | None = None,
        role: str | None = None,
        from_ns: int | None = None,
        to_ns: int | None = None,
        max_points: int = 300,
    ) -> dict[str, Any]:
        return self.mirror_store.query_instance_series(
            batch_id,
            instance_id,
            service_id=service_id,
            node_id=node_id,
            role=role,
            from_ns=from_ns,
            to_ns=to_ns,
            max_points=max_points,
        )

    # --- Read-only isolated mirror queries (single /v1/mirrors namespace) ---

    def mirror_overview(self, batch_id: str) -> dict[str, Any]:
        return self.mirror_store.get_overview(batch_id)

    def mirror_nodes(self, batch_id: str) -> list[dict[str, Any]]:
        return self.mirror_store.list_nodes(batch_id)

    def mirror_node_observability(self, batch_id: str, node_id: str) -> dict[str, Any]:
        return self.mirror_store.get_node_observability(batch_id, node_id)

    def mirror_node_telemetry(self, batch_id: str, node_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.mirror_store.query_node_telemetry(batch_id, node_id, **kwargs)

    def mirror_services(self, batch_id: str) -> list[dict[str, Any]]:
        return self.mirror_store.list_services(batch_id)

    def mirror_service(self, batch_id: str, service_id: str) -> dict[str, Any]:
        return self.mirror_store.get_service(batch_id, service_id)

    def mirror_service_telemetry(self, batch_id: str, service_id: str, **kwargs: Any) -> dict[str, Any]:
        return self.mirror_store.query_service_telemetry(batch_id, service_id, **kwargs)

    def mirror_global_topology(self, batch_id: str) -> dict[str, Any]:
        return self.mirror_store.get_global_topology(batch_id)

    def mirror_node_topology(self, batch_id: str, node_id: str) -> dict[str, Any]:
        return self.mirror_store.get_node_topology(batch_id, node_id)

    def mirror_topology_changes(self, batch_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self.mirror_store.list_topology_changes(batch_id, **kwargs)

    def mirror_events(self, batch_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self.mirror_store.list_events(batch_id, **kwargs)

    def mirror_linked_experiments(self, batch_id: str, **kwargs: Any) -> list[dict[str, Any]]:
        return self.mirror_store.list_linked_experiments(batch_id, **kwargs)

    def compare_mirror_batches(self, left_id: str, right_id: str) -> dict[str, Any]:
        return self.mirror_store.compare_snapshots(left_id, right_id)

    def update_mirror_batch(
        self, batch_id: str, *, display_name: str | None = None, notes: str | None = None
    ) -> dict[str, Any]:
        return self.mirror_store.update_snapshot_meta(batch_id, display_name=display_name, notes=notes)

    def _list_active_export_scopes(self) -> list[dict[str, Any]]:
        with self._lock:
            scopes = [dict(s) for s in self._active_export_scopes.values()]
            for rec in self._exports.values():
                if str(rec.get("status") or "").lower() in ("running", "pending", "queued"):
                    sc = rec.get("scope")
                    if isinstance(sc, Mapping):
                        scopes.append(dict(sc))
        return scopes

    def _sync_expired_export_cache(self, export_id: str, updated_payload: Mapping[str, Any]) -> None:
        with self._lock:
            updated = dict(updated_payload)
            updated.pop("download_url", None)
            updated["status"] = "expired"
            updated["archive_path"] = ""
            self._exports[export_id] = updated
            self._prune_cache_locked(self._exports, self._max_cached_exports)

    def expire_missing_mirror_export(self, export_id: str, *, reason: str = "missing_archive_file") -> dict[str, Any]:
        """Atomically transition a completed export whose archive file vanished on disk to `expired`."""
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._lock:
            cur = dict(self._exports.get(export_id) or self.repo.get_export(export_id) or {"export_id": export_id})
            if str(cur.get("status") or "").strip().lower() in ("running", "pending", "queued"):
                return dict(cur)
            cur["export_id"] = export_id
            cur["status"] = "expired"
            cur["stage"] = "expired"
            cur["stage_label"] = "归档已过期回收"
            cur["archive_path"] = ""
            cur["expired_at"] = now_iso
            cur["expired_reason"] = reason
            cur.pop("download_url", None)
            self._exports[export_id] = cur
            self._prune_cache_locked(self._exports, self._max_cached_exports)
            self._persist_export(export_id, cur)
            return dict(cur)

    def run_storage_gc(
        self,
        *,
        dry_run: bool = False,
        force: bool = False,
        now_epoch: float | None = None,
        policy_override: StorageRetentionPolicy | None = None,
        emit_event: bool = False,
    ) -> dict[str, Any]:
        report = self.storage_gc.run_once(
            dry_run=dry_run,
            force=force,
            now_epoch=now_epoch,
            policy_override=policy_override,
        )
        payload = report.to_dict()
        if emit_event and (report.total_reclaimed_bytes > 0 or report.exports_expired > 0 or report.low_disk_warning):
            self._publish_event({"type": "storage_gc_completed", **payload})
        return payload

    def get_storage_lifecycle_status(self, *, now_epoch: float | None = None) -> dict[str, Any]:
        return self.storage_gc.inspect_status(now_epoch=now_epoch)
