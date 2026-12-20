"""SQLite WAL implementation of ExperimentRepoPort with single-writer lock & optimistic locking."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from inferbench.domain.models import (
    ActorKind,
    Arch,
    AuditEvent,
    ErrorEnvelope,
    ErrorLayer,
    Experiment,
    ExperimentPlan,
    ExperimentStatus,
    GateVerdict,
    Lease,
    LoadGenEngine,
    LoadMode,
    Node,
    NodeCapabilities,
    NodeStatus,
    Run,
    RunStage,
    StageSpec,
    StageStatus,
    Vendor,
)
from inferbench.domain.protocol import assert_experiment_transition

_MIGRATION_001 = Path(__file__).resolve().parent / "migrations" / "001_init.sql"


class OptimisticLockError(RuntimeError):
    """Raised when resource_version / If-Match does not match current experiment state."""


class LeaseConflictError(RuntimeError):
    """Raised when a target node already holds an active lease for a different run."""


class SqliteExperimentRepo:
    """Thread-safe SQLite WAL repository implementing ExperimentRepoPort."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self._db_path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        ddl = _MIGRATION_001.read_text(encoding="utf-8")
        with self._write_lock, self._connect() as conn:
            conn.executescript(ddl)

    # --- Nodes ---

    def upsert_node(self, node: Node) -> Node:
        caps_json = json.dumps(node.capabilities.to_dict() if node.capabilities else {}, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO nodes (
                    node_id, hostname, host_ip, agent_port, arch, vendor, card_count,
                    capabilities_json, protocol_version, agent_version, clock_skew_ms, last_seen_at, status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    hostname = excluded.hostname,
                    host_ip = excluded.host_ip,
                    agent_port = excluded.agent_port,
                    arch = excluded.arch,
                    vendor = excluded.vendor,
                    card_count = excluded.card_count,
                    capabilities_json = excluded.capabilities_json,
                    protocol_version = excluded.protocol_version,
                    agent_version = excluded.agent_version,
                    clock_skew_ms = excluded.clock_skew_ms,
                    last_seen_at = excluded.last_seen_at,
                    status = excluded.status
                """,
                (
                    node.node_id,
                    node.hostname,
                    node.host_ip,
                    node.agent_port,
                    node.arch.value,
                    node.vendor.value,
                    node.card_count,
                    caps_json,
                    node.protocol_version,
                    node.agent_version,
                    node.clock_skew_ms,
                    node.last_seen_at,
                    node.status.value,
                ),
            )
        return node

    def get_node(self, node_id: str) -> Node | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM nodes WHERE node_id = ?", (node_id,)).fetchone()
        return self._row_to_node(row) if row else None

    def list_nodes(self) -> list[Node]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM nodes ORDER BY node_id ASC").fetchall()
        return [self._row_to_node(r) for r in rows]

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> Node:
        caps_raw = json.loads(row["capabilities_json"] or "{}")
        caps = None
        if caps_raw:
            caps = NodeCapabilities(
                arch=Arch(caps_raw.get("arch", row["arch"])),
                vendor=Vendor(caps_raw.get("vendor", row["vendor"])),
                card_model=str(caps_raw.get("card_model", "")),
                card_count=int(caps_raw.get("card_count", row["card_count"])),
                hbm_per_card_gib=float(caps_raw.get("hbm_per_card_gib", 0.0)),
                host_ram_gib=float(caps_raw.get("host_ram_gib", 0.0)),
                cpu_cores=int(caps_raw.get("cpu_cores", 0)),
                driver_cli=str(caps_raw.get("driver_cli", "")),
                external_runners=tuple(str(x) for x in caps_raw.get("external_runners", ())),
                external_runner_versions={
                    str(k): str(v) for k, v in dict(caps_raw.get("external_runner_versions") or {}).items()
                },
                listening_ports=tuple(int(x) for x in caps_raw.get("listening_ports", ())),
            )
        return Node(
            node_id=row["node_id"],
            hostname=row["hostname"],
            host_ip=row["host_ip"],
            agent_port=int(row["agent_port"]),
            arch=Arch(row["arch"]),
            vendor=Vendor(row["vendor"]),
            card_count=int(row["card_count"]),
            capabilities=caps,
            protocol_version=row["protocol_version"],
            agent_version=row["agent_version"],
            clock_skew_ms=float(row["clock_skew_ms"]),
            last_seen_at=row["last_seen_at"],
            status=NodeStatus(row["status"]),
        )

    # --- Experiments & Plans ---

    def create_experiment(self, exp: Experiment, plan: ExperimentPlan) -> Experiment:
        plan_json = json.dumps(plan.to_dict(), ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO experiments (
                    experiment_id, name, description, created_by, status,
                    resource_version, created_at, confirmed_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exp.experiment_id,
                    exp.name,
                    exp.description,
                    exp.created_by.value,
                    exp.status.value,
                    exp.resource_version,
                    exp.created_at,
                    exp.confirmed_at,
                    exp.finished_at,
                ),
            )
            conn.execute(
                """
                INSERT INTO experiment_plans (
                    plan_id, experiment_id, plan_version, plan_json,
                    estimated_duration_sec, checksum_sha256, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    plan.plan_id,
                    plan.experiment_id,
                    plan.plan_version,
                    plan_json,
                    plan.estimated_duration_sec,
                    plan.checksum_sha256,
                    plan.created_at,
                ),
            )
        return exp

    def get_experiment(self, experiment_id: str) -> Experiment | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
            ).fetchone()
        return self._row_to_experiment(row) if row else None

    def list_experiments(self, *, status: ExperimentStatus | None = None) -> list[Experiment]:
        with self._connect() as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM experiments WHERE status = ? ORDER BY created_at DESC",
                    (status.value,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM experiments ORDER BY created_at DESC").fetchall()
        return [self._row_to_experiment(r) for r in rows]

    def get_latest_plan(self, experiment_id: str) -> ExperimentPlan | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM experiment_plans
                WHERE experiment_id = ?
                ORDER BY plan_version DESC LIMIT 1
                """,
                (experiment_id,),
            ).fetchone()
        if not row:
            return None
        data = json.loads(row["plan_json"])
        stages = tuple(
            StageSpec(
                seq_no=int(s["seq_no"]),
                stage_name=str(s["stage_name"]),
                node_id=str(s["node_id"]),
                profile=str(s["profile"]),
                load_mode=LoadMode(s.get("load_mode", "remote")),
                engine=LoadGenEngine(s.get("engine", "httpx")),
                target_urls=tuple(s.get("target_urls", ())),
                model=str(s.get("model", "DeepSeek-V4-Flash")),
                concurrency=int(s.get("concurrency", 10)),
                num_requests=int(s.get("num_requests", 30)),
                prompt_tokens=int(s.get("prompt_tokens", 4096)),
                max_tokens=int(s.get("max_tokens", 256)),
                extra_params=dict(s.get("extra_params", {})),
                estimated_duration_sec=int(s.get("estimated_duration_sec", 120)),
            )
            for s in data.get("stages", ())
        )
        return ExperimentPlan(
            plan_id=row["plan_id"],
            experiment_id=row["experiment_id"],
            plan_version=int(row["plan_version"]),
            stages=stages,
            estimated_duration_sec=int(row["estimated_duration_sec"]),
            checksum_sha256=row["checksum_sha256"],
            created_at=row["created_at"],
            notes=str(data.get("notes", "")),
        )

    def transition_experiment(
        self,
        experiment_id: str,
        *,
        expected_version: int,
        new_status: ExperimentStatus,
        confirmed_at: str | None = None,
        finished_at: str | None = None,
    ) -> Experiment:
        with self._write_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
            ).fetchone()
            if not row:
                raise KeyError(f"Experiment not found: {experiment_id}")
            current = self._row_to_experiment(row)
            if current.resource_version != expected_version:
                raise OptimisticLockError(
                    f"Version mismatch for {experiment_id}: expected={expected_version}, actual={current.resource_version}"
                )
            assert_experiment_transition(current.status, new_status)
            next_version = current.resource_version + 1
            eff_confirmed = confirmed_at if confirmed_at is not None else current.confirmed_at
            eff_finished = finished_at if finished_at is not None else current.finished_at
            cur = conn.execute(
                """
                UPDATE experiments
                SET status = ?, resource_version = ?, confirmed_at = ?, finished_at = ?
                WHERE experiment_id = ? AND resource_version = ?
                """,
                (
                    new_status.value,
                    next_version,
                    eff_confirmed,
                    eff_finished,
                    experiment_id,
                    expected_version,
                ),
            )
            if cur.rowcount != 1:
                raise OptimisticLockError(f"Concurrent modification on {experiment_id}")
            updated = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
            ).fetchone()
        return self._row_to_experiment(updated)

    @staticmethod
    def _row_to_experiment(row: sqlite3.Row) -> Experiment:
        return Experiment(
            experiment_id=row["experiment_id"],
            name=row["name"],
            description=row["description"],
            created_by=ActorKind(row["created_by"]),
            status=ExperimentStatus(row["status"]),
            resource_version=int(row["resource_version"]),
            created_at=row["created_at"],
            confirmed_at=row["confirmed_at"],
            finished_at=row["finished_at"],
        )

    # --- Runs & Stages ---

    def create_run(self, run: Run) -> Run:
        summary_json = json.dumps(run.summary, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (
                    run_id, experiment_id, plan_id, idempotency_key, load_mode,
                    engine, status, artifact_dir, summary_json, started_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run.run_id,
                    run.experiment_id,
                    run.plan_id,
                    run.idempotency_key,
                    run.load_mode.value,
                    run.engine.value,
                    run.status.value,
                    run.artifact_dir,
                    summary_json,
                    run.started_at,
                    run.ended_at,
                ),
            )
        return run

    def get_run(self, run_id: str) -> Run | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._row_to_run(row) if row else None

    def get_run_by_idempotency_key(self, idempotency_key: str) -> Run | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE idempotency_key = ?", (idempotency_key,)
            ).fetchone()
        return self._row_to_run(row) if row else None

    def list_runs(
        self,
        *,
        experiment_ids: tuple[str, ...] = (),
        since: str | None = None,
        until: str | None = None,
    ) -> list[Run]:
        clauses: list[str] = []
        params: list[Any] = []
        if experiment_ids:
            placeholders = ",".join("?" for _ in experiment_ids)
            clauses.append(f"experiment_id IN ({placeholders})")
            params.extend(experiment_ids)
        if since:
            clauses.append("started_at >= ?")
            params.append(since)
        if until:
            clauses.append("started_at <= ?")
            params.append(until)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM runs {where} ORDER BY started_at ASC", params
            ).fetchall()
        return [self._row_to_run(r) for r in rows]

    def finish_run(
        self,
        run_id: str,
        *,
        status: ExperimentStatus,
        summary: dict[str, Any],
        ended_at: str,
    ) -> Run:
        summary_json = json.dumps(summary, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
            if not row:
                raise KeyError(f"Run not found: {run_id}")
            if row["ended_at"] is not None:
                raise RuntimeError(f"Run {run_id} is immutable once finished")
            conn.execute(
                "UPDATE runs SET status = ?, summary_json = ?, ended_at = ? WHERE run_id = ?",
                (status.value, summary_json, ended_at, run_id),
            )
            updated = conn.execute("SELECT * FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        return self._row_to_run(updated)

    @staticmethod
    def _row_to_run(row: sqlite3.Row) -> Run:
        return Run(
            run_id=row["run_id"],
            experiment_id=row["experiment_id"],
            plan_id=row["plan_id"],
            idempotency_key=row["idempotency_key"],
            load_mode=LoadMode(row["load_mode"]),
            engine=LoadGenEngine(row["engine"]),
            status=ExperimentStatus(row["status"]),
            artifact_dir=row["artifact_dir"],
            summary=json.loads(row["summary_json"] or "{}"),
            started_at=row["started_at"],
            ended_at=row["ended_at"],
        )

    def upsert_run_stage(self, stage: RunStage) -> RunStage:
        metrics_json = json.dumps(stage.metrics, ensure_ascii=False)
        error_json = json.dumps(stage.error.to_dict(), ensure_ascii=False) if stage.error else None
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO run_stages (
                    stage_id, run_id, seq_no, stage_name, node_id, status,
                    retry_count, gate_verdict, metrics_json, error_json, started_at, ended_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(stage_id) DO UPDATE SET
                    status = excluded.status,
                    retry_count = excluded.retry_count,
                    gate_verdict = excluded.gate_verdict,
                    metrics_json = excluded.metrics_json,
                    error_json = excluded.error_json,
                    started_at = excluded.started_at,
                    ended_at = excluded.ended_at
                """,
                (
                    stage.stage_id,
                    stage.run_id,
                    stage.seq_no,
                    stage.stage_name,
                    stage.node_id,
                    stage.status.value,
                    stage.retry_count,
                    stage.gate_verdict.value,
                    metrics_json,
                    error_json,
                    stage.started_at,
                    stage.ended_at,
                ),
            )
        return stage

    def list_run_stages(self, run_id: str) -> list[RunStage]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM run_stages WHERE run_id = ? ORDER BY seq_no ASC", (run_id,)
            ).fetchall()
        out: list[RunStage] = []
        for r in rows:
            err = None
            if r["error_json"]:
                ed = json.loads(r["error_json"])
                err = ErrorEnvelope(
                    layer=ErrorLayer(ed["layer"]),
                    code=ed["code"],
                    message=ed["message"],
                    retryable=bool(ed.get("retryable", False)),
                    hint=str(ed.get("hint", "")),
                    trace_id=str(ed.get("trace_id", "")),
                )
            out.append(
                RunStage(
                    stage_id=r["stage_id"],
                    run_id=r["run_id"],
                    seq_no=int(r["seq_no"]),
                    stage_name=r["stage_name"],
                    node_id=r["node_id"],
                    status=StageStatus(r["status"]),
                    retry_count=int(r["retry_count"]),
                    gate_verdict=GateVerdict(r["gate_verdict"]),
                    metrics=json.loads(r["metrics_json"] or "{}"),
                    error=err,
                    started_at=r["started_at"],
                    ended_at=r["ended_at"],
                )
            )
        return out

    # --- Exclusive Node Leases ---

    def acquire_lease(self, lease: Lease) -> Lease:
        with self._write_lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT * FROM leases WHERE node_id = ?", (lease.node_id,)
            ).fetchone()
            if existing:
                # Allow idempotent re-acquire / renewal by same run_id or expired lease takeover
                if existing["run_id"] != lease.run_id and existing["expires_at"] > lease.acquired_at:
                    raise LeaseConflictError(
                        f"Node {lease.node_id} is leased by run {existing['run_id']} until {existing['expires_at']}"
                    )
            conn.execute(
                """
                INSERT INTO leases (node_id, run_id, idempotency_key, holder, acquired_at, expires_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    run_id = excluded.run_id,
                    idempotency_key = excluded.idempotency_key,
                    holder = excluded.holder,
                    acquired_at = excluded.acquired_at,
                    expires_at = excluded.expires_at
                """,
                (
                    lease.node_id,
                    lease.run_id,
                    lease.idempotency_key,
                    lease.holder,
                    lease.acquired_at,
                    lease.expires_at,
                ),
            )
        return lease

    def get_lease(self, node_id: str) -> Lease | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM leases WHERE node_id = ?", (node_id,)).fetchone()
        if not row:
            return None
        return Lease(
            node_id=row["node_id"],
            run_id=row["run_id"],
            idempotency_key=row["idempotency_key"],
            holder=row["holder"],
            acquired_at=row["acquired_at"],
            expires_at=row["expires_at"],
        )

    def release_lease(self, node_id: str, *, run_id: str) -> bool:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM leases WHERE node_id = ? AND run_id = ?", (node_id, run_id)
            )
            return cur.rowcount > 0

    def purge_expired_leases(self, now_iso: str) -> int:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM leases WHERE expires_at <= ?", (now_iso,))
            return cur.rowcount

    # --- Audit Events ---

    def append_audit_event(self, event: AuditEvent) -> None:
        detail_json = json.dumps(event.detail, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO audit_events (
                    event_id, ts, actor, action, target_type, target_id,
                    idempotency_key, outcome, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event.event_id,
                    event.ts,
                    event.actor.value,
                    event.action,
                    event.target_type,
                    event.target_id,
                    event.idempotency_key,
                    event.outcome,
                    detail_json,
                ),
            )

    def list_audit_events(self, *, target_id: str | None = None, limit: int = 100) -> list[AuditEvent]:
        with self._connect() as conn:
            if target_id:
                rows = conn.execute(
                    "SELECT * FROM audit_events WHERE target_id = ? ORDER BY ts DESC LIMIT ?",
                    (target_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM audit_events ORDER BY ts DESC LIMIT ?", (limit,)
                ).fetchall()
        return [
            AuditEvent(
                event_id=r["event_id"],
                ts=r["ts"],
                actor=ActorKind(r["actor"]),
                action=r["action"],
                target_type=r["target_type"],
                target_id=r["target_id"],
                idempotency_key=r["idempotency_key"],
                outcome=r["outcome"],
                detail=json.loads(r["detail_json"] or "{}"),
            )
            for r in rows
        ]

    # --- Persistent Control Plane Jobs & Exports ---

    def upsert_job(self, job_id: str, record: dict[str, Any], *, updated_at: str) -> None:
        payload_json = json.dumps(record, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO control_jobs (job_id, experiment_id, idempotency_key, status, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    status = excluded.status,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    job_id,
                    str(record.get("experiment_id", "")),
                    str(record.get("idempotency_key", "")),
                    str(record.get("status", "running")),
                    payload_json,
                    updated_at,
                ),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT payload_json FROM control_jobs WHERE job_id = ?", (job_id,)).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def list_jobs(self, *, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT payload_json FROM control_jobs"
        params: tuple[str, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY updated_at ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def upsert_export(self, export_id: str, record: dict[str, Any], *, updated_at: str) -> None:
        payload_json = json.dumps(record, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO control_exports (export_id, status, payload_json, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(export_id) DO UPDATE SET
                    status = excluded.status,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    export_id,
                    str(record.get("status", "running")),
                    payload_json,
                    updated_at,
                ),
            )

    def get_export(self, export_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT payload_json FROM control_exports WHERE export_id = ?", (export_id,)
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def list_exports(self, *, status: str | None = None) -> list[dict[str, Any]]:
        query = "SELECT payload_json FROM control_exports"
        params: tuple[str, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY updated_at ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]
