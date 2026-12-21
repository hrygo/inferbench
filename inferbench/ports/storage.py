"""Storage ports: cohesive repository sub-protocols (ISP) and ArtifactStorePort."""

from __future__ import annotations

from collections.abc import Mapping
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


class NodeRepoPort(Protocol):
    """Node inventory persistence on the control plane."""

    def upsert_node(self, node: Node) -> Node: ...
    def get_node(self, node_id: str) -> Node | None: ...
    def list_nodes(self) -> list[Node]: ...
    def delete_node(self, node_id: str) -> bool: ...


class ExperimentPlanRepoPort(Protocol):
    """Experiment lifecycle and immutable plan persistence."""

    def create_experiment(self, exp: Experiment, plan: ExperimentPlan) -> Experiment: ...
    def get_experiment(self, experiment_id: str) -> Experiment | None: ...
    def list_experiments(self, *, status: ExperimentStatus | None = None) -> list[Experiment]: ...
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
    """Narrow Zone B persistence boundary for warehouse facts and sealed revisions."""

    def migrate(self) -> None: ...

    def register_batch(self, record: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def ingest_round(self, record: Mapping[str, Any], artifacts: Iterable[Mapping[str, Any]]) -> Mapping[str, Any]: ...

    def record_perf_stage(self, record: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def record_intel_result(self, record: Mapping[str, Any]) -> Mapping[str, Any]: ...

    def seal_revision(self, record: Mapping[str, Any], arms: Iterable[Mapping[str, Any]]) -> Mapping[str, Any]: ...

    def backup_to(self, target: Path) -> Path: ...
