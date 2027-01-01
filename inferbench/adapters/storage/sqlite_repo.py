"""SQLite WAL implementation of ExperimentRepoPort with single-writer lock & optimistic locking."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping

from inferbench.domain.models import (
    ActorKind,
    Arch,
    AuditEvent,
    ErrorEnvelope,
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
from inferbench.domain.upgrade import UpgradeNodeTask, UpgradeRollout
from inferbench.ports.errors import (
    LeaseConflictError,
    NodeUpgradeBusyError,
    OptimisticLockError,
)


def _lease_ts(value: Any) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("lease timestamp must be an ISO-8601 string")
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise ValueError("lease timestamp is not valid ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ValueError("lease timestamp must include a timezone")
    return parsed.astimezone(timezone.utc)


def _lease_iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def _validated_lease_window(lease: Lease) -> None:
    acquired = _lease_ts(lease.acquired_at)
    expires = _lease_ts(lease.expires_at)
    if expires <= acquired:
        raise ValueError("lease expires_at must be after acquired_at")

_MIGRATION_001 = Path(__file__).resolve().parent / "migrations" / "001_init.sql"
_MIGRATION_004 = Path(__file__).resolve().parent / "migrations" / "004_inference_services.sql"
_MIGRATION_005 = Path(__file__).resolve().parent / "migrations" / "005_inference_service_routing_fields.sql"
_MIGRATION_006 = Path(__file__).resolve().parent / "migrations" / "006_multi_arm_studies.sql"
_MIGRATION_007 = Path(__file__).resolve().parent / "migrations" / "007_upgrade_rollouts.sql"
_MIGRATION_008 = Path(__file__).resolve().parent / "migrations" / "008_mirror_batches_and_instance_metrics.sql"


class SqliteExperimentRepo:
    """Thread-safe SQLite WAL repository implementing ExperimentRepoPort."""

    def __init__(self, db_path: Path | str) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.RLock()
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def write_lock(self) -> threading.RLock:
        """Expose the shared re-entrant write lock for transactionally composed repos."""
        return self._write_lock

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
        ddl_004 = _MIGRATION_004.read_text(encoding="utf-8") if _MIGRATION_004.exists() else ""
        ddl_006 = _MIGRATION_006.read_text(encoding="utf-8") if _MIGRATION_006.exists() else ""
        ddl_007 = _MIGRATION_007.read_text(encoding="utf-8") if _MIGRATION_007.exists() else ""
        ddl_008 = _MIGRATION_008.read_text(encoding="utf-8") if _MIGRATION_008.exists() else ""
        with self._write_lock, self._connect() as conn:
            conn.executescript(ddl)
            if ddl_004:
                conn.executescript(ddl_004)
            if ddl_006:
                conn.executescript(ddl_006)
            if ddl_007:
                conn.executescript(ddl_007)
            if ddl_008:
                from inferbench.adapters.storage.mirror_stage_repo import ensure_offline_snapshots_v2_columns

                ensure_offline_snapshots_v2_columns(conn)
                conn.executescript(ddl_008)
            cols = {str(row["name"]) for row in conn.execute("PRAGMA table_info(inference_services)").fetchall()}
            if "dp_routing_owner" not in cols and _MIGRATION_005.exists():
                conn.executescript(_MIGRATION_005.read_text(encoding="utf-8"))
            # Existing single-file control-plane databases predate the lightweight
            # owner/lock metadata. Additive ALTERs keep upgrades in place.
            self._ensure_column(conn, "experiments", "owner_name", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "experiments", "origin", "TEXT NOT NULL DEFAULT 'local'")
            self._ensure_column(conn, "experiments", "import_meta_json", "TEXT NOT NULL DEFAULT '{}'")
            self._ensure_column(conn, "leases", "owner_name", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "leases", "experiment_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "control_jobs", "study_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "nodes", "draining_rollout_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "studies", "origin", "TEXT NOT NULL DEFAULT 'local'")
            self._ensure_column(conn, "studies", "mirror_batch_id", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "studies", "gate_opened_at", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column(conn, "studies", "auto_resume_if_idle", "INTEGER NOT NULL DEFAULT 0")
            self._ensure_column(conn, "studies", "scoring_policy_json", "TEXT NOT NULL DEFAULT ''")

    @staticmethod
    def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl: str) -> None:
        columns = {str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")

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

    def delete_node(self, node_id: str) -> bool:
        with self._write_lock, self._connect() as conn:
            conn.execute("DELETE FROM node_topology_snapshots WHERE node_id = ?", (node_id,))
            conn.execute("DELETE FROM plan_targets WHERE node_id = ?", (node_id,))
            cur = conn.execute("DELETE FROM nodes WHERE node_id = ?", (node_id,))
            return cur.rowcount > 0

    def delete_imported_for_mirror_batch(self, batch_id: str) -> list[str]:
        """Cascade-delete read-only imported experiments/runs linked to one deleted mirror batch."""
        with self._write_lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT experiment_id, import_meta_json FROM experiments WHERE origin = 'imported'"
            ).fetchall()
            matched: list[str] = []
            for row in rows:
                try:
                    meta = json.loads(row["import_meta_json"] or "{}")
                except (TypeError, ValueError):
                    meta = {}
                if isinstance(meta, dict) and str(meta.get("mirror_batch_id") or "") == batch_id:
                    matched.append(str(row["experiment_id"]))
            for experiment_id in matched:
                conn.execute(
                    "DELETE FROM run_stages WHERE run_id IN (SELECT run_id FROM runs WHERE experiment_id = ?)",
                    (experiment_id,),
                )
                conn.execute("DELETE FROM runs WHERE experiment_id = ?", (experiment_id,))
                conn.execute("DELETE FROM plan_targets WHERE experiment_id = ?", (experiment_id,))
                conn.execute("DELETE FROM experiment_plans WHERE experiment_id = ?", (experiment_id,))
                conn.execute("DELETE FROM experiments WHERE experiment_id = ?", (experiment_id,))
        return matched

    def acquire_node_draining_rollout(self, node_id: str, rollout_id: str) -> bool:
        """Atomically reserve a node for draining by one rollout."""

        if not str(rollout_id or "").strip():
            raise ValueError("rollout_id is required")
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE nodes SET draining_rollout_id = ? "
                "WHERE node_id = ? AND draining_rollout_id = ''",
                (str(rollout_id), str(node_id)),
            )
            return cur.rowcount > 0

    def release_node_draining_rollout(self, node_id: str, rollout_id: str) -> bool:
        """Release only the matching draining reservation (conditional CAS)."""

        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE nodes SET draining_rollout_id = '' "
                "WHERE node_id = ? AND draining_rollout_id = ?",
                (str(node_id), str(rollout_id)),
            )
            return cur.rowcount > 0

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> Node:
        caps_raw = json.loads(row["capabilities_json"] or "{}")
        caps = None
        if caps_raw:
            caps = NodeCapabilities.from_dict(
                caps_raw,
                defaults={
                    "arch": row["arch"],
                    "vendor": row["vendor"],
                    "card_count": row["card_count"],
                },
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
            draining_rollout_id=str(row["draining_rollout_id"] or ""),
        )

    # --- Agent OTA upgrade rollouts ---

    @staticmethod
    def _row_to_upgrade_rollout(row: sqlite3.Row) -> UpgradeRollout:
        try:
            summary = json.loads(row["summary_json"] or "{}")
        except (TypeError, ValueError):
            summary = {}
        return UpgradeRollout(
            rollout_id=str(row["rollout_id"]),
            target_version=str(row["target_version"]),
            status=str(row["status"]),
            canary_first=bool(row["canary_first"]),
            max_concurrency=int(row["max_concurrency"]),
            busy_policy=str(row["busy_policy"]),
            drain_timeout_sec=int(row["drain_timeout_sec"]),
            failure_threshold=int(row["failure_threshold"]),
            allow_downgrade=bool(row["allow_downgrade"]),
            actor_name=str(row["actor_name"] or ""),
            created_at=str(row["created_at"] or ""),
            updated_at=str(row["updated_at"] or ""),
            finished_at=str(row["finished_at"]) if row["finished_at"] else None,
            summary=dict(summary) if isinstance(summary, dict) else {},
            idempotency_key=str(row["idempotency_key"] or ""),
            request_hash=str(row["request_hash"] or ""),
        )

    @staticmethod
    def _row_to_upgrade_node_task(row: sqlite3.Row) -> UpgradeNodeTask:
        return UpgradeNodeTask(
            task_id=str(row["task_id"]),
            rollout_id=str(row["rollout_id"]),
            node_id=str(row["node_id"]),
            upgrade_id=str(row["upgrade_id"] or ""),
            attempt_count=int(row["attempt_count"]),
            arch=str(row["arch"] or ""),
            from_version=str(row["from_version"] or ""),
            to_version=str(row["to_version"] or ""),
            package_name=str(row["package_name"] or ""),
            package_sha256=str(row["package_sha256"] or ""),
            status=str(row["status"]),
            phase_message=str(row["phase_message"] or ""),
            rolled_back=bool(row["rolled_back"]),
            output_tail=str(row["output_tail"] or ""),
            started_at=str(row["started_at"]) if row["started_at"] else None,
            updated_at=str(row["updated_at"] or ""),
            finished_at=str(row["finished_at"]) if row["finished_at"] else None,
        )

    def create_upgrade_rollout(
        self,
        rollout: UpgradeRollout,
        tasks: Any,
    ) -> UpgradeRollout:
        tasks = list(tasks)
        with self._write_lock, self._connect() as conn:
            # Serialize the cross-batch occupancy check and insert in one SQLite
            # write transaction, closing the application check/insert race.
            conn.execute("BEGIN IMMEDIATE")
            terminal = ("succeeded", "rolled_back", "skipped", "failed", "cancelled")
            placeholders = ",".join("?" for _ in terminal)
            for task in tasks:
                if str(task.status) in terminal:
                    continue
                active = conn.execute(
                    f"""
                    SELECT r.rollout_id
                    FROM upgrade_rollouts r
                    JOIN upgrade_node_tasks t ON t.rollout_id = r.rollout_id
                    WHERE t.node_id = ?
                      AND r.status IN ('running', 'paused', 'cancelling')
                      AND t.status NOT IN ({placeholders})
                    ORDER BY r.created_at ASC, r.rollout_id ASC
                    LIMIT 1
                    """,
                    (task.node_id, *terminal),
                ).fetchone()
                if active is not None:
                    raise NodeUpgradeBusyError(task.node_id, str(active["rollout_id"]))
            conn.execute(
                """
                INSERT INTO upgrade_rollouts (
                    rollout_id, idempotency_key, request_hash, target_version, status,
                    canary_first, max_concurrency, busy_policy, drain_timeout_sec,
                    failure_threshold, allow_downgrade, actor_name, created_at,
                    updated_at, finished_at, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rollout.rollout_id,
                    rollout.idempotency_key or None,
                    rollout.request_hash,
                    rollout.target_version,
                    rollout.status,
                    int(rollout.canary_first),
                    int(rollout.max_concurrency),
                    rollout.busy_policy,
                    int(rollout.drain_timeout_sec),
                    int(rollout.failure_threshold),
                    int(rollout.allow_downgrade),
                    rollout.actor_name,
                    rollout.created_at,
                    rollout.updated_at,
                    rollout.finished_at,
                    json.dumps(rollout.summary, ensure_ascii=False),
                ),
            )
            for task in tasks:
                conn.execute(
                    """
                    INSERT INTO upgrade_node_tasks (
                        task_id, rollout_id, node_id, upgrade_id, attempt_count,
                        arch, from_version, to_version, package_name, package_sha256,
                        status, phase_message, rolled_back, output_tail, started_at,
                        updated_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task.task_id,
                        task.rollout_id,
                        task.node_id,
                        task.upgrade_id,
                        int(task.attempt_count),
                        task.arch,
                        task.from_version,
                        task.to_version,
                        task.package_name,
                        task.package_sha256,
                        task.status,
                        task.phase_message,
                        int(task.rolled_back),
                        task.output_tail,
                        task.started_at,
                        task.updated_at,
                        task.finished_at,
                    ),
                )
        return rollout

    def get_upgrade_rollout(self, rollout_id: str) -> UpgradeRollout | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM upgrade_rollouts WHERE rollout_id = ?",
                (str(rollout_id),),
            ).fetchone()
        return self._row_to_upgrade_rollout(row) if row else None

    def get_upgrade_rollout_by_idempotency_key(self, key: str) -> UpgradeRollout | None:
        clean = str(key or "").strip()
        if not clean:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM upgrade_rollouts WHERE idempotency_key = ?",
                (clean,),
            ).fetchone()
        return self._row_to_upgrade_rollout(row) if row else None

    def list_upgrade_rollouts(self, *, limit: int = 50, offset: int = 0) -> list[UpgradeRollout]:
        safe_limit = max(1, min(500, int(limit)))
        safe_offset = max(0, int(offset))
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM upgrade_rollouts ORDER BY created_at DESC, rollout_id DESC LIMIT ? OFFSET ?",
                (safe_limit, safe_offset),
            ).fetchall()
        return [self._row_to_upgrade_rollout(row) for row in rows]

    def list_upgrade_rollouts_by_status(self, statuses: Any) -> list[UpgradeRollout]:
        wanted = sorted({str(item) for item in statuses if str(item)})
        if not wanted:
            return []
        placeholders = ",".join("?" for _ in wanted)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM upgrade_rollouts WHERE status IN ({placeholders}) "
                "ORDER BY created_at ASC, rollout_id ASC",
                tuple(wanted),
            ).fetchall()
        return [self._row_to_upgrade_rollout(row) for row in rows]

    def update_upgrade_rollout(
        self,
        rollout_id: str,
        *,
        status: str | None = None,
        updated_at: str,
        finished_at: str | None = None,
        summary: Mapping[str, Any] | None = None,
    ) -> UpgradeRollout:
        fields: list[str] = ["updated_at = ?"]
        values: list[Any] = [str(updated_at)]
        if status is not None:
            fields.append("status = ?")
            values.append(str(status))
        if finished_at is not None:
            fields.append("finished_at = ?")
            values.append(str(finished_at))
        if summary is not None:
            fields.append("summary_json = ?")
            values.append(json.dumps(dict(summary), ensure_ascii=False))
        values.append(str(rollout_id))
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                f"UPDATE upgrade_rollouts SET {', '.join(fields)} WHERE rollout_id = ?",
                tuple(values),
            )
            if cur.rowcount <= 0:
                raise KeyError(f"Upgrade rollout not found: {rollout_id}")
        updated = self.get_upgrade_rollout(rollout_id)
        if updated is None:  # pragma: no cover - guarded by the UPDATE rowcount
            raise KeyError(f"Upgrade rollout not found: {rollout_id}")
        return updated

    def list_upgrade_node_tasks(self, rollout_id: str) -> list[UpgradeNodeTask]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM upgrade_node_tasks WHERE rollout_id = ? ORDER BY rowid ASC",
                (str(rollout_id),),
            ).fetchall()
        return [self._row_to_upgrade_node_task(row) for row in rows]

    def get_upgrade_node_task(self, rollout_id: str, node_id: str) -> UpgradeNodeTask | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM upgrade_node_tasks WHERE rollout_id = ? AND node_id = ?",
                (str(rollout_id), str(node_id)),
            ).fetchone()
        return self._row_to_upgrade_node_task(row) if row else None

    def upsert_upgrade_node_task(self, task: UpgradeNodeTask) -> UpgradeNodeTask:
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO upgrade_node_tasks (
                    task_id, rollout_id, node_id, upgrade_id, attempt_count,
                    arch, from_version, to_version, package_name, package_sha256,
                    status, phase_message, rolled_back, output_tail, started_at,
                    updated_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rollout_id, node_id) DO UPDATE SET
                    upgrade_id = excluded.upgrade_id,
                    attempt_count = excluded.attempt_count,
                    arch = excluded.arch,
                    from_version = excluded.from_version,
                    to_version = excluded.to_version,
                    package_name = excluded.package_name,
                    package_sha256 = excluded.package_sha256,
                    status = excluded.status,
                    phase_message = excluded.phase_message,
                    rolled_back = excluded.rolled_back,
                    output_tail = excluded.output_tail,
                    started_at = excluded.started_at,
                    updated_at = excluded.updated_at,
                    finished_at = excluded.finished_at
                """,
                (
                    task.task_id,
                    task.rollout_id,
                    task.node_id,
                    task.upgrade_id,
                    int(task.attempt_count),
                    task.arch,
                    task.from_version,
                    task.to_version,
                    task.package_name,
                    task.package_sha256,
                    task.status,
                    task.phase_message,
                    int(task.rolled_back),
                    task.output_tail,
                    task.started_at,
                    task.updated_at,
                    task.finished_at,
                ),
            )
        return task

    def find_active_upgrade_rollout_for_node(self, node_id: str) -> UpgradeRollout | None:
        terminal = ("succeeded", "rolled_back", "skipped", "failed", "cancelled")
        placeholders = ",".join("?" for _ in terminal)
        with self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT r.*
                FROM upgrade_rollouts r
                JOIN upgrade_node_tasks t ON t.rollout_id = r.rollout_id
                WHERE t.node_id = ?
                  AND r.status IN ('running', 'paused', 'cancelling')
                  AND t.status NOT IN ({placeholders})
                ORDER BY r.created_at ASC, r.rollout_id ASC
                LIMIT 1
                """,
                (str(node_id), *terminal),
            ).fetchone()
        return self._row_to_upgrade_rollout(row) if row else None

    # --- Experiments & Plans ---

    def create_experiment(self, exp: Experiment, plan: ExperimentPlan) -> Experiment:
        plan_json = json.dumps(plan.to_dict(), ensure_ascii=False)
        import_meta_json = json.dumps(exp.import_meta or {}, ensure_ascii=False)
        origin_val = str(exp.origin or "local").strip() or "local"
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO experiments (
                    experiment_id, name, description, created_by, owner_name, origin, import_meta_json, status,
                    resource_version, created_at, confirmed_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exp.experiment_id,
                    exp.name,
                    exp.description,
                    exp.created_by.value,
                    exp.owner_name,
                    origin_val,
                    import_meta_json,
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
            target_node_ids = sorted(
                {nid for stage in plan.stages for nid in stage.effective_node_ids() if nid}
            )
            for node_id in target_node_ids:
                conn.execute(
                    """
                    INSERT INTO plan_targets (experiment_id, plan_id, node_id, owner_name, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(experiment_id, node_id) DO UPDATE SET
                        plan_id = excluded.plan_id,
                        owner_name = excluded.owner_name,
                        created_at = excluded.created_at
                    """,
                    (exp.experiment_id, plan.plan_id, node_id, exp.owner_name, exp.created_at),
                )
        return exp

    def get_experiment(self, experiment_id: str) -> Experiment | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
            ).fetchone()
        return self._row_to_experiment(row) if row else None

    def append_plan(self, plan: ExperimentPlan, *, expected_experiment_version: int) -> ExperimentPlan:
        """Append immutable plan revision for a follow-up Run owned by the same Experiment."""
        with self._write_lock, self._connect() as conn:
            exp_row = conn.execute("SELECT resource_version FROM experiments WHERE experiment_id=?", (plan.experiment_id,)).fetchone()
            if exp_row is None:
                raise KeyError(f"Experiment not found: {plan.experiment_id}")
            if int(exp_row["resource_version"]) != int(expected_experiment_version):
                raise OptimisticLockError(
                    f"Version mismatch for {plan.experiment_id}: expected={expected_experiment_version}, actual={exp_row['resource_version']}"
                )
            version = int(conn.execute(
                "SELECT COALESCE(MAX(plan_version),0)+1 AS v FROM experiment_plans WHERE experiment_id=?", (plan.experiment_id,)
            ).fetchone()["v"])
            stored = ExperimentPlan(
                plan_id=plan.plan_id, experiment_id=plan.experiment_id, plan_version=version,
                stages=plan.stages, estimated_duration_sec=plan.estimated_duration_sec,
                checksum_sha256=plan.checksum_sha256, created_at=plan.created_at, notes=plan.notes,
                execution_policy=dict(plan.execution_policy or {}),
            )
            conn.execute(
                "INSERT INTO experiment_plans (plan_id,experiment_id,plan_version,plan_json,estimated_duration_sec,checksum_sha256,created_at) VALUES (?,?,?,?,?,?,?)",
                (stored.plan_id, stored.experiment_id, stored.plan_version, json.dumps(stored.to_dict(), ensure_ascii=False), stored.estimated_duration_sec, stored.checksum_sha256, stored.created_at),
            )
            for node_id in sorted({nid for stage in stored.stages for nid in stage.effective_node_ids() if nid}):
                conn.execute(
                    "INSERT INTO plan_targets (experiment_id,plan_id,node_id,owner_name,created_at) VALUES (?,?,?,?,?) "
                    "ON CONFLICT(experiment_id,node_id) DO UPDATE SET plan_id=excluded.plan_id, owner_name=excluded.owner_name, created_at=excluded.created_at",
                    (stored.experiment_id, stored.plan_id, node_id, "", stored.created_at),
                )
        return stored

    def list_experiments(
        self,
        *,
        status: ExperimentStatus | None = None,
        origin: str | None = None,
    ) -> list[Experiment]:
        clauses: list[str] = []
        params: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if origin is not None and str(origin).strip():
            clauses.append("origin = ?")
            params.append(str(origin).strip())
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM experiments {where} ORDER BY created_at DESC",
                tuple(params),
            ).fetchall()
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
        stages = tuple(StageSpec.from_dict(s) for s in data.get("stages", ()))
        return ExperimentPlan(
            plan_id=row["plan_id"],
            experiment_id=row["experiment_id"],
            plan_version=int(row["plan_version"]),
            stages=stages,
            estimated_duration_sec=int(row["estimated_duration_sec"]),
            checksum_sha256=row["checksum_sha256"],
            created_at=row["created_at"],
            notes=str(data.get("notes", "")),
            execution_policy=dict(data.get("execution_policy") or {}),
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
            # Planning claims describe DRAFT preparation only; once execution starts
            # (or the experiment ends) the exclusive lease / ledger is the source of truth.
            if new_status != ExperimentStatus.DRAFT:
                conn.execute("DELETE FROM plan_targets WHERE experiment_id = ?", (experiment_id,))
            updated = conn.execute(
                "SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)
            ).fetchone()
        return self._row_to_experiment(updated)

    @staticmethod
    def _row_to_experiment(row: sqlite3.Row) -> Experiment:
        keys = set(row.keys())
        raw_origin = str(row["origin"] or "local") if "origin" in keys else "local"
        try:
            meta = json.loads(row["import_meta_json"] or "{}") if "import_meta_json" in keys else {}
        except (TypeError, ValueError):
            meta = {}
        return Experiment(
            experiment_id=row["experiment_id"],
            name=row["name"],
            description=row["description"],
            created_by=ActorKind(row["created_by"]),
            owner_name=str(row["owner_name"] or ""),
            origin=raw_origin or "local",
            import_meta=dict(meta) if isinstance(meta, dict) else {},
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
        time_clauses: list[str] = []
        time_params: list[Any] = []
        if since:
            time_clauses.append("started_at >= ?")
            time_params.append(since)
        if until:
            time_clauses.append("started_at <= ?")
            time_params.append(until)
        if not experiment_ids:
            where = f"WHERE {' AND '.join(time_clauses)}" if time_clauses else ""
            with self._connect() as conn:
                rows = conn.execute(
                    f"SELECT * FROM runs {where} ORDER BY started_at ASC", time_params
                ).fetchall()
            return [self._row_to_run(r) for r in rows]

        chunk_size = 500
        runs: list[Run] = []
        with self._connect() as conn:
            for idx in range(0, len(experiment_ids), chunk_size):
                chunk = experiment_ids[idx : idx + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                clauses = [f"experiment_id IN ({placeholders})", *time_clauses]
                params = [*chunk, *time_params]
                rows = conn.execute(
                    f"SELECT * FROM runs WHERE {' AND '.join(clauses)} ORDER BY started_at ASC",
                    params,
                ).fetchall()
                runs.extend(self._row_to_run(r) for r in rows)
        if len(experiment_ids) > chunk_size:
            runs.sort(key=lambda r: r.started_at or "")
        return runs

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

    def list_run_ids_by_nodes(
        self,
        run_ids: tuple[str, ...],
        node_ids: tuple[str, ...],
    ) -> set[str]:
        if not run_ids or not node_ids:
            return set()
        matched: set[str] = set()
        node_ph = ",".join("?" for _ in node_ids)
        chunk_size = max(1, 500 - len(node_ids))
        with self._connect() as conn:
            for idx in range(0, len(run_ids), chunk_size):
                chunk = run_ids[idx : idx + chunk_size]
                run_ph = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT DISTINCT run_id FROM run_stages WHERE run_id IN ({run_ph}) AND node_id IN ({node_ph})",
                    [*chunk, *node_ids],
                ).fetchall()
                matched.update(str(r["run_id"]) for r in rows)
        return matched

    def list_run_stages(self, run_id: str) -> list[RunStage]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM run_stages WHERE run_id = ? ORDER BY seq_no ASC", (run_id,)
            ).fetchall()
        out: list[RunStage] = []
        for r in rows:
            err = ErrorEnvelope.from_dict(json.loads(r["error_json"])) if r["error_json"] else None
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

    def list_plan_targets(
        self,
        *,
        node_id: str | None = None,
        experiment_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if node_id:
            clauses.append("node_id = ?")
            params.append(node_id)
        if experiment_id:
            clauses.append("experiment_id = ?")
            params.append(experiment_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM plan_targets {where} ORDER BY created_at DESC",
                params,
            ).fetchall()
        return [dict(row) for row in rows]

    def release_plan_targets(self, experiment_id: str) -> int:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM plan_targets WHERE experiment_id = ?", (experiment_id,))
            return cur.rowcount

    def acquire_lease(self, lease: Lease) -> Lease:
        _validated_lease_window(lease)
        now = datetime.now(timezone.utc)
        now_iso = _lease_iso(now)
        with self._write_lock, self._connect() as conn:
            scope_conflict = conn.execute(
                "SELECT * FROM lease_scopes WHERE node_id = ? AND julianday(expires_at) > julianday(?) AND run_id != ? "
                "ORDER BY expires_at DESC LIMIT 1",
                (lease.node_id, now_iso, lease.run_id),
            ).fetchone()
            if scope_conflict is not None:
                owner = str(scope_conflict["owner_name"] or scope_conflict["holder"] or "unknown")
                exp_txt = str(scope_conflict["experiment_id"] or "unknown")
                raise LeaseConflictError(
                    f"Node {lease.node_id} is leased by {owner} "
                    f"(run={scope_conflict['run_id']}, experiment={exp_txt}) "
                    f"until {scope_conflict['expires_at']}"
                )
            existing = conn.execute(
                "SELECT * FROM leases WHERE node_id = ?", (lease.node_id,)
            ).fetchone()
            if existing:
                # Allow idempotent re-acquire / renewal by same run_id or expired lease takeover
                if existing["run_id"] != lease.run_id and _lease_ts(existing["expires_at"]) > now:
                    raise LeaseConflictError(
                        self._lease_conflict_message(existing)
                    )
            conn.execute(
                """
                INSERT INTO leases (
                    node_id, run_id, idempotency_key, holder, owner_name, experiment_id,
                    acquired_at, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    run_id = excluded.run_id,
                    idempotency_key = excluded.idempotency_key,
                    holder = excluded.holder,
                    owner_name = excluded.owner_name,
                    experiment_id = excluded.experiment_id,
                    acquired_at = excluded.acquired_at,
                    expires_at = excluded.expires_at
                """,
                (
                    lease.node_id,
                    lease.run_id,
                    lease.idempotency_key,
                    lease.holder,
                    lease.owner_name,
                    lease.experiment_id,
                    now_iso,
                    lease.expires_at,
                ),
            )
        return lease

    @staticmethod
    def _lease_conflict_message(existing: sqlite3.Row) -> str:
        owner = str(existing["owner_name"] or existing["holder"] or "").strip()
        experiment_id = str(existing["experiment_id"] or "").strip()
        detail = ""
        if owner or experiment_id:
            parts = []
            if owner:
                parts.append(f"owner={owner}")
            if experiment_id:
                parts.append(f"experiment={experiment_id}")
            detail = f" ({', '.join(parts)})"
        return (
            f"Node {existing['node_id']} is leased by run {existing['run_id']}{detail} "
            f"until {existing['expires_at']}"
        )

    def get_lease(self, node_id: str) -> Lease | None:
        now = datetime.now(timezone.utc)
        now_iso = _lease_iso(now)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM leases WHERE node_id = ?", (node_id,)).fetchone()
            legacy = Lease.from_dict(dict(row)) if row else None
            if legacy is not None and _lease_ts(legacy.expires_at) > now:
                return legacy
            active_scope = conn.execute(
                "SELECT * FROM lease_scopes WHERE node_id = ? AND julianday(expires_at) > julianday(?) "
                "ORDER BY expires_at DESC, acquired_at ASC LIMIT 1",
                (node_id, now_iso),
            ).fetchone()
        if active_scope is not None:
            return Lease(
                node_id=node_id,
                run_id=str(active_scope["run_id"]),
                idempotency_key=str(active_scope["idempotency_key"]),
                holder=str(active_scope["holder"] or ""),
                acquired_at=str(active_scope["acquired_at"] or ""),
                expires_at=str(active_scope["expires_at"] or ""),
                owner_name=str(active_scope["owner_name"] or ""),
                experiment_id=str(active_scope["experiment_id"] or ""),
            )
        return legacy

    def release_lease(self, node_id: str, *, run_id: str) -> bool:
        with self._write_lock, self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM leases WHERE node_id = ? AND run_id = ?", (node_id, run_id)
            )
            scoped = conn.execute(
                "DELETE FROM lease_scopes WHERE node_id = ? AND run_id = ?", (node_id, run_id)
            )
            return cur.rowcount > 0 or scoped.rowcount > 0

    def purge_expired_leases(self, now_iso: str) -> int:
        cutoff = _lease_iso(_lease_ts(now_iso))
        with self._write_lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM leases WHERE julianday(expires_at) <= julianday(?)", (cutoff,))
            conn.execute("DELETE FROM lease_scopes WHERE julianday(expires_at) <= julianday(?)", (cutoff,))
            return cur.rowcount

    def acquire_leases_atomic(self, leases: list[Lease]) -> list[Lease]:
        """Acquire all leases or roll back: sorted node order prevents AB/BA deadlocks."""
        ordered = sorted(leases, key=lambda item: item.node_id)
        node_ids = [item.node_id for item in ordered]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("acquire_leases_atomic received duplicate node_ids")
        for lease in ordered:
            _validated_lease_window(lease)
        now_iso = _lease_iso(datetime.now(timezone.utc))
        with self._write_lock, self._connect() as conn:
            for lease in ordered:
                conflict = conn.execute(
                    "SELECT * FROM lease_scopes WHERE node_id = ? AND julianday(expires_at) > julianday(?) AND run_id != ? "
                    "ORDER BY expires_at DESC LIMIT 1",
                    (lease.node_id, now_iso, lease.run_id),
                ).fetchone()
                if conflict is not None:
                    raise LeaseConflictError(self._lease_conflict_message(conflict))
                existing = conn.execute("SELECT * FROM leases WHERE node_id = ?", (lease.node_id,)).fetchone()
                if existing and existing["run_id"] != lease.run_id and _lease_ts(existing["expires_at"]) > _lease_ts(now_iso):
                    raise LeaseConflictError(self._lease_conflict_message(existing))
            for lease in ordered:
                conn.execute(
                    "INSERT INTO leases (node_id, run_id, idempotency_key, holder, owner_name, experiment_id, acquired_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(node_id) DO UPDATE SET "
                    "run_id = excluded.run_id, idempotency_key = excluded.idempotency_key, holder = excluded.holder, "
                    "owner_name = excluded.owner_name, experiment_id = excluded.experiment_id, "
                    "acquired_at = excluded.acquired_at, expires_at = excluded.expires_at",
                    (lease.node_id, lease.run_id, lease.idempotency_key, lease.holder, lease.owner_name,
                     lease.experiment_id, now_iso, lease.expires_at),
                )
        return ordered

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

    def _get_payload_json(self, table: str, id_col: str, record_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT payload_json FROM {table} WHERE {id_col} = ?", (record_id,)
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def _list_payload_json(self, table: str, *, status: str | None = None) -> list[dict[str, Any]]:
        query = f"SELECT payload_json FROM {table}"
        params: tuple[str, ...] = ()
        if status is not None:
            query += " WHERE status = ?"
            params = (status,)
        query += " ORDER BY updated_at ASC"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def upsert_job(self, job_id: str, record: dict[str, Any], *, updated_at: str) -> None:
        with self._write_lock, self._connect() as conn:
            existing = conn.execute("SELECT study_id FROM control_jobs WHERE job_id=?", (job_id,)).fetchone()
            prior_study = str(existing["study_id"] or "") if existing is not None else ""
            incoming_study = str(record.get("study_id", "") or "")
            effective_study = incoming_study or prior_study
            if effective_study and effective_study != incoming_study:
                record = {**record, "study_id": effective_study}
            payload_json = json.dumps(record, ensure_ascii=False)
            conn.execute(
                """
                INSERT INTO control_jobs (job_id, experiment_id, study_id, idempotency_key, status, payload_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    status = excluded.status,
                    study_id = CASE WHEN excluded.study_id != '' THEN excluded.study_id ELSE control_jobs.study_id END,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at
                """,
                (
                    job_id,
                    str(record.get("experiment_id", "")),
                    effective_study,
                    str(record.get("idempotency_key", "")),
                    str(record.get("status", "running")),
                    payload_json,
                    updated_at,
                ),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        return self._get_payload_json("control_jobs", "job_id", job_id)

    def list_jobs(self, *, status: str | None = None) -> list[dict[str, Any]]:
        return self._list_payload_json("control_jobs", status=status)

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
        return self._get_payload_json("control_exports", "export_id", export_id)

    def list_exports(self, *, status: str | None = None) -> list[dict[str, Any]]:
        return self._list_payload_json("control_exports", status=status)

    # --- Mutable Node Topology & Change Events ---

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
    ) -> None:
        snap_json = json.dumps(snapshot, ensure_ascii=False)
        sum_json = json.dumps(summary, ensure_ascii=False)
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO node_topology_snapshots (
                    node_id, schema_version, revision_no, fingerprint,
                    collected_at, received_at, snapshot_json, summary_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    schema_version = excluded.schema_version,
                    revision_no = excluded.revision_no,
                    fingerprint = excluded.fingerprint,
                    collected_at = excluded.collected_at,
                    received_at = excluded.received_at,
                    snapshot_json = excluded.snapshot_json,
                    summary_json = excluded.summary_json
                """,
                (
                    node_id,
                    schema_version,
                    int(revision_no),
                    fingerprint,
                    collected_at,
                    received_at,
                    snap_json,
                    sum_json,
                ),
            )

    @staticmethod
    def _row_to_node_topology(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "node_id": row["node_id"],
            "schema_version": row["schema_version"],
            "revision_no": int(row["revision_no"]),
            "fingerprint": row["fingerprint"],
            "collected_at": row["collected_at"],
            "received_at": row["received_at"],
            "snapshot": json.loads(row["snapshot_json"] or "{}"),
            "summary": json.loads(row["summary_json"] or "{}"),
        }

    def get_node_topology(self, node_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM node_topology_snapshots WHERE node_id = ?", (node_id,)
            ).fetchone()
        return self._row_to_node_topology(row) if row else None

    def list_node_topologies(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM node_topology_snapshots ORDER BY node_id ASC"
            ).fetchall()
        return [self._row_to_node_topology(r) for r in rows]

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
    ) -> None:
        diff_json = json.dumps(diff_summary, ensure_ascii=False)
        snap_json = json.dumps(snapshot, ensure_ascii=False)
        limit = max(1, int(keep_latest))
        with self._write_lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO node_topology_revisions (
                    revision_id, node_id, revision_no, fingerprint,
                    collected_at, received_at, diff_summary_json, snapshot_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (revision_id, node_id, int(revision_no), fingerprint, collected_at, received_at, diff_json, snap_json),
            )
            conn.execute(
                """
                DELETE FROM node_topology_revisions
                WHERE node_id = ? AND revision_id NOT IN (
                    SELECT revision_id FROM node_topology_revisions
                    WHERE node_id = ? ORDER BY revision_no DESC LIMIT ?
                )
                """,
                (node_id, node_id, limit),
            )

    def list_topology_revisions(self, node_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT revision_id, node_id, revision_no, fingerprint,
                       collected_at, received_at, diff_summary_json
                FROM node_topology_revisions
                WHERE node_id = ? ORDER BY revision_no DESC LIMIT ?
                """,
                (node_id, max(1, int(limit))),
            ).fetchall()
        return [
            {
                "revision_id": r["revision_id"],
                "node_id": r["node_id"],
                "revision_no": int(r["revision_no"]),
                "fingerprint": r["fingerprint"],
                "collected_at": r["collected_at"],
                "received_at": r["received_at"],
                "diff_summary": json.loads(r["diff_summary_json"] or "{}"),
            }
            for r in rows
        ]

    def append_topology_change_events(
        self,
        events: list[dict[str, Any]],
        *,
        keep_latest: int = 500,
    ) -> None:
        if not events:
            return
        limit = max(10, int(keep_latest))
        with self._write_lock, self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO topology_change_events (
                    event_id, ts, node_id, change_type, entity_id, summary, detail_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        str(ev.get("event_id", "")),
                        str(ev.get("ts", "")),
                        str(ev.get("node_id", "")),
                        str(ev.get("change_type", "")),
                        str(ev.get("entity_id", "")),
                        str(ev.get("summary", "")),
                        json.dumps(ev.get("detail") or {}, ensure_ascii=False),
                    )
                    for ev in events
                ],
            )
            conn.execute(
                """
                DELETE FROM topology_change_events
                WHERE event_id NOT IN (
                    SELECT event_id FROM topology_change_events ORDER BY ts DESC, event_id DESC LIMIT ?
                )
                """,
                (limit,),
            )

    def list_topology_change_events(
        self,
        *,
        node_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        bounded = max(1, min(500, int(limit)))
        with self._connect() as conn:
            if node_id:
                rows = conn.execute(
                    """
                    SELECT * FROM topology_change_events
                    WHERE node_id = ? ORDER BY ts DESC, event_id DESC LIMIT ?
                    """,
                    (node_id, bounded),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM topology_change_events
                    ORDER BY ts DESC, event_id DESC LIMIT ?
                    """,
                    (bounded,),
                ).fetchall()
        return [
            {
                "event_id": r["event_id"],
                "ts": r["ts"],
                "node_id": r["node_id"],
                "change_type": r["change_type"],
                "entity_id": r["entity_id"],
                "summary": r["summary"],
                "detail": json.loads(r["detail_json"] or "{}"),
            }
            for r in rows
        ]
