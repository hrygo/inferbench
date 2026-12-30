"""Storage ports: cohesive repository sub-protocols (ISP) and ArtifactStorePort."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Iterable, Protocol

from inferbench.domain.models import (
    AuditEvent,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    Lease,
    Node,
    RequestTraceRecord,
    Run,
    RunStage,
    TelemetrySample,
)
from inferbench.domain.observability import ObservabilityEvent, RunProgressSample
from inferbench.domain.upgrade import UpgradeNodeTask, UpgradeRollout


class NodeRepoPort(Protocol):
    """Node inventory persistence on the control plane."""

    def upsert_node(self, node: Node) -> Node: ...
    def get_node(self, node_id: str) -> Node | None: ...
    def list_nodes(self) -> list[Node]: ...
    def delete_node(self, node_id: str) -> bool: ...
    def acquire_node_draining_rollout(self, node_id: str, rollout_id: str) -> bool: ...
    def release_node_draining_rollout(self, node_id: str, rollout_id: str) -> bool: ...


class UpgradeRepoPort(Protocol):
    """Persistent OTA rollout batches and node attempts."""

    def create_upgrade_rollout(
        self,
        rollout: UpgradeRollout,
        tasks: Iterable[UpgradeNodeTask],
    ) -> UpgradeRollout: ...
    def get_upgrade_rollout(self, rollout_id: str) -> UpgradeRollout | None: ...
    def get_upgrade_rollout_by_idempotency_key(self, key: str) -> UpgradeRollout | None: ...
    def list_upgrade_rollouts(self, *, limit: int = 50, offset: int = 0) -> list[UpgradeRollout]: ...
    def list_upgrade_rollouts_by_status(self, statuses: Iterable[str]) -> list[UpgradeRollout]: ...
    def update_upgrade_rollout(
        self,
        rollout_id: str,
        *,
        status: str | None = None,
        updated_at: str,
        finished_at: str | None = None,
        summary: Mapping[str, Any] | None = None,
    ) -> UpgradeRollout: ...
    def list_upgrade_node_tasks(self, rollout_id: str) -> list[UpgradeNodeTask]: ...
    def get_upgrade_node_task(self, rollout_id: str, node_id: str) -> UpgradeNodeTask | None: ...
    def upsert_upgrade_node_task(self, task: UpgradeNodeTask) -> UpgradeNodeTask: ...
    def find_active_upgrade_rollout_for_node(self, node_id: str) -> UpgradeRollout | None: ...


class ExperimentPlanRepoPort(Protocol):
    """Experiment lifecycle and immutable plan persistence."""

    def create_experiment(self, exp: Experiment, plan: ExperimentPlan) -> Experiment: ...
    def append_plan(self, plan: ExperimentPlan, *, expected_experiment_version: int) -> ExperimentPlan: ...
    def get_experiment(self, experiment_id: str) -> Experiment | None: ...
    def list_experiments(
        self,
        *,
        status: ExperimentStatus | None = None,
        origin: str | None = None,
    ) -> list[Experiment]: ...
    def get_latest_plan(self, experiment_id: str) -> ExperimentPlan | None: ...
    def transition_experiment(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        new_status: ExperimentStatus,
        confirmed_at: str | None = None,
        finished_at: str | None = None,
    ) -> Experiment: ...


class RunRepoPort(Protocol):
    """Run execution and per-stage state persistence."""

    def create_run(self, run: Run) -> Run: ...
    def get_run(self, run_id: str) -> Run | None: ...
    def get_run_by_idempotency_key(self, idempotency_key: str) -> Run | None: ...
    def list_runs(
        self,
        *,
        experiment_ids: tuple[str, ...] = (),
        since: str | None = None,
        until: str | None = None,
    ) -> list[Run]: ...
    def finish_run(
        self,
        run_id: str,
        *,
        status: ExperimentStatus,
        summary: dict[str, Any],
        ended_at: str,
    ) -> Run: ...

    def upsert_run_stage(self, stage: RunStage) -> RunStage: ...
    def list_run_stages(self, run_id: str) -> list[RunStage]: ...
    def list_run_ids_by_nodes(
        self,
        run_ids: tuple[str, ...],
        node_ids: tuple[str, ...],
    ) -> set[str]: ...


class LeaseRepoPort(Protocol):
    """Exclusive per-node execution lease persistence."""

    def acquire_lease(self, lease: Lease) -> Lease: ...
    def get_lease(self, node_id: str) -> Lease | None: ...
    def release_lease(self, node_id: str, *, run_id: str) -> bool: ...
    def purge_expired_leases(self, now_iso: str) -> int: ...


class AuditRepoPort(Protocol):
    """Append-only control-plane audit event persistence."""

    def append_audit_event(self, event: AuditEvent) -> None: ...
    def list_audit_events(self, *, target_id: str | None = None, limit: int = 100) -> list[AuditEvent]: ...


class JobExportRepoPort(Protocol):
    """Asynchronous job and export bundle record persistence."""

    def upsert_job(self, job_id: str, record: dict[str, Any], *, updated_at: str) -> None: ...
    def get_job(self, job_id: str) -> dict[str, Any] | None: ...
    def list_jobs(self, *, status: str | None = None) -> list[dict[str, Any]]: ...
    def upsert_export(self, export_id: str, record: dict[str, Any], *, updated_at: str) -> None: ...
    def get_export(self, export_id: str) -> dict[str, Any] | None: ...
    def list_exports(self, *, status: str | None = None) -> list[dict[str, Any]]: ...


class TopologyRepoPort(Protocol):
    """Mutable node topology snapshots, bounded revision history, and change events."""

    def upsert_node_topology(
        self,
        node_id: str,
        *,
        schema_version: str,
        revision_no: int,
        fingerprint: str,
        collected_at: str,
        received_at: str,
        snapshot: dict[str, Any],
        summary: dict[str, Any],
    ) -> None: ...

    def get_node_topology(self, node_id: str) -> dict[str, Any] | None: ...
    def list_node_topologies(self) -> list[dict[str, Any]]: ...

    def append_topology_revision(
        self,
        revision_id: str,
        node_id: str,
        *,
        revision_no: int,
        fingerprint: str,
        collected_at: str,
        received_at: str,
        diff_summary: dict[str, Any],
        snapshot: dict[str, Any],
        keep_latest: int = 30,
    ) -> None: ...

    def list_topology_revisions(self, node_id: str, *, limit: int = 20) -> list[dict[str, Any]]: ...

    def append_topology_change_events(
        self,
        events: list[dict[str, Any]],
        *,
        keep_latest: int = 500,
    ) -> None: ...

    def list_topology_change_events(
        self,
        *,
        node_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...


class ExperimentRepoPort(
    NodeRepoPort,
    UpgradeRepoPort,
    ExperimentPlanRepoPort,
    RunRepoPort,
    LeaseRepoPort,
    AuditRepoPort,
    JobExportRepoPort,
    TopologyRepoPort,
    Protocol,
):
    """Composite transactional metadata repository on the control plane."""


class ArtifactStorePort(Protocol):
    """Immutable run artifact store (plan.json, result_summary.json, .jsonl.gz traces & telemetry)."""

    def init_run_dir(self, experiment_id: str, run_id: str) -> Path: ...
    def write_json(self, run_dir: Path, relative_name: str, payload: dict[str, Any]) -> Path: ...
    def append_request_traces(self, run_dir: Path, records: Iterable[RequestTraceRecord]) -> Path: ...
    def append_telemetry(self, run_dir: Path, samples: Iterable[TelemetrySample]) -> Path: ...
    def read_telemetry(self, run_dir: Path) -> list[TelemetrySample]: ...
    def write_raw_bytes(self, run_dir: Path, relative_name: str, data: bytes) -> Path: ...
    def list_run_files(self, run_dir: Path) -> list[Path]: ...


class EvidenceBlobPort(Protocol):
    """Quarantine raw inputs and store sanitized, content-addressed evidence bytes."""

    def quarantine_bytes(self, data: bytes) -> Path: ...

    def put_sanitized(
        self,
        data: bytes,
        *,
        media_type: str,
        redaction_policy_version: str,
    ) -> Mapping[str, Any]: ...

    def read(self, sha256: str) -> bytes: ...

    def verify_manifest(self, path: Path) -> list[str]: ...


class EvidenceRepositoryPort(Protocol):
    """Narrow persistence boundary for warehouse facts and sealed revisions."""

    def migrate(self) -> None: ...

    def register_batch(self, record: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def ingest_round(self, record: Mapping[str, Any], artifacts: Iterable[Mapping[str, Any]]) -> Mapping[str, Any]: ...

    def record_perf_stage(self, record: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def record_intel_result(self, record: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def seal_revision(self, record: Mapping[str, Any], arms: Iterable[Mapping[str, Any]]) -> Mapping[str, Any]: ...

    def backup_to(self, target: Path) -> Path: ...


class NodeTelemetryRepoPort(Protocol):
    """Node-level raw/rollup time-series telemetry and hot runtime snapshot persistence."""

    def insert_node_samples(
        self,
        samples: Iterable[tuple[TelemetrySample, Mapping[str, Any]]],
    ) -> int: ...

    def upsert_node_snapshot(
        self,
        node_id: str,
        *,
        ts_ns: int | None = None,
        updated_at: str | None = None,
        source_mode: str | None = None,
        active_run_id: str | None = None,
        sample: Mapping[str, Any] | None = None,
        processes: Iterable[Mapping[str, Any]] | None = None,
        models: Iterable[Mapping[str, Any]] | None = None,
        sampler_status: Mapping[str, Any] | None = None,
        last_synced_ts_ns: int | None = None,
        health_summary: Mapping[str, Any] | None = None,
    ) -> None: ...

    def upsert_node_snapshots_batch(
        self,
        items: Sequence[Mapping[str, Any]],
    ) -> int: ...

    def get_node_snapshot(self, node_id: str) -> dict[str, Any] | None: ...

    def list_node_snapshots(self) -> list[dict[str, Any]]: ...

    def delete_node_snapshot(self, node_id: str) -> None: ...

    def query_node_telemetry(
        self,
        node_id: str,
        *,
        since_ts_ns: int,
        until_ts_ns: int | None = None,
        granularity: str = "auto",
        limit: int = 240,
    ) -> dict[str, Any]: ...

    def run_rollup_and_retention(
        self,
        *,
        now_ns: int | None = None,
        raw_idle_ttl_sec: int = 72 * 3600,
        raw_exp_ttl_sec: int = 14 * 86400,
        rollup_1m_ttl_sec: int = 30 * 86400,
        rollup_15m_ttl_sec: int = 90 * 86400,
        progress_ttl_sec: int = 30 * 86400,
        event_ttl_sec: int = 90 * 86400,
    ) -> dict[str, int]: ...


class RunObservabilityRepoPort(Protocol):
    """In-experiment loadgen progress and run-scoped hardware/engine time-series queries."""

    def insert_run_progress(self, sample: RunProgressSample) -> None: ...

    def query_run_progress(
        self,
        run_id: str,
        *,
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        limit: int = 240,
    ) -> list[dict[str, Any]]: ...

    def query_run_telemetry(
        self,
        run_id: str,
        *,
        node_ids: tuple[str, ...] = (),
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        limit: int = 240,
    ) -> list[dict[str, Any]]: ...


class ObservabilityEventRepoPort(Protocol):
    """Unified timeline annotations and threshold alert persistence."""

    def append_observability_events(self, events: Iterable[ObservabilityEvent]) -> int: ...

    def query_observability_events(
        self,
        *,
        node_id: str | None = None,
        run_id: str | None = None,
        experiment_id: str | None = None,
        severity: str | None = None,
        since_ts_ns: int | None = None,
        until_ts_ns: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]: ...


class TelemetryStorePort(
    NodeTelemetryRepoPort,
    RunObservabilityRepoPort,
    ObservabilityEventRepoPort,
    Protocol,
):
    """Composite control-plane time-series store for fleet & experiment observability."""

    def close(self) -> None: ...


class StorageLifecycleRepoPort(Protocol):
    """Read/update metadata boundary for control-plane local file artifact lifecycle GC."""

    def list_known_node_identities(self) -> list[tuple[str, str]]: ...

    def collect_protected_runs(
        self,
        *,
        now_iso: str,
        extra_export_scopes: Sequence[Mapping[str, Any]] = (),
    ) -> tuple[Any, bool]: ...

    def list_local_run_records(self) -> list[dict[str, Any]]: ...

    def list_export_records(self) -> list[dict[str, Any]]: ...

    def mark_export_expired(
        self,
        export_id: str,
        *,
        now_iso: str,
        reason: str = "retention_expired",
    ) -> dict[str, Any] | None: ...

    def list_active_stage_references(self, *, now_iso: str) -> dict[str, set[str]]: ...
